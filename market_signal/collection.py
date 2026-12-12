"""US trading-day sampling policy. The worker captures through an injected live reader."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import ceil, isfinite
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
DAY = timedelta(days=1)


@dataclass(frozen=True)
class CollectionPolicy:
    morning_time: time = time(10)
    before_close_minutes: int = 10
    window_minutes: int = 5

    def __post_init__(self):
        if self.morning_time.tzinfo is not None or self.morning_time < time(9, 30):
            raise ValueError("Morning slot must be a New York regular-session wall time")
        if not 1 <= self.window_minutes <= self.before_close_minutes:
            raise ValueError("Capture window must end by the regular or half-day close")
        morning_end = (self.morning_time.hour * 3600 + self.morning_time.minute * 60
                       + self.morning_time.second + self.morning_time.microsecond / 1e6
                       + self.window_minutes * 60)
        if morning_end > 13 * 3600 - self.before_close_minutes * 60:
            raise ValueError("Morning and preclose slots overlap on a US half day")

    def slots(self, day: date, half_day: bool) -> list[dict]:
        market_close = datetime.combine(day, time(13 if half_day else 16), NY)
        starts = {
            "morning": datetime.combine(day, self.morning_time, NY),
            "preclose": market_close - timedelta(minutes=self.before_close_minutes),
        }
        return [{"market_date": day, "slot_key": key, "scheduled_at": start,
                 "expires_at": start + timedelta(minutes=self.window_minutes)}
                for key, start in starts.items()]


def _aware(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.utcoffset() is not None else None


def capture_issue(report, scheduled_at, expires_at, now) -> str | None:
    """Validate the actual snapshot and its source times without changing its payload."""
    if now < scheduled_at or now >= expires_at:
        return "outside_window"
    if not isinstance(report, dict) or report.get("mode") != "live":
        return "not_live"
    if report.get("status") not in {"available", "partial"}:
        return "unavailable"
    stamp = _aware(report.get("as_of"))
    day = scheduled_at.astimezone(NY).date().isoformat()
    if stamp is None or not scheduled_at <= stamp <= now or report.get("market_date") != day:
        return "observation_outside_window"
    if (report.get("calendar") or {}).get("session") != "regular":
        return "regular_session_unconfirmed"
    for quote in report.get("quotes") or []:
        regular = quote.get("regular") or {}
        price = regular.get("last_price")
        quoted_at = _aware(regular.get("as_of"))
        if (regular.get("freshness") == "fresh" and quoted_at is not None
                and scheduled_at <= quoted_at <= stamp
                and type(price) in {float, int} and isfinite(price) and price > 0):
            return None
    return "no_fresh_in_window_quote"


def _now():
    return datetime.now(timezone.utc)


class CollectionWorker:
    def __init__(self, calendar_reader, snapshot_reader, *, clock=_now, policy=None):
        self.calendar_reader = calendar_reader
        self.snapshot_reader = snapshot_reader
        self.clock = clock
        self.policy = policy or CollectionPolicy()
        self._planned_day = None
        self._slots = []
        self._retry_calendar_at = None

    def _read_calendar(self, start, end):
        # Include surrounding sessions so an empty response isn't mistaken for a holiday.
        try:
            calendar = self.calendar_reader(start, end + timedelta(days=6))
            full = {date.fromisoformat(d) for d in calendar["trading_days"]}
            half = {date.fromisoformat(d) for d in calendar["half_trading_days"]}
        except (RuntimeError, OSError, ValueError, KeyError, TypeError):
            return None
        return (full | half, half) if full or half else None

    def _plan_day(self, store, today):
        # Initially start with today's exchange date. Past scheduled dates establish
        # the beginning of coverage after a restart; never recreate historical prices.
        previous = store.last_slot_date()
        start = min(today, previous + DAY) if previous is not None else today
        today_slots = []
        while start <= today:
            end = min(today, start + timedelta(days=23))
            calendar = self._read_calendar(start, end)
            if calendar is None:
                return False
            trading, half = calendar
            batch = []
            for day in sorted(day for day in trading if start <= day <= end):
                slots = self.policy.slots(day, day in half)
                batch.extend(slots)
                if day == today:
                    today_slots = slots
            if batch:
                store.ensure_slots(batch)
            start = end + DAY
        self._slots = today_slots
        self._planned_day = today
        self._retry_calendar_at = None
        return True

    def tick(self, store):
        now = self.clock()
        if _aware(now) is None:
            raise ValueError("Worker clock must include a timezone")
        today = now.astimezone(NY).date()
        response = {"market_date": today.isoformat(), "status": "waiting", "slots": [],
                    "expired_slots": 0, "retry_after_seconds": 60}
        if self._planned_day != today:
            retry_at = self._retry_calendar_at
            if retry_at is None or now >= retry_at:
                if not self._plan_day(store, today):
                    self._retry_calendar_at = self.clock() + timedelta(seconds=30)
            if self._planned_day != today:
                response.update(status="calendar_unavailable",
                                retry_after_seconds=max(1, ceil((self._retry_calendar_at - now).total_seconds())))
                response["expired_slots"] = store.expire_slots(now)
                return response
        now = self.clock()
        response["expired_slots"] = store.expire_slots(now)
        if not self._slots:
            response["status"] = "closed"
        for slot in self._slots:
            key = slot["slot_key"]
            status = store.slot_status(today, key)
            start, end = slot["scheduled_at"], slot["expires_at"]
            info = {"slot_key": key, "scheduled_at": start.isoformat(),
                    "expires_at": end.isoformat(), "status": status}
            response["slots"].append(info)
            if status != "pending":
                continue
            if now < start:
                response["retry_after_seconds"] = min(response["retry_after_seconds"],
                                                       max(1, ceil((start - now).total_seconds())))
                continue
            if now >= end:
                continue
            try:
                report = self.snapshot_reader()
                finished = self.clock()
                issue = capture_issue(report, start, end, finished)
            except (RuntimeError, OSError, ValueError):
                finished = self.clock()
                issue = "snapshot_read_failed"
            if finished >= end:
                response["expired_slots"] += store.expire_slots(finished)
                info["status"] = store.slot_status(today, key)
                response["status"] = info["status"]
            elif issue:
                info["reason"] = issue
                response.update(status="retry", retry_after_seconds=min(30, max(1, ceil((end - finished).total_seconds()))))
            else:
                stored = store.store_report(today, key, report)
                info.update(status=stored["status"], context_id=stored.get("context_id"))
                response["status"] = stored["status"]
        return response
