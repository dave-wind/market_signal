import unittest
from datetime import date, datetime, timezone
from unittest.mock import Mock, patch

from market_signal.context_provider import LongbridgeProvider, ProviderError
from market_signal.economic_calendar import build_calendar
from market_signal.research_service import _calendar_deadline


START = date(2026, 11, 23)
NOW = datetime(2026, 11, 23, 16, tzinfo=timezone.utc)


def release(identifier, title, **extras):
    return {"id": identifier, "type": "macrodata", "market": "US", "star": 3,
            "content": title, "datetime": "2026-11-23T13:30:00Z",
            "data_kv": [], "ext": {"unit": "指数", "period": "2026-10", "numeral": "1"}, **extras}


def page(rows, next_date=""):
    return {"list": [{"infos": rows}], "next_date": next_date}


def provider(*pages):
    source = Mock()
    source.trading_days.return_value = {"trading_days": ["2026-11-23"], "half_trading_days": ["2026-11-27"]}
    source.macro_page.side_effect = pages
    return source


class CalendarSourceTests(unittest.TestCase):
    def test_calendar_cache_expires_at_announcement_then_rechecks_missing_actual(self):
        row = {"timestamp":"2026-11-23T16:00:05Z", "actual":None}
        data = {"as_of":NOW.isoformat(),"status":"available","days":[{"events":[row]}]}
        self.assertEqual(_calendar_deadline(data).isoformat(), "2026-11-23T16:00:05+00:00")
        data["as_of"] = row["timestamp"]
        self.assertEqual(_calendar_deadline(data).isoformat(), "2026-11-23T16:00:35+00:00")
        row["actual"] = "0"
        self.assertIsNone(_calendar_deadline(data))
    def test_cli_full_page_without_cursor_overlaps_last_date_and_reads_tail(self):
        source = LongbridgeProvider()
        first = [release(str(i), "GDP") for i in range(100)]
        extra = release("late", "CPI", datetime="2026-11-27T13:30:00Z")
        pages = [{"list":[{"date":"2026-11-26","infos":first}],"next_date":""}, page([first[-1],extra])]
        with patch.object(source,"_read",side_effect=pages) as reads, patch.object(source,"trading_days",
                return_value={"trading_days":["2026-11-23"],"half_trading_days":[]}):
            calendar = build_calendar(source,START,1,now=NOW)
        self.assertEqual((calendar["status"],calendar["count"],calendar["coverage"]["pages_received"]), ("available",101,2))
        for call in reads.call_args_list:
            args = call.args[0]
            self.assertEqual(args[args.index("--count")+1],"100")
        args = reads.call_args_list[1].args[0]
        self.assertEqual(args[args.index("--start")+1],"2026-11-26")

    def test_preserves_distinct_series_and_measures_and_classifies_components(self):
        titles = [
            ("CPI", "inflation"), ("CPI", "inflation"), ("ISM非制造业就业分项指数", "services_pmi"),
            ("制造业岗位", "employment"), ("制造业采购经理人指数", "manufacturing"),
            ("gDp最终销售修正值", "growth"), ("零售销售", "consumption"), ("FHFA房价", "housing"),
            ("fomc 会议纪要", "central_bank"), ("EIA 原油库存", "energy"), ("待匹配", "other"),
        ]
        rows = [release(str(i), "美国，" + title) for i, (title, _) in enumerate(titles)]
        rows[1].update(chart_uid="ind:30771871", ext={"unit": "百分比"})
        data = build_calendar(provider(page(rows)), START, 1, now=NOW)
        self.assertEqual(data["status"], "available")
        events = {e["id"]: e for e in data["days"][0]["events"]}
        for i, (_, category) in enumerate(titles):
            with self.subTest(i=i):
                self.assertEqual(events[str(i)]["category"], category)
                self.assertIn(category, data["categories"])
        self.assertEqual(events["0"]["measure"], "index_level")
        self.assertEqual(events["1"]["measure"], "percent")
        self.assertIn("同比", events["1"]["series_label"])
        self.assertEqual(events["1"]["series_id"], "ind:30771871")
        self.assertEqual(data["days"][4]["closes_at"], "2026-11-27T13:00:00-05:00")

    def test_time_filter_pagination_scope_and_release_values(self):
        zero = {"type": "actual", "value": "0", "value_raw": "0"}
        near_midnight = release("utc-next-day", "非农就业", datetime="2026-11-30T02:00:00Z", data_kv=[zero])
        out = release("before", "CPI", datetime="2026-11-23T03:59:00Z")
        wrong_market = release("outside", "GDP", market="HK")
        low_star = release("low", "GDP", star=1)
        missing = release("missing", "CPI", data_kv=[{"type": "actual", "value": "0", "value_raw": ""}])
        actual = release("zero", "GDP", data_kv=[zero])
        source = provider(page([actual, missing, out], "2026-11-26"),
                          page([actual, near_midnight, wrong_market, low_star]))
        data = build_calendar(source, START, 1, now=NOW)
        self.assertEqual(source.macro_page.call_args_list[1].args, (date(2026, 11, 26), date(2026, 11, 30)))
        self.assertEqual(data["coverage"]["pages_received"], 2)
        self.assertEqual(data["count"], 3)
        events = {e["id"]: e for d in data["days"] for e in d["events"]}
        self.assertEqual(events["zero"]["actual"], "0")
        self.assertEqual(events["zero"]["status"], "published")
        self.assertEqual(events["missing"]["status"], "awaiting_value")
        self.assertEqual(events["utc-next-day"]["event_date"], "2026-11-29")
        self.assertEqual(events["utc-next-day"]["time_cn"], "2026-11-30T10:00:00+08:00")
        self.assertIsNone(events["utc-next-day"]["actual"])

    def test_ambiguous_actual_bad_row_incomplete_page_and_missing_sessions(self):
        actual = release("conflict", "CPI", data_kv=[{"type": "actual", "value": "-1"},
                                                    {"type": "actual", "value": "2"}])
        source = provider(page([None, actual], "2026-11-22"))
        source.trading_days.return_value = {"trading_days": [], "half_trading_days": []}
        data = build_calendar(source, START, 1, now=NOW)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["days"][0]["session"], "unknown")
        self.assertEqual(data["count"], 1)
        event = data["days"][0]["events"][0]
        self.assertEqual(event["ambiguous_values"], ["actual"])
        self.assertIsNone(event["actual"])
        self.assertTrue(any("分页" in i for i in data["issues"]))

    @patch("market_signal.economic_calendar.sleep")
    def test_retry_transient_limit_and_keep_official_schedule_on_source_failure(self, pause):
        source = provider(ProviderError("longbridge_request_failed"), page([release("x", "GDP")]))
        self.assertEqual(build_calendar(source, START, 1, now=NOW)["status"], "available")
        pause.assert_called_once()
        failed = provider(ProviderError("longbridge_login_required"))
        data = build_calendar(failed, START, 1, now=NOW)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["count"], 0)
        self.assertEqual({v["agency"] for v in data["days"][2]["official_releases"]}, {"BEA"})
        failed.macro_page.assert_called_once()
