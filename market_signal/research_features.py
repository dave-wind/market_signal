"""Pure descriptive features computed only from contemporaneous observations."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
NDX = ".NDX.US"
SPX = ".SPX.US"


def benchmark_spread(quotes, session: str, observed_at: datetime, max_skew_seconds: int) -> dict:
    """Nasdaq-100 minus S&P 500 intraday returns, in percentage points."""
    result = {
        "id": "ndx_minus_spx_return", "model_version": "benchmark-spread/1.0.0",
        "name": "纳斯达克 100 相对标普 500 的涨跌幅差",
        "unit": "percentage_points", "value": None, "probability_up": None,
        "as_of": observed_at.isoformat(), "max_skew_seconds": max_skew_seconds,
        "status": "insufficient_data", "reason": None, "inputs": {},
    }
    if session != "regular":
        result["reason"] = "仅在美股常规交易时段比较两条现货指数"
        return result
    by_symbol = {q["symbol"]: q for q in quotes}
    timestamps = []
    for symbol in (NDX, SPX):
        point = by_symbol.get(symbol, {}).get("regular") or {}
        result["inputs"][symbol] = point
        if point.get("freshness") != "fresh" or point.get("change_pct") is None:
            result["reason"] = f"{symbol} 缺少有效期内的常规报价或前收"
            return result
        stamp = datetime.fromisoformat(point["as_of"]).astimezone(NEW_YORK)
        if stamp > observed_at or stamp.date() != observed_at.astimezone(NEW_YORK).date() or stamp.time() < time(9, 30):
            result["reason"] = f"{symbol} 报价与当前常规交易时段不一致"
            return result
        timestamps.append(stamp)
    if abs((timestamps[0] - timestamps[1]).total_seconds()) > max_skew_seconds:
        result["reason"] = "两条指数报价的时间差超过配置上限"
        return result

    inputs = result["inputs"]
    result["value"] = round(inputs[NDX]["change_pct"] - inputs[SPX]["change_pct"], 4)
    result["status"] = "observed"
    return result
