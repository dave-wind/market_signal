"""Local research database configuration and maintenance commands."""
import json
import os
import sys
from datetime import date,datetime,timezone
from uuid import uuid4
from getpass import getpass
from pathlib import Path

from pydantic import Field

from .context_archive import read_context_capture
from .models import StrictModel
from .research_db import connect_from_env, import_context, import_dossier, initialize_schema

CONFIG = Path(__file__).resolve().parents[1] / "config" / "database.json"


class DatabaseSettings(StrictModel):
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1)
    user: str | None = Field(default=None, min_length=1)


def configure(commands):
    parser = commands.add_parser("db", help="Manage the local research database")
    parser.add_argument("--user", help="MySQL user (or set MARKET_SIGNAL_DB_USER)")
    actions = parser.add_subparsers(dest="db_action", required=True)
    actions.add_parser("init", help="Create missing research tables")
    actions.add_parser("reports", help="List imported research reports")
    migrate=actions.add_parser('migrate-style',help='Plan or explicitly apply the backed-up SQL style migration')
    migrate.add_argument('--apply',action='store_true')
    migrate.add_argument('--backup-dir',type=Path)
    actions.add_parser('validate-schema',help='Validate canonical structure and logical references')
    observe = actions.add_parser("observe", help="Run the market sampling worker")
    observe.add_argument("--once", action="store_true", help="Run one clock-driven tick and exit")
    actions.add_parser("status", help="Read scheduled capture and outcome counts")
    evaluate = actions.add_parser("evaluate", help="Evaluate matured forward returns for captured slots")
    evaluate.add_argument("--limit", type=int, default=10, help="Maximum number of sampled slots to check")
    for name in ("import-capture", "import-dossier"):
        actions.add_parser(name).add_argument("file", type=Path)
    review = actions.add_parser("backfill-daily", help="Import a Longbridge daily capture and review saved ratings")
    review.add_argument("file", type=Path)
    review.add_argument("--start", required=True, type=date.fromisoformat)
    review.add_argument("--end", required=True, type=date.fromisoformat)
    review.add_argument("--output", type=Path)


def configure_database(user=None):
    config = DatabaseSettings.model_validate_json(CONFIG.read_bytes())
    for key, field in (("HOST", "host"), ("PORT", "port"), ("NAME", "database")):
        os.environ.setdefault("MARKET_SIGNAL_DB_" + key, str(getattr(config, field)))
    if user:
        os.environ["MARKET_SIGNAL_DB_USER"] = user
    elif config.user:
        os.environ.setdefault("MARKET_SIGNAL_DB_USER", config.user)
    if not os.getenv("MARKET_SIGNAL_DB_USER"):
        raise ValueError("Specify --user or set MARKET_SIGNAL_DB_USER")
    if "MARKET_SIGNAL_DB_PASSWORD" not in os.environ:
        if not sys.stdin.isatty():
            raise ValueError("Set MARKET_SIGNAL_DB_PASSWORD or use an interactive terminal")
        os.environ["MARKET_SIGNAL_DB_PASSWORD"] = getpass("Local MySQL password: ")


def run(args):
    configure_database(args.user)
    if args.db_action=='migrate-style':
        from . import db_migration
        with connect_from_env(operation_timeout=300) as connection:
            if not args.apply:return db_migration.plan(connection).model_dump(mode='json')
            destination=args.backup_dir or Path('work/db-backups')/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid4().hex[:8])
            return db_migration.apply(connection,destination)
    if args.db_action=='validate-schema':
        from . import db_schema,db_migration
        with connect_from_env() as connection,connection.cursor() as cur:
            tables=db_schema.verify(cur,db_schema.catalog())
            return {'tables':len(tables),'relations':db_migration.verify_relations(connection)}
    if args.db_action == "backfill-daily":
        from .rating_review import DailyCapture, import_daily, save_review
        if args.end < args.start or (args.end-args.start).days > 366:
            raise ValueError("Daily review supports an ordered range of at most one year")
        capture = DailyCapture.model_validate_json(args.file.read_bytes())
        imported = import_daily(capture)
        return {"imported":imported,"review":save_review(capture,args.start,args.end)}
    if args.db_action == "observe":
        from .observation_runner import run_worker
        return run_worker(once=args.once)
    with connect_from_env() as connection:
        if args.db_action == "init":
            from .watchlist import initialize as initialize_watchlist
            from .observation_store import initialize_observation_schema
            from .resource_store import initialize_resource_schema
            base = initialize_schema(connection)
            initialize_watchlist(connection)
            from .research_jobs import initialize as initialize_jobs
            initialize_jobs()
            from .rating_history import initialize as initialize_history
            initialize_history()
            from . import db_schema
            db_schema.initialize(connection,['msr_v1_schema_migration'])
            from .event_store import initialize as initialize_events
            initialize_events(connection)
            return {**base, "collection": initialize_observation_schema(connection),
                    "resources": initialize_resource_schema(connection)}
        if args.db_action in {"status", "evaluate"}:
            from .observation_store import ObservationStore
            store = ObservationStore(connection)
            if args.db_action == "status":
                return store.status()
            from .observation_runner import evaluate_batch
            from .study import context_provider
            return evaluate_batch(store, context_provider(), args.limit)
        if args.db_action == "import-capture":
            return import_context(connection, read_context_capture(args.file))
        if args.db_action == "import-dossier":
            return import_dossier(connection, json.loads(args.file.read_text(encoding="utf-8")))
        with connection.cursor() as cursor:
            cursor.execute("SELECT report_key, title, page_count, report_hash FROM msr_v1_report ORDER BY report_key, as_of_utc")
            return [dict(zip(("id", "title", "pages", "hash"), row)) for row in cursor.fetchall()]
