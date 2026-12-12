"""Delivery of official closes and reproducible inputs for a future paper portfolio."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Literal

from pydantic import AwareDatetime, BaseModel
from pymysql.cursors import DictCursor

from . import ratings
from .market_context import NY
from .rating_history import aware
from .research_jobs import database
from .validation_models import PaperHorizon, ValidationBoard


ACCEPTANCE_START=date(2026,12,11)
ACCEPTANCE_MODEL='us-ratings/3.4.0'
ACCEPTANCE_ENGINE='codex-current'
ACCEPTANCE_VALIDATION_REVISION=9094
ACCEPTANCE_VALIDATION_SHA='1c5755604b137c5e58a4165780dd80d6eede1252e62d243d75e2c3d7aa6925f8'


class CloseWindow(BaseModel):
    session: date
    status: Literal['delivered','late','failed','missing_job','unverified']
    revision: int | None = None
    source_sha256: str | None = None
    model_version: str | None = None
    model: str | None = None
    ready_at: AwareDatetime | None = None
    delay_minutes: float | None = None
    targets: int = 0
    rated: int = 0
    attempts: int = 0
    error_code: str | None = None
    queue_seconds: float | None = None
    handoff_wait_seconds: float | None = None
    analysis_to_commit_seconds: float | None = None
    one_day: PaperHorizon | None = None


class GradeStability(BaseModel):
    model_version: str
    model: str | None = None
    adjacent_day_pairs: int = 0
    comparable_grades: int = 0
    unchanged_grades: int = 0
    direction_reversals: int = 0


class StabilityBoard(BaseModel):
    checked_at: AwareDatetime
    active_model: str
    through: date
    windows: list[CloseWindow]
    open_window: CloseWindow | None = None
    delivered: int
    median_delay_minutes: float | None
    grade_stability: list[GradeStability]
    validation_through: date | None = None
    acceptance: dict | None = None


_CLOSE_JOBS = "j.symbol=%s AND j.slot='close' AND j.task_json IS NULL"


def _rows(cursor, start, end):
    cursor.execute("SELECT j.request_day,j.job_id,j.error_code,j.create_time,j.started_at,j.status,"
        "d.first_seen_at_utc AS dispatched_at,a.first_seen_at_utc AS accepted_at,p.available_at,"
        "p.resource_revision,p.payload_sha256,p.model_version,p.model_name,p.published_at,"
        "GREATEST(p.available_at,p.indexed_at,j.finished_at) AS ready_at,c.symbol,c.grade "
        "FROM msr_v1_analysis_job j LEFT JOIN msr_v1_rating_publication p ON p.resource_revision=j.result_revision "
        "AND p.resource_key=j.result_key AND p.model_version=j.model_version AND p.slot=j.slot AND p.eligible=1 "
        "AND p.source_session=j.request_day LEFT JOIN msr_v1_resource r ON r.id=p.resource_revision "
        "AND r.payload_sha256=p.payload_sha256 AND r.resource_key=p.resource_key "
        "LEFT JOIN msr_v1_rating_card c ON c.resource_revision=r.id "
        "LEFT JOIN msr_v1_resource d ON d.id=(SELECT MIN(id) FROM msr_v1_resource WHERE resource_key=CONCAT('codex-handoff/1.0:dispatch:',j.job_id) "
        "AND JSON_UNQUOTE(JSON_EXTRACT(payload_json,'$.status'))='queued') "
        "LEFT JOIN msr_v1_resource a ON a.id=(SELECT MIN(id) FROM msr_v1_resource WHERE resource_key=CONCAT('codex-handoff/1.0:accepted:',j.job_id)) "
        "WHERE "+_CLOSE_JOBS+" AND j.request_day BETWEEN %s AND %s",(ratings.MARKET,start,end))
    by_day = defaultdict(list)
    for row in cursor.fetchall():
        by_day[row['request_day']].append(row)
    return by_day


def select_close(day, rows, now):
    start = ratings.calendar().session_close(day).to_pydatetime() + timedelta(minutes=15)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), NY)
    published = [r for r in rows if r['symbol'] == ratings.MARKET and r['status'] == 'succeeded'
                 and r['ready_at'] and start <= aware(r['published_at']) <= aware(r['ready_at']) <= now]
    def delivery(row):
        def seconds(begin,end):
            a,b=row.get(begin),row.get(end)
            if a and b and aware(b)>=aware(a):return round((aware(b)-aware(a)).total_seconds(),3)
            return None
        return dict(attempts=len({r['job_id'] for r in rows if r.get('job_id')}),error_code=row.get('error_code'),
                    queue_seconds=seconds('create_time','started_at'),handoff_wait_seconds=seconds('dispatched_at','accepted_at'),
                    analysis_to_commit_seconds=seconds('accepted_at','available_at'))
    if not published:
        status = 'unverified'
        if not rows:
            status = 'missing_job'
        elif all(r['status']=='failed' for r in rows):
            status = 'failed'
        last=max(rows,key=lambda r:str(r.get('create_time','')),default={})
        return CloseWindow(session=day,status=status,**delivery(last)), {}
    first = min(published,key=lambda r:(r['ready_at'],r['resource_revision']))
    revision, ready = first['resource_revision'], aware(first['ready_at'])
    grades = {r['symbol']:r['grade'] for r in rows if r['resource_revision']==revision and r['symbol']}
    status = 'delivered' if ready < end else 'late'
    return CloseWindow(session=day,status=status,revision=revision,source_sha256=first['payload_sha256'],
        model_version=first['model_version'],model=first['model_name'],
        ready_at=ready,delay_minutes=(ready-start).total_seconds()/60,targets=len(grades),
        rated=sum(g is not None for g in grades.values()),**delivery(first)), grades


def delivered_closes(start, end, now=None):
    """Exact original editions that were ready within each formal delivery window."""
    now = now or datetime.now(timezone.utc)
    with database() as conn, conn.cursor(DictCursor) as cur:
        rows = _rows(cur,start,end)
    result = {}
    for day, candidates in rows.items():
        if ratings.calendar().is_session(day):
            window,_ = select_close(day,candidates,now)
            if window.status == 'delivered':
                result[day] = window.revision
    return result


def summarize(days, by_day, through, now):
    windows = []
    previous_grades = {}
    models = {}
    for day in days:  # Consecutive exchange sessions, including missing and failed windows.
        window, grades = select_close(day, by_day.get(day, []), now)
        key = (window.model_version, window.model)
        if window.model_version and key not in models:
            models[key] = GradeStability(model_version=window.model_version, model=window.model)
        if (windows and window.status == windows[-1].status == 'delivered'
                and window.model and key == (windows[-1].model_version, windows[-1].model)):
            paired = [(previous_grades[s],g) for s,g in grades.items()
                      if g is not None and previous_grades.get(s) is not None]
            model = models[key]
            model.adjacent_day_pairs += bool(paired)
            model.comparable_grades += len(paired)
            model.unchanged_grades += sum(a == b for a,b in paired)
            model.direction_reversals += sum((a-3)*(b-3) < 0 for a,b in paired)
        windows.append(window)
        previous_grades = grades
    delays = [w.delay_minutes for w in windows if w.status == 'delivered']
    if not any(version == ratings.VERSION for version,_ in models):
        models[ratings.VERSION,None] = GradeStability(model_version=ratings.VERSION)
    ordered = sorted(models.values(),key=lambda m:(m.model_version != ratings.VERSION,m.model_version,m.model or ''))
    return StabilityBoard(checked_at=now,active_model=ratings.VERSION,through=through,windows=windows,
        delivered=len(delays),median_delay_minutes=median(delays) if delays else None,grade_stability=ordered)


def attach_one_day(board: StabilityBoard, report: ValidationBoard):
    windows = [*board.windows, board.open_window]
    delivered = {w.revision:w for w in windows if w and w.status=='delivered'
                 and report.paper_closes.get(w.session)==w.revision}
    points = defaultdict(list)
    for row in report.checkpoints:
        window = delivered.get(row.source_revision)
        if row.horizon==1 and window and row.source_sha256==window.source_sha256:
            points[row.source_revision].append(row)
    for revision, rows in points.items():
        delivered[revision].one_day = PaperHorizon.from_checkpoints(rows)
    board.validation_through = report.data_through


def latest(now=None):
    now = now or datetime.now(timezone.utc)
    cal = ratings.calendar()
    today = now.astimezone(NY).date()
    through = cal.date_to_session(today-timedelta(days=1),direction='previous').date()
    open_today = cal.is_session(today) and now >= cal.session_close(today) + timedelta(minutes=15)
    start = cal.session_offset(through,-19).date()
    with database() as conn, conn.cursor(DictCursor) as cur:
        cur.execute("SELECT MIN(j.request_day) AS first_day FROM msr_v1_analysis_job j WHERE "+_CLOSE_JOBS,(ratings.MARKET,))
        first = cur.fetchone()['first_day']
        days = cal.sessions_in_range(max(start,first),through).date if first and first<=through else []
        end = today if open_today else through
        rows = _rows(cur,max(start,first),end) if first and first<=end else {}
    board = summarize(days, rows, through, now)
    if open_today:
        board.open_window = select_close(today,rows.get(today,[]),now)[0]
    return board


def delivery_acceptance(windows):
    def delivered(w):
        return w.status=='delivered' and (w.model_version,w.model)==(ACCEPTANCE_MODEL,ACCEPTANCE_ENGINE)
    groups=(windows[end-20:end] for end in range(20,len(windows)+1))
    window=next((group for group in groups if sum(delivered(w) for w in group)>=19),None)
    sample=window if window is not None else windows[-20:]
    return dict(status='passed' if window is not None else 'collecting',completed=len(sample),
                on_time=sum(delivered(w) for w in sample),required=19,length=20,
                start=sample[0].session if sample else ACCEPTANCE_START,
                end=sample[-1].session if sample else None)


def validation_acceptance(report, annual, closed):
    revision=ACCEPTANCE_VALIDATION_REVISION
    entry=date(2026,12,9)
    paper=next((row for row in (annual or {}).get('paper_closes',[])
                if row['source_revision']==revision and row['source_sha256']==ACCEPTANCE_VALIDATION_SHA
                and row['protocol']=='validation-protocol/1.0'),None)
    yearly={h['horizon']:h for h in paper['horizons']} if paper else {}
    points=defaultdict(list)
    if report and report.paper_closes.get(date(2026,12,8))==revision:
        for row in report.checkpoints:
            if (row.source_revision==revision and row.source_sha256==ACCEPTANCE_VALIDATION_SHA
                    and row.prospective and row.entry_date==entry):
                points[row.horizon].append(row)
    result=[]
    for horizon in (1,5,20):
        due=ratings.calendar().session_offset(entry,horizon).date()
        group=points[horizon]
        daily=PaperHorizon.from_checkpoints(group) if group else None
        observed=daily.observed if daily and closed>=due else 0
        annual_match=bool(closed>=due and daily and yearly.get(horizon)==daily.model_dump(mode='json') and paper['targets']==17)
        if closed<due:status='pending'
        elif not report or report.data_through<due or not daily:status='awaiting_daily'
        elif daily.due_date!=due or len({r.symbol for r in group})!=len(group) or len(group)!=17 or observed!=17:
            status='incomplete'
        else:status='passed' if annual_match else 'awaiting_annual'
        result.append(dict(horizon=horizon,due_date=due,observed=observed,targets=17,status=status,
                           annual_match=annual_match,missing=daily.missing if daily and closed>=due else 0))
    return result


def acceptance(board, report):
    from . import analysis_control, annual_review, paper_ledger, research_validation
    from .resource_store import committed_resource, ResourceNotFound
    through=board.through
    if through>=ACCEPTANCE_START:
        days=ratings.calendar().sessions_in_range(ACCEPTANCE_START,through).date
        with database() as conn,conn.cursor(DictCursor) as cur:
            rows=_rows(cur,ACCEPTANCE_START,through)
        windows=[select_close(day,rows.get(day,[]),board.checked_at)[0] for day in days]
    else:
        windows=[]
    delivery=delivery_acceptance(windows)
    paper=paper_ledger.acceptance_audit()
    try:annual=annual_review.latest(2026)
    except ResourceNotFound:annual=None
    # The live validation lookback eventually drops 9094. The 2026 summary keeps exact source links.
    if annual and (not report or ACCEPTANCE_VALIDATION_REVISION not in report.paper_closes.values()):
        source=next((r for r in reversed(annual['source_reports']) if r['through']==annual['through']),None)
        if source:
            report=ValidationBoard.model_validate(committed_resource(source['key'],ValidationBoard,source['revision'])[2])
    horizons=validation_acceptance(report,annual,research_validation.latest_closed(board.checked_at))
    frozen=(board.active_model==ACCEPTANCE_MODEL and analysis_control.settings().mode=='codex')
    complete=(frozen and delivery['status']=='passed' and all(row['status']=='passed' for row in paper.values())
              and all(row['status']=='passed' for row in horizons))
    return dict(status='long_run' if complete else 'tracking' if frozen else 'settings_changed',
                start=ACCEPTANCE_START,model_version=ACCEPTANCE_MODEL,model=ACCEPTANCE_ENGINE,
                delivery=delivery,paper=paper,validation=horizons)


def with_validation(board: StabilityBoard, *, track_acceptance=False):
    from . import research_validation
    from .resource_store import ResourceNotFound
    try:
        report=ValidationBoard.model_validate(research_validation.latest())
    except ResourceNotFound:
        report=None
    if report:attach_one_day(board,report)
    if track_acceptance:board.acceptance=acceptance(board,report)
    return board


class PaperSignal(BaseModel):
    signal_id: str
    symbol: str
    scope: Literal['market','sector','stock']
    benchmark: Literal['SPY.US'] | None
    grade: ratings.Grade | None


class PaperBatch(BaseModel):
    schema_version: Literal['paper-signals/1.0'] = 'paper-signals/1.0'
    session: date
    source_revision: int
    source_sha256: str
    model: str
    model_version: str
    published_at: AwareDatetime
    ready_at: AwareDatetime
    entry_close: date
    evaluation_close: date
    signals: list[PaperSignal]


def paper_signals(day, now=None):
    now = now or datetime.now(timezone.utc)
    cal = ratings.calendar()
    if not cal.first_session.date() <= day <= now.astimezone(NY).date() or not cal.is_session(day):
        raise LookupError(day)
    with database() as conn, conn.cursor(DictCursor) as cur:
        window,_ = select_close(day,_rows(cur,day,day).get(day,[]),now)
        if window.status != 'delivered':
            raise LookupError(day)
    book = ratings.saved_rating(revision=window.revision)
    comparison = book.trend_comparison
    return PaperBatch(session=day,source_revision=book.revision_id,source_sha256=window.source_sha256,model=book.model,model_version=book.model_version,
        published_at=book.published_at,ready_at=window.ready_at,entry_close=comparison.entry_date,
        evaluation_close=comparison.due_date,signals=[PaperSignal(signal_id=f'{book.revision_id}:{card.id}',
            symbol='SPY.US' if card.id==ratings.MARKET else card.id,benchmark=None if card.id==ratings.MARKET else 'SPY.US',
            scope=card.scope,grade=card.grade) for card in book.cards])
