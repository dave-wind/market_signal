"""Read-only US market context. Source timestamps and publication times stay distinct."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import math
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, HttpUrl, model_validator

from .context_provider import LongbridgeProvider, ProviderError
from .models import StrictModel
from .public_indicators import (
    CBOE_PAGE, CNN_PAGE, FGSCORE_PAGE, PublicIndicatorError,
    fetch_cboe_vix_close, fetch_cnn_fear_greed, fetch_cnn_secondary, fetch_gold_spot,
)
from .research_features import benchmark_spread

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = ROOT / "config" / "market_context.json"
NY = ZoneInfo("America/New_York")
Symbol = Annotated[str, Field(pattern=r"^[.A-Z0-9][A-Z0-9.\-]{0,18}\.US$")]


class Instrument(StrictModel):
    symbol: Symbol
    label: str = Field(min_length=1)
    kind: Literal["stock", "index", "etf_proxy", "daily_leveraged_etf", "unknown"]


class ExternalSources(StrictModel):
    gold_spot_enabled: bool = True
    gold_max_age_seconds: int = Field(default=300, ge=1, le=86400)
    cnn_enabled: bool = True
    cnn_secondary_fallback: bool = True
    cn_temperature_enabled: bool = True
    vix_daily_fallback: bool = True
    cnn_max_age_seconds: int = Field(default=3600, ge=1, le=86400)


class Event(StrictModel):
    event_date: date
    timestamp: AwareDatetime | None = None
    title: str = Field(min_length=1)
    source: str = Field(min_length=1)
    source_url: HttpUrl | None = None
    symbols: list[Symbol] = Field(default_factory=list)
    status: Literal["unverified", "published", "scheduled"]

    @model_validator(mode="after")
    def consistent_publication(self):
        if self.timestamp and self.timestamp.astimezone(NY).date() != self.event_date:
            raise ValueError("Event date must match its New York timestamp date")
        if self.status == "published" and self.source_url is None:
            raise ValueError("Published events need a source URL")
        return self


class ContextSettings(StrictModel):
    cli_executable: str = Field(min_length=1)
    timeout_seconds: float = Field(gt=0, le=60)
    cli_timeout_seconds: float = Field(default=20, gt=0, le=60)
    cache_seconds: int = Field(ge=0, le=300)
    quote_max_age_seconds: int = Field(ge=1, le=900)
    max_quote_skew_seconds: int = Field(default=60, ge=0, le=900)
    external_sources: ExternalSources = Field(default_factory=ExternalSources)
    temperature_max_age_seconds: int = Field(ge=1, le=86400 * 3)
    temperature_history_days: int = Field(default=7, ge=1, le=30)
    calendar_days_ahead: int = Field(ge=1, le=30)
    news_lookback_days: int = Field(ge=1, le=30)
    news_symbol: Symbol
    instruments: list[Instrument] = Field(min_length=1, max_length=20)
    sentiment_symbols: list[Symbol] = Field(default_factory=list)
    calendar_events: list[Event]
    leads: list[Event]

    @model_validator(mode="after")
    def check_sections(self):
        symbols = [item.symbol for item in self.instruments]
        if len(symbols) != len(set(symbols)):
            raise ValueError("Configured instrument symbols must be unique")
        if set(self.sentiment_symbols) - set(symbols):
            raise ValueError("Sentiment symbols require a configured instrument")
        if any(event.status == "unverified" for event in self.calendar_events):
            raise ValueError("Unverified items belong in leads")
        if any(event.status != "unverified" for event in self.leads):
            raise ValueError("Leads must have status unverified")
        return self


def load_settings() -> ContextSettings:
    return ContextSettings.model_validate_json(CONFIG_FILE.read_bytes())


def _timestamp(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.utcoffset() is not None else None


def _number(value) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and not isinstance(value, bool) else None


def _observation(value, stamp, now, age_limit) -> dict:
    value = _number(value)
    when = _timestamp(stamp)
    if value is None:
        state = "missing"
    elif when is None:
        state = "unknown"
    elif when > now:
        state = "future"
    elif (now - when).total_seconds() > age_limit:
        state = "stale"
    else:
        state = "fresh"
    return {"value": value if state != "future" else None,
            "as_of": when.isoformat() if when else None, "freshness": state}


def _price(row, now, age_limit):
    if not row:
        return None
    price = _number(row.get("last_price"))
    if price is None or price <= 0:
        return None
    obs = _observation(price, row.get("as_of"), now, age_limit)
    price = obs.pop("value")
    base = _number(row.get("prev_close"))
    if obs["freshness"] == "future" or (base is not None and base <= 0):
        base = None
    return {**obs, "last_price": price, "prev_close": base,
            "change_pct": round((price / base - 1) * 100, 4) if price and base else None}


def _session(now: datetime, trading_days, half_days, calendar_available: bool) -> str:
    if not calendar_available:
        return "unknown"
    local = now.astimezone(NY)
    day = local.date().isoformat()
    if day not in trading_days and day not in half_days:
        return "closed"
    clock = local.time()
    close = time(13) if day in half_days else time(16)
    if time(4) <= clock < time(9, 30):
        return "pre_market"
    if time(9, 30) <= clock < close:
        return "regular"
    return "outside_regular"


def _events(events, start, end, now):
    selected = []
    for event in events:
        if not start <= event.event_date <= end:
            continue
        if event.status != "scheduled":
            if event.event_date > now.astimezone(NY).date() or event.timestamp and event.timestamp > now:
                continue
        selected.append(event.model_dump(mode="json"))
    return sorted(selected, key=lambda item: (item["event_date"], item["timestamp"] or ""))


def _temperature_history(rows, start: date, end: date, issues: list[str]) -> list[dict]:
    history = []
    discarded = 0
    for row in rows:
        stamp = _timestamp(row.get("as_of"))
        raw_day = row.get("date")
        try:
            day = date.fromisoformat(raw_day) if raw_day is not None else None
        except (TypeError, ValueError):
            day = None
        if stamp is not None:
            timestamp_day = stamp.astimezone(NY).date()
            if day and day != timestamp_day:
                discarded += 1
                continue
            day = timestamp_day
        value = _number(row.get("value"))
        if day is None or value is None or not 0 <= value <= 100:
            discarded += 1
            continue
        if start <= day <= end:
            point = {"date": day.isoformat(), "temperature": value,
                     "timestamp": stamp.isoformat() if stamp else None}
            period = _timestamp(row.get("period_timestamp"))
            if period is not None:
                point["period_timestamp"] = period.isoformat()
            history.append(point)
    if discarded:
        issues.append(f"temperature_history: {discarded} 条历史温度缺少有效日期或数值")
    if not history:
        issues.append("temperature_history: 回看区间缺少已完成日期的温度")
    return sorted(history, key=lambda item: item["date"])


def _temperature(raw, observed, max_age):
    point = _observation(raw.get("value"), raw.get("as_of"), observed, max_age)
    if point["freshness"] != "future":
        for field in ("valuation", "sentiment"):
            value = _number(raw.get(field))
            if value is not None and 0 <= value <= 100:
                point[field] = value
    return point


CNN_ID = "cnn_fear_greed"
FGSCORE_ID = "fgscore_cnn_fear_greed"
CN_ID = "longbridge_cn_temperature"
VIX_CLOSE_ID = "cboe_vix_close"
_SOURCES = {
    "gold_spot_usd": ("黄金现货 XAU/USD", "Gold API", "https://gold-api.com/", "美元／金衡盎司", "intraday"),
    CNN_ID: ("CNN 美股恐惧与贪婪指数", "CNN Business", CNN_PAGE, "0–100", "intraday"),
    FGSCORE_ID: ("CNN 恐惧与贪婪指数（FGScore 转引）", "FGScore（转引 CNN）",
                 FGSCORE_PAGE, "0–100", "intraday"),
    CN_ID: ("长桥 A 股市场温度", "Longbridge",
            "https://open.longbridge.com/zh-CN/docs/market/market-temperature", "0–100", "intraday"),
    VIX_CLOSE_ID: ("Cboe VIX 日收盘", "Cboe", CBOE_PAGE, "index_points", "daily_close"),
}


def _read_indicator(reader):
    try:
        return reader(), None
    except (ProviderError, PublicIndicatorError) as exc:
        # These upstream adapters normally emit short public codes. Keep arbitrary
        # exception messages out of the JSON response.
        code = str(exc)
        allowed = {"network_unavailable", "response_too_large", "invalid_cnn_observation",
                   "future_cnn_observation", "invalid_fgscore_observation", "future_fgscore_observation",
                   "invalid_cboe_observation", "missing_cboe_close", "invalid_gold_observation",
                   "longbridge_login_required", "longbridge_cli_missing", "longbridge_timeout",
                   "invalid_longbridge_response", "longbridge_request_failed"}
        return {}, code if code in allowed or re.fullmatch(r"http_[1-5][0-9]{2}", code) else "source_unavailable"


def _effective_cnn(supplementary):
    sources = {point["id"]: point for point in supplementary if point["id"] in {CNN_ID, FGSCORE_ID}}
    if not sources:
        return None
    for identifier, choice in ((CNN_ID, "primary"), (FGSCORE_ID, "secondary")):
        point = sources.get(identifier)
        if point and point["freshness"] == "fresh" and point["value"] is not None:
            return {**point, "selected_source_id": identifier, "selection_status": choice}
    return {"id": "effective_cnn", "name": "CNN 美股恐惧与贪婪指数", "value": None,
            "as_of": None, "session_date": None, "unit": "0–100", "freshness": "missing",
            "frequency": "intraday", "source": None, "source_url": None, "selected_source_id": None,
            "selection_status": "unavailable", "reason": "no_fresh_cnn_source"}


def _supplementary_point(key, raw, error, observed, settings, trading_days):
    name, source, url, unit, frequency = _SOURCES[key]
    item = {"id": key, "name": name, "source": source, "source_url": url, "unit": unit,
            "frequency": frequency, "as_of": None, "session_date": None, "value": None,
            "freshness": "missing", "reason": error}
    if error:
        return item
    for field in ("fetched_at", "cache_status", "data_url", "rating_source", "precision", "origin_url"):
        if raw.get(field) is not None:
            item[field] = raw[field]
    if key == VIX_CLOSE_ID:
        try:
            day = date.fromisoformat(raw["session_date"])
        except (KeyError, TypeError, ValueError):
            item["reason"] = "invalid_cboe_observation"
            return item
        item["session_date"] = day.isoformat()
        local = observed.astimezone(NY)
        cutoff = local.date() if local.time() >= time(16, 15) else local.date() - timedelta(days=1)
        value = _number(raw.get("value"))
        if day > cutoff:
            item.update(freshness="future", reason="future_daily_close")
        elif value is None or value <= 0:
            item["reason"] = "invalid_cboe_observation"
        else:
            known = max((d for d in trading_days if d <= cutoff.isoformat()), default=None)
            stale = (known is not None and day.isoformat() < known) or (cutoff - day).days > 7
            item.update(value=value, freshness="stale" if stale else "daily_close",
                        reason="stale_daily_close" if stale else "daily_close_only")
        return item
    if key in (CNN_ID, FGSCORE_ID):
        point = _observation(raw.get("value"), raw.get("as_of"), observed,
                             settings.external_sources.cnn_max_age_seconds)
    elif key == "gold_spot_usd":
        point = _observation(raw.get("value"), raw.get("as_of"), observed, settings.external_sources.gold_max_age_seconds)
    else:
        point = _temperature(raw, observed, settings.temperature_max_age_seconds)
    item.update(point)
    when = _timestamp(item["as_of"])
    if when:
        zone = ZoneInfo("Asia/Shanghai") if key == CN_ID else NY
        item["session_date"] = when.astimezone(zone).date().isoformat()
    if item["freshness"] != "fresh":
        item["reason"] = f"{item['freshness']}_observation"
    if key in (CNN_ID, FGSCORE_ID) and item["value"] is not None and raw.get("rating"):
        item["rating"] = raw["rating"]
    return item


def build_market_context(settings: ContextSettings, provider, now: datetime | None = None,
                         *, indicator_readers=None) -> dict:
    """Assemble a bounded set of observations from independent read-only provider calls."""
    started = now or datetime.now(timezone.utc)
    if started.utcoffset() is None:
        raise ValueError("Market context requires a timezone-aware observation time")
    today = started.astimezone(NY).date()
    start = today - timedelta(days=settings.news_lookback_days)
    end = today + timedelta(days=settings.calendar_days_ahead)
    history_start = today - timedelta(days=settings.temperature_history_days)
    history_end = today - timedelta(days=1)
    symbols = [instrument.symbol for instrument in settings.instruments]
    result = {}
    issues = []
    # Replay fixtures may provide recorded readings. Never attach today's public
    # readings to a historical observation, even when credentials are available.
    if indicator_readers is None:
        indicator_readers = {} if now is not None else {
            CNN_ID: lambda: fetch_cnn_fear_greed(timeout=settings.timeout_seconds),
            FGSCORE_ID: lambda: fetch_cnn_secondary(timeout=settings.timeout_seconds),
            CN_ID: lambda: provider.temperature("CN"),
            VIX_CLOSE_ID: lambda: fetch_cboe_vix_close(timeout=settings.timeout_seconds),
            "gold_spot_usd": lambda: fetch_gold_spot(timeout=settings.timeout_seconds),
        }
    readings = {}
    # Limit concurrent CLI requests to avoid a burst when the dashboard refreshes.
    with ThreadPoolExecutor(max_workers=2) as executor:
        tasks = {
            "quotes": executor.submit(provider.quotes, symbols),
            "calendar": executor.submit(provider.trading_days, start, end),
            "sentiment": executor.submit(provider.temperature),
            "news": executor.submit(provider.news, settings.news_symbol),
        }
        read_history = getattr(provider, "temperature_history", None)
        if read_history is None:
            issues.append("temperature_history: 数据源缺少历史温度")
        else:
            tasks["temperature_history"] = executor.submit(read_history, history_start, history_end)
        extra = {}
        for key, enabled in ((CNN_ID, settings.external_sources.cnn_enabled),
                             ("gold_spot_usd", settings.external_sources.gold_spot_enabled),
                             (CN_ID, settings.external_sources.cn_temperature_enabled)):
            if enabled and key in indicator_readers:
                extra[key] = executor.submit(_read_indicator, indicator_readers[key])
        for section, task in tasks.items():
            try:
                result[section] = task.result()
            except ProviderError as exc:
                reason = {
                    "longbridge_login_required": "本机长桥 CLI 需要登录",
                    "longbridge_cli_missing": "未找到本机长桥 CLI",
                    "longbridge_timeout": "长桥请求超时",
                    "invalid_longbridge_response": "长桥返回的数据格式异常",
                }.get(str(exc), "长桥读取失败")
                issues.append(f"{section}: {reason}")
        readings.update((key, task.result()) for key, task in extra.items())
    observed = now or datetime.now(timezone.utc)
    if (now is None and CNN_ID in readings and settings.external_sources.cnn_secondary_fallback
            and FGSCORE_ID in indicator_readers):
        primary, error = readings[CNN_ID]
        primary_point = _supplementary_point(CNN_ID, primary, error, observed, settings, [])
        if primary_point["freshness"] != "fresh":
            readings[FGSCORE_ID] = _read_indicator(indicator_readers[FGSCORE_ID])
            observed = datetime.now(timezone.utc)
    rows = {row["symbol"]: row for row in result.get("quotes", [])}
    vix = _price(rows.get(".VIX.US"), observed, settings.quote_max_age_seconds)
    if (".VIX.US" in symbols and settings.external_sources.vix_daily_fallback
            and VIX_CLOSE_ID in indicator_readers and (not vix or vix["freshness"] != "fresh")):
        readings[VIX_CLOSE_ID] = _read_indicator(indicator_readers[VIX_CLOSE_ID])
        observed = now or datetime.now(timezone.utc)
    day = observed.astimezone(NY).date()
    quotes = []
    returned = 0
    for instrument in settings.instruments:
        quote = rows.get(instrument.symbol) or {}
        item = {**instrument.model_dump(), "source": "Longbridge quote"}
        for session in ("regular", "pre_market", "post_market", "overnight"):
            row = quote if session == "regular" else quote.get(session)
            item[session] = _price(row, observed, settings.quote_max_age_seconds)
        if any(item[key] and item[key]["last_price"] is not None
               for key in ("regular", "pre_market", "post_market", "overnight")):
            returned += 1
        elif "quotes" in result:
            issues.append(f"{instrument.symbol}: 缺少报价")
        quotes.append(item)
    raw_temp = result.get("sentiment") or {}
    temperature = _temperature(raw_temp, observed, settings.temperature_max_age_seconds)
    temperature.update(name="长桥美国市场温度", source="Longbridge market_temperature")
    if temperature["freshness"] != "fresh" and "sentiment" in result:
        issues.append("sentiment: 缺少可核对时间的近期温度值")
    history = []
    if "temperature_history" in result:
        history = _temperature_history(result["temperature_history"], history_start, history_end, issues)
    calendar = result.get("calendar") or {}
    trading_days = sorted(set(calendar.get("trading_days", [])))
    half_days = sorted(set(calendar.get("half_trading_days", [])))
    has_calendar = bool(trading_days or half_days)
    session = _session(observed, trading_days, half_days, has_calendar)
    if not has_calendar and "calendar" in result:
        issues.append("calendar: 日期范围内缺少交易日历")
    for quote in quotes:
        # Cash indices normally publish only during regular sessions.
        if session == "regular" or session == "pre_market" and quote["kind"] != "index":
            point = quote[session]
            if point is None or point["freshness"] != "fresh":
                issues.append(f"{quote['symbol']}: 当前交易时段缺少新鲜报价")
    news = []
    undated_news = 0
    for raw in result.get("news", []):
        when = _timestamp(raw.get("published_at"))
        if when is None:
            undated_news += 1
            continue
        if when > observed or when.astimezone(NY).date() < start:
            continue
        news.append({"symbol": settings.news_symbol, "title": raw["title"], "url": raw.get("url"),
                     "published_at": when.isoformat(), "source": raw.get("source") or "Longbridge news"})
    news.sort(key=lambda item: _timestamp(item["published_at"]), reverse=True)
    if undated_news:
        issues.append(f"news: {undated_news} 条资讯缺少可核对的发布时间")
    supplementary = [_supplementary_point(key, raw, error, observed, settings, trading_days + half_days)
                     for key, (raw, error) in readings.items()]
    effective_cnn = _effective_cnn(supplementary)
    for point in supplementary:
        if point["id"] in {CNN_ID, FGSCORE_ID}:
            continue
        if point["freshness"] not in {"fresh", "daily_close"}:
            issues.append(f"{point['name']}: {point['reason']}")
    if effective_cnn and effective_cnn["selection_status"] == "unavailable":
        issues.append("CNN 贪恐指数缺少带有效时间的读数")
    has_data = bool(result) or any(point["value"] is not None for point in supplementary)
    status = "unavailable" if not has_data else ("partial" if issues else "available")
    return {
        "schema_version": "market-context/2.0",
        "data_policy": {"quote_max_age_seconds": settings.quote_max_age_seconds,
                        "temperature_max_age_seconds": settings.temperature_max_age_seconds,
                        "max_quote_skew_seconds": settings.max_quote_skew_seconds,
                        "external_sources": settings.external_sources.model_dump()},
        "as_of": observed.isoformat(), "market_date": day.isoformat(), "timezone": NY.key,
        "mode": "replay" if now is not None else "live",
        "status": status, "issues": issues, "quotes": quotes,
        "supplementary": supplementary,
        "effective_cnn": effective_cnn,
        "analysis": benchmark_spread(quotes, session, observed, settings.max_quote_skew_seconds),
        "sentiment": temperature, "temperature_history": history,
        "temperature_history_window": {"start": history_start.isoformat(), "end": history_end.isoformat(),
                                       "source": "Longbridge US market_temperature_history"},
        "calendar": {"session": session, "trading_days": trading_days,
                     "half_trading_days": half_days, "source": "Longbridge US trading_days",
                     "start": start.isoformat(), "end": end.isoformat(),
                     "events": _events(settings.calendar_events, start, end, observed)},
        "news": news, "news_symbol": settings.news_symbol,
        "leads": _events(settings.leads, start, day, observed),
        "coverage": {"requested_quotes": len(symbols), "returned_quotes": returned,
                     "news_count": len(news)},
    }


_cache_lock = Lock()
_cache: tuple[ContextSettings, float, dict] | None = None


def create_provider(settings: ContextSettings) -> LongbridgeProvider:
    executable = settings.cli_executable
    local_cli = ROOT / "work" / "longbridge" / "longbridge.exe"
    if executable == "longbridge" and os.name == "nt" and local_cli.is_file():
        executable = str(local_cli)
    return LongbridgeProvider(executable=executable, timeout=settings.cli_timeout_seconds)


def get_market_context() -> dict:
    global _cache
    settings = load_settings()
    with _cache_lock:
        if _cache and _cache[0] == settings and monotonic() < _cache[1]:
            return _cache[2]
        provider = create_provider(settings)
        snapshot = build_market_context(settings, provider)
        _cache = (settings, monotonic() + settings.cache_seconds, snapshot)
        return snapshot
