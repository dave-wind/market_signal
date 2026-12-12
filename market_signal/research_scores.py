"""Separate, read-only v4 scores. Never replace registered validation/1.0 summaries."""
from collections import Counter,defaultdict
from datetime import datetime, timezone
from statistics import mean
from pydantic import AwareDatetime

from . import research_v4 as v4, research_jobs as jobs, ratings
from .evidence_contract import Contract
from .macro_commentary import load_agent
from .analysis_control import settings
from .research_metrics import selection_scores
from .research_validation import daily_unique
from .resource_store import committed_resource, read_resource, ResourceUnavailable

PROTOCOL='sector-selection/1.0'


class Plan(Contract):
    version: str
    registered_at: AwareDatetime
    engine: str
    provider: str
    rating_version: str
    model_version: str
    sectors: list[str]
    keep: int
    horizon: int
    sessions: int
    minimum_dates: int
    metric: str


def plan_key():
    return PROTOCOL+'/'+v4.digest([v4.VERSION,ratings.VERSION,settings().mode,load_agent().model])


def registration(create=False):
    key=plan_key()
    def make():
        return Plan(version=PROTOCOL,registered_at=datetime.now(timezone.utc),engine=load_agent().model,
                    provider=settings().mode,rating_version=ratings.VERSION,model_version=v4.VERSION,
                    sectors=sorted(v4.sectors()),keep=v4.settings().selection_size,horizon=20,
                    sessions=120,minimum_dates=60,metric='date_equal_signed_excess_difference_pp').model_dump(mode='json')
    if create:read_resource(key,make,Plan,None)
    revision,_,raw=committed_resource(key,Plan)
    plan=Plan.model_validate(raw)
    if {**make(),'registered_at':raw['registered_at']}!=raw:
        raise ResourceUnavailable('行业对照实验参数已变，请升级版本')
    return revision,plan


def plan_dates(plan):
    cal=ratings.calendar()
    first=cal.date_to_session(plan.registered_at.astimezone(ratings.NY).date(),direction='next')
    if cal.session_close(first)<=plan.registered_at:first=cal.next_session(first)
    return first.date(),cal.session_offset(first,plan.sessions-1).date()


def tick(now,day):
    """Only new delivered closes can enter. No automatic historical replay or synthetic answers."""
    from .research_stability import delivered_closes
    from .research_runs import submit_packet
    from .manual_analysis import request_dispatch
    if not v4.settings().shadow_enabled:return
    pin,plan=registration(create=True)
    first,last=plan_dates(plan)
    if not first<=day<=last:return
    rev=delivered_closes(day,day).get(day)
    if not rev:return
    book=ratings.saved_rating(revision=rev)
    if (book.model_version!=plan.rating_version or book.source_session!=day or
        min(book.published_at,book.first_seen_at)<plan.registered_at or
        now>=ratings.calendar().session_close(book.trend_comparison.entry_date)):
        return
    question=v4.SectorSelection(operation='sector_selection',source_revision=rev)
    from .opportunities import record_gap
    try:
        packet=v4.prepare(question)
    except (ValueError,LookupError,ResourceUnavailable):
        record_gap(pin,day,rev,['未能核对收盘版或冻结资料'])
        raise
    if packet.gaps:
        record_gap(pin,day,rev,packet.gaps)
        return
    task=submit_packet(packet)
    if task.status in jobs.ACTIVE and plan.provider=='codex':request_dispatch(task.id)
    return task


def _summary(rows):
    paired=[r for r in rows if r.ai_correct is not None and r.baseline_correct is not None]
    by_day=defaultdict(list)
    for r in paired:by_day[r.entry_date].append(int(r.ai_correct)-int(r.baseline_correct))
    direction=[r for r in rows if r.ai_direction and r.price_baseline_direction]
    return dict(targets=len(rows),observed=sum(r.result_pct is not None for r in rows),
                dates=len({r.entry_date for r in rows}),neutral=sum(not r.ai_direction for r in rows),
                momentum_same=sum(r.ai_direction==r.price_baseline_direction for r in direction),
                momentum_opposite=sum(r.ai_direction!=r.price_baseline_direction for r in direction),
                paired=len(paired),paired_dates=len(by_day),
                paired_delta_pp=round(100*mean(mean(v) for v in by_day.values()),4) if by_day else None,
                sources=dict(Counter(str(r.source_revision) for r in rows)))


def cohorts(report,model_version):
    rows=[r for r in report.checkpoints if r.prospective and r.model_version==model_version and r.horizon==20]
    close_ids=set(report.paper_closes.values())
    official=[r for r in rows if r.source_revision in close_ids]
    last=daily_unique(rows)
    latest={(r.entry_date,r.symbol):r for r in last}
    differences=[]
    for r in official:
        b=latest[(r.entry_date,r.symbol)]
        if r.source_revision!=b.source_revision:
            differences.append(dict(symbol=r.symbol,entry=str(r.entry_date),official=r.source_revision,
                latest=b.source_revision,official_grade=r.grade,latest_grade=b.grade,changed=r.grade!=b.grade))
    return dict(model_version=model_version,official=_summary(official),latest=_summary(last),
                other_editions=_summary(daily_unique([r for r in rows if r.source_revision not in close_ids])),
                substituted=len(differences),grade_changes=[v for v in differences if v['changed']],
                close_revisions={str(d):i for d,i in report.paper_closes.items() if any(r.source_revision==i for r in official)})


def score_result(plan,record,seen,report):
    """The actual first receipt must precede the entry close. Keep missed and pending runs visible."""
    packet=record.packet
    day=packet.through
    origin=packet.revisions['rating']
    decision=max(record.completed_at,seen)
    note=dict(source_revision=origin,day=str(day),completed_at=decision.isoformat(),status='exploratory',gain_pp=None)
    first,last=plan_dates(plan)
    if (record.provider!=plan.provider or record.engine!=plan.engine or record.model_version!=plan.model_version or
        packet.model_version!=plan.model_version or not first<=day<=last or report.paper_closes.get(day)!=origin or
        packet.facts['keep']!=plan.keep or sorted(packet.facts['sectors'])!=plan.sectors or
        datetime.fromisoformat(packet.facts['source_available_at'])<plan.registered_at):
        return note
    points={x.symbol:x for x in report.checkpoints if x.source_revision==origin and x.prospective and
            x.horizon==plan.horizon and x.model_version==plan.rating_version and x.symbol in plan.sectors}
    if sorted(points)!=plan.sectors or len({(x.entry_date,x.due_date,x.source_sha256) for x in points.values()})!=1:
        return {**note,'status':'missing_targets'}
    sample=next(iter(points.values()))
    note.update(entry=str(sample.entry_date),due=str(sample.due_date))
    if decision>=ratings.calendar().session_close(sample.entry_date):
        return {**note,'status':'late'}
    original={s:row['excess_20d_pp'] for s,row in packet.facts['sectors'].items()}
    if any(points[s].price_baseline_direction!=(1 if v>0 else -1) for s,v in original.items()):
        return {**note,'status':'baseline_mismatch'}
    chosen=[c.symbol for c in record.judgment.choices if c.keep]
    outcomes={s:p.result_pct if p.due_date<=report.data_through else None for s,p in points.items()}
    note.update(selection_scores(original,chosen,outcomes))
    note['status']='pending' if report.data_through<sample.due_date else 'missing_prices' if note['gain_pp'] is None else 'observed'
    return note


def earlier_validation(report,day):
    """A 120-session experiment plus maturity can outlive the 180-calendar-day active view."""
    from datetime import timedelta
    if day+timedelta(days=report.plan.settings.lookback_days)>=report.data_through:return report,None
    from .validation_models import ValidationBoard
    end=day+timedelta(days=report.plan.settings.lookback_days)
    with jobs.database() as conn,conn.cursor() as cur:
        cur.execute("SELECT id,resource_key FROM msr_v1_resource WHERE resource_key LIKE %s "
                    "AND RIGHT(resource_key,10) BETWEEN %s AND %s AND first_seen_at_utc<=%s "
                    "ORDER BY RIGHT(resource_key,10) DESC,id DESC LIMIT 1",
                    ('research-validation/%/'+report.plan.settings.protocol_version+'/'+report.plan.model_version+'/%',
                     str(day),str(end),report.generated_at.astimezone(timezone.utc).replace(tzinfo=None)))
        source=cur.fetchone()
    if not source:return report,None
    pin,key=source
    target=ValidationBoard.model_validate(committed_resource(key,ValidationBoard,pin)[2])
    if not day<=target.data_through<=end or target.plan.settings!=report.plan.settings:
        raise ResourceUnavailable('跨期验证归档口径不符')
    return target,pin


def shadow(report,registration_revision=None,*,fixed=False):
    from .opportunities import monitor
    return monitor(report,registration_revision,fixed=fixed)


def board(revision=None,model_version=None):
    pin,report=v4.read_validation(revision)
    version=model_version or report.plan.model_version
    return dict(through=str(report.data_through),validation_revision=pin,cohorts=cohorts(report,version),
                shadow=shadow(report,fixed=revision is not None),validated_predictive_edge=False,probability_up=None)
