"""Agricultural markets and weather. Read-only evidence, never a production rating."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta, timezone
from statistics import mean
from typing import Literal

from pydantic import AwareDatetime

from . import agri_sources as sources, price_quality, ratings, research_metrics, sectors
from .evidence_contract import Contract
from .market_context import NY,load_settings
from .resource_store import (committed_resource, resources_at, ResourceNotFound, ResourceUnavailable,
                             update_on_change)
from .study import context_provider

VERSION='agriculture/1.1'
# Keep immutable 1.0 observations addressable by their original revision.
PREFIX='agriculture/1.0'
KEY=PREFIX+':board'
TOPIC='agriculture'
FUNDS={'MOO.US':'全球农业企业','DBA.US':'综合农产品','CORN.US':'玉米','SOYB.US':'大豆','WEAT.US':'小麦'}
COMPANIES={'NTR.US':'化肥','MOS.US':'化肥','CF.US':'化肥','CTVA.US':'植保','VYLR.US':'种子与遗传育种','DE.US':'农机',
           'ADM.US':'加工与贸易','VMI.US':'灌溉设备','TSN.US':'食品与养殖'}
INTERVALS={'outlook':2,'drought':12,'crop':6,'wasde':6}
MAX_AGE_DAYS={'outlook':2,'drought':12,'crop':14,'wasde':45}


class Release(Contract):
    observed_at: AwareDatetime
    data: dict
    failed: bool = False
    previous: dict | None = None


class Panel(Contract):
    version: Literal['agriculture/1.0','agriculture/1.1']=VERSION
    observed_at: AwareDatetime
    session: str
    price_day: date
    markets: dict
    releases: dict
    revisions: dict[str,int]
    states: dict[str,str]
    probability_up: None=None
    validated_predictive_edge: Literal[False]=False


def source_key(name):
    return PREFIX+':'+name


def update_source(name,*,retry=False):
    def load(old):
        try:
            fresh=sources.collect(name,datetime.now(timezone.utc))
            prior=(old or {}).get('data') or {}
            if prior and fresh['source_date']<prior['source_date']:
                raise ValueError('out-of-order release')
            if name=='outlook' and prior and datetime.fromisoformat(fresh['issued_at'])<datetime.fromisoformat(prior['issued_at']):
                raise ValueError('older outlook')
            if prior==fresh:
                return {**old,'failed':False}
            previous=None
            if name=='outlook' and prior:
                previous={k:prior[k] for k in ('issued_at','windows')}
            return Release(observed_at=datetime.now(timezone.utc),data=fresh,
                           previous=previous).model_dump(mode='json')
        except sources.SOURCE_ERRORS:
            if old:return {**old,'failed':True}
            return Release(observed_at=datetime.now(timezone.utc),data={},failed=True).model_dump(mode='json')
    # Failed refreshes are retried on a shorter clock. No extra calls from the dashboard.
    def ready(x):
        return not x.get('failed') and (name!='wasde' or bool(x['data'].get('report_month')))
    key=source_key(name)
    try:
        _,checked,previous=committed_resource(key,Release)
        if not retry and previous.get('failed') and datetime.now(timezone.utc)-checked<timedelta(minutes=30):return
    except ResourceNotFound:
        pass
    return update_on_change(key,load,Release,INTERVALS[name]*3600,ready,lock_seconds=60,
                            source_as_of=lambda x:datetime.fromisoformat(x['observed_at']))


def releases_at(cutoff):
    keys={source_key(n):n for n in INTERVALS}
    rows,refs={},{}
    for key,(rid,_,raw) in resources_at(list(keys),Release,cutoff).items():
        name=keys[key]
        if datetime.fromisoformat(raw['observed_at'])<=cutoff:
            rows[name]=raw
            refs[name]=rid
    return rows,refs


def source_state(name,row,now):
    if not row or not row.get('data'):return 'missing'
    if datetime.fromisoformat(row['observed_at'])>now:return 'missing'
    item=row['data']
    today=now.astimezone(NY).date()
    age=(today-date.fromisoformat(item['source_date'])).days
    if age<0:return 'missing'
    if row.get('failed'):return 'refresh_failed'
    if name=='crop' and item.get('season_ended'):return 'season_ended'
    if name=='outlook':
        stamp=datetime.fromisoformat(item['issued_at'])
        if stamp>now:return 'missing'
        if now-stamp>timedelta(hours=48):return 'stale'
    if age>MAX_AGE_DAYS[name]:return 'stale'
    if name=='drought' and (item['missing'] or any(
            v['map_date']!=item['source_date'] for v in item['states'].values())):return 'partial'
    if name=='outlook' and any(len(x['states'])!=len(sources.STATES) for x in item['windows'].values()):
        return 'partial'
    if name=='wasde' and len(item['rows'])<3:return 'partial'
    return 'available'


def quote_window(now):
    cal=ratings.calendar()
    d=now.astimezone(NY).date()
    calendar={'half_trading_days':[],'trading_days':[]}
    for day in cal.sessions_in_range(d-timedelta(days=14),d).date:
        half=cal.session_close(day).to_pydatetime().astimezone(NY).hour<16
        calendar['half_trading_days' if half else 'trading_days'].append(str(day))
    return sectors._quote_window(now,calendar)


def measure_market(raw, now, companies, quality=None):
    settings=load_settings()
    window=quote_window(now)
    session,day=window[:2]
    if not day:raise ResourceUnavailable('农业行情缺少交易日历')
    tickers=[*FUNDS,*companies]
    by_code={q['symbol']:q for q in raw}
    rows={}
    for code in tickers:
        member=sectors._member(code,by_code,window,now,settings.quote_max_age_seconds)
        kind='equity_etf' if code=='MOO.US' else 'futures_fund' if code in FUNDS else 'company_sample'
        item=dict(name=FUNDS.get(code) or COMPANIES.get(code,code),kind=kind,at=member['as_of'],
                  last=member['last_price'] if member['status']=='available' else None,
                  change_pct=member['return_pct'],status=member['status'],basis='quote')
        if code in FUNDS and session=='last_regular_close' and quality is not None and quality.through==day:
            days=quality.sessions[-2:]
            if (len(days)==2 and days[-1]==day and days[0]==ratings.calendar().previous_session(day).date()
                    and not research_metrics.window_check(quality,code,days)):
                item.update(change_pct=round(research_metrics.returns(quality,code,days),4),
                            last=quality.checks[code].pairs[day][0],basis='verified_forward',
                            at=member['as_of'] if member['status']=='available' else None,
                            verified_at=quality.generated_at.isoformat(),status='available')
                window20=quality.sessions[-21:]
                if (len(window20)==21 and list(ratings.calendar().sessions_in_range(window20[0],day).date)==window20
                        and not research_metrics.window_check(quality,code,window20)):
                    move=research_metrics.returns(quality,code,window20)
                    if code=='MOO.US':
                        move=(None if research_metrics.window_check(quality,'SPY.US',window20)
                              else move-research_metrics.returns(quality,'SPY.US',window20))
                    item['trailing_target_20d']=round(move,4) if move is not None else None
            elif code in quality.checks:
                item.update(change_pct=None,last=None,status='disputed',basis='quality_gap')
        rows[code]=item
    return session,day,rows


def refresh_market(topic):
    def load(old):
        try:
            raw=context_provider().quotes([*FUNDS,*topic.companies])
        except (RuntimeError,OSError,ValueError):
            raw=[]
        now=datetime.now(timezone.utc)
        releases,refs=releases_at(now)
        session,day=quote_window(now)[:2]
        quality=None
        if session=='last_regular_close' and day:
            try:
                idx,_,payload=price_quality.read_board(day)
                board=price_quality.Board.model_validate(payload)
                if board.generated_at<=now and board.through==day:
                    refs['quality']=idx
                    quality=board
            except ResourceNotFound:
                pass
        session,day,markets=measure_market(raw,now,topic.companies,quality)
        panel=Panel(observed_at=now,session=session,price_day=day,releases=releases,markets=markets,
                    revisions=refs,states={k:v[2] for k,v in sources.STATES.items()}).model_dump(mode='json')
        # Preserve the first observation of a completed close, even across restarts.
        if old and session=='last_regular_close' and all(v==old.get(k) for k,v in panel.items() if k!='observed_at'):
            return old
        return panel
    def reusable(panel):
        return (panel['version']==VERSION and (panel['session'],panel['price_day'])==(session,str(day))
                and all(panel['revisions'].get(k)==v for k,v in pins.items())
                and all(x.get('basis')!='verified_forward' or x.get('verified_at') for x in panel['markets'].values())
                and set(panel['markets'])==set(FUNDS)|set(topic.companies))
    _,pins=releases_at(datetime.now(timezone.utc))
    session,day=quote_window(datetime.now(timezone.utc))[:2]
    if session=='last_regular_close' and day:
        try:pins['quality']=price_quality.read_board(day)[0]
        except ResourceNotFound:pass
    return update_on_change(KEY,load,Panel,90 if session!='last_regular_close' else 600,reusable,
                            source_as_of=lambda x:datetime.fromisoformat(x['observed_at']),lock_seconds=45)


def refresh(topic):
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='agri-source') as pool:
        list(pool.map(update_source,INTERVALS))
    return refresh_market(topic)


def view(panel, now):
    """Re-evaluate age at the actual decision time. Pinned replays use their original cutoff."""
    current=quote_window(now)[:2]
    data=panel.model_dump(mode='json')
    if panel.observed_at>now:raise ResourceNotFound('农业资料尚未可见')
    settings=load_settings()
    for item in data['markets'].values():
        if item['status']!='available':continue
        at=datetime.fromisoformat(item['at'] or item['verified_at'])
        if current!=(panel.session,panel.price_day) or at>now or (
                panel.session!='last_regular_close' and (now-at).total_seconds()>settings.quote_max_age_seconds):
            item.update(status='stale',change_pct=None,last=None)
    data['coverage']={name:source_state(name,data['releases'].get(name),now) for name in INTERVALS}
    data['funds_available']=sum(data['markets'][s]['status']=='available' for s in FUNDS)
    return data


def read(revision=None):
    rid,_,raw=committed_resource(KEY,Panel,revision)
    panel=Panel.model_validate(raw)
    when=panel.observed_at if revision else datetime.now(timezone.utc)
    return dict(revision=rid,**view(panel,when))


def briefing(cutoff, day, session, refs, gaps):
    """Embed the same source vintages in every frozen packet. Suppress unusable model inputs."""
    try:
        result=resources_at([KEY],Panel,cutoff)
        if KEY not in result:raise ResourceNotFound('尚无截点前可用的农业观测')
        rid,_,raw=result[KEY]
        data=view(Panel.model_validate(raw),cutoff)
    except (LookupError,ValueError,ResourceUnavailable):
        gaps.append('农业外部证据暂缺')
        return dict(version=VERSION,coverage={k:'missing' for k in INTERVALS},evidence={},markets={})
    refs['agriculture']=rid
    return model_data(data,day,session,gaps)


def model_data(data,day,session,gaps):
    usable={}
    for name,status in data['coverage'].items():
        if status not in ('available','partial'):continue
        row=data['releases'][name]
        facts={k:v for k,v in row['data'].items() if k!='url'}
        if name=='drought':
            facts['states']={k:{n:v for n,v in x.items() if n!='url'}
                             for k,x in facts['states'].items() if x['map_date']==facts['source_date']}
        usable[name]=dict(observed_at=row['observed_at'],**facts)
        if name=='outlook' and row.get('previous'):
            usable[name]['prior_outlook']=row['previous']
    if data['coverage'].get('crop')=='season_ended':
        gaps.append('USDA 生长季周报已结束')
    missing=[k for k,v in data['coverage'].items() if v not in ('season_ended','available')]
    if missing:gaps.append('农业来源不全 '+' / '.join(missing))
    quotes=data['markets'] if data['price_day']==str(day) and data['session']==session else {}
    if not quotes or data['funds_available']<len(FUNDS):gaps.append('农业产品行情不全')
    return dict(version=data.get('version',VERSION),coverage=data['coverage'],states=data['states'],
                evidence=usable,markets=quotes,as_of=data['observed_at'])


def research_input(revision):
    data=read(revision)
    day=date.fromisoformat(data['price_day'])
    limits=[]
    facts=model_data(data,day,data['session'],limits)
    facts.update(session=data['session'],limitations=limits,
        basis='固定历史观测。MOO 为全球农业企业，相对 SPY 衡量 20 日强弱。其余四只基金按自身 20 日收益。'
              '报价时点与气象展望各自独立。五州未按面积加权。停更的周报仅标明日期，不代表当前长势。')
    gaps=[] if facts['evidence'] and data['funds_available'] else ['农业气候或市场资料不足']
    return day,dict(agriculture=revision,**data['revisions']),facts,gaps
