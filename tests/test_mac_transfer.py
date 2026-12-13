from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import os
import tarfile

import dbcheck
import export_mac


class TransferTests(TestCase):
    def test_existing_mac_schema_requires_explicit_opt_in_and_matching_collation(self):
        dbcheck.check_mac_target(Mock(return_value=""))
        with self.assertRaises(ValueError):
            dbcheck.check_mac_target(Mock(return_value="utf8mb4_0900_ai_ci"))
        for collation in ("", "utf8mb4_general_ci"):
            with self.subTest(collation=collation), self.assertRaises(ValueError):
                dbcheck.check_mac_target(Mock(return_value=collation), use_empty=True)

    def test_mac_schema_must_be_empty_including_non_table_objects(self):
        empty = ["utf8mb4_0900_ai_ci", "0", "0", "0", "0"]
        dbcheck.check_mac_target(Mock(side_effect=empty), use_empty=True)
        for i, catalog in enumerate(("tables", "routines", "events", "triggers"), 1):
            counts = empty.copy()
            counts[i] = "1"
            with self.subTest(catalog=catalog), self.assertRaisesRegex(ValueError, catalog):
                dbcheck.check_mac_target(Mock(side_effect=counts), use_empty=True)

    def test_private_bundle_and_revision_checks(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)/"source"
            out = Path(folder)/"bundle"
            (root/"data").mkdir(parents=True)
            (root/"data"/"sample.json").write_text("{}")
            (root/"config").mkdir()
            (root/"config"/"agent.json").write_text("private fixture")
            def dump(*args, **kwargs):
                (out/"quant.sql").write_text("-- fixture")
            with patch.dict(os.environ, MARKET_SIGNAL_DB_NAME="fixture"), \
                 patch.object(export_mac, "git_revision", return_value="a"*40), \
                 patch.object(export_mac, "fingerprint", return_value={"tables":{"msr_v1_test":[]}}), \
                 patch("subprocess.run",side_effect=dump):
                export_mac.build_transfer(root,out,"fixture",["mysqldump"])
            dbcheck.verify_bundle(out)
            with tarfile.open(out/"data.tar.gz") as a:
                self.assertEqual(a.getnames(),["data","data/sample.json"])
            with patch("subprocess.check_output",return_value="b"*40):
                with self.assertRaises(ValueError):
                    dbcheck.verify_checkout(out,root)
            (out/"quant.sql").write_text("modified")
            with self.assertRaises(ValueError):
                dbcheck.verify_bundle(out)
