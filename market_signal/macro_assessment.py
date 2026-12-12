"""Release surprises, macro conditions and independently measured price-state feedback."""
from datetime import date, datetime, timedelta, timezone
from math import isfinite, prod
from statistics import mean, stdev
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveFloat

from .market_context import NY
from .market_state import StateAssessment, assess_prices
from .resource_store import ResourceUnavailable, committed_resource, read_resource, update_on_change
from .ratings import calendar
from .study import context_provider
from .financial_conditions import FinancialConditions, compile_financial_conditions
from .futu_macro import KEY as FINANCIAL_KEY, Monitor
from .policy_expectations import PolicyExpectations

VERSION="macro-assessment/1.3"
KEY="macro-assessment:v1.3"
RELEASE_KEY="macro-release-history:v2"
SYMBOLS=("SPY.US","QQQ.US","SOXX.US","TLT.US","GLD.US")
INDICATORS=(
    ("30771724","核心 PCE 同比","inflation"),
    ("30771661","核心 PCE 环比","inflation"),
    ("30771867","核心 CPI 同比","inflation"),
    ("30771890","非农就业人数变动","growth"),
    ("30771796","ADP 私营就业变动","growth"),
    ("30771865","失业率","growth"),
    ("30771942","ISM 制造业 PMI","growth"),
    ("30771978","ISM 服务业 PMI","growth"),
    ("30771928","ISM 制造业新订单","growth"),
    ("30771968","ISM 服务业新订单","growth"),
    ("30771916","ISM 制造业就业","employment"),
    ("30772006","ISM 服务业就业","employment"),
    ("30771940","ISM 制造业支付价格","inflation"),
    ("30771981","ISM 服务业支付价格","inflation"),
    ("30771885","联邦基金目标利率","policy"),
)
ISM_CODES={code for code,name,_ in INDICATORS if name.startswith('ISM ')}


class ReleaseHistory(BaseModel):
    source: str
    fetched_at: AwareDatetime
    series: list[dict]


class CrossHistory(BaseModel):
    fetched_at: AwareDatetime
    source: str
    session: Literal["regular"] = "regular"
    adjustment: Literal["forward"] = "forward"
    through: date
    closes: dict[str,dict[date,PositiveFloat]]


class IndicatorAssessment(BaseModel):
    model_config=ConfigDict(allow_inf_nan=False)
    code: str
    name: str
    axis: str
    period: str
    release_at: AwareDatetime
    value: float
    previous: float | None
    forecast: float | None
    surprise: float | None
    prior_surprise_samples: int
    surprise_z: float | None
    surprise_percentile: float | None
    change_from_prior_3_mean: float | None
    unit: str
    stale: bool
    source: str = 'Longbridge macrodata'
    source_record_id: str | None = None
    source_url: str | None = None
    source_revision: int | None = None
    period_basis: str = 'reported by source'
    multiplier: str | None = None
    fact_id: int | None = None
    available_at: AwareDatetime | None = None
    forecast_fact_id: int | None = None
    source_disagreement: bool = False


class PendingRelease(BaseModel):
    code: str
    name: str
    period: str
    release_at: AwareDatetime
    forecast: float | None
    previous: float | None
    status: Literal['awaiting_release','awaiting_source_actual']


class MacroAssessment(BaseModel):
    model_version: str = VERSION
    as_of: AwareDatetime
    data_status: str
    indicators: list[IndicatorAssessment]
    conditions: dict[str,str]
    market_state: StateAssessment | None
    core_pce_3m_annualized_pct: float | None
    financial_conditions: FinancialConditions | None = None
    gaps: list[str]
    history_vintage: str = "source history as returned at fetch; first-release vintages unverified"
    probability_up: None = None
    pending_releases: list[PendingRelease] = Field(default_factory=list)
    policy_expectations: PolicyExpectations | None = None
    release_quality: list[dict] = Field(default_factory=list)
    release_signature: str | None = None
    revision_id: int | None = None


def number(value):
    try:
        f=float(value)
        return f if isfinite(f) else None
    except (TypeError,ValueError):
        return None


def released_rows(raw, now):
    latest={}
    for r in raw.get("data",[]):
        stamp=r.get("release_at")
        if not stamp or number(r.get("actual_value")) is None:
            continue
        when=datetime.fromisoformat(stamp)
        if when.utcoffset() is None or when>now:
            continue
        key=r["period"]
        if key not in latest or when>datetime.fromisoformat(latest[key]["release_at"]):
            latest[key]=r
    return sorted(latest.values(),key=lambda r:r["release_at"])


def pending_release(spec, now):
    observed=released_rows(spec['raw'],now)
    last=datetime.fromisoformat(observed[-1]['release_at']) if observed else None
    candidates=[]
    for row in spec['raw'].get('data',[]):
        try:stamp=datetime.fromisoformat(row.get('release_at') or '')
        except (TypeError,ValueError):continue
        if stamp.utcoffset() is None or (last is not None and stamp<=last):continue
        if stamp>now or number(row.get('actual_value')) is None:
            candidates.append((stamp,row))
    if not candidates:return None
    stamp,row=min(candidates,key=lambda item:item[0])
    return PendingRelease(code=spec['code'],name=spec['name'],period=row['period'],release_at=stamp,
        forecast=number(row.get('forecast_value')),previous=number(row.get('previous_value')),
        status='awaiting_release' if stamp>now else 'awaiting_source_actual')


def release_statistics(spec, now):
    rows=released_rows(spec['raw'],now)
    if not rows:
        return None
    latest=rows[-1]
    value=number(latest["actual_value"])
    forecast=number(latest.get("forecast_value"))
    surprise=value-forecast if forecast is not None else None
    history=[]
    for r in rows[:-1][-36:]:
        actual,estimate=number(r.get("actual_value")),number(r.get("forecast_value"))
        if actual is not None and estimate is not None:
            history.append(actual-estimate)
    z=rank=None
    if surprise is not None and len(history)>=12:
        scale=stdev(history)
        if scale>0:
            z=(surprise-mean(history))/scale
        rank=100*(sum(x<surprise-1e-10 for x in history)+.5*sum(abs(x-surprise)<1e-10 for x in history))/len(history)
    prior=[number(r["actual_value"]) for r in rows[-4:-1]]
    unit=latest.get("unit") or "unknown"
    if spec["code"]=="30771890" and not latest.get('fact_id'):
        unit="千人（BLS 2026-11-06 发布核对同源尺度）"
    elif spec["code"]=="30771796" and not latest.get('fact_id'):
        unit="来源人数单位（倍率待核；惊喜标准化沿用同源尺度）"
    return IndicatorAssessment(code=spec["code"],name=spec["name"],axis=spec["axis"],period=latest["period"],
        release_at=latest["release_at"],value=value,previous=number(latest.get("previous_value")),
        forecast=forecast,surprise=round(surprise,6) if surprise is not None else None,
        prior_surprise_samples=len(history),surprise_z=round(z,3) if z is not None else None,
        surprise_percentile=round(rank,2) if rank is not None else None,
        change_from_prior_3_mean=round(value-mean(prior),4) if len(prior)==3 else None,
        unit=unit,stale=(now-datetime.fromisoformat(latest["release_at"])).days>62,
        source=latest.get('source','Longbridge macrodata'),source_record_id=latest.get('source_record_id'),
        source_url=latest.get('source_url'),source_revision=latest.get('source_revision'),
        period_basis=latest.get('period_basis','reported by source'),multiplier=latest.get('multiplier'),
        fact_id=latest.get('fact_id'),available_at=latest.get('available_at'),
        forecast_fact_id=latest.get('forecast_fact_id'),source_disagreement=latest.get('source_disagreement',False))


def overlay_releases(history, audit):
    """Use the same archived observation as the factor model; retain past rows for trends."""
    from .event_research import stamp
    from .ism_sources import SOURCE as ISM_SOURCE
    supported = {code:(name,axis) for code,name,axis in INDICATORS}
    specs = {spec['code']:{**spec,'raw':{**spec['raw'],'data':list(spec['raw'].get('data',[]))}}
             for spec in history.series}
    for item in reversed(audit):
        code = item['code']
        if code not in supported or not item.get('unit') or (code in ISM_CODES and item['source'] != ISM_SOURCE):
            continue
        name, axis = supported[code]
        spec = specs.setdefault(code,dict(code=code,name=name,axis=axis,raw={'data':[]}))
        period = item.get('period') or ''
        if len(period)==7:period+='-01'
        old = next((r for r in spec['raw']['data'] if r.get('period')==period),None)
        if old and ((stamp(old.get('release_at')) and stamp(old['release_at']) > stamp(item['release_at'])) or
                    (number(old.get('actual_value')) is not None and item['actual'] is None)):
            continue
        row = dict(period=period,release_at=item['release_at'],actual_value=item['actual'],
            forecast_value=item['latest_source_forecast'],previous_value=item['previous'],
            unit=item['unit'],multiplier=item['multiplier'],source=item['source'],
            source_record_id=item['source_record_id'],source_url=item['source_url'],
            source_revision=item['source_revision'],period_basis=item['period_basis'],
            fact_id=item['fact_id'],available_at=item['available_at'],forecast_fact_id=item['forecast_fact_id'],
            source_disagreement=item['source_disagreement'])
        spec['raw']['data'] = [r for r in spec['raw']['data'] if r.get('period')!=period]+[row]
    return history.model_copy(update={'series':list(specs.values())})


def conditions(indicators):
    rows={r.code:r for r in indicators if not r.stale}
    growth=rows.get("30771942")
    services=rows.get("30771978")
    core=rows.get("30771724")
    rate=rows.get("30771885")
    def activity(r):
        if not r:
            return "缺少近期发布"
        trend=r.change_from_prior_3_mean
        move=('，前三期样本不足' if trend is None else '，较前三期'+('增强' if trend>0 else '减弱' if trend<0 else '持平'))
        return str(r.value)+" · "+("扩张" if r.value>50 else "收缩" if r.value<50 else "持平")+move+"（"+r.period[:7]+"）"
    def ism_pair(codes,labels):
        parts=[]
        for code,sector in codes:
            row=rows.get(code)
            if row is None:parts.append(sector+'：缺少近期发布');continue
            direction=labels[0] if row.value>50 else labels[1] if row.value<50 else '持平'
            change=row.value-row.previous if row.previous is not None else None
            move='，较前值 '+f'{change:+.1f}'+' 点' if change is not None else ''
            parts.append(sector+' '+str(row.value)+' · '+direction+move+'（'+row.period[:7]+'）')
        return '；'.join(parts)
    inflation="缺少近期发布"
    if core:
        change=core.change_from_prior_3_mean
        inflation="核心 PCE 同比 "+str(core.value)+"%，较前三期"+("升温" if change and change>0 else "降温" if change and change<0 else "持平")
    policy="缺少近期政策目标序列"
    if rate:
        change=rate.value-rate.previous if rate.previous is not None else None
        policy="目标利率序列 "+str(rate.value)+"%，较来源前值"+("上升" if change and change>0 else "下降" if change and change<0 else "持平")
    return {"manufacturing":activity(growth),"services":activity(services),"inflation":inflation,"policy":policy,
        'ism_orders':ism_pair([('30771928','制造业'),('30771968','服务业')],('订单增加','订单减少')),
        'ism_employment':ism_pair([('30771916','制造业'),('30772006','服务业')],('就业增加','就业减少')),
        'ism_prices':ism_pair([('30771940','制造业'),('30771981','服务业')],('投入价格上涨','投入价格下降'))}


def compile_assessment(releases, prices, now, financial=None, policy=None):
    indicators=[r for spec in releases.series if (r:=release_statistics(spec,now)) is not None]
    gaps=[]
    pending=[item for spec in releases.series if (item:=pending_release(spec,now)) is not None]
    gaps.extend(item.name+' '+item.period[:7]+' 已到公布时刻，来源实际值暂缺；旧期读数不代表本期'
                for item in pending if item.status=='awaiting_source_actual')
    gaps.extend(spec["name"]+" 刷新失败，当前输入暂缺" for spec in releases.series if spec.get("error"))
    for code,name,_ in INDICATORS:
        if not any(r.code==code and not r.stale for r in indicators):
            gaps.append(name+" 缺少近期有效发布")
    state=None
    if prices:
        cal=calendar()
        days=list(cal.sessions_in_range(min(prices.closes["SPY.US"]),prices.through).date)
        try:
            state=assess_prices(prices.closes,days)
        except ValueError:
            gaps.append("跨资产日线覆盖或长度不足")
        latest=cal.date_to_session(now.astimezone(NY).date(),direction="previous")
        if now<cal.session_close(latest):
            latest=cal.previous_session(latest)
        if prices.through<latest.date():
            gaps.append("价格状态尚未覆盖最近完成交易日")
    else:
        gaps.append("跨资产价格状态缺失")
    mom=next((s for s in releases.series if s["code"]=="30771661"),None)
    rows=released_rows(mom["raw"],now) if mom else []
    periods=[date.fromisoformat(r["period"]) for r in rows[-3:]]
    # Require adjacent monthly releases before annualizing three months.
    adjacent=len(periods)==3 and all((b.year*12+b.month)-(a.year*12+a.month)==1 for a,b in zip(periods,periods[1:]))
    annualized=100*(prod(1+number(r["actual_value"])/100 for r in rows[-3:])**4-1) if adjacent else None
    if any(r.unit.startswith("来源人数") for r in indicators):
        gaps.append("ADP 返回的 Person 单位与显示倍率需核对；保留同源原值，仅标准化预期误差")
    if financial:
        gaps.extend(financial.gaps)
    return MacroAssessment(as_of=now,data_status="partial" if gaps else "available",indicators=indicators,
        conditions=conditions(indicators),market_state=state,financial_conditions=financial,
        core_pce_3m_annualized_pct=round(annualized,3) if annualized is not None else None,gaps=gaps,pending_releases=pending,
        policy_expectations=policy)


def latest_closed():
    now=datetime.now(timezone.utc)
    cal=calendar()
    session=cal.date_to_session(now.astimezone(NY).date(),direction="previous")
    if now<cal.session_close(session):
        session=cal.previous_session(session)
    return session.date()


def source_prices():
    through=latest_closed()
    def fetch():
        provider=context_provider()
        closes={k:provider.daily_closes(k,date(2023,1,1),through,"forward") for k in SYMBOLS}
        return CrossHistory(fetched_at=datetime.now(timezone.utc),source="Longbridge regular forward-adjusted closes",
                            through=through,closes=closes).model_dump(mode="json")
    return CrossHistory.model_validate(read_resource("macro-cross-history:v1:"+str(through),fetch,CrossHistory,None))


def calendar_releases(calendar_data):
    supported={code:name for code,name,_ in INDICATORS}
    return [{**row,'code':str(row['series_id']).removeprefix('ind:')} for day in (calendar_data or {}).get('days',[])
            for row in day.get('events',[]) if str(row.get('series_id') or '').removeprefix('ind:') in supported]


def source_releases(calendar_data=None):
    def fetch():
        from time import sleep
        provider=context_provider()
        rows=[]
        for code,name,axis in INDICATORS:
            if code in ISM_CODES:continue
            try:
                raw=provider.macro_history(code,date(2023,1,1),datetime.now(NY).date())
                error=None
            except RuntimeError as exc:
                raw,error={"data":[]},type(exc).__name__
            rows.append({"code":code,"name":name,"axis":axis,"raw":raw,"error":error})
            sleep(1.05)
        from .ism_sources import series as ism_series
        try:previous=committed_resource(RELEASE_KEY,ReleaseHistory)[2]['series']
        except ResourceUnavailable:previous=[]
        rows.extend(ism_series([item for item in INDICATORS if item[0] in ISM_CODES],datetime.now(timezone.utc),previous))
        return ReleaseHistory(source="Longbridge macrodata (non-ISM); Futu economic calendar (ISM)",
                              fetched_at=datetime.now(timezone.utc),series=rows).model_dump(mode="json")
    def valid_until(data):
        from .event_research import stamp
        now=datetime.now(timezone.utc)
        overdue=any((p:=pending_release(spec,now)) is not None and p.status=='awaiting_source_actual' for spec in data['series'])
        fetched=datetime.fromisoformat(data['fetched_at'])
        deadlines=[fetched+timedelta(seconds=300 if overdue or any(s.get('error') for s in data['series']) else 3600)]
        deadlines.extend(p.release_at for spec in data['series'] if
            (p:=pending_release(spec,fetched)) is not None and p.release_at>fetched)
        for row in calendar_releases(calendar_data):
            at=stamp(row['timestamp'])
            if at is None:continue
            if at>fetched:deadlines.append(at);continue
            if now-at>timedelta(hours=6):continue
            spec=next((s for s in data['series'] if s['code']==row['code']),{'raw':{}})
            if not any(stamp(r['release_at'])>=at for r in released_rows(spec['raw'],now)):
                deadlines.append(fetched+timedelta(seconds=30 if now-at<=timedelta(minutes=15) else 300))
        return min(deadlines)
    raw=read_resource(RELEASE_KEY,fetch,ReleaseHistory,3600,valid_until=valid_until)
    from .event_research import sync_releases
    sync_releases(raw)
    return ReleaseHistory.model_validate(raw)


def assessment(calendar_data=None):
    now=datetime.now(timezone.utc)
    from .event_store import facts, digest
    from .event_research import release_audit, release_fingerprint
    from .policy_expectations import current
    policy=current()
    releases=source_releases(calendar_data)
    now=datetime.now(timezone.utc)
    versions=facts(kind='release',as_of=now,latest=False,limit=5000)
    audit=release_audit(versions,now)
    from .event_research import stamp
    scheduled=calendar_releases(calendar_data)
    signature=digest([[release_fingerprint(row) for row in audit],sorted(
        (r['code'],r['timestamp'],stamp(r['timestamp'])<=now,number(r.get('actual'))) for r in scheduled)])
    releases=overlay_releases(releases,audit)
    try:
        revision,_,raw=committed_resource(FINANCIAL_KEY,Monitor)
        financial=compile_financial_conditions(Monitor.model_validate(raw).close,now,revision)
    except ResourceUnavailable:
        financial=compile_financial_conditions(None,now)
    def compute(previous):
        try:
            prices=source_prices()
        except RuntimeError:
            prices=None
        result=compile_assessment(releases,prices,datetime.now(timezone.utc),financial,policy)
        result.release_quality=audit
        result.release_signature=signature
        names={code:name for code,name,_ in INDICATORS}
        for row in scheduled:
            at=stamp(row['timestamp'])
            current=next((r for r in result.indicators if r.code==row['code']),None)
            if (at is None or at>now or now-at>timedelta(hours=6) or current and current.release_at>=at or
                    any(r.code==row['code'] and r.release_at==at for r in result.pending_releases)):
                continue
            result.pending_releases.append(PendingRelease(code=row['code'],name=names[row['code']],
                period=row.get('period') or '来源报告期待核',release_at=at,forecast=None,previous=None,status='awaiting_source_actual'))
            result.gaps.append(names[row['code']]+' 已到公布时刻，本模型采用的实际值尚未核对；旧期读数不代表本期')
        if len(versions)==5000:result.gaps.append('发布版本查询达到5000条上限，首次发布与预期核验可能不完整')
        return result.model_dump(mode="json")
    raw=update_on_change(KEY,compute,MacroAssessment,300,
        lambda prior:(prior.get('model_version')==VERSION and (prior.get("financial_conditions") or {}).get("source_signature")==financial.source_signature and
                     (prior.get('policy_expectations') or {}).get('source_revision')==policy.source_revision and
                     prior.get('release_signature')==signature),
        source_as_of=lambda row:datetime.fromisoformat(row["as_of"]))
    from .probability_research import archive
    revision,_,_=committed_resource(KEY,MacroAssessment)
    archive(raw,revision)
    return {**raw,'revision_id':revision}
