"""Assemble the evidence available to the local, read-only research product."""
from datetime import datetime, timedelta, timezone
import json

from .economic_calendar import build_calendar
from .context_provider import ProviderError
from .market_context import NY, ROOT, build_market_context, create_provider, load_settings


def research_methods():
    return json.loads((ROOT / "config" / "research_methods.json").read_text(encoding="utf-8"))


def context_provider():
    return create_provider(load_settings())


def symbol_news(symbol):
    try:
        items = context_provider().news(symbol, count=6)
    except ProviderError:
        return [], "unavailable"
    now = datetime.now(timezone.utc)
    earliest = now - timedelta(days=load_settings().news_lookback_days)
    news = [dict(row, symbol=symbol) for row in items if row.get("published_at") and
            earliest <= datetime.fromisoformat(row["published_at"]) <= now]
    return sorted(news, key=lambda row: datetime.fromisoformat(row["published_at"]), reverse=True), "available"


def market_watch(context):
    cnn = context.get("effective_cnn") or {"value": None, "as_of": None, "freshness": "missing"}
    last_cnn = max((p for p in context.get("supplementary", []) if p.get("id") in
                    {"cnn_fear_greed", "fgscore_cnn_fear_greed"} and p.get("freshness") == "stale"
                    and p.get("value") is not None and p.get("as_of")),
                   key=lambda p: datetime.fromisoformat(p["as_of"]), default=None)
    rows = {row["symbol"]: row.get("regular") or {} for row in context.get("quotes", [])}
    benchmarks = [rows.get(symbol, {}) for symbol in (".SPX.US", ".NDX.US")]
    value = cnn.get("value") if cnn.get("freshness") == "fresh" else None
    score = "unknown" if value is None else "fear" if value <= 25 else "greed" if value >= 75 else "middle"
    ready = (context.get("mode") == "live" and context.get("calendar", {}).get("session") == "regular"
             and all(q.get("freshness") == "fresh" and q.get("change_pct") is not None and q.get("as_of")
                     for q in benchmarks))
    if ready:
        dates = [datetime.fromisoformat(q["as_of"]) for q in benchmarks]
        ready = abs((dates[0] - dates[1]).total_seconds()) <= context["data_policy"]["max_quote_skew_seconds"]
    phase, reason = "neutral", "指数情绪处于规则的中间区间。"
    if score == "unknown":
        phase, reason = "insufficient_data", "缺少带来源时间的近期 CNN 读数。"
    elif score in ("fear", "greed"):
        fear = score == "fear"
        direction = 1 if fear else -1
        confirmed = ready and all(direction * q["change_pct"] > 0 for q in benchmarks)
        phase = ("rebound_watch" if fear else "pullback_watch") if confirmed else ("fear_watch" if fear else "greed_watch")
        reason = ("低情绪，标普 500 和纳指 100 均高于前收。" if fear else "高情绪，两条指数均低于前收。") if confirmed else (
            "情绪达到观察阈值，等待常规时段两条指数同时回到前收之上。" if fear else "情绪达到观察阈值，等待常规时段两条指数同时跌至前收之下。")
    return {"model_version": "market-extreme-confirmation/1.0", "scope": "US", "phase": phase,
            "emotion": score, "reason": reason, "as_of": context.get("as_of"),
            "evidence": {"cnn": cnn, "last_cnn_reference": last_cnn, "spx": benchmarks[0],
                         "ndx": benchmarks[1], "aligned_regular_quotes": ready},
            "thresholds": {"fear_at_or_below": 25, "greed_at_or_above": 75},
            "invalidation": "任一指数失去前收价的方向确认，或读数过期，撤销确认。",
            "validated": False, "probability_up": None, "order_action": None}


def capture_study_context():
    from .macro_series import get_macro_series
    from .sectors import get_sectors
    from .sentiment import stock_sentiment

    settings = load_settings()
    provider = create_provider(settings)
    day = datetime.now(NY).date()
    cal = build_calendar(provider, day - timedelta(days=day.weekday()), 2)
    series = get_macro_series()
    context = build_market_context(settings, provider)
    context["economic_calendar"] = cal
    context["macro_series"] = series
    context["sectors"] = get_sectors(refresh=True)
    context["research_methods"] = research_methods()
    context["market_watch"] = market_watch(context)
    # Keep signal calculation times separate from the baseline quote snapshot.
    context["stock_signals"] = {symbol: stock_sentiment(symbol, context, provider, datetime.now(timezone.utc))
                                for symbol in settings.sentiment_symbols}
    gaps = list(cal["issues"])
    if context["sectors"]["status"] != "available":
        gaps.append("产业主题覆盖或基准数据不完整，详见 sectors")
    gaps.extend(f"{item['id']} 宏观序列覆盖不足（{item['status']}）" for item in series["series"]
                if item["status"] != "available")
    gaps.extend(f"{symbol} 日线分位暂缺" for symbol, signal in context["stock_signals"].items()
                if signal.get("score") is None)
    if gaps:
        context["issues"].extend(gaps)
        if context["status"] == "available":
            context["status"] = "partial"
    context["study"] = {
        "id": "nvda-sector-confirmation/1.0", "baseline": "regular_in_window",
        "instruments": ["NVDA.US", "SOXX.US", "SPY.US"], "horizons_trading_days": [1, 5, 20],
        "hypothesis": "恐惧背景下英伟达反弹若得到半导体板块确认，后续相对大盘收益值得检验。",
        "falsifier": "英伟达相对 SPY 的后续收益未占优，或 SOXX 持续弱于 SPY。",
        "probability_up": None}
    context["quote_snapshot_at"] = context["as_of"]
    context["as_of"] = datetime.now(timezone.utc).isoformat()
    return context


def research_brief(stock, context, calendar, macro):
    now = datetime.now(timezone.utc)
    market = market_watch(context)
    quotes = {item["symbol"]: item for item in context.get("quotes", [])}
    upcoming = [e for d in calendar["days"] for e in d["events"]
                if e["importance"] == 3 and datetime.fromisoformat(e["timestamp"]) > now]
    # Multiple series can measure one release (e.g., home prices at three rates).
    # Show the first five distinct release titles/times; preserve every row in the calendar.
    release_blocks = {}
    for event in upcoming:
        key = (event["timestamp"], event["title"])
        if key not in release_blocks:
            release_blocks[key] = {**event, "series_count": 0}
        release_blocks[key]["series_count"] += 1
    upcoming = list(release_blocks.values())
    comparisons = []
    price = stock.get("data", {}).get("live_quote") or {}
    for symbol in (".SPX.US", ".NDX.US", ".VIX.US", "SOXX.US", "GLD.US", "TLT.US", "USO.US"):
        q = quotes.get(symbol, {})
        ref = q.get("regular") or {}
        spread = None
        if (symbol in (".SPX.US", ".NDX.US", "SOXX.US") and context["calendar"]["session"] == "regular"
                and all(x.get("freshness") == "fresh" and x.get("as_of") and x.get("change_pct") is not None
                        for x in (price, ref))):
            stamps = [datetime.fromisoformat(x["as_of"]) for x in (price, ref)]
            if (abs((stamps[0] - stamps[1]).total_seconds()) <= context["data_policy"]["max_quote_skew_seconds"]
                    and all(0 <= (now - stamp).total_seconds() <= context["data_policy"]["quote_max_age_seconds"]
                            for stamp in stamps)):
                spread = round(price["change_pct"] - ref["change_pct"], 3)
        comparisons.append({"symbol": symbol, "label": q.get("label"), "kind": q.get("kind"), "quote": ref,
                            "relative_return_pp": spread})
    gold = next((p for p in context["supplementary"] if p["id"] == "gold_spot_usd"), None)
    if gold:
        comparisons.append({"symbol": "XAU/USD", "label": "黄金现货（美元／金衡盎司）", "kind": "spot",
                            "quote": {"last_price": gold["value"], "as_of": gold["as_of"], "freshness": gold["freshness"]},
                            "source_url": gold["source_url"], "relative_return_pp": None})
    spx_spread = comparisons[0]["relative_return_pp"]
    direction = {"buy_watch": "动量低位，盘中高于前收", "sell_watch": "动量高位，盘中低于前收",
                 "fear_watch": "弱势极端，等待反弹确认", "greed_watch": "强势极端，等待回落确认",
                 "neutral": "个股动量处于中间区间", "reference_only": "当前只具备历史或参考读数",
                 "insufficient_data": "形成个股判断的数据不足"}
    stock_side = {"buy_watch": 1, "sell_watch": -1}.get(stock["signal"])
    market_side = {"rebound_watch": 1, "pullback_watch": -1}.get(market["phase"])
    if market["phase"] == "insufficient_data":
        agreement = "市场情绪数据不足，暂时无法比较个股和大盘信号。"
    elif stock_side and market_side:
        agreement = "个股和大盘的价格确认方向一致。" if stock_side == market_side else "个股与大盘的价格确认方向相反。"
    elif stock_side:
        agreement = "个股出现价格确认，大盘尚未同时确认。"
    elif market_side:
        agreement = "大盘出现价格确认，个股尚未同时确认。"
    else:
        agreement = "目前缺少个股与大盘同时反转的证据。"
    assessment = {"model_version": "research-summary/1.0",
                  "headline": stock["symbol"] + " · " + direction.get(stock["signal"], "待核对"),
                  "stock_reason": stock["reason"], "market_confirmation": market["reason"], "alignment": agreement,
                  "relative_to_spx_pp": spx_spread,
                  "next_check": stock.get("invalidation") or "下一交易日收盘后重算五日收益分位，并核对常规时段价格方向。",
                  "next_macro_event": upcoming[0] if upcoming else None,
                  "validated": False}
    return {"schema_version": "research-brief/1.0", "assembled_at": now.isoformat(),
            "stock": stock, "market": market, "assessment": assessment, "benchmarks_and_assets": comparisons,
            "macro": [{key: val for key, val in s.items() if key != "points"} for s in macro["series"]],
            "upcoming": upcoming[:5], "calendar_as_of": calendar["as_of"], "calendar_status": calendar["status"],
            "news": [n for n in context.get("news", []) if n.get("symbol") == stock["symbol"]],
            "probability_up": None, "order_action": None}
