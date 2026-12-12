from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from market_signal import calendar_analysis as analysis
from market_signal.event_research import release_fact
from market_signal.event_models import FactVersion
from market_signal.resource_store import ResourceUnavailable

NOW = datetime(2026,12,1,17,tzinfo=timezone.utc)
RELEASE = NOW-timedelta(hours=1)


def event(**changes):
    row=dict(id="cpi-release",series_id="ind:30771867",title="核心 CPI 同比",category="inflation",
             timestamp=RELEASE.isoformat(),status="published",actual="3",estimate="3.2",previous="3.1",
             unit="百分比",multiplier="1",period="2026-11",ambiguous_values=[])
    row.update(changes)
    return row


def version(identifier,at,*,actual=None,forecast="3.2",unit="百分比",code="30771867"):
    fact=release_fact({"code":code,"name":"核心CPI","axis":"inflation"},
                     {"source_record_id":"cpi-release","period":"2026-11","release_at":RELEASE.isoformat(),
                      "actual_value":actual,"forecast_value":forecast,"unit":unit,"multiplier":"1",
                      "source":"Longbridge finance-calendar"},at)
    return FactVersion(id=identifier,version=identifier,sha256="a"*64,first_seen_at=at,available_at=at,fact=fact)


class CalendarAnalysisTests(TestCase):
    def test_inflation_zero_equal_and_missing_actuals_preserve_meaning(self):
        lower=analysis.interpret(event(actual="0",estimate="0.1"),NOW)
        self.assertEqual((lower["tone"],lower["comparison"]["delta"]),("positive",-0.1))
        self.assertIn("缺档",lower["basis_note"])
        self.assertEqual(analysis.interpret(event(actual="3.2"),NOW)["tone"],"neutral")
        self.assertEqual(analysis.interpret(event(actual=None),NOW)["label"],"等待实际值")
        self.assertEqual(analysis.interpret(event(actual="3.5%-3.75%"),NOW)["label"],"读数需核对")
        future=analysis.interpret(event(timestamp=(NOW+timedelta(hours=1)).isoformat()),NOW)
        self.assertEqual((future["label"],future["comparison"]),("等待公布",None))

    def test_pmi_growth_and_discount_channels_remain_visible_with_the_actual_level(self):
        row=event(title="芝加哥 PMI",category="manufacturing",actual="57.4",estimate="55.1",unit="指数")
        result=analysis.interpret(row,NOW)
        self.assertEqual((result["tone"],result["comparison"]["delta"]),("mixed",2.3))
        self.assertIn("增长利好",result["label"]);self.assertIn("利率",result["label"])
        self.assertIn("扩张",result["explanation"])
        result=analysis.interpret({**row,"actual":"48","estimate":"47"},NOW)
        self.assertIn("收缩",result["explanation"])
        regional=analysis.interpret(event(title="达拉斯联储制造业活动",category="manufacturing",
                                          actual="6.8",estimate=None,previous="13.4",unit="指数"),NOW)
        self.assertEqual(regional["comparison"]["basis"],"前值")
        self.assertIn("增长承压",regional["label"])
        self.assertNotIn("50",regional["explanation"])

    def test_employment_prices_and_inventory_are_not_interchanged(self):
        row=event(title="失业率",category="employment",actual="5",estimate="4",unit="百分比")
        self.assertIn("增长承压",analysis.interpret(row,NOW)["label"])
        row.update(title="平均时薪",actual="0.5",estimate="0.2")
        self.assertEqual(analysis.interpret(row,NOW)["tone"],"negative")
        prices=analysis.interpret(event(title="ISM 制造业支付价格",category="manufacturing",
                                        actual="60",estimate="65",unit="指数"),NOW)
        self.assertIn("涨价广度占优",prices["explanation"])
        self.assertNotIn("通缩",prices["explanation"])
        inventory=analysis.interpret(event(title="ISM 制造业库存",category="manufacturing"),NOW)
        self.assertEqual(inventory["label"],"影响需结合背景")

    def test_only_pre_release_same_series_and_same_units_supply_the_frozen_reference(self):
        before=version(1,RELEASE-timedelta(minutes=5),forecast="2.9")
        late=version(2,RELEASE+timedelta(seconds=5),actual="3",forecast="3.2")
        result=analysis.interpret(event(),NOW,[late,before])
        self.assertEqual((result["comparison"]["basis"],result["comparison"]["delta"]),("事前预期",0.1))
        self.assertEqual(result["forecast_fact_id"],1)
        for wrong in (version(3,RELEASE+timedelta(seconds=1),forecast="2.9"),
                      version(3,RELEASE-timedelta(minutes=1),forecast="2.9",unit="指数"),
                      version(3,RELEASE-timedelta(minutes=1),forecast="2.9",code="30771844")):
            result=analysis.interpret(event(),NOW,[wrong])
            self.assertEqual(result["comparison"]["basis"],"来源预期")
            self.assertNotIn("forecast_fact_id",result)

    def test_mortgage_rates_measure_financing_costs_rather_than_growth(self):
        row=event(title="MBA 30 年期抵押贷款利率",category="housing",actual="7.28",
                  estimate=None,previous="7.38",unit="百分比")
        lower=analysis.interpret(row,NOW)
        self.assertEqual((lower["tone"],lower["comparison"]["delta"]),("positive",-0.1))
        self.assertIn("融资缓和",lower["label"])
        self.assertIn("住房",lower["watch"])
        higher=analysis.interpret({**row,"actual":"7.5"},NOW)
        self.assertEqual(higher["tone"],"negative")
        applications=analysis.interpret({**row,"title":"MBA 抵押贷款申请","actual":"-3.6","previous":"6.1"},NOW)
        self.assertIn("增长承压",applications["label"])

    def test_enrichment_is_read_only_and_archive_failure_is_local(self):
        row=event()
        calendar={"days":[{"date":"2026-12-01","events":[row]}]}
        before=repr(calendar)
        with patch.object(analysis.event_store,"facts",side_effect=ResourceUnavailable("unavailable")):
            result=analysis.enrich(calendar)
        self.assertEqual(repr(calendar),before)
        self.assertEqual(result["days"][0]["events"][0]["analysis"]["tone"],"positive")
        self.assertEqual(result["analysis_method"]["version"],analysis.VERSION)

    def test_minute_reaction_uses_the_original_actual_and_preserves_its_report_revision(self):
        records=[version(1,RELEASE-timedelta(minutes=1)),version(2,RELEASE+timedelta(seconds=10),actual="3")]
        def calendar(actual):
            return {"days":[{"date":"2026-12-01","events":[event(actual=actual)]}]}
        with patch.object(analysis.event_store,"facts",return_value=records),\
             patch.object(analysis,"committed_resource",return_value=(77,None,{"events":[],"minute_study":{"windows":[]}})),\
             patch.object(analysis,"match_windows",return_value={"revision":77,"windows":[]}) as match:
            fresh=analysis.enrich(calendar("3"))
            self.assertEqual(fresh["days"][0]["events"][0]["analysis"]["reaction"]["revision"],77)
            match.assert_called_once()
            match.reset_mock()
            revised=analysis.enrich(calendar("3.1"))
            self.assertIsNone(revised["days"][0]["events"][0]["analysis"]["reaction"])
            match.assert_not_called()
