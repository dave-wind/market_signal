"""Local research selections. No broker watchlist mutations."""
from pydantic import BaseModel
from pymysql import MySQLError

from .research_db import connect_from_env
from .resource_store import ResourceUnavailable
from .study import context_provider


class Followed(BaseModel):
    symbol: str
    name: str


def initialize(conn):
    from . import db_schema
    db_schema.initialize(conn,['msr_v1_watch_symbol'])
    with conn.cursor() as cur:
        cur.executemany("INSERT IGNORE INTO msr_v1_watch_symbol (symbol,name,active) VALUES (%s,%s,1)",
                        [("NVDA.US","英伟达"),("WMT.US","沃尔玛"),("KO.US","可口可乐")])
    conn.commit()


def list_followed():
    try:
        with connect_from_env() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol,name FROM msr_v1_watch_symbol WHERE active=1 AND is_deleted=0 ORDER BY symbol")
            return [Followed(symbol=s,name=n) for s,n in cur.fetchall()]
    except (OSError, MySQLError, ValueError) as exc:
        raise ResourceUnavailable("本地研究关注表不可用。") from exc


def follow(symbol, active=True):
    meta = context_provider().security_metadata(symbol) if active else None
    with connect_from_env() as conn, conn.cursor() as cur:
        if active:
            cur.execute("INSERT INTO msr_v1_watch_symbol (symbol,name,active,is_deleted) VALUES (%s,%s,1,0) "
                        "ON DUPLICATE KEY UPDATE active=1,is_deleted=0,name=%s", (symbol,meta["name"],meta["name"]))
        else:
            cur.execute("UPDATE msr_v1_watch_symbol SET active=0,is_deleted=1 WHERE symbol=%s", (symbol,))
        conn.commit()
    return list_followed()
