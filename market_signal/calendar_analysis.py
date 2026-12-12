"""Dated release comparisons and conditional channels, using the existing fact and event archives."""
from collections import defaultdict
from datetime import datetime, timezone
import re

from pymysql import MySQLError

from . import event_store
from .event_models import EventBoard
from .event_research import LATEST, pre_release_forecast
from .macro_assessment import number
from .release_comparison import match_windows
from .resource_store import ResourceUnavailable, committed_resource

VERSION = "calendar-release/1.0"
REFERENCES = [
    {"title":"纽约联储 · 经济发布、预期差与资产反应","url":"https://www.newyorkfed.org/newsevents/news/research/2008/rp080908"},
    {"title":"旧金山联储 · 增长消息与贴现率的双向影响","url":"https://www.frbsf.org/research-and-insights/publications/economic-letter/1996/12/why-do-stock-prices-sometimes-fall-in-response-to-good-economic-news/"},
    {"title":"S&P Global · PMI 指标定义","url":"https://www.spglobal.com/market-intelligence/en/solutions/products/pmi"},
]


def channel(event):
    name = event.get("series_label") or event["title"]
    if re.search(r"供应商|交付|库存|贸易|生产率|生产力|劳动参与|国债|预算|delivery|inventor",name,re.I):
        return "other", 1
    if re.search(r"价格|物价|通胀|CPI|PPI|时薪|工资|劳动成本|prices?|earnings",name,re.I):
        return "inflation", 1
    if event["category"] == "central_bank":
        return "policy", 1
    if re.search(r"利率|interest.*rate|mortgage.*rate",name,re.I):
        return "financing", 1
    if re.search(r"失业|初请|续请|裁员|jobless|unemployment|layoff",name,re.I):
        return "employment", -1
    if event["category"] == "employment":
        return "employment", 1
    if event["category"] in ("manufacturing","services_pmi","growth","consumption","housing"):
        return "growth", 1
    return "other", 1


def interpret(event, now, versions=()):
    result = dict(version=VERSION,tone="unknown",label="等待公布",comparison=None,
                  explanation="",watch="待实际值公布后核对预期差与市场反应。",basis_note="",reaction=None)
    at = datetime.fromisoformat(event["timestamp"])
    if at > now:
        return result
    actual = number(event.get("actual"))
    if actual is None or "actual" in event.get("ambiguous_values",[]):
        result.update(label="读数需核对" if event.get("actual") is not None else "等待实际值",
                      watch="继续核对实际值及同口径单位，数据到齐后自动更新。")
        return result
    code = str(event.get("series_id") or "").removeprefix("ind:")
    same = [v for v in versions if v.fact.subject == code and v.fact.source_id == event["id"] and
            (v.fact.scheduled_at or v.fact.published_at) == at and v.fact.data.get("period") == event.get("period")]
    frozen = pre_release_forecast([v for v in same if not v.fact.historical_import],at)
    if frozen and (not event.get("unit") or event.get("multiplier") in (None,"") or
                   (frozen.fact.data.get("unit"),frozen.fact.data.get("multiplier")) != (event.get("unit"),event.get("multiplier"))):
        frozen = None
    forecast = number(frozen.fact.data.get("forecast_value")) if frozen else None
    basis = "事前预期" if forecast is not None else "来源预期"
    if forecast is None:
        forecast = number(event.get("estimate"))
        result["basis_note"] = "公布前预期缺档，当前来源预期仅作描述性对照。"
    else:
        result["basis_note"] = "事前预期 "+str(forecast)+"，保存于 "+frozen.available_at.isoformat()
        result["forecast_fact_id"] = frozen.id
    if forecast is None:
        forecast, basis = number(event.get("previous")), "前值"
        result["basis_note"] = "预期缺档，按同一来源的前值描述变化。"
    if forecast is not None:
        result["comparison"] = dict(basis=basis,reference=forecast,delta=round(actual-forecast,6))
    else:
        result.update(label="缺少比较基准",watch="补齐同口径预期或前值后核对变化。")
        return result
    if not event.get("unit"):
        result.update(label="单位待核对",watch="核对该系列的单位与倍率后再判断传导方向。")
        return result
    change = actual-forecast
    kind, direction = channel(event)
    rising = change*direction > 0
    result["tone"] = "mixed"
    if not change:
        result.update(tone="neutral",label="读数持平" if basis=="前值" else "符合"+basis,
                      explanation="本次读数与对照值一致。",watch="观察后续修订、其他同刻发布及股债反应。")
    elif kind in ("inflation","policy"):
        negative = change > 0
        result.update(tone="negative" if negative else "positive",
            label=("通胀压力，偏利空" if negative else "通胀缓和，偏利好") if kind=="inflation" else
                  ("利率压力，偏利空" if negative else "利率缓和，偏利好"),
            explanation="较高读数可能提高利率与估值压力。" if negative else "较低读数可能缓和贴现率压力。",
            watch="观察两年期收益率与美元是否同向上行，及 SPY 是否持续承压。" if negative else
                  "观察两年期收益率是否回落、SPY 是否走强，同时核对增长与信用风险。")
        if kind=="inflation" and re.search(r"ISM|PMI",event.get("series_label") or event["title"],re.I):
            state = "涨价广度占优" if actual>50 else "降价广度占优" if actual<50 else "涨价与降价比例持平"
            result["explanation"] = "价格分项反映"+state+"。"+result["explanation"]
    elif kind=="financing":
        negative = change > 0
        result.update(tone="negative" if negative else "positive",
            label="融资趋紧，偏利空" if negative else "融资缓和，偏利好",
            explanation="借贷成本上升可能压制贷款与住房需求。" if negative else
                        "借贷成本回落可能缓和贷款与住房需求的压力。",
            watch="观察贷款申请、住房成交及信用利差，核对融资成本变化是否传导至实际需求。")
    elif kind in ("growth","employment"):
        result.update(label="增长利好，利率扰动" if rising else "增长承压，影响分歧",
            explanation="经济活动偏强有利于盈利预期，也可能提高利率压力。" if rising else
                        "经济活动转弱压低增长预期，同时可能缓和利率压力。",
            watch="观察 SPY 与两年期收益率的共同反应，核对盈利改善能否抵消估值压力。" if rising else
                  "观察股指、信用风险与利率，核对降息预期能否抵消增长压力。")
        name = event.get("series_label") or event["title"]
        if re.search(r"PMI|采购经理|ISM",name,re.I):
            state = "扩张" if actual>50 else "收缩" if actual<50 else "持平"
            subject = "当前 PMI" if re.search(r"PMI|采购经理",name,re.I) else "该调查分项"
            result["explanation"] = subject+"处于"+state+"区间。"+result["explanation"]
    else:
        result.update(label="影响需结合背景",explanation="该指标需要结合供需、结构分项和其他同刻发布判断。",
                      watch="核对相关行业、美元与利率的反应，保留相反走势作为反证。")
    return result


def enrich(calendar):
    now = datetime.now(timezone.utc)
    events = [e for day in calendar["days"] for e in day["events"]]
    keys = [event_store.digest(["release","Longbridge finance-calendar",e["series_id"].removeprefix("ind:"),e["id"]])
            for e in events if re.fullmatch(r"ind:\d{8}",str(e.get("series_id") or ""))]
    by_id = defaultdict(list)
    board, revision, versions = None, None, {}
    try:
        records = event_store.facts(keys=keys,as_of=now,latest=False,limit=5000) if keys else []
        if len(records)<5000:
            for v in records:
                by_id[v.fact.source_id].append(v)
                versions[v.id] = v
        if any(v.fact.published_at for v in versions.values()):
            revision,_,board = committed_resource(LATEST,EventBoard)
    except (ResourceUnavailable,MySQLError,OSError,ValueError):
        pass
    titles = {e["key"]:e["title"] for e in board["events"]} if board else {}
    windows = (board.get("minute_study") or {}).get("windows",[]) if board else []
    from .release_linkage import adoptions, latest as linkage_latest
    from .event_research import release_identity
    try:cases=(linkage_latest() or {}).get('releases',[])
    except ResourceUnavailable:cases=[]
    case_by_key={release_identity(c):c for c in cases}
    try:
        adopted=adoptions({v.id for v in versions.values() if number(v.fact.data.get('actual_value')) is not None})
    except (ResourceUnavailable,MySQLError,OSError,ValueError):
        adopted={}
    days = []
    for day in calendar["days"]:
        rows = []
        for event in day["events"]:
            history = by_id[event["id"]]
            analysis = interpret(event,now,history)
            case=case_by_key.get(release_identity({'code':str(event.get('series_id') or '').removeprefix('ind:'),
                'period':event.get('period'),'release_at':event['timestamp']}))
            if case:analysis['linkage']={k:case.get(k) for k in ('status','meeting_date','source_records','delays_seconds',
                'first_observed_at','first_observed_fact_id','attempt_count','first_requested_at','revision_id','issue','source_disagreement')}
            actuals = sorted((v for v in history if v.fact.published_at == datetime.fromisoformat(event["timestamp"])
                              and v.fact.subject == str(event.get("series_id") or "").removeprefix("ind:")
                              and v.fact.data.get("period") == event.get("period")
                              and number(v.fact.data.get("actual_value")) is not None),
                             key=lambda v:(v.available_at,v.id))
            if board and analysis["comparison"] is not None and actuals and number(event.get("actual")) == number(actuals[0].fact.data.get("actual_value")):
                analysis["reaction"] = match_windows({"fact_id":actuals[0].id},board["events"],windows,versions,revision,None,titles)
            if actuals:
                first,last=actuals[0],actuals[-1]
                analysis['first_actual']={'fact_id':first.id,'value':number(first.fact.data['actual_value']),
                    'seen_at':first.available_at.isoformat(),'historical_import':first.fact.historical_import}
                value=number(last.fact.data['actual_value'])
                if (value!=analysis['first_actual']['value'] and value==number(event.get('actual')) and
                    'actual' not in event.get('ambiguous_values',[]) and event.get('unit') and
                    all(first.fact.data.get(k)==last.fact.data.get(k)==event.get(k) for k in ('unit','multiplier'))):
                    analysis['revision']={'fact_id':last.id,'value':value,'seen_at':last.available_at.isoformat(),
                                          'delta':round(value-analysis['first_actual']['value'],6)}
                analysis['adoptions']=[adopted[v.id] for v in actuals if v.id in adopted]
            rows.append({**event,"analysis":analysis})
        days.append({**day,"events":rows})
    return {**calendar,"days":days,"analysis_method":{"version":VERSION,"references":REFERENCES}}
