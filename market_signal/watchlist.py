"""Local research selections. No broker watchlist mutations."""
import logging
from datetime import UTC, datetime, date
from pydantic import BaseModel
from pymysql import MySQLError

from .research_db import connect_from_env
from .resource_store import ResourceUnavailable
from .study import context_provider


class Followed(BaseModel):
    symbol: str
    name: str
    sector: str | None = None
    automatic_until: date | None = None


def initialize(conn):
    from . import db_schema
    db_schema.initialize(conn,['msr_v1_watch_symbol'])
    with conn.cursor() as cur:
        cur.executemany("INSERT IGNORE INTO msr_v1_watch_symbol (symbol,name,active) VALUES (%s,%s,1)",
                        [("NVDA.US","英伟达"),("WMT.US","沃尔玛"),("KO.US","可口可乐")])
    conn.commit()


def representatives():
    """A manual selection or tombstone always wins. Preserve the original observation for scoring."""
    from .sector_tracking import observations
    try:
        return [Followed(symbol=p.symbol,name=p.name,sector=p.sector,automatic_until=due)
                for _,p,_,_,due in observations(datetime.now(UTC),active=True)]
    except (LookupError,ValueError,ResourceUnavailable,OSError):
        logging.getLogger('market_signal.discovery').warning('Representative list unavailable')
        return []


def list_followed():
    try:
        with connect_from_env() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol,name,active,is_deleted FROM msr_v1_watch_symbol ORDER BY symbol")
            rows=cur.fetchall()
        automatic={item.symbol:item for item in representatives()}
        manual=[Followed(symbol=s,name=n,sector=automatic[s].sector if s in automatic else None)
                for s,n,active,deleted in rows if active and not deleted]
        managed={r[0] for r in rows}
        return manual+[item for s,item in automatic.items() if s not in managed]
    except (OSError, MySQLError, ValueError) as exc:
        raise ResourceUnavailable("本地研究关注表不可用。") from exc


def follow(symbol, active=True):
    meta = context_provider().security_metadata(symbol) if active else None
    automatic=not active and any(s.symbol==symbol for s in representatives())
    with connect_from_env() as conn, conn.cursor() as cur:
        if active:
            cur.execute("INSERT INTO msr_v1_watch_symbol (symbol,name,active,is_deleted) VALUES (%s,%s,1,0) "
                        "ON DUPLICATE KEY UPDATE active=1,is_deleted=0,name=%s", (symbol,meta["name"],meta["name"]))
        elif automatic:
            cur.execute("INSERT INTO msr_v1_watch_symbol (symbol,name,active,is_deleted) VALUES (%s,%s,0,1) "
                        "ON DUPLICATE KEY UPDATE active=0,is_deleted=1",(symbol,symbol))
        else:
            cur.execute("UPDATE msr_v1_watch_symbol SET active=0,is_deleted=1 WHERE symbol=%s", (symbol,))
        conn.commit()
    return list_followed()
