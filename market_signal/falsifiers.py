"""Versioned, deterministic checks of explicit conditions in the original rating text."""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal
from hashlib import sha256
import re

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from .price_windows import complete_return, exact_excess
from .evidence_contract import Contract
from .resource_store import read_resource, resources_at, ResourceUnavailable

VERSION='rating-falsifier/1.3'
POLICY_KEY=VERSION+':protocol'
ISSUED='issued-falsifiers/1.0:'
RETURN_REFS={'SPY','XLP','SOXX','QQQ','XLK','XLY'}
SERIES={'两年':'BD.US2Y','十年':'BD.US10Y','制造业':'30771928','服务':'30771968'}


class RelativeCondition(Contract):
    """Typed strict thresholds. Preserve the source decimal, including the sign."""
    kind: Literal['relative_return']
    symbol: str = Field(pattern=r'^[A-Z][A-Z0-9.\-]{0,15}\.US$')
    benchmark: Literal['SPY.US']
    anchor: Literal['reference_entry_close']
    sessions: Literal[1,5,20]
    operator: Literal['lt','gt']
    threshold: str = Field(pattern=r'^-?(?:0|[1-9][0-9]{0,4})(?:\.[0-9]{1,6})?$')
    unit: Literal['percentage_point']
    on_trigger: Literal['review']

    @model_validator(mode='after')
    def check(self):
        value=Decimal(self.threshold)
        if self.symbol==self.benchmark or not value or (value<0)!=(self.operator=='lt'):
            raise ValueError('标的、相对方向或严格门槛无效')
        return self

    def rule(self):
        return dict(gates=[],symbol=self.symbol,benchmarks=[self.benchmark],sessions=self.sessions,
                    op='below' if self.operator=='lt' else 'above',threshold=self.threshold,
                    unit='个百分点',anchor=self.anchor,condition=self.model_dump(mode='json'))


def explicit_condition(card):
    """Accept only an explicit issuer, reference close, horizon, unit and strict inequality."""
    if card.grade is None or card.id in ('US_MARKET','SPY.US'):return None
    names={card.id,card.id.removesuffix('.US'),card.name}
    if card.name.endswith('汽车') and len(card.name)>3:names.add(card.name[:-2])
    subject='(?:'+'|'.join(re.escape(n) for n in sorted(names) if n)+')'
    text=re.sub(r'\s+','',card.falsifier).replace(',','，')
    m=re.fullmatch(r'(?:若|如果)'+subject+r'自参考收盘起(1|5|20)个交易日累计跑(赢|输)SPY超过'
                   r'((?:0|[1-9][0-9]{0,4})(?:\.[0-9]{1,6})?)个百分点，(?:向上|向下)?重评[。.]?',text)
    if not m or not Decimal(m[3]):return None
    negative=m[2]=='输'
    return RelativeCondition(kind='relative_return',symbol=card.id,benchmark='SPY.US',
        anchor='reference_entry_close',sessions=int(m[1]),operator='lt' if negative else 'gt',
        threshold=('-' if negative else '')+m[3],unit='percentage_point',on_trigger='review')


class Protocol(BaseModel):
    version:str=VERSION
    activated_at:AwareDatetime
    basis:str='各前置门槛取评级发布且入库后首次可核实的满足时刻。随后收益从其中最晚可见时刻后的首个常规收盘计算，限原20日评级窗口。规则启用前的原文另列回看。'


def register():
    return Protocol.model_validate(read_resource(POLICY_KEY,lambda:Protocol(activated_at=datetime.now(timezone.utc)).model_dump(mode='json'),Protocol,None))


class Issued(BaseModel):
    protocol:str
    source_revision:int
    source_sha256:str
    registered_at:AwareDatetime
    rules:dict[str,dict | None]


def register_issued(protocol,now):
    """One immutable rule set per newly published edition. Previous publications stay historical."""
    from .ratings import Edition
    from .research_jobs import database
    start=protocol.activated_at.replace(tzinfo=None)
    with database() as conn,conn.cursor() as cur:
        cur.execute('SELECT p.resource_revision,p.payload_sha256,r.payload_json FROM msr_v1_rating_publication p '
            'JOIN msr_v1_resource r ON r.id=p.resource_revision AND r.payload_sha256=p.payload_sha256 '
            'WHERE p.eligible=1 AND p.published_at>=%s AND p.first_seen_at>=%s AND p.available_at<=%s '
            'AND NOT EXISTS (SELECT 1 FROM msr_v1_resource old WHERE old.resource_key=CONCAT(%s,p.resource_revision)) '
            'ORDER BY p.resource_revision LIMIT 12',(start,start,now.replace(tzinfo=None),ISSUED))
        pending=cur.fetchall()
    for revision,checksum,payload in pending:
        if sha256(payload.encode()).hexdigest()!=checksum:raise ResourceUnavailable('反证登记与评级原文摘要不符')
        book=Edition.model_validate_json(payload)
        def freeze():
            return Issued(protocol=protocol.version,source_revision=revision,source_sha256=checksum,registered_at=datetime.now(timezone.utc),
                          rules={c.id:compile_rule(c,book.evidence) for c in book.cards}).model_dump(mode='json')
        read_resource(ISSUED+str(revision),freeze,Issued,None)


def issued(revisions,cutoff):
    records=resources_at([ISSUED+str(r) for r in set(revisions)],Issued,cutoff)
    return {v['source_revision']:{**v,'registration_revision':rid,'registered_at':max(seen,datetime.fromisoformat(v['registered_at']))}
            for rid,seen,v in records.values()}


def qualification(registration,available,observations=()):
    from .ratings import calendar
    from .rating_review import first_entry
    if not registration:return 'historical'
    at=registration['registered_at']
    if at>=calendar().session_close(first_entry(available,available)):return 'historical'
    return 'historical' if any(v.get('available_at') and v['available_at']<at for v in observations) else 'prospective'


def _gate(text):
    m=re.fullmatch(r'(BTC|ETH)收复UTC前收(\d+(?:\.\d+)?)美元',text)
    if m:return dict(series=m[1]+'-USD',op='recover',threshold=float(m[2]),unit='美元')
    m=re.fullmatch(r'(?:(20\d{2})年)?(1[0-2]|[1-9])月核心CPI同比(低于|高于)(\d+(?:\.\d+)?)%',text)
    if m:return dict(series='30771867',op='below' if m[3]=='低于' else 'above',threshold=float(m[4]),unit='%',
                     month=int(m[2]),year=int(m[1]) if m[1] else None)
    if re.fullmatch(r'下(?:次|期)核心CPI(?:超预期|超出前置预期|高于事前预期)',text):
        return dict(series='30771867',op='surprise_above',threshold=0.,unit='百分点')
    m=re.fullmatch(r'下期(制造业|服务)新订单(跌破|升破)(\d+(?:\.\d+)?)',text)
    if m:return dict(series=SERIES[m[1]],op='cross_below' if m[2]=='跌破' else 'cross_above',threshold=float(m[3]),unit='扩散指数')
    m=re.fullmatch(r'(两年|十年)(?:期)?(?:美债)?(?:收益率|利率)(重上|升破|跌破)(\d+(?:\.\d+)?)%',text)
    if m:return dict(series=SERIES[m[1]],op='cross_below' if m[2]=='跌破' else 'cross_above',threshold=float(m[3]),unit='%')
    m=re.fullmatch(r'WTI主连收盘(跌破|升破)(\d+(?:\.\d+)?)美元',text)
    if m:return dict(series='US.CLmain',op='cross_below' if m[1]=='跌破' else 'cross_above',threshold=float(m[2]),unit='美元/桶')


def compile_rule(card,evidence=None):
    """Full-match only: keep ambiguous durations, other issuers and unexpressed thresholds as text."""
    if card.grade is None:return None
    condition=explicit_condition(card)
    if condition:return condition.rule()
    text=re.sub(r'\s+','',card.falsifier).replace(',','，')
    match=re.fullmatch(r'(?:若|如果)(.+)，(?:降评|下调|上调|重评)(?:相对优势|偏弱判断|该判断)?[。.]?',text)
    if not match:return None
    target='SPY.US' if card.id=='US_MARKET' else card.id
    names={target,target.removesuffix('.US'),card.name}
    if card.name.endswith('汽车') and len(card.name)>3:names.add(card.name[:-2])
    subject='(?:'+'|'.join(re.escape(k) for k in sorted(names,key=len,reverse=True) if k)+')?'
    streak=re.fullmatch(r'(两年|十年)(?:期)?(?:美债)?(?:收益率|利率)连续(1|5|20)(?:个交易日|日)(低于|高于)(\d+(?:\.\d+)?)%且'+
                        subject+r'同期跑(赢|输)([A-Z]+)',match[1])
    if streak and streak[6] in RETURN_REFS and streak[6]+'.US'!=target:
        return dict(gates=[dict(series=SERIES[streak[1]],op='all_below' if streak[3]=='低于' else 'all_above',
                                threshold=float(streak[4]),unit='%')],symbol=target,benchmarks=[streak[6]+'.US'],
                    sessions=int(streak[2]),op='above' if streak[5]=='赢' else 'below',threshold=0.,unit='个百分点',anchor='same_window')
    parts=re.split(r'且|、',match[1])
    gates=[_gate(part.removesuffix('，')) for part in parts[:-1]]
    if len(gates)>2 or any(g is None for g in gates):return None
    for g in gates:
        if g['op']=='recover' and evidence is not None:
            asset=next((r for r in (evidence.get('crypto_market') or {}).get('assets',[]) if r['symbol']==g['series']),None)
            if not asset or (asset.get('history') or {}).get('close')!=g['threshold']:return None
    price=re.fullmatch(subject+r'(随后|未来)(1|5|20)(?:个交易日|交易日|日)'+subject+
                       r'(?:累计)?(?:同时)?(跑赢|跑输|上涨|下跌)([A-Z和与、及.]*)',parts[-1])
    if not price:return None
    refs=[s.removesuffix('.US') for s in re.split(r'和|与|、|及',price[4])] if price[4] else []
    if (len(refs)>2 or len(set(refs))!=len(refs) or not set(refs)<=RETURN_REFS or
        bool(refs)!=(price[3] in ('跑赢','跑输')) or target in {s+'.US' for s in refs}):return None
    return dict(gates=gates,symbol=target,benchmarks=[s+'.US' for s in refs],sessions=int(price[2]),
                op='above' if price[3] in ('上涨','跑赢') else 'below',threshold=0.,unit='个百分点' if refs else '%')


def _crosses(gate,value,previous):
    t=gate['threshold']
    return previous<=t<value if gate['op']=='cross_above' else previous>=t>value


def release_gate(gate,available,cutoff,releases):
    from .event_research import stamp
    rows=sorted((r for r in releases if r['code']==gate['series'] and available<stamp(r['release_at'])<=cutoff and
        ('month' not in gate or (r.get('period') or '')[5:7]==f"{gate['month']:02}" and
         (not gate.get('year') or (r.get('period') or '')[:4]==str(gate['year'])))),key=lambda r:stamp(r['release_at']))
    if not rows:return 'waiting',None
    row=rows[0];seen=stamp(row['first_actual_seen_at'])
    if not seen or seen>cutoff:return 'waiting',None
    obs={'fact_id':row['first_actual_fact_id'],'forecast_fact_id':row.get('forecast_fact_id'),'available_at':seen,
         'previous':row.get('previous'),'value':row.get('first_actual'),'forecast':row.get('pre_release_forecast')}
    if row.get('historical_import') or row.get('source_disagreement') or obs['value'] is None:return 'missing_data',obs
    units={'百分比','percent','%'} if gate['series']=='30771867' else {'指数','扩散指数','index','points'}
    if str(row.get('unit','')).lower() not in units or str(row.get('multiplier'))!='1':return 'missing_data',obs
    if gate['op']=='surprise_above':
        if obs['forecast'] is None or row.get('forecast_status')!='captured_before_release':return 'missing_data',obs
        yes=obs['value']-obs['forecast']>gate['threshold']
    elif gate['op'] in ('above','below'):
        yes=obs['value']>gate['threshold'] if gate['op']=='above' else obs['value']<gate['threshold']
    else:
        if obs['previous'] is None:return 'missing_data',obs
        yes=_crosses(gate,obs['value'],obs['previous'])
    return ('met' if yes else 'not_triggered'),obs


def gate_result(gate,available,through,deadline,releases,clocks,cal):
    from .rating_review import first_entry
    series=gate['series'];end=min(through,deadline)
    absent='not_triggered' if through>=deadline else 'waiting'
    if gate['op']=='recover':
        from .crypto_market import MAX_AGE_SECONDS
        until=cal.session_close(end);prior=None;gap=False
        for obs in clocks.get(series,[]):
            if obs['available_at']>until:break
            if prior and obs['as_of']<=prior['as_of']:continue
            if obs['as_of']<=available:prior=obs;continue
            contiguous=prior and (obs['as_of']-prior['as_of']).total_seconds()<=MAX_AGE_SECONDS
            if contiguous and prior['value']<gate['threshold']<=obs['value']:
                return 'met',{**obs,'previous':prior['value'],'previous_revision':prior['revision']}
            gap|=not contiguous
            prior=obs
        if through>=deadline and (gap or not prior or (until-prior['as_of']).total_seconds()>MAX_AGE_SECONDS):return 'missing_data',None
        return absent,prior
    if series.isdigit():
        status,obs=release_gate(gate,available,cal.session_close(end),releases)
        return ('missing_data' if status=='waiting' and through>=deadline else status),obs
    start=first_entry(available,available);samples=clocks.get(series,{})
    if start>end:return 'waiting',None
    last=None
    for d in cal.sessions_in_range(start,end).date:
        obs=samples.get(d)
        if not obs or obs['previous'] is None:return 'missing_data',{'session':d}
        if obs['available_at']<=available:continue
        last=obs
        if _crosses(gate,obs['value'],obs['previous']):return 'met',obs
    return absent,last


def evaluate(rule,available,through,capture,revisions,releases,clocks):
    from .ratings import calendar
    from .rating_review import first_entry
    cal=calendar();entry=first_entry(available,available);deadline=cal.session_offset(entry,20).date()
    out={'status':'waiting','deadline':deadline,'entry':None,'due':None,'gates':[],'returns':[]}
    if entry>through:
        if not rule['gates']:out.update(entry=entry,due=cal.session_offset(entry,rule['sessions']).date())
        return out
    if rule.get('anchor')=='same_window':
        g=rule['gates'][0];samples=clocks.get(g['series'],{});missing=False
        days=list(cal.sessions_in_range(entry,min(through,deadline)).date)
        for i in range(len(days)-rule['sessions']):
            window=days[i:i+rule['sessions']+1]
            obs=[samples.get(d) for d in window[1:]]
            if any(x is None for x in obs):missing=True;continue
            if not all(x['value']<g['threshold'] if g['op']=='all_below' else x['value']>g['threshold'] for x in obs):continue
            out.update(entry=window[0],due=window[-1],gates=[{'status':'met','observations':obs}])
            status,returns=price_test(rule,window,capture,revisions);out['returns']=returns
            if status=='triggered':return {**out,'status':status}
            missing|=status=='missing_data'
        return {**out,'status':'waiting' if through<deadline else 'missing_data' if missing else 'not_triggered'}
    anchor=available
    for gate in rule['gates']:
        status,obs=gate_result(gate,available,through,deadline,releases,clocks,cal)
        out['gates'].append({'status':status,'observation':obs})
        if status=='met':anchor=max(anchor,obs['available_at'])
    states={g['status'] for g in out['gates']}
    for terminal in ('not_triggered','missing_data','waiting'):
        if terminal in states:return {**out,'status':terminal}
    base=first_entry(anchor,anchor);due=cal.session_offset(base,rule['sessions']).date()
    out.update(entry=base,due=due)
    if due>deadline:return {**out,'status':'insufficient_window'}
    if due>through:return out
    status,returns=price_test(rule,list(cal.sessions_in_range(base,due).date),capture,revisions)
    return {**out,'status':status,'returns':returns}


def price_test(rule,sessions,capture,revisions):
    symbol=rule['symbol'];tests=[];returns=[]
    threshold=Decimal(str(rule.get('threshold',0)))
    if not threshold.is_finite() or rule['op'] not in ('below','above'):
        raise ValueError('反证门槛无效')
    if threshold and (len(rule['benchmarks'])!=1 or rule.get('unit')!='个百分点'
                      or len(sessions)!=rule['sessions']+1):
        raise ValueError('相对收益门槛缺少同一窗口和比较对象')
    for ref in rule['benchmarks'] or [None]:
        names=(symbol,ref or symbol)
        edges=set().union(*(capture.blocked_edges.get(s,[]) for s in names))
        pair=complete_return(capture.closes.get(symbol,{}),capture.closes.get(ref or symbol,{}),sessions,blocked_edges=edges)
        if pair is None or any(not revisions.get(s) for s in names):return 'missing_data',returns
        value=round(pair[0]-pair[1] if ref else pair[0],8)
        returns.append({'benchmark':ref,'value':value,'price_revisions':{s:revisions[s] for s in names}})
        # Preserve v1.2 zero-bound semantics for previously issued rules.
        measure=exact_excess(capture.closes[symbol],capture.closes[ref],sessions) if threshold else value
        tests.append(measure>threshold if rule['op']=='above' else measure<threshold)
    return ('triggered' if all(tests) else 'not_triggered'),returns


def cross_clocks(series,start,end,now):
    from .futu_macro import CloseReport
    from .crypto_market import PREFIX, Observation, MAX_AGE_SECONDS
    from .research_jobs import database
    result=defaultdict(dict)
    if not series:return result
    with database() as conn,conn.cursor() as cur:
        for code in series:
            if code.endswith('-USD'):
                result[code]=[]
                cur.execute('SELECT id,first_seen_at_utc,payload_sha256,payload_json FROM msr_v1_resource '
                    'WHERE resource_key=%s AND first_seen_at_utc BETWEEN %s AND %s ORDER BY id',
                    (PREFIX+code,datetime.combine(start-timedelta(days=1),time.min),now.replace(tzinfo=None)))
                for rev,seen,checksum,payload in cur.fetchall():
                    if sha256(payload.encode()).hexdigest()!=checksum:raise ResourceUnavailable('现货原始观测摘要不符')
                    obs=Observation.model_validate_json(payload);seen=seen.replace(tzinfo=timezone.utc)
                    if obs.symbol==code and obs.quote and obs.status=='observed' and 0<=(seen-obs.quote.as_of).total_seconds()<=MAX_AGE_SECONDS:
                        result[code].append({'revision':rev,'available_at':seen,'as_of':obs.quote.as_of,'value':obs.quote.price})
                continue
            cur.execute("SELECT r.id,r.first_seen_at_utc,r.payload_sha256,r.payload_json FROM msr_v1_resource r JOIN "
                "(SELECT MIN(id) id FROM msr_v1_resource WHERE resource_key BETWEEN %s AND %s AND first_seen_at_utc<=%s "
                "AND JSON_CONTAINS_PATH(payload_json,'one',%s) GROUP BY resource_key) v ON r.id=v.id",
                ('futu-close:v1:'+str(start),'futu-close:v1:'+str(end),now.replace(tzinfo=None),'$.prices."'+code+'"'))
            for rev,seen,checksum,payload in cur.fetchall():
                if sha256(payload.encode()).hexdigest()!=checksum:raise ResourceUnavailable('跨资产日终快照摘要不符')
                row=CloseReport.model_validate_json(payload);price=row.prices[code]
                if price.unit!=('%' if code.startswith('BD.') else '美元/桶'):continue
                known=max(seen.replace(tzinfo=timezone.utc),row.prices_retrieved_at or row.retrieved_at,row.cutoff)
                if known<=now:result[code][row.session_date]={'revision':rev,'session':row.session_date,'available_at':known,
                                                           'value':price.value,'previous':price.previous_close}
    return result


def release_observations(series,cutoff):
    from . import event_store
    from .event_research import release_audit,release_identity
    releases=[]
    for code in series:
        if code.isdigit():
            versions=event_store.facts(kind='release',subject=code,as_of=cutoff,latest=False,limit=5000)
            if len(versions)<5000:
                groups=defaultdict(list)
                for v in versions:
                    at=v.fact.scheduled_at or v.fact.published_at
                    if at and v.available_at<=cutoff and at<=cutoff:
                        groups[release_identity({'code':code,'period':v.fact.data.get('period'),'release_at':at})].append(v)
                for group in groups.values():
                    at=group[0].fact.scheduled_at or group[0].fact.published_at
                    observed=min((v.available_at for v in group if v.fact.published_at and
                                  v.fact.data.get('actual_value') not in ('',None)),default=cutoff)
                    seen=release_audit(group,observed)
                    releases.extend(seen or [{'code':code,'release_at':at,'first_actual_seen_at':None,
                                             'first_actual_fact_id':None,'historical_import':True}])
    return releases


def report(records,capture,revisions,through):
    from .ratings import calendar
    protocol=register();now=datetime.now(timezone.utc)
    regs=issued([s.revision_id for s in records],now) if records else {}
    rows=[(s,c,regs[s.revision_id]['rules'].get(c.id) if s.revision_id in regs else compile_rule(c,s.edition.evidence))
          for s in records for c in s.edition.cards if c.grade is not None]
    series={g['series'] for _,_,rule in rows if rule for g in rule['gates']}
    clocks=cross_clocks({s for s in series if not s.isdigit()},capture.start,through,now)
    releases=release_observations(series,calendar().session_close(through).to_pydatetime())
    checks=[]
    for saved,card,rule in rows:
        available=max(saved.edition.published_at,saved.first_seen_at)
        result=evaluate(rule,available,through,capture,revisions,releases,clocks) if rule else {'status':'text_only'}
        reg=regs.get(saved.revision_id)
        if reg and reg['source_sha256']!=saved.sha256:raise ResourceUnavailable('反证依据与原评级版本不对应')
        obs=[v for g in result.get('gates',[]) for v in ([g.get('observation')] if g.get('observation') else g.get('observations',[]))]
        checks.append({'source_revision':saved.revision_id,'source_sha256':saved.sha256,'symbol':card.id,
                       'cohort':qualification(reg,available,obs),'registration_revision':reg['registration_revision'] if reg else None,
                       'rule_protocol':reg['protocol'] if reg else protocol.version,
                       'rule':rule,**result})
    return {'protocol':protocol.model_dump(mode='json'),'checked_at':now,'through':through,'checks':checks}


class ReleaseChecks(BaseModel):
    signature:str
    generated_at:AwareDatetime
    checks:list[dict]


LIVE=VERSION+':released'


def update_releases(audit,now):
    """Evaluate the release leg as soon as the original published observation is available."""
    from . import ratings, event_store
    from .event_research import release_identity
    from .research_jobs import database
    from .rating_review import first_entry
    from .resource_store import update_on_change
    cal=ratings.calendar();end=cal.date_to_session(now.astimezone(ratings.NY).date(),direction='next')
    start=cal.session_offset(end,-21).date()
    program=register();register_issued(program,now)
    with database() as conn,conn.cursor() as cur:
        cur.execute('SELECT MAX(resource_revision),(SELECT MAX(id) FROM msr_v1_resource WHERE resource_key LIKE %s) '
                    'FROM msr_v1_rating_publication WHERE eligible=1 AND available_at<=%s',(ISSUED+'%',now.replace(tzinfo=None)))
        watermark,registered_watermark=cur.fetchone()
    pins=sorted((release_identity(r),r.get('fact_id'),r.get('forecast_fact_id'),bool(r.get('source_disagreement'))) for r in audit if r.get('actual') is not None)
    signature=event_store.digest([VERSION,str(end.date()),watermark,registered_watermark,pins])
    def build(_):
        rows=[]
        with database() as conn,conn.cursor() as cur:
            cur.execute('SELECT p.resource_revision,p.published_at,p.available_at,c.card_json FROM msr_v1_rating_publication p '
                'JOIN msr_v1_rating_card c ON p.resource_revision=c.resource_revision WHERE p.eligible=1 AND '
                'p.research_date>=%s AND p.available_at<=%s AND p.resource_revision<=%s',(start,now.replace(tzinfo=None),watermark or 0))
            for rev,published,at,payload in cur.fetchall():
                card=ratings.Rated.model_validate_json(payload);rule=compile_rule(card)
                gates=[g for g in rule['gates'] if g['series'].isdigit()] if rule else []
                if gates:rows.append((rev,published.replace(tzinfo=timezone.utc),at.replace(tzinfo=timezone.utc),card.id,gates))
        regs=issued([r[0] for r in rows],now)
        observed=release_observations({g['series'] for _,_,_,_,gs in rows for g in gs},now)
        checks=[]
        for rev,published,at,sym,gs in rows:
            reg=regs.get(rev)
            if reg:
                rule=reg['rules'].get(sym)
                gs=[g for g in rule['gates'] if g['series'].isdigit()] if rule else []
            limit=min(now,cal.session_close(cal.session_offset(first_entry(at,at),20)).to_pydatetime())
            conditions=[]
            for g in gs:
                status,obs=release_gate(g,at,limit,observed)
                if obs:conditions.append({'gate':g,'status':status,'observation':obs})
            if conditions:checks.append({'source_revision':rev,'symbol':sym,'conditions':conditions,
                'registration_revision':reg['registration_revision'] if reg else None,
                'cohort':qualification(reg,at,[x['observation'] for x in conditions])})
        return ReleaseChecks(signature=signature,generated_at=now,checks=checks).model_dump(mode='json')
    return update_on_change(LIVE,build,ReleaseChecks,None,lambda p:p is not None and p['signature']==signature,
                            source_as_of=lambda p:datetime.fromisoformat(p['generated_at']))


def for_edition(revision,symbol=None,report_revision=None,release_revision=None):
    from . import ratings,research_validation
    from .resource_store import committed_resource,ResourceNotFound
    from .validation_models import ValidationBoard
    book=ratings.saved_rating(symbol,revision)
    ref,_,raw=committed_resource(research_validation.LATEST,ValidationBoard,report_revision)
    audit=raw.get('falsifier_audit') or {}
    if report_revision and not release_revision and max(book.published_at,book.first_seen_at)>datetime.fromisoformat(raw['generated_at']):
        raise LookupError('该评级在指定报告生成时尚未发布')
    checks={r['symbol']:r for r in audit.get('checks',[]) if r['source_revision']==revision}
    reg=issued([revision],datetime.now(timezone.utc)).get(revision) if not report_revision else None
    rows=[]
    for card in book.cards:
        if symbol and card.id!=symbol:continue
        if card.id in checks:rows.append({**checks[card.id],'text':card.falsifier});continue
        rule=reg['rules'].get(card.id) if reg else None if report_revision else compile_rule(card,book.evidence)
        rows.append({'symbol':card.id,'source_revision':revision,'text':card.falsifier,'rule':rule,
                     'status':'awaiting_report' if rule or report_revision else 'text_only',
                     'in_report':False,'registered_at':reg['registered_at'] if reg else None,
                     'registration_revision':reg['registration_revision'] if reg else None,
                     'cohort':qualification(reg,max(book.published_at,book.first_seen_at)) if reg else None})
    release_ref=None
    if release_revision or not report_revision:
        try:
            try:
                release_ref,_,live=committed_resource(LIVE,ReleaseChecks,release_revision)
            except LookupError:
                # Existing links pin the immutable 1.2 resource, even after deployment.
                if release_revision is None:raise
                release_ref,_,live=committed_resource('rating-falsifier/1.2:released',ReleaseChecks,release_revision)
            if release_revision and max(book.published_at,book.first_seen_at)>datetime.fromisoformat(live['generated_at']):
                raise LookupError('该评级在指定发布核验时尚未入库')
            lookup={r['symbol']:r for r in live['checks'] if r['source_revision']==revision}
            for row in rows:
                match=lookup.get(row['symbol'])
                if match:
                    row['release_check']={**match,'checked_at':live['generated_at']}
                    row['daily_status']=row['status']
                    if any(g['status']=='not_triggered' for g in match['conditions']):row['status']='not_triggered'
        except ResourceNotFound:pass
    return {'source_revision':revision,'published_at':book.published_at,'first_seen_at':book.first_seen_at,
            'report_revision':ref,'release_revision':release_ref,'through':raw['data_through'],'protocol':audit.get('protocol'),'checks':rows}
