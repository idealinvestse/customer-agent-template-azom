"""GDPR PII retention + deletion for closed and replied cases.

Default retention: 90 days after ``closed`` or ``replied``. After that, the
case row, its messages, and any draft are permanently deleted from
``cases.db``. JSONL sidecars (audit / telemetry / escalations) are purged
on the same timer: telemetry 90d, audit 365d, escalations 90d.

A best-effort redaction mode is also offered: instead of hard delete,
overwrite PII fields with a tombstone marker.

Wired via CLI: ``python -m ecom_ops --actor oscar cases retention-purge``
(requires ``Permission.ADMIN``) and systemd timer ``azom-retention-purge.timer``.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from ecom_ops.cases.store import CaseStore
from ecom_ops.research.store import ResearchStore
from ecom_ops.security import SecurityError, validate_email

_log = logging.getLogger("ecom_ops.cases.retention")

# Default retention window (days) for closed + replied cases.
DEFAULT_RETENTION_DAYS = 90
AUDIT_RETENTION_DAYS = 365
JSONL_RETENTION_DAYS = 90
TERMINAL_STATUSES = ("closed", "replied")


@dataclass(frozen=True)
class RetentionResult:
    ok: bool
    message: str
    deleted: int = 0
    redacted: int = 0
    retention_days: int = DEFAULT_RETENTION_DAYS
    jsonl_purged: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "deleted": self.deleted,
            "redacted": self.redacted,
            "retention_days": self.retention_days,
            "jsonl_purged": dict(self.jsonl_purged),
        }


def _data_dir() -> Path:
    return Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))


def _status_sql() -> str:
    return ",".join("?" * len(TERMINAL_STATUSES))


def _open_db(path: Path, *, row_factory: Any = None, wal: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0)
    if row_factory is not None:
        conn.row_factory = row_factory
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _eligible_cases_where(cutoff_iso: str) -> tuple[str, tuple[Any, ...]]:
    """Shared SQL predicate for retention count, delete, and redact."""
    placeholders = _status_sql()
    return (
        f"status IN ({placeholders}) AND updated_at < ?",
        (*TERMINAL_STATUSES, cutoff_iso),
    )


def count_eligible_cases(
    *,
    store: CaseStore | None = None,
    retention_days: int | None = None,
    now: datetime | None = None,
) -> int:
    """Count closed+replied cases older than the retention window without row limits."""
    days = DEFAULT_RETENTION_DAYS if retention_days is None else int(retention_days)
    if days < 1:
        raise ValueError("retention_days must be >= 1")
    cs = store or CaseStore()
    cutoff_iso = ((now or datetime.now(UTC)) - timedelta(days=days)).isoformat()
    where_sql, params = _eligible_cases_where(cutoff_iso)
    conn = _open_db(cs.path, row_factory=sqlite3.Row, wal=True)
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM cases WHERE {where_sql}",
            params,
        ).fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        conn.close()


def purge_jsonl(
    path: Path,
    *,
    retention_days: int,
    now: datetime | None = None,
    ts_key: str = "created_at",
) -> int:
    """Drop JSONL rows older than ``retention_days``. Returns removed count.

    The read/filter/replace cycle runs under the shared JSONL file lock, so
    events appended by audit/telemetry/escalation writers during the purge
    are preserved instead of being silently overwritten.
    """
    if retention_days < 1 or path.is_symlink() or not path.is_file():
        return 0
    from ecom_ops.jsonl_lock import jsonl_file_lock

    with jsonl_file_lock(path):
        if path.is_symlink() or not path.is_file():
            return 0
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=retention_days)).isoformat()
        kept: list[str] = []
        removed_lines: list[str] = []
        removed = 0
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return 0
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                kept.append(s)
                continue
            ts = str(ev.get(ts_key) or ev.get("ts") or ev.get("updated_at") or "")
            if ts and ts < cutoff:
                removed += 1
                removed_lines.append(s)
                continue
            kept.append(s)
        if removed_lines and path.name.endswith("telemetry.jsonl"):
            from ecom_ops.budget_ledger import BudgetLedger

            BudgetLedger.for_telemetry_path(path).record_archived_events(removed_lines)
        from ecom_ops.model_router.store import atomic_write_text

        atomic_write_text(path, "\n".join(kept) + ("\n" if kept else ""))
        return removed


def purge_sidecar_jsonl(*, now: datetime | None = None) -> dict[str, int]:
    """Purge audit / telemetry / escalations under AZOM_DATA_DIR."""
    base = _data_dir()
    out = {
        "telemetry.jsonl": purge_jsonl(
            base / "telemetry.jsonl",
            retention_days=JSONL_RETENTION_DAYS,
            now=now,
        ),
        "audit.jsonl": purge_jsonl(
            base / "audit.jsonl",
            retention_days=AUDIT_RETENTION_DAYS,
            now=now,
        ),
        "escalations.jsonl": purge_jsonl(
            base / "escalations.jsonl",
            retention_days=JSONL_RETENTION_DAYS,
            now=now,
        ),
    }
    return out


def _unlink_case_research_refs(case_ids: list[str], *, db_dir: Path | None = None) -> int:
    """Sever ``case:<uuid>`` linkages in ``research_jobs.sqlite3`` (invariant #17.8)."""
    if not case_ids:
        return 0
    stores: list[ResearchStore] = []
    default_jobs = _data_dir() / "research_jobs.sqlite3"
    if default_jobs.is_file():
        stores.append(ResearchStore())
    if db_dir is not None:
        local_jobs = db_dir / "research_jobs.sqlite3"
        if local_jobs.is_file() and db_dir.resolve() != _data_dir().resolve():
            stores.append(
                ResearchStore(
                    path=local_jobs,
                    artifacts_dir=db_dir / "research_artifacts",
                )
            )
    if not stores:
        return 0
    unlinked = 0
    for cid in case_ids:
        ref = f"case:{cid}"
        for rs in stores:
            unlinked += rs.unlink_target_ref(ref)
    return unlinked


def purge_closed_cases(
    *,
    store: CaseStore | None = None,
    retention_days: int | None = None,
    redact: bool = False,
    now: datetime | None = None,
) -> RetentionResult:
    """Delete (or redact) closed+replied cases older than ``retention_days``."""
    from ecom_ops.maintenance import is_maintenance_active

    maint_dir = store.path.parent if store is not None and getattr(store, "path", None) else None
    if is_maintenance_active(maint_dir):
        _log.warning("retention_purge_paused_maintenance")
        return RetentionResult(
            ok=False,
            message="Underhållsläge aktivt — retention-purge pausad under återställning.",
        )
    days = DEFAULT_RETENTION_DAYS if retention_days is None else int(retention_days)
    if days < 1:
        return RetentionResult(ok=False, message="retention_days must be >= 1")
    cs = store or CaseStore()
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    cutoff_iso = cutoff.isoformat()
    where_sql, where_params = _eligible_cases_where(cutoff_iso)

    conn = _open_db(cs.path, row_factory=sqlite3.Row, wal=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        target_ids = [
            str(r[0])
            for r in conn.execute(
                f"SELECT id FROM cases WHERE {where_sql}",
                where_params,
            ).fetchall()
        ]
        if redact:
            cur = conn.execute(
                f"""
                UPDATE cases SET
                    from_addr = '[redacted]',
                    subject = '[redacted]',
                    order_id = NULL,
                    draft_reply = NULL,
                    draft_before_regen = NULL,
                    draft_regenerated_at = NULL,
                    initial_draft = NULL,
                    message_id = NULL,
                    dedupe_key = NULL,
                    approval_draft_sha256 = NULL,
                    approval_actor = NULL,
                    approval_expires_at = NULL,
                    approval_nonce = NULL,
                    approval_inbound_id = NULL,
                    approval_recipient = NULL,
                    approval_mailbox = NULL
                WHERE {where_sql}
                """,
                where_params,
            )
            redacted = cur.rowcount
            conn.execute(
                f"""
                UPDATE case_messages SET
                    from_addr = '[redacted]',
                    to_addr = '[redacted]',
                    body = '[redacted]',
                    subject = '[redacted]',
                    message_id = NULL,
                    in_reply_to = NULL,
                    references_header = NULL
                WHERE case_id IN (
                    SELECT id FROM cases
                    WHERE {where_sql}
                )
                """,
                where_params,
            )
            conn.commit()
            unlink_warn = ""
            try:
                _unlink_case_research_refs(target_ids, db_dir=cs.path.parent)
            except Exception as exc:
                unlink_warn = f" (research unlink warning: {str(exc)[:160]})"
            jsonl = purge_sidecar_jsonl(now=now)
            return RetentionResult(
                ok=True,
                message=f"Redacted {redacted} closed/replied cases older than {days}d{unlink_warn}",
                redacted=redacted,
                retention_days=days,
                jsonl_purged=jsonl,
            )
        conn.execute(
            f"""
            DELETE FROM case_messages
            WHERE case_id IN (
                SELECT id FROM cases
                WHERE {where_sql}
            )
            """,
            where_params,
        )
        cur = conn.execute(
            f"""
            DELETE FROM cases
            WHERE {where_sql}
            """,
            where_params,
        )
        deleted = cur.rowcount
        conn.commit()
        unlink_warn = ""
        try:
            _unlink_case_research_refs(target_ids, db_dir=cs.path.parent)
        except Exception as exc:
            unlink_warn = f" (research unlink warning: {str(exc)[:160]})"
        jsonl = purge_sidecar_jsonl(now=now)
        return RetentionResult(
            ok=True,
            message=f"Deleted {deleted} closed/replied cases older than {days}d{unlink_warn}",
            deleted=deleted,
            retention_days=days,
            jsonl_purged=jsonl,
        )
    except Exception as exc:
        conn.rollback()
        return RetentionResult(ok=False, message=f"Retention purge error: {exc}")
    finally:
        conn.close()


def _bare_email_lower(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    _, addr = parseaddr(s)
    addr_s = addr.strip().lower()
    if addr_s and "@" in addr_s:
        return addr_s
    return s.lower()


def gdpr_cases_for_email(conn: Any, email: str) -> list[str]:
    """Case ids matching customer email across case, approval_recipient, or messages."""
    email_l = email.strip().lower()
    escaped = email_l.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like_pat = f"%{escaped}%"
    rows = conn.execute(
        """
        SELECT DISTINCT c.id, c.from_addr, m.from_addr AS msg_from_addr,
               m.to_addr AS msg_to_addr, c.approval_recipient
        FROM cases c
        LEFT JOIN case_messages m ON m.case_id = c.id
        WHERE lower(c.from_addr) LIKE ? ESCAPE '\\'
           OR lower(m.from_addr) LIKE ? ESCAPE '\\'
           OR lower(m.to_addr) LIKE ? ESCAPE '\\'
           OR lower(COALESCE(c.approval_recipient, '')) LIKE ? ESCAPE '\\'
        """,
        (like_pat, like_pat, like_pat, like_pat),
    ).fetchall()
    matched: list[str] = []
    seen: set[str] = set()
    for row in rows:
        cid = str(row[0])
        if cid in seen:
            continue
        if any(_bare_email_lower(row[idx]) == email_l for idx in (1, 2, 3, 4)):
            seen.add(cid)
            matched.append(cid)
    return matched


def gdpr_export(*, email: str, db_path: Path) -> dict[str, Any]:
    """Oscar GDPR export for one email. Validates address."""
    try:
        email = validate_email(email)
    except SecurityError as exc:
        return {"ok": False, "message": str(exc)}
    if not db_path.is_file():
        return {"ok": False, "message": "cases.db not found"}

    conn = _open_db(db_path, row_factory=sqlite3.Row)
    try:
        ids = gdpr_cases_for_email(conn, email)
        if not ids:
            return {
                "ok": True,
                "email": email,
                "cases": [],
                "messages": [],
                "message": "No data found",
            }
        placeholders = ",".join("?" * len(ids))
        cases = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM cases WHERE id IN ({placeholders})", ids
            ).fetchall()
        ]
        messages = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM case_messages WHERE case_id IN ({placeholders})",
                ids,
            ).fetchall()
        ]
        return {
            "ok": True,
            "email": email,
            "cases": cases,
            "messages": messages,
        }
    finally:
        conn.close()


def gdpr_delete(*, email: str, db_path: Path) -> dict[str, Any]:
    """Oscar GDPR delete for one email. Validates address."""
    try:
        email = validate_email(email)
    except SecurityError as exc:
        return {"ok": False, "message": str(exc)}
    if not db_path.is_file():
        return {"ok": False, "message": "cases.db not found"}

    conn = _open_db(db_path, wal=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ids = gdpr_cases_for_email(conn, email)
        if not ids:
            return {
                "ok": True,
                "deleted": 0,
                "message": "No cases found for this email",
            }
        placeholders = ",".join("?" * len(ids))
        conn.execute(
            f"DELETE FROM case_messages WHERE case_id IN ({placeholders})", ids
        )
        conn.execute(f"DELETE FROM cases WHERE id IN ({placeholders})", ids)
        conn.commit()
        unlink_warn: str | None = None
        try:
            _unlink_case_research_refs(ids, db_dir=db_path.parent)
        except Exception as exc:
            unlink_warn = str(exc)[:200]
        res: dict[str, Any] = {
            "ok": True,
            "deleted": len(ids),
            "message": f"Deleted {len(ids)} cases for {email}",
        }
        if unlink_warn:
            res["warning"] = f"research unlink failed: {unlink_warn}"
        return res
    except Exception as exc:
        conn.rollback()
        return {"ok": False, "message": str(exc)[:200]}
    finally:
        conn.close()
