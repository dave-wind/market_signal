"""Financial-condition channels from a single dated Futu cross-asset close."""
from datetime import date, datetime
from hashlib import sha256
from typing import Literal

from pydantic import AwareDatetime, BaseModel

from .futu_macro import CloseReport, Factor, Price, session_window
from .research_db import _serialize


class CrossAssetReading(Price):
    id: str
    symbol: str


class FinancialConditions(BaseModel):
    status: Literal["available","partial","unavailable","stale"]
    session_date: date | None = None
    cutoff: AwareDatetime | None = None
    retrieved_at: AwareDatetime | None = None
    source_revision: int | None = None
    source_signature: str
    source: str = "富途 REST · 同一交易日日终，未复权"
    metrics: list[CrossAssetReading]
    factors: dict[str,Factor]
    shock_intensity: float | None = None
    curve_10y_minus_2y_bp: float | None = None
    curve_change_bp: float | None = None
    semiconductor_relative_pp: float | None = None
    channels: dict[str,str]
    cross_asset_alignment: str
    summary: str
    gaps: list[str]


def compile_financial_conditions(close: CloseReport | None, now: datetime, revision=None):
    if close is None:
        return FinancialConditions(status="unavailable",source_signature="missing",metrics=[],factors={},
            channels={},cross_asset_alignment="unknown",summary="跨资产日终数据暂缺",gaps=["缺少已保存的跨资产观测"])
    prices=close.prices
    signature=sha256(_serialize({"date":str(close.session_date),"cutoff":close.cutoff.isoformat(),
        "prices":{k:v.model_dump(mode="json") for k,v in prices.items()},
        "factors":{k:v.model_dump(mode="json") for k,v in close.factors.items()}}).encode()).hexdigest()
    metrics=[CrossAssetReading(**p.model_dump(),id="cross."+k,symbol=k) for k,p in sorted(prices.items())]
    def change(key):
        row=prices.get(key)
        return row.change if row else None
    two,ten=change("BD.US2Y"),change("BD.US10Y")
    spx,vix=change("US..SPX"),change("US..VIX")
    risk="mixed"
    if spx is not None and vix is not None:
        risk="recovery" if spx>0 and vix<0 else "risk_off" if spx<0 and vix>0 else "mixed"
    rates="unknown"
    if two is not None and ten is not None:
        rates="pressure" if two>0 and ten>0 else "support" if two<0 and ten<0 else "mixed"
    def describe(key):
        row=prices.get(key)
        if row is None or row.change is None:
            return "暂缺"
        return f"{row.value:g} {row.unit}，当日 {row.change:+.2f} {row.change_unit}"
    channels={
        "rates":"2 年期 "+describe("BD.US2Y")+"；10 年期 "+describe("BD.US10Y"),
        "energy":"WTI "+describe("US.CLmain")+"；布伦特 "+describe("US.BZmain"),
        "risk_appetite":"标普 "+describe("US..SPX")+"；VIX "+describe("US..VIX"),
        "currency_gold":"美元兑离岸人民币 "+describe("FX.USDCNH")+"；黄金兑美元 "+describe("FX.XAUUSD"),
    }
    if rates=="pressure" and risk=="recovery":
        alignment="conflicts"
        summary="利率上升而股市修复，贴现率压力与风险偏好改善并存"
    elif rates=="support" and risk=="recovery":
        alignment="supports"
        summary="利率下降与股市修复同向，金融条件和风险偏好同步改善"
    elif rates=="pressure" and risk=="risk_off":
        alignment="supports"
        summary="利率上升与股跌、VIX 上升同向，风险压力同步增加"
    else:
        alignment="mixed"
        summary="跨资产方向分歧，需结合增长、通胀发布判断"
    expected=session_window(None,now)[-1]
    missing=[k+" 日终数据缺失" for k in (
        "BD.US2Y","BD.US10Y","US..SPX","US..VIX","US..SOX","US.CLmain","US.BZmain","FX.XAUUSD","FX.USDCNH")
        if k not in prices or prices[k].change is None]
    if close.cutoff>now:
        return FinancialConditions(status="unavailable",source_signature="future",metrics=[],factors={},
            source_revision=revision,channels={},cross_asset_alignment="unknown",summary="日终截止时刻尚未完成",
            gaps=["跨资产观测截止时刻晚于分析时刻"])
    stale=close.session_date!=expected
    if stale:
        missing.append("跨资产数据未覆盖最近完整纽约交易日")
    return FinancialConditions(status="stale" if stale else "partial" if missing else "available",
        session_date=close.session_date,cutoff=close.cutoff,retrieved_at=close.prices_retrieved_at or close.retrieved_at,
        source_revision=revision,source_signature=signature,metrics=metrics,factors=close.factors,
        shock_intensity=close.score,curve_10y_minus_2y_bp=close.curve_10y_minus_2y_bp,
        curve_change_bp=round(ten-two,4) if two is not None and ten is not None else None,
        semiconductor_relative_pp=close.sox_minus_spx_pp,channels=channels,
        cross_asset_alignment=alignment,summary=summary,gaps=missing)
