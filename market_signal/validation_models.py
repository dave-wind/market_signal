"""Contracts for prospective research validation, separate from ordinal live ratings."""
from datetime import date
from typing import Literal
from pydantic import AwareDatetime,BaseModel,ConfigDict,Field,PositiveFloat,model_validator

VERSION='research-validation/1.6'


class ValidationRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    kind: Literal['validation'] = 'validation'
    through: date
    model_version: str
    protocol_version: str
    close_revision: int | None = Field(default=None,gt=0)


class ValidationSettings(BaseModel):
    model_config=ConfigDict(extra='forbid')
    protocol_version: Literal['validation-protocol/1.0'] = 'validation-protocol/1.0'
    lookback_days: int = Field(default=180,ge=30,le=365)
    max_symbols: int = Field(default=40,ge=1,le=100)
    minimum_dates: int = Field(default=60,ge=40,le=252)
    bootstrap_samples: int = Field(default=1000,ge=500,le=5000)
    block_sessions: Literal[20] = 20


class StudyPlan(BaseModel):
    schema_version: Literal['validation-protocol/1.0'] = 'validation-protocol/1.0'
    model_version: str
    activated_at: AwareDatetime
    primary_horizon: Literal[20] = 20
    diagnostic_horizons: tuple[Literal[1],Literal[5]] = (1,5)
    baseline: Literal['frozen-price-sign/1.0'] = 'frozen-price-sign/1.0'
    settings: ValidationSettings
    target: str = '市场为 SPY 绝对收益；板块和个股为相对 SPY 收益百分点差'
    entry_basis: str = '生成且保存后第一个常规收盘价；主结果为该收盘后第 20 个交易日'


class ClosingSeries(BaseModel):
    model_config=ConfigDict(allow_inf_nan=False)
    source: Literal['Longbridge CLI regular daily closes'] = 'Longbridge CLI regular daily closes'
    session: Literal['regular'] = 'regular'
    adjustment: Literal['forward'] = 'forward'
    symbol: str
    fetched_at: AwareDatetime
    start: date
    end: date
    closes: dict[date,PositiveFloat]

    @model_validator(mode='after')
    def bounds(self):
        if self.start>self.end or any(day<self.start or day>self.end for day in self.closes):
            raise ValueError('Closing series outside declared range')
        from .ratings import calendar
        cal=calendar()
        if not cal.is_session(self.end) or cal.session_close(self.end)>self.fetched_at:
            raise ValueError('Closing series must end at a completed session')
        if any(not cal.is_session(day) for day in self.closes):
            raise ValueError('Closing series contains a non-trading date')
        return self


class ClosingCapture(BaseModel):
    source: Literal['Longbridge CLI regular daily closes'] = 'Longbridge CLI regular daily closes'
    session: Literal['regular'] = 'regular'
    adjustment: Literal['forward'] = 'forward'
    fetched_at: AwareDatetime
    start: date
    end: date
    closes: dict[str,dict[date,PositiveFloat]]
    blocked_edges: dict[str,list[date]] = Field(default_factory=dict)
    gaps: list[str] = Field(default_factory=list)


class Checkpoint(BaseModel):
    model_config=ConfigDict(allow_inf_nan=False)
    source_revision: int
    source_sha256: str
    model_version: str
    symbol: str
    scope: Literal['market','sector','stock']
    grade: int = Field(ge=1,le=5)
    published_at: AwareDatetime
    available_at: AwareDatetime
    entry_date: date
    horizon: Literal[1,5,20]
    due_date: date
    status: Literal['awaiting_entry','awaiting_outcome','missing_data','diagnostic','supported','contradicted','flat','neutral']
    prospective: bool
    registration_revision: int | None = None
    result_pct: float | None = None
    absolute_return_pct: float | None = None
    benchmark_return_pct: float | None = None
    ai_direction: Literal[-1,0,1]
    price_baseline_direction: Literal[-1,0,1] | None = None
    ai_correct: bool | None = None
    baseline_correct: bool | None = None
    macro_conditions: dict[str,str]


class PaperHorizon(BaseModel):
    horizon: Literal[1,5,20]
    due_date: date
    observed: int
    pending: int
    missing: int

    @classmethod
    def from_checkpoints(cls, rows: list[Checkpoint]):
        return cls(horizon=rows[0].horizon,due_date=rows[0].due_date,
            observed=sum(row.result_pct is not None for row in rows),
            pending=sum(row.status.startswith('awaiting') for row in rows),
            missing=sum(row.status=='missing_data' for row in rows))


class CohortSummary(BaseModel):
    model_version: str
    cohort: Literal['prospective','historical']
    scope: str
    horizon: Literal[1,5,20]
    targets: int | None = None
    observed: int
    entry_dates: int
    directional_pairs: int
    ai_directional_accuracy: float | None
    price_baseline_accuracy: float | None
    accuracy_difference: float | None
    mean_result_pct: float | None = None
    difference_ci95: tuple[float,float] | None = None
    mean_rank_ic: float | None = None
    evidence_status: Literal['insufficient_samples','diagnostic_only','no_clear_improvement','candidate_for_independent_test']


class ConditionGroup(BaseModel):
    model_version: str
    cohort: Literal['prospective','historical']
    scope: Literal['market','sector','stock']
    horizon: Literal[1,5,20]
    condition: str
    state: str
    observations: int
    entry_dates: int
    mean_result_pct: float
    interpretation: Literal['descriptive_association_not_causation'] = 'descriptive_association_not_causation'


class ValidationBoard(BaseModel):
    schema_version: Literal['research-validation/1.0','research-validation/1.1','research-validation/1.2','research-validation/1.3','research-validation/1.4','research-validation/1.5','research-validation/1.6'] = VERSION
    generated_at: AwareDatetime
    data_through: date
    paper_closes: dict[date,int] = Field(default_factory=dict)
    plan: StudyPlan
    frozen_editions: int
    falsifier_audit: dict | None = None
    covered_symbols: int
    source_price_revisions: dict[str,int]
    price_quality_revision: int | None = None
    prices_complete: bool = True
    checkpoints: list[Checkpoint]
    summaries: list[CohortSummary]
    condition_groups: list[ConditionGroup]
    gaps: list[str]
    validated_predictive_edge: Literal[False] = False
    probability_up: None = None
