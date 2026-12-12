from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .engine import MARKET_SYMBOLS, required_symbols
from .models import Bundle, Candle, Quote, canonical

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = ROOT / "data" / "current_snapshot.json"
DEMO_DATA = ROOT / "data" / "snapshots" / "2026-11-06" / "longbridge_snapshot.json"
_sdk_lock = threading.Lock()
_sdk_context = None
_history_cache = {}


def snapshot_path(path=None):
    fallback = DEFAULT_DATA if DEFAULT_DATA.exists() else DEMO_DATA
    return Path(path or os.getenv("MARKET_SIGNAL_DATA_PATH") or fallback)


def load_bundle(path=None):
    return Bundle.model_validate_json(snapshot_path(path).read_bytes())


def save_bundle(bundle: Bundle, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(bundle.model_dump_json(), encoding="utf-8")
    temporary.replace(path)


def fetch_longbridge(symbols):
    """Only QuoteContext is used. No trade/account APIs or connector secrets."""
    global _sdk_context
    try:
        from longbridge.openapi import AdjustType, Config, Period, QuoteContext, TradeSessions
    except ImportError as exc:
        raise RuntimeError("Install the optional live adapter: pip install longbridge") from exc
    symbols = sorted(set(canonical(s) for s in symbols))
    now = datetime.now(timezone.utc)
    with _sdk_lock:
        if _sdk_context is None:
            keys = ("LONGBRIDGE_APP_KEY", "LONGBRIDGE_APP_SECRET", "LONGBRIDGE_ACCESS_TOKEN")
            if not all(os.getenv(key) for key in keys):
                raise RuntimeError("Live SDK credentials are not configured; chat MCP authorization is separate")
            os.environ.setdefault("LONGBRIDGE_PRINT_QUOTE_PACKAGES", "false")
            _sdk_context = QuoteContext(Config.from_apikey_env())
        ctx = _sdk_context
        bars = {}
        for symbol in symbols:
            cached = _history_cache.get(symbol)
            if cached and (now - cached[0]).total_seconds() < 1800:
                bars[symbol] = cached[1]
                continue
            rows = ctx.history_candlesticks_by_date(symbol, Period.Day, AdjustType.ForwardAdjust,
                                                     start=now.date() - timedelta(days=1400), end=now.date(),
                                                     trade_sessions=TradeSessions.Intraday)
            candles = [Candle(date=r.timestamp.date(), open=float(r.open), high=float(r.high),
                              low=float(r.low), close=float(r.close), volume=float(r.volume)) for r in rows]
            if len(candles) < 205:
                raise RuntimeError(f"{symbol}: live quote permission returned insufficient daily history")
            bars[symbol] = candles
            _history_cache[symbol] = (now, candles)
        quotes = {}
        for r in ctx.quote(symbols):
            timestamp = r.timestamp
            if timestamp.tzinfo is None:
                raise RuntimeError("SDK returned a quote timestamp without timezone")
            previous = getattr(r, "prev_close", None)
            if previous is None:
                previous = r.prev_close_price
            quotes[r.symbol] = Quote(timestamp=timestamp, last=float(r.last_done),
                                     previous_close=float(previous), open=float(r.open),
                                     high=float(r.high), low=float(r.low))
    return Bundle(source="longbridge_sdk", fetched_at=datetime.now(timezone.utc), adjustment="forward",
                  session="regular", bars=bars, quotes=quotes,
                  notes=["Live SDK; event calendar is not supplied by this adapter."])


def current_bundle(symbol=None):
    provider = os.getenv("MARKET_SIGNAL_PROVIDER", "snapshot")
    if provider == "snapshot":
        return load_bundle()
    if provider == "longbridge":
        return fetch_longbridge(required_symbols(canonical(symbol)) if symbol else MARKET_SYMBOLS)
    raise RuntimeError("MARKET_SIGNAL_PROVIDER must be snapshot or longbridge")
