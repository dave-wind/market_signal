"""Freeze an institution-informed question before the release and track the first observed result."""
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import AwareDatetime, BaseModel, Field
from pypdf.errors import PyPdfError

from . import factor_research, filing_research
from .event_store import digest
from .public_finance import source_issue
from .resource_store import ResourceNotFound, committed_resource, update_on_change

KEY='institution-checks/1.0:latest'
RULES={
    '30771844':('inflation','核心 CPI 环比','高于事前预期支持广义通胀压力，低于则削弱。服务价格需另核分项。'),
    '30771867':('inflation','核心 CPI 同比','高于事前预期支持广义通胀压力，低于则削弱。'),
    '30771724':('inflation','核心 PCE','按同口径预期比较通胀压力，留意随后的修订。'),
    '30771890':('growth','非农就业','新增就业高于事前预期支持劳动需求，低于则削弱；同时观察失业率。'),
    '30771865':('growth','失业率','失业率低于事前预期支持劳动市场韧性，需结合劳动供给。'),
    '30771885':('policy','政策利率','按同口径数值比较政策利率与事前预期；前瞻指引另核声明。'),
    'statement':('policy','FOMC 声明','核对已发表的声明和经济预测，记录具体日期、条件与措辞。'),
    'press_conference':('policy','FOMC 记者会','核对发言原文，再解释政策路径与市场定价的差异。'),
}


class Check(BaseModel):
    key:str
    code:str
    name:str
    period:str | None = None
    release_at:AwareDatetime
    frozen_at:AwareDatetime
    catalog_revision:int
    views:list[dict]
    question:str
    forecast:float | None=None
    forecast_fact_id:int | None=None
    status:str='待发布'
    outcome:dict | None=None
    source_checked_at:AwareDatetime | None=None
    reconciliation:dict | None=None


class Board(BaseModel):
    cases:list[Check]=Field(default_factory=list)


def compile_cases(prior, factors, catalog, now, read_policy=None):
    from .event_research import release_identity
    cases={r['key']: dict(r) for r in (prior or {}).get('cases',[]) if datetime.fromisoformat(r['release_at'])>=now-timedelta(days=90)}
    identities={release_identity(r) for r in cases.values()}
    available = datetime.fromisoformat(catalog['imported_at'])
    for row in factors.get('upcoming',[]):
        code=row.get('code') or row.get('phase')
        release=datetime.fromisoformat(row['release_at'])
        if code not in RULES or not available<=now<release or release>now+timedelta(days=15):
            continue
        key=release_identity({**row,'code':code})
        if key in identities:
            continue
        identities.add(key)
        dimension,name,question=RULES[code]
        views=[{'id':s['id'],'publisher':s['publisher'],'horizon':s['horizon'],'view':s['factor_views'][dimension],
                'url':s['url'],'locator':s.get('locator')} for s in catalog['sources'] if s['status']=='current_view' and dimension in s['factor_views']]
        if views:
            cases[key]=Check(key=key,code=code,name=name,period=row.get('period'),release_at=release,
                frozen_at=now,catalog_revision=catalog['revision'],views=views,question=question,
                forecast=row.get('latest_source_forecast'),forecast_fact_id=row.get('fact_id')).model_dump(mode='json')
    actuals={release_identity(r):r for r in factors.get('release_quality',[])}
    for case in cases.values():
        at=datetime.fromisoformat(case['release_at'])
        if now<at or case.get('outcome'):
            continue
        actual=actuals.get(release_identity(case))
        if case['code'] in ('statement','press_conference'):
            checked=case.get('source_checked_at')
            if not checked or now-datetime.fromisoformat(checked)>=timedelta(hours=1):
                case['status']='待核原文'
                if read_policy:
                    case['source_checked_at']=now.isoformat()
                    try:
                        case['outcome']=read_policy(case['code'],at)
                        case['status']='已核对官方原文'
                    except (httpx.HTTPError,PyPdfError,ValueError,OSError,RuntimeError) as exc:
                        case['status']='待核原文 · '+source_issue(exc)
            continue
        case['status']='待核首次实际值'
        if not actual or actual.get('historical_import') or actual.get('first_actual') is None:
            continue
        if actual.get('source_disagreement'):
            case['status']='实际来源分歧'
            continue
        seen=actual.get('first_actual_seen_at')
        if not seen or not at<=datetime.fromisoformat(seen)<=now:
            continue
        case['outcome']={k:actual.get(k) for k in ('first_actual','first_actual_fact_id','first_actual_seen_at',
                             'pre_release_forecast','forecast_fact_id','surprise','unit','multiplier')}
        case['status']='已核对首次实际值' if actual.get('surprise') is not None else '已公布 · 缺事前预期'
    return Board(cases=sorted(cases.values(),key=lambda x:(x['release_at'],x['code']))).model_dump(mode='json')


def refresh(factors):
    now=datetime.now(timezone.utc)
    catalog=factor_research.latest(now)
    def build(prior):
        from .release_comparison import reconcile
        board=compile_cases(prior,factors,catalog,now,filing_research.policy_document)
        reconcile(board['cases'], now, factors.get('release_quality', []))
        return board
    return update_on_change(KEY,build,Board,45,
                            lambda row:all(c.get('reconciliation') for c in row['cases']
                                           if c['code'] not in ('statement','press_conference')),
                            source_as_of=lambda _:now)


def latest():
    try:
        return committed_resource(KEY,Board)[2]
    except ResourceNotFound:
        return {'cases':[]}
