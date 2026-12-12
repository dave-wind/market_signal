"""Provider-neutral observations with explicit clocks and reproducible calculations."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from statistics import median
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator, PositiveFloat

from . import longbridge_gateway as gateway
from .context_provider import ProviderError, _number, _timestamp
from .evidence_contract import Contract
from .research_db import _serialize
from .resource_store import ResourceNotFound, ResourceUnavailable, committed_resource, read_resource

VERSION='market-evidence/1.0'
PREFIX=VERSION+':'
Symbol=Annotated[str,Field(pattern=r'^(?:[A-Z][A-Z0-9.\-]{0,13}\.US|[1-9][0-9]{0,4}\.HK|[0-9]{6}\.(?:SH|SZ)|[A-Z0-9]{1,8}\.SG)$')]
Count=Annotated[int,Field(ge=0,strict=True)]
CHANNELS=('quote','capital','option_days','metrics','depth','ticks','option_chain','option_quote')
CORE=('quote','capital','option_days','metrics','depth','ticks')
NY=ZoneInfo('America/New_York')


class Query(Contract):
    symbol:Symbol
    derivatives:bool=Field(default=False,strict=True)
    expiry:date|None=None

    @model_validator(mode='after')
    def supported(self):
        if self.expiry and not self.derivatives:raise ValueError('只有期权核验可以指定到期日')
        if self.derivatives and not self.symbol.endswith('.US'):raise ValueError('只支持美股期权核验')
        return self


class Quote(Contract):
    at:AwareDatetime
    last:PositiveFloat
    previous:PositiveFloat|None=None
    volume:Count|None=None
    turnover:float|None=Field(default=None,ge=0)
    session:Literal['regular','pre_market','post_market','overnight']='regular'


class Flows(Contract):
    large:float=Field(ge=0)
    medium:float=Field(ge=0)
    small:float=Field(ge=0)


class Capital(Contract):
    at:AwareDatetime
    inflow:Flows
    outflow:Flows


class OptionDay(Contract):
    day:date
    calls:Count
    puts:Count
    call_open_interest:Count|None=None
    put_open_interest:Count|None=None


class Metrics(Contract):
    pe_ttm_ratio:float|None=None
    pb_ratio:float|None=None
    turnover_rate:float|None=Field(default=None,ge=0)
    volume_ratio:float|None=Field(default=None,ge=0)


class ImportData(Contract):
    symbol:Symbol
    observed_at:AwareDatetime
    quote:Quote|None=None
    capital:Capital|None=None
    option_days:list[OptionDay]=Field(default_factory=list,max_length=64)
    metrics:Metrics|None=None

    @model_validator(mode='after')
    def dates(self):
        if not any([self.quote,self.capital,self.option_days,self.metrics]):
            raise ValueError('至少提供一项有效市场观测')
        if self.metrics and not any(v is not None for v in self.metrics.model_dump().values()):
            raise ValueError('估值字段全部缺失')
        if self.observed_at>datetime.now(timezone.utc) or any(
                x and x.at>self.observed_at for x in (self.quote,self.capital)):
            raise ValueError('行情时间不能晚于采集或当前时间')
        if self.option_days:
            from .ratings import calendar
            if not self.symbol.endswith('.US'):raise ValueError('期权汇总仅适用美股')
            if len({x.day for x in self.option_days})!=len(self.option_days):
                raise ValueError('期权日统计不能重复')
            cal=calendar()
            if any(not cal.is_session(x.day) or cal.session_close(x.day)>self.observed_at for x in self.option_days):
                raise ValueError('不能将未结束或非交易日的期权统计当成已完成的观测')
        return self


class Upload(ImportData):
    source:Literal['codex','external_api','offline_file']
    source_reference:str=Field(min_length=1,max_length=100,pattern=r'^[\w. /-]+$')


class Evidence(Contract):
    version:Literal['market-evidence/1.0']=VERSION
    symbol:Symbol
    collected_at:AwareDatetime
    source:Literal['sdk_hmac','terminal_api','codex','external_api','offline_file']
    source_reference:str
    inputs:ImportData
    facts:dict
    gaps:dict[str,str]
    status:Literal['available','partial']
    probability_up:None=None
    validated_predictive_edge:Literal[False]=False


def stamp(value):
    # Native OpenAPI also emits offset timestamps with fractional seconds and a space.
    s=re.sub(r'\.([0-9]+) ([+-]\d\d:\d\d):00$',r'.\1\2',str(value))
    raw=_timestamp(s)
    if raw is None:raise ValueError('missing_timestamp')
    return datetime.fromisoformat(raw).astimezone(timezone.utc)


def integer(x):
    if type(x) is int or isinstance(x,str) and x.isdigit():return int(x)
    raise ValueError('invalid_count')


def option_rows(payload,symbol,cutoff):
    from .ratings import calendar
    cal=calendar()
    rows={}
    if not isinstance(payload,dict) or payload.get('_truncated'):raise ValueError('invalid_response')
    for row in payload.get('stats',[]):
        if row.get('symbol')!=symbol:raise ValueError('symbol_mismatch')
        d=stamp(row['timestamp']).astimezone(NY).date() if 'timestamp' in row else date.fromisoformat(row['date'])
        if not cal.is_session(d):raise ValueError('invalid_session')
        if cal.session_close(d)>cutoff:continue
        def volume(k):
            val=row.get('total_'+k,row.get(k))
            return integer(val) if val is not None else None
        day=OptionDay(day=d,calls=volume('call_volume'),puts=volume('put_volume'),
                      call_open_interest=volume('call_open_interest'),put_open_interest=volume('put_open_interest'))
        if row.get('total_volume') is not None and integer(row['total_volume'])!=day.calls+day.puts:
            raise ValueError('inconsistent_volume')
        if day.call_open_interest is not None and day.put_open_interest is not None and row.get('total_open_interest') is not None:
            if integer(row['total_open_interest'])!=day.call_open_interest+day.put_open_interest:
                raise ValueError('inconsistent_interest')
        if d in rows and rows[d]!=day:raise ValueError('conflicting_daily_stat')
        rows[d]=day
    return [rows[d] for d in sorted(rows)[-21:]]


def ratio(put,call):
    return round(put/call,6) if call and put is not None else None


def derivative_comparisons(days):
    """Never compare the flow of contracts traded with the stock of outstanding contracts."""
    ordered=sorted(days,key=lambda r:r.day)
    if not ordered:return {}
    last=ordered[-1]
    def compare(put,call):
        current=ratio(getattr(last,put),getattr(last,call))
        prior=[getattr(r,put)/getattr(r,call) for r in ordered[-21:-1]
               if getattr(r,call) and getattr(r,put) is not None]
        reference=round(median(prior),6) if len(prior)>=10 else None
        delta=round(current-reference,6) if current is not None and reference is not None else None
        side=None if delta is None else 'above' if delta>0 else 'below' if delta<0 else 'equal'
        def total_of(r):
            a,b=getattr(r,put),getattr(r,call)
            return a+b if a is not None and b is not None else None
        amount=total_of(last)
        volumes=[v for row in ordered[-21:-1] if (v:=total_of(row)) is not None]
        typical=median(volumes) if len(volumes)>=10 else None
        volume_side=None if typical is None or amount is None else 'above' if amount>typical else 'below' if amount<typical else 'equal'
        return dict(put_call=current,prior_samples=len(prior),own_median=reference,
                    difference=delta,relation=side,total=amount,total_median=typical,
                    total_prior_samples=len(volumes),total_relation=volume_side)
    return dict(day=str(last.day),volume=compare('puts','calls'),
                open_interest=compare('put_open_interest','call_open_interest'))


def comparison_text(values):
    labels={'above':'高于','below':'低于','equal':'等于'}
    result=[]
    for k,title in [('volume','成交量'),('open_interest','未平仓量')]:
        row=values.get(k) or {}
        for stat,label in [('total_relation','期权'+title+'合计'),('relation',title+'认沽认购比')]:
            result.append(label+labels[row[stat]]+'其自身历史中位数' if row.get(stat) in labels else label+'没有足够历史参照')
    return result


def model_facts(e):
    values=dict(e.facts)
    if 'options' in values:
        reported=values['options']
        values['options']={k:reported.get(k) for k in ('day','calls','puts','call_open_interest','put_open_interest')}
        values['options'].update(derivative_comparisons(e.inputs.option_days))
        values['options']['verified_comparisons']=comparison_text(values['options'])
    return values


def calculate(x):
    facts={}
    if x.quote:
        q=x.quote
        facts['quote']={**q.model_dump(mode='json'),'change_pct':round(100*(q.last/q.previous-1),4) if q.previous else None,
            'fresh_at_capture':timedelta()<=x.observed_at-q.at<=timedelta(seconds=180)}
    if x.capital:
        c=x.capital
        net={k:round(getattr(c.inflow,k)-getattr(c.outflow,k),3) for k in Flows.model_fields}
        gross=sum(c.inflow.model_dump().values())+sum(c.outflow.model_dump().values())
        value=round(sum(net.values()),3)
        facts['capital']=dict(at=c.at.isoformat(),net=net,total_net=value,
            net_to_classified_pct=round(100*value/gross,4) if gross>0 else None,
            unit='USD' if x.symbol.endswith('.US') else 'quote_currency')
    if x.option_days:
        ordered=sorted(x.option_days,key=lambda r:r.day)
        last=ordered[-1]
        prior=[r.puts/r.calls for r in ordered[-21:-1] if r.calls]
        pc=ratio(last.puts,last.calls)
        base=round(median(prior),6) if len(prior)>=10 else None
        facts['options']={**last.model_dump(mode='json'),'volume_pc':pc,
            'open_interest_pc':ratio(last.put_open_interest,last.call_open_interest),
            'prior_samples':len(prior),'prior_median':base,'vs_median':round(pc-base,6) if pc is not None and base is not None else None}
    if x.metrics:facts['metrics']=x.metrics.model_dump(mode='json')
    return facts


def clean_quote(row):
    return Quote(at=stamp(row.get('timestamp')),last=row.get('last_done'),previous=_number(row.get('prev_close')) or None,
                 volume=integer(row['volume']) if row.get('volume') is not None else None,turnover=_number(row.get('turnover')))


def quotes(symbols,provider=None):
    from .study import context_provider
    codes=list(dict.fromkeys(symbols))
    provider=provider or context_provider()
    rows=provider._quote_rpc('quote.quote',{'symbols':codes})
    now=datetime.now(timezone.utc)
    result={}
    for r in rows:
        symbol=r.get('symbol')
        if symbol not in codes:continue
        try:
            q=clean_quote(r)
            item=calculate(ImportData(symbol=symbol,quote=q,observed_at=now))['quote']
            if symbol in result and result[symbol]!=item:raise ProviderError('conflicting_quotes')
            result[symbol]=item
        except (ValueError,KeyError,TypeError):continue
    return dict(source=gateway.transport(),fetched_at=now.isoformat(),requested=len(codes),covered=len(result),
                quotes=result,missing=[s for s in codes if s not in result],max_age_seconds=180)


def _read_section(provider,k,symbol):
    def raw(method,**p):return provider._quote_rpc(method,p)
    if k=='capital':
        x=raw('quote.capital_distribution',symbol=symbol)
        if x.get('data_available') is False:raise ValueError('no_capital')
        return Capital(at=stamp(x.get('timestamp')),inflow=x['capital_in'],outflow=x['capital_out'])
    if k=='option_days':
        now=datetime.now(timezone.utc)
        x=raw('api.get',path=gateway.DAILY,query={'symbol':symbol,'timestamp':str(int(now.timestamp())),'line_num':'22'})
        return option_rows(x,symbol,now)
    if k=='metrics':
        rows=raw('quote.calc_indexes',symbols=[symbol],indexes=['pe','pb','turnover_rate','volume_ratio'])
        row=next((r for r in rows if r.get('symbol')==symbol),{})
        m=Metrics(**{name:_number(row.get(name)) for name in Metrics.model_fields})
        return m if any(v is not None for v in m.model_dump().values()) else None
    if k=='depth':
        book=raw('quote.depth',symbol=symbol)
        def best(side):
            r=next((z for z in book.get(side,[]) if z.get('position')==1),{})
            return _number(r.get('price')), _number(r.get('volume'))
        bid,bsize=best('bids')
        ask,asize=best('asks')
        if not all(v and v>0 for v in (bid,ask,bsize,asize)) or ask<bid:return None
        return dict(bid=bid,ask=ask,bid_size=bsize,ask_size=asize,
                    spread_bps=round(20000*(ask-bid)/(ask+bid),3),feed_timestamp=None)
    if k=='ticks':
        rows=raw('quote.trades',symbol=symbol,count=20)
        ticks=[(stamp(r['timestamp']),_number(r['price']),integer(r['volume']),r.get('trade_session')) for r in rows]
        now=datetime.now(timezone.utc)
        ticks=[t for t in ticks if t[1] and t[1]>0 and t[2]>0 and t[0]<=now]
        if not ticks:return None
        end,_,_,session=max(ticks,key=lambda t:t[0])
        batch=[t for t in ticks if t[3]==session]
        return dict(through=end.isoformat(),session=session,count=len(batch),
                    vwap=round(sum(t[1]*t[2] for t in batch)/sum(t[2] for t in batch),6))
    raise ValueError('unknown_section')


def derivatives(provider,query,last,facts,gaps):
    s=query.symbol
    key='option_chain'
    try:
        now=datetime.now(timezone.utc)
        d=now.astimezone(NY).date()
        dates=provider._quote_rpc('quote.option_chain_expiry_date_list',dict(symbol=s))
        dates=sorted({date.fromisoformat(v) for v in dates if date.fromisoformat(v)>=d})
        expiry=query.expiry or next((x for x in dates if (x-d).days>=5),dates[0] if dates else None)
        if not expiry or expiry not in dates:
            gaps[key]='expiry_unavailable'
            return
        chain=provider._quote_rpc('quote.option_chain_info_by_date',dict(symbol=s,expiry_date=str(expiry)))
        candidates=[r for r in chain if r.get('standard_attr')=='Normal' and r.get('expiry_date')==str(expiry)
                    and r.get('direction')=='Call' and (_number(r.get('strike_price')) or 0)>0
                    and re.fullmatch(re.escape(s[:-3])+expiry.strftime('%y%m%d')+r'C[0-9]+\.US',r.get('symbol',''))]
        if not candidates:
            gaps[key]='no_standard_calls'
            return
        target=min(candidates,key=lambda r:(abs(float(r['strike_price'])-last),r['symbol']))
        contract=target['symbol']
        facts[key]=dict(expiry=str(expiry),listed=len(chain),standard_calls=len(candidates),sample=contract)
        key='option_quote'
        quotes=provider._quote_rpc('quote.option_quote',dict(symbols=[contract]))
        row=next((r for r in quotes if r.get('symbol')==contract),None)
        if not row or (_number(row.get('last_done')) or 0)<=0:
            gaps[key]='no_quote'
            return
        at=stamp(row['timestamp'])
        if at>datetime.now(timezone.utc):raise ValueError('future')
        facts[key]=dict(symbol=contract,at=at.isoformat(),last=float(row['last_done']),
                        implied_volatility=_number(row.get('implied_volatility')),open_interest=_number(row.get('open_interest')))
    except ProviderError as e:gaps[key]=str(e)
    except (TypeError,ValueError,KeyError,AttributeError,OverflowError):gaps[key]='invalid_provider_data'


def collect(query,provider=None,brief=False):
    from .study import context_provider
    provider=provider or context_provider()
    source=gateway.transport()
    facts={}
    values={}
    gaps={}
    symbol=query.symbol
    sections=['capital','option_days'] if brief else list(CORE[1:])
    if not symbol.endswith('.US'):sections.remove('option_days')
    if not brief:
        try:
            raw=provider._quote_rpc('quote.quote',{'symbols':[symbol]})
            row=next((r for r in raw if r.get('symbol')==symbol),None)
            if not row:raise ValueError()
            values['quote']=clean_quote(row)
        except ProviderError as exc:gaps['quote']=str(exc)
        except (TypeError,ValueError,KeyError,AttributeError):gaps['quote']='no_quote'
    def one(k):
        try:
            val=_read_section(provider,k,symbol)
            if not val:return k,None,'no_data'
            return k,val,None
        except ProviderError as e:return k,None,str(e)
        except (ValueError,KeyError,TypeError,AttributeError,OverflowError):return k,None,'invalid_provider_data'
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='market-data') as pool:
        for k,value,error in pool.map(one,sections):
            if error:gaps[k]=error
            elif k in ('ticks','depth'):facts[k]=value
            else:values[k]=value
    if not values:raise ResourceUnavailable('未取得合资格行情，请核对代码、市场权限与连接')
    if query.derivatives and not brief:
        if 'quote' not in values:gaps['option_chain']='missing_underlying'
        else:derivatives(provider,query,values['quote'].last,facts,gaps)
    now=datetime.now(timezone.utc)
    for k in ('capital','quote'):
        if k in values and values[k].at>now:
            values.pop(k)
            gaps[k]='future_timestamp'
    if source!=gateway.transport():raise ResourceUnavailable('采集期间数据通道变更')
    if not values:raise ResourceUnavailable('没有可用市场观测')
    inputs=ImportData(symbol=symbol,observed_at=now,**values)
    facts.update(calculate(inputs))
    return Evidence(symbol=symbol,collected_at=now,source=source,source_reference='Longbridge OpenAPI',
                    inputs=inputs,facts=facts,gaps=gaps,status='partial' if gaps else 'available')


def snapshot(query,brief=False):
    key=PREFIX+gateway.transport()+':'+query.symbol+(':brief' if brief else ':full')
    if query.derivatives:key+=':options:'+str(query.expiry or 'near')
    read_resource(key,lambda:collect(query,brief=brief).model_dump(mode='json'),Evidence,120 if brief else 45,
                  lock_seconds=160,source_as_of=lambda z:datetime.fromisoformat(z['collected_at']))
    return committed_resource(key,Evidence)


def ingest(data):
    inputs=ImportData.model_validate(data.model_dump(exclude={'source','source_reference'}))
    ident=sha256(_serialize(data.model_dump(mode='json')).encode('utf8')).hexdigest()
    key=PREFIX+'import:'+ident
    def build():
        gaps={k:'not_submitted' for k in ('quote','capital','option_days','metrics') if not getattr(inputs,k)}
        return Evidence(symbol=data.symbol,collected_at=datetime.now(timezone.utc),source=data.source,
                        source_reference=data.source_reference,inputs=inputs,facts=calculate(inputs),gaps=gaps,
                        status='partial' if gaps else 'available').model_dump(mode='json')
    read_resource(key,build,Evidence,None,source_as_of=lambda _:data.observed_at)
    return committed_resource(key,Evidence)


def read(revision):
    from .research_jobs import database
    with database() as db,db.cursor() as cur:
        cur.execute("SELECT resource_key FROM msr_v1_resource WHERE id=%s AND resource_key LIKE %s",(revision,PREFIX+'%'))
        link=cur.fetchone()
    if not link:raise ResourceNotFound('市场数据版本不存在')
    return committed_resource(link[0],Evidence,revision)


def view(row):
    rid,_,raw=row
    e=Evidence.model_validate(raw)
    now=datetime.now(timezone.utc)
    age={k:int((now-v.at).total_seconds()) for k,v in [('quote',e.inputs.quote),('capital',e.inputs.capital)] if v}
    return dict(revision=rid,as_of=now.isoformat(),data=e.model_dump(mode='json'),age_seconds=age,
                option_comparisons=derivative_comparisons(e.inputs.option_days),
                stale={k:age[k]>180 or age[k]<0 for k in age},research_only=True)


def index_context(price_day,cutoff,refs):
    """One bounded SPY sample. Never import user-supplied data into automatic bulletins."""
    row=snapshot(Query(symbol='SPY.US'),brief=True)
    e=Evidence.model_validate(row[2])
    cutoff=cutoff or datetime.now(timezone.utc)
    facts={}
    refs['spy_activity']=row[0]
    if e.inputs.capital and e.inputs.capital.at.astimezone(NY).date()==price_day and e.inputs.capital.at<=cutoff:
        facts['capital']=e.facts['capital']
    if e.inputs.option_days and e.inputs.option_days[-1].day==price_day and e.collected_at<=cutoff:
        facts['options']=e.facts['options']
    return facts
