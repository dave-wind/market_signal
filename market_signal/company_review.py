"""Dated industry attribution and issuer reconciliation for the local research watchlist."""
from datetime import date, datetime, timezone
import logging

from pydantic import AwareDatetime, BaseModel, Field

from . import earnings_reconciliation as earnings, macro_factors, ratings
from .macro_assessment import number
from .research_service import security_identity
from .research_validation import latest_closed
from .resource_store import ResourceNotFound, committed_resource, read_resource, update_on_change
from .study import context_provider
from .validation_models import ClosingSeries
from .watchlist import list_followed

VERSION = 'company-review/1.0'
INDUSTRIES = {'消费品零售商':'XLP.US', '水和软饮料':'XLP.US', '半导体厂商':'SOXX.US', '汽车制造商':'XLY.US'}
FUNDS = {
    'XLP.US':'https://www.ssga.com/us/en/intermediary/etfs/state-street-consumer-staples-select-sector-spdr-etf-xlp',
    'XLY.US':'https://www.ssga.com/us/en/individual/etfs/state-street-consumer-discretionary-select-sector-spdr-etf-xly',
    'SOXX.US':'https://www.ishares.com/us/literature/fact-sheet/soxx-ishares-semiconductor-etf-fund-fact-sheet-en-us.pdf'}


class Industry(BaseModel):
    symbol: str
    kind: str
    industry: str | None
    business: str | None
    observed_at: AwareDatetime


class Review(BaseModel):
    version: str = VERSION
    symbol: str
    through: date
    classification: dict | None
    proxy: str | None
    methodology_url: str | None
    returns: list[dict]
    price_revisions: dict[str,int]
    costs: dict | None
    earnings: dict | None
    issues: list[str] = Field(default_factory=list)


def classification(symbol, provider):
    key = 'industry-classification/1:'+symbol
    def load():
        identity = security_identity(symbol, provider)
        kind = identity['kind']
        industry = provider.industry_name(symbol) if kind == 'stock' else None
        return dict(symbol=symbol, kind=kind, industry=industry, business=identity.get('business_profile'),
                    observed_at=datetime.now(timezone.utc).isoformat())
    read_resource(key, load, Industry, 86400)
    revision, _, data = committed_resource(key, Industry)
    return {**data, 'revision':revision}


def benchmark(identity):
    if identity and identity['kind'] == 'stock' and identity.get('business'):
        return INDUSTRIES.get(identity.get('industry'))
    return None


def relative_returns(symbol, proxy, features):
    def relative(a, b, n):
        field = f'return_{n}d'
        left, right = (features.get(t, ({},))[0].get(field) for t in (a, b))
        return round(left-right, 3) if left is not None and right is not None else None
    return [dict(sessions=n, stock_market=relative(symbol,'SPY.US',n),
                 stock_industry=relative(symbol,proxy,n), industry_market=relative(proxy,'SPY.US',n))
            for n in (1, 20, 63)]


def daily_features(ticker, days, provider):
    through = days[-1]
    try:
        revision, _, raw = committed_resource('event-prices:v1:'+ticker+':'+str(through), ClosingSeries)
        result = ratings.price_features(ClosingSeries.model_validate(raw).closes, days)
        if result:
            return result, revision
    except ResourceNotFound:
        pass
    # A diagnostic backfill may not create or replace an experiment's original price input.
    key = 'industry-prices/1:'+ticker+':'+str(through)
    def load():
        series = ClosingSeries(symbol=ticker, start=days[0], end=through, fetched_at=datetime.now(timezone.utc),
                               closes=provider.daily_closes(ticker, days[0], through, 'forward'))
        if any(d not in series.closes for d in days):
            raise ValueError('行业对照缺少同口径交易日')
        return series.model_dump(mode='json')
    raw = read_resource(key, load, ClosingSeries, None)
    revision, _, _ = committed_resource(key, ClosingSeries)
    return ratings.price_features(ClosingSeries.model_validate(raw).closes, days), revision


def cost_channel(financials, macro):
    report = financials.get('financial_report') or {}
    accounts = [a for group in (report.get('list') or {}).get('IS', {}).get('indicators', [])
                for a in group.get('accounts', []) if a.get('field') == 'GrossMgn' and a.get('percent') is True]
    margins = []
    for row in (accounts[0].get('values', []) if accounts else []):
        val = number(row.get('value'))
        if val is not None and earnings.PERIOD.fullmatch(row.get('period') or ''):
            margins.append({'period':row['period'], 'value':val})
    margins.sort(key=lambda m:(m['period'].split()[1],m['period'][1]), reverse=True)
    factor = next((f for f in (macro or {}).get('factors', []) if f['id'] == 'mf.input_prices'), None)
    return dict(margins=margins[:2], financial_revision=financials.get('source_revision'),
                financial_seen_at=financials.get('observed_at'), surveys=(factor or {}).get('observations', []),
                macro_revision=(macro or {}).get('revision'), macro_seen_at=(factor or {}).get('observed_at'))


def refresh_all():
    provider = context_provider()
    through = latest_closed()
    cal = ratings.calendar()
    days = list(cal.sessions_in_range(cal.session_offset(through, -63), through).date)
    archived = ratings.archived_daily_features(through)
    try:
        revision, _, macro = committed_resource(macro_factors.KEY, macro_factors.MacroFactors)
        macro = {**macro, 'revision':revision}
    except ResourceNotFound:
        macro = None
    def build(symbol, prior):
        issues = []
        try:
            identity = classification(symbol, provider)
        except (RuntimeError, LookupError, ValueError):
            identity = None
            issues.append('公司行业身份暂缺')
        proxy = benchmark(identity)
        codes = [t for t in dict.fromkeys((symbol, proxy, 'SPY.US')) if t]
        for ticker in codes:
            try:
                if ticker not in archived:
                    archived[ticker] = daily_features(ticker, days, provider)
            except (RuntimeError, ValueError, LookupError):
                pass
            if ticker not in archived:
                issues.append(ticker+' 缺完整同口径收盘序列')
        costs = accounts = None
        if proxy == 'XLP.US':
            try:
                saved = ratings.saved_rating(symbol).evidence.get('fundamentals', {}).get(symbol) or {}
            except LookupError:
                saved = {}
            costs = cost_channel(saved, macro)
            old_costs = (prior or {}).get('costs') or {}
            if costs['surveys'] and costs['surveys'] == old_costs.get('surveys'):
                costs['macro_revision'] = old_costs['macro_revision']
        if symbol == earnings.ISSUER:
            try:
                accounts = earnings.collect(provider, datetime.now(timezone.utc))
            except (RuntimeError, ValueError, LookupError):
                accounts = (prior or {}).get('earnings')
                issues.append('财报本轮未更新，已有记录保留原取得时间')
        return Review(symbol=symbol, through=through, classification=identity, proxy=proxy,
                      methodology_url=FUNDS.get(proxy), returns=relative_returns(symbol,proxy,archived),
                      price_revisions={t:archived[t][1] for t in codes if t in archived}, costs=costs,
                      earnings=accounts, issues=issues).model_dump(mode='json')
    for target in list_followed():
        symbol = target.symbol
        try:
            update_on_change(VERSION+':'+symbol, lambda prior:build(symbol, prior), Review, 900,
                             lambda row:row['through'] == through.isoformat(), source_as_of=lambda _:datetime.now(timezone.utc))
        except (RuntimeError, ValueError, LookupError) as exc:
            logging.getLogger('uvicorn.error').warning('Company review %s (%s)',symbol,type(exc).__name__)


def latest(symbol, revision=None):
    try:
        revision, checked, row = committed_resource(VERSION+':'+symbol, Review, revision)
        return {**row, 'revision':revision, 'checked_at':checked.isoformat()}
    except ResourceNotFound:
        return {'symbol':symbol, 'revision':None}
