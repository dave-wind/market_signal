"""US release calendar, using the upstream event instant and New York trading dates."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from .context_provider import ProviderError, _timestamp
from .market_context import NY, ROOT, create_provider, load_settings

SH = ZoneInfo("Asia/Shanghai")
CONFIG = ROOT / "config" / "economic_calendar.json"
STATES = ("previous", "estimate", "actual")
_cache = {}
_lock = Lock()


def _macro_event(row, observed, settings):
    stamp = _timestamp(row.get("datetime"))
    title = row.get("content")
    if not stamp or not row.get("id") or not isinstance(title, str) or not title.strip():
        raise ValueError("incomplete macro event")
    title = re.sub(r"^美国\s*[,，]\s*", "", title).strip()
    when = datetime.fromisoformat(stamp)
    candidates = {name: set() for name in STATES}
    for item in row.get("data_kv") or []:
        if not isinstance(item, dict) or item.get("type") not in candidates:
            continue
        # Longbridge supplies an empty raw field when no value is published.
        # Preserve a true zero but reject placeholders, including display-only ones.
        value = item.get("value_raw", item.get("value"))
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            value = str(value).strip()
            if value.casefold() not in {"", "-", "--", "—", "n/a", "na", "null", "nan"}:
                candidates[item["type"]].add(value)
    values = {key: next(iter(items)) if len(items) == 1 else None for key, items in candidates.items()}
    ambiguous = [key for key, items in candidates.items() if len(items) > 1]
    if when > observed:
        values["actual"] = None
    ext = row.get("ext") or {}
    series_id = row.get("chart_uid") or None
    label = settings["series_labels"].get(series_id, title)
    unit = str(ext.get("unit") or "").strip().casefold()
    if unit in {"百分比", "%", "percent", "percentage"}:
        measure = "percent"
    elif unit in {"指数", "指数点", "点", "index", "points"}:
        measure = "index_level"
    else:
        measure = "source_units"
    # Ordered first match preserves e.g. services PMI and manufacturing payrolls.
    category = next(rule["key"] for rule in settings["category_rules"]
                    if rule["pattern"] is None or re.search(rule["pattern"], title, re.IGNORECASE))
    return {
        "id": str(row["id"]), "title": title, "category": category, "series_id": series_id,
        "series_label": label, "measure": measure, "ambiguous_values": ambiguous,
        "timestamp": when.astimezone(timezone.utc).isoformat(), "event_date": when.astimezone(NY).date().isoformat(),
        "time_et": when.astimezone(NY).isoformat(), "time_cn": when.astimezone(SH).isoformat(),
        "status": "scheduled" if when > observed else "published" if values["actual"] is not None else "awaiting_value",
        "importance": row["star"], "period": ext.get("period"), "unit": ext.get("unit"),
        "multiplier": ext.get("numeral"), "currency": ext.get("currency"), **values,
        "source": "Longbridge finance-calendar", "checked_at": observed.isoformat(),
    }


def calendar_settings():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _macro_page(provider, start, end):
    try:
        return provider.macro_page(start, end)
    except ProviderError as exc:
        # The CLI wraps the provider's one-second rate limit as a request failure.
        if str(exc) != "longbridge_request_failed":
            raise
        sleep(1.05)
        return provider.macro_page(start, end)


def build_calendar(provider, start: date, weeks: int, *, now=None, settings=None):
    if weeks not in (1, 2):
        raise ValueError("Calendar supports one or two weeks")
    observed = now or datetime.now(timezone.utc)
    if not observed.tzinfo:
        raise ValueError("Calendar requires a timezone-aware observation time")
    settings = calendar_settings() if settings is None else settings
    if "category_rules" not in settings or "series_labels" not in settings:
        settings = {**calendar_settings(), **settings}
    end = start + timedelta(days=7 * weeks - 1)
    issues = []
    try:
        sessions = provider.trading_days(start, end)
        if not sessions["trading_days"] and not sessions["half_trading_days"]:
            raise ProviderError("empty_calendar")
    except (ProviderError, KeyError, TypeError):
        sessions = None
        issues.append("交易所开闭市数据暂缺")
    cursor, padded_end = start - timedelta(days=1), end + timedelta(days=1)
    events = {}
    skipped = 0
    pages = 0
    macro_issue = None
    try:
        for page_no in range(6):
            page = _macro_page(provider, cursor, padded_end)
            pages += 1
            for group in page["list"]:
                if not isinstance(group, dict) or not isinstance(group.get("infos"), list):
                    skipped += 1
                    continue
                for row in group["infos"]:
                    if not isinstance(row, dict):
                        skipped += 1
                        continue
                    if row.get("market") != "US" or row.get("type") != "macrodata" or row.get("star") not in (2, 3):
                        continue
                    try:
                        event = _macro_event(row, observed, settings)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        skipped += 1
                        continue
                    if start.isoformat() <= event["event_date"] <= end.isoformat():
                        events[event["id"]] = event
            cursor_text = page.get("next_date")
            if not cursor_text:
                break
            next_date = date.fromisoformat(cursor_text)
            if next_date > padded_end:
                break
            if next_date <= cursor or page_no == 5:
                macro_issue = "长桥宏观日历分页未完整返回"
                break
            cursor = next_date
    except (ProviderError, ValueError, KeyError, TypeError, AttributeError):
        macro_issue = "长桥宏观日历暂缺或返回格式异常"
    if macro_issue:
        issues.append(macro_issue)
    elif not events:
        issues.append("长桥在此区间未返回二至三星美国宏观指标，发布计划覆盖情况未知")
    if skipped:
        issues.append(f"{skipped} 条上游记录缺少有效格式、时间或标识")
    ambiguous = sum(bool(event["ambiguous_values"]) for event in events.values())
    if ambiguous:
        issues.append(f"{ambiguous} 项指标含冲突的来源数值，对应字段留空")
    groups = {}
    for n in range(7 * weeks):
        day = start + timedelta(days=n)
        key = day.isoformat()
        if sessions is None:
            session = "unknown"
        elif key in sessions["half_trading_days"]:
            session = "half"
        elif key in sessions["trading_days"]:
            session = "full"
        else:
            session = "weekend" if day.weekday() >= 5 else "closed"
        close = time(13 if session == "half" else 16)
        groups[key] = {"date": key, "session": session, "opens_at": None, "closes_at": None,
                       "events": [], "official_releases": []}
        if session in ("full", "half"):
            groups[key].update(opens_at=datetime.combine(day, time(9, 30), NY).isoformat(),
                               closes_at=datetime.combine(day, close, NY).isoformat())
    for item in settings.get("official_releases", []):
        if item["date"] in groups:
            groups[item["date"]]["official_releases"].append(item)
    for event in sorted(events.values(), key=lambda e: (e["timestamp"], -e["importance"], e["title"])):
        groups[event["event_date"]]["events"].append(event)
    return {"schema_version": "us-calendar/1.1", "start": start.isoformat(), "end": end.isoformat(),
            "weeks": weeks, "timezone": NY.key, "as_of": observed.isoformat(),
            "status": "partial" if issues else "available", "issues": issues,
            "categories": {rule["key"]: rule["label"] for rule in settings["category_rules"]},
            "coverage": {"market": "US", "type": "macrodata", "stars": [2, 3],
                         "source": "Longbridge finance-calendar", "pages_received": pages},
            "count": len(events), "days": list(groups.values())}


def get_calendar(start=None, weeks=None):
    settings = calendar_settings()
    day = start or datetime.now(NY).date()
    if not 1901 <= day.year <= 2098:
        raise ValueError("日期超出日历支持范围")
    monday = day - timedelta(days=day.weekday())
    weeks = settings["default_weeks"] if weeks is None else weeks
    key = (monday, weeks)
    with _lock:
        if key in _cache and _cache[key][0] > monotonic():
            return _cache[key][1]
        data = build_calendar(create_provider(load_settings()), monday, weeks, settings=settings)
        if len(_cache) >= 8:
            del _cache[next(iter(_cache))]
        ttl = settings["cache_seconds"] if data["status"] == "available" else 20
        _cache[key] = monotonic() + ttl, data
        return data
