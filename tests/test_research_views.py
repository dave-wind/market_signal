import json
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

from market_signal.api import app
from market_signal.public_indicators import PublicIndicatorError, _gold_observation
from market_signal.study import market_watch
from market_signal import research_service as service
from market_signal.research_models import CnnReading, StockSignal
from pydantic import ValidationError


class ResearchViewTests(unittest.TestCase):
    def test_market_threshold_needs_aligned_regular_confirmation(self):
        context = {"mode": "live", "calendar": {"session": "regular"},
                   "effective_cnn": {"value": 25, "freshness": "fresh"},
                   "data_policy": {"max_quote_skew_seconds": 60},
                   "quotes": [{"symbol": sym, "regular": {"as_of": "2026-11-23T12:01:00-05:00",
                              "freshness": "fresh", "change_pct": 1.0}} for sym in [".SPX.US", ".NDX.US"]]}
        self.assertEqual(market_watch(context)["phase"], "rebound_watch")
        context["quotes"][0]["regular"]["as_of"] = "2026-11-23T12:02:01-05:00"
        self.assertEqual(market_watch(context)["phase"], "fear_watch")
        for q in context["quotes"]:
            q["regular"].update(change_pct=-1, as_of="2026-11-23T12:01:00-05:00")
        context["effective_cnn"]["value"] = 75
        self.assertEqual(market_watch(context)["phase"], "pullback_watch")
        context["effective_cnn"]["freshness"] = "stale"
        self.assertEqual(market_watch(context)["phase"], "insufficient_data")

    def test_week_bounds_page_and_non_watchlist_symbol(self):
        client = TestClient(app)
        for path in ["/signals", "/calendar", "/assets/app.js", "/assets/echarts-6.1.0.min.js"]:
            self.assertEqual(client.get(path).status_code, 200)
        for weeks in (0, 3):
            self.assertEqual(client.get(f"/v1/calendar?weeks={weeks}").status_code, 422)
        dated = {"weeks": 2, "start": "2026-11-23", "end": "2026-12-06", "days": [],
                 "as_of": "2026-11-23T15:00:00Z", "status": "partial"}
        with patch.object(service, "calendar", return_value=dated) as calendar:
            self.assertEqual(client.get("/v1/calendar?start=2026-11-23&weeks=2").json(), dated)
            calendar.assert_called_once_with(date(2026,11,23), 2)
        reading = {"symbol": "AAPL.US", "signal": "insufficient_data", "phase": "unknown", "data": {},
                   "as_of": dated["as_of"], "model_version": "test", "score": None, "score_date": None, "probability_up": None}
        with patch.object(service, "stock_reading", return_value=reading) as lookup:
            self.assertEqual(client.get("/v1/sentiment/US.AAPL").json()["symbol"], "AAPL.US")
            lookup.assert_called_once_with("AAPL.US")
        with patch.object(service, "stock_reading", side_effect=LookupError):
            self.assertEqual(client.get("/v1/sentiment/US.ZZZZZZ").status_code, 404)

    def test_gold_requires_xau_usd_and_source_time(self):
        now = datetime.now(timezone.utc)
        row = {"price": 100.5, "updatedAt": now.isoformat(), "symbol": "XAU", "currency": "USD"}
        self.assertEqual(_gold_observation(json.dumps(row), now)["value"], 100.5)
        for invalid in ({"symbol":"GLD"}, {"currency":"EUR"}, {"price":False}, {"updatedAt":"2099-04-01T00:00:00Z"}):
            with self.subTest(invalid=invalid), self.assertRaises(PublicIndicatorError):
                _gold_observation(json.dumps({**row, **invalid}), now)

    def test_dynamic_brief_marks_only_themes_with_direct_membership(self):
        client = TestClient(app)
        board = {"themes": [
            {"id": "compute", "members": [{"symbol": "NVDA.US"}, {"symbol": "AMD.US"}]},
            {"id": "semiconductors", "members": [{"symbol": "SOXX.US"}]}]}
        with (patch.object(service, "themes", return_value=board), patch.object(service, "calendar", return_value={}),
              patch.object(service, "macro", return_value={}), patch.object(service, "connect_from_env"),
              patch.object(service, "validation_summary"), patch.object(service, "market_context", return_value={"news_symbol": "NVDA.US"}),
              patch.object(service, "stock_reading", return_value={"symbol": "NVDA.US"}) as stock,
              patch("market_signal.study.research_brief", return_value={})):
            result = service.brief("US.NVDA")
            self.assertEqual(result["sectors"], board)
            self.assertEqual(result["sample_theme_ids"], ["compute"])
            stock.assert_called_once_with("NVDA.US", {"news_symbol": "NVDA.US"})
            self.assertEqual(result["storage"]["backend"], "mysql")
        self.assertEqual(client.get("/v1/research/brief/HK.700").status_code, 422)

    def test_invalid_source_values_cannot_become_research_evidence(self):
        for reading in ({"value": 101, "as_of": "2026-11-23T15:00:00Z", "freshness": "fresh"},
                        {"value": 50, "as_of": None, "freshness": "fresh"}):
            with self.assertRaises(ValidationError):
                CnnReading.model_validate(reading)
        with self.assertRaises(ValidationError):
            StockSignal.model_validate({"symbol":"NVDA.US","as_of":"2026-11-24T11:30:00-05:00",
                "score":91.67,"score_date":None,"signal":"sell_watch","phase":"greed","data":{},
                "model_version":"price-sentiment/1.0.0","probability_up":None})
