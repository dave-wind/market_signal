"""Codex owns MCP calls; this module owns normalization and reproducible decisions."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

from .models import AnalyzeRequest, Bundle, Candle, Fundamentals, InstrumentProfile, Listing, Observation, Quote, canonical
from .engine import analyze
from .context_provider import daily_basis_matches

PACKED_JQ = "map([.timestamp[0:10], (.open|tonumber), (.high|tonumber), (.low|tonumber), (.close|tonumber), (.volume|tonumber)])"
COARSE_CONDITIONS = [{"key": "marketcap", "min": "100"}, {"key": "netmargin", "min": "10"},
                     {"key": "salesgrowthyoy", "min": "5"}, {"key": "prevclose", "min": "5"}]


def unwrap(value):
    if isinstance(value, dict) and "content" in value:
        if value.get("isError"):
            raise ValueError("MCP export contains a failed call")
        texts = [x["text"] for x in value["content"] if x.get("type") == "text"]
        if not texts or any("[TRUNCATED" in text for text in texts):
            raise ValueError("MCP data is missing or truncated; narrow dates or use packed _jq")
        return unwrap(json.loads(texts[0]))
    if isinstance(value, dict) and (value.get("_truncated") or value.get("isError")):
        raise ValueError("MCP data is failed or truncated; re-fetch using packed _jq")
    return value


def normalize_mcp(payload):
    """Accept actual Longbridge tool JSON or MCP CallToolResult envelopes."""
    if payload.get("candles") and (payload.get("adjustment") != "forward" or payload.get("session") != "regular"):
        raise ValueError("Candles require explicit adjustment=forward and session=regular provenance")
    data = {"source": "longbridge_mcp", "fetched_at": payload.get("fetched_at", datetime.now(timezone.utc)),
            "adjustment": "forward", "session": "regular", "bars": {}, "quotes": {},
            "event_calendar": payload.get("event_calendar", {}), "macro": payload.get("macro", {}),
            "fundamentals": {}, "universe": [], "manual_symbols": payload.get("manual_symbols", []), "universe_total": None, "listings": {},
            "instrument_profiles": payload.get("instrument_profiles", {}),
            "notes": ["MCP supplied by Codex; this Python process does not inherit the chat connector's authorization."] + payload.get("notes", [])}
    for symbol, raw in payload.get("candles", {}).items():
        rows = unwrap(raw)
        candles = {}
        for row in rows:
            if isinstance(row, list):
                d, opening, high, low, close, volume = row
            else:
                if not daily_basis_matches(row, canonical(symbol), "forward"):
                    raise ValueError("Candle metadata conflicts with forward regular-session provenance")
                d, opening, high, low, close, volume = (row["timestamp"][:10], row["open"], row["high"], row["low"], row["close"], row["volume"])
            candle = Candle(date=d, open=opening, high=high, low=low, close=close, volume=volume)
            if candle.date in candles and candles[candle.date] != candle:
                raise ValueError("Conflicting daily candles for the same session")
            candles[candle.date] = candle
        data["bars"][canonical(symbol)] = [candles[day] for day in sorted(candles)]
    for row in unwrap(payload.get("quotes", [])):
        # Unknown/unsupported indices may be omitted by MCP. Never fabricate zeros.
        if float(row.get("last_done") or 0) <= 0:
            continue
        symbol = row["symbol"]
        if symbol == ".VIX.US":
            data["macro"]["vix"] = Observation(value=row["last_done"], timestamp=row["timestamp"],
                                                source="Longbridge .VIX.US", unit="index_points", max_age_seconds=180)
        if all(row.get(k) not in (None, "", "0") for k in ("open", "high", "low", "prev_close")):
            data["quotes"][symbol] = Quote(timestamp=row["timestamp"], last=row["last_done"],
                                           previous_close=row["prev_close"], open=row["open"], high=row["high"], low=row["low"])
    temperature = unwrap(payload.get("temperature", {}))
    if temperature and temperature.get("timestamp") and temperature.get("temperature") is not None:
        data["macro"]["longbridge_temperature"] = Observation(value=temperature["temperature"],
            timestamp=temperature["timestamp"], source="Longbridge proprietary market_temperature",
            unit="score_0_100", max_age_seconds=86400)
    universe = unwrap(payload.get("screener", {}))
    items = universe.get("items", []) if isinstance(universe, dict) else universe
    data["universe"] = list(dict.fromkeys(row["symbol"] for row in items if row["symbol"] not in data["manual_symbols"]))
    data["universe_total"] = universe.get("total") if isinstance(universe, dict) else len(items)
    for row in unwrap(payload.get("static_info", [])):
        data["listings"][row["symbol"]] = Listing(exchange=row["exchange"], name=row.get("name_en", ""))
    indicators = {row["symbol"]: {i["key"].removeprefix("filter_"): i["value"] for i in row.get("indicators", [])} for row in items}
    # Listing venue and screener membership do not establish product type.
    # Codex must supply an evidenced instrument_profiles entry for new symbols.
    for symbol, raw in payload.get("cash_flows", {}).items():
        statement = unwrap(raw)
        periods = statement.get("list", [])[:4]
        if len(periods) < 4 or not periods[0].get("rpt_date"):
            continue
        if statement.get("report") != "qf" or not statement.get("currency"):
            raise ValueError(f"{symbol}: quarterly report and currency required")
        ends = [date.fromisoformat(p["fp_end"]) for p in periods]
        if any(not 60 <= (a - b).days <= 120 for a, b in zip(ends, ends[1:])):
            raise ValueError(f"{symbol}: four distinct consecutive quarters required")
        if any(date.fromisoformat(p["rpt_date"]) < end for p, end in zip(periods, ends)):
            raise ValueError(f"{symbol}: publication precedes reporting period")
        metadata = payload.get("cashflow_metadata", {}).get(symbol, {})
        if metadata.get("basis") != "discrete_quarter" or metadata.get("unit") != "currency_units":
            data["notes"].append(f"{symbol}: cash-flow unit/discrete-quarter basis unverified; fundamentals omitted")
            continue
        fcf = []
        for period in periods:
            fields = {r.get("field"): r.get("value") for r in period.get("fields", [])}
            if fields.get("cash_oper") is None or fields.get("capex") is None:
                break
            # Generic statement capex is a signed cash outflow. Reject positive
            # capex to avoid silently applying the wrong provider convention.
            if float(fields["capex"]) > 0:
                raise ValueError(f"{symbol}: positive capex requires explicit normalization")
            fcf.append(float(fields["cash_oper"]) + float(fields["capex"]))
        if len(fcf) != 4:
            continue
        ind = indicators.get(symbol, {})
        data["fundamentals"][symbol] = Fundamentals(
            published_date=max(p["rpt_date"] for p in periods), period_end=periods[0]["fp_end"],
            fcf_ttm=sum(fcf), fcf_latest_quarter=fcf[0],
            revenue_growth_ttm_pct=ind.get("salesgrowthyoy"), net_margin_ttm_pct=ind.get("netmargin"),
            market_cap_usd=ind.get("marketcap"), sector=ind.get("industry"),
            metrics_as_of=payload.get("metrics_as_of"), currency=statement["currency"], cashflow_unit="currency_units",
            source="Longbridge quarterly CF + screener TTM metrics")
    return Bundle.model_validate(data)


def mcp_plan(mode="screen", symbol=None, max_candidates=40, profile="quality"):
    if mode not in {"screen", "market", "analyze"} or not 1 <= max_candidates <= 100:
        raise ValueError("Invalid mode or candidate budget (1..100 required)")
    if mode == "analyze" and not symbol:
        raise ValueError("symbol is required for analyze mode")
    discovery = {"tool": "mcp__codex_apps__longbridge_screener_search", "arguments": {
        "market": "US", "conditions": COARSE_CONDITIONS, "extra_returns": ["marketcap", "pettm", "netmargin", "salesgrowthyoy"],
        "sort_by_key": "marketcap", "sort_order": "desc", "page": 0, "size": 100}}
    return {"schema_version": "1.0", "mode": mode, "symbol": canonical(symbol) if symbol else None,
            "profile": profile, "max_candidates_to_fetch": max_candidates,
            "export_requirements": {"adjustment": "forward", "session": "regular",
                "metrics_as_of": "Actual screener observation timestamp; never backdate current TTM metrics",
                "instrument_profiles": "Explicit evidenced product type, leverage and benchmark for each new symbol",
                "cashflow_metadata": {"SYMBOL.US": {"basis": "discrete_quarter", "unit": "currency_units",
                    "source": "Issuer reconciliation evidence required before asserting these values"}}},
            "listing_template": {"tool": "mcp__codex_apps__longbridge_static_info", "arguments": {"symbols": ["REPLACE_WITH_RESOLVED_SYMBOLS"]}},
            "sentiment_temperature": {"tool": "mcp__codex_apps__longbridge_market_temperature", "arguments": {"market": "US"}},
            "discovery": discovery if mode == "screen" else None,
            "market_quotes": {"tool": "mcp__codex_apps__longbridge_quote", "arguments": {
                "symbols": ["SPY.US", "QQQ.US", "RSP.US", "SOXX.US", "IWM.US", "HYG.US", "LQD.US", "IEF.US", "TLT.US", "UUP.US", ".VIX.US", ".SPX.US", ".IXIC.US"]}},
            "daily_bar_template": {"tool": "mcp__codex_apps__longbridge_candlesticks", "arguments": {
                "symbol": "REPLACE_WITH_RESOLVED_SYMBOL", "period": "day", "count": 300,
                "forward_adjust": True, "trade_sessions": "intraday", "_jq": PACKED_JQ}},
            "quality_cashflow_template": {"tool": "mcp__codex_apps__longbridge_financial_statement", "arguments": {
                "symbol": "REPLACE_WITH_RESOLVED_SYMBOL", "kind": "CF", "report": "qf", "_jq": ".list = .list[:4]"}},
            "instructions": ["Codex executes these MCP tools; Python does not call the connector itself.",
                             "For screen mode paginate screener until total is covered; record pages, total, and the explicit data-fetch budget.",
                             "Candidate symbols come from screener results, never from a hardcoded NVDA/AMD list.",
                             "Reject OTC/illiquid instruments after checking static_info; deduplicate issuer share classes. Report every exclusion.",
                             "Fetch daily bars for market proxies plus up to max_candidates candidates; missing/short histories are data gaps, not buy signals.",
                             "For quality mode fetch quarterly CF for candidates under assessment; do not certify quality when fundamentals are missing.",
                             "Refresh all required quotes LAST so quote age remains inside 180 seconds. Preserve real timestamps.",
                             "Write {quotes, candles, screener, cash_flows, macro, fetched_at} to a JSON MCP export; normalize using import-mcp.",
                             "Missing VXN, MOVE, credit spread or rate series must be reported as missing; VIX, CNN Fear & Greed and Longbridge temperature are distinct.",
                             "Call market/screen/analyze locally. Never turn the score into a percentage probability or place orders."]}


def screen(bundle, symbols=None, strategy="trend", profile="quality", as_of=None, limit=10):
    default_universe = list(bundle.universe) + list(bundle.manual_symbols)
    universe = list(dict.fromkeys(canonical(s) for s in (symbols or default_universe)))
    rows = []
    for symbol in universe:
        if symbol.startswith(".") or symbol in ("SPY.US", "QQQ.US", "RSP.US", "SOXX.US"):
            continue
        if profile == "quality" and (symbol in ("QLD.US", "SOXL.US") or
                (symbol in bundle.instrument_profiles and bundle.instrument_profiles[symbol].kind != "stock")):
            rows.append({"symbol": symbol, "status": "excluded_leveraged_etf_from_company_quality_scan"})
            continue
        listing = bundle.listings.get(symbol)
        if profile == "quality" and listing is None:
            rows.append({"symbol": symbol, "status": "pending_listing_verification"})
            continue
        if listing and listing.exchange.upper() not in {"NASD", "NASDAQ", "NYSE", "NYS", "ARCA", "NYSEARCA", "AMEX", "ASE", "BATS"}:
            rows.append({"symbol": symbol, "status": "excluded_exchange", "exchange": listing.exchange})
            continue
        try:
            result = analyze(bundle, AnalyzeRequest(symbol=symbol, strategy=strategy, profile=profile, as_of=as_of))
            missing_quality = profile == "quality" and symbol not in bundle.fundamentals
            rows.append({"symbol": symbol, "status": "pending_fundamentals" if missing_quality else result["decision"],
                         "score": result["score"], "signal_eligible": result["signal_eligible"],
                         "actionable_now": result["actionable_now"], "decision": result["decision"],
                         "failed_conditions": [c["code"] for c in result["conditions"] if not c["passed"]],
                         "data_blocks": result["data_quality"]["blocking_reasons"], "entry_plan": result["entry_plan"]})
        except ValueError as exc:
            rows.append({"symbol": symbol, "status": "data_missing", "reason": str(exc)})
    for row in rows:
        row["origin"] = "manual" if row["symbol"] in bundle.manual_symbols else "discovered_or_supplied"
    rows.sort(key=lambda r: (r.get("actionable_now", False), r.get("signal_eligible", False), r.get("score", -1)), reverse=True)
    eligible = [row for row in rows if row.get("signal_eligible") and not row.get("data_blocks")]
    return {"schema_version": "1.0", "strategy": strategy, "profile": profile,
            "universe_total_reported_by_provider": bundle.universe_total,
            "requested_symbols": len(universe), "evaluated": sum("score" in r for r in rows),
            "manual_symbols": bundle.manual_symbols,
            "discovered_symbols_read": len(bundle.universe),
            "data_fetched_at": bundle.fetched_at.isoformat(),
            "as_of": as_of.isoformat() if as_of else datetime.now(timezone.utc).isoformat(),
            "mode": "replay" if as_of else "current",
            "eligible_candidates": eligible[:limit], "ranked_research_shortlist": rows[:limit],
            "all_results": rows, "probability_up": None,
            "coverage_note": "Only the supplied/discovered universe and fetched histories were evaluated. A shortlist is not a buy list."}
