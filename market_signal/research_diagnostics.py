"""Research 4.1. Read-only evidence checks alongside the original scoring protocol."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from statistics import mean

from . import experiment_scoring, falsifiers, model_experiments as experiments
from . import ratings, research_v4, research_metrics
from .resource_store import resources_at
from .verified_outcomes import Prices

VERSION = 'research-diagnostics/4.1.0'


def direction(grade):
    return (grade > 3) - (grade < 3)


def changes(c, d, outcome):
    if c is None or d is None:
        return dict(change='unrated', gain_pp=None)
    kind = research_metrics.change(c, d, outcome)['change']
    gain = None if outcome is None else round((direction(d)-direction(c))*outcome, 6)
    return dict(change=kind, gain_pp=gain)


def pair_summary(rows):
    grouped = defaultdict(list)
    for row in rows:
        if row['gain_pp'] is not None:
            grouped[row['entry']].append(row['gain_pp'])
    return dict(targets=len(rows), dates=len(grouped), observed=sum(map(len,grouped.values())),
                gain_pp=round(mean(mean(v) for v in grouped.values()),6) if grouped else None,
                avoided=sum(r['change']=='to_neutral' and (r['gain_pp'] or 0)>0 for r in rows),
                missed=sum(r['change']=='to_neutral' and (r['gain_pp'] or 0)<0 for r in rows),
                transitions=dict(Counter(r['change'] for r in rows)))


def compare_arms(plan, entries, origins, prices):
    """New side calculation. Every neutral pair remains in its own scope and date."""
    grouped = defaultdict(list)
    rows = []
    for entry, grades in sorted(entries.items()):
        due = ratings.calendar().session_offset(entry,plan.primary_horizon).date()
        origin = origins[entry]
        for symbol in plan.symbols:
            c,d = (grades.get(k,{}).get(symbol) for k in ('C','D'))
            scope = origin['scopes'].get(symbol,'unrated')
            window = prices.window(symbol,entry,due) if None not in (c,d) else dict(status='unrated',result_pct=None)
            result = changes(c,d,window['result_pct'])
            row = dict(symbol=symbol, scope=scope, entry=str(entry), due=str(due), c=c,d=d,
                       source_revision=origin['source_revision'], window=window, **result)
            grouped[scope].append(row)
            rows.append(row)
    return dict(rows=rows,scopes={name:pair_summary(items) for name,items in grouped.items()},
                changes=dict(Counter(r['change'] for r in rows)),
                coverage=dict(Counter(r['window']['status'] for r in rows)))


def paired_checks(prices):
    report = prices.report
    cutoff = report.generated_at
    stored = resources_at([experiments.LATEST],experiments.ExperimentBoard,cutoff).get(experiments.LATEST)
    old = {r['id']:r for r in stored[2]['summaries']} if stored else {}
    out = []
    for plan in experiments._resources(experiments.PREFIX,experiments.ExperimentPlan,cutoff=cutoff):
        if (plan.model_version != report.plan.model_version or plan.registered_at>cutoff or
                plan.protocol!=experiments.protocol_for(plan)):
            continue
        runs = experiments._resources(experiments.VERSION+'/'+plan.id+'/',experiments.ExperimentRun,
                                      with_id=True,cutoff=cutoff)
        origins = {}
        entries,summary,_ = experiment_scoring.frozen_entries(
            plan,runs,experiments.digest(experiments.plan_payload(plan)),provenance=origins,cutoff=cutoff)
        comparison = compare_arms(plan,entries,origins,prices)
        outcome = experiment_scoring.outcome_reader(report.data_through,{},verified=prices)
        checked = experiment_scoring.score_pair(plan,'D','C',entries,report.data_through,
                                                outcome,experiments.paired_date_interval,False)
        reference = old.get(plan.id,{}).get('pairs',{}).get('D-C')
        out.append(dict(id=plan.id,comparison=plan.comparison,registered=reference,
                        registered_revision=stored[0] if reference else None,
                        registered_through=stored[2]['through'] if reference else None,
                        verified=checked, entries=summary['entry_dates'],
                        origins={str(d):v for d,v in origins.items()}, **comparison))
    return out


def macro_clock(records, cutoff):
    """Never credit a window that elapsed before a verified, locally seen actual."""
    rows = []
    for r in records:
        def stamp(key):
            value = r.get(key)
            if not value:return None
            try:
                t = datetime.fromisoformat(value)
            except (ValueError, TypeError):
                return None
            return t if t.utcoffset() is not None else None
        release, seen, forecast, available = map(stamp,('release_at','first_actual_seen_at',
                                                        'forecast_seen_at','available_at'))
        if not release or release>cutoff:continue
        before = bool(forecast and forecast<release and r.get('forecast_status')=='captured_before_release'
                      and r.get('pre_release_forecast') is not None)
        lag = (seen-release).total_seconds() if seen and release<=seen<=cutoff else None
        usable = bool(before and lag is not None and available and available<=cutoff and r.get('unit')
                      and r.get('multiplier') not in (None,'') and r.get('first_actual') is not None
                      and r.get('surprise') is not None and not r.get('source_disagreement')
                      and not r.get('historical_import'))
        ready = (max(seen,available)-release).total_seconds() if usable else None
        rows.append(dict(name=r.get('name'),code=r.get('code'),release_at=release.astimezone(timezone.utc).isoformat(),
                         actual_id=r.get('first_actual_fact_id'),forecast_id=r.get('forecast_fact_id'),
                         pre_release=before,usable=usable,nonzero=usable and r['surprise']!=0,
                         observed_seconds=round(lag,3) if lag is not None else None,
                         usable_seconds=round(ready,3) if ready is not None else None,
                         within_15m=usable and ready<=900,within_60m=usable and ready<=3600))
    return dict(records=len(rows),rows=rows,eligible_instants=len({r['release_at'] for r in rows if r['usable']}),
                nonzero_instants=len({r['release_at'] for r in rows if r['nonzero']}),
                **{k:sum(r[k] for r in rows) for k in ('pre_release','usable','within_15m','within_60m')})



def evaluate_condition(spec,entry,prices):
    cal = ratings.calendar()
    due = cal.session_offset(entry,spec.sessions).date()
    reader = prices.for_dates(entry,due)
    window = reader.window(spec.symbol,entry,due)
    if window['status']=='observed':
        from .validation_models import ClosingCapture
        capture = ClosingCapture(start=entry,end=due,fetched_at=reader.report.generated_at,
                                 closes={s:reader.closes[s] for s in (spec.symbol,spec.benchmark)})
        status,_ = falsifiers.price_test(spec.rule(),list(cal.sessions_in_range(entry,due).date),
                                        capture,reader.report.source_price_revisions)
    else:
        status = window['status']
    return dict(symbol=spec.symbol,condition=spec.model_dump(mode='json'),status=status,window=window)


def historical_condition(card,entry,prices):
    spec = falsifiers.explicit_condition(card)
    if not spec:return None
    return dict(original=card.falsifier,cohort='historical_reinterpretation',
                **evaluate_condition(spec,entry,prices))


def thesis_checks(prices):
    """The later of submission and storage must precede entry. Never edit an issued rule."""
    from datetime import date
    from . import research_jobs, research_runs
    cutoff=prices.report.generated_at
    with research_jobs.database() as conn, conn.cursor() as cur:
        cur.execute("SELECT j.job_id,r.first_seen_at_utc FROM msr_v1_analysis_job j "
                    "JOIN msr_v1_resource r ON j.result_revision=r.id AND r.resource_key=j.result_key "
                    "WHERE j.status='succeeded' AND j.model_version=%s "
                    "AND JSON_UNQUOTE(JSON_EXTRACT(j.task_json,'$.operation'))='thesis_review' "
                    "AND r.first_seen_at_utc<=%s ORDER BY r.first_seen_at_utc,r.id",
                    (research_v4.VERSION,cutoff.astimezone(timezone.utc).replace(tzinfo=None)))
        jobs=cur.fetchall()
    checks=[]
    seen=set()
    for job_id,first_seen in jobs:
        rev,record=research_runs.result(research_jobs.get_job(job_id))
        received=max(first_seen.replace(tzinfo=timezone.utc),record.completed_at)
        if received>cutoff:continue
        q=record.packet.question
        spec=record.judgment.condition
        entry=date.fromisoformat(record.packet.facts['entry'])
        key=(q.symbol,entry,record.engine)
        cohort='historical' if received>=ratings.calendar().session_close(entry) else (
            'duplicate' if key in seen else 'prospective_review')
        if cohort=='prospective_review':seen.add(key)
        checked=evaluate_condition(spec,entry,prices) if spec else dict(status='qualitative')
        checks.append(dict(job_id=job_id,symbol=q.symbol,source_revision=q.source_revision,
                           result_revision=rev,received_at=received.isoformat(),cohort=cohort,
                           **{k:v for k,v in checked.items() if k!='symbol'}))
    return checks


def candidate_quarter(rows):
    """A missing actual alone does not prove a release is still in the future."""
    ordered={}
    for item in rows:
        match=re.fullmatch(r'Q([1-4]) (20[0-9]{2})',item.get('period') or '')
        if not match:return None
        period=(int(match[2]),int(match[1]))
        if period in ordered:return None
        ordered[period]=item
    reported=[p for p,item in ordered.items() if item.get('actual_eps_gaap') is not None]
    eligible=[p for p,item in ordered.items() if item.get('actual_eps_gaap') is None
              and (not reported or p>max(reported))]
    return ordered[min(eligible)] if eligible else None


def eps_delta(row,history,check,start,end):
    if not history:return None,'no_snapshot'
    if not row or not row.get('currency'):return None,'unknown_period'
    comparable=[r for r in history if (r.get('period'),r.get('currency'))==(row['period'],row['currency'])]
    if len(comparable)!=1 or comparable[0].get('actual_eps_gaap') is not None:return None,'rollover'
    if not check or check.source_gaps or any(
            start<f.day<=end and ('split' in f.kind or f.result!='confirmed') for f in check.findings):
        return None,'uncertain_basis'
    days=list(ratings.calendar().sessions_in_range(start,end).date)
    invalid=set(check.blocked_days)|set(check.rejected)
    if any(d not in check.pairs or d in invalid for d in days) or set(days[1:]).intersection(check.blocked_edges):
        return None,'uncertain_basis'
    try:
        a,b=[Decimal(str(r.get('estimate_eps_gaap'))) for r in (row,comparable[0])]
        if not a.is_finite() or not b.is_finite():return None,'no_estimate'
        return str(a-b),'compared'
    except InvalidOperation:return None,'no_estimate'


def earnings_history(book,prices):
    day=book.source_session
    past={}
    for n in (1,5,20):
        prior=ratings.calendar().session_offset(day,-n).date()
        pin=prices.report.paper_closes.get(prior)
        earlier=ratings.saved_rating(revision=pin) if pin else None
        if earlier and (earlier.model_version!=book.model_version or earlier.source_session!=prior
                        or max(earlier.published_at,earlier.first_seen_at)>=book.published_at):
            earlier=None
        past[str(n)]=(prior,earlier)
    rows=[]
    for symbol,series in (book.evidence.get('earnings') or {}).items():
        if book.evidence.get('product_types',{}).get(symbol)!='stock':continue
        current=candidate_quarter(series)
        windows={}
        for n,(prior,earlier) in past.items():
            history=(earlier.evidence.get('earnings') or {}).get(symbol) if earlier else []
            check=prices.board.checks.get(symbol) if prices.board else None
            change,status=eps_delta(current,history,check,prior,day)
            windows[n]=dict(day=str(prior),revision=earlier.revision_id if earlier else None,status=status,delta=change)
        rows.append(dict(symbol=symbol,period=(current or {}).get('period'),currency=(current or {}).get('currency'),
                         estimate=(current or {}).get('estimate_eps_gaap'),windows=windows))
    return dict(source_revision=book.revision_id,day=str(day),rows=rows)


def official_checks(prices):
    report = prices.report
    checks = (report.falsifier_audit or {}).get('checks',[])
    rows, last = [], None
    for day,revision in sorted(report.paper_closes.items())[-12:]:
        edition = ratings.saved_rating(revision=revision)
        if edition.model_version!=report.plan.model_version or max(edition.first_seen_at,edition.published_at)>report.generated_at:
            continue
        original = {r['symbol']:r for r in checks if r['source_revision']==revision}
        parsed = []
        for card in edition.cards:
            if original.get(card.id,{}).get('status')!='text_only':continue
            preview = historical_condition(card,edition.trend_comparison.entry_date,prices)
            if preview:parsed.append(preview)
        rows.append(dict(day=str(day),source_revision=revision,checked=len(original),
                         text_only=sum(c['status']=='text_only' for c in original.values()),
                         compiled=sum(c.get('rule') is not None for c in original.values()),historical=parsed))
        last = edition
    macro = None
    if last and last.evidence.get('as_of'):
        cutoff = min(last.published_at,datetime.fromisoformat(last.evidence['as_of']))
        obs = (last.evidence.get('macro_factors') or {}).get('release_quality',[])
        macro = dict(source_revision=last.revision_id,cutoff=cutoff.isoformat(),**macro_clock(obs,cutoff))
    return rows,macro,earnings_history(last,prices) if last else None


def board(revision=None):
    from . import risk_monitor
    pin,report = research_v4.read_validation(revision)
    prices = Prices(pin,report)
    checks,macro,earnings = official_checks(prices)
    return dict(version=VERSION,through=str(report.data_through),generated_at=report.generated_at.isoformat(),
                validation_revision=pin,quality_revision=report.price_quality_revision,
                rating_version=report.plan.model_version,official=checks,macro=macro,earnings=earnings,
                risk=risk_monitor.board(prices,fixed=revision is not None),theses=thesis_checks(prices),
                pairs=paired_checks(prices),probability_up=None,validated_predictive_edge=False)
