from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from test_research_jobs import job

from market_signal import (
    analysis_control,
    job_worker,
    manual_analysis,
    price_quality,
    ratings,
)
from market_signal import rating_backfill as back
from market_signal import research_jobs as jobs
from market_signal.api import app
from market_signal.resource_store import ResourceUnavailable

DAY = date(2026, 12, 1)
STAMP = datetime(2026, 12, 1, 21, 17, tzinfo=UTC)
SPEC = back.Task(day=DAY, period='close', source_job_id='a' * 32, source_revision=31)


def expired(**kw):
    base = {
        'scope': 'market',
        'symbol': 'US_MARKET',
        'slot': 'close',
        'request_day': DAY,
        'created_at': STAMP,
        'status': 'failed',
        'error_code': 'manual_expired',
        'model_version': analysis_control.version('codex'),
        'result_key': manual_analysis.PREFIX + SPEC.source_job_id,
        'result_revision': 31,
    }
    return job(**{**base, **kw})


def example():
    days = list(
        ratings.calendar().sessions_in_range(ratings.calendar().session_offset(DAY, -63), DAY).date
    )
    prices = {d: 100 + i for i, d in enumerate(days)}
    check = price_quality.PriceCheck(
        pairs={d: (v, v) for d, v in prices.items()},
        missing=[],
        source_gaps=[],
        duplicates=0,
        rejected={},
        findings=[],
        blocked_days=[],
        blocked_edges=[],
        vintage='unchanged',
        changed_days=[],
    )
    model = price_quality.Board(
        through=DAY, generated_at=STAMP, sessions=days, status='clean', checks={'SPY.US': check}
    )
    p = ratings.price_features(prices, days)
    data = {
        'as_of': STAMP.isoformat(),
        'source_session': str(DAY),
        'price_quality_revision': 15,
        'current_session': {'SPY.US': {'session': 'pre_market', 'as_of': STAMP.isoformat()}},
        'crypto_market': {'assets': [{'stale': True}]},
        'prices': {'SPY.US': dict(p, excess_20d_pp=0, excess_63d_pp=0)},
    }
    return data, model


class BackfillTest(TestCase):
    def test_tick_keeps_activation_across_restarts_and_skips_the_open_live_window(self):
        started = STAMP - timedelta(days=42)
        with (
            patch.object(back, 'automatic_enabled', return_value=True) as enabled,
            patch.object(
                back, 'read_resource', return_value={'started_at': started.isoformat()}
            ) as marker,
            patch.object(
                back, '_outstanding', return_value=[(DAY, 'close'), (DAY, 'pre'), (DAY, 'query')]
            ) as due,
            patch.object(back, 'enqueue', return_value='admitted') as enqueue,
        ):
            self.assertEqual(back.tick(STAMP), 'admitted')
            due.assert_called_once_with(started)
            self.assertIsNone(marker.call_args.args[3])
            enqueue.assert_called_once_with(DAY, 'pre', automatic=True)
            enqueue.reset_mock()
            back.tick(STAMP + timedelta(days=2))
            enqueue.assert_called_once_with(DAY, 'close', automatic=True)
            enabled.return_value = False
            self.assertIsNone(back.tick(STAMP))
            self.assertEqual(marker.call_count, 2)

    def test_automatic_and_manual_requests_share_one_immutable_slot_key(self):
        row = dict(period='close', state='available', task=SPEC, job=None)
        with (
            patch.object(back, 'board', return_value={'items': [row]}),
            patch.object(analysis_control, 'require_codex'),
            patch.object(analysis_control, 'settings', return_value=NS(codex_thread=True)),
            patch.object(jobs, '_admit') as admit,
        ):
            back.enqueue(DAY, 'close')
            back.enqueue(DAY, 'close', automatic=True)
            manual, auto = admit.call_args_list
            self.assertEqual(manual.args, auto.args)
            self.assertFalse(manual.kwargs['task'].automatic)
            self.assertTrue(auto.kwargs['task'].automatic)
            self.assertEqual(back.key(auto.kwargs['task']), back.key(SPEC))
            for state in ('pending', 'published', 'missing'):
                row['state'] = state
                self.assertIsNone(back.enqueue(DAY, 'close', automatic=True))
            self.assertEqual(admit.call_count, 2)

    def test_recheck_before_resuming_and_stop_on_validation_failure(self):
        spec = SPEC.model_copy(update={'automatic': True})
        claim = jobs.Claim(
            job=job(task=spec, model_version=back.VERSION, status='running', attempt=5), token='x'
        )
        with (
            patch.object(analysis_control, 'require_codex'),
            patch.object(back, 'source_state', return_value='pending') as state,
            patch.object(back, 'original', return_value=(NS(created_at=STAMP, evidence={}), [])) as load,
            patch.object(back, 'audit'),
            patch.object(back, 'read_resource') as read,
            patch.object(jobs, 'progress'),
            patch.object(jobs, 'fail') as fail,
        ):
            back.execute(claim)
            self.assertEqual(fail.call_args.args[1], 'backfill_pending')
            state.return_value = 'published'
            back.execute(claim)
            self.assertEqual(fail.call_args.args[1], 'backfill_covered')
            load.assert_not_called()
            state.return_value = 'available'
            read.side_effect = back.codex_experiment.CodexConnectionError('timeout')
            back.execute(claim)
            self.assertEqual(fail.call_args.args[1], 'backfill_offline')
            self.assertTrue(fail.call_args.kwargs['retryable'])
            read.side_effect = back.InvalidOutput()
            back.execute(claim)
            self.assertEqual(fail.call_args.args[1], 'backfill_output')
            self.assertFalse(fail.call_args.kwargs.get('retryable'))

    def test_persistent_backoff_is_limited_to_automatic_transient_failures(self):
        config = jobs.JobSettings()

        def failure(n, code='backfill_offline', automatic=True, retry=True):
            spec = SPEC.model_copy(update={'automatic': automatic})
            work = job(task=spec, attempt=n, max_attempts=max(n + 1, 3) if automatic else 3)
            with patch.object(jobs, 'database') as db:
                jobs.fail(jobs.Claim(job=work, token='x'), code, 'reason', retryable=retry, config=config)
                cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                args = cur.execute.call_args.args[1]
                return args[0], args[6]

        for attempt, seconds in ((1, 60), (2, 120), (3, 300), (4, 600), (5, 900), (100, 900)):
            self.assertEqual(failure(attempt), ('retry_wait', seconds))
        self.assertEqual(failure(3, automatic=False)[0], 'failed')
        self.assertEqual(failure(3, 'backfill_unavailable')[0], 'failed')
        self.assertEqual(failure(4, 'backfill_input', retry=False)[0], 'failed')
        self.assertEqual(failure(12, 'worker_shutdown')[0], 'retry_wait')

    def test_select_only_first_expired_packet_and_wait_for_live(self):
        later = expired(
            id='b' * 32,
            created_at=STAMP + timedelta(minutes=17),
            result_revision=32,
            result_key=manual_analysis.PREFIX + 'b' * 32,
        )
        ready = expired(result_key=manual_analysis.READY + 'a' * 32, result_revision=None)

        def pick(rows, published=(), now=STAMP + timedelta(days=1)):
            return back._choose(DAY, 'close', rows, set(published), now)

        self.assertEqual(pick([ready]), ('missing', None))
        self.assertEqual(pick([later, ready, expired()]), ('available', SPEC))
        self.assertEqual(pick([expired()], now=STAMP), ('pending', None))
        self.assertEqual(
            pick([expired(), later.model_copy(update={'status': 'waiting_manual'})]), ('pending', None)
        )
        self.assertEqual(pick([expired()], ['close']), ('published', None))
        self.assertEqual(pick([expired(error_code='unrelated')]), ('missing', None))

    def test_api_no_side_effect_on_get_and_local_post_only(self):
        client = TestClient(app)
        url = '/v1/research/rating-backfills?day=2026-12-01&period=close'
        sample = job(task=SPEC, model_version=back.VERSION)
        with (
            patch.object(back, 'board', return_value={'day': DAY, 'items': []}),
            patch.object(back, 'enqueue', return_value=sample) as add,
        ):
            self.assertEqual(client.get(url).status_code, 200)
            self.assertEqual(
                client.post(url, headers={'Origin': 'https://external.invalid'}).status_code, 403
            )
            self.assertEqual(client.post(url.replace('close', 'bad')).status_code, 422)
            add.assert_not_called()
            self.assertEqual(client.post(url).json()['task']['kind'], 'rating-backfill')
            add.assert_called_once_with(DAY, 'close', retry=True)

    def test_future_day_rejected_before_database_access(self):
        with patch.object(jobs, 'database') as db:
            with self.assertRaises(jobs.JobWindowExpired):
                back.board(date(2999, 1, 1))
            db.assert_not_called()

    def test_use_existing_success_and_never_admit_wrong_scope(self):
        prior = job(
            status='succeeded',
            task=SPEC,
            model_version=back.VERSION,
            result_key=back.key(SPEC),
            progress=100,
            result_revision=100,
        )
        with patch.object(back, 'board') as read, patch.object(jobs, '_admit') as admit:
            row = {'period': 'close', 'state': 'succeeded', 'job': prior, 'task': SPEC}
            read.return_value = {'items': [row]}
            self.assertEqual(back.enqueue(DAY, 'close', retry=True), prior)
            for state in ('missing', 'pending', 'published'):
                row.update(job=None, state=state)
                with self.assertRaises(ValueError):
                    back.enqueue(DAY, 'close')
            admit.assert_not_called()

    def test_audit_pinned_revision_without_fetching_data(self):
        data, q = example()
        with (
            patch.object(
                price_quality, 'read_board', return_value=(15, None, q.model_dump(mode='json'))
            ) as load,
            patch.object(price_quality, 'refresh') as refresh,
        ):
            a = back.audit(data, STAMP)
            self.assertEqual((a.checked, a.sessions), (1, 64))
            for gap in ['分时仅有盘前报价', '加密现货过期', '跨资产数据缺失']:
                self.assertIn(gap, a.gaps)
            load.assert_called_once_with(DAY, 15)
            refresh.assert_not_called()

    def test_no_reconstruction_with_unreliable_prices_or_future_information(self):
        for mode in (
            'missing',
            'blocked',
            'dispute',
            'revision',
            'future',
            'new_quote',
            'modified',
            'excess',
        ):
            with self.subTest(mode=mode):
                data, q = example()
                check = q.checks['SPY.US']
                if mode == 'missing':
                    check.pairs.pop(DAY)
                if mode == 'blocked':
                    check.blocked_days.append(DAY)
                if mode == 'dispute':
                    check.blocked_edges.append(DAY)
                if mode == 'revision':
                    data.pop('price_quality_revision')
                if mode == 'future':
                    q.generated_at += timedelta(seconds=1)
                if mode == 'new_quote':
                    data['current_session']['SPY.US']['as_of'] = (
                        STAMP + timedelta(seconds=1)
                    ).isoformat()
                if mode == 'modified':
                    data['prices']['SPY.US']['close'] += 1
                if mode == 'excess':
                    data['prices']['SPY.US']['excess_20d_pp'] = 2
                with (
                    patch.object(
                        price_quality, 'read_board', return_value=(15, None, q.model_dump(mode='json'))
                    ),
                    self.assertRaises(ValueError),
                ):
                    back.audit(data, STAMP)

    def test_pinned_source_and_contract_must_match(self):
        old = expired()
        h = manual_analysis.Handoff(
            id=old.id,
            created_at=STAMP,
            expires_at=STAMP + timedelta(minutes=15),
            model_version=old.model_version,
            targets={'US_MARKET': '市场'},
            evidence={'prices': {}, 'source_session': str(DAY)},
            previous={},
            shared_evidence={'source_session': str(DAY)},
            requests=[{'id': 'test', 'packet': {'evidence': {'prices': {}}}}],
        )
        expected = [{'id': 'test', 'packet': {'evidence': {'source_session': str(DAY), 'prices': {}}}}]
        with (
            patch.object(jobs, 'get_job', return_value=old),
            patch.object(
                back, 'committed_resource', return_value=(31, None, h.model_dump(mode='json'))
            ) as read,
            patch.object(ratings, 'infer', return_value=expected) as contract,
        ):
            self.assertEqual(back.original(SPEC)[1], expected)
            read.assert_called_once_with(old.result_key, manual_analysis.Handoff, 31)
            self.assertTrue(contract.call_args.kwargs['export'])
            contract.return_value = []
            with self.assertRaises(ValueError):
                back.original(SPEC)
            with self.assertRaises(ValueError):
                back.original(SPEC.model_copy(update={'source_revision': 30}))

    def test_resume_and_no_live_publication(self):
        claim = jobs.Claim(
            job=job(task=SPEC, model_version=back.VERSION, status='running', attempt=1), token='owner'
        )
        data, _ = example()
        h = NS(
            created_at=STAMP,
            expires_at=STAMP + timedelta(minutes=15),
            model_version='us-ratings/3.4.0',
            evidence={**data, 'prices': {'SPY.US': {}, 'XLU.US': {'close': 12}}},
            targets={'US_MARKET': '大盘', 'XLU.US': '公用事业'},
        )
        audit = back.Audit(revision=15, through=DAY, sessions=64, checked=2, review=[], gaps=[])
        reqs = [
            {
                'id': s,
                'packet': {'targets': {s: n}, 'evidence': {}},
                'prompt': '原始要求',
                'max_tokens': 3200,
            }
            for s, n in h.targets.items()
        ]
        saved = {}

        def write(k, fn, model, ttl):
            self.assertIsNone(ttl)
            self.assertTrue(k.startswith(back.VERSION + '/'))
            if k not in saved:
                saved[k] = fn()
            return saved[k]

        def batch(sym):
            return back.Batch(
                model='test',
                request_id=sym,
                generated_at=datetime.now(UTC),
                cards=[ratings.Verdict(id=sym, grade=3, reasons=['证据一', '证据二'], falsifier='观察')],
            ).model_dump(mode='json')

        with (
            patch.object(back.analysis_control, 'require_codex'),
            patch.object(back, 'original', return_value=(h, reqs)),
            patch.object(back, 'audit', return_value=audit),
            patch.object(back.codex_experiment, 'bound_model', return_value='test'),
            patch.object(
                back,
                '_ask',
                side_effect=[batch('US_MARKET'), ResourceUnavailable('超时'), batch('XLU.US')],
            ) as invoke,
            patch.object(back, 'read_resource', side_effect=write),
            patch.object(back, 'committed_resource', side_effect=lambda k, *args: (40, None, saved[k])),
            patch.object(jobs, 'fail') as fail,
            patch.object(jobs, 'succeed') as success,
            patch.object(jobs, 'progress'),
            patch.object(ratings, 'publish') as publish,
            patch.object(job_worker.rating_history, 'archive_revision') as archive,
        ):
            job_worker.execute(claim)
            self.assertTrue(fail.call_args.kwargs['retryable'])
            success.assert_not_called()
            job_worker.execute(claim)
            success.assert_called_once_with(claim, back.key(SPEC), 40)
            self.assertEqual(invoke.call_count, 3)
            self.assertEqual(
                [c.args[0]['id'] for c in invoke.call_args_list], ['US_MARKET', 'XLU.US', 'XLU.US']
            )
            report = saved[back.key(SPEC)]
            self.assertFalse(report['eligible_for_live_scorecard'])
            self.assertIsNone(report['probability_up'])
            self.assertLess(STAMP, datetime.fromisoformat(report['generated_at']))
            publish.assert_not_called()
            archive.assert_not_called()

    def test_new_vintage_is_display_only_and_duplicates_are_not_disputes(self):
        data, q = example()
        before = q.model_dump(mode='json')
        q.checks['SPY.US'].duplicates = 64
        after = q.model_dump(mode='json')
        checked = back.compare(data, before, after, 99)
        self.assertEqual(checked['status'], 'matched')
        self.assertEqual(checked['duplicates']['SPY.US'], [0, 64])
        self.assertEqual(checked['original_review'], [])
        after['checks']['SPY.US']['pairs'][str(DAY)] = [20, 21]
        checked = back.compare(data, before, after, 100)
        self.assertEqual(checked['status'], 'review')
        self.assertEqual(checked['changed'], ['SPY.US'])
        self.assertEqual(checked['observations']['SPY.US']['forward_close'], 163)
