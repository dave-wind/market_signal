from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from unittest import TestCase
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import ValidationError

from market_signal import rating_replay as replay, rating_schedule as schedule, ratings, research_jobs as jobs, job_worker
from market_signal.api import app
from market_signal.macro_assessment import MacroAssessment
from market_signal.macro_commentary import Agent
from market_signal.resource_store import ResourceUnavailable
from tests.test_research_jobs import job

NOW = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)


class RatingReplayTests(TestCase):
    def test_completed_sessions_and_7_or_20_day_contract(self):
        spec = replay.request('US.NVDA', 7, now=NOW)
        self.assertEqual(spec.symbol, 'NVDA.US')
        self.assertEqual(spec.end, date(2026, 12, 1))
        self.assertEqual(len(replay.sessions(spec)), 7)
        twenty = replay.request('US_MARKET', 20, now=NOW)
        self.assertEqual(len(replay.sessions(twenty)), 20)
        for end in (date(2026, 12, 2), date(2026, 11, 28)):
            with self.assertRaises(ValueError):replay.request(end=end, now=NOW)
        with self.assertRaises(ValidationError):replay.request(days=8, now=NOW)

    def test_only_completed_cutoff_prices_enter_each_daily_packet(self):
        spec = replay.request('NVDA.US', 7, now=NOW)
        cal = ratings.calendar()
        days = replay.sessions(spec)
        start = cal.session_offset(days[0], -63).date()
        dates = list(cal.sessions_in_range(start, spec.end).date)
        prices = {code: {day: 100 + index for index, day in enumerate(dates)} for code in ('NVDA.US','SPY.US','QQQ.US')}
        prices['NVDA.US'][spec.end] = 100000
        snapshot = replay.ReplayPrices(fetched_at=NOW, start=start, end=spec.end, closes=prices)
        first = replay.features_at(snapshot, days[0], spec.symbol)
        self.assertEqual(first['NVDA.US']['close'], 163)
        self.assertNotEqual(first['NVDA.US']['close'], snapshot.closes['NVDA.US'][spec.end])
        del snapshot.closes['QQQ.US'][dates[5]]
        self.assertIsNone(replay.features_at(snapshot, days[0], spec.symbol))

    def test_macro_must_have_been_received_and_released_before_cutoff(self):
        macro = MacroAssessment(as_of=NOW, data_status='partial', indicators=[], conditions={},
            market_state=None, core_pce_3m_annualized_pct=None, gaps=[])
        connection = MagicMock()
        cursor = connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        def row(value):
            raw = value.model_dump_json()
            return 31, sha256(raw.encode()).hexdigest(), raw
        cursor.fetchone.return_value = row(macro)
        with patch.object(replay, 'connect_from_env', return_value=connection):
            self.assertEqual(replay.macro_at(NOW)[0], 31)
            self.assertIn('first_seen_at_utc<=%s', cursor.execute.call_args.args[0])
            cursor.fetchone.return_value = row(macro.model_copy(update={'as_of': NOW + timedelta(seconds=1)}))
            self.assertEqual(replay.macro_at(NOW), (None, None))
            cursor.fetchone.return_value = (31, 'bad-hash', '{}')
            with self.assertRaises(ResourceUnavailable):replay.macro_at(NOW)

    def test_replay_uses_separate_resources_and_never_writes_actual_history(self):
        spec = replay.request('NVDA.US', 7, now=NOW)
        packets = []
        def chat(agent, instructions, packet, *args, **kwargs):
            packets.append(json.loads(packet))
            return 'test-model', json.dumps(dict(id='NVDA.US', grade=3, reasons=['缺少历史宏观', '仅价格重算'],
                falsifier='证据改变', macro_alignment='insufficient_data', macro_evidence_ids=[]))
        def closes(code, start, end, adjustment):
            self.assertEqual(adjustment, 'forward')
            return {day: 100 + i for i, day in enumerate(ratings.calendar().sessions_in_range(start, end).date)}
        provider = MagicMock()
        provider.daily_closes.side_effect = closes
        agent = Agent(model='test-model', api_key='unit-test', base_url='https://api.deepseek.com')
        with patch.object(replay, 'context_provider', return_value=provider), \
                patch('market_signal.research_service.security_identity', return_value={'name':'test','kind':'stock'}), \
                patch.object(replay, 'macro_at', return_value=(None, None)), \
                patch.object(replay, 'load_agent', return_value=agent), \
                patch.object(replay, 'chat_json', side_effect=chat), \
                patch.object(replay, 'read_resource', side_effect=lambda key, loader, *args: loader()), \
                patch.object(replay, 'committed_resource', return_value=(123, NOW, {})), \
                patch('market_signal.rating_history.archive_revision') as archive:
            result = replay.publish(spec)
        self.assertEqual(len(packets), 7)
        self.assertTrue(all(packet['macro'] is None and 'news' not in packet for packet in packets))
        self.assertEqual(result['kind'], 'retrospective_ai')
        self.assertFalse(result['eligible_for_live_scorecard'])
        self.assertTrue(all(point['coverage']=='price_only' and point['probability_up'] is None for point in result['points']))
        self.assertFalse(replay.resource_key(spec).startswith('rating/'))
        archive.assert_not_called()

    def test_post_only_enqueues_and_read_never_runs_ai(self):
        client = TestClient(app)
        with patch.object(jobs, 'enqueue_replay', return_value=job()) as enqueue, \
                patch.object(replay, 'publish') as publish:
            response = client.post('/v1/research/rating-replays?symbol=US.NVDA&days=7&end=2026-11-25')
            self.assertEqual(response.status_code, 202)
            self.assertEqual(enqueue.call_args.args[0].symbol, 'NVDA.US')
            publish.assert_not_called()
        with patch.object(replay, 'saved', return_value=None), patch.object(replay, 'publish') as publish:
            self.assertEqual(client.get('/v1/research/rating-replays?days=7&end=2026-11-25').status_code, 200)
            publish.assert_not_called()
        self.assertEqual(client.post('/v1/research/rating-replays?days=8&end=2026-11-25').status_code, 422)

    def test_ai_format_repair_is_bounded_and_preserves_schema_validation(self):
        valid = json.dumps(dict(id='NVDA.US',grade=3,reasons=['宏观缺失','价格重算'],falsifier='证据变化',
            macro_alignment='insufficient_data',macro_evidence_ids=[]))
        agent = Agent(model='test',api_key='unit-test',base_url='https://api.deepseek.com')
        with patch.object(replay,'chat_json',side_effect=[('test','{}'),('test',valid)]) as chat:
            self.assertEqual(replay.verdict(agent,'unit test',{})[1].grade,3)
            self.assertEqual(chat.call_count,2)
        with patch.object(replay,'chat_json',return_value=('test','{}')) as chat:
            with self.assertRaisesRegex(ResourceUnavailable,'输出字段格式'):
                replay.verdict(agent,'unit test',{})
            self.assertEqual(chat.call_count,2)

    def test_worker_dispatches_replay_without_republishing_current_rating(self):
        spec = replay.request('NVDA.US', 7, end=date(2026,11,25), now=NOW)
        claimed = jobs.Claim(job=job(task=spec, model_version=replay.VERSION, status='running', attempt=1), token='owner')
        with patch.object(replay, 'publish'), patch.object(job_worker, 'committed_resource', return_value=(22,NOW,{})), \
                patch.object(job_worker,'analysis_settings',return_value=SimpleNamespace(mode='deepseek')), \
                patch.object(jobs, 'progress'), patch.object(jobs, 'succeed') as succeed, \
                patch.object(ratings, 'publish') as live, patch.object(job_worker.rating_history, 'archive_revision') as archive:
            job_worker.execute(claimed)
        self.assertEqual(succeed.call_args.args[1], replay.resource_key(spec))
        live.assert_not_called();archive.assert_not_called()

    def test_interrupted_replay_reuses_committed_days_before_retrying_ai(self):
        spec = replay.request('NVDA.US', 7, end=date(2026,11,25), now=NOW)
        cache = {}
        calls = 0
        def store(key, loader, *args):
            if key not in cache:cache[key] = loader()
            return cache[key]
        def chat(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 7:raise ResourceUnavailable('unit-test network interruption')
            return 'test-model', json.dumps(dict(id='NVDA.US', grade=3, reasons=['宏观缺失','价格重算'],
                falsifier='证据变化', macro_alignment='insufficient_data', macro_evidence_ids=[]))
        provider = MagicMock()
        provider.daily_closes.side_effect = lambda code,start,end,adjustment: {
            day:100+i for i,day in enumerate(ratings.calendar().sessions_in_range(start,end).date)}
        agent = Agent(model='test-model', api_key='unit-test', base_url='https://api.deepseek.com')
        with patch.object(replay, 'context_provider', return_value=provider), \
                patch('market_signal.research_service.security_identity', return_value={'name':'test','kind':'stock'}), \
                patch.object(replay, 'macro_at', return_value=(None,None)), \
                patch.object(replay, 'load_agent', return_value=agent), \
                patch.object(replay, 'chat_json', side_effect=chat), \
                patch.object(replay, 'read_resource', side_effect=store), \
                patch.object(replay, 'committed_resource', return_value=(123,NOW,{})):
            with self.assertRaises(ResourceUnavailable):replay.publish(spec)
            result = replay.publish(spec)
        self.assertEqual(calls, 8)  # Six committed days, one failed call, one resumed day.
        self.assertEqual(len(result['points']), 7)
        self.assertEqual(provider.daily_closes.call_count, 3)


class RatingScheduleTests(TestCase):
    def test_independent_clock_obeys_holidays_dst_and_early_close(self):
        cases = [('2026-11-25T08:30-05:00','pre'), ('2026-11-26T16:30-05:00',None),
                 ('2026-11-27T13:15-05:00','close'), ('2026-07-06T08:30-04:00','pre')]
        for stamp, expected in cases:
            with self.subTest(stamp=stamp), patch.object(jobs, 'enqueue') as enqueue:
                schedule.tick(datetime.fromisoformat(stamp))
                if expected:enqueue.assert_called_once_with(slot=expected)
                else:enqueue.assert_not_called()

    def test_missed_window_is_visible_and_not_backdated(self):
        connection = MagicMock()
        connection.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        with patch.object(schedule, 'connect_from_env', return_value=connection), \
                patch.object(jobs, 'market_day', return_value=None), \
                patch.object(jobs, 'board', return_value=MagicMock(worker_online=True,analysis=None)), patch.object(jobs, 'enqueue') as enqueue:
            result = schedule.status(NOW)
        self.assertEqual([window.status for window in result.windows], ['missed','waiting'])
        self.assertEqual(result.next_run_at, datetime(2026,12,2,21,15,tzinfo=timezone.utc))
        enqueue.assert_not_called()

    def test_late_startup_requests_one_current_query_and_dispatches_the_same_job(self):
        from market_signal import manual_analysis
        pending=job(scope='market',symbol=ratings.MARKET)
        with patch.object(jobs,'enqueue',return_value=pending) as enqueue, \
                patch.object(manual_analysis,'request_dispatch') as dispatch:
            self.assertEqual(schedule.tick(NOW),pending)
        enqueue.assert_called_once_with(daily=True)
        dispatch.assert_called_once_with(pending.id)
        self.assertEqual(pending.slot,'query')

    def test_daily_catchup_respects_sessions_and_the_close_boundary(self):
        from market_signal import manual_analysis
        for stamp in ('2026-12-02T08:29-05:00','2026-12-02T16:00-05:00',
                      '2026-11-27T13:00-05:00','2026-11-28T10:00-05:00'):
            with self.subTest(stamp=stamp),patch.object(jobs,'enqueue') as enqueue:
                self.assertIsNone(schedule.tick(datetime.fromisoformat(stamp)))
                enqueue.assert_not_called()
        for stamp in ('2026-07-06T09:30-04:00','2026-11-27T12:59-05:00'):
            with self.subTest(stamp=stamp),patch.object(jobs,'enqueue',return_value=job()) as enqueue, \
                    patch.object(manual_analysis,'request_dispatch'):
                schedule.tick(datetime.fromisoformat(stamp))
                enqueue.assert_called_once_with(daily=True)

    def test_manual_daily_trigger_uses_the_same_admission_and_protects_close(self):
        from market_signal import manual_analysis
        day=job(scope='market',symbol=ratings.MARKET)
        client=TestClient(app)
        with patch.object(jobs,'enqueue',return_value=day) as enqueue, \
                patch.object(manual_analysis,'request_dispatch') as dispatch:
            self.assertEqual(schedule.tick(datetime.fromisoformat('2026-12-02T07:25-05:00'),manual=True),day)
            enqueue.assert_called_once_with(daily=True,retry_failed=True)
            dispatch.assert_called_once_with(day.id)
        for hour in ('08:45','16:15'):
            with patch.object(jobs,'enqueue',return_value=day) as enqueue:
                schedule.tick(datetime.fromisoformat('2026-12-02T'+hour+'-05:00'),manual=True)
                enqueue.assert_called_once_with(slot='pre' if hour=='08:45' else 'close')
        with patch.object(schedule,'tick',return_value=day) as tick:
            response=client.post('/v1/ratings?daily=true')
        self.assertEqual(response.status_code,202)
        self.assertEqual(response.json()['id'],day.id)
        tick.assert_called_once_with(manual=True)
        with patch.object(jobs,'market_day',return_value=None),patch.object(jobs,'enqueue') as enqueue:
            with self.assertRaises(jobs.JobWindowExpired):
                schedule.tick(datetime.fromisoformat('2026-12-02T16:05-05:00'),manual=True)
            enqueue.assert_not_called()

    def test_saved_day_research_exposes_its_actual_publication_without_another_dispatch(self):
        from market_signal import manual_analysis
        saved=job(scope='market',symbol=ratings.MARKET,status='succeeded',progress=100,
                  result_key='rating/fixture',result_revision=8083)
        with patch.object(jobs,'enqueue',return_value=saved),patch.object(manual_analysis,'request_dispatch') as dispatch:
            self.assertEqual(schedule.tick(NOW),saved)
        dispatch.assert_not_called()
        connection=MagicMock()
        connection.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value=[]
        publication=datetime(2026,12,2,14,58,21,tzinfo=timezone.utc)
        with patch.object(schedule,'connect_from_env',return_value=connection), \
                patch.object(jobs,'board',return_value=MagicMock(worker_online=True,analysis=None)), \
                patch.object(jobs,'market_day',return_value={'job_id':saved.id,'slot':'query','status':'succeeded',
                    'result_revision':8083,'rating_published_at':publication}),patch.object(jobs,'enqueue') as enqueue:
            result=schedule.status(NOW)
        self.assertEqual(result.day_research.result_revision,8083)
        self.assertEqual(result.day_research.rating_published_at,publication)
        self.assertEqual(result.windows[0].status,'missed')
        enqueue.assert_not_called()

