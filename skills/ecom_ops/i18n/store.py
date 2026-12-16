"""Resumable SQLite WAL Translation Memory & Localization Job Store (``i18n_jobs.sqlite3``)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}

VALID_JOB_MODES = frozenset({"full", "incremental", "retranslate_flagged"})
VALID_JOB_STATUSES = frozenset(
    {
        "queued",
        "running",
        "paused_budget",
        "awaiting_review",
        "completed",
        "partial",
        "failed",
        "cancelled",
    }
)
VALID_ITEM_STATUSES = frozenset(
    {
        "pending",
        "tm_hit",
        "translating",
        "validating",
        "critiquing",
        "passed",
        "needs_review",
        "approved",
        "rejected",
        "applied",
        "skipped_locked",
        "failed",
        "outcome_unknown",
    }
)
VALID_RISK_TIERS = frozenset({"mandatory_100", "sampled_15", "low"})
VALID_REVIEW_DECISIONS = frozenset({"pending", "approved", "edited", "rejected"})


def _lock_for_db_path(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def canonical_sha256(payload: Any) -> str:
    if isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    return hashlib.sha256(raw).hexdigest()


def new_i18n_id(prefix: str = "i18n") -> str:
    clean = str(prefix or "i18n").strip().lower()
    if clean not in {"i18n", "i18ni", "i18nr", "i18nw"}:
        raise ValueError(f"Unsupported i18n ID prefix: {prefix!r}")
    return f"{clean}-{uuid.uuid4().hex[:12]}"


def compute_tm_key(
    *,
    source_lang: str,
    target_lang: str,
    content_kind: str,
    glossary_version: str,
    prompt_version: str,
    source_sha256: str,
    context_hint: str = "",
) -> str:
    ctx_hash = canonical_sha256(context_hint or "")[:16]
    raw = (
        f"{source_lang.strip().lower()}:{target_lang.strip().lower()}:"
        f"{content_kind.strip().lower()}:{glossary_version.strip()}:"
        f"{prompt_version.strip()}:{source_sha256.strip()}:{ctx_hash}"
    )
    return canonical_sha256(raw)


def _default_db_path(data_dir: Path | None = None) -> Path:
    base = Path(data_dir) if data_dir is not None else Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    return base / "i18n_jobs.sqlite3"


def _chmod_sqlite(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            if candidate.exists():
                os.chmod(candidate, 0o600)
        except OSError:
            pass


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tm_entries (
    tm_key TEXT PRIMARY KEY,
    source_lang TEXT NOT NULL,
    target_lang TEXT NOT NULL,
    content_kind TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    source_text TEXT NOT NULL,
    context_hint TEXT NOT NULL DEFAULT '',
    translated_text TEXT NOT NULL,
    glossary_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model_used TEXT NOT NULL DEFAULT '',
    route_id TEXT NOT NULL DEFAULT '',
    qa_score REAL,
    validator_passed INTEGER NOT NULL DEFAULT 0,
    human_locked INTEGER NOT NULL DEFAULT 0,
    locked_by TEXT NOT NULL DEFAULT '',
    locked_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tm_source_lookup
    ON tm_entries (source_sha256, target_lang, content_kind);

CREATE INDEX IF NOT EXISTS idx_tm_locked
    ON tm_entries (human_locked);

CREATE TABLE IF NOT EXISTS i18n_jobs (
    job_id TEXT PRIMARY KEY,
    source_site_id TEXT NOT NULL,
    target_site_id TEXT NOT NULL,
    source_lang TEXT NOT NULL,
    target_lang TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    glossary_version TEXT NOT NULL DEFAULT '1.0',
    market_pack_version TEXT NOT NULL DEFAULT '1.0',
    budget_cap_usd REAL NOT NULL DEFAULT 50.0,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    total_items INTEGER NOT NULL DEFAULT 0,
    done_items INTEGER NOT NULL DEFAULT 0,
    tm_hits INTEGER NOT NULL DEFAULT 0,
    failed_items INTEGER NOT NULL DEFAULT 0,
    flagged_items INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT NOT NULL DEFAULT '',
    lease_until REAL NOT NULL DEFAULT 0.0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    error_message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS i18n_items (
    item_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES i18n_jobs(job_id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL,
    source_entity_id TEXT NOT NULL,
    sku TEXT NOT NULL DEFAULT '',
    field_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    source_text TEXT NOT NULL,
    context_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    tm_key TEXT NOT NULL DEFAULT '',
    translated_text TEXT NOT NULL DEFAULT '',
    revisions INTEGER NOT NULL DEFAULT 0,
    validator_errors_json TEXT NOT NULL DEFAULT '[]',
    critic_score REAL,
    critic_json TEXT NOT NULL DEFAULT '{}',
    risk_tier TEXT NOT NULL DEFAULT 'low',
    target_entity_id TEXT NOT NULL DEFAULT '',
    human_locked INTEGER NOT NULL DEFAULT 0,
    applied_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_i18n_items_unique
    ON i18n_items (job_id, entity_type, source_entity_id, field_path);

CREATE INDEX IF NOT EXISTS idx_i18n_items_job_status
    ON i18n_items (job_id, status, risk_tier);

CREATE INDEX IF NOT EXISTS idx_i18n_items_entity_lookup
    ON i18n_items (entity_type, source_entity_id, field_path, human_locked);

CREATE TABLE IF NOT EXISTS i18n_reviews (
    review_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES i18n_jobs(job_id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES i18n_items(item_id) ON DELETE CASCADE,
    sample_bucket TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'pending',
    reviewer TEXT NOT NULL DEFAULT '',
    edited_text TEXT NOT NULL DEFAULT '',
    defect_tags_json TEXT NOT NULL DEFAULT '[]',
    note TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_i18n_reviews_item
    ON i18n_reviews (job_id, item_id);

CREATE TABLE IF NOT EXISTS entity_coherence (
    site_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    source_entity_id TEXT NOT NULL,
    canonical_da_title TEXT NOT NULL DEFAULT '',
    canonical_da_slug TEXT NOT NULL DEFAULT '',
    focus_keyword TEXT NOT NULL DEFAULT '',
    key_terms_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (site_id, entity_type, source_entity_id)
);

CREATE TABLE IF NOT EXISTS i18n_waves (
    wave_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES i18n_jobs(job_id) ON DELETE CASCADE,
    wave_number INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    coverage_pct REAL NOT NULL DEFAULT 0.0,
    defect_count INTEGER NOT NULL DEFAULT 0,
    readiness_score REAL NOT NULL DEFAULT 0.0,
    unresolved_links INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_i18n_waves_job
    ON i18n_waves (job_id, wave_number);
"""


class I18nStore:
    """SQLite WAL store for Translation Memory, resumable localization jobs, and human reviews."""

    def __init__(self, *, path: Path | None = None, data_dir: Path | None = None) -> None:
        self.path = Path(path) if path is not None else _default_db_path(data_dir)
        self._lock = _lock_for_db_path(self.path)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.path.is_symlink():
            raise OSError(f"Refusing symlinked i18n SQLite DB: {self.path}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = sqlite3.connect(str(self.path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=5000")
                with closing(conn):
                    yield conn
                    conn.commit()
            finally:
                _chmod_sqlite(self.path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    # ------------------------------------------------------------------ #
    # Translation Memory (tm_entries)
    # ------------------------------------------------------------------ #

    def lookup_tm(self, tm_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tm_entries WHERE tm_key = ?",
                (tm_key,),
            ).fetchone()
            return dict(row) if row is not None else None

    def lookup_tm_by_source(
        self,
        *,
        source_sha256: str,
        target_lang: str,
        content_kind: str,
        only_locked: bool = False,
    ) -> dict[str, Any] | None:
        sql = (
            "SELECT * FROM tm_entries "
            "WHERE source_sha256 = ? AND target_lang = ? AND content_kind = ?"
        )
        params: list[Any] = [source_sha256, target_lang.lower(), content_kind.lower()]
        if only_locked:
            sql += " AND human_locked = 1"
        sql += " ORDER BY human_locked DESC, updated_at DESC LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def upsert_tm(
        self,
        *,
        tm_key: str,
        source_lang: str,
        target_lang: str,
        content_kind: str,
        source_sha256: str,
        source_text: str,
        translated_text: str,
        glossary_version: str,
        prompt_version: str,
        context_hint: str = "",
        model_used: str = "",
        route_id: str = "",
        qa_score: float | None = None,
        validator_passed: bool = True,
        human_locked: bool = False,
        locked_by: str = "",
        force_locked: bool = False,
    ) -> dict[str, Any]:
        """Insert or update a TM entry. Never overwrites a ``human_locked`` entry unless ``force_locked=True``."""
        now = _utc_now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM tm_entries WHERE tm_key = ?",
                (tm_key,),
            ).fetchone()
            if existing is not None and int(existing["human_locked"] or 0) == 1 and not force_locked:
                return dict(existing)
            locked_at = now if human_locked else (
                str(existing["locked_at"]) if existing is not None else ""
            )
            eff_locked = 1 if human_locked else 0
            eff_locked_by = locked_by if human_locked else ""
            conn.execute(
                """
                INSERT INTO tm_entries (
                    tm_key, source_lang, target_lang, content_kind, source_sha256,
                    source_text, context_hint, translated_text, glossary_version,
                    prompt_version, model_used, route_id, qa_score, validator_passed,
                    human_locked, locked_by, locked_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tm_key) DO UPDATE SET
                    translated_text = excluded.translated_text,
                    model_used = excluded.model_used,
                    route_id = excluded.route_id,
                    qa_score = excluded.qa_score,
                    validator_passed = excluded.validator_passed,
                    human_locked = excluded.human_locked,
                    locked_by = excluded.locked_by,
                    locked_at = excluded.locked_at,
                    updated_at = excluded.updated_at
                """,
                (
                    tm_key,
                    source_lang.lower(),
                    target_lang.lower(),
                    content_kind.lower(),
                    source_sha256,
                    source_text,
                    context_hint,
                    translated_text,
                    glossary_version,
                    prompt_version,
                    model_used,
                    route_id,
                    qa_score,
                    1 if validator_passed else 0,
                    eff_locked,
                    eff_locked_by,
                    locked_at,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tm_entries WHERE tm_key = ?", (tm_key,)).fetchone()
            return dict(row) if row is not None else {}

    def lock_tm_entry(
        self,
        tm_key: str,
        *,
        actor: str,
        translated_text: str | None = None,
    ) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM tm_entries WHERE tm_key = ?",
                (tm_key,),
            ).fetchone()
            if existing is None:
                return None
            new_text = translated_text if translated_text is not None else str(existing["translated_text"])
            conn.execute(
                """
                UPDATE tm_entries
                SET translated_text = ?, human_locked = 1, locked_by = ?, locked_at = ?, updated_at = ?
                WHERE tm_key = ?
                """,
                (new_text, actor, now, now, tm_key),
            )
            row = conn.execute("SELECT * FROM tm_entries WHERE tm_key = ?", (tm_key,)).fetchone()
            return dict(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # Jobs & Resumable Leases (i18n_jobs)
    # ------------------------------------------------------------------ #

    def create_job(
        self,
        *,
        source_site_id: str,
        target_site_id: str,
        source_lang: str = "nb",
        target_lang: str = "da",
        mode: str = "full",
        glossary_version: str = "1.0",
        market_pack_version: str = "1.0",
        budget_cap_usd: float = 50.0,
        created_by: str = "agent",
    ) -> dict[str, Any]:
        if mode not in VALID_JOB_MODES:
            raise ValueError(f"Invalid job mode {mode!r}; allowed: {sorted(VALID_JOB_MODES)}")
        job_id = new_i18n_id("i18n")
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO i18n_jobs (
                    job_id, source_site_id, target_site_id, source_lang, target_lang,
                    mode, status, glossary_version, market_pack_version, budget_cap_usd,
                    created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    source_site_id,
                    target_site_id,
                    source_lang.lower(),
                    target_lang.lower(),
                    mode,
                    glossary_version,
                    market_pack_version,
                    float(budget_cap_usd),
                    created_by,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM i18n_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row is not None else {}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM i18n_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_jobs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM i18n_jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def claim_next_job(
        self,
        worker_id: str,
        *,
        lease_s: int = 120,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim a queued or stale-leased job."""
        now_ts = time.time()
        lease_until = now_ts + max(10, int(lease_s))
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            if job_id:
                row = conn.execute(
                    """
                    SELECT job_id FROM i18n_jobs
                    WHERE job_id = ?
                      AND (status IN ('queued', 'paused_budget') OR (status = 'running' AND lease_until < ?))
                    """,
                    (job_id, now_ts),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT job_id FROM i18n_jobs
                    WHERE status = 'queued' OR (status = 'running' AND lease_until < ?)
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (now_ts,),
                ).fetchone()
            if row is None:
                return None
            claimed_id = str(row["job_id"])
            conn.execute(
                """
                UPDATE i18n_jobs
                SET status = 'running', worker_id = ?, lease_until = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (worker_id, lease_until, now_iso, claimed_id),
            )
            out = conn.execute("SELECT * FROM i18n_jobs WHERE job_id = ?", (claimed_id,)).fetchone()
            return dict(out) if out is not None else None

    def heartbeat(self, job_id: str, worker_id: str, *, lease_s: int = 120) -> bool:
        lease_until = time.time() + max(10, int(lease_s))
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE i18n_jobs
                SET lease_until = ?, updated_at = ?
                WHERE job_id = ? AND worker_id = ? AND status = 'running'
                """,
                (lease_until, _utc_now_iso(), job_id, worker_id),
            )
            return cur.rowcount > 0

    def recover_stale_leases(self) -> int:
        now_ts = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE i18n_jobs
                SET status = 'queued', worker_id = '', lease_until = 0.0, updated_at = ?
                WHERE status = 'running' AND lease_until < ?
                """,
                (_utc_now_iso(), now_ts),
            )
            return int(cur.rowcount)

    def update_job_status(
        self,
        job_id: str,
        *,
        status: str,
        spent_usd: float | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in VALID_JOB_STATUSES:
            raise ValueError(f"Invalid job status: {status!r}")
        now = _utc_now_iso()
        with self._connect() as conn:
            fields = ["status = ?", "updated_at = ?"]
            params: list[Any] = [status, now]
            if status != "running":
                fields.append("worker_id = ''")
                fields.append("lease_until = 0.0")
            if spent_usd is not None:
                fields.append("spent_usd = ?")
                params.append(round(max(0.0, float(spent_usd)), 6))
            if error_message is not None:
                fields.append("error_message = ?")
                params.append(str(error_message)[:500])
            params.append(job_id)
            conn.execute(f"UPDATE i18n_jobs SET {', '.join(fields)} WHERE job_id = ?", params)
            row = conn.execute("SELECT * FROM i18n_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # Items & Day-2 Locked-Field Lookup (i18n_items)
    # ------------------------------------------------------------------ #

    def find_latest_locked_item(
        self,
        *,
        entity_type: str,
        source_entity_id: str,
        field_path: str,
        target_lang: str,
    ) -> dict[str, Any] | None:
        """Return the most recent human-locked item for a given entity+field (Day-2 sync guard)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT i.* FROM i18n_items i
                JOIN i18n_jobs j ON j.job_id = i.job_id
                WHERE i.entity_type = ?
                  AND i.source_entity_id = ?
                  AND i.field_path = ?
                  AND j.target_lang = ?
                  AND i.human_locked = 1
                ORDER BY i.updated_at DESC LIMIT 1
                """,
                (entity_type, str(source_entity_id), field_path, target_lang.lower()),
            ).fetchone()
            return dict(row) if row is not None else None

    def find_latest_completed_item(
        self,
        *,
        entity_type: str,
        source_entity_id: str,
        field_path: str,
        target_lang: str,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT i.* FROM i18n_items i
                JOIN i18n_jobs j ON j.job_id = i.job_id
                WHERE i.entity_type = ?
                  AND i.source_entity_id = ?
                  AND i.field_path = ?
                  AND j.target_lang = ?
                  AND i.status IN ('passed', 'approved', 'applied', 'tm_hit', 'skipped_locked')
                ORDER BY i.updated_at DESC LIMIT 1
                """,
                (entity_type, str(source_entity_id), field_path, target_lang.lower()),
            ).fetchone()
            return dict(row) if row is not None else None

    def add_items(self, job_id: str, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        now = _utc_now_iso()
        inserted: list[dict[str, Any]] = []
        with self._connect() as conn:
            for raw in items:
                entity_type = str(raw["entity_type"]).strip()
                source_entity_id = str(raw["source_entity_id"]).strip()
                field_path = str(raw["field_path"]).strip()
                source_text = str(raw.get("source_text") or "")
                source_sha = str(raw.get("source_sha256") or canonical_sha256(source_text))
                risk_tier = str(raw.get("risk_tier") or "low")
                if risk_tier not in VALID_RISK_TIERS:
                    risk_tier = "low"
                status = str(raw.get("status") or "pending")
                if status not in VALID_ITEM_STATUSES:
                    status = "pending"
                item_id = str(raw.get("item_id") or new_i18n_id("i18ni"))
                ctx_json = json.dumps(raw.get("context") or {}, ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO i18n_items (
                        item_id, job_id, entity_type, source_entity_id, sku, field_path,
                        source_sha256, source_text, context_json, status, tm_key,
                        translated_text, risk_tier, target_entity_id, human_locked, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        job_id,
                        entity_type,
                        source_entity_id,
                        str(raw.get("sku") or ""),
                        field_path,
                        source_sha,
                        source_text,
                        ctx_json,
                        status,
                        str(raw.get("tm_key") or ""),
                        str(raw.get("translated_text") or ""),
                        risk_tier,
                        str(raw.get("target_entity_id") or ""),
                        1 if raw.get("human_locked") else 0,
                        now,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT * FROM i18n_items
                    WHERE job_id = ? AND entity_type = ? AND source_entity_id = ? AND field_path = ?
                    """,
                    (job_id, entity_type, source_entity_id, field_path),
                ).fetchone()
                if row is not None:
                    inserted.append(dict(row))
        self.recompute_job_counts(job_id)
        return inserted

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM i18n_items WHERE item_id = ?", (item_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_items(
        self,
        job_id: str,
        *,
        status: str | None = None,
        risk_tier: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM i18n_items WHERE job_id = ?"
        params: list[Any] = [job_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        if risk_tier:
            sql += " AND risk_tier = ?"
            params.append(risk_tier)
        sql += " ORDER BY rowid ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def update_item(
        self,
        item_id: str,
        *,
        status: str | None = None,
        tm_key: str | None = None,
        translated_text: str | None = None,
        revisions: int | None = None,
        validator_errors: Sequence[str] | None = None,
        critic_score: float | None = None,
        critic_data: dict[str, Any] | None = None,
        human_locked: bool | None = None,
        target_entity_id: str | None = None,
        applied_at: str | None = None,
    ) -> dict[str, Any] | None:
        now = _utc_now_iso()
        fields = ["updated_at = ?"]
        params: list[Any] = [now]
        if status is not None:
            if status not in VALID_ITEM_STATUSES:
                raise ValueError(f"Invalid item status: {status!r}")
            fields.append("status = ?")
            params.append(status)
        if tm_key is not None:
            fields.append("tm_key = ?")
            params.append(tm_key)
        if translated_text is not None:
            fields.append("translated_text = ?")
            params.append(translated_text)
        if revisions is not None:
            fields.append("revisions = ?")
            params.append(int(revisions))
        if validator_errors is not None:
            fields.append("validator_errors_json = ?")
            params.append(json.dumps(list(validator_errors), ensure_ascii=False))
        if critic_score is not None:
            fields.append("critic_score = ?")
            params.append(float(critic_score))
        if critic_data is not None:
            fields.append("critic_json = ?")
            params.append(json.dumps(critic_data, ensure_ascii=False))
        if human_locked is not None:
            fields.append("human_locked = ?")
            params.append(1 if human_locked else 0)
        if target_entity_id is not None:
            fields.append("target_entity_id = ?")
            params.append(str(target_entity_id))
        if applied_at is not None:
            fields.append("applied_at = ?")
            params.append(applied_at)
        params.append(item_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE i18n_items SET {', '.join(fields)} WHERE item_id = ?", params)
            row = conn.execute("SELECT * FROM i18n_items WHERE item_id = ?", (item_id,)).fetchone()
            return dict(row) if row is not None else None

    def recompute_job_counts(self, job_id: str) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM i18n_items WHERE job_id = ? GROUP BY status",
                (job_id,),
            ).fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            total = sum(counts.values())
            done = sum(
                counts.get(s, 0)
                for s in ("tm_hit", "passed", "approved", "applied", "skipped_locked")
            )
            tm_hits = counts.get("tm_hit", 0) + counts.get("skipped_locked", 0)
            failed = counts.get("failed", 0) + counts.get("rejected", 0)
            flagged = counts.get("needs_review", 0)
            conn.execute(
                """
                UPDATE i18n_jobs
                SET total_items = ?, done_items = ?, tm_hits = ?,
                    failed_items = ?, flagged_items = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (total, done, tm_hits, failed, flagged, _utc_now_iso(), job_id),
            )
            return {
                "total_items": total,
                "done_items": done,
                "tm_hits": tm_hits,
                "failed_items": failed,
                "flagged_items": flagged,
            }

    # ------------------------------------------------------------------ #
    # Human Reviews & Sampling (i18n_reviews)
    # ------------------------------------------------------------------ #

    def create_review(
        self,
        *,
        job_id: str,
        item_id: str,
        sample_bucket: str,
    ) -> dict[str, Any]:
        review_id = new_i18n_id("i18nr")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO i18n_reviews (
                    review_id, job_id, item_id, sample_bucket, decision
                ) VALUES (?, ?, ?, ?, 'pending')
                """,
                (review_id, job_id, item_id, sample_bucket),
            )
            row = conn.execute(
                "SELECT * FROM i18n_reviews WHERE job_id = ? AND item_id = ?",
                (job_id, item_id),
            ).fetchone()
            return dict(row) if row is not None else {}

    def list_reviews(
        self,
        job_id: str,
        *,
        decision: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM i18n_reviews WHERE job_id = ?"
        params: list[Any] = [job_id]
        if decision:
            sql += " AND decision = ?"
            params.append(decision)
        sql += " ORDER BY rowid ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def decide_review(
        self,
        review_id: str,
        *,
        decision: str,
        reviewer: str,
        edited_text: str | None = None,
        defect_tags: Sequence[str] = (),
        note: str = "",
        lock_tm: bool = True,
    ) -> dict[str, Any] | None:
        if decision not in VALID_REVIEW_DECISIONS:
            raise ValueError(f"Invalid review decision: {decision!r}")
        now = _utc_now_iso()
        with self._connect() as conn:
            rev = conn.execute(
                "SELECT * FROM i18n_reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            if rev is None:
                return None
            item_id = str(rev["item_id"])
            job_id = str(rev["job_id"])
            item = conn.execute("SELECT * FROM i18n_items WHERE item_id = ?", (item_id,)).fetchone()
            final_text = (
                edited_text
                if (edited_text is not None and edited_text != "")
                else (str(item["translated_text"]) if item is not None else "")
            )
            conn.execute(
                """
                UPDATE i18n_reviews
                SET decision = ?, reviewer = ?, edited_text = ?,
                    defect_tags_json = ?, note = ?, decided_at = ?
                WHERE review_id = ?
                """,
                (
                    decision,
                    reviewer,
                    final_text if decision == "edited" else "",
                    json.dumps(list(defect_tags), ensure_ascii=False),
                    note,
                    now,
                    review_id,
                ),
            )
            if item is not None:
                new_status = "approved" if decision in {"approved", "edited"} else (
                    "rejected" if decision == "rejected" else str(item["status"])
                )
                lock_flag = 1 if (lock_tm and decision in {"approved", "edited"}) else int(item["human_locked"])
                conn.execute(
                    """
                    UPDATE i18n_items
                    SET translated_text = ?, status = ?, human_locked = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (final_text, new_status, lock_flag, now, item_id),
                )
                tm_key = str(item["tm_key"] or "")
                if lock_tm and tm_key and decision in {"approved", "edited"}:
                    job_row = conn.execute(
                        "SELECT source_lang, target_lang, glossary_version FROM i18n_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    try:
                        item_ctx = json.loads(item["context_json"] or "{}")
                        if not isinstance(item_ctx, dict):
                            item_ctx = {}
                    except (json.JSONDecodeError, TypeError):
                        item_ctx = {}
                    src_lang = str(job_row["source_lang"] if job_row else "nb").lower()
                    tgt_lang = str(job_row["target_lang"] if job_row else "da").lower()
                    gl_ver = str(job_row["glossary_version"] if job_row else "1.0")
                    content_kind = str(item_ctx.get("content_kind") or item["entity_type"] or "product_desc").lower()
                    ctx_hint = str(item_ctx.get("context_hint") or "")
                    conn.execute(
                        """
                        INSERT INTO tm_entries (
                            tm_key, source_lang, target_lang, content_kind, source_sha256,
                            source_text, context_hint, translated_text, glossary_version,
                            prompt_version, model_used, route_id, qa_score, validator_passed,
                            human_locked, locked_by, locked_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, 1, 1, ?, ?, ?, ?)
                        ON CONFLICT(tm_key) DO UPDATE SET
                            translated_text = excluded.translated_text,
                            validator_passed = 1,
                            human_locked = 1,
                            locked_by = excluded.locked_by,
                            locked_at = excluded.locked_at,
                            updated_at = excluded.updated_at
                        """,
                        (
                            tm_key,
                            src_lang,
                            tgt_lang,
                            content_kind,
                            str(item["source_sha256"] or ""),
                            str(item["source_text"] or ""),
                            ctx_hint,
                            final_text,
                            gl_ver,
                            "review",
                            item["critic_score"],
                            reviewer,
                            now,
                            now,
                            now,
                        ),
                    )
                elif tm_key and decision == "rejected":
                    conn.execute(
                        "DELETE FROM tm_entries WHERE tm_key = ? AND human_locked = 0",
                        (tm_key,),
                    )
            row = conn.execute(
                "SELECT * FROM i18n_reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
        self.recompute_job_counts(job_id)
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # Cross-Entity Coherence Memory (entity_coherence)
    # ------------------------------------------------------------------ #

    def upsert_coherence(
        self,
        *,
        site_id: str,
        entity_type: str,
        source_entity_id: str,
        canonical_da_title: str = "",
        canonical_da_slug: str = "",
        focus_keyword: str = "",
        key_terms: Sequence[str] = (),
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        terms_json = json.dumps(list(dict.fromkeys(str(t).strip() for t in key_terms if str(t or "").strip())), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO entity_coherence (
                    site_id, entity_type, source_entity_id,
                    canonical_da_title, canonical_da_slug, focus_keyword,
                    key_terms_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(site_id, entity_type, source_entity_id) DO UPDATE SET
                    canonical_da_title = CASE WHEN excluded.canonical_da_title != '' THEN excluded.canonical_da_title ELSE entity_coherence.canonical_da_title END,
                    canonical_da_slug = CASE WHEN excluded.canonical_da_slug != '' THEN excluded.canonical_da_slug ELSE entity_coherence.canonical_da_slug END,
                    focus_keyword = CASE WHEN excluded.focus_keyword != '' THEN excluded.focus_keyword ELSE entity_coherence.focus_keyword END,
                    key_terms_json = CASE WHEN excluded.key_terms_json != '[]' THEN excluded.key_terms_json ELSE entity_coherence.key_terms_json END,
                    updated_at = excluded.updated_at
                """,
                (
                    site_id.strip().lower(),
                    entity_type.strip().lower(),
                    str(source_entity_id).strip(),
                    canonical_da_title.strip(),
                    canonical_da_slug.strip(),
                    focus_keyword.strip(),
                    terms_json,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM entity_coherence
                WHERE site_id = ? AND entity_type = ? AND source_entity_id = ?
                """,
                (site_id.strip().lower(), entity_type.strip().lower(), str(source_entity_id).strip()),
            ).fetchone()
            return dict(row) if row is not None else {}

    def get_coherence(
        self,
        *,
        site_id: str,
        entity_type: str,
        source_entity_id: str,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM entity_coherence
                WHERE site_id = ? AND entity_type = ? AND source_entity_id = ?
                """,
                (site_id.strip().lower(), entity_type.strip().lower(), str(source_entity_id).strip()),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_coherence(
        self,
        *,
        site_id: str,
        entity_type: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM entity_coherence WHERE site_id = ?"
        params: list[Any] = [site_id.strip().lower()]
        if entity_type:
            sql += " AND entity_type = ?"
            params.append(entity_type.strip().lower())
        sql += " ORDER BY entity_type ASC, source_entity_id ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------ #
    # Multi-Wave Telemetry & Requeue Support (i18n_waves + requeue_items)
    # ------------------------------------------------------------------ #

    def record_wave(
        self,
        *,
        job_id: str,
        wave_number: int,
        stage: str,
        status: str,
        coverage_pct: float = 0.0,
        defect_count: int = 0,
        readiness_score: float = 0.0,
        unresolved_links: int = 0,
        summary: dict[str, Any] | None = None,
        wave_id: str | None = None,
    ) -> dict[str, Any]:
        wid = str(wave_id or new_i18n_id("i18nw"))
        now = _utc_now_iso()
        summary_json = json.dumps(summary or {}, ensure_ascii=False, sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO i18n_waves (
                    wave_id, job_id, wave_number, stage, status,
                    coverage_pct, defect_count, readiness_score, unresolved_links,
                    summary_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(wave_id) DO UPDATE SET
                    stage = excluded.stage,
                    status = excluded.status,
                    coverage_pct = excluded.coverage_pct,
                    defect_count = excluded.defect_count,
                    readiness_score = excluded.readiness_score,
                    unresolved_links = excluded.unresolved_links,
                    summary_json = excluded.summary_json,
                    updated_at = excluded.updated_at
                """,
                (
                    wid,
                    job_id,
                    int(wave_number),
                    stage.strip(),
                    status.strip(),
                    round(float(coverage_pct), 2),
                    int(defect_count),
                    round(float(readiness_score), 2),
                    int(unresolved_links),
                    summary_json,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM i18n_waves WHERE wave_id = ?", (wid,)).fetchone()
            return dict(row) if row is not None else {}

    def list_waves(self, job_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM i18n_waves WHERE job_id = ? ORDER BY wave_number ASC, created_at ASC",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def requeue_items(
        self,
        job_id: str,
        *,
        statuses: Sequence[str] = ("needs_review", "failed", "rejected"),
        item_ids: Sequence[str] | None = None,
        extra_guidance: str = "",
    ) -> list[dict[str, Any]]:
        """Re-queue flagged/failed items to ``pending`` for a targeted repair wave."""
        valid_st = [s for s in statuses if s in VALID_ITEM_STATUSES]
        if not valid_st and not item_ids:
            return []
        now = _utc_now_iso()
        requeued: list[dict[str, Any]] = []
        with self._connect() as conn:
            if item_ids:
                placeholders = ",".join("?" for _ in item_ids)
                rows = conn.execute(
                    f"SELECT * FROM i18n_items WHERE job_id = ? AND item_id IN ({placeholders})",
                    [job_id, *item_ids],
                ).fetchall()
            else:
                placeholders = ",".join("?" for _ in valid_st)
                rows = conn.execute(
                    f"SELECT * FROM i18n_items WHERE job_id = ? AND status IN ({placeholders})",
                    [job_id, *valid_st],
                ).fetchall()

            for row in rows:
                item_dict = dict(row)
                if int(item_dict.get("human_locked") or 0) == 1:
                    continue
                ctx = json.loads(item_dict.get("context_json") or "{}")
                if extra_guidance.strip():
                    ctx["repair_guidance"] = extra_guidance.strip()
                prev_errs = json.loads(item_dict.get("validator_errors_json") or "[]")
                if prev_errs:
                    ctx["previous_errors"] = prev_errs
                if item_dict.get("translated_text"):
                    ctx["previous_candidate"] = str(item_dict["translated_text"])
                conn.execute(
                    """
                    UPDATE i18n_items
                    SET status = 'pending', context_json = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (json.dumps(ctx, ensure_ascii=False, sort_keys=True), now, item_dict["item_id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM i18n_items WHERE item_id = ?",
                    (item_dict["item_id"],),
                ).fetchone()
                if updated is not None:
                    requeued.append(dict(updated))
            if requeued:
                conn.execute(
                    "UPDATE i18n_jobs SET status = 'queued', worker_id = '', lease_until = 0.0, updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
        self.recompute_job_counts(job_id)
        return requeued
