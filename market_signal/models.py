from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Candle(StrictModel):
    date: date
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)

    @model_validator(mode="after")
    def valid_range(self):
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close) or self.low > self.high:
            raise ValueError("Invalid OHLC range")
        return self


class Quote(StrictModel):
    timestamp: AwareDatetime
    last: float = Field(gt=0)
    previous_close: float = Field(gt=0)
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)


class Observation(StrictModel):
    value: float
    timestamp: AwareDatetime
    source: str
    unit: str
    max_age_seconds: int = Field(default=86400, ge=1, le=604800)


class Fundamentals(StrictModel):
    published_date: date
    period_end: date
    fcf_ttm: float
    fcf_latest_quarter: float
    revenue_growth_ttm_pct: float | None = None
    net_margin_ttm_pct: float | None = None
    market_cap_usd: float | None = Field(default=None, gt=0)
    sector: str | None = None
    metrics_as_of: AwareDatetime | None = None
    currency: str | None = None
    cashflow_unit: str | None = None
    source: str

    @model_validator(mode="after")
    def report_dates(self):
        if self.published_date < self.period_end:
            raise ValueError("Report publication precedes period end")
        return self


class Listing(StrictModel):
    exchange: str
    name: str = ""
    source: str = "Longbridge static_info"


class InstrumentProfile(StrictModel):
    kind: Literal["stock", "etf", "daily_leveraged_etf"]
    leverage: Literal[1, 2, 3] = 1
    benchmark: str = "SPY.US"
    source: str

    @model_validator(mode="after")
    def leveraged_kind(self):
        if (self.leverage > 1) != (self.kind == "daily_leveraged_etf"):
            raise ValueError("Leveraged instruments require explicit daily_leveraged_etf classification")
        return self


class Bundle(StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    source: Literal["longbridge_mcp", "longbridge_sdk", "provided"]
    fetched_at: AwareDatetime
    adjustment: Literal["forward"]
    session: Literal["regular"]
    bars: dict[str, list[Candle]]
    quotes: dict[str, Quote] = Field(default_factory=dict)
    event_calendar: dict[str, list[date]] = Field(default_factory=dict)
    macro: dict[str, Observation] = Field(default_factory=dict)
    fundamentals: dict[str, Fundamentals] = Field(default_factory=dict)
    universe: list[str] = Field(default_factory=list)
    manual_symbols: list[str] = Field(default_factory=list)
    universe_total: int | None = Field(default=None, ge=0)
    listings: dict[str, Listing] = Field(default_factory=dict)
    instrument_profiles: dict[str, InstrumentProfile] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_dates(self):
        for symbol, bars in self.bars.items():
            dates = [bar.date for bar in bars]
            if dates != sorted(set(dates)):
                raise ValueError(f"{symbol}: dates must be strictly increasing and unique")
        return self


class AnalyzeRequest(StrictModel):
    symbol: str = Field(min_length=1, max_length=24, pattern=r"^[A-Za-z0-9.\-]+$")
    strategy: Literal["trend", "rebound"] = "trend"
    profile: Literal["technical", "quality"] = "technical"
    as_of: AwareDatetime | None = None
    account_usd: float = Field(default=10000, gt=0)
    available_cash_usd: float = Field(default=10000, ge=0)
    risk_per_trade_usd: float = Field(default=100, gt=0)
    total_loss_budget_usd: float = Field(default=1500, gt=0)
    current_drawdown_usd: float = Field(default=0, ge=0)
    existing_open_risk_usd: float = Field(default=0, ge=0)
    max_quote_age_seconds: int = Field(default=180, ge=1, le=900)
    max_holding_sessions: int = Field(default=5, ge=1, le=20)


class BacktestRequest(StrictModel):
    symbol: str = Field(min_length=1, max_length=24, pattern=r"^[A-Za-z0-9.\-]+$")
    strategy: Literal["trend", "rebound"] = "trend"
    start: date | None = None
    end: date | None = None
    holding_sessions: int = Field(default=5, ge=1, le=20)
    cost_bps_per_side: float = Field(default=10, ge=0, le=200)
    account_usd: float = Field(default=10000, gt=0)
    risk_fraction: float = Field(default=0.01, gt=0, le=0.02)


def canonical(symbol: str) -> str:
    value = symbol.upper()
    return value if value.endswith(".US") else value + ".US"
