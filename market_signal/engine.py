from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .indicators import features
from .models import AnalyzeRequest, Bundle, canonical
from .context import macro_panel, quality_checks, price_proxy_panel
from .explanation import explain

NY = ZoneInfo("America/New_York")
MARKET_SYMBOLS = ("SPY.US", "QQQ.US", "RSP.US")
VERSION = "rules-0.2.1"
INSTRUMENTS = {
    "QLD.US": {"kind": "daily_leveraged_etf", "leverage": 2, "benchmark": "QQQ.US", "cap": 0.15},
    "SOXL.US": {"kind": "daily_leveraged_etf", "leverage": 3, "benchmark": "SOXX.US", "cap": 0.05},
    "NVDA.US": {"kind": "stock", "leverage": 1, "benchmark": "SOXX.US", "cap": 0.20},
    "AMD.US": {"kind": "stock", "leverage": 1, "benchmark": "SOXX.US", "cap": 0.20},
}


def instrument(symbol, bundle=None):
    if symbol in INSTRUMENTS:
        return dict(INSTRUMENTS[symbol])
    if bundle and symbol in bundle.instrument_profiles:
        result = bundle.instrument_profiles[symbol].model_dump()
        result["cap"] = {1: 0.20, 2: 0.15, 3: 0.05}[result["leverage"]]
        return result
    if symbol in ("SPY.US", "QQQ.US", "RSP.US", "SOXX.US"):
        return {"kind": "etf", "leverage": 1, "benchmark": "SPY.US", "cap": 0.20}
    return {"kind": "unverified", "leverage": 1, "benchmark": "SPY.US", "cap": 0}


def required_symbols(symbol, bundle=None):
    return sorted(set((*MARKET_SYMBOLS, symbol, instrument(symbol, bundle)["benchmark"])))


def completed_views(bundle: Bundle, as_of: datetime) -> dict:
    # A frozen intraday candle does not become a completed candle tomorrow.
    local = min(as_of, bundle.fetched_at).astimezone(NY)
    # Conservatively wait until 16:00 ET even on early-close days. No partial day
    # is ever allowed into daily indicators. Holiday/calendar gaps are not filled.
    include_today = local.time().replace(tzinfo=None) >= time(16, 0)
    return {symbol: [b for b in bars if b.date < local.date() or (include_today and b.date == local.date())]
            for symbol, bars in bundle.bars.items()}


def market_state(fs: dict) -> dict:
    spy, qqq, rsp = [fs[s] for s in MARKET_SYMBOLS]
    breadth = rsp["return_20d"] - spy["return_20d"]
    rules = [
        ("spy_above_sma50", spy["close"] > spy["sma50"], 15),
        ("spy_above_sma200", spy["close"] > spy["sma200"], 10),
        ("qqq_above_sma20", qqq["close"] > qqq["sma20"], 20),
        ("qqq_sma20_rising", qqq["sma20_slope_5d"] > 0, 15),
        ("rsp_above_sma20", rsp["close"] > rsp["sma20"], 15),
        ("breadth_not_severely_lagging", breadth >= -0.02, 10),
        ("qqq_positive_5d", qqq["return_5d"] > 0, 5),
        ("qqq_volatility_below_35pct", qqq["volatility_20d_annualized"] < 0.35, 10),
    ]
    panic = qqq["return_1d"] <= -0.04 or (qqq["return_5d"] <= -0.08 and qqq["close"] < qqq["sma5"])
    recovering = qqq["close"] > qqq["sma5"] and qqq["higher_low"] and spy["close"] > spy["sma5"]
    risk_on = qqq["close"] > qqq["sma20"] and qqq["sma20_slope_5d"] > 0 and spy["close"] > spy["sma50"]
    if panic:
        regime = "panic"
    elif risk_on:
        regime = "risk_on"
    elif recovering:
        regime = "recovery"
    elif qqq["close"] < qqq["sma20"] and qqq["sma20_slope_5d"] < 0:
        regime = "risk_off"
    else:
        regime = "mixed"
    return {"regime": regime, "score": sum(weight for _, passed, weight in rules if passed),
            "score_is_probability": False, "data_through": qqq["date"],
            "breadth_relative_return_20d": breadth,
            "checks": [{"code": code, "passed": bool(passed), "weight": weight} for code, passed, weight in rules],
            "proxies": {s: fs[s] for s in MARKET_SYMBOLS},
            "scope": "Price/volume regime only; does not identify the economic cycle or predict a market top."}


def evaluate_setup(fs: dict, symbol: str, strategy: str, meta=None) -> dict:
    meta = meta or instrument(symbol)
    f, benchmark = fs[symbol], fs[meta["benchmark"]]
    market = market_state(fs)
    relative = f["return_20d"] - benchmark["return_20d"]
    score_rules = [
        ("above_sma20", f["close"] > f["sma20"], 20),
        ("sma5_above_sma10", f["sma5"] > f["sma10"], 15),
        ("sma20_rising", f["sma20_slope_5d"] > 0, 15),
        ("relative_strength_20d", relative >= 0, 15),
        ("strong_close", f["close_location"] >= 0.60, 10),
        ("up_day_with_volume", f["return_1d"] > 0 and f["volume_ratio_20d"] >= 1.2, 10),
        ("higher_low", f["higher_low"], 10),
        ("positive_5d", f["return_5d"] > 0, 5),
    ]
    score = sum(weight for _, passed, weight in score_rules if passed)
    if strategy == "trend":
        conditions = [
            ("market_supports_trend", market["regime"] in ("risk_on", "recovery", "mixed") and market["score"] >= 55),
            ("stock_trend_repaired", f["close"] > f["sma20"] and f["sma20_slope_5d"] > 0),
            ("score_at_least_65", score >= 65),
        ]
        underlying_ok = benchmark["close"] > benchmark["sma20"] and benchmark["sma20_slope_5d"] > 0
    else:
        conditions = [
            ("market_rebounding", market["regime"] in ("recovery", "risk_on")),
            ("recent_drawdown_at_least_8pct", f["drawdown_63d"] <= -0.08),
            ("two_higher_lows", f["two_higher_lows"]),
            ("closed_above_previous_high_and_sma5", f["above_previous_high"] and f["close"] > f["sma5"]),
        ]
        underlying_ok = benchmark["two_higher_lows"] and benchmark["close"] > benchmark["sma5"]
    if meta["leverage"] > 1:
        conditions.append(("unlevered_benchmark_confirmed", underlying_ok))
    # A one-session buy-stop setup, not a market order or a fair-value estimate.
    entry = f["high"] + 0.05 * f["atr14"]
    stop = max(f["swing_low_3d"] - 0.15 * f["atr14"], entry - 2 * f["atr14"])
    distance = entry - stop
    max_stop = {1: 0.12, 2: 0.18, 3: 0.25}[meta["leverage"]]
    conditions.append(("stop_distance_acceptable", distance > 0 and distance / entry <= max_stop))
    conditions.append(("liquid_at_least_20m_usd_daily", f["average_dollar_volume20"] >= 20_000_000))
    conditions.append(("instrument_classification_verified", meta["kind"] != "unverified"))
    return {"symbol": symbol, "strategy": strategy, "instrument": meta, "market": market,
            "score": score, "score_is_probability": False, "probability_up": None,
            "features": {**f, "relative_return_20d": relative},
            "evidence": [{"code": code, "passed": bool(passed), "weight": weight} for code, passed, weight in score_rules],
            "conditions": [{"code": code, "passed": bool(passed)} for code, passed in conditions],
            "signal_eligible": all(passed for _, passed in conditions),
            "levels": {"entry_trigger": entry, "max_entry": entry + 0.4 * f["atr14"],
                       "stop": stop, "target_2r": entry + 2 * distance,
                       "basis": "Last completed daily bar; target is a mechanical exit, not a forecast.",
                       "valid_for_next_trading_session_only": True}}


def aligned_features(views: dict, symbols: list[str]) -> dict:
    missing = [s for s in symbols if s not in views or len(views[s]) < 205]
    if missing:
        raise ValueError("Insufficient history (205 completed bars required): " + ", ".join(missing))
    dates = {views[s][-1].date for s in symbols}
    if len(dates) != 1:
        raise ValueError("Benchmark and stock last completed session dates do not match")
    windows = {tuple(b.date for b in views[s][-205:]) for s in symbols}
    if len(windows) != 1:
        raise ValueError("Benchmark and stock historical session dates do not match")
    return {s: features(views[s]) for s in symbols}


def analyze(bundle: Bundle, request: AnalyzeRequest) -> dict:
    symbol = canonical(request.symbol)
    now = request.as_of or datetime.now(timezone.utc)
    if now > datetime.now(timezone.utc) + timedelta(seconds=10):
        raise ValueError("as_of cannot be in the future")
    replay = request.as_of is not None
    symbols = required_symbols(symbol, bundle)
    views = completed_views(bundle, now)
    result = evaluate_setup(aligned_features(views, symbols), symbol, request.strategy, instrument(symbol, bundle))
    result["profile"] = request.profile
    result["quality_checks"] = quality_checks(bundle, symbol, now) if request.profile == "quality" else []
    result["quality_model_status"] = ("unsupported_financial_sector" if any(
        c["code"] == "bank_insurer_requires_different_quality_model" and not c["passed"]
        for c in result["quality_checks"]) else "corporate_fcf_rules" if request.profile == "quality" else "not_requested")
    if result["quality_checks"]:
        result["conditions"].extend(result["quality_checks"])
        result["signal_eligible"] = result["signal_eligible"] and all(c["passed"] for c in result["quality_checks"])
    panel = macro_panel(bundle, now)
    result["market"]["context"] = panel
    result["market"]["price_proxies"] = price_proxy_panel(views, bundle.universe)
    if result["instrument"]["leverage"] > 1 and panel["vix_risk_bucket"] in ("stress", "unknown"):
        result["conditions"].append({"code": "fresh_vix_below_30_for_leverage", "passed": False})
        result["signal_eligible"] = False
    warnings = ["Rules are research hypotheses, not calibrated probabilities.",
                "Daily signals cannot confirm a five-minute intraday reversal.",
                "Event calendar coverage is partial; absence of an event is not clearance."]
    blocks = []
    if bundle.fetched_at > now + timedelta(seconds=2):
        blocks.append("snapshot_from_future")
    quote = bundle.quotes.get(symbol)
    ages = {}
    for s in symbols:
        q = bundle.quotes.get(s)
        if q is None:
            blocks.append(f"missing_quote:{s}")
            continue
        age = (now - q.timestamp).total_seconds()
        ages[s] = age
        if age < -2:
            blocks.append(f"future_quote:{s}")
        elif age > request.max_quote_age_seconds:
            blocks.append(f"stale_quote:{s}")
    if now > bundle.fetched_at + timedelta(days=7):
        blocks.append("snapshot_older_than_7_days")
    last_date = views[symbol][-1].date
    if (now.astimezone(NY).date() - last_date).days > 4:
        blocks.append("daily_history_stale")
    intraday = {}
    for s in MARKET_SYMBOLS:
        q = bundle.quotes.get(s)
        if q and -2 <= (now - q.timestamp).total_seconds() <= request.max_quote_age_seconds:
            intraday[s] = q.last / q.previous_close - 1
    if "QQQ.US" in intraday and "RSP.US" in intraday:
        if intraday["QQQ.US"] > 0.01 and intraday["RSP.US"] <= 0:
            warnings.append("Intraday rally is concentrated in Nasdaq weights; equal-weight breadth has not confirmed.")
    result["market"]["intraday_returns_unconfirmed"] = intraday
    event_symbols = [symbol] + (["NVDA.US", "AMD.US"] if result["instrument"]["leverage"] > 1 else [])
    horizon = math.ceil(request.max_holding_sessions * 7 / 5) + 1
    upcoming = [{"symbol": s, "date": d.isoformat()} for s in event_symbols for d in bundle.event_calendar.get(s, [])
                if 0 <= (d - now.astimezone(NY).date()).days <= horizon]
    if upcoming:
        result["conditions"].append({"code": "no_known_event_within_holding_window", "passed": False})
        result["signal_eligible"] = False
        warnings.append("Known earnings/event falls inside the proposed holding window.")
    levels = result["levels"]
    actual_price = quote.last if quote and quote.timestamp <= now + timedelta(seconds=2) else None
    extended = actual_price is not None and actual_price > levels["max_entry"]
    if extended:
        result["signal_eligible"] = False
        result["conditions"].append({"code": "not_chasing_extended_price", "passed": False})
    remaining = max(0, request.total_loss_budget_usd - request.current_drawdown_usd - request.existing_open_risk_usd)
    per_trade = min(request.risk_per_trade_usd, request.account_usd * 0.01, remaining)
    entry = max(levels["entry_trigger"], actual_price or 0) if not extended else levels["entry_trigger"]
    risk_per_share = entry - levels["stop"]
    notional_cap = request.account_usd * result["instrument"]["cap"]
    shares = math.floor(min(per_trade / risk_per_share, notional_cap / entry,
                            request.available_cash_usd / entry)) if risk_per_share > 0 else 0
    if result["instrument"]["kind"] == "unverified":
        blocks.append("instrument_classification_unverified")
    if request.profile == "quality" and any(not c["passed"] for c in result["quality_checks"] if c["code"] in {
        "fundamentals_available", "ttm_metrics_available_asof", "cashflow_currency_and_unit_verified", "sector_available"}):
        blocks.append("quality_data_unverified_or_unavailable_asof")
    if blocks:
        decision = "blocked_data"
    elif remaining <= 0 or shares < 1:
        decision = "blocked_risk"
    elif not result["signal_eligible"]:
        decision = "wait"
    elif actual_price is not None and actual_price >= levels["entry_trigger"]:
        decision = "entry_signal"
    else:
        decision = "conditional_entry"
    plan = None
    if decision in ("entry_signal", "conditional_entry"):
        plan = {"entry_reference": entry, "shares": shares, "notional_usd": shares * entry,
                "planned_loss_to_stop_usd": shares * risk_per_share,
                "stop": levels["stop"], "target_2r": entry + 2 * risk_per_share,
                "daily_leveraged_exposure_usd": shares * entry * result["instrument"]["leverage"],
                "max_holding_sessions": min(request.max_holding_sessions, 3 if result["instrument"]["leverage"] == 3 else 20),
                "hypothetical_replay": replay,
                "loss_is_not_capped": True}
    if result["instrument"]["leverage"] > 1:
        warnings.append("Daily leverage resets; multi-day return is path-dependent. Related tech positions share risk.")
    if result["instrument"]["kind"] == "unverified":
        warnings.append("Instrument classification is unverified; provide instrument_profiles before considering entry.")
    report = {"schema_version": "1.0", "model_version": VERSION, "research_only": True,
            "strategy_validation": "No established predictive edge; consult the chronological holdout report.", "as_of": now.isoformat(),
            "mode": "replay" if replay else "current", "source": bundle.source,
            **result, "decision": decision, "actionable_now": not replay and decision == "entry_signal",
            "research_status": "data_insufficient" if decision == "blocked_data" else "condition_triggered" if decision == "entry_signal" else "research_candidate" if decision == "conditional_entry" else "waiting",
            "data_quality": {"blocking_reasons": blocks, "quote_age_seconds": ages,
                             "completed_bar_through": last_date.isoformat(), "fetched_at": bundle.fetched_at.isoformat()},
            "entry_plan": plan, "remaining_loss_budget_usd": remaining,
            "known_events_in_window": upcoming, "warnings": warnings,
            "probability_method": "Not estimated. Use out-of-sample backtest evidence; score is not win probability."}
    report["explanation"] = explain(report, bundle)
    return report
