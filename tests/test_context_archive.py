from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from market_signal.context_archive import read_context_capture, save_context


class ContextArchiveTests(unittest.TestCase):
    def test_retries_share_one_complete_snapshot_and_edits_fail_verification(self):
        report = {"mode": "live", "market_date": "2026-11-23",
                  "as_of": "2026-11-23T14:05:00-05:00", "status": "partial",
                  "issues": ["CNN unavailable"], "analysis": {"value": None}}
        with TemporaryDirectory() as directory:
            with ThreadPoolExecutor(max_workers=3) as pool:
                files = list(pool.map(lambda _: save_context(report, Path(directory)), range(3)))
            self.assertEqual(len(set(files)), 1)
            archived = read_context_capture(files[0])
            self.assertEqual(archived, {**report, "mode": "historical_replay"})
            self.assertEqual(report["mode"], "live")
            files[0].write_text(json.dumps({**archived, "status": "available"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                read_context_capture(files[0])
            with self.assertRaises(ValueError):
                save_context(report, Path(directory))
