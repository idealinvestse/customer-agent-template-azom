"""Durable SQLite WAL spend ledger & atomic budget reservations.

Preserves cumulative OpenRouter, Web Research, and i18n spend/usage counters
across ``telemetry.jsonl`` log rotation (``ops_gc``) and retention purges
(``Telemetry.purge_old_events``, ``cases.retention.purge_jsonl``), while
providing short-TTL atomic SQLite reservations so concurrent requests cannot
race past budget caps.

Reads are strictly lazy: if ``budget_ledger.sqlite3`` does not yet exist on
disk, read helpers return ``0.0`` / ``0`` without creating the file so test
harnesses that truncate unrotated ``telemetry.jsonl`` continue to work.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import secrets
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from ecom_ops import clock as wall_clock

_INIT_LOCKS_GUARD = threading.Lock()
_INIT_LOCKS: dict[Path, threading.RLock] = {}

_RESEARCH_SEARCH_ACTIONS = frozenset({"web_search_selected", "web_search"})
_RESEARCH_FETCH_ACTIONS = frozenset({"web_fetch_page", "web_fetch"})
_I18N_ACTIONS = frozenset({"llm_i18n_translate", "llm_i18n_critic", "llm_i18n_vision"})


def _lock_for(db_path: Path) -> threading.RLock:
    resolved = db_path.resolve()
    with _INIT_LOCKS_GUARD:
        lock = _INIT_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _INIT_LOCKS[resolved] = lock
        return lock


def _chmod_sqlite_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        cand = Path(f"{path}{suffix}")
        if cand.exists() and not cand.is_symlink():
            try:
                os.chmod(cand, 0o600)
            except OSError:
                pass


def _finite_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _classify_event(
    ev: dict[str, Any],
    *,
    raw_line: str = "",
) -> list[tuple[str, float, int, str, str, str, str, str]]:
    """Return ``(bucket, amount_usd, units, job_id, event_id, created_at, day, month)`` rows."""
    created_at = str(ev.get("created_at") or "").strip()
    day = created_at[:10] if len(created_at) >= 10 else ""
    month = created_at[:7] if len(created_at) >= 7 else ""
    raw_id = str(ev.get("id") or "").strip()
    if raw_id:
        ev_id = raw_id[:64]
    else:
        digest_src = raw_line or json.dumps(ev, sort_keys=True, ensure_ascii=False)
        ev_id = hashlib.sha256(digest_src.encode()).hexdigest()[:24]

    rows: list[tuple[str, float, int, str, str, str, str, str]] = []

    cost_usd = _finite_float(ev.get("cost_usd"), 0.0)
    if cost_usd != 0.0:
        rows.append(("openrouter", cost_usd, 0, "", ev_id, created_at, day, month))

    action = str(ev.get("action") or "")
    meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    cost_kind = str(meta.get("cost_kind") or "")
    is_cached = bool(meta.get("cached")) or cost_kind == "cached"
    summary_only = bool(meta.get("summary_only"))

    if action in (_RESEARCH_SEARCH_ACTIONS | _RESEARCH_FETCH_ACTIONS):
        if cost_kind not in {"mock", "cached", "summary"} and not summary_only and not is_cached:
            est_search = max(0.0, _finite_float(meta.get("estimated_search_usd"), 0.0))
            if est_search > 0.0:
                rows.append(("research_usd", est_search, 0, "", ev_id, created_at, day, month))
            try:
                units = max(1, int(round(_finite_float(ev.get("units"), 1.0))))
            except (TypeError, ValueError):
                units = 1
            unit_bucket = "research_query" if action in _RESEARCH_SEARCH_ACTIONS else "research_fetch"
            rows.append((unit_bucket, 0.0, units, "", ev_id, created_at, day, month))

    if action in _I18N_ACTIONS and cost_kind != "mock":
        est_i18n = max(0.0, _finite_float(meta.get("estimated_i18n_usd"), 0.0))
        job_id = str(meta.get("i18n_job_id") or "")
        rows.append(("i18n_usd", est_i18n, 0, job_id, ev_id, created_at, day, month))
        rows.append(("i18n_call", 0.0, 1, job_id, ev_id, created_at, day, month))

    return rows


class BudgetLedger:
    """Thread/process-safe SQLite WAL ledger + pre-flight budget reservations."""

    def __init__(self, *, db_path: Path, stream: str = "telemetry.jsonl") -> None:
        self.db_path = Path(db_path).resolve()
        self.stream = str(stream or "telemetry.jsonl")
        self._schema_ready = False

    @classmethod
    def for_telemetry_path(cls, telemetry_path: Path) -> BudgetLedger:
        target = Path(telemetry_path)
        return cls(
            db_path=target.parent / "budget_ledger.sqlite3",
            stream=target.name or "telemetry.jsonl",
        )

    def exists(self) -> bool:
        return not self.db_path.is_symlink() and self.db_path.is_file()

    @contextlib.contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        if self.db_path.is_symlink():
            raise OSError(f"Refusing symlinked budget ledger DB: {self.db_path}")
        if not readonly:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000;")
            if not readonly:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA synchronous = NORMAL;")
                self._ensure_schema(conn)
            yield conn
        finally:
            conn.close()
            if not readonly and self.db_path.exists():
                _chmod_sqlite_files(self.db_path)

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._schema_ready:
            return
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS archived_spend (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream TEXT NOT NULL,
                bucket TEXT NOT NULL,
                day TEXT NOT NULL DEFAULT '',
                month TEXT NOT NULL DEFAULT '',
                job_id TEXT NOT NULL DEFAULT '',
                event_id TEXT NOT NULL,
                amount_usd REAL NOT NULL DEFAULT 0.0,
                units INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                UNIQUE(stream, bucket, event_id)
            );
            CREATE INDEX IF NOT EXISTS idx_archived_stream_bucket_month
                ON archived_spend(stream, bucket, month);
            CREATE INDEX IF NOT EXISTS idx_archived_stream_bucket_day
                ON archived_spend(stream, bucket, day);
            CREATE TABLE IF NOT EXISTS reservations (
                token TEXT PRIMARY KEY,
                stream TEXT NOT NULL,
                bucket TEXT NOT NULL,
                amount_usd REAL NOT NULL DEFAULT 0.0,
                units INTEGER NOT NULL DEFAULT 0,
                day TEXT NOT NULL DEFAULT '',
                month TEXT NOT NULL DEFAULT '',
                job_id TEXT NOT NULL DEFAULT '',
                created_at_iso TEXT NOT NULL DEFAULT '',
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reservations_stream_bucket
                ON reservations(stream, bucket, expires_at);
            """
        )
        self._schema_ready = True

    def record_archived_events(self, lines: Sequence[str | dict[str, Any]]) -> int:
        """Roll up removed/rotated telemetry events idempotently into SQLite."""
        rows_to_insert: list[tuple[str, str, str, str, str, str, float, int, str]] = []
        for item in lines:
            raw_line = ""
            if isinstance(item, dict):
                ev = item
            else:
                raw_line = str(item or "").strip()
                if not raw_line:
                    continue
                try:
                    loaded = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(loaded, dict):
                    continue
                ev = loaded
            for bucket, amount_usd, units, job_id, ev_id, created_at, day, month in _classify_event(
                ev, raw_line=raw_line
            ):
                rows_to_insert.append(
                    (self.stream, bucket, day, month, job_id, ev_id, amount_usd, units, created_at)
                )

        if not rows_to_insert:
            return 0

        with _lock_for(self.db_path), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """
                INSERT OR IGNORE INTO archived_spend(
                    stream, bucket, day, month, job_id, event_id, amount_usd, units, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            conn.commit()
        return len(rows_to_insert)

    def sum_openrouter(self, *, since_iso: str = "") -> float:
        """Return archived OpenRouter spend plus active in-flight reservations."""
        if not self.exists():
            return 0.0
        now_ts = wall_clock.now().timestamp()
        try:
            with _lock_for(self.db_path), self._connect(readonly=True) as conn:
                if since_iso:
                    arch = conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0)
                        FROM archived_spend
                        WHERE stream = ? AND bucket = 'openrouter'
                          AND (created_at = '' OR created_at >= ?)
                        """,
                        (self.stream, since_iso),
                    ).fetchone()[0]
                    res = conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0)
                        FROM reservations
                        WHERE stream = ? AND bucket = 'openrouter' AND expires_at > ?
                          AND (created_at_iso = '' OR created_at_iso >= ?)
                        """,
                        (self.stream, now_ts, since_iso),
                    ).fetchone()[0]
                else:
                    arch = conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0)
                        FROM archived_spend
                        WHERE stream = ? AND bucket = 'openrouter'
                        """,
                        (self.stream,),
                    ).fetchone()[0]
                    res = conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0)
                        FROM reservations
                        WHERE stream = ? AND bucket = 'openrouter' AND expires_at > ?
                        """,
                        (self.stream, now_ts),
                    ).fetchone()[0]
            return float(arch or 0.0) + float(res or 0.0)
        except sqlite3.Error:
            return 0.0

    def research_totals(self, *, day_prefix: str, month_prefix: str) -> dict[str, Any]:
        """Return archived + reserved research totals for month/day."""
        if not self.exists():
            return {"monthly_usd": 0.0, "queries_today": 0, "fetches_today": 0}
        now_ts = wall_clock.now().timestamp()
        try:
            with _lock_for(self.db_path), self._connect(readonly=True) as conn:
                usd_arch = float(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0) FROM archived_spend
                        WHERE stream = ? AND bucket = 'research_usd' AND (month = '' OR month = ?)
                        """,
                        (self.stream, month_prefix),
                    ).fetchone()[0]
                    or 0.0
                )
                usd_res = float(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0) FROM reservations
                        WHERE stream = ? AND bucket = 'research_usd' AND expires_at > ? AND (month = '' OR month = ?)
                        """,
                        (self.stream, now_ts, month_prefix),
                    ).fetchone()[0]
                    or 0.0
                )
                q_arch = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(units), 0) FROM archived_spend
                        WHERE stream = ? AND bucket = 'research_query' AND (day = '' OR day = ?)
                        """,
                        (self.stream, day_prefix),
                    ).fetchone()[0]
                    or 0
                )
                q_res = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(units), 0) FROM reservations
                        WHERE stream = ? AND bucket = 'research_query' AND expires_at > ? AND (day = '' OR day = ?)
                        """,
                        (self.stream, now_ts, day_prefix),
                    ).fetchone()[0]
                    or 0
                )
                f_arch = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(units), 0) FROM archived_spend
                        WHERE stream = ? AND bucket = 'research_fetch' AND (day = '' OR day = ?)
                        """,
                        (self.stream, day_prefix),
                    ).fetchone()[0]
                    or 0
                )
                f_res = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(units), 0) FROM reservations
                        WHERE stream = ? AND bucket = 'research_fetch' AND expires_at > ? AND (day = '' OR day = ?)
                        """,
                        (self.stream, now_ts, day_prefix),
                    ).fetchone()[0]
                    or 0
                )
            return {
                "monthly_usd": usd_arch + usd_res,
                "queries_today": q_arch + q_res,
                "fetches_today": f_arch + f_res,
            }
        except sqlite3.Error:
            return {"monthly_usd": 0.0, "queries_today": 0, "fetches_today": 0}

    def i18n_totals(self, *, month_prefix: str, job_id: str | None = None) -> dict[str, Any]:
        """Return archived + reserved i18n totals for month and optional ``job_id``."""
        if not self.exists():
            return {"monthly_usd": 0.0, "monthly_calls": 0, "job_usd": 0.0, "job_calls": 0}
        now_ts = wall_clock.now().timestamp()
        try:
            with _lock_for(self.db_path), self._connect(readonly=True) as conn:
                m_usd = float(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0) FROM archived_spend
                        WHERE stream = ? AND bucket = 'i18n_usd' AND (month = '' OR month = ?)
                        """,
                        (self.stream, month_prefix),
                    ).fetchone()[0]
                    or 0.0
                ) + float(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_usd), 0.0) FROM reservations
                        WHERE stream = ? AND bucket = 'i18n_usd' AND expires_at > ? AND (month = '' OR month = ?)
                        """,
                        (self.stream, now_ts, month_prefix),
                    ).fetchone()[0]
                    or 0.0
                )
                m_calls = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(units), 0) FROM archived_spend
                        WHERE stream = ? AND bucket = 'i18n_call' AND (month = '' OR month = ?)
                        """,
                        (self.stream, month_prefix),
                    ).fetchone()[0]
                    or 0
                ) + int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(units), 0) FROM reservations
                        WHERE stream = ? AND bucket = 'i18n_call' AND expires_at > ? AND (month = '' OR month = ?)
                        """,
                        (self.stream, now_ts, month_prefix),
                    ).fetchone()[0]
                    or 0
                )
                j_usd = 0.0
                j_calls = 0
                if job_id:
                    j_usd = float(
                        conn.execute(
                            """
                            SELECT COALESCE(SUM(amount_usd), 0.0) FROM archived_spend
                            WHERE stream = ? AND bucket = 'i18n_usd' AND job_id = ?
                            """,
                            (self.stream, job_id),
                        ).fetchone()[0]
                        or 0.0
                    ) + float(
                        conn.execute(
                            """
                            SELECT COALESCE(SUM(amount_usd), 0.0) FROM reservations
                            WHERE stream = ? AND bucket = 'i18n_usd' AND expires_at > ? AND job_id = ?
                            """,
                            (self.stream, now_ts, job_id),
                        ).fetchone()[0]
                        or 0.0
                    )
                    j_calls = int(
                        conn.execute(
                            """
                            SELECT COALESCE(SUM(units), 0) FROM archived_spend
                            WHERE stream = ? AND bucket = 'i18n_call' AND job_id = ?
                            """,
                            (self.stream, job_id),
                        ).fetchone()[0]
                        or 0
                    ) + int(
                        conn.execute(
                            """
                            SELECT COALESCE(SUM(units), 0) FROM reservations
                            WHERE stream = ? AND bucket = 'i18n_call' AND expires_at > ? AND job_id = ?
                            """,
                            (self.stream, now_ts, job_id),
                        ).fetchone()[0]
                        or 0
                    )
            return {
                "monthly_usd": m_usd,
                "monthly_calls": m_calls,
                "job_usd": j_usd,
                "job_calls": j_calls,
            }
        except sqlite3.Error:
            return {"monthly_usd": 0.0, "monthly_calls": 0, "job_usd": 0.0, "job_calls": 0}

    def reserve(
        self,
        *,
        bucket: str,
        cap: float,
        live_used: float,
        amount: float = 0.0,
        units: int = 0,
        day_prefix: str = "",
        month_prefix: str = "",
        job_id: str = "",
        ttl_s: float = 120.0,
    ) -> str | None:
        """Atomically reserve budget capacity in SQLite; returns token or ``None`` if cap hit."""
        now_dt = wall_clock.now()
        now_ts = now_dt.timestamp()
        now_iso = now_dt.isoformat()
        day = day_prefix or now_iso[:10]
        month = month_prefix or now_iso[:7]
        exp_ts = now_ts + max(1.0, float(ttl_s))
        token = f"bres-{secrets.token_hex(8)}"

        with _lock_for(self.db_path), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM reservations WHERE expires_at <= ?", (now_ts,))

            if bucket in {"research_query", "research_fetch"}:
                arch = float(
                    conn.execute(
                        "SELECT COALESCE(SUM(units), 0) FROM archived_spend WHERE stream=? AND bucket=? AND (day='' OR day=?)",
                        (self.stream, bucket, day),
                    ).fetchone()[0]
                    or 0
                )
                res = float(
                    conn.execute(
                        "SELECT COALESCE(SUM(units), 0) FROM reservations WHERE stream=? AND bucket=? AND expires_at>? AND (day='' OR day=?)",
                        (self.stream, bucket, now_ts, day),
                    ).fetchone()[0]
                    or 0
                )
                req_units = max(1, int(units))
                if float(live_used) + arch + res + req_units > float(cap):
                    conn.rollback()
                    return None
                ins_amt = 0.0
                ins_units = req_units
            else:
                if month_prefix:
                    arch = float(
                        conn.execute(
                            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM archived_spend WHERE stream=? AND bucket=? AND (month='' OR month=?)",
                            (self.stream, bucket, month),
                        ).fetchone()[0]
                        or 0.0
                    )
                    res = float(
                        conn.execute(
                            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM reservations WHERE stream=? AND bucket=? AND expires_at>? AND (month='' OR month=?)",
                            (self.stream, bucket, now_ts, month),
                        ).fetchone()[0]
                        or 0.0
                    )
                else:
                    arch = float(
                        conn.execute(
                            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM archived_spend WHERE stream=? AND bucket=?",
                            (self.stream, bucket),
                        ).fetchone()[0]
                        or 0.0
                    )
                    res = float(
                        conn.execute(
                            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM reservations WHERE stream=? AND bucket=? AND expires_at>?",
                            (self.stream, bucket, now_ts),
                        ).fetchone()[0]
                        or 0.0
                    )
                total_before = float(live_used) + arch + res
                if float(cap) <= 0.0 or total_before >= float(cap):
                    conn.rollback()
                    return None
                req_amt = max(0.0, _finite_float(amount, 0.0))
                remaining = max(0.0, float(cap) - total_before)
                ins_amt = min(req_amt, remaining) if req_amt > 0.0 else 0.0
                ins_units = 0

            conn.execute(
                """
                INSERT INTO reservations(
                    token, stream, bucket, amount_usd, units, day, month, job_id, created_at_iso, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (token, self.stream, bucket, ins_amt, ins_units, day, month, job_id, now_iso, exp_ts, now_ts),
            )
            conn.commit()
            return token

    def release(self, token: str | None) -> None:
        """Release a pre-flight reservation after telemetry has been recorded or request failed."""
        if not token or not self.exists():
            return
        try:
            with _lock_for(self.db_path), self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM reservations WHERE token = ?", (str(token),))
                conn.commit()
        except sqlite3.Error:
            pass
