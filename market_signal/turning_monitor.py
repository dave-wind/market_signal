"""Collect registered four-session panels and expose their original database publication times."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
from types import SimpleNamespace
from pymysql import MySQLError

from . import equity_sessions, event_store, macro_factors, price_quality
from .context_provider import ProviderError
from .event_models import ResearchTask
from .market_context import ROOT
from .ratings import calendar
from .research_db import connect_from_env, _digest
from .resource_store import ResourceUnavailable, committed_resource, read_resource, resources_at
from .study import context_provider
from .turning_points import (INTERVAL, LAG, Bar, Call, Macro, Plan, Tape, VERSION, VOL_DAYS,
                             Window, advance, assess, select_tape)

UTC = timezone.utc
PREFIX = VERSION + '/window/'
CLOCK_FORMAT = '%Y-%m-%dT%H:%M'


def plan():
    return Plan.model_validate_json((ROOT / 'config/turning_points.json').read_bytes())


def clock_key(stamp):
    return stamp.astimezone(UTC).strftime(CLOCK_FORMAT)


def resource_key(spec):
    return PREFIX + spec.bucket


def window_clock(now):
    settled = (now - LAG).astimezone(UTC)
    return settled.replace(minute=15*(settled.minute//15), second=0, microsecond=0)


def request(now, through):
    end = window_clock(now)
    phase = equity_sessions.session(end - INTERVAL)
    if phase and phase == equity_sessions.session(end - equity_sessions.MINUTE):
        return ResearchTask(kind='turning-points', through=through, bucket=clock_key(end))
    return None


def due_days(instant):
    """First and fifth regular closes strictly after the supplied observation."""
    cal = calendar()
    day = cal.date_to_session(instant.astimezone(equity_sessions.NY).date(), direction='next')
    if cal.session_close(day).to_pydatetime() <= instant:
        day = cal.next_session(day)
    return day.date(), cal.session_offset(day, 4).date()


def query_windows(start=None, end=None, *, latest=False, with_calls=False):
    """Keys order by market window. Receipt time, not a candle label, is public availability."""
    low = PREFIX + (clock_key(start) if start else '')
    high = PREFIX + (clock_key(end) if end else '~')
    sql = ('SELECT id,first_seen_at_utc,payload_sha256,payload_json FROM msr_v1_resource '
           'WHERE resource_key >= %s AND resource_key < %s ')
    if with_calls:
        sql += "AND JSON_LENGTH(payload_json, '$.calls') > 0 "
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute(sql + 'ORDER BY resource_key ' + ('DESC LIMIT 1' if latest else 'ASC'), (low, high))
        rows = cur.fetchall()
    result = []
    for rid, seen, hashed, data in rows:
        if _digest(data) != hashed:
            raise ResourceUnavailable('拐点窗口档案摘要校验失败')
        result.append((rid, seen.replace(tzinfo=UTC), Window.model_validate_json(data)))
    return result


def receipt_at(end):
    low = end.astimezone(UTC)
    rows = query_windows(low, low+timedelta(minutes=1), latest=True)
    return rows[0] if rows else None


def validation_windows(symbol,bench,market,start,end):
    """Read just this leg and its entry prices. All archived payloads still pass their digest check."""
    symbols=list(dict.fromkeys((symbol,bench,market)))
    paths=['$.end','$.trade_day','$.phase','$.issue','$."calls"."'+symbol+'"']
    for s in symbols:
        paths.extend(['$."tape"."'+s+'".current','$."tape"."'+s+'".source_hash'])
    fields=','.join(['JSON_EXTRACT(payload_json,%s)']*len(paths))
    sql=('SELECT id,first_seen_at_utc,SHA2(payload_json,256)=payload_sha256,'+fields+
         ' FROM msr_v1_resource WHERE resource_key >= %s AND resource_key < %s ORDER BY resource_key')
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute(sql,(*paths,PREFIX+clock_key(start),PREFIX+clock_key(end)))
        rows=cur.fetchall()
    result=[]
    for rid,seen,intact,*fields in rows:
        if not intact:
            raise ResourceUnavailable('趋势验证窗口摘要异常')
        ending,day,phase,issue,call,*legs=[json.loads(s) if s is not None else None for s in fields]
        tape={s: SimpleNamespace(current=Bar.model_validate(b) if b else None,source_hash=h)
              for s,b,h in zip(symbols,legs[::2],legs[1::2])}
        w=SimpleNamespace(end=datetime.fromisoformat(ending),trade_day=date.fromisoformat(day),phase=phase,issue=issue,
                          calls={symbol:Call.model_validate(call)} if call else {},tape=tape)
        result.append((rid,seen.replace(tzinfo=UTC),w))
    return result


@lru_cache(maxsize=256)
def first_issuance(symbol,cohort,last_revision,absolute):
    subject='$."calls"."'+symbol+'"'
    state=subject+('.absolute_warning' if absolute else '')+'.state'
    sql=('SELECT id,first_seen_at_utc,JSON_UNQUOTE(JSON_EXTRACT(payload_json,%s)),'
         "JSON_UNQUOTE(JSON_EXTRACT(payload_json,'$.phase')) FROM msr_v1_resource "
         'WHERE resource_key >= %s AND resource_key < %s AND id<=%s '
         "AND JSON_UNQUOTE(JSON_EXTRACT(payload_json,%s))='started' "
         'AND JSON_UNQUOTE(JSON_EXTRACT(payload_json,%s))=%s ORDER BY first_seen_at_utc,id LIMIT 1')
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute(sql,(state[:-5]+'direction',PREFIX,PREFIX+'~',last_revision,state,subject+'.cohort',cohort))
        row=cur.fetchone()
    return dict(revision=row[0],published_at=row[1].replace(tzinfo=UTC),direction=row[2],phase=row[3]) if row else None


@lru_cache(maxsize=256)
def enrollment(symbol,cohort):
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute('SELECT source_as_of_utc,first_seen_at_utc FROM msr_v1_resource '
                    'WHERE resource_key >= %s AND resource_key < %s AND '
                    'JSON_UNQUOTE(JSON_EXTRACT(payload_json,%s))=%s ORDER BY resource_key LIMIT 1',
                    (PREFIX,PREFIX+'~','$."calls"."'+symbol+'".cohort',cohort))
        row=cur.fetchone()
    if row is None:
        raise LookupError('此样本尚未发布')
    return tuple(t.replace(tzinfo=UTC) for t in row)


def capture_tape(provider, symbol, end, cal):
    now = datetime.now(UTC)
    try:
        bars, raw_hash = provider.quarter_hour_history(symbol, end)
        return select_tape(bars, end, datetime.now(UTC), raw_hash, cal)
    except (ProviderError, ValueError, OSError) as exc:
        return Tape(received_at=max(now,datetime.now(UTC)), issue='15 分钟行情暂缺 · '+str(exc)[:120])


def macro_at(cutoff):
    visible = resources_at([macro_factors.KEY], macro_factors.MacroFactors, cutoff)
    if not visible:
        return Macro()
    revision, checked, raw = visible[macro_factors.KEY]
    stamp = datetime.fromisoformat(raw['as_of'])
    if stamp > cutoff or checked > cutoff:
        return Macro(revision=revision, status='unavailable')
    fresh=cutoff-checked <= timedelta(minutes=3)
    observed = [r for r in raw['factors'] if datetime.fromisoformat(r['observed_at']) <= cutoff]
    if len(observed) != len(raw['factors']):
        return Macro(revision=revision,as_of=stamp,checked_at=checked,status='unavailable')
    releases = [r for r in raw['release_quality'] if r.get('available_at') and datetime.fromisoformat(r['available_at']) <= cutoff]
    releases.sort(key=lambda r:r['available_at'], reverse=True)
    future = [r for r in raw['upcoming'] if r.get('release_at') and datetime.fromisoformat(r['release_at']) > cutoff]
    return Macro(revision=revision, as_of=stamp, checked_at=checked, status=raw['status'] if fresh else 'stale',
                 score=raw['state_score'] if fresh and raw['status'] != 'unavailable' else None,
                 outlook=raw['outlook'] if fresh else '上次宏观判断（本窗口未加权） · '+raw['outlook'],
                 factors=[{k:r[k] for k in ('id','name','dimension','value','unit','contribution','detail','observed_at')} for r in observed],
                 releases=[{k:r.get(k) for k in ('name','period','actual','unit','pre_release_forecast','available_at','fact_id')} for r in releases[:3]],
                 upcoming=[{k:r.get(k) for k in ('name','release_at','status')} for r in future[:3]])


def known_events(symbols, cutoff):
    events = event_store.events(as_of=cutoff, limit=100)
    active = [e for e in events if e.available_at <= cutoff and cutoff-e.available_at <= timedelta(days=7)
              and not e.superseded_fact_ids and e.information not in ('withdrawal','reprint') and e.category != 'macro']
    return {s: [dict(key=e.key, title=e.title, available_at=e.available_at.isoformat(),
                     kind=e.category, information=e.information, coverage=e.coverage, falsifier=e.falsifier)
                for e in active if s in e.subjects][:3] for s in symbols}


def extra_groups(settings):
    """Keep the original ETF cohorts unchanged. Each temporary stock gets a separate peer set."""
    from . import watchlist
    from .turning_points import Sector
    try:
        following=watchlist.list_followed()
    except ResourceUnavailable:
        return {}
    groups={g.proxy:g for g in settings.sectors}
    extra={}
    for item in following:
        if item.sector not in groups or selected_group(settings,item.symbol):continue
        g=groups[item.sector]
        extra[item.symbol]=Sector(**{**g.model_dump(),'targets':[item.symbol],
            'members':list(dict.fromkeys([*g.members,item.symbol])),
            'basis':g.basis+' 代表股单独打分，计算同业表现时排除自身。'})
    return extra


def _build(spec, end, settings, progress):
    now = datetime.now(UTC)
    if end > now:
        raise ValueError('尚未完成的窗口不能发布')
    location = equity_sessions.session(end-INTERVAL)
    if not location or location != equity_sessions.session(end-equity_sessions.MINUTE):
        raise ValueError('所选窗口跨越休市或交易时段')
    trade_day, phase = location
    cal = calendar()
    base = trade_day if phase == 'post' else cal.previous_session(trade_day).date()
    result = Window(end=end, evaluated_at=now, phase=phase, trade_day=trade_day, reference_day=base,
                    plan=settings, macro=Macro(), calls={})
    if now >= end+INTERVAL+LAG:
        result.issue = '任务抵达时窗口已过期，记为覆盖缺口'
        return result
    provider = context_provider()
    result.extra_groups=extra_groups(settings)
    symbols = sorted({s for group in settings.sectors for s in [group.proxy,group.market,*group.members]}
                     | set(result.extra_groups))
    progress('prices',18,'核验常规价格和同一时段的已完成行情')
    try:
        revision, daily = price_quality.verified_inputs(base, symbols)
        checks = daily.checks
        days = daily.sessions[-(VOL_DAYS+1):]
        result.daily_revision = revision
    except (ResourceUnavailable, ProviderError, ValueError):
        checks, days = {}, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        result.tape = dict(zip(symbols,pool.map(lambda s:capture_tape(provider,s,end,cal),symbols)))
    excluded = {}
    if base != trade_day:
        actions, gaps = price_quality.calendars(provider,symbols,trade_day,trade_day)
        for s in symbols:
            issues=list(gaps.get(s,[]))
            for day,entries in actions.get(s,{}).items():
                for a in entries:
                    kind={'dividend':'除息','split':'拆股'}.get(a['type'],a['type'])
                    issues.append(f'{day} {kind} · {a.get("content") or kind}')
            if issues:
                excluded[s]='跨日参考价隔离 · '+' / '.join(issues)
        result.price_exclusions=excluded
    progress('macro',62,'冻结当时可见的宏观背景和事件证据')
    context_at = datetime.now(UTC)
    try:
        result.macro = macro_at(context_at)
    except ResourceUnavailable:
        result.macro = Macro(status='unavailable')
    subjects = [(g,[g.proxy,*g.targets]) for g in settings.sectors]
    subjects.extend((g,[s]) for s,g in result.extra_groups.items())
    targets = [s for _,symbols_in_group in subjects for s in symbols_in_group]
    try:
        result.events = known_events(targets, context_at)
    except (ResourceUnavailable, MySQLError, OSError):
        result.event_issue = '结构化事件源暂缺'
    previous = query_windows(end=end, latest=True, with_calls=True)
    prev_calls = previous[0][2].calls if previous else {}
    published = datetime.now(UTC)
    result.evaluated_at = published
    if published >= end+INTERVAL+LAG:
        result.issue = '取数完成时已过窗口，只记录数据缺口'
        return result
    expiry = cal.session_close(due_days(published)[1]).to_pydatetime()
    for group,subjects_in_group in subjects:
        for symbol in subjects_in_group:
            call = assess(group,symbol,result.tape,checks,days,result.macro,excluded)
            prior = prev_calls.get(symbol)
            advance(call,prior if prior and prior.cohort == call.cohort else None,end,published,expiry)
            result.calls[symbol] = call
            if previous and result.daily_revision and (call.state=='started' or call.absolute_warning.state=='started'):
                from .turning_validation import freeze_calibration
                freeze_calibration(call,group,previous[0][0],base,result.daily_revision,end,published)
    result.evaluated_at=datetime.now(UTC)
    if result.evaluated_at >= end+INTERVAL+LAG:
        result.calls={}
        result.issue='决策归档前窗口过期，记为覆盖缺口'
    elif due_days(result.evaluated_at)[1] != expiry.astimezone(equity_sessions.NY).date():
        actual_expiry=cal.session_close(due_days(result.evaluated_at)[1]).to_pydatetime()
        for call in result.calls.values():
            for warning in (call,call.absolute_warning):
                if warning.state=='started':
                    warning.expires_at=actual_expiry
    return result


def publish(spec, *, progress=None):
    settings = plan()
    end = datetime.strptime(spec.bucket, CLOCK_FORMAT).replace(tzinfo=UTC)
    plan_key = VERSION + '/plan/' + event_store.digest(settings.model_dump(mode='json'))
    read_resource(plan_key,lambda:settings.model_dump(mode='json'),Plan,None)
    notify = progress or (lambda *args: None)
    return read_resource(resource_key(spec),lambda:_build(spec,end,settings,notify).model_dump(mode='json'),Window,None,
                         source_as_of=lambda raw:datetime.fromisoformat(raw['end']))


def collect_loop(stop):
    """A slow rating or backtest must never occupy the quarter-hour collection slot."""
    from .research_validation import latest_closed
    done = None
    while not stop.is_set():
        now = datetime.now(UTC)
        try:
            spec = request(now, latest_closed(now))
            if spec and spec.bucket != done:
                publish(spec)
                done = spec.bucket
        except Exception as exc:
            logging.getLogger('uvicorn.error').warning('Short trend collection failed (%s)',type(exc).__name__)
        stop.wait(15)


def selected_group(settings, symbol):
    return next((g for g in settings.sectors if symbol == g.proxy or symbol in g.targets),None)


def overview():
    settings = plan()
    last = query_windows(latest=True)
    frame = last[0][2] if last else None
    now = datetime.now(UTC)
    groups = []
    for g in settings.sectors:
        extra={s:group for s,group in (frame.extra_groups.items() if frame else ()) if group.proxy==g.proxy}
        calls = {s: {'trend': c.trend,'scenario':c.scenario,'relative_trend': c.relative_trend,'state':c.absolute_warning.state,
                     'direction':c.absolute_warning.direction,'relative_state':c.state,'relative_direction':c.direction}
                 for s,c in (frame.calls.items() if frame else ()) if c.cohort == extra.get(s,g).cohort}
        groups.append({**g.model_dump(mode='json'),'targets':[*g.targets,*extra],'calls':calls})
    return {'model_version':VERSION,'groups':groups,'latest_window':frame.end if frame else None,
            'phase':frame.phase if frame else None,'published_at':last[0][1] if last else None,
            'stale':not frame or now >= frame.end+INTERVAL+LAG or equity_sessions.session_at(now) != frame.phase}


def evidence(revision):
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute('SELECT resource_key,first_seen_at_utc FROM msr_v1_resource WHERE id=%s AND resource_key LIKE %s',
                    (revision,PREFIX+'%'))
        row = cur.fetchone()
    if not row:
        raise LookupError('未找到预警窗口')
    return {'revision': revision, 'first_published_at':row[1].replace(tzinfo=UTC),
            'window':committed_resource(row[0],Window,revision)[2]}
