import json
import unittest
from datetime import datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from market_signal import macro_series as macro
from market_signal.public_indicators import PublicIndicatorError


class MacroSeriesTests(unittest.TestCase):
    def setUp(self):
        self.settings = json.loads(macro.CONFIG.read_text(encoding="utf-8"))
        self.last = macro._month_start(datetime.now(macro.NY).date(), -1)
        self.prior = macro._month_start(self.last, -1)
        macro._cache.clear()
        self.addCleanup(macro._cache.clear)

    def csv(self, url, timeout):
        params = parse_qs(urlparse(url).query)
        key = params["id"][0]
        self.assertLess(params["cosd"], params["coed"])
        return (f"observation_date,{key}\n{self.prior},250\n{self.last},255\n"
                f"{macro._month_start(self.last, 1)},999\n").encode()

    def test_monthly_transforms_and_cache_return_independent_points(self):
        with patch.object(macro, "_download", side_effect=self.csv) as http:
            data = macro.get_macro_series()
            rows = {s["id"]: s for s in data["series"]}
            self.assertEqual(5.0, rows["PAYEMS"]["change"])
            self.assertEqual("千人", rows["PAYEMS"]["change_unit"])
            self.assertEqual(2.0, rows["IPMAN"]["change"])
            self.assertEqual(2.0, rows["CPIAUCSL"]["change"])
            self.assertEqual("个百分点", rows["UNRATE"]["change_unit"])
            self.assertEqual(self.last.isoformat(), rows["UNRATE"]["period"])
            self.assertIsNone(rows["UNRATE"]["release_at"])
            self.assertEqual(2, len(rows["UNRATE"]["points"]))
            rows["IPMAN"]["points"].clear()
            new = macro.get_macro_series()
            self.assertEqual(2, len(new["series"][2]["points"]))
            self.assertEqual(len(self.settings["series"]), http.call_count)

    def test_partial_and_missing_adjacent_month_are_local(self):
        def download(url, timeout):
            if "UNRATE" in url:
                raise PublicIndicatorError("http_500")
            if "PAYEMS" in url:
                return f"observation_date,PAYEMS\n{macro._month_start(self.prior, -1)},100\n{self.last},200\n".encode()
            return self.csv(url, timeout)

        with patch.object(macro, "_download", side_effect=download):
            data = {s["id"]: s for s in macro.get_macro_series()["series"]}
        self.assertEqual(("partial", None), (data["PAYEMS"]["status"], data["PAYEMS"]["change"]))
        self.assertIsNone(data["PAYEMS"]["previous_period"])
        self.assertEqual("unavailable", data["UNRATE"]["status"])
        self.assertIsNone(data["UNRATE"]["fetched_at"])
        self.assertEqual("available", data["IPMAN"]["status"])

    def test_failed_refresh_retains_original_fetch_timestamp(self):
        spec = self.settings["series"][0]
        with patch.object(macro, "_download", side_effect=self.csv):
            first = macro._reading(spec, self.settings)
        key = spec["id"]
        macro._cache[key] = 0, macro._cache[key][1]
        with patch.object(macro, "_download", side_effect=PublicIndicatorError("network_unavailable")):
            stale = macro._reading(spec, self.settings)
        self.assertEqual("stale", stale["status"])
        self.assertEqual("network_unavailable", stale["reason"])
        self.assertEqual(first["points"], stale["points"])
        self.assertEqual(first["fetched_at"], stale["fetched_at"])

    def test_invalid_and_old_monthly_readings(self):
        spec = self.settings["series"][0]
        old = macro._month_start(self.last, -6)
        for raw, status in [
            (b"observation_date,OTHER\n", "unavailable"),
            (f"observation_date,PAYEMS\n{self.last},NaN\n".encode(), "unavailable"),
            (f"observation_date,PAYEMS\n{old},300\n".encode(), "stale"),
        ]:
            with self.subTest(status=status), patch.object(macro, "_download", return_value=raw):
                macro._cache.clear()
                self.assertEqual(status, macro._reading(spec, self.settings)["status"])
