"""Minute prices and descriptive event windows; no trading or probability output."""
from datetime import date, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Literal

from pydantic import AwareDatetime, Field, PrivateAttr, model_validator

from .evidence_contract import Contract

Session = Literal['pre', 'regular', 'post', 'overnight']
OvernightRegime = Literal['legacy_overnight', 'exchange_23h']
ClockBasis = Literal['reported_release', 'source_publication', 'local_availability']


class MinuteBar(Contract):
    opened_at: AwareDatetime
    close: float = Field(gt=0)
    session: Session
    volume: int = Field(ge=0)


class MinuteSeries(Contract):
    _resource_revision: int | None = PrivateAttr(default=None)
    _resource_key: str | None = PrivateAttr(default=None)
    schema_version: Literal['minute-prices/1.1','minute-prices/1.2'] = 'minute-prices/1.2'
    symbol: str = Field(pattern=r'^[A-Z0-9][A-Z0-9.-]*\.US$')
    day: date
    fetched_at: AwareDatetime
    source: str = 'Longbridge quote history via authenticated CLI'
    adjustment: Literal['none'] = 'none'
    timestamp_role: Literal['bar_open'] = 'bar_open'
    requested_sessions: Literal['all'] = 'all'
    source_limit: Literal[1000] = 1000
    source_rows: int = Field(ge=0, le=3000)
    source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    unconfirmed_bars: int = Field(default=0, ge=0)
    invalid_bars: int = Field(default=0, ge=0)
    source_pages: list[dict] = Field(default_factory=list,max_length=3)
    pagination_limited: bool = False
    bars: list[MinuteBar] = Field(max_length=1440)

    @model_validator(mode='after')
    def confirmed_ordered_bars(self):
        if self.schema_version=='minute-prices/1.1' and (self.source_rows>1000 or len(self.bars)>1000):
            raise ValueError('Legacy minute archives retain their original source limit')
        stamps = [bar.opened_at.astimezone(timezone.utc) for bar in self.bars]
        if stamps != sorted(set(stamps)) or any(t.second or t.microsecond for t in stamps):
            raise ValueError('Minute bars must be unique, ordered minute opens')
        if any(t + timedelta(minutes=1) > self.fetched_at for t in stamps):
            raise ValueError('An unfinished minute close cannot be archived')
        if len(stamps) > self.source_rows or any(t.astimezone(ZoneInfo('America/New_York')).date() != self.day for t in stamps):
            raise ValueError('Minute coverage must match the source count and requested New York date')
        return self


class MinuteCoverage(Contract):
    resource_key: str
    resource_revision: int | None = None
    symbol: str
    day: date
    fetched_at: AwareDatetime
    source_rows: int
    confirmed_bars: int
    traded_bars: int = 0
    invalid_bars: int = 0
    first_open: AwareDatetime | None = None
    last_open: AwareDatetime | None = None
    sessions: list[Session]
    source_limit_reached: bool
    source_pages: int = 1
    trade_dates: list[date] = Field(default_factory=list)
    source_sha256: str
    role: Literal['event_window', 'matched_control'] = 'event_window'


class MinutePriceEvidence(Contract):
    resource_revision: int
    received_at: AwareDatetime
    series: MinuteSeries


class MinuteWindow(Contract):
    event_key: str
    symbol: str
    benchmark: Literal['SPY.US'] = 'SPY.US'
    basis: ClockBasis
    clock_at: AwareDatetime
    clock_fact_ids: list[int]
    clock_quality: Literal['source_reported', 'local_observed']
    historical_import: bool
    aligned_at: AwareDatetime
    phase: Literal['before', 'after']
    horizon_minutes: Literal[15, 60]
    start_at: AwareDatetime
    end_at: AwareDatetime
    status: Literal['observed', 'awaiting_outcome', 'missing_data']
    reason: str | None = None
    sessions: list[Session] = Field(default_factory=list)
    trade_date: date | None = None
    overnight_regime: OvernightRegime | None = None
    calendar_dates: list[date] = Field(default_factory=list)
    absolute_pct: float | None = None
    benchmark_pct: float | None = None
    excess_pp: float | None = None
    confounded_by: list[str] = Field(default_factory=list)
    pre_return_60m_pct: float | None = None
    pre_volatility_60m_pct: float | None = None
    control_samples: int = 0
    control_dates: list[date] = Field(default_factory=list)
    control_mean_pct: float | None = None
    difference_from_controls_pp: float | None = None
    control_exclusions: dict[str, int] = Field(default_factory=dict)


class MinuteGroup(Contract):
    category: str
    basis: ClockBasis
    symbol: str
    horizon_minutes: Literal[15, 60]
    primary: bool
    sessions: list[Session] = Field(default_factory=list)
    overnight_regime: OvernightRegime | None = None
    return_basis: Literal['absolute', 'relative_spy'] = 'absolute'
    event_days: int
    event_bundles: int
    excluded_confounded_windows: int
    mean_return_pct: float | None = None
    descriptive_ci95: list[float] | None = None
    controlled_days: int = 0
    mean_control_difference_pp: float | None = None
    control_difference_ci95: list[float] | None = None


class MinuteStudy(Contract):
    model_version: str = 'minute-event/1.4'
    as_of: AwareDatetime
    selected_event_keys: list[str]
    omitted_events: int = Field(ge=0)
    coverage: list[MinuteCoverage] = Field(default_factory=list)
    windows: list[MinuteWindow] = Field(default_factory=list)
    quality: dict[str, int] = Field(default_factory=dict)
    gaps: list[str] = Field(default_factory=list)
    protocol: dict = Field(default_factory=dict)
    protocol_sha256: str | None = None
    groups: list[MinuteGroup] = Field(default_factory=list)
    interpretation: str = ('分钟级条件关联；供应商标注的发布时间未经独立秒级核验。'
        '公开来源窗口用该分钟之前已完成的收盘价，本机可见后窗口用其后首个完成的分钟收盘价；'
        '同一交易日内可跨纽约午夜；维护、休市与缺失分钟不拼接，分时段汇总。SPY、QQQ、TLT、UUP 分别是股票市场、科技、长期美债及美元的 ETF 代理。'
        '历史补录、新闻延迟与混杂事件均可能影响解释，不代表因果、可交易收益或已验证优势。')
