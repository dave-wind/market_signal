import unittest
from datetime import datetime

from market_signal.research_features import NDX, SPX, benchmark_spread


OBSERVED = datetime.fromisoformat("2026-11-23T15:10:00+00:00")


def quote(symbol, change, stamp="2026-11-23T10:09:59-05:00", freshness="fresh"):
    return {"symbol": symbol, "regular": {"change_pct": change, "as_of": stamp,
                                          "freshness": freshness}}


class BenchmarkSpreadTests(unittest.TestCase):
    def test_difference_is_signed_in_percentage_points_with_original_timestamps(self):
        for ndx, spx, expected in ((2.1256, -0.1256, 2.2512), (0.0, 1.5, -1.5), (1.5, 1.5, 0.0)):
            with self.subTest(ndx=ndx, spx=spx):
                u, v = quote(NDX, ndx), quote(SPX, spx, "2026-11-23T15:09:59Z")
                result = benchmark_spread([v, u], "regular", OBSERVED, 0)
                self.assertEqual(result["status"], "observed")
                self.assertEqual(result["value"], expected)
                self.assertEqual(result["unit"], "percentage_points")
                self.assertIsNone(result["probability_up"])
                self.assertEqual(result["inputs"], {SPX: v["regular"], NDX: u["regular"]})

    def test_requires_both_cash_indices_and_their_fresh_regular_returns(self):
        for invalid in ([quote("QQQ.US", 2.0)], [{"symbol": NDX, "regular": None}],
                        [quote(NDX, None)], [quote(NDX, 2.0, freshness="stale")],
                        [{"symbol": NDX, "pre_market": quote(NDX, 2.0)["regular"]}]):
            with self.subTest(invalid=invalid):
                result = benchmark_spread([quote(SPX, 1.0), *invalid], "regular", OBSERVED, 60)
                self.assertEqual(result["status"], "insufficient_data")
                self.assertIsNone(result["value"])

    def test_preopen_previous_day_and_future_stamps_are_unusable(self):
        for stamp in ("2026-11-23T09:29:59-05:00", "2026-11-20T10:09:59-05:00",
                      "2026-11-23T10:10:01-05:00"):
            with self.subTest(stamp=stamp):
                report = benchmark_spread([quote(NDX, 2, stamp), quote(SPX, 1, stamp)],
                                          "regular", OBSERVED, 10)
                self.assertEqual(report["status"], "insufficient_data")
                self.assertIsNone(report["value"])

    def test_skew_limit_is_inclusive_and_symmetric(self):
        earlier, later = "2026-11-23T10:09:29-05:00", "2026-11-23T15:09:59Z"
        for t1, t2 in ((earlier, later), (later, earlier)):
            pair = [quote(NDX, 2, t1), quote(SPX, 1, t2)]
            self.assertEqual(benchmark_spread(pair, "regular", OBSERVED, 30)["value"], 1)
            self.assertIsNone(benchmark_spread(pair, "regular", OBSERVED, 29)["value"])

    def test_session_gate_precedes_compare(self):
        pair = [quote(NDX, 4), quote(SPX, -1)]
        for session in ("pre_market", "closed", "outside_regular", "unknown"):
            with self.subTest(session=session):
                self.assertIsNone(benchmark_spread(pair, session, OBSERVED, 30)["value"])
