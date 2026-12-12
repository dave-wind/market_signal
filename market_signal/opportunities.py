"""The enrolled calendar is the denominator, including admissions with no model result."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from statistics import mean

from . import research_jobs as jobs, research_scores as scoring, ratings
from .evidence_contract import Contract
from .research_validation import date_block_interval
from .resource_store import (ResourceUnavailable, committed_resource,
                             read_resource, resources_at)

VERSION = 'sector-monitor/1.0'


class Gap(Contract):
    source_revision: int
    reasons: list[str]


def gap_key(pin, day):
    return f'{VERSION}/gap/{pin}/{day}'


def record_gap(pin, day, revision, gaps):
    """First blocked preparation only. A later successful attempt takes precedence."""
    return read_resource(gap_key(pin, day), lambda: dict(source_revision=revision, reasons=gaps[:8]),
                         Gap, None)


def enrollment(pin, cutoff):
    if pin is None:
        key = scoring.plan_key()
        found = resources_at([key], scoring.Plan, cutoff).get(key)
        if not found:
            return None
        pin, _, raw = found
    else:
        with jobs.database() as conn, conn.cursor() as cur:
            cur.execute("SELECT resource_key FROM msr_v1_resource WHERE id=%s AND first_seen_at_utc<=%s",
                        (pin, cutoff.astimezone(timezone.utc).replace(tzinfo=None)))
            row = cur.fetchone()
        if not row or not row[0].startswith(scoring.PROTOCOL+'/'):
            raise LookupError('该时点无此登记')
        _, _, raw = committed_resource(row[0], scoring.Plan, pin)
    plan = scoring.Plan.model_validate(raw)
    if plan.registered_at > cutoff or plan.version != scoring.PROTOCOL or plan.sessions != 120:
        raise ResourceUnavailable('登记时点或行业协议不符')
    return pin, plan


def attempts(plan, report, cutoff, *, fixed=False):
    """Read the input day even for failed jobs. Never present a later status as historical."""
    from .research_runs import result
    from pymysql.cursors import DictCursor
    with jobs.database() as conn, conn.cursor(DictCursor) as cur:
        cur.execute(
            "SELECT j.*, JSON_UNQUOTE(JSON_EXTRACT(p.payload_json,'$.through')) AS signal_day,"
            "JSON_UNQUOTE(JSON_EXTRACT(p.payload_json,'$.revisions.rating')) AS rating_pin,"
            "r.first_seen_at_utc AS saved FROM msr_v1_analysis_job j "
            "JOIN msr_v1_resource p ON p.id=CAST(JSON_UNQUOTE(JSON_EXTRACT(j.task_json,'$.packet_revision')) AS UNSIGNED) "
            "LEFT JOIN msr_v1_resource r ON j.result_revision=r.id AND j.result_key=r.resource_key "
            "WHERE j.model_version=%s AND JSON_UNQUOTE(JSON_EXTRACT(j.task_json,'$.operation'))='sector_selection' "
            "AND JSON_UNQUOTE(JSON_EXTRACT(j.task_json,'$.engine'))=%s "
            "AND JSON_UNQUOTE(JSON_EXTRACT(j.task_json,'$.provider'))=%s "
            "AND j.create_time BETWEEN %s AND %s ORDER BY r.first_seen_at_utc,r.id,j.create_time,j.job_id",
            (plan.model_version,plan.engine,plan.provider,plan.registered_at.astimezone(timezone.utc).replace(tzinfo=None),
             cutoff.astimezone(timezone.utc).replace(tzinfo=None)))
        saved = cur.fetchall()
    for row in saved:
        job = jobs._job(row)
        seen = row['saved'].replace(tzinfo=timezone.utc) if row['saved'] else None
        meta = dict(day=row['signal_day'],source_revision=int(row['rating_pin']),
                    job_id=job.id,created_at=job.created_at.isoformat(),gain_pp=None)
        if fixed and (job.status in jobs.ACTIVE or job.updated_at > cutoff or (seen and seen > cutoff)):
            # The mutable job row cannot prove its exact earlier execution stage.
            yield dict(**meta,status='submitted')
        elif job.updated_at > cutoff or (seen and seen > cutoff):
            yield dict(**meta,status='unknown')
        elif job.status != 'succeeded' or not seen:
            yield dict(**meta,status=job.status if job.status!='succeeded' else 'unknown')
        else:
            rid, record = result(job)
            if record.completed_at > cutoff:
                yield dict(**meta,status='unknown')
                continue
            source, archived = scoring.earlier_validation(report,record.packet.through)
            scored = scoring.score_result(plan,record,seen,source)
            if archived:
                scored['archived_validation_revision'] = archived
            yield {**meta, **scored, 'result_revision':rid}


def intervals(grouped, minimum):
    out = {}
    for size in (20, 60):
        count = len(grouped)
        state = ('insufficient' if count < minimum else 'degenerate' if count <= size else
                 'sensitivity_only' if count < 3*size else 'available')
        ci = date_block_interval(grouped, minimum_dates=minimum, block=size, samples=1000, date_weighted=True)
        out[str(size)] = dict(status=state, full_blocks=count//size, interval=ci)
    return out


def summarize(plan, cutoff, through, by_day, closes, blocked):
    cal = ratings.calendar()
    first, last = scoring.plan_dates(plan)
    grid, grouped, results = [], {}, []
    for d in cal.sessions_in_range(first,last).date:
        entry = cal.next_session(d).date()
        due = cal.session_offset(entry,plan.horizon).date()
        closed = cutoff >= cal.session_close(d)
        deadline = cutoff >= cal.session_close(entry)
        matured = due <= through and cutoff >= cal.session_close(due)
        revision = closes.get(d)
        row = dict(day=str(d),entry=str(entry),due=str(due),source_revision=revision,
                   status='future',deadline_passed=deadline,matured=matured,delivered=False,
                   attempts=0,gain_pp=None)
        candidates = []
        for item in by_day.get(str(d), []):
            if item['source_revision'] == revision:
                candidates.append(dict(item))
            elif item.get('result_revision'):
                results.append({**item,'status':'exploratory','gain_pp':None})
        row['attempts'] = len(candidates)
        row['jobs'] = [c['job_id'] for c in candidates]
        selected = None
        for item in candidates:
            if item['status'] in ('pending','missing_prices','observed'):
                if item['entry'] != str(entry) or item['due'] != str(due):
                    item.update(status='window_mismatch',gain_pp=None)
                elif selected:
                    item.update(status='duplicate',gain_pp=None)
                else:
                    selected = item
            if item.get('result_revision'):
                results.append(item)
        if selected:
            row.update(selected,delivered=True)
            if row['status']=='observed':
                grouped[row['entry']] = [row['gain_pp']]
        elif candidates:
            newest = max(candidates,key=lambda item:item['created_at'])
            row.update(status=newest['status'],job_id=newest['job_id'])
            if deadline and (row['status'] in jobs.ACTIVE or row['status']=='submitted'):
                row['status']='expired'
        elif closed:
            if d in blocked:
                row.update(status='blocked_data',**blocked[d])
            elif revision:
                row['status']='unknown' if deadline else 'awaiting_task'
            elif d > through:
                row['status']='awaiting_validation'
            else:
                row['status']='no_official' if deadline else 'awaiting_close'
        grid.append(row)
    observed = [r for r in grid if r['status']=='observed']
    changed = [r for r in observed if r['overlap'] < plan.keep]
    def average(rows):
        return round(mean(r['gain_pp'] for r in rows),6) if rows else None
    diagnostics = intervals(grouped,plan.minimum_dates)
    legacy = {n:v['interval'] for n,v in diagnostics.items()} if len(grouped)>=plan.minimum_dates else None
    finished = [r for r in grid if r['deadline_passed']]
    return dict(window=[str(first),str(last)],opportunities=grid,dates=len(grouped),rows=results,
                counts=dict(Counter(r['status'] for r in grid)),deadline_dates=len(finished),
                delivered_dates=sum(r['delivered'] for r in finished),due_dates=sum(r['matured'] for r in grid),
                gain_pp=average(observed),different_dates=len(changed),same_dates=len(observed)-len(changed),
                different_gain_pp=average(changed),ci95=legacy,intervals=diagnostics,
                max_abs_daily_gain_pp=max((abs(r['gain_pp']) for r in observed),default=None))


def monitor(report, registration_revision=None, *, fixed=False):
    cutoff = report.generated_at if fixed else datetime.now(timezone.utc)
    enrolled = enrollment(registration_revision,cutoff)
    if enrolled is None:
        return dict(version=VERSION,status='unregistered', rows=[], opportunities=[], dates=0, gain_pp=None,
                    validated_predictive_edge=False,probability_up=None,visible_at=cutoff.isoformat(),fixed=fixed)
    pin, plan = enrolled
    by_day = defaultdict(list)
    first,last = scoring.plan_dates(plan)
    closes = dict(report.paper_closes)
    blocked = {}
    if cutoff >= ratings.calendar().session_close(first):
        for item in attempts(plan,report,cutoff,fixed=fixed):
            by_day[item['day']].append(item)
        days = list(ratings.calendar().sessions_in_range(first,last).date)
        keys = {gap_key(pin,d):d for d in days}
        for key,(rid,_,gap) in resources_at(list(keys),Gap,cutoff).items():
            blocked[keys[key]] = dict(gap_revision=rid,reasons=gap['reasons'])
        for day in days:
            if day not in closes and (report.data_through-day).days > report.plan.settings.lookback_days:
                past, _ = scoring.earlier_validation(report,day)
                if day in past.paper_closes:
                    closes[day]=past.paper_closes[day]
    return dict(version=VERSION,status='monitoring', registration_revision=pin,
                plan=plan.model_dump(mode='json'), visible_at=cutoff.isoformat(),fixed=fixed,
                validated_predictive_edge=False, probability_up=None,
                **summarize(plan,cutoff,report.data_through,by_day,closes,blocked))


def board(revision=None,registration_revision=None):
    pin,report = scoring.v4.read_validation(revision)
    from .research_validation import LATEST
    with jobs.database() as conn, conn.cursor() as cur:
        cur.execute("SELECT JSON_UNQUOTE(JSON_EXTRACT(payload_json,'$.revision')) FROM msr_v1_resource "
                    "WHERE resource_key=%s AND id=%s",(LATEST,pin))
        alias = cur.fetchone()
    return dict(validation_revision=pin,source_report_revision=int(alias[0]) if alias and alias[0] else pin,
                through=str(report.data_through),generated_at=report.generated_at.isoformat(),
                **monitor(report,registration_revision,fixed=revision is not None))
