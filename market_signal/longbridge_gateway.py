"""Server-side Longbridge market gateway. No client-supplied methods, URLs or trading credentials."""
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
import getpass
import json
import os
from pathlib import Path
import sys
from threading import RLock
from urllib.parse import urlencode

from .context_provider import ProviderError

LOCAL=Path(__file__).resolve().parents[1]/'config/longbridge.local.json'
KEYS=('LONGBRIDGE_APP_KEY','LONGBRIDGE_APP_SECRET','LONGBRIDGE_ACCESS_TOKEN')
HOST='https://openapi.longbridge.com'
_LOCK=RLock()
_CHANNELS={'auto','sdk','terminal_api'}
_ESTABLISHED={'quote.quote','quote.static_info','quote.market_temperature','quote.capital_distribution',
    'quote.capital_flow','quote.calc_indexes','quote.depth','quote.trades','quote.candlesticks',
    'quote.history_candlesticks_by_date','quote.option_chain_expiry_date_list','quote.option_chain_info_by_date',
    'quote.option_quote','quote.trading_days','quote.history_market_temperature'}
DAILY='/quote/option-volume-stats/daily'
BARS='/quote/history-candlesticks'


def _source():
    mode=os.getenv('MARKET_SIGNAL_QUOTE_TRANSPORT','auto')
    if mode not in _CHANNELS:raise ProviderError('invalid_quote_transport')
    if mode=='terminal_api':return None
    values=tuple(os.getenv(key,'').strip() for key in KEYS)
    if any(values):
        if not all(values):raise ProviderError('incomplete_market_credentials')
        return values
    if LOCAL.exists():
        try:
            from .feishu_push import protect
            data=json.loads(LOCAL.read_text(encoding='utf8'))
            if not all(isinstance(data[k],str) and data[k].startswith('dpapi:') for k in KEYS):
                raise ValueError()
            values=tuple(protect(data[k],decrypt=True) for k in KEYS)
            if not all(values):raise ValueError()
            return values
        except (KeyError,ValueError,OSError,AttributeError,TypeError):
            raise ProviderError('unreadable_market_credentials') from None
    if mode=='sdk':raise ProviderError('market_credentials_required')
    return None


def transport():
    return 'sdk_hmac' if _source() else 'terminal_api'


def status():
    try:channel=transport()
    except ProviderError:channel='blocked_configuration'
    return dict(transport=channel,requires_codex=False,requires_mcp=False,
                quote_sdk_configured=channel=='sdk_hmac',paper_authorization='unverified',
                broker_trade_enabled=False,account_queries_enabled=False,
                quote_api='Longbridge OpenAPI',data_contract='market-evidence/1.0',
                channels=['quote','capital_distribution','option_volume_daily','calc_indexes',
                          'trades','depth','option_chain','option_quote'],
                quote_only=True)


def configure():
    """Local interactive entry. Never put these values in command arguments or a browser."""
    if os.name!='nt' or not sys.stdin.isatty():
        raise ValueError('请在 Windows 本机交互终端中执行，服务器请配置三个环境变量')
    from .feishu_push import protect
    values=tuple(getpass.getpass(label+'（仅行情，输入不显示） ').strip()
                 for label in ('App Key','App Secret','Access Token'))
    if not all(values):raise ValueError('凭据不完整，没有更改配置')
    try:
        client,_=_contexts(values)
        if not any(r.symbol=='SPY.US' and r.last_done>0 for r in client.quote(['SPY.US'])):raise ValueError()
    except Exception:
        raise ValueError('未通过只读行情验证，原配置已保留。请核对三项授权和网络。') from None
    data={k:protect(v) for k,v in zip(KEYS,values)}
    tmp=LOCAL.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data),encoding='utf8')
    tmp.replace(LOCAL)
    print('已验证 SPY 行情并保存本用户加密配置。未校验模拟账户或开启交易。')


@lru_cache(maxsize=1)
def _contexts(values):
    from longbridge import openapi as lb
    cfg=lb.Config.from_apikey(*values,http_url=HOST,quote_ws_url='wss://openapi-quote.longbridge.com/v2',
            language=lb.Language.ZH_CN,enable_overnight=True,enable_print_quote_packages=False,
            quote_transport=lb.QuoteTransport.Http)
    return lb.QuoteContext(cfg),lb.HttpClient.from_apikey(*values,http_url=HOST)


def _plain(v):
    if isinstance(v,datetime):
        if v.utcoffset() is None:raise ProviderError('undated_provider_time')
        return v.isoformat()
    if isinstance(v,date):return v.isoformat()
    if isinstance(v,Decimal):return str(v)
    if v is None or isinstance(v,(str,int,float,bool)):return v
    if isinstance(v,dict):return {k:_plain(x) for k,x in v.items()}
    if isinstance(v,(list,tuple)):return [_plain(x) for x in v]
    # PyO3 enums have dotted labels. Only data objects returned by the allowlisted quote methods reach here.
    name=type(v).__name__
    label=str(v)
    if label.startswith(name+'.'):return label[len(name)+1:]
    attrs={k:getattr(v,k) for k in dir(type(v)) if not k.startswith('_') and not callable(getattr(type(v),k,None))}
    if not attrs:raise ProviderError('unsupported_provider_response')
    return {k:_plain(x) for k,x in attrs.items()}


def _sdk(values,method,p):
    from longbridge import openapi as lb
    ctx,http=_contexts(values)
    if method=='api.post' and p['path']==BARS:
        return http.request('POST','/v1'+BARS,body=p['body'])
    if method=='api.get' and p['path']==DAILY:
        return http.request('GET','/v1'+DAILY+'?'+urlencode(p['query']))
    sym=p.get('symbol')
    if method=='quote.quote':return ctx.quote(p['symbols'])
    if method=='quote.static_info':return ctx.static_info(p['symbols'])
    if method=='quote.market_temperature':return ctx.market_temperature(getattr(lb.Market,p['market']))
    if method=='quote.depth':return ctx.depth(sym)
    if method=='quote.trades':return ctx.trades(sym,p['count'])
    if method=='quote.capital_distribution':return ctx.capital_distribution(sym)
    if method=='quote.capital_flow':return ctx.capital_flow(sym)
    if method=='quote.calc_indexes':
        keys={'pe':lb.CalcIndex.PeTtmRatio,'pb':lb.CalcIndex.PbRatio,
              'turnover_rate':lb.CalcIndex.TurnoverRate,'volume_ratio':lb.CalcIndex.VolumeRatio}
        return ctx.calc_indexes(p['symbols'],[keys[k] for k in p['indexes']])
    if method=='quote.option_quote':return ctx.option_quote(p['symbols'])
    if method=='quote.option_chain_expiry_date_list':return ctx.option_chain_expiry_date_list(sym)
    if method=='quote.option_chain_info_by_date':return ctx.option_chain_info_by_date(sym,date.fromisoformat(p['expiry_date']))
    if method in ('quote.candlesticks','quote.history_candlesticks_by_date'):
        period={'day':lb.Period.Day,'1m':lb.Period.Min_1,'15m':lb.Period.Min_15}[p['period']]
        adjust={'none':lb.AdjustType.NoAdjust,'forward':lb.AdjustType.ForwardAdjust}[p['adjust']]
        sessions={'intraday':lb.TradeSessions.Intraday,'all':lb.TradeSessions.All}[p.get('session','intraday')]
        if method=='quote.candlesticks':return ctx.candlesticks(sym,period,p['count'],adjust,sessions)
        return ctx.history_candlesticks_by_date(sym,period,adjust,date.fromisoformat(p['start']),date.fromisoformat(p['end']),sessions)
    if method=='quote.trading_days':return ctx.trading_days(getattr(lb.Market,p['market']),date.fromisoformat(p['start']),date.fromisoformat(p['end']))
    if method=='quote.history_market_temperature':return ctx.history_market_temperature(getattr(lb.Market,p['market']),date.fromisoformat(p['start']),date.fromisoformat(p['end']))
    raise ProviderError('unsupported_quote_method')


def dispatch(method,params,local):
    """Official SDK signs and sends HTTP. The optional local transport uses the native quote API."""
    if not (method in _ESTABLISHED or (method=='api.post' and params.get('path')==BARS)
            or (method=='api.get' and params.get('path')==DAILY)):
        raise ProviderError('unsupported_quote_method')
    values=_source()
    if not values:return local()
    try:
        with _LOCK:return _plain(_sdk(values,method,params))
    except ProviderError:raise
    except Exception as exc:
        # The SDK exception can contain request details. Only a stable reason leaves this layer.
        reason=str(exc).lower()
        if any(k in reason for k in ('no quote access','301604','not entitled','permission')):
            raise ProviderError('longbridge_permission') from None
        if any(k in reason for k in ('invalid token','access token','unauthorized','authentication')):
            raise ProviderError('market_auth_failed') from None
        raise ProviderError('longbridge_sdk_unavailable') from None
