from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from market_signal import observation_store as db
from market_signal import observation_runner as runner
from market_signal import research_db


class ObservationStoreTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cur = self.connection.cursor.return_value.__enter__.return_value
        with patch.object(research_db, "_verify_tables"):
            self.store = db.ObservationStore(self.connection)
        self.connection.reset_mock()
        self.day = date(2026, 11, 23)

    def test_existing_slot_is_never_replaced_by_second_capture(self):
        self.cur.fetchone.return_value = ("partial", "old", None, None)
        receipt = self.store.store_report(self.day, "preclose", {"mode": "live"})
        self.assertEqual(receipt, {"status": "partial", "context_id": "old", "inserted": False})
        self.assertIn("FOR UPDATE", self.cur.execute.call_args.args[0])
        self.assertEqual(self.cur.execute.call_count, 1)
        self.cur.executemany.assert_not_called()

    def test_expired_pending_slot_cannot_accept_late_capture(self):
        ended = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2)
        self.cur.fetchone.return_value = ("pending", None, ended - timedelta(minutes=5), ended)
        receipt = self.store.store_report(self.day, "preclose", {"as_of": "old"})
        self.assertEqual(receipt["status"], "missed")
        self.cur.executemany.assert_not_called()

    def test_snapshot_and_slot_rollback_as_one_transaction(self):
        current = datetime.now(timezone.utc)
        start = current.replace(tzinfo=None) - timedelta(seconds=1)
        end = start + timedelta(minutes=5)
        self.cur.fetchone.return_value = ("pending", None, start, end)
        self.cur.execute.side_effect = [None, RuntimeError("simulated final link failure")]
        market_day = current.astimezone(db.NY).date()
        point = {"as_of": current.isoformat(), "last_price": 1, "freshness": "fresh"}
        report = {"mode": "live", "as_of": current.isoformat(), "market_date": market_day.isoformat(),
                  "status": "partial", "calendar": {"session": "regular"},
                  "quotes": [{"symbol": "NVDA.US", "regular": point}]}
        with self.assertRaisesRegex(RuntimeError, "final link"):
            self.store.store_report(market_day, "morning", report)
        self.assertEqual(self.cur.executemany.call_count, 2)
        self.connection.commit.assert_not_called()
        self.connection.rollback.assert_called_once()

    def test_outcomes_protect_terminal_states_and_newer_attempts(self):
        result = {"status": "pending", "model_version": "rule1", "evaluated_at": "2026-12-01T10:00:00Z",
                  "reason": "source_timeout"}
        checked = datetime(2026, 12, 1, 11)
        for previous in [("observed", checked), ("ineligible", checked), ("pending", checked)]:
            self.cur.fetchone.side_effect = [("context",), previous]
            self.assertFalse(self.store.store_outcome(self.day, "morning", 5, result)["written"])
        self.cur.fetchone.side_effect = [("context",), ("pending", checked - timedelta(hours=3))]
        self.assertTrue(self.store.store_outcome(self.day, "morning", 5, result)["written"])
        self.assertTrue(self.cur.execute.call_args.args[0].startswith("UPDATE"))
        with self.assertRaises(ValueError):
            self.store.store_outcome(self.day, "morning", 5, {**result, "status": "observed"})
        with self.assertRaises(ValueError):
            self.store.store_outcome(self.day, "morning", 5, {**result, "horizon_sessions": 20})

    def test_candidates_keep_original_bounds_and_share_context_lookup(self):
        start = datetime(2026, 11, 23, 15)
        end = start + timedelta(minutes=5)
        self.cur.fetchall.side_effect = [[(self.day, "morning", "k", start, end, "1,5")],
                                         [("k", '{"mode":"live"}')]]
        candidate, = self.store.outcome_candidates(date(2026, 11, 30))
        self.assertEqual([1, 5], candidate["pending_horizons"])
        self.assertEqual(start.replace(tzinfo=timezone.utc), candidate["scheduled_at"])
        self.assertEqual({"mode": "live"}, candidate["context"])

    def test_signals_keep_as_of_and_score_date_separate(self):
        report = {"quotes": [], "market_watch": {"scope": "US", "phase": "fear_watch",
                  "model_version": "watch/1", "as_of": "2026-11-23T16:00:00Z"},
                  "stock_signals": {"NVDA.US": {"score": 12.5, "score_date": "2026-11-20",
                                  "as_of": "2026-11-23T16:00:03Z", "model_version": "test/v1"}}}
        watch, signal = research_db._observation_rows(report, "sample")
        self.assertEqual(watch[2:4], ("market_watch", "US"))
        self.assertIsNone(watch[7])
        self.assertEqual(json.loads(watch[-1])["phase"], "fear_watch")
        self.assertEqual(signal[2:4], ("stock_signal", "NVDA.US"))
        self.assertEqual(signal[5:9], (datetime(2026, 11, 23, 16, 0, 3), date(2026, 11, 20), 12.5, "0–100"))

    def test_singleton_lock_and_atomic_safe_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with runner._worker_lock(folder), self.assertRaises(RuntimeError):
                with runner._worker_lock(folder):
                    self.fail("Concurrent worker acquired lock")
            with runner._worker_lock(folder), patch.object(runner, "STATUS_FILE", folder / "status.json"):
                first = runner._publish({"state": "running"})
                second = runner._publish({"state": "stopped"})
                self.assertTrue(first["pid"] > 0)
                self.assertEqual(json.loads(runner.STATUS_FILE.read_bytes()), second)
                self.assertFalse(list(folder.glob("*.tmp")))
