"""Disposable queue, replayed public input, simulated inference and a local Feishu sink. No network requests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
from threading import Event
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
            # Synthetic grade in the disposable database only. Yesterday 2, delivered 4, now 3.
            ratings=digest.briefing_ratings
            sector=next(r for r in panel.rows if r.group=='sector')
            sector.current=ratings.Mark(revision=44,grade=4,available_at=now)
            sample=reference.snapshot.model_copy(update={'period':'mid','cutoff':now,'triggers':[],'rating_changes':panel})
            answer=reference.analysis.model_copy(update={'urgent':False})
            # A synthetic slot, never inserted into the operator's DB. The actual wall clock is untouched.
            with patch.object(news,'due',return_value=('mid',now,now+timedelta(minutes=10))),\
                 patch.object(feishu,'_phase_ended',return_value=False),\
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
                assert clock.enqueue(job.task.model_copy(update={'engine':'test-changed'})).id==job.id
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
                # A second revision can exist for a manual makeup. Give it a real queue row
                # and a replayed result, without making a second inference request.
                task=job.task.model_copy(update={'bucket':'manual-makeup:'+job.task.bucket})
                makeup=clock.enqueue(task)
                assert makeup.id!=job.id
                second=jobs.claim()
                assert second.job.id==makeup.id
                key=digest.OUTPUT+digest.identity(task)
                copy=digest.read(pin)[1].model_copy(update={'key':key})
                digest.read_resource(key,lambda:copy.model_dump(mode='json'),digest.Report,None)
                another=digest.committed_resource(key,digest.Report)[0]
                assert jobs.succeed(second,key,another)
                # Bury both before the first outbox sweep. Recent jobs are a UI page only.
                for i in range(15):
                    clock.enqueue(job.task.model_copy(update={'period':'manual' if i%2 else 'alert',
                                                               'bucket':f'noise-{i}','push':False}))
                assert not {j.id for j in clock.recent()} & {job.id,makeup.id}
                current=datetime.now(timezone.utc)
                # Hold the first transport call open while a manual makeup requests the same slot.
                entered,release=Event(),Event()
                def slow_sink(*args):
                    entered.set()
                    assert release.wait(10)
                    return 'sent','ok'
                sink.side_effect=slow_sink
                with ThreadPoolExecutor(max_workers=2) as workers:
                    automatic=workers.submit(clock.reconcile,cfg,current)
                    try:
                        assert entered.wait(10)
                        concurrent=workers.submit(feishu.push,another)
                    finally:
                        release.set()
                    automatic.result()
                    assert concurrent.result()['detail']=='slot_already_sent'
                sink.side_effect=None
                clock.reconcile(cfg,current+timedelta(seconds=15))
                assert sink.call_count==1
                assert feishu.receipt(another).detail=='slot_already_sent'
                with ThreadPoolExecutor(max_workers=3) as workers:
                    packets=list(workers.map(lambda _:feishu.push(pin),range(6)))
                    duplicates=list(workers.map(lambda _:feishu.push(another),range(3)))
                assert all(p['status']=='blocked' for p in duplicates)
                assert len(set(p['at'] for p in packets))==1 and packets[0]['status']=='sent'
                assert api.call_count==sink.call_count==1
                assert sink.call_args.args[1]==payload
                assert feishu.receipt(pin).attempt==1
                cutoff=datetime.now(timezone.utc)
                assert ratings._last_delivery('mid',cutoff) is None
                assert ratings._last_delivery('late',now) is None
                current_mark=ratings.Mark(revision=45,grade=3,available_at=cutoff)
                close_mark=ratings.Mark(revision=43,grade=2,available_at=now)
                with patch.object(ratings.watchlist,'list_followed',return_value=[]),\
                     patch.object(ratings,'history',return_value=[]),\
                     patch.object(ratings,'_marks',side_effect=[{sector.symbol:current_mark},{sector.symbol:close_mark}]):
                    changes=ratings.freeze('late',cutoff,{sector.symbol:{'name':sector.name}})
                assert changes.baseline==f'{news.LABELS["mid"]} #{pin}'
                assert changes.rows[0].previous==sector.current and changes.rows[0].delta==-1
                assert sink.call_count==api.call_count==1
                print(json.dumps({'status':'passed','reference':rid,'admissions':6,'model_calls':api.call_count,
                    'intervening_jobs':15,'rating_delta':changes.rows[0].delta,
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
