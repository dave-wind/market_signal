from datetime import date, datetime, timedelta, timezone
from math import exp,sin
from unittest import TestCase
from unittest.mock import patch

from market_signal import macro_assessment as macro, market_state
from market_signal.market_context import NY


class MacroAssessmentTests(TestCase):
    def series(self):
        data=[]
        for i in range(14):
            day=date(2025,1,1)+timedelta(days=i*30)
            data.append({"period":str(day),"release_at":str(day)+"T13:30:00Z","actual_value":str(i%3),
                         "forecast_value":"0","previous_value":"0","unit":"Index"})
        return {"code":"30771942","name":"ISM","axis":"growth","raw":{"data":data}}

    def test_release_features_exclude_future_actuals_and_current_error_from_scale(self):
        spec=self.series()
        now=datetime(2026,2,1,tzinfo=timezone.utc)
        expected=macro.release_statistics(spec,now)
        self.assertEqual(expected.prior_surprise_samples,13)
        spec["raw"]["data"].append({"period":"2026-02-01","release_at":"2026-02-02T13:30:00Z",
                                     "actual_value":"9999","forecast_value":"0"})
        actual=macro.release_statistics(spec,now)
        self.assertEqual(expected,actual)
        self.assertEqual(expected.surprise_z,0.089)

    def test_rank_ties_are_midrank_and_percentile_cannot_exceed_100(self):
        spec=self.series()
        for r in spec["raw"]["data"]:
            r.update(actual_value="3.3",forecast_value="3.2")
        spec["raw"]["data"][-1].update(actual_value="3.2",forecast_value="3.1")
        result=macro.release_statistics(spec,datetime(2026,1,1,tzinfo=timezone.utc))
        self.assertEqual(result.surprise_percentile,50)

    def test_revision_choice_uses_latest_release_available_at_cutoff(self):
        raw={"data":[
            {"period":"2026-01-01","release_at":"2026-02-01T13:30:00Z","actual_value":"1"},
            {"period":"2026-01-01","release_at":"2026-03-01T13:30:00Z","actual_value":"2"}]}
        rows=macro.released_rows(raw,datetime(2026,2,15,tzinfo=timezone.utc))
        self.assertEqual([r["actual_value"] for r in rows],["1"])

    def test_partial_macro_data_allows_analysis_with_explicit_gaps(self):
        spec=self.series()
        archive=macro.ReleaseHistory(source="test",fetched_at="2026-01-01T00:00:00Z",series=[spec])
        result=macro.compile_assessment(archive,None,datetime(2026,1,1,tzinfo=timezone.utc))
        self.assertEqual(result.data_status,"partial")
        self.assertIsNone(result.market_state)
        self.assertIsNone(result.probability_up)
        self.assertTrue(result.gaps)

    def test_ism_has_eight_distinct_verified_series_and_price_axes(self):
        selected={code:axis for code,name,axis in macro.INDICATORS if code in macro.ISM_CODES}
        self.assertEqual(len(selected),8)
        self.assertEqual(selected['30771940'],'inflation')
        self.assertEqual(selected['30771981'],'inflation')
        self.assertEqual(selected['30772006'],'employment')

    def test_due_but_missing_actual_does_not_replace_last_observation_with_forecast(self):
        now=datetime(2026,12,3,15,20,tzinfo=timezone.utc)
        spec={'code':'30771978','name':'ISM 服务业 PMI','axis':'growth','raw':{'data':[
            {'period':'2026-10-01','release_at':'2026-11-04T15:00:00Z','actual_value':'54.5','forecast_value':'54.8','previous_value':'54.9'},
            {'period':'2026-11-01','release_at':'2026-12-03T15:00:00Z','actual_value':'','forecast_value':'54.5','previous_value':'54.5'}]}}
        result=macro.compile_assessment(macro.ReleaseHistory(source='test',fetched_at=now,series=[spec]),None,now)
        self.assertEqual(result.indicators[0].period,'2026-10-01')
        self.assertEqual(result.indicators[0].value,54.5)
        self.assertEqual(result.pending_releases[0].status,'awaiting_source_actual')
        self.assertEqual(result.pending_releases[0].period,'2026-11-01')
        self.assertTrue(any('旧期读数不代表本期' in gap for gap in result.gaps))

    def test_future_release_remains_pending_even_if_upstream_supplies_a_value(self):
        spec=self.series()
        spec['raw']['data'].append({'period':'2026-12-01','release_at':'2027-01-04T15:00:00Z',
                                   'actual_value':'999','forecast_value':'51','previous_value':'50'})
        item=macro.pending_release(spec,datetime(2026,12,3,tzinfo=timezone.utc))
        self.assertEqual(item.status,'awaiting_release')
        self.assertEqual(item.forecast,51)
        self.assertFalse(hasattr(item,'actual_value'))

    def test_ism_fifty_is_neutral_and_falling_prices_above_fifty_are_still_rising(self):
        now=datetime(2026,12,3,tzinfo=timezone.utc)
        def series(code,value,previous):
            return {'code':code,'name':'ISM test','axis':'growth','raw':{'data':[{
                'period':'2026-11-01','release_at':'2026-12-01T15:00:00Z',
                'actual_value':str(value),'previous_value':str(previous)}]}}
        rows=[macro.release_statistics(series('30771942',50,49),now),
              macro.release_statistics(series('30771940',70.2,75.2),now)]
        result=macro.conditions(rows)
        self.assertIn('持平',result['manufacturing'])
        self.assertNotIn('扩张',result['manufacturing'])
        self.assertIn('投入价格上涨',result['ism_prices'])
        self.assertIn('-5.0 点',result['ism_prices'])


class MarketStateTests(TestCase):
    def inputs(self,n):
        days=[date(2023,1,1)+timedelta(days=i) for i in range(n)]
        prices=[100*exp(.0001*i+.04*sin(i/13)) for i in range(n)]
        return days,{"SPY.US":dict(zip(days,prices))}

    def test_short_recovery_is_distinct_from_twenty_day_downtrend(self):
        days=[date(2023,1,1)+timedelta(days=i) for i in range(400)]
        p=[200-.1*i for i in range(400)]
        p[-1]+=1
        r=market_state.assess_prices({"SPY.US":dict(zip(days,p))},days)
        self.assertEqual(r.state,"recovery")
        self.assertEqual(r.previous_5d_state,"risk_off")
        self.assertTrue(r.changed)
        self.assertGreater(r.return_5d_pct,0)
        self.assertLess(r.return_20d_pct,0)
        self.assertAlmostEqual(sum(v.probability for v in r.next_5d_state),1,places=4)
        self.assertFalse(r.validated_predictive_edge)
        self.assertIsNone(r.probability_up)

    def test_walk_forward_first_predictions_are_unchanged_by_appending_future_prices(self):
        days,prices=self.inputs(400)
        observed=[]
        original=market_state.brier
        def record(p,s):
            observed.append(dict(p))
            return original(p,s)
        with patch.object(market_state,"brier",side_effect=record):
            market_state.assess_prices(prices,days)
        prior=list(observed)
        observed.clear()
        short=days[:350]
        with patch.object(market_state,"brier",side_effect=record):
            market_state.assess_prices({"SPY.US":{d:prices["SPY.US"][d] for d in short}},short)
        self.assertEqual(prior[:len(observed)],observed)

    def test_sparse_history_and_gaps_cannot_generate_state_probabilities(self):
        days,prices=self.inputs(400)
        del prices["SPY.US"][days[99]]
        with self.assertRaises(ValueError):
            market_state.assess_prices(prices,days)
        days,prices=self.inputs(200)
        with self.assertRaises(ValueError):
            market_state.assess_prices(prices,days)
