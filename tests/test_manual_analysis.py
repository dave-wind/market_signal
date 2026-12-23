from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from market_signal import analysis_control as control, macro_commentary as transport, manual_analysis as manual
from market_signal import ratings, research_jobs as jobs, job_worker
from market_signal.resource_store import ResourceNotFound, ResourceUnavailable
from test_research_jobs import job


class ManualAnalysisTests(TestCase):
    def fixture(self):
        now=datetime.now(timezone.utc)
        targets={'NVDA.US':'英伟达','US_MARKET':'市场','XLK.US':'信息技术'}
        evidence={'as_of':now.isoformat(),'source_session':'2026-12-07',
            'prices':{s:{'close':100,'return_1d':1,'return_20d':2,'return_63d':3,'drawdown_63d':-1} for s in ['SPY.US','NVDA.US','XLK.US']},
            'product_types':{'NVDA.US':'stock'},
            'macro_assessment':{'revision_id':9,'as_of':now.isoformat(),'indicators':[{'code':'30771867','name':'核心CPI','value':2.6}],
                'financial_conditions':{'metrics':[{'id':'cross.BD.US10Y','symbol':'BD.US10Y','name':'10Y','value':4.5}]}},
            'macro_factors':{'revision_id':10,'assessment_revision':9,'as_of':now.isoformat(),
                'release_quality':[],'factors':[{'id':'mf.rates'}]},'macro_input_revisions':{'assessment':9,'factors':10}}
        requests=ratings.infer(targets,evidence,agent=transport.Agent(model='codex-current'),export=True)
        handoff=manual.Handoff(id='a'*32,created_at=now,expires_at=now+timedelta(minutes=15),model_version=ratings.VERSION,
            targets=targets,evidence=evidence,previous={},requests=requests)
        responses=[{'request_id':r['id'],'result':{'cards':[{'id':symbol,'grade':3,'reasons':['通胀与利率信号分歧','相对价格尚待确认'],
            'falsifier':'通胀上行且相对强弱转差','macro_evidence_ids':['30771867','cross.BD.US10Y','mf.rates']} for symbol in r['packet']['targets']]}} for r in requests]
        return handoff,{'responses':responses}

    def test_two_options_default_to_codex_and_invalid_modes_fail_closed(self):
        self.assertEqual(control.Settings().mode,'codex')
        with self.assertRaises(ValidationError):control.Settings(mode='automatic_fallback')
        self.assertNotEqual(control.version('codex'),control.version('deepseek'))
        with patch.object(control,'settings',return_value=control.Settings()),patch.object(transport.httpx,'post') as post:
            with self.assertRaises(control.ManualAnalysisRequired):transport.chat_json(transport.Agent(model='test'),'', '{}',10)
        post.assert_not_called()

    def test_codex_loader_needs_no_deepseek_key(self):
        with patch.object(control,'settings',return_value=control.Settings()),patch.object(ratings,'VERSION',control.version('codex')),\
             patch.object(transport.Agent,'model_validate_json') as secret_read:
            self.assertEqual(transport.load_agent().model,'codex-current')
        secret_read.assert_not_called()

    def test_dispatch_can_find_the_desktop_cli_without_an_inherited_path(self):
        with TemporaryDirectory() as local:
            cli=Path(local)/'OpenAI'/'Codex'/'bin'/'install-version'/'codex.exe'
            cli.parent.mkdir(parents=True)
            cli.touch()
            with patch.object(manual,'os',SimpleNamespace(name='nt',environ={'LOCALAPPDATA':local})),\
                    patch.object(manual.shutil,'which',return_value=None):
                self.assertEqual(manual.dispatch_cli(),cli)

    def test_export_has_real_contracts_without_model_calls(self):
        with patch.object(transport.httpx,'post') as post,patch.object(ratings,'chat_json') as chat:
            handoff,_=self.fixture()
        self.assertEqual(set(handoff.requests[0]['packet']['targets']),set(handoff.targets))
        self.assertIn('JSON Schema',handoff.requests[0]['prompt'])
        post.assert_not_called();chat.assert_not_called()

    def test_plain_text_keeps_legacy_handoffs_reproducible_and_evidence_identical(self):
        handoff,_=self.fixture()
        arg=dict(previous=handoff.previous,agent=transport.Agent(model='codex-current'),export=True)
        legacy=manual.Handoff.model_validate(handoff.model_dump(exclude={'plain_language'}))
        self.assertEqual(ratings.infer(legacy.targets,legacy.evidence,plain_language=legacy.plain_language,**arg),
                         handoff.requests)
        fresh=ratings.infer(legacy.targets,legacy.evidence,plain_language=True,**arg)
        self.assertEqual([r['packet'] for r in handoff.requests],[r['packet'] for r in fresh])
        for old,new in zip(handoff.requests,fresh,strict=True):
            self.assertIn('先用一句短话回答问题',new['prompt'])
            self.assertIn('JSON Schema',new['prompt'])
            self.assertNotEqual(new['id'],old['id'])

    def test_submit_validates_and_recovers_one_immutable_rating_and_history(self):
        handoff,submission=self.fixture();cache={};state=job(status='waiting_manual')
        def read(key,*args):
            if key in cache:return 77,datetime.now(timezone.utc),deepcopy(cache[key])
            raise ResourceNotFound('fixture')
        def save(key,loader,model,*args):
            if key not in cache:cache[key]=model.model_validate(loader()).model_dump(mode='json')
            return deepcopy(cache[key])
        def result(symbol,revision):return SimpleNamespace(model_dump=lambda **kw:{'revision_id':revision})
        with patch.object(manual,'require_codex'),patch.object(manual,'read',return_value=handoff.model_dump(mode='json')),\
             patch.object(jobs,'get_job',return_value=state),patch.object(manual,'committed_resource',side_effect=read),\
             patch.object(manual,'read_resource',side_effect=save),patch.object(manual,'check_window'),\
             patch.object(transport,'load_agent',return_value=transport.Agent(model='codex-current')),\
             patch.object(manual.rating_history,'archive_revision') as archive,patch.object(jobs,'complete_manual') as complete,\
             patch.object(ratings,'saved_rating',side_effect=result),patch.object(transport.httpx,'post') as post:
            first=manual.submit(state.id,submission)
            second=manual.submit(state.id,submission)
            self.assertEqual(first,second)
            self.assertEqual(len(cache),1)
            book=next(iter(cache.values()))
            self.assertEqual({c['id'] for c in book['cards']},set(handoff.targets))
            self.assertEqual(book['model'],'codex-current')
            self.assertEqual(book['evidence']['analysis']['mode'],'codex')
            self.assertGreaterEqual(datetime.fromisoformat(book['published_at'].replace('Z','+00:00')),handoff.created_at)
            changed=deepcopy(submission);changed['responses'][0]['result']['cards'][0]['grade']=4
            with self.assertRaisesRegex(ValueError,'不允许覆盖'):manual.submit(state.id,changed)
        post.assert_not_called();self.assertEqual(archive.call_count,2);self.assertEqual(complete.call_count,2)

    def test_missing_batches_or_bad_citations_cannot_publish(self):
        handoff,submission=self.fixture()
        with patch.object(manual,'require_codex'),patch.object(manual,'read',return_value=handoff.model_dump(mode='json')),\
             patch.object(jobs,'get_job',return_value=job(status='waiting_manual')),patch.object(jobs,'complete_manual') as complete:
            invalid=deepcopy(submission);invalid['responses'].append(invalid['responses'][0])
            with self.assertRaisesRegex(ValueError,'重复'):manual.submit(handoff.id,invalid)
        complete.assert_not_called()
        evidence=handoff.evidence;result=submission['responses'][0]['result'];result['cards'][0]['macro_evidence_ids']=['made-up']
        def respond(*a,**kw):return 'codex-current',json.dumps(result)
        with patch.object(transport.httpx,'post') as post:
            with self.assertRaisesRegex(ResourceUnavailable,'校验'):ratings.infer(handoff.targets,evidence,agent=transport.Agent(model='codex-current'),request=respond)
        post.assert_not_called()

    def test_concurrent_different_submission_cannot_claim_the_winning_result(self):
        handoff,submission=self.fixture()
        winner={'evidence':{'analysis':{'handoff_id':handoff.id,'response_sha256':'another-response'}}}
        with patch.object(manual,'require_codex'),patch.object(manual,'read',return_value=handoff.model_dump(mode='json')),\
             patch.object(jobs,'get_job',return_value=job(status='waiting_manual')),\
             patch.object(manual,'committed_resource',side_effect=[ResourceNotFound('fixture'),(77,None,winner)]),\
             patch.object(manual,'read_resource'),patch.object(jobs,'complete_manual') as complete,\
             patch.object(manual.rating_history,'archive_revision') as archive:
            with self.assertRaisesRegex(ValueError,'不允许覆盖'):manual.submit(handoff.id,submission)
        archive.assert_not_called();complete.assert_not_called()

    def test_expiry_and_new_economic_actual_require_a_new_packet(self):
        handoff,_=self.fixture();current={'stale':False,'release_quality':[]}
        with patch('market_signal.macro_factors.latest',return_value=current):
            with self.assertRaisesRegex(ValueError,'过期'):manual.check_window(job(),handoff,handoff.expires_at+timedelta(seconds=1))
            row={'code':'30771867','period':'2026-11','release_at':handoff.created_at.isoformat(),
                'actual':2.7,'unit':'%','multiplier':'1','available_at':(handoff.created_at+timedelta(seconds=1)).isoformat()}
            current['release_quality']=[row]
            with self.assertRaisesRegex(ValueError,'新的经济发布'):manual.check_window(job(),handoff,handoff.created_at+timedelta(seconds=2))

    def test_worker_freezes_manual_job_and_does_not_call_the_api(self):
        handoff,_=self.fixture();claimed=jobs.Claim(job=job(status='running'),token='owner')
        with patch.object(job_worker,'analysis_settings',return_value=control.Settings()),patch.object(jobs,'progress'),\
             patch.object(manual,'prepare',return_value=(66,None,{})) as prepare,patch.object(jobs,'wait_manual') as wait,\
             patch.object(ratings,'publish') as paid,patch.object(jobs,'fail') as fail:
            job_worker.execute(claimed)
        prepare.assert_called_once();wait.assert_called_once_with(claimed,manual.PREFIX+claimed.job.id,66)
        paid.assert_not_called();fail.assert_not_called()

    def test_standalone_daily_rating_publishes_without_a_codex_handoff(self):
        mode=control.Settings(mode='deepseek')
        version=control.version('deepseek')
        claimed=jobs.Claim(job=job(status='running',scope='market',symbol=ratings.MARKET,model_version=version),token='owner')
        book={'published_at':'2026-12-11T14:00:00Z'}
        with patch.object(control,'settings',return_value=mode),patch.object(ratings,'VERSION',version),\
             patch.object(job_worker,'analysis_settings',return_value=mode),patch.object(jobs,'progress'),\
             patch.object(manual,'read_resource') as dispatch,patch.object(manual,'prepare') as prepare,\
             patch.object(job_worker,'latest_resource',return_value={}),patch.object(ratings,'publish',return_value=book) as publish,\
             patch.object(job_worker,'committed_resource',return_value=(42,None,book)),\
             patch.object(job_worker.rating_history,'archive_revision') as archive,patch.object(jobs,'succeed') as succeed:
            manual.request_dispatch(claimed.job.id)
            job_worker.execute(claimed)
        dispatch.assert_not_called()
        prepare.assert_not_called()
        publish.assert_called_once()
        archive.assert_called_once_with(42)
        self.assertEqual(succeed.call_args.args[-1],42)

    def test_unsupported_batch_task_does_not_wait_forever_or_call_deepseek(self):
        claimed=jobs.Claim(job=job(status='running',task={'kind':'history_replay','end':'2026-12-07'}),token='owner')
        with patch.object(job_worker,'analysis_settings',return_value=control.Settings()),\
             patch.object(jobs,'fail') as fail,patch.object(jobs,'wait_manual') as wait,\
             patch.object(job_worker.rating_replay,'publish') as publish:
            job_worker.execute(claimed)
        self.assertEqual(fail.call_args.args[1],'manual_analysis_required')
        wait.assert_not_called();publish.assert_not_called()

    def test_orphaned_handoff_expires_after_restart_and_releases_the_queue(self):
        state=job(status='waiting_manual')
        conn=MagicMock();cursor=conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        with patch.object(jobs,'manual_pending',return_value=[state]),\
             patch.object(manual,'read',side_effect=ResourceNotFound('fixture')),\
             patch.object(control,'settings',return_value=control.Settings()),patch.object(jobs,'database',return_value=conn),\
             patch.object(manual,'dispatch') as dispatch:
            manual.expire()
        sql,params=cursor.execute.call_args.args
        self.assertIn('active_key=NULL',sql);self.assertIn('manual_expired',sql)
        self.assertEqual(params[-1],state.id);dispatch.assert_not_called()

    def test_web_dispatch_is_deduplicated_and_keeps_the_current_thread_model(self):
        cache={}
        def store(key,loader,*a,**kw):
            if key not in cache:cache[key]=loader()
            return cache[key]
        with patch.object(manual,'read_resource',side_effect=store),\
             patch.object(control,'settings',return_value=control.Settings(codex_thread='00000000-0000-4000-8000-000000000001')),\
             patch.object(manual,'committed_resource',side_effect=ResourceNotFound('fixture')),\
             patch.object(manual.shutil,'which',return_value='codex.exe'),\
             patch.object(manual.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(manual.dispatch('a'*32)['status'],'queued');manual.dispatch('a'*32)
        self.assertEqual(run.call_count,1)
        command=run.call_args.args[0]
        self.assertIn('--thread',command);self.assertIn('--resume',command);self.assertNotIn('--model',command)

    def test_web_rating_retry_requests_the_bound_conversation_again(self):
        from fastapi.testclient import TestClient
        from market_signal.api import app
        retry=job(id='b'*32)
        with patch.object(jobs,'retry',return_value=retry),patch.object(manual,'request_dispatch') as dispatch:
            response=TestClient(app).post('/v1/analysis-jobs/'+'a'*32+'/retry')
        self.assertEqual(response.status_code,202)
        dispatch.assert_called_once_with(retry.id)

    def test_latest_rating_keeps_all_providers_visible(self):
        connection=MagicMock();cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value=None
        with patch.object(ratings,'connect_from_env',return_value=connection):
            with self.assertRaises(LookupError):ratings.saved_rating('NVDA.US')
        self.assertEqual(cursor.execute.call_args.args[1][:2],['rating/%/book/%','rating/%/stock/NVDA.US/%'])
