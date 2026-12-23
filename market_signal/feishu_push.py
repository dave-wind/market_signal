"""Feishu custom-bot card delivery. No endpoint, secret or signed payload is persisted in reports."""
import base64
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import hmac
import json
import logging
import os
import re
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import AwareDatetime, Field, SecretStr

from .evidence_contract import Contract
from .feishu_app import App
from .market_context import ROOT,NY
from .resource_store import ResourceNotFound,ResourceUnavailable,committed_resource,read_resource
from .sector_news import LABELS, source_link

BJ=ZoneInfo('Asia/Shanghai')
PREFIX='feishu-delivery/1.0:'
MAX_BYTES=19500
MAX_AGE=timedelta(minutes=60)
PHASE={'regular':'盘中','pre_market':'盘前','last_regular_close':'常规收盘'}
MARK={'利好':'↑','利空':'↓','分歧':'⇅','中性':'—','待核实':'…'}
COLORS={'pre':'blue','mid':'turquoise','late':'orange','close':'indigo','weekly':'purple','alert':'red','manual':'blue'}


class _HideWebhook(logging.Filter):
    def filter(self,record):
        return '/open-apis/bot/v2/hook/' not in record.getMessage()


logging.getLogger('httpx').addFilter(_HideWebhook())


class Bot(Contract):
    webhook_url:SecretStr=SecretStr('')
    signing_secret:SecretStr=SecretStr('')
    keyword:str=Field(default='美股研判',max_length=24)
    app:App|None=Field(default=None,exclude=True,repr=False)
    dave_enabled:bool=Field(default=False,strict=True)
    dave_gpt:bool=Field(default=False,strict=True)
    news_review_push:bool=Field(default=False,strict=True)

    def ready(self):
        return bool(re.fullmatch(r'https://open[.]feishu[.]cn/open-apis/bot/v2/hook/[A-Za-z0-9_-]{16,128}',
                                 self.webhook_url.get_secret_value()))


def protect(value, *, decrypt=False):
    """Per-user Windows DPAPI for this PC. Environment values are also supported."""
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_=[('size',wintypes.DWORD),('ptr',ctypes.POINTER(ctypes.c_ubyte))]
    data=base64.b64decode(value[6:],validate=True) if decrypt else value.encode('utf8')
    buffer=ctypes.create_string_buffer(data)
    src=Blob(len(data),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_ubyte)))
    out=Blob()
    crypt=ctypes.windll.crypt32
    fn=crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not fn(ctypes.byref(src),None,None,None,None,1,ctypes.byref(out)):
        raise ValueError('无法使用当前 Windows 用户读取飞书配置')
    try:
        result=ctypes.string_at(out.ptr,out.size)
        return result.decode('utf8') if decrypt else 'dpapi:'+base64.b64encode(result).decode('ascii')
    finally:ctypes.windll.kernel32.LocalFree(out.ptr)


def local_bot():
    path=ROOT/'config/feishu.local.json'
    try:
        cfg=json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
        if not isinstance(cfg,dict) or 'app' in cfg:return Bot(),'invalid'
        # Never pair an environment override with a different file's group.
        fields={k:cfg.pop(k,None) for k in ('app_id','app_secret','chat_id')}
        if os.getenv('MARKET_SIGNAL_FEISHU_WEBHOOK'):
            cfg['webhook_url']=os.environ['MARKET_SIGNAL_FEISHU_WEBHOOK'].strip()
            cfg['signing_secret']=os.getenv('MARKET_SIGNAL_FEISHU_SECRET','').strip()
        else:
            cfg['app']=App.from_local(fields)
        for k in ('webhook_url','signing_secret'):
            if isinstance(cfg.get(k),str) and cfg[k].startswith('dpapi:'):
                cfg[k]=protect(cfg[k],decrypt=True)
        bot=Bot.model_validate(cfg)
        if bot.webhook_url.get_secret_value() and not bot.ready():return Bot(),'invalid'
        return bot,'ready' if bot.ready() else 'unconfigured'
    except (ValueError,TypeError,OSError,AttributeError):
        return Bot(),'invalid'


def text(value):
    # Neutralize markdown links, tags and mentions originating in titles or model responses.
    value=re.sub(r'(?i)(?:https?://|www\.)\S+','〔链接已省略〕',str(value))
    return re.sub(r'\s+',' ',value.translate(str.maketrans({'<':'＜','>':'＞','[':'［',']':'］','*':'＊',
        '`':'｀','@':'＠','_':'＿','\\':'／','|':'｜','~':'～'}))).strip()


def pct(x):
    return '缺数' if x is None else f'{x:+.2f}%'


def card(report,revision,keyword='美股研判',*,makeup_for=None):
    from .briefing_ratings import sections
    s=report.snapshot
    a=report.analysis
    local=report.created_at.astimezone(BJ)
    subject=text(keyword) or '美股研判'
    label=LABELS[s.period] if s.period!='alert' or a.urgent else '事件观察'
    if s.period=='manual':label='大盘与板块'
    if makeup_for:label='盘中补报'
    title=f'{subject}｜{label}　{local:%m/%d %H:%M}'
    elements=sections(s)
    if makeup_for:
        timing=(f'北京 {makeup_for.astimezone(BJ):%m/%d %H:%M} 场次补报 · '
                f'本次使用 {s.cutoff.astimezone(BJ):%m/%d %H:%M:%S} 实际采集的资料。')
        elements.insert(0,dict(tag='div',text=dict(tag='plain_text',content=timing)))
    def block(content):
        elements.append({'tag':'div','text':{'tag':'lark_md','content':content}})
    def rule():elements.append({'tag':'hr'})
    def note(content):
        elements.append({'tag':'note','elements':[{'tag':'plain_text','content':content}]})
    spy,qqq,vix=(s.benchmark[k] for k in ('SPY','QQQ','VIX'))
    vix_text=f"VIX {vix['last']:.2f}" if vix.get('last') is not None else ''
    risk=s.macro.get('current_risk') or {}
    if not vix_text and risk.get('session')==str(s.price_day) and risk.get('vix_change_points') is not None and s.session=='last_regular_close':
        vix_text=f"VIX {risk['vix_change_points']:+.2f} 点"
    strip='　'.join(x for x in (f"SPY {pct(spy['pct'])}",f"QQQ {pct(qqq['pct'])}",vix_text) if x)
    block(f'**大盘 · {a.bias}**\n{text(a.summary)}\n**{strip}**')
    valid=sorted((row['pct'],name.removesuffix('.US')) for name,row in s.industries.items() if row['pct'] is not None)
    when=f'{s.price_day} {PHASE.get(s.session,"行情")} · 纽约'
    if s.session!='last_regular_close' and spy.get('observed_at'):
        when+=datetime.fromisoformat(spy['observed_at']).astimezone(NY).strftime(' %H:%M')
    note(f'{when}　行业覆盖 {len(valid)}/{len(s.industries)}')
    activity=s.spy_activity or {}
    diagnostics=[]
    capital=(activity.get('capital') or {}).get('net_to_classified_pct')
    options=activity.get('options') or {}
    if capital is not None:diagnostics.append(f'分类净额占比 {capital:+.2f}%')
    if options.get('volume_pc') is not None:
        diagnostics.append('认沽/认购成交比 '+format(options['volume_pc'],'.2f'))
    if diagnostics:note('SPY　'+' · '.join(diagnostics))
    if len(valid)>=4:
        def listing(rows):return '　'.join(f'{key} {pct(v)}' for v,key in rows)
        block('较强　'+listing(valid[::-1][:2])+'\n较弱　'+listing(valid[:2]))
    lead=next((r for r in s.reports if r['id']==a.lead_id),None)
    # Some search snippets start in the middle of a sentence. Never present those as full headlines.
    if lead and re.match(r'^(?:[，,。；;、]|[+\-]?\d+(?:\.\d+)?[%％][，,])',lead['title']):
        referenced={i for row in a.views for i in row.news_ids}
        lead=next((r for r in s.reports if r['id'] in referenced and r.get('url') and len(r['title'])>=12
                   and re.search('美国|美股|美联储',r['title']) and not re.match(r'^[\d，,。]',r['title'])),None)
    if lead:
        rule()
        stamp=datetime.fromisoformat(lead['published_at']).astimezone(BJ)
        headline=text(lead['title'])[:78]
        link=source_link(lead.get('url'))
        if link:headline='['+headline+']('+link+')'
        block('**焦点消息**　'+headline)
        note(f"{text(lead['source'])} · {stamp:%m/%d %H:%M} 北京 · 标题线索待核实")
    rule()
    block('**板块研判**　涨跌为 ETF 或样本表现')
    order={v.topic:v for v in a.views}
    for k,v in order.items():
        t=s.topics[k]
        names=' / '.join(x.removesuffix('.US') for x in v.affected)
        move=pct(t['price']['pct'])
        summary=f"**{MARK[v.bias]} {text(t['name'])} · {v.bias}**　{move}"
        if names:summary+='　关注 '+names
        block(summary+'\n'+text(v.reason))
        if k=='agriculture' and hasattr(v,'directions'):
            ag=t['agri']
            def item(symbol,label,ag=ag):
                value=ag['markets'].get(symbol,{}).get('change_pct')
                return label+' '+pct(value)
            note('农产品期货基金　'+' · '.join(item(sym,name) for sym,name in [
                ('DBA.US','综合'),('CORN.US','玉米'),('SOYB.US','大豆'),('WEAT.US','小麦')]))
            block('**天气和供需会影响谁**　'+text(v.transmission)+'\n什么情况会改变判断　'+text(v.falsifier))
            note('20 日研判　'+' · '.join(label+' '+v.directions[code] for code,label in [
                ('MOO.US','MOO 相对 SPY'),('DBA.US','综合'),('CORN.US','玉米'),('SOYB.US','大豆'),('WEAT.US','小麦')]))
            labels={'outlook':'NOAA 展望','drought':'美国干旱监测','crop':'USDA 长势','wasde':'USDA 供需'}
            if v.evidence_ids:
                note('农业依据　'+' · '.join(labels[i]+' '+ag['evidence'][i]['source_date'][:7 if i=='wasde' else 10]
                                         for i in v.evidence_ids))
    rule()
    block('**风险**　'+text(a.risk)+'\n**下一步**　'+text(a.watch))
    future=[r for r in s.upcoming if datetime.fromisoformat(r['at'])>report.created_at]
    if future:
        event=next((r for r in future if re.search('非农|核心 CPI|利率决定|零售销售 月环比|失业率|核心 PCE',r['name'])),future[0])
        stamp=datetime.fromisoformat(event['at']).astimezone(BJ)
        block(f"**日历**　{stamp:%m/%d %H:%M} 北京　{text(event['name'])}")
    if s.gaps:note('还缺哪些资料　'+' · '.join(text(g) for g in s.gaps)[:150])
    note(f'资料截至 {s.cutoff.astimezone(BJ):%m/%d %H:%M} 北京 · 长桥行情与资讯 / 宏观存档 · {text(report.model)} · #{revision}')
    note('方向为模型判断，不代表收益保证。仅供研究。')
    payload=dict(msg_type='interactive',card={'config':{'wide_screen_mode':True},
        'header':{'template':COLORS[s.period],'title':{'tag':'plain_text','content':title}},'elements':elements})
    # Leave room for signing. Keep all counts and the highest-impact changes first.
    charts=[item for item in elements if item['tag']=='chart']
    while charts and len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())>MAX_BYTES-240:
        elements.remove(charts.pop())
    tables=[item for item in elements if item['tag']=='table']
    if tables:
        removed=0
        while len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())>MAX_BYTES-240:
            table=max(tables,key=lambda item:len(item['rows']))
            if len(table['rows'])<=1:break
            table['rows'].pop()
            table['page_size']=min(table['page_size'],len(table['rows']))
            removed+=1
        if removed:note(f'受卡片大小限制，另有 {removed} 行未展开，完整评级见原简报快照。')
    return payload


def signed(payload,secret,now):
    if not secret:return payload
    timestamp=str(int(now.timestamp()))
    key=(timestamp+'\n'+secret).encode('utf8')
    sign=base64.b64encode(hmac.new(key,b'',sha256).digest()).decode('ascii')
    return dict(payload,timestamp=timestamp,sign=sign)


def transmit(bot,payload,now):
    """Only retry definitely unaccepted requests. Unknown transport outcomes require inspection."""
    if not bot.ready():return 'blocked','not_configured'
    body=json.dumps(signed(payload,bot.signing_secret.get_secret_value(),now),
                    ensure_ascii=False,separators=(',',':')).encode('utf8')
    if len(body)>MAX_BYTES:return 'blocked','payload_too_large'
    try:
        with httpx.Client(timeout=10,follow_redirects=False,trust_env=False) as client:
            response=client.post(bot.webhook_url.get_secret_value(),content=body,headers={'Content-Type':'application/json'})
    except (httpx.ConnectError,httpx.ConnectTimeout,httpx.PoolTimeout):
        return 'retry_wait','connection_failed'
    except httpx.HTTPError:return 'uncertain','transport_unknown'
    if response.status_code==429:return 'retry_wait','http_429'
    if response.status_code==408 or response.status_code>=500:return 'uncertain','upstream_unknown'
    if 300<=response.status_code<400:return 'uncertain','unexpected_redirect'
    if response.status_code!=200:return 'rejected','http_'+str(response.status_code)
    try:data=response.json()
    except ValueError:return 'uncertain','invalid_json'
    if not isinstance(data,dict):return 'uncertain','invalid_response'
    code=data.get('code',data.get('StatusCode'))
    if type(code) is not int:return 'uncertain','missing_code'
    if code==0:return 'sent','ok'
    if code==11232:return 'retry_wait','feishu_11232'
    return 'rejected','feishu_'+str(code)


class Delivery(Contract):
    revision:int
    status:Literal['sending','sent','rejected','retry_wait','uncertain','blocked']
    at:AwareDatetime
    attempt:int
    detail:str
    payload_hash:str
    retry_at:AwareDatetime|None=None
    channel:Literal['webhook','app']='webhook'
    webhook_failure:str|None=None


class PushRequest(Contract):
    revision:int|None=Field(default=None,gt=0,strict=True)
    dry_run:bool=Field(default=False,strict=True)


def receipt(revision):
    try:return Delivery.model_validate(committed_resource(PREFIX+str(revision),Delivery)[2])
    except ResourceNotFound:return None


def recover_interrupted(now):
    """Resolve orphaned sends without resending, even when the original report has expired."""
    from .research_jobs import database
    threshold = now - timedelta(seconds=45)
    with database() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT resource_key FROM msr_v1_resource WHERE id IN "
            "(SELECT MAX(id) FROM msr_v1_resource WHERE resource_key LIKE %s GROUP BY resource_key) "
            "AND first_seen_at_utc<=%s AND JSON_UNQUOTE(JSON_EXTRACT(payload_json,'$.status'))='sending'",
            (PREFIX+'%',threshold.astimezone(timezone.utc).replace(tzinfo=None)))
        keys = [row[0] for row in cur.fetchall()]
    for key in keys:
        # Never interrupt an active HTTP request, even one taking longer than expected.
        with database() as conn, conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(SHA2(CONCAT(DATABASE(),':push:',%s),256),0)",(key,))
            if cur.fetchone()[0]!=1:continue
            old = receipt(key.removeprefix(PREFIX))
            if old and old.status=='sending' and old.at<=threshold:
                unknown=old.model_copy(update={'status':'uncertain','detail':'interrupted'})
                read_resource(key,lambda:unknown.model_dump(mode='json'),Delivery,0)


def stale(report,now):
    snap=report.snapshot
    limit=timedelta(minutes=15) if snap.period=='alert' else MAX_AGE
    if not (snap.cutoff<=report.created_at<=now and now-snap.cutoff<limit):
        return True
    return _phase_ended(snap, now)


def _phase_ended(snap,now):
    if snap.period not in ('pre','mid','late'):return False
    from .ratings import calendar
    cal=calendar()
    day=snap.cutoff.astimezone(NY).date()
    if not cal.is_session(day):return True
    boundary=cal.session_open(day) if snap.period=='pre' else cal.session_close(day)
    return now>=boundary


def push(revision=None,dry_run=False,*,automatic=False):
    from .sector_digest import read
    rid,report=read(revision)
    bot,configuration=local_bot()
    makeup_for=None
    if report.snapshot.period=='mid':
        from .research_jobs import result_job, BriefTask
        job=result_job(rid)
        if job and isinstance(job.task,BriefTask):
            makeup_for=job.task.makeup_for
    payload=card(report,rid,bot.keyword,makeup_for=makeup_for)
    if dry_run:
        return dict(revision=rid,dry_run=True,configuration=configuration,payload=payload,
                    expired=stale(report,datetime.now(timezone.utc)),receipt=receipt(rid))
    if configuration!='ready':raise ValueError('飞书机器人未配置或配置无效，请在本机检查私有配置')
    return deliver(rid,report,bot,payload,automatic=automatic)


def deliver(rid,report,bot,payload,*,automatic=False):
    snap=report.snapshot
    slot=(snap.cutoff.astimezone(NY).date(),snap.period) if snap.period in ('pre','mid','late','close','weekly') else None
    return deliver_once(rid,bot,payload,lambda now:stale(report,now),slot=slot,retry_rejected=not automatic)


def question_key(app, message_id):
    from .research_v4 import digest
    return 'question:'+digest([app.identity(),message_id])


def _slot_conflict(rid,slot,now):
    """A second result for one scheduled slot is not a second permission to send."""
    from .sector_schedule import scheduled_revisions
    day,period=slot
    if now.astimezone(NY).date()!=day:
        return 'expired'
    for other,_ in scheduled_revisions((period,),now):
        if other==rid:continue
        prior=receipt(other)
        if prior and prior.status in ('sent','sending','uncertain'):
            return 'slot_already_sent' if prior.status=='sent' else 'slot_unconfirmed'
    return None


def deliver_once(rid,bot,payload,expired,*,reply_to=None,slot=None,retry_rejected=False):
    """One locked receipt for both routes. A group reply stays in its original chat."""
    from .research_jobs import database
    from .research_v4 import digest
    if reply_to is not None and not bot.app:
        raise ResourceUnavailable('应用机器人未配置')
    identity=rid if reply_to is None else question_key(bot.app,reply_to)
    key=PREFIX+str(identity)
    def save(row):
        read_resource(key,lambda:row.model_dump(mode='json'),Delivery,0)
        return row.model_dump(mode='json')
    # Per-report receipt commits before network I/O, so crashes cannot silently duplicate a card.
    with database() as conn,conn.cursor() as cur:
        conn.autocommit(True)
        locks=[key] if not slot else [f'{PREFIX}slot:{slot[0]}:{slot[1]}',key]
        for lock in locks:
            cur.execute("SELECT GET_LOCK(SHA2(CONCAT(DATABASE(),':push:',%s),256),12)",(lock,))
            if cur.fetchone()[0]!=1:raise ResourceUnavailable('飞书推送处理中，请查询原回执')
        old=receipt(identity)
        now=datetime.now(timezone.utc)
        if old:
            if old.status=='sending':
                return save(old.model_copy(update={'status':'uncertain','detail':'interrupted'}))
            if (old.status in ('sent','uncertain') or old.detail in ('slot_already_sent','slot_unconfirmed')
                    or (old.retry_at and now<old.retry_at)
                    or (old.status!='retry_wait' and not retry_rejected)):
                return old.model_dump(mode='json')
        if expired(now):
            raise ResourceUnavailable('简报已超出推送窗口，请重新生成')
        sending=Delivery(revision=rid,status='sending',at=now,attempt=old.attempt+1 if old else 1,
                         detail='pending',payload_hash=digest(payload),channel='app' if reply_to else 'webhook')
        if slot:
            conflict=_slot_conflict(rid,slot,now)
            if conflict:
                return save(sending.model_copy(update={'status':'blocked','detail':conflict}))
        save(sending)
        now=datetime.now(timezone.utc)
        if expired(now):
            return save(sending.model_copy(update={'status':'blocked','detail':'expired','at':now}))
        if reply_to:
            status,detail=bot.app.send(payload,key,reply_to=reply_to,expired=expired)
        else:
            status,detail=transmit(bot,payload,now)
            if status in ('rejected','retry_wait') and bot.app and not expired(datetime.now(timezone.utc)):
                sending=sending.model_copy(update={'channel':'app','webhook_failure':detail})
                save(sending)
                retry_webhook=status=='retry_wait'
                status,detail=bot.app.send(payload,key,expired=expired)
                if retry_webhook and status=='rejected':
                    # A permanent app rejection does not make a transient webhook failure permanent.
                    status='retry_wait'
        retry=None
        finished=datetime.now(timezone.utc)
        if status=='retry_wait':
            due=finished+timedelta(seconds=60*sending.attempt)
            if sending.attempt>=3:status='rejected'
            elif expired(due):status,detail='blocked','retry_after_expiry'
            else:retry=due
        return save(sending.model_copy(update=dict(status=status,at=finished,
                                                  detail=detail,retry_at=retry)))
