"""Structured policy-rate buckets; never a stock-price probability or a news guess."""
from datetime import date,datetime,timezone
import re
from typing import Literal

import httpx
from pydantic import AwareDatetime,BaseModel,ConfigDict,Field,field_validator

from .futu_quotes import FutuQuotes,QuoteError
from .resource_store import ResourceUnavailable,committed_resource,read_resource

KEY='futu-fedwatch-target-rate:v1'


class RateBucket(BaseModel):
    model_config=ConfigDict(allow_inf_nan=False)
    meeting_date: date
    target_range: str
    probability: float = Field(ge=0,le=100)

    @field_validator('target_range')
    @classmethod
    def interval(cls,value):
        match=re.fullmatch(r'(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)%',value)
        if not match or float(match[1])>=float(match[2]):raise ValueError('Invalid target-rate interval')
        return value

    @property
    def id(self):return 'policy.rate.'+str(self.meeting_date)+'.'+self.target_range


class Capture(BaseModel):
    fetched_at: AwareDatetime
    source_as_of: None = None
    buckets: list[RateBucket]


class RateOutcome(BaseModel):
    id: str
    target_range: str
    probability_pct: float = Field(ge=0,le=100)


class PolicyExpectations(BaseModel):
    source: str = 'Futu REST · CME FedWatch target-rate distribution'
    status: Literal['available','unavailable']
    fetched_at: AwareDatetime
    source_as_of: None = None
    source_revision: int | None = None
    meeting_date: date | None = None
    outcomes: list[RateOutcome] = Field(default_factory=list)
    error: str | None = None
    time_basis: str = 'fetch_time_only; provider does not expose source update time'


def normalize(capture,revision,now):
    pending=[bucket for bucket in capture.buckets if bucket.meeting_date>=now.date()]
    if not pending:raise QuoteError('富途 FedWatch 无待举行会议分布')
    day=min(bucket.meeting_date for bucket in pending)
    selected={}
    for bucket in pending:
        if bucket.meeting_date!=day:continue
        if bucket.target_range in selected and selected[bucket.target_range]!=bucket:
            raise QuoteError('富途 FedWatch 同一区间概率冲突')
        selected[bucket.target_range]=bucket
    if abs(sum(bucket.probability for bucket in selected.values())-100)>.25:
        raise QuoteError('富途 FedWatch 概率分布不完整，未归一化补造')
    return PolicyExpectations(status='available',fetched_at=capture.fetched_at,source_revision=revision,meeting_date=day,
        outcomes=[{'id':bucket.id,'target_range':bucket.target_range,'probability_pct':bucket.probability}
                  for bucket in selected.values()])


def current():
    now=datetime.now(timezone.utc)
    def fetch():
        with httpx.Client(timeout=8) as client:
            raw=FutuQuotes(client)._request('macro/fed-watch/target-rate',{})
        return Capture(fetched_at=datetime.now(timezone.utc),buckets=raw).model_dump(mode='json')
    try:
        raw=read_resource(KEY,fetch,Capture,300)
        revision=committed_resource(KEY,Capture)[0]
        return normalize(Capture.model_validate(raw),revision,now)
    except (QuoteError,ResourceUnavailable,ValueError):
        return PolicyExpectations(status='unavailable',fetched_at=now,error='结构化利率预期暂不可用，未生成概率')
