from datetime import date, datetime, timedelta
from unittest import TestCase
from market_signal import session_board as board, equity_sessions as hours, ratings
from market_signal.market_context import load_settings


def local(when):
    return datetime.fromisoformat(when).replace(tzinfo=board.BJ)


class BeijingSessionTests(TestCase):
    def test_china_clock_across_ny_midnight_dst_and_half_day(self):
        for when, day, phase in [
            ('2026-12-14T09:18', '2026-12-14', 'overnight'),
            ('2026-12-14T16:59', '2026-12-14', 'overnight'),
            ('2026-12-14T17:00', '2026-12-14', 'pre'),
            ('2026-12-14T22:30', '2026-12-14', 'regular'),
            ('2026-12-15T00:01', '2026-12-14', 'regular'),
            ('2026-12-15T05:00', '2026-12-14', 'post'),
            ('2026-12-15T08:59', '2026-12-14', 'post'),
            ('2026-12-15T09:00', '2026-12-15', 'overnight'),
            ('2027-03-15T08:00', '2027-03-15', 'overnight'),
            ('2027-03-15T16:00', '2027-03-15', 'pre'),
            ('2027-03-15T21:30', '2027-03-15', 'regular'),
            ('2027-03-16T04:00', '2027-03-15', 'post'),
            ('2026-12-25T02:00', '2026-12-24', 'post'),
            ('2026-12-25T06:00', '2026-12-24', None),
            ('2026-12-19T12:00', '2026-12-18', None),
        ]:
            with self.subTest(when=when):
                d = board.clock(local(when))
                self.assertEqual((d['trade_day'], d['active']), (day, phase))
        self.assertIsNone(hours.session(local('2026-12-14T09:18')))
        self.assertIsNone(ratings.scheduled_slot(local('2026-12-14T09:18')))
        self.assertEqual(
            board.clock(local('2026-12-14T09:18'))['updates'],
            dict(pre='2026-12-14T21:30:00+08:00', close='2026-12-15T05:15:00+08:00'),
        )
        self.assertEqual(
            board.clock(local('2026-12-25T03:00'))['updates']['close'], '2026-12-25T02:15:00+08:00'
        )

    def test_no_wrong_day_or_wrong_phase_fallback_and_expiration(self):
        day = date(2026, 12, 14)
        now = local('2026-12-14T10:00')

        def row(s, age, p):
            pt = dict(as_of=(now - timedelta(seconds=age)).isoformat(), last_price=p, prev_close=100)
            return dict(symbol=s, overnight=pt, pre_market=pt, **pt)

        raw = [
            row('SPY.US', 3, 101),
            row('XLE.US', 2, 103),
            row('XLF.US', 78, 109),
            row('XLK.US', 220, 111),
            row('XLV.US', -2, 100),
            row('XLI.US', 86400, 100),
        ]
        cfg = load_settings()
        snap = board.sample(raw, day, 'overnight', now, cfg)
        self.assertEqual(len(snap.quotes), 4)
        self.assertEqual(board.sample(raw, day, 'pre', now, cfg).quotes, {})
        slot = board.clock(now)['slots'][0]
        sectors = {r['symbol']: r['symbol'] for r in raw[1:]}
        x = board.summarize(snap, slot, now, sectors, {}, cfg)
        self.assertEqual(x['leaders'], ['XLE.US'])
        self.assertEqual(x['quotes']['XLE.US']['relative_pp'], 2)
        self.assertIsNone(x['quotes']['XLK.US']['pct'])
        self.assertEqual(
            board.summarize(snap, slot, now + timedelta(minutes=10), sectors, {}, cfg)['covered'], 0
        )

    def test_closed_phase_is_dated_and_pending_data_cannot_leak(self):
        now = local('2026-12-14T18:30')
        end = local('2026-12-14T17:00')
        raw = [
            dict(symbol=s, overnight=dict(as_of=end.isoformat(), last_price=105, prev_close=100))
            for s in ['SPY.US', 'XLK.US']
        ]
        cfg = load_settings()
        sample = board.sample(raw, now.date(), 'overnight', now, cfg)
        result = board.summarize(sample, board.clock(now)['slots'][0], now, {'XLK.US': '科技'}, {}, cfg)
        self.assertEqual(result['covered'], 1)
        self.assertEqual(result['quotes']['SPY.US']['at'], end.isoformat())
        self.assertEqual(board.sample(raw, now.date(), 'post', now, cfg).quotes, {})
