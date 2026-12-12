import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock

from market_signal import research_db as db,db_schema


def catalog(cursor, *, broken_key=False):
    specs=[db_schema.catalog()[db.PREFIX+key] for key in db.COLUMNS]
    tables=[(spec.name,'InnoDB',spec.comment) for spec in specs]
    cols=[(spec.name,column.name,column.data_type,'YES' if column.nullable else 'NO',column.comment,
           'auto_increment' if column.name=='id' else 'on update CURRENT_TIMESTAMP(6)' if column.name=='update_time' else '',column.default)
          for spec in specs for column in spec.columns]
    keys=[(spec.name,name,column) for spec in specs for name,fields in {'PRIMARY':['id'],**spec.unique}.items() for column in fields]
    if broken_key:keys=[key for key in keys if not (key[0]==specs[0].name and key[1]=='PRIMARY')]
    cursor.fetchall.side_effect=[tables,cols,keys,[]]


class ResearchDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.cursor = self.conn.cursor.return_value.__enter__.return_value
        self.archive = json.loads((Path(__file__).resolve().parents[1] /
                                   "data/runs/2026-11-23/market_context.json").read_text(encoding="utf-8"))
        self.dossier = {"version": 1, "reports": [{
            "id": "example", "title": "Example", "as_of": "2026-11-24T00:00:00+08:00",
            "summary": "Reviewed source claims.", "market_date": None, "file_name": "test.pdf",
            "page_count": 2, "evidence": [{"id": "e1", "kind": "fact", "source": "Published source",
                                           "source_url": "test.pdf#page=2", "page": 2,
                                           "statement": "The report describes a score."}],
            "hypotheses": [{"id": "h1", "statement": "A testable implication.",
                            "falsifier": "Opposite future observations.", "evidence_ids": ["e1"]}],
        }]}

    def test_replay_context_id_and_observations_are_reproducible(self):
        left = db._context_rows(self.archive)
        right = db._context_rows(dict(reversed(list(self.archive.items()))))
        self.assertEqual(left, right)
        self.assertEqual(len(left["context"]), 1)
        self.assertEqual(left["context"][0][1].hour, 16)
        self.assertEqual(sum(row[2] == "event_minute" for row in left["observation"]), 18)
        self.assertEqual(sum(row[2] == "daily_history" for row in left["observation"]), 5)
        catalog(self.cursor)
        outcome = db.import_context(self.conn, self.archive)
        self.assertEqual(outcome["context_id"], left["context"][0][0])
        self.conn.commit.assert_called_once()

    def test_theme_history_preserves_source_time_missing_values_and_member_evidence(self):
        themes = [{"id": "chips", "return_pct": 0.0, "as_of": "2026-11-23T10:00:00-05:00",
                   "members": [{"symbol": "SOXX.US", "return_pct": 0.0}]},
                  {"id": "sample", "return_pct": None, "as_of": None, "members": []}]
        self.archive["sectors"] = {"model_version": "test/1", "market_date": "2026-11-23",
                                   "session": "regular", "themes": themes}
        rows = [r for r in db._context_rows(self.archive)["observation"] if r[2] == "industry_theme"]
        self.assertEqual([r[7] for r in rows], [0, None])
        self.assertEqual([json.loads(r[-1]) for r in rows], themes)
        self.assertEqual(rows[0][5].hour, 15)
        self.assertIsNone(rows[1][5])

    def test_dossier_source_page_and_evidence_links_are_written_together(self):
        catalog(self.cursor)
        outcome = db.import_dossier(self.conn, self.dossier)
        self.assertEqual(outcome["covered_rows"], {"report": 1, "evidence": 1,
                                                   "hypothesis": 1, "hypothesis_evidence": 1})
        evidence = self.cursor.executemany.call_args_list[1].args[1][0]
        self.assertEqual(evidence[0], outcome["report_hashes"][0])
        self.assertEqual(evidence[-1], 2)
        rows = db._dossier_rows(self.dossier)
        self.assertEqual(rows["hypothesis_evidence"][0][1:], ("h1", "e1"))

    def test_bad_evidence_link_rejected_before_writing(self):
        self.dossier["reports"][0]["hypotheses"][0]["evidence_ids"] = ["absent"]
        with self.assertRaisesRegex(ValueError, "evidence references"):
            db.import_dossier(self.conn, self.dossier)
        self.conn.begin.assert_not_called()

    def test_preexisting_foreign_table_and_incompatible_primary_key_are_untouched(self):
        self.cursor.fetchall.side_effect = [[("msr_v1_context", "InnoDB", "")]]
        with self.assertRaisesRegex(RuntimeError, "Unexpected existing research table"):
            db.initialize_schema(self.conn)
        self.assertEqual(self.cursor.execute.call_count, 1)
        catalog(self.cursor, broken_key=True)
        with self.assertRaisesRegex(RuntimeError, "primary key"):
            db.import_context(self.conn, self.archive)
        self.cursor.executemany.assert_not_called()
        self.conn.rollback.assert_called_once()

    def test_insertion_failure_rolls_back_the_entire_dossier(self):
        catalog(self.cursor)
        self.cursor.executemany.side_effect = [None, RuntimeError("DB unavailable")]
        with self.assertRaisesRegex(RuntimeError, "DB unavailable"):
            db.import_dossier(self.conn, self.dossier)
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()
