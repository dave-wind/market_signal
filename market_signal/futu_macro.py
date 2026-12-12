"""Dated macro evidence and cross-asset shock intensity, using Futu REST quotes."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import math
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .futu_quotes import FutuQuotes, QuoteError
from .market_context import NY
from . import macro_topics, macro_triggers
from .resource_store import committed_resource, read_resource, resource_history, update_on_change

VERSION = "futu-cross-asset/1.0"
KEY = "futu-macro-monitor:v1"
HK = ZoneInfo("Asia/Hong_Kong")
DAILY = {
    "BD.US2Y": ("美国 2 年期国债收益率", "%", "bp"),
    "BD.US10Y": ("美国 10 年期国债收益率", "%", "bp"),
    "US.BZmain": ("NYMEX 布伦特现金结算期货主连", "美元/桶", "%"),
    "US.CLmain": ("NYMEX WTI 原油期货主连", "美元/桶", "%"),
    "US..SPX": ("标普 500 指数", "点", "%"),
    "US..IXIC": ("纳斯达克综合指数", "点", "%"),
    "US..DJI": ("道琼斯工业平均指数", "点", "%"),
    "US..SOX": ("费城半导体指数", "点", "%"),
    "US..VIX": ("Cboe VIX", "点", "点"),
    "US..HXC": ("纳斯达克中国金龙指数", "点", "%"),
    "FX.XAUUSD": ("黄金兑美元", "美元/盎司", "%"),
    "FX.USDCNH": ("美元兑离岸人民币", "元/美元", "%"),
}
OIL = ("US.BZmain", "US.CLmain")
LIVE = ("BD.US2Y", *OIL)
# Identifiers verified in the US macro catalogue. Percent series arrive as fractions.
RELEASES = {
    1003000006: ("美国非农就业人数变动", "人", 65),
    1003000007: ("美国失业率", "%", 65),
    1003000008: ("美国初请失业金人数", "人", 16),
    1003000002: ("美国 CPI 同比", "%", 65),
    1003000004: ("美国 PCE 价格指数同比", "%", 75),
    1003000026: ("美国有效联邦基金利率", "%", 10),
}


class Evidence(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class Price(Evidence):
    name: str
    value: float
    previous_close: float | None
    unit: str
    change: float | None
    change_unit: str
    settlement: float | None = None


class Release(Evidence):
    name: str
    period: date
    published_at: AwareDatetime
    value: float
    expected: float | None
    previous: float | None
    surprise: float | None
    unit: str
    surprise_unit: str


class DailyWindow(Evidence):
    prices: dict[str, dict[date, Price]]
    gaps: dict[str, str]
    retrieved_at: AwareDatetime


class Factor(Evidence):
    name: str
    magnitude: float | None
    unit: str
    reference_count: int
    percentile: float | None


class CloseReport(Evidence):
    model_version: str = VERSION
    session_date: date
    cutoff: AwareDatetime
    retrieved_at: AwareDatetime
    prices_retrieved_at: AwareDatetime | None = None
    source: str = "富途 REST · 未复权日线与宏观公布历史"
    prices: dict[str, Price]
    releases: dict[int, Release]
    factors: dict[str, Factor]
    score: float | None
    market_direction: str
    employment: str
    inflation: str
    curve_10y_minus_2y_bp: float | None
    brent_minus_wti_usd: float | None
    sox_minus_spx_pp: float | None
    gaps: dict[str, str]


class LivePrice(Price):
    updated_at: AwareDatetime
    trading_date: date
    status: str


class Monitor(Evidence):
    mode: str
    analyzed_at: AwareDatetime
    close: CloseReport
    latest_quotes: dict[str, LivePrice]
    quote_gaps: dict[str, str]
    topics: dict[str, macro_topics.TopicResult]
    triggers: list[macro_triggers.Trigger] = Field(default_factory=list)
    next_calendar_at: AwareDatetime | None = None
    calendar_issues: list[str] = Field(default_factory=list)
    seen: dict[str, macro_triggers.Mark] = Field(default_factory=dict)
    inputs_as_of: AwareDatetime | None = None
    last_checked_at: AwareDatetime | None = None


def number(value):
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def price(symbol, value, previous, settlement=None):
    name, unit, change_unit = DAILY[symbol]
    value, previous = number(value), number(previous)
    if value is None:
        return None
    change = None
    if previous is not None:
        if change_unit == "bp":
            change = (value - previous) * 100
        elif change_unit == "点":
            change = value - previous
        elif previous > 0:
            change = (value / previous - 1) * 100
    return Price(name=name, value=value, previous_close=previous, unit=unit,
                 change=round(change, 6) if change is not None else None, change_unit=change_unit,
                 settlement=number(settlement) if symbol in OIL else None)


def session_window(day, now):
    # Cross-market closes have different cutoffs. Use only finished NY civil days.
    last_day = now.astimezone(NY).date() - timedelta(days=1)
    cal = xcals.get_calendar("XNYS")
    if day is None:
        day = cal.date_to_session(last_day, direction="previous").date()
    elif day > last_day or not cal.is_session(day):
        raise ValueError("请选择纽约时间已经结束的美股交易日")
    sessions = list(cal.sessions_in_range(day - timedelta(days=125), day).date[-61:])
    if len(sessions) != 61:
        raise ValueError("缺少 60 个历史交易日")
    return sessions


def daily_points(rows, symbol, sessions):
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = str(row.get("date", ""))
        if len(raw) != 8 or not raw.isdigit():
            continue
        day = date.fromisoformat(raw)
        if day not in sessions:
            continue
        observation = price(symbol, row.get("close"), row.get("last_close"), row.get("settle_price"))
        if observation is not None:
            if day in result and result[day] != observation:
                raise ValueError("日期重复且数据冲突")
            result[day] = observation
    return result


def latest_release(rows, series, cutoff):
    name, unit, max_age = RELEASES[series]
    eligible = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("release_time"):
            continue
        stamp = datetime.fromisoformat(row["release_time"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=HK)
        period = date.fromisoformat(row["data_time"])
        if stamp <= cutoff and period <= cutoff.date():
            eligible.append((period, stamp, row))
    if not eligible:
        return None
    period, stamp, row = max(eligible, key=lambda r: (r[0], r[1]))
    if cutoff - stamp > timedelta(days=max_age) or (cutoff.date() - period).days > max_age + 35:
        return None
    expected_type = "PERCENT" if unit == "%" else "VALUE"
    if row.get("unit_type") != expected_type:
        raise ValueError("宏观单位与目录不符")
    def scale(raw):
        v = number(raw)
        return round(v * (100 if unit == "%" else 1), 6) if v is not None else None
    actual, expected, previous = (scale(row.get(k)) for k in ("value", "predict_value", "previous_value"))
    if actual is None:
        return None
    if actual == 0:
        # This feed also emits literal zero before publication and supplies no publication flag.
        # The independent calendar preserves published zeroes from its explicit actual field.
        raise QuoteError("富途公布字段为 0，与待公布占位相同，需对照经济日历实际值")
    return Release(name=name, period=period, published_at=stamp, value=actual, expected=expected,
                   previous=previous, unit=unit, surprise_unit="个百分点" if unit == "%" else unit,
                   surprise=None if expected is None else round(actual-expected, 6))


FACTOR_SPECS = {
    "stocks": ("标普 500 日涨跌幅绝对值", "%", ("US..SPX",)),
    "volatility": ("VIX 单日变动绝对值", "点", ("US..VIX",)),
    "rates": ("两年美债收益率单日变动绝对值", "bp", ("BD.US2Y",)),
    "energy": ("布伦特与 WTI 主连日涨跌幅绝对值的均值", "%", OIL),
}


def shock_factors(history, sessions):
    factors = {}
    for key, (name, unit, symbols) in FACTOR_SPECS.items():
        magnitudes = {}
        for day in sessions:
            observations = [history.get(s, {}).get(day) for s in symbols]
            if all(p is not None and p.change is not None for p in observations):
                magnitudes[day] = sum(abs(p.change) for p in observations) / len(observations)
        target = magnitudes.pop(sessions[-1], None)
        prior = list(magnitudes.values())
        rank = None
        if target is not None and len(prior) >= 50:
            rank = 100 * (sum(v < target for v in prior) + 0.5 * sum(v == target for v in prior)) / len(prior)
        factors[key] = Factor(name=name, unit=unit, magnitude=target, reference_count=len(prior),
                              percentile=None if rank is None else round(rank, 3))
    ranks = [f.percentile for f in factors.values() if f.percentile is not None]
    score = round(sum(ranks)/len(ranks), 2) if len(ranks) == len(factors) else None
    return factors, score


def release_pair(releases, first, second, opposite, up, down):
    a, b = releases.get(first), releases.get(second)
    if not a or not b or a.period != b.period or a.surprise is None or b.surprise is None:
        return "缺少同月公布值与市场预期"
    x, y = a.surprise, -b.surprise if opposite else b.surprise
    if x == y == 0:
        return "均符合预期"
    if min(x, y) >= 0:
        return up
    if max(x, y) <= 0:
        return down
    return "两项预期差方向分化"


def build_close(history, releases, sessions, cutoff, retrieved_at, gaps):
    day = sessions[-1]
    prices = {s: points[day] for s, points in history.items() if day in points}
    factors, score = shock_factors(history, sessions)
    gaps = dict(gaps)
    for key, factor in factors.items():
        if factor.percentile is None:
            gaps["factor."+key] = ("缺当日变动" if factor.magnitude is None else
                                  f"过去 60 个交易日仅 {factor.reference_count} 个有效样本，至少需要 50 个")
    def spread(a, b, field="value", scale=1):
        if a in prices and b in prices:
            first, second = getattr(prices[a], field), getattr(prices[b], field)
            if first is not None and second is not None:
                return round((first-second)*scale, 5)
        return None
    equity, vol = prices.get("US..SPX"), prices.get("US..VIX")
    direction = "缺少标普或 VIX 日变动"
    if equity and vol and equity.change is not None and vol.change is not None:
        if equity.change < 0 < vol.change:
            direction = "标普下跌、VIX 上升"
        elif vol.change < 0 < equity.change:
            direction = "标普上涨、VIX 下降"
        else:
            direction = "标普与 VIX 未形成一涨一跌"
    employment = release_pair(releases, 1003000006, 1003000007, True, "就业较预期强", "就业较预期弱")
    inflation = release_pair(releases, 1003000002, 1003000004, False, "通胀较预期热", "通胀较预期冷")
    return CloseReport(session_date=day, cutoff=cutoff, retrieved_at=retrieved_at, prices=prices,
                       releases=releases, factors=factors, score=score, market_direction=direction, gaps=gaps,
                       employment=employment, inflation=inflation,
                       curve_10y_minus_2y_bp=spread("BD.US10Y","BD.US2Y",scale=100),
                       brent_minus_wti_usd=spread(*OIL), sox_minus_spx_pp=spread("US..SOX","US..SPX","change"))


def fetch_series(keys, load):
    results, gaps = {}, {}
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="futu-quote") as pool:
        jobs = {key: pool.submit(load, key) for key in keys}
        for key, job in jobs.items():
            try:
                results[key] = job.result()
            except (QuoteError, ValueError, KeyError, TypeError) as exc:
                gaps[str(key)] = str(exc) if isinstance(exc, QuoteError) else "上游数据格式无效"
    return results, gaps


def collect_window(api, sessions):
    day = sessions[-1]
    def load(symbol):
        # Cross-market feeds can omit the end date. Filter on the returned trading date.
        return daily_points(api.bars(symbol, sessions[0], day + timedelta(days=2)), symbol, set(sessions))
    prices, gaps = fetch_series(DAILY, load)
    gaps.update({s: "缺少目标交易日日线" for s, points in prices.items() if day not in points})
    return DailyWindow(prices=prices, gaps=gaps, retrieved_at=datetime.now(timezone.utc))


def collect_close(api, sessions, cutoff, use_store=False):
    if use_store:
        def update_window(previous):
            window = collect_window(api, sessions).model_dump(mode="json")
            if previous and window["prices"] == previous["prices"] and window["gaps"] == previous["gaps"]:
                return previous
            return window
        data = update_on_change("futu-daily:v1:"+str(sessions[-1]),
            update_window, DailyWindow, 21600,
            lambda last: not last["gaps"], source_as_of=lambda row: datetime.fromisoformat(row["retrieved_at"]))
        window = DailyWindow.model_validate(data)
    else:
        window = collect_window(api, sessions)
    def load(key):
        return latest_release(api.releases(key, cutoff.astimezone(HK).date()), key, cutoff)
    releases, gaps = fetch_series(RELEASES, load)
    gaps.update({str(k): "缺少截止时刻已公布且有效的数值" for k, v in releases.items() if v is None})
    report = build_close(window.prices, {k:v for k,v in releases.items() if v is not None}, sessions, cutoff,
                         datetime.now(timezone.utc), {**window.gaps, **gaps})
    report.prices_retrieved_at = window.retrieved_at
    return report


def live_prices(api, now=None):
    live, gaps, rows = {}, {}, []
    # Market entitlements differ: an unsupported bond must not hide an entitled energy feed.
    for group in (("BD.US2Y",), OIL):
        try:
            rows.extend(api.snapshot(group))
        except QuoteError as exc:
            gaps.update({symbol: str(exc) for symbol in group})
    now = now or datetime.now(timezone.utc)
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("code")
        if symbol not in LIVE:
            continue
        try:
            stamp = datetime.fromtimestamp(float(row["update_time"])/1000, timezone.utc)
            day = date.fromisoformat(row["data_date"])
            p = price(symbol, row["last_price"], row.get("prev_close_price"))
        except (KeyError, ValueError, TypeError, OSError, OverflowError):
            continue
        if not p or stamp > now or p.value == 0:
            continue
        status = "近五分钟更新" if now-stamp <= timedelta(minutes=5) else "最近报价（非即时）"
        live[symbol] = LivePrice(**p.model_dump(), updated_at=stamp, trading_date=day, status=status)
    for symbol in LIVE:
        if symbol not in live and symbol not in gaps:
            gaps[symbol] = "快照无可核对的报价或时间"
    return live, gaps


def analyze_monitor(day=None, strategies=(), *, use_store=False, config=None, news=None, force_release=False):
    now = datetime.now(timezone.utc)
    sessions = session_window(day, now)
    cutoff = xcals.get_calendar("XNYS").session_close(day).to_pydatetime().astimezone(NY) if day else now
    config = macro_topics.settings() if config is None else config
    names = config["scheduled"] if strategies is None else strategies
    if set(names) - set(config["topics"]):
        raise ValueError("未知新闻策略，可选项为 " + ", ".join(config["topics"]))
    live, gaps = {}, {}
    with httpx.Client(timeout=8) as client:
        api = FutuQuotes(client)
        if use_store and day is None:
            def load():
                return collect_close(api, sessions, cutoff, True).model_dump(mode="json")
            raw = read_resource("futu-close:v1:"+str(sessions[-1]), load, CloseReport, 0 if force_release else 1800,
                                source_as_of=lambda r: datetime.fromisoformat(r["cutoff"]))
            close = CloseReport.model_validate(raw)
        else:
            close = collect_close(api, sessions, cutoff, use_store)
        if day is None:
            live, gaps = live_prices(api)
        topics = macro_topics.run_topics(names, config, close, cutoff, api, use_store, replay=day is not None, news=news)
    return Monitor(mode="历史日终复核" if day else "持续观测",
                   analyzed_at=datetime.now(timezone.utc), close=close, latest_quotes=live,
                   quote_gaps=gaps, topics=topics)


def manual_monitor(day, strategies):
    names = sorted(set(strategies))
    config = macro_topics.settings()
    if set(names) - config["topics"].keys():
        raise ValueError("未知新闻策略，可选项为 " + ", ".join(config["topics"]))
    key = "futu-manual:v1:" + str(day or "latest") + ":" + ",".join(names)
    def analyze():
        report = analyze_monitor(day, names, use_store=True, config=config, force_release=day is None)
        report.triggers = [macro_triggers.Trigger(kind="manual", title="手动分析", at=report.analyzed_at, source="本机")]
        return report.model_dump(mode="json")
    return read_resource(key, analyze, Monitor, 3600 if day else 30,
                         source_as_of=lambda r: datetime.fromisoformat(r["close"]["cutoff"]))


def scheduled_monitor(calendar, heartbeat):
    config = macro_topics.settings()
    now = datetime.now(timezone.utc)
    news = macro_topics.poll_news(config["scheduled"], config, now, use_store=True)
    events, upcoming = macro_triggers.snapshot(calendar, news, now)
    issues = calendar.get("issues", []) if calendar else ["长桥日历暂不可用"]
    pending_news = {key for key, batch in news.items() if not batch.available}
    def assess(row):
        prior = Monitor.model_validate(row) if row else None
        marks, fresh = macro_triggers.changes(events, prior.seen if prior else {}, now)
        if prior and prior.inputs_as_of and prior.calendar_issues and calendar.get("count"):
            backfill = [t for t in fresh if t.source == "Longbridge finance-calendar" and t.at <= prior.inputs_as_of]
            if backfill:
                fresh = [t for t in fresh if t not in backfill]
                fresh.append(macro_triggers.Trigger(kind="calendar_backfill", title=f"日历恢复，补录 {len(backfill)} 条到期或公布记录",
                                                    at=now, source="Longbridge finance-calendar"))
        return prior, marks, fresh
    def superseded(prior):
        return prior and prior.inputs_as_of and prior.inputs_as_of > now
    def same_inputs(prior):
        return (prior.next_calendar_at == upcoming and issues == prior.calendar_issues
                and set(prior.topics) == set(news)
                and pending_news == {k for k,t in prior.topics.items() if t.status == "资讯来源暂不可用"})
    def reusable(row):
        prior, _, fresh = assess(row)
        return superseded(prior) or (not fresh and same_inputs(prior))
    def refresh(row):
        prior, marks, fresh = assess(row)
        if superseded(prior):
            return row
        # When both providers publish at different times, check again on subsequent heartbeats.
        recent_release = any(e.kind in {"calendar_due","release"} and now-e.at < timedelta(minutes=20)
                             for e in events.values())
        force = recent_release or bool(prior and (prior.close.gaps or any(
            e.kind in {"release","revision","calendar_due","calendar_backfill"} for e in fresh)))
        report = analyze_monitor(strategies=None, use_store=True, news=news, config=config, force_release=force)
        if prior and not fresh and same_inputs(prior):
            ignored = {key: True for key in ("analyzed_at", "triggers", "seen", "next_calendar_at",
                                             "inputs_as_of", "calendar_issues")}
            if prior.model_dump(exclude=ignored) == report.model_dump(exclude=ignored):
                return row
        why = fresh if prior and prior.inputs_as_of else []
        if not why:
            kind, title = ("startup","首次建立监测基线") if not prior or not prior.inputs_as_of else (
                ("heartbeat","定时核对") if same_inputs(prior) else ("sources","日程、主题或来源状态更新"))
            why = [macro_triggers.Trigger(kind=kind, title=title, at=now, source="本机采集器")]
        report.triggers, report.seen, report.inputs_as_of = why, marks, now
        report.next_calendar_at, report.calendar_issues = upcoming, issues
        return report.model_dump(mode="json")
    return update_on_change(KEY, refresh, Monitor, heartbeat, reusable,
                            source_as_of=lambda r: datetime.fromisoformat(r["analyzed_at"]))


def history(limit):
    return [{"revision_id":rev, "checked_at":checked, "analyzed_at":r["analyzed_at"],
             "session_date":r["close"]["session_date"], "score":r["close"]["score"], "triggers":r.get("triggers", [])}
            for rev, checked, r in resource_history(KEY, Monitor, limit)]


def saved_monitor(revision_id=None):
    _, checked, data = committed_resource(KEY, Monitor, revision_id)
    return {**data, "last_checked_at":checked}
