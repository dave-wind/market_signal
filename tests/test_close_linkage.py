from datetime import date,datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import MagicMock,patch

from fastapi.testclient import TestClient
from pydantic import BaseModel

from market_signal import annual_review,storage_archive,model_experiments,ratings,research_jobs as jobs,job_worker
from market_signal import resource_store as store,research_validation as validation
from market_signal.api import app
from market_signal.market_context import NY
from market_signal.validation_models import ValidationRequest
from test_research_jobs import job
from test_annual_storage import row
from test_close_updates import sql_row
from test_research_validation import fixture,plan


class Snapshot(BaseModel):
    generated_at: datetime
    through: date
    source_watermark: int | None = None
    last_revision: int | None = None
    value: int


class Clock:
    value=datetime(2026,12,4,tzinfo=timezone.utc)
    @staticmethod
    def now(tz=None):return Clock.value.astimezone(tz or timezone.utc)


class CloseLinkageTests(TestCase):
    def test_later_finishing_stale_annual_or_archive_cannot_replace_a_newer_source(self):
        for field in ('source_watermark','last_revision'):
            stale={'generated_at':'2026-12-04T20:00:00Z','through':'2026-12-03',field:10,'value':1}
            newer={**stale,'generated_at':'2026-12-04T19:00:00Z',field:20,'value':2}
            target=row(20,newer)
            pointer=store.ResourceReference(key='newer',revision=20,sha256=target[2]).model_dump(mode='json')
            connection=MagicMock();cur=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchone.side_effect=[row(10,stale),(1,),row(21,pointer),target]
            with self.subTest(field=field),patch.object(store.research_db,'connect_from_env',return_value=connection):
                self.assertEqual(store.publish_reference('latest','stale',Snapshot)['value'],2)
            self.assertFalse(any(c.args[0].startswith('INSERT') for c in cur.execute.call_args_list))

    def test_formal_retry_keeps_the_same_slot_and_expires_without_creating_a_query(self):
        failed=job(slot='close',status='failed')
        Clock.value=datetime(2026,12,2,22,tzinfo=timezone.utc)
        with patch.object(jobs,'datetime',Clock),patch.object(jobs,'get_job',return_value=failed),patch.object(jobs,'enqueue') as enqueue:
            jobs.retry(failed.id)
            enqueue.assert_called_once_with(failed.symbol,slot='close',retry_of=failed.id)
        Clock.value=datetime(2026,12,3,14,tzinfo=timezone.utc)
        with patch.object(jobs,'datetime',Clock),patch.object(jobs,'get_job',return_value=failed),patch.object(jobs,'enqueue') as enqueue:
            response=TestClient(app).post('/v1/analysis-jobs/'+failed.id+'/retry')
            self.assertEqual(response.status_code,409)
            self.assertIn('窗口已结束',response.json()['detail'])
            enqueue.assert_not_called()

    def test_failed_formal_request_can_be_explicitly_readmitted_without_replacing_history(self):
        failed=job(slot='close',status='failed');fresh=job(id='b'*32,slot='close',retry_of=failed.id)
        connection=MagicMock();cur=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect=[{'acquired':1},None,sql_row(failed),{'total':0},sql_row(fresh)]
        with patch.object(jobs,'database',return_value=connection):
            admitted=jobs._admit(failed.symbol,'close',ratings.VERSION,'key',retry_of=failed.id,config=jobs.JobSettings())
        self.assertEqual(admitted.id,fresh.id);self.assertEqual(admitted.retry_of,failed.id)
        self.assertFalse(any(c.args[0].startswith('UPDATE') for c in cur.execute.call_args_list))

    def test_overlapping_cold_and_recent_archives_reuse_one_active_task(self):
        running=job(task=storage_archive.ArchiveRequest(through='2026-11-01',after=100,until=300),model_version=storage_archive.VERSION)
        requested=storage_archive.ArchiveRequest(through='2026-12-03',after=100,until=500)
        connection=MagicMock();cur=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect=[{'acquired':1},sql_row(running)]
        with patch.object(jobs,'database',return_value=connection):
            admitted=jobs._admit(ratings.MARKET,'query',storage_archive.VERSION,'different-cutoff',task=requested,config=jobs.JobSettings())
        self.assertEqual(admitted.id,running.id)
        self.assertFalse(any(c.args[0].startswith('INSERT') for c in cur.execute.call_args_list))

    def test_rating_that_finishes_outside_its_formal_window_is_not_persisted(self):
        for start,end,slot in [('2026-12-04T09:29:55','2026-12-04T09:30:01','pre'),
                               ('2026-12-04T23:59:55','2026-12-05T00:00:01','close')]:
            Clock.value=datetime.fromisoformat(start).replace(tzinfo=NY)
            written=[]
            def infer(*args,**kwargs):
                Clock.value=datetime.fromisoformat(end).replace(tzinfo=NY)
                return {'published_at':Clock.value.isoformat()}
            def persist(key,loader,*args,**kwargs):
                raw=loader();written.append(raw);return raw
            with self.subTest(slot=slot),patch.object(ratings,'datetime',Clock),\
                 patch.object(ratings,'prepare_evidence',return_value=({}, {}, {})),patch.object(ratings,'infer',side_effect=infer),\
                 patch.object(ratings,'read_resource',side_effect=persist):
                with self.assertRaisesRegex(store.ResourceUnavailable,'窗口已过'):ratings.publish({},slot)
            self.assertEqual(written,[])

    def test_committed_formal_rating_recovers_across_days_without_another_inference(self):
        original,_=fixture()
        book=original.edition.model_copy(update={'slot':'close','published_at':datetime(2026,12,2,22,tzinfo=timezone.utc)})
        claimed=jobs.Claim(job=job(scope='market',symbol=ratings.MARKET,slot='close',status='running',attempt=2),token='new-owner')
        Clock.value=datetime(2026,12,3,22,tzinfo=timezone.utc)
        with patch.object(job_worker,'datetime',Clock),patch.object(job_worker,'committed_resource',return_value=(17,None,book.model_dump(mode='json'))),\
             patch.object(job_worker.rating_history,'archive_revision') as archive,patch.object(jobs,'succeed') as succeed,\
             patch.object(jobs,'fail') as fail,patch.object(job_worker,'latest_resource') as snapshot,patch.object(ratings,'publish') as ai:
            job_worker.execute(claimed)
        succeed.assert_called_once_with(claimed,ratings.PREFIX+'book/2026-12-02/close',17)
        archive.assert_called_once_with(17);fail.assert_not_called();snapshot.assert_not_called();ai.assert_not_called()

    def test_mismatched_formal_snapshot_is_never_used_for_recovery(self):
        original,_=fixture()
        claimed=jobs.Claim(job=job(scope='market',symbol=ratings.MARKET,slot='close',status='running',attempt=2),token='new-owner')
        for change in [{'slot':'query'},{'model_version':'us-ratings/2.1'},
                       {'published_at':datetime(2026,12,3,22,tzinfo=timezone.utc)},
                       {'published_at':datetime(2026,12,2,15,tzinfo=timezone.utc)},{'cards':[]}]:
            book=original.edition.model_copy(update={'slot':'close','published_at':datetime(2026,12,2,22,tzinfo=timezone.utc),**change})
            with self.subTest(change=change),patch.object(job_worker,'committed_resource',return_value=(17,None,book.model_dump(mode='json'))),\
                 patch.object(jobs,'succeed') as succeed,patch.object(jobs,'fail') as fail,patch.object(ratings,'publish') as ai:
                job_worker.execute(claimed)
            succeed.assert_not_called();ai.assert_not_called();self.assertEqual(fail.call_args.args[1],'source_unavailable')

    def test_formal_recovery_database_failure_is_not_mistaken_for_a_missing_result(self):
        claimed=jobs.Claim(job=job(slot='close',status='running',attempt=2),token='new-owner')
        Clock.value=datetime(2026,12,3,22,tzinfo=timezone.utc)
        with patch.object(job_worker,'datetime',Clock),\
             patch.object(job_worker,'committed_resource',side_effect=store.ResourceUnavailable('研究数据库连接不可用。')),\
             patch.object(jobs,'fail') as fail,patch.object(ratings,'publish') as ai:
            job_worker.execute(claimed)
        self.assertEqual(fail.call_args.args[1],'source_unavailable');self.assertTrue(fail.call_args.kwargs['retryable']);ai.assert_not_called()

    def test_historical_model_validation_does_not_promote_the_live_model_page(self):
        saved,capture=fixture();end=date(2026,11,27)
        capture=capture.model_copy(update={'end':end,'fetched_at':datetime(2026,11,27,19,tzinfo=timezone.utc),
            'closes':{code:{day:price for day,price in prices.items() if day<=end} for code,prices in capture.closes.items()}})
        previous=plan().model_copy(update={'model_version':'us-ratings/2.1'})
        spec=ValidationRequest(through='2026-11-27',model_version=previous.model_version,protocol_version=previous.schema_version)
        with patch.object(validation,'saved_plan',return_value=previous),patch.object(validation,'latest_closed',return_value=spec.through),\
             patch('market_signal.research_stability.delivered_closes',return_value={}),\
             patch.object(validation,'original_registrations',return_value={}),\
             patch.object(validation.rating_review,'frozen_ratings',return_value=[saved]),\
             patch.object(validation,'capture_prices',return_value=(capture,{})),\
             patch.object(validation,'read_resource',side_effect=lambda key,loader,*args,**kwargs:loader()),\
             patch.object(validation,'save_latest') as promote:
            report=validation.publish(spec)
        self.assertEqual(report['plan']['model_version'],previous.model_version);promote.assert_not_called()

    def test_annual_waits_for_current_close_while_archive_reconciles_independently(self):
        current=date(2026,12,4)
        stale=annual_review.AnnualRequest(year=2026,through='2026-12-03',watermark=10)
        archive=storage_archive.ArchiveRequest(through='2026-11-04',after=0,until=1)
        with patch.object(validation,'latest_closed',return_value=current),patch.object(job_worker.rating_schedule,'tick'),\
             patch.object(jobs,'enqueue_validation') as validate,patch.object(annual_review,'request',return_value=stale),\
             patch.object(storage_archive,'request',return_value=archive),patch.object(jobs,'enqueue_maintenance') as maintain,\
             patch.object(model_experiments,'ensure_continuations'),patch.object(model_experiments,'plans',return_value=[]),\
             patch.object(jobs,'enqueue_research'):
            result=job_worker.admit_scheduled(datetime(2026,12,4,21,15,tzinfo=timezone.utc))
        self.assertEqual(result['Annual'],[]);validate.assert_called_once_with(current);maintain.assert_called_once_with(archive)

    def test_annual_waits_for_in_flight_same_day_validation(self):
        with patch.object(jobs,'enqueue_validation',return_value=job(status='running')),patch.object(annual_review,'request') as annual,\
             patch.object(job_worker.rating_schedule,'tick'),patch('market_signal.manual_analysis.expire'),\
             patch('market_signal.release_linkage.tick'),patch.object(storage_archive,'request',return_value=None),\
             patch.object(jobs,'enqueue_research'),patch.object(model_experiments,'plans',return_value=[]):
            result=job_worker.admit_scheduled(datetime(2026,12,4,22,tzinfo=timezone.utc))
        annual.assert_not_called()
        self.assertEqual(result['Annual'],[])

    @patch('market_signal.falsifiers.register')
    @patch('market_signal.falsifiers.issued',return_value={})
    def test_after_close_intake_and_annual_follow_the_delivered_revision_through_one_day(self,_issued,registration):
        from market_signal.falsifiers import Protocol
        registration.return_value=Protocol(activated_at=datetime(2026,12,1,tzinfo=timezone.utc))
        saved,capture=fixture()
        session=date(2026,11,25)
        stamp=ratings.calendar().session_close(session).to_pydatetime()+timedelta(minutes=20)
        saved.edition=saved.edition.model_copy(update={'slot':'close','source_session':session,'published_at':stamp})
        saved.first_seen_at=stamp+timedelta(seconds=1)
        query=saved.model_copy(update={'revision_id':43,'edition':saved.edition.model_copy(update={'slot':'query'})})
        registry={session:saved.revision_id}
        end=ratings.calendar().session_offset(session,2).date()
        def prices(records,through,study,notify):
            bounded={symbol:{d:v for d,v in values.items() if d<=through} for symbol,values in capture.closes.items()}
            return capture.model_copy(update={'end':through,'closes':bounded}),{}
        cache={}
        writes=[]
        def read(key,loader,model,ttl,valid_until):
            if key not in cache or valid_until(cache[key]) is not None:
                cache[key]=loader()
                writes.append(key)
            return cache[key]
        from market_signal.validation_models import ValidationBoard
        spec=ValidationRequest(through=session,model_version=ratings.VERSION,protocol_version=plan().schema_version)
        with patch.object(validation,'saved_plan',return_value=plan()),patch.object(validation,'latest_closed',return_value=end+timedelta(days=1)),\
             patch.object(validation.rating_review,'frozen_ratings',return_value=[saved,query]),patch.object(validation,'capture_prices',side_effect=prices),\
             patch('market_signal.research_stability.delivered_closes',side_effect=[{},registry,registry,registry,registry]),\
             patch.object(validation,'read_resource',side_effect=read),patch.object(validation,'save_latest'):
            initial=validation.publish(spec)
            pinned=spec.model_copy(update={'close_revision':42})
            pending=validation.publish(pinned)
            self.assertEqual(validation.publish(pinned),pending)
            self.assertEqual(initial['checkpoints'],[])
            points=pending['checkpoints']
            self.assertEqual(len(points),6)
            self.assertTrue(all(p['source_revision']==42 and p['status']=='awaiting_entry' and p['result_pct'] is None for p in points))
            self.assertEqual(pending['paper_closes'],{str(session):42})
            with self.assertRaisesRegex(store.ResourceUnavailable,'指定的正式收盘'):
                validation.publish(spec.model_copy(update={'close_revision':43}))
            entry=ratings.calendar().next_session(session).date()
            at_entry=validation.publish(spec.model_copy(update={'through':entry}))
            self.assertTrue(all(p['status']=='awaiting_outcome' for p in at_entry['checkpoints']))
            final=validation.publish(spec.model_copy(update={'through':end}))
        self.assertEqual(len(writes),4)
        reports=[({'revision':i+1},ValidationBoard.model_validate(raw)) for i,raw in enumerate([initial,pending,at_entry,final])]
        def summarize(report_rows,through):
            return annual_review.aggregate(annual_review.AnnualRequest(year=2026,through=through,watermark=4),report_rows)
        early=summarize(reports[:2],session)
        self.assertEqual((early.recorded_entry_dates,early.frozen_predictions),(0,1))
        self.assertTrue(all((h.observed,h.pending,h.missing)==(0,2,0) for h in early.paper_closes[0].horizons))
        annual=summarize(reports,end)
        self.assertEqual((len(annual.paper_closes),annual.frozen_predictions,annual.recorded_entry_dates),(1,2,1))
        batch=annual.paper_closes[0]
        self.assertEqual((batch.session,batch.source_revision,batch.source_sha256,batch.targets),(session,42,saved.sha256,2))
        self.assertEqual([(h.horizon,h.observed,h.pending) for h in batch.horizons],[(1,2,0),(5,0,2),(20,0,2)])
        self.assertTrue(all(p['ai_correct'] is None for p in final['checkpoints']))

    def test_annual_failure_does_not_suppress_archive_or_future_reconciliation(self):
        current=date(2026,12,3);archive=storage_archive.ArchiveRequest(through='2026-11-03',after=0,until=1)
        with patch.object(validation,'latest_closed',return_value=current),patch.object(job_worker.rating_schedule,'tick'),\
             patch.object(jobs,'enqueue_validation'),patch.object(annual_review,'request',side_effect=store.ResourceUnavailable('fixture')),\
             patch.object(storage_archive,'request',return_value=archive),patch.object(jobs,'enqueue_maintenance') as maintain,\
             patch.object(model_experiments,'ensure_continuations'),patch.object(model_experiments,'plans',return_value=[]),\
             patch.object(jobs,'enqueue_research'):
            for _ in range(2):job_worker.admit_scheduled(datetime(2026,12,4,17,tzinfo=timezone.utc))
        self.assertEqual(maintain.call_count,2)
