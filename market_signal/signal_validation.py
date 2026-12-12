"""Describe forward observations for one archived signal and rule version."""
from datetime import datetime, timezone
from typing import Literal

from pydantic import AwareDatetime, Field, NonNegativeInt, model_validator

from .forward_outcomes import HORIZONS, MODEL_VERSION as OUTCOME_MODEL, SYMBOLS
from .models import StrictModel


class HorizonValidation(StrictModel):
    sessions: Literal[1, 5, 20]
    pending: NonNegativeInt
    ineligible: NonNegativeInt
    observed: NonNegativeInt
    aligned: NonNegativeInt = Field(description="Observed NVDA minus SPY returns above zero for buy_watch "
                                              "or below zero for sell_watch. A tie does not count.")
    mean_excess_pp: float | None = Field(description="Mean NVDA minus SPY return in percentage points, before costs.")

    @model_validator(mode="after")
    def check_results(self):
        if self.aligned > self.observed or (self.observed == 0) != (self.mean_excess_pp is None):
            raise ValueError("Forward results require observed samples")
        return self


class SignalValidation(StrictModel):
    status: Literal["available", "unsupported_symbol", "not_directional", "database_unavailable"]
    as_of: AwareDatetime
    symbol: str
    signal: str
    signal_model_version: str
    outcome_model_version: str = OUTCOME_MODEL
    benchmark: str = SYMBOLS[-1]
    matched_slots: NonNegativeInt | None = Field(default=None, description="Fixed-time captures with this rule and signal.")
    distinct_dates: NonNegativeInt | None = Field(default=None, description="Distinct market dates among matched slots.")
    horizons: list[HorizonValidation] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_scope(self):
        if self.status != "available":
            if self.horizons or self.matched_slots is not None or self.distinct_dates is not None:
                raise ValueError("Unknown sample coverage must remain empty")
        elif (self.matched_slots is None or self.distinct_dates is None or self.distinct_dates > self.matched_slots
              or tuple(h.sessions for h in self.horizons) != HORIZONS
              or any(h.observed + h.pending + h.ineligible != self.matched_slots for h in self.horizons)):
            raise ValueError("Each horizon must account for every matched slot")
        return self


def validation_summary(connection, stock: dict) -> SignalValidation:
    """Compare signal-time fixed-slot NVDA price with later closes relative to SPY.

    The query only counts the versioned outcome that starts in the same slot.
    Manual captures and on-demand lookups are not independent evaluation events.
    """
    symbol, signal, version = stock["symbol"], stock["signal"], stock["model_version"]
    scope = dict(as_of=datetime.now(timezone.utc), symbol=symbol, signal=signal, signal_model_version=version)
    if symbol != SYMBOLS[0]:
        return SignalValidation(status="unsupported_symbol", **scope)
    if signal not in ("buy_watch", "sell_watch"):
        return SignalValidation(status="not_directional", **scope)
    if connection is None:
        return SignalValidation(status="database_unavailable", **scope)

    direction = 1 if signal == "buy_watch" else -1
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT h.n, COUNT(*), COUNT(DISTINCT s.market_date), "
            "COUNT(CASE WHEN o.status='observed' THEN 1 END), "
            "COUNT(CASE WHEN o.status='ineligible' THEN 1 END), "
            "COUNT(CASE WHEN o.status='observed' AND o.excess_vs_market_pp * %s > 0 THEN 1 END), "
            "AVG(CASE WHEN o.status='observed' THEN o.excess_vs_market_pp END) "
            "FROM msr_v1_schedule_slot s "
            "JOIN msr_v1_observation v ON v.context_id=s.context_id "
            "CROSS JOIN (SELECT 1 AS n UNION ALL SELECT 5 UNION ALL SELECT 20) h "
            "LEFT JOIN msr_v1_forward_outcome o ON o.market_date=s.market_date AND o.slot_key=s.slot_key "
            "AND o.horizon=h.n AND o.model_version=%s "
            "WHERE s.slot_status IN ('captured','partial') AND v.category='stock_signal' "
            "AND v.series_key=%s AND v.source_name=%s AND JSON_UNQUOTE(JSON_EXTRACT(v.detail_json,'$.signal'))=%s "
            "GROUP BY h.n ORDER BY h.n", (direction, OUTCOME_MODEL, symbol, version, signal))
        records = cursor.fetchall()
    matched, dates = records[0][1:3] if records else (0, 0)
    if not records:
        records = [(n, 0, 0, 0, 0, 0, None) for n in HORIZONS]
    horizons = [HorizonValidation(sessions=n, pending=count - observed - ineligible, ineligible=ineligible,
                                  observed=observed, aligned=aligned, mean_excess_pp=mean)
                for n, count, _, observed, ineligible, aligned, mean in records]
    return SignalValidation(status="available", matched_slots=matched, distinct_dates=dates, horizons=horizons, **scope)
