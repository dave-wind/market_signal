"""An auditable daily projection of actual, immutable research publications."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal

from pydantic import AwareDatetime, BaseModel, computed_field
from pymysql import MySQLError
from pymysql.cursors import DictCursor

from . import ratings
from .market_context import NY, ROOT
from .research_db import connect_from_env, _serialize
from .resource_store import ResourceUnavailable, committed_resource
from .sentiment import normalize_us_symbol

VERSION='rating-history/1.0'


class HistoryIntegrityError(ResourceUnavailable):
    pass


def target(value):
    return ratings.MARKET if isinstance(value,str) and value.strip().upper()==ratings.MARKET else normalize_us_symbol(value)


def aware(stamp):
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


class HistoryRecord(BaseModel):
    revision_id: int
    resource_key: str
    payload_sha256: str
    date: date
    published_at: AwareDatetime
    first_seen_at: AwareDatetime
    available_at: AwareDatetime
    source_session: date
    model_version: str
    slot: ratings.Slot
    card: ratings.Rated


class HistoryPoint(BaseModel):
    date: date
    trading_day: bool
    status: Literal['missing','unrated','rated']
    grade: ratings.Grade | None = None
    revision_id: int | None = None
    model_version: str | None = None
    slot: ratings.Slot | None = None
    published_at: AwareDatetime | None = None
    available_at: AwareDatetime | None = None
    source_session: date | None = None
    previous_date: date | None = None
    grade_change: int | None = None
    model_changed: bool = False


class HistorySeries(BaseModel):
    symbol: str
    name: str
    scope: Literal['market','sector','stock']
    recorded_days: int
    rated_days: int
    points: list[HistoryPoint]

    @computed_field
    @property
    def category(self) -> Literal['market','sector','crypto','stock']:
        from .crypto_market import THEMES
        return 'crypto' if self.symbol in THEMES else self.scope


class HistoryBoard(BaseModel):
    schema_version: Literal['rating-history/1.0'] = VERSION
    timezone: Literal['America/New_York'] = 'America/New_York'
    daily_policy: Literal['last_observed'] = 'last_observed'
    generated_at: AwareDatetime
    start: date
    end: date
    model_version: str | None
    models: list[str]
    source_revisions: int
    pending_revisions: int
    index_issues: int
    series: list[HistorySeries]


class HistoryDay(BaseModel):
    symbol: str
    date: date
    model_version: str | None
    records: list[HistoryRecord]


def initialize():
    from . import db_schema
    try:
        with connect_from_env() as conn:
            return db_schema.initialize(conn,['msr_v1_rating_publication','msr_v1_rating_card','msr_v1_rating_day'])
    except MySQLError as exc:raise ResourceUnavailable('无法初始化评级历史索引。') from exc


def prepare(revision,key,seen,digest,payload,now):
    """Preserve when a report was first observable, including late historical imports."""
    if sha256(payload.encode()).hexdigest()!=digest:
        raise HistoryIntegrityError('评级历史来源内容校验失败。')
    seen=aware(seen)
    try:book=ratings.Edition.model_validate_json(payload)
    except ValueError:return None,'旧存档结构未通过当前校验'
    if not ratings.is_production_version(book.model_version):
        return None,'测试模型，未纳入正式研究历史'
    if len({card.id for card in book.cards})!=len(book.cards):
        return None,'同一存档出现重复标的'
    available=max(aware(book.published_at),seen)
    if available>now:return None,'来源可见时刻在未来，未纳入当前历史'
    return [HistoryRecord(revision_id=revision,resource_key=key,payload_sha256=digest,
        date=available.astimezone(NY).date(),published_at=book.published_at,first_seen_at=seen,
        available_at=available,source_session=book.source_session,model_version=book.model_version,
        slot=book.slot,card=card) for card in book.cards],None


def archive_revision(revision):
    try:
        with connect_from_env() as conn,conn.cursor() as cur:
            cur.execute('SELECT resource_key,first_seen_at_utc,payload_sha256,payload_json FROM msr_v1_resource WHERE id=%s',(revision,))
            source=cur.fetchone()
            if not source:raise LookupError(revision)
            key,seen,digest,payload=source
            if not key.startswith('rating/'):raise ValueError('Only rating resources can be indexed')
            try:records,issue=prepare(revision,key,seen,digest,payload,datetime.now(timezone.utc))
            except HistoryIntegrityError:records,issue=None,'来源 SHA256 不符，已隔离，未纳入研究历史'
            first=records[0] if records else None
            cur.execute('INSERT IGNORE INTO msr_v1_rating_publication (resource_revision,resource_key,payload_sha256,first_seen_at,indexed_at,'
                'eligible,index_issue,published_at,available_at,research_date,source_session,model_version,model_name,slot) '
                'VALUES (%s,%s,%s,%s,UTC_TIMESTAMP(6),%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (revision,key,digest,seen,bool(first),issue or (None if first else '存档未包含评级卡片'),
                 first.published_at.astimezone(timezone.utc).replace(tzinfo=None) if first else None,
                 first.available_at.replace(tzinfo=None) if first else None,first.date if first else None,
                 first.source_session if first else None,first.model_version if first else None,
                 ratings.Edition.model_validate_json(payload).model if first else None,first.slot if first else None))
            inserted=cur.rowcount==1
            if not inserted:
                cur.execute('SELECT payload_sha256 FROM msr_v1_rating_publication WHERE resource_revision=%s',(revision,))
                if cur.fetchone()!=(digest,):raise ResourceUnavailable('评级历史索引的来源指纹不符。')
                return 0
            for record in records or []:
                card=record.card
                cur.execute('INSERT INTO msr_v1_rating_card (resource_revision,symbol,name,scope,grade,card_json) VALUES (%s,%s,%s,%s,%s,%s)',
                    (revision,card.id,card.name,card.scope,card.grade,_serialize(card.model_dump(mode='json'))))
                # One deterministic daily pointer per model. Same-time ties follow source revision order.
                cur.execute('INSERT INTO msr_v1_rating_day (research_date,symbol,model_version,resource_revision,available_at) VALUES (%s,%s,%s,%s,%s) '
                    'ON DUPLICATE KEY UPDATE resource_revision=IF(VALUES(available_at)>available_at OR '
                    '(VALUES(available_at)=available_at AND VALUES(resource_revision)>resource_revision),VALUES(resource_revision),resource_revision),'
                    'available_at=GREATEST(available_at,VALUES(available_at))',
                    (record.date,card.id,record.model_version,revision,record.available_at.replace(tzinfo=None)))
            conn.commit()
            return len(records or [])
    except MySQLError as exc:raise ResourceUnavailable('评级历史索引写入失败，原始存档保持不变。') from exc


def sync_new(batch=100):
    if not 1<=batch<=1000:raise ValueError('Invalid history batch')
    try:
        with connect_from_env() as conn,conn.cursor() as cur:
            cur.execute('SELECT r.id FROM msr_v1_resource r LEFT JOIN msr_v1_rating_publication p '
                        'ON p.resource_revision=r.id WHERE r.resource_key LIKE %s AND p.resource_revision IS NULL '
                        'ORDER BY r.id LIMIT %s',('rating/%',batch))
            revisions=[row[0] for row in cur.fetchall()]
        cards=sum(archive_revision(revision) for revision in revisions)
        return {'revisions':len(revisions),'cards':cards}
    except MySQLError as exc:raise ResourceUnavailable('无法同步评级历史。') from exc


def _record(row):
    return HistoryRecord(revision_id=row['resource_revision'],resource_key=row['resource_key'],payload_sha256=row['payload_sha256'],
        date=row['research_date'],published_at=aware(row['published_at']),first_seen_at=aware(row['first_seen_at']),
        available_at=aware(row['available_at']),source_session=row['source_session'],model_version=row['model_version'],
        slot=row['slot'],card=ratings.Rated.model_validate_json(row['card_json']))


def daily_series(records,start,end,trading_days):
    selected={}
    for record in records:
        key=(record.card.id,record.date)
        old=selected.get(key)
        if old is None or (record.available_at,record.revision_id)>(old.available_at,old.revision_id):selected[key]=record
    names={}
    for record in sorted(selected.values(),key=lambda item:(item.available_at,item.revision_id)):
        names[record.card.id]=(record.card.name,record.card.scope)
    result=[]
    for symbol,(name,scope) in names.items():
        points=[];previous=None
        for offset in range((end-start).days+1):
            day=start+timedelta(days=offset);record=selected.get((symbol,day))
            point=HistoryPoint(date=day,trading_day=day in trading_days,status='missing')
            if record:
                changed=bool(previous and previous.model_version!=record.model_version)
                delta=record.card.grade-previous.card.grade if previous and not changed and record.card.grade is not None and previous.card.grade is not None else None
                point=HistoryPoint(date=day,trading_day=day in trading_days,status='rated' if record.card.grade is not None else 'unrated',
                    grade=record.card.grade,revision_id=record.revision_id,model_version=record.model_version,slot=record.slot,
                    published_at=record.published_at,available_at=record.available_at,source_session=record.source_session,
                    previous_date=previous.date if previous else None,grade_change=delta,model_changed=changed)
                previous=record
            points.append(point)
        result.append(HistorySeries(symbol=symbol,name=name,scope=scope,recorded_days=sum(p.status!='missing' for p in points),
            rated_days=sum(p.status=='rated' for p in points),points=points))
    order={'market':0,'sector':1,'crypto':2,'stock':3}
    return sorted(result,key=lambda item:(order[item.category],item.name,item.symbol))


_JOIN=' FROM msr_v1_rating_day d JOIN msr_v1_rating_publication p ON p.resource_revision=d.resource_revision JOIN msr_v1_rating_card c ON c.resource_revision=d.resource_revision AND c.symbol=d.symbol '


def history(*,symbol=None,days=30,end=None,model_version=None,scope=None):
    now=datetime.now(timezone.utc);end=end or now.astimezone(NY).date()
    if not 1<=days<=180 or end>now.astimezone(NY).date() or end<date(2000,1,1):raise ValueError('历史范围应为 1–180 天，截止日不晚于纽约今日')
    if symbol:symbol=target(symbol)
    if scope not in (None,'market','sector','crypto','stock'):raise ValueError('Invalid history scope')
    start=end-timedelta(days=days-1)
    conditions=['d.research_date BETWEEN %s AND %s','p.eligible=1'];args=[start,end]
    if symbol:conditions.append('c.symbol=%s');args.append(symbol)
    if model_version:conditions.append('d.model_version=%s');args.append(model_version)
    if scope:
        conditions.append('c.scope=%s');args.append('sector' if scope=='crypto' else scope)
        if scope in ('sector','crypto'):
            from .crypto_market import THEMES
            conditions.append('c.symbol '+('IN' if scope=='crypto' else 'NOT IN')+' ('+','.join(['%s']*len(THEMES))+')')
            args.extend(sorted(THEMES))
    try:
        with connect_from_env() as conn,conn.cursor(DictCursor) as cur:
            cur.execute('SELECT p.*,c.card_json'+_JOIN+'WHERE '+' AND '.join(conditions)+' ORDER BY d.research_date,p.available_at,p.resource_revision',args)
            records=[_record(row) for row in cur.fetchall()]
            cur.execute('SELECT DISTINCT model_version FROM msr_v1_rating_publication WHERE eligible=1 ORDER BY model_version DESC')
            models=[row['model_version'] for row in cur.fetchall()]
            cur.execute('SELECT COUNT(*) AS total,SUM(eligible=0) AS issues,COALESCE(MAX(resource_revision),0) AS last_id FROM msr_v1_rating_publication')
            meta=cur.fetchone()
            cur.execute('SELECT COUNT(*) AS total FROM msr_v1_resource r LEFT JOIN msr_v1_rating_publication p '
                        'ON p.resource_revision=r.id WHERE r.resource_key LIKE %s AND p.resource_revision IS NULL',('rating/%',))
            pending=cur.fetchone()['total']
        trading=set(ratings.calendar().sessions_in_range(start,end).date)
        return HistoryBoard(generated_at=now,start=start,end=end,model_version=model_version,models=models,
            source_revisions=meta['total'],pending_revisions=pending,index_issues=meta['issues'] or 0,
            series=daily_series(records,start,end,trading))
    except MySQLError as exc:raise ResourceUnavailable('评级历史数据库暂不可用。') from exc


def day_records(symbol,day,model_version=None):
    symbol=target(symbol)
    conditions=['p.eligible=1','p.research_date=%s','c.symbol=%s'];args=[day,symbol]
    if model_version:conditions.append('p.model_version=%s');args.append(model_version)
    try:
        with connect_from_env() as conn,conn.cursor(DictCursor) as cur:
            cur.execute('SELECT p.*,c.card_json FROM msr_v1_rating_publication p JOIN msr_v1_rating_card c '
                        'ON c.resource_revision=p.resource_revision WHERE '+' AND '.join(conditions)+' ORDER BY p.available_at DESC,p.resource_revision DESC',args)
            records=[_record(row) for row in cur.fetchall()]
        return HistoryDay(symbol=symbol,date=day,model_version=model_version,records=records)
    except MySQLError as exc:raise ResourceUnavailable('无法读取当日评级记录。') from exc


def source_edition(revision,symbol):
    symbol=target(symbol)
    try:
        with connect_from_env() as conn,conn.cursor() as cur:
            cur.execute('SELECT p.resource_key,p.payload_sha256,r.payload_sha256 FROM msr_v1_rating_publication p '
                        'JOIN msr_v1_resource r ON r.id=p.resource_revision WHERE p.resource_revision=%s AND p.eligible=1',(revision,))
            row=cur.fetchone()
        if not row:raise LookupError(revision)
        if row[1]!=row[2]:raise ResourceUnavailable('历史证据索引与原始存档指纹不一致。')
        return ratings.saved_rating(symbol,revision)
    except MySQLError as exc:raise ResourceUnavailable('无法读取评级原始证据。') from exc
