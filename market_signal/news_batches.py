"""One bounded extraction transaction for both scheduled news and an explicit backlog."""
from datetime import datetime, timezone
import re

from pydantic import AwareDatetime, BaseModel

from . import event_store as store
from .event_models import Event
from .macro_commentary import load_agent
from .resource_store import read_resource, committed_resource, ResourceNotFound, ResourceUnavailable

VERSION='news-batch/1.0'

def event_fingerprint(event):
    return store.digest(event.model_dump(mode='json',exclude={'available_at','superseded_fact_ids'}))


def review_inputs(review,cutoff):
    from datetime import timedelta
    if not timedelta()<=cutoff-review.requested_at<=timedelta(hours=1):raise ValueError('公司事件复评已过时')
    def read(at):
        return [e for e in store.events(keys=review.events,subject=review.symbol,as_of=at,limit=len(review.events),current_only=True)
                if not e.superseded_fact_ids]
    original=read(review.requested_at)
    if {e.key:e.fact_ids for e in original}!=review.events:raise ResourceUnavailable('触发时的公司事件版本不对应')
    current=read(cutoff);adopted={e.key:e.fact_ids for e in current}
    if adopted.keys()!=review.events.keys():raise ResourceUnavailable('公司事件正在修订，待取得有效版本')
    return current,{**review.model_dump(mode='json'),'original_sha256':{e.key:event_fingerprint(e) for e in original},
                    'adopted':adopted,'adopted_sha256':{e.key:event_fingerprint(e) for e in current}}


class BatchReceipt(BaseModel):
    model: str
    completed_at: AwareDatetime
    facts: dict[int,str]
    resources: dict[str,int]
    calls: list[dict]
    bucket: str | None=None


class Budget(BaseModel):
    attempts: list[str]


def _candidates(versions,bindings):
    pinned=store.events(keys=set(bindings.values()),limit=30)
    known={e.key for e in pinned}
    others=[e for e in store.events(limit=200) if e.category!='macro' and e.key not in known and not e.archival_only and not e.superseded_fact_ids]
    def terms(text):
        s=re.sub(r'\W+','',text.casefold());return {s[i:i+2] for i in range(len(s)-1)}
    titles=[terms(v.fact.data.get('title','')) for v in versions]
    def relevance(event):
        title=terms(event.title)
        return max((len(title&t)/max(1,len(title|t)) for t in titles),default=0)
    return (pinned+sorted(others,key=relevance,reverse=True))[:30]


def process(*, bucket=None, ids=None, limit=12, engine=None):
    from .event_research import extract_news
    from .analysis_control import settings
    from .codex_experiment import bound_model, request_for
    if not 1<=limit<=12 or (bucket is None)==(ids is None):raise ValueError('需要一个调度时段或明确的待处理事实集合')
    codex=settings().mode=='codex'
    if ids is not None and not codex:raise ValueError('指定新闻积压只使用当前 Codex')
    with store.connect_from_env() as conn,conn.cursor() as cur:
        conn.autocommit(True)
        cur.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':news-extraction'),0)")
        if cur.fetchone()!=(1,):return {'status':'busy'}
        versions=store.pending_news(limit,ids)
        if not versions:return {'status':'empty'}
        archive=False
        if ids is not None:
            live={v.id for v in store.facts(keys=[v.fact.key for v in versions],limit=len(versions))}
            retired=[v for v in versions if v.id not in live]
            if retired:versions=retired;archive=True
        if bucket is not None:
            key='event-extraction-attempt:'+datetime.now(timezone.utc).date().isoformat()
            try:attempts=committed_resource(key,Budget)[2]['attempts']
            except ResourceNotFound:attempts=[]
            if bucket in attempts or len(attempts)>=24:return {'status':'budget'}
            read_resource(key,lambda:{'attempts':[*attempts,bucket]},Budget,0)
        agent=load_agent()
        if codex:agent=agent.model_copy(update={'model':engine or bound_model()})
        facts={v.id:v.sha256 for v in versions}
        key=VERSION+':'+store.digest([agent.model,facts]+(['archival'] if archive else []))
        def build():
            bindings,obsolete=({},set()) if archive else store.news_lineage(versions)
            candidates=[] if archive else _candidates(versions,bindings)
            calls=[]
            events=extract_news(versions,candidates,agent=agent,request=request_for(calls) if codex else None,
                                bindings=bindings,obsolete=obsolete)
            refs={}
            for event in events:
                if archive:
                    event.key=store.digest(['archival-news',event.fact_ids]);event.archival_only=True
                resource,revision,_=store.event_resource(event);refs[resource]=revision
            return BatchReceipt(model=agent.model,completed_at=datetime.now(timezone.utc),facts=facts,resources=refs,calls=calls,bucket=bucket).model_dump(mode='json')
        receipt=BatchReceipt.model_validate(read_resource(key,build,BatchReceipt,None))
        saved=[(k,r,Event.model_validate(committed_resource(k,Event,r)[2])) for k,r in receipt.resources.items()]
        if receipt.facts!=facts or {c.fact_id for _,_,e in saved for c in e.claims}!=set(facts):
            raise ResourceUnavailable('批次引用与冻结的新闻版本不一致')
        store.index_events(saved)
        cur.execute('SELECT DISTINCT fact_id,resource_revision FROM msr_v1_research_event WHERE resource_revision IN ('+
                    ','.join(['%s']*len(saved))+')',tuple(rev for _,rev,_ in saved))
        indexed=set(cur.fetchall())
        if not all((i,rev) in indexed for _,rev,e in saved for i in e.fact_ids):
            raise ResourceUnavailable('新闻入库后未读回完整引用')
        return {'status':'committed','model':receipt.model,'fact_ids':sorted(facts),'events':len(saved),
                'resource_key':key,'revision':committed_resource(key,BatchReceipt)[0],'completed_at':receipt.completed_at.isoformat()}
