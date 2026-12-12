"""Dated public market observations. Each upstream keeps its own identity and clock."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from html.parser import HTMLParser
import json
import math
import re
from zoneinfo import ZoneInfo

import httpx
from pydantic import AwareDatetime, BaseModel, Field

from .market_context import ROOT
from .resource_store import resources_at, update_on_change
from .study import context_provider

PREFIX = 'public-finance/1.0:'
MARKET_TTL = 6 * 3600
MARKET_POLL = 3600
EAST = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
CFTC = 'https://publicreporting.cftc.gov/resource/gpe5-46if.json'
ICI = 'https://www.ici.org/research/stats/etf_flows'
NY = ZoneInfo('America/New_York')
CN = ZoneInfo('Asia/Shanghai')
SYMBOL = r'(?:[A-Z][A-Z0-9.-]{0,13}\.US|[0-9]{5}\.HK|[0-9]{6}\.(?:SH|SZ|BJ))'
CHINA = {
    'pmi': ('RPT_ECONOMY_PMI', '制造业 PMI', 'MAKE_INDEX', '指数点'),
    'cpi': ('RPT_ECONOMY_CPI', 'CPI 同比', 'NATIONAL_SAME', '%'),
    'ppi': ('RPT_ECONOMY_PPI', 'PPI 同比', 'BASE_SAME', '%'),
    'm2': ('RPT_ECONOMY_CURRENCY_SUPPLY', 'M2 同比', 'BASIC_CURRENCY_SAME', '%'),
    'retail': ('RPT_ECONOMY_TOTAL_RETAIL', '零售额同比', 'RETAIL_TOTAL_SAME', '%'),
    'gdp': ('RPT_ECONOMY_GDP', '累计 GDP 同比', 'SUM_SAME', '%'),
    'lpr': ('RPTA_WEB_RATE', '一年期 LPR', 'LPR1Y', '%'),
}


class Reading(BaseModel):
    label: str
    period: date
    value: float = Field(allow_inf_nan=False)
    unit: str
    previous: float | None = Field(default=None, allow_inf_nan=False)
    components: dict[str, float] = Field(default_factory=dict)
    observed_at: AwareDatetime | None = None


class DataSet(BaseModel):
    title: str
    url: str
    basis: str
    rows: list[Reading] = Field(default_factory=list, max_length=50)
    published_on: date | None = None


class SourceSnapshot(BaseModel):
    data: DataSet | None
    available_at: AwareDatetime
    status: str
    issue: str | None = None


def request(url, *, params=None, data=None, headers=None, limit=5_000_000):
    """Full public response or explicit failure. Never pass account credentials."""
    with httpx.stream('POST' if data is not None else 'GET', url, params=params, data=data,
                      headers={'User-Agent': 'MarketSignalResearch/1.0', **(headers or {})}, timeout=8) as res:
        res.raise_for_status()
        buf = bytearray()
        for block in res.iter_bytes(65536):
            if len(buf) + len(block) > limit:
                raise ValueError('response_size_limit')
            buf.extend(block)
    return bytes(buf)


def number(value):
    if value is None or isinstance(value, bool):
        raise ValueError('missing_number')
    n = float(str(value).replace(',', '').strip())
    if not math.isfinite(n):
        raise ValueError('invalid_number')
    return n


def optional_number(value):
    try:
        return number(value)
    except (TypeError, ValueError):
        return None


def source_issue(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return 'HTTP ' + str(exc.response.status_code)
    if isinstance(exc, httpx.TimeoutException):
        return '来源超时'
    reason=str(exc)
    if reason=='period_regressed':
        return '来源期次回退，保留已核验版本'
    if reason in ('longbridge_login_required','longbridge_permission'):
        return '行情授权待核验'
    if reason=='longbridge_rate_limit':
        return '行情限频'
    if reason=='longbridge_timeout':
        return '行情读取超时'
    return '来源暂缺或返回格式与口径不符'


def dated_data(load, now):
    raw=load().model_dump(mode='json')
    if not raw['rows'] or any(date.fromisoformat(r['period']) > now.astimezone(CN).date() for r in raw['rows']):
        raise ValueError('missing_or_future_period')
    if raw['published_on'] and date.fromisoformat(raw['published_on']) > now.astimezone(CN).date():
        raise ValueError('future_publication')
    if any(r['observed_at'] and datetime.fromisoformat(r['observed_at']) > now for r in raw['rows']):
        raise ValueError('future_observation')
    return raw


def dataset(key, load, ttl=MARKET_TTL, reviewed=None):
    def update(prior):
        now=datetime.now(timezone.utc)
        try:
            raw = dated_data(load,now)
            old=(prior or {}).get('data')
            if old:
                def clock(row):
                    return (row['period'], datetime.fromisoformat(row['observed_at']).timestamp() if row['observed_at'] else 0)
                previous={row['label']:clock(row) for row in old['rows']}
                if any(row['label'] in previous and clock(row)<previous[row['label']] for row in raw['rows']):
                    raise ValueError('period_regressed')
            status, issue = 'observed', None
        except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError, httpx.HTTPError) as exc:
            raw = (prior or {}).get('data')
            status = 'last_known' if raw else 'unavailable'
            issue = source_issue(exc)
            if reviewed:
                try:
                    saved = dated_data(reviewed,now)
                except (ValueError, KeyError, TypeError, IndexError, OSError):
                    saved = None
                    issue += ' · 核验存档暂缺'
                if saved and saved['published_on'] and saved['published_on'] <= str(now.astimezone(NY).date()):
                    if raw is None or min(r['period'] for r in saved['rows']) > max(r['period'] for r in raw['rows']):
                        raw, status = saved, 'reviewed'
                    elif prior and prior.get('status') == 'reviewed' and raw == saved:
                        status = 'reviewed'
        seen = prior['available_at'] if prior and prior['data'] == raw else datetime.now(timezone.utc)
        return SourceSnapshot(data=raw, available_at=seen, status=status, issue=issue).model_dump(mode='json')
    return update_on_change(PREFIX+key, update, SourceSnapshot, ttl, lambda _: True,
                            source_as_of=lambda v: datetime.fromisoformat(v['available_at']))


def east_rows(report, date_field, columns, *, count=2, condition=None, endpoint=EAST):
    params = {'reportName':report, 'columns':','.join(columns), 'sortColumns':date_field,
              'sortTypes':-1, 'pageNumber':1, 'pageSize':count, 'source':'WEB', 'client':'WEB'}
    if condition:
        params['filter'] = condition
    reply = json.loads(request(endpoint, params=params))
    if reply.get('success') is not True:
        raise ValueError('public_table_unavailable')
    return reply['result']['data']


def latest_pair(rows, day_column, value_column, label, unit):
    today = datetime.now(CN).date()
    values = {}
    for row in rows:
        day = date.fromisoformat(str(row[day_column])[:10])
        if day > today or row.get(value_column) is None:
            continue
        value = number(row[value_column])
        if day in values and values[day] != value:
            raise ValueError('conflicting_period')
        values[day] = value
    dates = sorted(values, reverse=True)
    if not dates:
        raise ValueError('empty_series')
    return Reading(label=label, period=dates[0], value=values[dates[0]], unit=unit,
                   previous=values[dates[1]] if len(dates)>1 else None)


def china_series(key):
    report, label, column, unit = CHINA[key]
    day = 'TRADE_DATE' if key == 'lpr' else 'REPORT_DATE'
    rows = east_rows(report, day, [day, column])
    return DataSet(title='中国 · '+label, url='https://data.eastmoney.com/cjsj/',
                   basis='日期为来源的统计期或利率日期；前值为上一可用期间。', rows=[latest_pair(rows, day, column, label, unit)])


def southbound():
    rows = east_rows('RPT_MUTUAL_DEAL_HISTORY', 'TRADE_DATE', ['TRADE_DATE','NET_DEAL_AMT'],
                     condition='(MUTUAL_TYPE="006")')
    return DataSet(title='南向通道', url='https://data.eastmoney.com/hsgt/index.html',
                   basis='沪深港通南向合计，按来源历史表的百万元口径。只能归属到通道。',
                   rows=[latest_pair(rows,'TRADE_DATE','NET_DEAL_AMT','南向净买入','百万元')])


def tff():
    fields = ['report_date_as_yyyy_mm_dd', 'cftc_contract_market_code', 'market_and_exchange_names',
              'asset_mgr_positions_long','asset_mgr_positions_short','lev_money_positions_long','lev_money_positions_short']
    rows = json.loads(request(CFTC, params={'cftc_contract_market_code':'13874A', '$select':','.join(fields),
                           '$order':'report_date_as_yyyy_mm_dd DESC', '$limit':2}))
    if not rows or any(row['cftc_contract_market_code'] != '13874A' for row in rows):
        raise ValueError('contract_mismatch')
    out = []
    for key, label in [('asset_mgr','资产管理机构'), ('lev_money','杠杆资金')]:
        pairs = [(number(r[key+'_positions_long']), number(r[key+'_positions_short'])) for r in rows]
        long, short = pairs[0]
        out.append(Reading(label=label, period=rows[0][fields[0]][:10], value=long-short, unit='份合约',
                           previous=pairs[1][0]-pairs[1][1] if len(pairs)>1 else None,
                           components={'多头':long, '空头':short}))
    return DataSet(title='标普 E-mini 期货 · 分类净持仓', url='https://publicreporting.cftc.gov/d/gpe5-46if',
                   basis='CFTC TFF 仅期货，合约 13874A。报告日通常为周二，持仓按交易者类别汇总。', rows=out)


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self.row, self.cell = [], None, None
        self.inside = False

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.tables.append([])
            self.inside = True
        elif self.inside and tag == 'tr':
            self.row = []
        elif self.row is not None and tag in ('td','th'):
            self.cell = []

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag):
        if tag in ('th','td') and self.cell is not None and self.row is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.tables[-1].append(self.row)
            self.row = None
        elif tag == 'table':
            self.inside = False


ETF_LABELS = {'Domestic':'美国股票 ETF', 'Bond':'债券 ETF', 'Total':'全部 ETF'}


def issuance(rows):
    return DataSet(title='美国 ETF 净发行', url=ICI, basis='ICI 估计的行业一级市场净发行，单位为百万美元。日期为统计期末，产品类别无法识别最终投资者。',
                   rows=rows)


def etf_issuance():
    html = request(ICI).decode('utf-8')
    parser = _Tables()
    parser.feed(html)
    if not re.search(r'millions of (?:US )?dollars',html,re.I):
        raise ValueError('unknown_issuance_unit')
    for table in parser.tables:
        header = next((r for r in table if len(r)>1 and re.fullmatch(r'\d{1,2}/\d{1,2}/\d{4}',r[1])), None)
        if not header:
            continue
        day = datetime.strptime(header[1],'%m/%d/%Y').date()
        rows = [Reading(label=ETF_LABELS[r[0]],period=day,value=number(r[1]),unit='百万美元') for r in table
                if len(r)>1 and r[0] in ETF_LABELS]
        if len({r.label for r in rows}) == len(ETF_LABELS):
            return issuance(rows)
    raise ValueError('unrecognized_issuance_table')


def reviewed_issuance():
    release = json.loads((ROOT/'config/ici_reviewed.json').read_text(encoding='utf-8'))
    data = issuance([Reading(label=ETF_LABELS[key], period=release['period_end'], unit='百万美元', value=value)
                     for key, value in release['millions_usd'].items()])
    data.published_on = date.fromisoformat(release['published_on'])
    return data


MARKET_SERIES = ('tff','etf','southbound',*CHINA)


def refresh_market():
    def collect(key):
        loaders = {'tff':tff, 'etf':etf_issuance, 'southbound':southbound}
        dataset(key, loaders.get(key, lambda:china_series(key)),
                reviewed=reviewed_issuance if key=='etf' else None)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(collect, MARKET_SERIES))


def market(as_of=None):
    now = as_of or datetime.now(timezone.utc)
    result = {}
    versions=resources_at([PREFIX+k for k in MARKET_SERIES],SourceSnapshot,now)
    for key in MARKET_SERIES:
        if PREFIX+key not in versions:
            continue
        rev,checked,value=versions[PREFIX+key]
        if datetime.fromisoformat(value['available_at']) <= now:
            result[key] = {**value,'revision':rev,'checked_at':checked.isoformat(),
                           'refresh_overdue':as_of is None and (now-checked).total_seconds()>MARKET_TTL+MARKET_POLL}
    return {'sources':result, 'expected':len(MARKET_SERIES)}


def experimental_inputs(now):
    """Only already committed observations with a defensible reporting horizon enter the new arm."""
    result={}
    for key,item in market(now)['sources'].items():
        data=item.get('data')
        if not data or item['status'] not in ('observed','reviewed'):
            continue
        document_date=data.get('published_on')
        if document_date and date.fromisoformat(document_date)>now.date():
            continue
        max_age={'tff':15,'etf':15,'southbound':7,'gdp':150}.get(key,75)
        rows=[r for r in data['rows'] if timedelta()<=now.date()-date.fromisoformat(r['period'])<=timedelta(days=max_age)]
        if rows:
            result['public.'+key]={'title':data['title'],'basis':data['basis'],'rows':rows,
                'published_on':document_date,'available_at':item['available_at'],'revision':item['revision'],
                'retrieval':item['status'],'url':data['url']}
    return result


def normalize_symbol(text):
    symbol = text.strip().upper()
    head,sep,tail=symbol.partition('.')
    if sep and head in ('US','HK','SH','SZ','BJ'):
        symbol=tail+'.'+head
    if re.fullmatch(r'[A-Z][A-Z0-9.-]{0,12}',symbol) and not symbol.endswith('.US'):
        symbol += '.US'
    if re.fullmatch(r'\d{1,5}\.HK',symbol):
        symbol = symbol[:-3].zfill(5)+'.HK'
    if not re.fullmatch(SYMBOL, symbol):
        raise ValueError('请输入美股代码，或带 .HK、.SH、.SZ、.BJ 后缀的代码')
    return symbol


def primary_quote(symbol):
    from .research_service import security_identity
    code, market = symbol.rsplit('.',1)
    wire = str(int(code))+'.HK' if market=='HK' else symbol
    provider = context_provider()
    rows = provider.quotes([wire])
    if len(rows)!=1 or rows[0]['symbol']!=wire:
        raise ValueError('quote_identity')
    try:
        currency = security_identity(wire,provider).get('currency') or '币种待核'
    except (LookupError, ValueError, OSError, RuntimeError):
        currency = '币种待核'
    readings = []
    for field, label in [(None,'常规时段'),('pre_market','盘前'),('post_market','盘后'),('overnight','夜盘')]:
        row = rows[0].get(field) if field else rows[0]
        if row and row['last_price'] and row['as_of']:
            stamp = datetime.fromisoformat(row['as_of'])
            zone = NY if market=='US' else CN
            readings.append(Reading(label=label, period=stamp.astimezone(zone).date(), value=row['last_price'],
                                    previous=row['prev_close'], unit=currency, observed_at=stamp))
    return DataSet(title='主行情',url='https://open.longbridge.com/docs/quote/pull/quote',
                   basis='各时段使用行情自己的更新时间。前值列为来源所报前收。',rows=readings)


def tencent_quote(symbol):
    code, market = symbol.rsplit('.',1)
    wire = market.lower()+code.replace('.','_')
    text = request('https://qt.gtimg.cn/q='+wire).decode('gbk')
    match = re.fullmatch(r'\s*v_'+re.escape(wire)+r'="([^"]*)";\s*',text)
    fields = match[1].split('~') if match else []
    returned = fields[2].upper() if len(fields)>2 else ''
    if market == 'US':
        returned = re.sub(r'\.(?:AM|N|OQ|O|PK|A|P)$','',returned).replace('_','.') if returned != code else returned
    if len(fields)<35 or returned != code:
        raise ValueError('quote_identity')
    raw = fields[30].replace('/','-')
    stamp = (datetime.strptime(raw,'%Y%m%d%H%M%S') if raw.isdigit() else datetime.fromisoformat(raw))
    stamp = stamp.replace(tzinfo=NY if market=='US' else CN)
    value = number(fields[3])
    if value<=0:
        raise ValueError('invalid_price')
    metrics={}
    for field,label in [(39,'市盈率 TTM（倍）'),({'US':51,'HK':58}.get(market,46),'市净率（倍）')]:
        metric=optional_number(fields[field]) if len(fields)>field else None
        if metric is not None:
            metrics[label]=metric
    currency_field={'US':35,'HK':75}.get(market,82)
    currency=fields[currency_field] if len(fields)>currency_field and re.fullmatch(r'[A-Z]{3}',fields[currency_field]) else '币种待核'
    return DataSet(title='腾讯公开报价',url='https://stockapp.finance.qq.com/',
                   basis='行情时间为来源时间，时段和实时权限未确认。前值为来源所报前收。',
                   rows=[Reading(label=symbol,period=stamp.date(),value=value,previous=optional_number(fields[4]),
                                 unit=currency,observed_at=stamp,components=metrics)])


@lru_cache(maxsize=256)
def east_secid(symbol):
    code, market = symbol.rsplit('.',1)
    if market!='US':
        return {'HK':'116','SH':'1','SZ':'0','BJ':'0'}[market]+'.'+code
    params={'input':code,'type':14,'count':12,'token':'D43BF722C8E33BDC906FB84D85E326E8'}
    hits=json.loads(request('https://searchapi.eastmoney.com/api/suggest/get',params=params))['QuotationCodeTable']['Data']
    for hit in hits or []:
        match = re.fullmatch(r'(105|106|107)\.(.+)',str(hit.get('QuoteID')))
        if match and match[2].replace('_','.') == code:
            return match[0]
    raise ValueError('unverified_market')


def east_history(symbol):
    secid = east_secid(symbol)
    now = datetime.now(NY if symbol.endswith('.US') else CN)
    params = {'secid':secid,'klt':101,'fqt':0,'fields1':'f1,f2,f3,f4,f5,f6',
              'fields2':'f51,f52,f53,f54,f55,f56,f57','end':(now.date()-timedelta(days=1)).strftime('%Y%m%d'),'lmt':2}
    row = json.loads(request('https://push2his.eastmoney.com/api/qt/stock/kline/get',params=params))['data']
    if not row or str(row.get('market'))+'.'+str(row.get('code')) != secid:
        raise ValueError('history_identity')
    bars=[{'date':fields[0],'close':fields[2]} for fields in (line.split(',') for line in row['klines'])]
    item=latest_pair(bars,'date','close',symbol,'来源原币')
    if item.value<=0:
        raise ValueError('invalid_close')
    return DataSet(title='东方财富历史日线',url='https://quote.eastmoney.com/',
                   basis='不复权，取当地今日以前的最近日线。前值为上一可用日收盘，日线源未标币种。', rows=[item])


def annual_ratios(symbol):
    code, market=symbol.rsplit('.',1)
    mainland=market in ('SH','SZ','BJ')
    identity=symbol
    if market=='US':
        exchange,code=east_secid(symbol).split('.',1)
        identity=code.replace('.','_')+'.'+{'105':'O','106':'N','107':'A'}[exchange]
    report={'US':'RPT_USF10_FN_GMAININDICATOR','HK':'RPT_HKF10_FN_MAININDICATOR'}.get(market,'RPT_F10_FINANCE_MAINFINADATA')
    period_field,annual=('REPORT_TYPE','年报') if mainland else ('DATE_TYPE_CODE','001')
    results=east_rows(report,'REPORT_DATE',['ALL'],endpoint='https://datacenter.eastmoney.com/securities/api/data/v1/get',
                      condition=f'(SECUCODE="{identity}")({period_field}="{annual}")')
    today=datetime.now(NY if market=='US' else CN).date().isoformat()
    if any(r.get('SECUCODE')!=identity or r.get(period_field)!=annual for r in results):
        raise ValueError('financial_identity')
    rows=sorted((r for r in results if r['REPORT_DATE'][:10]<=today and (r.get('NOTICE_DATE') or '')[:10]<=today),
                key=lambda r:r['REPORT_DATE'],reverse=True)
    if not rows or len({r['REPORT_DATE'][:10] for r in rows})!=len(rows):
        raise ValueError('financial_period')
    current=rows[0]
    end=date.fromisoformat(current['REPORT_DATE'][:10])
    prior=rows[1] if len(rows)>1 and 335<=(end-date.fromisoformat(rows[1]['REPORT_DATE'][:10])).days<=395 else {}
    fields=('TOTALOPERATEREVETZ','XSMLL','XSJLL','ZCFZL') if mainland else ('OPERATE_INCOME_YOY','GROSS_PROFIT_RATIO','NET_PROFIT_RATIO','DEBT_ASSET_RATIO')
    labels=('营业总收入同比' if mainland else '营业收入同比','毛利率','净利率','资产负债率')
    readings=[Reading(label=label,period=end,value=value,previous=optional_number(prior.get(key)),unit='%')
              for key,label in zip(fields,labels) if (value:=optional_number(current.get(key))) is not None]
    return DataSet(title='东方财富年报指标',url='https://data.eastmoney.com/',rows=readings,
                   published_on=(current.get('NOTICE_DATE') or '')[:10] or None,
                   basis='最新完整财年的报告期。前值取上一完整财年，采用当前披露版本，可与公告原文对照。')


def quote_sources(symbol):
    symbol=normalize_symbol(symbol)
    def collect(pair):
        name, read=pair
        return name,dataset(name+':'+symbol,lambda:read(symbol),300 if name!='daily' else 3600)
    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(collect,[('primary',primary_quote),('public',tencent_quote),('daily',east_history)]))


def shareholders(symbol):
    rows = context_provider().disclosed_shareholders(symbol)
    out = []
    for row in rows:
        if not row.get('shareholder_name') or row.get('percent_of_shares') in (None,'','-') or not row.get('report_date'):
            continue
        pct = number(row['percent_of_shares'])
        if not 0 <= pct <= 100:
            continue
        change = row.get('shares_changed')
        out.append(Reading(label=row['shareholder_name'],period=row['report_date'][:10],value=pct,unit='%',
                           components={'披露持股变化（股）':number(change)} if change not in (None,'','-') else {}))
    return DataSet(title='公开股东样本',url='https://www.sec.gov/edgar/search/',
                   basis='每行为该股东在来源记录中的报告日，可能含自然人。持股变化是两次披露的差，披露日及交易路径需另查原件。',rows=out)
