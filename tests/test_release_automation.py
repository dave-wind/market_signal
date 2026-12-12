from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from market_signal import macro_factors as mf, release_linkage as linkage, ratings, rating_schedule, research_jobs as jobs
from market_signal.api import app
from market_signal.event_research import release_identity, release_fingerprint
from market_signal.resource_store import ResourceUnavailable
from test_release_linkage import release, NOW
from test_research_jobs import job


def actual(now=NOW,**changes):
    return {**release(), 'available_at':(now+timedelta(seconds=1)).isoformat(), **changes}


class ReleaseAutomationTests(TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.real_close=rating_schedule.release_close
        self.saved={}
        def update(key,fn,*a,**kw):
            self.saved[key]=fn(deepcopy(self.saved.get(key)));return self.saved[key]
        self.stack.enter_context(patch.object(mf,'update_on_change',side_effect=update))
        self.cover=self.stack.enter_context(patch.object(linkage,'covering_publication',return_value=None))
        self.close=self.stack.enter_context(patch.object(rating_schedule,'release_close',return_value=None))
        self.enqueue=self.stack.enter_context(patch.object(jobs,'enqueue_macro',return_value=SimpleNamespace(id='extra')))
        self.board={'revision_id':10,'assessment_revision':9,'release_quality':[],'upcoming':[],'stale':False}
        mf.trigger_review(self.board,NOW)

    def state(self):return self.saved['macro-trigger:'+ratings.VERSION]

    def test_admission_stays_pending_until_a_publication_is_verified(self):
        row=actual();self.board['release_quality']=[row]
        mf.trigger_review(self.board,NOW+timedelta(seconds=2))
        self.assertEqual(self.state()['status'],'queued')
        mf.trigger_review(self.board,NOW+timedelta(minutes=1))
        self.assertEqual((self.state()['status'],self.state()['pending']),('awaiting_result',[row['fact_id']]))
        self.cover.return_value={'revision_id':77}
        mf.trigger_review(self.board,NOW+timedelta(minutes=2))
        self.assertEqual((self.state()['status'],self.state()['pending']),('up_to_date',[]))
        self.assertEqual((self.state()['used'],self.state()['covering_revision']),(1,77))
        self.enqueue.assert_called_once()

    def test_capped_or_cooled_release_is_absorbed_by_close_without_spending_extra_budget(self):
        row=actual();self.board['release_quality']=[row]
        self.state().update(used=2,last_at=NOW.isoformat())
        self.close.return_value={'status':'awaiting_close','next_at':NOW+timedelta(minutes=15)}
        mf.trigger_review(self.board,NOW+timedelta(seconds=2))
        self.assertEqual(self.state()['status'],'awaiting_close')
        self.close.return_value={'status':'close_running','next_at':None}
        mf.trigger_review(self.board,NOW+timedelta(minutes=15))
        self.assertEqual(self.state()['status'],'close_running')
        self.cover.return_value={'revision_id':88}
        mf.trigger_review(self.board,NOW+timedelta(minutes=20))
        self.assertEqual((self.state()['used'],self.state()['pending'],self.state()['covering_revision']),(2,[],88))
        self.enqueue.assert_not_called()

    def test_new_york_midnight_resets_cap_but_does_not_bypass_hourly_cooldown(self):
        before=datetime(2026,12,5,4,50,tzinfo=timezone.utc)
        self.state().update(day='2026-12-04',used=2,last_at=before.isoformat())
        row=actual(before,release_at=before.isoformat());self.board['release_quality']=[row]
        after=before+timedelta(minutes=20)
        mf.trigger_review(self.board,after)
        self.assertEqual((self.state()['day'],self.state()['used'],self.state()['status']),('2026-12-05',0,'cooldown'))
        mf.trigger_review(self.board,before+timedelta(hours=1))
        self.assertEqual(self.state()['used'],1);self.enqueue.assert_called_once()

    def test_formal_edition_cites_pending_actual_after_six_hour_extra_review_window(self):
        row=actual();self.board['release_quality']=[row]
        self.state()['used']=2
        self.stack.enter_context(patch.object(mf,'committed_resource',side_effect=lambda *a:(1,NOW,self.state())))
        at=NOW+timedelta(hours=7)
        request=mf.scheduled_review(self.board,'close',at)
        self.assertEqual(request.release_fact_ids,[row['fact_id']])
        self.assertEqual((request.factor_revision,request.assessment_revision),(10,9))
        self.assertIsNone(mf.scheduled_review(self.board,'query',at))
        self.enqueue.assert_not_called()

    def test_forecast_only_or_future_actual_never_admits_an_extra_review(self):
        for change in ({'actual':None},{'release_at':(NOW+timedelta(hours=1)).isoformat()},
                       {'available_at':(NOW+timedelta(hours=1)).isoformat()},{'historical_import':True}):
            self.board['release_quality']=[actual(**change)]
            mf.trigger_review(self.board,NOW+timedelta(seconds=2))
        self.enqueue.assert_not_called()

    def test_close_gate_uses_exchange_half_day_and_keeps_one_formal_request(self):
        at=datetime(2026,11,27,18,tzinfo=timezone.utc)  # Thanksgiving Friday, 13:00 NY close.
        with patch.object(jobs,'enqueue',return_value=SimpleNamespace(status='queued')) as enqueue:
            before=self.real_close(at-timedelta(seconds=1))
            waiting=self.real_close(at)
            queued=self.real_close(at+timedelta(minutes=15))
        self.assertIsNone(before)
        self.assertEqual(waiting,{'status':'awaiting_close','next_at':at+timedelta(minutes=15)})
        self.assertEqual(queued['status'],'close_queued');enqueue.assert_called_once_with(slot='close')


class PublicationProofTests(TestCase):
    def book(self):
        row=release()
        cards=[ratings.Rated(id=key,name=key,scope=scope,grade=3,previous=None,reasons=['新发布与利率分歧'],falsifier='后续数据反转',
            macro_evidence_ids=['30771867','mf.core_prices']) for key,scope in [('US_MARKET','market'),('XLK.US','sector'),('NVDA.US','stock')]]
        evidence={'as_of':(NOW-timedelta(seconds=1)).isoformat(),'universe':{'targets':{c.id:c.name for c in cards}},
            'macro_assessment':{'revision_id':9,'as_of':(NOW-timedelta(seconds=3)).isoformat(),
                'indicators':[{'code':row['code'],'name':row['name'],'fact_id':row['fact_id'],'value':row['actual']}]},
            'macro_factors':{'revision_id':10,'assessment_revision':9,'as_of':(NOW-timedelta(seconds=2)).isoformat(),
                'release_quality':[row],'factors':[{'id':'mf.core_prices','observations':[{'code':row['code']}]}]},
            'macro_input_revisions':{'assessment':9,'factors':10}}
        return ratings.PublishedEdition(model_version=ratings.VERSION,model='fixture',slot='close',published_at=NOW,
            source_session='2026-12-04',history_date='2026-12-04',horizon=20,cards=cards,evidence=evidence,
            revision_id=77,first_seen_at=NOW+timedelta(seconds=1),resource_key='rating/fixture')

    def test_proof_rejects_stale_actuals_or_missing_transmission_and_accepts_same_capture(self):
        row=release();key=release_identity(row)
        proof={'release_marks':{key:release_fingerprint(row)},'cited_codes':{'US_MARKET':[row['code']],'XLK.US':[row['code']]}}
        self.assertTrue(linkage.covers(proof,[{**row,'fact_id':999,'available_at':NOW.isoformat()}]))
        self.assertFalse(linkage.covers(proof,[{**row,'actual':3.1}]))
        self.assertFalse(linkage.covers({**proof,'cited_codes':{'XLK.US':['30771865']}},[row]))
        self.assertFalse(linkage.covers({**proof,'cited_codes':{}},[row]))

    def test_all_card_times_versions_and_source_evidence_are_verified_together(self):
        book=self.book()
        def records(symbol,day):
            card=next(c for c in book.cards if c.id==symbol)
            return SimpleNamespace(records=[SimpleNamespace(revision_id=77,card=card,published_at=book.published_at,
                first_seen_at=book.first_seen_at,source_session=book.source_session)])
        def source(revision,symbol):return book.model_copy(update={'cards':[next(c for c in book.cards if c.id==symbol)]})
        with patch.object(jobs,'get_job',return_value=SimpleNamespace(status='succeeded',task=None)),\
             patch.object(jobs,'result',side_effect=lambda _:book.model_dump(mode='json')),\
             patch.object(linkage.rating_history,'day_records',side_effect=records),\
             patch.object(linkage.rating_history,'source_edition',side_effect=source):
            value=linkage.verify('formal')
            self.assertEqual((value['slot'],value['cards_verified'],value['macro_input_revisions']),('close',3,{'assessment':9,'factors':10}))
            book.evidence['macro_factors']['assessment_revision']=8
            with self.assertRaisesRegex(ResourceUnavailable,'版本不对应'):linkage.verify('formal')

    def test_history_mismatch_is_not_reported_as_success_or_rewritten(self):
        book=self.book()
        bad=SimpleNamespace(revision_id=77,card=book.cards[0],published_at=NOW-timedelta(hours=1),
            first_seen_at=book.first_seen_at,source_session=book.source_session)
        with patch.object(jobs,'get_job',return_value=SimpleNamespace(status='succeeded',task=None)),\
             patch.object(jobs,'result',return_value=book.model_dump(mode='json')),\
             patch.object(linkage.rating_history,'day_records',return_value=SimpleNamespace(records=[bad])),\
             patch.object(linkage.rating_history,'archive_revision') as archive:
            with self.assertRaisesRegex(ResourceUnavailable,'历史记录不对应'):linkage.verify('formal')
        archive.assert_not_called()


class AutomaticWatchTests(TestCase):
    def test_future_watch_waits_for_actual_then_survives_restart_and_keeps_verified_revision(self):
        state={};trigger={'pending':[],'used':0,'status':'up_to_date','day':'2026-12-04'}
        next_row={k:v for k,v in actual(release_at=(NOW+timedelta(hours=1)).isoformat()).items() if k in ('code','name','period','release_at')}
        factors={'revision_id':10,'assessment_revision':9,'stale':False,'upcoming':[next_row],'release_quality':[]}
        def update(key,fn,*a,**kw):state[key]=fn(deepcopy(state.get(key)));return state[key]
        with patch.object(linkage,'update_on_change',side_effect=update),patch.object(mf,'latest',return_value=factors),\
             patch.object(mf,'trigger_review') as admit,patch.object(linkage,'committed_resource',side_effect=lambda *a:(1,NOW,trigger)),\
             patch.object(jobs,'board',return_value=SimpleNamespace(jobs=[])),patch.object(ratings,'saved_rating',side_effect=ResourceUnavailable('fixture')),\
             patch.object(rating_schedule,'close_status',return_value={'status':'waiting'}),\
             patch.object(linkage,'covering_publication',return_value=None) as coverage:
            first=linkage.tick(NOW)
            self.assertEqual(first['releases'][0]['status'],'scheduled')
            after=NOW+timedelta(hours=1,seconds=1)
            waiting=linkage.tick(after)
            self.assertEqual(waiting['releases'][0]['status'],'awaiting_actual')
            row=actual(after,**next_row,first_actual_seen_at=after.isoformat(),available_at=after.isoformat())
            factors['upcoming']=[];factors['release_quality']=[row]
            trigger.update(pending=[row['fact_id']],used=2,status='daily_limit')
            pending=linkage.tick(after+timedelta(seconds=1))
            self.assertEqual(pending['releases'][0]['status'],'daily_limit')
            coverage.return_value={'job_id':'close','revision_id':88,'slot':'close','published_at':after.isoformat()}
            completed=linkage.tick(after+timedelta(seconds=30))
            self.assertEqual(completed['releases'][0]['revision_id'],88)
            coverage.return_value=None
            recovered=linkage.tick(after+timedelta(minutes=1))
            self.assertEqual(recovered['releases'][0]['status'],'verified')
            self.assertEqual(recovered['as_of'],completed['as_of'])
            factors['release_quality'][0]={**row,'fact_id':3,'actual':3.1}
            revised=linkage.tick(after+timedelta(minutes=2))
            self.assertNotEqual(revised['releases'][0]['status'],'verified')
            self.assertNotIn('revision_id',revised['releases'][0])
            self.assertEqual(admit.call_count,6)

    def test_status_endpoint_only_reads_saved_audit(self):
        with patch.object(linkage,'latest',return_value={'saved':True}),patch.object(linkage,'tick') as tick,\
             patch.object(jobs,'enqueue_macro') as enqueue:
            response=TestClient(app).get('/v1/research/release-linkage')
        self.assertEqual(response.json(),{'saved':True});tick.assert_not_called();enqueue.assert_not_called()

    def test_audit_failure_does_not_suppress_daily_close_or_validation(self):
        from market_signal import job_worker, annual_review, storage_archive, model_experiments, minute_coverage
        with patch.object(job_worker.validation,'latest_closed',return_value=NOW.date()),\
             patch.object(rating_schedule,'tick') as close,patch.object(linkage,'tick',side_effect=ResourceUnavailable('fixture')) as audit,\
             patch.object(jobs,'enqueue_validation') as validation,patch.object(annual_review,'request',side_effect=ResourceUnavailable('fixture')),\
             patch.object(storage_archive,'request',return_value=None),patch.object(minute_coverage,'request',return_value=None),\
             patch.object(model_experiments,'ensure_continuations'),patch.object(model_experiments,'plans',return_value=[]),\
             patch.object(jobs,'enqueue_research'):
            job_worker.admit_scheduled(NOW)
        close.assert_called_once_with(NOW);audit.assert_called_once_with(NOW);validation.assert_called_once_with(NOW.date())
