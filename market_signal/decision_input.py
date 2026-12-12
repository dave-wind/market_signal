"""Public evidence packages for a market judgement or one requested US security."""
from datetime import date, datetime, timedelta, timezone
from statistics import correlation
from pydantic import AwareDatetime, BaseModel, PositiveFloat
from typing import Literal

from . import research_service as service
from .market_context import NY, _price, load_settings
from .macro_regime import KEY, Regime, Reading, recent
from .resource_store import latest_resource, read_resource, ResourceUnavailable
from .study import context_provider


class DecisionInput(Regime):
    scope: Literal["US_market","US_security"]
    symbol: str | None = None
    instrument_kind: str | None = None
    peer: str | None = None
    market_snapshot_at: AwareDatetime


class DailyPrices(BaseModel):
    closes: dict[date, PositiveFloat]


def market_input(snapshot):
    return DecisionInput.model_validate({**snapshot, "scope":"US_market", "market_snapshot_at":snapshot["as_of"],
        "readings":[r for r in snapshot["readings"] if r["id"]!="NVDA.US"], "history":None,
        "gaps":[g for g in snapshot["gaps"] if not g.startswith(("NVDA.US","历史压力情景"))],
        "next_check":"观察标普与纳指方向、VIX 和上涨主题覆盖能否同步反转。"}).model_dump(mode="json")


def defensive_statistics(days, stock, tech):
    if len(days) != 61 or any(day not in stock or day not in tech for day in days):
        return None
    a = [stock[y]/stock[x]-1 for x,y in zip(days,days[1:])]
    b = [tech[y]/tech[x]-1 for x,y in zip(days,days[1:])]
    down = [v for v,t in zip(a,b) if t < 0]
    corr = correlation(a,b) if len(set(a))>1 and len(set(b))>1 else None
    return corr, len(down), sum(v>0 for v in down)


def security_input(symbol):
    import exchange_calendars as xcals
    snapshot = latest_resource(KEY, Regime)
    if not recent(snapshot["as_of"], datetime.now(timezone.utc), 420):
        raise ResourceUnavailable("市场采集已滞后。")
    packet = market_input(snapshot)
    peer = {"KO.US":"XLP.US","WMT.US":"XLP.US","NVDA.US":"SOXX.US"}.get(symbol, "SPY.US")
    provider = context_provider()
    context = service.market_context()
    stock = service.stock_reading(symbol, context)
    assets = list(dict.fromkeys((symbol, peer, "SPY.US", "QQQ.US")))
    rows = provider.quotes(assets)
    now = datetime.now(timezone.utc)
    packet.update(scope="US_security", symbol=symbol, peer=peer, instrument_kind=stock["security"]["kind"],
                  as_of=now.isoformat(), history=snapshot.get("history") if symbol=="NVDA.US" else None,
                  next_check="核对收盘相对 SPY 和参照资产的收益；单日相对抗跌及历史相关性都不能保证对冲有效。")
    packet["readings"] = [r for r in packet["readings"] if r["id"] not in assets]
    session = context["calendar"]["session"]
    if session != packet["session"]:
        raise ResourceUnavailable("美股时段刚切换，等待当前时段的市场快照。")
    for row in rows:
        point = _price(row if session=="regular" else row.get("pre_market") if session=="pre_market" else None, now, load_settings().quote_max_age_seconds)
        if point and point["freshness"]=="fresh" and point["change_pct"] is not None:
            packet["readings"].append(Reading(id=row["symbol"], name=row["symbol"]+" 对前收涨跌",
                value=point["change_pct"], unit="%", as_of=point["as_of"], source="长桥 "+session).model_dump(mode="json"))
    found = {r["id"] for r in packet["readings"]}
    packet["gaps"].extend(k+" 当前时段行情缺失" for k in assets if k not in found)
    series = {date.fromisoformat(d):v for d,v in stock["data"].get("series",[])}
    if stock.get("score") is not None:
        packet["readings"].append(Reading(id="momentum_rank",name=symbol+" 五日动量历史分位",value=stock["score"],
            unit="分",source="长桥前复权日线（时间为计算时刻）",as_of=stock["as_of"],period=stock["score_date"]).model_dump(mode="json"))
    until = now.astimezone(NY).date()-timedelta(days=1)
    start = until-timedelta(days=120)
    def prices():
        closes = provider.daily_closes("QQQ.US",start,until,"forward")
        if not closes:
            raise ResourceUnavailable("QQQ 对照日线缺失。")
        return DailyPrices(closes=closes).model_dump(mode="json")
    try:
        bench = DailyPrices.model_validate(read_resource("daily:QQQ.US:"+str(until),prices,DailyPrices,None))
        days = list(xcals.get_calendar("XNYS").sessions_in_range(start.isoformat(),until.isoformat()).date)[-61:]
        result = defensive_statistics(days,series,bench.closes)
    except (ResourceUnavailable, RuntimeError, ValueError):
        result = None
    if result:
        corr,n,h = result
        def add(key,name,value,unit):
            packet["readings"].append(Reading(id=key,name=name,value=value,unit=unit,source="长桥已完成日线（时间为计算时刻）",
                as_of=now,period=f"{days[0]} / {days[-1]}").model_dump(mode="json"))
        if corr is not None:
            add("qqq_correlation",symbol+" 与 QQQ 近 60 日收益相关系数",round(corr,3),"相关系数")
        if n:
            add("up_when_qqq_down",f"QQQ 下跌日中 {symbol} 上涨 {h}/{n} 日",round(100*h/n,2),"%")
    else:
        packet["gaps"].append("与 QQQ 的 60 个完整日收益样本不足")
    return DecisionInput.model_validate(packet).model_dump(mode="json")
