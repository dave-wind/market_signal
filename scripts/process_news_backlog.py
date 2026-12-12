"""Process only the exact fact versions in a captured cohort, resumably."""
import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import sleep

from market_signal import event_store, news_batches
from market_signal.codex_experiment import bound_model
from market_signal.event_models import Event
from market_signal.resource_store import committed_resource,ResourceUnavailable


def verify(hashes):
    versions={v.id:v for v in event_store.facts(ids=list(hashes),latest=False,limit=len(hashes))}
    if {i:v.sha256 for i,v in versions.items()}!=hashes:raise ValueError('原始文稿摘要不一致')
    batches=[];used=Counter();keys=set();types=Counter();turns=set();archived=[];quotes=0;merges=0
    with event_store.connect_from_env() as conn,conn.cursor() as cur:
        cur.execute("SELECT id,payload_sha256,payload_json FROM msr_v1_resource WHERE resource_key LIKE %s ORDER BY id",(news_batches.VERSION+':%',))
        for revision,fingerprint,raw in cur.fetchall():
            if sha256(raw.encode()).hexdigest()!=fingerprint:raise ValueError('新闻批次摘要不一致')
            receipt=news_batches.BatchReceipt.model_validate_json(raw)
            matched=set(receipt.facts)&hashes.keys()
            if not matched:continue
            if any(receipt.facts[i]!=hashes[i] for i in matched):raise ValueError('新闻批次引用错误的来源版本')
            if not receipt.calls or any(q.get('provider')!='openai' or not q.get('ephemeral') or q['model']!=receipt.model for q in receipt.calls):
                raise ValueError('该批缺少真实 Codex 回执')
            turns.update(q['turn_id'] for q in receipt.calls)
            covered=set()
            for key,rid in receipt.resources.items():
                _,_,raw_event=committed_resource(key,Event,rid)
                ev=Event.model_validate(raw_event)
                if ev.model!=receipt.model or ev.extracted_at>receipt.completed_at:raise ValueError('提取时间或引擎不一致')
                cur.execute('SELECT DISTINCT fact_id FROM msr_v1_research_event WHERE resource_revision=%s',(rid,))
                refs={i for (i,) in cur.fetchall()}
                if refs!=set(ev.fact_ids):raise ValueError('事件与索引不一致')
                for c in ev.claims:
                    if c.fact_id not in matched:continue
                    fact=versions[c.fact_id]
                    if (c.fact_id not in refs or fact.available_at>ev.extracted_at or
                        c.quote not in '\n'.join(str(fact.fact.data.get(k) or '') for k in ('title','body'))):
                        raise ValueError('源文引文或真实可用时间不一致')
                    covered.add(c.fact_id);quotes+=1
                if ev.archival_only:archived.extend(sorted(matched&refs))
                keys.add(ev.key);types[ev.information]+=1;merges+=int(len(refs)>1)
            if matched!=covered:raise ValueError('批次缺少逐篇来源')
            used.update(covered);batches.append(revision)
    if set(used)!=hashes.keys() or any(v!=1 for v in used.values()):raise ValueError('队列仍有遗漏或重复提取')
    return {'verified_facts':len(used),'batch_revisions':batches,'codex_turns':len(turns),'distinct_event_keys':len(keys),
            'matched_quotes':quotes,'multi_source_event_versions':merges,'information':dict(types),'archival_only':archived}


def run():
    parser=argparse.ArgumentParser()
    parser.add_argument('cohort',type=Path)
    parser.add_argument('--max-batches',type=int)
    parser.add_argument('--verify-only',action='store_true')
    options=parser.parse_args()
    hashes={int(k):v for k,v in json.loads(options.cohort.read_text(encoding='utf-8'))['facts'].items()}
    if options.verify_only:
        print(json.dumps(verify(hashes),ensure_ascii=False));return
    versions=event_store.facts(ids=list(hashes),latest=False,limit=len(hashes))
    if not hashes or {v.id:v.sha256 for v in versions}!=hashes:raise ValueError('原始清单与存档内容不符')
    if event_store.pending_news(ids=list(hashes))==0:
        print(json.dumps({'status':'reused','remaining':0,'cohort':len(hashes)}));return
    engine=bound_model();size=12;completed=0
    while not options.max_batches or completed<options.max_batches:
        try:row=news_batches.process(ids=list(hashes),limit=size,engine=engine)
        except ResourceUnavailable as exc:
            print(json.dumps({'failed_batch_size':size,'issue':str(exc)},ensure_ascii=False),flush=True)
            if size==1:raise
            size=max(1,size//2);continue
        if row['status']=='busy':sleep(3);continue
        if row['status']=='empty':break
        completed+=1
        print(json.dumps({**row,'remaining':event_store.pending_news(ids=list(hashes))},ensure_ascii=False),flush=True)
        size=min(12,size*2)


if __name__=='__main__':run()
