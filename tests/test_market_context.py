import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from market_signal.market_context import ProviderError, build_market_context, load_settings
from market_signal.public_indicators import PublicIndicatorError


NOW = datetime.fromisoformat("2026-11-23T09:00:00-05:00")


class TestFeed:
    def quotes(self, symbols):
        return [{
            "symbol": "NVDA.US",
            "last_price": 100,
            "prev_close": 99,
            "as_of": "2026-11-20T16:00:00-05:00",
            "pre_market": {"last_price": 110, "prev_close": 100, "as_of": NOW.isoformat()},
        }]

    def trading_days(self, start, end):
        return {"trading_days": ["2026-11-20", "2026-11-23", "2026-11-27"],
                "half_trading_days": ["2026-11-27"]}

    def temperature(self):
        return {"value": 28, "as_of": "2026-11-20T16:00:00-05:00"}

    def news(self, symbol):
        return [
            {"title": "available", "published_at": "2026-11-23T08:55:00-05:00"},
            {"title": "future", "published_at": "2026-11-23T22:00:00-05:00"},
            {"title": "undated", "published_at": None},
        ]


class MarketContextTests(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings()

    def test_premarket_observation_and_news_cutoff(self):
        report = build_market_context(self.settings, TestFeed(), NOW)
        self.assertEqual(report["mode"], "replay")
        row = report["quotes"][0]
        self.assertEqual(row["regular"]["freshness"], "stale")
        self.assertEqual(row["pre_market"]["change_pct"], 10.0)
        self.assertEqual(row["pre_market"]["freshness"], "fresh")
        self.assertEqual(report["calendar"]["session"], "pre_market")
        self.assertEqual(report["sentiment"]["freshness"], "stale")
        self.assertEqual([item["title"] for item in report["news"]], ["available"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["coverage"]["returned_quotes"], 1)
        self.assertTrue(all(datetime.fromisoformat(item["timestamp"]) <= NOW
                            for item in report["calendar"]["events"] if item["timestamp"]))

    def test_half_day_and_holiday_never_become_regular(self):
        for instant, expected in (
            ("2026-11-26T11:00:00-05:00", "closed"),
            ("2026-11-27T12:59:59-05:00", "regular"),
            ("2026-11-27T13:00:00-05:00", "outside_regular"),
        ):
            with self.subTest(instant=instant):
                report = build_market_context(self.settings, TestFeed(), datetime.fromisoformat(instant))
                self.assertEqual(report["calendar"]["session"], expected)

    def test_calendar_failure_preserves_prices_and_event_provenance(self):
        class WithoutCalendar(TestFeed):
            def trading_days(self, start, end):
                raise ProviderError("reason")

        report = build_market_context(self.settings, WithoutCalendar(), NOW)
        self.assertEqual(report["quotes"][0]["pre_market"]["last_price"], 110)
        self.assertEqual(report["calendar"]["session"], "unknown")
        self.assertTrue(report["calendar"]["events"])
        self.assertEqual(report["leads"][0]["status"], "unverified")
        self.assertTrue(any("calendar" in issue for issue in report["issues"]))

    def test_future_price_and_undated_sentiment(self):
        class BadTimes(TestFeed):
            def temperature(self):
                return {"value": 80, "as_of": "2026-11-23"}

        report = build_market_context(self.settings, BadTimes(),
                                      datetime.fromisoformat("2026-11-23T08:59:00-05:00"))
        self.assertIsNone(report["quotes"][0]["pre_market"]["last_price"])
        self.assertEqual(report["quotes"][0]["pre_market"]["freshness"], "future")
        self.assertEqual(report["sentiment"]["freshness"], "unknown")

    def test_previous_temperature_window_preserves_source_time_precision(self):
        class WithHistory(TestFeed):
            def temperature_history(self, start, end):
                return [
                    {"date": "2026-11-20", "value": 21},
                    {"date": "2026-11-20", "as_of": "2026-11-19T18:00:00-05:00", "value": 99},
                    {"as_of": "2026-11-19T01:00:00+00:00", "value": 30},
                    {"date": "invalid", "value": 62},
                    {"as_of": "2026-11-23T08:00:00-05:00", "value": 88},
                    {"date": "2026-11-15", "value": 10},
                ]

        report = build_market_context(self.settings, WithHistory(), NOW)
        self.assertEqual(report["temperature_history_window"]["start"], "2026-11-16")
        self.assertEqual(report["temperature_history_window"]["end"], "2026-11-22")
        self.assertEqual(report["temperature_history"], [
            {"date": "2026-11-18", "temperature": 30, "timestamp": "2026-11-19T01:00:00+00:00"},
            {"date": "2026-11-20", "temperature": 21, "timestamp": None},
        ])
        self.assertTrue(any("2 条历史温度" in message for message in report["issues"]))
        legacy = build_market_context(self.settings, TestFeed(), NOW)
        self.assertEqual(legacy["temperature_history"], [])
        self.assertEqual(legacy["sentiment"]["value"], 28)

    def test_replay_does_not_request_live_supplements(self):
        with patch("market_signal.market_context.fetch_cnn_fear_greed") as cnn, \
                patch("market_signal.market_context.fetch_cboe_vix_close") as cboe:
            report = build_market_context(self.settings, TestFeed(), NOW)
        cnn.assert_not_called()
        cboe.assert_not_called()
        self.assertEqual(report["supplementary"], [])
        self.assertIsNone(report["analysis"]["value"])

    def test_supplements_preserve_clock_source_and_isolate_failure(self):
        feed = TestFeed()
        def cn():
            return {"as_of": "2026-11-23T21:20:05+08:00", "value": 48,
                    "valuation": 50, "sentiment": 45}
        readers = {
            "cnn_fear_greed": Mock(side_effect=PublicIndicatorError("http_418")),
            "longbridge_cn_temperature": cn,
            "cboe_vix_close": lambda: {"session_date": "2026-11-20", "value": 35.89},
        }
        report = build_market_context(self.settings, feed, NOW, indicator_readers=readers)
        items = {i["id"]: i for i in report["supplementary"]}
        self.assertEqual(report["status"], "partial")
        self.assertEqual(items["cnn_fear_greed"]["reason"], "http_418")
        self.assertIsNone(items["cnn_fear_greed"]["value"])
        self.assertEqual(items["longbridge_cn_temperature"]["valuation"], 50)
        self.assertEqual(items["cboe_vix_close"]["session_date"], "2026-11-20")
        self.assertIsNone(items["cboe_vix_close"]["as_of"])
        self.assertEqual(items["cboe_vix_close"]["freshness"], "daily_close")

    def test_same_day_vix_close_is_ineligible_before_close(self):
        future = {"session_date": "2026-11-23", "value": 27.0}
        report = build_market_context(self.settings, TestFeed(), NOW,
                                      indicator_readers={"cboe_vix_close": lambda: future})
        point, = report["supplementary"]
        self.assertEqual(point["freshness"], "future")
        self.assertIsNone(point["value"])

    def test_intraday_vix_prevents_fallback_and_future_cnn_suppressed(self):
        class WithVix(TestFeed):
            def quotes(self, symbols):
                return [{"symbol": ".VIX.US", "as_of": NOW.isoformat(), "last_price": 27.0}]

        close = Mock()
        readers = {"cboe_vix_close": close,
                   "cnn_fear_greed": lambda: {"value": 11, "rating": "fear",
                                              "as_of": "2026-11-23T12:00:00-05:00"}}
        report = build_market_context(self.settings, WithVix(), NOW, indicator_readers=readers)
        close.assert_not_called()
        point, = report["supplementary"]
        self.assertEqual(point["freshness"], "future")
        self.assertIsNone(point["value"])
        self.assertNotIn("rating", point)

    def test_secondary_preserves_primary_issue_and_source_times(self):
        fetched = datetime.now(timezone.utc)
        stamp = fetched - timedelta(minutes=12)
        secondary = {"as_of": stamp.isoformat(), "fetched_at": fetched.isoformat(), "value": 19,
                     "precision": "displayed_integer", "rating_source": "FGScore"}
        readers = {"cnn_fear_greed": Mock(side_effect=PublicIndicatorError("http_418")),
                   "fgscore_cnn_fear_greed": Mock(return_value=secondary)}
        report = build_market_context(self.settings, TestFeed(), indicator_readers=readers)
        primary, copy = report["supplementary"]
        self.assertEqual(primary["reason"], "http_418")
        self.assertIsNone(primary["value"])
        self.assertEqual(copy["as_of"], stamp.isoformat())
        self.assertEqual(copy["fetched_at"], fetched.isoformat())
        self.assertEqual(copy["rating_source"], "FGScore")
        self.assertEqual(copy["freshness"], "fresh")
        self.assertEqual(copy["value"], 19)
        self.assertEqual(report["effective_cnn"]["selection_status"], "secondary")
        self.assertEqual(report["effective_cnn"]["selected_source_id"], "fgscore_cnn_fear_greed")
        self.assertEqual(report["effective_cnn"]["as_of"], stamp.isoformat())
        self.assertFalse(any("418" in issue or "CNN" in issue for issue in report["issues"]))

    def test_secondary_uses_source_age_and_never_replaces_primary(self):
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        readers = {"cnn_fear_greed": lambda: {"value": 17, "as_of": old.isoformat()},
                   "fgscore_cnn_fear_greed": lambda: {"value": 18, "as_of": old.isoformat()}}
        report = build_market_context(self.settings, TestFeed(), indicator_readers=readers)
        self.assertEqual([(p["value"], p["freshness"]) for p in report["supplementary"]],
                         [(17, "stale"), (18, "stale")])
        self.assertEqual(report["effective_cnn"]["selection_status"], "unavailable")
        self.assertIsNone(report["effective_cnn"]["value"])
        self.assertEqual(sum("CNN" in issue for issue in report["issues"]), 1)

    def test_secondary_skipped_with_fresh_primary_disabled_flag_or_replay(self):
        secondary = Mock()
        readers = {"cnn_fear_greed": lambda: {"value": 17, "as_of": datetime.now(timezone.utc).isoformat()},
                   "fgscore_cnn_fear_greed": secondary}
        result = build_market_context(self.settings, TestFeed(), indicator_readers=readers)
        self.assertEqual(result["effective_cnn"]["selected_source_id"], "cnn_fear_greed")
        self.assertEqual(result["effective_cnn"]["selection_status"], "primary")
        readers["cnn_fear_greed"] = Mock(side_effect=PublicIndicatorError("http_418"))
        build_market_context(self.settings, TestFeed(), NOW, indicator_readers=readers)
        self.settings.external_sources.cnn_secondary_fallback = False
        build_market_context(self.settings, TestFeed(), indicator_readers=readers)
        self.settings.external_sources.cnn_secondary_fallback = True
        self.settings.external_sources.cnn_enabled = False
        build_market_context(self.settings, TestFeed(), indicator_readers=readers)
        secondary.assert_not_called()
