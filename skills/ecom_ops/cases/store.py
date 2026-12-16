"""SQLite-backed support cases created from inbound mail (Cases 2.0)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from ecom_ops.profile import DEFAULT_VIEWER, load_profile

# Bump when adding breaking schema changes; _migrate() applies steps in order.
SCHEMA_VERSION = 9


def _default_db_path() -> Path:
    base = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    base.mkdir(parents=True, exist_ok=True)
    return base / "cases.db"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def scoped_dedupe_key(mailbox_id: str | None, message_id: str | None) -> str | None:
    """Mailbox-scoped dedupe key: provider UIDs are only unique per mailbox."""
    mid = str(message_id or "").strip()
    mb = str(mailbox_id or "").strip()
    if not mid:
        return None
    return f"{mb}:{mid}" if mb else mid


def draft_sha256_of(text: str | None) -> str:
    """SHA-256 of the exact draft text a human approves for sending."""
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _normalize_email_addr(raw: str | None) -> str:
    """Normalize an email header or bare address to lowercase email-only string."""
    s = str(raw or "").strip()
    if not s:
        return ""
    _, addr = parseaddr(s)
    if addr and "@" in addr:
        return addr.strip().lower()
    return s.lower()


_FORWARDED_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|sv|aw)\s*:\s*)*(?:fwd?|vb|vs)\s*:", re.I
)


def is_forwarded_subject(subject: str | None) -> bool:
    """True when subject starts with a forward marker (Fwd:/Fw:/VB:/VS:)."""
    return bool(_FORWARDED_PREFIX_RE.match(str(subject or "")))


def normalize_subject(subject: str) -> str:
    """Strip reply prefixes (Re:/Sv:/Aw:) for thread matching; keep Fwd:/VB: intact."""
    s = (subject or "").strip()
    while True:
        nxt = re.sub(r"^(?:re|sv|aw)\s*:\s*", "", s, flags=re.I).strip()
        if nxt == s:
            return s.lower()
        s = nxt


@dataclass
class Case:
    id: str
    mailbox_id: str
    subject: str
    from_addr: str
    category: str
    status: str
    order_id: str | None
    draft_reply: str | None
    message_id: str | None
    site: str
    market: str | None
    language: str
    created_at: str
    updated_at: str
    escalation_id: str | None = None
    priority: str = "normal"
    assignee: str | None = DEFAULT_VIEWER
    classify_confidence: float | None = None
    classify_method: str | None = None
    suggest_approve: bool = False
    draft_before_regen: str | None = None
    draft_regenerated_at: str | None = None
    # NULL = not observed under null-send; bool = last shadow FU9 decision
    shadow_eligible: bool | None = None
    shadow_deny_reason: str | None = None
    initial_draft: str | None = None
    latest_inbound_at: str | None = None
    first_viewed_at: str | None = None
    first_edited_at: str | None = None

    def shadow_hint(self) -> str | None:
        """Jonatan-facing muted badge text, or None if never observed."""
        if self.shadow_eligible is None:
            return None
        if self.shadow_eligible:
            return "Skugga: skulle skickats"
        labels = {
            "auto_send_disabled": "auto-send av",
            "kill_switch": "kill-switch",
            "escalated": "eskalerat",
            "never_suggest_category": "never-kategori",
            "category_not_allowed": "kategori ej tillåten",
            "low_confidence": "låg confidence",
            "missing_order_id": "saknar order_id",
            "daily_cap": "dygnstak",
        }
        reason = labels.get(
            self.shadow_deny_reason or "",
            self.shadow_deny_reason or "okänd",
        )
        return f"Skugga: nej ({reason})"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mailbox_id": self.mailbox_id,
            "subject": self.subject,
            "from_addr": self.from_addr,
            "category": self.category,
            "status": self.status,
            "order_id": self.order_id,
            "draft_reply": self.draft_reply,
            "message_id": self.message_id,
            "site": self.site,
            "market": self.market,
            "language": self.language,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "escalation_id": self.escalation_id,
            "priority": self.priority,
            "assignee": self.assignee,
            "classify_confidence": self.classify_confidence,
            "classify_method": self.classify_method,
            "suggest_approve": self.suggest_approve,
            "draft_before_regen": self.draft_before_regen,
            "draft_regenerated_at": self.draft_regenerated_at,
            "shadow_eligible": self.shadow_eligible,
            "shadow_deny_reason": self.shadow_deny_reason,
            "initial_draft": self.initial_draft,
            "latest_inbound_at": self.latest_inbound_at,
            "first_viewed_at": self.first_viewed_at,
            "first_edited_at": self.first_edited_at,
        }


@dataclass
class CaseMessage:
    id: str
    case_id: str
    direction: str  # inbound | outbound
    from_addr: str
    to_addr: str
    subject: str
    body: str
    message_id: str | None
    created_at: str
    in_reply_to: str | None = None
    references_header: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "case_id": self.case_id,
            "direction": self.direction,
            "from_addr": self.from_addr,
            "to_addr": self.to_addr,
            "subject": self.subject,
            "body": self.body,
            "message_id": self.message_id,
            "created_at": self.created_at,
            "in_reply_to": self.in_reply_to,
            "references_header": self.references_header,
        }


class CaseStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or _default_db_path()
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def sqlite_posture(self) -> dict[str, Any]:
        """Journal mode + busy timeout (ops/tests)."""
        with self._conn() as conn:
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        return {
            "journal_mode": str(journal).lower(),
            "busy_timeout_ms": int(busy),
        }

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cases (
                    id TEXT PRIMARY KEY,
                    mailbox_id TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    from_addr TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'other',
                    status TEXT NOT NULL DEFAULT 'open',
                    order_id TEXT,
                    draft_reply TEXT,
                    message_id TEXT,
                    site TEXT NOT NULL DEFAULT 'azom',
                    market TEXT,
                    language TEXT NOT NULL DEFAULT 'sv',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    escalation_id TEXT,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    assignee TEXT DEFAULT 'jonatan'
                );
                CREATE TABLE IF NOT EXISTS case_messages (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    from_addr TEXT NOT NULL,
                    to_addr TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    message_id TEXT,
                    created_at TEXT NOT NULL,
                    in_reply_to TEXT,
                    references_header TEXT,
                    FOREIGN KEY (case_id) REFERENCES cases(id)
                );
                CREATE INDEX IF NOT EXISTS idx_cases_status ON cases(status);
                CREATE INDEX IF NOT EXISTS idx_cases_mailbox ON cases(mailbox_id);
                CREATE INDEX IF NOT EXISTS idx_cases_message_id ON cases(message_id);
                CREATE INDEX IF NOT EXISTS idx_case_messages_mid ON case_messages(message_id);
                """
            )
            self._migrate(conn)

    def schema_version(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MAX(version) AS v FROM schema_migrations"
            ).fetchone()
            if row is None or row["v"] is None:
                return 0
            return int(row["v"])

    def _current_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT MAX(version) AS v FROM schema_migrations"
        ).fetchone()
        if row is None or row["v"] is None:
            return 0
        return int(row["v"])

    def _record_version(self, conn: sqlite3.Connection, version: int) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, _now()),
        )

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Apply pending schema steps idempotently."""
        current = self._current_version(conn)
        # Legacy DBs created before schema_migrations: treat as v0 then apply.
        if current == 0:
            # Detect pre-versioned cases table
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "cases" in tables:
                self._migrate_columns(conn)
                self._record_version(conn, 1)
                self._record_version(conn, 2)
                current = 2
            else:
                self._record_version(conn, 1)
                current = 1
        if current < 2:
            self._migrate_columns(conn)
            self._record_version(conn, 2)
            current = 2
        if current < 3:
            self._migrate_v3_suggest(conn)
            self._record_version(conn, 3)
            current = 3
        if current < 4:
            self._migrate_v4_draft_diff(conn)
            self._record_version(conn, 4)
            current = 4
        if current < 5:
            self._migrate_v5_shadow(conn)
            self._record_version(conn, 5)
            current = 5
        if current < 6:
            self._migrate_v6_send_started(conn)
            self._record_version(conn, 6)
            current = 6
        if current < 7:
            self._migrate_v7_mailbox_dedupe_and_approval(conn)
            self._record_version(conn, 7)
            current = 7
        if current < 8:
            self._migrate_v8_drop_message_id_unique(conn)
            self._record_version(conn, 8)
            current = 8
        if current < 9:
            self._migrate_v9_kpi_lifecycle(conn)
            self._record_version(conn, 9)

    def _migrate_columns(self, conn: sqlite3.Connection) -> None:
        case_cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        msg_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(case_messages)").fetchall()
        }
        alters: list[str] = []
        if "escalation_id" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN escalation_id TEXT")
        if "priority" not in case_cols:
            alters.append(
                "ALTER TABLE cases ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'"
            )
        if "assignee" not in case_cols:
            alters.append(
                "ALTER TABLE cases ADD COLUMN assignee TEXT DEFAULT 'jonatan'"
            )
        if "in_reply_to" not in msg_cols:
            alters.append("ALTER TABLE case_messages ADD COLUMN in_reply_to TEXT")
        if "references_header" not in msg_cols:
            alters.append(
                "ALTER TABLE case_messages ADD COLUMN references_header TEXT"
            )
        for sql in alters:
            conn.execute(sql)

    def _migrate_v3_suggest(self, conn: sqlite3.Connection) -> None:
        case_cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        alters: list[str] = []
        if "classify_confidence" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN classify_confidence REAL")
        if "classify_method" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN classify_method TEXT")
        if "suggest_approve" not in case_cols:
            alters.append(
                "ALTER TABLE cases ADD COLUMN suggest_approve INTEGER NOT NULL DEFAULT 0"
            )
        for sql in alters:
            conn.execute(sql)

    def _migrate_v4_draft_diff(self, conn: sqlite3.Connection) -> None:
        case_cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        alters: list[str] = []
        if "draft_before_regen" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN draft_before_regen TEXT")
        if "draft_regenerated_at" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN draft_regenerated_at TEXT")
        for sql in alters:
            conn.execute(sql)

    def _migrate_v5_shadow(self, conn: sqlite3.Connection) -> None:
        """Nullable shadow columns — NULL means not observed (no fake denies)."""
        case_cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        alters: list[str] = []
        if "shadow_eligible" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN shadow_eligible INTEGER")
        if "shadow_deny_reason" not in case_cols:
            alters.append("ALTER TABLE cases ADD COLUMN shadow_deny_reason TEXT")
        for sql in alters:
            conn.execute(sql)

    def _migrate_v6_send_started(self, conn: sqlite3.Connection) -> None:
        """Record whether a sending claim already called the mail transport."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        if "send_started" not in cols:
            conn.execute(
                "ALTER TABLE cases ADD COLUMN send_started INTEGER NOT NULL DEFAULT 0"
            )
        # In-flight rows have an unknown transport outcome. Leave them claimed.
        conn.execute(
            "UPDATE cases SET send_started = 1 WHERE status = 'sending'"
        )

    def _migrate_v7_mailbox_dedupe_and_approval(self, conn: sqlite3.Connection) -> None:
        """Mailbox-scoped dedupe keys + draft-hash approval snapshots."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        alters: list[str] = []
        if "dedupe_key" not in cols:
            alters.append("ALTER TABLE cases ADD COLUMN dedupe_key TEXT")
        for col in (
            "approval_draft_sha256",
            "approval_actor",
            "approval_expires_at",
            "approval_nonce",
            "approval_inbound_id",
            "approval_recipient",
            "approval_mailbox",
        ):
            if col not in cols:
                alters.append(f"ALTER TABLE cases ADD COLUMN {col} TEXT")
        for sql in alters:
            conn.execute(sql)
        # Backfill scoped keys for existing rows (raw Message-IDs stay stored
        # for thread-header matching; dedupe is per mailbox from now on).
        conn.execute(
            "UPDATE cases SET dedupe_key = mailbox_id || ':' || message_id "
            "WHERE message_id IS NOT NULL AND (dedupe_key IS NULL OR dedupe_key = '')"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cases_dedupe_key ON cases(dedupe_key)"
        )

    @staticmethod
    def _has_legacy_message_id_unique(conn: sqlite3.Connection) -> bool:
        """True if ``cases`` still has a global UNIQUE constraint on ``message_id``."""
        for idx in conn.execute("PRAGMA index_list('cases')").fetchall():
            if not int(idx[2]):
                continue
            idx_name = str(idx[1]).replace('"', '""')
            cols = [
                str(r[2])
                for r in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
            ]
            if cols == ["message_id"]:
                return True
        return False

    def _migrate_v8_drop_message_id_unique(self, conn: sqlite3.Connection) -> None:
        """Rebuild ``cases`` without the legacy global UNIQUE on ``message_id``.

        Global UNIQUE(message_id) blocked creating separate cases when two
        mailboxes emitted identical numeric UIDs (e.g. ``17`` on SE and DK).
        Mailbox-scoped ``idx_cases_dedupe_key`` replaces it cleanly.
        """
        # Defensive: ensure v7 columns exist even if version table was altered manually.
        self._migrate_v7_mailbox_dedupe_and_approval(conn)
        if self._has_legacy_message_id_unique(conn):
            col_rows = conn.execute("PRAGMA table_info('cases')").fetchall()
            col_defs: list[str] = []
            col_names: list[str] = []
            for _cid, name, ctype, notnull, dflt_value, pk in col_rows:
                cname = str(name)
                safe_name = cname.replace('"', '""')
                col_names.append(f'"{safe_name}"')
                parts = [f'"{safe_name}"', str(ctype or "TEXT")]
                if pk:
                    parts.append("PRIMARY KEY")
                if notnull and not pk:
                    parts.append("NOT NULL")
                if dflt_value is not None:
                    parts.append(f"DEFAULT {dflt_value}")
                col_defs.append(" ".join(parts))
            cols_csv = ", ".join(col_names)
            # PRAGMA foreign_keys only takes effect outside a transaction.
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(f"CREATE TABLE cases_migrated ({', '.join(col_defs)})")
                conn.execute(
                    f"INSERT INTO cases_migrated ({cols_csv}) SELECT {cols_csv} FROM cases"
                )
                conn.execute("DROP TABLE cases")
                conn.execute("ALTER TABLE cases_migrated RENAME TO cases")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_status ON cases(status)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_mailbox ON cases(mailbox_id)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cases_message_id ON cases(message_id)"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cases_dedupe_key ON cases(dedupe_key)"
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")
            fk_errs = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errs:
                raise sqlite3.IntegrityError(
                    f"Foreign key check failed after cases v8 migration: {fk_errs}"
                )
        else:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_message_id ON cases(message_id)")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_cases_dedupe_key ON cases(dedupe_key)"
            )

    def _migrate_v9_kpi_lifecycle(self, conn: sqlite3.Connection) -> None:
        """Add initial_draft, latest_inbound_at, first_viewed_at, first_edited_at KPI fields."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()}
        alters: list[str] = []
        for col in (
            "initial_draft",
            "latest_inbound_at",
            "first_viewed_at",
            "first_edited_at",
        ):
            if col not in cols:
                alters.append(f"ALTER TABLE cases ADD COLUMN {col} TEXT")
        for sql in alters:
            conn.execute(sql)
        conn.execute(
            "UPDATE cases SET latest_inbound_at = created_at WHERE latest_inbound_at IS NULL"
        )
        conn.execute(
            "UPDATE cases SET initial_draft = COALESCE(draft_before_regen, draft_reply) "
            "WHERE initial_draft IS NULL AND (draft_before_regen IS NOT NULL OR draft_reply IS NOT NULL)"
        )

    def find_by_message_id(
        self, message_id: str, *, mailbox_id: str | None = None
    ) -> Case | None:
        if not message_id:
            return None
        with self._conn() as conn:
            if mailbox_id:
                key = scoped_dedupe_key(mailbox_id, message_id)
                row = conn.execute(
                    "SELECT * FROM cases WHERE dedupe_key = ?", (key,)
                ).fetchone()
                if row:
                    return self._row_to_case(row)
                row = conn.execute(
                    "SELECT * FROM cases WHERE message_id = ? AND mailbox_id = ?",
                    (message_id, mailbox_id),
                ).fetchone()
                if row:
                    return self._row_to_case(row)
                msg = conn.execute(
                    """
                    SELECT c.* FROM case_messages m
                    JOIN cases c ON c.id = m.case_id
                    WHERE m.message_id = ? AND c.mailbox_id = ?
                    LIMIT 1
                    """,
                    (message_id, mailbox_id),
                ).fetchone()
                return self._row_to_case(msg) if msg else None
            row = conn.execute(
                "SELECT * FROM cases WHERE message_id = ?", (message_id,)
            ).fetchone()
            if row:
                return self._row_to_case(row)
            # Also match inbound message ids on threaded follow-ups
            msg = conn.execute(
                "SELECT case_id FROM case_messages WHERE message_id = ? LIMIT 1",
                (message_id,),
            ).fetchone()
            if msg:
                crow = conn.execute(
                    "SELECT * FROM cases WHERE id = ?", (msg["case_id"],)
                ).fetchone()
                return self._row_to_case(crow) if crow else None
        return None

    @staticmethod
    def _extract_thread_candidates(
        in_reply_to: str | None, references_header: str | None
    ) -> list[str]:
        candidates: list[str] = []
        if in_reply_to:
            cleaned = in_reply_to.strip()
            if cleaned:
                candidates.append(cleaned)
        if references_header:
            for part in re.split(r"\s+", references_header.strip()):
                if part and part not in candidates:
                    candidates.append(part)
        return candidates

    def find_thread_identity_conflict(
        self,
        *,
        in_reply_to: str | None,
        references_header: str | None,
        from_addr: str,
        mailbox_id: str | None = None,
    ) -> Case | None:
        """Return existing active/replied case if thread headers match another customer or mailbox."""
        candidates = self._extract_thread_candidates(in_reply_to, references_header)
        if not candidates:
            return None
        norm_sender = _normalize_email_addr(from_addr)
        mb = str(mailbox_id or "").strip()
        with self._conn() as conn:
            for mid in candidates:
                is_rfc_mid = "@" in mid or mid.startswith("<")
                rows: list[sqlite3.Row] = list(
                    conn.execute(
                        """
                        SELECT * FROM cases
                        WHERE message_id = ? AND status IN ('open', 'escalated', 'replied')
                        """,
                        (mid,),
                    ).fetchall()
                )
                rows.extend(
                    conn.execute(
                        """
                        SELECT c.* FROM case_messages m
                        JOIN cases c ON c.id = m.case_id
                        WHERE m.message_id = ?
                          AND c.status IN ('open', 'escalated', 'replied')
                        """,
                        (mid,),
                    ).fetchall()
                )
                for row in rows:
                    row_mb = str(row["mailbox_id"] or "").strip()
                    row_sender = _normalize_email_addr(row["from_addr"])
                    same_mb = (not mb) or (row_mb == mb)
                    if not same_mb:
                        # Bare numeric UIDs are only unique within one mailbox; only
                        # flag cross-mailbox conflict on RFC-style Message-IDs.
                        if is_rfc_mid:
                            return self._row_to_case(row)
                        continue
                    if not norm_sender or row_sender != norm_sender:
                        return self._row_to_case(row)
        return None

    def find_by_thread_headers(
        self,
        *,
        in_reply_to: str | None,
        references_header: str | None,
        from_addr: str,
        subject: str,
        mailbox_id: str | None = None,
    ) -> Case | None:
        """Find open/escalated/replied case by In-Reply-To or References.

        Strict isolation: requires matching mailbox AND normalized customer email.
        Forwarded emails (Fwd:/Fw:/VB:/VS:) and conflicting thread identities never
        auto-merge into an existing thread.
        """
        norm_sender = _normalize_email_addr(from_addr)
        if not norm_sender or norm_sender == "unknown@unknown":
            return None
        mb = str(mailbox_id or "").strip()
        candidates = self._extract_thread_candidates(in_reply_to, references_header)

        with self._conn() as conn:
            for mid in candidates:
                root_rows = conn.execute(
                    """
                    SELECT * FROM cases
                    WHERE message_id = ? AND status IN ('open', 'escalated', 'replied')
                      AND ('' = ? OR mailbox_id = ?)
                    """,
                    (mid, mb, mb),
                ).fetchall()
                for row in root_rows:
                    if _normalize_email_addr(row["from_addr"]) == norm_sender:
                        return self._row_to_case(row)
                msg_rows = conn.execute(
                    """
                    SELECT c.* FROM case_messages m
                    JOIN cases c ON c.id = m.case_id
                    WHERE m.message_id = ?
                      AND c.status IN ('open', 'escalated', 'replied')
                      AND ('' = ? OR c.mailbox_id = ?)
                    """,
                    (mid, mb, mb),
                ).fetchall()
                for row in msg_rows:
                    if _normalize_email_addr(row["from_addr"]) == norm_sender:
                        return self._row_to_case(row)

        # If thread headers referenced a different customer/mailbox, keep separate.
        if candidates and self.find_thread_identity_conflict(
            in_reply_to=in_reply_to,
            references_header=references_header,
            from_addr=from_addr,
            mailbox_id=mailbox_id,
        ):
            return None

        # Forwarded mail must never be absorbed into an existing case via subject.
        if is_forwarded_subject(subject):
            return None

        norm = normalize_subject(subject)
        if not norm:
            return None

        with self._conn() as conn:
            if mb:
                rows = conn.execute(
                    """
                    SELECT * FROM cases
                    WHERE status IN ('open', 'escalated') AND mailbox_id = ?
                    ORDER BY updated_at DESC
                    """,
                    (mb,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM cases
                    WHERE status IN ('open', 'escalated')
                    ORDER BY updated_at DESC
                    """
                ).fetchall()
            for row in rows:
                if _normalize_email_addr(row["from_addr"]) != norm_sender:
                    continue
                if is_forwarded_subject(row["subject"]):
                    continue
                if normalize_subject(row["subject"]) == norm:
                    return self._row_to_case(row)
        return None

    def get(self, case_id: str) -> Case | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM cases WHERE id = ?", (case_id,)
            ).fetchone()
        return self._row_to_case(row) if row else None

    def resolve_id_prefix(self, prefix: str) -> Case | None:
        """Resolve short id prefix (e.g. Telegram id8)."""
        p = (prefix or "").strip().lower()
        if not p:
            return None
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM cases WHERE lower(id) LIKE ? LIMIT 2",
                (f"{p}%",),
            ).fetchall()
        if len(rows) == 1:
            return self._row_to_case(rows[0])
        return None

    def list_cases(
        self,
        *,
        status: str | None = "open",
        mailbox_id: str | None = None,
        category: str | None = None,
        suggest_approve: bool | None = None,
        limit: int = 50,
    ) -> list[Case]:
        sql = "SELECT * FROM cases WHERE 1=1"
        params: list[Any] = []
        if status and status != "all":
            if "," in status:
                parts = [s.strip() for s in status.split(",") if s.strip()]
                placeholders = ",".join("?" * len(parts))
                sql += f" AND status IN ({placeholders})"
                params.extend(parts)
            else:
                sql += " AND status = ?"
                params.append(status)
        if mailbox_id:
            sql += " AND mailbox_id = ?"
            params.append(mailbox_id)
        if category:
            sql += " AND category = ?"
            params.append(category)
        if suggest_approve is not None:
            sql += " AND suggest_approve = ?"
            params.append(1 if suggest_approve else 0)
        sql += (
            " ORDER BY"
            " CASE WHEN status = 'escalated' THEN 0 ELSE 1 END,"
            " CASE WHEN priority = 'high' THEN 0 ELSE 1 END,"
            " CASE WHEN COALESCE(suggest_approve, 0) = 1 THEN 0 ELSE 1 END,"
            " created_at DESC LIMIT ?"
        )
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_case(r) for r in rows]

    def count_by_status(self, status: str) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM cases WHERE status = ?", (status,)
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_suggest_approve(
        self,
        *,
        status: str | None = "open,escalated",
    ) -> int:
        """Count active suggest-approve cases (queue triage)."""
        sql = "SELECT COUNT(*) AS n FROM cases WHERE suggest_approve = 1"
        params: list[Any] = []
        if status and status != "all":
            if "," in status:
                parts = [s.strip() for s in status.split(",") if s.strip()]
                placeholders = ",".join("?" * len(parts))
                sql += f" AND status IN ({placeholders})"
                params.extend(parts)
            else:
                sql += " AND status = ?"
                params.append(status)
        with self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["n"]) if row else 0

    def create_case(
        self,
        *,
        mailbox_id: str,
        subject: str,
        from_addr: str,
        body: str,
        category: str,
        draft_reply: str | None,
        order_id: str | None,
        message_id: str | None,
        site: str | None = None,
        market: str | None = None,
        language: str = "sv",
        to_addr: str = "",
        status: str = "open",
        priority: str = "normal",
        escalation_id: str | None = None,
        assignee: str | None = None,
        in_reply_to: str | None = None,
        references_header: str | None = None,
        classify_confidence: float | None = None,
        classify_method: str | None = None,
        suggest_approve: bool = False,
    ) -> Case:
        if message_id:
            existing = self.find_by_message_id(message_id, mailbox_id=mailbox_id)
            if existing:
                return existing
        prof = load_profile()
        site = site or prof.customer
        if assignee is None:
            assignee = prof.viewer_actor
        case_id = str(uuid.uuid4())
        now = _now()
        case = Case(
            id=case_id,
            mailbox_id=mailbox_id,
            subject=subject or "(no subject)",
            from_addr=from_addr,
            category=category,
            status=status,
            order_id=order_id,
            draft_reply=draft_reply,
            message_id=message_id,
            site=site,
            market=market,
            language=language,
            created_at=now,
            updated_at=now,
            escalation_id=escalation_id,
            priority=priority,
            assignee=assignee,
            classify_confidence=classify_confidence,
            classify_method=classify_method,
            suggest_approve=bool(suggest_approve),
            initial_draft=draft_reply,
            latest_inbound_at=now,
        )
        msg_id = str(uuid.uuid4())
        try:
            return self._insert_case(case, msg_id, from_addr, to_addr, subject, body,
                                    message_id, in_reply_to, references_header, now)
        except sqlite3.IntegrityError:
            if message_id:
                existing = self.find_by_message_id(message_id, mailbox_id=mailbox_id)
                if existing:
                    return existing
            raise

    def _insert_case(
        self,
        case: Case,
        msg_id: str,
        from_addr: str,
        to_addr: str,
        subject: str,
        body: str,
        message_id: str | None,
        in_reply_to: str | None,
        references_header: str | None,
        now: str,
    ) -> Case:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO cases (
                    id, mailbox_id, subject, from_addr, category, status,
                    order_id, draft_reply, message_id, site, market, language,
                    created_at, updated_at, escalation_id, priority, assignee,
                    classify_confidence, classify_method, suggest_approve, dedupe_key,
                    initial_draft, latest_inbound_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    case.id,
                    case.mailbox_id,
                    case.subject,
                    case.from_addr,
                    case.category,
                    case.status,
                    case.order_id,
                    case.draft_reply,
                    case.message_id,
                    case.site,
                    case.market,
                    case.language,
                    case.created_at,
                    case.updated_at,
                    case.escalation_id,
                    case.priority,
                    case.assignee,
                    case.classify_confidence,
                    case.classify_method,
                    1 if case.suggest_approve else 0,
                    scoped_dedupe_key(case.mailbox_id, case.message_id),
                    case.initial_draft,
                    case.latest_inbound_at or case.created_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO case_messages (
                    id, case_id, direction, from_addr, to_addr, subject, body,
                    message_id, created_at, in_reply_to, references_header
                ) VALUES (?, ?, 'inbound', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    case.id,
                    from_addr,
                    to_addr,
                    subject or "",
                    body or "",
                    message_id,
                    now,
                    in_reply_to,
                    references_header,
                ),
            )
        return case

    def append_inbound(
        self,
        case_id: str,
        *,
        from_addr: str,
        to_addr: str,
        subject: str,
        body: str,
        message_id: str | None,
        in_reply_to: str | None = None,
        references_header: str | None = None,
        draft_reply: str | None = None,
        category: str | None = None,
        order_id: str | None = None,
        classify_confidence: float | None = None,
        classify_method: str | None = None,
        suggest_approve: bool | None = None,
        priority: str | None = None,
    ) -> Case | None:
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO case_messages (
                    id, case_id, direction, from_addr, to_addr, subject, body,
                    message_id, created_at, in_reply_to, references_header
                ) VALUES (?, ?, 'inbound', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    case_id,
                    from_addr,
                    to_addr,
                    subject or "",
                    body or "",
                    message_id,
                    now,
                    in_reply_to,
                    references_header,
                ),
            )
            sets = [
                "updated_at = ?",
                "latest_inbound_at = ?",
                "first_viewed_at = NULL",
                "first_edited_at = NULL",
            ]
            params: list[Any] = [now, now]
            # Any new inbound mail invalidates a previously shown approval.
            sets.append(
                "approval_draft_sha256 = NULL, approval_actor = NULL, approval_expires_at = NULL,"
                " approval_nonce = NULL, approval_inbound_id = NULL, approval_recipient = NULL,"
                " approval_mailbox = NULL"
            )
            # Reopen replied threads when customer follows up
            sets.append("status = CASE WHEN status = 'replied' THEN 'open' ELSE status END")
            if draft_reply is not None:
                sets.append("draft_reply = ?")
                params.append(draft_reply)
                sets.append("initial_draft = ?")
                params.append(draft_reply)
            if category is not None:
                sets.append("category = ?")
                params.append(category)
            if order_id is not None:
                sets.append("order_id = ?")
                params.append(order_id)
            if classify_confidence is not None:
                sets.append("classify_confidence = ?")
                params.append(classify_confidence)
            if classify_method is not None:
                sets.append("classify_method = ?")
                params.append(classify_method)
            if suggest_approve is not None:
                sets.append("suggest_approve = ?")
                params.append(1 if suggest_approve else 0)
            if priority is not None:
                sets.append("priority = ?")
                params.append(priority)
            params.append(case_id)
            conn.execute(
                f"UPDATE cases SET {', '.join(sets)} WHERE id = ?",
                params,
            )
        return self.get(case_id)

    def update_draft(self, case_id: str, draft: str) -> Case | None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases SET draft_reply = ?, updated_at = ?,
                    initial_draft = COALESCE(initial_draft, ?),
                    approval_draft_sha256 = NULL, approval_actor = NULL,
                    approval_expires_at = NULL, approval_nonce = NULL,
                    approval_inbound_id = NULL, approval_recipient = NULL,
                    approval_mailbox = NULL
                WHERE id = ?
                """,
                (draft, _now(), draft, case_id),
            )
        return self.get(case_id)

    def mark_viewed(self, case_id: str) -> Case | None:
        """Record first operator inspection time for the current inbound cycle (without changing updated_at)."""
        now = _now()
        with self._conn() as conn:
            conn.execute(
                "UPDATE cases SET first_viewed_at = ? WHERE id = ? AND first_viewed_at IS NULL",
                (now, case_id),
            )
        return self.get(case_id)

    def mark_first_edited(self, case_id: str) -> None:
        """Record first human edit time for the current inbound cycle."""
        now = _now()
        with self._conn() as conn:
            conn.execute(
                "UPDATE cases SET first_edited_at = ? WHERE id = ? AND first_edited_at IS NULL",
                (now, case_id),
            )

    def set_suggest_approve(self, case_id: str, value: bool) -> Case | None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases SET suggest_approve = ?, updated_at = ?
                WHERE id = ?
                """,
                (1 if value else 0, _now(), case_id),
            )
        return self.get(case_id)

    def set_shadow_decision(
        self,
        case_id: str,
        *,
        eligible: bool,
        deny_reason: str | None,
    ) -> Case | None:
        """Persist last FU9 shadow observation (null-send profile)."""
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases
                SET shadow_eligible = ?, shadow_deny_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    1 if eligible else 0,
                    None if eligible else deny_reason,
                    _now(),
                    case_id,
                ),
            )
        return self.get(case_id)

    def list_shadow_observed(
        self,
        *,
        since_iso: str | None = None,
        limit: int = 500,
    ) -> list[Case]:
        """Cases with a recorded shadow decision (latest columns, not history)."""
        sql = "SELECT * FROM cases WHERE shadow_eligible IS NOT NULL"
        params: list[Any] = []
        if since_iso:
            sql += " AND updated_at >= ?"
            params.append(since_iso)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_case(r) for r in rows]

    def set_status(self, case_id: str, status: str) -> Case | None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE cases SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now(), case_id),
            )
        return self.get(case_id)

    def set_escalation(
        self,
        case_id: str,
        escalation_id: str,
        *,
        priority: str = "high",
        status: str = "escalated",
    ) -> Case | None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases
                SET escalation_id = ?, priority = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (escalation_id, priority, status, _now(), case_id),
            )
        return self.get(case_id)

    def latest_inbound_id(self, case_id: str) -> str:
        """Row id of the newest inbound message (approval freshness anchor)."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id FROM case_messages
                WHERE case_id = ? AND direction = 'inbound'
                ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                (case_id,),
            ).fetchone()
        return str(row["id"]) if row else ""

    def record_approval_snapshot(
        self, case_id: str, *, actor: str, ttl_seconds: int = 1800
    ) -> dict[str, Any] | None:
        """Pin the exact draft a human was shown for a later atomic send claim."""
        case = self.get(case_id)
        if case is None or not (case.draft_reply or "").strip():
            return None
        snapshot = {
            "case_id": case_id,
            "draft_sha256": draft_sha256_of(case.draft_reply),
            "actor": str(actor or ""),
            "expires_at": (
                datetime.now(UTC) + timedelta(seconds=max(60, int(ttl_seconds)))
            ).isoformat(),
            "nonce": str(uuid.uuid4()),
            "inbound_id": self.latest_inbound_id(case_id),
            "recipient": _normalize_email_addr(case.from_addr),
            "mailbox_id": str(case.mailbox_id or ""),
        }
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases SET
                    approval_draft_sha256 = ?, approval_actor = ?,
                    approval_expires_at = ?, approval_nonce = ?,
                    approval_inbound_id = ?, approval_recipient = ?,
                    approval_mailbox = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    snapshot["draft_sha256"],
                    snapshot["actor"],
                    snapshot["expires_at"],
                    snapshot["nonce"],
                    snapshot["inbound_id"],
                    snapshot["recipient"],
                    snapshot["mailbox_id"],
                    _now(),
                    case_id,
                ),
            )
        return snapshot

    def approval_snapshot(self, case_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT approval_draft_sha256, approval_actor, approval_expires_at,
                       approval_nonce, approval_inbound_id, approval_recipient,
                       approval_mailbox
                FROM cases WHERE id = ?
                """,
                (case_id,),
            ).fetchone()
        if row is None or not row["approval_draft_sha256"]:
            return None
        return {
            "draft_sha256": str(row["approval_draft_sha256"] or ""),
            "actor": str(row["approval_actor"] or ""),
            "expires_at": str(row["approval_expires_at"] or ""),
            "nonce": str(row["approval_nonce"] or ""),
            "inbound_id": str(row["approval_inbound_id"] or ""),
            "recipient": str(row["approval_recipient"] or ""),
            "mailbox_id": str(row["approval_mailbox"] or ""),
        }

    def validate_approval_snapshot(
        self,
        case_id: str,
        *,
        expected_draft_sha256: str | None = None,
        expected_inbound_id: str | None = None,
        expected_recipient: str | None = None,
        expected_mailbox_id: str | None = None,
        approval_nonce: str | None = None,
        actor: str | None = None,
        require_snapshot: bool = False,
        check_draft_hash: bool = True,
    ) -> str:
        """Return '' when sending the current draft is approval-valid, else a reason."""
        case = self.get(case_id)
        if case is None:
            return "case_not_found"
        current_sha = draft_sha256_of(case.draft_reply)
        current_inbound = self.latest_inbound_id(case_id)
        current_recipient = _normalize_email_addr(case.from_addr)
        current_mailbox = str(case.mailbox_id or "")

        if check_draft_hash and expected_draft_sha256 and expected_draft_sha256 != current_sha:
            return "draft_changed"
        if expected_inbound_id is not None and expected_inbound_id != current_inbound:
            return "new_inbound"
        if expected_recipient and _normalize_email_addr(expected_recipient) != current_recipient:
            return "recipient_changed"
        if expected_mailbox_id and str(expected_mailbox_id) != current_mailbox:
            return "mailbox_changed"

        has_pin = bool(
            require_snapshot
            or approval_nonce is not None
            or expected_draft_sha256
            or expected_inbound_id is not None
            or expected_recipient
            or expected_mailbox_id
        )
        snap = self.approval_snapshot(case_id)
        if snap is None:
            return "approval_invalidated" if has_pin else ""
        if check_draft_hash and snap["draft_sha256"] != current_sha:
            return "draft_changed"
        expires = str(snap["expires_at"] or "")
        try:
            exp_dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=UTC)
            if exp_dt < datetime.now(UTC):
                return "approval_expired"
        except ValueError:
            return "approval_expired"
        if current_inbound != snap["inbound_id"]:
            return "new_inbound"
        if (
            _normalize_email_addr(snap["recipient"]) != current_recipient
            or snap["mailbox_id"] != current_mailbox
        ):
            return "recipient_changed"
        if approval_nonce is not None and snap["nonce"] != approval_nonce:
            return "nonce_mismatch"
        if actor and snap["actor"] and snap["actor"].strip().lower() != str(actor).strip().lower():
            return "actor_mismatch"
        return ""

    def claim_for_send(
        self,
        case_id: str,
        *,
        expected_draft_sha256: str | None = None,
        expected_inbound_id: str | None = None,
        expected_recipient: str | None = None,
        expected_mailbox_id: str | None = None,
        approval_nonce: str | None = None,
        actor: str | None = None,
        require_snapshot: bool = False,
        check_draft_hash: bool = True,
    ) -> Case | None:
        """Atomically claim open/escalated case for outbound send.

        Sets status to ``sending`` and consumes any active one-time approval
        snapshot inside ``BEGIN IMMEDIATE``. Returns None if another claim won,
        the case is not active, or approval binding fails.
        """
        now = _now()
        has_pin = bool(
            require_snapshot
            or approval_nonce is not None
            or expected_draft_sha256
            or expected_inbound_id is not None
            or expected_recipient
            or expected_mailbox_id
        )
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM cases WHERE id = ?", (case_id,)
            ).fetchone()
            if row is None or str(row["status"]) not in ("open", "escalated"):
                conn.rollback()
                return None
            # Approval binding is re-verified inside the claim transaction:
            # the draft, latest inbound message, recipient, mailbox, actor,
            # expiry, and one-time nonce must still match what the human reviewed.
            current_sha = draft_sha256_of(row["draft_reply"])
            current_recipient = _normalize_email_addr(row["from_addr"])
            current_mailbox = str(row["mailbox_id"] or "")
            latest_inbound = conn.execute(
                """
                SELECT id FROM case_messages
                WHERE case_id = ? AND direction = 'inbound'
                ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                (case_id,),
            ).fetchone()
            latest_id = str(latest_inbound["id"]) if latest_inbound else ""

            if check_draft_hash and expected_draft_sha256 and expected_draft_sha256 != current_sha:
                conn.rollback()
                return None
            if expected_inbound_id is not None and expected_inbound_id != latest_id:
                conn.rollback()
                return None
            if expected_recipient and _normalize_email_addr(expected_recipient) != current_recipient:
                conn.rollback()
                return None
            if expected_mailbox_id and str(expected_mailbox_id) != current_mailbox:
                conn.rollback()
                return None

            snap_sha = str(row["approval_draft_sha256"] or "")
            if not snap_sha:
                if has_pin:
                    conn.rollback()
                    return None
            else:
                if check_draft_hash and snap_sha != current_sha:
                    conn.rollback()
                    return None
                exp_raw = str(row["approval_expires_at"] or "")
                try:
                    exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=UTC)
                    if exp_dt < datetime.now(UTC):
                        conn.rollback()
                        return None
                except ValueError:
                    conn.rollback()
                    return None
                if latest_id != str(row["approval_inbound_id"] or ""):
                    conn.rollback()
                    return None
                if _normalize_email_addr(row["approval_recipient"]) != current_recipient:
                    conn.rollback()
                    return None
                if str(row["approval_mailbox"] or "") != current_mailbox:
                    conn.rollback()
                    return None
                if approval_nonce is not None and str(row["approval_nonce"] or "") != approval_nonce:
                    conn.rollback()
                    return None
                snap_actor = str(row["approval_actor"] or "").strip().lower()
                if actor and snap_actor and snap_actor != str(actor).strip().lower():
                    conn.rollback()
                    return None

            cur = conn.execute(
                """
                UPDATE cases SET
                    status = 'sending', send_started = 0, updated_at = ?,
                    approval_draft_sha256 = NULL, approval_actor = NULL,
                    approval_expires_at = NULL, approval_nonce = NULL,
                    approval_inbound_id = NULL, approval_recipient = NULL,
                    approval_mailbox = NULL
                WHERE id = ? AND status IN ('open', 'escalated')
                """,
                (now, case_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return None
        return self.get(case_id)

    def release_send_claim(
        self, case_id: str, *, status: str = "open"
    ) -> Case | None:
        """Revert a ``sending`` claim after a failed outbound send."""
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases SET status = ?, updated_at = ?
                WHERE id = ? AND status = 'sending'
                """,
                (status, now, case_id),
            )
        return self.get(case_id)

    def mark_send_started(self, case_id: str) -> bool:
        """Mark a sending claim immediately before the mail transport is called.

        The stale-claim sweeper does not reopen a row once this is set.
        """
        now = _now()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE cases SET send_started = 1, updated_at = ?
                WHERE id = ? AND status = 'sending'
                """,
                (now, case_id),
            )
            return cur.rowcount == 1

    def mark_replied(
        self,
        case_id: str,
        *,
        outbound_body: str,
        to_addr: str,
        from_addr: str,
        subject: str,
        message_id: str | None = None,
    ) -> Case | None:
        now = _now()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE cases SET status = 'replied', updated_at = ?
                WHERE id = ? AND status = 'sending'
                """,
                (now, case_id),
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                """
                INSERT INTO case_messages (
                    id, case_id, direction, from_addr, to_addr, subject, body,
                    message_id, created_at, in_reply_to, references_header
                ) VALUES (?, ?, 'outbound', ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    str(uuid.uuid4()),
                    case_id,
                    from_addr,
                    to_addr,
                    subject,
                    outbound_body,
                    message_id,
                    now,
                ),
            )
        return self.get(case_id)

    def close(self, case_id: str) -> Case | None:
        """Close only open/escalated cases. Refuses sending/replied."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE cases SET status = 'closed', updated_at = ?
                WHERE id = ? AND status IN ('open', 'escalated')
                """,
                (_now(), case_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get(case_id)

    def release_stale_send_claims(self, *, max_age_seconds: int = 600) -> int:
        """Revert unsent ``sending`` claims older than ``max_age_seconds`` to open.

        A claim whose mail transport was invoked stays ``sending``. Oscar
        reconciles it. Reopening that row would allow a second customer mail.
        """
        cutoff = datetime.now(UTC).timestamp() - max(60, int(max_age_seconds))
        released = 0
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, updated_at FROM cases WHERE status = 'sending'"
            ).fetchall()
            now = _now()
            for row in rows:
                raw = str(row["updated_at"] or "")
                try:
                    ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if ts.timestamp() >= cutoff:
                        continue
                except ValueError:
                    continue
                if self._telegram_approve_job_unresolved(str(row["id"])):
                    # A durable Telegram approval is still running, or its
                    # external send outcome is uncertain after a restart.
                    # Reopening here could authorize a duplicate customer mail.
                    continue
                cur = conn.execute(
                    """
                    UPDATE cases SET status = 'open', updated_at = ?
                    WHERE id = ? AND status = 'sending'
                      AND COALESCE(send_started, 0) = 0
                    """,
                    (now, row["id"]),
                )
                released += int(cur.rowcount)
        return released

    @staticmethod
    def _telegram_approve_job_unresolved(case_id: str) -> bool:
        """Fail closed while a matching durable Telegram send needs reconciliation."""
        jobs_path = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data")) / "telegram_jobs.sqlite3"
        if not jobs_path.is_file():
            return False
        id8 = str(case_id)[:8]
        callback_exact = f'%"data":"cases:approve:{id8}"%'
        callback_token = f'%"data":"cases:approve:{id8}:%'
        command_pattern = f'%"text":"/cases approve {id8}%'
        try:
            with contextlib.closing(sqlite3.connect(jobs_path, timeout=0.5)) as jobs:
                with jobs:
                    row = jobs.execute(
                        "SELECT 1 FROM bot_jobs WHERE side_effect_started=1 "
                        "AND (state IN ('running','needs_reconciliation') "
                        "OR (state='reconciled' AND reconciliation_outcome='done')) "
                        "AND (payload_json LIKE ? OR payload_json LIKE ? OR payload_json LIKE ?) LIMIT 1",
                        (callback_exact, callback_token, command_pattern),
                    ).fetchone()
            return row is not None
        except sqlite3.Error:
            # If the job ledger cannot be read, leave the sending claim for
            # Oscar to reconcile instead of reopening a possibly sent reply.
            return True

    def patch_after_regen(
        self,
        case_id: str,
        *,
        draft: str,
        draft_before_regen: str,
        category: str,
        order_id: str | None,
        classify_confidence: float | None,
        classify_method: str | None,
        suggest_approve: bool,
    ) -> Case | None:
        """Update draft + AI fields without inserting phantom messages."""
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE cases SET
                    draft_reply = ?,
                    approval_draft_sha256 = NULL, approval_actor = NULL,
                    approval_expires_at = NULL, approval_nonce = NULL,
                    approval_inbound_id = NULL, approval_recipient = NULL,
                    approval_mailbox = NULL,
                    draft_before_regen = ?,
                    draft_regenerated_at = ?,
                    category = ?,
                    order_id = COALESCE(?, order_id),
                    classify_confidence = ?,
                    classify_method = ?,
                    suggest_approve = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    draft,
                    draft_before_regen,
                    now,
                    category,
                    order_id,
                    classify_confidence,
                    classify_method,
                    1 if suggest_approve else 0,
                    now,
                    case_id,
                ),
            )
        return self.get(case_id)

    def messages(self, case_id: str) -> list[CaseMessage]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM case_messages WHERE case_id = ? ORDER BY created_at ASC",
                (case_id,),
            ).fetchall()
        return [self._row_to_msg(r) for r in rows]

    @staticmethod
    def _row_to_case(row: sqlite3.Row) -> Case:
        keys = row.keys()
        conf = None
        if "classify_confidence" in keys and row["classify_confidence"] is not None:
            conf = float(row["classify_confidence"])
        method = None
        if "classify_method" in keys and row["classify_method"]:
            method = str(row["classify_method"])
        suggest = False
        if "suggest_approve" in keys and row["suggest_approve"] is not None:
            suggest = bool(int(row["suggest_approve"]))
        return Case(
            id=row["id"],
            mailbox_id=row["mailbox_id"],
            subject=row["subject"],
            from_addr=row["from_addr"],
            category=row["category"],
            status=row["status"],
            order_id=row["order_id"],
            draft_reply=row["draft_reply"],
            message_id=row["message_id"],
            site=row["site"],
            market=row["market"],
            language=row["language"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            escalation_id=row["escalation_id"] if "escalation_id" in keys else None,
            priority=(row["priority"] if "priority" in keys and row["priority"] else "normal"),
            assignee=row["assignee"] if "assignee" in keys else DEFAULT_VIEWER,
            classify_confidence=conf,
            classify_method=method,
            suggest_approve=suggest,
            draft_before_regen=(
                str(row["draft_before_regen"])
                if "draft_before_regen" in keys and row["draft_before_regen"]
                else None
            ),
            draft_regenerated_at=(
                str(row["draft_regenerated_at"])
                if "draft_regenerated_at" in keys and row["draft_regenerated_at"]
                else None
            ),
            shadow_eligible=(
                bool(int(row["shadow_eligible"]))
                if "shadow_eligible" in keys and row["shadow_eligible"] is not None
                else None
            ),
            shadow_deny_reason=(
                str(row["shadow_deny_reason"])
                if "shadow_deny_reason" in keys and row["shadow_deny_reason"]
                else None
            ),
            initial_draft=(
                str(row["initial_draft"])
                if "initial_draft" in keys and row["initial_draft"] is not None
                else None
            ),
            latest_inbound_at=(
                str(row["latest_inbound_at"])
                if "latest_inbound_at" in keys and row["latest_inbound_at"]
                else None
            ),
            first_viewed_at=(
                str(row["first_viewed_at"])
                if "first_viewed_at" in keys and row["first_viewed_at"]
                else None
            ),
            first_edited_at=(
                str(row["first_edited_at"])
                if "first_edited_at" in keys and row["first_edited_at"]
                else None
            ),
        )

    @staticmethod
    def _row_to_msg(row: sqlite3.Row) -> CaseMessage:
        keys = row.keys()
        return CaseMessage(
            id=row["id"],
            case_id=row["case_id"],
            direction=row["direction"],
            from_addr=row["from_addr"],
            to_addr=row["to_addr"],
            subject=row["subject"],
            body=row["body"],
            message_id=row["message_id"],
            created_at=row["created_at"],
            in_reply_to=row["in_reply_to"] if "in_reply_to" in keys else None,
            references_header=(
                row["references_header"] if "references_header" in keys else None
            ),
        )
