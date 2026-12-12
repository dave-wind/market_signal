"""Versioned single-instrument price-momentum sentiment proxy and watch conditions."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
import re
from functools import lru_cache
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

from .context_provider import LongbridgeProvider, ProviderError
from .market_context import _price, create_provider, get_market_context, load_settings


NY = ZoneInfo("America/New_York")
MODEL_VERSION = "price-sentiment/1.0.0"
WINDOW = 5
BASELINE = 60
LOW_PERCENTILE = 20
HIGH_PERCENTILE = 80
BAR_COUNT = WINDOW + BASELINE + 1
CACHE_SECONDS = 300


@dataclass(frozen=True)
class History:
    dates: tuple
    closes: tuple
    fetched_at: str
    regular_close: datetime | None


@lru_cache(maxsize=8)
def _shared_calendar(executable, timeout, start, today, cache_interval):
    # The US session schedule is common to every on-demand symbol in this interval.
    return LongbridgeProvider(executable, timeout).trading_days(start, today)


def _get_history(symbol, provider, now):
    local = now.astimezone(NY)
    today = local.date()
    start = today - timedelta(days=140)
    if type(provider) is LongbridgeProvider:
        calendar = _shared_calendar(provider.executable, provider.timeout, start, today, int(monotonic() // CACHE_SECONDS))
    else:
        calendar = provider.trading_days(start, today)
    half = {date.fromisoformat(d) for d in calendar["half_trading_days"]}
    sessions = {date.fromisoformat(d) for d in calendar["trading_days"]} | half
    close_hour = 13 if today in half else 16
    last_allowed = today if local.time() >= time(close_hour, 15) else today - timedelta(days=1)
    dates = sorted(d for d in sessions if start <= d <= last_allowed)[-BAR_COUNT:]
    if len(dates) != BAR_COUNT:
        raise ProviderError("insufficient_trading_calendar")
    raw = provider.daily_closes(symbol, dates[0], dates[-1], "forward")
    close = datetime.combine(today, time(close_hour), NY) if today in sessions else None
    closes = tuple(value if value is not None and isfinite(value) and value > 0 else None
                   for value in (raw.get(d) for d in dates))
    return History(tuple(dates), closes, datetime.now(timezone.utc).isoformat(), close)


_cache = {}
_lock = Lock()


def _history(symbol, provider, now):
    if type(provider) is not LongbridgeProvider:
        return _get_history(symbol, provider, now)
    local = now.astimezone(NY)
    # Include intraday boundaries for both full and half days. A refresh across
    # a close or publication grace period must not reuse the earlier cutoff.
    boundary = sum(local.time() >= t for t in (time(9, 30), time(13), time(13, 15), time(16), time(16, 15)))
    key = (provider.executable, symbol, local.date(), boundary)
    with _lock:
        hit = _cache.get(key)
        if hit and monotonic() < hit[0]:
            return hit[1]
    history = _get_history(symbol, provider, now)
    with _lock:
        if len(_cache) >= 64:
            _cache.clear()
        _cache[key] = (monotonic() + CACHE_SECONDS, history)
        return history


def _fresh_point(row, now, max_age):
    if not row or row.get("freshness") != "fresh":
        return False
    try:
        stamp = datetime.fromisoformat(row["as_of"])
        value = row["last_price"]
        return (stamp.utcoffset() is not None and 0 <= (now-stamp).total_seconds() <= max_age and
                stamp.astimezone(NY).date() == now.astimezone(NY).date() and
                stamp.astimezone(NY).time() >= time(9, 30) and
                not isinstance(value, bool) and isfinite(value) and value > 0)
    except (KeyError, ValueError, TypeError):
        return False


def stock_sentiment(symbol: str, context: dict, provider, now: datetime, *, history=None) -> dict:
    """Evaluate the supplied instrument observation using completed price history."""
    if now.utcoffset() is None:
        raise ValueError("Sentiment observation requires an aware time")
    quotes = {q["symbol"]: q for q in context.get("quotes", [])}
    instrument = quotes.get(symbol, {})
    kind = instrument.get("kind", "unknown")
    out = {
        "symbol": symbol, "name": instrument.get("label") or symbol, "kind": kind, "model_version": MODEL_VERSION,
        "as_of": now.astimezone(timezone.utc).isoformat(), "probability_up": None,
        "thresholds": {"low_percentile": LOW_PERCENTILE, "high_percentile": HIGH_PERCENTILE},
        "method": "5 日价格动量在该标的此前 60 个五日收益中的百分位（并列取中位）",
        "score": None, "score_date": None, "phase": "unknown", "signal": "insufficient_data",
        "reason": None, "trigger": None, "invalidation": None, "data": {},
        "risk_note": ("每日杠杆 ETF 按日重置，多日收益受价格路径影响。"
                      if kind == "daily_leveraged_etf" else None),
    }
    if context.get("mode") != "live":
        out["reason"] = "历史回放需使用当时归档的价格序列"
        return out
    try:
        if isinstance(history, ProviderError):
            raise history
        history = history or _history(symbol, provider, now)
    except ProviderError as exc:
        out["reason"] = {"insufficient_trading_calendar": "完整交易日期不足",
                         "incomplete_daily_closes": "最近 66 个已完成交易日存在缺失收盘价"}.get(
                             str(exc), "长桥日线或交易日历暂不可用")
        return out

    point = instrument.get("regular") or {}
    closes = history.closes
    out["data"] = {"source": "Longbridge", "daily_adjustment": "forward", "daily_session": "regular",
                   "history_fetched_at": history.fetched_at,
                   "series": [[day.isoformat(), value] for day, value in zip(history.dates, closes) if value is not None],
                   "missing_dates": [day.isoformat() for day, value in zip(history.dates, closes) if value is None],
                   "live_quote": point}
    if out["data"]["missing_dates"]:
        out["reason"] = "最近 66 个已完成交易日存在缺失收盘价"
        return out
    changes = [round(100 * (price / base - 1), 8) for base, price in zip(closes, closes[WINDOW:])]
    current, prior = changes[-1], changes[:-1]
    below = sum(x < current for x in prior)
    tied = sum(x == current for x in prior)
    score = 100 * (below + 0.5 * tied) / len(prior)
    phase = ("fear" if current < 0 and score <= LOW_PERCENTILE else
             "greed" if current > 0 and score >= HIGH_PERCENTILE else "neutral")
    out.update(score=round(score, 4), score_date=history.dates[-1].isoformat(), phase=phase)
    out["data"].update(lookback_returns=len(prior), lookback_sessions=len(closes), return_5d_pct=current,
                       rank_below=below, rank_tied=tied)
    if kind not in {"stock", "daily_leveraged_etf", "etf_proxy"}:
        out.update(signal="reference_only", reason="产品分类或杠杆属性待核实，仅展示价格数据和动量读数")
        return out
    if phase == "fear":
        out.update(trigger="价格动量处于低位，常规交易价格回升至行情前收之上",
                   invalidation="价格回落至前收或以下，或最新已完成日线退出弱势区间")
    elif phase == "greed":
        out.update(trigger="价格动量处于高位，常规交易价格回落至行情前收之下",
                   invalidation="价格回升至前收或以上，或最新已完成日线退出强势区间")
    max_age = context.get("data_policy", {}).get("quote_max_age_seconds", 180)
    base = point.get("prev_close")
    regular_now = (history.regular_close and history.regular_close.replace(hour=9, minute=30) <= now < history.regular_close)
    if (not regular_now or context.get("calendar", {}).get("session") != "regular"
            or not _fresh_point(point, now, max_age) or not isinstance(base, (float, int))
            or isinstance(base, bool) or not isfinite(base) or base <= 0):
        out.update(signal="reference_only", reason="等待常规时段的有效报价和前收")
        return out

    last = point["last_price"]
    if phase == "fear" and last > base:
        if kind == "daily_leveraged_etf":
            vix = quotes.get(".VIX.US", {}).get("regular")
            out["data"]["vix"] = vix
            if not _fresh_point(vix, now, max_age) or vix["last_price"] >= 30:
                out.update(signal="fear_watch", reason="每日杠杆产品需有有效且低于 30 的 VIX 读数")
                return out
        out.update(signal="buy_watch", reason="五日收益落入低位区间，当前价格已高于前收")
    elif phase == "greed" and last < base:
        out.update(signal="sell_watch", reason="五日收益落入高位区间，当前价格已低于前收")
    elif phase == "neutral":
        out.update(signal="neutral", reason="五日收益未同时满足方向和极端百分位条件")
    else:
        out.update(signal=phase + "_watch", reason="价格动量已处极端区间，报价反转尚待确认")
    return out


def normalize_us_symbol(text: str) -> str:
    if not isinstance(text, str) or len(text) > 32:
        raise ValueError("请输入美股代码，例如 US.AAPL、AAPL.US 或 BRK.B")
    ticker = text.strip().upper()
    if ticker.startswith("US."):
        ticker = ticker[3:]
    elif ticker.endswith(".US"):
        ticker = ticker[:-3]
    if not re.fullmatch(r"[A-Z][A-Z0-9-]{0,14}(?:\.[A-Z])?", ticker, re.ASCII):
        raise ValueError("请输入美股代码，例如 US.AAPL、AAPL.US 或 BRK.B")
    return ticker + ".US"


def query_stock_sentiment(text: str, *, provider=None, context=None, now=None) -> dict:
    """On-demand US symbol lookup, independent of the scheduled observation universe."""
    symbol = normalize_us_symbol(text)
    provider = provider if provider is not None else create_provider(load_settings())
    meta = dict(provider.security_metadata(symbol))
    quote_error = None
    try:
        fresh = provider.quotes([symbol])
    except ProviderError as exc:
        fresh, quote_error = [], str(exc)
    context = context if context is not None else get_market_context()
    quotes = {item["symbol"]: item for item in context.get("quotes", [])}
    configured_kind = quotes.get(symbol, {}).get("kind")
    if not configured_kind:
        from .engine import INSTRUMENTS
        configured_kind = INSTRUMENTS.get(symbol, {}).get("kind")
    if configured_kind in {"stock", "daily_leveraged_etf", "etf_proxy"}:
        meta.update(kind=configured_kind, classification_source="项目已登记的产品分类")
    try:
        history = _history(symbol, provider, now or datetime.now(timezone.utc))
    except ProviderError as exc:
        history = exc
    # Match quote timestamps against the actual evidence-assembly time, including
    # when other source reads finished. A genuinely future quote stays blocked.
    observed = now if now is not None else datetime.now(timezone.utc)
    raw = next((item for item in fresh if item.get("symbol") == symbol), None)
    max_age = context.get("data_policy", {}).get("quote_max_age_seconds", 180)
    regular = _price(raw, observed, max_age)
    quotes[symbol] = {"symbol": symbol, "label": meta["name"], "kind": meta["kind"], "regular": regular}
    result = stock_sentiment(symbol, {**context, "quotes": list(quotes.values())}, provider, observed, history=history)
    result["security"] = meta
    result["data"]["live_quote"] = regular
    if quote_error:
        result["data"]["quote_error"] = quote_error
    return result
