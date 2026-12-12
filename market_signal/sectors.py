"""Timestamped US-listed sector proxies and fixed, equal-weight theme samples."""
from datetime import date, datetime, time, timedelta, timezone
from statistics import fmean
from threading import Lock
from time import monotonic
from typing import Literal

from pydantic import Field, model_validator

from .context_provider import ProviderError
from .market_context import NY, ROOT, Symbol, _price, _session, create_provider, load_settings
from .models import StrictModel

MODEL_VERSION = "us-theme-returns/1.0"
CLOSE_TOLERANCE = timedelta(seconds=60)


class Theme(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")
    name: str = Field(min_length=1)
    kind: Literal["etf_proxy", "equal_weight_sample"]
    symbols: list[Symbol] = Field(min_length=1, max_length=12)
    scope: str = Field(min_length=1)
    source_urls: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_members(self):
        if len(self.symbols) != len(set(self.symbols)) or (self.kind == "etf_proxy") != (len(self.symbols) == 1):
            raise ValueError("An ETF proxy requires one symbol; a basket requires distinct constituents")
        return self


class Universe(StrictModel):
    universe_version: str = Field(min_length=1)
    benchmark: Literal["SPY.US"]
    themes: list[Theme] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_ids(self):
        if len({t.id for t in self.themes}) != len(self.themes):
            raise ValueError("Duplicate theme ID")
        return self

    def symbols(self):
        return list(dict.fromkeys([self.benchmark, *(s for theme in self.themes for s in theme.symbols)]))


def _quote_window(now, calendar):
    """Return exchange date and admissible interval for one unambiguous price basis."""
    today = now.astimezone(NY).date()
    full, half = calendar.get("trading_days", []), calendar.get("half_trading_days", [])
    days = sorted({date.fromisoformat(day) for day in [*full, *half] if day <= today.isoformat()})
    session = _session(now, full, half, bool(days))
    if session in {"pre_market", "regular"}:
        start = time(4) if session == "pre_market" else time(9, 30)
        return session, today, datetime.combine(today, start, NY), now
    for day in reversed(days):
        close = datetime.combine(day, time(13 if day.isoformat() in half else 16), NY)
        if close <= now:
            return "last_regular_close", day, close - CLOSE_TOLERANCE, close + CLOSE_TOLERANCE
    return "unknown", None, None, None


def _member(symbol, quotes, window, now, age):
    session, _, start, end = window
    raw = quotes.get(symbol, {})
    if session == "pre_market":
        raw = raw.get("pre_market")
    point = _price(raw, now, age) or {}
    stamp = point.get("as_of")
    when = datetime.fromisoformat(stamp) if stamp else None
    status = point.get("freshness", "missing")
    if session == "unknown":
        status = "calendar_unavailable"
    elif when and (when > now or not start <= when <= end):
        status = "future" if when > now else "outside_session"
    elif point.get("change_pct") is None:
        status = "missing_base" if point.get("last_price") is not None else "missing"
    elif when and (session == "last_regular_close" or status == "fresh"):
        status = "available"
    return {"symbol": symbol, "name": symbol, "as_of": stamp, "status": status,
            "last_price": point.get("last_price"), "prev_close": point.get("prev_close"),
            "return_pct": point["change_pct"] if status == "available" else None}


def _theme_result(theme, quotes, benchmark, skew):
    members = [quotes[symbol] for symbol in theme.symbols]
    usable = [m for m in members if m["status"] == "available"]
    times = sorted(datetime.fromisoformat(m["as_of"]) for m in usable)
    result = {"id": theme.id, "name": theme.name, "method": theme.kind, "description": theme.scope,
              "source_urls": theme.source_urls, "members": members,
              "coverage": {"requested": len(members), "available": len(usable)},
              "as_of": None, "latest_as_of": None, "return_pct": None, "relative_to_spy_pp": None,
              "relative_status": "theme_unavailable", "advance_count": None, "decline_count": None, "flat_count": None}
    if len(usable) != len(members):
        return {**result, "status": "partial" if usable else "unavailable"}
    if (times[-1] - times[0]).total_seconds() > skew:
        return {**result, "status": "unaligned"}
    changes = [m["return_pct"] for m in usable]
    result.update(status="available", return_pct=round(fmean(changes), 4),
                  as_of=times[0].isoformat(), latest_as_of=times[-1].isoformat())
    if theme.kind == "equal_weight_sample":
        result.update(advance_count=sum(x > 0 for x in changes), decline_count=sum(x < 0 for x in changes),
                      flat_count=changes.count(0))
    if benchmark["status"] != "available":
        result["relative_status"] = "benchmark_unavailable"
    else:
        stamp = datetime.fromisoformat(benchmark["as_of"])
        if (max(times[-1], stamp) - min(times[0], stamp)).total_seconds() <= skew:
            result.update(relative_to_spy_pp=round(result["return_pct"] - benchmark["return_pct"], 4),
                          relative_status="available")
        else:
            result["relative_status"] = "unaligned"
    return result


def build_sectors(universe, settings, raw_quotes, calendar, now):
    """Compute an explainable observation, with no provider or clock reads."""
    if now.utcoffset() is None:
        raise ValueError("Sector observations require an aware observation time")
    window = _quote_window(now, calendar)
    by_symbol = {q["symbol"]: q for q in raw_quotes}
    quotes = {s: _member(s, by_symbol, window, now, settings.quote_max_age_seconds) for s in universe.symbols()}
    benchmark = quotes[universe.benchmark]
    themes = [_theme_result(theme, quotes, benchmark, settings.max_quote_skew_seconds) for theme in universe.themes]
    usable = sum(t["return_pct"] is not None for t in themes)
    comparable = sum(t["relative_to_spy_pp"] is not None for t in themes)
    status = "available" if comparable == len(themes) else "partial" if usable else "unavailable"
    return {"model_version": MODEL_VERSION, "universe_version": universe.universe_version, "source": "Longbridge quote",
            "market_date": window[1].isoformat() if window[1] else None, "session": window[0],
            "as_of": now.isoformat(), "status": status, "coverage": {"available": usable, "requested": len(themes),
            "comparable": comparable, "unique_symbols": len(quotes),
            "available_symbols": sum(q["status"] == "available" for q in quotes.values())},
            "policy": {"quote_max_age_seconds": settings.quote_max_age_seconds,
                       "max_quote_skew_seconds": settings.max_quote_skew_seconds,
                       "close_tolerance_seconds": int(CLOSE_TOLERANCE.total_seconds())},
            "benchmark": benchmark, "themes": themes, "probability_up": None}


_lock = Lock()
_cache = None


def _cache_ttl(data, settings, observed):
    ttl = settings.cache_seconds if data["status"] == "available" else min(settings.cache_seconds, 10)
    if data["session"] in {"pre_market", "regular"}:
        points = [data["benchmark"], *(m for t in data["themes"] for m in t["members"])]
        ages = [(observed - datetime.fromisoformat(m["as_of"])).total_seconds()
                for m in points if m["status"] == "available"]
        if ages:
            ttl = min(ttl, max(0, settings.quote_max_age_seconds - max(ages)))
    return ttl


def get_sectors(*, refresh=False):
    """One cached snapshot for the dashboard, CLI, capture and research brief."""
    global _cache
    universe = Universe.model_validate_json((ROOT / "config" / "sectors.json").read_bytes())
    settings = load_settings()
    with _lock:
        now = datetime.now(timezone.utc)
        if not refresh and _cache:
            previous_universe, previous_settings, expires, calendar, data = _cache
            session, market_day, _, _ = _quote_window(now, calendar)
            if (previous_universe == universe and previous_settings == settings and monotonic() < expires
                    and session == data["session"] and (market_day.isoformat() if market_day else None) == data["market_date"]):
                return data
        provider = create_provider(settings)
        today = now.astimezone(NY).date()
        issues = []
        try:
            calendar = provider.trading_days(today - timedelta(days=14), today + timedelta(days=1))
        except ProviderError as exc:
            calendar = {}
            issues.append({"source": "trading_days", "reason": str(exc)})
        rows = []
        symbols = universe.symbols()
        for start in range(0, len(symbols), 50):
            chunk = symbols[start:start + 50]
            try:
                rows.extend(provider.quotes(chunk))
            except ProviderError as exc:
                issues.append({"source": "quotes", "symbols": chunk, "reason": str(exc)})
        observed = datetime.now(timezone.utc)
        data = build_sectors(universe, settings, rows, calendar, observed)
        data["issues"] = issues
        _cache = (universe, settings, monotonic() + _cache_ttl(data, settings, observed), calendar, data)
        return data
