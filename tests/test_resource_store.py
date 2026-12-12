import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from pydantic import AwareDatetime

from market_signal import research_db, resource_store
from market_signal.models import StrictModel


class Quote(StrictModel):
    value: float
    as_of: AwareDatetime


class ResourceStoreTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cur = self.connection.cursor.return_value.__enter__.return_value
        self.enterContext(patch.object(research_db, "connect_from_env", return_value=self.connection))
        self.enterContext(patch.object(research_db, "_verify_tables"))
        self.now = datetime.now(timezone.utc)
        self.quote = {"value": 12.0, "as_of": self.now.isoformat()}
        self.data = Quote.model_validate(self.quote).model_dump(mode="json")
        payload = research_db._serialize(self.data)
        self.row = (1, self.now.replace(tzinfo=None), research_db._digest(payload), payload)
        self.expired = (1, self.row[1] - timedelta(hours=1), *self.row[2:])
        self.loader = MagicMock(return_value=self.quote)

    def read(self, **kwargs):
        return resource_store.read_resource("quote:v1:NVDA.US", self.loader, Quote, 30, **kwargs)

    def sql(self):
        return [call.args[0] for call in self.cur.execute.call_args_list]

    def test_database_hit_serves_validated_json_without_locking_or_fetching(self):
        self.cur.fetchone.return_value = self.row
        self.assertEqual(self.read(), self.data)
        self.assertEqual(len(self.sql()), 1)
        self.loader.assert_not_called()

    def test_competing_reader_sees_committed_update_after_lock(self):
        self.cur.fetchone.side_effect = [self.expired, (1,), self.row]
        self.assertEqual(self.read(), self.data)
        self.assertIn("GET_LOCK", self.sql()[1])
        self.loader.assert_not_called()

    def test_uncontended_miss_writes_and_reads_back_source_clock(self):
        self.cur.fetchone.side_effect = [None, (1,), None, self.row]
        self.assertEqual(self.read(source_as_of=lambda d: datetime.fromisoformat(d["as_of"])), self.data)
        values = next(call.args[1] for call in self.cur.execute.call_args_list
                      if call.args[0].startswith("INSERT INTO"))
        self.assertEqual(values[3], self.now.replace(tzinfo=None))
        self.assertEqual(self.sql()[-1].split()[0], "SELECT")

    def test_unchanged_refresh_preserves_original_revision(self):
        self.cur.fetchone.side_effect = [self.expired, (1,), self.expired, self.row]
        self.assertEqual(self.read(), self.data)
        self.assertTrue(any(sql.startswith("UPDATE") for sql in self.sql()))
        self.assertFalse(any(sql.startswith("INSERT") for sql in self.sql()))

    def test_failed_refresh_never_falls_back_to_old_snapshot(self):
        self.cur.fetchone.side_effect = [self.expired, (1,), self.expired]
        self.loader.side_effect = RuntimeError("upstream unavailable")
        with self.assertRaisesRegex(RuntimeError, "upstream unavailable"):
            self.read()
        self.connection.__exit__.assert_called_once()

    def test_source_deadline_can_expire_an_otherwise_recent_database_row(self):
        self.cur.fetchone.side_effect = [self.row, (1,), self.row, self.row]
        with self.assertRaises(resource_store.ResourceUnavailable):
            self.read(valid_until=lambda _: self.now - timedelta(seconds=1))
        self.loader.assert_called_once()

    def test_bad_payload_does_not_replace_the_last_valid_observation(self):
        self.cur.fetchone.side_effect = [None, (1,), None]
        self.loader.return_value = {"value": "unknown", "as_of": "missing"}
        with self.assertRaises(resource_store.ResourceUnavailable):
            self.read()
        self.assertFalse(any(sql.startswith(("INSERT", "UPDATE")) for sql in self.sql()))

    def test_changed_database_payload_fails_integrity_even_when_shape_is_valid(self):
        self.cur.fetchone.return_value = (*self.row[:3], research_db._serialize({**self.data, "value": 99}))
        with self.assertRaises(resource_store.ResourceUnavailable):
            self.read()
        self.loader.assert_not_called()

    def test_new_event_invalidates_fresh_snapshot_and_uses_locked_cursor(self):
        changed = Quote.model_validate({**self.quote, "value":13}).model_dump(mode="json")
        payload = research_db._serialize(changed)
        written = (2, self.row[1], research_db._digest(payload), payload)
        self.cur.fetchone.side_effect = [self.row, (1,), self.row, written]
        update = MagicMock(return_value=changed)
        def refresh():
            return resource_store.update_on_change("model", update, Quote, 300, lambda r:r["value"]==13,
                                                   source_as_of=lambda r:datetime.fromisoformat(r["as_of"]))
        self.assertEqual(refresh(), changed)
        update.assert_called_once_with(self.data)
        self.cur.fetchone.side_effect = [self.row, (1,), written]
        self.assertEqual(refresh(), changed)
        update.assert_called_once()
