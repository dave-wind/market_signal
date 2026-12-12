"""Run collection independently of FastAPI; expose a small password-free status file."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from time import monotonic, sleep

from .collection import CollectionPolicy, CollectionWorker, NY
from .forward_outcomes import ForwardOutcomeEvaluator, MODEL_VERSION
from .observation_store import ObservationStore
from .research_db import connect_from_env


WORK = Path(__file__).resolve().parents[1] / "work"
STATUS_FILE = WORK / "observation_status.json"
SCHEDULE_FILE = WORK.parent / "config" / "observation.json"


def load_policy():
    options = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
    options["morning_time"] = time.fromisoformat(options["morning_time"])
    return CollectionPolicy(**options)


@contextmanager
def _worker_lock(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "observation_worker.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("An observation worker already holds the local lock") from exc
        # Closing the handle releases the lock, including after process exit.
        yield


def _publish(report):
    report = {**report, "updated_at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid()}
    fd, path = tempfile.mkstemp(prefix="observation-status-", suffix=".tmp", dir=STATUS_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, allow_nan=False)
        for attempt in range(4):
            try:
                os.replace(path, STATUS_FILE)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                sleep(0.05)
    finally:
        Path(path).unlink(missing_ok=True)
    return report


def evaluate_batch(store, provider, limit=10, stop_before=None):
    evaluator = ForwardOutcomeEvaluator(provider)
    counters = {"observed": 0, "ineligible": 0, "pending": 0}
    today = datetime.now(NY).date()
    for slot in store.outcome_candidates(today, limit, MODEL_VERSION):
        # One calendar read and at most six bar reads per candidate.
        now = datetime.now(timezone.utc)
        reserve = timedelta(seconds=max(120, 7 * provider.timeout + 30))
        if stop_before and now + reserve >= stop_before:
            break
        outcomes = evaluator.evaluate(slot["context"], slot["pending_horizons"], now,
                                      scheduled_at=slot["scheduled_at"], expires_at=slot["expires_at"])
        for horizon, result in outcomes.items():
            saved = store.store_outcome(slot["market_date"], slot["slot_key"], horizon, result)
            counters[saved["status"]] += 1
    return counters


def run_worker(once=False):
    import pymysql
    from .study import capture_study_context, context_provider

    provider = context_provider()
    worker = CollectionWorker(provider.trading_days, capture_study_context, policy=load_policy())
    evaluation = {}
    next_evaluation = 0.0
    state = {}
    with _worker_lock(WORK):
        try:
            while True:
                try:
                    # Each tick obtains a new session, so idle periods and DB
                    # restarts do not leave the collector holding a stale session.
                    with connect_from_env() as connection:
                        store = ObservationStore(connection)
                        tick = worker.tick(store)
                        now = datetime.now(timezone.utc)
                        upcoming = [datetime.fromisoformat(s["scheduled_at"]) for s in tick["slots"]
                                    if s.get("status") == "pending"]
                        earliest = min(upcoming, default=None)
                        if (monotonic() >= next_evaluation and tick["status"] != "calendar_unavailable"
                                and (earliest is None or earliest > now + timedelta(minutes=2))):
                            evaluation = evaluate_batch(store, provider, limit=2, stop_before=earliest)
                            next_evaluation = monotonic() + 3600
                        state = {"state": "running", "tick": tick, "evaluation": evaluation, **store.status()}
                    delay = max(1, min(60, tick["retry_after_seconds"]))
                except (pymysql.Error, OSError, RuntimeError) as exc:
                    # Deliberately omit driver messages, connection details and inputs.
                    state = {"state": "retry", "error": type(exc).__name__, "evaluation": evaluation}
                    delay = 30
                    if once:
                        _publish(state)
                        raise
                if once:
                    return _publish({**state, "state": "stopped", "run_mode": "once"})
                _publish(state)
                sleep(delay)
        except KeyboardInterrupt:
            return _publish({**state, "state": "stopped"})
