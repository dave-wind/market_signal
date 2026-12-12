import json
import subprocess
import unittest
from datetime import date
from unittest.mock import patch

from market_signal.context_provider import LongbridgeProvider, ProviderError
from market_signal.market_context import create_provider, load_settings


class ContextProviderTests(unittest.TestCase):
    def test_cli_timeout_is_independent_from_external_http_timeout(self):
        settings = load_settings().model_copy(update={"timeout_seconds": 3, "cli_timeout_seconds": 20})
        provider = create_provider(settings)
        self.assertEqual(provider.timeout, 20)
        self.assertEqual(settings.timeout_seconds, 3)
        with patch("market_signal.context_provider.subprocess.run") as run:
            run.side_effect = subprocess.TimeoutExpired(cmd="longbridge", timeout=20)
            with self.assertRaisesRegex(ProviderError, "^longbridge_timeout$"):
                provider.temperature()
            self.assertEqual(run.call_args.kwargs["timeout"], 20)

    def test_macro_history_normalizes_release_time_and_rejects_missing_pages(self):
        provider=LongbridgeProvider()
        raw={"count":1,"data":[{"release_at":1796217300,"actual_value":"76"}]}
        with patch.object(provider,"_read",return_value=raw):
            row=provider.macro_history("30771796",date(2023,1,1),date(2026,12,2))["data"][0]
            self.assertEqual(row["release_at"],"2026-12-02T13:15:00+00:00")
        with patch.object(provider,"_read",return_value={"count":2,"data":[]}):
            with self.assertRaisesRegex(ProviderError,"incomplete_macro_history"):
                provider.macro_history("30771796",date(2023,1,1),date(2026,12,2))

    def test_static_fallback_classifies_only_verified_company_profile(self):
        provider=LongbridgeProvider()
        static=[{"symbol":"WMT.US","name":"Walmart","exchange":"NASD","currency":"USD"}]
        profile={"region":"US","ticker":"WMT","icon":"https://assets.lbkrs.com/ticker/ST/US/WMT.png",
                 "company_name":"Walmart Inc.","market":"NASDAQ","profile":"Retail company","employees":"2100000"}
        with patch.object(provider,"_quote_rpc",side_effect=ProviderError("longbridge_timeout")):
            with patch.object(provider,"_read",side_effect=[static,profile]):
                result=provider.security_metadata("WMT.US")
                self.assertEqual(result["kind"],"stock")
                self.assertEqual(result["source"],"Longbridge static CLI")
            with patch.object(provider,"_read",side_effect=[static,{}]):
                self.assertEqual(provider.security_metadata("WMT.US")["kind"],"unverified")

    def setUp(self):
        mock_run = patch("market_signal.context_provider.subprocess.run")
        self.run_cli = mock_run.start()
        self.addCleanup(mock_run.stop)
        self.feed = LongbridgeProvider()

    def response(self, payload, *, rpc=False):
        if rpc:
            payload = {"jsonrpc": "2.0", "id": 1, "result": payload}
        self.run_cli.return_value = subprocess.CompletedProcess([], 0, json.dumps(payload), "")

    def test_quote_session_times_and_closes_are_independent(self):
        self.response([{
            "symbol": "NVDA.US", "last_done": "100", "prev_close": "98",
            "timestamp": "2026-11-20T21:00:00Z",
            "pre_market_quote": {"last_done": "103", "prev_close": "100",
                                 "timestamp": "2026-11-23T13:00:00Z"},
            "post_market_quote": {"last_done": "0", "prev_close": "0"},
            "overnight_quote": {"last_done": "101", "timestamp": "2026-11-22T21:00:00"},
        }], rpc=True)
        quote, = self.feed.quotes(["NVDA.US"])
        self.assertEqual(quote["prev_close"], 98)
        self.assertEqual(quote["as_of"], "2026-11-20T21:00:00+00:00")
        self.assertEqual(quote["pre_market"], {"last_price": 103, "prev_close": 100,
                                               "as_of": "2026-11-23T13:00:00+00:00"})
        self.assertIsNone(quote["post_market"])
        self.assertIsNone(quote["overnight"]["as_of"])
        self.assertIsNone(quote["overnight"]["prev_close"])
        request = json.loads(self.run_cli.call_args.kwargs["input"])
        self.assertEqual(request["method"], "quote.quote")

    def test_zero_temperature_survives_missing_time(self):
        self.response({"temperature": 0}, rpc=True)
        self.assertEqual(self.feed.temperature(), {"value": 0, "as_of": None})

    def test_index_quotes_survive_missing_and_zero_filled_rows(self):
        self.response([None, {"symbol": ".NDX.US", "last_done": "0"},
                       {"symbol": ".SPX.US", "last_done": "7251.68", "prev_close": "6910.39",
                        "timestamp": "2026-11-23T16:16:55Z"}], rpc=True)
        ndx, spx = self.feed.quotes([".SPX.US", ".NDX.US", ".VIX.US"])
        self.assertIsNone(ndx["last_price"])
        self.assertEqual(spx["last_price"], 7251.68)
        self.assertEqual(spx["as_of"], "2026-11-23T16:16:55+00:00")

    def test_cn_temperature_uses_own_market_time_and_components(self):
        self.response({"temperature": 48, "valuation": 50, "sentiment": 45,
                       "timestamp": "2026-11-23T21:20:05+08:00"}, rpc=True)
        self.assertEqual(self.feed.temperature("CN"),
                         {"value": 48, "valuation": 50, "sentiment": 45,
                          "as_of": "2026-11-23T21:20:05+08:00"})
        request = json.loads(self.run_cli.call_args.kwargs["input"])
        self.assertEqual(request["params"], {"market": "CN"})

    def test_recent_daily_history_keeps_midnight_as_period_label(self):
        self.response([{"temperature": "27", "time": "2026-11-20T05:00:00Z"},
                       {"temperature": "28", "time": "2026-11-17"},
                       {"temperature": "53", "time": "2026-11-23T05:00:00Z"},
                       {"temperature": 10, "time": "invalid"},
                       {"temperature": 101, "time": "2026-11-18T05:00:00Z"}])
        rows = self.feed.temperature_history(date(2026, 11, 16), date(2026, 11, 22))
        self.assertEqual(rows, [{"date": "2026-11-17", "value": 28, "as_of": None,
                                 "period_timestamp": None},
                                {"date": "2026-11-20", "value": 27, "as_of": None,
                                 "period_timestamp": "2026-11-20T05:00:00+00:00"}])

    def test_rpc_errors_and_login_diagnostics_are_safe(self):
        self.response({"id": 1, "error": {"message": "private upstream diagnostic"}})
        with self.assertRaisesRegex(ProviderError, "^longbridge_request_failed$"):
            self.feed.temperature()
        self.run_cli.return_value = subprocess.CompletedProcess(
            [], 1, "", "Not authenticated. Please run longbridge auth login. Details: PRIVATE"
        )
        with self.assertRaisesRegex(ProviderError, "^longbridge_login_required$"):
            self.feed.news("NVDA.US")

    def test_news_urls_and_dates(self):
        self.response([{"title": "A", "published_at": "1795448400", "url": "https://example.com/a",
                        "source": "发布机构"},
                       {"title": "B", "published_at": "2026-11-23", "url": "javascript:alert(1)"}])
        a, b = self.feed.news("NVDA.US")
        self.assertEqual(a["published_at"], "2026-11-23T15:40:00+00:00")
        self.assertEqual(a["url"], "https://example.com/a")
        self.assertEqual(a["source"], "发布机构")
        self.assertEqual(b["source"], "长桥资讯")
        self.assertIsNone(b["published_at"])
        self.assertIsNone(b["url"])

    def test_missing_calendar_is_not_a_closed_day(self):
        self.response({"trading_days": []})
        with self.assertRaisesRegex(ProviderError, "^invalid_longbridge_response$"):
            self.feed.trading_days(date(2026, 11, 23), date(2026, 11, 24))

    def test_bound_wait(self):
        self.run_cli.side_effect = subprocess.TimeoutExpired(cmd="longbridge", timeout=8)
        with self.assertRaisesRegex(ProviderError, "^longbridge_timeout$"):
            self.feed.quotes(["NVDA.US"])
