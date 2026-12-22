"""Durable SQLite job queue for Meta Messenger webhook turns.

Prevents Meta webhook 20s timeouts on slow LLM/WP turns, keeps `mid`
deduplication atomic across retries/restarts, and only replays interrupted
jobs that have not yet reached the handler.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ecom_ops.bot import dashboard_links
from ecom_ops.bot.actors import ChannelActorDenied, channel_peer_allowed, resolve_channel_actor
from ecom_ops.bot.messenger_adapter import (
    InboundEvent,
    process_inbound,
    send_bot_reply,
    send_sender_action,
)
from ecom_ops.bot.mission_handlers import queue_safe_mission_text
from ecom_ops.bot.progress_events import sanitize_status_fragment
from ecom_ops.bot.reply import ActionButton, ActionMarkup, BotReply, with_dashboard_footer
from ecom_ops.bot.store import ConversationStore
from ecom_ops.model_router.store import file_lock
from ecom_ops.research.config import is_mock_mode
from ecom_ops.runtime_env import env_flag

log = logging.getLogger(__name__)

_MAX_ATTEMPTS = 2
_RECOVERY_INTERVAL_S = 15.0
_MESSENGER_24H_WINDOW_S = 24 * 3600
_RESEARCH_TERMINAL_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})
_WORKERS_LOCK = threading.Lock()
_QUEUES: dict[str, MessengerJobQueue] = {}


def _authorized_actor(peer_id: str) -> str | None:
    """Resolve the current permission before storing, resuming or delivering a job."""
    if not peer_id or not channel_peer_allowed("messenger", peer_id):
        return None
    try:
        return resolve_channel_actor("messenger", peer_id) or None
    except ChannelActorDenied:
        return None


def _parse_iso_timestamp(value: str | None) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _within_messenger_24h_window(
    peer_id: str,
    *,
    data_dir: Path,
    job_created_at: str | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True if ``peer_id`` had inbound activity within Meta's 24h RESPONSE window."""
    now = float(now_ts) if now_ts is not None else time.time()
    candidates: list[float] = []

    job_ts = _parse_iso_timestamp(job_created_at)
    if job_ts is not None:
        candidates.append(job_ts)

    q_db = data_dir / "messenger_jobs.sqlite3"
    if q_db.is_file():
        try:
            conn = sqlite3.connect(str(q_db), timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT MAX(created_at) FROM messenger_jobs WHERE peer_id=?",
                    (str(peer_id),),
                ).fetchone()
                if row and row[0] is not None:
                    candidates.append(float(row[0]))
            finally:
                conn.close()
        except Exception as exc:
            log.warning("Messenger 24h window DB check failed (%s)", type(exc).__name__)

    state_path = data_dir / "messenger_state.json"
    if state_path.is_file():
        try:
            conv = ConversationStore(path=state_path)
            st = conv.get(peer_id)
            if isinstance(st, dict) and st.get("updated_at") is not None:
                candidates.append(float(st["updated_at"]))
        except Exception as exc:
            log.warning("Messenger 24h window state check failed (%s)", type(exc).__name__)

    if not candidates:
        return False
    latest = max(candidates)
    return 0.0 <= (now - latest) <= _MESSENGER_24H_WINDOW_S or latest > now


def build_messenger_research_completion_reply(
    job: Any,
    *,
    data_dir: Path | str | None = None,
    store: Any | None = None,
) -> BotReply:
    """Build a concise Swedish Messenger completion reply with HTTPS dashboard link + Quick Replies."""
    base = Path(data_dir) if data_dir is not None else Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    rid = str(getattr(job, "research_id", "") or "")
    status = str(getattr(job, "status", "") or "").lower()
    spec = getattr(job, "spec", None)
    topic = sanitize_status_fragment(getattr(spec, "topic", "") if spec else "", max_len=120)
    brief_url = dashboard_links.research_brief_url(rid)

    if status in {"cancelled", "failed"}:
        quick_actions = ActionMarkup(
            rows=[
                [
                    ActionButton(label="Status", payload=f"research:status:{rid}"),
                    ActionButton(label="Ärenden", payload="cases:list"),
                ],
                *([[ActionButton(label="Öppna i dashboard", url=brief_url)]] if brief_url else []),
            ]
        )
    else:
        quick_actions = ActionMarkup(
            rows=[
                [
                    ActionButton(label="Visa brief", payload=f"research:show:{rid}"),
                    ActionButton(label="Status", payload=f"research:status:{rid}"),
                ],
                [
                    ActionButton(label="Alla jobb", payload=f"research:list:{rid}"),
                    ActionButton(label="Ärenden", payload="cases:list"),
                ],
                *([[ActionButton(label="Öppna i dashboard", url=brief_url)]] if brief_url else []),
            ]
        )

    if status == "cancelled":
        text = f"🛑 Research {rid} avbröts."
        if topic:
            text += f"\nÄmne: {topic}"
        return BotReply(text=with_dashboard_footer(text, brief_url), actions=quick_actions)

    if status == "failed":
        err_cls = sanitize_status_fragment(getattr(job, "error_class", "") or "", max_len=60)
        suffix = f" ({err_cls})" if err_cls else ""
        text = f"⚠️ Research {rid} misslyckades{suffix}."
        if topic:
            text += f"\nÄmne: {topic}"
        return BotReply(text=with_dashboard_footer(text, brief_url), actions=quick_actions)

    brief_payload: dict[str, Any] = {}
    if status in {"completed", "partial"}:
        rstore = store
        created_rstore = False
        if rstore is None and (base / "research_jobs.sqlite3").is_file():
            from ecom_ops.research.store import ResearchStore

            rstore = ResearchStore(
                path=base / "research_jobs.sqlite3",
                artifacts_dir=base / "research_artifacts",
            )
            created_rstore = True
        if rstore is not None:
            try:
                loaded = rstore.read_brief(rid)
                if isinstance(loaded, dict) and loaded.get("ok"):
                    brief_payload = loaded
            except Exception as exc:
                log.warning("Messenger brief read failed for %s (%s)", rid, type(exc).__name__)
                brief_payload = {}
            finally:
                if created_rstore and callable(getattr(rstore, "close", None)):
                    try:
                        rstore.close()
                    except Exception as exc:
                        log.debug("ResearchStore close skipped (%s)", type(exc).__name__)

    brief = brief_payload.get("brief") if isinstance(brief_payload.get("brief"), dict) else {}
    header = "🔎 Delvis research klar" if status == "partial" else "🔎 Research klar"
    ev_status = str(
        brief.get("evidence_status") or getattr(job, "evidence_status", "") or "insufficient"
    )
    provenance = str(brief.get("provenance") or "mock")
    prov_label = "mock" if provenance in {"mock", "mock_fixture"} else "live"

    lines = [f"{header} ({rid}) · {ev_status} · {prov_label}"]
    if topic:
        lines.append(f"Ämne: {topic}")

    summary = str(brief.get("summary") or "").strip()
    if summary:
        if len(summary) > 1400:
            summary = summary[:1397].rstrip() + "…"
        lines.extend(["", summary])

    recs = [str(r).strip() for r in (brief.get("recommendations") or []) if str(r).strip()]
    if recs:
        lines.append("")
        lines.append("Rekommendationer:")
        for rec in recs[:3]:
            lines.append(f"• {rec[:220]}")

    cits = [c for c in (brief.get("citations") or []) if isinstance(c, dict)]
    if cits:
        lines.append("")
        lines.append(f"Källor ({len(cits)} st):")
        for cit in cits[:3]:
            cid = str(cit.get("id") or "S")
            title = str(cit.get("title") or cit.get("domain") or "")[:90]
            domain = str(cit.get("domain") or "")[:60]
            lines.append(f"[{cid}] {title} ({domain})" if domain else f"[{cid}] {title}")

    return BotReply(
        text=with_dashboard_footer("\n".join(lines), brief_url),
        actions=quick_actions,
    )


def _update_messenger_session_research_ids(
    peer_id: str,
    research_id: str,
    *,
    data_dir: Path,
) -> None:
    try:
        conv = ConversationStore(path=data_dir / "messenger_state.json")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            sess = dict(state.get("session") or {})
            recent = [str(x) for x in (sess.get("recent_research_ids") or []) if str(x).strip()]
            sess["last_research_id"] = research_id
            sess["recent_research_ids"] = ([research_id] + [x for x in recent if x != research_id])[:5]
            state["session"] = sess
            return state

        conv.update_atomic(peer_id, _mutate)
    except Exception as exc:
        log.warning("Messenger session research_id update failed (%s)", type(exc).__name__)


def _delivery_result_succeeded(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("dry_run") is True:
        return True
    if item.get("ok") is False or item.get("error"):
        return False
    return item.get("ok") is True or bool(item.get("message_id"))


def _reply_error(parts: list[dict[str, Any]], *, dry_run: bool) -> str:
    """Return only stable, non-sensitive reasons. A partial reply is a failure."""
    if not parts:
        return "" if dry_run and is_mock_mode() else "reply_unconfirmed"
    for part in parts:
        if not _delivery_result_succeeded(part):
            reason = part.get("error_class") if isinstance(part, dict) else None
            if reason in ("auth", "config", "rate_limit", "unavailable"):
                return f"reply_{reason}"
            return "reply_unconfirmed"
        if part.get("dry_run") and not is_mock_mode():
            return "reply_suppressed"
    return ""


def deliver_messenger_research_completion(
    job: Any,
    *,
    data_dir: Path | str | None = None,
    page_token: str | None = None,
    dry_run: bool | None = None,
    store: Any | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]] | None:
    """Push terminal Messenger research completion via ``send_bot_reply`` inside 24h window."""
    if str(getattr(job, "channel", "") or "").lower() != "messenger":
        return None
    peer_id = str(getattr(job, "peer_id", "") or "").strip()
    if not peer_id:
        return None
    status = str(getattr(job, "status", "") or "").lower()
    if status not in _RESEARCH_TERMINAL_STATUSES:
        return None
    if str(getattr(job, "delivery_state", "pending") or "pending") not in ("pending", "sending"):
        return None

    base = Path(data_dir) if data_dir is not None else Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    rid = str(getattr(job, "research_id", "") or "")
    rstore = store
    created_rstore = False
    if rstore is None and (base / "research_jobs.sqlite3").is_file():
        from ecom_ops.research.store import ResearchStore

        rstore = ResearchStore(
            path=base / "research_jobs.sqlite3",
            artifacts_dir=base / "research_artifacts",
        )
        created_rstore = True

    if rstore is None:
        return None  # No durable owner to confirm or record this delivery.
    # Callback and periodic sweep can observe the same pending result. Use a
    # bounded set of locks and re-read under the lock before any outbound call.
    stripe = hashlib.sha256(rid.encode()).hexdigest()[0]
    lock_path = base / f"messenger-research-{stripe}.lock"
    try:
        with ExitStack() as locks:
            try:
                locks.enter_context(file_lock(lock_path, timeout=0, label="messenger-research"))
            except TimeoutError:
                return None  # The sweep will check the busy stripe again.
            current = rstore.get_job(rid)
            if not current or current.channel != "messenger" or current.peer_id != peer_id:
                return None
            if current.delivery_state == "sending":
                # The previous worker disappeared before acknowledging its send.
                rstore.update_progress(rid, delivery_state="failed")
                return None
            if current.delivery_state != "pending" or current.status not in _RESEARCH_TERMINAL_STATUSES:
                return None
            if _authorized_actor(peer_id) != current.actor:
                rstore.update_progress(rid, delivery_state="failed")
                return None
            if not _within_messenger_24h_window(
                peer_id, data_dir=base, job_created_at=current.created_at, now_ts=now_ts
            ):
                rstore.update_progress(rid, delivery_state="expired_window")
                return None

            reply = build_messenger_research_completion_reply(current, data_dir=base, store=rstore)
            tok = page_token
            if tok is None:
                tok = (os.environ.get("MESSENGER_PAGE_ACCESS_TOKEN") or "").strip() or None
            is_dry = dry_run if dry_run is not None else (not tok)
            if not rstore.update_progress(rid, delivery_state="sending"):
                return None
            try:
                results = send_bot_reply(peer_id, reply, page_token=tok, dry_run=is_dry)
            except Exception:
                rstore.update_progress(rid, delivery_state="failed")
                raise
            if results and not _reply_error(results, dry_run=is_dry):
                rstore.update_progress(rid, delivery_state="delivered")
                _update_messenger_session_research_ids(peer_id, rid, data_dir=base)
            elif results and all(
                isinstance(r, dict) and r.get("error_class") == "rate_limit" and r.get("ok") is False
                for r in results
            ):
                rstore.update_progress(rid, delivery_state="pending")
            else:
                rstore.update_progress(rid, delivery_state="failed")
            return results
    finally:
        if created_rstore and rstore is not None and callable(getattr(rstore, "close", None)):
            try:
                rstore.close()
            except Exception as exc:
                log.debug("ResearchStore close skipped (%s)", type(exc).__name__)


def on_messenger_research_complete(
    job: Any,
    *,
    data_dir: Path | str | None = None,
    page_token: str | None = None,
    dry_run: bool | None = None,
) -> list[dict[str, Any]] | None:
    """Worker completion callback wrapper for Messenger research jobs."""
    return deliver_messenger_research_completion(
        job,
        data_dir=data_dir,
        page_token=page_token,
        dry_run=dry_run,
    )


class MessengerJobQueue:
    """SQLite-backed durable queue + bounded background worker pool."""

    def __init__(self, db_path: str | Path, *, max_workers: int = 2) -> None:
        self.db_path = Path(db_path)
        self.max_workers = max(1, min(4, int(max_workers)))
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._worker_lock = threading.Lock()
        self._sweep_lock = threading.Lock()
        self._last_sweep_at: float = 0.0
        self._last_reconcile_at: float = 0.0
        self._delivery_backoff: dict[str, tuple[int, float]] = {}
        self._threads: list[threading.Thread] = []
        self._handler_factory: Callable[[], Any] | None = None
        self._page_token: str | None = None
        self._dry_run: bool = True
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messenger_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mid TEXT UNIQUE,
                    peer_id TEXT NOT NULL,
                    queued_actor TEXT,
                    text TEXT,
                    postback TEXT,
                    image_urls_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'pending',
                    phase TEXT NOT NULL DEFAULT 'queued',
                    worker_slot INTEGER,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL
                )
                """
            )
            cols = {
                str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
                for r in conn.execute("PRAGMA table_info(messenger_jobs)").fetchall()
            }
            if "image_urls_json" not in cols:
                conn.execute(
                    "ALTER TABLE messenger_jobs ADD COLUMN image_urls_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "queued_actor" not in cols:
                conn.execute("ALTER TABLE messenger_jobs ADD COLUMN queued_actor TEXT")
            if "phase" not in cols:
                conn.execute(
                    "ALTER TABLE messenger_jobs ADD COLUMN phase TEXT NOT NULL DEFAULT 'queued'"
                )
                # Legacy rows did not record whether an approval had already run.
                now = time.time()
                conn.execute(
                    """
                    UPDATE messenger_jobs SET status='failed', phase='legacy',
                           error='legacy_uncertain', finished_at=?, updated_at=?
                    WHERE status IN ('pending', 'running') AND attempts > 0
                    """,
                    (now, now),
                )
            if "worker_slot" not in cols:
                conn.execute("ALTER TABLE messenger_jobs ADD COLUMN worker_slot INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messenger_jobs_status ON messenger_jobs(status, id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messenger_jobs_peer_status ON messenger_jobs(peer_id, status)"
            )

    def _slot_path(self, job: dict[str, Any]) -> Path:
        slot = int(job["worker_slot"] or 0)
        return self.db_path.with_name(f"{self.db_path.name}.worker-{slot}.lock")

    def reconcile_running(self, *, min_age_s: float = 0.0) -> int:
        """Recover abandoned workers without taking over a slow, live turn.

        The operating system releases the slot lock on process death. Never
        hold a SQLite transaction while probing a lock or running the handler.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, phase, worker_slot, attempts FROM messenger_jobs "
                "WHERE status='running' AND updated_at <= ?",
                (time.time() - min_age_s,),
            ).fetchall()
        recovered = 0
        for row in rows:
            job = dict(row)
            try:
                with file_lock(self._slot_path(job), timeout=0, label="messenger"):
                    safe = job["phase"] in ("queued", "claimed")
                    error = "interrupted" if safe else "interrupted_uncertain"
                    recovered += self._finish(job, error=error)
            except TimeoutError:
                continue  # Another worker owns this slot, even across dashboard processes.
        return recovered

    def enqueue(self, event: InboundEvent) -> tuple[bool, int | None]:
        """Insert a new job atomically. Returns false for duplicates and unauthorized senders."""
        actor = _authorized_actor(event.peer_id)
        if actor is None:
            return False, None
        now = time.time()
        mid = (event.mid or "").strip() or None
        text = queue_safe_mission_text(event.text) if event.text else event.text
        postback = queue_safe_mission_text(event.postback) if event.postback else event.postback
        urls = [str(u) for u in (getattr(event, "image_urls", ()) or ()) if u][:4]
        urls_json = json.dumps(urls, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messenger_jobs(
                    mid, peer_id, queued_actor, text, postback, image_urls_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mid) DO NOTHING
                """,
                (mid, event.peer_id, actor, text, postback, urls_json, now, now),
            )
            if not cur.rowcount:
                return False, None
            return True, cur.lastrowid

    def _claim_next(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT m.id, m.mid, m.peer_id, m.queued_actor, m.text, m.postback, m.image_urls_json, m.attempts
                FROM messenger_jobs m
                WHERE m.status = 'pending'
                  AND NOT EXISTS (
                      SELECT 1 FROM messenger_jobs r
                      WHERE r.peer_id = m.peer_id AND r.status = 'running'
                  )
                ORDER BY m.id ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            busy = {
                r[0]
                for r in conn.execute("SELECT worker_slot FROM messenger_jobs WHERE status='running'")
            }
            slot = next((i for i in range(self.max_workers) if i not in busy), None)
            if slot is None:
                return None
            attempt = int(row["attempts"]) + 1
            conn.execute(
                """
                UPDATE messenger_jobs SET status='running', phase='claimed',
                       worker_slot=?, attempts=?, updated_at=?
                WHERE id=?
                """,
                (slot, attempt, time.time(), row["id"]),
            )
            return dict(row, attempts=attempt, worker_slot=slot, phase="claimed")

    def _advance(self, job: dict[str, Any], phase: str) -> bool:
        """Fence stale workers, including races between claim and taking the OS lock."""
        if (job["phase"], phase) not in (("claimed", "handling"), ("handling", "replying")):
            return False
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE messenger_jobs SET phase=?, updated_at=? "
                "WHERE id=? AND status='running' AND attempts=? AND phase=?",
                (phase, time.time(), job["id"], job["attempts"], job["phase"]),
            ).rowcount
        if changed:
            job["phase"] = phase
        return bool(changed)

    def _finish(self, job: dict[str, Any], *, error: str = "", simulated: bool = False) -> bool:
        """Once the handler starts, even a send failure must never replay it."""
        status = "done"
        phase = "simulated" if simulated else "delivered"
        if error:
            phase = job["phase"]
            can_retry = (
                phase in ("queued", "claimed")
                and error != "access_revoked"
                and job["attempts"] < _MAX_ATTEMPTS
            )
            status = "pending" if can_retry else "failed"
        now = time.time()
        with self._connect() as conn:
            changed = conn.execute(
                """
                UPDATE messenger_jobs SET status=?, phase=?, worker_slot=NULL,
                       error=?, updated_at=?, finished_at=?
                WHERE id=? AND status='running' AND attempts=? AND phase=?
                """,
                (
                    status, phase, error, now, None if status == "pending" else now,
                    job["id"], job["attempts"], job["phase"],
                ),
            ).rowcount
        if changed and error:
            log.warning("Messenger job %s %s (%s, %s)", job["id"], status, phase, error)
        return bool(changed)

    def _execute_job(
        self,
        job: dict[str, Any],
        *,
        handler_factory: Callable[[], Any],
        page_token: str | None,
        dry_run: bool,
    ) -> bool:
        with file_lock(self._slot_path(job), timeout=1.0, label="messenger"):
            try:
                actor = _authorized_actor(job["peer_id"])
                # Older unattempted rows have no binding. Require current access
                # even for them, and compare the actor again before delivery.
                if actor is None or job.get("queued_actor") not in (None, actor):
                    self._finish(job, error="access_revoked")
                    return False
                raw_urls = json.loads(str(job.get("image_urls_json") or "[]"))
                ev = InboundEvent(
                    peer_id=str(job["peer_id"]),
                    text=job.get("text"),
                    postback=job.get("postback"),
                    mid=job.get("mid"),
                    image_urls=tuple(str(u) for u in raw_urls if u),
                )
                handler = handler_factory()
                if not self._advance(job, "handling"):
                    return False
                send_sender_action(ev.peer_id, "typing_on", page_token=page_token, dry_run=dry_run)
                reply = process_inbound(ev, handler)
                if _authorized_actor(ev.peer_id) != actor:
                    self._finish(job, error="access_revoked")
                    return False
                if not self._advance(job, "replying"):
                    return False
                parts = send_bot_reply(ev.peer_id, reply, dry_run=dry_run, page_token=page_token)
                error = _reply_error(parts, dry_run=dry_run)
                simulated = dry_run or any(p.get("dry_run") for p in parts if isinstance(p, dict))
            except Exception:
                # The exception can contain customer data or a full provider response.
                error = {
                    "claimed": "prepare_failed",
                    "handling": "handler_uncertain",
                    "replying": "reply_uncertain",
                }[job["phase"]]
                simulated = False
            return self._finish(job, error=error, simulated=simulated) and not error

    def drain_pending_sync(
        self,
        *,
        handler_factory: Callable[[], Any],
        page_token: str | None = None,
        dry_run: bool = False,
    ) -> tuple[int, int]:
        """Process all pending jobs synchronously (used in unit tests). Returns ``(handled, errors)``."""
        handled = 0
        errors = 0
        while True:
            job = self._claim_next()
            if job is None:
                break
            ok = self._execute_job(
                job,
                handler_factory=handler_factory,
                page_token=page_token,
                dry_run=dry_run,
            )
            if ok:
                handled += 1
            else:
                errors += 1
        return handled, errors

    def on_research_complete(self, job: Any) -> list[dict[str, Any]] | None:
        return deliver_messenger_research_completion(
            job,
            data_dir=self.db_path.parent,
            page_token=self._page_token,
            dry_run=self._dry_run,
        )

    def sweep_pending_research_deliveries(self) -> int:
        """Deliver completed Messenger research jobs still marked ``delivery_state='pending'``."""
        base = self.db_path.parent
        db_path = base / "research_jobs.sqlite3"
        if not db_path.is_file():
            return 0
        delivered = 0
        with self._sweep_lock:
            from ecom_ops.research.store import ResearchStore

            rstore = ResearchStore(
                path=db_path,
                artifacts_dir=base / "research_artifacts",
            )
            try:
                marks = ",".join("?" for _ in _RESEARCH_TERMINAL_STATUSES)
                with rstore._connection() as conn:
                    rows = conn.execute(
                        f"SELECT * FROM research_jobs "
                        f"WHERE channel='messenger' AND peer_id != '' "
                        f"AND status IN ({marks}) AND delivery_state IN ('pending', 'sending') "
                        f"ORDER BY updated_at ASC LIMIT 20",
                        tuple(sorted(_RESEARCH_TERMINAL_STATUSES)),
                    ).fetchall()
                now = time.monotonic()
                for row in rows:
                    job = rstore._row_to_job(row)
                    if job is None:
                        continue
                    rid = str(job.research_id)
                    attempts_done, next_at = self._delivery_backoff.get(rid, (0, 0.0))
                    if now < next_at:
                        continue
                    try:
                        result = deliver_messenger_research_completion(
                            job,
                            data_dir=base,
                            page_token=self._page_token,
                            dry_run=self._dry_run,
                            store=rstore,
                        )
                    except Exception as exc:
                        log.warning(
                            "Messenger research delivery failed for %s (%s)",
                            rid,
                            type(exc).__name__,
                        )
                        continue
                    if result is None:
                        # Contention and orphan reconciliation consume no delivery attempts.
                        continue
                    refreshed = rstore.get_job(rid)
                    new_state = str(getattr(refreshed, "delivery_state", "pending") or "pending")
                    if new_state != "pending":
                        self._delivery_backoff.pop(rid, None)
                        if new_state == "delivered":
                            delivered += 1
                    else:
                        next_attempts = attempts_done + 1
                        if next_attempts >= 8:
                            try:
                                rstore.update_progress(rid, delivery_state="failed")
                            except Exception as exc:
                                log.warning(
                                    "Failed marking Messenger research %s failed (%s)",
                                    rid,
                                    type(exc).__name__,
                                )
                            self._delivery_backoff.pop(rid, None)
                        else:
                            delay = min(4.0 * (2 ** (next_attempts - 1)), 300.0)
                            self._delivery_backoff[rid] = (next_attempts, now + delay)
            finally:
                if callable(getattr(rstore, "close", None)):
                    try:
                        rstore.close()
                    except Exception as exc:
                        log.debug("ResearchStore close skipped (%s)", type(exc).__name__)
        return delivered

    def _maybe_sweep_research_deliveries(self, *, min_interval_s: float = 2.0) -> None:
        now = time.monotonic()
        if (now - self._last_sweep_at) < min_interval_s:
            return
        self._last_sweep_at = now
        try:
            self.sweep_pending_research_deliveries()
        except Exception as exc:
            log.debug("Messenger research delivery sweep failed: %s", type(exc).__name__)

    def ensure_started(
        self,
        *,
        handler_factory: Callable[[], Any],
        page_token: str | None = None,
        dry_run: bool = False,
    ) -> None:
        with self._worker_lock:
            self._stop.clear()
            self._handler_factory = handler_factory
            self._page_token = page_token
            self._dry_run = dry_run
            alive = [t for t in self._threads if t.is_alive()]
            self._threads = alive
            if len(self._threads) == 0:
                self.reconcile_running()
                self._last_reconcile_at = time.monotonic()
            while len(self._threads) < self.max_workers:
                t = threading.Thread(target=self._worker_loop, daemon=True)
                t.start()
                self._threads.append(t)
        if not env_flag("AZOM_DISABLE_BACKGROUND_WORKERS", default=False) and not is_mock_mode():
            try:
                from ecom_ops.research.worker import ensure_research_worker_started

                ensure_research_worker_started(
                    data_dir=self.db_path.parent,
                    on_job_complete=self.on_research_complete,
                )
            except Exception as exc:
                log.warning("Messenger research worker start skipped: %s", type(exc).__name__)
        self._wakeup.set()

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                if now - self._last_reconcile_at >= _RECOVERY_INTERVAL_S:
                    self._last_reconcile_at = now
                    self.reconcile_running(min_age_s=_RECOVERY_INTERVAL_S)
                self._maybe_sweep_research_deliveries()
                factory = self._handler_factory
                if factory is None or self._stop.is_set():
                    break
                job = self._claim_next()
                if job is not None:
                    self._execute_job(
                        job,
                        handler_factory=factory,
                        page_token=self._page_token,
                        dry_run=self._dry_run,
                    )
                    self._wakeup.set()
                    continue
            except Exception as exc:
                # Recover the interrupted row via its durable phase on a later pass.
                log.warning("Messenger worker interrupted (%s)", type(exc).__name__)
            self._wakeup.wait(timeout=1.0)
            self._wakeup.clear()

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM messenger_jobs GROUP BY status"
            ).fetchall()
        out = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        for row in rows:
            out[str(row["status"])] = int(row["n"])
        return out

    def stop(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + max(timeout, 0.0)
        self._stop.set()
        self._wakeup.set()
        with self._worker_lock:
            for t in self._threads:
                t.join(timeout=max(0.0, deadline - time.monotonic()))
            self._threads = [t for t in self._threads if t.is_alive()]


def get_messenger_queue(data_dir: Path | str | None = None) -> MessengerJobQueue:
    base = Path(data_dir or os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    key = str(base.resolve())
    with _WORKERS_LOCK:
        q = _QUEUES.get(key)
        if q is None:
            q = MessengerJobQueue(base / "messenger_jobs.sqlite3")
            _QUEUES[key] = q
        return q


def shutdown_messenger_workers() -> None:
    """Stop taking work and release per-directory queues during process teardown."""
    with _WORKERS_LOCK:
        queues = list(_QUEUES.values())
        _QUEUES.clear()
    for queue in queues:
        queue.stop()
