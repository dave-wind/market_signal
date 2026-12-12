import json
import unittest
from datetime import datetime
from unittest.mock import patch

from market_signal import public_indicators as feeds


NOW = datetime.fromisoformat("2026-11-23T15:00:00+00:00")

FGSCORE_SCORE = "<p>The Extreme Fear band spans 0–24; today sits at 18 within it.</p>"
FGSCORE_TIME = "<p>Market timestamp<!-- -->: <!-- -->Nov 23, 2026, 09:57 AM EST</p>"
FGSCORE_SECTION = '<section aria-labelledby="band-history">' + FGSCORE_TIME + FGSCORE_SCORE + '</section>'
FGSCORE_HEADER = ('<h1>US stocks · CNN Fear &amp; Greed Index</h1>'
                  '<a href="https://www.cnn.com/markets/fear-and-greed">Source: CNN</a>')


class PublicIndicatorTests(unittest.TestCase):
    def setUp(self):
        feeds._CACHE.clear()
        self.addCleanup(feeds._CACHE.clear)

    def test_cnn_uses_gauge_timestamp_and_preserves_zero(self):
        payload = {"fear_and_greed": {"score": 0, "rating": "extreme fear",
                                     "timestamp": "2026-11-23T02:00:00Z"}}
        result = feeds._cnn_observation(json.dumps(payload).encode(), NOW)
        self.assertEqual(result["value"], 0)
        self.assertEqual(result["rating"], "extreme fear")
        self.assertEqual(result["as_of"], "2026-11-23T02:00:00+00:00")
        self.assertEqual(result["session_date"], "2026-11-22")

    @patch("market_signal.public_indicators._download", side_effect=feeds.PublicIndicatorError("http_418"))
    def test_cnn_temporary_denial_obeys_cooldown(self, download):
        for clock in (100, 999, 1000):
            with patch("market_signal.public_indicators.monotonic", return_value=clock):
                with self.assertRaisesRegex(feeds.PublicIndicatorError, "http_418"):
                    feeds.fetch_cnn_fear_greed()
        self.assertEqual(download.call_count, 2)

    def test_cnn_rejects_future_missing_time_and_out_of_range(self):
        for score, stamp in ((25, "2026-11-23T16:00:00Z"), (25, None),
                             (25, "2026-11-23"), (True, NOW.isoformat()),
                             (101, NOW.isoformat()), (float("nan"), NOW.isoformat())):
            with self.subTest(score=score, stamp=stamp), self.assertRaises(feeds.PublicIndicatorError):
                feeds._cnn_observation(json.dumps(
                    {"fear_and_greed": {"score": score, "timestamp": stamp}}
                ).encode(), NOW)

    def test_daily_fallback_uses_latest_completed_finite_close(self):
        csv_data = (b"DATE,OPEN,HIGH,LOW,CLOSE\n11/24/2026,20,21,15,18\n"
                    b"bad-date,20,21,15,999\n11/20/2026,29,41,26,35.89\n"
                    b"11/19/2026,22,29,21,28.44\n11/23/2026,20,21,15,20\n"
                    b"11/22/2026,21,22,18,inf\n")
        before_close = feeds._cboe_observation(csv_data, NOW)
        self.assertEqual(before_close["session_date"], "2026-11-20")
        self.assertIsNone(before_close["as_of"])
        self.assertEqual(before_close["value"], 35.89)
        after = datetime.fromisoformat("2026-11-23T21:16:00+00:00")
        self.assertEqual(feeds._cboe_observation(csv_data, after)["session_date"], "2026-11-23")
        with self.assertRaises(feeds.PublicIndicatorError):
            feeds._cboe_observation(b"DATE,OPEN,CLOSE\n11/25/2026,19,-2\n", NOW)

    def test_secondary_uses_only_timestamp_and_score_inside_named_section(self):
        other = FGSCORE_SECTION.replace("band-history", "some-other-series").replace("18 within", "21 within")
        page = (FGSCORE_HEADER + other + FGSCORE_SECTION).encode()
        report = feeds._fgscore_observation(page, NOW)
        self.assertEqual(report["as_of"], "2026-11-23T09:57:00-05:00")
        self.assertEqual(report["value"], 18)
        self.assertEqual(report["rating_source"], "FGScore")
        self.assertEqual(report["precision"], "displayed_integer")
        self.assertEqual(report["origin_url"], feeds.CNN_PAGE)
        self.assertEqual(report["source_url"], feeds.FGSCORE_PAGE)

    def test_secondary_rejects_ambiguous_or_misattributed_readings(self):
        page = FGSCORE_HEADER + FGSCORE_SECTION
        for bad in (page + FGSCORE_SECTION, page.replace(FGSCORE_TIME, FGSCORE_TIME * 2),
                    page.replace(FGSCORE_SCORE, FGSCORE_SCORE * 2), page.replace(FGSCORE_TIME, ""),
                    page.replace("EST", "EDT"), page.replace("2026", "2099"),
                    page.replace("18 within", "29 within"), page.replace(feeds.CNN_PAGE, "/"),
                    page.replace("US stocks", "Bitcoin")):
            with self.subTest(bad=bad), self.assertRaisesRegex(feeds.PublicIndicatorError, "invalid_fgscore"):
                feeds._fgscore_observation(bad.encode(), NOW)

    @patch("market_signal.public_indicators._download")
    def test_cache_preserves_retrieval_time_and_never_serves_stale_on_error(self, download):
        download.return_value = b"DATE,CLOSE\n01/02/1990,17.24\n"
        with patch("market_signal.public_indicators.monotonic", return_value=100):
            first = feeds.fetch_cboe_vix_close()
            first["value"] = 0
            cached = feeds.fetch_cboe_vix_close()
            self.assertEqual(cached["value"], 17.24)
            self.assertEqual(first["cache_status"], "fetched")
            self.assertEqual(cached["cache_status"], "cached")
            self.assertEqual(first["fetched_at"], cached["fetched_at"])
            download.assert_called_once()
        download.side_effect = feeds.PublicIndicatorError("http_503")
        with patch("market_signal.public_indicators.monotonic", return_value=4000):
            for _ in range(2):
                with self.assertRaisesRegex(feeds.PublicIndicatorError, "http_503"):
                    feeds.fetch_cboe_vix_close()
        self.assertEqual(download.call_count, 2)
