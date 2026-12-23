"""Score first-published research windows against independent regular-close outcomes."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from math import sqrt
from random import Random
from statistics import mean, median

from . import equity_sessions, price_quality
from .ratings import calendar
from .resource_store import ResourceNotFound, ResourceUnavailable
from .turning_points import HORIZON, INTERVAL, VERSION, clean_prices, pct, phase_open
from . import turning_monitor as monitor

EVALUATION_DAYS = 35
MIN_EVENT_COVERAGE = .80
MIN_INTERVAL_DATES = 20


@lru_cache(maxsize=512)
def slots(day):
    cal = calendar()
    pre = phase_open(day, 'pre', cal)
    regular = cal.session_open(day).to_pydatetime()
    close = cal.session_close(day).to_pydatetime()
    bounds = [(phase_open(day,'overnight',cal),pre), (pre,regular), (regular,close), (close,close+timedelta(hours=4))]
    values = []
    for start,end in bounds:
        step = start.astimezone(timezone.utc) + INTERVAL
        while step <= end:
            values.append(step)
            step += INTERVAL
    return tuple(values)


def following_bar(published):
    local = published.astimezone(equity_sessions.NY).date()
    cal = calendar()
    d = cal.date_to_session(local, direction='next')
    # An overnight bar may already belong to tomorrow's exchange date.
    for day in (d.date(), cal.next_session(d).date()):
        result = next((t for t in slots(day) if t > published),None)
        if result:
            return result
    raise ValueError('无法确定下一交易窗口')


def bucket(value, scale, horizon):
    width = .5 * scale * sqrt(horizon)
    return 'up' if value > width else 'down' if value < -width else 'range'


def price_outcome(sample, horizon, windows, audit, now):
    day1,day5 = monitor.due_days(sample['published'])
    due = day1 if horizon == 1 else day5
    deadline = calendar().session_close(due).to_pydatetime()
    entry = following_bar(sample['published'])
    while entry <= now and entry < deadline:
        row = windows.get(entry)
        if row is None:
            state = 'awaiting_entry' if now < entry + INTERVAL + monitor.LAG else 'missing_entry'
            return {'status':state,'entry_at':entry,'due':due}
        _, _, window = row
        selected = [sample['call'].symbol,sample['call'].benchmark,sample['call'].market]
        tape = [window.tape.get(s) for s in selected]
        if all(t and t.current and t.current.start+INTERVAL == entry for t in tape):
            break
        # A missing provider response cannot establish that a later print was first.
        if any(t is None or not t.source_hash for t in tape):
            return {'status':'missing_entry','entry_at':entry,'due':due}
        entry = following_bar(entry)
    else:
        return {'status':'no_entry_before_close' if entry >= deadline else 'awaiting_entry','entry_at':entry,'due':due}
    result = {'status':'awaiting_close','entry_at':entry,'due':due,'entry_window_revision':row[0]}
    if due > audit.through or deadline > now:
        return result
    trade = equity_sessions.trading_day(entry-INTERVAL)
    # First forward-adjusted price must use the entry session's adjustment scale.
    cal = calendar()
    days = list(cal.sessions_in_range(trade,due).date)
    returns = []
    for symbol,t in zip(selected,tape):
        check = audit.checks.get(symbol)
        series = clean_prices(check, days)
        if not series or any(f.day == trade for f in check.findings):
            return {**result,'status':'missing_prices'}
        raw,adjusted = check.pairs[trade]
        denominator = t.current.close*adjusted/raw
        returns.append([pct(value,denominator) for d,value in zip(days,series)
                        if cal.session_close(d).to_pydatetime() > entry])
    own_path,ref_path,market_path = returns
    own,ref,market = own_path[-1],ref_path[-1],market_path[-1]
    relative_path = [a-b for a,b in zip(own_path,ref_path)]
    factors = sample['call'].factors
    def realized(path,scale):
        end_state = bucket(path[-1],scale,horizon)
        if end_state=='range' and any(bucket(v,scale,horizon)!='range' for v in path):
            return 'mixed'
        return end_state
    return {**result,'status':'observed','absolute_pct':round(own,5),'excess_pp':round(own-ref,5),
            'market_excess_pp':round(own-market,5),'absolute_state':realized(own_path,factors['absolute_vol_pct']),
            'relative_state':realized(relative_path,factors['relative_vol_pp'])}


def independent_turns(audit, symbol, bench, cal):
    """First new five-close relative extreme in a run, following opposite five-day drift."""
    days = audit.sessions
    values, outcomes = {}, {}
    for i in range(5,len(days)):
        span = days[i-5:i+1]
        a = clean_prices(audit.checks.get(symbol),span)
        b = clean_prices(audit.checks.get(bench),span) if bench else [1.]*len(span)
        if not a or not b:
            continue
        ratios = [x/y for x,y in zip(a,b)]
        sign = 1 if ratios[-1] > max(ratios[:-1]) else -1 if ratios[-1] < min(ratios[:-1]) else 0
        values[days[i]] = (sign,pct(a[-1],a[0])-pct(b[-1],b[0]))
        if i < 10 or not all(d in values for d in days[i-5:i]):
            continue
        opposite_setup = any(sign*values[d][1] < 0 for d in days[i-5:i])
        side = None
        if sign and values[days[i-1]][0] != sign and opposite_setup:
            side = 'up' if sign > 0 else 'down'
        outcomes[days[i]] = (cal.session_close(days[i]).to_pydatetime(), side)
    return outcomes


def block_interval(points):
    """Paired date counts, circular five-date blocks. Repeated intraday alerts share their day."""
    daily = defaultdict(list)
    for day,value in points:
        daily[day].append(int(value))
    counts = [(sum(v),len(v)) for _,v in sorted(daily.items())]
    n = len(counts)
    if n < MIN_INTERVAL_DATES:
        return None
    rng = Random(411)
    means = []
    for _ in range(600):
        selected = []
        while len(selected) < n:
            start = rng.randrange(n)
            selected.extend(counts[(start+i)%n] for i in range(5))
        hit,total = map(sum,zip(*selected[:n]))
        means.append(hit/total)
    means.sort()
    return [round(means[14],4),round(means[584],4)]


def confirmation_metrics(samples, truth, first_receipt, start_day, through, cal, *, absolute=False):
    alerts = []
    current = None
    for s in samples:
        call = s['call'].absolute_warning if absolute else s['call']
        if current and (call.state in ('invalidated','expired') or call.state == 'started'):
            current['ended'] = s['published']
            current = None
        if call.state == 'started':
            current = {'at':s['published'],'side':call.direction,'revision':s['revision'],'day':s['day'],
                       'phase':s['phase'],'expires':monitor.due_days(s['published'])[1], 'ended':None,
                       'status':'pending','lead_minutes':None,
                       'conditional_frequency':call.confirmation_frequency,'pooled_frequency':call.pooled_frequency,
                       'macro':macro_relation(s['call'])}
            alerts.append(current)
    good_ends = {s['end'] for s in samples if (s['call'].trend if absolute else s['call'].relative_trend) != 'insufficient'}
    events = []
    for day,(close,side) in sorted(truth.items()):
        if side is None or day < start_day or close <= first_receipt:
            continue
        left_day = cal.session_offset(day,-HORIZON).date()
        left = cal.session_close(left_day).to_pydatetime()
        expected = [t for d in cal.sessions_in_range(left_day,day).date for t in slots(d) if left < t <= close]
        good = sum(t in good_ends for t in expected)
        matching = [a for a in alerts if a['side']==side and a['status']=='pending' and left <= a['at'] < close
                    and day <= a['expires']
                    and (a['ended'] is None or a['ended'] >= close)]
        observable=bool(expected) and left>=first_receipt and good/len(expected)>=MIN_EVENT_COVERAGE
        event = dict(day=day,side=side,expected=len(expected),covered=good,eligible_for_miss_rate=observable)
        if matching:
            a = matching[0]
            a.update(status='hit',confirmed=day,lead_minutes=round((close-a['at']).total_seconds()/60,2))
            event.update(status='hit',revision=a['revision'])
            for duplicate in matching[1:]:
                duplicate['status'] = 'duplicate'
        elif not observable:
            event['status'] = 'unobservable'
        else:
            event['status'] = 'miss'
        events.append(event)
    for a in alerts:
        if a['status'] == 'pending' and a['expires'] <= through:
            first = monitor.due_days(a['at'])[0]
            complete = all(d in truth for d in cal.sessions_in_range(first,a['expires']).date)
            a['status'] = 'false_alert' if complete else 'unscorable'
    # Score only alert cohorts fully contained in the reporting interval. Events use their confirmation date.
    alerts_in_range = [a for a in alerts if a['day'] >= start_day]
    matured = [a for a in alerts_in_range if a['expires']<=through and a['status'] in ('hit','false_alert')]
    counts = Counter(a['status'] for a in alerts_in_range)
    event_counts = Counter(e['status'] for e in events)
    leads = [a['lead_minutes'] for a in matured if a['status']=='hit']
    n = len(matured)
    hits = sum(a['status']=='hit' for a in matured)
    caught=sum(e['status']=='hit' and e['eligible_for_miss_rate'] for e in events)
    missed=event_counts['miss']
    dated = [(a['day'],a['status']=='hit') for a in matured]
    summary = dict(alerts=len(alerts_in_range),hits=hits,early_hits=counts['hit']-hits,false_alerts=counts['false_alert'],pending=counts['pending'],
                   duplicate=counts['duplicate'],unscorable=counts['unscorable'],events_caught=caught,
                   missed=missed,unobservable_events=sum(not e['eligible_for_miss_rate'] for e in events),matured=n,
                   false_alarm_share=counts['false_alert']/n if n else None,
                   miss_rate=missed/(caught+missed) if caught+missed else None,
                   confirmation_rate=hits/n if n else None,
                   confirmation_rate_beta11=(hits+1)/(n+2) if n else None,
                   confirmation_rate_block95=block_interval(dated),median_lead_minutes=median(leads) if leads else None)
    return summary,alerts_in_range,events


def macro_relation(call):
    val = call.factors.get('macro_input')
    if val is None:
        return 'unavailable'
    if abs(val)<.1 or call.trend not in ('up','down'):
        return 'mixed'
    return 'supports' if (val>0) == (call.trend=='up') else 'opposes'


def sign_state(value):
    return 'up' if value>0 else 'down' if value<0 else 'range'


def walk_forward_alerts(alerts, through):
    """Only probabilities frozen in the initial, live publication can earn a Brier score."""
    evaluated = [a for a in alerts if a['status'] in ('hit','false_alert') and a['expires']<=through
                 and a['conditional_frequency'] is not None and a['pooled_frequency'] is not None]
    losses,base_losses = [],[]
    for a in evaluated:
        actual = int(a['status']=='hit')
        losses.append((a['conditional_frequency']-actual)**2)
        base_losses.append((a['pooled_frequency']-actual)**2)
    return dict(scored=len(losses),brier=mean(losses) if losses else None,
                pooled_brier=mean(base_losses) if base_losses else None)


def outcome_tables(samples,windows,audit,now,start_day):
    # One frozen decision per subject, exchange date and session avoids counting every refresh as an independent bet.
    selected = {}
    for s in samples:
        if s['day'] < start_day or s['call'].relative_trend == 'insufficient':
            continue
        selected.setdefault((s['day'],s['phase']),s)
    rows, grouped,paired = [],{},defaultdict(dict)
    for h in (1,5):
        count = Counter()
        by_phase = defaultdict(Counter)
        for s in selected.values():
            answer = price_outcome(s,h,windows,audit,now)
            count[answer['status']] += 1
            rows.append(dict(revision=s['revision'],published=s['published'],phase=s['phase'],horizon=h,**answer))
            if answer['status'] != 'observed':
                continue
            call = s['call']
            version=call.scenario_model_version or ('short-trend-scenarios/1.1' if call.phase_history else 'short-trend-scenarios/1.0')
            paired[(version,call.scenario,s['revision'])][h]=answer['absolute_state']
            rel = answer['relative_state']
            phase_counts = by_phase[s['phase']]
            phase_counts['observed'] += 1
            phase_counts['mixed'] += int(call.relative_trend=='mixed')
            for key,pred,label in [('relative',call.relative_trend,rel),('absolute',call.trend,answer['absolute_state']),
                                   ('absolute_persistence',sign_state(call.factors['prior_5d_absolute_pct']),answer['absolute_state']),
                                   ('persistence',sign_state(call.factors['prior_5d_relative_pp']),rel),
                                   ('sector_only',sign_state(call.factors['sector_pp']),rel),
                                   ('close_only',sign_state(call.factors['close_break']),rel)]:
                # Mixed is an abstention. Baselines on identical origins allow fair paired comparisons.
                basis=call.trend if key.startswith('absolute') else call.relative_trend
                if basis=='mixed' or pred=='mixed':
                    continue
                count[key+'_rated'] += 1
                count[key+'_hits'] += int(pred==label)
                if key=='relative':
                    phase_counts['hits'] += int(pred==label)
                if key in ('absolute','relative') and pred=='range':
                    count[key+'_range'] += 1
                    count[key+'_range_hits'] += int(label=='range')
        grouped[str(h)] = dict(counts=dict(count),sessions={k:dict(v) for k,v in by_phase.items()})
    transitions=defaultdict(Counter)
    for (version,scenario,_),states in paired.items():
        if 1 in states and 5 in states:
            transitions[(version,scenario)][(states[1],states[5])]+=1
    return grouped,rows,[dict(version=v,scenario=s,day1=a,day5=b,samples=n)
                         for (v,s),counts in transitions.items() for (a,b),n in sorted(counts.items())]


def summarize(frames,audit,group,symbol,now,first_day,enrolled=None):
    cal=calendar()
    samples=[]
    windows={w.end:(rid,seen,w) for rid,seen,w in frames if seen<=now}
    for rid,seen,w in sorted(windows.values(),key=lambda x:x[1]):
        call = w.calls.get(symbol)
        if call and call.cohort==group.cohort and not w.issue:
            samples.append(dict(revision=rid,published=seen,end=w.end,phase=w.phase,day=w.trade_day,call=call))
    bench = group.market if symbol == group.proxy else group.proxy
    valid_start = enrolled[1] if enrolled else min((s['published'] for s in samples), default=now)
    by_revision = {s['revision']:s for s in samples}
    def warning_history(absolute):
        truth = independent_turns(audit,symbol,None if absolute else bench,cal)
        stats,alerts,events = confirmation_metrics(samples,truth,valid_start,first_day,audit.through,cal,absolute=absolute)
        for alert in alerts[-30:]:
            s = by_revision[alert['revision']]
            alert['returns'] = {str(h):price_outcome(s,h,windows,audit,now) for h in (1,5)}
        return dict(statistics=stats,calibration=walk_forward_alerts(alerts,audit.through),
                    alerts=alerts[-30:][::-1],confirmations=events[-30:][::-1])
    outcomes,readings,scenarios = outcome_tables(samples,windows,audit,now,first_day)
    eligible = [s for s in samples if s['day']>=first_day]
    changes=[]
    last_state=None
    for sample in eligible:
        call=sample['call']
        state=(sample['phase'],call.scenario,call.relative_trend)
        if state != last_state:
            changes.append(dict(phase=state[0],scenario=state[1],relative_trend=state[2],
                                published=sample['published'],revision=sample['revision']))
            last_state=state
    coverage = {p:dict(observed=sum(s['phase']==p for s in eligible),
                        usable=sum(s['phase']==p and s['call'].relative_trend!='insufficient' for s in eligible),expected=0)
                for p in ('pre','regular','post','overnight')}
    if eligible or enrolled:
        first_end=max(enrolled[0] if enrolled else samples[0]['end'],phase_open(first_day,'overnight',cal))
        last_day = cal.date_to_session(now.astimezone(equity_sessions.NY).date(),direction='next').date()
        last_day = max(last_day,equity_sessions.trading_day(now) or last_day)
        for day in cal.sessions_in_range(first_day,last_day).date:
            for t in slots(day):
                if first_end <= t <= monitor.window_clock(now):
                    coverage[equity_sessions.session_at(t-INTERVAL)]['expected'] += 1
    return dict(from_day=first_day,through=audit.through,coverage=coverage,
                first_observed_at=enrolled[1] if enrolled and enrolled[1]<=now else None,trend_changes=changes[-24:][::-1],
                outcomes=outcomes,scenario_outcomes=scenarios,recent_outcomes=sorted(readings,key=lambda r:r['published'],reverse=True)[:16],
                absolute_warnings=warning_history(True),**warning_history(False),probability_up=None)


@lru_cache(maxsize=8)
def _report(symbol,group_json,last_window_revision,audit_day,audit_revision,end,cutoff):
    from .turning_points import Sector
    group=Sector.model_validate_json(group_json)
    cal=calendar()
    first=cal.session_offset(audit_day,1-EVALUATION_DAYS).date()
    shoulder=cal.session_offset(first,-(HORIZON+2)).date()
    start=phase_open(shoulder,'overnight',cal)
    frames=monitor.validation_windows(symbol,group.market if symbol==group.proxy else group.proxy,group.market,start,end)
    _,_,raw=price_quality.read_board(audit_day,audit_revision)
    audit=price_quality.Board.model_validate(raw)
    try:
        enrolled=monitor.enrollment(symbol,group.cohort)
    except LookupError:
        enrolled=None
    return summarize(frames,audit,group,symbol,cutoff,first,enrolled)


def freeze_calibration(call,group,prior_revision,day,audit_revision,end,issued):
    """Pin the observed labels and the audit used before a forecast is committed."""
    cal=calendar()
    earliest=cal.session_close(cal.session_offset(day,-9)).to_pydatetime()
    if not monitor.query_windows(end=earliest,latest=True):
        return
    history=_report(call.symbol,group.model_dump_json(),prior_revision,day,audit_revision,end,issued)
    for warning,report in ((call,history),(call.absolute_warning,history['absolute_warnings'])):
        if warning.state!='started':
            continue
        pool=[a for a in report['alerts'] if a['status'] in ('hit','false_alert') and a['side']==warning.direction
              and cal.session_close(a['expires']).to_pydatetime()<issued]
        matched=[a for a in pool if a['macro']==macro_relation(call)]
        if len({a['day'] for a in matched}) < 10:
            continue
        def frequency(rows):
            return (1+sum(a['status']=='hit' for a in rows))/(2+len(rows))
        warning.confirmation_frequency,warning.pooled_frequency=frequency(matched),frequency(pool)
        warning.training_revisions=[a['revision'] for a in matched]
        warning.training_audit=audit_revision


def view(symbol,through=None):
    plan=monitor.plan()
    group=monitor.selected_group(plan,symbol)
    if group is None and not through:
        group=monitor.extra_groups(plan).get(symbol)
        if group is None:return {'supported':False,'symbol':symbol,'model_version':VERSION}
    now=datetime.now(timezone.utc)
    cal=calendar()
    if through:
        day=cal.date_to_session(through,direction='previous').date()
        now=min(now,cal.session_close(day).to_pydatetime()+timedelta(hours=4,minutes=16))
        through=day
    last=monitor.query_windows(end=now+timedelta(minutes=1),latest=True)
    if last and last[0][1]>now:
        last=monitor.query_windows(end=last[0][2].end,latest=True)
    if group is None and last and last[0][1]<=now:
        group=last[0][2].extra_groups.get(symbol)
    if group is None:
        return {'supported':False,'symbol':symbol,'model_version':VERSION}
    phase=equity_sessions.session_at(now)
    result=dict(supported=True,symbol=symbol,model_version=VERSION,group=group.model_dump(mode='json'),
                phase=phase,checked_at=now,latest=None,first_alert=None,first_relative_alert=None,
                validation=None,probability_up=None)
    if not last or (not through and symbol not in last[0][2].calls and symbol in group.targets
                    and not monitor.selected_group(plan,symbol)):
        return result
    rid,seen,w=last[0]
    result['first_issued']={axis:monitor.first_issuance(symbol,group.cohort,rid,axis=='absolute')
                            for axis in ('absolute','relative')}
    call=w.calls.get(symbol)
    if call and call.cohort==group.cohort:
        result['latest']=dict(revision=rid,published_at=seen,end=w.end,phase=w.phase,trade_day=w.trade_day,
                              reference_day=w.reference_day,daily_revision=w.daily_revision,macro=w.macro,
                              events=w.events.get(symbol,[]),event_issue=w.event_issue,call=call,scenario=call.scenario,
                              stale=now>=w.end+INTERVAL+monitor.LAG or phase!=w.phase)
        for field,warning in [('first_alert',call.absolute_warning),('first_relative_alert',call)]:
            if not warning.origin:
                continue
            origin=last[0] if warning.origin==w.end else monitor.receipt_at(warning.origin)
            if origin:
                result[field]=dict(revision=origin[0],published_at=origin[1],
                                   call=origin[2].calls[symbol],phase=origin[2].phase)
    else:
        result['issue']=w.issue or '当前行业配置等待新窗口'
    try:
        from .research_validation import latest_closed
        revision,_,raw=price_quality.read_board(through or latest_closed(now))
    except ResourceNotFound:
        result['validation_issue']='最近已完成收盘的核验日线尚未入库'
        return result
    except ResourceUnavailable:
        result['validation_issue']='收盘核验记录暂不可读'
        return result
    day=date.fromisoformat(raw['through'])
    upper=min(now,w.end+timedelta(minutes=1))
    clock=min(now,max(seen,monitor.window_clock(now)+monitor.LAG))
    try:
        result['validation']=dict(audit_revision=revision,**_report(symbol,group.model_dump_json(),rid,day,revision,upper,clock))
    except ResourceUnavailable:
        result['validation_issue']='历史样本未通过读取或完整性核验'
    return result
