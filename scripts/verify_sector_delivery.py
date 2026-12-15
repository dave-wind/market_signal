"""Disposable queue, replayed public input, simulated inference and a local Feishu sink. No network requests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
import json,os
from unittest.mock import patch
from uuid import uuid4

from market_signal import db_schema,job_worker,research_jobs as jobs,sector_schedule as clock
from market_signal import sector_news as news,sector_digest as digest,feishu_push as feishu
from market_signal.research_db import connect_from_env


def run():
    from fastapi.testclient import TestClient
    from market_signal.api import app
    previous=os.environ['MARKET_SIGNAL_DB_NAME']
    rid,reference=digest.read()
    panel=digest.briefing_ratings.freeze('mid',datetime.now(timezone.utc),reference.snapshot.industries)
    assert panel.rows and not panel.gaps
    temporary='quant_sector_verify_'+uuid4().hex[:14]
    configured=feishu.Bot(webhook_url='https://open.feishu.cn/open-apis/bot/v2/hook/'+'x'*36)
    with connect_from_env() as admin:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE '+db_schema.quote(temporary)+' CHARACTER SET utf8mb4')
        try:
            os.environ['MARKET_SIGNAL_DB_NAME']=temporary
            with connect_from_env() as db:db_schema.initialize(db,['msr_v1_resource','msr_v1_analysis_job','msr_v1_analysis_worker'])
            cfg=news.settings()
            now=datetime.now(timezone.utc)
            sample=reference.snapshot.model_copy(update={'period':'mid','cutoff':now,'triggers':[],'rating_changes':panel})
            answer=reference.analysis.model_copy(update={'urgent':False})
            # A synthetic slot, never inserted into the operator's DB. The actual wall clock is untouched.
            with patch.object(news,'due',return_value=('mid',now,now+timedelta(minutes=10))),\
                 patch.object(digest,'freeze',return_value=sample),\
                 patch.object(digest,'deepseek_json',return_value=('test-sink',answer.model_dump_json())) as api,\
                 patch.object(feishu,'local_bot',return_value=(configured,'ready')),\
                 patch.object(feishu,'transmit',return_value=('sent','ok')) as sink:
                with ThreadPoolExecutor(max_workers=3) as workers:
                    ids=list(workers.map(lambda _:clock.admit_time(cfg,now).id,range(6)))
                assert len(set(ids))==1
                claim=jobs.claim()
                assert claim and claim.job.id==ids[0]
                job_worker.execute(claim)
                job=jobs.get_job(ids[0])
                assert job.status=='succeeded',job.error_code
                assert clock.admit_time(cfg,now).id==job.id
                assert jobs.claim() is None
                client=TestClient(app)
                assert client.get('/v1/analysis-jobs/'+job.id+'/result').status_code==200
                pin=job.result_revision
                preview=client.post('/v1/research/feishu/push',json={'dry_run':True,'revision':pin})
                assert preview.status_code==200 and sink.call_count==0
                payload=preview.json()['payload']
                elements=payload['card']['elements']
                charts=[e for e in elements if e['tag']=='chart']
                assert panel.trend is not None and len(charts)<=2
                assert not any(e['tag'] in ('table','img') for e in elements)
                assert '行业板块' in str(elements) and '关注股' in str(elements)
                assert len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())<feishu.MAX_BYTES
                assert 'rating_changes' not in json.loads(api.call_args.args[2])
                current=datetime.now(timezone.utc)
                clock.reconcile(cfg,current)
                clock.reconcile(cfg,current+timedelta(seconds=15))
                assert sink.call_count==1
                with ThreadPoolExecutor(max_workers=3) as workers:
                    packets=list(workers.map(lambda _:feishu.push(pin),range(6)))
                assert len(set(p['at'] for p in packets))==1 and packets[0]['status']=='sent'
                assert api.call_count==sink.call_count==1
                assert sink.call_args.args[1]==payload
                assert feishu.receipt(pin).attempt==1
                print(json.dumps({'status':'passed','reference':rid,'admissions':6,'model_calls':api.call_count,
                    'automatic_passes':2,'duplicate_pushes':len(packets),'sink_deliveries':sink.call_count,
                    'rating_charts':len(charts),'external_requests':0,'original_db_untouched':True}))
        finally:
            os.environ['MARKET_SIGNAL_DB_NAME']=previous
            assert temporary!=previous and temporary.startswith('quant_sector_verify_')
            with admin.cursor() as cur:cur.execute('DROP DATABASE '+db_schema.quote(temporary))


if __name__=='__main__':
    if 'MARKET_SIGNAL_DB_PASSWORD' not in os.environ:
        from work.local_research_runtime import configure
        configure()
    run()
