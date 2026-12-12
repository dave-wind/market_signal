"""Dated spot observations and explicit US-listed crypto proxies, using the shared store."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json

import httpx
from pydantic import AwareDatetime, BaseModel, Field
from typing import Annotated

from .price_windows import change
from .public_finance import number, request, source_issue
from .resource_store import ResourceNotFound, committed_resource, update_on_change

POLL_SECONDS = 300
MAX_AGE_SECONDS = 900
PREFIX = 'crypto-market/1.0:'
API = 'https://api.exchange.coinbase.com/products/'
ASSETS = {
    'BTC-USD': {'name': '比特币', 'proxy': 'IBIT.US', 'proxy_name': '比特币现货信托',
                'url': 'https://www.ishares.com/us/products/333011/ishares-bitcoin-trust-etf'},
    'ETH-USD': {'name': '以太坊', 'proxy': 'ETHA.US', 'proxy_name': '以太坊现货信托',
                'url': 'https://www.ishares.com/us/products/337614/ishares-ethereum-trust-etf'},
}
THEMES = {row['proxy']: row['name']+'板块' for row in ASSETS.values()}
BASIS = '现货按 UTC 自然日观察，20/63 日收益只用已完成日线；ETF 按美股常规收盘、20 个交易日相对 SPY 评级。'
GAPS = ['未接入链上活动、衍生品资金费率与 ETF 净申赎，成交量不能代替资金净流入。',
        'ETF 含费用、跟踪差异及休市跳空风险，现货报价与 ETF 收益不能直接互换。']


class DailySeries(BaseModel):
    symbol: str
    through: date
    generated_at: AwareDatetime
    closes: dict[date, Annotated[float, Field(gt=0, allow_inf_nan=False)]]
    duplicates: int = 0


class Quote(BaseModel):
    price: float = Field(gt=0, allow_inf_nan=False)
    as_of: AwareDatetime


class Observation(BaseModel):
    symbol: str
    generated_at: AwareDatetime
    quote: Quote | None
    history_revision: int | None
    status: str
    issues: list[str]


def daily_closes(rows, through):
    """Reject ambiguous/invalid completed bars, including weekends in the required window."""
    first = through - timedelta(days=63)
    closes, seen, duplicates = {}, {}, 0
    for row in rows:
        if not isinstance(row, list) or len(row) != 6:
            raise ValueError('invalid_candle')
        stamp = number(row[0])
        if stamp % 86400:
            raise ValueError('unaligned_utc_day')
        day = datetime.fromtimestamp(stamp, timezone.utc).date()
        if not first <= day <= through:
            continue  # The upstream can include a current, still-open daily bucket.
        low, high, opening, close, volume = map(number, row[1:])
        if not 0 < low <= min(opening, close) <= max(opening, close) <= high or volume < 0:
            raise ValueError('invalid_ohlc')
        values = (low, high, opening, close, volume)
        if day in seen:
            if seen[day] != values:
                raise ValueError('conflicting_daily_bar')
            duplicates += 1
        seen[day], closes[day] = values, close
    expected = {first + timedelta(days=i) for i in range(64)}
    if set(closes) != expected:
        raise ValueError('missing_daily_bar')
    return dict(sorted(closes.items())), duplicates


def refresh_history(symbol):
    through = datetime.now(timezone.utc).date() - timedelta(days=1)
    def update(prior):
        start = through - timedelta(days=63)
        rows = json.loads(request(API + symbol + '/candles', params={
            'granularity': 86400, 'start': str(start) + 'T00:00:00Z',
            'end': str(through + timedelta(days=1)) + 'T00:00:00Z'}))
        closes, duplicates = daily_closes(rows, through)
        result = DailySeries(symbol=symbol, through=through, generated_at=datetime.now(timezone.utc),
                             closes=closes, duplicates=duplicates).model_dump(mode='json')
        if prior and prior['through'] > str(through):
            raise ValueError('period_regressed')
        if prior and all(prior[k] == v for k, v in result.items() if k != 'generated_at'):
            return prior
        return result
    key = PREFIX + 'daily:' + symbol
    update_on_change(key, update, DailySeries, 21600, lambda old: old['through'] == str(through),
                     source_as_of=lambda row: datetime.fromisoformat(row['generated_at']))
    return committed_resource(key, DailySeries)


def refresh_asset(symbol):
    issues, history_revision = [], None
    try:
        history_revision = refresh_history(symbol)[0]
    except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError, httpx.HTTPError) as exc:
        issues.append('现货日线核验失败，保留原始日期。' + source_issue(exc))
        try:
            history_revision = committed_resource(PREFIX + 'daily:' + symbol, DailySeries)[0]
        except ResourceNotFound:
            pass
    def update(prior):
        gaps = list(issues)
        try:
            raw = json.loads(request(API + symbol + '/ticker'))
            quote = Quote(price=number(raw['price']), as_of=raw['time']).model_dump(mode='json')
            stamp = datetime.fromisoformat(quote['as_of'])
            if stamp > datetime.now(timezone.utc) or prior and prior['quote'] and stamp < datetime.fromisoformat(prior['quote']['as_of']):
                raise ValueError('quote_clock_regressed_or_future')
            status = 'observed'
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, httpx.HTTPError) as exc:
            quote = (prior or {}).get('quote')
            status = 'last_known' if quote else 'unavailable'
            gaps.append('现货报价暂缓。' + source_issue(exc))
        result = Observation(symbol=symbol, generated_at=datetime.now(timezone.utc), quote=quote,
                             history_revision=history_revision, status=status, issues=gaps).model_dump(mode='json')
        if prior and all(prior[k] == v for k, v in result.items() if k != 'generated_at'):
            return prior
        return result
    return update_on_change(PREFIX + symbol, update, Observation, POLL_SECONDS,
        lambda old: old['history_revision'] == history_revision and old['issues'] == issues,
        source_as_of=lambda row: datetime.fromisoformat(row['generated_at']))


def refresh_all():
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='crypto-spot') as pool:
        return list(pool.map(refresh_asset, ASSETS))


def board():
    """Read only. Pages and analysis use exact stored source revisions and original clocks."""
    now = datetime.now(timezone.utc)
    assets = []
    for symbol, identity in ASSETS.items():
        row = {'symbol': symbol, **identity, 'proxy_kind': 'unlevered_spot_trust', 'quote': None, 'history': None,
               'status': 'unavailable', 'stale': True, 'issues': []}
        try:
            revision, _, value = committed_resource(PREFIX + symbol, Observation)
            row.update(value, revision_id=revision)
            quote = value['quote']
            row['stale'] = value['status'] != 'observed' or not quote or not (
                0 <= (now - datetime.fromisoformat(quote['as_of'])).total_seconds() <= MAX_AGE_SECONDS)
            if value['history_revision']:
                _, _, saved = committed_resource(PREFIX + 'daily:' + symbol, DailySeries, value['history_revision'])
                closes = DailySeries.model_validate(saved).closes
                through = date.fromisoformat(saved['through'])
                row['history'] = {'revision_id': value['history_revision'], 'through': saved['through'],
                    'generated_at': saved['generated_at'], 'close': closes[through],
                    'return_20cd': round(change(closes, through - timedelta(days=20), through), 3),
                    'return_63cd': round(change(closes, through - timedelta(days=63), through), 3),
                    'stale': through != now.date() - timedelta(days=1)}
                if quote and not row['history']['stale'] and datetime.fromisoformat(quote['as_of']).date() > through:
                    row['change_from_utc_close_pct'] = 100 * (quote['price'] / closes[through] - 1)
        except ResourceNotFound:
            row['issues'].append('现货资料尚未采集。')
        assets.append(row)
    return {'assets': assets, 'basis': BASIS, 'gaps': GAPS, 'poll_seconds': POLL_SECONDS,
            'source': 'Coinbase Exchange 公开现货行情', 'source_url': 'https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles'}
