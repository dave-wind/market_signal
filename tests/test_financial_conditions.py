from datetime import date,datetime,timedelta,timezone
from unittest import TestCase

from fastapi.testclient import TestClient

from market_signal.api import app
from market_signal import futu_macro
from market_signal.financial_conditions import compile_financial_conditions

NOW=datetime(2026,12,2,14,tzinfo=timezone.utc)
DAY=date(2026,12,1)


def close_report():
    prices={s:futu_macro.price(s,100,99) for s in futu_macro.DAILY}
    prices.update({
        "BD.US2Y":futu_macro.price("BD.US2Y",4.8493,4.7618),
        "BD.US10Y":futu_macro.price("BD.US10Y",5.0683,4.9555),
        "US..SPX":futu_macro.price("US..SPX",7404.2,7344.714),
        "US..VIX":futu_macro.price("US..VIX",19.26,21.96),
        "US..SOX":futu_macro.price("US..SOX",9883.1853,9438.737),
    })
    return futu_macro.CloseReport(session_date=DAY,cutoff=NOW-timedelta(hours=9),retrieved_at=NOW,
        prices=prices,releases={},factors={},score=78.33,market_direction="标普上涨、VIX下降",
        employment="待核",inflation="待核",curve_10y_minus_2y_bp=21.9,brent_minus_wti_usd=5.67,
        sox_minus_spx_pp=3.8994,gaps={})


class FinancialConditionTests(TestCase):
    def test_rising_yields_and_equity_recovery_are_both_kept(self):
        result=compile_financial_conditions(close_report(),NOW,7)
        self.assertEqual(result.status,"available")
        self.assertEqual(result.cross_asset_alignment,"conflicts")
        self.assertEqual(result.curve_change_bp,2.53)
        self.assertEqual(result.curve_10y_minus_2y_bp,21.9)
        rows={r.id:r for r in result.metrics}
        self.assertEqual(rows["cross.BD.US10Y"].change,11.28)
        self.assertEqual(rows["cross.US..VIX"].change,-2.7)
        self.assertEqual(rows["cross.FX.XAUUSD"].unit,"美元/盎司")
        self.assertEqual(len(rows),12)
        self.assertEqual(result.source_revision,7)

    def test_intensity_does_not_determine_direction(self):
        report=close_report()
        first=compile_financial_conditions(report,NOW)
        report.score=5
        second=compile_financial_conditions(report,NOW)
        self.assertEqual(first.cross_asset_alignment,second.cross_asset_alignment)
        self.assertEqual(first.summary,second.summary)

    def test_future_data_is_rejected_and_old_data_is_explicit(self):
        report=close_report()
        report.cutoff=NOW+timedelta(seconds=1)
        result=compile_financial_conditions(report,NOW)
        self.assertEqual((result.status,result.metrics),("unavailable",[]))
        report=close_report()
        report.session_date=date(2026,11,30)
        self.assertEqual(compile_financial_conditions(report,NOW).status,"stale")

    def test_partial_quotes_remain_partial_without_losing_other_metrics(self):
        report=close_report()
        del report.prices["BD.US10Y"]
        result=compile_financial_conditions(report,NOW)
        self.assertEqual(result.status,"partial")
        self.assertIsNone(result.curve_change_bp)
        self.assertIn("cross.FX.XAUUSD",{r.id for r in result.metrics})
        missing=compile_financial_conditions(None,NOW)
        self.assertEqual(missing.status,"unavailable")

    def test_monitor_revision_change_without_fact_change_keeps_signature(self):
        a=compile_financial_conditions(close_report(),NOW,1)
        b=compile_financial_conditions(close_report(),NOW+timedelta(minutes=1),2)
        self.assertEqual(a.source_signature,b.source_signature)
        report=close_report()
        report.prices["BD.US10Y"]=futu_macro.price("BD.US10Y",5.10,4.95)
        self.assertNotEqual(a.source_signature,compile_financial_conditions(report,NOW,3).source_signature)

    def test_old_web_entries_redirect_to_canonical_market_page(self):
        client=TestClient(app)
        page=client.get("/market").text
        for path in ("/","/macro","/context"):
            response=client.get(path,follow_redirects=False)
            self.assertEqual(response.status_code,308)
            self.assertEqual(response.headers["location"],"/market")
        self.assertIn("市场研判",page)
        self.assertNotIn("富途宏观监测",page)
        self.assertNotIn("futu-form",page)
        self.assertEqual(client.get("/calendar").status_code,200)
