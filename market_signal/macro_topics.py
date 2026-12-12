"""Optional news research. A topic can read the completed macro result but cannot vote on its score."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel

from .context_provider import ProviderError, _number, _timestamp, _url
from .futu_quotes import QuoteError
from .resource_store import ResourceUnavailable, read_resource
from .study import context_provider

CONFIG = Path(__file__).resolve().parents[1] / "config/macro_topics.json"


class NewsLead(BaseModel):
    title: str
    source: str
    published_at: AwareDatetime
    url: str


class NewsBatch(BaseModel):
    available: bool
    leads: list[NewsLead]


class CompanyCashflow(BaseModel):
    fiscal_period: str
    period_end: date
    unit: str = "美元 · 供应商报表符号"
    operating_cash_flow: float | None
    free_cash_flow: float | None
    capital_expenditure: float | None
    net_ppe_purchase_sale: float | None
    net_debt_issuance: float | None


class CloudReports(BaseModel):
    retrieved_at: AwareDatetime
    companies: dict[str, CompanyCashflow]
    gaps: dict[str, str]


class TopicResult(BaseModel):
    name: str
    status: str
    compare: list[str]
    verification: str
    leads: list[NewsLead]
    cashflows: CloudReports | None = None


def settings():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def match_news(rows, spec, cutoff):
    matches = {}
    for row in rows:
        title = row.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        content = (title + " " + str(row.get("excerpt") or "")).casefold()
        if not all(any(term.casefold() in content for term in group) for group in spec["all_groups"]):
            continue
        raw = _timestamp(row.get("time"))
        url = _url(row.get("url"))
        if not raw or not url:
            continue
        stamp = datetime.fromisoformat(raw)
        if cutoff-timedelta(days=7) <= stamp <= cutoff:
            matches[url] = NewsLead(title=title, published_at=stamp, url=url,
                                    source=str(row.get("source_name") or "长桥资讯"))
    return sorted(matches.values(), key=lambda r:r.published_at, reverse=True)


def poll_news(names, config, cutoff, *, use_store):
    batches = {}
    for key in dict.fromkeys(names):
        spec = config["topics"][key]
        def fetch():
            leads = match_news(context_provider().search_news(spec["query"]), spec, cutoff)
            return NewsBatch(available=True, leads=leads).model_dump(mode="json")
        try:
            if use_store:
                digest = sha256(json.dumps([spec["query"], spec["all_groups"]], ensure_ascii=False).encode()).hexdigest()[:16]
                data = read_resource("macro-news:v1:" + digest, fetch, NewsBatch, 60)
            else:
                data = fetch()
            batches[key] = NewsBatch.model_validate(data)
        except (ProviderError, ResourceUnavailable, OSError, ValueError):
            batches[key] = NewsBatch(available=False, leads=[])
    return batches


def cloud_reports(api, cutoff):
    companies, gaps = {}, {}
    for symbol in ("US.MSFT", "US.GOOGL", "US.AMZN", "US.META", "US.ORCL"):
        try:
            quarters = [r for r in api.cashflow(symbol) if str(r.get("financial_type")) in {"1","2","3","4"}
                        and r.get("currency_code") == "USD" and 0 < r["date_time"] <= cutoff.timestamp()*1000]
            if not quarters:
                gaps[symbol] = "缺少美元单季度报表"
                continue
            row = max(quarters, key=lambda r:r["date_time"])
            end = datetime.fromtimestamp(row["date_time"]/1000, ZoneInfo("Asia/Hong_Kong")).date()
            items = {x["display_name"]: _number(x.get("data")) for x in row["item_list"] if x.get("value_type") == "amount"}
            companies[symbol] = CompanyCashflow(fiscal_period=row["period_text"], period_end=end,
                operating_cash_flow=items.get("Operating Cash Flow"), free_cash_flow=items.get("Free Cash Flow"),
                capital_expenditure=items.get("Capital Expenditure"), net_ppe_purchase_sale=items.get("Net PPE Purchase and Sale"),
                net_debt_issuance=items.get("Net Issuance Payments Of Debt"))
        except (QuoteError, KeyError, TypeError, ValueError, OverflowError, OSError):
            gaps[symbol] = "未取得可核对的季度现金流量表"
    return CloudReports(retrieved_at=datetime.now(timezone.utc), companies=companies, gaps=gaps)


def run_topics(names, config, close, cutoff, api, use_store, replay, news=None):
    results = {}
    if news is None and not replay:
        news = poll_news(names, config, cutoff, use_store=use_store)
    for key in dict.fromkeys(names):
        if key not in config["topics"]:
            raise ValueError(f"未知新闻策略 {key}")
        spec = config["topics"][key]
        leads = []
        if replay:
            status = "历史回放未接入该日冻结的新闻"
        else:
            batch = news[key]
            leads = batch.leads
            status = ("资讯来源暂不可用" if not batch.available else
                      "待核验的新闻线索" if leads else "近七天的检索样本未命中")
        cashflows = None
        if spec.get("cloud_cashflows") and not replay:
            if use_store:
                try:
                    raw = read_resource("futu-cloud-cashflows:v1", lambda: cloud_reports(api, cutoff).model_dump(mode="json"),
                                        CloudReports, 86400, valid_until=lambda r: (
                                            datetime.fromisoformat(r["retrieved_at"])+timedelta(minutes=15) if r["gaps"] else None))
                    cashflows = CloudReports.model_validate(raw)
                except ResourceUnavailable:
                    cashflows = CloudReports(retrieved_at=datetime.now(timezone.utc), companies={},
                                              gaps={"source":"季度报表缓存暂不可用"})
            else:
                cashflows = cloud_reports(api, cutoff)
        results[key] = TopicResult(name=spec["name"], status=status, leads=leads, cashflows=cashflows,
                                   compare=[s for s in spec["compare"] if s in close.prices],
                                   verification=spec["verify"])
    return results
