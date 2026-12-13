"""Bounded v4 price reconciliations, independent of the production rating clock."""
from datetime import date,datetime,timedelta,timezone
import httpx
from pydantic import AwareDatetime

from . import price_quality as quality, ratings
from .evidence_contract import Contract
from .futu_macro import daily_points
from .futu_quotes import FutuQuotes
from .resource_store import committed_resource, resources_at, update_on_change

RISK='research-close/1.0:'
HISTORY='price-recheck/1.0:'


class RiskClose(Contract):
    session: date
    collected_at: AwareDatetime
    spx_change_pct: float
    vix_change_points: float
    vix_close: float | None = None
    risk_contribution: float
    source: str='Futu regular date / SPX and VIX'


def collect_risk(api,day,now):
    cal=ratings.calendar()
    if not cal.is_session(day) or now<cal.session_close(day)+timedelta(minutes=15):
        raise ValueError('尚未到跨资产收盘复核时间')
    prior=cal.previous_session(day).date()
    def read(code):
        rows=api.bars(code,prior,day+timedelta(days=2))
        values=daily_points(rows,code,{day,prior})
        if day not in values or prior not in values or values[day].change is None:
            raise ValueError('缺少相邻交易日的风险观测')
        current=values[day]
        if current.value<=0 or current.previous_close is None or abs(values[prior].value-current.previous_close)>.01:
            raise ValueError('风险观测与上一日收盘不符')
        return current
    index,vix=read('US..SPX'),read('US..VIX')
    x,v=index.change,vix.change
    return RiskClose(session=day,collected_at=datetime.now(timezone.utc),spx_change_pct=x,
                     vix_change_points=v,vix_close=vix.value,risk_contribution=round(max(-1,min(1,(x/1.5-v/3)/2)),4))


def refresh_risk(day,now):
    if now<ratings.calendar().session_close(day)+timedelta(minutes=15):return
    def load(previous):
        with httpx.Client(timeout=8) as client:
            raw=collect_risk(FutuQuotes(client),day,now).model_dump(mode='json')
        # Older releases stored only the VIX change. Keep that revision intact
        # and record the first observed level with the new collection time.
        if previous and all(previous.get(k)==v for k,v in raw.items() if k!='collected_at'):return previous
        return raw
    return update_on_change(RISK+str(day),load,RiskClose,21600,lambda _:True,
                            source_as_of=lambda row:datetime.fromisoformat(row['collected_at']))


def risk_at(day,cutoff,*,include_level=False):
    key=RISK+str(day)
    match=resources_at([key],RiskClose,cutoff).get(key)
    if not match:return None
    revision,_,raw=match
    row=RiskClose.model_validate(raw)
    if row.session!=day or not ratings.calendar().session_close(day)<=row.collected_at<=cutoff:
        return None
    # Preserve the exact v4.0 packet fields for the registered sector selection.
    if not include_level:raw.pop('vix_close',None)
    return revision,raw


class Review(Contract):
    symbol: str
    through: date
    checked_at: AwareDatetime
    sessions: int
    anchor: date
    previous_revision: int | None
    previous_through: date | None
    check: quality.PriceCheck


def cadence(day):
    """First trading week of each month scans three years. Subsequent weeks scan one."""
    start=day-timedelta(days=day.weekday())
    monthly=start.day<=7
    return ('monthly' if monthly else 'weekly'),(757 if monthly else 253),start


def due(day):
    from .research_v4 import settings,sectors
    from .macro_assessment import SYMBOLS
    name,count,start=cadence(day)
    symbols=sorted(set(SYMBOLS)|set(sectors())|set(settings().peers)|set(settings().peers.values()))
    keys=[HISTORY+name+':'+s for s in symbols]
    now=datetime.now(timezone.utc)
    saved=resources_at(keys,Review,now)
    pending=[]
    for symbol,key in zip(symbols,keys):
        row=saved.get(key)
        if not row or date.fromisoformat(row[2]['through'])<start:pending.append(symbol)
    return name,count,pending,saved


def recheck(day):
    """At most one symbol per scheduled tick. Never publish the long window to the daily alias."""
    name,count,pending,_=due(day)
    if not pending:return
    # A permanently unavailable ticker must not starve the rest of the universe.
    symbol=pending[int(datetime.now(timezone.utc).timestamp()//900)%len(pending)]
    key=HISTORY+name+':'+symbol
    cal=ratings.calendar()
    start=cal.session_offset(day,1-count).date()
    days=list(cal.sessions_in_range(start,day).date)
    anchor=cal.previous_session(start).date()
    def load(old):
        provider=quality.context_provider()
        actions,gaps=quality.calendars(provider,[symbol],start,day)
        def fetch(mode):
            return provider.daily_close_sample(symbol,anchor,day,mode,required=[anchor,*days])
        before=Review.model_validate(old) if old else None
        checked=quality.analyze(days,fetch('none'),fetch('forward'),actions[symbol],gaps[symbol],
                                before.check.pairs if before else {},anchor)
        if len(checked.pairs)<2:raise ValueError('长窗口未取得可核对行情')
        return Review(symbol=symbol,through=day,checked_at=datetime.now(timezone.utc),sessions=len(days),anchor=anchor,
                      previous_revision=committed_resource(key,Review)[0] if old else None,
                      previous_through=before.through if before else None,check=checked).model_dump(mode='json')
    return update_on_change(key,load,Review,8*86400,
        lambda row: date.fromisoformat(row['through'])>=cadence(day)[2],
        source_as_of=lambda row:datetime.fromisoformat(row['checked_at']),lock_seconds=90)


def coverage(day):
    name,count,pending,saved=due(day)
    rows=[]
    for rev,_,raw in saved.values():
        r=Review.model_validate(raw)
        rows.append(dict(symbol=r.symbol,revision=rev,through=str(r.through),status=r.check.status(),
                         vintage=r.check.vintage,changed_days=[str(d) for d in r.check.changed_days],
                         missing=len(r.check.missing),blocked_edges=[str(d) for d in r.check.blocked_edges]))
    return dict(cadence=name,sessions=count,through=str(day),pending=pending,rows=sorted(rows,key=lambda r:r['symbol']))


def collect_loop(stop):
    from .research_validation import latest_closed
    from .macro_collector import log
    from time import monotonic
    next_long=0
    next_forecast=0
    while not stop.is_set():
        now=datetime.now(timezone.utc)
        try:
            day=latest_closed(now)
            refresh_risk(day,now)
        except Exception as exc:
            log.warning('V4 risk close unavailable (%s)',type(exc).__name__)
        if monotonic()>=next_forecast:
            try:
                from .risk_monitor import tick
                tick(latest_closed(now),now)
            except Exception as exc:
                log.warning('Volatility forecast postponed (%s)',type(exc).__name__)
            next_forecast=monotonic()+300
        if monotonic()>=next_long:
            try:
                day=latest_closed(now)
                # Leave the close collection window to production.
                if now>ratings.calendar().session_close(day)+timedelta(hours=1):
                    recheck(day)
                    next_long=monotonic()+900
            except Exception as exc:
                log.warning('V4 extended reconciliation postponed (%s)',type(exc).__name__)
                next_long=monotonic()+900
        stop.wait(60)
