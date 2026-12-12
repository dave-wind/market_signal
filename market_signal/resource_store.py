"""Versioned read-through repository for the local, read-only research views."""
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pymysql import MySQLError

from . import research_db

TABLE_COLUMNS = {"resource": "id resource_key first_seen_at_utc checked_at_utc "
                              "source_as_of_utc payload_sha256 payload_json"}
TABLE_KEYS = {"resource": ["id"]}


class ResourceUnavailable(RuntimeError):
    """A current validated database observation could not be provided."""


class ResourceNotFound(ResourceUnavailable):
    """No committed version exists; unlike a connection or integrity failure."""


class ResourceReference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    resource_reference: Literal['resource-reference/1.0'] = 'resource-reference/1.0'
    key: str = Field(min_length=1,max_length=160)
    revision: int = Field(ge=1)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


def initialize_resource_schema(connection):
    return research_db.initialize_schema(connection, definitions=TABLE_COLUMNS, keys=TABLE_KEYS,
                                         ddl_path=research_db.SCHEMA_PATH.with_name("research_resource.sql"))


def _latest(cursor, key):
    cursor.execute("SELECT id, checked_at_utc, payload_sha256, payload_json "
                   "FROM msr_v1_resource WHERE resource_key=%s ORDER BY id DESC LIMIT 1", (key,))
    return cursor.fetchone()


def _decode(model, payload):
    try:
        return model.model_validate_json(payload).model_dump(mode="json", by_alias=True, exclude_unset=True)
    except ValidationError as exc:
        raise ResourceUnavailable("研究数据与其声明的模型不符。") from exc


def _read_payload(row, model, cursor=None):
    if research_db._digest(row[3]) != row[2]:
        raise ResourceUnavailable("数据库记录的内容校验失败。")
    raw=json.loads(row[3])
    if isinstance(raw,dict) and 'resource_reference' in raw:
        try:ref=ResourceReference.model_validate(raw)
        except ValidationError as exc:raise ResourceUnavailable('结果引用格式校验失败。') from exc
        if cursor is None:
            with research_db.connect_from_env() as conn,conn.cursor() as cur:
                return _read_payload(row,model,cur)
        cursor.execute('SELECT id,checked_at_utc,payload_sha256,payload_json FROM msr_v1_resource WHERE id=%s AND resource_key=%s',(ref.revision,ref.key))
        target=cursor.fetchone()
        if target is None or target[2]!=ref.sha256 or research_db._digest(target[3])!=ref.sha256:
            raise ResourceUnavailable('结果引用的原始版本缺失或摘要不符。')
        if 'resource_reference' in json.loads(target[3]):
            raise ResourceUnavailable('结果引用必须直接指向原始内容，禁止链式引用。')
        return _decode(model,target[3])
    return _decode(model, row[3])


def latest_resource(key, model):
    """Read a committed revision without triggering network I/O or updating its age."""
    return committed_resource(key, model)[2]


def committed_resource(key, model, revision_id=None):
    try:
        with research_db.connect_from_env() as conn, conn.cursor() as cursor:
            if revision_id is None:
                row = _latest(cursor, key)
            else:
                cursor.execute("SELECT id, checked_at_utc, payload_sha256, payload_json "
                               "FROM msr_v1_resource WHERE id=%s AND resource_key=%s", (revision_id,key))
                row = cursor.fetchone()
                if row is None:
                    raise LookupError("未找到此监测版本")
            if row is None:
                raise ResourceNotFound("尚无采集快照，请稍后查看。")
            return row[0], row[1].replace(tzinfo=timezone.utc), _read_payload(row, model,cursor)
    except (ValueError, OSError, MySQLError) as exc:
        raise ResourceUnavailable("研究数据库连接不可用。") from exc


def resources_at(keys, model, cutoff):
    """Committed versions visible at the cutoff, including the historical target of an alias."""
    instant=_utc(cutoff).replace(tzinfo=None)
    if not keys:
        return {}
    slots=','.join(['%s']*len(keys))
    sql=('SELECT r.resource_key,r.id,r.checked_at_utc,r.payload_sha256,r.payload_json,r.first_seen_at_utc '
         'FROM msr_v1_resource r JOIN (SELECT MAX(id) id FROM msr_v1_resource '
         f'WHERE resource_key IN ({slots}) AND first_seen_at_utc<=%s GROUP BY resource_key) visible ON visible.id=r.id')
    try:
        with research_db.connect_from_env() as conn, conn.cursor() as cur:
            cur.execute(sql,(*keys,instant))
            result={}
            for key,rid,checked,fingerprint,payload,seen in cur.fetchall():
                # A repeated check updates the same row. Only the original receipt is provable before that recheck.
                known_check=checked if checked<=instant else seen
                result[key]=(rid,known_check.replace(tzinfo=timezone.utc),_read_payload((rid,checked,fingerprint,payload),model,cur))
            return result
    except (ValueError,OSError,MySQLError) as exc:
        raise ResourceUnavailable('无法读取截止时已保存的版本。') from exc


def _utc(stamp):
    if stamp is None:
        return None
    if stamp.utcoffset() is None:
        raise ResourceUnavailable("研究数据的时间字段缺少时区。")
    return stamp.astimezone(timezone.utc)


def _within_source_window(data, now, valid_until):
    deadline = _utc(valid_until(data)) if valid_until else None
    return deadline is None or now < deadline


def _read_current(row, model, ttl, valid_until, reuse_if):
    if row is None:
        return None
    now = datetime.now(timezone.utc)
    checked = row[1].replace(tzinfo=timezone.utc)
    if checked > now or (ttl is not None and now >= checked + timedelta(seconds=ttl)):
        return None
    result = _read_payload(row, model)
    return result if _within_source_window(result, now, valid_until) and (reuse_if is None or reuse_if(result)) else None


def read_resource(key: str, loader: Callable[[], dict], model: type[BaseModel], ttl_seconds: int | None, *,
                  valid_until: Callable[[dict], datetime | None] | None = None,
                  source_as_of: Callable[[dict], datetime | None] | None = None, lock_seconds: int = 15) -> dict:
    return _refresh_resource(key, lambda _: loader(), model, ttl_seconds,
                             valid_until=valid_until, source_as_of=source_as_of, lock_seconds=lock_seconds)


def _refresh_resource(key, update, model, ttl_seconds, *, valid_until=None, source_as_of=None, reuse_if=None, lock_seconds=15):
    """Read the DB first. Only the lock holder refreshes an expired key across processes.

    ttl_seconds=None is for immutable versioned resources. Live callers can further
    bound validity by source timestamps/session boundaries via valid_until. Composite
    resources keep the separate upstream observation times in their payload.
    """
    if not (0 < len(key) <= 160) or (ttl_seconds is not None and ttl_seconds < 0):
        raise ValueError("Invalid research resource key or cache duration")
    try:
        connection = research_db.connect_from_env(operation_timeout=max(20, lock_seconds+5))
    except (ValueError, OSError, MySQLError) as exc:
        raise ResourceUnavailable("研究数据库连接不可用。") from exc

    try:
        with connection, connection.cursor() as cur:
            # Each read sees the last committed refresh, including while waiting for a writer.
            connection.autocommit(True)
            cached = _read_current(_latest(cur, key), model, ttl_seconds, valid_until, reuse_if)
            if cached is not None:
                return cached
            # The dedicated connection releases its named lock on close, including on error.
            cur.execute("SELECT GET_LOCK(SHA2(CONCAT(DATABASE(), ':msr-resource:', %s),256),%s)", (key,lock_seconds))
            if cur.fetchone() != (1,):
                raise ResourceUnavailable("该数据仍在刷新，请稍后重试。")
            row = _latest(cur, key)
            cached = _read_current(row, model, ttl_seconds, valid_until, reuse_if)
            if cached is not None:
                return cached
            research_db._verify_tables(cur, definitions=TABLE_COLUMNS, keys=TABLE_KEYS)
            # Event-driven readers compare to the last committed cursor under this same lock.
            raw = update(_read_payload(row, model) if row and reuse_if is not None else None)
            try:
                payload = research_db._serialize(_decode(model, research_db._serialize(raw)))
            except (TypeError, ValueError) as exc:
                raise ResourceUnavailable("上游返回了无法保存的研究数据。") from exc
            digest = research_db._digest(payload)
            received = datetime.now(timezone.utc).replace(tzinfo=None)
            if row is not None and row[2] == digest and row[3] == payload:
                cur.execute("UPDATE msr_v1_resource SET checked_at_utc=%s WHERE id=%s",
                            (received, row[0]))
            else:
                stamp = _utc(source_as_of(raw)) if source_as_of else None
                cur.execute("INSERT INTO msr_v1_resource (resource_key, first_seen_at_utc, checked_at_utc, "
                            "source_as_of_utc, payload_sha256, payload_json) VALUES (%s,%s,%s,%s,%s,%s)",
                            (key, received, received, stamp.replace(tzinfo=None) if stamp else None, digest, payload))
            saved = _latest(cur, key)
            if saved is None or saved[2] != digest:
                raise ResourceUnavailable("研究数据库未能读回本次采集。")
            data = _read_payload(saved, model)
            if not _within_source_window(data, datetime.now(timezone.utc), valid_until):
                raise ResourceUnavailable("数据已归档，当前时点缺少有效读数。")
            return data
    except MySQLError as exc:
        raise ResourceUnavailable("无法读写研究数据库。") from exc


def update_on_change(key, update, model, ttl_seconds, reuse_if, *, source_as_of, lock_seconds=15):
    """Refresh early on a new input; commit cursor and result in one database revision."""
    return _refresh_resource(key, update, model, ttl_seconds, reuse_if=reuse_if, source_as_of=source_as_of, lock_seconds=lock_seconds)


def resource_history(key, model, limit):
    if not 1 <= limit <= 100:
        raise ValueError("历史条数须为 1–100")
    try:
        with research_db.connect_from_env() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, checked_at_utc, payload_sha256, payload_json "
                        "FROM msr_v1_resource WHERE resource_key=%s ORDER BY id DESC LIMIT %s", (key, limit))
            return [(r[0], r[1].replace(tzinfo=timezone.utc), _read_payload(r, model,cur)) for r in cur.fetchall()]
    except (MySQLError, OSError, ValueError) as exc:
        raise ResourceUnavailable("无法读取研究历史。") from exc


def publish_reference(alias, target_key, model, revision=None):
    """Append a small alias revision; original content, clocks and exact old reads stay intact."""
    if alias==target_key or not 0<len(alias)<=160:raise ValueError('结果引用键无效')
    with research_db.connect_from_env() as conn,conn.cursor() as cur:
        conn.autocommit(True)
        cur.execute('SELECT id,checked_at_utc,payload_sha256,payload_json FROM msr_v1_resource WHERE resource_key=%s '+
                    ('AND id=%s ' if revision is not None else '')+'ORDER BY id DESC LIMIT 1',
                    (target_key,revision) if revision is not None else (target_key,))
        target=cur.fetchone()
        if target is None:raise ResourceUnavailable('引用目标尚未保存。')
        if 'resource_reference' in json.loads(target[3]):raise ValueError('引用目标必须是原始内容')
        new=_read_payload(target,model,cur)
        cur.execute('SELECT GET_LOCK(SHA2(CONCAT(DATABASE(),\':msr-resource:\',%s),256),15)',(alias,))
        if cur.fetchone()!=(1,):raise ResourceUnavailable('最新结果仍在刷新。')
        old=_latest(cur,alias)
        def order(value):
            return (value.get('data_through',value.get('through','')),
                    value.get('source_watermark') or value.get('last_revision') or 0,
                    datetime.fromisoformat(value['generated_at']))
        if old:
            current=_read_payload(old,model,cur)
            if order(current)>order(new):return current
            if order(current)==order(new):
                previous=json.loads(old[3])
                if 'resource_reference' in previous and previous['revision']>target[0]:return current
                if 'resource_reference' not in previous and research_db._serialize(current)!=research_db._serialize(new):return current
        ref=ResourceReference(key=target_key,revision=target[0],sha256=target[2]).model_dump(mode='json')
        payload=research_db._serialize(ref);fingerprint=research_db._digest(payload)
        if old and old[2]==fingerprint:return new
        now=datetime.now(timezone.utc).replace(tzinfo=None)
        cur.execute('INSERT INTO msr_v1_resource (resource_key,first_seen_at_utc,checked_at_utc,source_as_of_utc,payload_sha256,payload_json) VALUES (%s,%s,%s,%s,%s,%s)',
                    (alias,now,now,datetime.fromisoformat(new['generated_at']).astimezone(timezone.utc).replace(tzinfo=None),fingerprint,payload))
        return new


def save_report(alias, payload, model, *, source_key=None, only_changes=False):
    """One canonical report plus a small latest reference, shared by all report modules."""
    if only_changes:
        try:
            previous_id,_,previous=committed_resource(alias,model)
        except ResourceNotFound:
            previous_id,previous=0,{}
        content={key:value for key,value in payload.items() if key!='generated_at'}
        if previous and content=={key:value for key,value in previous.items() if key!='generated_at'}:
            return previous
        # Concurrent identical refreshes share a target. A later reversion starts from a different revision.
        source_key=source_key or 'report:'+alias+':'+research_db._digest(research_db._serialize([previous_id,content]))
    source_key=source_key or 'report:'+alias+':'+research_db._digest(research_db._serialize(payload))
    read_resource(source_key,lambda:payload,model,None)
    return publish_reference(alias,source_key,model)
