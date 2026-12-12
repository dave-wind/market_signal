"""Contracts shared by the MySQL repository, HTTP controllers and research views."""
from datetime import date
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveFloat, model_validator
from .signal_validation import SignalValidation


class Evidence(BaseModel):
    # Preserve provider-specific provenance and older research fields on a round trip.
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)


class SecurityIdentity(Evidence):
    symbol: str
    name: str = Field(min_length=1)
    kind: str
    checked_at: AwareDatetime


Percentile = Annotated[float, Field(ge=0, le=100)]
Status = Literal["available", "partial", "unavailable"]


class PricePoint(Evidence):
    as_of: AwareDatetime | None = None
    last_price: PositiveFloat | None = None
    prev_close: PositiveFloat | None = None
    change_pct: float | None = None
    freshness: str | None = None


class SecurityQuote(Evidence):
    symbol: str
    regular: PricePoint | None
    pre_market: PricePoint | None = None
    post_market: PricePoint | None = None
    overnight: PricePoint | None = None


class LatestQuote(PricePoint):
    symbol: str
    currency: Literal["USD"] = "USD"
    session: Literal["regular","pre_market","post_market","overnight"] | None = None
    trade_status: str | None = None
    issue: str | None = None


class LatestQuotes(Evidence):
    fetched_at: AwareDatetime
    refresh_seconds: Literal[30] = 30
    max_age_seconds: int
    quotes: list[LatestQuote]


class CnnReading(Evidence):
    value: Percentile | None
    as_of: AwareDatetime | None
    freshness: str

    @model_validator(mode="after")
    def dated_value(self):
        if self.freshness == "fresh" and (self.value is None or self.as_of is None):
            raise ValueError("A current CNN reading needs its value and source time")
        return self


class MarketContext(Evidence):
    as_of: AwareDatetime
    market_date: date
    mode: str
    status: Status
    quotes: list[SecurityQuote]
    calendar: dict
    effective_cnn: CnnReading | None = None


class StockData(Evidence):
    series: list[tuple[date, PositiveFloat]] = Field(default_factory=list)
    live_quote: PricePoint | None = None
    return_5d_pct: float | None = None
    lookback_returns: int | None = Field(default=None, gt=0)
    rank_below: int | None = Field(default=None, ge=0)
    rank_tied: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def session_order(self):
        days = [day for day, _ in self.series]
        if days != sorted(set(days)):
            raise ValueError("Closing prices must have distinct, ordered trading dates")
        if self.rank_below is not None or self.rank_tied is not None:
            if (self.lookback_returns is None or self.rank_below is None or self.rank_tied is None
                    or self.rank_below + self.rank_tied > self.lookback_returns):
                raise ValueError("Rank counts must fit the historical window")
        return self


class StockSignal(Evidence):
    symbol: str
    model_version: str
    as_of: AwareDatetime
    score_date: date | None
    score: Percentile | None
    signal: Literal["insufficient_data", "reference_only", "buy_watch", "sell_watch", "fear_watch", "greed_watch", "neutral"]
    phase: Literal["unknown", "neutral", "fear", "greed"]
    probability_up: None
    data: StockData

    @model_validator(mode="after")
    def dated_score(self):
        if self.score is not None and self.score_date is None:
            raise ValueError("A momentum percentile requires its closing session")
        return self


class MarketEvidence(Evidence):
    cnn: CnnReading
    last_cnn_reference: CnnReading | None = None
    spx: PricePoint
    ndx: PricePoint
    aligned_regular_quotes: bool


class MarketWatch(Evidence):
    scope: Literal["US"]
    phase: str
    as_of: AwareDatetime
    emotion: Literal["unknown", "fear", "greed", "middle"]
    evidence: MarketEvidence
    probability_up: None


class Release(Evidence):
    title: str
    timestamp: AwareDatetime
    importance: int = Field(ge=1, le=3)
    status: str
    actual: str | None
    estimate: str | None


class CalendarDay(Evidence):
    date: date
    events: list[Release]


class EconomicCalendar(Evidence):
    start: date
    end: date
    weeks: Literal[1, 2]
    as_of: AwareDatetime
    status: Status
    days: list[CalendarDay]


class MacroSeries(Evidence):
    id: str
    unit: str
    value: float | None
    period: date | None
    status: str


class MacroData(Evidence):
    as_of: AwareDatetime
    series: list[MacroSeries]


class ThemeMember(Evidence):
    symbol: str
    as_of: AwareDatetime | None
    return_pct: float | None
    status: str


class ThemeResult(Evidence):
    id: str
    method: Literal["etf_proxy", "equal_weight_sample"]
    as_of: AwareDatetime | None
    members: list[ThemeMember]
    return_pct: float | None
    relative_to_spy_pp: float | None
    status: str


class Sectors(Evidence):
    model_version: str
    universe_version: str
    market_date: date | None
    as_of: AwareDatetime
    session: str
    status: Status
    benchmark: ThemeMember
    themes: list[ThemeResult]


class News(Evidence):
    title: str
    published_at: AwareDatetime


class SymbolNews(Evidence):
    news: list[News]
    status: Status


class ResearchMethods(Evidence):
    model_version: str
    sources: list[dict]
    methods: list[dict]


class Dossier(Evidence):
    version: Literal[1]
    reports: list[dict]


class ManualReference(Evidence):
    mode: Literal["manual_snapshot"]
    research_only: Literal[True]
    observations: list[dict]


class WorkerStatus(Evidence):
    state: str
    updated_at: AwareDatetime | None = None
    heartbeat_fresh: bool


class DatabaseRead(Evidence):
    backend: Literal["mysql"]
    read_at: AwareDatetime


class ResearchBrief(Evidence):
    assembled_at: AwareDatetime
    stock: StockSignal
    market: MarketWatch
    sectors: Sectors
    validation: SignalValidation
    storage: DatabaseRead
    macro: list[MacroSeries]
    upcoming: list[Release]
    probability_up: None
