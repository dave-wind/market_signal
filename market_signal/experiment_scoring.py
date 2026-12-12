"""Score frozen runs by their actual first eligible regular close."""
from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from statistics import mean

from . import ratings, rating_review
from .price_windows import complete_return
from .research_db import connect_from_env
from .resource_store import latest_resource
from .validation_models import ClosingSeries


def outcome_reader(through, closes, *, verified=None):
    """The registered legacy score and the independent quality replay never share fallbacks."""
    @lru_cache(maxsize=128)
    def archive_dates(ticker):
        prefix='event-prices:v1:'+ticker+':'
        with connect_from_env() as conn, conn.cursor() as cur:
            cur.execute('SELECT DISTINCT resource_key FROM msr_v1_resource WHERE resource_key BETWEEN %s AND %s',
                        (prefix,prefix+str(through)))
            return {date.fromisoformat(key[len(prefix):]) for (key,) in cur.fetchall()}

    @lru_cache(maxsize=64)
    def archived(ticker,end):
        series=ClosingSeries.model_validate(latest_resource('event-prices:v1:'+ticker+':'+str(end),ClosingSeries))
        return series.closes if (series.symbol,series.end)==(ticker,end) else {}

    @lru_cache(maxsize=2048)
    def outcome(symbol,entry,due):
        if due>through:return None
        if verified is not None:
            return verified.window(symbol,entry,due)['result_pct']
        ticker='SPY.US' if symbol==ratings.MARKET else symbol
        sessions=list(ratings.calendar().sessions_in_range(entry,due).date)
        value=complete_return(closes.get(ticker,{}),closes.get('SPY.US',{}),sessions)
        if value is None:
            shared=archive_dates(ticker)&archive_dates('SPY.US')
            for end in sorted(day for day in shared if due<=day<=through):
                value=complete_return(archived(ticker,end),archived('SPY.US',end),sessions)
                if value is not None:
                    break
        if value is not None:
            absolute,benchmark=value
            return round(absolute if symbol==ratings.MARKET else absolute-benchmark,4)
    return outcome


def isolated_pair(run,plan):
    threads=set()
    for label in ('C','D'):
        arm=next((a for a in run.arms if a.arm==label),None)
        if not arm or arm.status!='complete' or not arm.edition:return 'incomplete'
        if (arm.edition.model!=plan.ai_model or arm.edition.model_version!=plan.model_version or
                {c.id for c in arm.edition.cards}!=set(plan.symbols)):return 'exploratory'
        expected=arm.edition.evidence.get('inference',{}).get('packet_sha256',[])
        if not expected or not arm.calls:return 'exploratory'
        for call in arm.calls:
            thread=call.get('thread_id')
            try:started=datetime.fromisoformat(call['started_at'])
            except (ValueError,KeyError,TypeError):return 'exploratory'
            if (not thread or thread in threads or not call.get('turn_id') or call.get('ephemeral') is not True or
                started.utcoffset() is None or not run.input.cutoff<=started<=arm.edition.published_at<=run.generated_at or
                call.get('model')!=plan.ai_model or call.get('provider')!='openai' or call.get('input_sha256') not in expected):
                return 'exploratory'
            threads.add(thread)
        if set(expected)!={c['input_sha256'] for c in arm.calls}:return 'exploratory'
    return 'verified'


def frozen_entries(plan, runs, fingerprint, *, provenance=None, cutoff=None):
    selected, coverage, costs, recent = {}, defaultdict(int), defaultdict(float), []
    count=excluded=0
    for revision,seen,run in runs:
        count+=1
        editions=[arm.edition for arm in run.arms if arm.edition]
        available=max(seen,run.generated_at,*(edition.published_at for edition in editions))
        if cutoff is not None and available>cutoff:
            excluded+=1
            continue
        entry=rating_review.first_entry(available,available)
        for arm in run.arms:
            coverage[arm.arm]+=int(arm.status=='complete')
            costs[arm.arm]+=arm.elapsed_seconds
        eligibility=isolated_pair(run,plan) if getattr(plan,'runner','api')=='codex-isolated' else 'registered'
        grades={arm.arm:{c.id:c.grade for c in arm.edition.cards if c.id in run.input.targets}
                for arm in run.arms if arm.edition and arm.status in ('complete','partial')}
        detail={'id':plan.id,'generated_at':run.generated_at.isoformat(),'eligibility':eligibility,
            'input_sha256':run.input.sha256,'entry_date':str(entry),
            'arms':[arm.model_dump(mode='json',include={'arm','status','training_dates','error','calls','elapsed_seconds'}) for arm in run.arms]}
        if getattr(plan,'runner','api')=='codex-isolated':
            detail.update(revision_id=revision,due_date=str(ratings.calendar().session_offset(entry,plan.primary_horizon).date()),
                          grades={s:{a:grades.get(a,{}).get(s) for a in ('A','C','D')} for s in plan.symbols})
        recent.append(((available,revision),detail))
        recent.sort(key=lambda item:item[0],reverse=True)
        del recent[5:]
        if (eligibility in ('incomplete','exploratory') or run.experiment_id!=plan.id or run.plan_sha256!=fingerprint or not plan.start<=entry<=plan.end
                or not plan.registered_at<=run.input.cutoff<=run.generated_at):
            excluded+=1
            continue
        rank=(available,revision)
        if entry not in selected or rank>selected[entry][0]:
            # Retain the entire winning input, including its absent and neutral grades.
            selected[entry]=(rank,grades)
            if provenance is not None:
                provenance[entry]=dict(source_revision=revision,input_sha256=run.input.sha256,
                                       available_at=available.isoformat(),
                                       scopes={c.id:c.scope for arm in run.arms if arm.arm=='C' and arm.edition
                                               for c in arm.edition.cards})
    summary={'runs':count,'coverage':dict(coverage),'elapsed_seconds':dict(costs),
             'entry_dates':len(selected),'excluded_runs':excluded,'superseded_runs':count-excluded-len(selected)}
    return {day:val[1] for day,val in selected.items()},summary,[detail for _,detail in recent]


def score_pair(plan, left, right, entries, through, outcome, interval, accepts_forecasts):
    cal=ratings.calendar()
    window=cal.sessions_in_range(plan.start,plan.end).date
    possible={day for day in window if day>through and accepts_forecasts}
    directional=set()
    grouped=defaultdict(list)
    control_lifts,candidate_lifts,tenfold_gap=defaultdict(list),defaultdict(list),defaultdict(list)
    compare_base=(left,right)==('D','C') and getattr(plan,'runner','api')=='codex-isolated'
    counts=dict(neutral_targets=0,incomplete_targets=0,awaiting_targets=0,missing_prices=0,flat_targets=0)
    for day, grades in entries.items():
        due=cal.session_offset(day,plan.primary_horizon).date()
        for symbol in plan.symbols:
            a=grades.get(left,{}).get(symbol)
            b=grades.get(right,{}).get(symbol)
            if a is None or b is None:
                counts['incomplete_targets']+=1
                continue
            if a==3 or b==3:
                counts['neutral_targets']+=1
                continue
            directional.add(day)
            if due>through:
                counts['awaiting_targets']+=1
            else:
                target=outcome(symbol,day,due)
                if target==0:
                    counts['flat_targets']+=1
                    continue
                if target is None:
                    counts['missing_prices']+=1
                else:
                    left_hit=int((a>3)==(target>0));right_hit=int((b>3)==(target>0))
                    grouped[day].append(left_hit-right_hit)
                    baseline=grades.get('A',{}).get(symbol)
                    if compare_base and baseline in (1,2,4,5):
                        base_hit=int((baseline>3)==(target>0))
                        control_lifts[day].append(right_hit-base_hit)
                        candidate_lifts[day].append(left_hit-base_hit)
                        tenfold_gap[day].append((left_hit-base_hit)-10*(right_hit-base_hit))
            possible.add(day)
    result={**counts,'directional_dates':len(directional),'max_possible_dates':len(possible),'dates':len(grouped),
            'accuracy_difference':mean(mean(values) for values in grouped.values()) if grouped else None,
            'ci95':interval(grouped) if len(grouped)>=plan.minimum_dates else None}
    if compare_base:
        def avg(days):return mean(map(mean,days.values())) if days else None
        mature=len(control_lifts)>=plan.minimum_dates
        control,candidate=avg(control_lifts),avg(candidate_lifts)
        ci=interval(control_lifts) if mature else None
        stable=bool(ci and ci[0]>0 and control>=0.01)
        result['matched_momentum']={'dates':len(control_lifts),'targets':sum(map(len,control_lifts.values())),
            'control_lift':control,'candidate_lift':candidate,'control_ci95':ci,
            'gain_multiple':candidate/control if stable else None,
            'tenfold_gap_ci95':interval(tenfold_gap) if stable else None}
    return result
