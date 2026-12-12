from copy import deepcopy
from datetime import date,datetime,timedelta,timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock,patch

from market_signal import analysis_control as control,annual_review as annual,manual_analysis as manual
from market_signal import ratings,research_jobs as jobs,research_validation as validation
from market_signal.resource_store import ResourceNotFound,ResourceUnavailable
from test_research_jobs import job
from test_research_validation import fixture,plan,checkpoint
from test_annual_storage import board


class Clock:
    value=datetime(2026,12,2,22,tzinfo=timezone.utc)
    @classmethod
    def now(cls,tz=None):return cls.value.astimezone(tz or timezone.utc)


def handoff(state):
    return manual.Handoff(id=state.id,created_at=Clock.value,expires_at=Clock.value+timedelta(minutes=15),
        model_version=state.model_version,targets={state.symbol:'isolated'},evidence={},previous={},requests=[])


class CodexCloseTests(TestCase):
    def setUp(self):Clock.value=datetime(2026,12,2,22,tzinfo=timezone.utc)

    def reconcile(self,state,marker=False):
        packet=handoff(state)
        conn=MagicMock()
        with patch.object(manual,'read',return_value=packet.model_dump(mode='json')),\
             patch.object(manual,'recover',return_value=False),patch.object(control,'settings',return_value=control.Settings()),\
             patch.object(manual,'committed_resource',side_effect=None if marker else ResourceNotFound('fixture')),\
             patch.object(manual,'dispatch',return_value={'status':'queued','detail':'已派发，等待返回','attempts':1}) as dispatch,\
             patch.object(jobs,'database',return_value=conn):
            manual.reconcile(state,Clock.value)
        return dispatch,conn

    def test_scheduled_close_is_dispatched_without_a_web_request(self):
        state=job(status='waiting_manual',slot='close')
        dispatch,_=self.reconcile(state)
        dispatch.assert_called_once_with(state.id)

    def test_macro_review_is_dispatched_without_a_web_request(self):
        review={'kind':'macro-review','signature':'f'*64,'requested_at':Clock.value,
                'factor_revision':1,'assessment_revision':2,'release_fact_ids':[3]}
        dispatch,_=self.reconcile(job(status='waiting_manual',task=review))
        self.assertEqual(dispatch.call_count,1)

    def test_unsolicited_query_does_not_dispatch_and_web_query_does(self):
        state=job(status='waiting_manual')
        self.reconcile(state)[0].assert_not_called()
        self.reconcile(state,True)[0].assert_called_once_with(state.id)

    def test_expired_formal_window_does_not_dispatch_or_backdate(self):
        state=job(status='waiting_manual',slot='close',request_day='2026-12-01')
        dispatch,conn=self.reconcile(state)
        dispatch.assert_not_called()
        sql=conn.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.call_args.args[0]
        self.assertIn("status='failed'",sql)
        self.assertIn('active_key=NULL',sql)

    def test_failed_dispatch_retries_after_one_minute_and_queued_delivery_does_not_repeat(self):
        cache={}
        def read(key,*a):
            if key not in cache:raise ResourceNotFound('fixture')
            return 1,None,deepcopy(cache[key])
        def save(key,loader,*a,**kw):
            deadline=kw['valid_until'](cache[key]) if key in cache else None
            if key not in cache or (deadline and Clock.value>=deadline):cache[key]=loader()
            return deepcopy(cache[key])
        with patch.object(manual,'datetime',Clock),patch.object(manual,'committed_resource',side_effect=read),\
             patch.object(manual,'read_resource',side_effect=save),patch.object(manual.shutil,'which',return_value='codex.exe'),\
             patch.object(control,'settings',return_value=control.Settings(codex_thread='00000000-0000-4000-8000-000000000001')),\
             patch.object(manual.subprocess,'run',side_effect=[SimpleNamespace(returncode=1),SimpleNamespace(returncode=0)]) as run:
            self.assertEqual(manual.dispatch('a'*32)['status'],'unavailable')
            manual.dispatch('a'*32);self.assertEqual(run.call_count,1)
            Clock.value+=timedelta(minutes=1)
            self.assertEqual(manual.dispatch('a'*32)['attempts'],2)
            Clock.value+=timedelta(days=1)
            self.assertEqual(manual.dispatch('a'*32)['status'],'queued')
            self.assertEqual(run.call_count,2)
            cache.clear();run.side_effect=[SimpleNamespace(returncode=1)]*3
            for _ in range(6):
                last=manual.dispatch('a'*32)
                Clock.value+=timedelta(minutes=2)
            self.assertEqual(last['attempts'],3)
        self.assertEqual(run.call_count,5)

    def test_one_invalid_handoff_does_not_suppress_other_jobs(self):
        with patch.object(jobs,'manual_pending',return_value=[job(),job(id='b'*32)]),\
             patch.object(manual,'reconcile',side_effect=[ResourceUnavailable('fixture'),None]) as reconcile:
            manual.expire()
        self.assertEqual(reconcile.call_count,2)

    def test_expired_close_reprepares_at_most_three_times_in_the_original_window(self):
        state=job(status='failed',slot='close')
        conn=MagicMock();cur=conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect=[(1,),(2,),(1,),(3,)]
        with patch.object(control,'settings',return_value=control.Settings(codex_thread='00000000-0000-4000-8000-000000000001')),\
             patch.object(jobs,'database',return_value=conn),patch.object(jobs,'retry') as retry:
            manual.renew(state,Clock.value)
            manual.renew(state,Clock.value)
        retry.assert_called_once_with(state.id)

    def test_contended_renewal_leaves_the_original_request_for_the_next_tick(self):
        conn=MagicMock();conn.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchone.return_value=(0,)
        with patch.object(control,'settings',return_value=control.Settings(codex_thread='00000000-0000-4000-8000-000000000001')),\
             patch.object(jobs,'database',return_value=conn),patch.object(jobs,'retry') as retry:
            manual.renew(job(status='failed',slot='close'),Clock.value)
        retry.assert_not_called()

    def test_expiry_never_reissues_an_old_day_or_an_unsolicited_query(self):
        with patch.object(control,'settings',return_value=control.Settings(codex_thread='00000000-0000-4000-8000-000000000001')),\
             patch.object(jobs,'database') as database,patch.object(jobs,'retry') as retry:
            manual.renew(job(slot='close',request_day='2026-12-01'),Clock.value)
            manual.renew(job(),Clock.value)
            manual.renew(job(slot='pre'),Clock.value)
            manual.renew(job(slot='close',model_version='us-ratings/3.2.3'),Clock.value)
        database.assert_not_called();retry.assert_not_called()

    def test_restart_between_expiry_and_retry_reconciles_the_original_request(self):
        state=job(status='failed',slot='close',error_code='manual_expired')
        with patch.object(manual,'read',side_effect=ResourceNotFound('fixture')),patch.object(manual,'renew') as renew:
            manual.reconcile(state,Clock.value)
        renew.assert_called_once_with(state,Clock.value)

    def test_committed_result_recovers_after_expiry_and_mode_switch_without_model_calls(self):
        saved,_=fixture();state=job(status='waiting_manual',symbol=ratings.MARKET,scope='market')
        book=saved.edition.model_copy(deep=True)
        packet=manual.Handoff(id=state.id,created_at=book.published_at-timedelta(minutes=1),
            expires_at=book.published_at+timedelta(minutes=1),model_version=state.model_version,
            targets={c.id:c.name for c in book.cards},evidence=deepcopy(book.evidence),previous={},requests=[])
        book.evidence['analysis']={'mode':'codex','handoff_id':state.id,'response_sha256':'a'*64}
        book.evidence['inference']={'model':'codex-current'}
        with patch.object(ratings,'VERSION',control.version('deepseek')),\
             patch.object(manual,'committed_resource',return_value=(77,None,book.model_dump(mode='json'))) as read,\
             patch.object(manual.rating_history,'archive_revision') as archive,\
             patch.object(jobs,'complete_manual') as complete,patch.object(ratings,'infer') as infer:
            self.assertTrue(manual.recover(state,packet))
        key=read.call_args.args[0]
        self.assertIn('rating/'+control.version('codex').split('/')[-1]+'/',key)
        complete.assert_called_once_with(state.id,key,77);archive.assert_called_once_with(77);infer.assert_not_called()

    def test_recovery_rejects_wrong_input_or_owner(self):
        state=job(status='waiting_manual');packet=handoff(state)
        raw=ratings.Edition(model_version=state.model_version,model='codex-current',slot='query',
            published_at=Clock.value,source_session='2026-12-01',horizon=20,
            cards=[ratings.Rated(id=state.symbol,name='fixture',scope='stock',grade=3,previous=None,reasons=['fixture'],falsifier='fixture')],
            evidence={'analysis':{'mode':'codex','handoff_id':'b'*32}}).model_dump(mode='json')
        with patch.object(manual,'committed_resource',return_value=(77,None,raw)),patch.object(jobs,'complete_manual') as complete:
            with self.assertRaisesRegex(ResourceUnavailable,'不对应'):manual.recover(state,packet)
        complete.assert_not_called()

    def test_old_registered_predictions_keep_prospective_eligibility_after_model_switch(self):
        saved,capture=fixture();original=plan();current=original.model_copy(update={'model_version':'us-ratings/9.0',
            'activated_at':datetime(2026,12,1,tzinfo=timezone.utc)})
        rows=validation.build_checkpoints([saved],capture,current,{original.model_version:(41,original)})
        self.assertTrue(all(r.prospective and r.registration_revision==41 for r in rows))
        self.assertTrue(all(not r.prospective for r in validation.build_checkpoints([saved],capture,current)))
        late=original.model_copy(update={'activated_at':saved.edition.published_at+timedelta(seconds=1)})
        self.assertTrue(all(not r.prospective for r in validation.build_checkpoints([saved],capture,current,{original.model_version:(42,late)})))

    def test_missing_registration_is_historical_and_database_failure_is_not_hidden(self):
        saved,_=fixture();current=plan().model_copy(update={'model_version':'us-ratings/9.0'})
        with patch.object(validation,'committed_resource',side_effect=ResourceNotFound('fixture')):
            self.assertEqual(validation.original_registrations([saved],current),{})
        with patch.object(validation,'committed_resource',side_effect=ResourceUnavailable('database')):
            with self.assertRaises(ResourceUnavailable):validation.original_registrations([saved],current)

    def test_annual_honors_original_registration_even_if_no_older_daily_report_exists(self):
        point=checkpoint(registration_revision=6137)
        daily=board(checkpoints=[point],plan=plan().model_copy(update={'model_version':'us-ratings/9.0'}))
        result=annual.aggregate(annual.AnnualRequest(year=2026,through='2026-12-03',watermark=1),[({'revision':1},daily)])
        self.assertEqual(result.summaries[0]['cohort'],'prospective')
        self.assertEqual(result.summaries[0]['observed'],1)

    def test_close_rating_enters_at_next_regular_close_then_waits_one_further_session(self):
        saved,capture=fixture()
        saved.edition.published_at=datetime(2026,11,25,22,tzinfo=timezone.utc)
        saved.first_seen_at=saved.edition.published_at
        rows=validation.build_checkpoints([saved],capture,plan())
        one_day=next(r for r in rows if r.symbol=='US_MARKET' and r.horizon==1)
        # Thanksgiving is closed; Friday Nov 27 is an early-close trading session.
        self.assertEqual(one_day.entry_date,date(2026,11,27))
        self.assertEqual(one_day.due_date,date(2026,11,30))
        capture.end=date(2026,11,27)
        rows=validation.build_checkpoints([saved],capture,plan())
        self.assertTrue(all(r.status=='awaiting_outcome' and r.result_pct is None for r in rows if r.horizon==1))
