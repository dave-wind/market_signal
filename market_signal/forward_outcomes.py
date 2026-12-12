"""Post-observation comparisons for the fixed NVDA / SOXX / SPY study."""
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from .context_provider import ProviderError


NY = ZoneInfo("America/New_York")
MODEL_VERSION = "nvda-sector-forward/1.0.0"
HORIZONS = (1, 5, 20)
SYMBOLS = ("NVDA.US", "SOXX.US", "SPY.US")


def _entry_points(context, scheduled_at, expires_at):
    """Immutable, simultaneous-window baseline. Never repair it with a later quote."""
    try:
        day = date.fromisoformat(context["market_date"])
        anchor = datetime.fromisoformat(context["as_of"])
        if (anchor.utcoffset() is None or not scheduled_at <= anchor < expires_at
                or anchor.astimezone(NY).date() != day or context["calendar"]["session"] != "regular"):
            return {}, "invalid_capture_session"
        quotes = {q["symbol"]: q.get("regular") or {} for q in context["quotes"]}
        points = {}
        for symbol in SYMBOLS:
            quote = quotes.get(symbol, {})
            if quote.get("freshness") != "fresh":
                return {}, f"missing_or_stale_entry:{symbol}"
            stamp = datetime.fromisoformat(quote["as_of"])
            price = quote["last_price"]
            if (stamp.utcoffset() is None or not scheduled_at <= stamp <= anchor or
                    stamp.astimezone(NY).date() != day or isinstance(price, bool)
                    or not isfinite(price) or price <= 0):
                return {}, f"invalid_entry:{symbol}"
            points[symbol] = {"entry_raw": price, "entry_at": quote["as_of"]}
        return points, None
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}, "invalid_entry_observation"


def _difference(legs, left, right):
    a, b = legs[left]["return_pct"], legs[right]["return_pct"]
    return round(a - b, 6) if a is not None and b is not None else None


class ForwardOutcomeEvaluator:
    """Create one per evaluation batch to share provider results across intraday slots."""

    def __init__(self, provider):
        self.provider = provider
        self._calendars = {}
        self._bars = {}

    def _closes(self, symbol, start, end, adjustment):
        key = (symbol, start, end, adjustment)
        if key not in self._bars:
            closes = self.provider.daily_closes(symbol, start, end, adjustment)
            self._bars[key] = closes, datetime.now(timezone.utc).isoformat()
        return self._bars[key]

    def _sessions(self, start, end):
        key = (start, end)
        if key not in self._calendars:
            rows = self.provider.trading_days(start, end)
            half = {date.fromisoformat(day) for day in rows["half_trading_days"]}
            trading = {date.fromisoformat(day) for day in rows["trading_days"]} | half
            if start not in trading:
                raise ProviderError("calendar_missing_capture_date")
            self._calendars[key] = sorted(day for day in trading if start < day <= end), half
        return self._calendars[key]

    def evaluate(self, context: dict, horizons, now: datetime, *, scheduled_at: datetime,
                 expires_at: datetime) -> dict[int, dict]:
        if any(t.utcoffset() is None for t in (now, scheduled_at, expires_at)):
            raise ValueError("Evaluation and slot bounds require timezone offsets")
        horizons = sorted(set(horizons))
        if not set(horizons) <= set(HORIZONS):
            raise ValueError("Supported horizons: 1, 5 and 20 US trading sessions")
        entries, error = _entry_points(context, scheduled_at, expires_at)
        records = {
            h: {"model_version": MODEL_VERSION, "horizon_sessions": h,
                "evaluated_at": now.astimezone(timezone.utc).isoformat(), "source": "Longbridge",
                "basis": "regular_raw_entry_to_forward_adjusted_close_via_same_day_close",
                "status": "ineligible" if error else "pending", "reason": error or "not_mature",
                "target_date": None, "legs": {}, "excess_vs_sector_pp": None,
                "excess_vs_market_pp": None, "sector_excess_vs_market_pp": None}
            for h in horizons
        }
        if error or not horizons:
            return records
        start = date.fromisoformat(context["market_date"])
        local = now.astimezone(NY)
        end = min(local.date(), start + timedelta(days=65))
        if end <= start:
            return records
        try:
            sessions, half_days = self._sessions(start, end)
        except ProviderError:
            for row in records.values():
                row["reason"] = "calendar_unavailable"
            return records

        mature = {}
        for horizon, row in records.items():
            if horizon <= len(sessions):
                target = sessions[horizon - 1]
                row["target_date"] = target.isoformat()
                # Allow fifteen minutes for publication of the regular closing bar.
                ready_at = datetime.combine(target, time(13 if target in half_days else 16, 15), NY)
                if local >= ready_at:
                    mature[horizon] = target
        if not mature:
            return records

        for symbol, entry in entries.items():
            try:
                raw, raw_time = self._closes(symbol, start, start, "none")
                adjusted, adjusted_time = self._closes(symbol, start, max(mature.values()), "forward")
            except ProviderError:
                for horizon in mature:
                    records[horizon]["legs"][symbol] = {**entry, "return_pct": None,
                                                       "reason": "daily_bars_unavailable"}
                continue
            for horizon, target in mature.items():
                anchor_close = raw.get(start)
                anchor_adjusted = adjusted.get(start)
                target_adjusted = adjusted.get(target)
                leg = {**entry, "entry_day_raw_close": anchor_close, "entry_day_adjusted_close": anchor_adjusted,
                       "target_adjusted_close": target_adjusted, "raw_fetched_at": raw_time,
                       "adjusted_fetched_at": adjusted_time, "return_pct": None, "reason": None}
                # Anchor cash-price-to-close leg is intraday. The vendor-adjusted
                # close-to-close ratio handles intervening splits/distributions.
                if all(x is not None and isfinite(x) and x > 0
                       for x in (anchor_close, anchor_adjusted, target_adjusted)):
                    multiple = (anchor_close / entry["entry_raw"]) * (target_adjusted / anchor_adjusted)
                    leg["return_pct"] = round(100 * (multiple - 1), 6)
                else:
                    leg["reason"] = "missing_daily_close"
                records[horizon]["legs"][symbol] = leg
        for horizon in mature:
            row = records[horizon]
            legs = row["legs"]
            row["excess_vs_sector_pp"] = _difference(legs, "NVDA.US", "SOXX.US")
            row["excess_vs_market_pp"] = _difference(legs, "NVDA.US", "SPY.US")
            row["sector_excess_vs_market_pp"] = _difference(legs, "SOXX.US", "SPY.US")
            if all(leg["return_pct"] is not None for leg in legs.values()):
                row.update(status="observed", reason=None)
            else:
                row["reason"] = "incomplete_daily_bars"
        return records
