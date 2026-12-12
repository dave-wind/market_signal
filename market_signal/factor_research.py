"""Reviewed public research, with receipt-time eligibility and exact source citations."""
from datetime import date, datetime, timedelta, timezone
import json
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .event_store import digest
from .market_context import ROOT
from .resource_store import ResourceNotFound, resources_at, update_on_change

VERSION = 'factor-research/1.0'
KEY = VERSION+':catalog'
DIMENSIONS = ('growth','inflation','policy','financial','risk')


class ResearchSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^research\.[a-z0-9_-]+$')
    kind: Literal['paper','institutional_view']
    publisher: str
    authors: str
    title: str
    published_period: str = Field(pattern=r'^\d{4}-\d{2}(?:-\d{2})?$')
    edition: str
    url: str
    locator: str
    horizon: str
    factor_views: dict[str,str]
    application: str
    limitation: str
    valid_days: int = Field(default=90,ge=1,le=366)

    @field_validator('url')
    @classmethod
    def public_https(cls,value):
        from urllib.parse import urlsplit
        parsed=urlsplit(value)
        if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('研究引用必须是无凭证的 HTTPS 原始链接')
        return value

    @model_validator(mode='after')
    def valid_period_and_dimensions(self):
        date.fromisoformat(self.published_period+'-01' if len(self.published_period)==7 else self.published_period)
        if not self.factor_views or not set(self.factor_views)<=set(DIMENSIONS):raise ValueError('因子维度无效')
        return self


class ResearchCatalog(BaseModel):
    schema_version: str = VERSION
    imported_at: AwareDatetime
    reviewed_at: AwareDatetime
    content_sha256: str
    sources: list[ResearchSource] = Field(max_length=20)
    review_method: str


def refresh():
    config=json.loads((ROOT/'config/factor_research.json').read_text(encoding='utf-8'))
    now=datetime.now(timezone.utc)
    sources=[ResearchSource.model_validate(row) for row in config['sources']]
    if len({row.id for row in sources})!=len(sources):raise ValueError('研究引用编号重复')
    reviewed=datetime.fromisoformat(config['reviewed_at'])
    if reviewed>now or any(date.fromisoformat(row.published_period+'-01' if len(row.published_period)==7 else row.published_period)>now.date() for row in sources):
        raise ValueError('不能提前导入未来核验或尚未发表的研究')
    fingerprint=digest(config)
    return update_on_change(KEY,lambda _:ResearchCatalog(imported_at=now,reviewed_at=reviewed,
        content_sha256=fingerprint,sources=sources,review_method=config['review_method']).model_dump(mode='json'),
        ResearchCatalog,None,lambda prior:prior['content_sha256']==fingerprint,
        source_as_of=lambda row:datetime.fromisoformat(row['imported_at']))


def eligible(catalog, as_of):
    """A publication date never backdates this system's first knowledge."""
    if datetime.fromisoformat(catalog['imported_at'])>as_of:return []
    result=[]
    for row in catalog['sources']:
        period=row['published_period']; published=date.fromisoformat(period+'-01' if len(period)==7 else period)
        if published>as_of.date():continue
        stale=row['kind']=='institutional_view' and as_of.date()>published+timedelta(days=row['valid_days'])
        result.append({**row,'status':'archived_view' if stale else 'method_reference' if row['kind']=='paper' else 'current_view',
                       'available_at':catalog['imported_at']})
    return result


def latest(as_of=None):
    now=as_of or datetime.now(timezone.utc)
    visible=resources_at([KEY],ResearchCatalog,now)
    if KEY not in visible:
        raise ResourceNotFound('该时点尚无已入库的机构研究目录。')
    revision,_,catalog=visible[KEY]
    sources=eligible(catalog,now)
    current=[r for r in sources if r['status']=='current_view']
    institution_count=len({row['publisher'] for row in current})
    paper_count=sum(row['kind']=='paper' for row in sources)
    return {**catalog,'revision':revision,'sources':sources,
        'institution_count':institution_count,
        'factor_links':{dimension:[r['id'] for r in sources if dimension in r['factor_views'] and r['status']!='archived_view'] for dimension in DIMENSIONS},
        'scope':f'本次{institution_count}家有效公开机构研究样本及{paper_count}篇原始论文；非全部机构、非实时持仓或资金流',
        'interpretation':'机构观点不按票数计权；年度观点不转换为20日预测。论文提供机制与反证，研究者观点不代表央行官方立场。',
        'crowding_status':'unavailable; 公开观点的相似程度不能替代持仓拥挤度数据',
        'maintenance':'经原始来源核验后追加版本；到期观点归入历史，不自动续期或声称实时覆盖所有机构'}
