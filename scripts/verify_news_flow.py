"""Exercise real news transactions with a controlled extraction in a disposable MySQL schema."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import json
import os
from unittest.mock import patch
from uuid import uuid4

from market_signal import codex_experiment, db_schema, event_research as research, event_store as store, news_batches
from market_signal.research_db import connect_from_env


def run():
    database='quant_news_test_'+uuid4().hex[:12];original=os.environ['MARKET_SIGNAL_DB_NAME']
    calls=[]
    def request(receipts):
        def extract(agent,prompt,packet,*args,**kwargs):
            facts=json.loads(packet)['facts'];calls.append([f['id'] for f in facts])
            row={'identity':'测试公司指引','category':'earnings','title':facts[0]['data']['title'],
                 'existing_key':facts[0]['prior'],'fact_ids':calls[-1],'information':'withdrawal' if '撤回' in facts[0]['data']['title'] else 'new_fact',
                 'horizon':'medium','claims':[{'fact_id':f['id'],'quote':f['data']['title'],'interpretation':'测试引文'} for f in facts],
                 'exposures':[],'uncertainties':['测试材料'],'falsifier':'后续更正'}
            return agent.model,json.dumps({'events':[row]},ensure_ascii=False)
        return extract
    def fact(symbol,title):
        return store.save_fact(research.article_fact({'id':'fixture-doc','source':'fixture','title':title},symbol,datetime.now(timezone.utc)))
    with connect_from_env() as admin:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE '+db_schema.quote(database)+' CHARACTER SET utf8mb4')
        try:
            os.environ['MARKET_SIGNAL_DB_NAME']=database
            with connect_from_env() as conn:db_schema.initialize(conn,['msr_v1_resource','msr_v1_research_fact','msr_v1_research_event'])
            with patch.object(codex_experiment,'request_for',side_effect=request):
                a=fact('NVDA.US','公司披露指引');b=fact('AAPL.US','公司披露指引')
                def take():return news_batches.process(ids=[a.id,b.id],engine='isolated-fixture')
                with patch.object(store,'index_events',side_effect=RuntimeError('fixture crash')):
                    try:take()
                    except RuntimeError as e:assert str(e)=='fixture crash'
                    else:raise AssertionError('expected interrupted index transaction')
                assert store.pending_news()==2 and len(calls)==1
                with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(lambda _:take(),range(6)))
                assert store.pending_news()==0 and len(calls)==1 and take()['status']=='empty'
                first=store.events()[0];cutoff=datetime.now(timezone.utc)
                assert set(first.fact_ids)=={a.id,b.id}
                correction=fact('NVDA.US','发行人撤回原指引')
                news_batches.process(ids=[correction.id],engine='isolated-fixture')
                new=store.events()[0]
                assert new.key==first.key and new.information=='withdrawal'
                assert set(new.fact_ids)=={b.id,correction.id} and new.claims[0].fact_id==correction.id
                assert store.events(keys=[first.key],as_of=cutoff)[0].fact_ids==first.fact_ids
                assert store.facts(ids=[a.id],latest=False)[0].sha256==a.sha256
                reprint=fact('TSLA.US','公司披露指引')
                news_batches.process(ids=[reprint.id],engine='isolated-fixture')
                assert store.events(keys=[first.key])[0].information=='withdrawal'
                supporting=next(e for e in store.events() if reprint.id in e.fact_ids)
                assert supporting.archival_only and supporting.related_event_key==first.key
                assert all(not e.archival_only for e in store.research_events(8))
            print(json.dumps({'isolated_database':True,'original_source_count':2,'grouped_events':1,
                'concurrent_recoveries':6,'model_calls_before_correction':1,'withdrawal_reused_event_key':True,
                'historical_read_preserved':True,'late_reprint_did_not_reopen_withdrawal':True,'current_sources':[b.id,correction.id]}))
        finally:
            os.environ['MARKET_SIGNAL_DB_NAME']=original
            with admin.cursor() as cur:cur.execute('DROP DATABASE '+db_schema.quote(database))


if __name__=='__main__':run()
