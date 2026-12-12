from __future__ import annotations

import math
import statistics

from .models import Candle


def mean(values):
    return sum(values) / len(values)


def features(bars: list[Candle]) -> dict:
    if len(bars) < 205:
        raise ValueError(f"At least 205 completed daily bars required, got {len(bars)}")
    closes = [b.close for b in bars]
    last, previous = bars[-1], bars[-2]
    ma = {n: mean(closes[-n:]) for n in (5, 10, 20, 50, 200)}
    true_ranges = [max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close)) for a, b in zip(bars, bars[1:])]
    atr = mean(true_ranges[:14])
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = mean([max(v, 0) for v in changes[:14]])
    loss = mean([max(-v, 0) for v in changes[:14]])
    for tr, change in zip(true_ranges[14:], changes[14:]):
        atr = (13 * atr + tr) / 14
        gain = (13 * gain + max(change, 0)) / 14
        loss = (13 * loss + max(-change, 0)) / 14
    rsi = 50 if gain == loss == 0 else 100 if loss == 0 else 100 - 100 / (1 + gain / loss)
    logs = [math.log(b / a) for a, b in zip(closes[-21:], closes[-20:])]
    avg_volume = mean([b.volume for b in bars[-21:-1]])
    return {
        "date": last.date.isoformat(), "close": last.close,
        **{f"sma{n}": value for n, value in ma.items()},
        "sma20_slope_5d": ma[20] / mean(closes[-25:-5]) - 1,
        "sma50_slope_5d": ma[50] / mean(closes[-55:-5]) - 1,
        "return_1d": last.close / previous.close - 1,
        "return_5d": last.close / closes[-6] - 1,
        "return_20d": last.close / closes[-21] - 1,
        "volatility_20d_annualized": statistics.stdev(logs) * math.sqrt(252),
        "atr14": atr, "atr_fraction": atr / last.close, "rsi14": rsi,
        "drawdown_63d": last.close / max(closes[-63:]) - 1,
        "volume_ratio_20d": last.volume / avg_volume if avg_volume else 0,
        "average_dollar_volume20": mean([b.close * b.volume for b in bars[-20:]]),
        "close_location": (last.close - last.low) / (last.high - last.low) if last.high != last.low else 0.5,
        "higher_low": last.low > previous.low,
        "two_higher_lows": last.low > previous.low > bars[-3].low,
        "above_previous_high": last.close > previous.high,
        "swing_low_3d": min(b.low for b in bars[-3:]),
        "high": last.high, "low": last.low,
        "prior_high_20d": max(b.high for b in bars[-21:-1]),
    }
