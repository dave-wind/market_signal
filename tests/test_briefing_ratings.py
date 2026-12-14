from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch
from market_signal import (
    briefing_ratings as br,
    sector_digest as digest,
    feishu_push as push,
    sector_schedule as schedule,
)
from market_signal.resource_store import ResourceUnavailable
from test_sector_briefings import fixture

NOW = datetime(2026, 12, 14, 18, tzinfo=timezone.utc)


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
        def job(rev, period):
            return NS(
                status='succeeded',
                task=NS(day=NOW.date(), period=period),
                result_revision=rev,
                finished_at=NOW - timedelta(minutes=10),
            )

        jobs = [job(5, 'alert'), job(4, 'close'), job(3, 'late'), job(2, 'mid'), job(1, 'pre')]

        def receipt(rev):
            return NS(
                status='uncertain' if rev == 3 else 'sent',
                at=NOW + timedelta(minutes=1 if rev == 2 else -1),
            )

        with (
            patch.object(schedule, 'recent', return_value=jobs),
            patch.object(push, 'receipt', side_effect=receipt),
            patch.object(digest, 'read', return_value=(1, sample('pre'))) as read,
        ):
            label, baseline = br._last_delivery('close', NOW)
            read.assert_called_once_with(1)
            self.assertIn('#1', label)
            self.assertEqual(baseline['XLE.US'].revision, 2)
            old = sample('pre')
            old.snapshot.rating_changes.model_version = 'other'
            read.return_value = (1, old)
            self.assertIsNone(br._last_delivery('close', NOW))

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
