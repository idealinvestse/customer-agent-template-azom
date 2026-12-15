"""Run Telegram long-poll bot: python -m ecom_ops.bot"""

from __future__ import annotations

import inspect
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import uuid
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ecom_ops.bot import dashboard_links
from ecom_ops.bot.callback_registry import (
    ACTION_CALLBACK_RE as _ACTION_CALLBACK,  # noqa: F401
)
from ecom_ops.bot.callback_registry import (
    PROPOSAL_YES_CALLBACK_RE as _PROPOSAL_CALLBACK,
)
from ecom_ops.bot.callback_registry import (
    WP_MUTATING_ACTION_PREFIXES as _WP_MUTATING_ACTION_PREFIXES,
)
from ecom_ops.bot.callback_registry import (
    is_action_callback as _is_registered_action_callback,
)
from ecom_ops.bot.callback_registry import (
    requires_approval_snapshot as _cb_requires_approval_snapshot,
)
from ecom_ops.bot.chat_agent import ChatCancelled
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import (
    JOB_LEASE_SECONDS,
    MAX_STEERS_PER_JOB,
    TelegramJobStore,
    count_research_steers,
    research_jobs_summary_for_peer,
)
from ecom_ops.bot.openclaw_commands import TELEGRAM_MENU_COMMANDS
from ecom_ops.bot.progress_events import (
    RESEARCH_PHASE_LABELS,
    LiveStatusBoard,
    ProgressEvent,
    format_elapsed,
    mark_event_consumer,
    progress_event_from_research_event,
    sanitize_status_fragment,
    utf16_length,
)
from ecom_ops.bot.reply import (
    ActionButton,
    ActionMarkup,
    BotReply,
    as_reply,
    bot_reply,
    safe_workspace_attachments,
    telegram_markup_to_actions,
    with_dashboard_footer,
)
from ecom_ops.bot.store import TelegramConversationStore
from ecom_ops.bot.telegram_transport import (
    ALLOWED_INBOUND_IMAGE_MIMES,
    MAX_INBOUND_IMAGE_BYTES,
    PerChatRateLimiter,
    TelegramApiError,
    call_telegram_api,
    detect_image_format,
    download_file_bytes,
    get_file_path,
    is_missing_message_error,
    send_photo,
    telegram_api_post,
)

log = logging.getLogger(__name__)

# Safe to repeat after a network timeout (no duplicate user-visible message).
# sendMessage is deliberately excluded: a timed-out send may already have been delivered.
_IDEMPOTENT_TELEGRAM_METHODS = frozenset({"editMessageText", "sendChatAction", "answerCallbackQuery"})

_INBOX_MEDIA_TTL_SECONDS = 24 * 3600
_SAFE_CHAT_DIR_RE = re.compile(r"[^A-Za-z0-9_-]")

_ACTION_MESSAGE = re.compile(
    r"^/cases\s+(?:approve|send|close|regenerate|regen|redraft)\b", re.I
)
_SINGLE_USE_CB_PREFIXES = ("clarify:", "qr:")
_ACTIVE_LIVE_BOARDS_LOCK = threading.Lock()
_ACTIVE_LIVE_BOARDS: dict[str, LiveStatusBoard] = {}

_DEFAULT_RATE_LIMITER = PerChatRateLimiter()
_XAI_WATCH_LOCK = threading.Lock()
_XAI_WATCHING: set[str] = set()
_RESEARCH_SYNC_LOCK = threading.Lock()
_RESEARCH_BOARDS: dict[str, LiveStatusBoard] = {}
_RESEARCH_SEEN_SEQS: dict[str, int] = {}
_RESEARCH_DELIVERY_BACKOFF: dict[str, tuple[int, float]] = {}
_RESEARCH_ID_PREFIX_RE = re.compile(r"^res-[0-9a-f]{4,12}$", re.I)
_RESEARCH_ACTIVE_STATUSES = frozenset(
    {"queued", "planning", "searching", "fetching", "evaluating", "synthesizing", "running"}
)
_RESEARCH_TERMINAL_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})


def _maybe_watch_xai_login(
    token: str,
    chat_id: object,
    *,
    stopped: threading.Event | None = None,
) -> None:
    """Notify Telegram once in background when a pending xAI device login finishes."""
    from ecom_ops.bot.telegram_oauth import format_xai_login_reply
    from ecom_ops.model_router.xai_device_login import device_login_status

    if device_login_status().get("status") != "pending":
        return
    key = str(chat_id)
    with _XAI_WATCH_LOCK:
        if key in _XAI_WATCHING:
            return
        _XAI_WATCHING.add(key)

    def _watch() -> None:
        deadline = time.monotonic() + 180.0
        try:
            while time.monotonic() < deadline and (stopped is None or not stopped.is_set()):
                if stopped is not None:
                    stopped.wait(2.0)
                else:
                    time.sleep(2.0)
                snap = device_login_status()
                if snap.get("status") in {"finished", "failed"}:
                    try:
                        _send_reply(token, chat_id, format_xai_login_reply(snap, started=False))
                    except Exception as exc:
                        _record_poller_error("telegram_xai_watch", exc, label="send_reply")
                    return
        finally:
            with _XAI_WATCH_LOCK:
                _XAI_WATCHING.discard(key)

    threading.Thread(target=_watch, daemon=True).start()


def _handle_ephemeral_oauth_update(
    token: str,
    handler: BotHandler,
    store: TelegramJobStore,
    update: dict,
) -> bool:
    """Process pasted OAuth callback URLs without saving code/state to SQLite."""
    from ecom_ops.bot.telegram_oauth import is_ephemeral_oauth_message

    msg = update.get("message") or {}
    text = msg.get("text")
    chat_id = (msg.get("chat") or {}).get("id")
    update_id = update.get("update_id")
    if not (
        isinstance(text, str)
        and chat_id is not None
        and update_id is not None
        and is_ephemeral_oauth_message(text)
    ):
        return False
    try:
        uid = int(update_id)
    except (TypeError, ValueError):
        return False
    if not store.acknowledge_ephemeral_update(uid):
        return True
    msg_id = _valid_message_id(msg.get("message_id"))
    if msg_id is not None:
        try:
            _api(
                token,
                "deleteMessage",
                _http_timeout=4,
                chat_id=chat_id,
                message_id=msg_id,
            )
        except Exception:
            pass
    try:
        reply = handler.handle_ephemeral_oauth_callback(chat_id, text)
    except Exception:
        reply = BotReply(text="⚠️ ChatGPT OAuth misslyckades.")
    try:
        _send_reply(token, chat_id, reply)
    except Exception as exc:
        print(f"Telegram OAuth reply failed ({type(exc).__name__})", file=sys.stderr)
    return True


def _valid_message_id(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _inbox_media_root(data_dir: Path | None = None) -> Path:
    base = (
        Path(data_dir)
        if data_dir is not None
        else Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    )
    return base / "telegram_inbox_media"


def cleanup_old_inbox_media(
    *,
    data_dir: Path | None = None,
    max_age_seconds: float = _INBOX_MEDIA_TTL_SECONDS,
    now: float | None = None,
) -> int:
    """Remove inbound Telegram media files older than ``max_age_seconds``."""
    root = _inbox_media_root(data_dir)
    if not root.is_dir():
        return 0
    ts = time.time() if now is None else float(now)
    cutoff = ts - max(0.0, float(max_age_seconds))
    removed = 0
    for child in list(root.rglob("*")):
        try:
            if child.is_symlink() or not child.is_file():
                continue
            if child.stat().st_mtime < cutoff:
                child.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def extract_inbound_image_candidate(
    message: dict[str, Any],
    *,
    max_bytes: int = MAX_INBOUND_IMAGE_BYTES,
) -> tuple[str | None, str, str | None]:
    """Return ``(file_id, caption, error_reason)`` for a Telegram photo or image document."""
    if not isinstance(message, dict):
        return None, "", None
    caption = str(message.get("caption") or "").strip()[:8000]

    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        eligible: list[tuple[int, int, int, str]] = []
        saw_photo = False
        for idx, item in enumerate(photos):
            if not isinstance(item, dict):
                continue
            fid = str(item.get("file_id") or "").strip()
            if not fid:
                continue
            saw_photo = True
            raw_size = item.get("file_size")
            size_val = 0
            if raw_size is not None:
                try:
                    size_val = int(raw_size)
                except (TypeError, ValueError):
                    size_val = 0
                if size_val > max_bytes:
                    continue
            try:
                width = max(0, int(item.get("width") or 0))
            except (TypeError, ValueError):
                width = 0
            try:
                height = max(0, int(item.get("height") or 0))
            except (TypeError, ValueError):
                height = 0
            eligible.append((width * height, size_val, idx, fid))
        if eligible:
            eligible.sort(key=lambda row: (row[0], row[1], row[2]))
            return eligible[-1][3], caption, None
        if saw_photo:
            return None, caption, "too_large"

    doc = message.get("document")
    if isinstance(doc, dict):
        mime = str(doc.get("mime_type") or "").strip().lower()
        if mime in ALLOWED_INBOUND_IMAGE_MIMES:
            fid = str(doc.get("file_id") or "").strip()
            if not fid:
                return None, caption, None
            raw_size = doc.get("file_size")
            if raw_size is not None:
                try:
                    if int(raw_size) > max_bytes:
                        return None, caption, "too_large"
                except (TypeError, ValueError):
                    pass
            return fid, caption, None
    return None, "", None


def save_inbound_telegram_image(
    chat_id: str | int,
    data: bytes,
    *,
    data_dir: Path | None = None,
    max_bytes: int = MAX_INBOUND_IMAGE_BYTES,
) -> Path:
    """Validate and save inbound Telegram image bytes under ``AZOM_DATA_DIR/telegram_inbox_media/<chat_id>/``."""
    if not isinstance(data, (bytes, bytearray)) or len(data) <= 0 or len(data) > max_bytes:
        raise ValueError("Inbound image is empty or exceeds max_bytes limit")
    fmt = detect_image_format(bytes(data))
    if fmt is None:
        raise ValueError("Unsupported image format; only PNG, JPEG, and WEBP are allowed")
    _mime, ext = fmt
    safe_chat = _SAFE_CHAT_DIR_RE.sub("_", str(chat_id).strip()) or "unknown"
    target_dir = _inbox_media_root(data_dir) / safe_chat
    target_dir.mkdir(parents=True, exist_ok=True)
    cleanup_old_inbox_media(data_dir=data_dir)
    dest = target_dir / f"{uuid.uuid4().hex}{ext}"
    dest.write_bytes(bytes(data))
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return dest.resolve()


def _ingest_inbound_media(
    token: str,
    handler: BotHandler,
    store: TelegramJobStore,
    update: dict[str, Any],
) -> tuple[list[str], bool]:
    """Download and validate any inbound photo/image document on ``update``.

    Returns ``(image_paths, handled_early)``. When ``handled_early`` is True, the
    update has already been acknowledged and replied to (e.g. rejected oversize or
    invalid image) and should not be passed to ``store.accept_update``.
    """
    msg = update.get("message")
    if not isinstance(msg, dict):
        return [], False
    file_id, _caption, err_reason = extract_inbound_image_candidate(msg)
    if file_id is None and err_reason is None:
        return [], False

    chat_id = (msg.get("chat") or {}).get("id")
    if chat_id is None:
        return [], False
    update_id = update.get("update_id")
    msg_id = _valid_message_id(msg.get("message_id"))

    def _ack_and_reply(reply: BotReply) -> tuple[list[str], bool]:
        if update_id is not None:
            try:
                if not store.acknowledge_ephemeral_update(int(update_id)):
                    return [], True
            except Exception as exc:
                _record_poller_error("telegram_media", exc, label="ack_ephemeral")
        try:
            _send_reply(token, chat_id, reply, reply_to_message_id=msg_id)
        except Exception as exc:
            print(f"Telegram media error reply failed ({type(exc).__name__})", file=sys.stderr)
        return [], True

    denied = _authorized_control(handler, str(chat_id))
    if denied is not None:
        return _ack_and_reply(denied)

    if err_reason == "too_large":
        return _ack_and_reply(
            BotReply(
                text="Bilden är för stor (max 5 MB). Skicka en mindre skärmdump i PNG, JPEG eller WEBP."
            )
        )

    assert file_id is not None
    try:
        remote_path = get_file_path(token, file_id)
        raw_bytes = download_file_bytes(token, remote_path, max_bytes=MAX_INBOUND_IMAGE_BYTES)
        saved = save_inbound_telegram_image(chat_id, raw_bytes)
    except Exception as exc:
        print(f"Telegram inbound image rejected ({type(exc).__name__})", file=sys.stderr)
        return _ack_and_reply(
            BotReply(
                text=(
                    "Kunde inte läsa in bilden. Endast PNG, JPEG eller WEBP upp till 5 MB stöds."
                )
            )
        )
    return [str(saved)], False


def _call_supported(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke ``fn`` with only the keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    supported = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **supported)


def _api(token: str, method: str, **params: object) -> dict:
    return telegram_api_post(token, method, **params)


def _register_commands(token: str) -> None:
    try:
        commands = [
            *TELEGRAM_MENU_COMMANDS,
            {"command": "jobs", "description": "Telegram background jobs"},
            {"command": "steer", "description": "Steer a running task"},
            {"command": "task", "description": "Start a parallel task"},
            {"command": "cancel", "description": "Cancel a background job"},
            {"command": "reconcile", "description": "Oscar: reconcile uncertain action"},
        ]
        _api(token, "setMyCommands", _http_timeout=10, commands=commands)
        print(f"Registered {len(commands)} Telegram menu commands")
    except Exception as exc:
        print(f"setMyCommands skipped ({type(exc).__name__})", file=sys.stderr)


def _send_photo(
    token: str,
    chat_id: object,
    photo_path: Path,
    *,
    caption: str = "",
    reply_to_message_id: int | None = None,
    rate_limiter: PerChatRateLimiter | None = None,
) -> dict:
    return send_photo(
        token,
        chat_id,
        photo_path,
        caption=caption,
        reply_to_message_id=reply_to_message_id,
        rate_limiter=rate_limiter if rate_limiter is not None else _DEFAULT_RATE_LIMITER,
    )


def _format_preview_photo_caption(photo_path: Path | str) -> str:
    """Return an honest Swedish Telegram caption distinguishing live, preview, compare, and PHP sandbox shots."""
    name = Path(photo_path).name
    low = name.lower()
    if low.startswith("compare-"):
        return f"Jämförelse (före/efter): {name}"
    if low.startswith(("preview-", "change-", "focus-")):
        return f"Sandlåda (efter): {name}"
    if low.startswith("live-"):
        return f"Live (före): {name}"
    if low.startswith(("base-", "work-")):
        return f"PHP-sandlåda: {name}"
    return f"Sandlåda: {name}"


def _send_attachments(
    token: str,
    chat_id: object,
    attachments: tuple[str, ...],
    *,
    reply_to_message_id: int | None = None,
    rate_limiter: PerChatRateLimiter | None = None,
) -> tuple[int, int]:
    if not attachments:
        return 0, 0
    try:
        validated = safe_workspace_attachments(attachments)
    except Exception as exc:
        _record_poller_error("telegram_attachments", exc, label="validate_attachments")
        return 0, 0
    reply_to = _valid_message_id(reply_to_message_id)
    limiter = rate_limiter if rate_limiter is not None else _DEFAULT_RATE_LIMITER
    sent = 0
    attempted = 0
    for index, item in enumerate(validated):
        photo_path = Path(item)
        if photo_path.suffix.lower() != ".png" or not photo_path.is_file():
            continue
        attempted += 1
        try:
            _call_supported(
                _send_photo,
                token,
                chat_id,
                photo_path,
                caption=_format_preview_photo_caption(photo_path),
                reply_to_message_id=reply_to if index == 0 else None,
                rate_limiter=limiter,
            )
            sent += 1
        except TelegramApiError as exc:
            if exc.status_code == 429 and exc.retry_after:
                limiter.record_retry_after(chat_id, exc.retry_after)
            _record_poller_error("telegram_attachments", exc, label="send_photo")
            continue
        except Exception as exc:
            _record_poller_error("telegram_attachments", exc, label="send_photo")
            continue
    return sent, attempted


def _send_reply(
    token: str,
    chat_id: object,
    reply: BotReply | str,
    *,
    reply_to_message_id: int | None = None,
) -> None:
    reply = as_reply(reply)
    chunks = _telegram_safe_chunks(reply.text)
    reply_to = _valid_message_id(reply_to_message_id)
    for i, part in enumerate(chunks):
        params: dict[str, object] = {
            "chat_id": chat_id,
            "text": part or "(tomt svar)",
            "_http_timeout": 10,
        }
        if i == 0 and reply_to is not None:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        # Attach keyboard only on the last chunk
        if reply.reply_markup and i == len(chunks) - 1:
            params["reply_markup"] = reply.reply_markup
        call_telegram_api(_api, token, "sendMessage", **params)
    if reply.attachments:
        sent_count, attempted_count = _send_attachments(
            token,
            chat_id,
            reply.attachments,
            reply_to_message_id=reply_to,
            rate_limiter=_DEFAULT_RATE_LIMITER,
        )
        if attempted_count > 0 and sent_count == 0:
            try:
                call_telegram_api(
                    _api,
                    token,
                    "sendMessage",
                    chat_id=chat_id,
                    text="⚠️ Skärmdumpen kunde inte skickas via Telegram (se dashboarden).",
                    _http_timeout=10,
                )
            except Exception as exc:
                _record_poller_error("telegram_attachments", exc, label="send_failure_notice")


def _utf16_length(text: str) -> int:
    return utf16_length(text)


def _take_telegram_chunk(text: str, limit: int) -> tuple[str, str]:
    units = 0
    index = 0
    last_newline = -1
    while index < len(text):
        char_units = 2 if ord(text[index]) > 0xFFFF else 1
        if units + char_units > limit:
            break
        units += char_units
        if text[index] == "\n":
            last_newline = index
        index += 1
    if index == len(text):
        return text, ""
    cut = last_newline + 1 if last_newline >= len(text[:index]) // 2 else index
    if cut <= 0:
        cut = max(index, 1)
    return text[:cut], text[cut:]


def _telegram_safe_chunks(text: str, *, limit: int = 3900) -> list[str]:
    rest = text or ""
    if not rest:
        return [""]
    chunks: list[str] = []
    while _utf16_length(rest) > limit:
        head, rest = _take_telegram_chunk(rest, limit)
        chunks.append(head)
    chunks.append(rest)
    return chunks


class _LiveTelegramTurn:
    """Keep a short status draft and a separately streamed answer draft."""

    _STATUS_DELAY = 3.0
    _STATUS_DELAY_LLM = 1.5
    _EDIT_INTERVAL = 0.75
    _CHUNK_LIMIT = 3900
    _STATUS_CLIP = 420
    _PARALLEL_STREAM_SUFFIX = "\n\n⏳ (fortsättning levereras när svaret är klart…)"

    def __init__(
        self,
        token: str,
        chat_id: object,
        *,
        job_store: TelegramJobStore | None = None,
        job_id: str | None = None,
        status_message_id: int | None = None,
        answer_message_ids: list[int] | None = None,
        task_id: str | None = None,
        kind: str = "read_turn",
        title: str | None = None,
        reply_to_message_id: int | None = None,
        rate_limiter: PerChatRateLimiter | None = None,
        heartbeat_interval: float = 8.0,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self.job_store = job_store
        self.job_id = job_id
        self.task_id = task_id
        self.kind = kind or "read_turn"
        self.title = title
        self.reply_to_message_id = _valid_message_id(reply_to_message_id)
        self.rate_limiter = (
            rate_limiter if rate_limiter is not None else _DEFAULT_RATE_LIMITER
        )
        self.heartbeat_interval = float(heartbeat_interval)
        self.lock = threading.RLock()
        self.started_at = time.monotonic()
        self.finished = False
        self.on_progress_accepts_event = True
        self.status_delay = (
            self._STATUS_DELAY_LLM
            if self.kind in {"read_turn", "page_review"}
            else self._STATUS_DELAY
        )
        self.board = LiveStatusBoard(
            job_id=job_id,
            task_id=task_id,
            kind=self.kind,
            title=title,
            started_at=self.started_at,
        )
        self.status_lines = ["⏳ Tar hand om din fråga…"]
        self.status_message_id = status_message_id
        self.last_status_edit = 0.0
        self._last_rendered_status = ""
        self._last_recorded_phase = ""
        self._last_event_at = 0.0
        self._route_switch_reported = False
        self.degraded_reason = ""
        self.stream_text = ""
        self.stream_chunks: list[str] = []
        self.stream_current = ""
        self.answer_message_ids = list(answer_message_ids or [])
        self.answer_chunk_texts: list[str] = [""] * len(self.answer_message_ids)
        self.last_answer_edit = 0.0
        self.last_answer_length = 0
        self._flush_timer: threading.Timer | None = None
        self._heartbeat_timer: threading.Timer | None = None
        self.timer = threading.Timer(self.status_delay, self._show_initial_status)
        self.timer.daemon = True
        self.timer.start()

    @staticmethod
    def _message_id(result: dict) -> int | None:
        message = result.get("result") if isinstance(result, dict) else None
        value = message.get("message_id") if isinstance(message, dict) else None
        return value if isinstance(value, int) else None

    def _safe_api(self, method: str, **params: object) -> dict:
        try:
            result = call_telegram_api(
                _api,
                self.token,
                method,
                _http_timeout=10,
                **params,
            )
        except TelegramApiError as exc:
            if exc.status_code == 429 and exc.retry_after:
                self.rate_limiter.record_retry_after(self.chat_id, exc.retry_after)
            if method == "editMessageText" and is_missing_message_error(
                exc.status_code, exc.description
            ):
                return {"ok": False, "missing_message": True}
            if method in _IDEMPOTENT_TELEGRAM_METHODS and exc.status_code in {500, 502, 503, 504}:
                try:
                    time.sleep(0.5)
                    retry_result = call_telegram_api(
                        _api,
                        self.token,
                        method,
                        _http_timeout=10,
                        **params,
                    )
                    if isinstance(retry_result, dict) and retry_result.get("ok"):
                        return retry_result
                    return {}
                except Exception as retry_exc:
                    _record_poller_error(
                        "telegram_live_turn", retry_exc, label=f"safe_api:{method}:retry"
                    )
                    return {}
            return {}
        except Exception as exc:
            if method in _IDEMPOTENT_TELEGRAM_METHODS and isinstance(exc, (TimeoutError, OSError)):
                try:
                    time.sleep(0.5)
                    retry_result = call_telegram_api(
                        _api,
                        self.token,
                        method,
                        _http_timeout=10,
                        **params,
                    )
                    if isinstance(retry_result, dict) and retry_result.get("ok"):
                        return retry_result
                    return {}
                except Exception as retry_exc:
                    _record_poller_error(
                        "telegram_live_turn", retry_exc, label=f"safe_api:{method}:retry"
                    )
                    return {}
            _record_poller_error("telegram_live_turn", exc, label=f"safe_api:{method}")
            return {}

        if isinstance(result, dict) and result.get("ok"):
            return result
        if isinstance(result, dict):
            raw_code = result.get("error_code")
            code = (
                int(raw_code)
                if isinstance(raw_code, int) and not isinstance(raw_code, bool)
                else None
            )
            description = str(result.get("description") or "")
            if code == 429:
                parameters = result.get("parameters")
                retry_after = (
                    parameters.get("retry_after")
                    if isinstance(parameters, dict)
                    else None
                )
                if isinstance(retry_after, (int, float)) and retry_after > 0:
                    self.rate_limiter.record_retry_after(self.chat_id, float(retry_after))
            if method == "editMessageText" and is_missing_message_error(
                code if code is not None else 400, description
            ):
                return {"ok": False, "missing_message": True}
        return {}

    def _status_text(self) -> str:
        return self.board.render()

    def _persist_ids(self) -> None:
        if self.job_store and self.job_id:
            try:
                self.job_store.save_message_ids(
                    self.job_id,
                    status_message_id=self.status_message_id,
                    answer_message_ids=self.answer_message_ids,
                )
            except Exception as exc:
                log.debug("save_message_ids skipped for %s (%s)", self.job_id, type(exc).__name__)

    def _cancel_timers_locked(self) -> None:
        self.timer.cancel()
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None
        if self._heartbeat_timer is not None:
            self._heartbeat_timer.cancel()
            self._heartbeat_timer = None

    def _schedule_flush_locked(self, delay: float) -> None:
        if self.finished or self._flush_timer is not None:
            return
        wait = max(float(delay), 0.15)
        timer = threading.Timer(wait, self._run_flush)
        timer.daemon = True
        self._flush_timer = timer
        timer.start()

    def _run_flush(self) -> None:
        with self.lock:
            self._flush_timer = None
            if self.finished:
                return
            self._refresh_status(force=False)

    def _ensure_heartbeat_locked(self) -> None:
        if self.finished or self.heartbeat_interval <= 0:
            return
        if self._heartbeat_timer is not None:
            return
        timer = threading.Timer(self.heartbeat_interval, self._heartbeat_tick)
        timer.daemon = True
        self._heartbeat_timer = timer
        timer.start()

    def _heartbeat_tick(self) -> None:
        with self.lock:
            self._heartbeat_timer = None
            if self.finished:
                return
            if not self.answer_message_ids:
                self._safe_api("sendChatAction", chat_id=self.chat_id, action="typing")
            self._refresh_status()
            if not self.finished:
                self._ensure_heartbeat_locked()

    def _show_initial_status(self) -> None:
        with self.lock:
            if not self.finished:
                self._refresh_status(force=True)
                self._ensure_heartbeat_locked()

    def _send_status_message_locked(self, text: str, now: float) -> None:
        params: dict[str, object] = {
            "chat_id": self.chat_id,
            "text": text,
        }
        if self.reply_to_message_id is not None:
            params["reply_to_message_id"] = self.reply_to_message_id
            params["allow_sending_without_reply"] = True
        result = self._safe_api("sendMessage", **params)
        self.status_message_id = self._message_id(result)
        self.last_status_edit = now
        if self.status_message_id is not None:
            self.timer.cancel()
            self._last_rendered_status = text
            self.rate_limiter.record_edit(self.chat_id)
            self._persist_ids()
            if not self.finished:
                self._ensure_heartbeat_locked()

    def _refresh_status(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if self.status_message_id is None:
            if self.answer_message_ids:
                if self._flush_timer is not None:
                    self._flush_timer.cancel()
                    self._flush_timer = None
                return
            if not force:
                if now - self.started_at < getattr(self, "status_delay", self._STATUS_DELAY):
                    return
                rate_delay = self.rate_limiter.retry_delay(self.chat_id, force=False)
                if rate_delay > 0:
                    self._schedule_flush_locked(rate_delay)
                    return
            if self._flush_timer is not None:
                self._flush_timer.cancel()
                self._flush_timer = None
            self._send_status_message_locked(self._status_text(), now)
            return

        if not force:
            edit_wait = (
                max(0.0, self._EDIT_INTERVAL - (now - self.last_status_edit))
                if self.last_status_edit > 0.0
                else 0.0
            )
            rate_wait = self.rate_limiter.retry_delay(self.chat_id, force=False)
            wait = max(edit_wait, rate_wait)
            if wait > 0:
                self._schedule_flush_locked(wait)
                return

        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

        text = self._status_text()
        if not force and text == self._last_rendered_status:
            return

        result = self._safe_api(
            "editMessageText",
            chat_id=self.chat_id,
            message_id=self.status_message_id,
            text=text,
        )
        if result.get("missing_message"):
            self.status_message_id = None
            self._send_status_message_locked(text, now)
            return
        self.last_status_edit = now
        if result.get("ok"):
            self._last_rendered_status = text
            self.rate_limiter.record_edit(self.chat_id)
        if not self.finished:
            self._ensure_heartbeat_locked()

    def _record_job_phase_event_locked(self, *, urgent: bool = False) -> None:
        if self.finished or self.job_store is None or not self.job_id:
            return
        summary = self.board.compact_phase_summary()
        if not summary or summary == self._last_recorded_phase:
            return
        now = time.monotonic()
        if not urgent and self._last_event_at > 0.0 and (now - self._last_event_at) < 1.5:
            return
        self._last_recorded_phase = summary
        self._last_event_at = now
        try:
            self.job_store.add_event(self.job_id, "progress", summary)
        except Exception as exc:
            log.debug("add_event skipped for %s (%s)", self.job_id, type(exc).__name__)

    @mark_event_consumer
    def on_progress(self, item: ProgressEvent | str) -> None:
        if isinstance(item, ProgressEvent):
            with self.lock:
                if self.finished:
                    return
                line = self.board.record(item)
                if line and (not self.status_lines or self.status_lines[-1] != line):
                    self.status_lines.append(line)
                urgent = (
                    item.phase in {"failed", "steer", "route_switch"}
                    or item.tool == "wp_loop_controller"
                    or item.retry_count > 0
                    or bool(item.batch_id)
                    or len(self.board.step_order) == 1
                )
                if item.tool in {"wp_loop_controller", "wp_file_loop"}:
                    err_tok = str(item.error_class or "").strip()
                    if err_tok in {"anti_loop", "stagnation"}:
                        self.degraded_reason = f"wp_{err_tok}"
                    elif err_tok == "ToolTimeBudgetExceeded":
                        self.degraded_reason = "wp_time_budget"
                    elif item.label == "Verktygsbudget nådd":
                        self.degraded_reason = "wp_call_budget"
                    elif item.label == "Uppgiften inte klar" and not self.degraded_reason:
                        self.degraded_reason = "wp_incomplete"
                self._record_job_phase_event_locked(urgent=urgent)
                immediate = (
                    self.status_message_id is None
                    and not self.answer_message_ids
                    and item.tool != "model_router"
                    and (
                        item.phase in {"started", "running"}
                        or item.phase in RESEARCH_PHASE_LABELS
                    )
                )
                self._refresh_status(force=immediate)
            return
        value = " ".join(str(item or "").split())[: self._STATUS_CLIP]
        if not value:
            return
        with self.lock:
            if self.finished:
                return
            if not self.status_lines or self.status_lines[-1] != value:
                self.status_lines.append(value)
            self.board.record(value)
            self._record_job_phase_event_locked(urgent=not self._last_recorded_phase)
            self._refresh_status()

    def _append_stream_delta(self, delta: str) -> None:
        self.stream_text += delta
        self.stream_current += delta
        while _utf16_length(self.stream_current) > self._CHUNK_LIMIT:
            head, self.stream_current = _take_telegram_chunk(
                self.stream_current, self._CHUNK_LIMIT
            )
            self.stream_chunks.append(head)

    def _visible_stream_chunks(self) -> list[str]:
        chunks = list(self.stream_chunks)
        if self.stream_current:
            chunks.append(self.stream_current)
        return chunks

    def _has_parallel_siblings(self) -> bool:
        active_jobs = getattr(self.job_store, "active_jobs", None)
        if not callable(active_jobs):
            return False
        try:
            return len(active_jobs(self.chat_id)) > 1
        except Exception:
            return False

    def _send_answer_chunk_locked(
        self, index: int, chunk: str, *, markup: dict | None = None
    ) -> int | None:
        params: dict[str, object] = {
            "chat_id": self.chat_id,
            "text": chunk or "(tomt svar)",
        }
        if index == 0 and self.reply_to_message_id is not None:
            params["reply_to_message_id"] = self.reply_to_message_id
            params["allow_sending_without_reply"] = True
        if markup:
            params["reply_markup"] = markup
        result = self._safe_api("sendMessage", **params)
        return self._message_id(result)

    def _sync_answer_chunks(
        self, chunks: list[str], *, reply_markup: dict | None = None
    ) -> bool:
        chunks = chunks or ["(tomt svar)"]
        synced = True
        for index, chunk in enumerate(chunks):
            markup = reply_markup if index == len(chunks) - 1 else None
            if index < len(self.answer_message_ids):
                if self.answer_chunk_texts[index] == chunk and not markup:
                    continue
                params: dict[str, object] = {
                    "chat_id": self.chat_id,
                    "message_id": self.answer_message_ids[index],
                    "text": chunk or "(tomt svar)",
                }
                if markup:
                    params["reply_markup"] = markup
                result = self._safe_api("editMessageText", **params)
                if result.get("ok"):
                    self.answer_chunk_texts[index] = chunk
                    continue
                if result.get("missing_message"):
                    replacement_id = self._send_answer_chunk_locked(
                        index, chunk, markup=markup
                    )
                    if replacement_id is not None:
                        self.answer_message_ids[index] = replacement_id
                        self.answer_chunk_texts[index] = chunk
                        self._persist_ids()
                    else:
                        synced = False
                    continue
                synced = False
                continue
            message_id = self._send_answer_chunk_locked(index, chunk, markup=markup)
            if message_id is not None:
                self.answer_message_ids.append(message_id)
                self.answer_chunk_texts.append(chunk)
                self._persist_ids()
            else:
                synced = False
                break
        for message_id in self.answer_message_ids[len(chunks) :]:
            self._safe_api(
                "deleteMessage", chat_id=self.chat_id, message_id=message_id
            )
        self.answer_message_ids = self.answer_message_ids[: len(chunks)]
        self.answer_chunk_texts = self.answer_chunk_texts[: len(chunks)]
        self._persist_ids()
        return synced

    def _clear_stream_locked(self) -> None:
        for message_id in self.answer_message_ids:
            self._safe_api(
                "deleteMessage", chat_id=self.chat_id, message_id=message_id
            )
        self.answer_message_ids.clear()
        self.answer_chunk_texts.clear()
        self._persist_ids()
        self.stream_text = ""
        self.stream_chunks.clear()
        self.stream_current = ""
        self.last_answer_length = 0

    def clear_answer_drafts(self) -> None:
        with self.lock:
            for message_id in self.answer_message_ids:
                self._safe_api(
                    "deleteMessage", chat_id=self.chat_id, message_id=message_id
                )
            self.answer_message_ids.clear()
            self.answer_chunk_texts.clear()
            self._persist_ids()

    def on_text_delta(self, delta: str) -> None:
        if not delta:
            return
        with self.lock:
            if self.finished:
                return
            self._append_stream_delta(delta)
            stripped = self.stream_text.strip()
            if not stripped:
                return
            now = time.monotonic()
            # Wait briefly for a readable first snippet (>=20 chars or newline) before initial send.
            if not self.answer_message_ids and len(stripped) < 20 and "\n" not in self.stream_text:
                return
            if self.answer_message_ids and self.rate_limiter.blocked_until(self.chat_id) > now:
                return
            if (
                self.answer_message_ids
                and now - self.last_answer_edit < self._EDIT_INTERVAL
                and len(self.stream_text) - self.last_answer_length < 80
            ):
                return
            chunks = self._visible_stream_chunks()
            if len(chunks) > 1 and self._has_parallel_siblings():
                suffix = self._PARALLEL_STREAM_SUFFIX
                max_head = max(1, self._CHUNK_LIMIT - _utf16_length(suffix))
                head, _ = _take_telegram_chunk(chunks[0], max_head)
                chunks = [head.rstrip() + suffix]
            self._sync_answer_chunks(chunks)
            self.last_answer_edit = now
            self.last_answer_length = len(self.stream_text)

    def on_stream_clear(self) -> None:
        with self.lock:
            if self.finished:
                return
            self._clear_stream_locked()

    def on_phase_change(self, info: dict[str, Any]) -> None:
        if not isinstance(info, dict):
            return
        with self.lock:
            if self.finished:
                return
            line = self.board.set_model_phase(info)
            phase = str(info.get("phase") or "").strip().lower()
            if phase == "route_switch":
                self._route_switch_reported = True
                if line and (not self.status_lines or self.status_lines[-1] != line):
                    self.status_lines.append(line)
                self._record_job_phase_event_locked(urgent=True)
            elif phase == "model_fallback" and line:
                if not self.status_lines or self.status_lines[-1] != line:
                    self.status_lines.append(line)
                self._record_job_phase_event_locked(urgent=True)
            elif phase in {"profile_switch", "circuit_skipped"}:
                self._record_job_phase_event_locked(urgent=True)
            elif phase in {"starting", "waiting", "reasoning", "streaming", "oauth_refresh"}:
                self._record_job_phase_event_locked(urgent=False)
            self._refresh_status()

    def on_text_reset(self) -> None:
        with self.lock:
            if self.finished:
                return
            self._clear_stream_locked()
            if not self._route_switch_reported:
                msg = "↻ Byter modellrutt och börjar om…"
                self.status_lines.append(msg)
                self.board.record(msg)
            self._route_switch_reported = False
            self._refresh_status()

    def finish(
        self,
        reply: BotReply,
        *,
        ok: bool = True,
        cancelled: bool = False,
        error_class: str | None = None,
    ) -> bool:
        with self.lock:
            if self.finished:
                return False
            self.finished = True
            self._cancel_timers_locked()
            self.board.mark_finished(
                ok=ok, cancelled=cancelled, error_class=error_class
            )
            if cancelled:
                self.status_lines.append("🛑 Arbetet avbröts")
            elif not ok:
                self.status_lines.append("⚠️ Arbetet avbröts av ett tekniskt fel")
            elif self.board.finished_ok is False:
                self.status_lines.append(
                    self.board.terminal_line or "⚠️ Uppgiften är inte klar"
                )
            else:
                self.status_lines.append("✓ Svar klart")
            if self.status_message_id is not None:
                self._refresh_status(force=True)
            canonical_chunks = _telegram_safe_chunks(
                reply.text, limit=self._CHUNK_LIMIT
            )
            synced = self._sync_answer_chunks(
                canonical_chunks, reply_markup=reply.reply_markup
            )
            if synced and reply.attachments:
                sent_count, attempted_count = _send_attachments(
                    self.token,
                    self.chat_id,
                    reply.attachments,
                    reply_to_message_id=self.reply_to_message_id,
                    rate_limiter=self.rate_limiter,
                )
                if attempted_count > 0 and sent_count == 0:
                    notice = "\n\n⚠️ Skärmdumpen kunde inte skickas via Telegram (se dashboarden)."
                    updated_chunks = _telegram_safe_chunks(
                        f"{reply.text}{notice}", limit=self._CHUNK_LIMIT
                    )
                    self._sync_answer_chunks(
                        updated_chunks, reply_markup=reply.reply_markup
                    )
            return synced

    def fail(self, *, error_class: str | None = None) -> None:
        with self.lock:
            if self.finished:
                return
            self.finished = True
            self._cancel_timers_locked()
            self.board.mark_finished(ok=False, error_class=error_class)
            self.status_lines.append("⚠️ Arbetet avbröts av ett tekniskt fel")
            if self.status_message_id is not None:
                self._refresh_status(force=True)


_ACTION_LOCKS: dict[str, threading.Lock] = {}
_ACTION_LOCKS_GUARD = threading.Lock()


def _action_lock_key(job: dict, handler: BotHandler) -> str:
    payload = job.get("payload") or {}
    data = str(payload.get("data") or "")
    if data.startswith(_WP_MUTATING_ACTION_PREFIXES):
        return "wp-file-edits"
    if data == "action:yes" or data.startswith("proposal:yes:"):
        state = handler.store.get(job.get("chat_id")) or {}
        pending = (state.get("slots") or {}).get("pending") or {}
        prop_site = ""
        if data.startswith("proposal:yes:") and getattr(handler, "proposal_store", None) is not None:
            pid = data.split(":", 2)[-1]
            pstore = handler.proposal_store
            prop = pstore.get_proposal(pid) if hasattr(pstore, "get_proposal") else None
            if isinstance(prop, dict):
                if not pending:
                    pending = prop.get("payload") or {}
                prop_site = str(prop.get("site_id") or "")
        if pending.get("kind") in {
            "product_desc",
            "product_update",
            "page_update",
            "post_update",
            "site_update",
            "plugin_status",
        }:
            site = (
                (pending.get("payload") or {}).get("site_id")
                or prop_site
                or ((state.get("session") or {}).get("wp_ops_context") or {}).get("site_id")
            )
            if site:
                return f"wp-site:{site}"
    return "approved-actions"


def _action_lock(key: str) -> threading.Lock:
    with _ACTION_LOCKS_GUARD:
        return _ACTION_LOCKS.setdefault(key, threading.Lock())


def _invoke_resource_lock_fn(fn: Any, lock_key: str, job_id: str) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(lock_key, job_id)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return fn(lock_key, job_id)
    if "job_id" in sig.parameters:
        return fn(lock_key, job_id=job_id)
    if "owner" in sig.parameters:
        return fn(lock_key, owner=job_id)
    return fn(lock_key)


def _result_for_reply(reply: BotReply) -> dict:
    payload: dict[str, object] = {
        "text": reply.text,
        "reply_markup": reply.reply_markup,
        "needs_typing": bool(reply.needs_typing),
        "attachments": list(reply.attachments),
    }
    degraded = str(getattr(reply, "degraded_reason", "") or "").strip()[:80]
    if degraded:
        payload["degraded_reason"] = degraded
    return payload


def _reply_from_result(value: dict | None) -> BotReply:
    result = value if isinstance(value, dict) else {}
    markup = result.get("reply_markup")
    markup = markup if isinstance(markup, dict) else None
    return BotReply(
        text=str(result.get("text") or "Arbetet avslutades utan ett svar."),
        reply_markup=markup,
        actions=telegram_markup_to_actions(markup),
        needs_typing=bool(result.get("needs_typing")),
        attachments=tuple(
            str(x) for x in (result.get("attachments") or []) if isinstance(x, str)
        ),
        degraded_reason=str(result.get("degraded_reason") or "").strip()[:80],
    )


_IN_FLIGHT_DELIVERIES: set[str] = set()
_IN_FLIGHT_DELIVERIES_LOCK = threading.Lock()


def _try_claim_delivery(job_id: str) -> bool:
    with _IN_FLIGHT_DELIVERIES_LOCK:
        if job_id in _IN_FLIGHT_DELIVERIES:
            return False
        _IN_FLIGHT_DELIVERIES.add(job_id)
        return True


def _release_delivery(job_id: str) -> None:
    with _IN_FLIGHT_DELIVERIES_LOCK:
        _IN_FLIGHT_DELIVERIES.discard(job_id)


def _resolve_job_display_title(
    payload: dict[str, Any] | None,
    store: TelegramJobStore | None,
    chat_id: object,
) -> str:
    """Resolve a human-readable Swedish title for a job without exposing raw callback tokens."""
    data_dict = payload if isinstance(payload, dict) else {}
    stored_title = str(data_dict.get("display_title") or "").strip()
    if stored_title:
        return sanitize_status_fragment(stored_title, max_len=72)
    text_val = str(data_dict.get("text") or "").strip()
    if text_val:
        return sanitize_status_fragment(text_val, max_len=72)
    cb_data = str(data_dict.get("data") or "").strip()
    if cb_data:
        proposal: dict[str, Any] | None = None
        prop_id = str(
            data_dict.get("single_use_proposal_id") or data_dict.get("proposal_id") or ""
        ).strip().lower()
        if not prop_id:
            parts = cb_data.split(":")
            for part in parts:
                low = part.strip().lower()
                if re.fullmatch(r"(?:cl|qr|pr)-[0-9a-f]{12}", low):
                    prop_id = low
                    break
        if prop_id and store is not None:
            get_prop = getattr(store, "get_proposal", None)
            if callable(get_prop):
                try:
                    proposal = _call_supported(get_prop, prop_id, chat_id=str(chat_id))
                except Exception:
                    proposal = None
        resolved = TelegramJobStore.resolve_callback_display_title(cb_data, proposal)
        if resolved:
            return sanitize_status_fragment(resolved, max_len=72)
        if cb_data.lower().startswith("clarify:"):
            return "Bekräftad uppgift"
        if cb_data.lower().startswith("qr:"):
            return "Snabbval"
        return sanitize_status_fragment(cb_data, max_len=72)
    job_image_paths = [
        str(p).strip()
        for p in (data_dict.get("image_paths") or [])
        if isinstance(p, str) and str(p).strip()
    ]
    if job_image_paths:
        return "Skärmdump"
    return ""


def _deliver_job_result(token: str, store: TelegramJobStore, job: dict) -> bool:
    job_id = str(job["job_id"])
    if not _try_claim_delivery(job_id):
        return False
    try:
        get_job_fn = getattr(store, "get_job", None)
        if callable(get_job_fn):
            try:
                refreshed = get_job_fn(job_id)
            except Exception:
                refreshed = None
            if isinstance(refreshed, dict):
                if str(refreshed.get("delivery_state") or "") == "delivered":
                    return True
                job = refreshed
        reply = _reply_from_result(job.get("result"))
        payload = job.get("payload") or {}
        title = _resolve_job_display_title(payload, store, job.get("chat_id"))
        live = _LiveTelegramTurn(
            token,
            job["chat_id"],
            job_store=store,
            job_id=job_id,
            status_message_id=job.get("status_message_id"),
            answer_message_ids=job.get("answer_message_ids") or [],
            task_id=job.get("task_id"),
            kind=str(job.get("kind") or "read_turn"),
            title=title,
            reply_to_message_id=payload.get("source_message_id"),
            rate_limiter=_DEFAULT_RATE_LIMITER,
        )
        try:
            for ev in store.events(job_id, limit=10):
                summary = str(ev.get("summary") or "").strip()
                if summary:
                    live.board.record(summary)
        except Exception as exc:
            log.debug("Loading job events skipped for %s (%s)", job_id, type(exc).__name__)
        job_state = str(job.get("state") or "completed")
        synced = live.finish(
            reply,
            ok=(job_state == "completed"),
            cancelled=(job_state == "cancelled"),
            error_class=job.get("failure_class"),
        )
        if synced:
            store.mark_delivered(job_id)
        else:
            record_attempt = getattr(store, "record_delivery_attempt", None)
            if callable(record_attempt):
                try:
                    _call_supported(record_attempt, job_id)
                except Exception as exc:
                    log.warning("record_delivery_attempt failed for %s (%s)", job_id, type(exc).__name__)
        return synced
    finally:
        _release_delivery(job_id)


def _preflight_action_job(
    handler: BotHandler,
    job: dict,
    store: TelegramJobStore | None = None,
) -> str | None:
    """Fail closed on malformed, stale, or unauthorized queued actions."""
    payload = job.get("payload")
    if not isinstance(payload, dict):
        return "Ogiltig åtgärdskö. Ingen ändring utfördes."
    chat_id = str(job.get("chat_id") or "")
    if not chat_id or str(payload.get("chat_id") or "") != chat_id:
        return "Åtgärdens chatt stämmer inte. Ingen ändring utfördes."

    payload_type = payload.get("type")
    requires_snapshot = False
    proposal_id: str | None = None
    if payload_type == "callback":
        data = str(payload.get("data") or "").strip()
        if not _is_registered_action_callback(data):
            return "Åtgärdsknappen kunde inte valideras. Ingen ändring utfördes."
        prop_match = _PROPOSAL_CALLBACK.fullmatch(data)
        if prop_match:
            proposal_id = prop_match.group(1).lower()
        else:
            requires_snapshot = _cb_requires_approval_snapshot(data)
    elif payload_type == "message":
        if not _ACTION_MESSAGE.match(str(payload.get("text") or "").strip()):
            return "Åtgärdskommandot kunde inte valideras. Ingen ändring utfördes."
    else:
        return "Okänd åtgärdstyp. Ingen ändring utfördes."

    try:
        if not handler._peer_allowed(chat_id):
            return "Chatten saknar behörighet. Ingen ändring utfördes."
        handler._resolve_actor(chat_id)
    except Exception:
        return "Actor-behörigheten kunde inte verifieras. Ingen ändring utfördes."

    if proposal_id is not None:
        get_proposal = getattr(store, "get_proposal", None) if store is not None else None
        if callable(get_proposal):
            try:
                proposal = _call_supported(get_proposal, proposal_id, chat_id=chat_id)
            except Exception:
                proposal = None
            if not isinstance(proposal, dict):
                return "Förslaget hittades inte eller är inaktuellt. Ingen ändring utfördes."
            prop_chat = proposal.get("chat_id")
            if prop_chat is not None and str(prop_chat) != chat_id:
                return "Förslaget tillhör en annan chatt. Ingen ändring utfördes."
            if str(proposal.get("state") or "") != "open":
                return "Förslaget är inte längre öppet. Ingen ändring utfördes."
        return None

    snapshot_required = payload.get("approval_snapshot_required") is True
    if requires_snapshot and not snapshot_required:
        return "Bekräftelsen saknar aktuell kontroll. Granska och bekräfta igen."
    if snapshot_required:
        expected = str(payload.get("approval_snapshot") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            return "Bekräftelsen saknar aktuell kontroll. Granska och bekräfta igen."
        if expected != TelegramJobStore.approval_snapshot(handler.store.get(chat_id)):
            return "Bekräftelsen är inaktuell. Granska åtgärden och bekräfta igen."
    return None


def _process_job(
    token: str,
    handler: BotHandler,
    store: TelegramJobStore,
    job: dict,
    *,
    stopped: threading.Event | None = None,
) -> None:
    job_id = str(job["job_id"])
    chat_id = job["chat_id"]
    payload = job.get("payload") or {}
    job_image_paths = [
        str(p).strip()
        for p in (payload.get("image_paths") or [])
        if isinstance(p, str) and str(p).strip()
    ]
    title = _resolve_job_display_title(payload, store, chat_id)
    live = _LiveTelegramTurn(
        token,
        chat_id,
        job_store=store,
        job_id=job_id,
        status_message_id=job.get("status_message_id"),
        task_id=job.get("task_id"),
        kind=str(job.get("kind") or "read_turn"),
        title=title,
        reply_to_message_id=payload.get("source_message_id"),
        rate_limiter=_DEFAULT_RATE_LIMITER,
    )
    with _ACTIVE_LIVE_BOARDS_LOCK:
        _ACTIVE_LIVE_BOARDS[job_id] = live.board
    # A read job recovered after a crash is safe to replay. Remove its partial
    # answer draft and retain the status message so the user sees one resumed job.
    if job.get("answer_message_ids"):
        live.answer_message_ids = list(job["answer_message_ids"])
        live.answer_chunk_texts = [""] * len(live.answer_message_ids)
        live.clear_answer_drafts()

    @mark_event_consumer
    def progress(item: ProgressEvent | str) -> None:
        live.on_progress(item)

    def checkpoint() -> list[str]:
        steers, cancelled = store.consume_steers(job_id)
        if cancelled:
            raise ChatCancelled()
        return steers

    finish_ok = True
    finish_cancelled = False
    finish_error_class: str | None = None
    delivery_claimed = False
    try:
        try:
            try:
                _api(token, "sendChatAction", _http_timeout=4, chat_id=chat_id, action="typing")
            except Exception:
                pass
            progress("Arbetet körs i bakgrunden.")
            action_started = False
            if job.get("kind") == "action":
                # Respect cancellation while the action is queued or waiting for
                # its serialization lock; after this checkpoint it is too late.
                checkpoint()
                lock_key = _action_lock_key(job, handler)
                acquire_lock = getattr(store, "acquire_resource_lock", None)
                release_lock = getattr(store, "release_resource_lock", None)
                with _action_lock(lock_key):
                    checkpoint()
                    db_lock_acquired = False
                    if callable(acquire_lock):
                        deadline = time.monotonic() + 30.0
                        while not db_lock_acquired:
                            checkpoint()
                            db_lock_acquired = bool(
                                _invoke_resource_lock_fn(acquire_lock, lock_key, job_id)
                            )
                            if db_lock_acquired or time.monotonic() >= deadline:
                                break
                            time.sleep(0.1)
                    try:
                        if callable(acquire_lock) and not db_lock_acquired:
                            reply = BotReply(
                                text=(
                                    "En annan godkänd åtgärd på samma resurs pågår redan. "
                                    "Försök igen om en stund."
                                )
                            )
                        else:
                            progress("Kontrollerar åtgärd, behörighet och aktuell bekräftelse.")
                            preflight_failure = _preflight_action_job(
                                handler, job, store=store
                            )
                            if preflight_failure:
                                reply = BotReply(text=preflight_failure)
                            else:
                                if not store.mark_side_effect_started(job_id):
                                    raise ChatCancelled()
                                action_started = True
                                progress("Godkänd åtgärd körs.")
                                if payload.get("type") == "callback":
                                    reply = as_reply(
                                        _call_supported(
                                            handler.handle_callback,
                                            chat_id,
                                            str(payload.get("data") or ""),
                                            on_progress=progress,
                                            task_id=job.get("task_id"),
                                        )
                                    )
                                else:
                                    reply = as_reply(
                                        _call_supported(
                                            handler.handle,
                                            chat_id,
                                            str(payload.get("text") or ""),
                                            on_progress=progress,
                                            on_stream_clear=live.on_stream_clear,
                                            on_phase_change=live.on_phase_change,
                                            task_id=job.get("task_id"),
                                            image_paths=job_image_paths or None,
                                            quoted_reply_text=(
                                                str(payload.get("reply_to_text") or "").strip() or None
                                            ),
                                        )
                                    )
                    finally:
                        if db_lock_acquired and callable(release_lock):
                            try:
                                _invoke_resource_lock_fn(release_lock, lock_key, job_id)
                            except Exception as exc:
                                log.warning(
                                    "release_resource_lock failed for %s (%s)",
                                    lock_key,
                                    type(exc).__name__,
                                )
            elif job.get("kind") == "page_review":
                from ecom_ops.bot.page_review_job import run_page_review_job

                reply = as_reply(
                    run_page_review_job(
                        handler,
                        job,
                        progress=progress,
                        on_checkpoint=checkpoint,
                    )
                )
            else:
                chat_lock_key = f"wp_chat:{chat_id}"
                acquire_lock = getattr(store, "acquire_resource_lock", None)
                release_lock = getattr(store, "release_resource_lock", None)
                with _action_lock(chat_lock_key):
                    checkpoint()
                    chat_db_lock_acquired = False
                    if callable(acquire_lock):
                        chat_deadline = time.monotonic() + 30.0
                        while not chat_db_lock_acquired:
                            checkpoint()
                            chat_db_lock_acquired = bool(
                                _invoke_resource_lock_fn(acquire_lock, chat_lock_key, job_id)
                            )
                            if chat_db_lock_acquired or time.monotonic() >= chat_deadline:
                                break
                            time.sleep(0.05)
                    try:
                        if callable(acquire_lock) and not chat_db_lock_acquired:
                            reply = BotReply(
                                text=(
                                    "En annan körning i samma chatt pågår redan. "
                                    "Försök igen om en stund."
                                )
                            )
                        elif payload.get("type") == "callback":
                            reply = as_reply(
                                _call_supported(
                                    handler.handle_callback,
                                    chat_id,
                                    str(payload.get("data") or ""),
                                    on_progress=progress,
                                    on_text_delta=live.on_text_delta,
                                    on_text_reset=live.on_text_reset,
                                    on_stream_clear=live.on_stream_clear,
                                    on_phase_change=live.on_phase_change,
                                    on_checkpoint=checkpoint,
                                    task_id=job.get("task_id"),
                                )
                            )
                        else:
                            reply = as_reply(
                                _call_supported(
                                    handler.handle,
                                    chat_id,
                                    str(payload.get("text") or ""),
                                    on_progress=progress,
                                    on_text_delta=live.on_text_delta,
                                    on_text_reset=live.on_text_reset,
                                    on_stream_clear=live.on_stream_clear,
                                    on_phase_change=live.on_phase_change,
                                    on_checkpoint=checkpoint,
                                    task_id=job.get("task_id"),
                                    image_paths=job_image_paths or None,
                                    quoted_reply_text=(
                                        str(payload.get("reply_to_text") or "").strip() or None
                                    ),
                                )
                            )
                    finally:
                        if chat_db_lock_acquired and callable(release_lock):
                            try:
                                _invoke_resource_lock_fn(release_lock, chat_lock_key, job_id)
                            except Exception as exc:
                                log.warning(
                                    "release_resource_lock failed for %s (%s)",
                                    chat_lock_key,
                                    type(exc).__name__,
                                )
            cancelled = store.cancel_requested(job_id)
            if cancelled:
                reply = BotReply(text="Arbetet avbröts vid en säker kontrollpunkt.")
                state = "cancelled"
                finish_ok = False
                finish_cancelled = True
            elif job.get("kind") == "action" and reply.text.strip().lower().startswith("misslyckades"):
                state = "needs_reconciliation"
                finish_ok = False
            else:
                state = "completed"
                finish_ok = True
            degraded_tag = str(getattr(reply, "degraded_reason", "") or "").strip()[:80]
            if not degraded_tag and state == "completed" and live.degraded_reason:
                degraded_tag = live.degraded_reason[:80]
            if degraded_tag and not getattr(reply, "degraded_reason", ""):
                reply.degraded_reason = degraded_tag
            delivery_claimed = _try_claim_delivery(job_id)
            _call_supported(
                store.complete_job,
                job_id,
                _result_for_reply(reply),
                state=state,
                failure_class=(finish_error_class or degraded_tag or None),
                initial_delivery_delay_seconds=15.0,
            )
        except ChatCancelled:
            reply = BotReply(text="Arbetet avbröts vid en säker kontrollpunkt.")
            if not delivery_claimed:
                delivery_claimed = _try_claim_delivery(job_id)
            _call_supported(
                store.complete_job,
                job_id,
                _result_for_reply(reply),
                state="cancelled",
                initial_delivery_delay_seconds=15.0,
            )
            finish_ok = False
            finish_cancelled = True
        except Exception as exc:
            # Keep provider response bodies, arguments, and credentials out of logs.
            print(f"Telegram job {job_id[:8]} failed ({type(exc).__name__})", file=sys.stderr)
            uncertain = job.get("kind") == "action" and locals().get("action_started", False)
            reply = BotReply(
                text=(
                    "Ett godkänt jobb stoppades efter att åtgärden kan ha startat. "
                    "Utfallet behöver kontrolleras manuellt; systemet kör inte om den automatiskt."
                    if uncertain
                    else "Ett tekniskt fel stoppade jobbet. Försök igen eller kontakta Oscar."
                )
            )
            finish_ok = False
            finish_cancelled = False
            finish_error_class = type(exc).__name__[:80]
            if not delivery_claimed:
                delivery_claimed = _try_claim_delivery(job_id)
            _call_supported(
                store.complete_job,
                job_id,
                _result_for_reply(reply),
                state="needs_reconciliation" if uncertain else "failed",
                failure_class=finish_error_class,
                initial_delivery_delay_seconds=15.0,
            )
        try:
            if delivery_claimed:
                synced = live.finish(
                    reply,
                    ok=finish_ok,
                    cancelled=finish_cancelled,
                    error_class=finish_error_class,
                )
                if synced:
                    store.mark_delivered(job_id)
                else:
                    record_attempt = getattr(store, "record_delivery_attempt", None)
                    if callable(record_attempt):
                        try:
                            _call_supported(record_attempt, job_id)
                        except Exception as exc:
                            log.warning(
                                "record_delivery_attempt failed for %s (%s)",
                                job_id,
                                type(exc).__name__,
                            )
        except Exception:
            # Result and Telegram message ids remain in SQLite for outbox retry.
            print(f"Telegram job {job_id[:8]} delivery deferred", file=sys.stderr)
    finally:
        with _ACTIVE_LIVE_BOARDS_LOCK:
            _ACTIVE_LIVE_BOARDS.pop(job_id, None)
        if delivery_claimed:
            _release_delivery(job_id)

    trigger_txt = str(payload.get("data") or payload.get("text") or "").lower()
    if "oauth" in trigger_txt or "xai" in trigger_txt or "x.ai" in trigger_txt or "grok" in trigger_txt:
        try:
            _maybe_watch_xai_login(token, chat_id, stopped=stopped)
        except Exception as exc:
            log.debug("xAI login watcher skipped (%s)", type(exc).__name__)


def _worker(token: str, handler: BotHandler, store: TelegramJobStore, stopped: threading.Event) -> None:
    session_fn = getattr(store, "daemon_read_session", None)
    session_ctx = session_fn() if callable(session_fn) else nullcontext()
    with session_ctx:
        while not stopped.is_set():
            try:
                job = store.claim_next(lease_seconds=JOB_LEASE_SECONDS)
                if job is None:
                    store.wait_for_work(timeout=2.0, stop_event=stopped)
                    continue
                _process_job(token, handler, store, job, stopped=stopped)
            except Exception as exc:
                print(f"Telegram worker loop error ({type(exc).__name__})", file=sys.stderr)
                _record_poller_error("telegram_worker", exc, label="worker_loop")
                stopped.wait(1)


def _authorized_control(handler: BotHandler, chat_id: str) -> BotReply | None:
    if not handler._peer_allowed(chat_id):
        return handler._deny_allowlist()
    try:
        handler._resolve_actor(chat_id)
    except Exception:
        return handler._deny_actor()
    return None


def _active_jobs_for_chat(store: TelegramJobStore, chat_id: str) -> list[dict[str, Any]]:
    active_jobs_fn = getattr(store, "active_jobs", None)
    if callable(active_jobs_fn):
        return list(active_jobs_fn(chat_id) or [])
    active = store.active_job(chat_id)
    return [active] if active else []


def _resolve_store_data_dir(store: Any) -> Path:
    path = getattr(store, "path", None)
    if isinstance(path, Path):
        return path.parent
    if isinstance(path, str) and path.strip():
        return Path(path).parent
    return Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))


def _resolve_research_id_for_peer(
    prefix_or_id: str,
    *,
    chat_id: str,
    actor: str,
    data_dir: Path,
) -> tuple[str | None, str]:
    """Resolve a full ``res-<12hex>`` or unique prefix for ``chat_id``."""
    raw = str(prefix_or_id or "").strip().lower()
    if re.fullmatch(r"res-[0-9a-f]{12}", raw):
        return raw, "ok"
    if not _RESEARCH_ID_PREFIX_RE.fullmatch(raw):
        return None, "invalid"
    candidates = research_jobs_summary_for_peer(
        "telegram", chat_id, actor, data_dir=data_dir, limit=25
    )
    matches = [c["research_id"] for c in candidates if str(c["research_id"]).startswith(raw)]
    if len(matches) == 1:
        return str(matches[0]), "ok"
    if len(matches) > 1:
        return None, "ambiguous"
    return None, "not_found"


def _update_session_research_ids(
    handler: Any,
    chat_id: str | int,
    research_id: str,
) -> None:
    """Atomically record ``last_research_id`` and ``recent_research_ids`` (<=5) in session."""
    conv_store = getattr(handler, "store", None)
    if conv_store is None:
        return
    rid = str(research_id or "").strip()
    if not rid:
        return

    def _mutate(state: dict[str, Any]) -> dict[str, Any]:
        sess = dict(state.get("session") or {})
        recent = [str(x) for x in (sess.get("recent_research_ids") or []) if str(x).strip()]
        updated_recent = [rid] + [x for x in recent if x != rid]
        sess["last_research_id"] = rid
        sess["recent_research_ids"] = updated_recent[:5]
        state["session"] = sess
        return state

    update_atomic = getattr(conv_store, "update_atomic", None)
    if callable(update_atomic):
        try:
            update_atomic(chat_id, _mutate)
            return
        except Exception as exc:
            log.debug("update_atomic research_ids fallback (%s)", type(exc).__name__)
    append_atomic = getattr(conv_store, "append_turn_atomic", None)
    if callable(append_atomic):
        try:
            existing = conv_store.get(chat_id) or {}
            sess = dict(existing.get("session") or {})
            recent = [str(x) for x in (sess.get("recent_research_ids") or []) if str(x).strip()]
            updated_recent = [rid] + [x for x in recent if x != rid]
            append_atomic(
                chat_id,
                session_updates={
                    "last_research_id": rid,
                    "recent_research_ids": updated_recent[:5],
                },
            )
        except Exception as exc:
            log.warning("Failed updating session research_ids (%s)", type(exc).__name__)


def _format_research_terminal_reply(
    job: Any,
    brief_payload: dict[str, Any] | None = None,
) -> BotReply:
    """Format a concise Swedish terminal summary + dashboard link for a Telegram research job."""
    rid = str(getattr(job, "research_id", "") or "")
    status = str(getattr(job, "status", "") or "").lower()
    spec = getattr(job, "spec", None)
    topic = sanitize_status_fragment(getattr(spec, "topic", "") if spec else "", max_len=120)
    brief_url = dashboard_links.research_brief_url(rid)

    if status == "cancelled":
        text = f"🛑 Research {rid} avbröts."
        if topic:
            text += f"\nÄmne: {topic}"
        text = with_dashboard_footer(text, brief_url)
        actions = (
            ActionMarkup(rows=[[ActionButton(label="Öppna i dashboard", url=brief_url)]])
            if brief_url
            else None
        )
        return bot_reply(text, actions=actions)

    if status == "failed":
        err_cls = sanitize_status_fragment(getattr(job, "error_class", "") or "", max_len=60)
        suffix = f" ({err_cls})" if err_cls else ""
        text = f"⚠️ Research {rid} misslyckades{suffix}."
        if topic:
            text += f"\nÄmne: {topic}"
        text = with_dashboard_footer(text, brief_url)
        actions = (
            ActionMarkup(rows=[[ActionButton(label="Öppna i dashboard", url=brief_url)]])
            if brief_url
            else None
        )
        return bot_reply(text, actions=actions)

    brief = (brief_payload or {}).get("brief") if isinstance(brief_payload, dict) else None
    brief = brief if isinstance(brief, dict) else {}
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
        if len(summary) > 1200:
            summary = summary[:1197].rstrip() + "…"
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

    text = with_dashboard_footer("\n".join(lines), brief_url)
    actions = (
        ActionMarkup(rows=[[ActionButton(label="Öppna i dashboard", url=brief_url)]])
        if brief_url
        else None
    )
    return bot_reply(text, actions=actions)


def _list_telegram_research_jobs(research_store: Any) -> list[Any]:
    """Fetch active or pending-delivery Telegram research jobs cleanly."""
    ro_fn = getattr(research_store, "_read_only_query", None)
    row_fn = getattr(research_store, "_row_to_job", None)
    if callable(ro_fn) and callable(row_fn):
        marks = ",".join("?" for _ in _RESEARCH_ACTIVE_STATUSES)
        rows = ro_fn(
            f"SELECT * FROM research_jobs "
            f"WHERE channel='telegram' AND peer_id != '' "
            f"AND (status IN ({marks}) OR delivery_state='pending') "
            f"ORDER BY updated_at ASC LIMIT 50",
            tuple(_RESEARCH_ACTIVE_STATUSES),
        )
        return [job for r in rows if (job := row_fn(r)) is not None]

    conn_fn = getattr(research_store, "_connection", None)
    if callable(conn_fn) and callable(row_fn):
        marks = ",".join("?" for _ in _RESEARCH_ACTIVE_STATUSES)
        with conn_fn() as conn:
            rows = conn.execute(
                f"SELECT * FROM research_jobs "
                f"WHERE channel='telegram' AND peer_id != '' "
                f"AND (status IN ({marks}) OR delivery_state='pending') "
                f"ORDER BY updated_at ASC LIMIT 50",
                tuple(_RESEARCH_ACTIVE_STATUSES),
            ).fetchall()
        return [job for r in rows if (job := row_fn(r)) is not None]

    jobs = research_store.list_jobs(actor=None, limit=50)
    return [
        j
        for j in jobs
        if str(getattr(j, "channel", "")).lower() == "telegram"
        and str(getattr(j, "peer_id", "")).strip()
        and (
            getattr(j, "status", "") in _RESEARCH_ACTIVE_STATUSES
            or getattr(j, "delivery_state", "") == "pending"
        )
    ]


def _sync_research_updates(
    token: str,
    handler: Any,
    store: Any,
    *,
    research_store: Any | None = None,
    rate_limiter: PerChatRateLimiter | None = None,
    boards: dict[str, LiveStatusBoard] | None = None,
    seen_seqs: dict[str, int] | None = None,
) -> dict[str, int]:
    """Mirror ``research_events`` onto Telegram LiveStatusBoard cards and deliver terminal briefs."""
    data_dir = _resolve_store_data_dir(store)
    created_rstore = False
    if research_store is None:
        db_path = data_dir / "research_jobs.sqlite3"
        if not db_path.is_file():
            return {"mirrored": 0, "delivered": 0}
        from ecom_ops.research.store import ResearchStore

        research_store = ResearchStore(
            path=db_path,
            artifacts_dir=data_dir / "research_artifacts",
        )
        created_rstore = True

    limiter = rate_limiter if rate_limiter is not None else _DEFAULT_RATE_LIMITER
    board_map = boards if boards is not None else _RESEARCH_BOARDS
    seq_map = seen_seqs if seen_seqs is not None else _RESEARCH_SEEN_SEQS
    mirrored = 0
    delivered = 0

    try:
        with _RESEARCH_SYNC_LOCK:
            try:
                jobs = _list_telegram_research_jobs(research_store)
            except Exception as exc:
                print(f"Research sync list error ({type(exc).__name__})", file=sys.stderr)
                return {"mirrored": 0, "delivered": 0}

            now = time.monotonic()
            for job in jobs:
                rid = str(job.research_id)
                chat_id = str(job.peer_id)
                status = str(job.status or "").lower()
                raw_mid = job.status_message_id
                status_mid = (
                    int(raw_mid)
                    if isinstance(raw_mid, str) and raw_mid.strip().isdigit()
                    else (raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None)
                )

                board = board_map.get(rid)
                if board is None:
                    topic = job.spec.topic if job.spec is not None else ""
                    board = LiveStatusBoard(
                        job_id=rid,
                        task_id=rid,
                        kind="research",
                        title=sanitize_status_fragment(topic, max_len=72),
                    )
                    board_map[rid] = board

                last_seq = seq_map.get(rid, 0)
                try:
                    events = research_store.list_events(rid, since_seq=last_seq, limit=50)
                except Exception:
                    events = []

                had_new_events = False
                for ev in events:
                    ev_seq = int(ev.get("seq") or 0)
                    if ev_seq > last_seq:
                        last_seq = ev_seq
                    board.record(progress_event_from_research_event(ev))
                    had_new_events = True
                seq_map[rid] = last_seq

                if status in _RESEARCH_ACTIVE_STATUSES:
                    if status_mid is None:
                        allowed, _wait = limiter.try_acquire_edit(chat_id)
                        if allowed:
                            try:
                                res = call_telegram_api(
                                    _api,
                                    token,
                                    "sendMessage",
                                    chat_id=chat_id,
                                    text=board.render(),
                                    _http_timeout=4,
                                )
                                new_mid = _LiveTelegramTurn._message_id(res)
                                if new_mid is not None:
                                    status_mid = new_mid
                                    research_store.update_progress(rid, status_message_id=str(new_mid))
                                    mirrored += 1
                            except TelegramApiError as exc:
                                if exc.status_code == 429 and exc.retry_after:
                                    limiter.record_retry_after(chat_id, exc.retry_after)
                            except Exception as exc:
                                log.debug("Research status send skipped for %s (%s)", rid, type(exc).__name__)
                    elif had_new_events:
                        allowed, _wait = limiter.try_acquire_edit(chat_id)
                        if allowed:
                            try:
                                call_telegram_api(
                                    _api,
                                    token,
                                    "editMessageText",
                                    chat_id=chat_id,
                                    message_id=status_mid,
                                    text=board.render(),
                                    _http_timeout=4,
                                )
                                mirrored += 1
                            except TelegramApiError as exc:
                                if exc.status_code == 429 and exc.retry_after:
                                    limiter.record_retry_after(chat_id, exc.retry_after)
                                elif is_missing_message_error(exc.status_code, exc.description):
                                    status_mid = None
                                    try:
                                        research_store.update_progress(rid, status_message_id="")
                                    except Exception as clr_exc:
                                        log.debug("Clear status_message_id failed for %s (%s)", rid, type(clr_exc).__name__)
                            except Exception as exc:
                                log.debug("Research status edit skipped for %s (%s)", rid, type(exc).__name__)
                    continue

                if status not in _RESEARCH_TERMINAL_STATUSES:
                    continue

                if status_mid is not None and (had_new_events or not board.terminal_line):
                    board.mark_finished(
                        ok=status in {"completed", "partial"},
                        cancelled=(status == "cancelled"),
                        error_class=job.error_class,
                    )
                    allowed, _wait = limiter.try_acquire_edit(chat_id, force=True)
                    if allowed:
                        try:
                            call_telegram_api(
                                _api,
                                token,
                                "editMessageText",
                                chat_id=chat_id,
                                message_id=status_mid,
                                text=board.render(),
                                _http_timeout=4,
                            )
                        except TelegramApiError as exc:
                            if exc.status_code == 429 and exc.retry_after:
                                limiter.record_retry_after(chat_id, exc.retry_after)
                            elif is_missing_message_error(exc.status_code, exc.description):
                                status_mid = None
                                try:
                                    research_store.update_progress(rid, status_message_id="")
                                except Exception as clr_exc:
                                    log.debug("Clear status_message_id failed for %s (%s)", rid, type(clr_exc).__name__)
                        except Exception as exc:
                            log.debug("Research terminal status edit skipped for %s (%s)", rid, type(exc).__name__)

                if str(job.delivery_state or "pending") != "pending":
                    board_map.pop(rid, None)
                    seq_map.pop(rid, None)
                    _RESEARCH_DELIVERY_BACKOFF.pop(rid, None)
                    continue

                attempts_done, next_at = _RESEARCH_DELIVERY_BACKOFF.get(rid, (0, 0.0))
                if now < next_at:
                    continue

                brief_payload: dict[str, Any] | None = None
                if status in {"completed", "partial"}:
                    try:
                        loaded = research_store.read_brief(rid)
                        if isinstance(loaded, dict) and loaded.get("ok"):
                            brief_payload = loaded
                    except Exception:
                        brief_payload = None

                reply = _format_research_terminal_reply(job, brief_payload)
                try:
                    _send_reply(token, chat_id, reply, reply_to_message_id=status_mid)
                    research_store.update_progress(rid, delivery_state="delivered")
                    _update_session_research_ids(handler, chat_id, rid)
                    _RESEARCH_DELIVERY_BACKOFF.pop(rid, None)
                    board_map.pop(rid, None)
                    seq_map.pop(rid, None)
                    delivered += 1
                except Exception as exc:
                    next_attempts = attempts_done + 1
                    if next_attempts >= 8:
                        try:
                            research_store.update_progress(rid, delivery_state="failed")
                        except Exception as upd_exc:
                            log.warning("Failed marking research %s failed (%s)", rid, type(upd_exc).__name__)
                        _RESEARCH_DELIVERY_BACKOFF.pop(rid, None)
                        board_map.pop(rid, None)
                        seq_map.pop(rid, None)
                    else:
                        delay = min(4.0 * (2 ** (next_attempts - 1)), 300.0)
                        _RESEARCH_DELIVERY_BACKOFF[rid] = (next_attempts, now + delay)
                    print(
                        f"Research {rid} delivery deferred ({type(exc).__name__})",
                        file=sys.stderr,
                    )

        return {"mirrored": mirrored, "delivered": delivered}
    finally:
        if created_rstore and callable(getattr(research_store, "close", None)):
            try:
                research_store.close()
            except Exception as exc:
                log.debug("ResearchStore close skipped (%s)", type(exc).__name__)


def _control_reply(
    token: str, handler: BotHandler, store: TelegramJobStore, control: dict
) -> None:
    chat_id = str(control.get("chat_id") or "")
    update_id = int(control.get("update_id") or 0)
    action = str(control.get("action") or "").lower()
    args = str(control.get("args") or "").strip()
    data_dir = _resolve_store_data_dir(store)
    denied = _authorized_control(handler, chat_id)
    if denied:
        reply = denied
    elif action == "status":
        active_list = _active_jobs_for_chat(store, chat_id)
        jobs = store.conversation_jobs(chat_id)
        queued_count = sum(1 for item in jobs if item.get("state") == "queued")
        if active_list:
            lines = [f"Pågående jobb ({len(active_list)}):"]
            now_wall = time.time()
            for item in active_list:
                jid = str(item.get("job_id") or "")
                item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                human_title = _resolve_job_display_title(item_payload, store, chat_id)
                started_ts = item.get("started_at") or item.get("created_at")
                elapsed_str = ""
                if isinstance(started_ts, (int, float)) and started_ts > 0:
                    elapsed_str = format_elapsed(max(0.0, now_wall - float(started_ts)))
                with _ACTIVE_LIVE_BOARDS_LOCK:
                    live_board = _ACTIVE_LIVE_BOARDS.get(jid)
                if live_board is not None:
                    phase = live_board.compact_phase_summary()
                else:
                    events = store.events(jid, limit=3)
                    phase = events[-1]["summary"] if events else "Arbetet pågår"
                kind_str = str(item.get("kind") or "read_turn")
                label_bits = [bit for bit in (human_title or kind_str, elapsed_str) if bit]
                lines.append(f"• #{jid[:8]} ({' · '.join(label_bits)}): {phase}")
            if queued_count:
                lines.append(f"Köade jobb: {queued_count}")
            reply = BotReply(text="\n".join(lines))
        elif jobs:
            blocked = next((item for item in jobs if item["state"] == "needs_reconciliation"), None)
            if blocked:
                reply = BotReply(
                    text=(
                        f"Jobb {blocked['job_id'][:8]} behöver stämmas av efter omstart. "
                        "Systemet kör inte om den godkända åtgärden automatiskt."
                    )
                )
            else:
                reply = BotReply(text=f"{len(jobs)} jobb väntar i kön. Skriv /jobs för detaljer.")
        else:
            reply = as_reply(handler.handle(chat_id, "/status"))
    elif action == "jobs":
        jobs = store.conversation_jobs(chat_id)
        research_jobs: list[dict[str, Any]] = []
        try:
            actor_name = handler._resolve_actor(chat_id)
            research_jobs = research_jobs_summary_for_peer(
                "telegram",
                chat_id,
                actor_name,
                data_dir=data_dir,
                active_only=True,
                limit=10,
            )
        except Exception:
            research_jobs = []
        if not jobs and not research_jobs:
            reply = BotReply(text="Inga aktiva eller väntande jobb i den här chatten.")
        else:
            lines = ["Jobb i den här chatten:"]
            for item in jobs:
                lines.append(f"{item['job_id'][:8]} · {item['kind']} · {item['state']}")
            for ritem in research_jobs:
                topic_bit = f" · {ritem['topic']}" if ritem.get("topic") else ""
                lines.append(
                    f"{ritem['research_id']} · research · {ritem['status']}{topic_bit}"
                )
            reply = BotReply(text="\n".join(lines))
    elif action in {"stop", "cancel"}:
        if args and _RESEARCH_ID_PREFIX_RE.fullmatch(args):
            from ecom_ops.rbac import AccessDenied
            from ecom_ops.research import get_research_service

            try:
                actor_name = handler._resolve_actor(chat_id)
                res_id, match_state = _resolve_research_id_for_peer(
                    args, chat_id=chat_id, actor=actor_name, data_dir=data_dir
                )
                if match_state == "ambiguous":
                    reply = BotReply(text="Flera research-jobb matchar id:t. Ange ett längre id.")
                elif res_id is None:
                    reply = BotReply(text="Inget research-jobb med det id:t hittades.")
                else:
                    outcome = get_research_service(data_dir).cancel_research(
                        res_id, actor=actor_name
                    )
                    res_code = str(outcome.get("result") or "not_found")
                    res_messages = {
                        "cancelled": f"Research-jobbet {res_id} avbröts innan det startade.",
                        "cancel_requested": (
                            f"Avbrytning begärd för research {res_id}. "
                            "Jobbet stannar vid nästa säkra kontrollpunkt."
                        ),
                        "already_terminal": f"Research-jobbet {res_id} är redan avslutat.",
                        "not_found": "Inget research-jobb med det id:t hittades.",
                    }
                    reply = BotReply(
                        text=res_messages.get(res_code, "Avbrytning kunde inte registreras.")
                    )
            except AccessDenied:
                reply = BotReply(text="Du saknar behörighet att avbryta det research-jobbet.")
            except Exception:
                reply = BotReply(text="Kunde inte avbryta research-jobbet.")
        else:
            result = store.request_cancel(chat_id, args or None)
            messages = {
                "requested": "Avbrytning begärd. Jobbet stannar vid nästa säkra kontrollpunkt.",
                "too_late": "Åtgärden har redan startat och kan inte avbrytas säkert. Jag rapporterar utfallet.",
                "cancelled_queued": "Jobbet avbröts innan det startade.",
                "not_running": "Det jobbet körs inte längre.",
                "not_found": "Inget körande eller väntande jobb hittades.",
                "ambiguous": "Flera jobb matchar id:t. Ange ett längre jobb-id.",
            }
            if result == "ambiguous_running":
                active_list = _active_jobs_for_chat(store, chat_id)
                lines = ["Flera jobb kör samtidigt. Ange vilket du vill avbryta:"]
                for item in active_list:
                    jid = str(item.get("job_id") or "")
                    lines.append(f"• /cancel {jid[:8]} ({item.get('kind', 'read_turn')})")
                reply = BotReply(text="\n".join(lines))
            elif result == "not_found" and not args:
                conv_has_flow = False
                if action == "stop":
                    try:
                        conv_state = handler.store.get(chat_id)
                        conv_has_flow = isinstance(conv_state, dict) and bool(conv_state.get("flow"))
                    except Exception:
                        conv_has_flow = False
                if conv_has_flow:
                    reply = as_reply(handler.handle(chat_id, "/stop"))
                else:
                    active_research: list[dict[str, Any]] = []
                    try:
                        actor_name = handler._resolve_actor(chat_id)
                        active_research = research_jobs_summary_for_peer(
                            "telegram",
                            chat_id,
                            actor_name,
                            data_dir=data_dir,
                            active_only=True,
                            limit=5,
                        )
                    except Exception:
                        active_research = []
                    if len(active_research) == 1:
                        from ecom_ops.research import get_research_service

                        rid = active_research[0]["research_id"]
                        try:
                            outcome = get_research_service(data_dir).cancel_research(
                                rid, actor=actor_name
                            )
                            res_code = str(outcome.get("result") or "not_found")
                            if res_code == "cancelled":
                                reply = BotReply(text=f"Research-jobbet {rid} avbröts innan det startade.")
                            else:
                                reply = BotReply(
                                    text=f"Avbrytning begärd för research {rid}. Jobbet stannar vid nästa säkra kontrollpunkt."
                                )
                        except Exception:
                            reply = BotReply(text="Kunde inte avbryta research-jobbet.")
                    elif len(active_research) > 1:
                        lines = ["Flera research-jobb kör samtidigt. Ange vilket du vill avbryta:"]
                        for ritem in active_research:
                            lines.append(f"• /cancel {ritem['research_id']}")
                        reply = BotReply(text="\n".join(lines))
                    else:
                        reply = as_reply(handler.handle(chat_id, "/stop"))
            else:
                reply = BotReply(text=messages.get(result, "Avbrytning kunde inte registreras."))
    elif action == "steer":
        parts = args.split(None, 1)
        if not parts or not _RESEARCH_ID_PREFIX_RE.fullmatch(parts[0]):
            reply = BotReply(
                text="Använd /steer <jobb-id|res-id> <instruktion> för att styra ett jobb."
            )
        elif len(parts) < 2 or not parts[1].strip():
            reply = BotReply(
                text="Ange en styrinstruktion efter jobb-id, t.ex. /steer res-... fokusera på Norge."
            )
        else:
            from ecom_ops.rbac import AccessDenied
            from ecom_ops.research import get_research_service
            from ecom_ops.research.models import SearchPolicyError

            try:
                actor_name = handler._resolve_actor(chat_id)
                res_id, match_state = _resolve_research_id_for_peer(
                    parts[0], chat_id=chat_id, actor=actor_name, data_dir=data_dir
                )
                if match_state == "ambiguous":
                    reply = BotReply(text="Flera research-jobb matchar id:t. Ange ett längre id.")
                elif res_id is None:
                    reply = BotReply(text="Inget research-jobb med det id:t hittades.")
                else:
                    svc = get_research_service(data_dir)
                    job = svc.store.get_job(res_id, actor=actor_name)
                    if job is None:
                        reply = BotReply(text="Inget research-jobb med det id:t hittades.")
                    elif job.status in _RESEARCH_TERMINAL_STATUSES:
                        reply = BotReply(text=f"Research-jobbet {res_id} är redan avslutat.")
                    elif count_research_steers(data_dir, res_id) >= MAX_STEERS_PER_JOB:
                        reply = BotReply(
                            text=f"Max antal styrningar ({MAX_STEERS_PER_JOB}) är redan använt för research {res_id}."
                        )
                    else:
                        svc.steer_research(res_id, parts[1].strip(), actor=actor_name)
                        reply = BotReply(text=f"↪ Styrning sparad för research {res_id}.")
            except AccessDenied:
                reply = BotReply(text="Du saknar behörighet att styra det research-jobbet.")
            except SearchPolicyError:
                reply = BotReply(
                    text="Styrningen blockerades av säkerhets- eller PII-policyn."
                )
            except KeyError:
                reply = BotReply(text="Inget research-jobb med det id:t hittades.")
            except Exception:
                reply = BotReply(text="Kunde inte spara styrningen för research-jobbet.")
    elif action == "reconcile":
        from ecom_ops.rbac import Permission, resolve_actor

        try:
            actor_name = handler._resolve_actor(chat_id)
            actor = resolve_actor(actor_name)
        except Exception:
            actor = None
            actor_name = ""
        if not actor or not actor.has(Permission.ADMIN):
            reply = BotReply(text="Endast Oscar kan stämma av ett osäkert åtgärdsjobb.")
        else:
            parts = args.split()
            if len(parts) != 2 or parts[1].lower() not in {"done", "not_applied"}:
                reply = BotReply(
                    text="Använd /reconcile <job-id> done|not_applied efter att du kontrollerat utfallet."
                )
            else:
                result = store.resolve_reconciliation(
                    chat_id,
                    parts[0],
                    outcome=parts[1].lower(),
                    actor=actor_name,
                    allow_any_chat=True,
                )
                replies = {
                    "resolved": "Jobbet är avstämt. Ingen åtgärd kördes igen.",
                    "not_found": "Hittade inget väntande avstämningsjobb med det id:t.",
                    "invalid": "Ogiltigt jobb-id eller utfall.",
                }
                reply = BotReply(text=replies[result])
    else:
        reply = BotReply(text="Okänt kontrollkommando.")
    try:
        _send_reply(token, chat_id, reply)
        store.mark_control_handled(update_id)
    except Exception as exc:
        print(f"Telegram control delivery deferred ({type(exc).__name__})", file=sys.stderr)


def _service_pending_controls(token: str, handler: BotHandler, store: TelegramJobStore) -> None:
    for control in store.pending_controls():
        _control_reply(token, handler, store, control)


def _delivery_worker(
    token: str,
    store: TelegramJobStore,
    stopped: threading.Event,
    *,
    handler: Any | None = None,
) -> None:
    session_fn = getattr(store, "daemon_read_session", None)
    data_dir = _resolve_store_data_dir(store)
    research_db = data_dir / "research_jobs.sqlite3"
    research_store: Any | None = None
    with ExitStack() as stack:
        if callable(session_fn):
            stack.enter_context(session_fn())
        while not stopped.is_set():
            for item in store.pending_reconciliation():
                try:
                    _send_reply(
                        token,
                        item["chat_id"],
                        BotReply(
                            text=(
                                f"Godkänt jobb {item['job_id'][:8]} kan ha hunnit ändra ett externt system "
                                "före omstart. Det körs inte om automatiskt; kontrollera utfallet manuellt. "
                                f"Oscar kan stämma av med /reconcile {item['job_id'][:8]} done|not_applied."
                            )
                        ),
                    )
                    store.mark_reconciliation_notified(item["job_id"])
                except Exception as exc:
                    _record_poller_error("telegram_delivery", exc, label="reconciliation_notify")
            for job in store.undelivered_results(limit=5):
                try:
                    _deliver_job_result(token, store, job)
                except Exception as exc:
                    _record_poller_error("telegram_delivery", exc, label="deliver_job_result")
            if handler is not None and research_db.is_file():
                try:
                    if research_store is None:
                        from ecom_ops.research.store import ResearchStore

                        research_store = ResearchStore(
                            path=research_db,
                            artifacts_dir=data_dir / "research_artifacts",
                        )
                        if callable(getattr(research_store, "close", None)):
                            stack.callback(research_store.close)
                        r_session_fn = getattr(research_store, "daemon_read_session", None)
                        if callable(r_session_fn):
                            stack.enter_context(r_session_fn())
                    _sync_research_updates(
                        token, handler, store, research_store=research_store
                    )
                except Exception as exc:
                    _record_poller_error("telegram_delivery", exc, label="sync_research")
            stopped.wait(2)


_LEASE_HEARTBEAT_INTERVAL_S = 25.0
_OPS_GC_INTERVAL_S = 1800.0


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_poll_error(label: str, exc: BaseException) -> str:
    """Format a timestamped, token-safe error line (never includes tokens, URLs, or raw bodies)."""
    details = [type(exc).__name__]
    if isinstance(exc, TelegramApiError):
        details.append(f"status={exc.status_code}")
        if exc.method:
            details.append(f"method={exc.method}")
        if exc.retry_after is not None:
            details.append(f"retry_after={exc.retry_after:g}")
    return f"{_utc_now_iso()} {label} ({' '.join(details)})"


def _record_poller_error(source: str, exc: BaseException, *, label: str = "") -> None:
    """Record a sanitized poller/worker error in ``runtime_errors.jsonl`` (never raises)."""
    try:
        from ecom_ops.runtime_health import record_runtime_error

        parts: list[str] = []
        if label:
            parts.append(label)
        status_code: int | None = None
        if isinstance(exc, TelegramApiError):
            status_code = exc.status_code
            if exc.method:
                parts.append(f"method={exc.method}")
            if exc.retry_after is not None:
                parts.append(f"retry_after={exc.retry_after:g}")
        record_runtime_error(
            source,
            type(exc).__name__,
            detail=" ".join(parts),
            status_code=status_code,
        )
    except Exception:
        pass


def _maybe_run_periodic_gc(
    last_gc_at: float,
    *,
    now: float | None = None,
    interval_seconds: float | None = None,
) -> float:
    """Run ``run_ops_gc(dry_run=False)`` if ``interval_seconds`` has elapsed since ``last_gc_at``."""
    now_val = time.monotonic() if now is None else float(now)
    interval = _OPS_GC_INTERVAL_S if interval_seconds is None else max(1.0, float(interval_seconds))
    if (now_val - float(last_gc_at)) < interval:
        return last_gc_at
    try:
        from ecom_ops.ops_gc import run_ops_gc

        res = run_ops_gc(dry_run=False)
        errs = res.get("errors") or []
        if errs:
            try:
                from ecom_ops.runtime_health import record_runtime_error

                record_runtime_error(
                    "ops_gc",
                    "PartialGcError",
                    detail=f"errors={len(errs)}",
                )
            except Exception:
                pass
    except Exception as exc:
        print(_format_poll_error("Periodic ops GC error", exc), file=sys.stderr)
        _record_poller_error("ops_gc", exc, label="periodic_gc")
    return now_val


def _run_poller_maintenance(
    store: TelegramJobStore,
    lease_lost: threading.Event,
    *,
    lease_seconds: int = JOB_LEASE_SECONDS,
    run_cleanup: bool = True,
) -> bool:
    """Renew poller + active worker leases; optionally recover expired jobs and purge."""
    if not store.renew_poller_lease():
        lease_lost.set()
        print(
            f"{_utc_now_iso()} Telegram poller lease lost; stopping intake.",
            file=sys.stderr,
        )
        try:
            from ecom_ops.runtime_health import record_runtime_error

            record_runtime_error("telegram_poller", "LeaseLost", detail="poller_lease_lost")
        except Exception:
            pass
        return False
    store.renew_leases(lease_seconds=lease_seconds)
    if run_cleanup:
        store.recover_expired_jobs()
        store.purge()
        try:
            cleanup_old_inbox_media()
        except Exception as exc:
            log.debug("cleanup_old_inbox_media skipped (%s)", type(exc).__name__)
    return True


def _lease_heartbeat_loop(
    store: TelegramJobStore,
    stopped: threading.Event,
    lease_lost: threading.Event,
    *,
    interval_seconds: float | None = None,
    lease_seconds: int = JOB_LEASE_SECONDS,
    started_at: str | None = None,
) -> None:
    """Keep poller and active worker leases fresh even while getUpdates blocks or fails."""
    from ecom_ops.ops_status import write_service_release_marker

    wait_s = max(
        0.05,
        float(
            interval_seconds
            if interval_seconds is not None
            else _LEASE_HEARTBEAT_INTERVAL_S
        ),
    )
    while not stopped.wait(wait_s):
        try:
            ok = _run_poller_maintenance(
                store,
                lease_lost,
                lease_seconds=lease_seconds,
                run_cleanup=False,
            )
            if not ok:
                stopped.set()
                return
            try:
                write_service_release_marker("azom-bot", started_at=started_at)
            except Exception as hb_exc:
                log.debug(
                    "Could not refresh azom-bot release marker: %s",
                    type(hb_exc).__name__,
                )
        except Exception as exc:
            print(_format_poll_error("Telegram lease heartbeat error", exc), file=sys.stderr)
            _record_poller_error("telegram_poller", exc, label="lease_heartbeat")


def _callback_dedup_kind(data: str) -> str:
    """Return a zero-PII coarse category for callback dedup telemetry."""
    low = str(data or "").strip().lower()
    if low.startswith("clarify:"):
        return "clarify"
    if low.startswith("qr:"):
        return "quick_reply"
    if low.startswith("wpreview:"):
        return "wpreview"
    if low.startswith("wpfile:"):
        return "wpfile"
    if low.startswith("proposal:"):
        return "proposal"
    if low.startswith(("cases:", "order:", "product:", "action:", "escalate:")):
        return "action"
    return "callback"


def _handle_accepted_update_feedback(
    token: str,
    handler: BotHandler,
    store: TelegramJobStore,
    update: dict[str, Any],
    accepted: dict[str, Any],
) -> None:
    """Deliver immediate Telegram UX feedback for an accepted/deduped update."""
    disposition = str(accepted.get("disposition") or "")
    callback = update.get("callback_query") or {}
    callback_id = callback.get("id")
    cb_data = str(
        accepted.get("callback_data") or callback.get("data") or ""
    ).strip()
    cb_low = cb_data.lower()
    is_single_use_cb = bool(accepted.get("single_use_callback")) or cb_low.startswith(
        _SINGLE_USE_CB_PREFIXES
    )
    is_duplicate = disposition in {"duplicate_callback", "duplicate_action"}

    if callback_id:
        cb_kwargs: dict[str, Any] = {
            "_http_timeout": 4,
            "callback_query_id": callback_id,
        }
        if is_duplicate:
            cb_kwargs["text"] = "Redan startad — pågår…"
        elif disposition == "queued" and cb_low.startswith(("clarify:go:", "clarify:pick:")):
            cb_kwargs["text"] = "Startar…"
        try:
            _api(token, "answerCallbackQuery", **cb_kwargs)
        except Exception:
            pass

    if is_duplicate:
        try:
            from ecom_ops.telemetry import Telemetry

            tel_path = _resolve_store_data_dir(store) / "telemetry.jsonl"
            Telemetry(path=tel_path).record(
                action="telegram_callback_dedup",
                site="telegram",
                cost_usd=0.0,
                meta={
                    "kind": _callback_dedup_kind(cb_data),
                    "reason": disposition,
                },
            )
        except Exception:
            pass
        return

    if disposition == "queued" and is_single_use_cb:
        cb_msg = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        src_msg_id = accepted.get("source_message_id") or cb_msg.get("message_id")
        cb_chat_id = accepted.get("chat_id") or (cb_msg.get("chat") or {}).get("id")
        if cb_chat_id is not None and src_msg_id is not None:
            try:
                _api(
                    token,
                    "editMessageReplyMarkup",
                    _http_timeout=4,
                    chat_id=cb_chat_id,
                    message_id=src_msg_id,
                    reply_markup={"inline_keyboard": []},
                )
            except Exception:
                pass

    if disposition == "control" and accepted.get("control"):
        _control_reply(token, handler, store, accepted["control"])
    elif disposition == "steer":
        try:
            raw_jid = str(accepted.get("job_id") or "")
            id8 = raw_jid[:16] if raw_jid.startswith("res-") else raw_jid[:8]
            _send_reply(
                token,
                accepted["chat_id"],
                BotReply(
                    text=(
                        f"↪ Styrning köad till pågående uppgift #{id8} "
                        "(nästa säkra kontrollpunkt)."
                    )
                ),
                reply_to_message_id=accepted.get("source_message_id"),
            )
        except Exception:
            pass
    elif disposition == "queued" and accepted.get("parallel") and not is_single_use_cb:
        try:
            id8 = str(accepted.get("job_id") or "")[:8]
            _send_reply(
                token,
                accepted["chat_id"],
                BotReply(
                    text=(
                        f"⚡ Startar ny parallell uppgift #{id8} "
                        "bredvid pågående körning."
                    )
                ),
                reply_to_message_id=accepted.get("source_message_id"),
            )
        except Exception:
            pass
    elif disposition == "overloaded":
        msg = update.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if chat_id is not None:
            _send_reply(
                token,
                chat_id,
                BotReply(
                    text="Jobbkön är full för den här chatten. Försök igen när ett jobb är klart."
                ),
            )


def main() -> int:
    from ecom_ops.ops_status import write_service_release_marker
    from ecom_ops.runtime_env import bootstrap_runtime

    bootstrap_runtime()
    bot_started_at = datetime.now(UTC).isoformat()
    try:
        write_service_release_marker("azom-bot", started_at=bot_started_at)
    except Exception as exc:
        log.warning("Could not write azom-bot release marker: %s", type(exc).__name__)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("TELEGRAM_BOT_TOKEN missing; dry-run exit.")
        return 0

    store = TelegramJobStore()
    if not store.acquire_poller_lease():
        print(f"{_utc_now_iso()} Another Telegram poller owns the database lease.", file=sys.stderr)
        return 2
    try:
        recovered = store.recover_after_restart()
        print(
            "Telegram jobs recovered: "
            f"queued={recovered['queued']} reconciliation={recovered['reconciliation']}",
            flush=True,
        )
        legacy_path = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data")) / "telegram_state.json"
        handler = _call_supported(
            BotHandler,
            store=TelegramConversationStore(store.path, legacy_path=legacy_path),
            proposal_store=store,
        )
        _register_commands(token)
        try:
            worker_count = int(os.environ.get("AZOM_TELEGRAM_WORKERS", "2") or 2)
        except ValueError:
            print("Invalid AZOM_TELEGRAM_WORKERS; using 2", file=sys.stderr)
            worker_count = 2
    except Exception:
        store.release_poller_lease()
        raise
    worker_count = max(1, min(worker_count, 4))
    stopped = threading.Event()
    shutdown_requested = threading.Event()
    lease_lost = threading.Event()
    workers = [
        threading.Thread(target=_worker, args=(token, handler, store, stopped), daemon=True)
        for _ in range(worker_count)
    ]
    for worker in workers:
        worker.start()
    delivery = threading.Thread(
        target=_delivery_worker,
        args=(token, store, stopped),
        kwargs={"handler": handler},
        daemon=True,
    )
    delivery.start()
    heartbeat = threading.Thread(
        target=_lease_heartbeat_loop,
        args=(store, stopped, lease_lost),
        kwargs={"started_at": bot_started_at},
        daemon=True,
    )
    heartbeat.start()
    research_pool: Any = None
    try:
        from ecom_ops.research.worker import ensure_research_worker_started

        research_pool = ensure_research_worker_started(data_dir=store.path.parent)
    except Exception as exc:
        print(f"Research worker start skipped ({type(exc).__name__})", file=sys.stderr)
    print(f"Telegram poller started with {worker_count} background workers", flush=True)
    _service_pending_controls(token, handler, store)
    last_maintenance = 0.0
    last_ops_gc = time.monotonic()

    def request_shutdown(_signum, _frame) -> None:
        shutdown_requested.set()
        stopped.set()
        store.notify_work()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    consecutive_poll_errors = 0
    try:
        while not stopped.is_set():
            try:
                payload = _api(
                    token,
                    "getUpdates",
                    offset=store.update_offset(),
                    timeout=50,
                    _http_timeout=65,
                )
                consecutive_poll_errors = 0
                if stopped.is_set():
                    break
                for update in payload.get("result") or []:
                    if _handle_ephemeral_oauth_update(token, handler, store, update):
                        continue
                    inbound_images, media_handled = _ingest_inbound_media(
                        token, handler, store, update
                    )
                    if media_handled:
                        continue
                    accepted = _call_supported(
                        store.accept_update,
                        update,
                        image_paths=inbound_images or None,
                    )
                    _handle_accepted_update_feedback(token, handler, store, update, accepted)
                _service_pending_controls(token, handler, store)
                _sync_research_updates(token, handler, store)
            except TimeoutError as exc:
                print(_format_poll_error("Telegram poll timeout", exc), file=sys.stderr)
                stopped.wait(0.5)
            except TelegramApiError as exc:
                consecutive_poll_errors += 1
                print(_format_poll_error("Telegram poll API error", exc), file=sys.stderr)
                _record_poller_error("telegram_poller", exc, label="poll_loop")
                if exc.status_code == 429 and exc.retry_after:
                    stopped.wait(min(60.0, float(exc.retry_after) + 0.5))
                elif exc.status_code in {500, 502, 503, 504}:
                    stopped.wait(min(30.0, float(2 ** min(consecutive_poll_errors, 4))))
                else:
                    stopped.wait(min(15.0, float(2 ** min(consecutive_poll_errors, 3))))
            except (urllib.error.URLError, ConnectionError) as exc:
                consecutive_poll_errors += 1
                print(_format_poll_error("Telegram network error", exc), file=sys.stderr)
                _record_poller_error("telegram_poller", exc, label="network_error")
                stopped.wait(min(30.0, float(2 ** min(consecutive_poll_errors, 4))))
            except KeyboardInterrupt:
                shutdown_requested.set()
                print("Telegram bot stopped")
                return 0
            except Exception as exc:
                consecutive_poll_errors += 1
                print(_format_poll_error("Telegram poll loop error", exc), file=sys.stderr)
                _record_poller_error("telegram_poller", exc, label="poll_loop")
                stopped.wait(2)
            finally:
                if not stopped.is_set() and not lease_lost.is_set():
                    now = time.monotonic()
                    if now - last_maintenance >= 30:
                        try:
                            if not _run_poller_maintenance(
                                store,
                                lease_lost,
                                lease_seconds=JOB_LEASE_SECONDS,
                                run_cleanup=True,
                            ):
                                stopped.set()
                            else:
                                last_maintenance = now
                                last_ops_gc = _maybe_run_periodic_gc(last_ops_gc, now=now)
                        except Exception as maint_exc:
                            print(
                                _format_poll_error("Telegram maintenance error", maint_exc),
                                file=sys.stderr,
                            )
                            _record_poller_error("telegram_poller", maint_exc, label="maintenance")
    finally:
        stopped.set()
        store.notify_work()
        if research_pool is not None:
            try:
                research_pool.stop(timeout=2.0)
            except Exception as exc:
                log.debug("research_pool.stop skipped (%s)", type(exc).__name__)
        heartbeat.join(timeout=1.0)
        store.release_poller_lease()
    if lease_lost.is_set():
        return 2
    if shutdown_requested.is_set():
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
