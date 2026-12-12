from datetime import date, datetime, timezone
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError

from market_signal import rating_review as review
from market_signal.market_context import NY
from market_signal.ratings import Edition, Rated


DAYS = ["2026-11-24","2026-11-25","2026-11-27","2026-11-30","2026-12-01"]


def capture():
    prices = {"SPY.US":[100,100,102,103,104], "NVDA.US":[100,100,104,106,108]}
    bars={}
    for k, values in prices.items():
        bars[k]=[{"timestamp":day+"T00:00:00-05:00","trade_session":"Intraday","open":v,"high":v,
                  "low":v,"close":v,"volume":100,"turnover":v*100} for day,v in zip(DAYS,values)]
    return review.DailyCapture(version=1,source="Longbridge MCP history_candlesticks_by_date",
        period="day",session="regular",adjustment="forward",currency="USD",start=DAYS[0],end=DAYS[-1],
        fetched_at="2026-12-02T13:00:00Z",bars=bars,errors=[])


def saved(stamp="2026-11-25T10:56:00-05:00", slot="query"):
    edition=Edition(model_version="us-ratings/1.2",model="test",slot=slot,published_at=stamp,
        source_session=date(2026,11,24),horizon=20,evidence={},
        cards=[Rated(id="US_MARKET",name="市场",scope="market",grade=1,previous=None,reasons=["观察"],falsifier="价格改善"),
               Rated(id="NVDA.US",name="英伟达",scope="stock",grade=1,previous=None,reasons=["观察"],falsifier="相对改善")])
    return review.FrozenRating(revision_id=1,resource_key="rating/1.2/book/2026-11-25/query",
        first_seen_at=edition.published_at,sha256="f"*64,same_key_revisions=1,edition=edition)


class RatingReviewTests(TestCase):
    def test_frozen_production_releases_include_current_and_future_versions_without_rewriting_clocks(self):
        observed = datetime(2026,11,25,16,1)
        rows = []
        versions = ['us-ratings/1.2','us-ratings/3.0','us-ratings/3.1','us-ratings/4.0','us-ratings/3.1-trial','test-ratings/3.1']
        for index,version in enumerate(versions, 1):
            book=saved().edition.model_copy(update={'model_version':version})
            payload=book.model_dump_json()
            rows.append((index,'rating/'+version.removeprefix('us-ratings/')+'/book/2026-11-25/query',observed,sha256(payload.encode()).hexdigest(),payload))
        rows.append((7,*rows[2][1:]))  # A later revision does not replace the first observable forecast.
        with patch.object(review,'connect_from_env') as connect:
            connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value=rows
            found=review.frozen_ratings(date(2026,11,25),date(2026,11,25))
        self.assertEqual([r.edition.model_version for r in found],versions[:4])
        current=next(r for r in found if r.edition.model_version=='us-ratings/3.1')
        self.assertEqual((current.revision_id,current.same_key_revisions),(3,2))
        self.assertEqual(current.first_seen_at,observed.replace(tzinfo=timezone.utc))
        self.assertEqual(current.edition.published_at,saved().edition.published_at)

    def test_complete_daily_capture_requires_closed_regular_sessions_and_consistent_ohlc(self):
        data=capture().model_dump(mode="json")
        for mutate in (
            lambda d:d["bars"]["NVDA.US"].pop(),
            lambda d:d["bars"]["NVDA.US"].append(d["bars"]["NVDA.US"][-1]),
            lambda d:d["bars"]["NVDA.US"][0].update(high=90),
            lambda d:d.update(fetched_at="2026-12-01T14:00:00Z"),
        ):
            raw=capture().model_dump(mode="json")
            mutate(raw)
            with self.assertRaises(ValidationError):
                review.DailyCapture.model_validate(raw)
        raw=data
        raw["bars"]["SPY.US"][1]["timestamp"]="2026-11-26T00:00:00-05:00"
        with self.assertRaises(ValidationError):
            review.DailyCapture.model_validate(raw)

    def test_entry_uses_real_publication_and_storage_times_across_holiday_and_half_day(self):
        def entry(pub, seen=None):
            stamp=datetime.fromisoformat(pub)
            return review.first_entry(stamp,datetime.fromisoformat(seen) if seen else stamp)
        self.assertEqual(entry("2026-11-25T10:56:00-05:00"),date(2026,11,25))
        self.assertEqual(entry("2026-11-25T16:15:00-05:00"),date(2026,11,27))
        self.assertEqual(entry("2026-11-27T13:00:00-05:00"),date(2026,11,30))
        self.assertEqual(entry("2026-11-25T10:56:00-05:00","2026-11-29T10:00:00-05:00"),date(2026,11,30))

    def test_daily_targets_distinguish_absolute_and_excess_and_keep_pending_horizon(self):
        result=review.evaluate_editions(capture(),[saved()])[0]
        market,stock=result.cards
        self.assertEqual(market.status,"in_progress")
        self.assertEqual([p.elapsed_sessions for p in stock.path],[0,1,2,3])
        self.assertEqual(market.path[-1].result_pct,4)
        self.assertEqual(stock.path[-1].absolute_return_pct,8)
        self.assertEqual(stock.path[-1].result_pct,4)
        self.assertEqual(stock.due_date,date(2026,12,24))
        self.assertEqual(result.grade_groups[1]["mean_result_pct"],4)

    def test_pre_market_at_last_close_has_no_observed_holding_return(self):
        result=review.evaluate_editions(capture(),[saved("2026-12-01T08:30:00-05:00","pre")])[0]
        self.assertEqual(result.cards[0].status,"awaiting_outcome")
        self.assertEqual(result.cards[0].path[0].elapsed_sessions,0)
        self.assertEqual(result.grade_groups,[])
        pending=review.evaluate_editions(capture(),[saved("2026-12-02T08:30:00-05:00","pre")])[0]
        self.assertEqual(pending.cards[0].status,"awaiting_entry")

    def test_calendar_reports_rest_days_and_future_session_without_fake_data(self):
        report=review.build_review(capture(),[saved()],date(2026,11,25),date(2026,12,2))
        kinds={d.date:d.session for d in report.days}
        self.assertEqual(report.sessions,4)
        self.assertEqual(kinds[date(2026,11,26)],"closed")
        self.assertEqual(kinds[date(2026,11,27)],"half")
        self.assertEqual(kinds[date(2026,12,2)],"awaiting_close")
        self.assertEqual(report.days[-1].symbols,0)

    def test_import_validates_before_mutation_and_uses_immutable_capture_keys(self):
        with patch.object(review,"read_resource",side_effect=lambda key,loader,*a,**kw:loader()) as save:
            first=review.import_daily(capture())
            keys=[call.args[0] for call in save.call_args_list]
            save.reset_mock()
            second=review.import_daily(capture())
            self.assertEqual(first,second)
            self.assertEqual(keys,[c.args[0] for c in save.call_args_list])
            self.assertEqual(first["bars"],10)
            self.assertEqual(len(keys),6)
