"""Point-in-time evidence for US macro, sentiment and the NVDA industry comparison."""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import re

from pydantic import AwareDatetime, BaseModel, ConfigDict

from .market_context import NY
from .regime_statistics import Study
from .study import market_watch

VERSION = "us-macro-regime/1.3"
KEY = "macro-regime:v1.3"
PCE = {"ind:30771701", "ind:30771712", "ind:30771661", "ind:30771724"}


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str
    name: str
    value: float
    unit: str
    source: str
    as_of: AwareDatetime
    period: str | None = None
    expectation: float | None = None
    surprise_pp: float | None = None
    url: str | None = None


class PolicyNews(BaseModel):
    reading: Reading | None


class Regime(BaseModel):
    model_version: str = VERSION
    as_of: AwareDatetime
    session: str
    futu_analyzed_at: AwareDatetime | None = None
    emotion: str
    market_direction: str
    readings: list[Reading]
    gaps: list[str]
    next_check: str
    history: Study | None = None
    probability_up: None = None


def recent(stamp, now, seconds):
    if not stamp:
        return False
    when = datetime.fromisoformat(stamp)
    return when.utcoffset() is not None and timedelta() <= now - when <= timedelta(seconds=seconds)


def policy_reading(rows, now):
    """Only dated CME relays with explicit month, direction and 25bp scenario."""
    pattern = r"(?<!\d)(1[0-2]|[1-9])\s*月加息\s*25\s*个?基点的概率(?:为|是|达|升至|降至)\s*(\d+(?:\.\d+)?)\s*%"
    for row in sorted(rows, key=lambda r: str(r.get("time") or ""), reverse=True):
        stamp, title = row.get("time"), row.get("title") or ""
        if not recent(stamp, now, 86400) or "CME" not in (title + (row.get("excerpt") or "")).upper():
            continue
        match = re.search(pattern, title)
        if not match:
            continue
        month, value = int(match[1]), float(match[2])
        local = now.astimezone(NY)
        # Next calendar month avoids quoting a completed meeting within the current month.
        if month != local.month % 12 + 1 or not 0 <= value <= 100:
            continue
        period = f"{local.year + int(month == 1)}-{month:02}"
        return Reading(id="fedwatch_plus25", name=period + " 美联储加息 25bp 隐含概率（转引）",
                       value=value, unit="%", source=str(row.get("source_name") or "长桥资讯") + "转引 CME",
                       as_of=stamp, url=row.get("url"), period=period)
    return None


def build_regime(context, calendar, macro, policy, board, history, now, futu=None):
    readings, gaps = [], []
    session = context.get("calendar", {}).get("session", "unknown")
    quote_age = context.get("data_policy", {}).get("quote_max_age_seconds", 180)
    watch = market_watch(context)
    def add(key, name, value, unit, source, stamp, **extra):
        readings.append(Reading(id=key, name=name, value=value, unit=unit, source=source,
                                as_of=stamp, **extra))

    def indicator(key, name, row, age):
        if row.get("freshness") == "fresh" and row.get("value") is not None and recent(row.get("as_of"), now, age):
            add(key, name, row["value"], "分", row.get("source") or name, row["as_of"], url=row.get("source_url"))
            return True
        gaps.append(name + "缺少有效读数")
        return False

    cnn_ok = indicator("cnn", "CNN 美股贪恐", watch["evidence"]["cnn"], 3600)
    indicator("lb_temperature", "长桥美国市场温度", context.get("sentiment") or {}, 86400)
    quotes = {q["symbol"]: q for q in context.get("quotes", [])}
    changes = {}
    for symbol in (".SPX.US", ".IXIC.US", ".NDX.US", ".VIX.US", "NVDA.US", "SOXX.US", "SPY.US", "GLD.US","TLT.US","USO.US"):
        item = quotes.get(symbol, {})
        field = "last_price" if symbol == ".VIX.US" else "change_pct"
        feed = "pre_market" if session == "pre_market" and not symbol.startswith(".") else "regular"
        point = item.get(feed) or {}
        if session != feed or point.get("freshness") != "fresh" or point.get(field) is None or not recent(point.get("as_of"), now, quote_age):
            gaps.append(symbol + " 缺少当前时段有效行情")
            continue
        changes[symbol] = point
        add(symbol, item.get("label", symbol), point[field], "指数点" if field == "last_price" else "%",
            "长桥盘前行情" if feed == "pre_market" else "长桥常规行情", point["as_of"])
    direction = "缺少同步指数"
    if watch["evidence"]["aligned_regular_quotes"] and all(s in changes for s in (".SPX.US", ".NDX.US")):
        sp, nd = (changes[s]["change_pct"] for s in (".SPX.US", ".NDX.US"))
        direction = "主要指数同跌" if max(sp, nd) < 0 else "主要指数同涨" if min(sp, nd) > 0 else "主要指数分化或持平"

    themes = board.get("themes", [])
    active = [t for t in themes if t["status"] == "available" and t.get("return_pct") is not None
              and recent(t.get("as_of"), now, quote_age)]
    # Compare only themes within the freshest synchronized interval.
    if active:
        newest = max(datetime.fromisoformat(t.get("latest_as_of") or t["as_of"]) for t in active)
        skew = context.get("data_policy", {}).get("max_quote_skew_seconds", 60)
        active = [t for t in active if (newest-datetime.fromisoformat(t["as_of"])).total_seconds() <= skew]
    stamps = [datetime.fromisoformat(t["as_of"]) for t in active]
    if (session == board.get("session") == "regular" and stamps and
            (max(stamps) - min(stamps)).total_seconds() <= context["data_policy"]["max_quote_skew_seconds"]):
        advancing = sum(t["return_pct"] > 0 for t in active)
        add("theme_advancers", f"上涨主题 · {advancing}/{len(active)} 个有效样本（配置 {len(themes)} 个）",
            round(100 * advancing / len(active), 2), "%", "长桥 · 配置主题样本", min(stamps))
        for t in active:
            add("theme."+t["id"], t["name"]+" · 主题样本",t["return_pct"],"%","长桥 "+t["method"],t["as_of"])
    else:
        gaps.append("缺少同一常规时段的主题广度样本")
    latest = {}
    for day in calendar.get("days", []):
        for e in day["events"]:
            if e.get("series_id") in PCE and e["status"] == "published" and recent(e["timestamp"], now, 45*86400):
                key = e["series_id"]
                if key not in latest or e["timestamp"] > latest[key]["timestamp"]:
                    latest[key] = e
    for key, e in latest.items():
        try:
            value = Decimal(e["actual"].strip("% "))
            expected = Decimal(e["estimate"].strip("% ")) if e["estimate"] is not None else None
        except (InvalidOperation, AttributeError):
            continue
        if value.is_finite() and (expected is None or expected.is_finite()):
            add(key, e["series_label"], value, "%", e["source"], e["timestamp"], period=str(e.get("period") or "") or None,
                expectation=expected, surprise_pp=value-expected if expected is not None else None)
    if len({r.id for r in readings} & PCE) < len(PCE):
        gaps.append("当前日历窗口内 PCE 公布值或分项覆盖不足")
    for row in macro.get("series", []):
        if row["status"] == "available" and row.get("change") is not None and row.get("fetched_at"):
            add(row["id"], row["name"] + " · 月度变动", row["change"], row["change_unit"], "FRED 最新修订序列（时间为获取时刻）",
                row["fetched_at"], period=row["period"], url=row["source_url"])
        else:
            gaps.append(row["id"] + " 月度序列缺少近期有效值")
    pol = (policy or {}).get("reading")
    if pol and recent(pol["as_of"], now, 86400):
        readings.append(Reading.model_validate(pol))
    else:
        gaps.append("近 24 小时缺少可核实的下月加息 25bp 情景报价")
    if not macro.get("series"):
        gaps.append("FRED 月度序列采集失败")
    if not history:
        gaps.append("历史压力情景样本待采集")
    if futu:
        close = futu["close"]
        if recent(close["retrieved_at"], now, 3600):
            for symbol in ("BD.US2Y", "US.BZmain", "US.CLmain"):
                row = close["prices"].get(symbol)
                if row:
                    add("futu.eod."+symbol, row["name"]+" · 日终收盘", row["value"], row["unit"],
                        "富途未复权日线 · 时间为采集时刻", close.get("prices_retrieved_at") or close["retrieved_at"],
                        period=close["session_date"])
        if close["score"] is not None and recent(close["retrieved_at"], now, 3600):
            add("futu.shock", "跨资产日终冲击强度", close["score"], "分", "富途 · 时间为计算时刻",
                close["retrieved_at"], period=close["session_date"])
        for symbol, point in futu["latest_quotes"].items():
            if recent(point["updated_at"], now, 300):
                add("futu."+symbol, point["name"], point["value"], point["unit"], "富途行情快照",
                    point["updated_at"], period=point["trading_date"])
        gaps.extend("富途 "+key+" · "+why for key,why in {**close["gaps"], **futu["quote_gaps"]}.items())
    elif futu is not None:
        gaps.append("富途跨资产监测暂不可用")
    return Regime(as_of=now, session=session, futu_analyzed_at=(futu or {}).get("analyzed_at"),
                  history=history or None, emotion=watch["emotion"] if cnn_ok else "unknown",
                  market_direction=direction, readings=readings, gaps=gaps, probability_up=None,
                  next_check="核对标普与纳指能否同步收复前收、VIX 能否回落，以及上涨主题占比是否扩大。")
