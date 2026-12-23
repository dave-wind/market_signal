"""Synthetic, deterministic public observations. No broker or model calls."""

from datetime import date, datetime, timedelta, UTC
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from market_signal.api import app
from market_signal import (
    sector_discovery as sd,
    sector_tracking as tracking,
    turning_monitor,
    watchlist,
    ratings,
    feishu_research,
    briefing_ratings,
)
from market_signal.resource_store import ResourceNotFound, ResourceUnavailable

DAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 23, 14, tzinfo=UTC)
CAL = ratings.calendar()
DAYS = list(CAL.sessions_in_range(CAL.session_offset(DAY, -20), DAY).date)


def check(values):
    return NS(
        source_gaps=[],
        findings=[],
        pairs={k: (v, v) for k, v in zip(DAYS, values)},
        blocked_days=[],
        blocked_edges=[],
        rejected={},
    )


def sample():
    prices = NS(
        sessions=DAYS,
        through=DAY,
        checks={
            'SPY.US': check([100 + i * 0.1 for i in range(21)]),
            'XLC.US': check([100 + i * 0.6 for i in range(21)]),
            'A.US': check([100 + i * 0.8 for i in range(21)]),
            'B.US': check([100 + i * 2 for i in range(21)]),
            'C.US': check([100 + i * 0.2 for i in range(21)]),
        },
    )
    basket = sd.Basket(
        report_date=DAY,
        source='test',
        disclosed=3,
        names={s: s for s in ('A.US', 'B.US', 'C.US')},
        weights={'A.US': 0.3, 'B.US': 0.2, 'C.US': 0.1},
    )
    opinions = sd.rating_runs([('XLC.US', d, i, 4, NOW) for i, d in enumerate(DAYS[-3:])], DAYS)
    return prices, {'XLC.US': basket}, opinions


def rows():
    with patch.object(sd.research_v4, 'sectors', return_value={'XLC.US': '通信服务'}):
        return sd.analyse(*sample(), DAY, {})


class DiscoveryTests(TestCase):
    def test_disclosed_equities_only_future_and_truncated_data_rejected(self):
        group = dict(
            asset_type=1,
            report_date='20261218',
            lists=[
                dict(
                    symbol='META.US',
                    position_ratio='0.2',
                    name='Meta',
                    holding_detail={'holding_type': 'E'},
                ),
                dict(symbol='A.US', holding_detail=None),
                dict(symbol='QQQ.US', holding_detail={'holding_type': 'F'}),
                dict(symbol='123.HK', holding_detail={'holding_type': 'E'}),
            ],
        )
        basket = sd.disclosure({'info': [group]}, DAY)
        self.assertEqual(basket.names, {'META.US': 'Meta'})
        self.assertEqual(basket.disclosed, 4)
        for data in (
            dict(info=[group], _truncated=True),
            dict(info=[dict(group, report_date='20270101')]),
            {},
        ):
            with self.assertRaises(ValueError):
                sd.disclosure(data, DAY)

    def test_streak_skips_weekends_not_missing_days_and_same_day_duplicates(self):
        raw = [('XLC.US', d, i, 4, NOW) for i, d in enumerate(DAYS[-6:])]
        raw.insert(-1, raw[-1])
        self.assertEqual(sd.rating_runs(raw, DAYS)['XLC.US']['streak'], 6)
        del raw[4]
        self.assertEqual(sd.rating_runs(raw, DAYS)['XLC.US']['streak'], 1)
        raw[-2] = ('XLC.US', DAY, 9, 3, NOW)
        self.assertTrue(sd.rating_runs(raw, DAYS)['XLC.US']['upgraded'])
        self.assertEqual(sd.rating_runs(raw, DAYS)['XLC.US']['streak'], 1)

    def test_strength_requires_absolute_and_relative_returns_plus_coverage(self):
        row = rows()[0]
        self.assertEqual(sd.strongest([row]), ['XLC.US'])
        self.assertEqual(row['leaders'], ['A.US'])  # B rallied more, but A represents more of the ETF.
        self.assertEqual(row['path'][-1], row['metrics']['vs20'])
        self.assertEqual(row['state'], 'confirmed')
        for k in ('r5', 'r20', 'gap', 'vs5', 'vs20'):
            self.assertEqual(sd.strongest([dict(row, metrics={**row['metrics'], k: -1})]), [])
        self.assertEqual(sd.strongest([dict(row, broad=False)]), [])
        variants = [dict(row, symbol=str(i), metrics=dict(row['metrics'], vs20=i)) for i in range(5)]
        self.assertEqual(sd.strongest(variants), ['4', '3', '2'])

    def test_bad_price_local_and_missing_is_never_zero(self):
        q, g, op = sample()
        q.checks['A.US'].blocked_edges = [DAY]
        with patch.object(
            sd.research_v4, 'sectors', return_value={'XLC.US': '通信服务', 'XLV.US': '医疗'}
        ):
            row, missing = sd.analyse(q, g, op, DAY, {})
            self.assertEqual(row['covered'], 2)
            self.assertEqual(row['missing'], ['A.US'])
            self.assertEqual(missing['state'], 'missing')
            self.assertEqual(sd.strongest([row, missing]), [])
            q.checks['SPY.US'].blocked_days = [DAY]
            with self.assertRaises(ResourceUnavailable):
                sd.analyse(q, g, op, DAY, {})

    def test_reclaim_requires_real_cross_and_outperformance(self):
        p = [100.0] * 19 + [98.0, 101.0]
        self.assertTrue(sd.reclaimed(p, [100.0] * 21))
        self.assertFalse(sd.reclaimed(p, [100.0] * 20 + [106.0]))
        self.assertFalse(sd.reclaimed([100.0] * 19 + [101.0, 102.0], [100.0] * 21))
        self.assertEqual(sd.classify(sd.metrics(p, [100.0] * 21, [100.0] * 21), False, True), 'turn')

    def test_intraday_only_new_signal_and_no_lookahead(self):
        data = rows()
        self.assertIsNone(sd.priority(data, NOW, mid=True))
        data[0]['signal'] = {'turn': True}
        self.assertEqual(sd.priority(data, NOW, mid=True), data[0])
        w = NS(end=NOW - timedelta(minutes=18), evaluated_at=NOW - timedelta(minutes=17))
        with patch.object(sd.turning_monitor, 'query_windows', return_value=[(1, NOW, w)]):
            self.assertEqual(sd.live_turns(NOW, DAY), ({}, None))
        w.end = NOW
        w.evaluated_at = NOW
        with patch.object(
            sd.turning_monitor, 'query_windows', return_value=[(1, NOW + timedelta(seconds=1), w)]
        ):
            self.assertEqual(sd.live_turns(NOW, DAY), ({}, None))

    def test_dave_and_briefing_never_replace_regular_quotes_or_pinned_history(self):
        data = rows()
        view = dict(through=str(DAY), top=['XLC.US'], revisions={'prices': 10}, rows=data)
        for q in ['板块前三', '通信服务代表股', '板块验证', '哪些行业出现强势股']:
            self.assertTrue(sd.requested(q))
        for q in ['盘中哪个板块最强', '去年板块前三', '12月1号板块前三', '#123 板块前三', '夜盘板块前三']:
            self.assertFalse(sd.requested(q))
        with patch.object(sd, 'board', return_value=view), patch.object(ratings, 'saved_rating') as load:
            self.assertIn('通信服务', str(feishu_research.answer('板块前三')))
            self.assertIn('A', str(feishu_research.answer('通信服务代表股')))
            self.assertIsNone(sd.brief_focus('mid', NOW))
            self.assertIsNone(sd.brief_focus('late', NOW))
            item = sd.brief_focus('pre', NOW)
            self.assertIn('通信服务', item['title'])
            load.assert_not_called()
        panel = briefing_ratings.Panel(
            model_version='test', baseline='前收盘', rows=[], gaps=[], trend=[], discovery=item
        )
        sn = NS(rating_changes=panel, period='pre', cutoff=NOW)
        self.assertIn('盘前重点', str(briefing_ratings.trend_sections(sn)))

    def test_reading_view_does_not_trigger_collection_or_admission(self):
        with (
            patch.object(sd, 'board', return_value={'top': []}),
            patch.object(tracking, 'tick') as tick,
            patch.object(sd, 'refresh_inputs') as refresh,
        ):
            self.assertEqual(TestClient(app).get('/v1/research/sector-discovery').json()['top'], [])
            tick.assert_not_called()
            refresh.assert_not_called()


class TrackingTests(TestCase):
    def test_after_close_entry_and_waiting_labels(self):
        self.assertEqual(tracking.first_entry(NOW, NOW), date(2026, 12, 23))
        close = CAL.session_close(DAY).to_pydatetime()
        self.assertEqual(tracking.first_entry(close, close), date(2026, 12, 23))

        def check(key, model):
            day = date.fromisoformat(key.split('/')[-1])
            return (
                1,
                CAL.session_close(day).to_pydatetime() + timedelta(minutes=20),
                {'day': str(day), 'reclaim': False},
            )

        with patch.object(tracking, 'committed_resource', side_effect=check):
            self.assertEqual(tracking._waiting(1, DAYS[0], DAY, NOW), ('no_trigger', None))
        with patch.object(tracking, 'committed_resource', side_effect=ResourceNotFound()):
            self.assertEqual(tracking._waiting(1, DAYS[0], DAY, NOW), ('missing', None))

    def test_sector_stock_and_timing_are_separate(self):
        q, _, _ = sample()
        p = NS(symbol='C.US', sector='XLC.US')
        data = tracking.outcomes(q, p, DAYS[0], DAY, 'no_trigger', None)
        self.assertGreater(data['sector_excess'], 0)
        self.assertLess(data['stock_excess'], 0)
        self.assertTrue(data['missed_rise'])
        self.assertEqual(data['wait_gain'], -4.0)
        unknown = tracking.outcomes(q, p, DAYS[0], DAY, 'missing', None)
        self.assertIsNone(unknown['wait_gain'])
        actual = tracking.outcomes(q, p, DAYS[0], DAY, 'triggered', DAYS[10])
        self.assertAlmostEqual(actual['wait_pct'], 100 * (104 / 102 - 1), places=4)
        q.checks['C.US'].blocked_edges = [DAYS[8]]
        self.assertIsNone(tracking.outcomes(q, p, DAYS[0], DAY, 'no_trigger', None))

    def test_stock_selection_is_conservative_and_respects_caps(self):
        r = rows()[0]
        v = {'through': str(DAY), 'top': ['XLC.US']}
        with (
            patch(
                'market_signal.research_service.security_identity', return_value={'kind': 'unverified'}
            ) as identify,
            patch.object(tracking, 'read_resource') as save,
        ):
            tracking.record(v, r, [])
            identify.assert_called_once()
            for candidate in [
                dict(r, state='price'),
                dict(r, rating=dict(r['rating'], streak=1)),
                dict(r, leaders=[]),
            ]:
                tracking.record(v, candidate, [])
            tracking.record(v, r, [(1, NS(symbol='B.US', sector='XLC.US'))])
            tracking.record(v, r, [None] * 3)
            identify.assert_called_once()
            save.assert_not_called()

    def test_manual_exclusions_and_original_cohorts_survive_discovery(self):
        follow = watchlist.Followed(symbol='META.US', name='Meta', sector='XLC.US', automatic_until=DAY)
        plan = turning_monitor.plan()
        old = plan.model_dump_json()
        with (
            patch.object(watchlist, 'representatives', return_value=[follow]),
            patch.object(watchlist, 'connect_from_env') as db,
        ):
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value = []
            self.assertEqual(watchlist.list_followed(), [follow])
            self.assertEqual(turning_monitor.extra_groups(plan)['META.US'].proxy, 'XLC.US')
            cur.fetchall.return_value = [('META.US', 'Meta', 0, 1)]
            self.assertEqual(watchlist.list_followed(), [])
            cur.fetchall.return_value = [('META.US', 'Meta', 1, 0)]
            self.assertEqual(watchlist.list_followed()[0].automatic_until, None)
            self.assertEqual(len(watchlist.list_followed()), 1)
        self.assertEqual(plan.model_dump_json(), old)

    def test_published_rank_uses_actual_entry_and_equal_weight_universe(self):
        q, _, _ = sample()
        q.checks['XLK.US'] = check([100 - i * 0.2 for i in range(21)])
        q.generated_at = NOW
        raw = dict(
            through=str(DAYS[0]),
            observed_at=CAL.session_open(DAYS[0]).to_pydatetime().isoformat(),
            top=['XLC.US'],
            universe=['XLK.US', 'XLC.US'],
            model_version=ratings.VERSION,
            inputs={},
            pins={},
        )
        stored = CAL.session_open(DAYS[0]).to_pydatetime().replace(tzinfo=None)
        with (
            patch.object(tracking, '_archives', return_value=[(18, 'rank', stored)]),
            patch.object(tracking, 'committed_resource', return_value=(18, None, raw)),
            patch.object(tracking, 'read_board', return_value=(55, None, q)) as prices,
            patch.object(tracking.Board, 'model_validate', return_value=q),
        ):
            pending = tracking.rank_score(NOW, DAYS[-2])
            self.assertEqual(pending['pending'], 1)
            prices.assert_not_called()
            observed = tracking.rank_score(NOW, DAY)
            self.assertEqual((observed['days'], observed['positive'], observed['total']), (1, 1, 1))
            self.assertAlmostEqual(observed['excess_all'], 8.0)
            self.assertAlmostEqual(observed['records'][0]['excess_spy']['XLC.US'], 10.0)
            q.checks['XLK.US'].blocked_days = [DAYS[1]]
            missing = tracking.rank_score(NOW, DAY)
            self.assertEqual((missing['missing'], missing['total']), (1, 0))

    def test_wait_never_uses_the_signal_close_as_the_entry(self):
        stamp = CAL.session_close(DAYS[0]).to_pydatetime()
        row = {'day': str(DAYS[0]), 'reclaim': True}
        with patch.object(
            tracking, 'committed_resource', return_value=(7, stamp + timedelta(minutes=22), row)
        ) as stored:
            self.assertEqual(tracking._waiting(1, DAYS[0], DAY, NOW), ('triggered', DAYS[1]))
            stored.return_value = (7, CAL.session_close(DAYS[1]).to_pydatetime(), row)
            self.assertEqual(tracking._waiting(1, DAYS[0], DAY, NOW), ('missing', None))

    def test_disclosure_weight_and_grade_conflict_do_not_override_price_safety(self):
        q, g, op = sample()
        op['A.US'] = {'grade': 2, 'day': str(DAY)}
        with patch.object(sd.research_v4, 'sectors', return_value={'XLC.US': '通信服务'}):
            self.assertEqual(sd.analyse(q, g, op, DAY, {})[0]['leaders'], ['B.US'])
            op['XLC.US']['day'] = str(DAYS[-3])
            self.assertEqual(sd.analyse(q, g, op, DAY, {})[0]['state'], 'price')
