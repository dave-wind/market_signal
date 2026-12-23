"""Collect on the server clock. GET requests for the model only read MySQL."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import os
from threading import Event, Thread
from time import monotonic

from pydantic import BaseModel, Field

from . import research_service as service
from .market_context import ROOT
from .macro_regime import KEY, Regime, PolicyNews, build_regime, policy_reading
from .resource_store import read_resource, update_on_change
from .study import context_provider
from .regime_statistics import daily_study
from . import research_jobs
from .futu_macro import scheduled_monitor
from .macro_assessment import assessment

log = logging.getLogger("uvicorn.error")


class Schedule(BaseModel):
    active_interval_seconds: int = Field(ge=30, le=300)
    inactive_interval_seconds: int = Field(ge=60, le=1800)
    policy_interval_seconds: int = Field(ge=60, le=3600)
    news_poll_seconds: int = Field(default=60, ge=30, le=300)


def policy():
    item = policy_reading(context_provider().policy_news(), datetime.now(timezone.utc))
    return PolicyNews(reading=item).model_dump(mode="json")


def collect(schedule, calendar, futu):
    jobs = {"context": service.market_context, "macro": service.macro, "history": daily_study,
            "board": service.themes, "policy": lambda: read_resource("fedwatch-news:v1", policy, PolicyNews,
                                                                    schedule.policy_interval_seconds)}
    results = {"calendar": calendar, "futu": futu}
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="macro-source") as pool:
        futures = {name: pool.submit(fn) for name, fn in jobs.items()}
        for name, future in futures.items():
            try:
                results[name] = future.result()
            except Exception as exc:
                log.warning("Macro source %s failed (%s)", name, type(exc).__name__)
                results[name] = {}
    now = datetime.now(timezone.utc)
    return build_regime(**results, now=now).model_dump(mode="json")


def run(stop, schedule):
    _sample_loop(stop, schedule)


def _sample_loop(stop, schedule):
    heartbeat = schedule.active_interval_seconds
    next_public = 0
    next_quality = 0
    next_crypto = 0
    while not stop.is_set():
        started = monotonic()
        try:
            calendar = service.calendar()
            from .event_research import archive_calendar
            archive_calendar(calendar)
        except Exception as exc:
            log.warning("Macro calendar failed (%s)", type(exc).__name__)
            calendar = {}
        try:
            monitor = scheduled_monitor(calendar, heartbeat)
        except Exception as exc:
            log.warning("Futu monitor failed (%s)", type(exc).__name__)
            monitor = {}
        try:
            # Economic releases refresh without a page visit or a paid rating run.
            macro = assessment(calendar)
            from .macro_factors import refresh, trigger_review
            from .factor_research import refresh as refresh_research
            refresh_research()
            factors = refresh(macro, calendar, monitor.get('latest_quotes'))
            trigger_review(factors)
            from . import forward_checks
            forward_checks.refresh(factors)
        except Exception as exc:
            log.warning('Macro assessment refresh failed (%s)',type(exc).__name__)
        try:
            data = update_on_change(KEY, lambda _: collect(schedule, calendar, monitor), Regime, heartbeat - 5,
                lambda last: last.get("futu_analyzed_at") == monitor.get("analyzed_at"),
                source_as_of=lambda row: datetime.fromisoformat(row["as_of"]))
            heartbeat = (schedule.active_interval_seconds if data["session"] in {"regular", "pre_market", "unknown"}
                         else schedule.inactive_interval_seconds)
        except Exception as exc:
            log.warning("Macro snapshot failed (%s)", type(exc).__name__)
        if monotonic() >= next_quality:
            from .price_quality import scheduled_tick
            try:
                scheduled_tick()
                next_quality = monotonic() + 900
            except Exception as exc:
                log.warning('Daily price quality refresh failed (%s)',type(exc).__name__)
                next_quality = monotonic() + 60
        if monotonic() >= next_crypto:
            from .crypto_market import refresh_all, POLL_SECONDS
            try:
                refresh_all()
            except Exception as exc:
                log.warning('Crypto observations refresh failed (%s)',type(exc).__name__)
            next_crypto = monotonic() + POLL_SECONDS
        if monotonic() >= next_public:
            from .public_finance import MARKET_POLL, refresh_market
            from .company_review import refresh_all
            interval = MARKET_POLL
            for reader in (refresh_market, refresh_all):
                try:
                    reader()
                except Exception as exc:
                    log.warning('Public research %s failed (%s)',reader.__name__,type(exc).__name__)
                    interval = 300
            next_public=monotonic()+interval
        delay = min(heartbeat, schedule.news_poll_seconds) - (monotonic() - started)
        if monitor.get("next_calendar_at"):
            until_event = datetime.fromisoformat(monitor["next_calendar_at"]) - datetime.now(timezone.utc)
            delay = min(delay, until_event.total_seconds())
        stop.wait(max(1, delay))


@asynccontextmanager
async def lifespan(app):
    stop = Event()
    worker = None
    trend_worker = None
    reconciliation = None
    briefings = None
    questions = None
    session_feed = None
    discovery = None
    job_service = None
    if os.getenv("MARKET_SIGNAL_DB_NAME"):
        research_jobs.initialize()
        from . import rating_history
        rating_history.initialize()
        from . import event_store
        event_store.initialize()
        if os.getenv("MARKET_SIGNAL_EXTERNAL_JOB_WORKER") != "1":
            from .job_worker import WorkerService
            job_service=WorkerService()
            job_service.start()
        config = Schedule.model_validate_json((ROOT / "config/macro_collector.json").read_bytes())
        worker = Thread(target=run, args=(stop, config), name="macro-collector", daemon=True)
        worker.start()
        from .turning_monitor import collect_loop
        trend_worker = Thread(target=collect_loop, args=(stop,), name="short-trend-collector", daemon=True)
        trend_worker.start()
        from .research_prices import collect_loop as reconcile_prices
        reconciliation=Thread(target=reconcile_prices,args=(stop,),name='price-reconciliation',daemon=True)
        reconciliation.start()
        from .sector_schedule import collect_loop as sector_loop
        briefings=Thread(target=sector_loop,args=(stop,),name='sector-briefings',daemon=True)
        briefings.start()
        from .feishu_questions import collect_loop as question_loop
        questions=Thread(target=question_loop,args=(stop,),name='feishu-questions',daemon=True)
        questions.start()
        from .session_board import collect_loop as session_loop
        session_feed = Thread(target=session_loop, args=(stop,), name="us-session-feed", daemon=True)
        session_feed.start()
        from .sector_discovery import collect_loop as discovery_loop
        discovery = Thread(target=discovery_loop,args=(stop,),name='sector-samples',daemon=True)
        discovery.start()
    try:
        yield
    finally:
        stop.set()
        if briefings:
            import asyncio
            await asyncio.to_thread(briefings.join,10)
        if job_service:
            job_service.stop_event.set()
        if questions:
            import asyncio
            await asyncio.to_thread(questions.join,10)
        if session_feed:
            import asyncio
            await asyncio.to_thread(session_feed.join,10)
        if discovery:
            import asyncio
            await asyncio.to_thread(discovery.join,10)
        if worker:
            import asyncio
            await asyncio.to_thread(worker.join, 30)
        if trend_worker:
            import asyncio
            await asyncio.to_thread(trend_worker.join, 10)
        if reconciliation:
            import asyncio
            await asyncio.to_thread(reconciliation.join,10)
        if job_service:
            import asyncio
            await asyncio.to_thread(job_service.join, 10)
