"""A supervised research worker in a separate process, with per-job process deadlines."""
import logging
import multiprocessing
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

from pydantic import ValidationError

from . import ratings, research_jobs as jobs, rating_history, rating_schedule, rating_replay, rating_review
from . import research_validation as validation
from .macro_regime import KEY, Regime
from .market_context import NY, ROOT
from .research_db import connect_from_env
from .resource_store import ResourceNotFound, ResourceUnavailable, committed_resource, latest_resource
from .analysis_control import settings as analysis_settings, ManualAnalysisRequired

log=logging.getLogger('market_signal.jobs')


def failure(exc):
    if isinstance(exc,ValidationError):
        return 'validation_error','数据或模型响应未通过结构校验，未保存评级。',False
    if isinstance(exc,KeyError):
        return 'data_contract_error','研究输入缺少必要字段，请检查数据契约与任务日志。',False
    if isinstance(exc,LookupError):
        return 'symbol_not_found','长桥未找到该美股标的，请核对代码。',False
    if isinstance(exc,ResourceUnavailable):
        message=str(exc)[:500]
        transient=any(word in message for word in ('网络','HTTP 429','HTTP 50','超时','刷新','数据库','尚无采集快照','缺少标普'))
        return 'source_unavailable',message,transient
    return 'internal_error',f'执行出现内部异常（{type(exc).__name__}），请凭任务编号排查。',False


def execute(claimed):
    """Only this child process performs data fetching and paid AI calls."""
    try:
        now=datetime.now(timezone.utc)
        if isinstance(claimed.job.task,jobs.BackfillTask):
            from . import rating_backfill
            rating_backfill.execute(claimed)
            return
        if isinstance(claimed.job.task,jobs.BriefTask):
            from . import sector_digest
            key,revision=sector_digest.publish(claimed.job.task,lambda *args:jobs.progress(claimed,*args))
            jobs.succeed(claimed,key,revision)
            return
        if isinstance(claimed.job.task,jobs.RunTask):
            from .research_runs import execute as execute_run
            execute_run(claimed)
            return
        if analysis_settings().mode=='codex' and claimed.job.task and claimed.job.task.kind=='history_replay':
            jobs.fail(claimed,'manual_analysis_required','历史重算需使用登记的 API 模型，已有记录可查。')
            return
        if claimed.job.task and claimed.job.task.kind in ('annual','archive'):
            from . import annual_review,storage_archive
            module=annual_review if claimed.job.task.kind=='annual' else storage_archive
            if claimed.job.model_version!=module.VERSION:
                jobs.fail(claimed,'model_version_changed','汇总或归档模块版本已更新，请重新提交。');return
            module.publish(claimed.job.task,progress=lambda *args:jobs.progress(claimed,*args))
            key=module.resource_key(claimed.job.task)
            revision,_,_=committed_resource(key,module.AnnualBoard if module is annual_review else module.ArchiveReport)
            jobs.succeed(claimed,key,revision)
            return
        if claimed.job.task and claimed.job.task.kind in ('event-study','experiment','minute-coverage','turning-points'):
            from . import event_research,model_experiments,minute_coverage,turning_monitor
            module,model = {'event-study':(event_research,event_research.EventBoard),
                            'experiment':(model_experiments,model_experiments.ExperimentRun),
                            'minute-coverage':(minute_coverage,minute_coverage.CoverageBoard),
                            'turning-points':(turning_monitor,turning_monitor.Window)}[claimed.job.task.kind]
            if claimed.job.model_version!=module.VERSION:
                jobs.fail(claimed,'model_version_changed','研究模块版本已更新，请重新提交任务。')
                return
            notify=lambda stage,percent,message:jobs.progress(claimed,stage,percent,message)
            module.publish(claimed.job.task,progress=notify)
            revision,_,_=committed_resource(module.resource_key(claimed.job.task),model)
            jobs.succeed(claimed,module.resource_key(claimed.job.task),revision)
            return
        if claimed.job.task and claimed.job.task.kind=='validation':
            if claimed.job.model_version!=validation.VERSION:
                jobs.fail(claimed,'model_version_changed','验证协议执行版本已更新，请重新提交。')
                return
            notify=lambda stage,percent,message:jobs.progress(claimed,stage,percent,message)
            validation.publish(claimed.job.task,progress=notify)
            key=validation.resource_key(claimed.job.task,validation.saved_plan(claimed.job.task))
            revision,_,_=committed_resource(key,validation.ValidationBoard)
            jobs.succeed(claimed,key,revision)
            return
        if claimed.job.task and claimed.job.task.kind not in ('macro-review','news-review'):
            if claimed.job.model_version!=rating_replay.VERSION:
                jobs.fail(claimed,'model_version_changed','历史重算模型已更新，请重新提交。')
                return
            notify=lambda stage,percent,message:jobs.progress(claimed,stage,percent,message)
            rating_replay.publish(claimed.job.task,progress=notify)
            key=rating_replay.resource_key(claimed.job.task)
            revision,_,_=committed_resource(key,rating_replay.ReplayRun)
            jobs.succeed(claimed,key,revision)
            return
        symbol=claimed.job.symbol if claimed.job.scope=='stock' else None
        if claimed.job.slot!='query':
            # A crash after result commit may be recovered after the generation window.
            if claimed.job.model_version==ratings.VERSION:
                key=ratings.publication_key(claimed.job.slot,symbol,claimed.job.request_day)
                try:saved=committed_resource(key,ratings.Edition)
                except ResourceNotFound:saved=None
                if saved:
                    book=ratings.Edition.model_validate(saved[2])
                    if (book.model_version!=claimed.job.model_version or book.slot!=claimed.job.slot or
                        book.published_at.astimezone(NY).date()!=claimed.job.request_day or
                        ratings.scheduled_slot(book.published_at)!=claimed.job.slot or
                        not any(card.id==claimed.job.symbol for card in book.cards)):
                        raise ResourceUnavailable('已保存的正式评级与任务版次或生成窗口不符。')
                    rating_history.archive_revision(saved[0])
                    jobs.succeed(claimed,key,saved[0]);return
            day=now.astimezone(NY).date()
            if day!=claimed.job.request_day or ratings.scheduled_slot(now)!=claimed.job.slot:
                jobs.fail(claimed,'scheduled_window_expired','已错过该版次的实际生成窗口，未补造历史判断。')
                return
        if claimed.job.model_version!=ratings.VERSION:
            jobs.fail(claimed,'model_version_changed','模型版本已更新，请按当前版本重新提交。')
            return
        if analysis_settings().mode=='codex':
            from .manual_analysis import prepare, dispatch, PREFIX, READY
            if claimed.job.slot=='close' and claimed.job.retry_of:
                # A retry can wait for the session within today's official window. Its actual
                # evidence and 15-minute lifetime begin only when the consumer is present.
                key,revision=READY+claimed.job.id,None
            else:
                jobs.progress(claimed,'snapshot',5,'准备 Codex 手动接管资料')
                revision,_,_=prepare(claimed.job,lambda *args:jobs.progress(claimed,*args))
                key=PREFIX+claimed.job.id
            if jobs.wait_manual(claimed,key,revision) and claimed.job.slot=='close':
                try:dispatch(claimed.job.id)
                except ResourceUnavailable:log.warning('Close dispatch deferred to reconciliation job=%s',claimed.job.id)
            return
        notify=lambda stage,percent,message:jobs.progress(claimed,stage,percent,message)
        notify('snapshot',5,'读取已保存的宏观观测')
        snapshot=latest_resource(KEY,Regime)
        request_id=claimed.job.id if claimed.job.slot=='query' else None
        extra={'review':claimed.job.task} if claimed.job.task else {}
        book=ratings.publish(snapshot,claimed.job.slot,symbol,progress=notify,request_id=request_id,**extra)
        publication_day=datetime.fromisoformat(book['published_at']).astimezone(NY).date()
        key=ratings.publication_key(claimed.job.slot,symbol,publication_day,request_id)
        revision,_,saved=committed_resource(key,ratings.Edition)
        if saved!=book:
            raise ResourceUnavailable('评级已更新，请重试核对本次结果。')
        rating_history.archive_revision(revision)
        jobs.succeed(claimed,key,revision)
    except jobs.JobLeaseLost:
        log.warning('Job %s no longer owns its lease',claimed.job.id)
    except ManualAnalysisRequired as exc:
        jobs.fail(claimed,'manual_analysis_required',str(exc))
    except Exception as exc:
        code,message,retryable=failure(exc)
        log.error('Job %s failed type=%s code=%s',claimed.job.id,type(exc).__name__,code)
        jobs.fail(claimed,code,message,retryable=retryable)


def terminate(process):
    if process.is_alive():process.terminate()
    process.join(3)
    if process.is_alive():process.kill();process.join(3)


def reap(process,claimed,started,now,config):
    timeout=config.replay_timeout_seconds if claimed.job.task and claimed.job.task.kind in ('history_replay','rating-backfill') else config.timeout_seconds
    if now-started>timeout:
        terminate(process)
        jobs.fail(claimed,'deadline_exceeded',f'本次研判超过 {timeout} 秒上限，已停止执行，可重试。',
                  retryable=isinstance(claimed.job.task,jobs.BackfillTask))
        return True
    if not process.is_alive():
        process.join()
        jobs.fail(claimed,'worker_exit','执行进程意外退出，等待重新执行。',retryable=True,config=config)
        return True
    return False


def admit_scheduled(now=None):
    """Reconcile durable requests on every tick; no process-local success flags."""
    from . import annual_review,storage_archive,model_experiments,minute_coverage,release_linkage
    from .event_models import ResearchTask
    now=now or datetime.now(timezone.utc)
    day=validation.latest_closed(now)
    results={}
    def attempt(name,operation):
        try:results[name]=operation()
        except Exception as exc:log.error('%s admission failed type=%s',name,type(exc).__name__)
    def annual():
        daily=results.get('Daily validation')
        if daily and daily.status in jobs.ACTIVE:return []
        spec=annual_review.request()
        if spec.through!=day:return []  # Wait for the current close validation to commit.
        admitted=[jobs.enqueue_maintenance(spec)]
        last=ratings.calendar().date_to_session(str(spec.year-1)+'-12-31',direction='previous')
        if day<=ratings.calendar().session_offset(last,20).date():
            admitted.append(jobs.enqueue_maintenance(annual_review.request(spec.year-1)))
        return admitted
    def archive():
        spec=storage_archive.request(day-timedelta(days=storage_archive.RETENTION_DAYS))
        return jobs.enqueue_maintenance(spec) if spec else None
    def experiments():
        codex=analysis_settings().mode=='codex'
        if codex:
            official=results.get('Daily rating')
            if official and official.slot=='close' and official.status in jobs.ACTIVE:return []
            today=now.astimezone(NY).date()
            if ratings.calendar().is_session(today):
                window=ratings.calendar().session_close(today).to_pydatetime()+timedelta(minutes=15)
                if now<window<=now+timedelta(seconds=jobs.settings().timeout_seconds):return []
        else:model_experiments.ensure_continuations(now)
        entry=rating_review.first_entry(now,now)
        registered=model_experiments.plans()
        if codex:
            enrolled=[p for p in registered if p.runner=='codex-isolated' and p.model_version==ratings.VERSION and
                      p.protocol==model_experiments.protocol_for(p)]
            predecessors={p.predecessor_id for p in enrolled}
            if any(p.end<entry and p.id not in predecessors for p in enrolled):
                model_experiments.ensure_continuations(now)
                registered=model_experiments.plans()
        return [jobs.enqueue_research(ResearchTask(kind='experiment',through=day,bucket=str(day)+'T00:00',experiment_id=p.id))
            for p in registered if (p.runner=='codex-isolated')==codex and
            p.model_version==ratings.VERSION and p.protocol==model_experiments.protocol_for(p) and p.start<=entry<=p.end]
    bucket=now.replace(minute=now.minute//15*15,second=0,microsecond=0).strftime('%Y-%m-%dT%H:%M')
    attempt('Daily rating',lambda:rating_schedule.tick(now))
    from .manual_analysis import expire
    attempt('Manual handoff',expire)
    from . import rating_backfill
    attempt('Automatic backfill',lambda:rating_backfill.tick(now))
    attempt('Release linkage',lambda:release_linkage.tick(now))
    attempt('Daily validation',lambda:jobs.enqueue_validation(day))
    from . import paper_ledger
    attempt('Paper ledger',lambda:paper_ledger.tick(now,day))
    from . import research_scores
    attempt('Sector selection',lambda:research_scores.tick(now,day))
    attempt('Annual',annual)
    attempt('Archive',archive)
    def coverage():
        spec=minute_coverage.request(now,day)
        return jobs.enqueue_research(spec) if spec else None
    attempt('Minute coverage',coverage)
    attempt('Event research',lambda:jobs.enqueue_research(ResearchTask(kind='event-study',through=day,bucket=bucket)))
    attempt('Experiment',experiments)
    return results


def run(worker_id=None):
    """One coordinator owns admission to a configurable number of isolated children."""
    worker_id=worker_id or uuid4().hex
    config=jobs.settings();jobs.initialize()
    rating_history.initialize()
    from . import event_store
    event_store.initialize()
    active={}
    context=multiprocessing.get_context('spawn')
    with connect_from_env() as leader,leader.cursor() as cursor:
        leader.autocommit(True)
        cursor.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':research-job-worker'),0)")
        if cursor.fetchone()!=(1,):return
        from . import paper_ledger
        try:paper_before=paper_ledger.acceptance_restart_pins()
        except jobs.ResourceUnavailable:
            log.warning('Could not pin paper acceptance at coordinator startup')
            paper_before=()
        heartbeat=0
        history_sync=0
        schedule_check=monotonic()-30
        try:
            while True:
                if monotonic()-schedule_check>=30:
                    try:
                        scheduled=admit_scheduled()
                        if paper_before and 'Paper ledger' in scheduled:
                            paper_ledger.confirm_acceptance_restart(paper_before)
                            paper_before=()
                    except Exception as exc:log.error('Schedule clock failed type=%s',type(exc).__name__)
                    schedule_check=monotonic()
                if monotonic()-history_sync>=60:
                    try:rating_history.sync_new()
                    except Exception as exc:log.error('History reconciliation failed type=%s',type(exc).__name__)
                    history_sync=monotonic()
                if monotonic()-heartbeat>=config.heartbeat_seconds:
                    leader.ping(reconnect=False)
                    if jobs.pulse(worker_id,len(active)):break
                    heartbeat=monotonic()
                    for key,(process,claimed,started) in list(active.items()):
                        if process.is_alive() and not jobs.touch(claimed,config=config):
                            terminate(process);del active[key]
                for key,(process,claimed,started) in list(active.items()):
                    if reap(process,claimed,started,monotonic(),config):
                        del active[key]
                # One independent backfill slot. A slow replay must never consume the live quota.
                running_backfill=any(isinstance(c.job.task,jobs.BackfillTask) for _,c,_ in active.values())
                lanes=[False]*(config.max_workers-len(active)+int(running_backfill))
                if not running_backfill:lanes.append(True)
                for historical in lanes:
                    claimed=jobs.claim(config,backfill=historical)
                    if not claimed:continue
                    process=context.Process(target=execute,args=(claimed,),name='research-'+claimed.job.id[:8])
                    try:process.start()
                    except Exception:
                        jobs.fail(claimed,'worker_start_failed','研判进程启动失败，等待重试。',retryable=True,config=config)
                        break
                    active[claimed.job.id]=(process,claimed,monotonic())
                sleep(config.poll_seconds)
        finally:
            for process,claimed,_ in active.values():
                terminate(process)
                try:jobs.fail(claimed,'worker_shutdown','执行器正在重启，任务已保留，等待恢复。',retryable=True,config=config)
                except ResourceUnavailable:log.error('Could not archive shutdown for job %s',claimed.job.id)


class WorkerService(Thread):
    """The API supervises a process; it never executes a research job itself."""
    def __init__(self):
        super().__init__(name='research-worker-supervisor',daemon=True)
        self.stop_event=Event()
        self.child=None
        self.worker_id=None

    def run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    if (self.child is None or self.child.poll() is not None) and not jobs.board(1).worker_online:
                        self.worker_id=uuid4().hex
                        with (ROOT/'work/job-worker.log').open('a',encoding='utf8') as output:
                            self.child=subprocess.Popen([sys.executable,'-m','market_signal','job-worker','--worker-id',self.worker_id],
                                cwd=ROOT,stdout=output,stderr=output,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                except Exception as exc:log.error('Worker supervisor failed type=%s',type(exc).__name__)
                self.stop_event.wait(5)
        finally:
            if self.child and self.child.poll() is None:
                try:
                    jobs.request_stop(self.worker_id)
                    self.child.wait(8)
                except Exception:
                    self.child.terminate()
