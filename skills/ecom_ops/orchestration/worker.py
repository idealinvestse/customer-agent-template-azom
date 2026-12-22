"""Bounded local execution. SQLite arbitrates the same tasks across processes."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from ecom_ops.read_scheduler import ReadTask, guard_reads, run_reads
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.config import data_dir_path

from . import project, specialists
from .service import enabled, mode, models_enabled, source_authorized
from .store import MAX_CONCURRENT, Store

_log = logging.getLogger(__name__)


class _Stopped(Exception):
    pass


def _failure(code, message):
    return {"status": "failed", "level": "unknown", "code": code, "summary": message}


def _run(store: Store, row, task):
    if row.get("_coding"):
        # A coding job may publish verified files. Never grant that power to a read task.
        from .coding import execute

        execute(store, row, task)
        return
    token = task["lease"]["token"]
    mid, tid = row["id"], task["id"]
    context = {t["id"]: t for t in row["tasks"] if t["id"] in task["depends_on"]}

    def invoke():
        # This can run much later than claim if another turn filled the read pool.
        if not source_authorized(row) or not store.still_owned(mid, tid, token):
            return _failure("access_revoked", "Behörighet eller uppdrag har ändrats.")
        if task.get("role"):
            from .turns import execute

            if not row.get("team"):
                return _failure("invalid_task", "Okänd uppgift.")
            return execute(store, row, task)
        if row.get("project"):
            return project.execute(row, task, store.path.parent, context)
        return specialists.execute(
            dict(task, target=row.get("target")),
            site_id=row["site_id"],
            actor=row["actor"],
            context=context,
        )

    timeout = task["lease"]["deadline"] - time.time()

    def check_claim():
        if time.time() < task["lease"]["deadline"] and not store.still_owned(mid, tid, token):
            raise _Stopped

    try:
        with guard_reads(check_claim):
            outcome = run_reads([ReadTask(invoke, timeout)])[0]
    except _Stopped:
        return
    if outcome.timed_out:
        result = _failure("timeout", "Tidsgränsen för steget nåddes.")
    elif outcome.error or not isinstance(outcome.value, dict):
        result = _failure("read_failed", "Kontrollen kunde inte genomföras.")
    elif not source_authorized(row):
        result = _failure("access_revoked", "Behörighet eller driftläge har ändrats.")
    elif task.get("role") and "decision" in outcome.value:
        result = outcome.value
    else:
        result = {k: outcome.value[k] for k in ("status", "code", "level", "summary")}
    if not row.get("project") and ("decision" in result or result.get("status") == "succeeded"):
        try:
            target = specialists.validate_site(row["site_id"], row["actor"])
        except (ValueError, PermissionError):
            target = None
        if not target or target != row.get("target"):
            result = _failure("target_changed", "Kontrollera sajtens koppling och behörigheter.")
    store.finish(mid, tid, token, result, outcome.elapsed_s)


def _dispatch(store, mid, run_mode, stop_at, stop, executor):
    pending = set()
    while not stop.is_set() and time.monotonic() < stop_at:
        if not enabled() or mode() != run_mode:
            break
        while len(pending) < MAX_CONCURRENT and not stop.is_set() and time.monotonic() < stop_at:
            claimed = store.claim(run_mode, mid, allow_teams=models_enabled())
            if claimed is None:
                break
            pending.add(executor.submit(_run, store, *claimed))
        if pending:
            done, pending = wait(
                pending,
                timeout=max(0.0, min(0.25, stop_at - time.monotonic())),
                return_when=FIRST_COMPLETED,
            )
            for future in done:
                future.result()
        elif not store.has_work(run_mode, mid, allow_teams=models_enabled()):
            break
        else:
            # Another process owns the available steps, or an expired worker
            # has not yet reached its lease deadline.
            stop.wait(max(0.0, min(0.2, stop_at - time.monotonic())))


def drive(store: Store, mid: str, run_mode: str, timeout: float):
    # A caller's wait timeout limits observation and new dispatch only. A
    # claimed task keeps its own deadline and can checkpoint after we return.
    pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="mission-cli")
    try:
        _dispatch(store, mid, run_mode, time.monotonic() + max(0, timeout), threading.Event(), pool)
    finally:
        pool.shutdown(wait=False)


class _Dispatcher:
    def __init__(self, base: Path):
        self.base = base
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._serve, name="mission-scheduler", daemon=True)

    def _serve(self):
        store = None
        maintenance = 0.0
        with ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT, thread_name_prefix="mission-step"
        ) as pool:
            while not self.stop.is_set():
                self.wake.clear()
                try:
                    if (self.base / "missions.sqlite3").is_file() and not env_flag(
                        "AZOM_DISABLE_BACKGROUND_WORKERS"
                    ):
                        store = store or Store(self.base)
                        if time.monotonic() >= maintenance:
                            with store.connect(write=True) as db:
                                store.maintain(db, time.time())
                            maintenance = time.monotonic() + 60
                        if enabled() and store.has_work(mode(), allow_teams=models_enabled()):
                            _dispatch(store, None, mode(), float("inf"), self.stop, pool)
                except Exception as exc:
                    _log.warning("Mission scheduler interrupted (%s)", type(exc).__name__)
                self.wake.wait(timeout=3)


_LOCK = threading.Lock()
_POOLS: dict[Path, _Dispatcher] = {}


def start_workers(data_dir: Path | None = None):
    """Lazy on first use, or at daemon start for queued jobs from earlier processes."""
    if env_flag("AZOM_DISABLE_BACKGROUND_WORKERS") or not enabled():
        return
    base = data_dir_path(data_dir).resolve()
    with _LOCK:
        pool = _POOLS.get(base)
        if not pool or not pool.thread.is_alive():
            pool = _POOLS[base] = _Dispatcher(base)
            pool.thread.start()
        else:
            pool.wake.set()


def shutdown_workers():
    with _LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        pool.stop.set()
        pool.wake.set()
    for pool in pools:
        pool.thread.join(2.0)
