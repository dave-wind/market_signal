from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os
import tarfile

import dbcheck
import export_mac


class TransferTests(TestCase):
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
