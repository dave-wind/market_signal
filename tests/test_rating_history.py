from datetime import date,datetime,timedelta,timezone
from hashlib import sha256
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from market_signal.api import app
from market_signal import ratings,rating_history as history
from market_signal.research_db import _serialize
from market_signal.resource_store import ResourceUnavailable

UTC=timezone.utc
NOW=datetime(2026,12,3,1,tzinfo=UTC)


def record(revision=1,day=date(2026,12,1),grade=3,version='us-ratings/2.1',slot='query',hour=15):
    stamp=datetime.combine(day,datetime.min.time(),UTC)+timedelta(hours=hour)
    return history.HistoryRecord(revision_id=revision,resource_key='rating/example',payload_sha256='a'*64,date=day,
        published_at=stamp,first_seen_at=stamp,available_at=stamp,source_session=day-timedelta(days=1),model_version=version,
        slot=slot,card=ratings.Rated(id='TSLA.US',name='特斯拉',scope='stock',grade=grade,previous=None,reasons=['当时依据'],falsifier='证据变化'))


def publication(stamp='2026-11-24T10:00:00-05:00'):
    return ratings.Edition(model_version='us-ratings/2.1',model='sample',slot='query',published_at=stamp,
        source_session=date(2026,11,23),horizon=20,cards=[record().card],evidence={'macro_assessment':None})


class RatingHistoryTests(TestCase):
    def test_crypto_is_a_display_group_without_rewriting_original_sector_records(self):
        source = record()
        crypto = [source.model_copy(update={'card':source.card.model_copy(update={'id':ticker,'name':name,'scope':'sector'})})
                  for ticker,name in [('IBIT.US','比特币板块'),('ETHA.US','以太坊板块')]]
        series = history.daily_series([source,*crypto], date(2026,11,30), date(2026,12,1), set())
        self.assertEqual([row.category for row in series], ['crypto','crypto','stock'])
        self.assertEqual(series[0].scope, 'sector')
        self.assertEqual([p.status for p in series[0].points], ['missing','rated'])
        self.assertEqual(crypto[0].card.scope, 'sector')

    def test_crypto_and_industry_filters_share_history_with_disjoint_symbols(self):
        conn = MagicMock()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.side_effect = [[], [], [], []]
        cur.fetchone.side_effect = [{'total':0,'issues':0}, {'total':0}, {'total':0,'issues':0}, {'total':0}]
        with patch.object(history, 'connect_from_env', return_value=conn):
            for scope, clause in [('crypto','c.symbol IN'),('sector','c.symbol NOT IN')]:
                history.history(scope=scope,end=date(2026,12,1),days=1)
                query = next(c for c in reversed(cur.execute.call_args_list) if 'c.card_json' in c.args[0])
                self.assertIn(clause, query.args[0])
                self.assertEqual(query.args[1][-3:], ['sector','ETHA.US','IBIT.US'])

    def test_only_numeric_production_versions_enter_the_history_projection(self):
        for version,allowed in [('us-ratings/3.1',True),('us-ratings/4.0.1',True),('us-ratings/3.1-trial',False),('us-ratings/test',False)]:
            book=publication().model_copy(update={'model_version':version})
            payload=_serialize(book.model_dump(mode='json'))
            records,issue=history.prepare(1,'rating/example',datetime(2026,11,24,15),sha256(payload.encode()).hexdigest(),payload,NOW)
            self.assertEqual(records is not None,allowed,version)
            if allowed:self.assertIsNone(issue)

    def test_late_import_uses_real_visibility_date_and_preserves_original_publication(self):
        payload=_serialize(publication().model_dump(mode='json'))
        records,issue=history.prepare(1,'rating/2.1/book/example',datetime(2026,11,25,15),sha256(payload.encode()).hexdigest(),payload,NOW)
        self.assertIsNone(issue)
        self.assertEqual(records[0].date,date(2026,11,25))
        self.assertEqual(records[0].published_at.date(),date(2026,11,24))
        self.assertEqual(records[0].available_at.utcoffset(),timedelta())

    def test_new_york_midnight_boundary_and_non_utc_publication_are_preserved(self):
        payload=_serialize(publication('2026-11-24T23:30:00-05:00').model_dump(mode='json'))
        records,_=history.prepare(1,'rating/example',datetime(2026,11,25,4,31),sha256(payload.encode()).hexdigest(),payload,NOW)
        self.assertEqual(records[0].date,date(2026,11,24))
        self.assertEqual(records[0].available_at.hour,4)

    def test_hash_and_future_time_protection_apply_to_historical_imports(self):
        payload=_serialize(publication().model_dump(mode='json'))
        with self.assertRaises(ResourceUnavailable):history.prepare(1,'rating/example',NOW,'bad',payload,NOW)
        records,issue=history.prepare(1,'rating/example',NOW+timedelta(days=1),sha256(payload.encode()).hexdigest(),payload,NOW)
        self.assertIsNone(records);self.assertIn('未来',issue)

    def test_daily_last_observation_never_averages_ordinal_grades(self):
        records=[record(1,grade=1,slot='pre'),record(2,grade=5,slot='query',hour=16)]
        series=history.daily_series(records,date(2026,12,1),date(2026,12,1),{date(2026,12,1)})[0]
        self.assertEqual(series.points[0].grade,5)
        self.assertEqual(series.points[0].revision_id,2)

    def test_missing_days_and_unrated_results_remain_distinct(self):
        records=[record(1,day=date(2026,11,30),grade=3),record(2,day=date(2026,12,2),grade=None)]
        points=history.daily_series(records,date(2026,11,30),date(2026,12,2),set())[0].points
        self.assertEqual([point.status for point in points],['rated','missing','unrated'])
        self.assertIsNone(points[1].grade);self.assertIsNone(points[2].grade_change)

    def test_model_change_is_not_reported_as_an_upgrade(self):
        records=[record(1,day=date(2026,11,30),grade=1,version='us-ratings/1.2'),record(2,grade=5)]
        points=history.daily_series(records,date(2026,11,30),date(2026,12,1),set())[0].points
        self.assertTrue(points[1].model_changed);self.assertIsNone(points[1].grade_change)

    def test_same_model_change_compares_to_last_actual_record(self):
        records=[record(1,day=date(2026,11,30),grade=2),record(2,day=date(2026,12,2),grade=4)]
        points=history.daily_series(records,date(2026,11,30),date(2026,12,2),set())[0].points
        self.assertEqual(points[-1].previous_date,date(2026,11,30));self.assertEqual(points[-1].grade_change,2)

    def test_http_history_is_read_only_and_normalizes_market_and_stock_targets(self):
        client=TestClient(app)
        result=history.HistoryBoard(generated_at=NOW,start=date(2026,12,1),end=date(2026,12,2),model_version=None,
            models=['us-ratings/2.1'],source_revisions=1,pending_revisions=0,index_issues=0,series=[])
        with patch.object(history,'history',return_value=result) as read,patch.object(ratings,'publish') as publish:
            self.assertEqual(client.get('/v1/research/rating-history?symbol=US.TSLA&days=7').status_code,200)
            self.assertEqual(read.call_args.kwargs['symbol'],'TSLA.US')
            self.assertEqual(client.get('/v1/research/rating-history?symbol=us_market').status_code,200)
            self.assertEqual(read.call_args.kwargs['symbol'],'US_MARKET')
            publish.assert_not_called()
        self.assertEqual(client.get('/v1/research/rating-history?days=181').status_code,422)
