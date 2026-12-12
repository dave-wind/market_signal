import unittest
from datetime import date, datetime, timedelta

from market_signal.sentiment import NY, normalize_us_symbol, query_stock_sentiment, stock_sentiment
from market_signal.context_provider import LongbridgeProvider, ProviderError
from unittest.mock import Mock


NOW = datetime(2026, 11, 23, 11, tzinfo=NY)


class Feed:
    def __init__(self, last=70):
        self.last = last
        self.bar_end = None
        self.missing = False

    def trading_days(self, start, end):
        days = [start + timedelta(days=i) for i in range((end-start).days + 1)]
        return {"trading_days": [d.isoformat() for d in days if d.weekday() < 5], "half_trading_days": []}

    def daily_closes(self, symbol, start, end, adjustment):
        self.bar_end = end
        values = {date.fromisoformat(d): 100 for d in self.trading_days(start,end)["trading_days"]}
        values[end] = self.last
        if self.missing:
            values.pop(start)
        return values


def context(kind, last, **vix_fields):
    quote = {"last_price": last, "prev_close": 100.0, "freshness": "fresh", "as_of": NOW.isoformat()}
    return {"mode": "live", "calendar": {"session": "regular"}, "data_policy": {"quote_max_age_seconds": 180},
            "quotes": [{"symbol": "TEST.US", "kind": kind, "regular": quote},
                       {"symbol": ".VIX.US", "kind": "index", "regular": {**quote, **vix_fields}}]}


class StockSentimentTests(unittest.TestCase):
    def test_cold_rebound_and_hot_retreat_from_completed_data(self):
        for anchor, last, score, signal in [(70,101,0,"buy_watch"),(140,99,100,"sell_watch"),
                                           (70,100,0,"fear_watch"),(140,100,100,"greed_watch"),
                                           (100,100,50,"neutral")]:
            feed = Feed(anchor)
            out = stock_sentiment("TEST.US", context("stock", last), feed, NOW)
            self.assertEqual((out["score"], out["signal"]), (score,signal))
            data = out["data"]
            self.assertEqual((data["rank_below"], data["rank_tied"]),
                             (60 if anchor > 100 else 0, 60 if anchor == 100 else 0))
            self.assertEqual(100 * (data["rank_below"] + data["rank_tied"] / 2) / data["lookback_returns"], score)
            self.assertIsNone(out["probability_up"])
            self.assertEqual(feed.bar_end, date(2026, 11, 20))
            self.assertEqual(len(out["data"]["series"]), 66)

    def test_leveraged_guard_and_offhours(self):
        for vix, freshness, signal in [(29.99,"fresh","buy_watch"),(30,"fresh","fear_watch"),
                                       (15,"stale","fear_watch")]:
            sample = context("daily_leveraged_etf", 101, last_price=vix, freshness=freshness)
            self.assertEqual(stock_sentiment("TEST.US",sample,Feed(),NOW)["signal"], signal)
        offhours = NOW.replace(hour=17)
        self.assertEqual(stock_sentiment("TEST.US",context("stock",101),Feed(),offhours)["signal"],
                         "reference_only")

    def test_stale_future_unknown_and_missing_history(self):
        for shift in (-181,1):
            sample=context("stock", 101)
            sample["quotes"][0]["regular"]["as_of"]=(NOW+timedelta(seconds=shift)).isoformat()
            self.assertEqual(stock_sentiment("TEST.US",sample,Feed(),NOW)["signal"],"reference_only")
        feed=Feed()
        self.assertEqual(stock_sentiment("TEST.US",context("unknown",101),feed,NOW)["signal"],
                         "reference_only")
        self.assertIsNotNone(feed.bar_end)
        feed.missing=True
        sparse = stock_sentiment("TEST.US",context("stock",101),feed,NOW)
        self.assertIsNone(sparse["score"])
        self.assertEqual(len(sparse["data"]["series"]), 65)
        self.assertEqual(len(sparse["data"]["missing_dates"]), 1)

    def test_longbridge_calendar_chunks_join_adjacent_dates(self):
        provider = LongbridgeProvider()
        full, half = "2026-10-31", "2026-11-01"
        provider._read = Mock(side_effect=[
            {"trading_days":[full], "half_trading_days":[]},
            {"trading_days":[full, half], "half_trading_days":[half]}])
        result = provider.trading_days(date(2026, 10, 1), date(2026, 11, 3))
        self.assertEqual(result, {"trading_days":[full, half], "half_trading_days":[half]})
        ranges = [(args[0][4], args[0][6]) for args, _ in provider._read.call_args_list]
        self.assertEqual(ranges, [("2026-10-01","2026-10-31"),("2026-11-01","2026-11-03")])

    def test_symbol_forms_and_missing_identity(self):
        for text, symbol in [("US.AAPL", "AAPL.US"), ("tsla.us", "TSLA.US"),
                             ("  amd  ", "AMD.US"), ("US.BRK.B", "BRK.B.US"), ("BRK.B.US", "BRK.B.US")]:
            self.assertEqual(normalize_us_symbol(text), symbol)
        for bad in ("", "US.", "TSLA/HK", "700.HK", "NYSE:AAPL", "AAPL.US.US", "-h", "AAPL\nXYZ"):
            with self.assertRaises(ValueError):
                normalize_us_symbol(bad)
        feed = Mock()
        feed.security_metadata.side_effect = LookupError("MISSING.US")
        with self.assertRaises(LookupError):
            query_stock_sentiment("US.MISSING", provider=feed, context={})
        feed.quotes.assert_not_called()

    def test_dynamic_user_query_reads_symbol_and_preserves_baseline(self):
        baseline = context("stock", 101)
        feed = Feed()
        feed.security_metadata = Mock(return_value={"name": "苹果", "kind": "stock"})
        feed.quotes = Mock(return_value=[{"symbol":"AAPL.US","last_price":101,"prev_close":100,
                                         "as_of":NOW.isoformat()}])
        out = query_stock_sentiment("US.AAPL", provider=feed, context=baseline, now=NOW)
        self.assertEqual((out["symbol"], out["name"], out["signal"]), ("AAPL.US","苹果","buy_watch"))
        self.assertEqual(len(out["data"]["series"]), 66)
        self.assertEqual(len(baseline["quotes"]), 2)
        feed.quotes.assert_called_once_with(["AAPL.US"])
        feed.security_metadata.return_value = {"name":"基金","kind":"etf_unverified"}
        out = query_stock_sentiment("FUND", provider=feed, context=baseline, now=NOW)
        self.assertEqual(out["signal"], "reference_only")
        self.assertIsNotNone(out["score"])
        feed.quotes.side_effect = ProviderError("longbridge_timeout")
        out = query_stock_sentiment("FUND", provider=feed, context=baseline, now=NOW)
        self.assertIsNone(out["data"]["live_quote"])
        self.assertEqual(out["data"]["quote_error"], "longbridge_timeout")

    def test_provider_uses_product_evidence_beyond_board(self):
        provider = LongbridgeProvider()
        provider._quote_rpc = Mock(return_value=[{"symbol":"AAPL.US","name_cn":"苹果","board":"USMain"}])
        provider._read = Mock(return_value={"ticker":"AAPL","region":"US","company_name":"Apple Inc.",
                                            "market":"NasdaqGS","profile":"Computer maker","employees":"167000",
                                            "icon":"https://assets.lbkrs.com/ticker/ST/US/AAPL.png"})
        self.assertEqual(provider.security_metadata("AAPL.US")["kind"], "stock")
        provider._read.return_value["icon"] = ""
        self.assertEqual(provider.security_metadata("AAPL.US")["kind"], "unverified")
        provider._quote_rpc.return_value=[{"symbol":"TQQQ.US","name_cn":"纳指ETF","board":"USMain"}]
        self.assertEqual(provider.security_metadata("TQQQ.US")["kind"], "etf_unverified")
        provider._quote_rpc.return_value=[]
        with self.assertRaises(LookupError):
            provider.security_metadata("ZZZZZZX.US")
