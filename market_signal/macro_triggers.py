"""Source-time events for the existing macro collector."""
from datetime import datetime, timedelta
from hashlib import sha256
import json

from pydantic import AwareDatetime, BaseModel

from .market_context import NY

LOOKBACK = timedelta(days=7)


class Trigger(BaseModel):
    kind: str
    title: str
    at: AwareDatetime
    source: str
    url: str | None = None
    actual: str | None = None
    estimate: str | None = None
    unit: str | None = None
    multiplier: str | None = None


class Mark(BaseModel):
    fingerprint: str
    at: AwareDatetime


def snapshot(calendar, news, now):
    """Collect eligible evidence, retaining distinct due, published and revised states."""
    events, upcoming = {}, []
    def calendar_event(key, at, title, source, url=None, row=None):
        if at > now:
            upcoming.append(at)
            return
        if at < now - LOOKBACK:
            return
        facts = dict(title=title, at=at, source=source, url=url)
        events[key + ":due"] = Trigger(kind="calendar_due", **facts)
        if row and row.get("actual") is not None:
            multiplier = row.get("multiplier")
            events[key + ":release"] = Trigger(kind="release", actual=str(row["actual"]),
                estimate=row.get("estimate"), unit=row.get("unit"),
                multiplier=str(multiplier) if multiplier is not None else None, **facts)

    for day in calendar.get("days", []):
        for row in day["events"]:
            identity = row.get("id") or row["timestamp"] + ":" + row["title"]
            calendar_event("lb:" + str(identity), datetime.fromisoformat(row["timestamp"]),
                           row["title"], row.get("source") or "Longbridge finance-calendar", row=row)
        for row in day.get("official_releases", []):
            if row.get("time_et"):
                at = datetime.fromisoformat(row["date"] + "T" + row["time_et"]).replace(tzinfo=NY)
                key = "agency:" + row["agency"] + ":" + row["date"] + ":" + row["title"]
                calendar_event(key, at, row["title"], row["agency"], row.get("url"))
    for batch in news.values():
        for lead in batch.leads:
            if now - LOOKBACK <= lead.published_at <= now:
                key = "news:" + sha256(lead.url.split("#")[0].encode()).hexdigest()[:24]
                events[key] = Trigger(kind="news", title=lead.title, at=lead.published_at,
                                      source=lead.source, url=lead.url)
    return events, min(upcoming, default=None)


def changes(events, previous, now):
    marks = {key: mark for key, mark in previous.items() if mark.at >= now - LOOKBACK}
    fresh = []
    for key, event in events.items():
        # A source reordering a search result or repeating a headline leaves its URL stable.
        fields = [event.at.isoformat(), event.actual, event.estimate, event.unit] if event.kind != "news" else key
        if event.kind == "release" and event.multiplier not in {None, "", "1"}:
            fields.append(event.multiplier)
        fingerprint = sha256(json.dumps(fields).encode()).hexdigest()[:20]
        before = marks.get(key)
        if before is None or before.fingerprint != fingerprint:
            revised = before is not None and event.kind == "release"
            fresh.append(event.model_copy(update={"kind":"revision"}) if revised else event)
        marks[key] = Mark(fingerprint=fingerprint, at=event.at)
    return marks, sorted(fresh, key=lambda e: (e.at, e.kind, e.title))
