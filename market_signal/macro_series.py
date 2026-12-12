"""Latest-vintage monthly US economic series; each fetch is isolated and cached."""
from __future__ import annotations

import csv
import io
import json
import math
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .public_indicators import PublicIndicatorError, _download as _http_download

CONFIG = Path(__file__).resolve().parents[1] / "config" / "macro_series.json"
NY = ZoneInfo("America/New_York")
SERIES_IDS = {"PAYEMS", "CPIAUCSL", "IPMAN", "UNRATE", "PCEPI", "PCEPILFE"}
_locks = {series: Lock() for series in SERIES_IDS}
_cache = {}


def _download(url, timeout):
    # Use the system TLS/proxy stack on Windows. CPython's urllib timed out
    # on this host even when the OS curl returned the same CSV in two seconds.
    curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    if os.name != "nt" or not curl.is_file():
        return _http_download(url, timeout)
    try:
        result = subprocess.run(
            [str(curl), "--disable", "--silent", "--fail", "--proto", "=https", "--max-filesize", "131072",
             "--max-time", str(timeout), "--", url],
            capture_output=True, timeout=timeout + 1, creationflags=subprocess.CREATE_NO_WINDOW,
            env={key: value for key, value in os.environ.items() if not key.startswith("MARKET_SIGNAL_DB_")})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublicIndicatorError("network_unavailable") from exc
    if result.returncode or len(result.stdout) > 131072:
        raise PublicIndicatorError("http_failure" if result.returncode == 22 else "download_failed")
    return result.stdout


def _month_start(day, delta=0):
    year, month = divmod(day.year * 12 + day.month - 1 + delta, 12)
    return date(year, month + 1, 1)


def _observations(raw, series_id, start, stop):
    """Restrict charts to completed months. An absent adjacent month has no MoM."""
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if rows.fieldnames != ["observation_date", series_id]:
        raise ValueError("unexpected_fred_header")
    values = {}
    for row in rows:
        period = date.fromisoformat(row["observation_date"])
        value = row[series_id]
        if not start <= period < stop or value in ("", "."):
            continue
        if period.day != 1 or period in values:
            raise ValueError("invalid_monthly_period")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError("invalid_monthly_value")
        values[period] = number
    if not values:
        raise ValueError("no_completed_months")
    return values


def _reading(spec, settings):
    series = spec["id"]
    ttl = settings["cache_seconds"]
    with _locks[series]:
        cached = _cache.get(series)
        if cached and monotonic() < cached[0]:
            return deepcopy(cached[1])
        today = datetime.now(NY).date()
        stop = _month_start(today)
        start = _month_start(stop, -settings["months"])
        query = urlencode({"id": series, "cosd": start.isoformat(), "coed": (stop - timedelta(days=1)).isoformat()})
        url = "https://fred.stlouisfed.org/graph/fredgraph.csv?" + query
        result = {**spec, "source": "FRED", "source_url": f"https://fred.stlouisfed.org/series/{series}",
                  "data_url": url, "frequency": "月度", "seasonal_adjustment": "季调", "change_label": "环比",
                  "vintage": "latest_available_at_fetch", "release_at": None, "fetched_at": None,
                  "period": None, "value": None, "previous_period": None, "previous": None,
                  "change": None, "points": [], "reason": None}
        try:
            values = _observations(_download(url, settings["timeout_seconds"]), series, start, stop)
            period = max(values)
            prior = _month_start(period, -1)
            current, previous = values[period], values.get(prior)
            change = None
            if previous is not None:
                if spec["change_type"] == "difference":
                    change = current - previous
                elif previous:
                    change = 100 * (current / previous - 1)
            result.update(period=period.isoformat(), value=current, previous=previous,
                          previous_period=prior.isoformat() if previous is not None else None,
                          change=round(change, 4) if change is not None else None,
                          points=[[d.isoformat(), v] for d, v in sorted(values.items())],
                          fetched_at=datetime.now(timezone.utc).isoformat(),
                          status="available" if change is not None else "partial",
                          reason=None if change is not None else "missing_monthly_comparison")
            age = (today - (_month_start(period, 1) - timedelta(days=1))).days
            if age > settings["stale_days_after_period_end"]:
                result.update(status="stale", reason="old_observation_period")
        except (PublicIndicatorError, ValueError, TypeError, KeyError, csv.Error) as exc:
            ttl = settings["retry_seconds"]
            if cached and cached[1]["points"]:
                result = {**cached[1], "status": "stale"}
            else:
                result["status"] = "unavailable"
            result["reason"] = str(exc) if isinstance(exc, PublicIndicatorError) else "invalid_fred_csv"
        result["checked_at"] = datetime.now(timezone.utc).isoformat()
        _cache[series] = monotonic() + ttl, result
        return deepcopy(result)


def get_macro_series():
    """Latest releases only. For point-in-time studies, read an immutable capture."""
    settings = json.loads(CONFIG.read_text(encoding="utf-8"))
    specs = settings["series"]
    if (not 1 <= settings["months"] <= 120 or not 0 < settings["timeout_seconds"] <= 20
            or not 1 <= settings["retry_seconds"] <= settings["cache_seconds"] <= 86400
            or not 1 <= settings["stale_days_after_period_end"] <= 366
            or not specs or {s["id"] for s in specs} - SERIES_IDS or len({s["id"] for s in specs}) != len(specs)
            or any(s["change_type"] not in {"difference", "percent"} for s in specs)):
        raise ValueError("Invalid macro_series.json configuration")
    with ThreadPoolExecutor(max_workers=len(specs), thread_name_prefix="fred-series") as pool:
        results = list(pool.map(lambda s: _reading(s, settings), specs))
    return {"as_of": datetime.now(timezone.utc).isoformat(), "series": results}
