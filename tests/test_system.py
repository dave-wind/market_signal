from __future__ import annotations

import copy
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from market_signal.api import app
from market_signal.backtest import backtest, trade_exit, wilson
from market_signal.engine import analyze, completed_views, required_symbols
from market_signal.models import AnalyzeRequest, BacktestRequest, Bundle, Candle, Fundamentals, InstrumentProfile, Listing, Observation, Quote
from market_signal.providers import DEMO_DATA, load_bundle
from market_signal.workflow import mcp_plan, normalize_mcp, screen

ASOF = datetime.fromisoformat("2026-11-06T10:30:00-05:00")


def fixture():
    days, d = [], date(2026, 11, 5)
    while len(days) < 250:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.reverse()
    bars = [Candle(date=d, open=(p := 40 * 1.003 ** i) * .998, high=p * 1.001,
                   low=p * .995, close=p, volume=5_000_000) for i, d in enumerate(days)]
    symbols = ["SPY.US", "QQQ.US", "RSP.US", "SOXX.US", "NVDA.US", "AMD.US", "QLD.US", "SOXL.US", "NEWCO.US"]
    quote = Quote(timestamp=ASOF, last=bars[-1].high * 1.0002, previous_close=bars[-1].close,
                  open=bars[-1].close, high=bars[-1].high * 1.002, low=bars[-1].close)
    return Bundle(source="provided", fetched_at=ASOF, adjustment="forward", session="regular",
                  bars={s: list(bars) for s in symbols}, quotes={s: quote.model_copy() for s in symbols},
                  macro={"vix": Observation(value=18, timestamp=ASOF, source="test", unit="index_points", max_age_seconds=180)},
                  listings={"NEWCO.US": Listing(exchange="NASD")},
                  instrument_profiles={"NEWCO.US": InstrumentProfile(kind="stock", source="test", benchmark="SPY.US")})


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.bundle = fixture()

    def request(self, symbol="NVDA", **kwargs):
        return AnalyzeRequest(symbol=symbol, as_of=ASOF, **kwargs)

    def test_partial_current_daily_bar_never_changes_indicators(self):
        before = analyze(self.bundle, self.request())
        altered = self.bundle.model_copy(deep=True)
        for symbol in altered.bars:
            altered.bars[symbol].append(Candle(date=ASOF.date(), open=1, low=1, high=10000, close=9000, volume=1e12))
        after = analyze(altered, self.request())
        self.assertEqual(before["features"], after["features"])
        self.assertEqual(before["market"]["score"], after["market"]["score"])

    def test_future_daily_bars_do_not_leak(self):
        altered = self.bundle.model_copy(deep=True)
        for rows in altered.bars.values():
            rows.append(Candle(date=date(2030, 1, 1), open=1, high=1, low=1, close=1, volume=1))
        self.assertEqual(analyze(altered, self.request())["features"], analyze(self.bundle, self.request())["features"])

    def test_stale_quote_blocks_entry(self):
        self.bundle.quotes["NVDA.US"].timestamp -= timedelta(minutes=10)
        result = analyze(self.bundle, self.request())
        self.assertEqual(result["decision"], "blocked_data")
        self.assertIsNone(result["entry_plan"])

    def test_future_quote_blocks_entry(self):
        self.bundle.quotes["NVDA.US"].timestamp += timedelta(minutes=10)
        self.assertEqual(analyze(self.bundle, self.request())["decision"], "blocked_data")

    def test_replay_is_never_actionable_now(self):
        result = analyze(self.bundle, self.request())
        self.assertTrue(result["signal_eligible"])
        self.assertFalse(result["actionable_now"])
        self.assertIsNone(result["probability_up"])
        self.assertFalse(result["score_is_probability"])

    def test_risk_remaining_and_caps(self):
        result = analyze(self.bundle, self.request())
        self.assertLessEqual(result["entry_plan"]["notional_usd"], 2000)
        self.assertLessEqual(result["entry_plan"]["planned_loss_to_stop_usd"], 100)
        blocked = analyze(self.bundle, self.request(current_drawdown_usd=1400, existing_open_risk_usd=100))
        self.assertEqual(blocked["decision"], "blocked_risk")

    def test_soxl_cap_and_holding_period(self):
        r = analyze(self.bundle, self.request("SOXL"))
        self.assertTrue(r["signal_eligible"])
        self.assertLessEqual(r["entry_plan"]["notional_usd"], 500)
        self.assertLessEqual(r["entry_plan"]["max_holding_sessions"], 3)

    def test_leverage_requires_fresh_vix(self):
        self.bundle.macro = {}
        r = analyze(self.bundle, self.request("QLD"))
        self.assertFalse(r["signal_eligible"])
        self.assertEqual(r["market"]["context"]["vix_risk_bucket"], "unknown")

    def test_vix_stress_blocks_leverage(self):
        self.bundle.macro["vix"].value = 35
        self.assertFalse(analyze(self.bundle, self.request("SOXL"))["signal_eligible"])

    def test_dynamic_symbol_outside_sample_list(self):
        self.bundle.universe = ["NEWCO.US"]
        r = screen(self.bundle, profile="technical", as_of=ASOF)
        self.assertEqual(r["evaluated"], 1)
        self.assertTrue(r["all_results"][0]["signal_eligible"])

    def test_missing_fundamentals_never_certifies_quality(self):
        r = screen(self.bundle, ["NEWCO"], profile="quality", as_of=ASOF)
        self.assertEqual(r["all_results"][0]["status"], "pending_fundamentals")
        self.assertFalse(r["eligible_candidates"])

    def test_positive_quality_and_bank_exception(self):
        self.bundle.fundamentals["NEWCO.US"] = Fundamentals(published_date=date(2026, 10, 20), period_end=date(2026, 9, 30),
            fcf_ttm=1e9, fcf_latest_quarter=2e8, revenue_growth_ttm_pct=10, net_margin_ttm_pct=20, source="test",
            sector="Industrials", metrics_as_of=ASOF, currency="USD", cashflow_unit="currency_units")
        self.assertTrue(analyze(self.bundle, self.request("NEWCO", profile="quality"))["signal_eligible"])
        self.bundle.fundamentals["NEWCO.US"].sector = "bank"
        self.assertFalse(analyze(self.bundle, self.request("NEWCO", profile="quality"))["signal_eligible"])

    def test_unknown_instrument_does_not_silently_assume_one_x(self):
        self.bundle.instrument_profiles = {}
        self.assertFalse(analyze(self.bundle, self.request("NEWCO"))["signal_eligible"])

    def test_same_date_report_without_release_time_is_not_used(self):
        self.bundle.fundamentals["NEWCO.US"] = Fundamentals(published_date=ASOF.date(), period_end=date(2026, 9, 30),
            fcf_ttm=1e9, fcf_latest_quarter=2e8, revenue_growth_ttm_pct=10, net_margin_ttm_pct=20, source="test")
        r = analyze(self.bundle, self.request("NEWCO", profile="quality"))
        self.assertFalse(r["signal_eligible"])

    def test_missing_market_session_not_forward_filled(self):
        self.bundle.bars["RSP.US"].pop()
        with self.assertRaisesRegex(ValueError, "do not match"):
            analyze(self.bundle, self.request())

    def test_invalid_ohlc_rejected(self):
        with self.assertRaises(ValidationError):
            Candle(date=date(2026, 1, 1), open=11, high=10, low=8, close=9, volume=100)

    def test_duplicate_dates_rejected(self):
        raw = self.bundle.model_dump(mode="json")
        raw["bars"]["NVDA.US"].append(raw["bars"]["NVDA.US"][-1])
        with self.assertRaises(ValidationError):
            Bundle.model_validate(raw)


class BacktestTests(unittest.TestCase):
    def test_stop_gap_fills_at_open(self):
        bars = [Candle(date=date(2026, 1, 1), open=100, high=101, low=99, close=100, volume=1),
                Candle(date=date(2026, 1, 2), open=80, high=85, low=75, close=82, volume=1)]
        _, price, reason = trade_exit(bars, 0, 95, 110, 2, 0)
        self.assertEqual(price, 80)
        self.assertEqual(reason, "gap_below_stop")

    def test_same_bar_stop_target_conservative(self):
        bars = [Candle(date=date(2026, 1, 1), open=100, high=120, low=90, close=110, volume=1)]
        _, price, reason = trade_exit(bars, 0, 95, 110, 1, .001)
        self.assertAlmostEqual(price, 95 * .999)
        self.assertEqual(reason, "stop_first_conservative")

    def test_no_same_day_fills_or_overlapping_trades(self):
        r = backtest(fixture(), BacktestRequest(symbol="NVDA"))
        self.assertGreater(r["overall"]["trades"], 0)
        self.assertIsNone(r["probability_up"])
        for t in r["trades"]:
            self.assertLess(t["signal_date"], t["entry_date"])
            self.assertIn(t["label"], ("profitable_after_costs", "nonpositive_after_costs"))
            if t["phase"] == "holdout":
                self.assertGreaterEqual(t["signal_date"], r["split_date"])
        for a, b in zip(r["trades"], r["trades"][1:]):
            self.assertLess(a["exit_date"], b["entry_date"])

    def test_wilson_bounds(self):
        lo, hi = wilson(5, 10)
        self.assertLess(lo, .5)
        self.assertGreater(hi, .5)
        self.assertIsNone(wilson(0, 0))


class IntegrationTests(unittest.TestCase):
    def test_mcp_truncation_is_not_accepted(self):
        with self.assertRaisesRegex(ValueError, "truncated"):
            normalize_mcp({"quotes": {"content": [{"type": "text", "text": "[TRUNCATED]"}]}})

    def test_mcp_plan_has_dynamic_screener(self):
        r = mcp_plan()
        self.assertIn("screener_search", r["discovery"]["tool"])
        self.assertNotIn("NVDA.US", r["market_quotes"]["arguments"]["symbols"])

    def test_snapshot_end_to_end(self):
        bundle = load_bundle(DEMO_DATA)
        at = bundle.fetched_at
        result = analyze(bundle, AnalyzeRequest(symbol="NVDA", as_of=at))
        self.assertEqual(result["features"]["date"], "2026-11-05")
        self.assertEqual(result["decision"], "wait")
        self.assertIn("vix", result["market"]["context"]["observations"])

    def test_manually_added_be_uses_the_same_engine(self):
        b = load_bundle(DEMO_DATA)
        r = analyze(b, AnalyzeRequest(symbol="BE", profile="quality", as_of=b.fetched_at))
        self.assertEqual(r["symbol"], "BE.US")
        self.assertEqual(r["decision"], "blocked_data")
        self.assertIn("quality_data_unverified_or_unavailable_asof", r["data_quality"]["blocking_reasons"])
        self.assertLess(b.fundamentals["BE.US"].fcf_latest_quarter, 0)
        self.assertIn("BE.US", b.manual_symbols)

    def test_fastapi_health_schema_validation_and_dynamic_symbol(self):
        client = TestClient(app)
        self.assertEqual(client.get("/health").status_code, 200)
        self.assertIn("/v1/screen", client.get("/openapi.json").json()["paths"])
        self.assertEqual(client.post("/v1/analyze", json={"symbol": "NVDA", "risk_per_trade_usd": -1}).status_code, 422)
        with patch("market_signal.api.current_bundle", return_value=fixture()):
            r = client.post("/v1/analyze", json={"symbol": "NEWCO", "as_of": ASOF.isoformat()})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["symbol"], "NEWCO.US")


if __name__ == "__main__":
    unittest.main()
