import copy
import unittest
from datetime import timedelta

from pydantic import ValidationError
from market_signal.engine import analyze
from market_signal.models import AnalyzeRequest, Fundamentals
from market_signal.context import quality_checks
from market_signal.workflow import normalize_mcp, screen, unwrap
from test_system import fixture, ASOF


def financial_payload():
    periods = [("2026-09-30", "2026-10-20"), ("2026-06-30", "2026-07-20"),
               ("2026-03-31", "2026-04-20"), ("2025-12-31", "2026-01-20")]
    return {"fetched_at": ASOF.isoformat(), "cashflow_metadata": {"X.US": {
        "basis": "discrete_quarter", "unit": "currency_units"}},
        "cash_flows": {"X.US": {"report": "qf", "currency": "USD", "list": [
            {"fp_end": end, "rpt_date": pub, "fields": [
                {"field": "cash_oper", "value": "100"}, {"field": "capex", "value": "-20"}]}
            for end, pub in periods]}}}


class AuditTests(unittest.TestCase):
    def test_frozen_partial_bar_does_not_become_complete_next_day(self):
        from market_signal.models import Candle
        b = fixture()
        for rows in b.bars.values():
            rows.append(Candle(date=ASOF.date(), open=100, high=100, low=100, close=100, volume=1))
        from market_signal.engine import completed_views
        views = completed_views(b, ASOF + timedelta(days=1))
        self.assertEqual(views['NVDA.US'][-1].date.isoformat(), '2026-11-05')

    def test_summary_explains_stale_data_and_limits_without_changing_decision(self):
        from fastapi.testclient import TestClient
        from unittest.mock import patch
        from market_signal.api import app
        from market_signal.providers import load_bundle, DEMO_DATA
        with patch('market_signal.api.current_bundle', return_value=load_bundle(DEMO_DATA)):
            client = TestClient(app)
            full = client.get('/v1/analyze/NVDA').json()
            summary = client.get('/v1/analyze/NVDA?view=summary').json()
        self.assertEqual(full['decision'], summary['decision_code'])
        self.assertEqual(summary['data']['completed_daily_bar_date'], '2026-11-05')
        self.assertIsNone(summary['position'])
        self.assertIn('NVDA.US', summary['data']['stale_quote_symbols'])
        self.assertTrue(summary['still_requires_judgment'])
        self.assertTrue(all('meaning' in c for c in summary['unmet_conditions']))

    def test_vix_wrong_unit_cannot_enable_leverage(self):
        b = fixture()
        b.macro["vix"].unit = "ETF_price_USD"
        r = analyze(b, AnalyzeRequest(symbol="SOXL", as_of=ASOF))
        self.assertFalse(r["signal_eligible"])
        self.assertEqual(r["market"]["context"]["observations"]["vix"]["status"], "invalid_unit")

    def test_adjustment_provenance_required(self):
        with self.assertRaisesRegex(ValueError, "provenance"):
            normalize_mcp({"candles": {"X.US": [["2026-11-01",1,1,1,1,1]]}})

    def test_bank_and_insurer_models_explicitly_unsupported(self):
        for sector in ("bank", "保险", "Life Insurer", "Financials"):
            b = fixture()
            b.fundamentals["NEWCO.US"] = Fundamentals(published_date="2026-10-20", period_end="2026-09-30",
                fcf_ttm=100, fcf_latest_quarter=20, revenue_growth_ttm_pct=10, net_margin_ttm_pct=20,
                sector=sector, source="test", currency="USD", cashflow_unit="currency_units", metrics_as_of=ASOF)
            r = analyze(b, AnalyzeRequest(symbol="NEWCO", profile="quality", as_of=ASOF))
            self.assertFalse(r["signal_eligible"])
            self.assertEqual(r["quality_model_status"], "unsupported_financial_sector")

    def test_structured_truncation_rejected_inside_envelope(self):
        with self.assertRaisesRegex(ValueError, "truncated"):
            unwrap({"content": [{"type": "text", "text": '{"_truncated":{"cuts":["items"]}}'}]})

    def test_interior_missing_session_rejected(self):
        b = fixture()
        b.bars["RSP.US"].pop(-10)
        with self.assertRaisesRegex(ValueError, "historical session"):
            analyze(b, AnalyzeRequest(symbol="NVDA", as_of=ASOF))

    def test_future_snapshot_blocks(self):
        b = fixture()
        b.fetched_at += timedelta(days=1)
        self.assertIn("snapshot_from_future", analyze(b, AnalyzeRequest(symbol="NVDA", as_of=ASOF))["data_quality"]["blocking_reasons"])

    def test_no_universe_does_not_scan_proxy_bars(self):
        self.assertEqual(screen(fixture(), profile="technical", as_of=ASOF)["requested_symbols"], 0)

    def test_explicit_cashflow_basis_required(self):
        p = financial_payload()
        p.pop("cashflow_metadata")
        self.assertFalse(normalize_mcp(p).fundamentals)

    def test_four_quarters_sum_signed_capex(self):
        f = normalize_mcp(financial_payload()).fundamentals["X.US"]
        self.assertEqual(f.fcf_ttm, 320)
        self.assertEqual(f.fcf_latest_quarter, 80)

    def test_duplicate_and_missing_quarter_rejected(self):
        for end in ("2026-09-30", "2025-06-30"):
            p = financial_payload()
            p["cash_flows"]["X.US"]["list"][1]["fp_end"] = end
            with self.assertRaisesRegex(ValueError, "consecutive"):
                normalize_mcp(p)

    def test_annual_cashflow_not_ttm_quarters(self):
        p = financial_payload()
        p["cash_flows"]["X.US"]["report"] = "af"
        with self.assertRaisesRegex(ValueError, "quarterly"):
            normalize_mcp(p)

    def test_positive_capex_not_silently_flipped(self):
        p = financial_payload()
        p["cash_flows"]["X.US"]["list"][0]["fields"][1]["value"] = "20"
        with self.assertRaisesRegex(ValueError, "positive capex"):
            normalize_mcp(p)

    def test_screener_membership_does_not_classify_product(self):
        b = normalize_mcp({"screener": {"total": 1, "items": [{"symbol": "X.US"}]},
                           "static_info": [{"symbol": "X.US", "exchange": "NYSE"}]})
        self.assertFalse(b.instrument_profiles)

    def test_future_ttm_metrics_fail_quality(self):
        b = fixture()
        b.fundamentals["NEWCO.US"] = Fundamentals(published_date="2026-10-20", period_end="2026-09-30",
            fcf_ttm=100, fcf_latest_quarter=20, revenue_growth_ttm_pct=10, net_margin_ttm_pct=20,
            sector="Industrials", source="test", currency="USD", cashflow_unit="currency_units",
            metrics_as_of=ASOF+timedelta(days=1))
        r = analyze(b, AnalyzeRequest(symbol="NEWCO", profile="quality", as_of=ASOF))
        self.assertEqual(r["research_status"], "data_insufficient")
        self.assertFalse(r["signal_eligible"])

    def test_publication_before_period_end_rejected(self):
        with self.assertRaises(ValidationError):
            Fundamentals(published_date="2026-09-01", period_end="2026-09-30", fcf_ttm=1,
                         fcf_latest_quarter=1, source="test")
