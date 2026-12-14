"""Bounded topic polls and exchange-calendar schedules. No model or webhook calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import html
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, model_validator

from .context_provider import ProviderError, _timestamp
from .evidence_contract import Contract
from .market_context import NY,ROOT
from .resource_store import update_on_change
from .study import context_provider

VERSION='sector-brief/1.0'
FEED=VERSION+':feed'
LABELS={'pre':'盘前前瞻','mid':'盘中追踪','late':'尾盘风险','close':'收盘复盘','weekly':'周末展望','alert':'重大消息','manual':'综合研判'}


class Topic(Contract):
    id:str=Field(pattern=r'^[a-z_]{2,24}$')
    name:str=Field(min_length=1,max_length=12)
    query:str=Field(min_length=1,max_length=24)
    terms:list[str]=Field(min_length=1,max_length=32)
    symbols:list[str]=Field(min_length=1,max_length=3)
    companies:list[str]=Field(min_length=1,max_length=9)
    rotating_queries:list[str]=Field(default_factory=list,max_length=8)


class Settings(Contract):
    version:Literal['sector-brief/1.0']
    enabled:bool
    provider:Literal['deepseek']
    auto_push:bool
    codex_review:bool
    scan_seconds:int=Field(ge=60,le=900)
    alert_window_minutes:int=Field(ge=5,le=90)
    alert_cooldown_minutes:int=Field(ge=15,le=720)
    max_alerts_per_day:int=Field(ge=0,le=12)
    manual_period_minutes:int=Field(ge=5,le=120)
    topics:list[Topic]=Field(min_length=1,max_length=8)
    important_terms:list[str]=Field(min_length=1,max_length=80)

    @model_validator(mode='after')
    def validate_codes(self):
        if len({t.id for t in self.topics})!=len(self.topics):raise ValueError('专题重复')
        for t in self.topics:
            if any(not (1<=len(k.strip())<=24) for k in t.rotating_queries):
                raise ValueError('补充搜索词长度无效')
            if t.id=='agriculture' and (t.symbols!=['MOO.US'] or len(set(t.companies))!=len(t.companies)):
                raise ValueError('农业股票与期货代理必须分开')
            if not all(re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}\.US',s) for s in t.symbols+t.companies):
                raise ValueError('专题代码不合法')
        return self


def settings():
    return Settings.model_validate_json((ROOT/'config/sector_briefings.json').read_bytes())


class Article(Contract):
    id:str
    title:str
    source:str
    published_at:AwareDatetime
    first_seen:AwareDatetime
    topics:list[str]
    important:bool
    url:str|None=None


class Feed(Contract):
    scanned_at:AwareDatetime
    started_at:AwareDatetime
    signature:str
    articles:list[Article]
    counts:dict[str,int]
    failures:list[str]


class BriefTask(Contract):
    kind:Literal['sector-brief']='sector-brief'
    period:Literal['manual','pre','mid','late','close','weekly','alert']
    day:date
    bucket:str
    deadline:AwareDatetime
    triggers:list[str]=Field(default_factory=list,max_length=5)
    feed_revision:int|None=None
    push:bool=False
    config_digest:str
    engine:str

    @property
    def makeup_for(self):
        if self.period == 'mid' and self.bucket.startswith('manual-makeup:'):
            return schedule(self.day).get('mid')
        return None


def fingerprint(cfg):
    return sha256(cfg.model_dump_json(exclude_defaults=True).encode()).hexdigest()


def clean(text,limit):
    return re.sub(r'\s+',' ',re.sub('<[^>]+>','',html.unescape(str(text or '')))).strip()[:limit]


def source_link(url):
    try:
        parsed=urlsplit(str(url or ''))
        if parsed.scheme=='https' and parsed.netloc in ('longbridge.com','www.longbridge.com') and re.fullmatch(
                r'/(?:[a-zA-Z-]+/)?news/\d+(?:\.md)?',parsed.path):
            return 'https://longbridge.com'+parsed.path.removesuffix('.md')
    except ValueError:pass
    return None


def merge(previous,cfg,batches,now):
    signature=fingerprint(cfg)
    if previous and previous.signature!=signature:previous=None
    items={r.id:r.model_copy(deep=True) for r in previous.articles
           if now-timedelta(days=7)<=r.published_at<=now
           and not re.match(r'^[+\-]?\d+(?:\.\d+)?[%％][，,]',r.title)} if previous else {}
    counts={}
    failures=[]
    for topic in cfg.topics:
        rows=batches.get(topic.id)
        if rows is None:
            failures.append(topic.id)
            continue
        counts[topic.id]=0
        batch_ids=set()
        for row in rows[:40 if topic.rotating_queries else 20]:
            stamp=_timestamp(row.get('time'))
            if not stamp:continue
            at=datetime.fromisoformat(stamp)
            title=clean(row.get('title'),140)
            if not title or not now-timedelta(days=7)<=at<=now:continue
            if re.match(r'^(?:[，,。；;、]|[+\-]?\d+(?:\.\d+)?[%％][，,])',title):continue
            if topic.id=='robotics' and '聊天机器人' in title:continue
            if topic.id=='agriculture' and re.search('农业银行|农业发展银行|农业和农村发展银行|农业和农村银行|银行家协会|农商行|农业农村厅|农行',title):
                continue
            if topic.id=='agriculture' and re.search('任命|人事调整|农业农村部|农业农村局',title) and not re.search(
                    '单产|库存|减产|受灾|进口|出口|干旱|粮价',title):
                continue
            if not any((bool(re.search(r'\b'+re.escape(k)+r's?\b',title,re.I)) if topic.id=='agriculture'
                        and k.isascii() and k.islower() else k.casefold() in title.casefold()) for k in topic.terms):
                continue
            if re.search('一周回顾|每周回顾|盘中异动|ETF日报|行情速报|周涨跌|杠杆ETF|今日涨跌',title,re.I):continue
            identity=sha256(re.sub(r'[\W_]+','',title.casefold()).encode()).hexdigest()[:16]
            if identity in batch_ids:continue
            batch_ids.add(identity)
            counts[topic.id]+=1
            confirmed_shock=(topic.id=='agriculture' and bool(re.search(
                r'下调.{0,12}(?:单产|产量|库存)|(?:玉米|小麦|大豆|作物|粮食).{0,10}(?:绝收|减产|受灾|出口禁令|禁止出口)|'
                r'(?:干旱|洪水|洪涝|霜冻|热浪).{0,12}(?:损毁|减产|受灾|歉收)',title)))
            major=(confirmed_shock or any(w in title for w in cfg.important_terms)) and not re.search(
                r'传闻|传出|据传|网传|疑似|有望|或将|预计|\?|？|目标价|评级|传言|A股|港股|龙虎榜|涨停',title)
            if topic.id=='agriculture' and re.search('可能|担心|担忧|预警|猜测|预报|展望|或致|或将|恐将|早报',title):
                major=False
            if identity in items:
                if topic.id not in items[identity].topics:items[identity].topics.append(topic.id)
                if major:items[identity].important=True
                continue
            items[identity]=Article(id=identity,title=title,source=clean(row.get('source_name'),32) or '长桥资讯',
                published_at=at,first_seen=now,topics=[topic.id],important=major,url=source_link(row.get('url')))
    return Feed(started_at=previous.started_at if previous else now,scanned_at=now,signature=signature,
                counts=counts,failures=failures,articles=sorted(items.values(),key=lambda row:row.published_at,reverse=True)[:400])


def refresh(cfg):
    slot=int(datetime.now(timezone.utc).timestamp())//cfg.scan_seconds
    def fetch(topic):
        from time import sleep
        queries=[topic.query]
        if topic.rotating_queries:
            queries.append(topic.rotating_queries[slot%len(topic.rotating_queries)])
        rows=[]
        bad=False
        for query in queries:
            for attempt in range(2):
                try:
                    rows.extend(context_provider().search_news(query)[:20])
                    break
                except (ProviderError,ValueError,OSError,RuntimeError):
                    if attempt:bad=True
                    else:sleep(2)
        return topic.id,(rows if rows or not bad else None),bad
    def build(raw):
        with ThreadPoolExecutor(max_workers=2,thread_name_prefix='theme-search') as pool:
            results=list(pool.map(fetch,cfg.topics))
        batches={k:rows for k,rows,_ in results}
        partial={k for k,rows,bad in results if bad and rows}
        feed=merge(Feed.model_validate(raw) if raw else None,cfg,batches,datetime.now(timezone.utc))
        feed.failures=sorted(set(feed.failures)|partial)
        return feed.model_dump(mode='json')
    return update_on_change(FEED,build,Feed,cfg.scan_seconds,lambda x:x['signature']==fingerprint(cfg),
                            source_as_of=lambda row:datetime.fromisoformat(row['scanned_at']),lock_seconds=90)


def schedule(day):
    from .ratings import calendar
    cal=calendar()
    if not cal.is_session(day):
        return {'weekly':datetime.combine(day,time(10),NY)} if day.weekday()==5 else {}
    opening=cal.session_open(day).to_pydatetime().astimezone(NY)
    close=cal.session_close(day).to_pydatetime().astimezone(NY)
    return dict(pre=opening-timedelta(hours=1),mid=opening+timedelta(hours=2),
                late=close-timedelta(minutes=30),close=close+timedelta(minutes=15))


def due(now):
    local=now.astimezone(NY)
    for key,at in schedule(local.date()).items():
        end=at+timedelta(minutes={'late':25,'mid':40,'weekly':120}.get(key,50))
        if at<=local<end:return key,at,end
    return None


def upcoming(now):
    day=now.astimezone(NY).date()
    return [dict(period=k,label=LABELS[k],at=at.isoformat()) for offset in range(10)
            for k,at in schedule(day+timedelta(days=offset)).items() if at>now][:5]


def candidates(feed,cfg,now,records):
    """One budget per NY day. Use the previous day's cooldown over midnight."""
    local=now.astimezone(NY).date()
    if sum(r.at.astimezone(NY).date()==local for r in records)>=cfg.max_alerts_per_day:return []
    if now-feed.scanned_at>timedelta(seconds=cfg.scan_seconds*3):return []
    handled={i for r in records for i in r.ids}
    cooling={topic for r in records if now-r.at<timedelta(minutes=cfg.alert_cooldown_minutes) for topic in r.topics}
    return [a for a in feed.articles if a.important and a.id not in handled and a.published_at>feed.started_at
            and now-timedelta(minutes=cfg.alert_window_minutes)<=a.published_at<=a.first_seen<=now
            and not cooling.intersection(a.topics)][:5]
