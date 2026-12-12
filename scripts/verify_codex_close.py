"""Exercise Codex dispatch and post-commit crash recovery in a disposable database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
import json
import os
import subprocess
import sys
from time import sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from market_signal import analysis_control,db_schema,macro_commentary,macro_factors,macro_regime
from market_signal import job_worker,manual_analysis as manual,ratings,rating_history,research_jobs as jobs
from market_signal import research_validation as validation,resource_store as store
from market_signal.research_db import connect_from_env


def submission(packet):
    return {'responses':[{'request_id':r['id'],'result':{'cards':[
        {'id':symbol,'grade':3,'reasons':['ISOLATED fixture: conflicting macro signals','ISOLATED fixture: neutral relative view'],
         'falsifier':'ISOLATED fixture: conditions change','macro_evidence_ids':['30771867','cross.BD.US10Y','mf.rates']}
        for symbol in r['packet']['targets']]}} for r in packet['requests']]}


def crash_after_commit(identity):
    assert os.environ['MARKET_SIGNAL_DB_NAME'].startswith('quant_codex_test_')
    packet=manual.read(identity)
    with patch.object(ratings,'scheduled_slot',return_value='close'),\
         patch.object(macro_factors,'latest',return_value={**packet['evidence']['macro_factors'],'stale':False}),\
         patch.object(macro_commentary.httpx,'post',side_effect=AssertionError('No paid API in an isolated test')),\
         patch.object(jobs,'complete_manual',side_effect=lambda *a:os._exit(23)):
        manual.submit(identity,submission(packet))
    raise AssertionError('Expected an actual process exit after result commit')


def run():
    if analysis_control.settings().mode!='codex':raise RuntimeError('Run this verifier in Codex mode')
    previous=os.environ['MARKET_SIGNAL_DB_NAME'];temporary='quant_codex_test_'+uuid4().hex[:12]
    report={'environment':'disposable MySQL; synthetic close window and evidence; no market or model API calls'}
    with connect_from_env() as admin:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE '+db_schema.quote(temporary)+' CHARACTER SET utf8mb4')
        try:
            os.environ['MARKET_SIGNAL_DB_NAME']=temporary
            with connect_from_env() as conn:db_schema.initialize(conn,['msr_v1_resource','msr_v1_analysis_job','msr_v1_analysis_worker'])
            rating_history.initialize()
            with ThreadPoolExecutor(max_workers=4) as pool:
                startup=list(pool.map(lambda _:jobs.enqueue(daily=True),range(6)))
            assert len({job.id for job in startup})==1 and startup[0].slot=='query'
            assert jobs.enqueue().id==startup[0].id
            assert jobs.market_day(datetime.now(timezone.utc))['job_id']==startup[0].id
            with connect_from_env() as conn,conn.cursor() as cur:
                cur.execute("UPDATE msr_v1_analysis_job SET status='failed',active_key=NULL,error_code='isolated_fixture',"
                    "finished_at=UTC_TIMESTAMP(6) WHERE job_id=%s",(startup[0].id,));conn.commit()
            assert jobs.enqueue(daily=True).id==startup[0].id
            with ThreadPoolExecutor(max_workers=4) as pool:
                manual_retries=list(pool.map(lambda _:jobs.enqueue(daily=True,retry_failed=True),range(6)))
            retry=manual_retries[0]
            assert len({j.id for j in manual_retries})==1 and retry.retry_of==startup[0].id
            assert jobs.get_job(startup[0].id).status=='failed'
            with connect_from_env() as conn,conn.cursor() as cur:
                cur.execute("UPDATE msr_v1_analysis_job SET status='failed',active_key=NULL,error_code='isolated_fixture',"
                    "finished_at=UTC_TIMESTAMP(6) WHERE job_id=%s",(retry.id,));conn.commit()
            report.update(concurrent_daily_retry_clicks=6,explicit_daily_retry_jobs=1)
            now=datetime.now(timezone.utc);through=validation.latest_closed()
            targets={ratings.MARKET:'ISOLATED market','NVDA.US':'ISOLATED issuer',
                     **{s:'ISOLATED sector' for s in ('XLE.US','XLK.US','XLF.US','XLY.US')}}
            evidence={'as_of':now.isoformat(),'source_session':str(through),'product_types':{'NVDA.US':'stock'},
                'prices':{('SPY.US' if s==ratings.MARKET else s):{'close':100,'return_1d':0,'return_20d':0,'return_63d':0,'drawdown_63d':0} for s in targets},
                'macro_assessment':{'revision_id':1,'as_of':now.isoformat(),'indicators':[{'code':'30771867','name':'ISOLATED core CPI','value':2.6}],
                    'financial_conditions':{'metrics':[{'id':'cross.BD.US10Y','symbol':'BD.US10Y','name':'ISOLATED 10Y','value':4.5}]}},
                'macro_factors':{'revision_id':2,'assessment_revision':1,'as_of':now.isoformat(),
                    'factors':[{'id':'mf.rates'}],'release_quality':[]},'macro_input_revisions':{'assessment':1,'factors':2},
                'universe':{'targets':targets,'basis':'ISOLATED synthetic fixture'}}
            limit=jobs.JobSettings(max_pending=1)
            pending_query=jobs.enqueue('KO.US',config=limit)
            with ThreadPoolExecutor(max_workers=4) as pool:admitted=list(pool.map(lambda _:jobs.enqueue(slot='close',config=limit),range(6)))
            assert len({j.id for j in admitted})==1
            state=admitted[0];claim=jobs.claim();assert claim.job.id==state.id and jobs.get_job(pending_query.id).status=='queued'
            real_read=manual.committed_resource
            def snapshot(key,*args,**kwargs):
                return (0,now,{}) if key==macro_regime.KEY else real_read(key,*args,**kwargs)
            with patch.object(ratings,'scheduled_slot',return_value='close'),\
                 patch.object(ratings,'prepare_evidence',return_value=(targets,evidence,{})),\
                 patch.object(manual,'committed_resource',side_effect=snapshot),\
                 patch.object(macro_commentary.httpx,'post',side_effect=AssertionError('No paid API')):
                revision,_,_=manual.prepare(claim.job)
            assert jobs.wait_manual(claim,manual.PREFIX+state.id,revision)
            state=jobs.get_job(state.id);packet=manual.read(state.id)
            assert state.status=='waiting_manual'
            delivered=[]
            def send(*args,**kwargs):
                delivered.append(args[0]);sleep(.03);return SimpleNamespace(returncode=0)
            with patch.object(ratings,'scheduled_slot',return_value='close'),\
                 patch.object(manual.shutil,'which',return_value='codex.exe'),\
                 patch.object(manual.subprocess,'run',side_effect=send):
                with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(lambda _:manual.reconcile(state,now),range(6)))
            assert len(delivered)==1
            first_id,original_packet=state.id,manual.read(state.id)
            with patch.object(ratings,'scheduled_slot',return_value='close'),\
                 patch.object(manual.shutil,'which',return_value='codex.exe'),\
                 patch.object(manual.subprocess,'run',side_effect=send),\
                 patch.object(ratings,'prepare_evidence',return_value=(targets,evidence,{})) as snapshots,\
                 patch.object(manual,'committed_resource',side_effect=snapshot):
                manual.reconcile(state,manual.stamp(packet['expires_at'])+timedelta(seconds=1))
                retry=jobs.claim();assert retry.job.retry_of==first_id
                job_worker.execute(retry);state=jobs.get_job(retry.job.id)
                assert state.result_key==manual.READY+state.id and state.result_revision is None
                manual.reconcile(state,now+timedelta(minutes=20))
                assert jobs.get_job(state.id).status=='waiting_manual';snapshots.assert_not_called()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    receipts=list(pool.map(lambda _:manual.accept(state.id),range(6)))
                snapshots.assert_called_once()
            assert len(delivered)==2
            packet=manual.read(state.id);dispatched=packet['dispatch']
            assert packet['created_at']>original_packet['created_at'] and dispatched['status']=='queued'
            assert manual.read(first_id)==original_packet and jobs.get_job(first_id).error_code=='manual_expired'
            assert len({r['accepted_at'] for r in receipts})==1 and all('evidence' not in r for r in receipts)
            assert len(packet['requests'])==2 and 'macro_factors' in receipts[0]['shared_evidence']
            for raw,part in zip(packet['requests'],receipts[0]['requests']):
                assert raw['id']==part['id'] and raw['packet']['evidence']=={**receipts[0]['shared_evidence'],**part['packet']['evidence']}
            child=subprocess.run([sys.executable,'-m','scripts.verify_codex_close','--crash',state.id],
                capture_output=True,text=True,encoding='utf8',timeout=45,env=os.environ.copy(),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            if child.returncode!=23:raise RuntimeError('Isolated child failed: '+child.stderr[-1800:])
            waiting=jobs.get_job(state.id);assert waiting.status=='waiting_manual'
            key=manual.publication_key(waiting);saved=store.committed_resource(key,ratings.Edition)
            # Pass an explicitly simulated later reconciliation time. Stored clocks remain real.
            later=manual.stamp(packet['expires_at'])+timedelta(seconds=1)
            with patch.object(ratings,'scheduled_slot',return_value='close'),\
                 patch.object(ratings,'infer',side_effect=AssertionError('Recovery must not infer again')),\
                 patch.object(manual.subprocess,'run',side_effect=AssertionError('Confirmed dispatch must not repeat')):
                manual.reconcile(waiting,later)
                assert jobs.get_job(state.id).status=='succeeded'
                # Include the race where the expiry record won before the process exited.
                with connect_from_env() as conn,conn.cursor() as cur:
                    cur.execute("UPDATE msr_v1_analysis_job SET status='failed',error_code='manual_expired',finished_at=UTC_TIMESTAMP(6) WHERE job_id=%s",(state.id,));conn.commit()
                manual.expire()
            restored=jobs.get_job(state.id)
            assert restored.status=='succeeded' and restored.result_revision==saved[0]
            assert store.committed_resource(key,ratings.Edition)==saved
            assert len(rating_history.day_records('NVDA.US',datetime.now(ratings.NY).date()).records)==1
            assert jobs.enqueue(slot='close').id==state.id
            assert manual.read(state.id)['dispatch']==dispatched
            assert jobs.enqueue(daily=True).id==state.id
            today=jobs.market_day(datetime.now(timezone.utc))
            assert today['job_id']==state.id and today['result_revision']==saved[0]
            assert today['rating_published_at'].isoformat()==ratings.Edition.model_validate(saved[2]).published_at.isoformat()
            # Expiry reconciliation is also serialized across worker processes.
            original=jobs.enqueue(slot='pre')
            with connect_from_env() as conn,conn.cursor() as cur:
                cur.execute('SELECT request_key FROM msr_v1_analysis_job WHERE job_id=%s',(original.id,))
                request_key=cur.fetchone()[0]
            with patch.object(ratings,'scheduled_slot',return_value='pre'):
                for expected in (2,3,3):
                    with connect_from_env() as conn,conn.cursor() as cur:
                        cur.execute("UPDATE msr_v1_analysis_job SET status='failed',active_key=NULL,error_code='manual_expired',"
                            "finished_at=UTC_TIMESTAMP(6) WHERE request_key=%s",(request_key,));conn.commit()
                        cur.execute('SELECT job_id FROM msr_v1_analysis_job WHERE request_key=%s ORDER BY create_time DESC LIMIT 1',(request_key,))
                        expired=jobs.get_job(cur.fetchone()[0])
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        list(pool.map(lambda _:manual.renew(expired,datetime.now(timezone.utc)),range(6)))
                    with connect_from_env() as conn,conn.cursor() as cur:
                        cur.execute('SELECT COUNT(*) FROM msr_v1_analysis_job WHERE request_key=%s',(request_key,))
                        actual=cur.fetchone()[0]
                        assert actual==expected,('Renewal bound',expected,actual)
            report.update(concurrent_close_requests=6,close_jobs=1,concurrent_dispatches=6,queue_messages=1,
                saturated_close_admitted_and_claimed_first=True,deferred_retry_snapshots=1,
                expired_packet_preserved=True,deferred_retry_waited_for_claim=True,concurrent_receipts=6,first_receipts=1,
                actual_process_exit=23,restored_result_revision=saved[0],result_and_history_unchanged=True,
                expired_index_recovered=True,confirmed_dispatch_reused_after_restart=True,
                concurrent_expiry_reconciliation=6,maximum_handoff_jobs=3,
                concurrent_startup_requests=6,startup_query_jobs=1,manual_request_reuses_pending_startup=True,
                failed_daily_request_preserved=True,saved_current_day_result_reused=True,publication_time_matches_history=True)
        finally:
            os.environ['MARKET_SIGNAL_DB_NAME']=previous
            with admin.cursor() as cur:cur.execute('DROP DATABASE '+db_schema.quote(temporary))
    destination=ratings.ROOT/'data/runs'/str(datetime.now(ZoneInfo('Asia/Shanghai')).date())/'codex-close-flow/isolated-codex.json'
    destination.parent.mkdir(parents=True,exist_ok=True)
    destination.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--crash':crash_after_commit(sys.argv[2])
    else:run()
