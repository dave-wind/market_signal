"""Deduplicated, verified ZIP snapshots. Source rows are retained unchanged."""
from datetime import date, datetime, time, timedelta, timezone
import json
from zipfile import ZipFile, ZIP_DEFLATED
from typing import Literal

from pydantic import Field
from pymysql.cursors import SSCursor

from .event_models import Contract
from .market_context import ROOT, NY
from .research_db import connect_from_env, _digest, _serialize
from .resource_store import ResourceUnavailable, read_resource, latest_resource, publish_reference

VERSION='resource-archive/1.0'
RETENTION_DAYS=30


class ArchiveRequest(Contract):
    kind: Literal['archive'] = 'archive'
    through: date
    after: int = Field(ge=0)
    until: int = Field(ge=1)


class ArchiveReport(Contract):
    schema_version: str = VERSION
    generated_at: datetime
    through: date
    first_revision: int
    last_revision: int
    rows: int
    unique_payloads: int
    raw_bytes: int
    zip_bytes: int
    file: str
    sha256: str
    verified: bool
    source_rows_retained: bool = True


def request(through):
    from .research_validation import latest_closed
    if through>latest_closed():raise ValueError('归档截止日必须已结束')
    try:after=latest_resource('resource-archive:latest',ArchiveReport)['last_revision']
    except ResourceUnavailable:after=0
    boundary=datetime.combine(through+timedelta(days=1),time(),NY).astimezone(timezone.utc).replace(tzinfo=None)
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute('SELECT id FROM msr_v1_resource WHERE id>%s AND first_seen_at_utc<%s ORDER BY id LIMIT 2000',(after,boundary))
        rows=cur.fetchall()
    return ArchiveRequest(through=through,after=after,until=rows[-1][0]) if rows else None


def resource_key(spec):return f'{VERSION}/{spec.through}/{spec.after}-{spec.until}'


def verify(path):
    from hashlib import sha256
    with ZipFile(path) as archive:
        manifest=json.loads(archive.read('manifest.json'))
        indexed={row['revision']:row for row in [*manifest['rows'],*manifest['dependencies']]}
        for row in [*manifest['rows'],*manifest['dependencies']]:
            payload=archive.read('payloads/'+row['sha256']+'.json')
            if sha256(payload).hexdigest()!=row['sha256']:
                raise ResourceUnavailable('压缩归档内容摘要不符')
            value=json.loads(payload)
            if isinstance(value,dict) and 'resource_reference' in value:
                target=indexed.get(value['revision'])
                if not target or target['key']!=value['key'] or target['sha256']!=value['sha256']:
                    raise ResourceUnavailable('压缩归档的引用关系不完整')
    return manifest


def publish(spec,*,progress=None):
    from hashlib import sha256
    notify=progress or (lambda *args:None)
    def build():
        directory=(ROOT/'data/archives/resources').resolve();directory.mkdir(parents=True,exist_ok=True)
        path=directory/f'{spec.through}-{spec.after}-{spec.until}.zip'
        temporary=path.with_suffix('.tmp')
        rows=[];dependencies=[];payloads=set();raw_bytes=0
        boundary=datetime.combine(spec.through+timedelta(days=1),time(),NY).astimezone(timezone.utc).replace(tzinfo=None)
        with connect_from_env() as conn,conn.cursor(SSCursor) as cur,connect_from_env() as lookup,lookup.cursor() as dependency_cursor,ZipFile(temporary,'w',ZIP_DEFLATED,compresslevel=6) as archive:
            dependency_cursor.execute('SELECT id FROM msr_v1_resource WHERE id>%s AND id<=%s AND first_seen_at_utc<%s ORDER BY id',(spec.after,spec.until,boundary))
            identifiers=[r[0] for r in dependency_cursor.fetchall()]
            if not identifiers or identifiers[-1]!=spec.until:raise ValueError('归档范围与已冻结截止日不符')
            cur.execute('SELECT id,resource_key,first_seen_at_utc,checked_at_utc,source_as_of_utc,payload_sha256,payload_json FROM msr_v1_resource WHERE id>%s AND id<=%s AND first_seen_at_utc<%s ORDER BY id',(spec.after,spec.until,boundary))
            def add(record,destination):
                nonlocal raw_bytes
                rid,key,seen,checked,as_of,fingerprint,payload=record
                if _digest(payload)!=fingerprint:raise ResourceUnavailable('源资源摘要不符，归档停止')
                destination.append({'revision':rid,'key':key,'first_seen_at_utc':str(seen),'checked_at_utc':str(checked),
                    'source_as_of_utc':str(as_of) if as_of else None,'sha256':fingerprint})
                raw_bytes+=len(payload.encode('utf-8'))
                if fingerprint not in payloads:
                    archive.writestr('payloads/'+fingerprint+'.json',payload);payloads.add(fingerprint)
                return json.loads(payload)
            included=set(identifiers)
            for index,record in enumerate(cur):
                value=add(record,rows)
                if isinstance(value,dict) and 'resource_reference' in value and value['revision'] not in included:
                    dependency_cursor.execute('SELECT id,resource_key,first_seen_at_utc,checked_at_utc,source_as_of_utc,payload_sha256,payload_json FROM msr_v1_resource WHERE id=%s AND resource_key=%s',(value['revision'],value['key']))
                    dependency=dependency_cursor.fetchone()
                    if dependency is None:raise ResourceUnavailable('归档引用目标缺失')
                    add(dependency,dependencies);included.add(dependency[0])
                if index%100==0:notify('persist',10+int(70*(index+1)/len(identifiers)),'压缩并校验原资源 '+str(index+1))
            archive.writestr('manifest.json',_serialize({'schema':'resource-archive/1.0','through':str(spec.through),
                'created_at':datetime.now(timezone.utc).isoformat(),'rows':rows,'dependencies':dependencies}))
        verify(temporary);temporary.replace(path)
        return ArchiveReport(generated_at=datetime.now(timezone.utc),through=spec.through,first_revision=spec.after+1,
            last_revision=spec.until,rows=len(rows),unique_payloads=len(payloads),raw_bytes=raw_bytes,
            zip_bytes=path.stat().st_size,file=path.relative_to(ROOT.resolve()).as_posix(),sha256=sha256(path.read_bytes()).hexdigest(),verified=True).model_dump(mode='json')
    raw=read_resource(resource_key(spec),build,ArchiveReport,None)
    publish_reference('resource-archive:latest',resource_key(spec),ArchiveReport)
    return raw


def status():
    from .research_validation import latest_closed
    try:report=latest_resource('resource-archive:latest',ArchiveReport)
    except ResourceUnavailable:report=None
    if report:
        from .resource_store import committed_resource
        key=f"{VERSION}/{report['through']}/{report['first_revision']-1}-{report['last_revision']}"
        report={**report,'revision':committed_resource(key,ArchiveReport)[0]}
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute('SELECT COALESCE(SUM(data_length+index_length),0) FROM information_schema.tables WHERE table_schema=DATABASE()')
        allocated=int(cur.fetchone()[0])
        cur.execute("SELECT resource_key,payload_json FROM msr_v1_resource WHERE id IN (SELECT MAX(id) FROM msr_v1_resource WHERE resource_key IN ('event-study:latest','research-validation:latest','model-experiments:latest','state-probability:latest') GROUP BY resource_key)")
        references=[{'key':key,'bytes':len(payload.encode('utf-8')),'reference':json.loads(payload).get('resource_reference') is not None} for key,payload in cur.fetchall()]
        cur.execute("SELECT id,payload_sha256,payload_json FROM msr_v1_resource WHERE resource_key LIKE 'resource-archive/%' ORDER BY id DESC LIMIT 20")
        history=[]
        for rid,fingerprint,payload in cur.fetchall():
            if _digest(payload)!=fingerprint:raise ResourceUnavailable('归档报告摘要不符')
            history.append({'revision':rid,**ArchiveReport.model_validate_json(payload).model_dump(mode='json')})
    return {'database_allocated_bytes':allocated,'cold_after_days':RETENTION_DAYS,'latest_archive':report,'latest_results':references,
        'can_archive':request(latest_closed()) is not None,
        'archives':history,
        'policy':'最新结果引用原始版本；压缩归档按内容摘要去重并保留全部版本元数据，原数据库行保留。'}
