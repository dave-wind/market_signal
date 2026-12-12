from datetime import date, datetime, timedelta, timezone
from unittest import TestCase

from market_signal.decision_input import defensive_statistics, market_input
from market_signal.macro_regime import Regime, build_regime, policy_reading
from market_signal.regime_statistics import PriceHistory, calculate, frequency


class MacroJudgementTests(TestCase):
    def test_wilson_sparse_and_empty(self):
        self.assertIsNone(frequency([]).rate_pct)
        f = frequency([-1, 2])
        self.assertEqual((f.hits,f.samples,f.rate_pct,f.wilson95_pct),(1,2,50,(9.45,90.55)))

    def test_next_close_entry_excludes_untradable_move_and_immature_labels(self):
        days = [date(2025,1,1)+timedelta(days=i) for i in range(69)]
        spy = dict.fromkeys(days,100.0)
        sector,stock = dict(spy),dict(spy)
        for d in days[62:]:
            spy[d],sector[d] = 90,80
        for d in days[63:]:
            stock[d] = 200
        history = PriceHistory(sessions=days,closes={"SPY.US":spy,"SOXX.US":sector,"NVDA.US":stock})
        result = calculate(history)
        self.assertEqual(result.signal_dates,[days[62]])
        self.assertEqual((result.conditional.samples,result.conditional.hits),(1,0))
        del history.closes["NVDA.US"][days[-1]]
        self.assertEqual(calculate(history).skipped_windows,1)

    def test_defense_measures_actual_positive_returns_and_requires_all_dates(self):
        days = list(range(61))
        tech = {d: 100 + d%2 for d in days}
        stock = {d: 100 - d%2 for d in days}
        corr,n,h = defensive_statistics(days,stock,tech)
        self.assertAlmostEqual(corr,-1)
        self.assertEqual((n,h),(30,30))
        del stock[25]
        self.assertIsNone(defensive_statistics(days,stock,tech))

    def test_policy_rejects_uncited_stale_or_different_meeting(self):
        now=datetime(2026,11,25,15,tzinfo=timezone.utc)
        row={"title":"美联储 12 月加息 25 个基点的概率为 97.8%", "excerpt":"据 CME 美联储观察",
             "time":"2026-11-25T13:55:46Z"}
        self.assertEqual(policy_reading([row],now).period,"2026-12")
        for change in [{"time":"2026-11-24T13:55:46Z"},{"excerpt":"分析师估算"},
                       {"title":row["title"].replace("12 月","11 月")},{"time":"2026-11-26T10:00:00Z"}]:
            self.assertIsNone(policy_reading([{**row,**change}],now))

    def test_market_input_excludes_single_stock_and_future_actual(self):
        now=datetime(2026,11,25,15,tzinfo=timezone.utc)
        calendar={"days":[{"events":[{"series_id":"ind:30771724","status":"published","timestamp":"2026-11-26T13:30:00Z"}]}]}
        r=build_regime({},calendar,{},None,{},None,now)
        self.assertFalse(r.readings)
        r=Regime.model_validate({**r.model_dump(),"readings":[{"id":"NVDA.US","name":"NVDA","value":1,
                "source":"Longbridge","unit":"%","as_of":now}]})
        packet=market_input(r.model_dump(mode="json"))
        self.assertEqual(packet["scope"],"US_market")
        self.assertEqual(packet["readings"],[])
        self.assertIsNone(packet["symbol"])
