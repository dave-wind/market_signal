"""Bounded operational coverage checks, independent of events, AI and scores."""
from datetime import date,datetime,time,timedelta,timezone
from typing import Literal

from pydantic import AwareDatetime,Field

from .evidence_contract import Contract
from .equity_sessions import NY,MINUTE,EXTENDED_START,session,session_at,price_days
from .event_models import ResearchTask
from .event_store import digest
from .ratings import calendar
from . import minute_research
from .resource_store import ResourceNotFound,ResourceUnavailable,latest_resource,update_on_change,read_resource,publish_reference,committed_resource

VERSION='minute-coverage/1.0'
KEY='minute-coverage:latest'
FIRST_DAY=EXTENDED_START.date()+timedelta(days=1)
GRACE=timedelta(minutes=2)
MAX_CATCHUP,MAX_CHECKS=2,3
PROTOCOL={'version':VERSION,'starts_at':EXTENDED_START.isoformat(),'symbols':list(minute_research.MACRO_PROXIES),
    'interval_minutes':15,'settlement_minutes':2,'catchup_days_per_run':MAX_CATCHUP,'max_completed_day_checks':MAX_CHECKS,
    'source_calendar_dates_per_run':24,'zero_volume':'covered record, not an event observation',
    'maintenance':'20:00-21:00 ET; records excluded from reaction windows','use_for_model_scores':False}


class PriceSource(Contract):
    day:date
    revision:int|None=None
    sha256:str
    fetched_at:AwareDatetime
    pages:int
    limited:bool


class CoverageRow(Contract):
    symbol:str
    expected:int
    covered:int
    traded:int
    zero_volume:int
    missing:int
    wrong_session:int
    sources:list[PriceSource]
    errors:list[str]=Field(default_factory=list)
    status:Literal['collecting','complete','gaps','unavailable']


class CoverageDay(Contract):
    through:date
    as_of:AwareDatetime
    slot:str
    attempts:int
    final:bool
    rows:list[CoverageRow]


class MaintenanceCheck(Contract):
    day:date
    symbol:str
    checked_through:AwareDatetime
    finished:bool
    excluded_records:int
    excluded_traded:int
    source:PriceSource|None=None
    unavailable:bool=False


class CoverageBoard(Contract):
    schema_version:Literal['minute-coverage/1.0']=VERSION
    generated_at:AwareDatetime
    as_of:AwareDatetime
    source_watermark:int
    through:date
    audited_through:date|None=None
    remaining_closed_days:int
    days:list[CoverageDay]
    maintenance:list[MaintenanceCheck]
    protocol:dict=Field(default_factory=lambda:dict(PROTOCOL))
    protocol_sha256:str=Field(default_factory=lambda:digest(PROTOCOL))


class CoverageView(Contract):
    phase:str
    starts_at:AwareDatetime=EXTENDED_START
    next_check_at:AwareDatetime|None
    stale:bool=False
    report:CoverageBoard|None=None


def resource_key(spec):return VERSION+'/'+spec.bucket
def day_key(day):return VERSION+'/day/'+str(day)
def end_at(day):return calendar().session_close(day).to_pydatetime()+timedelta(hours=4)


def saved():
    try:return CoverageBoard.model_validate(latest_resource(KEY,CoverageBoard))
    except ResourceNotFound:return None


def finished_day(when):
    day=calendar().date_to_session(when.astimezone(NY).date(),direction='previous').date()
    if end_at(day)>when:day=calendar().session_offset(day,-1).date()
    return day if day>=FIRST_DAY else None


def pending_days(cursor,through):
    first=max(FIRST_DAY,cursor+timedelta(days=1)) if cursor else FIRST_DAY
    return [d.date() for d in calendar().sessions_in_range(first,through)] if through and first<=through else []


def phase_at(now):
    if now<EXTENDED_START:return 'awaiting_launch'
    found=session_at(now)
    if found:return found
    local=now.astimezone(NY)
    if calendar().is_session(local.date()) and local.hour==20 and end_at(local.date()).astimezone(NY).hour==20:
        return 'maintenance'
    return 'closed'


def request(now,through):
    if now<EXTENDED_START:return None
    previous=saved();last=finished_day(now-GRACE)
    if phase_at(now)=='closed' and not pending_days(previous.audited_through if previous else None,last):return None
    clock=now.astimezone(timezone.utc)
    bucket=clock.replace(minute=clock.minute//15*15,second=0,microsecond=0).strftime('%Y-%m-%dT%H:%M')
    return ResearchTask(kind='minute-coverage',through=through,bucket=bucket)


def source(series):
    return PriceSource(day=series.day,revision=series._resource_revision,sha256=series.source_sha256,
        fetched_at=series.fetched_at,pages=len(series.source_pages) or 1,
        limited=series.pagination_limited or (series.schema_version=='minute-prices/1.1' and series.source_rows>=1000))


def audit_day(day,cutoff,slot,get,previous=None):
    start=datetime.combine(day-timedelta(days=1),time(21),NY).astimezone(timezone.utc)
    stop=min(cutoff,end_at(day));expected={}
    for i in range(max(0,int((stop-start)/MINUTE))):
        opened=start+i*MINUTE;found=session(opened)
        if found and found[0]==day:expected[opened]=found[1]
    rows=[];completed=cutoff>=end_at(day)
    attempts=(previous.attempts if previous else 0)+1 if completed else 0
    for symbol in minute_research.MACRO_PROXIES:
        old=next((r for r in previous.rows if r.symbol==symbol),None) if previous else None
        retry=bool(completed and old and old.status in ('gaps','unavailable'))
        archives=[get(symbol,d,retry) for d in price_days(start+MINUTE,stop)] if stop>start else []
        bars={b.opened_at:b for item in archives if item for b in item.bars if b.opened_at in expected}
        valid=[b for stamp,b in bars.items() if b.session==expected[stamp]]
        sources=[source(item) for item in archives if item]
        errors=['部分自然日档案不可用'] if any(item is None for item in archives) else []
        missing=len(expected)-len(bars);wrong=len(bars)-len(valid)
        status='unavailable' if errors or (expected and not valid) else 'gaps' if missing or wrong or any(s.limited for s in sources) else 'complete' if completed else 'collecting'
        rows.append(CoverageRow(symbol=symbol,expected=len(expected),covered=len(valid),traded=sum(b.volume>0 for b in valid),
            zero_volume=sum(b.volume==0 for b in valid),missing=missing,wrong_session=wrong,sources=sources,errors=errors,status=status))
    return CoverageDay(through=day,as_of=cutoff,slot=slot,attempts=attempts,
        final=completed and (all(r.status=='complete' for r in rows) or attempts>=MAX_CHECKS),rows=rows)


def build(spec,provider,now,previous=None,progress=None):
    if previous and previous.as_of>now:raise ResourceUnavailable('覆盖核验记录晚于真实执行时钟。')
    cutoff=(now.astimezone(timezone.utc)-GRACE).replace(second=0,microsecond=0)
    last=finished_day(cutoff);cursor=previous.audited_through if previous else None
    pending=pending_days(cursor,last);selected=pending[:MAX_CATCHUP]
    current=session(cutoff)
    if current and current[0]>=FIRST_DAY and current[0] not in selected:selected.append(current[0])
    memo={}
    def get(symbol,day,retry=False):
        key=symbol,day
        if key not in memo:
            if len(memo)>=PROTOCOL['source_calendar_dates_per_run']:return None
            if progress:progress('prices',min(85,10+len(memo)*3),'核验实际分钟覆盖 '+symbol+' / '+str(day))
            try:memo[key]=minute_research.capture(provider,symbol,day,refresh=retry)
            except RuntimeError:memo[key]=None
        return memo[key]
    days=[]
    for day in selected:
        raw=update_on_change(day_key(day),lambda old:audit_day(day,cutoff,spec.bucket,get,CoverageDay.model_validate(old) if old else None).model_dump(mode='json'),
            CoverageDay,None,lambda old:old['final'] or old['slot']>=spec.bucket,
            source_as_of=lambda value:datetime.fromisoformat(value['as_of']))
        result=CoverageDay.model_validate(raw);days.append(result)
        if result.as_of>now:raise ResourceUnavailable('日覆盖检查点晚于真实执行时钟。')
        # "Audited" includes explicitly recorded permanent gaps after bounded retries.
        next_day=calendar().session_offset(cursor,1).date() if cursor else FIRST_DAY
        if day in pending[:MAX_CATCHUP] and result.final and day==next_day:cursor=day
    maintenance=[];local=cutoff.astimezone(NY)
    if local.hour in (20,21) and calendar().is_session(local.date()) and end_at(local.date()).astimezone(NY).hour==20:
        start=datetime.combine(local.date(),time(20),NY).astimezone(timezone.utc);stop=min(cutoff,start+timedelta(hours=1))
        for symbol in minute_research.MACRO_PROXIES:
            series=get(symbol,local.date());bars=[b for b in series.bars if start<=b.opened_at and b.opened_at+MINUTE<=stop] if series else []
            maintenance.append(MaintenanceCheck(day=local.date(),symbol=symbol,checked_through=stop,finished=stop>=start+timedelta(hours=1),
                excluded_records=len(bars),excluded_traded=sum(b.volume>0 for b in bars),source=source(series) if series else None,unavailable=series is None or not series.bars))
    live=next((day for day in days if current and day.through==current[0]),None)
    as_of=live.as_of if live else cutoff
    return CoverageBoard(generated_at=now,as_of=as_of,source_watermark=int(now.timestamp()*1000000),
        through=current[0] if current and current[0]>=FIRST_DAY else last or FIRST_DAY,
        audited_through=cursor,remaining_closed_days=len(pending_days(cursor,last)),days=days,maintenance=maintenance)


def publish(spec,*,progress=None):
    now=datetime.now(timezone.utc);bucket=datetime.fromisoformat(spec.bucket).replace(tzinfo=timezone.utc)
    if now<EXTENDED_START or bucket>now or bucket.minute%15:raise ValueError('覆盖任务必须在开市后按真实时钟执行')
    def load():
        from .study import context_provider
        result=build(spec,context_provider(),now,saved(),progress)
        return result.model_copy(update={'generated_at':datetime.now(timezone.utc)}).model_dump(mode='json')
    key=resource_key(spec)
    read_resource(key,load,CoverageBoard,None,source_as_of=lambda raw:datetime.fromisoformat(raw['as_of']))
    revision,_,_=committed_resource(key,CoverageBoard)
    return publish_reference(KEY,key,CoverageBoard,revision)


def view(now=None):
    now=now or datetime.now(timezone.utc);phase=phase_at(now);report=saved()
    active=phase not in ('awaiting_launch','closed') or bool(pending_days(report.audited_through if report else None,finished_day(now-GRACE)))
    clock=now.astimezone(timezone.utc)
    next_at=EXTENDED_START+timedelta(minutes=15) if phase=='awaiting_launch' else clock.replace(minute=clock.minute//15*15,second=0,microsecond=0)+timedelta(minutes=15) if active else None
    return CoverageView(phase=phase,next_check_at=next_at,stale=bool(active and phase!='awaiting_launch' and (report is None or now-report.as_of>timedelta(minutes=35))),report=report)
