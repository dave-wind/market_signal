from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from market_signal import research_service as service
from market_signal.api import app
from market_signal.context_provider import ProviderError


NOW = datetime(2026,12,7,15,30,tzinfo=timezone.utc)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def quote(price=100, seconds=1, **fields):
    return dict(last_price=price,prev_close=100,as_of=(NOW-timedelta(seconds=seconds)).isoformat(),**fields)


class LatestQuoteTests(TestCase):
    def setUp(self):
        self.provider = Mock()
        self.enterContext(patch.object(service.study,"context_provider",return_value=self.provider))
        self.enterContext(patch.object(service,"datetime",Clock))

    def test_latest_valid_session_keeps_own_time_and_reference_close(self):
        self.provider.quotes.return_value = [
            {"symbol":"TSLA.US",**quote(90), "pre_market":quote(95,3600),
             "post_market":quote(89,seconds=-30), "trade_status":"Normal"},
            {"symbol":"XLK.US",**quote(100,3*86400),"pre_market":{**quote(101),"prev_close":102}},
            {"symbol":"SPY.US",**quote(110,600),"post_market":quote(111,120),"overnight":quote(112,60)},
        ]
        board = service.latest_quotes(["TSLA.US","XLK.US","SPY.US"])
        regular,pre,night=board.quotes
        self.assertEqual((regular.session,regular.last_price,regular.change_pct),("regular",90,-10))
        self.assertEqual(regular.as_of,NOW-timedelta(seconds=1))
        self.assertEqual((pre.session,pre.prev_close,pre.change_pct),("pre_market",102,-0.9804))
        self.assertEqual((night.session,night.last_price),("overnight",112))
        self.assertEqual(board.fetched_at,NOW)

    def test_stale_unknown_missing_and_zero_changes_have_explicit_fields(self):
        self.provider.quotes.return_value = [
            {"symbol":"TSLA.US",**quote(100,601)},
            {"symbol":"XLK.US",**quote(),"as_of":None},
            {"symbol":"SPY.US",**quote(),"prev_close":None},
            {"symbol":"QQQ.US",**quote(seconds=-60)},
        ]
        rows=service.latest_quotes(["TSLA.US","XLK.US","SPY.US","QQQ.US","MISSING.US"]).quotes
        self.assertEqual((rows[0].freshness,rows[0].change_pct),("stale",0))
        self.assertEqual((rows[1].freshness,rows[1].as_of),("unknown",None))
        self.assertIsNone(rows[2].change_pct)
        for row in rows[3:]:
            self.assertIsNone(row.last_price)
            self.assertEqual(row.issue,"暂无可用报价")

    def test_postmarket_after_utc_midnight_does_not_change_its_exchange_timestamp(self):
        with patch.object(service,"datetime",datetime):
            self.provider.quotes.return_value=[{
                "symbol":"TSLA.US","last_price":101,"prev_close":100,"as_of":"2026-12-04T16:00:00-05:00",
                "post_market":{"last_price":102,"prev_close":101,"as_of":"2026-12-04T19:30:00-05:00"}}]
            row=service.latest_quotes(["TSLA.US"]).quotes[0]
        self.assertEqual(row.session,"post_market")
        self.assertEqual(row.as_of.isoformat(),"2026-12-04T19:30:00-05:00")
        self.assertEqual(row.change_pct,0.9901)

    def test_read_requests_fetch_again_and_never_archive_display_ticks(self):
        self.provider.quotes.return_value=[{"symbol":"XLK.US",**quote()}]
        client=TestClient(app)
        with patch.object(service,"read_resource") as archive:
            first=client.get("/v1/research/quotes?symbols=XLK.US&symbols=XLK.US")
            self.provider.quotes.return_value=[{"symbol":"XLK.US",**quote(102)}]
            second=client.get("/v1/research/quotes?symbols=XLK.US")
            archive.assert_not_called()
        self.assertEqual(first.headers["cache-control"],"no-store")
        self.assertEqual(first.json()["quotes"][0]["last_price"],100)
        self.assertEqual(second.json()["quotes"][0]["last_price"],102)
        self.assertEqual(self.provider.quotes.call_count,2)
        self.assertEqual(self.provider.quotes.call_args.args[0],["XLK.US"])

    def test_permissions_and_source_errors_return_safe_local_gaps(self):
        self.provider.quotes.side_effect=ProviderError("private_diagnostic")
        row=service.latest_quotes(["TSLA.US"]).quotes[0]
        self.assertIsNone(row.last_price)
        self.assertEqual(row.issue,"行情服务暂不可用，请稍后刷新")
        client=TestClient(app)
        self.provider.quotes.reset_mock()
        for path in ("/v1/research/quotes","/v1/research/quotes?symbols=00700.HK",
                     "/v1/research/quotes?"+"&".join("symbols=A.US" for _ in range(41))):
            self.assertEqual(client.get(path).status_code,422)
        self.provider.quotes.assert_not_called()
