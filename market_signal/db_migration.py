"""Explicit, resumable SQL-style migration with row-preserving backups and verification."""
import base64
from datetime import date,datetime,timezone
from decimal import Decimal
import gzip
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel
from pymysql.cursors import DictCursor

from . import db_schema as schema

VERSION='sql-style/2.1'
ADDITIONS={'msr_v1_analysis_job': {'task_json'}}
RENAMES={'msr_v1_resource':{'revision_id':'id'},
         'msr_v1_analysis_job':{'created_at':'create_time','updated_at':'update_time'}}


class Step(BaseModel):
    table: str
    sql: str
    reason: str


class Plan(BaseModel):
    version: str=VERSION
    ddl_sha256: str
    tables: list[str]
    steps: list[Step]


def inspect(connection):
    result={}
    with connection.cursor(DictCursor) as cur:
        names=tuple(schema.catalog());marks=','.join(['%s']*len(names))
        cur.execute('SELECT TABLE_NAME,ENGINE,TABLE_COMMENT,AUTO_INCREMENT FROM information_schema.TABLES '
                    f'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({marks})',names)
        for row in cur.fetchall():
            name=row['TABLE_NAME'];result[name]={'engine':row['ENGINE'],'comment':row['TABLE_COMMENT'],'next_id':row['AUTO_INCREMENT'],'columns':[],'indexes':{},'fks':[]}
        cur.execute('SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT,EXTRA,COLUMN_COMMENT,ORDINAL_POSITION '
                    f'FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({marks}) ORDER BY TABLE_NAME,ORDINAL_POSITION',names)
        for row in cur.fetchall():result[row['TABLE_NAME']]['columns'].append(row)
        cur.execute('SELECT TABLE_NAME,INDEX_NAME,COLUMN_NAME,NON_UNIQUE FROM information_schema.STATISTICS '
                    f'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({marks}) ORDER BY TABLE_NAME,INDEX_NAME,SEQ_IN_INDEX',names)
        for row in cur.fetchall():
            index=result[row['TABLE_NAME']]['indexes'].setdefault(row['INDEX_NAME'],{'columns':[],'unique':not row['NON_UNIQUE']})
            index['columns'].append(row['COLUMN_NAME'])
        cur.execute('SELECT TABLE_NAME,CONSTRAINT_NAME,REFERENCED_TABLE_NAME FROM information_schema.REFERENTIAL_CONSTRAINTS '
                    f'WHERE CONSTRAINT_SCHEMA=DATABASE() AND (TABLE_NAME IN ({marks}) OR REFERENCED_TABLE_NAME IN ({marks}))',names+names)
        for row in cur.fetchall():
            if row['TABLE_NAME'] not in result or row['REFERENCED_TABLE_NAME'] not in schema.catalog():
                raise RuntimeError('External table references a project table; migration left it untouched')
            result[row['TABLE_NAME']]['fks'].append(row)
    return result


def mapped(table,column):return RENAMES.get(table,{}).get(column,column)


def column_matches(row,column):
    default=str(row['COLUMN_DEFAULT']).lower() if row['COLUMN_DEFAULT'] is not None else None
    extra=row['EXTRA'].lower()
    return (schema.type_signature(row['COLUMN_TYPE'])==column.data_type and (row['IS_NULLABLE']=='YES')==column.nullable
        and default==column.default and row['COLUMN_COMMENT']==column.comment
        and ('auto_increment' in extra)==('auto_increment' in column.sql.lower())
        and ('on update current_timestamp(6)' in extra)==('on update current_timestamp(6)' in column.sql.lower()))


def plan(connection):
    state=inspect(connection);steps=[];fk_steps=[]
    for name,spec in schema.catalog().items():
        old=state.get(name)
        if old is None:steps.append(Step(table=name,sql=spec.ddl,reason='创建缺失的规范表'));continue
        if old['engine']!='InnoDB' or old['comment'] not in (spec.marker,spec.comment,''):
            raise RuntimeError('Unrecognized existing table '+name)
        if not old['comment'] and name!='msr_v1_watch_symbol':raise RuntimeError('Unmarked existing table '+name)
        columns={mapped(name,row['COLUMN_NAME']):row for row in old['columns']}
        if len(columns)!=len(old['columns']) or set(columns)-set(spec.by_name):raise RuntimeError('Unexpected columns in '+name)
        missing=set(spec.by_name)-set(columns)-{'id','create_time','update_time','is_deleted'}-ADDITIONS.get(name,set())
        if missing:raise RuntimeError('Missing business columns in '+name+': '+','.join(sorted(missing)))
        for key,row in columns.items():
            if schema.type_signature(row['COLUMN_TYPE'])!=spec.by_name[key].data_type:
                raise RuntimeError('Refusing business type conversion '+name+'.'+key)
        old_primary=old['indexes'].get('PRIMARY',{}).get('columns',[])
        old_primary=[mapped(name,key) for key in old_primary]
        permitted=[['id'],*spec.unique.values()]
        if old_primary not in permitted:raise RuntimeError('Unrecognized primary key '+name)
        if old_primary!=['id'] and any('auto_increment' in row['EXTRA'].lower() for row in old['columns']):
            raise RuntimeError('Unrecognized existing auto increment '+name)
        for fk in old['fks']:
            fk_steps.append(Step(table=name,sql='ALTER TABLE '+schema.quote(name)+' DROP FOREIGN KEY '+schema.quote(fk['CONSTRAINT_NAME']),reason='移除物理外键，保留关联字段与索引'))
        clauses=[]
        for index,column in enumerate(spec.columns):
            row=columns.get(column.name)
            position=' FIRST' if index==0 else ' AFTER '+schema.quote(spec.columns[index-1].name)
            if row is None:clauses.append('ADD COLUMN '+schema.quote(column.name)+' '+column.sql+position)
            elif row['COLUMN_NAME']!=column.name:
                clauses.append('CHANGE COLUMN '+schema.quote(row['COLUMN_NAME'])+' '+schema.quote(column.name)+' '+column.sql+position)
            elif not column_matches(row,column) or row['ORDINAL_POSITION']!=index+1:
                clauses.append('MODIFY COLUMN '+schema.quote(column.name)+' '+column.sql+position)
        if old_primary!=['id']:
            clauses.extend(['DROP PRIMARY KEY','ADD PRIMARY KEY (`id`)'])
        desired={'PRIMARY':['id'],**spec.unique,**spec.indexes}
        available={key:dict(value,columns=[mapped(name,column) for column in value['columns']]) for key,value in old['indexes'].items() if key!='PRIMARY'}
        for key,value in list(available.items()):
            if key in desired:
                if value['columns']!=desired[key]:raise RuntimeError('Unexpected index columns '+name+'.'+key)
                continue
            matches=[new for new,fields in desired.items() if new!='PRIMARY' and fields==value['columns'] and (new in spec.unique)==value['unique']]
            if matches:
                new=matches[0]
                if new in available:clauses.append('DROP INDEX '+schema.quote(key))
                else:
                    clauses.append('RENAME INDEX '+schema.quote(key)+' TO '+schema.quote(new));available[new]=value
                del available[key]
            elif value['unique']:raise RuntimeError('Unexpected business unique constraint '+name+'.'+key)
            elif not key.startswith('idx_'):
                new=('idx_legacy_'+key)[:64]
                clauses.append('RENAME INDEX '+schema.quote(key)+' TO '+schema.quote(new));available[new]=value;del available[key]
        for key,fields in {**spec.unique,**spec.indexes}.items():
            if key not in available:
                prefix='ADD UNIQUE KEY ' if key in spec.unique else 'ADD KEY '
                clauses.append(prefix+schema.quote(key)+' ('+','.join(schema.quote(field) for field in fields)+')')
        if old['comment']!=spec.comment:clauses.append("COMMENT='"+spec.comment.replace("'","''")+"'")
        if clauses:steps.append(Step(table=name,sql='ALTER TABLE '+schema.quote(name)+'\n  '+',\n  '.join(clauses),reason='统一自增主键、业务唯一键、中文注释和 UTC 审计字段'))
        if name=='msr_v1_watch_symbol' and 'is_deleted' not in columns:
            steps.append(Step(table=name,sql='UPDATE `msr_v1_watch_symbol` SET `is_deleted`=IF(`active`=0,1,0),`update_time`=`update_time`',reason='保留原关注名单的移除状态'))
        if name=='msr_v1_resource' and old['next_id']:
            if clauses:steps.append(Step(table=name,sql='ALTER TABLE `msr_v1_resource` AUTO_INCREMENT='+str(int(old['next_id'])),reason='保留原资源版本的下一个自增值'))
    fingerprint=sha256('\n'.join(table.ddl for table in schema.catalog().values()).encode()).hexdigest()
    return Plan(ddl_sha256=fingerprint,tables=list(schema.catalog()),steps=fk_steps+steps)


def encode(value):
    if isinstance(value,datetime):return {'$datetime':value.isoformat(timespec='microseconds')}
    if isinstance(value,date):return {'$date':value.isoformat()}
    if isinstance(value,Decimal):return {'$decimal':str(value)}
    if isinstance(value,bytes):return {'$bytes':base64.b64encode(value).decode()}
    return value


def decode(value):
    if not isinstance(value,dict):return value
    if '$datetime' in value:return datetime.fromisoformat(value['$datetime'])
    if '$date' in value:return date.fromisoformat(value['$date'])
    if '$decimal' in value:return Decimal(value['$decimal'])
    if '$bytes' in value:return base64.b64decode(value['$bytes'])
    raise ValueError('Invalid backup scalar')


def row_bytes(row):return json.dumps([encode(value) for value in row],ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()+b'\n'


def backup(connection,destination):
    destination=Path(destination).resolve();destination.mkdir(parents=True,exist_ok=False)
    state=inspect(connection);manifest={'version':1,'created_at':datetime.now(timezone.utc).isoformat(),'tables':{}}
    with connection.cursor() as cur:
        cur.execute('SELECT DATABASE()');manifest['database']=cur.fetchone()[0]
        connection.commit()
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ');cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
        for name,table in state.items():
            columns=[row['COLUMN_NAME'] for row in table['columns']]
            primary=table['indexes']['PRIMARY']['columns']
            cur.execute('SHOW CREATE TABLE '+schema.quote(name));ddl=cur.fetchone()[1]
            cur.execute('SELECT '+','.join(schema.quote(key) for key in columns)+' FROM '+schema.quote(name)+' ORDER BY '+','.join(schema.quote(key) for key in primary))
            digest=sha256();count=0
            with gzip.open(destination/(name+'.jsonl.gz'),'wb') as output:
                while rows:=cur.fetchmany(500):
                    for row in rows:
                        raw=row_bytes(row);output.write(raw);digest.update(raw);count+=1
            manifest['tables'][name]={'columns':columns,'primary':primary,'ddl':ddl,'rows':count,'sha256':digest.hexdigest()}
        connection.commit()
    (destination/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf8')
    return manifest


def verify_backup(destination):
    destination=Path(destination);manifest=json.loads((destination/'manifest.json').read_text(encoding='utf8'))
    for name,table in manifest['tables'].items():
        digest=sha256();count=0
        with gzip.open(destination/(name+'.jsonl.gz'),'rb') as source:
            for line in source:digest.update(line);count+=1
        if count!=table['rows'] or digest.hexdigest()!=table['sha256']:raise RuntimeError('Backup checksum failed '+name)
    return manifest


def verify_rows(connection,manifest,*,canonical=True):
    results={}
    with connection.cursor() as cur:
        for name,table in manifest['tables'].items():
            columns=[mapped(name,key) if canonical else key for key in table['columns']]
            primary=[mapped(name,key) if canonical else key for key in table['primary']]
            cur.execute('SELECT '+','.join(schema.quote(key) for key in columns)+' FROM '+schema.quote(name)+' ORDER BY '+','.join(schema.quote(key) for key in primary))
            digest=sha256();count=0
            while rows:=cur.fetchmany(500):
                for row in rows:digest.update(row_bytes(row));count+=1
            if count!=table['rows'] or digest.hexdigest()!=table['sha256']:
                raise RuntimeError('Business data changed during migration '+name)
            results[name]={'rows':count,'sha256':digest.hexdigest(),'unchanged':True}
    return results


REFERENCES=[
 ('observation',['context_id'],'context',['context_id']),('event',['context_id'],'context',['context_id']),
 ('evidence',['report_hash'],'report',['report_hash']),('hypothesis',['report_hash'],'report',['report_hash']),
 ('hypothesis_evidence',['report_hash','hypothesis_key'],'hypothesis',['report_hash','hypothesis_key']),
 ('hypothesis_evidence',['report_hash','evidence_key'],'evidence',['report_hash','evidence_key']),
 ('schedule_slot',['context_id'],'context',['context_id']),
 ('forward_outcome',['market_date','slot_key'],'schedule_slot',['market_date','slot_key']),
 ('rating_publication',['resource_revision'],'resource',['id']),
 ('rating_card',['resource_revision'],'rating_publication',['resource_revision']),
 ('rating_day',['resource_revision','symbol'],'rating_card',['resource_revision','symbol']),
 ('analysis_job',['result_revision','result_key'],'resource',['id','resource_key']),
 ('research_event',['resource_revision'],'resource',['id']),
 ('research_event',['fact_id'],'research_fact',['id'])]


def verify_relations(connection,*,legacy=False):
    state=inspect(connection);counts={}
    with connection.cursor() as cur:
        for child,left,parent,right in REFERENCES:
            child='msr_v1_'+child;parent='msr_v1_'+parent
            if child not in state or parent not in state:continue
            if legacy and parent=='msr_v1_resource' and 'revision_id' in {row['COLUMN_NAME'] for row in state[parent]['columns']}:
                right=['revision_id' if value=='id' else value for value in right]
            join=' AND '.join('c.'+schema.quote(a)+'=p.'+schema.quote(b) for a,b in zip(left,right))
            available=' AND '.join('c.'+schema.quote(key)+' IS NOT NULL' for key in left)
            cur.execute('SELECT COUNT(*) FROM '+schema.quote(child)+' c LEFT JOIN '+schema.quote(parent)+' p ON '+join+
                        ' WHERE '+available+' AND p.'+schema.quote(right[0])+' IS NULL')
            count=cur.fetchone()[0];counts[child+'->'+parent]=count
            if count:raise RuntimeError('Orphan business references '+child+'->'+parent)
    return counts


def apply(connection,destination,*,on_step=None):
    migration=plan(connection)
    if not migration.steps:
        with connection.cursor() as cur:schema.verify(cur,migration.tables)
        return {'version':VERSION,'already_applied':True,'steps':0}
    with connection.cursor() as cur:
        locks=[]
        try:
            for name in ('sql-style-migration','research-job-worker','research-job-admission'):
                cur.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':',%s),0)",(name,))
                if cur.fetchone()!=(1,):raise RuntimeError('Stop project writers before applying the schema migration: '+name)
                locks.append(name)
            verify_relations(connection,legacy=True)
            manifest=backup(connection,destination);verify_backup(destination)
            (Path(destination)/'migration-plan.json').write_text(migration.model_dump_json(indent=2),encoding='utf8')
            cur.execute('SET SESSION lock_wait_timeout=10')
            for index,step in enumerate(migration.steps):
                if on_step:on_step(index+1,len(migration.steps),step)
                cur.execute(step.sql)
            connection.commit()
            schema.verify(cur,migration.tables)
            data=verify_rows(connection,manifest);relations=verify_relations(connection)
            report={'version':VERSION,'steps':len(migration.steps),'backup':str(Path(destination).resolve()),'tables':data,'relations':relations}
            cur.execute('INSERT INTO msr_v1_schema_migration (version,ddl_sha256,backup_path,report_json) VALUES (%s,%s,%s,%s) '
                        'ON DUPLICATE KEY UPDATE ddl_sha256=VALUES(ddl_sha256),backup_path=VALUES(backup_path),report_json=VALUES(report_json)',
                        (VERSION,migration.ddl_sha256,report['backup'],json.dumps(report,ensure_ascii=False,separators=(',',':'))))
            connection.commit()
            (Path(destination)/'migration-result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
            return report
        finally:
            if connection.open:
                for name in reversed(locks):cur.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':',%s))",(name,))


def restore_isolated(connection,destination):
    """Restore only into an empty, explicitly named disposable test database."""
    manifest=verify_backup(destination)
    with connection.cursor() as cur:
        cur.execute('SELECT DATABASE()');name=cur.fetchone()[0]
        if not name.startswith('quant_style_restore_test_'):raise ValueError('Backup restore is restricted to isolated test databases')
        cur.execute('SHOW TABLES')
        if cur.fetchall():raise ValueError('Restore target must be empty')
        cur.execute('SET FOREIGN_KEY_CHECKS=0')
        try:
            for table in manifest['tables'].values():cur.execute(table['ddl'])
            for name,table in manifest['tables'].items():
                columns=','.join(schema.quote(key) for key in table['columns']);marks=','.join(['%s']*len(table['columns']))
                with gzip.open(Path(destination)/(name+'.jsonl.gz'),'rt',encoding='utf8') as source:
                    rows=[]
                    for line in source:
                        rows.append(tuple(decode(value) for value in json.loads(line)))
                        if len(rows)>=500:cur.executemany('INSERT INTO '+schema.quote(name)+' ('+columns+') VALUES ('+marks+')',rows);rows=[]
                    if rows:cur.executemany('INSERT INTO '+schema.quote(name)+' ('+columns+') VALUES ('+marks+')',rows)
            connection.commit()
        finally:cur.execute('SET FOREIGN_KEY_CHECKS=1')
    return manifest
