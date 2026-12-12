import unittest
from datetime import date, datetime, timedelta
from unittest.mock import Mock

from market_signal.context_provider import LongbridgeProvider, ProviderError
from market_signal.forward_outcomes import ForwardOutcomeEvaluator, NY, SYMBOLS


THURSDAY = date(2026, 11, 19)
OPEN = datetime(2026, 11, 19, 10, tzinfo=NY)
CLOSE = OPEN + timedelta(minutes=5)


class Feed:
    def __init__(self):
        self.calls = []
        self.missing = None

    def trading_days(self, start, end):
        days = [start + timedelta(days=i) for i in range((end-start).days + 1)]
        return {"trading_days": [d.isoformat() for d in days if d.weekday() < 5 and
                                 d not in (date(2026, 11, 26), date(2026, 11, 27))],
                "half_trading_days": ["2026-11-27"]}

    def daily_closes(self, symbol, start, end, adjustment):
        self.calls.append((symbol, start, end, adjustment))
        if self.missing == symbol:
            raise ProviderError("test")
        if adjustment == "none":
            return {start: 110}
        return {start + timedelta(days=i): (55 if not i else 66 if symbol == "NVDA.US" else 55)
                for i in range((end-start).days + 1)}


class ForwardOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.feed = Feed()
        self.evaluator = ForwardOutcomeEvaluator(self.feed)
        self.context = {"as_of": (OPEN + timedelta(seconds=10)).isoformat(),
                        "market_date": THURSDAY.isoformat(), "calendar": {"session": "regular"},
                        "quotes": [{"symbol": sym, "regular": {"last_price": 100, "as_of": OPEN.isoformat(),
                                                               "freshness": "fresh"}} for sym in SYMBOLS]}

    def run_at(self, instant):
        return self.evaluator.evaluate(self.context, [1,5,20], instant, scheduled_at=OPEN, expires_at=CLOSE)

    def test_half_day_maturity_holiday_and_split_adjusted_return(self):
        before = self.run_at(datetime(2026, 11, 27, 13, 14, tzinfo=NY))
        self.assertEqual(before[5]["target_date"], "2026-11-27")
        self.assertEqual(before[5]["status"], "pending")
        self.assertTrue(all(c[2] <= date(2026, 11, 20) for c in self.feed.calls))
        after = self.run_at(datetime(2026, 11, 27, 13, 15, tzinfo=NY))
        self.assertEqual(after[5]["status"], "observed")
        self.assertAlmostEqual(after[5]["legs"]["NVDA.US"]["return_pct"], 32)
        self.assertAlmostEqual(after[5]["excess_vs_sector_pp"], 22)
        self.assertEqual(after[20]["status"], "pending")
        count = len(self.feed.calls)
        self.run_at(datetime(2026, 11, 27, 13, 16, tzinfo=NY))
        self.assertEqual(len(self.feed.calls), count)

    def test_failed_endpoint_bar_keeps_local_missing_and_can_retry(self):
        self.feed.missing = "NVDA.US"
        result = self.run_at(datetime(2026, 12, 24, 16, 30, tzinfo=NY))[20]
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["excess_vs_sector_pp"])
        self.assertEqual(result["sector_excess_vs_market_pp"], 0)
        self.feed.missing = None
        result = self.run_at(datetime(2026, 12, 24, 16, 30, tzinfo=NY))[20]
        self.assertEqual(result["status"], "observed")

    def test_no_backfill_for_before_window_quote(self):
        self.context["quotes"][0]["regular"]["as_of"] = (OPEN - timedelta(seconds=1)).isoformat()
        result = self.run_at(datetime(2026, 11, 23, 16, 30, tzinfo=NY))
        self.assertTrue(all(x["status"] == "ineligible" for x in result.values()))
        self.assertFalse(self.feed.calls)

    def test_cli_requests_explicit_range_session_adjustment(self):
        provider = LongbridgeProvider()
        provider._read = Mock(return_value=[{"time": "2026-11-20T05:00:00Z", "close": "125.53"}])
        day = date(2026, 11, 20)
        self.assertEqual(provider.daily_closes("NVDA.US", day, day, "forward"), {day: 125.53})
        args = provider._read.call_args.args[0]
        self.assertEqual(args[args.index("--session")+1], "intraday")
        self.assertEqual(args[args.index("--adjust")+1], "forward")
        provider._read.return_value.append({"time": day.isoformat(), "close": "120"})
        with self.assertRaises(ProviderError):
            provider.daily_closes("NVDA.US", day, day, "none")
