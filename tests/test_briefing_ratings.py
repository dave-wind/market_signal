import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from test_sector_briefings import fixture

from market_signal import briefing_ratings as br
from market_signal import feishu_push as push
from market_signal import sector_digest as digest
from market_signal import sector_schedule as schedule
from market_signal.resource_store import ResourceUnavailable

NOW = datetime(2026, 12, 14, 18, tzinfo=UTC)


def mark(rev, grade):
    return br.Mark(revision=rev, grade=grade, available_at=NOW - timedelta(minutes=1))


def panel():
    def row(symbol, group, before, current):
        return br.Change(symbol=symbol, name=symbol, group=group, previous=before, current=current)

    return br.Panel(
        model_version=br.ratings.VERSION,
        baseline='早盘 #20',
        gaps=[],
        rows=[
            row('XLV.US', 'sector', mark(1, 3), mark(1, 3)),
            row('XLE.US', 'sector', mark(1, 4), mark(2, 2)),
            row('AAPL.US', 'stock', mark(1, 2), mark(3, 3)),
            row('NVDA.US', 'stock', None, mark(3, 5)),
            row('TSLA.US', 'stock', mark(2, 3), mark(3, 3)),
            row('KO.US', 'stock', mark(2, 3), mark(4, None)),
            row('WMT.US', 'stock', None, None),
        ],
    )


def sample(period):
    report = fixture()
    report.snapshot.period = period
    report.snapshot.cutoff = NOW
    report.snapshot.industries = {'XLV.US': {'pct': 0.25}, 'XLE.US': {'pct': -1.13}}
    report.snapshot.rating_changes = panel()
    return report


class ScheduledRatingsTests(TestCase):
    def test_four_periods_sort_moves_and_keep_market_context(self):
        for period in br.PERIODS:
            report = sample(period)
            original = report.model_dump_json()
            payload = push.card(report, 99)
            self.assertEqual(original, report.model_dump_json())
            elements = payload['card']['elements']
            sector, stocks = [e for e in elements if e['tag'] == 'table']
            self.assertEqual(sector['rows'][0]['grade'], '4 → 2')
            self.assertEqual(sector['rows'][0]['move'][0]['color'], 'red')
            self.assertEqual(sector['rows'][1]['move'], '沿用')
            self.assertEqual(stocks['rows'][0]['move'][0]['color'], 'green')
            self.assertEqual(stocks['rows'][0]['grade'], '2 → 3')
            self.assertEqual(
                [r['move'] for r in stocks['rows'][1:]], ['持平', '资料不足', '无对照', '无记录']
            )
            self.assertIn('降2档', str(elements))
            self.assertIn('可比 2/5', str(elements))
            self.assertIn('SPY', str(elements))
            self.assertIn('风险', str(elements))
            self.assertNotIn('img_key', str(elements))
            restored = digest.Report.model_validate_json(original)
            self.assertEqual(payload, push.card(restored, 99))

    def test_legacy_manual_weekly_and_alert_stay_unchanged(self):
        for period in ('manual', 'weekly', 'alert'):
            self.assertIsNone(br.freeze(period, NOW, {}))
            self.assertNotIn(
                'table', [e['tag'] for e in push.card(sample(period), 80)['card']['elements']]
            )
        legacy = fixture()
        legacy.snapshot.period = 'pre'
        self.assertNotIn('table', [e['tag'] for e in push.card(legacy, 80)['card']['elements']])

    def test_pre_uses_previous_trading_close_and_local_list(self):
        with (
            patch.object(
                br.watchlist, 'list_followed', return_value=[NS(symbol='NVDA.US', name='英伟达')]
            ),
            patch.object(br, 'history', return_value=[]),
            patch.object(
                br, '_marks', side_effect=[{'NVDA.US': mark(5, 4)}, {'NVDA.US': mark(2, 2)}]
            ) as load,
        ):
            saved = br.freeze('pre', NOW, {'XLV.US': {'name': '医疗'}})
            self.assertEqual(load.call_args.args[2].isoformat(), '2026-12-11')
            self.assertEqual([r.symbol for r in saved.rows], ['XLV.US', 'NVDA.US'])
            self.assertEqual(saved.rows[-1].delta, 2)
            self.assertTrue(all(call.args[1] == NOW for call in load.call_args_list))

    def test_only_confirmed_same_day_earlier_period_is_baseline(self):
        def receipt(rev, at, status='sent', channel='webhook'):
            data = push.Delivery(revision=rev, status=status, at=at, attempt=1, detail='test',
                                 payload_hash='test', channel=channel)
            return rev, at, data.model_dump(mode='json')

        sent = NOW - timedelta(minutes=1)
        records = {
            1: receipt(1, sent, channel='app'),  # earlier job delivered last
            2: receipt(2, sent - timedelta(minutes=1)),
            3: receipt(3, NOW, 'uncertain'),
            4: receipt(4, NOW + timedelta(microseconds=1)),
            5: receipt(5, NOW - timedelta(days=1)),
            6: receipt(6, NOW, 'sending'),
            7: receipt(7, NOW, 'rejected'),
            8: receipt(8, NOW, 'retry_wait'),
            9: receipt(10, NOW),  # receipt for another report
        }
        stored = {push.PREFIX + str(rid): row for rid, row in records.items()}
        candidates = [(k, 'late') for k in range(12, 2, -1)] + [(2, 'mid'), (1, 'pre')]
        reports = {k: sample(period) for k, period in candidates}
        for r in reports.values():
            r.snapshot.cutoff = NOW - timedelta(minutes=5)

        with (
            patch.object(schedule.jobs, 'database') as db,
            patch.object(schedule, 'resources_at', return_value=stored) as receipts,
            patch.object(digest, 'read', side_effect=lambda rid: (rid, reports[rid])) as read,
        ):
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value = candidates
            label, baseline = br._last_delivery('close', NOW)
            self.assertEqual(cur.execute.call_args.args[1][-2:], ('2026-12-14', ('pre', 'mid', 'late')))
            self.assertEqual(receipts.call_args.args[1:], (push.Delivery, NOW))
            read.assert_called_once_with(1)
            self.assertIn('#1', label)
            self.assertEqual(baseline['XLE.US'].revision, 2)
            reports[1].snapshot.rating_changes.model_version = 'other'
            self.assertIn('#2', br._last_delivery('close', NOW)[0])
            reports[2].snapshot.rating_changes.rows = []
            self.assertIsNone(br._last_delivery('close', NOW))

    def test_card_uses_last_delivery_after_busy_intraday_queue(self):
        delivered = sample('mid')
        delivered.snapshot.cutoff = NOW - timedelta(minutes=1)
        delivered.snapshot.rating_changes.rows[1].current = mark(40, 4)
        with (
            patch.object(schedule, 'recent', side_effect=AssertionError('truncated job list')),
            patch.object(schedule, 'sent_briefings', return_value=[(NOW, 50, 'mid')]) as sent,
            patch.object(digest, 'read', return_value=(50, delivered)),
            patch.object(br.watchlist, 'list_followed', return_value=[]),
            patch.object(br, 'history', return_value=[]),
            patch.object(br, '_marks', side_effect=[{'XLE.US': mark(60, 3)}, {'XLE.US': mark(20, 2)}]) as marks,
        ):
            p = br.freeze('late', NOW, {'XLE.US': {'name': '能源'}})
            sent.assert_called_once_with(('pre', 'mid'), NOW)
            marks.assert_called_once()
            self.assertEqual((p.baseline, p.rows[0].delta), ('盘中追踪 #50', -1))
            current = sample('late')
            current.snapshot.rating_changes = p
            text = str(push.card(current, 60))
            self.assertIn('↓ 1 项下调', text)
            self.assertIn('4→3', text)

    def test_no_sent_card_falls_back_to_previous_close_across_ny_midnight(self):
        # UTC Tuesday is still Monday in New York. Earlier NY-day reports cannot carry over.
        at = datetime(2026, 12, 15, 1, tzinfo=UTC)
        with (
            patch.object(schedule, 'sent_briefings', return_value=[]),
            patch.object(br.watchlist, 'list_followed', return_value=[]),
            patch.object(br, 'history', return_value=[]),
            patch.object(br, '_marks', side_effect=[{'XLE.US': mark(3, 3)}, {'XLE.US': mark(2, 2)}]),
        ):
            p = br.freeze('close', at, {'XLE.US': {'name': '能源'}})
        self.assertEqual(p.baseline, '2026-12-11 正式收盘版')
        self.assertEqual(p.rows[0].delta, 1)

    def test_missing_index_and_large_lists_do_not_break_delivery(self):
        with (
            patch.object(br.watchlist, 'list_followed', return_value=[]),
            patch.object(br, '_marks', side_effect=ResourceUnavailable()),
        ):
            info = br.freeze('mid', NOW, {'XLE.US': {'name': '能源'}})
            self.assertFalse(info.rows)
            self.assertTrue(info.gaps)
        report = sample('mid')
        report.snapshot.rating_changes.rows.extend([panel().rows[2]] * 170)
        card = push.card(report, 88)
        self.assertLess(
            len(json.dumps(card, ensure_ascii=False, separators=(',', ':')).encode()), push.MAX_BYTES
        )
        self.assertIn('未展开', str(card))

    def test_trends_for_all_four_periods_are_frozen_and_bounded(self):
        for period in br.PERIODS:
            report = sample(period)
            p = report.snapshot.rating_changes
            p.rows[1].current = mark(3, 2)
            p.trend = [
                br.Edition(
                    revision=i,
                    available_at=NOW - timedelta(minutes=4 - i),
                    slot=period,
                    grades={
                        'XLE.US': 4 if i == 1 else 2,
                        'AAPL.US': 3 if i == 3 else 2,
                        'NVDA.US': 4 if i == 1 else None if i == 2 else 5,
                        'TSLA.US': 3,
                        'XLV.US': 3,
                    },
                )
                for i in [1, 2, 3]
            ]
            frozen = report.model_dump_json()
            payload = push.card(report, 99)
            self.assertEqual(frozen, report.model_dump_json())
            self.assertEqual(payload, push.card(digest.Report.model_validate_json(frozen), 99))
            elements = payload['card']['elements']
            charts = [e['chart_spec'] for e in elements if e['tag'] == 'chart']
            self.assertFalse(any(e['tag'] in ('img', 'table') for e in elements))
            self.assertEqual(len(charts), 2)
            self.assertIn('↑ 1 项上调', str(elements))
            self.assertIn('↓ 1 项下调', str(elements))
            self.assertNotIn('暂未入库', str(elements))
            for spec, expected in zip(charts, [[4, 2, 2], [2, 2, 3]]):
                self.assertEqual(spec['line']['style']['curveType'], 'stepAfter')
                self.assertEqual([x['档位'] for x in spec['data']['values']], expected)
                self.assertEqual(spec['data']['values'][-1]['发布'], '12/15\n01:59')
            with patch.object(
                push,
                'MAX_BYTES',
                len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()) - 50,
            ):
                small = push.card(report, 99)
                self.assertLess(
                    len(json.dumps(small, ensure_ascii=False, separators=(',', ':')).encode()),
                    push.MAX_BYTES,
                )
                self.assertIn('↑ 1 项上调', str(small))
            p.trend = []
            plain = br.sections(report.snapshot)
            self.assertEqual('暂未入库' in str(plain), period in ('pre', 'close'))
            self.assertNotIn('chart', [e['tag'] for e in plain])
            self.assertIn('资料不足', str(plain))

    def test_trend_ignores_future_and_stale_publications(self):
        report = sample('close')
        p = report.snapshot.rating_changes
        p.trend = [
            br.Edition(
                revision=i,
                available_at=NOW + timedelta(minutes=i - 2),
                slot='close' if i == 3 else 'pre',
                grades={'XLE.US': 4 if i == 1 else 2, 'AAPL.US': i},
            )
            for i in [1, 2, 3]
        ]
        sections = br.sections(report.snapshot)
        self.assertIn('收盘评级暂未入库', str(sections))
        (graph,) = [e for e in sections if e['tag'] == 'chart']
        self.assertEqual([x['档位'] for x in graph['chart_spec']['data']['values']], [4, 2])
        self.assertNotIn('AAPL', str(graph))

    def test_scheduled_wait_is_nonblocking_and_expires_without_moving_deadline(self):
        end = NOW + timedelta(minutes=50)
        for period in br.PERIODS:
            with (
                patch.object(schedule.news, 'due', return_value=(period, NOW, end)),
                patch.object(br, 'edition_ready', return_value=False) as ready,
                patch.object(schedule, 'make', return_value='task') as make,
                patch.object(schedule, 'enqueue', return_value='queued') as enqueue,
            ):
                cfg = NS(auto_push=True)
                if period in ('pre', 'close'):
                    self.assertIsNone(schedule.admit_time(cfg, NOW))
                    enqueue.assert_not_called()
                    ready.return_value = True
                    self.assertEqual(schedule.admit_time(cfg, NOW + timedelta(seconds=91)), 'queued')
                    ready.side_effect = ResourceUnavailable()
                    self.assertIsNone(schedule.admit_time(cfg, NOW + timedelta(minutes=5)))
                else:
                    self.assertEqual(schedule.admit_time(cfg, NOW), 'queued')
                    ready.assert_not_called()
                self.assertEqual(schedule.admit_time(cfg, NOW + timedelta(minutes=6)), 'queued')
                self.assertEqual(make.call_args.args[2:4], (NOW.isoformat(), end))
