"""Run an imported public observation through the standalone backend without a Codex session."""
import argparse
import json
import os
from pathlib import Path
from uuid import uuid4


def run(file, live):
    os.environ['MARKET_SIGNAL_ANALYSIS_MODE']='deepseek'
    from fastapi.testclient import TestClient
    from unittest.mock import patch
    from market_signal import db_schema, job_worker, research_jobs, market_evidence
    from market_signal.api import app
    from market_signal.research_db import connect_from_env
    from market_signal.macro_commentary import capture_calls
    payload=market_evidence.Upload.model_validate_json(file.read_bytes())
    original=os.environ['MARKET_SIGNAL_DB_NAME']
    temporary='quant_independent_web_'+uuid4().hex[:12]
    with connect_from_env() as admin:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE '+db_schema.quote(temporary)+' CHARACTER SET utf8mb4')
        try:
            os.environ['MARKET_SIGNAL_DB_NAME']=temporary
            with connect_from_env() as conn:
                db_schema.initialize(conn,['msr_v1_resource','msr_v1_analysis_job','msr_v1_analysis_worker'])
            client=TestClient(app)
            with patch('market_signal.context_provider.LongbridgeProvider._read',side_effect=AssertionError('unexpected CLI call')),\
                 patch('market_signal.manual_analysis.dispatch',side_effect=AssertionError('unexpected Codex dispatch')):
                path='/v1/research/analyze'
                r=client.post(path,json={'external':payload.model_dump(mode='json')})
                assert r.status_code==200 and r.json()['job'] is None
                packet=r.json()['packet']
                query=packet['question']
                row=client.get('/v1/market-data/snapshots/'+str(query['data_revision'])).json()
                assert client.post('/v1/research/prepare',json=query).json()==packet
                data=market_evidence.Evidence.model_validate(row['data'])
                assert packet['facts']['observations']==market_evidence.model_facts(data)
                request={'question':query,'action':'run','expected_id':packet['request_id']}
                assert client.post(path,json={**request,'expected_id':'0'*64}).status_code==409
                res=client.post(path,json=request)
                assert res.status_code==202 and res.json()['packet']==packet
                job=res.json()['job']
                assert job['id']==client.post(path,json=request).json()['job']['id']
                assert job['task']['provider']=='deepseek'
                handle=research_jobs.claim()
                assert handle.job.id==job['id']
                with capture_calls() as calls:
                    if live:
                        job_worker.execute(handle)
                    else:
                        fixture=dict(interpretation='按原始时点保留股票和期权数据。',alternative='来源的不同会造成差异。',
                                     falsifier='价格变化后再次复核。',evidence_ids=['observations','limitations'])
                        with patch('market_signal.research_runs.chat_json',return_value=('test',json.dumps(fixture))):
                            job_worker.execute(handle)
                saved=client.get('/v1/analysis-jobs/'+job['id']+'/result')
                assert saved.status_code==200, research_jobs.get_job(job['id']).error_code
                result=saved.json()
                assert result['packet']==packet and not result['probability_up']
                print(json.dumps(dict(status='verified',observation_hash=market_evidence.sha256(
                    market_evidence._serialize(packet['facts']['observations']).encode()).hexdigest(),
                    model=result['engine'],live_calls=len(calls),model_result=result['judgment'],
                    endpoint=path,duplicate_reused=True,external_publishing=False,simulation='isolated_web_test'),ensure_ascii=False))
        finally:
            os.environ['MARKET_SIGNAL_DB_NAME']=original
            assert temporary!=original and temporary.startswith('quant_independent_web_')
            with admin.cursor() as cur:cur.execute('DROP DATABASE '+db_schema.quote(temporary))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('input',type=Path)
    parser.add_argument('--live-deepseek',action='store_true',help='Send the supplied public data to the configured model')
    args=parser.parse_args()
    os.environ['MARKET_SIGNAL_ANALYSIS_MODE']='deepseek'
    if 'MARKET_SIGNAL_DB_PASSWORD' not in os.environ:
        from work.local_research_runtime import configure
        configure()
    run(args.input,args.live_deepseek)
