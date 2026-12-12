"""MySQL persistence for fixed-time samples and versioned forward observations."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from . import research_db


DDL_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sql" / "research_observation.sql"
NY = ZoneInfo("America/New_York")
DEFINITIONS = {
    "schedule_slot": "market_date slot_key scheduled_at_utc expires_at_utc slot_status context_id",
    "forward_outcome": ("market_date slot_key horizon model_version status target_date evaluated_at_utc "
                        "excess_vs_sector_pp excess_vs_market_pp sector_excess_vs_market_pp detail_json"),
}
KEYS = {"schedule_slot": ["market_date", "slot_key"],
        "forward_outcome": ["market_date", "slot_key", "horizon", "model_version"]}
METRICS = ("excess_vs_sector_pp", "excess_vs_market_pp", "sector_excess_vs_market_pp")
HORIZONS = (1, 5, 20)


@contextmanager
def _transaction(connection):
    try:
        connection.begin()
        with connection.cursor() as cursor:
            yield cursor
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def initialize_observation_schema(connection):
    """Create only missing collector-owned tables after verifying the research schema."""
    from . import db_schema
    with connection.cursor() as cur:research_db._verify_tables(cur)
    return db_schema.initialize(connection,[research_db.PREFIX+key for key in DEFINITIONS])



def _utc_db(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("An offset-aware instant is required")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _utc(value):
    return value.replace(tzinfo=timezone.utc)


def _check_limit(limit):
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")


class ObservationStore:
    """Each call uses a short transaction on a dedicated DB-API connection."""

    def __init__(self, connection):
        self.connection = connection
        with _transaction(connection) as cur:
            research_db._verify_tables(cur)
            research_db._verify_tables(cur, definitions=DEFINITIONS, keys=KEYS)

    def ensure_slots(self, slots):
        records = []
        for slot in slots:
            start, end = slot["scheduled_at"], slot["expires_at"]
            row = (slot["market_date"], slot["slot_key"], _utc_db(start), _utc_db(end))
            if (not isinstance(row[1], str) or not 1 <= len(row[1]) <= 64 or row[2] >= row[3]
                    or start.astimezone(NY).date() != row[0] or end.astimezone(NY).date() != row[0]):
                raise ValueError("Invalid observation slot")
            records.append(row)
        if records:
            with _transaction(self.connection) as cur:
                # First registration freezes that date/key's schedule across restarts.
                cur.executemany(
                    "INSERT INTO msr_v1_schedule_slot (market_date,slot_key,scheduled_at_utc,expires_at_utc) "
                    "VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE slot_key=slot_key", sorted(records))

    def expire_slots(self, now):
        with _transaction(self.connection) as cur:
            cur.execute("UPDATE msr_v1_schedule_slot SET slot_status='missed' "
                        "WHERE slot_status='pending' AND expires_at_utc<=%s", (_utc_db(now),))
            return cur.rowcount

    def last_slot_date(self):
        with _transaction(self.connection) as cur:
            cur.execute("SELECT MAX(market_date) FROM msr_v1_schedule_slot")
            return cur.fetchone()[0]

    def slot_status(self, market_date, slot_key):
        with _transaction(self.connection) as cur:
            cur.execute("SELECT slot_status FROM msr_v1_schedule_slot WHERE market_date=%s AND slot_key=%s",
                        (market_date, slot_key))
            row = cur.fetchone()
            return row[0] if row else None

    def store_report(self, market_date, slot_key, report):
        from .collection import capture_issue

        with _transaction(self.connection) as cur:
            cur.execute("SELECT slot_status,context_id,scheduled_at_utc,expires_at_utc FROM msr_v1_schedule_slot "
                        "WHERE market_date=%s AND slot_key=%s FOR UPDATE", (market_date, slot_key))
            row = cur.fetchone()
            if not row:
                raise ValueError("Unknown observation slot")
            status, context_id, start, end = row
            if status != "pending":
                return {"status": status, "context_id": context_id, "inserted": False}
            now = datetime.now(timezone.utc)
            if now >= _utc(end):
                cur.execute("UPDATE msr_v1_schedule_slot SET slot_status='missed' WHERE market_date=%s AND slot_key=%s",
                            (market_date, slot_key))
                return {"status": "missed", "context_id": None, "inserted": False}
            issue = capture_issue(report, _utc(start), _utc(end), now)
            if issue:
                return {"status": "pending", "context_id": None, "inserted": False, "reason": issue}
            rows = research_db._context_rows(report)
            research_db._insert_rows(cur, rows)
            context_id = rows["context"][0][0]
            status = "partial" if report["status"] == "partial" else "captured"
            cur.execute("UPDATE msr_v1_schedule_slot SET slot_status=%s, context_id=%s "
                        "WHERE market_date=%s AND slot_key=%s", (status, context_id, market_date, slot_key))
            return {"status": status, "context_id": context_id, "inserted": True}

    def outcome_candidates(self, as_of_date: date, limit=100, model_version="nvda-sector-forward/1.0.0"):
        """Oldest checks first, skipping horizons that cannot have matured yet."""
        _check_limit(limit)
        with _transaction(self.connection) as cur:
            cur.execute(
                "SELECT s.market_date,s.slot_key,s.context_id,s.scheduled_at_utc,s.expires_at_utc,"
                "GROUP_CONCAT(CAST(h.n AS CHAR) ORDER BY h.n) AS horizons FROM msr_v1_schedule_slot s "
                "CROSS JOIN (SELECT 1 AS n UNION ALL SELECT 5 UNION ALL SELECT 20) h "
                "LEFT JOIN msr_v1_forward_outcome o ON o.market_date=s.market_date AND o.slot_key=s.slot_key "
                "AND o.horizon=h.n AND o.model_version=%s WHERE s.context_id IS NOT NULL "
                "AND DATE_ADD(s.market_date, INTERVAL h.n DAY)<=%s AND (o.status IS NULL OR o.status='pending') "
                "GROUP BY s.market_date,s.slot_key,s.context_id,s.scheduled_at_utc,s.expires_at_utc "
                "ORDER BY MIN(COALESCE(o.evaluated_at_utc,'1000-01-01')),s.market_date,s.slot_key LIMIT %s",
                (model_version, as_of_date, limit))
            batch = cur.fetchall()
            if not batch:
                return []
            ids = tuple({row[2] for row in batch})
            cur.execute("SELECT context_id,payload_json FROM msr_v1_context WHERE context_id IN (" +
                        ",".join(["%s"] * len(ids)) + ")", ids)
            payloads = {key: json.loads(raw) for key, raw in cur.fetchall()}
        return [{"market_date": day, "slot_key": slot, "context_id": key, "context": payloads[key],
                 "scheduled_at": _utc(start), "expires_at": _utc(end),
                 "pending_horizons": [int(h) for h in horizons.split(",")]}
                for day, slot, key, start, end, horizons in batch]

    def store_outcome(self, market_date, slot_key, horizon, result):
        status = result["status"]
        version = result["model_version"]
        if (type(horizon) is not int or horizon not in HORIZONS or result.get("horizon_sessions", horizon) != horizon
                or status not in {"observed", "pending", "ineligible"}):
            raise ValueError("Unknown horizon or outcome status")
        if not isinstance(version, str) or not 1 <= len(version) <= 100:
            raise ValueError("Missing outcome model version")
        target = research_db._date(result.get("target_date"))
        evaluated = research_db._time(result["evaluated_at"])
        if evaluated is None or target is not None and target <= market_date:
            raise ValueError("Invalid outcome date")
        metrics = tuple(result.get(key) for key in METRICS)
        if (any(value is not None and (isinstance(value, bool) or not math.isfinite(value)) for value in metrics)
                or status == "observed" and (target is None or None in metrics
                                            or target > _utc(evaluated).astimezone(NY).date())):
            raise ValueError("Incomplete or invalid observed outcome")
        pk = (market_date, slot_key, horizon, version)
        fields = (status, target, evaluated, *metrics, research_db._serialize(result))
        with _transaction(self.connection) as cur:
            # Serialize outcome writers on the existing parent even on the first attempt.
            cur.execute("SELECT context_id FROM msr_v1_schedule_slot WHERE market_date=%s AND slot_key=%s FOR UPDATE",
                        (market_date, slot_key))
            slot = cur.fetchone()
            if not slot or slot[0] is None:
                raise ValueError("Forward outcomes require a captured slot")
            cur.execute("SELECT status,evaluated_at_utc FROM msr_v1_forward_outcome "
                        "WHERE market_date=%s AND slot_key=%s AND horizon=%s AND model_version=%s FOR UPDATE", pk)
            previous = cur.fetchone()
            if previous and (previous[0] != "pending" or previous[1] > evaluated):
                return {"status": previous[0], "written": False}
            if previous:
                cur.execute("UPDATE msr_v1_forward_outcome SET status=%s,target_date=%s,evaluated_at_utc=%s,"
                            "excess_vs_sector_pp=%s,excess_vs_market_pp=%s,sector_excess_vs_market_pp=%s,"
                            "detail_json=%s WHERE market_date=%s AND slot_key=%s AND horizon=%s AND model_version=%s",
                            (*fields, *pk))
            else:
                cur.execute("INSERT INTO msr_v1_forward_outcome "
                            "(market_date,slot_key,horizon,model_version,status,target_date,evaluated_at_utc,"
                            "excess_vs_sector_pp,excess_vs_market_pp,sector_excess_vs_market_pp,detail_json) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (*pk, *fields))
        return {"status": status, "written": True}

    def status(self, limit=20):
        _check_limit(limit)
        with _transaction(self.connection) as cur:
            cur.execute("SELECT slot_status,COUNT(*) FROM msr_v1_schedule_slot GROUP BY slot_status")
            slot_counts = dict(cur.fetchall())
            cur.execute("SELECT status,COUNT(*) FROM msr_v1_forward_outcome GROUP BY status")
            outcome_counts = dict(cur.fetchall())
            cur.execute("SELECT market_date,slot_key,scheduled_at_utc,expires_at_utc,slot_status,context_id "
                        "FROM msr_v1_schedule_slot WHERE scheduled_at_utc<=UTC_TIMESTAMP(6) "
                        "ORDER BY scheduled_at_utc DESC LIMIT %s", (limit,))
            recent_slots = [{"market_date": day.isoformat(), "slot_key": key, "scheduled_at": _utc(start).isoformat(),
                             "expires_at": _utc(end).isoformat(), "status": status, "context_id": context_id}
                            for day, key, start, end, status, context_id in cur.fetchall()]
            cur.execute("SELECT market_date,slot_key,horizon,detail_json FROM msr_v1_forward_outcome "
                        "ORDER BY evaluated_at_utc DESC, market_date,slot_key,horizon LIMIT %s", (limit,))
            recent_outcomes = [{"market_date": day.isoformat(), "slot_key": key, "horizon": h,
                                "result": json.loads(raw)} for day, key, h, raw in cur.fetchall()]
            cur.execute("SELECT c.market_date,o.category,o.series_key,o.observed_at_utc,o.period_date,"
                        "o.value_num,o.unit,o.source_name,JSON_UNQUOTE(JSON_EXTRACT(o.detail_json,'$.phase')),"
                        "JSON_UNQUOTE(JSON_EXTRACT(o.detail_json,'$.signal')) FROM msr_v1_observation o "
                        "JOIN msr_v1_context c USING(context_id) WHERE o.category IN ('market_watch','stock_signal') "
                        "ORDER BY o.observed_at_utc DESC,o.series_key LIMIT %s", (limit,))
            recent_signals = [{"market_date": day.isoformat(), "category": category, "series": series,
                               "as_of": _utc(stamp).isoformat() if stamp else None,
                               "score_date": period.isoformat() if period else None,
                               "value": value, "unit": unit, "model_version": model,
                               "phase": phase, "signal": signal}
                              for day, category, series, stamp, period, value, unit, model, phase, signal in cur.fetchall()]
        return {"slot_counts": slot_counts, "outcome_counts": outcome_counts,
                "recent_slots": recent_slots, "recent_outcomes": recent_outcomes,
                "recent_signals": recent_signals}
