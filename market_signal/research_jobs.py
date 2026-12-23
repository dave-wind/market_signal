"""Durable, leased research jobs. All SQL transactions are short; no AI runs here."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from pymysql import MySQLError
from pymysql.cursors import DictCursor

from . import ratings
from .market_context import NY, ROOT
from .research_db import connect_from_env
from .resource_store import ResourceUnavailable, committed_resource
from .sentiment import normalize_us_symbol
from .rating_replay import ReplayRequest
from .rating_backfill import Task as BackfillTask, VERSION as BACKFILL_VERSION
from .validation_models import ValidationRequest, ValidationBoard
from .event_models import ResearchTask, EventBoard, NewsReview
from .annual_review import AnnualRequest, AnnualBoard
from .storage_archive import ArchiveRequest, ArchiveReport
from .macro_factors import ReviewRequest
from .research_v4 import Task as RunTask
from .sector_news import BriefTask

Task = Annotated[BackfillTask | ReplayRequest | ValidationRequest | ResearchTask | AnnualRequest | ArchiveRequest | ReviewRequest | NewsReview | RunTask | BriefTask, Field(discriminator='kind')]

ACTIVE = ('queued', 'running', 'retry_wait', 'waiting_manual')
TERMINAL = ('succeeded', 'failed')
JobStatus = Literal['queued', 'running', 'retry_wait', 'waiting_manual', 'succeeded', 'failed']
Stage = Literal['queued', 'snapshot', 'identity', 'prices', 'company', 'macro', 'ai', 'validation', 'persist', 'done', 'failed', 'retry_wait']


class JobSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    max_workers: int = Field(default=1, ge=1, le=4)
    poll_seconds: int = Field(default=1, ge=1, le=10)
    heartbeat_seconds: int = Field(default=5, ge=1, le=15)
    lease_seconds: int = Field(default=45, ge=15, le=120)
    timeout_seconds: int = Field(default=600, ge=60, le=1800)
    retry_delay_seconds: int = Field(default=10, ge=1, le=300)
    max_attempts: int = Field(default=3, ge=1, le=5)
    max_pending: int = Field(default=32, ge=1, le=100)
    replay_timeout_seconds: int = Field(default=1800, ge=600, le=3600)

    @model_validator(mode='after')
    def lease_covers_heartbeat(self):
        if self.lease_seconds < self.heartbeat_seconds * 3:
            raise ValueError('Lease must cover at least three heartbeats')
        return self


def settings():
    return JobSettings.model_validate_json((ROOT/'config/research_jobs.json').read_bytes())


class Job(BaseModel):
    id: str
    scope: Literal['market', 'stock']
    symbol: str
    slot: ratings.Slot
    request_day: date
    model_version: str
    status: JobStatus
    stage: Stage
    progress: int = Field(ge=0, le=100)
    message: str
    attempt: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    next_attempt_at: AwareDatetime
    result_key: str | None
    result_revision: int | None
    error_code: str | None
    error_message: str | None
    retry_of: str | None
    task: Task | None = None

    @model_validator(mode='after')
    def complete_result(self):
        if self.status == 'succeeded' and (self.progress != 100 or self.result_key is None or self.result_revision is None):
            raise ValueError('Completed job must point to a committed result')
        return self


class Claim(BaseModel):
    job: Job
    token: str


class WorkerPulse(BaseModel):
    heartbeat_at: AwareDatetime
    active_jobs: int


class JobBoard(BaseModel):
    worker: WorkerPulse | None
    worker_online: bool
    jobs: list[Job]
    analysis: dict | None = None


class JobLeaseLost(RuntimeError):
    pass


class JobNotReady(RuntimeError):
    pass


class JobWindowExpired(ValueError):
    pass


@contextmanager
def database():
    try:
        with connect_from_env() as conn:
            yield conn
    except (MySQLError, OSError, ValueError) as exc:
        raise ResourceUnavailable('研判任务数据库暂不可用。') from exc


def _job(row):
    values={key: row.get({'id':'job_id','created_at':'create_time','updated_at':'update_time','task':'task_json'}.get(key,key)) for key in Job.model_fields}
    if values['task'] is not None:values['task']=TypeAdapter(Task).validate_json(values['task'])
    for key,value in values.items():
        if isinstance(value,datetime) and value.tzinfo is None:
            values[key]=value.replace(tzinfo=timezone.utc)
    return Job.model_validate(values)


def initialize():
    from . import db_schema
    with database() as conn:
        return db_schema.initialize(conn,['msr_v1_analysis_job','msr_v1_analysis_worker'])


def enqueue(symbol=None,slot='query',*,retry_of=None,config=None,daily=False,retry_failed=False):
    target=normalize_us_symbol(symbol) if symbol else ratings.MARKET
    slot=TypeAdapter(ratings.Slot).validate_python(slot)
    day=datetime.now(NY).date()
    request_key=sha256(f'{ratings.VERSION}:{target}:{slot}:{day}'.encode()).hexdigest()
    return _admit(target,slot,ratings.VERSION,request_key,retry_of=retry_of,config=config,daily=daily,retry_failed=retry_failed)


def _market_day(cursor,now):
    day=now.astimezone(NY).date()
    start=datetime.combine(day,datetime.min.time(),NY).astimezone(timezone.utc).replace(tzinfo=None)
    cutoff=now.astimezone(timezone.utc).replace(tzinfo=None)
    cursor.execute("SELECT j.*,p.published_at AS rating_published_at FROM msr_v1_analysis_job j "
        "LEFT JOIN msr_v1_rating_publication p ON p.resource_revision=j.result_revision "
        "WHERE j.symbol=%s AND j.model_version=%s "
        "AND (j.task_json IS NULL OR JSON_UNQUOTE(JSON_EXTRACT(j.task_json,'$.kind'))='macro-review') "
        "AND ((j.status='succeeded' AND p.eligible=1 AND p.published_at BETWEEN %s AND %s AND p.available_at<=%s) "
        "OR (j.status<>'succeeded' AND j.request_day=%s)) "
        "ORDER BY CASE WHEN j.status='succeeded' THEN 0 WHEN j.status='failed' THEN 2 ELSE 1 END,"
        "COALESCE(p.available_at,j.create_time) DESC,j.job_id DESC LIMIT 1",
        (ratings.MARKET,ratings.VERSION,start,cutoff,cutoff,day))
    return cursor.fetchone()


def market_day(now):
    """Read today's completed or pending whole-market research without admitting work."""
    with database() as conn,conn.cursor(DictCursor) as cursor:
        row=_market_day(cursor,now)
    if row and row['rating_published_at'] is not None:
        row['rating_published_at']=row['rating_published_at'].replace(tzinfo=timezone.utc)
    return row


def enqueue_replay(spec,*,retry_of=None,config=None):
    from . import rating_replay
    spec=rating_replay.request(spec.symbol,spec.days,spec.end)
    key=sha256(rating_replay.resource_key(spec).encode()).hexdigest()
    return _admit(spec.symbol,'query',rating_replay.VERSION,key,task=spec,retry_of=retry_of,config=config)


def enqueue_macro(request, *, retry_of=None):
    request=ReviewRequest.model_validate(request)
    return _admit(ratings.MARKET, 'query', ratings.VERSION,
        sha256(('macro:'+request.signature).encode()).hexdigest(),task=request,retry_of=retry_of,deduplicate=True)


def enqueue_news(request,*,retry_of=None):
    from .event_store import digest
    request=NewsReview.model_validate(request);target=normalize_us_symbol(request.symbol)
    elapsed=datetime.now(timezone.utc)-request.requested_at
    if not timedelta()<=elapsed<=timedelta(hours=1):raise JobWindowExpired('公司事件复评窗口已结束。')
    key=digest(['news',ratings.VERSION,target,request.events])
    return _admit(target,'query',ratings.VERSION,key,task=request,retry_of=retry_of,deduplicate=True)


def enqueue_validation(through=None,*,retry_of=None,config=None,spec=None):
    from . import research_validation as validation
    from .research_stability import delivered_closes
    plan=validation.saved_plan(spec) if spec else validation.register_plan()
    closed=validation.latest_closed()
    request=spec or ValidationRequest(through=through or closed,model_version=plan.model_version,
                                      protocol_version=plan.settings.protocol_version)
    if request.through>closed or not ratings.calendar().is_session(request.through):
        raise ValueError('不能验证尚未完成的交易日')
    if spec is None:
        request.close_revision=delivered_closes(request.through,request.through).get(request.through)
    key=sha256(validation.resource_key(request,plan).encode()).hexdigest()
    return _admit(ratings.MARKET,'query',validation.VERSION,key,task=request,retry_of=retry_of,config=config)


def enqueue_research(spec, *, retry_of=None, config=None):
    from . import event_research, research_validation
    spec=ResearchTask.model_validate(spec)
    if spec.through>research_validation.latest_closed():
        raise ValueError('研究截止日必须已完成收盘')
    if spec.kind in ('event-study','minute-coverage','turning-points'):
        from . import minute_coverage, turning_monitor
        module={'event-study':event_research,'minute-coverage':minute_coverage,'turning-points':turning_monitor}[spec.kind]
        version=module.VERSION
        key=module.resource_key(spec)
    else:
        from . import model_experiments
        experiment=model_experiments.plan(spec.experiment_id)
        entry=model_experiments.check_plan(experiment)
        if experiment.runner=='codex-isolated':
            spec=spec.model_copy(update={'bucket':str(entry)+'T00:00'})
        version=model_experiments.VERSION
        key=model_experiments.resource_key(spec)
    return _admit(ratings.MARKET,'query',version,sha256(key.encode()).hexdigest(),task=spec,retry_of=retry_of,config=config)


def enqueue_maintenance(spec,*,retry_of=None,config=None):
    from . import annual_review,storage_archive,research_validation
    if spec.through>research_validation.latest_closed():raise ValueError('截止日必须已结束')
    module=annual_review if isinstance(spec,AnnualRequest) else storage_archive
    return _admit(ratings.MARKET,'query',module.VERSION,sha256(module.resource_key(spec).encode()).hexdigest(),
                  task=spec,retry_of=retry_of,config=config)


def _admit(target,slot,version,request_key,*,task=None,retry_of=None,config=None,deduplicate=False,daily=False,retry_failed=False):
    config=config or settings()
    day=datetime.now(NY).date()
    with database() as conn,conn.cursor(DictCursor) as cur:
        # Serialize the small admission transaction, not the research computation.
        cur.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':research-job-admission'),1) AS acquired")
        if cur.fetchone()['acquired'] != 1:
            raise ResourceUnavailable('任务提交繁忙，请稍后重试。')
        if isinstance(task,BriefTask) and task.period in ('pre','mid','late','close','weekly') and not task.makeup_for:
            # Re-reading configuration or changing the engine must not enqueue a second edition.
            cur.execute("SELECT * FROM msr_v1_analysis_job WHERE symbol=%s AND model_version=%s "
                        "AND request_day=%s AND status<>'failed' "
                        "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='sector-brief' "
                        "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.period'))=%s "
                        "ORDER BY (status='succeeded') DESC,create_time LIMIT 1",
                        (target,version,task.day,task.period))
            existing=cur.fetchone()
            if existing:return _job(existing)
        if daily:
            if target!=ratings.MARKET or slot!='query' or task is not None:
                raise ValueError('日内补研仅支持当前市场整批研判。')
            covered=_market_day(cur,datetime.now(timezone.utc))
            if covered and covered['status']!='failed':return _job(covered)
        if isinstance(task,ArchiveRequest):
            # A manual recent archive and an automatic cold archive can describe
            # overlapping IDs with different cutoffs. Only one may own that range.
            cur.execute("SELECT * FROM msr_v1_analysis_job WHERE status IN ('queued','running','retry_wait') "
                "AND model_version=%s AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='archive' "
                "AND CAST(JSON_EXTRACT(task_json,'$.after') AS UNSIGNED)<%s "
                "AND CAST(JSON_EXTRACT(task_json,'$.until') AS UNSIGNED)>%s ORDER BY create_time LIMIT 1",
                (version,task.until,task.after))
            overlapping=cur.fetchone()
            if overlapping:return _job(overlapping)
        cur.execute('SELECT * FROM msr_v1_analysis_job WHERE active_key=%s', (request_key,))
        found=cur.fetchone()
        if not found and (slot != 'query' or task is not None or deduplicate or daily):
            cur.execute('SELECT * FROM msr_v1_analysis_job WHERE request_key=%s ORDER BY create_time DESC LIMIT 1',(request_key,))
            found=cur.fetchone()
            if found and found['status']=='failed' and daily and retry_failed:
                retry_of,found=found['job_id'],None
            if found and found['status']=='failed' and retry_of==found['job_id']:found=None
            if found and found['status']=='failed' and isinstance(task,ValidationRequest) and task.close_revision:
                if _job(found).task.close_revision != task.close_revision:found=None
            if found and isinstance(task,ValidationRequest) and found['status']=='succeeded':
                from . import research_validation as validation
                report=ValidationBoard.model_validate(committed_resource(found['result_key'],ValidationBoard,found['result_revision'])[2])
                if task.close_revision and report.paper_closes.get(task.through)!=task.close_revision:
                    found=None
                elif validation.quality_changed(report) or validation.falsifier_changed(report):
                    found=None
                elif validation.refresh_due(report):
                    cur.execute('SELECT COUNT(*) AS total FROM msr_v1_analysis_job WHERE request_key=%s',(request_key,))
                    if cur.fetchone()['total']<validation.MAX_DAILY_CAPTURES:found=None
        if found:return _job(found)
        # A prolonged Codex outage must not fill the real-time queue with waiting replays.
        historical=isinstance(task,BackfillTask)
        lane='model_version=%s' if historical else 'model_version<>%s'
        cur.execute("SELECT COUNT(*) AS total FROM msr_v1_analysis_job WHERE "+lane+
                    " AND status IN ('queued','running','retry_wait','waiting_manual')",(BACKFILL_VERSION,))
        pending=cur.fetchone()['total']
        close_reserve=int(slot=='close' and target==ratings.MARKET and task is None)
        if historical and task.automatic and pending>=min(config.max_pending,3):
            return None  # Leave remaining frozen slots discoverable on the next tick.
        if pending >= config.max_pending+close_reserve:
            raise ResourceUnavailable('研判队列已满，请等待现有任务完成。')
        job_id=uuid4().hex
        cur.execute("INSERT INTO msr_v1_analysis_job (job_id,request_key,active_key,scope,symbol,slot,request_day,model_version,"
                    "status,stage,progress,message,max_attempts,create_time,update_time,next_attempt_at,retry_of,task_json) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued','queued',0,'已保存任务，等待执行器',%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),%s,%s)",
                    (job_id,request_key,request_key,'market' if target==ratings.MARKET else 'stock',target,slot,day,version,config.max_attempts,retry_of,task.model_dump_json() if task else None))
        cur.execute('SELECT * FROM msr_v1_analysis_job WHERE job_id=%s',(job_id,))
        result=_job(cur.fetchone());conn.commit();return result


def get_job(job_id):
    with database() as conn,conn.cursor(DictCursor) as cur:
        cur.execute('SELECT * FROM msr_v1_analysis_job WHERE job_id=%s',(job_id,))
        row=cur.fetchone()
        if not row:raise LookupError(job_id)
        return _job(row)


def manual_pending():
    """Include recently expired handoffs whose result may have committed before a crash."""
    with database() as conn,conn.cursor(DictCursor) as cur:
        cur.execute("SELECT j.* FROM msr_v1_analysis_job j WHERE status='waiting_manual' OR "
                    "(status='failed' AND error_code='manual_expired' AND finished_at>=UTC_TIMESTAMP(6)-INTERVAL 1 DAY "
                    "AND (slot='query' OR NOT EXISTS (SELECT 1 FROM msr_v1_analysis_job done JOIN msr_v1_resource r "
                    "ON r.id=done.result_revision AND r.resource_key=done.result_key WHERE done.request_key=j.request_key "
                    "AND done.status='succeeded' AND JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.evidence.analysis.handoff_id'))=done.job_id))) "
                    "ORDER BY (status='waiting_manual') DESC,(slot='close') DESC,create_time DESC LIMIT 100")
        return [_job(row) for row in cur.fetchall()]


def result_job(revision):
    """The completed publisher of an immutable rating revision, without scanning the job board."""
    with database() as conn,conn.cursor(DictCursor) as cur:
        cur.execute("SELECT * FROM msr_v1_analysis_job WHERE result_revision=%s AND status='succeeded' ORDER BY finished_at DESC LIMIT 1",(revision,))
        row=cur.fetchone()
        return _job(row) if row else None


def board(limit=20,symbol=None):
    with database() as conn,conn.cursor(DictCursor) as cur:
        cur.execute('SELECT * FROM msr_v1_analysis_job '+('WHERE symbol=%s ' if symbol else '')+
                    "ORDER BY CASE WHEN status IN ('queued','running','retry_wait','waiting_manual') THEN 0 ELSE 1 END,create_time DESC LIMIT %s", (symbol,limit) if symbol else (limit,))
        jobs=[_job(row) for row in cur.fetchall()]
        cur.execute('SELECT heartbeat_at,active_jobs FROM msr_v1_analysis_worker WHERE stop_requested=0 ORDER BY heartbeat_at DESC LIMIT 1')
        row=cur.fetchone()
        pulse=WorkerPulse(heartbeat_at=row['heartbeat_at'].replace(tzinfo=timezone.utc),active_jobs=row['active_jobs']) if row else None
    online=bool(pulse and 0 <= (datetime.now(timezone.utc)-pulse.heartbeat_at).total_seconds() <= settings().heartbeat_seconds*3)
    from .analysis_control import status as analysis_status
    return JobBoard(worker=pulse,worker_online=online,jobs=jobs,analysis=analysis_status())


def claim(config=None,*,backfill=None):
    config=config or settings()
    with database() as conn,conn.cursor(DictCursor) as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET status='failed',stage='failed',active_key=NULL,owner_token=NULL,"
                    "finished_at=UTC_TIMESTAMP(6),update_time=UTC_TIMESTAMP(6),error_code='worker_lost',"
                    "error_message='执行器中断且已达到自动尝试上限，可手动重试',message='执行中断，等待人工重试' "
                    "WHERE status='running' AND lease_until<UTC_TIMESTAMP(6) AND attempt>=max_attempts")
        lane = "" if backfill is None else ("model_version=%s AND " if backfill else "model_version<>%s AND ")
        cur.execute("SELECT * FROM msr_v1_analysis_job WHERE "+lane+"attempt<max_attempts AND "
                    "((status IN ('queued','retry_wait') AND next_attempt_at<=UTC_TIMESTAMP(6)) OR "
                    "(status='running' AND lease_until<UTC_TIMESTAMP(6))) "
                    "ORDER BY CASE WHEN slot='close' THEN 0 WHEN slot='pre' THEN 1 "
                    "WHEN JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='sector-brief' "
                    "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.period'))='alert' THEN 2 ELSE 3 END,"
                    "create_time LIMIT 1 FOR UPDATE SKIP LOCKED", (BACKFILL_VERSION,) if lane else ())
        row=cur.fetchone()
        if not row:conn.commit();return None
        token=uuid4().hex
        # An automatic replay needs one recoverable lease even after a long outage.
        # Normal jobs keep their fixed limits. Permanent replay errors still fail immediately.
        reserve=0
        if row['model_version']==BACKFILL_VERSION and _job(row).task.automatic:
            reserve=row['attempt']+2
        cur.execute("UPDATE msr_v1_analysis_job SET status='running',stage='snapshot',progress=5,message='正在读取宏观观测',"
                    "attempt=attempt+1,max_attempts=GREATEST(max_attempts,%s),owner_token=%s,lease_until=TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)),"
                    "started_at=COALESCE(started_at,UTC_TIMESTAMP(6)),update_time=UTC_TIMESTAMP(6) WHERE job_id=%s",(reserve,token,config.lease_seconds,row['job_id']))
        cur.execute('SELECT * FROM msr_v1_analysis_job WHERE job_id=%s',(row['job_id'],))
        claimed=Claim(job=_job(cur.fetchone()),token=token);conn.commit();return claimed


def touch(claimed,*,config=None):
    config=config or settings()
    with database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET lease_until=TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)) "
                    "WHERE job_id=%s AND owner_token=%s AND status='running' AND lease_until>UTC_TIMESTAMP(6)",
                    (config.lease_seconds,claimed.job.id,claimed.token))
        valid=cur.rowcount==1;conn.commit();return valid


def progress(claimed,stage,percent,message):
    if stage not in Stage.__args__ or not 0 <= percent <= 100:raise ValueError('Invalid job stage')
    with database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET stage=%s,progress=%s,message=%s,update_time=UTC_TIMESTAMP(6) "
                    "WHERE job_id=%s AND owner_token=%s AND status='running' AND lease_until>UTC_TIMESTAMP(6)",
                    (stage,percent,message[:500],claimed.job.id,claimed.token))
        if cur.rowcount!=1:raise JobLeaseLost()
        conn.commit()


def succeed(claimed,key,revision):
    with database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET status='succeeded',stage='done',progress=100,message='研判结果已保存',"
                    "result_key=%s,result_revision=%s,error_code=NULL,error_message=NULL,active_key=NULL,owner_token=NULL,"
                    "lease_until=NULL,finished_at=UTC_TIMESTAMP(6),update_time=UTC_TIMESTAMP(6) "
                    "WHERE job_id=%s AND owner_token=%s AND status='running' AND lease_until>UTC_TIMESTAMP(6)",
                    (key,revision,claimed.job.id,claimed.token))
        valid=cur.rowcount==1;conn.commit();return valid


def wait_manual(claimed,key=None,revision=None):
    with database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET status='waiting_manual',stage='ai',message='等待当前 Codex 手动接管',"
                    "owner_token=NULL,lease_until=NULL,error_code=NULL,error_message=NULL,result_key=%s,result_revision=%s,update_time=UTC_TIMESTAMP(6) "
                    "WHERE job_id=%s AND owner_token=%s AND status='running' AND lease_until>UTC_TIMESTAMP(6)",
                    (key,revision,claimed.job.id,claimed.token))
        valid=cur.rowcount==1;conn.commit();return valid


def complete_manual(job_id,key,revision):
    with database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET status='succeeded',stage='done',progress=100,message='Codex 分析已校验入库',"
                    "result_key=%s,result_revision=%s,error_code=NULL,error_message=NULL,active_key=NULL,"
                    "finished_at=UTC_TIMESTAMP(6),update_time=UTC_TIMESTAMP(6) WHERE job_id=%s AND (status='waiting_manual' OR (status='failed' AND error_code='manual_expired'))",
                    (key,revision,job_id))
        valid=cur.rowcount==1;conn.commit()
    if not valid:
        current=get_job(job_id)
        if current.status!='succeeded' or current.result_revision!=revision:
            raise ResourceUnavailable('接管任务状态已改变，未替换其他结果。')


def fail(claimed,code,message,*,retryable=False,config=None):
    config=config or settings()
    job=claimed.job
    limit=job.max_attempts
    delay=config.retry_delay_seconds*max(1,job.attempt)
    if isinstance(job.task, BackfillTask):
        delay=60*max(1,job.attempt)
        if job.task.automatic:
            intervals=(1,2,5,10,15)
            delay=60*intervals[min(len(intervals),max(1,job.attempt))-1]
            if code not in ('backfill_offline','backfill_pending','deadline_exceeded','worker_shutdown',
                            'worker_exit','worker_start_failed','source_unavailable'):
                limit=config.max_attempts
    if isinstance(job.task,BriefTask) and retryable:
        if (job.task.period!='manual' and code=='source_unavailable'
                and any(s in message for s in ('ConnectError','ConnectTimeout','PoolTimeout','HTTP 429','等待刷新'))):
            # Only extend retries for failures before inference or a definite rate limit.
            delay=(60,120,300,600)[min(3,max(0,job.attempt-1))]
            limit=max(limit,job.attempt+1)
        if datetime.now(timezone.utc)+timedelta(seconds=delay)>=job.task.deadline:
            retryable=False
    retry=retryable and job.attempt<limit
    status='retry_wait' if retry else 'failed'
    with database() as conn,conn.cursor() as cur:
        cur.execute("UPDATE msr_v1_analysis_job SET status=%s,stage=%s,message=%s,error_code=%s,error_message=%s,owner_token=NULL,"
                    "active_key=CASE WHEN %s THEN active_key ELSE NULL END,lease_until=NULL,"
                    "next_attempt_at=TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)),"
                    "finished_at=CASE WHEN %s THEN NULL ELSE UTC_TIMESTAMP(6) END,update_time=UTC_TIMESTAMP(6),"
                    "max_attempts=GREATEST(max_attempts,%s) "
                    "WHERE job_id=%s AND owner_token=%s AND status='running' AND lease_until>UTC_TIMESTAMP(6)",
                    (status,status,'暂时失败，等待自动重试' if retry else '研判未完成，可查看原因并重试',code,message[:500],retry,delay,retry,limit if retry else 0,claimed.job.id,claimed.token))
        changed=cur.rowcount==1;conn.commit();return changed


def pulse(worker_id,active):
    with database() as conn,conn.cursor() as cur:
        cur.execute('INSERT INTO msr_v1_analysis_worker (worker_id,heartbeat_at,active_jobs) VALUES (%s,UTC_TIMESTAMP(6),%s) '
                    'ON DUPLICATE KEY UPDATE heartbeat_at=UTC_TIMESTAMP(6),active_jobs=VALUES(active_jobs)',(worker_id,active))
        cur.execute('SELECT stop_requested FROM msr_v1_analysis_worker WHERE worker_id=%s',(worker_id,))
        stopped=bool(cur.fetchone()[0]);conn.commit();return stopped


def request_stop(worker_id):
    with database() as conn,conn.cursor() as cur:
        cur.execute('UPDATE msr_v1_analysis_worker SET stop_requested=1 WHERE worker_id=%s',(worker_id,));conn.commit()


def retry(job_id):
    old=get_job(job_id)
    if old.status not in TERMINAL:return old
    if isinstance(old.task,BackfillTask):
        from .rating_backfill import enqueue as enqueue_backfill
        return old if old.status=='succeeded' else enqueue_backfill(old.task.day,old.task.period,retry=True)
    if isinstance(old.task,BriefTask):
        from .sector_schedule import enqueue as enqueue_brief
        return old if old.status=='succeeded' else enqueue_brief(old.task,retry_of=old.id)
    if isinstance(old.task,RunTask):
        from .research_runs import enqueue as enqueue_run
        return old if old.status=='succeeded' else enqueue_run(old.task,retry_of=old.id)
    if old.slot!='query':
        now=datetime.now(timezone.utc)
        if now.astimezone(NY).date()!=old.request_day or ratings.scheduled_slot(now)!=old.slot:
            raise JobWindowExpired('该正式版次的生成窗口已结束，原记录保留；可另行提交当前按需研究。')
        return enqueue(old.symbol if old.scope=='stock' else None,slot=old.slot,retry_of=old.id)
    if isinstance(old.task,(AnnualRequest,ArchiveRequest)):return enqueue_maintenance(old.task,retry_of=old.id)
    if isinstance(old.task,ReviewRequest):return enqueue_macro(old.task,retry_of=old.id)
    if isinstance(old.task,NewsReview):return old if old.status=='succeeded' else enqueue_news(old.task,retry_of=old.id)
    if old.task and old.task.kind=='validation':return enqueue_validation(retry_of=old.id,spec=old.task)
    if isinstance(old.task,ResearchTask):return enqueue_research(old.task,retry_of=old.id)
    if old.task:return enqueue_replay(old.task,retry_of=old.id)
    return enqueue(old.symbol if old.scope=='stock' else None,retry_of=old.id)


def result(job_id):
    job=get_job(job_id)
    if job.status!='succeeded':raise JobNotReady('研判尚未成功，结果暂不可用。')
    if isinstance(job.task,BackfillTask):
        from .rating_backfill import result as backfill_result
        return backfill_result(job).model_dump(mode='json')
    if isinstance(job.task,BriefTask):
        from .sector_digest import read,identity,OUTPUT
        _,report=read(job.result_revision)
        if report.key!=job.result_key or report.key!=OUTPUT+identity(job.task):
            raise ResourceUnavailable('简报结果与原输入版本不符')
        return report.model_dump(mode='json')
    if isinstance(job.task,RunTask):
        from .research_runs import result as run_result
        return run_result(job)[1].model_dump(mode='json')
    if job.task is None or isinstance(job.task,(ReviewRequest,NewsReview)):
        book=ratings.saved_rating(job.symbol if job.scope=='stock' else None,job.result_revision)
        if book.resource_key!=job.result_key or book.model_version!=job.model_version:
            raise ResourceUnavailable('研判结果与任务的原始来源或模型版本不符。')
        return book.model_dump(mode='json')
    from .rating_replay import ReplayRun
    from .model_experiments import ExperimentRun
    from .minute_coverage import CoverageBoard
    from .turning_points import Window
    model={'validation':ValidationBoard,'event-study':EventBoard,'minute-coverage':CoverageBoard,'turning-points':Window,'experiment':ExperimentRun,
           'annual':AnnualBoard,'archive':ArchiveReport}.get(job.task.kind,ReplayRun)
    return committed_resource(job.result_key,model,job.result_revision)[2]
