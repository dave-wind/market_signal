from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock

from market_signal.collection import CollectionPolicy, CollectionWorker, NY


def et(day, clock):
    return datetime.fromisoformat(day + "T" + clock).replace(tzinfo=NY)


class MemoryStore:
    def __init__(self):
        self.slots = {}
        self.reports = {}

    def last_slot_date(self):
        return max((day for day, _ in self.slots), default=None)

    def ensure_slots(self, slots):
        for slot in slots:
            self.slots.setdefault((slot["market_date"], slot["slot_key"]), {**slot, "status": "pending"})

    def expire_slots(self, now):
        count = 0
        for row in self.slots.values():
            if row["status"] == "pending" and now >= row["expires_at"]:
                row["status"] = "missed"
                count += 1
        return count

    def slot_status(self, day, key):
        return self.slots[day, key]["status"]

    def store_report(self, day, key, report):
        self.reports[day, key] = report
        row = self.slots[day, key]
        row["status"] = "partial" if report["status"] == "partial" else "captured"
        return {"status": row["status"], "context_id": "test-id", "inserted": True}


class CollectionTests(TestCase):
    def setUp(self):
        self.now = et("2026-11-23", "10:02:00")
        self.store = MemoryStore()
        self.calendar = Mock(return_value={
            "trading_days": ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-30"],
            "half_trading_days": ["2026-11-27"],
        })
        self.report = {"calendar": {"session": "regular"}, "market_date": "2026-11-23", "mode": "live",
                       "status": "partial", "as_of": self.now.isoformat(), "quotes": [{
                           "symbol": ".NDX.US", "regular": {"last_price": 102, "freshness": "fresh",
                                                            "as_of": self.now.isoformat()}}]}
        self.read = Mock(return_value=self.report)

    def worker(self):
        return CollectionWorker(self.calendar, self.read, clock=lambda: self.now)

    def test_partial_saved_once_across_ticks_and_restart(self):
        worker = self.worker()
        self.assertEqual(worker.tick(self.store)["status"], "partial")
        worker.tick(self.store)
        self.calendar.assert_called_once()
        self.worker().tick(self.store)
        self.read.assert_called_once_with()
        self.assertEqual(self.store.reports[self.now.date(), "morning"], self.report)

    def test_expired_slots_never_fetch_a_replacement_and_half_days_use_early_close(self):
        self.now = et("2026-11-23", "10:05:00")
        worker = self.worker()
        result = worker.tick(self.store)
        self.assertEqual(result["slots"][0]["status"], "missed")
        self.assertEqual(result["slots"][1]["scheduled_at"], "2026-11-23T15:50:00-05:00")
        self.now = et("2026-11-27", "12:49:18")
        result = self.worker().tick(self.store)
        self.assertEqual(result["slots"][1]["scheduled_at"], "2026-11-27T12:50:00-05:00")
        self.assertEqual(result["retry_after_seconds"], 42)
        self.assertEqual(len(self.store.slots), 8)
        self.assertEqual(len(self.store.reports), 0)
        self.read.assert_not_called()
        self.assertTrue(all(row["status"] == "missed" for (day, _), row in self.store.slots.items()
                            if day < self.now.date()))

    def test_closure_calendar_failure_and_empty_calendar_are_distinct(self):
        self.now = et("2026-11-26", "10:03:00")
        self.calendar.side_effect = [OSError("unavailable"), {"trading_days": [], "half_trading_days": []},
                                     self.calendar.return_value]
        worker = self.worker()
        self.assertEqual(worker.tick(self.store)["status"], "calendar_unavailable")
        self.assertEqual(worker.tick(self.store)["status"], "calendar_unavailable")
        self.assertEqual(self.calendar.call_count, 1)
        self.now += timedelta(seconds=31)
        self.assertEqual(worker.tick(self.store)["status"], "calendar_unavailable")
        self.now += timedelta(seconds=31)
        self.assertEqual(worker.tick(self.store)["status"], "closed")
        self.read.assert_not_called()
        self.assertFalse(self.store.slots)

    def test_invalid_or_unavailable_reports_retry_in_window(self):
        for change in (
            {"mode": "historical_replay"}, {"as_of": "2026-11-23T10:04:00-05:00"},
            {"status": "unavailable"}, {"market_date": "2026-11-22"}, {"calendar": {"session": "closed"}},
            {"quotes": [{"regular": {"last_price": 102, "freshness": "fresh",
                                     "as_of": "2026-11-23T09:59:59-05:00"}}]},
        ):
            with self.subTest(change):
                self.read.return_value = {**self.report, **change}
                result = self.worker().tick(self.store)
                self.assertEqual(result["status"], "retry")
                self.assertEqual(result["slots"][0]["status"], "pending")
                self.assertFalse(self.store.reports)
        self.read.return_value = self.report
        self.assertEqual(self.worker().tick(self.store)["status"], "partial")

    def test_overrun_and_dst(self):
        def slow_read():
            self.now = et("2026-11-23", "10:05:00")
            return self.report

        self.read.side_effect = slow_read
        result = self.worker().tick(self.store)
        self.assertEqual(result["status"], "missed")
        self.assertFalse(self.store.reports)
        self.assertEqual(CollectionPolicy().slots(et("2026-07-13", "12:00").date(), False)[0]
                         ["scheduled_at"].utcoffset(), timedelta(hours=-4))
