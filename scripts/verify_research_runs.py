"""End-to-end QA in an empty, randomly named database. Network model calls are opt-in."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import json
import os
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from market_signal import analysis_control, db_schema
from market_signal.research_db import connect_from_env


def run(live_deepseek=False):
    # The override is scoped to the verifier process. Never rewrite the operator's analysis mode.
    mode='deepseek' if live_deepseek else 'codex'
    local=analysis_control.Settings(mode=mode)
    with patch.object(analysis_control,'settings',return_value=local):
        from market_signal import ratings, research_runs, job_worker, research_jobs as jobs, research_scores
        from market_signal.api import app
        from market_signal import price_quality, research_v4
        from market_signal.resource_store import read_resource
        from market_signal.macro_commentary import capture_calls
        import httpx
        assert analysis_control.version()==ratings.VERSION and research_runs.settings().mode==mode
        pin,board=research_v4.checked_board()
        assert 'KO.US' in board.checks and 'XLP.US' in board.checks
        previous=os.environ['MARKET_SIGNAL_DB_NAME']
        temporary='quant_v4_verify_'+uuid4().hex[:12]
        report={'source_revision':pin,'mode':mode,'through':str(board.through),'http_statuses':[]}
        with connect_from_env() as admin:
            with admin.cursor() as cur:cur.execute('CREATE DATABASE '+db_schema.quote(temporary)+' CHARACTER SET utf8mb4')
            try:
                os.environ['MARKET_SIGNAL_DB_NAME']=temporary
                with connect_from_env() as conn:
                    db_schema.initialize(conn,['msr_v1_resource','msr_v1_analysis_job','msr_v1_analysis_worker'])
                read_resource(price_quality.PREFIX+str(board.through),lambda:board.model_dump(mode='json'),price_quality.Board,None)
                client=TestClient(app)
                q=dict(operation='strength',symbol='KO.US',through=str(board.through))
                packet=client.post('/v1/research/prepare',json=q).json()
                assert packet['status']=='awaiting_model'
                path='/v1/research/runs?expected_id='
                assert client.post(path+'a'*64,json=q).status_code==409
                def submit(_):
                    r=client.post(path+packet['request_id'],json=q)
                    assert r.status_code==202,r.status_code
                    return r.json()['id']
                with ThreadPoolExecutor(max_workers=3) as pool:
                    ids=list(pool.map(submit,range(6)))
                assert len(set(ids))==1
                report['concurrent_requests']=len(ids)
                job=ids[0]
                claim=jobs.claim()
                assert claim.job.id==job
                original=httpx.post
                def transport(*args,**kwargs):
                    if not live_deepseek:raise AssertionError('unexpected provider call')
                    response=original(*args,**kwargs)
                    report['http_statuses'].append(response.status_code)
                    return response
                with patch.object(httpx,'post',side_effect=transport),capture_calls() as calls:
                    job_worker.execute(claim)
                    report['model_calls']=len(calls)
                status=jobs.get_job(job)
                report['after_worker']=status.status
                if status.status in ('failed','retry_wait'):
                    report.update(error_code=status.error_code,error_message=status.error_message)
                    print(json.dumps(report,ensure_ascii=False))
                    raise RuntimeError('Model job failed')
                if mode=='codex':
                    assert status.status=='waiting_manual'
                    route='/v1/research/manual-analysis/'+job
                    p=client.post(route+'/claim')
                    assert p.status_code==200,p.status_code
                    req=p.json()['requests'][0]
                    assert req['id']==packet['request_id']
                    answer=dict(interpretation='分别查看大盘与同行的相对表现，不能只看一个基准。',
                                alternative='行业集中度可能改变结论。',falsifier='改用剔除本股的同行组合后复核。',
                                evidence_ids=['stock_minus_spy_pp','stock_minus_peer_pp'])
                    def send(r):
                        return client.post(route,json={'responses':[{'request_id':req['id'],'result':r}]})
                    assert send({**answer,'evidence_ids':['stock_pct','invented']}).status_code==409
                    assert send({**answer,'grade':5}).status_code==409
                    assert jobs.get_job(job).status=='waiting_manual'
                    # Simulate failure between a committed result and completing the job lease.
                    with patch.object(jobs,'complete_manual',side_effect=jobs.ResourceUnavailable('模拟中断')):
                        assert send(answer).status_code==503
                    from market_signal.manual_analysis import reconcile
                    reconcile(jobs.get_job(job),datetime.now(timezone.utc))
                    assert jobs.get_job(job).status=='succeeded'
                    assert send(answer).status_code==200
                    assert send({**answer,'interpretation':'另一份答案不得覆盖已完成的研判记录。'}).status_code==409
                    report['crash_recovery']=True
                result=client.get('/v1/analysis-jobs/'+job+'/result')
                assert result.status_code==200,result.status_code
                saved=result.json()
                assert saved['packet']==packet and saved['provider']==mode
                assert submit(1)==job
                with connect_from_env() as conn,conn.cursor() as cur:
                    cur.execute("SELECT count(*) FROM msr_v1_resource WHERE resource_key LIKE 'rating/%'")
                    assert cur.fetchone()[0]==0
                report.update(status='passed',engine=saved['engine'],judgment=saved['judgment'],
                              result_hash=saved['response_sha256'],production_publications=0)
                print(json.dumps(report,ensure_ascii=False))
            finally:
                os.environ['MARKET_SIGNAL_DB_NAME']=previous
                assert temporary!=previous and temporary.startswith('quant_v4_verify_')
                with admin.cursor() as cur:cur.execute('DROP DATABASE '+db_schema.quote(temporary))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--live-deepseek',action='store_true',help='Send the small public KO comparison to the configured API')
    args=parser.parse_args()
    if 'MARKET_SIGNAL_DB_PASSWORD' not in os.environ:
        from work.local_research_runtime import configure
        configure()
    run(args.live_deepseek)
