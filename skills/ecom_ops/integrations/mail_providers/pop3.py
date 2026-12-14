"""POP3 receive transport.

Delivery is queue-based: POP3 ``UIDL`` values (stable per mailbox) are
tracked in a local seen-store, and each fetch returns the oldest unseen
messages first. Without that, a busy mailbox (more mail than the fetch
limit) would permanently strand everything below the newest page.
Server mail is never deleted by this transport.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import json
import logging
import os
import poplib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ecom_ops.integrations.mail_providers.models import (
    MailConfig,
    MailMessage,
    parse_email_message,
)
from ecom_ops.jsonl_lock import jsonl_file_lock
from ecom_ops.model_router.store import atomic_write_text
from ecom_ops.security import SecurityError

_logger = logging.getLogger(__name__)

_MAX_SEEN_UIDS = 50_000


class Pop3Transport:
    """POP3 receive (password auth)."""

    def __init__(self, config: MailConfig) -> None:
        self.config = config

    def send(self, message: MailMessage) -> dict[str, Any]:
        # POP3 cannot send — require SMTP or Graph provider
        raise SecurityError("POP3 transport cannot send; use SMTP or Graph provider")

    # -- persistent seen-store (never deletes server mail) ------------------
    def _seen_path(self) -> Path:
        override = str(getattr(self.config, "pop3_state_path", "") or "")
        if override:
            return Path(override)
        base = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
        key = hashlib.sha256(
            f"{self.config.pop3_host}|{self.config.username}".encode()
        ).hexdigest()[:16]
        return base / f"pop3_seen_{key}.json"

    @staticmethod
    def _assert_not_symlink(path: Path) -> None:
        if path.is_symlink():
            raise SecurityError(f"Refusing symlinked POP3 state file: {path}")

    def _read_state_unlocked(self, path: Path) -> tuple[list[str], dict[str, Any]]:
        self._assert_not_symlink(path)
        if not path.exists():
            return [], {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _logger.warning("POP3 seen-store read failed (%s)", type(exc).__name__)
            return [], {}
        if not isinstance(data, dict):
            return [], {}
        seen_raw = data.get("seen")
        seen_list: list[str] = []
        seen_set: set[str] = set()
        if isinstance(seen_raw, list):
            for item in seen_raw:
                s = str(item)
                if s and s not in seen_set:
                    seen_set.add(s)
                    seen_list.append(s)
        queue_raw = data.get("queue")
        queue = dict(queue_raw) if isinstance(queue_raw, dict) else {}
        return seen_list[-_MAX_SEEN_UIDS:], queue

    def _write_state_unlocked(
        self, path: Path, seen_list: list[str], queue: dict[str, Any]
    ) -> None:
        self._assert_not_symlink(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "seen": seen_list[-_MAX_SEEN_UIDS:],
            "queue": queue,
        }
        try:
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
        except OSError as exc:
            _logger.warning("POP3 seen-store write failed (%s)", type(exc).__name__)

    def _load_seen(self) -> set[str]:
        path = self._seen_path()
        self._assert_not_symlink(path)
        if not path.parent.exists():
            return set()
        with jsonl_file_lock(path):
            seen_list, _ = self._read_state_unlocked(path)
        return set(seen_list)

    def _update_queue_after_fetch(
        self, *, total_messages: int, unseen_uids: list[str]
    ) -> None:
        path = self._seen_path()
        self._assert_not_symlink(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with jsonl_file_lock(path):
            seen_list, _ = self._read_state_unlocked(path)
            seen_set = set(seen_list)
            remaining = [uid for uid in unseen_uids if uid not in seen_set]
            queue = {
                "total_messages": int(total_messages),
                "unseen_remaining": len(remaining),
                "oldest_unprocessed_uid": remaining[0] if remaining else None,
                "unseen_uids": remaining[:1000],
                "updated_at": datetime.now(UTC).isoformat(),
            }
            self._write_state_unlocked(path, seen_list, queue)

    @staticmethod
    def _uidl_map(conn: poplib.POP3) -> dict[int, str]:
        """Parse ``UIDL`` responses into ``{index: stable-uid}`` ({} on failure)."""
        mapping: dict[int, str] = {}
        try:
            result = conn.uidl()
        except (poplib.error_proto, OSError, AttributeError) as exc:
            _logger.warning("POP3 UIDL command failed (%s)", type(exc).__name__)
            return mapping
        lines: Any = []
        if isinstance(result, (tuple, list)) and len(result) >= 2:
            lines = result[1]
        if not isinstance(lines, (list, tuple)):
            return mapping
        for line in lines:
            try:
                text = (
                    line.decode("ascii", errors="replace")
                    if isinstance(line, (bytes, bytearray))
                    else str(line)
                )
                parts = text.split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    mapping[int(parts[0])] = parts[1].strip()
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                _logger.debug("POP3 UIDL line skipped (%s)", type(exc).__name__)
        return mapping

    def queue_status(self) -> dict[str, Any]:
        """Return persistent POP3 seen count and backlog summary."""
        path = self._seen_path()
        self._assert_not_symlink(path)
        if not path.parent.exists():
            return {
                "state_path": str(path),
                "seen_count": 0,
                "total_messages": 0,
                "unseen_remaining": 0,
                "oldest_unprocessed_uid": None,
                "updated_at": None,
            }
        with jsonl_file_lock(path):
            seen_list, queue = self._read_state_unlocked(path)
        return {
            "state_path": str(path),
            "seen_count": len(seen_list),
            "total_messages": int(queue.get("total_messages") or 0),
            "unseen_remaining": int(queue.get("unseen_remaining") or 0),
            "oldest_unprocessed_uid": queue.get("oldest_unprocessed_uid"),
            "updated_at": queue.get("updated_at"),
        }

    def fetch(
        self,
        *,
        folder: str = "INBOX",
        unread_only: bool = True,
        limit: int = 20,
    ) -> list[MailMessage]:
        del folder, unread_only  # POP3 has no folders / unread flags
        cfg = self.config
        if not cfg.pop3_host:
            raise SecurityError("pop3_host is required for POP3 fetch")
        if cfg.pop3_use_ssl:
            conn = poplib.POP3_SSL(cfg.pop3_host, cfg.pop3_port, timeout=30)
        else:
            conn = poplib.POP3(cfg.pop3_host, cfg.pop3_port, timeout=30)
        messages: list[MailMessage] = []
        total_count = 0
        unseen_uids: list[str] = []
        try:
            if not cfg.username or not cfg.password:
                raise SecurityError("POP3 username and password are required")
            conn.user(cfg.username)
            conn.pass_(cfg.password)
            count, _ = conn.stat()
            total_count = int(count)
            uidls = self._uidl_map(conn)
            seen = self._load_seen()
            # Oldest unseen first: successive polls drain the whole mailbox
            # queue instead of re-reading the newest page forever.
            unseen_pairs: list[tuple[int, str]] = []
            for idx in range(1, total_count + 1):
                msg_uid = uidls.get(idx) or f"idx:{idx}"
                if msg_uid not in seen:
                    unseen_pairs.append((idx, msg_uid))
                    unseen_uids.append(msg_uid)
            for idx, msg_uid in unseen_pairs[: max(1, int(limit))]:
                try:
                    _resp, lines, _octets = conn.retr(idx)
                except poplib.error_proto as exc:
                    _logger.warning("POP3 RETR idx=%s failed (%s)", idx, type(exc).__name__)
                    continue
                raw = b"\r\n".join(lines)
                parsed = email.message_from_bytes(raw, policy=email.policy.default)
                messages.append(parse_email_message(parsed, uid=msg_uid))
        finally:
            try:
                conn.quit()
            except (poplib.error_proto, OSError) as exc:
                _logger.debug("POP3 quit failed: %s", type(exc).__name__)
                try:
                    conn.close()
                except OSError as close_exc:
                    _logger.debug("POP3 close failed: %s", type(close_exc).__name__)
        self._update_queue_after_fetch(
            total_messages=total_count,
            unseen_uids=unseen_uids,
        )
        return messages

    def mark_read(self, uid: str, *, folder: str = "INBOX") -> None:
        del folder  # POP3 server mail is never deleted or flagged by us.
        path = self._seen_path()
        self._assert_not_symlink(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        uid_str = str(uid)
        with jsonl_file_lock(path):
            seen_list, queue = self._read_state_unlocked(path)
            if uid_str and uid_str not in seen_list:
                seen_list.append(uid_str)
            seen_set = set(seen_list)
            raw_unseen = queue.get("unseen_uids")
            if isinstance(raw_unseen, list):
                remaining = [str(u) for u in raw_unseen if str(u) not in seen_set]
                queue["unseen_uids"] = remaining
                prev_rem = int(queue.get("unseen_remaining") or len(raw_unseen))
                # Preserve exact remaining total if > 1000 unseen existed on fetch
                new_rem = max(len(remaining), prev_rem - 1) if len(raw_unseen) >= 1000 else len(remaining)
                queue["unseen_remaining"] = max(0, new_rem)
                queue["oldest_unprocessed_uid"] = remaining[0] if remaining else None
            elif isinstance(queue.get("unseen_remaining"), int):
                queue["unseen_remaining"] = max(0, int(queue["unseen_remaining"]) - 1)
            queue["updated_at"] = datetime.now(UTC).isoformat()
            self._write_state_unlocked(path, seen_list, queue)
