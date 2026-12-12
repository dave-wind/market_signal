"""Point-in-time evidence and event contracts, shared by collection and research."""
from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator
from .evidence_contract import Contract
from .minute_models import MinuteStudy


class Fact(Contract):
    key: str = Field(pattern=r'^[0-9a-f]{64}$')
    kind: Literal['release', 'news']
    subject: str
    source: str
    source_id: str
    collected_at: AwareDatetime
    scheduled_at: AwareDatetime | None = None
    published_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    occurred_at: AwareDatetime | None = None
    time_precision: Literal['timestamp', 'day', 'unknown'] = 'unknown'
    historical_import: bool = False
    data: dict

    @property
    def available_at(self):
        # The local system cannot claim to have known a fact before collecting it.
        return max(t for t in (self.collected_at, self.published_at, self.updated_at) if t is not None)


class FactVersion(Contract):
    id: int
    version: int
    sha256: str
    first_seen_at: AwareDatetime
    available_at: AwareDatetime
    fact: Fact


class EventClaim(Contract):
    fact_id: int
    quote: str = Field(min_length=2, max_length=1200)
    interpretation: str = Field(min_length=1, max_length=600)


class Exposure(Contract):
    subject: str
    relationship: Literal['direct', 'inferred']
    channel: Literal['revenue', 'margin', 'capex', 'financing', 'risk_premium', 'growth', 'inflation', 'policy']
    direction: Literal['positive', 'negative', 'mixed', 'unknown']
    explanation: str
    fact_ids: list[int] = Field(min_length=1, max_length=12)


class Event(Contract):
    key: str = Field(pattern=r'^[0-9a-f]{64}$')
    category: Literal['macro', 'earnings', 'policy', 'product', 'financing', 'legal', 'supply_chain', 'other']
    title: str = Field(min_length=2, max_length=300)
    identity: str = Field(min_length=2, max_length=300)
    subjects: list[str] = Field(min_length=1, max_length=20)
    fact_ids: list[int] = Field(min_length=1, max_length=30)
    occurred_at: AwareDatetime | None = None
    available_at: AwareDatetime
    extracted_at: AwareDatetime
    information: Literal['new_fact', 'reprint', 'commentary', 'rumor', 'correction', 'withdrawal', 'unknown']
    horizon: Literal['short', 'medium', 'long', 'unknown']
    coverage: Literal['release_values', 'title_only', 'body']
    claims: list[EventClaim] = Field(default_factory=list, max_length=12)
    exposures: list[Exposure] = Field(default_factory=list, max_length=12)
    uncertainties: list[str] = Field(default_factory=list)
    falsifier: str
    extraction_version: str = 'event-extraction/1.1'
    model: str = 'deterministic-release-bundle'
    prompt_sha256: str | None = None
    input_sha256: str | None = None
    superseded_fact_ids: list[int] = Field(default_factory=list)
    archival_only: bool = False
    related_event_key: str | None = Field(default=None,pattern=r'^[0-9a-f]{64}$')


class EventExtraction(Contract):
    """AI may only group supplied facts; keys and clocks are assigned by Python."""
    identity: str
    category: Literal['earnings', 'policy', 'product', 'financing', 'legal', 'supply_chain', 'other']
    title: str
    fact_ids: list[int] = Field(min_length=1, max_length=30)
    existing_key: str | None = None
    information: Literal['new_fact', 'reprint', 'commentary', 'rumor', 'correction', 'withdrawal', 'unknown']
    horizon: Literal['short', 'medium', 'long', 'unknown']
    claims: list[EventClaim] = Field(min_length=1, max_length=12)
    exposures: list[Exposure] = Field(default_factory=list, max_length=12)
    uncertainties: list[str] = Field(min_length=1, max_length=12)
    falsifier: str


class ExtractionBatch(Contract):
    events: list[EventExtraction] = Field(max_length=12)


class EventWindow(Contract):
    event_key: str
    symbol: str
    basis: Literal['public_release', 'local_availability']
    anchor_session: date
    base_session: date
    end_session: date
    horizon: Literal[1, 5, 20]
    status: Literal['observed', 'awaiting_outcome', 'missing_data']
    absolute_pct: float | None = None
    benchmark_pct: float | None = None
    excess_pp: float | None = None
    pre_return_20d_pct: float | None = None
    pre_volatility_20d_pct: float | None = None
    control_samples: int = 0
    control_mean_pct: float | None = None
    difference_from_controls_pp: float | None = None
    confounded_by: list[str] = Field(default_factory=list)


class EventBoard(Contract):
    schema_version: str = 'event-study/1.3'
    generated_at: AwareDatetime
    through: date
    events: list[Event]
    windows: list[EventWindow]
    quality: dict[str, int]
    news_batch: dict | None=None
    release_surprises: list[dict] = Field(default_factory=list)
    minute_study: MinuteStudy | None = None
    gaps: list[str]
    interpretation: str = '日级条件关联；发布反应使用现在获取的历史资料，本机可见后的窗口从真实存档时点计算。尚未隔离全部混杂因素，不表示因果或策略回测。'


class ResearchTask(Contract):
    kind: Literal['event-study', 'experiment', 'minute-coverage', 'turning-points']
    through: date
    bucket: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$')
    experiment_id: str | None = None

    @model_validator(mode='after')
    def experiment_required(self):
        if (self.kind == 'experiment') != (self.experiment_id is not None):
            raise ValueError('实验任务必须指定已登记实验')
        return self


class NewsReview(Contract):
    kind: Literal['news-review']='news-review'
    requested_at: AwareDatetime
    symbol: str
    events: dict[str,list[int]] = Field(min_length=1,max_length=80)


