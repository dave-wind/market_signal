"""Explicit imports of immutable context snapshots and research reports into MySQL."""
from __future__ import annotations

from datetime import date, datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sql" / "research_v1.sql"
PREFIX = "msr_v1_"
COLUMNS = {
    "context": "context_id as_of_utc market_date mode data_status payload_json",
    "observation": ("context_id ordinal_no category series_key session_key observed_at_utc "
                    "period_date value_num unit freshness source_name detail_json"),
    "event": "context_id ordinal_no category title observed_at_utc event_date source_name source_url detail_json",
    "report": ("report_hash report_key title as_of_utc market_date file_name file_sha256 page_count "
               "publication_date summary payload_json"),
    "evidence": "report_hash evidence_key evidence_kind statement_text source_name source_url observed_at_utc page_number",
    "hypothesis": "report_hash hypothesis_key statement_text falsifier",
    "hypothesis_evidence": "report_hash hypothesis_key evidence_key",
}
EVIDENCE_KINDS = {"fact", "rule_result", "source_observation", "limitation"}
PRIMARY_KEYS = {
    "context": ["context_id"], "observation": ["context_id", "ordinal_no"],
    "event": ["context_id", "ordinal_no"], "report": ["report_hash"],
    "evidence": ["report_hash", "evidence_key"], "hypothesis": ["report_hash", "hypothesis_key"],
    "hypothesis_evidence": ["report_hash", "hypothesis_key", "evidence_key"],
}


def connect_from_env(*,operation_timeout=20):
    """Read local connection parameters, keeping credentials out of project files."""
    import pymysql

    user = os.getenv("MARKET_SIGNAL_DB_USER")
    db = os.getenv("MARKET_SIGNAL_DB_NAME")
    if not user or not db:
        raise ValueError("Set MARKET_SIGNAL_DB_USER and MARKET_SIGNAL_DB_NAME")
    if type(operation_timeout) is not int or not 5<=operation_timeout<=1800:raise ValueError('Invalid database operation timeout')
    return pymysql.connect(
        host=os.getenv("MARKET_SIGNAL_DB_HOST", "127.0.0.1"),
        port=int(os.getenv("MARKET_SIGNAL_DB_PORT", "3306")),
        user=user, password=os.getenv("MARKET_SIGNAL_DB_PASSWORD", ""), database=db,
        connect_timeout=5, read_timeout=operation_timeout, write_timeout=operation_timeout, charset="utf8mb4", autocommit=False,
        init_command="SET time_zone = '+00:00'",
    )


def _verify_tables(cursor, *, allow_missing=False, definitions=COLUMNS, keys=PRIMARY_KEYS):
    from . import db_schema
    names=[]
    for key,fields in definitions.items():
        name=PREFIX+key
        spec=db_schema.catalog()[name]
        if not set(fields.split()).issubset(spec.by_name):
            raise RuntimeError("Incompatible research column mapping: "+name)
        if keys[key] not in [spec.primary,*spec.unique.values()]:
            raise RuntimeError("Incompatible research business key mapping: "+name)
        names.append(name)
    return db_schema.verify(cursor,names,allow_missing=allow_missing)


def initialize_schema(connection, *, ddl_path=SCHEMA_PATH, definitions=COLUMNS, keys=PRIMARY_KEYS):
    """Create canonical missing tables. Existing legacy tables require explicit migration."""
    from . import db_schema
    return db_schema.initialize(connection,[PREFIX+key for key in definitions])


def _serialize(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _digest(serialized):
    return sha256(serialized.encode("utf-8")).hexdigest()


def _time(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Research timestamps require a timezone offset")
    return stamp.astimezone(timezone.utc).replace(tzinfo=None)


def _date(value):
    return date.fromisoformat(value) if value is not None else None


def _text(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing text: {key}")
    return value


def _key(row, key):
    value = _text(row, key)
    if len(value) > 100:
        raise ValueError(f"Identifier too long: {key}")
    return value


def _table_rows():
    return {key: [] for key in COLUMNS}


def _observation_rows(context, context_id):
    rows = []
    units = {q["symbol"]: ("index_points" if q.get("kind") == "index" else "USD") for q in context["quotes"]}

    def add(category, key, point, value, unit, source, session=None, day=None):
        if value is not None and (isinstance(value, bool) or not math.isfinite(float(value))):
            raise ValueError(f"Invalid value for {key}")
        rows.append((context_id, len(rows), category, key, session, _time(point.get("as_of")),
                     _date(day), value, unit, point.get("freshness"), source, _serialize(point)))

    for quote in context["quotes"]:
        for session in ("regular", "pre_market", "post_market", "overnight"):
            point = quote.get(session)
            if point:
                add("quote", quote["symbol"], point, point.get("last_price"), units[quote["symbol"]],
                    quote.get("source"), session)
    point = context.get("sentiment")
    if point:
        add("sentiment", "longbridge_us_temperature", point, point.get("value"), "0–100", point.get("source"))
    for row in context.get("temperature_history", []):
        stamp = {"as_of": row.get("timestamp"), **row}
        day = row.get("date") or (row.get("timestamp") or "")[:10] or None
        add("daily_history", "longbridge_us_temperature", stamp, row.get("temperature"), "0–100",
            "Longbridge", day=day)
    for point in context.get("supplementary", []):
        add("supplementary", point["id"], point, point.get("value"), point.get("unit"),
            point.get("source"), day=point.get("session_date"))
    sectors = context.get("sectors", {})
    for theme in sectors.get("themes", []):
        add("industry_theme", theme["id"], theme, theme["return_pct"], "%", sectors["model_version"],
            session=sectors["session"], day=sectors.get("market_date"))
    for symbol, minutes in sorted(context.get("event_minutes", {}).items()):
        for minute in minutes:
            point = {"as_of": minute["timestamp"], **minute}
            add("event_minute", symbol, point, minute.get("price"), units.get(symbol), context.get("source"))
    feature = context.get("analysis")
    if feature and feature.get("id"):
        add("computed", feature["id"], feature, feature.get("value"), feature.get("unit"), feature.get("model_version"))
    for series in context.get("macro_series", {}).get("series", []):
        point = {**series, "as_of": series.get("fetched_at"), "freshness": series.get("status")}
        add("macro_monthly", series["id"], point, series.get("value"), series.get("unit"),
            series.get("source"), day=series.get("period"))
    watch = context.get("market_watch")
    if watch:
        add("market_watch", watch["scope"], watch, None, "state", watch["model_version"])
    for symbol, signal in sorted(context.get("stock_signals", {}).items()):
        add("stock_signal", symbol, signal, signal.get("score"), "0–100", signal["model_version"],
            day=signal.get("score_date"))
    return rows


def _context_rows(context):
    payload = _serialize(context)
    context_id = _digest(payload)
    rows = _table_rows()
    rows["context"].append((context_id, _time(_text(context, "as_of")), _date(_text(context, "market_date")),
                            _text(context, "mode"), _text(context, "status"), payload))
    rows["observation"] = _observation_rows(context, context_id)
    macro = [event for day in context.get("economic_calendar", {}).get("days", []) for event in day["events"]]
    for category, items in (("macro", macro), ("calendar", context.get("calendar", {}).get("events", [])),
                            ("news", context.get("news", [])), ("lead", context.get("leads", []))):
        for item in items:
            rows["event"].append((context_id, len(rows["event"]), category, _text(item, "title"),
                                  _time(item.get("published_at") or item.get("timestamp")),
                                  _date(item.get("event_date")), item.get("source"),
                                  item.get("source_url") or item.get("url"), _serialize(item)))
    return rows


def _dossier_rows(dossier):
    if dossier.get("version") != 1 or not isinstance(dossier.get("reports"), list) or not dossier["reports"]:
        raise ValueError("Expected version 1 dossier with reports")
    rows = _table_rows()
    for report in dossier["reports"]:
        payload = _serialize(report)
        report_hash = _digest(payload)
        file_hash = report.get("sha256")
        if file_hash is not None and not re.fullmatch("[0-9a-fA-F]{64}", file_hash):
            raise ValueError("Invalid source document SHA-256")
        rows["report"].append((report_hash, _key(report, "id"), _text(report, "title"),
                               _time(_text(report, "as_of")), _date(report.get("market_date")),
                               report.get("file_name"), file_hash, report.get("page_count"),
                               _date(report.get("publication_date")), _text(report, "summary"), payload))
        evidence_keys = set()
        for fact in report["evidence"]:
            key = _key(fact, "id")
            if key in evidence_keys or fact["kind"] not in EVIDENCE_KINDS:
                raise ValueError("Duplicate evidence ID or unsupported evidence kind")
            evidence_keys.add(key)
            page = fact.get("page")
            if page is not None and (type(page) is not int or page < 1 or page > (report.get("page_count") or page)):
                raise ValueError("Evidence page outside document")
            rows["evidence"].append((report_hash, key, fact["kind"], _text(fact, "statement"),
                                     _text(fact, "source"), _text(fact, "source_url"),
                                     _time(fact.get("observed_at")), page))
        hypothesis_keys = set()
        for hypothesis in report["hypotheses"]:
            key = _key(hypothesis, "id")
            if key in hypothesis_keys:
                raise ValueError("Duplicate hypothesis ID")
            hypothesis_keys.add(key)
            links = hypothesis["evidence_ids"]
            if not isinstance(links, list) or not links or len(set(links)) != len(links) or set(links) - evidence_keys:
                raise ValueError("Hypotheses require distinct evidence references in the same report")
            rows["hypothesis"].append((report_hash, key, _text(hypothesis, "statement"),
                                       _text(hypothesis, "falsifier")))
            rows["hypothesis_evidence"].extend((report_hash, key, ref) for ref in links)
    return rows


def _insert_rows(cursor, rows):
    """Insert in the caller's transaction. Hash keys identify immutable versions."""
    for key, records in rows.items():
        if not records:
            continue
        columns = COLUMNS[key].split()
        placeholders = ",".join(["%s"] * len(columns))
        first = columns[0]
        cursor.executemany(
            f"INSERT INTO {PREFIX}{key} ({','.join(columns)}) VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {first}={first}", records)


def _import(connection, rows):
    # Run against a dedicated connection. A normalized snapshot or whole dossier
    # is one transaction, including evidence links, even with autocommit enabled.
    try:
        connection.begin()
        with connection.cursor() as cursor:
            _verify_tables(cursor)
            _insert_rows(cursor, rows)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return {key: len(records) for key, records in rows.items() if records}


def import_context(connection, context):
    """Import a normalized context. The count is covered rows, including duplicates."""
    rows = _context_rows(context)
    return {"context_id": rows["context"][0][0], "covered_rows": _import(connection, rows)}


def import_dossier(connection, dossier):
    """Import reports, source evidence, hypotheses and their links atomically."""
    rows = _dossier_rows(dossier)
    return {"report_hashes": [row[0] for row in rows["report"]], "covered_rows": _import(connection, rows)}
