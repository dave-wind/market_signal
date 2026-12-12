from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
import json

from pydantic import TypeAdapter

from market_signal import macro_assessment as macro, macro_factors as factors, ratings, research_jobs as jobs, job_worker, event_store
from market_signal.event_research import release_audit, release_fingerprint
from market_signal.macro_commentary import Agent
from market_signal.resource_store import ResourceUnavailable
from test_macro_factors import version
from test_research_jobs import job

NOW = datetime(2026,12,4,16,tzinfo=timezone.utc)
RELEASE = NOW-timedelta(hours=2)


def release(actual=3, identity=2):
    before=version(1,forecast=3.2,seen=RELEASE-timedelta(minutes=10))
    observed=version(identity,actual=actual,forecast=3.2,seen=RELEASE+timedelta(minutes=1))
    return release_audit([before,observed],NOW)[0]


def request():
    return factors.ReviewRequest(signature='a'*64,requested_at=NOW-timedelta(minutes=5),
        factor_revision=10,assessment_revision=9,release_fact_ids=[2])


class ReleaseLinkageTests(TestCase):
    def test_macro_publication_keeps_its_declared_version_for_downstream_probability_archive(self):
        history=macro.ReleaseHistory(source='fixture',fetched_at=NOW,series=[])
        def committed(key,*args):
            if key==macro.KEY:return 19,NOW,{}
            raise ResourceUnavailable('fixture unavailable')
        with patch.object(macro,'source_releases',return_value=history),\
             patch.object(macro,'source_prices',side_effect=RuntimeError('fixture unavailable')),\
             patch('market_signal.policy_expectations.current',return_value=None),\
             patch('market_signal.event_store.facts',return_value=[]),\
             patch.object(macro,'committed_resource',side_effect=committed),\
             patch.object(macro,'update_on_change',side_effect=lambda key,build,*a,**kw:build(None)),\
             patch('market_signal.probability_research.archive') as archive:
            result=macro.assessment()
        self.assertEqual(result['model_version'],macro.VERSION)
        self.assertEqual(result['revision_id'],19)
        self.assertEqual(archive.call_args.args[0]['model_version'],macro.VERSION)

    def test_fast_release_updates_macro_and_factors_with_the_same_actual_and_history(self):
        history=macro.ReleaseHistory(source='slow',fetched_at=NOW-timedelta(hours=1),series=[{
            'code':'30771867','name':'核心 CPI 同比','axis':'inflation','raw':{'data':[
                dict(period='2026-'+month+'-01',release_at='2026-'+month+'-20T13:30:00Z',
                     actual_value=value,unit='百分比',forecast_value=3.2)
                for month,value in [('08',3.2),('09',3.1),('10',3.1)]]}}])
        original=deepcopy(history)
        audit=[release()]
        merged=macro.overlay_releases(history,audit)
        assessed=macro.compile_assessment(merged,None,NOW).model_dump(mode='json')
        assessed['revision_id']=11
        indicator=assessed['indicators'][0]
        self.assertEqual((indicator['value'],indicator['period'],indicator['fact_id']),(3,'2026-11-01',2))
        self.assertLess(indicator['change_from_prior_3_mean'],0)
        board=factors.compile_factors(assessed,[],{},[],NOW,audit=audit)
        trend=next(f for f in board.factors if f.id=='mf.core_prices')
        surprise=next(f for f in board.factors if f.id=='mf.surprise.inflation')
        self.assertEqual(trend.observations[0]['fact_id'],indicator['fact_id'])
        self.assertEqual(surprise.observations[0]['forecast_fact_id'],1)
        self.assertEqual(board.assessment_revision,11)
        self.assertEqual(history,original)

    def test_pre_release_unit_changes_do_not_become_a_verified_surprise(self):
        before=version(1,forecast=3.2,seen=RELEASE-timedelta(minutes=10))
        before.fact.data['unit']='未知口径'
        after=version(2,actual=3,seen=RELEASE+timedelta(seconds=1))
        self.assertIsNone(release_audit([before,after],NOW)[0]['surprise'])

    def test_calendar_expiry_forces_the_canonical_source_at_release_and_retries_a_late_ism_actual(self):
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return RELEASE+timedelta(minutes=2)
        data=macro.ReleaseHistory(source='fixture',fetched_at=RELEASE-timedelta(minutes=30),series=[{
            'code':'30771978','name':'ISM 服务业','axis':'growth','raw':{'data':[]}}]).model_dump(mode='json')
        calendar={'days':[{'events':[{'series_id':'ind:30771978','timestamp':RELEASE.isoformat(),'actual':'55.8'}]}]}
        with patch.object(macro,'read_resource',return_value=data) as read,patch.object(macro,'datetime',Clock),\
             patch('market_signal.event_research.sync_releases'):
            macro.source_releases(calendar)
            deadline=read.call_args.kwargs['valid_until']
            self.assertEqual(deadline(data),RELEASE)
            late={**data,'fetched_at':(RELEASE+timedelta(minutes=1)).isoformat()}
            self.assertEqual(deadline(late),RELEASE+timedelta(minutes=1,seconds=30))

    def test_same_release_poll_keeps_the_original_fact_receipt_and_capture_reference(self):
        original=version(2,actual=3)
        original.fact.data['source_revision']=10
        original.sha256=event_store.digest(original.fact.model_dump(mode='json',exclude={'collected_at','historical_import'}))
        polled=original.fact.model_copy(deep=True)
        polled.data['source_revision']=11
        connection=MagicMock()
        cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect=[(1,),(2,2,original.sha256,original.fact.model_dump_json())]
        with patch.object(event_store,'connect_from_env',return_value=connection):
            kept=event_store.save_fact(polled)
        self.assertEqual(kept.id,2)
        self.assertEqual(kept.fact.data['source_revision'],10)
        self.assertEqual(kept.first_seen_at,original.first_seen_at)
        self.assertFalse(any('INSERT' in call.args[0] for call in cursor.execute.call_args_list))

    def test_source_capture_revisions_reuse_the_economic_fingerprint(self):
        first=release()
        repeated={**first,'fact_id':99,'available_at':NOW.isoformat(),'source_revision':999,'period':'2026-11'}
        self.assertEqual(release_fingerprint(first),release_fingerprint(repeated))
        self.assertNotEqual(release_fingerprint(first),release_fingerprint({**repeated,'actual':3.1}))

    def test_trigger_restarts_coalesces_and_ignores_poll_only_revisions(self):
        saved={};issued=[]
        def update(key,fn,*args,**kwargs):saved[key]=fn(saved.get(key));return saved[key]
        board={'revision_id':10,'assessment_revision':9,'release_quality':[]}
        with patch.object(factors,'update_on_change',side_effect=update),\
             patch.object(jobs,'enqueue_macro',side_effect=lambda spec:issued.append(spec) or SimpleNamespace(id='job'+str(len(issued)))):
            factors.trigger_review(board,NOW)
            current=release();current['available_at']=(NOW+timedelta(seconds=1)).isoformat()
            second={**current,'code':'30771865','fact_id':3,'actual':4.1}
            board['release_quality']=[current,second]
            self.assertEqual(factors.trigger_review(board,NOW+timedelta(seconds=2)),['job1'])
            self.assertEqual(issued[0].release_fact_ids,[2,3])
            board['release_quality'][0]={**current,'fact_id':100,'source_revision':123}
            self.assertEqual(factors.trigger_review(board,NOW+timedelta(hours=1,minutes=1)),[])
            self.assertEqual(len(issued),1)
            self.assertEqual(factors.trigger_review(board,NOW+timedelta(hours=1,minutes=2)),[])
            board['release_quality'][0].update(actual=3.1)
            self.assertEqual(factors.trigger_review(board,NOW+timedelta(hours=1,minutes=3)),['job2'])
            board['release_quality'][0].update(actual=3.2)
            self.assertEqual(factors.trigger_review(board,NOW+timedelta(hours=3)),[])
            state=next(iter(saved.values()))
        self.assertEqual((state['used'],state['status'],state['pending']),(2,'daily_limit',[100,3]))

    def test_execution_rebases_inputs_but_keeps_the_admitted_cause_and_rejects_a_mismatch(self):
        original=release()
        current={**original,'fact_id':8,'actual':3.1}
        trigger={'as_of':(NOW-timedelta(minutes=6)).isoformat(),'assessment_revision':9,'release_quality':[original]}
        board={'as_of':NOW.isoformat(),'revision_id':20,'assessment_revision':19,'stale':False,'release_quality':[current]}
        observed={'as_of':(NOW-timedelta(seconds=5)).isoformat(),'indicators':[{
            'code':current['code'],'value':3.1,'fact_id':8}]}
        def read(key,model,revision):return revision,NOW,trigger if revision==10 else observed
        with patch.object(factors,'latest',return_value=board),patch.object(factors,'committed_resource',side_effect=read):
            frozen,_,cause=factors.current_inputs(request())
            self.assertEqual(frozen['revision_id'],19)
            self.assertEqual(cause['factor_revision'],10)
            self.assertEqual(cause['executed_factor_revision'],20)
            self.assertEqual(cause['release_fact_ids'],[2])
            self.assertEqual(cause['releases'][0]['actual'],3.1)
            observed['indicators'][0]['value']=2.6
            with self.assertRaisesRegex(ResourceUnavailable,'不同的公布值'):factors.current_inputs(request())
        with patch.object(factors,'latest',return_value={**board,'stale':True}):
            with self.assertRaisesRegex(ResourceUnavailable,'刷新'):factors.current_inputs(request())

    def test_trigger_metadata_round_trips_through_jobs_and_retry_retains_it(self):
        spec=request()
        restored=TypeAdapter(jobs.Task).validate_json(spec.model_dump_json())
        self.assertEqual(restored,spec)
        with patch.object(jobs,'_admit',return_value=SimpleNamespace(id='one')) as admit:
            jobs.enqueue_macro(spec)
        self.assertEqual(admit.call_args.kwargs['task'],spec)
        self.assertTrue(admit.call_args.kwargs['deduplicate'])
        failed=job(scope='market',symbol=ratings.MARKET,status='failed',task=spec)
        with patch.object(jobs,'get_job',return_value=failed),patch.object(jobs,'enqueue_macro') as enqueue:
            jobs.retry(failed.id)
        enqueue.assert_called_once_with(spec,retry_of=failed.id)

    def test_new_release_must_be_cited_for_market_sector_and_stock_even_when_grade_is_unchanged(self):
        evidence={'macro_assessment':{'indicators':[{'code':'30771867','name':'核心 CPI'}]},
                  'macro_factors':{'factors':[{'id':'mf.core_prices'}]},
                  'macro_review':{'releases':[release()]}}
        cards=[ratings.Verdict(id=identity,grade=3,reasons=['通胀与行业证据分歧'],falsifier='利率反转',
                               macro_evidence_ids=['mf.core_prices']) for identity in (ratings.MARKET,'XLK.US','NVDA.US')]
        for card in cards:
            with self.assertRaisesRegex(ValueError,'本次触发'):ratings.validate_citations(ratings.Batch(cards=[card]),evidence)
            card.macro_evidence_ids.append('30771867')
        ratings.validate_citations(ratings.Batch(cards=cards),evidence)
        schema=ratings.batch_contract({card.id:card.id for card in cards},evidence).model_json_schema()
        required=schema['$defs']['TargetVerdict']['properties']['macro_evidence_ids']['allOf'][0]
        self.assertEqual(required,{'contains':{'enum':['30771867']},'minContains':1})

    def test_full_batch_commit_recovery_keeps_one_revision_and_one_set_of_actual_inputs(self):
        targets={ratings.MARKET:'市场','XLK.US':'科技','NVDA.US':'英伟达'}
        evidence={'source_session':'2026-12-03','prices':{'XLK.US':{},'NVDA.US':{}},
            'product_types':{'NVDA.US':'stock'},'macro_assessment':{'indicators':[{'code':'30771867','name':'核心 CPI'}]},
            'macro_factors':{'factors':[{'id':'mf.core_prices'}]},'macro_input_revisions':{'assessment':19,'factors':20},
            'macro_review':{**request().model_dump(mode='json'),'releases':[release()]}}
        output=json.dumps({'cards':[dict(id=key,grade=3,reasons=['通胀压力缓和，但仍待价格确认'],falsifier='收益率反升',
            macro_evidence_ids=['30771867','mf.core_prices']) for key in targets]},ensure_ascii=False)
        cache={}
        def store(key,loader,*args,**kwargs):
            if key not in cache:cache[key]=loader()
            return cache[key]
        claimed=jobs.Claim(job=job(scope='market',symbol=ratings.MARKET,status='running',attempt=1,task=request()),token='owner')
        agent=Agent(model='fixture',base_url='https://api.deepseek.com',api_key='fixture')
        def infer(*args,**kwargs):
            return original_infer(*args,**kwargs,agent=agent)
        original_infer=ratings.infer
        def committed(key,*args):return 77,NOW,cache[key]
        with patch.object(ratings,'prepare_evidence',return_value=(targets,evidence,{})),\
             patch.object(job_worker,'analysis_settings',return_value=SimpleNamespace(mode='deepseek')),\
             patch.object(ratings,'infer',side_effect=infer),patch.object(ratings,'read_resource',side_effect=store),\
             patch.object(ratings,'chat_json',return_value=('fixture',output)) as chat,\
             patch.object(jobs,'progress'),patch.object(job_worker,'latest_resource',return_value={}),\
             patch.object(job_worker,'committed_resource',side_effect=committed),\
             patch.object(job_worker.rating_history,'archive_revision') as archive,\
             patch.object(jobs,'succeed') as succeed,patch.object(jobs,'fail') as fail:
            job_worker.execute(claimed)
            job_worker.execute(claimed)
        fail.assert_not_called()
        self.assertEqual(chat.call_count,1)
        self.assertEqual(archive.call_args.args,(77,))
        self.assertEqual(succeed.call_args.args[2],77)
        key=ratings.publication_key('query',None,NOW.date(),claimed.job.id)
        self.assertEqual({card['id'] for card in cache[key]['cards']},set(targets))
        self.assertEqual(cache[key]['evidence']['macro_input_revisions'],{'assessment':19,'factors':20})
        self.assertEqual(cache[key]['evidence']['macro_review']['release_fact_ids'],[2])

    def test_a_single_defensive_sector_missing_the_new_release_is_repaired_with_exact_ids(self):
        evidence={'source_session':'2026-12-03','prices':{'XLP.US':{}},
            'macro_assessment':{'indicators':[{'code':'30771867','name':'核心 CPI'},
                {'code':'30771940','name':'投入价格'}],'release_quality':['complete frozen archive']},
            'macro_factors':{'factors':[{'id':'mf.input_prices'}]},'macro_review':{'releases':[release()]}}
        card=dict(grade=3,reasons=['宏观信号分歧'],falsifier='价格信号反转')
        first={'cards':[{**card,'id':ratings.MARKET,'macro_evidence_ids':['30771867','mf.input_prices']},
                         {**card,'id':'XLP.US','macro_evidence_ids':['30771940','mf.input_prices']}]}
        second=deepcopy(first);second['cards'][1]['macro_evidence_ids'].append('30771867')
        agent=Agent(model='fixture',base_url='https://api.deepseek.com',api_key='fixture')
        with patch.object(ratings,'chat_json',side_effect=[('fixture',json.dumps(first)),('fixture',json.dumps(second))]) as chat:
            result=ratings.infer({ratings.MARKET:'市场','XLP.US':'必需消费'},evidence,agent=agent)
        self.assertEqual(chat.call_count,2)
        self.assertIn('XLP.US 联动复评须引用本次触发编号：30771867',chat.call_args.args[1])
        self.assertNotIn('release_quality',json.loads(chat.call_args.args[2])['evidence']['macro_assessment'])
        self.assertEqual(result['evidence']['macro_assessment']['release_quality'],['complete frozen archive'])
        self.assertEqual([card['grade'] for card in result['cards']],[3,3])
