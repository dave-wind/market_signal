"""Fixed public information routes for a server without a local Longbridge terminal."""
from datetime import date
from html import unescape
import re
from urllib.parse import urlencode

from . import longbridge_gateway as gateway
from .context_provider import ProviderError, _rows, _timestamp


def enabled():
    return gateway.transport()=='sdk_hmac'


def _symbol(value):
    if not isinstance(value,str) or not re.fullmatch(r'\.?[A-Z0-9][A-Z0-9.\-]{0,17}\.(?:US|HK|SH|SZ|SG)',value):
        raise ProviderError('invalid_market_symbol')
    return value


def _get(path,query,lang='zh-CN'):
    """Internal allowlist. Nothing supplied by the caller is used as a URL or a method."""
    if path not in ('/v1/quote/comp-overview','/v1/quote/financial-consensus-detail',
                    '/v1/quote/valuation','/v1/quote/financial-reports','/v1/quote/shareholders',
                    '/v1/quote/filings','/v1/quote/finance_calendar','/v1/search/news',
                    '/v1/quote/institution-rating-latest') and not any(
            re.fullmatch(pattern,path) for pattern in (
                r'/v1/content/\.?[A-Z0-9][A-Z0-9.\-]{0,17}\.(US|HK|SH|SZ|SG)/news',
                r'/v1/content/news/[0-9]{1,24}',r'/v2/quote/macrodata/[0-9]{8}')):
        raise ProviderError('unsupported_public_read')
    keys=gateway._source()
    if not keys:raise ProviderError('market_credentials_required')
    suffix='?'+urlencode(query,doseq=True) if query else ''
    try:
        with gateway._LOCK:
            _,http=gateway._contexts(keys)
            value=http.request('GET',path+suffix,headers={'Accept-Language':lang})
    except Exception:
        raise ProviderError('longbridge_public_api_unavailable') from None
    if not isinstance(value,dict) or value.get('_truncated'):raise ProviderError('invalid_longbridge_response')
    return value


def company(symbol):
    row=_get('/v1/quote/comp-overview',{'symbol':_symbol(symbol)})
    if row.get('ticker') and row['ticker']!=symbol.rsplit('.',1)[0]:
        raise ProviderError('company_symbol_mismatch')
    return row


def consensus(symbol):
    return _get('/v1/quote/financial-consensus-detail',{'symbol':_symbol(symbol)})


def industry_name(symbol):
    row=_get('/v1/quote/institution-rating-latest',{'symbol':_symbol(symbol)})
    value=row.get('industry_name')
    if not isinstance(value,str) or not value.strip():return None
    return {'Semiconductors':'半导体厂商','Automobile Manufacturers':'汽车制造商'}.get(value.strip(),value.strip())


def financials(symbol):
    data=_get('/v1/quote/financial-reports',{'symbol':_symbol(symbol),'kind':'ALL','report':'qf'})
    # The provider can return an empty symbol even on a successful single-ticker request.
    # Preserve the source field and make its weaker identity evidence explicit.
    statements=data.get('list')
    if (data.get('symbol') not in (None,'',symbol) or data.get('report')!='qf' or not isinstance(statements,dict)
            or not any(name in statements for name in ('BS','CF','IS'))):
        raise ProviderError('invalid_quarterly_report')
    return {**data,'requested_symbol':symbol,
            'identity_basis':'provider_echo' if data.get('symbol') else 'request_only'}


def valuation(symbol):
    return _get('/v1/quote/valuation',{'symbol':_symbol(symbol),'indicator':'pe','range':'1'})


def shareholders(symbol):
    data=_get('/v1/quote/shareholders',{'symbol':_symbol(symbol),'sort':'owned','count':12})
    return _rows(data.get('shareholder_list'))[:12]


def filings(symbol):
    data=_get('/v1/quote/filings',{'symbol':_symbol(symbol)})
    return [{**r,'publish_at':_timestamp(r.get('publish_at'))} for r in _rows(data.get('items'))[:12]
            if _timestamp(r.get('publish_at'))]


def news(symbol,count):
    return _rows(_get('/v1/content/'+_symbol(symbol)+'/news',{}).get('items'))[:count]


def news_detail(identity):
    if not re.fullmatch('[0-9]{1,24}',str(identity)):raise ProviderError('invalid_news_id')
    return _get('/v1/content/news/'+str(identity),{}).get('item')


def _clean(s):
    return re.sub(r'\s+',' ',re.sub('<[^>]+>','',unescape(str(s or '')))).strip()


def search(term):
    if not isinstance(term,str) or not 1<=len(term.strip())<=100:
        raise ProviderError('invalid_search_term')
    results=_rows(_get('/v1/search/news',{'k':term}).get('news_list'))
    rows=[]
    for item in results[:20]:
        identity=str(item.get('id') or '')
        title=_clean(item.get('title_zh') or item.get('title'))
        when=_timestamp(item.get('publish_at_timestamp'))
        if not re.fullmatch(r'[0-9]{1,24}',identity) or not title or not when:continue
        rows.append(dict(id=identity,title=title[:400],time=when,
                         excerpt=_clean(item.get('description_zh') or item.get('description'))[:80],
                         source_name=_clean(item.get('source_name_zh') or item.get('source_name')),
                         url='https://longbridge.com/news/'+identity+'.md'))
    if results and not rows:raise ProviderError('invalid_search_response')
    return rows


def macro_history(code,start,end):
    if not re.fullmatch(r'[0-9]{8}',code):raise ProviderError('invalid_macro_code')
    result=_get('/v2/quote/macrodata/'+code,dict(start_date=str(start),end_date=str(end),
                                            limit=100,offset=0,sort='desc'),'en')
    raw=result.get('indicator')
    if not isinstance(raw,dict) or str(raw.get('indicator_id'))!=code:raise ProviderError('macro_identity_mismatch')
    rows=_rows(raw.get('indicator_data'))
    try:total=int(result.get('total') or len(rows))
    except (ValueError,TypeError):raise ProviderError('invalid_macro_count') from None
    if total>len(rows):raise ProviderError('incomplete_macro_history')
    points=[]
    for row in rows:
        ts=_timestamp(row.get('published_time'))
        if not ts:raise ProviderError('macro_timestamp_missing_timezone')
        points.append(dict(period=row.get('observation_date'),release_at=ts,actual_value=row.get('actual_data'),
                           previous_value=row.get('previous_data'),forecast_value=row.get('estimated_data'),
                           unit=raw.get('unit'),unit_prefix=raw.get('numeral')))
    return dict(count=len(points),page=1,limit=100,has_more=False,
                info=dict(indicator_code=code,country=raw.get('market'),name=raw.get('indicator_name')),data=points)


def calendar(kind,start,end,symbols=()):
    try:return _calendar(kind,start,end,symbols)
    except (ValueError,KeyError,TypeError,AttributeError):
        raise ProviderError('invalid_calendar_response') from None


def _calendar(kind,start,end,symbols):
    """Complete each date before moving the window. Never discard a truncated last date."""
    if kind not in ('dividend','split','macrodata') or end<start or len(symbols)>10:
        raise ProviderError('invalid_calendar_query')
    if kind!='macrodata' and not symbols:raise ProviderError('missing_calendar_symbols')
    base={'types[]':kind,'markets[]':'US','count':100}
    if symbols:base['symbols[]']=[_symbol(s) for s in symbols]
    lang='zh-CN' if kind=='macrodata' else 'en'
    cursor=start
    groups=[]
    budget=24
    while cursor<=end:
        if budget<=0:raise ProviderError('incomplete_calendar')
        budget-=1
        page=_get('/v1/quote/finance_calendar',dict(base,date=str(cursor),date_end=str(end)),lang)
        for group in _rows(page.get('list')):
            day=date.fromisoformat(group['date'])
            if not cursor<=day<=end:continue
            rows=list(_rows(group.get('infos')))
            total=int(group.get('count') or len(rows))
            while len(rows)<total:
                if not rows or not budget:raise ProviderError('incomplete_calendar')
                budget-=1
                more=_get('/v1/quote/finance_calendar',dict(base,date=str(day),date_end=str(day),offset=len(rows)),lang)
                extra=[r for g in _rows(more.get('list')) if g.get('date')==str(day) for r in _rows(g.get('infos'))]
                seen={str(r.get('id')) for r in rows}
                if not extra or any(str(r.get('id')) in seen for r in extra):raise ProviderError('calendar_cursor_conflict')
                rows.extend(extra)
            if total==len(rows)==100 and group.get('count') in (None,0,'0'):
                raise ProviderError('calendar_unknown_total')
            selected=[r for r in rows if r.get('type')==kind and r.get('market')=='US'
                      and (r.get('star') in (2,3) if kind=='macrodata' else r.get('symbol') in symbols)]
            if selected:groups.append(dict(date=str(day),count=len(selected),infos=selected))
        if not page.get('next_date'):break
        nxt=date.fromisoformat(page['next_date'])
        if nxt<=cursor:raise ProviderError('calendar_cursor_conflict')
        cursor=nxt
    return {'list':groups,'next_date':None}
