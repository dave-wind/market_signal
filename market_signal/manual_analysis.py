"""Freeze live rating evidence for the current Codex conversation and validate its return."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import ratings, research_jobs as jobs, rating_history
from .analysis_control import require_codex
from .event_research import release_identity, release_fingerprint, stamp
from .resource_store import read_resource, committed_resource, ResourceNotFound, ResourceUnavailable

PREFIX='codex-handoff/1.0:'
READY='codex-claim/1.0:'
log=logging.getLogger('market_signal.manual')


class Handoff(BaseModel):
    id: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    model_version: str
    targets: dict[str,str]
    evidence: dict
    previous: dict
    requests: list[dict]
    shared_evidence: dict = Field(default_factory=dict)
    # Older handoffs must reconstruct the exact original prompt and request IDs.
    plain_language: bool = False


def pack_requests(requests):
    """Factor only identical top-level evidence, without changing a request's signed content."""
    if len(requests)<2:
        return {}, requests
    evidence=[r['packet']['evidence'] for r in requests]
    shared={}
    for k,v in evidence[0].items():
        if all(k in e and e[k]==v for e in evidence[1:]):
            encoded=json.dumps(v,sort_keys=True)
            if all(json.dumps(e[k],sort_keys=True)==encoded for e in evidence[1:]):shared[k]=v
    parts=[{**r,'packet':{**r['packet'],'evidence':{k:v for k,v in e.items() if k not in shared}}}
           for r,e in zip(requests,evidence)]
    return shared,parts


class Response(BaseModel):
    model_config=ConfigDict(extra='forbid')
    request_id: str = Field(pattern=r'^[a-f0-9]{64}$')
    result: dict


class Submission(BaseModel):
    model_config=ConfigDict(extra='forbid')
    responses: list[Response] = Field(min_length=1,max_length=32)


class Dispatch(BaseModel):
    status: str
    at: AwareDatetime
    detail: str = ''
    attempts: int = Field(default=1,ge=1,le=3)


def request_dispatch(job_id):
    from .analysis_control import settings
    if settings().mode!='codex':return
    read_resource(PREFIX+'requested:'+job_id,lambda:Dispatch(status='requested',at=datetime.now(timezone.utc)).model_dump(mode='json'),Dispatch,None)


def dispatch_cli():
    cli=shutil.which('codex')
    local=os.environ.get('LOCALAPPDATA')
    if cli or os.name!='nt' or not local:return cli
    bins=Path(local)/'OpenAI'/'Codex'/'bin'
    return max((p for p in bins.glob('*/codex.exe') if p.is_file()),
        key=lambda p:p.stat().st_mtime,default=None)


def dispatch(job_id):
    from .analysis_control import settings
    def send():
        try:attempts=committed_resource(PREFIX+'dispatch:'+job_id,Dispatch)[2].get('attempts',1)+1
        except ResourceNotFound:attempts=1
        def outcome(status,detail):
            return Dispatch(status=status,at=datetime.now(timezone.utc),detail=detail,attempts=attempts).model_dump(mode='json')
        config=settings()
        cli=dispatch_cli()
        if not config.codex_thread or not cli:
            return outcome('unavailable','当前 Codex 会话尚未接通，等待重试；原资料保留。')
        url='http://127.0.0.1:8767/v1/research/manual-analysis/'+job_id
        message=(f'Codex 研判接管请求，任务 {job_id}。先 GET http://127.0.0.1:8767/v1/analysis-jobs/{job_id} 核对状态。'
            f'已成功则复用。若为 waiting_manual，请 POST {url}/claim 记录真实接管时间并取得冻结包。'
            '每批输入的 evidence 为 shared_evidence 与该批 packet.evidence 的合并，按各自 prompt 和契约研判。'
            f'在 expires_at 前用 POST {url} 提交 {{responses:[{{request_id,result}}]}}。'
            '只使用本任务的冻结资料，保留真实时间与引用，不调用 DeepSeek，不操作金融账户。')
        try:
            from .analysis_control import vendor_environment
            result=subprocess.run([cli,'queue','--thread',str(config.codex_thread),'--message',message,'--resume'],env=vendor_environment(),
                cwd=ratings.ROOT,capture_output=True,text=True,encoding='utf8',errors='replace',timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            if result.returncode:
                return outcome('unavailable','当前 Codex 会话未能自动接通，等待重试；可在该会话按任务编号接管。')
            return outcome('queued','接管请求已加入当前 Codex 会话；等待模型执行，不代表评级完成。')
        except (OSError,subprocess.TimeoutExpired):
            return outcome('uncertain','会话接通状态待核对，将按任务编号有限重试；重复结果会去重。')
    return read_resource(PREFIX+'dispatch:'+job_id,send,Dispatch,None,valid_until=lambda row:
        None if row['status']=='queued' or row.get('attempts',1)>=3 else stamp(row['at'])+timedelta(minutes=1))


def read(job_id,*,compact=False):
    result=dict(committed_resource(PREFIX+job_id,Handoff)[2])
    shared=result.pop('shared_evidence',{})
    if compact:
        if not shared:shared,result['requests']=pack_requests(result['requests'])
        result['shared_evidence']=shared
        result.pop('evidence',None)
        result.pop('previous',None)
    elif shared:
        result['requests']=[{**r,'packet':{**r['packet'],'evidence':{**shared,**r['packet']['evidence']}}}
                            for r in result['requests']]
    try:result['dispatch']=committed_resource(PREFIX+'dispatch:'+job_id,Dispatch)[2]
    except ResourceNotFound:pass
    return result


def accept(job_id):
    """First explicit receipt. Opening a historical packet never changes its clocks."""
    require_codex()
    job=jobs.get_job(job_id)
    if job.status!='waiting_manual' or not supported(job):
        raise ValueError('该任务当前不接受接管。')
    now=datetime.now(timezone.utc)
    if job.slot!='query' and (now.astimezone(ratings.NY).date()!=job.request_day or ratings.scheduled_slot(now)!=job.slot):
        raise ValueError('接管窗口已过期。')
    try:result=read(job_id,compact=True)
    except ResourceNotFound:
        if job.result_key!=READY+job.id:raise
        result=None
    if result and now>=stamp(result['expires_at']):raise ValueError('冻结资料已过期。')
    receipt=read_resource(PREFIX+'accepted:'+job_id,lambda:Dispatch(status='accepted',at=now).model_dump(mode='json'),Dispatch,None)
    if job.result_key==READY+job_id:
        revision,_,_=prepare(job)
        with jobs.database() as conn,conn.cursor() as cur:
            cur.execute("UPDATE msr_v1_analysis_job SET result_key=%s,result_revision=%s,update_time=UTC_TIMESTAMP(6) "
                "WHERE job_id=%s AND status='waiting_manual' AND result_key=%s",(PREFIX+job_id,revision,job_id,READY+job_id))
            conn.commit()
        if result is None:result=read(job_id,compact=True)
    return {**result,'accepted_at':receipt['at']}


def supported(job):
    if isinstance(getattr(job,'task',None),jobs.RunTask):
        from .research_v4 import VERSION
        return job.model_version==VERSION and job.task.provider=='codex'
    return job.model_version==ratings.VERSION


def prepare(job,progress=None):
    require_codex()
    if job.model_version!=ratings.VERSION or (job.task and job.task.kind not in ('macro-review','news-review')):
        raise ValueError('该任务不是当前版本的实时评级接管任务。')
    def build():
        from .macro_regime import KEY, Regime
        from .macro_commentary import load_agent
        now=datetime.now(timezone.utc)
        if job.slot!='query' and (now.astimezone(ratings.NY).date()!=job.request_day or ratings.scheduled_slot(now)!=job.slot):
            raise ValueError('正式版次窗口已结束，请提交当前按需研判，不补造历史评级。')
        snapshot=committed_resource(KEY,Regime)[2]
        targets,evidence,previous=ratings.prepare_evidence(snapshot,job.symbol if job.scope=='stock' else None,
            slot=job.slot,review=job.task,progress=progress)
        targets=dict(sorted(targets.items()))  # Preserve batch identity after canonical JSON storage.
        created=datetime.now(timezone.utc)
        if job.slot!='query' and (created.astimezone(ratings.NY).date()!=job.request_day or ratings.scheduled_slot(created)!=job.slot):
            raise ValueError('采集期间正式窗口已结束。')
        shared,requests=pack_requests(ratings.infer(targets,evidence,job.slot,previous=previous,
            agent=load_agent(),export=True,plain_language=True))
        return Handoff(id=job.id,created_at=created,expires_at=created+timedelta(minutes=15),model_version=job.model_version,
            targets=targets,evidence=evidence,previous=previous,shared_evidence=shared,requests=requests,
            plain_language=True).model_dump(mode='json')
    read_resource(PREFIX+job.id,build,Handoff,None)
    return committed_resource(PREFIX+job.id,Handoff)


def check_window(job,handoff,now):
    if now>handoff.expires_at:raise ValueError('接管资料已过期，请重新研判以获取最新证据。')
    if job.slot!='query' and (now.astimezone(ratings.NY).date()!=job.request_day or ratings.scheduled_slot(now)!=job.slot):
        raise ValueError('正式版次窗口已结束，结果未入库；可另行提交按需研判。')
    from .macro_factors import latest, policy_marker
    current=latest()
    if current['stale']:raise ResourceUnavailable('宏观采集正在刷新，请稍后提交接管结果。')
    frozen=handoff.evidence.get('macro_factors') or {}
    marks={release_identity(r):release_fingerprint(r) for r in frozen.get('release_quality',[]) if r.get('actual') is not None}
    for row in current.get('release_quality',[]):
        if row.get('actual') is not None and stamp(row['available_at'])>handoff.created_at and marks.get(release_identity(row))!=release_fingerprint(row):
            raise ValueError('接管期间出现新的经济发布或修订，请重新研判。')
    if policy_marker(current)!=policy_marker(frozen):raise ValueError('接管期间政策预期发生明显变化，请重新研判。')
    cause=handoff.evidence.get('news_review')
    if cause:
        from .event_store import events
        from .news_batches import event_fingerprint
        current_events=[e for e in events(keys=cause['events'],as_of=now,current_only=True,limit=len(cause['events'])) if not e.superseded_fact_ids]
        if ({e.key:e.fact_ids for e in current_events}!=cause['adopted'] or
            {e.key:event_fingerprint(e) for e in current_events}!=cause['adopted_sha256']):
            raise ValueError('接管期间公司事件已有更正，请重新冻结依据。')


def publication_key(job):
    return ratings.publication_key(job.slot,job.symbol if job.scope=='stock' else None,job.request_day,
        job.id if job.slot=='query' else None,model_version=job.model_version)


def recover(job,handoff):
    """Repair the history/job index from a committed result, without another model call."""
    if isinstance(getattr(job,'task',None),jobs.RunTask):
        from .research_runs import recover as recover_run
        return recover_run(job,handoff)
    key=publication_key(job)
    try:revision,_,raw=committed_resource(key,ratings.Edition)
    except ResourceNotFound:return False
    book=ratings.Edition.model_validate(raw)
    origin=book.evidence.get('analysis',{})
    if (job.slot!='query' and job.status=='failed' and job.error_code=='manual_expired' and
            origin.get('handoff_id') and origin['handoff_id']!=job.id):
        # A later retry can own the one official edition. The expired attempt keeps its outcome.
        return False
    original={k:v for k,v in book.evidence.items() if k not in ('analysis','inference')}
    expected={k:v for k,v in handoff.evidence.items() if k!='news'}
    if (origin.get('handoff_id')!=job.id or origin.get('mode')!='codex' or
        book.model_version!=job.model_version or book.slot!=job.slot or original!=expected or
        {c.id for c in book.cards}!=set(handoff.targets) or len(book.cards)!=len(handoff.targets) or
        not handoff.created_at<=book.published_at<=handoff.expires_at or
        (job.slot!='query' and (book.published_at.astimezone(ratings.NY).date()!=job.request_day or
                               ratings.scheduled_slot(book.published_at)!=job.slot))):
        raise ResourceUnavailable('已保存评级与接管任务的时间、输入或标的不对应，未自动认领。')
    rating_history.archive_revision(revision)
    jobs.complete_manual(job.id,key,revision)
    return True


def submit(job_id,submission):
    require_codex()
    submission=Submission.model_validate(submission)
    handoff=Handoff.model_validate(read(job_id))
    job=jobs.get_job(job_id)
    if isinstance(getattr(job,'task',None),jobs.RunTask):
        from .research_runs import submit_manual
        return submit_manual(job,handoff,submission)
    if job.model_version!=handoff.model_version or handoff.model_version!=ratings.VERSION:
        raise ValueError('接管资料与当前评级模型版本不符。')
    supplied={r.request_id:r.result for r in submission.responses}
    if len(supplied)!=len(submission.responses) or set(supplied)!={r['id'] for r in handoff.requests}:
        raise ValueError('接管批次必须完整且不能重复、遗漏或增加。')
    signature=sha256(json.dumps(supplied,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    symbol=job.symbol if job.scope=='stock' else None
    key=publication_key(job)
    try:existing=committed_resource(key,ratings.Edition)
    except ResourceNotFound:existing=None
    if not existing:
        if job.status!='waiting_manual':raise ValueError('该任务尚未准备好手动接管。')
        def build():
            from .macro_commentary import load_agent
            now=datetime.now(timezone.utc)
            check_window(job,handoff,now)
            expected=ratings.infer(handoff.targets,handoff.evidence,job.slot,previous=handoff.previous,
                agent=load_agent(),export=True,plain_language=handoff.plain_language)
            if expected!=handoff.requests:raise ValueError('接管契约已更新，请重新准备资料。')
            by_packet={json.dumps(r['packet'],ensure_ascii=False,sort_keys=True):supplied[r['id']] for r in handoff.requests}
            def response(agent,instructions,packet,max_tokens,**kwargs):
                canonical=json.dumps(json.loads(packet),ensure_ascii=False,sort_keys=True)
                if canonical not in by_packet:raise ValueError('返回结果与冻结输入不对应。')
                return 'codex-current',json.dumps(by_packet[canonical],ensure_ascii=False)
            book=ratings.infer(handoff.targets,handoff.evidence,job.slot,previous=handoff.previous,
                agent=load_agent(),request=response,plain_language=handoff.plain_language)
            check_window(job,handoff,datetime.now(timezone.utc))
            book['evidence']['analysis']={'mode':'codex','handoff_id':job_id,'prepared_at':handoff.created_at.isoformat(),
                'response_sha256':signature,'method':'current-conversation-manual'}
            return book
        read_resource(key,build,ratings.Edition,None)
        existing=committed_resource(key,ratings.Edition)
    # Recheck after acquiring the resource lock: a concurrent submit may have won.
    provenance=existing[2]['evidence'].get('analysis',{})
    if provenance.get('handoff_id')!=job_id or provenance.get('response_sha256')!=signature:
        raise ValueError('该任务已保存其他结果，原评级不允许覆盖。')
    revision=existing[0]
    rating_history.archive_revision(revision)
    jobs.complete_manual(job_id,key,revision)
    return ratings.saved_rating(symbol,revision).model_dump(mode='json')


def expire():
    """Reconcile committed results, dispatch due work, then release expired handoffs."""
    for job in jobs.manual_pending():
        try:reconcile(job,datetime.now(timezone.utc))
        except (ResourceUnavailable,ValueError,LookupError) as error:
            log.error('Manual reconciliation failed job=%s type=%s',job.id,type(error).__name__)


def renew(job,now):
    """Retry timed-out scheduled work with fresh evidence inside its original live window."""
    from .analysis_control import settings
    config=settings()
    if (config.mode!='codex' or not config.codex_thread or job.model_version!=ratings.VERSION or
        now.astimezone(ratings.NY).date()!=job.request_day):return
    if job.slot=='query' and (not job.task or job.task.kind not in ('macro-review','news-review')):return
    if job.task and job.task.kind=='news-review' and now-job.task.requested_at>=timedelta(hours=1):return
    if job.slot!='query' and ratings.scheduled_slot(now)!=job.slot:return
    with jobs.database() as conn,conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':codex-handoff-renew'),1)")
        if cur.fetchone()[0]!=1:return
        cur.execute('SELECT COUNT(*) FROM msr_v1_analysis_job WHERE request_key='
            '(SELECT request_key FROM msr_v1_analysis_job WHERE job_id=%s)',(job.id,))
        if cur.fetchone()[0]>=3:return
        return jobs.retry(job.id)


def reconcile(job,now):
    from .analysis_control import settings
    try:handoff=Handoff.model_validate(read(job.id))
    except ResourceNotFound:handoff=None
    if handoff and recover(job,handoff):return
    if job.status!='waiting_manual':
        if job.error_code=='manual_expired':return renew(job,now)
        return
    awaiting_claim=not handoff and job.slot=='close' and job.result_key==READY+job.id
    deadline=handoff.expires_at if handoff else job.updated_at+timedelta(minutes=15)
    expired=(not awaiting_claim and now>=deadline) or (job.slot!='query' and
        (now.astimezone(ratings.NY).date()!=job.request_day or ratings.scheduled_slot(now)!=job.slot))
    changed=settings().mode!='codex' or not supported(job)
    if not expired and not changed:
        if not handoff and not awaiting_claim:return
        if job.slot=='query' and (not job.task or job.task.kind not in ('macro-review','news-review')):
            try:committed_resource(PREFIX+'requested:'+job.id,Dispatch)
            except ResourceNotFound:return
            if isinstance(job.task,jobs.RunTask):
                try:committed_resource(PREFIX+'accepted:'+job.id,Dispatch)
                except ResourceNotFound:pass
                else:return
        sent=dispatch(job.id)
        message=sent['detail']+('（派发已达三次上限，请在当前会话接管）' if sent['status']!='queued' and sent['attempts']>=3 else '')
        with jobs.database() as conn,conn.cursor() as cur:
            cur.execute("UPDATE msr_v1_analysis_job SET message=%s,update_time=UTC_TIMESTAMP(6) "
                "WHERE job_id=%s AND status='waiting_manual' AND message<>%s",(message,job.id,message))
            conn.commit()
        return
    with jobs.database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET status='failed',stage='failed',active_key=NULL,"
            "error_code='manual_expired',error_message=%s,message=%s,finished_at=UTC_TIMESTAMP(6),update_time=UTC_TIMESTAMP(6) "
            "WHERE job_id=%s AND status='waiting_manual'",
            ('分析模式或模型版本已切换，原接管资料保留。' if changed else '接管资料或正式版窗口已过期，请提交当前研判。',
             '接管未完成，原资料保留',job.id))
        conn.commit()
    if not changed:renew(job,now)
