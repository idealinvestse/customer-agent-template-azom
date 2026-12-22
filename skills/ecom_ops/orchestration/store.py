"""Transactional mission snapshots and per-step claims shared by local processes."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ecom_ops.agent_loop_controller import get_tool_timeout
from ecom_ops.model_router.local_inference import pool_id

from . import repositories
from .state import ACTIVE, MAX_AGE, MissionError, event, iso, runnable, settle

MAX_CONCURRENT = 4
PER_MISSION = 3
RETENTION = 7 * 86400
_NOT_FOUND = "Uppdraget finns inte eller är inte tillgängligt."


def coding_enabled(mode):
    return mode == "mock" or os.environ.get("AZOM_AGENT_CODING_ENABLED") == "1"


def workspace_worker_enabled(mode):
    return mode == "mock" or os.environ.get("AZOM_AGENT_WORKTREES_ENABLED") == "1"


def _encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Store:
    def __init__(self, base: Path):
        self.path = base / "missions.sqlite3"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise MissionError("Det gick inte att öppna uppdragskön.") from None
        if self.path.is_symlink():
            raise MissionError("Ogiltig lagringsplats för uppdrag.")
        with self.connect() as conn:
            # A simultaneous first open can return SQLITE_BUSY immediately
            # during the WAL transition, even with a nonzero busy timeout.
            for delay in (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, None):
                try:
                    if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                        if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                            raise MissionError("Uppdragskön kräver stöd för WAL.")
                    break
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if delay is None or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    time.sleep(delay)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS missions(
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, owner TEXT NOT NULL,
                    mode TEXT NOT NULL, status TEXT NOT NULL, updated REAL NOT NULL,
                    last_pick REAL NOT NULL, snapshot TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mission_schedule ON missions(status,mode,last_pick);
                CREATE INDEX IF NOT EXISTS mission_actor ON missions(actor,mode,updated);
                CREATE TABLE IF NOT EXISTS agent_sessions(
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, owner TEXT NOT NULL,
                    mode TEXT NOT NULL, updated REAL NOT NULL, snapshot TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS session_actor ON agent_sessions(actor,mode,updated);
                CREATE TABLE IF NOT EXISTS session_turns(
                    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
                    seq INTEGER NOT NULL,
                    mission_id TEXT UNIQUE NOT NULL REFERENCES missions(id),
                    PRIMARY KEY(session_id,seq)
                );
                CREATE TABLE IF NOT EXISTS session_requests(
                    digest TEXT PRIMARY KEY, intent TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS code_previews(
                    mission_id TEXT PRIMARY KEY REFERENCES missions(id) ON DELETE CASCADE,
                    expires REAL NOT NULL, changes TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS code_checkpoints(
                    mission_id TEXT PRIMARY KEY REFERENCES missions(id) ON DELETE CASCADE,
                    expires REAL NOT NULL, changes TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS code_drafts(
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    task_id TEXT NOT NULL, changes TEXT NOT NULL,
                    PRIMARY KEY(mission_id,task_id)
                );
                CREATE TABLE IF NOT EXISTS mission_images(
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    slot TEXT NOT NULL, png BLOB NOT NULL,
                    PRIMARY KEY(mission_id,slot)
                );
                CREATE TABLE IF NOT EXISTS commands(
                    digest TEXT PRIMARY KEY, intent TEXT NOT NULL,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE
                );
            """)

    @contextmanager
    def connect(self, *, write=False):
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            # File publication commits explicitly while the rollback guard is active.
            if write and db.in_transaction:
                db.commit()
        except sqlite3.Error:
            raise MissionError("Uppdragskön är inte tillgänglig. Försök igen.") from None
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def save(db, row):
        row["updated"] = time.time()
        if row.get("_coding") and row["status"] not in ACTIVE:
            # Drafts are only needed while a job is queued or running. A completed
            # job may keep a separate, hash-bound review preview until expiry.
            db.execute("DELETE FROM code_drafts WHERE mission_id=?", (row["id"],))
        db.execute(
            """INSERT INTO missions VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET status=excluded.status,
                       updated=excluded.updated, last_pick=excluded.last_pick, snapshot=excluded.snapshot""",
            (
                row["id"],
                row["actor"],
                row["owner"],
                row["mode"],
                row["status"],
                row["updated"],
                row["last_pick"],
                _encode(row),
            ),
        )

    @staticmethod
    def load(db, mid, *, actor=None, owner=None, mode=None):
        data = db.execute("SELECT snapshot FROM missions WHERE id=?", (mid,)).fetchone()
        if data:
            row = json.loads(data[0])
            if all(
                v is None or row[k] == v
                for k, v in (("actor", actor), ("owner", owner), ("mode", mode))
            ):
                return row
        raise MissionError(_NOT_FOUND)

    @staticmethod
    def previous(db, digest, intent, **scope):
        if not digest:
            return None
        command = db.execute(
            "SELECT intent,mission_id FROM commands WHERE digest=?", (digest,)
        ).fetchone()
        if not command:
            return None
        if intent != command[0]:
            raise MissionError("Begäran är redan använd för en annan åtgärd.")
        return Store.load(db, command[1], **scope)

    @staticmethod
    def remember(db, digest, intent, mid):
        if digest:
            db.execute("INSERT INTO commands VALUES (?,?,?)", (digest, intent, mid))

    @staticmethod
    def check_capacity(db, actor):
        count, own = db.execute(
            "SELECT count(*),sum(actor=?) FROM missions WHERE status IN ('queued','running','paused')",
            (actor,),
        ).fetchone()
        if count >= 24 or (own or 0) >= 8:
            raise MissionError("Kön är full. Avsluta eller avbryt ett tidigare uppdrag.")

    @staticmethod
    def maintain(db, now):
        for (blob,) in db.execute(
            "SELECT snapshot FROM missions WHERE status IN ('queued','running','paused')"
        ).fetchall():
            row = json.loads(blob)
            if settle(row, now):
                Store.save(db, row)
        db.execute("DELETE FROM code_previews WHERE expires<=?", (now,))
        db.execute("DELETE FROM code_checkpoints WHERE expires<=?", (now,))
        db.execute(
            "DELETE FROM mission_images WHERE mission_id IN (SELECT id FROM missions WHERE updated<?)",
            (now - RETENTION,),
        )
        # A session owns its history. Retire only archived sessions without
        # a checkout. Database maintenance never removes files or Git refs.
        db.execute(
            """DELETE FROM agent_sessions WHERE updated<?
            AND json_extract(snapshot, '$.archived')=1
            AND json_extract(snapshot, '$.workspace') IS NULL""",
            (now - RETENTION,),
        )
        db.execute(
            """DELETE FROM missions WHERE updated<? AND status NOT IN ('queued','running','paused')
            AND NOT EXISTS (SELECT 1 FROM session_turns WHERE mission_id=missions.id)""",
            (now - RETENTION,),
        )

    def visible(self, *, actor, owner, mode, limit):
        with self.connect() as db:
            rows = db.execute(
                """SELECT snapshot FROM missions WHERE actor=? AND mode=? AND (? IS NULL OR owner=?)
                   ORDER BY updated DESC LIMIT ?""",
                (actor, mode, owner, owner, max(1, min(100, limit))),
            ).fetchall()
            return [json.loads(data) for (data,) in rows]

    def has_work(self, mode, mid=None, *, allow_teams=True):
        with self.connect() as db:
            pins = db.execute(
                """SELECT json_extract(snapshot, '$._workspace.repositories')
                   FROM missions WHERE mode=? AND status IN ('queued','running')
                   AND (? IS NULL OR id=?) AND (? OR json_extract(snapshot, '$.team') IS NOT 1)
                   AND (? OR json_extract(snapshot, '$._workspace') IS NULL)
                   AND (? OR json_extract(snapshot, '$._coding') IS NULL)
                   AND (json_extract(snapshot, '$._local_pool') IS NULL OR json_extract(snapshot, '$._local_pool')=?)""",
                (
                    mode,
                    mid,
                    mid,
                    allow_teams,
                    workspace_worker_enabled(mode),
                    coding_enabled(mode),
                    pool_id(),
                ),
            )
            return any(
                raw is None or repositories.matches({"repositories": json.loads(raw)})
                for (raw,) in pins
            )

    def claim(self, mode, mid=None, *, allow_teams=True):
        """One short write transaction. No integration calls under the DB lock."""
        with self.connect(write=True) as db:
            now = time.time()
            rows = db.execute(
                """SELECT snapshot FROM missions WHERE status IN ('queued','running','paused')
                   ORDER BY last_pick ASC, updated ASC"""
            ).fetchall()
            occupied = 0
            candidate = None
            for (blob,) in rows:
                row = json.loads(blob)
                if settle(row, now):
                    self.save(db, row)
                tasks = row["tasks"]
                busy = sum(t["status"] == "running" for t in tasks)
                occupied += busy
                if (
                    candidate
                    or busy >= PER_MISSION
                    or row["mode"] != mode
                    or (row.get("team") and not allow_teams)
                    or (
                        row.get("_workspace")
                        and (
                            not workspace_worker_enabled(mode)
                            or not repositories.matches(row["_workspace"])
                        )
                    )
                    or (row.get("_coding") and not coding_enabled(mode))
                    or (row.get("_local_pool") and row["_local_pool"] != pool_id())
                    or row["status"] not in ACTIVE
                    or (mid and row["id"] != mid)
                ):
                    continue
                done = {t["id"] for t in tasks if t["status"] == "succeeded"}
                for t in tasks:
                    if runnable(t, done):
                        candidate = row, t
                        break
            if occupied >= MAX_CONCURRENT or candidate is None:
                return None
            row, task = candidate
            seconds = min(
                420.0
                if row.get("_coding")
                else 90.0
                if task.get("role")
                else min(60.0, get_tool_timeout(task["tool"])),
                row["created"] + MAX_AGE - now,
            )
            token = secrets.token_hex(16)
            task["lease"] = {"token": token, "until": now + seconds + 5, "deadline": now + seconds}
            task["status"] = "running"
            task["attempts"] += 1
            row.update(status="running", last_pick=now)
            if task.get("role"):
                event(row, f"{task['label']} påbörjade tur {task['turns'] + 1}.", task["id"])
            else:
                event(row, f"Kontroll startad, försök {task['attempts']}.", task["id"])
            self.save(db, row)
            return row, task

    def still_owned(self, mid, tid, token):
        with self.connect() as db:
            row = self.load(db, mid)
            return any(
                t["id"] == tid
                and t.get("lease", {}).get("token") == token
                and t["lease"]["deadline"] > time.time()
                for t in row["tasks"]
            )

    def reserve_call(self, mid, tid, token):
        """Reserve one actual model invocation, including a fallback, before egress."""
        from .protocol import MAX_CALLS
        from .turns import StopTurn

        with self.connect(write=True) as db:
            row = self.load(db, mid)
            task = next((t for t in row["tasks"] if t["id"] == tid), None)
            lease = task.get("lease", {}) if task else {}
            if (
                not row.get("team")
                or not task
                or not task.get("role")
                or lease.get("token") != token
                or task["status"] != "running"
                or row["status"] not in (*ACTIVE, "paused")
            ):
                raise StopTurn("access_revoked")
            if lease["deadline"] <= time.time():
                raise StopTurn("timeout")
            if row["collaboration"]["calls"] >= MAX_CALLS:
                raise StopTurn("budget_exhausted")
            lease["dispatched"] = True
            task["calls"] = task.get("calls", 0) + 1
            row["collaboration"]["calls"] += 1
            self.save(db, row)

    def record_spend(self, mid, tid, cost):
        # Even a late or cancelled response can carry a bill. Charge it
        # without granting the old worker permission to attach its output.
        with self.connect(write=True) as db:
            row = self.load(db, mid)
            c = row["collaboration"]
            c["cost_usd"] = round(c["cost_usd"] + cost, 8)
            # Task IDs include the planning epoch. A replaced task contributes
            # only to the overall bill, never to a later agent's statistics.
            for task in row["tasks"]:
                if task["id"] == tid:
                    task["cost_usd"] = round(task.get("cost_usd", 0.0) + cost, 8)
                    break
            self.save(db, row)

    def finish(self, mid, tid, token, result, elapsed):
        with self.connect(write=True) as db:
            row = self.load(db, mid)
            now = time.time()
            if settle(row, now):
                self.save(db, row)
            for task in row["tasks"]:
                if task["id"] == tid and task.get("lease", {}).get("token") == token:
                    lease = task.pop("lease")
                    task["elapsed_ms"] = max(0, round(elapsed * 1000))
                    if row.get("team") and task.get("role"):
                        from .team import commit
                        from .turns import failure

                        if "decision" in result and not lease.get("dispatched"):
                            result = failure("access_revoked")
                        if "decision" in result:
                            commit(row, task, result)
                        else:
                            task.update(result)
                            if task["code"] in (
                                "config",
                                "auth",
                                "rate_limit",
                                "timeout",
                                "unavailable",
                                "invalid_schema",
                                "model_not_distinct",
                            ):
                                task["failed_routes"].append(task["code"])
                            event(row, task["summary"], tid)
                    else:
                        task.update(result)
                        if row.get("project") and task["status"] == "succeeded":
                            task["read_at"] = iso(now)
                        event(row, task["summary"], tid)
                    settle(row, now)
                    self.save(db, row)
                    if row.get("session_id") and row["status"] == "completed":
                        from .sessions import advance_queue

                        advance_queue(db, row)
                    return True
            return False
