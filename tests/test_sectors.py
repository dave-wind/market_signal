import unittest
from datetime import datetime
from types import SimpleNamespace

from market_signal.sectors import Universe, _cache_ttl, build_sectors


class SectorEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.universe = Universe.model_validate({
            "universe_version": "test/1", "benchmark": "SPY.US", "themes": [
                {"id": "chips", "name": "芯片样本", "kind": "equal_weight_sample", "symbols": ["AAA.US", "BBB.US"],
                 "scope": "测试样本", "source_urls": ["https://example.org/"]},
                {"id": "sector", "name": "基金", "kind": "etf_proxy", "symbols": ["AAA.US"],
                 "scope": "测试代理", "source_urls": ["https://example.org/"]}]})
        self.settings = SimpleNamespace(quote_max_age_seconds=180, max_quote_skew_seconds=60, cache_seconds=30)
        self.calendar = {"trading_days": ["2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30"],
                         "half_trading_days": ["2026-11-27"]}

    @staticmethod
    def quotes(stamp):
        return [{"symbol": symbol, "as_of": stamp, "last_price": price, "prev_close": 100}
                for symbol, price in [("SPY.US", 101), ("AAA.US", 105), ("BBB.US", 97)]]

    def build(self, now, rows, calendar=None):
        return build_sectors(self.universe, self.settings, rows, self.calendar if calendar is None else calendar,
                             datetime.fromisoformat(now))

    def test_synchronized_equally_weighted_basket_and_etf_proxy(self):
        rows = self.quotes("2026-11-24T10:10:00-05:00")
        data = self.build("2026-11-24T10:10:30-05:00", rows)
        self.assertEqual(data["coverage"]["unique_symbols"], 3)
        sample, proxy = data["themes"]
        self.assertEqual((sample["return_pct"], sample["relative_to_spy_pp"]), (1, 0))
        self.assertEqual((sample["advance_count"], sample["decline_count"], sample["flat_count"]), (1, 1, 0))
        self.assertIsNone(proxy["advance_count"])
        self.assertEqual(proxy["return_pct"], 5)

    def test_partial_sample_preserves_weights_and_actual_missing_inputs(self):
        now = "2026-11-24T10:00:00-05:00"
        for key, value, state in (("as_of", "2026-11-24T09:40:00-05:00", "stale"),
                                  ("as_of", "2026-11-24T10:00:01-05:00", "future"),
                                  ("last_price", 0, "missing"),
                                  ("prev_close", 0, "missing_base")):
            with self.subTest(state):
                rows = self.quotes(now)
                rows[-1][key] = value
                res = self.build(now, rows)
                sample, single = res["themes"]
                self.assertEqual(sample["coverage"], {"available": 1, "requested": 2})
                self.assertEqual(sample["members"][-1]["status"], state)
                self.assertIsNone(sample["return_pct"])
                self.assertEqual(single["return_pct"], 5)
                self.assertEqual(res["status"], "partial")

    def test_active_cache_expires_with_oldest_available_price(self):
        now = "2026-11-24T10:10:30-05:00"
        rows = self.quotes("2026-11-24T10:07:31-05:00")
        data = self.build(now, rows)
        self.assertEqual(data["status"], "available")
        self.assertEqual(_cache_ttl(data, self.settings, datetime.fromisoformat(now)), 1)

    def test_relative_requires_clock_alignment_across_all_three_inputs(self):
        rows = self.quotes("2026-11-24T10:11:30-05:00")
        rows[0]["as_of"] = "2026-11-24T10:10:29-05:00"
        sample = self.build("2026-11-24T10:12:00-05:00", rows)["themes"][0]
        self.assertEqual(sample["return_pct"], 1)
        self.assertEqual(sample["relative_status"], "unaligned")
        self.assertIsNone(sample["relative_to_spy_pp"])
        rows[-1]["as_of"] = rows[0]["as_of"]
        sample = self.build("2026-11-24T10:12:00-05:00", rows)["themes"][0]
        self.assertEqual(sample["status"], "unaligned")
        self.assertIsNone(sample["return_pct"])

    def test_holiday_and_weekend_use_correct_completed_session_close(self):
        for now, expected_day, close in [
            ("2026-11-26T10:00:00-05:00", "2026-11-25", "16:00:00"),
            ("2026-11-27T13:02:00-05:00", "2026-11-27", "13:00:00"),
            ("2026-11-29T08:00:00-05:00", "2026-11-27", "13:00:00"),
            ("2026-11-30T03:58:00-05:00", "2026-11-27", "13:00:00")]:
            rows = self.quotes(expected_day+"T"+close+"-05:00")
            res = self.build(now, rows)
            self.assertEqual((res["session"], res["market_date"], res["status"]),
                             ("last_regular_close", expected_day, "available"))
            rows[1]["as_of"] = expected_day+"T11:00:00-05:00"
            res = self.build(now, rows)
            self.assertIsNone(res["themes"][0]["return_pct"])
        self.assertEqual(self.build(now, rows, {})["session"], "unknown")

    def test_premarket_and_open_never_mix_sessions(self):
        rows = self.quotes("2026-11-24T16:00:00-05:00")
        for r in rows:
            r["pre_market"] = {"last_price": 110, "prev_close": 100, "as_of": "2026-11-25T09:29:45-05:00"}
        before = self.build("2026-11-25T09:29:55-05:00", rows)
        self.assertEqual((before["session"], before["benchmark"]["return_pct"]), ("pre_market", 10))
        during = self.build("2026-11-25T09:30:01-05:00", rows)
        self.assertEqual(during["session"], "regular")
        self.assertIsNone(during["benchmark"]["return_pct"])
