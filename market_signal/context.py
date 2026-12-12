from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .models import Bundle
from .indicators import features

MACRO_CATALOG = {
    "vix": "SPX option-implied volatility, not CNN Fear & Greed",
    "vix3m": "Three-month implied volatility; compare VIX/VIX3M",
    "vxn": "Nasdaq-100 option-implied volatility",
    "move": "Treasury-market implied volatility",
    "hy_oas_bps": "High-yield option-adjusted spread, basis points; credit stress",
    "us10y_pct": "US 10-year Treasury yield, percent",
    "dxy": "US dollar index",
    "equity_put_call_ratio": "Equity put/call ratio; extremes need historical context",
    "breadth_200dma_pct": "Actual universe percentage above 200-day average; not RSP/SPY",
    "cnn_fear_greed": "CNN composite sentiment measure, separate from VIX",
    "longbridge_temperature": "Longbridge proprietary sentiment score, separate from CNN",
}


def macro_panel(bundle: Bundle, now: datetime):
    rows, available = {}, {}
    for key, description in MACRO_CATALOG.items():
        observation = bundle.macro.get(key)
        if observation is None:
            rows[key] = {"status": "missing", "description": description}
            continue
        age = (now - observation.timestamp).total_seconds()
        status = "fresh" if -2 <= age <= observation.max_age_seconds else "future" if age < -2 else "stale"
        expected_units = {"vix": "index_points", "vix3m": "index_points", "vxn": "index_points",
                          "hy_oas_bps": "bps", "us10y_pct": "percent", "longbridge_temperature": "score_0_100"}
        if key in expected_units and observation.unit != expected_units[key]:
            status = "invalid_unit"
        rows[key] = {**observation.model_dump(mode="json"), "status": status,
                     "age_seconds": age, "description": description}
        if status == "fresh":
            available[key] = observation.value
    vix = available.get("vix")
    if vix is not None and vix <= 0:
        rows["vix"]["status"] = "invalid"
        available.pop("vix")
        vix = None
    risk = "unknown" if vix is None else "stress" if vix >= 30 else "elevated" if vix >= 20 else "normal"
    term = None
    if vix is not None and available.get("vix3m", 0) > 0:
        term = {"spot_to_3m_ratio": vix / available["vix3m"],
                "spot_above_3m": vix > available["vix3m"]}
    return {"observations": rows, "vix_risk_bucket": risk, "vix_term_structure": term,
            "missing": [key for key, row in rows.items() if row["status"] == "missing"],
            "policy": "Fresh VIX >=30 blocks new leveraged entries; other readings are context, not automatic buy signals.",
            "backtest_status": "Optional macro overlay has not been historically backtested; daily-price backtest excludes it."}


def quality_checks(bundle, symbol, now):
    f = bundle.fundamentals.get(symbol)
    if f is None:
        return [{"code": "fundamentals_available", "passed": False, "status": "missing"}]
    local_date = now.astimezone(ZoneInfo("America/New_York")).date()
    sector = (f.sector or "").lower()
    tests = [
        # MCP supplies a publication DATE, not a publication timestamp. Treat
        # same-date reports as unavailable to avoid intraday look-ahead.
        ("report_published_before_asof_date", f.published_date < local_date),
        ("report_no_older_than_180_days", 0 <= (local_date - f.period_end).days <= 180),
        ("ttm_metrics_available_asof", f.metrics_as_of is not None and f.metrics_as_of <= now),
        ("cashflow_currency_and_unit_verified", bool(f.currency) and f.cashflow_unit == "currency_units"),
        ("sector_available", bool(sector)),
        ("fcf_ttm_positive", f.fcf_ttm > 0),
        ("latest_quarter_fcf_positive", f.fcf_latest_quarter > 0),
        ("revenue_growth_at_least_5pct", f.revenue_growth_ttm_pct is not None and f.revenue_growth_ttm_pct >= 5),
        ("net_margin_at_least_10pct", f.net_margin_ttm_pct is not None and f.net_margin_ttm_pct >= 10),
        ("bank_insurer_requires_different_quality_model", not any(x in sector for x in ("bank", "insurance", "insurer", "financial", "银行", "保险", "金融", "资本市场", "消费信贷"))),
    ]
    return [{"code": code, "passed": bool(passed)} for code, passed in tests]


def price_proxy_panel(views, universe):
    labels = {"IWM.US": "Small-cap equity proxy", "SOXX.US": "Unlevered semiconductor proxy",
              "HYG.US": "High-yield bond ETF", "LQD.US": "Investment-grade bond ETF",
              "IEF.US": "7-10 year Treasury ETF; price return is not a yield",
              "TLT.US": "Long-duration Treasury ETF; price return is not a yield",
              "UUP.US": "US dollar futures ETF proxy; not the DXY index itself"}
    proxies = {}
    for symbol, label in labels.items():
        bars = views.get(symbol, [])
        if len(bars) >= 205:
            f = features(bars)
            proxies[symbol] = {"label": label, "date": f["date"], "return_20d": f["return_20d"],
                               "above_sma20": f["close"] > f["sma20"]}
    sample = []
    for symbol in universe:
        if len(views.get(symbol, [])) >= 205:
            f = features(views[symbol])
            sample.append(f["close"] > f["sma200"])
    spread_proxy = None
    if "HYG.US" in proxies and "LQD.US" in proxies:
        spread_proxy = proxies["HYG.US"]["return_20d"] - proxies["LQD.US"]["return_20d"]
    return {"proxies": proxies, "hyg_minus_lqd_return20_proxy": spread_proxy,
            "credit_proxy_caveat": "ETF relative returns are affected by duration and rates; they are not an option-adjusted credit spread.",
            "sample_breadth_above_sma200": sum(sample) / len(sample) if sample else None,
            "sample_breadth_count": len(sample),
            "sample_breadth_caveat": "Only the supplied candidate sample; do not label it total US market breadth."}
