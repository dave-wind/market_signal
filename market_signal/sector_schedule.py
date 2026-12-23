"""Durable work admission, price/news monitoring and Feishu outbox recovery."""
from datetime import datetime,timedelta,timezone
import logging
from time import monotonic
from pydantic import AwareDatetime,Field
from pymysql.cursors import DictCursor

from . import sector_news as news,sector_digest as digest,feishu_push as feishu
from . import research_jobs as jobs,ratings,briefing_ratings
from .evidence_contract import Contract
from .market_context import NY
from .macro_commentary import deepseek_agent
from .resource_store import ResourceNotFound,committed_resource,resources_at,update_on_change

log=logging.getLogger('market_signal.briefing')
BUDGET=news.VERSION+':alerts'


class Admission(Contract):
    at:AwareDatetime
    ids:list[str]
    topics:list[str]
    job_id:str


class Budget(Contract):
    records:list[Admission]=Field(default_factory=list)


def enqueue(task,retry_of=None):
    if datetime.now(timezone.utc)>=task.deadline:raise ValueError('该时段已过，不补造过期消息')
    key=digest.identity(task)
    return jobs._admit(ratings.MARKET,'query',news.VERSION,key,task=task,retry_of=retry_of)


def make(cfg,period,bucket,deadline,now,**extra):
    return news.BriefTask(period=period,bucket=bucket,day=now.astimezone(NY).date(),deadline=deadline,
        config_digest=news.fingerprint(cfg),engine=deepseek_agent().model,**extra)


def manual(push=False):
    cfg=news.settings()
    if not cfg.enabled:raise ValueError('专题简报已关闭')
    if push and feishu.local_bot()[1]!='ready':raise ValueError('本地飞书配置未就绪')
    now=datetime.now(timezone.utc)
    interval=60*cfg.manual_period_minutes
    bucket=str(int(now.timestamp())//interval)
    task=make(cfg,'manual',bucket,now+timedelta(minutes=15),now,push=push)
    job=enqueue(task)
    if push and job.task and not job.task.push:
        # A preview from this same slot already exists. Do not pay for another analysis.
        if job.status=='succeeded':feishu.push(job.result_revision)
        else:raise ValueError('同一时段已有任务，完成后可按版本直接推送')
    return job


def admit_time(cfg,now):
    slot=news.due(now)
    if slot is None:return
    kind,at,end=slot
    # Leave the worker free for the rating job. Retry on the next scheduler tick.
    if kind in ('pre','close') and now<min(end,at+timedelta(minutes=6)):
        try:
            if not briefing_ratings.edition_ready(kind,now):return
        except briefing_ratings.ResourceUnavailable:
            return
    return enqueue(make(cfg,kind,at.isoformat(),end,now,push=cfg.auto_push))


def alert(cfg,now):
    rid,_,raw=committed_resource(news.FEED,news.Feed)
    feed=news.Feed.model_validate(raw)
    if news.fingerprint(cfg)!=feed.signature:return
    if not any(r.important and r.published_at>feed.started_at and
               now-r.published_at<timedelta(minutes=cfg.alert_window_minutes) for r in feed.articles):return
    def admit(old):
        prior=Budget.model_validate(old) if old else Budget()
        prior.records=[x for x in prior.records if now-x.at<timedelta(days=2)]
        fresh=news.candidates(feed,cfg,now,prior.records)
        if fresh:
            ids=sorted(x.id for x in fresh)
            task=make(cfg,'alert',digest.inputs_digest(ids),now+timedelta(minutes=10),now,
                      triggers=ids,feed_revision=rid,push=cfg.auto_push)
            job=enqueue(task)
            prior.records.append(Admission(at=now,ids=ids,topics=sorted({k for x in fresh for k in x.topics}),job_id=job.id))
        return prior.model_dump(mode='json')
    return update_on_change(BUDGET,admit,Budget,0,lambda _:False,source_as_of=lambda _:now)


def recent(limit=15):
    with jobs.database() as conn,conn.cursor(DictCursor) as cur:
        cur.execute("SELECT * FROM msr_v1_analysis_job WHERE model_version=%s AND "
                    "JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='sector-brief' "
                    "ORDER BY create_time DESC,job_id DESC LIMIT %s",(news.VERSION,limit))
        return [jobs._job(row) for row in cur.fetchall()]


def sent_briefings(periods, cutoff):
    """Earlier scheduled reports visible at cutoff, newest confirmed delivery first."""
    if not periods:
        return []
    day = cutoff.astimezone(NY).date()
    start = datetime.combine(day, datetime.min.time(), NY).astimezone(timezone.utc).replace(tzinfo=None)
    end = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
    # Scope the indexed job search to this NY day. Unrelated work cannot displace a report.
    with jobs.database() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT result_revision, JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.period')) "
            "FROM msr_v1_analysis_job WHERE symbol=%s AND create_time BETWEEN %s AND %s "
            "AND model_version=%s AND status='succeeded' AND finished_at<=%s "
            "AND result_revision IS NOT NULL AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='sector-brief' "
            "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.day'))=%s "
            "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.period')) IN %s",
            (ratings.MARKET, start, end, news.VERSION, end, day.isoformat(), tuple(periods)),
        )
        candidates = cur.fetchall()
    # Read the last receipt actually committed by cutoff, including webhook-to-app fallback.
    keys = [feishu.PREFIX + str(rid) for rid, _ in candidates]
    receipts = resources_at(keys, feishu.Delivery, cutoff)
    sent = []
    for rid, period in candidates:
        row = receipts.get(feishu.PREFIX + str(rid))
        if not row:
            continue
        receipt = feishu.Delivery.model_validate(row[2])
        if (receipt.revision == rid and receipt.status == 'sent' and receipt.at <= cutoff
                and receipt.at.astimezone(NY).date() == day):
            sent.append((receipt.at, rid, period))
    return sorted(sent, reverse=True)


def reconcile(cfg,now):
    for job in recent():
        if job.status!='succeeded' or not job.finished_at or now-job.finished_at>feishu.MAX_AGE:continue
        rid,report=digest.read(job.result_revision)
        if feishu.stale(report,now):continue
        if job.task.period=='alert':
            if not report.analysis.urgent:continue
            if cfg.codex_review:
                try:
                    from .analysis_control import settings
                    if settings().mode=='codex':
                        from .research_runs import submit_question
                        from .manual_analysis import request_dispatch
                        review=submit_question({'operation':'news_impact','brief_revision':rid})
                        if review.status in jobs.ACTIVE:request_dispatch(review.id)
                except Exception as exc:log.warning('Codex event review deferred (%s)',type(exc).__name__)
        old=feishu.receipt(rid)
        if old and old.status=='sending':
            if now-old.at>timedelta(seconds=45):feishu.push(rid)
            continue
        if old and (old.status!='retry_wait' or (old.retry_at and old.retry_at>now)):continue
        if not old and not (job.task.push and (job.task.period=='manual' or cfg.auto_push)):continue
        if feishu.local_bot()[1]=='ready':feishu.push(rid)


def review_alerts(cfg,now):
    """Deliver only newly published, automatic single-company news reviews."""
    if not cfg.auto_push:return
    bot,configured=feishu.local_bot()
    if configured!='ready' or not bot.news_review_push:return
    from .feishu_research import rating_card
    with jobs.database() as conn,conn.cursor() as cur:
        cur.execute("SELECT result_revision,symbol FROM msr_v1_analysis_job WHERE status='succeeded' "
                    "AND scope='stock' AND finished_at>=UTC_TIMESTAMP(6)-INTERVAL 15 MINUTE "
                    "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='news-review' "
                    "ORDER BY finished_at LIMIT 32")
        entries=cur.fetchall()
    for rid,symbol in entries:
        old=feishu.receipt(rid)
        if old and old.status not in ('sending','retry_wait'):continue
        if old and old.retry_at and old.retry_at>now:continue
        book=ratings.saved_rating(symbol,rid)
        if not (book.evidence.get('news_review') or {}).get('adopted'):continue
        deadline=book.published_at+timedelta(minutes=15)
        if not book.published_at<=now<deadline:continue
        payload=rating_card(book,symbol,bot.keyword,review=True)
        feishu.deliver_once(rid,bot,payload,lambda at,until=deadline:at>=until)


def collect_loop(stop):
    from concurrent.futures import ThreadPoolExecutor
    from . import agriculture
    with ThreadPoolExecutor(max_workers=1,thread_name_prefix='agri-read') as pool:
        _collect(stop,pool,agriculture)


def _collect(stop,pool,agriculture):
    from .feishu_backfill import flush_automatic
    scan_at=0.0
    agriculture_at=0.0
    pending=None
    while not stop.is_set():
        try:
            if pending is not None and pending.done():
                if pending.exception():log.warning('Agriculture coverage deferred (%s)',type(pending.exception()).__name__)
                pending=None
            cfg=news.settings()
            if cfg.enabled:
                topic=next((t for t in cfg.topics if t.id==agriculture.TOPIC),None)
                if topic and pending is None and monotonic()>=agriculture_at:
                    pending=pool.submit(agriculture.refresh,topic)
                    agriculture_at=monotonic()+cfg.scan_seconds
                if monotonic()>=scan_at:
                    scan_at=monotonic()+cfg.scan_seconds
                    try:news.refresh(cfg)
                    except Exception as exc:log.warning('Sector poll postponed (%s)',type(exc).__name__)
                for name,action in (('scheduled',admit_time),('alert',alert),('outbox',reconcile),
                                    ('reviews',review_alerts),('backfills',flush_automatic)):
                    try:action(cfg,datetime.now(timezone.utc))
                    except Exception as exc:log.warning('Sector %s deferred (%s)',name,type(exc).__name__)
        except Exception as exc:log.warning('Sector clock unavailable (%s)',type(exc).__name__)
        stop.wait(15)


def status():
    from . import feishu_questions
    now=datetime.now(timezone.utc)
    cfg=news.settings()
    bot,configured=feishu.local_bot()
    scan=None
    try:
        pin,checked,raw=committed_resource(news.FEED,news.Feed)
        feed=news.Feed.model_validate(raw)
        scan=dict(revision=pin,scanned_at=feed.scanned_at,checked_at=checked,
                  stale=now-feed.scanned_at>timedelta(seconds=cfg.scan_seconds*3),
                  counts=feed.counts,failures=feed.failures,unique=len(feed.articles))
    except ResourceNotFound:pass
    entries=[]
    for job in recent():
        rid=job.result_revision if job.status=='succeeded' else None
        entries.append(dict(job_id=job.id,period=job.task.period,label='盘中补报' if job.task.makeup_for else news.LABELS[job.task.period],
                       status=job.status,created_at=job.created_at,revision=rid,error_code=job.error_code,
                       delivery=feishu.receipt(rid) if rid else None))
    return dict(version=news.VERSION,enabled=cfg.enabled,provider=cfg.provider,topics={t.id:t.name for t in cfg.topics},
        scan=scan,scan_seconds=cfg.scan_seconds,auto_push=cfg.auto_push,webhook=configured,
        signature_enabled=bool(bot.signing_secret.get_secret_value()),codex_review=cfg.codex_review,
        app_fallback=bool(bot.app),dave=feishu_questions.status(bot),news_review_push=bot.news_review_push,
        upcoming=news.upcoming(now),jobs=entries,as_of=now)
