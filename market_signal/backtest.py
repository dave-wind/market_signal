from __future__ import annotations

import bisect
import math
import statistics
from datetime import datetime, timezone

from .engine import VERSION, aligned_features, completed_views, evaluate_setup, instrument, required_symbols
from .models import BacktestRequest, Bundle, canonical


def wilson(successes: int, count: int):
    if not count:
        return None
    z = 1.95996398454
    p = successes / count
    denominator = 1 + z * z / count
    middle = (p + z * z / (2 * count)) / denominator
    half = z * math.sqrt(p * (1 - p) / count + z * z / (4 * count * count)) / denominator
    return [max(0, middle - half), min(1, middle + half)]


def trade_exit(bars, entry_index, stop, target, holding_sessions, cost):
    """Worst-case ordering if daily OHLC hits both barriers, including entry day."""
    end = min(len(bars) - 1, entry_index + holding_sessions - 1)
    for j in range(entry_index, end + 1):
        b = bars[j]
        if j > entry_index and b.open <= stop:
            return j, b.open * (1 - cost), "gap_below_stop"
        if b.low <= stop:
            return j, stop * (1 - cost), "stop_first_conservative"
        if b.high >= target:
            return j, target * (1 - cost), "target"
    return end, bars[end].close * (1 - cost), "time_exit"


def summarize(trades):
    n = len(trades)
    wins = sum(t["net_pnl_usd"] > 0 for t in trades)
    positives = sum(max(t["net_pnl_usd"], 0) for t in trades)
    negatives = -sum(min(t["net_pnl_usd"], 0) for t in trades)
    return {"trades": n, "profitable_trade_frequency": wins / n if n else None,
            "frequency_wilson_95_interval": wilson(wins, n),
            "average_net_trade_return": statistics.mean(t["net_return"] for t in trades) if n else None,
            "median_net_trade_return": statistics.median(t["net_return"] for t in trades) if n else None,
            "average_net_r": statistics.mean(t["net_r"] for t in trades) if n else None,
            "profit_factor": positives / negatives if negatives else None,
            "net_pnl_usd": sum(t["net_pnl_usd"] for t in trades)}


def backtest(bundle: Bundle, request: BacktestRequest) -> dict:
    symbol = canonical(request.symbol)
    symbols = required_symbols(symbol, bundle)
    views = completed_views(bundle, datetime.now(timezone.utc))
    for s in symbols:
        if len(views.get(s, [])) < 206:
            raise ValueError(f"{s}: 206 completed bars required for backtest")
    common = sorted(set.intersection(*(set(b.date for b in views[s]) for s in symbols)))
    start = request.start or common[205]
    end = request.end or common[-1]
    dates = [d for d in common if start <= d <= end]
    date_set = set(dates)
    if len(dates) < request.holding_sessions + 2:
        raise ValueError("Backtest range is too short")
    split_date = dates[int(len(dates) * 0.60)]
    asset = views[symbol]
    asset_dates = [b.date for b in asset]
    symbol_dates = {s: [b.date for b in views[s]] for s in symbols}
    meta = instrument(symbol, bundle)
    holding = min(request.holding_sessions, 3 if meta["leverage"] == 3 else 20)
    equity = peak = request.account_usd
    drawdown = 0.0
    equity_curve, trades = [], []
    cost = request.cost_bps_per_side / 10000
    skipped_gap, signals, rejected_size = 0, 0, 0
    first = bisect.bisect_left(asset_dates, dates[0])
    last = bisect.bisect_right(asset_dates, dates[-1]) - 1
    i = first
    while i < last:
        day = asset[i].date
        if day not in date_set:
            i += 1
            continue
        prefix = {s: views[s][:bisect.bisect_right(symbol_dates[s], day)] for s in symbols}
        try:
            setup = evaluate_setup(aligned_features(prefix, symbols), symbol, request.strategy, meta)
        except ValueError:
            i += 1
            continue
        if not setup["signal_eligible"] or i + holding > last:
            equity_curve.append({"date": day.isoformat(), "equity": equity})
            i += 1
            continue
        signals += 1
        levels = setup["levels"]
        next_bar = asset[i + 1]
        # Signal is computed at today's close. It can only fill next session.
        # The order expires that session; no same-close or future-close fills.
        if next_bar.open > levels["max_entry"]:
            skipped_gap += 1
            i += 1
            continue
        if next_bar.high < levels["entry_trigger"]:
            i += 1
            continue
        raw_entry = max(next_bar.open, levels["entry_trigger"])
        entry = raw_entry * (1 + cost)
        risk_per_share = entry - levels["stop"]
        budget = equity * min(request.risk_fraction, 0.01)
        shares = math.floor(min(budget / risk_per_share, equity * meta["cap"] / entry))
        if shares < 1:
            rejected_size += 1
            i += 1
            continue
        target = raw_entry + 2 * (raw_entry - levels["stop"])
        exit_index, exit_price, reason = trade_exit(asset[:last + 1], i + 1, levels["stop"], target, holding, cost)
        net_pnl = shares * (exit_price - entry)
        # Mark to market on every held session; drawdown is NOT based only on exits.
        for j in range(i + 1, exit_index + 1):
            mark = equity + shares * ((exit_price if j == exit_index else asset[j].close) - entry)
            peak = max(peak, mark)
            drawdown = max(drawdown, 1 - mark / peak)
            equity_curve.append({"date": asset[j].date.isoformat(), "equity": mark})
        trades.append({"signal_date": day.isoformat(), "entry_date": next_bar.date.isoformat(),
                       "exit_date": asset[exit_index].date.isoformat(), "entry": entry,
                       "stop": levels["stop"], "exit": exit_price, "shares": shares,
                       "net_pnl_usd": net_pnl, "net_return": exit_price / entry - 1,
                       "net_r": (exit_price - entry) / risk_per_share, "exit_reason": reason,
                       "label": "profitable_after_costs" if net_pnl > 0 else "nonpositive_after_costs",
                       "held_sessions": exit_index - i,
                       "phase": "development" if asset[exit_index].date < split_date else "holdout" if day >= split_date else "boundary_excluded"})
        equity += net_pnl
        i = exit_index  # Next possible position starts no earlier than next day.
    development = summarize([t for t in trades if t["phase"] == "development"])
    holdout = summarize([t for t in trades if t["phase"] == "holdout"])
    return {"schema_version": "1.0", "model_version": VERSION, "symbol": symbol,
            "strategy": request.strategy, "source": bundle.source,
            "start": dates[0].isoformat(), "end": dates[-1].isoformat(),
            "split_date": split_date.isoformat(), "holding_sessions": holding,
            "cost_bps_per_side": request.cost_bps_per_side,
            "overall": summarize(trades), "development": development, "holdout": holdout,
            "by_entry_year": {year: summarize([t for t in trades if t["entry_date"][:4] == year])
                              for year in sorted({t["entry_date"][:4] for t in trades})},
            "label_definition": "Positive realized dollar P&L after costs; stop/2R target/time exit, not a fixed-horizon direction label.",
            "holdout_status": "Previously inspected chronological split; reused for regression and sensitivity, not fresh out-of-sample evidence.",
            "portfolio": {"initial_equity": request.account_usd, "final_equity": equity,
                          "net_return": equity / request.account_usd - 1,
                          "max_daily_mark_to_market_drawdown": drawdown},
            "signals": signals, "gap_chases_skipped": skipped_gap, "zero_size_skipped": rejected_size,
            "probability_up": None,
            "calibration_status": "insufficient_holdout_trades" if holdout["trades"] < 30 else "empirical_evidence_only_not_a_forecast",
            "trades": trades, "equity_curve": equity_curve,
            "limitations": ["Chronological 60/40 research split; no parameter fitting, but not a prospective external validation.",
                            "Quality filters and macro overlays are excluded; technical backtests do not validate the full live decision policy.",
                            "Latest-vintage forward adjustments are not a point-in-time corporate-action replay; share sizing and price-based liquidity may be distorted around later splits.",
                            "No overlapping positions within one symbol; separate symbol tests do not model a combined portfolio.",
                            "OHLC barrier ordering is conservative; stop gaps fill at open, not the stop price.",
                            "Forward-adjusted daily prices are used, including actual leveraged ETF history; no synthetic leverage multiplication.",
                            "Historical constituents/delistings and historical event calendars are not modeled; symbol selection can introduce survivorship bias.",
                            "Costs combine fees and slippage, with no interest on idle cash or minimum broker commission.",
                            "Historical trade frequency is not the probability that today's trade will win."]}
