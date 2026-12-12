"""Canonical SQL is the schema source of truth; business mappings omit audit columns."""
from functools import lru_cache
from pathlib import Path
import re

from pydantic import BaseModel, model_validator

ROOT=Path(__file__).resolve().parents[1]
PREFIX='msr_v1_'


def quote(name):
    if not re.fullmatch(r'[a-zA-Z0-9_]+',name):raise ValueError('Invalid SQL identifier')
    return '`'+name+'`'


def type_signature(value):
    value=value.lower().strip()
    value=re.sub(r'\b(bigint|int|tinyint|smallint|mediumint)\(\d+\)',r'\1',value)
    return re.sub(r'\s+',' ',value)


class Column(BaseModel):
    name: str
    sql: str
    comment: str

    @property
    def data_type(self):
        return type_signature(re.match(r'[a-z]+(?:\([^)]*\))?(?: unsigned)?',self.sql)[0])

    @property
    def nullable(self):return 'not null' not in self.sql.lower()

    @property
    def default(self):
        match=re.search(r"\bdefault\s+('[^']*'|\S+)",self.sql,re.I)
        return match[1].strip("'").lower() if match else None


class Table(BaseModel):
    name: str
    ddl: str
    comment: str
    marker: str
    columns: list[Column]
    primary: list[str]
    unique: dict[str,list[str]]
    indexes: dict[str,list[str]]

    @property
    def by_name(self):return {column.name:column for column in self.columns}

    @model_validator(mode='after')
    def style(self):
        if not self.name.startswith(PREFIX) or self.primary!=['id']:raise ValueError('Canonical tables require an id primary key')
        if not {'id','create_time','update_time'}.issubset(self.by_name):raise ValueError('Missing common audit columns')
        if 'foreign key' in self.ddl.lower():raise ValueError('Foreign keys are not permitted')
        if any(not column.comment for column in self.columns):raise ValueError('Every column needs a Chinese comment')
        return self


def parse_ddl(text):
    result=[]
    for statement in text.split(';'):
        statement=statement.strip()
        if not statement:continue
        match=re.fullmatch(r'CREATE TABLE IF NOT EXISTS `(\w+)`\s*\((.*)\)\s*ENGINE=(.*)',statement,re.S)
        if not match:raise ValueError('Unsupported canonical DDL')
        name,body,options=match.groups()
        comment=re.search(r"COMMENT='([^']*)'",options)[1]
        marker=re.search(r'\[(market_signal:[\w:]+)\]',comment)[1]
        columns=[];primary=[];unique={};indexes={}
        for line in body.splitlines():
            line=line.strip().rstrip(',')
            if not line:continue
            field=re.match(r'`(\w+)`\s+(.+)',line)
            if field:
                field_name,definition=field.groups()
                description=re.search(r"COMMENT '([^']*)'",definition)[1]
                columns.append(Column(name=field_name,sql=definition,comment=description));continue
            fields=re.findall(r'`(\w+)`',line)
            if line.startswith('PRIMARY KEY'):primary=fields
            elif line.startswith('UNIQUE KEY'):unique[fields[0]]=fields[1:]
            elif line.startswith('KEY'):indexes[fields[0]]=fields[1:]
            else:raise ValueError('Unsupported table constraint')
        result.append(Table(name=name,ddl=statement+';',comment=comment,marker=marker,columns=columns,primary=primary,unique=unique,indexes=indexes))
    return result


@lru_cache
def catalog():
    tables=[]
    for path in sorted((ROOT/'scripts/sql').glob('*.sql')):tables.extend(parse_ddl(path.read_text(encoding='utf8')))
    if len({table.name for table in tables})!=len(tables):raise ValueError('Duplicate schema definitions')
    return {table.name:table for table in tables}


def verify(cursor,names,*,allow_missing=False):
    specs={name:catalog()[name] for name in names};names=tuple(names)
    placeholders=','.join(['%s']*len(names))
    cursor.execute('SELECT TABLE_NAME,ENGINE,TABLE_COMMENT FROM information_schema.TABLES '
                   f'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({placeholders})',names)
    found=set()
    for name,engine,comment in cursor.fetchall():
        if name not in specs or engine!='InnoDB' or comment!=specs[name].comment:
            raise RuntimeError('Unexpected existing research table: '+name+'; run db migrate-style for legacy tables')
        found.add(name)
    if not allow_missing and found!=set(names):raise RuntimeError('Research schema incomplete; run db init')
    cursor.execute('SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_COMMENT,EXTRA,COLUMN_DEFAULT '
                   f'FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({placeholders}) ORDER BY TABLE_NAME,ORDINAL_POSITION',names)
    columns={name:[] for name in found}
    for name,column,kind,nullable,comment,extra,default in cursor.fetchall():
        if name not in found:continue
        columns[name].append(column);expected=specs[name].by_name.get(column)
        if expected is None or type_signature(kind)!=expected.data_type or (nullable=='YES')!=expected.nullable or comment!=expected.comment:
            raise RuntimeError('Incompatible research columns: '+name+'.'+column)
        actual_default=str(default).lower() if default is not None else None
        if actual_default!=expected.default:raise RuntimeError('Incompatible column default: '+name+'.'+column)
        if column=='id' and 'auto_increment' not in extra.lower():raise RuntimeError('Research id must auto increment')
        if column=='update_time' and 'on update current_timestamp(6)' not in extra.lower():raise RuntimeError('Missing update_time audit behavior')
    for name in found:
        if columns[name]!=[column.name for column in specs[name].columns]:raise RuntimeError('Incompatible research columns: '+name)
    cursor.execute('SELECT TABLE_NAME,INDEX_NAME,COLUMN_NAME FROM information_schema.STATISTICS '
                   f'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({placeholders}) AND NON_UNIQUE=0 ORDER BY TABLE_NAME,INDEX_NAME,SEQ_IN_INDEX',names)
    indexes={name:{} for name in found}
    for name,index,column in cursor.fetchall():indexes[name].setdefault(index,[]).append(column)
    for name in found:
        if indexes[name].get('PRIMARY')!=['id']:raise RuntimeError('Incompatible research primary key: '+name)
        if indexes[name]!={'PRIMARY':['id'],**specs[name].unique}:raise RuntimeError('Incompatible research business unique keys: '+name)
    cursor.execute('SELECT TABLE_NAME,CONSTRAINT_NAME FROM information_schema.REFERENTIAL_CONSTRAINTS '
                   f'WHERE CONSTRAINT_SCHEMA=DATABASE() AND TABLE_NAME IN ({placeholders})',names)
    if cursor.fetchall():raise RuntimeError('Physical foreign keys are not permitted')
    return found


def initialize(connection,names):
    names=tuple(name if name.startswith(PREFIX) else PREFIX+name for name in names)
    with connection.cursor() as cursor:
        found=verify(cursor,names,allow_missing=True)
        for name in names:
            if name not in found:cursor.execute(catalog()[name].ddl)
        verify(cursor,names)
    connection.commit()
    return {'tables':len(names),'created':len(names)-len(found)}
