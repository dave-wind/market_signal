"""Clock-driven admission and read-only health for the two daily live editions."""
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import AwareDatetime, BaseModel

from . import ratings, research_jobs as jobs
from .market_context import NY
from .research_db import connect_from_env


def tick(now=None, *, manual=False):
    now=now or datetime.now(timezone.utc)
    slot=ratings.scheduled_slot(now)
    if slot:
        return jobs.enqueue(slot=slot)
    day=now.astimezone(NY).date()
    cal=ratings.calendar()
    if not cal.is_session(day):
        if manual:raise jobs.JobWindowExpired('纽约今日休市，历史页保留最近已保存的评级。')
        return None
    if now>=cal.session_close(day):
        if manual:
            current=jobs.market_day(now)
            if current and current['status']=='succeeded':return jobs.get_job(current['job_id'])
            raise jobs.JobWindowExpired('已到常规收盘，请等待收盘后 15 分钟的正式研判窗口。')
        return None
    if not manual and now<cal.session_open(day):return None
    job=jobs.enqueue(daily=True,retry_failed=True) if manual else jobs.enqueue(daily=True)
    if job.status in jobs.ACTIVE:
        from .manual_analysis import request_dispatch
        request_dispatch(job.id)
    return job


def close_status(now=None):
    now=now or datetime.now(timezone.utc)
    day=now.astimezone(NY).date()
    cal=ratings.calendar()
    if not cal.is_session(day):return {'status':'non_trading_day'}
    closing=cal.session_close(day).to_pydatetime()
    starts=closing+timedelta(minutes=15)
    result={'market_close_at':closing.isoformat(),'starts_at':starts.isoformat()}
    with jobs.database() as conn,conn.cursor() as cur:
        cur.execute("SELECT status,job_id,result_revision,error_message FROM msr_v1_analysis_job WHERE symbol=%s AND request_day=%s AND model_version=%s AND slot='close' ORDER BY create_time DESC LIMIT 1",
                    (ratings.MARKET,day,ratings.VERSION))
        saved=cur.fetchone()
    return {**result,'status':saved[0] if saved else 'waiting' if now<starts else 'due',
            'job_id':saved[1] if saved else None,'revision_id':saved[2] if saved else None,'error':saved[3] if saved else None}


def release_close(now):
    """Let the formal close edition absorb changes arriving at/after the exchange close."""
    cal=ratings.calendar();day=now.astimezone(NY).date()
    if not cal.is_session(day):return None
    closing=cal.session_close(day).to_pydatetime()
    if now<closing:return None
    starts=closing+timedelta(minutes=15)
    if now<starts:return {'status':'awaiting_close','next_at':starts}
    job=jobs.enqueue(slot='close')
    if job.status in jobs.ACTIVE:return {'status':'close_'+job.status,'next_at':None}
    return None


class Window(BaseModel):
    slot: Literal['pre', 'close']
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    status: str
    job_id: str | None = None
    error: str | None = None


class DayResearch(BaseModel):
    job_id: str
    slot: ratings.Slot
    status: str
    result_revision: int | None
    rating_published_at: AwareDatetime | None


class ScheduleStatus(BaseModel):
    timezone: str = 'America/New_York'
    automatic: bool = True
    worker_online: bool
    checked_at: AwareDatetime
    trading_day: bool
    windows: list[Window]
    next_run_at: AwareDatetime
    targets: str = '美股市场、11 个行业 ETF、2 个加密主题 ETF、本机当前关注名单'
    analysis: dict | None = None
    day_research: DayResearch | None = None


def status(now=None):
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(NY).date()
    cal = ratings.calendar()
    trading = cal.is_session(day)
    board = jobs.board(1)
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute('SELECT slot,status,job_id,error_message FROM msr_v1_analysis_job '
            "WHERE symbol=%s AND request_day=%s AND model_version=%s AND slot IN ('pre','close') ORDER BY create_time",
            (ratings.MARKET, day, ratings.VERSION))
        current = {row[0]: row[1:] for row in cur.fetchall()}
    windows = []
    if trading:
        opening = cal.session_open(day).to_pydatetime()
        closing = cal.session_close(day).to_pydatetime()
        midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), NY)
        for slot, start, end in [('pre', opening - timedelta(hours=1), opening),
                                 ('close', closing + timedelta(minutes=15), midnight)]:
            saved = current.get(slot)
            state = saved[0] if saved else 'waiting' if now < start else 'due' if now < end else 'missed'
            windows.append(Window(slot=slot, starts_at=start, ends_at=end, status=state,
                                  job_id=saved[1] if saved else None, error=saved[2] if saved else None))
    future = [window.starts_at for window in windows if window.starts_at > now]
    if not future:
        next_day = cal.next_session(day).date() if trading else cal.date_to_session(day, direction='next').date()
        future = [cal.session_open(next_day).to_pydatetime() - timedelta(hours=1)]
    today=jobs.market_day(now) if trading else None
    return ScheduleStatus(worker_online=board.worker_online, checked_at=now, trading_day=trading,analysis=getattr(board,'analysis',None),
                          day_research=DayResearch.model_validate(today) if today else None,
                          windows=windows, next_run_at=min(future))
