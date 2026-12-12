import json
import sqlite3
import unittest
from unittest.mock import MagicMock

from pydantic import ValidationError

from market_signal.forward_outcomes import MODEL_VERSION
from market_signal.signal_validation import HorizonValidation, validation_summary


class SignalValidationTests(unittest.TestCase):
    def setUp(self):
        # Run the aggregate SQL on actual joined rows, adapting only the driver's
        # placeholders and MySQL's JSON scalar unquoting to the in-memory engine.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        db.executescript("""
            CREATE TABLE msr_v1_schedule_slot(market_date, slot_key, slot_status, context_id);
            CREATE TABLE msr_v1_observation(context_id, category, series_key, source_name, detail_json);
            CREATE TABLE msr_v1_forward_outcome(market_date, slot_key, horizon, model_version, status, excess_vs_market_pp);
        """)
        self.db = db
        self.connection = MagicMock()
        cursor = self.connection.cursor.return_value.__enter__.return_value
        native = db.cursor()
        cursor.execute.side_effect = lambda query, args: native.execute(query.replace("%s", "?"), args)
        cursor.fetchall.side_effect = native.fetchall
        self.stock = {"symbol": "NVDA.US", "signal": "sell_watch", "model_version": "rules/1"}

    def test_relative_direction_only_in_matching_captured_slots_and_versions(self):
        signals = [("a", "sell_watch", "rules/1"), ("b", "sell_watch", "rules/1"), ("c", "buy_watch", "rules/1"),
                   ("old", "sell_watch", "rules/0"), ("manual", "sell_watch", "rules/1")]
        self.db.executemany("INSERT INTO msr_v1_observation VALUES (?, 'stock_signal', 'NVDA.US', ?, ?)",
                            [(slot, version, json.dumps({"signal": signal})) for slot, signal, version in signals])
        self.db.executemany("INSERT INTO msr_v1_schedule_slot VALUES ('2026-10-01', ?, 'captured', ?)",
                            [(name, name) for name, _, _ in signals if name != "manual"])
        rows = [("a", 1, MODEL_VERSION, "observed", -3), ("b", 1, MODEL_VERSION, "observed", 0),
                ("a", 5, MODEL_VERSION, "ineligible", None), ("b", 5, MODEL_VERSION, "pending", None),
                ("a", 20, "old-outcome", "observed", 99), ("c", 1, MODEL_VERSION, "observed", 4)]
        self.db.executemany("INSERT INTO msr_v1_forward_outcome VALUES ('2026-10-01', ?, ?, ?, ?, ?)", rows)
        result = validation_summary(self.connection, self.stock)
        self.assertEqual((result.matched_slots, result.distinct_dates), (2, 1))
        one, five, twenty = result.horizons
        self.assertEqual((one.observed, one.aligned, one.mean_excess_pp), (2, 1, -1.5))
        self.assertEqual((five.pending, five.ineligible, five.mean_excess_pp), (1, 1, None))
        self.assertEqual((twenty.pending, twenty.observed), (2, 0))
        buy = validation_summary(self.connection, {**self.stock, "signal": "buy_watch"})
        self.assertEqual((buy.matched_slots, buy.horizons[0].aligned), (1, 1))

    def test_empty_cohort_distinguished_from_unknown_or_unsupported_coverage(self):
        empty = validation_summary(self.connection, self.stock)
        self.assertEqual(empty.matched_slots, 0)
        self.assertEqual([(row.observed, row.mean_excess_pp) for row in empty.horizons], [(0, None)] * 3)
        for override, status in [({}, "database_unavailable"), ({"symbol": "AAPL.US"}, "unsupported_symbol"),
                                 ({"signal": "neutral"}, "not_directional")]:
            result = validation_summary(None, {**self.stock, **override})
            self.assertEqual((result.status, result.matched_slots, result.horizons), (status, None, []))
        with self.assertRaises(ValidationError):
            HorizonValidation(sessions=5, observed=1, aligned=2, pending=0, ineligible=0, mean_excess_pp=0.0)
