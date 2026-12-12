"""Current company snapshots, preserving native periods and financial units."""
from datetime import datetime,timezone,timedelta

from pydantic import AwareDatetime,Field
from .event_models import Contract
from .market_context import NY
from .resource_store import read_resource,committed_resource


class CompanyEvidence(Contract):
    symbol: str
    observed_at: AwareDatetime
    source: str = 'Longbridge company, quarterly financial-report and valuation'
    identity: dict
    financial_report: dict
    valuation: dict
    gaps: list[str] = Field(default_factory=list)
    vintage: str = 'current_at_collection; not independently verified first-release financial vintages'


def current(symbol,provider,identity):
    key='company-evidence/1.0:'+symbol+':'+str(datetime.now(NY).date())
    def load():
        values,gaps={},[]
        for field,reader in (('financial_report',provider.company_financials),('valuation',provider.valuation)):
            try:
                raw=reader(symbol)
                if not isinstance(raw,dict) or not raw:raise ValueError('empty source')
                values[field]=raw
            except (RuntimeError,ValueError):
                values[field]={};gaps.append(field+' 来源暂缺')
        return CompanyEvidence(symbol=symbol,observed_at=datetime.now(timezone.utc),identity=identity,
            **values,gaps=gaps).model_dump(mode='json')
    raw=read_resource(key,load,CompanyEvidence,86400,
        valid_until=lambda row:datetime.fromisoformat(row['observed_at'])+timedelta(seconds=300 if row['gaps'] else 86400))
    revision,_,_=committed_resource(key,CompanyEvidence)
    # Keep the entire response in MySQL. Bound only the inference representation;
    # source multipliers, units, fiscal periods and dates are never recomputed.
    def compact(value,field=''):
        if isinstance(value,dict):return {k:compact(v,k) for k,v in value.items() if k not in ('ai_summary','ai_analysis','aichat_data')}
        if isinstance(value,list):
            selected=value[:4] if field=='values' else value[-8:] if field=='list' and value and isinstance(value[0],dict) and 'timestamp' in value[0] else value
            return [compact(v) for v in selected]
        return value
    result=compact(raw)
    result['valuation']={key:value for key,value in result['valuation'].items() if key in ('overview','history','metrics','range','peers')}
    result.update(source_revision=revision,evidence_coverage='最近四个来源财务期间；估值最多八个来源日期；完整原始响应见 source_revision')
    return result
