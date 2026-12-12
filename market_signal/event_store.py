"""Append-only fact versions and relational indexes into the existing resource store."""
from datetime import datetime, timezone
from hashlib import sha256
import json

from .event_models import Fact, FactVersion, Event
from .research_db import connect_from_env
from .resource_store import committed_resource, read_resource, ResourceUnavailable


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def utc(stamp):
    return stamp.astimezone(timezone.utc).replace(tzinfo=None)


def initialize(connection=None):
    from .db_schema import initialize as create
    names = ['msr_v1_research_fact', 'msr_v1_research_event']
    if connection is not None:
        return create(connection, names)
    with connect_from_env() as conn:
        return create(conn, names)


def decode(row):
    identity, version, fingerprint, payload = row
    fact = Fact.model_validate_json(payload)
    if digest(fact.model_dump(mode='json', exclude={'collected_at', 'historical_import'})) != fingerprint:
        raise ResourceUnavailable('事实存档内容校验失败')
    return FactVersion(id=identity, version=version, sha256=fingerprint, first_seen_at=fact.collected_at,
                       available_at=fact.available_at, fact=fact)


def retain_known_detail(fact,previous):
    """A repeated list item has unknown body, not evidence that a body vanished."""
    if fact.kind!='news' or previous.kind!='news' or fact.data.get('title')!=previous.data.get('title') or fact.data.get('body'):
        return fact
    if fact.updated_at is not None and (previous.updated_at is None or fact.updated_at>previous.updated_at):
        return fact
    data={**previous.data,**{k:v for k,v in fact.data.items() if v is not None}}
    if previous.data.get('body'):data['body']=previous.data['body']
    data['verified_entities']=sorted(set(previous.data.get('verified_entities',[]))|set(fact.data.get('verified_entities',[])))
    return fact.model_copy(update={'data':data,'published_at':fact.published_at or previous.published_at,
                                   'updated_at':fact.updated_at or previous.updated_at})


def save_fact(fact):
    fact = Fact.model_validate(fact)
    now = datetime.now(timezone.utc)
    if fact.collected_at > now:
        raise ValueError('不能写入未来的采集时间')
    fact=fact.model_copy(update={'collected_at':now})
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(SHA2(CONCAT(DATABASE(),':fact:',%s),256),15)", (fact.key,))
        if cur.fetchone() != (1,):
            raise ResourceUnavailable('事实归档繁忙，请重试')
        cur.execute('SELECT id,version,payload_sha256,payload_json FROM msr_v1_research_fact WHERE fact_key=%s ORDER BY version DESC LIMIT 1', (fact.key,))
        prior = cur.fetchone()
        if prior:fact=retain_known_detail(fact,decode(prior).fact)
        if prior and fact.kind=='release':
            previous=decode(prior)
            def content(value):
                data=value.model_dump(mode='json',exclude={'collected_at','historical_import'})
                data['data'].pop('source_revision',None)
                return data
            if content(fact)==content(previous.fact):return previous
        fingerprint = digest(fact.model_dump(mode='json', exclude={'collected_at', 'historical_import'}))
        if prior and prior[2] == fingerprint:
            return decode(prior)
        if prior and decode(prior).first_seen_at > fact.collected_at:
            raise ValueError('事实采集时间不能倒退')
        version = prior[1] + 1 if prior else 1
        cur.execute('INSERT INTO msr_v1_research_fact (fact_key,version,kind,subject,available_at,payload_sha256,payload_json) VALUES (%s,%s,%s,%s,%s,%s,%s)',
                    (fact.key, version, fact.kind, fact.subject, utc(fact.available_at), fingerprint, fact.model_dump_json()))
        row = (cur.lastrowid, version, fingerprint, fact.model_dump_json())
        conn.commit()
        return decode(row)


def facts(*, kind=None, subject=None, as_of=None, limit=500, ids=None, keys=None, latest=True):
    if not 1 <= limit <= 5000:
        raise ValueError('事实查询范围为 1—5000')
    clauses, args = ['f.available_at<=%s'], [utc(as_of or datetime.now(timezone.utc))]
    for column, value in (('kind', kind), ('subject', subject)):
        if value is not None:
            clauses.append('f.' + column + '=%s'); args.append(value)
    for column, values in (('id',ids),('fact_key',keys)):
        if values is not None:
            if not values:
                return []
            clauses.append('f.' + column + ' IN (' + ','.join(['%s'] * len(values)) + ')')
            args.extend(values)
    if latest:
        clauses.append('NOT EXISTS (SELECT 1 FROM msr_v1_research_fact n WHERE n.fact_key=f.fact_key AND n.version>f.version AND n.available_at<=%s)')
        args.append(args[0])
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute('SELECT f.id,f.version,f.payload_sha256,f.payload_json FROM msr_v1_research_fact f WHERE ' +
                    ' AND '.join(clauses) + ' ORDER BY f.available_at DESC,f.id DESC LIMIT %s', [*args, limit])
        return [decode(row) for row in cur.fetchall()]


def event_resource(event):
    event = Event.model_validate(event)
    # Each interpretation of a source set is immutable. Repeated collection reuses it.
    signature = digest({'facts': event.fact_ids, 'version': event.extraction_version, 'event': event.key,
                        'model':event.model,'prompt':event.prompt_sha256,'input':event.input_sha256})
    key = 'research-event:' + signature
    read_resource(key, lambda: event.model_dump(mode='json'), Event, None)
    revision, _, raw = committed_resource(key, Event)
    return key,revision,Event.model_validate(raw)


def index_events(saved):
    # All members of a batch become visible together, including after a retry.
    with connect_from_env() as conn, conn.cursor() as cur:
        visible=utc(datetime.now(timezone.utc))
        cur.executemany('INSERT IGNORE INTO msr_v1_research_event (event_key,resource_revision,fact_id,subject,category,available_at) VALUES (%s,%s,%s,%s,%s,%s)',
                        [(event.key,revision,fact,subject,event.category,visible) for _,revision,event in saved
                         for fact in event.fact_ids for subject in event.subjects])
        conn.commit()


def save_event(event):
    saved=event_resource(event);index_events([saved]);return saved[2]


def events(*, subject=None, as_of=None, limit=100, keys=None, current_only=False, macro=None, subjects=None):
    if not 1 <= limit <= 500:
        raise ValueError('事件查询范围为 1—500')
    cutoff = utc(as_of or datetime.now(timezone.utc))
    clauses, args = ['e.available_at<=%s'], [cutoff]
    if current_only:clauses.append("COALESCE(JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.archival_only')),'false')<>'true'")
    if macro is not None:clauses.append("e.category='macro'" if macro else "e.category<>'macro'")
    if subjects is not None:
        if not subjects:return []
        clauses.append('e.subject IN ('+','.join(['%s']*len(subjects))+')');args.extend(subjects)
    if keys is not None:
        if not keys:return []
        clauses.append('e.event_key IN ('+','.join(['%s']*len(keys))+')');args.extend(keys)
    if subject:
        clauses.append('e.subject=%s'); args.append(subject)
    # Choose the most recent interpretation BEFORE applying the subject filter: a
    # corrected event may remove a previously inferred relationship.
    clauses.append('NOT EXISTS (SELECT 1 FROM msr_v1_research_event n WHERE n.event_key=e.event_key AND n.resource_revision>e.resource_revision AND n.available_at<=%s)')
    args.append(cutoff)
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute('SELECT DISTINCT e.resource_revision,r.payload_sha256,r.payload_json,e.available_at FROM msr_v1_research_event e JOIN msr_v1_resource r ON r.id=e.resource_revision WHERE ' +
                    ' AND '.join(clauses) + ' ORDER BY e.resource_revision DESC LIMIT %s', [*args, limit])
        result = []
        for _, fingerprint, payload, seen in cur.fetchall():
            if sha256(payload.encode()).hexdigest() != fingerprint:
                raise ResourceUnavailable('事件存档内容校验失败')
            event=Event.model_validate_json(payload)
            result.append(event.model_copy(update={'available_at':max(event.available_at,seen.replace(tzinfo=timezone.utc))}))
        identities=sorted({identity for event in result for identity in event.fact_ids})
        current={}
        if identities:
            cur.execute('SELECT f.id,n.id FROM msr_v1_research_fact f JOIN msr_v1_research_fact n ON n.fact_key=f.fact_key WHERE f.id IN ('+
                ','.join(['%s']*len(identities))+') AND n.available_at<=%s AND NOT EXISTS (SELECT 1 FROM msr_v1_research_fact p WHERE p.fact_key=n.fact_key AND p.version>n.version AND p.available_at<=%s)',[*identities,cutoff,cutoff])
            current=dict(cur.fetchall())
        return [event.model_copy(update={'superseded_fact_ids':[identity for identity in event.fact_ids if current.get(identity,identity) not in event.fact_ids]}) for event in result]


def research_events(limit,*,as_of=None,subjects=None):
    """Reserve macro release bundles before a bulk news import can displace them."""
    cutoff=as_of or datetime.now(timezone.utc)
    macro=sorted(events(as_of=cutoff,macro=True,current_only=True,limit=limit),
                 key=lambda e:e.occurred_at or e.available_at,reverse=True)
    reserved=min(len(macro),8,limit)
    news=events(as_of=cutoff,subjects=subjects,macro=False,current_only=True,limit=limit-reserved) if limit>reserved else []
    return sorted([*macro[:limit-len(news)],*news],key=lambda e:e.available_at,reverse=True)


def event_versions(key,*,limit=20,before=None,as_of=None):
    with connect_from_env() as conn,conn.cursor() as cur:
        query=('SELECT e.resource_revision,MIN(e.available_at) seen FROM msr_v1_research_event e '
               'WHERE e.event_key=%s AND e.available_at<=%s')
        args=[key,utc(as_of or datetime.now(timezone.utc))]
        if before is not None:query+=' AND e.resource_revision<%s';args.append(before)
        query+=' GROUP BY e.resource_revision ORDER BY e.resource_revision DESC LIMIT %s'
        cur.execute('SELECT v.resource_revision,v.seen,r.payload_sha256,r.payload_json FROM ('+query+
                    ') v JOIN msr_v1_resource r ON r.id=v.resource_revision ORDER BY v.resource_revision DESC',(*args,limit))
        items=[]
        for revision,seen,fingerprint,payload in cur.fetchall():
            if sha256(payload.encode()).hexdigest()!=fingerprint:raise ResourceUnavailable('事件版本摘要不符')
            event=Event.model_validate_json(payload)
            if event.key!=key:raise ResourceUnavailable('事件索引与原文不一致')
            items.append({'revision':revision,'first_visible_at':seen.replace(tzinfo=timezone.utc),'sha256':fingerprint,'event':event})
        return items


def pending_news(limit=None, ids=None):
    if ids is not None and not ids:return 0 if limit is None else []
    where=(" FROM msr_v1_research_fact f WHERE f.kind='news' AND f.available_at<=UTC_TIMESTAMP(6) "
           "AND NOT EXISTS (SELECT 1 FROM msr_v1_research_event e WHERE e.fact_id=f.id)")
    args=[]
    if ids is not None:
        where+=' AND f.id IN ('+','.join(['%s']*len(ids))+')';args.extend(ids)
    else:where+=' AND NOT EXISTS (SELECT 1 FROM msr_v1_research_fact n WHERE n.fact_key=f.fact_key AND n.version>f.version AND n.available_at<=UTC_TIMESTAMP(6))'
    with connect_from_env() as conn, conn.cursor() as cur:
        if limit is None:
            cur.execute('SELECT COUNT(*)'+where,args);return cur.fetchone()[0]
        order='f.available_at,f.id' if ids is not None else '(f.available_at>=UTC_TIMESTAMP(6)-INTERVAL 1 HOUR) DESC,f.available_at,f.id'
        cur.execute('SELECT f.id,f.version,f.payload_sha256,f.payload_json'+where+' ORDER BY '+order+' LIMIT %s',(*args,limit))
        return [decode(row) for row in cur.fetchall()]


def news_lineage(versions):
    """Indexed predecessors for a revised fact or the same source article under another ticker."""
    ids=[v.fact.source_id for v in versions]
    urls=[v.fact.data['url'] for v in versions if v.fact.data.get('url')]
    idcol="JSON_UNQUOTE(JSON_EXTRACT(f.payload_json,'$.source_id'))"
    urlcol="JSON_UNQUOTE(JSON_EXTRACT(f.payload_json,'$.data.url'))"
    match=idcol+' IN ('+','.join(['%s']*len(ids))+')'
    if urls:match+=' OR '+urlcol+' IN ('+','.join(['%s']*len(urls))+')'
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute("SELECT DISTINCT f.id,f.fact_key,JSON_UNQUOTE(JSON_EXTRACT(f.payload_json,'$.source')),"+
            idcol+','+urlcol+",COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.related_event_key')),'null'),e.event_key),e.resource_revision FROM msr_v1_research_fact f JOIN msr_v1_research_event e "
            "ON e.fact_id=f.id JOIN msr_v1_resource r ON r.id=e.resource_revision WHERE f.kind='news' "
            "AND (COALESCE(JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.archival_only')),'false')<>'true' "
            "OR NULLIF(JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.related_event_key')),'null') IS NOT NULL) AND ("+match+") ORDER BY e.resource_revision DESC",(*ids,*urls))
        rows=cur.fetchall()
    bindings,obsolete={},set()
    for v in versions:
        for i,key,source,source_id,url,event,_ in rows:
            if key==v.fact.key or (source,source_id)==(v.fact.source,v.fact.source_id) or (url and url==v.fact.data.get('url')):
                bindings.setdefault(v.id,event)
                if key==v.fact.key and i!=v.id:obsolete.add(i)
    return bindings,obsolete
