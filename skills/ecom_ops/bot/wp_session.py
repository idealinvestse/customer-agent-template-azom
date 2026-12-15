"""Actor- and channel-scoped WordPress session state helpers for bot handlers.

Centralizes ``wp_ops_context``, ``active_wp_review``, and ``wp_review_hashes``
validation, hash-pinning, and actor/channel-switch cleanup rails.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ecom_ops.model_router.base import MAX_MULTIMODAL_IMAGE_BYTES, detect_image_format
from ecom_ops.wp_ops.agent_tools import context_matches
from ecom_ops.wp_ops.pii import contains_real_pii

log = logging.getLogger(__name__)

FILE_PLAN_ID_RE = re.compile(r"^fe-[a-f0-9]{12}$")
REVIEW_PLAN_ID_RE = re.compile(r"^wr-[a-f0-9]{12}$")
RESEARCH_ID_RE = re.compile(r"^res-[0-9a-f]{12}$")
SITE_ID_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SAFE_TOOL_NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")
SAFE_THEME_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_VALID_STOP_REASONS = frozenset(
    {
        "time_budget",
        "call_budget",
        "wall_budget",
        "incomplete",
        "cancelled",
        "anti_loop",
        "stagnation",
        "model_error",
        "host_check_unavailable",
        "",
    }
)
MAX_PENDING_COMPLETED_TOOLS = 12
MAX_SESSION_THEME_SLUG_LEN = 80
MAX_SESSION_READ_FILES = 12
MAX_SESSION_READ_FILE_LEN = 120
MAX_SESSION_DISCOVERY_NOTES = 8
MAX_SESSION_DISCOVERY_NOTE_LEN = 160
MAX_REVIEW_HASH_CACHE = 24
MAX_REVIEW_RESEARCH_IDS = 10
ACTIVE_WP_REVIEW_TTL_SECONDS = 12 * 60 * 60
PENDING_WP_TASK_TTL_SECONDS = 2 * 60 * 60
ACTION_OUTCOME_TTL_SECONDS = 45 * 60
_SAFE_ACTION_NAME_RE = re.compile(r"^[a-z0-9:_-]{1,48}$")
_SAFE_ERROR_CLASS_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_SAFE_BATCH_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{3,63}$")


def _normalize_unlocked_capabilities(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        clean = item.strip().lower()
        if clean and SAFE_TOOL_NAME_RE.fullmatch(clean) and clean not in out:
            out.append(clean)
        if len(out) >= 12:
            break
    return out


def _normalize_batch_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = raw.strip().lower()
    if clean and _SAFE_BATCH_ID_RE.fullmatch(clean):
        return clean
    return None


def _normalize_completed_tools(tools: Any) -> list[str]:
    if not isinstance(tools, (list, tuple, set)):
        try:
            items = list(tools) if tools is not None else []
        except TypeError:
            return []
    else:
        items = list(tools)
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        norm = item.strip().lower()
        if SAFE_TOOL_NAME_RE.fullmatch(norm) and norm not in out:
            out.append(norm)
    if len(out) > MAX_PENDING_COMPLETED_TOOLS:
        out = out[-MAX_PENDING_COMPLETED_TOOLS:]
    return out


def _normalize_wp_plan_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    if REVIEW_PLAN_ID_RE.fullmatch(norm) or FILE_PLAN_ID_RE.fullmatch(norm):
        return norm
    return None


def _normalize_short_id(raw: Any, *, max_len: int = 24) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    clean = _HTML_TAG_RE.sub("", str(raw)).strip()[:max_len]
    if not clean or "<" in clean or ">" in clean or contains_real_pii(clean):
        return None
    return clean


def _normalize_preview_path(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = raw.strip()[:240]
    if not clean or not clean.startswith("/") or "<" in clean or ">" in clean or contains_real_pii(clean):
        return None
    return clean


def _normalize_focus_selector(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = _HTML_TAG_RE.sub("", raw).strip()[:120]
    if not clean or "<" in clean or ">" in clean or contains_real_pii(clean):
        return None
    return clean


def _normalize_matched_title(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    no_tags = _HTML_TAG_RE.sub(" ", raw)
    clean = " ".join(no_tags.split())[:120]
    if not clean or "<" in clean or ">" in clean or contains_real_pii(clean):
        return None
    return clean


def _normalize_theme_slug(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = raw.strip()
    if (
        not clean
        or len(clean) > MAX_SESSION_THEME_SLUG_LEN
        or ".." in clean
        or not SAFE_THEME_SLUG_RE.fullmatch(clean)
        or "<" in clean
        or ">" in clean
        or contains_real_pii(clean)
    ):
        return None
    return clean


def _normalize_read_files(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        if contains_real_pii(item) or "<" in item or ">" in item or "\x00" in item:
            continue
        clean = item.strip().replace("\\", "/")
        clean = re.sub(r"/+", "/", clean)
        while clean.startswith("./"):
            clean = clean[2:]
        clean = clean.rstrip("/")
        if (
            not clean
            or len(clean) > MAX_SESSION_READ_FILE_LEN
            or clean.startswith("/")
            or ":" in clean
            or ".." in clean
            or any(ord(ch) < 32 for ch in clean)
            or any(seg in {"", ".", ".."} for seg in clean.split("/"))
            or not SAFE_REL_PATH_RE.fullmatch(clean)
            or contains_real_pii(clean)
        ):
            continue
        if clean not in out:
            out.append(clean)
    if len(out) > MAX_SESSION_READ_FILES:
        out = out[-MAX_SESSION_READ_FILES:]
    return out


def _normalize_discovery_notes(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        if contains_real_pii(item):
            continue
        no_tags = _HTML_TAG_RE.sub(" ", item)
        clean = " ".join(no_tags.split())[:MAX_SESSION_DISCOVERY_NOTE_LEN].strip()
        if not clean or "<" in clean or ">" in clean or contains_real_pii(clean):
            continue
        if clean not in out:
            out.append(clean)
    if len(out) > MAX_SESSION_DISCOVERY_NOTES:
        out = out[-MAX_SESSION_DISCOVERY_NOTES:]
    return out


def _normalize_stop_reason(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        return None
    clean = raw.strip().lower()
    return clean if clean in _VALID_STOP_REASONS else None


def _valid_ttl_timestamp(raw: Any, ttl_seconds: int) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        updated_at = datetime.fromisoformat(raw)
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        if (datetime.now(UTC) - updated_at).total_seconds() > ttl_seconds:
            return None
    except ValueError:
        return None
    return raw


def _normalize_non_retryable_blocker(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = _HTML_TAG_RE.sub("", raw).strip()[:80]
    if not clean or "<" in clean or ">" in clean or contains_real_pii(clean):
        return None
    return clean


def _normalize_blocker_decision(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping) or raw.get("blocked") is not True:
        return None
    clean: dict[str, Any] = {
        "blocked": True,
        "blocker_kind": str(raw.get("blocker_kind") or "environment_missing").strip()[:48] or "environment_missing",
        "reason_code": str(raw.get("reason_code") or "").strip()[:80],
        "reason_sv": str(raw.get("reason_sv") or "").strip()[:240],
        "step_id": str(raw.get("step_id") or "").strip()[:48],
        "plan_id": _normalize_wp_plan_id(raw.get("plan_id")),
        "site_id": str(raw.get("site_id") or "").strip()[:64],
        "work_sha256": str(raw.get("work_sha256") or "").strip().lower()[:64],
        "environment_fingerprint": str(raw.get("environment_fingerprint") or "").strip().lower()[:64],
        "retryable": bool(raw.get("retryable", False)),
        "next_allowed_action": str(raw.get("next_allowed_action") or "").strip()[:48],
    }
    raw_missing = raw.get("missing_capabilities")
    if isinstance(raw_missing, (list, tuple)):
        clean["missing_capabilities"] = [
            str(m).strip()[:48] for m in raw_missing if isinstance(m, str) and str(m).strip()
        ][:8]
    return clean


def build_pending_wp_task(
    *,
    site_id: str,
    prompt_mode: str = "chat_wp_file",
    needs_sandbox: bool = False,
    last_tool: str = "",
    completed_tools: Sequence[str] = (),
    plan_id: str | None = None,
    product_id: str | int | None = None,
    preview_path: str | None = None,
    focus_selector: str | None = None,
    stop_reason: str | None = None,
    page_preview_required: bool = False,
    draft_plan_id: str | None = None,
    theme_slug: str | None = None,
    read_files: Sequence[str] | None = None,
    discovery_notes: Sequence[str] | None = None,
    non_retryable_blocker: str | None = None,
    blocker_decision: Mapping[str, Any] | None = None,
    unlocked_capabilities: Sequence[str] = (),
    partial_batch_id: str | None = None,
) -> dict[str, Any] | None:
    """Build a bounded ``pending_wp_task`` dict for ``wp_ops_context`` storage."""
    clean_site = str(site_id or "").strip()
    if not clean_site or not SITE_ID_TOKEN_RE.fullmatch(clean_site):
        return None
    clean_mode = str(prompt_mode or "chat_wp_file").strip()[:32] or "chat_wp_file"
    clean_tool = str(last_tool or "").strip()[:64]
    task: dict[str, Any] = {
        "site_id": clean_site,
        "prompt_mode": clean_mode,
        "needs_sandbox": bool(needs_sandbox),
        "last_tool": clean_tool,
        "completed_tools": _normalize_completed_tools(completed_tools),
        "plan_id": _normalize_wp_plan_id(plan_id),
        "product_id": _normalize_short_id(product_id, max_len=24),
        "preview_path": _normalize_preview_path(preview_path),
        "focus_selector": _normalize_focus_selector(focus_selector),
        "stop_reason": _normalize_stop_reason(stop_reason),
        "page_preview_required": page_preview_required,
        "draft_plan_id": _normalize_wp_plan_id(draft_plan_id),
        "theme_slug": _normalize_theme_slug(theme_slug),
        "read_files": _normalize_read_files(read_files),
        "discovery_notes": _normalize_discovery_notes(discovery_notes),
        "unlocked_capabilities": _normalize_unlocked_capabilities(list(unlocked_capabilities)),
        "partial_batch_id": _normalize_batch_id(partial_batch_id),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    clean_blocker = _normalize_non_retryable_blocker(non_retryable_blocker)
    if clean_blocker:
        task["non_retryable_blocker"] = clean_blocker
    clean_bd = _normalize_blocker_decision(blocker_decision)
    if clean_bd is not None:
        task["blocker_decision"] = clean_bd
    return task


def valid_pending_wp_task(
    task: Any,
    *,
    site_id: str | None = None,
) -> dict[str, Any] | None:
    """Validate shape, site match, and 2h TTL of ``wp_ops_context['pending_wp_task']``."""
    if not isinstance(task, dict):
        return None
    t_site = str(task.get("site_id") or "").strip()
    if not t_site or not SITE_ID_TOKEN_RE.fullmatch(t_site):
        return None
    if site_id and t_site != site_id:
        return None
    prompt_mode = str(task.get("prompt_mode") or "").strip()[:32]
    if prompt_mode != "chat_wp_file":
        return None
    updated_raw = _valid_ttl_timestamp(task.get("updated_at"), PENDING_WP_TASK_TTL_SECONDS)
    if updated_raw is None:
        return None
    out: dict[str, Any] = {
        "site_id": t_site,
        "prompt_mode": prompt_mode,
        "needs_sandbox": bool(task.get("needs_sandbox")),
        "last_tool": str(task.get("last_tool") or "").strip()[:64],
        "completed_tools": _normalize_completed_tools(task.get("completed_tools")),
        "plan_id": _normalize_wp_plan_id(task.get("plan_id")),
        "product_id": _normalize_short_id(task.get("product_id"), max_len=24),
        "preview_path": _normalize_preview_path(task.get("preview_path")),
        "focus_selector": _normalize_focus_selector(task.get("focus_selector")),
        "stop_reason": _normalize_stop_reason(task.get("stop_reason")),
        "page_preview_required": task.get("page_preview_required") is True,
        "draft_plan_id": _normalize_wp_plan_id(task.get("draft_plan_id")),
        "theme_slug": _normalize_theme_slug(task.get("theme_slug")),
        "read_files": _normalize_read_files(task.get("read_files")),
        "discovery_notes": _normalize_discovery_notes(task.get("discovery_notes")),
        "unlocked_capabilities": _normalize_unlocked_capabilities(task.get("unlocked_capabilities")),
        "partial_batch_id": _normalize_batch_id(task.get("partial_batch_id")),
        "updated_at": updated_raw,
    }
    clean_blocker = _normalize_non_retryable_blocker(task.get("non_retryable_blocker"))
    if clean_blocker:
        out["non_retryable_blocker"] = clean_blocker
    clean_bd = _normalize_blocker_decision(task.get("blocker_decision"))
    if clean_bd is not None:
        out["blocker_decision"] = clean_bd
    return out


def build_pre_clarify_snapshot(
    *,
    site_id: str,
    product_id: str | int | None = None,
    page_id: str | int | None = None,
    preview_path: str | None = None,
    focus_selector: str | None = None,
    matched_title: str | None = None,
    completed_tools: Sequence[str] = (),
    theme_slug: str | None = None,
    read_files: Sequence[str] | None = None,
    discovery_notes: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """Build a zero-HTML, zero-PII pre-clarify discovery snapshot for ``wp_ops_context``."""
    clean_site = str(site_id or "").strip()
    if not clean_site or not SITE_ID_TOKEN_RE.fullmatch(clean_site):
        return None
    return {
        "site_id": clean_site,
        "product_id": _normalize_short_id(product_id, max_len=24),
        "page_id": _normalize_short_id(page_id, max_len=24),
        "preview_path": _normalize_preview_path(preview_path),
        "focus_selector": _normalize_focus_selector(focus_selector),
        "matched_title": _normalize_matched_title(matched_title),
        "completed_tools": _normalize_completed_tools(completed_tools),
        "theme_slug": _normalize_theme_slug(theme_slug),
        "read_files": _normalize_read_files(read_files),
        "discovery_notes": _normalize_discovery_notes(discovery_notes),
        "updated_at": datetime.now(UTC).isoformat(),
    }


def valid_pre_clarify_snapshot(
    raw: Any,
    *,
    site_id: str | None = None,
) -> dict[str, Any] | None:
    """Validate shape, site match, 2h TTL, and zero-HTML/PII invariants of a pre-clarify snapshot."""
    if not isinstance(raw, dict):
        return None
    s_site = str(raw.get("site_id") or "").strip()
    if not s_site or not SITE_ID_TOKEN_RE.fullmatch(s_site):
        return None
    if site_id and s_site != site_id:
        return None
    updated_raw = _valid_ttl_timestamp(raw.get("updated_at"), PENDING_WP_TASK_TTL_SECONDS)
    if updated_raw is None:
        return None
    return {
        "site_id": s_site,
        "product_id": _normalize_short_id(raw.get("product_id"), max_len=24),
        "page_id": _normalize_short_id(raw.get("page_id"), max_len=24),
        "preview_path": _normalize_preview_path(raw.get("preview_path")),
        "focus_selector": _normalize_focus_selector(raw.get("focus_selector")),
        "matched_title": _normalize_matched_title(raw.get("matched_title")),
        "completed_tools": _normalize_completed_tools(raw.get("completed_tools")),
        "theme_slug": _normalize_theme_slug(raw.get("theme_slug")),
        "read_files": _normalize_read_files(raw.get("read_files")),
        "discovery_notes": _normalize_discovery_notes(raw.get("discovery_notes")),
        "updated_at": updated_raw,
    }


def _normalize_research_ids(*sources: Any, limit: int = MAX_REVIEW_RESEARCH_IDS) -> list[str]:
    out: list[str] = []
    for src in sources:
        if not isinstance(src, (list, tuple)):
            continue
        for item in src:
            if not isinstance(item, str):
                continue
            norm = item.strip().lower()
            if RESEARCH_ID_RE.fullmatch(norm) and norm not in out:
                out.append(norm)
    if len(out) > limit:
        out = out[-limit:]
    return out


def is_allowed_chat_image_path(item: Any) -> str | None:
    """Return resolved path when ``item`` is a valid, safe image under AZOM_DATA_DIR."""
    if not isinstance(item, (str, Path)):
        return None
    raw = str(item).strip()
    if not raw or "\x00" in raw:
        return None
    path = Path(raw)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve()
        env_data_dir = (os.environ.get("AZOM_DATA_DIR") or "").strip()
        data_root = (
            Path(env_data_dir).resolve()
            if env_data_dir
            else Path(".azom-data").resolve()
        )
        in_inbox = resolved.is_relative_to(data_root / "telegram_inbox_media")
        in_messenger_inbox = resolved.is_relative_to(data_root / "messenger_inbox_media")
        in_workspaces = resolved.is_relative_to(data_root / "wp_workspaces")
        is_direct_test_file = bool(env_data_dir) and resolved.parent == data_root
        if not (in_inbox or in_messenger_inbox or in_workspaces or is_direct_test_file):
            return None
        size = resolved.stat().st_size
        if size <= 0 or size > MAX_MULTIMODAL_IMAGE_BYTES:
            return None
        head = resolved.read_bytes()[:16]
    except OSError:
        return None
    if detect_image_format(head) is None:
        return None
    return str(resolved)


def validate_chat_image_paths(
    image_paths: list[str] | tuple[str, ...] | None,
    *,
    limit: int = 4,
) -> list[str]:
    """Keep unique, existing, non-symlink PNG/JPEG/WEBP files within AZOM_DATA_DIR."""
    out: list[str] = []
    seen: set[str] = set()
    for item in image_paths or ():
        resolved = is_allowed_chat_image_path(item)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
    if len(out) > limit:
        out = out[-limit:]
    return out


def _validate_image_paths(paths: Any, *, limit: int) -> list[str]:
    return validate_chat_image_paths(paths, limit=limit)


def _normalize_page_draft_meta(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    draft_meta = {
        k: str(raw.get(k) or "").strip()[:80]
        for k in ("slug", "page_type", "preview_kind")
        if str(raw.get(k) or "").strip()
    }
    return draft_meta or None


def valid_active_wp_review(
    review: Any,
    *,
    actor: str,
    channel: str,
    conversation_id: str,
) -> dict[str, Any] | None:
    """Validate ownership, site_id, and TTL of persisted ``session['active_wp_review']``."""
    if not isinstance(review, dict):
        return None
    if (
        review.get("actor_id") != actor
        or review.get("channel") != channel
        or review.get("conversation_id") != conversation_id[:120]
    ):
        return None
    site_id = str(review.get("site_id") or "").strip()
    if not site_id or not SITE_ID_TOKEN_RE.fullmatch(site_id):
        return None
    updated_raw = review.get("updated_at")
    if not isinstance(updated_raw, str) or not updated_raw.strip():
        return None
    try:
        updated_at = datetime.fromisoformat(updated_raw)
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        if (datetime.now(UTC) - updated_at).total_seconds() > ACTIVE_WP_REVIEW_TTL_SECONDS:
            return None
    except ValueError:
        return None
    plan_ids = [
        str(pid).strip().lower()
        for pid in (review.get("plan_ids") or ())
        if isinstance(pid, str) and REVIEW_PLAN_ID_RE.fullmatch(pid.strip().lower())
    ]
    latest = str(review.get("latest_plan_id") or "").strip().lower()
    if latest and not REVIEW_PLAN_ID_RE.fullmatch(latest):
        latest = ""
    if not latest and plan_ids:
        latest = plan_ids[-1]
    if latest and latest not in plan_ids:
        plan_ids.append(latest)
    preview_path = str(review.get("preview_path") or "").strip()
    product_id = str(review.get("product_id") or "").strip()
    page_draft = _normalize_page_draft_meta(review.get("page_draft"))
    if not (latest or preview_path or product_id or page_draft):
        return None
    out: dict[str, Any] = {
        "actor_id": actor,
        "channel": channel,
        "conversation_id": conversation_id[:120],
        "site_id": site_id,
        "plan_ids": plan_ids[-6:],
        "latest_plan_id": latest,
        "variant_group": str(review.get("variant_group") or "").strip()[:80],
        "product_id": product_id[:24],
        "preview_path": preview_path[:300],
        "focus_selector": str(review.get("focus_selector") or "").strip()[:160],
        "theme_slug": str(review.get("theme_slug") or "").strip()[:80],
        "changed_files": [
            str(p).strip()[:160]
            for p in (review.get("changed_files") or ())
            if isinstance(p, str) and str(p).strip()
        ][:12],
        "research_ids": _normalize_research_ids(review.get("research_ids")),
        "last_image_paths": _validate_image_paths(review.get("last_image_paths"), limit=2),
        "preview_images": _validate_image_paths(review.get("preview_images"), limit=4),
        "updated_at": updated_raw,
    }
    if page_draft is not None:
        out["page_draft"] = page_draft
    scratchpad = valid_task_scratchpad(review.get("task_scratchpad"), site_id=site_id)
    if scratchpad is not None:
        out["task_scratchpad"] = scratchpad
    return out


def merge_active_wp_review(
    prior: dict[str, Any] | None,
    *,
    actor: str,
    channel: str,
    conversation_id: str,
    site_id: str | None = None,
    meta: dict[str, Any] | None = None,
    review_plan_id: str | None = None,
    inbound_images: list[str] | tuple[str, ...] = (),
    preview_attachments: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Merge new WP loop / review metadata into ``active_wp_review``."""
    base = dict(prior) if isinstance(prior, dict) else {}
    m = meta if isinstance(meta, dict) else {}
    resolved_site = str(m.get("site_id") or site_id or base.get("site_id") or "").strip()
    if not resolved_site or not SITE_ID_TOKEN_RE.fullmatch(resolved_site):
        return prior

    plan_ids: list[str] = []
    for cand in (
        *(base.get("plan_ids") or ()),
        *(m.get("plan_ids") or ()),
        m.get("latest_plan_id"),
        review_plan_id,
    ):
        if isinstance(cand, str):
            norm = cand.strip().lower()
            if REVIEW_PLAN_ID_RE.fullmatch(norm) and norm not in plan_ids:
                plan_ids.append(norm)
    latest = str(
        m.get("latest_plan_id") or review_plan_id or base.get("latest_plan_id") or ""
    ).strip().lower()
    if not REVIEW_PLAN_ID_RE.fullmatch(latest):
        latest = plan_ids[-1] if plan_ids else ""

    preview_path = str(m.get("preview_path") or base.get("preview_path") or "").strip()[:300]
    product_id = str(m.get("product_id") or base.get("product_id") or "").strip()[:24]
    page_draft = _normalize_page_draft_meta(
        m.get("page_draft") if isinstance(m.get("page_draft"), dict) else base.get("page_draft")
    )
    if not (latest or preview_path or product_id or page_draft):
        return prior

    variant_group = str(m.get("variant_group") or base.get("variant_group") or "").strip()[:80]
    focus_selector = str(m.get("focus_selector") or base.get("focus_selector") or "").strip()[:160]
    base_theme = str(base.get("theme_slug") or "").strip()[:80]
    m_theme = str(m.get("active_theme") or m.get("theme_slug") or "").strip()[:80]
    if (
        str(m.get("theme_relationship") or "").strip().lower() == "no_child"
        and m.get("parent_theme_slug")
    ):
        m_theme = str(m.get("active_theme") or m.get("parent_theme_slug") or "").strip()[:80]
    elif m_theme.endswith("-child") and len(m_theme) > 6:
        parent_cand = m_theme[:-6]
        if base_theme == parent_cand:
            m_theme = base_theme
        elif latest and REVIEW_PLAN_ID_RE.fullmatch(latest):
            try:
                from ecom_ops.wp_ops.review.plans import ReviewPlans

                plan_row = ReviewPlans().get(latest, site_id=resolved_site)
                if isinstance(plan_row, dict) and str(plan_row.get("theme_relationship") or "").lower() == "no_child":
                    m_theme = str(plan_row.get("active_theme") or parent_cand).strip()[:80]
            except Exception as exc:
                log.debug("no_child theme lookup skipped for %s (%s)", latest, type(exc).__name__)
    theme_slug = (m_theme or base_theme)[:80]
    raw_changed = m.get("changed_files") or base.get("changed_files") or ()
    changed_files = [
        str(p).strip()[:160] for p in raw_changed if isinstance(p, str) and str(p).strip()
    ][:12]
    research_ids = _normalize_research_ids(base.get("research_ids"), m.get("research_ids"))
    last_images = (
        _validate_image_paths(inbound_images, limit=2)
        if inbound_images
        else _validate_image_paths(base.get("last_image_paths"), limit=2)
    )
    raw_preview_imgs = m.get("preview_images") or preview_attachments or base.get("preview_images")
    preview_images = _validate_image_paths(raw_preview_imgs, limit=4)

    out: dict[str, Any] = {
        "actor_id": actor,
        "channel": channel,
        "conversation_id": conversation_id[:120],
        "site_id": resolved_site,
        "plan_ids": plan_ids[-6:],
        "latest_plan_id": latest,
        "variant_group": variant_group,
        "product_id": product_id,
        "preview_path": preview_path,
        "focus_selector": focus_selector,
        "theme_slug": theme_slug,
        "changed_files": changed_files,
        "research_ids": research_ids,
        "last_image_paths": last_images,
        "preview_images": preview_images,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    if page_draft is not None:
        out["page_draft"] = page_draft
    return out


def pick_followup_images(review: dict[str, Any] | None) -> list[str]:
    """Select up to 2 valid PNGs (latest compare/focus/change/preview + original screenshot)."""
    if not isinstance(review, dict):
        return []
    preview_pool = _validate_image_paths(review.get("preview_images"), limit=4)
    chosen_preview = ""
    for suffix in ("compare-desktop.png", "focus-desktop.png", "change-desktop.png", "preview-desktop.png"):
        hit = next((p for p in preview_pool if Path(p).name == suffix), "")
        if hit:
            chosen_preview = hit
            break
    if not chosen_preview and preview_pool:
        chosen_preview = preview_pool[0]
    inbound_pool = _validate_image_paths(review.get("last_image_paths"), limit=2)
    chosen_inbound = inbound_pool[-1] if inbound_pool else ""
    out: list[str] = []
    for candidate in (chosen_preview, chosen_inbound):
        if candidate and candidate not in out:
            out.append(candidate)
    return out[:2]


def with_review_hashes(
    session: dict[str, Any],
    *,
    actor: str,
    plan: dict[str, Any],
) -> dict[str, Any]:
    plan_id = str(plan.get("plan_id") or "")
    site_id = str(plan.get("site_id") or "")
    base_sha = str(plan.get("base_sha256") or "")
    work_sha = str(plan.get("work_sha256") or "")
    if not (REVIEW_PLAN_ID_RE.fullmatch(plan_id) and site_id and base_sha and work_sha):
        return session
    existing = dict(session.get("wp_review_hashes") or {})
    existing.pop(plan_id, None)
    existing[plan_id] = {
        "actor": actor,
        "site_id": site_id,
        "base_sha256": base_sha,
        "work_sha256": work_sha,
    }
    while len(existing) > MAX_REVIEW_HASH_CACHE:
        oldest = next(iter(existing))
        existing.pop(oldest, None)
    session["wp_review_hashes"] = existing
    return session


def drop_review_hash(session: dict[str, Any], plan_id: str) -> bool:
    cached = session.get("wp_review_hashes")
    if not isinstance(cached, dict) or plan_id not in cached:
        return False
    updated = dict(cached)
    updated.pop(plan_id, None)
    if updated:
        session["wp_review_hashes"] = updated
    else:
        session.pop("wp_review_hashes", None)
    return True


def prune_review_hashes(
    session: dict[str, Any],
    *,
    actor: str,
) -> tuple[dict[str, Any], bool]:
    """Drop ``wp_review_hashes`` entries belonging to another actor; return ``(kept, changed)``."""
    hashes = session.get("wp_review_hashes")
    if not isinstance(hashes, dict):
        return {}, False
    kept = {
        pid: row
        for pid, row in hashes.items()
        if isinstance(row, dict) and row.get("actor") == actor
    }
    if len(kept) == len(hashes):
        return kept, False
    if kept:
        session["wp_review_hashes"] = kept
    else:
        session.pop("wp_review_hashes", None)
    return kept, True


def _is_valid_pin(row: Any, *, actor: str, site_id: str) -> bool:
    return (
        isinstance(row, dict)
        and row.get("actor") == actor
        and row.get("site_id") == site_id
        and bool(str(row.get("base_sha256") or "").strip())
        and bool(str(row.get("work_sha256") or "").strip())
    )


def resolve_pinned_hashes(
    session: dict[str, Any],
    proposal_store: Any,
    chat_id: str | int,
    *,
    actor: str,
    site_id: str,
    plan_id: str,
) -> tuple[str, str] | None:
    """Resolve actor- and site-matched ``(base_sha256, work_sha256)`` from session or proposal store."""
    cached = (session.get("wp_review_hashes") or {}).get(plan_id)
    if _is_valid_pin(cached, actor=actor, site_id=site_id):
        return str(cached["base_sha256"]), str(cached["work_sha256"])
    if proposal_store is not None and hasattr(proposal_store, "get_pinned_review_hashes"):
        db_pin = proposal_store.get_pinned_review_hashes(chat_id, plan_id)
        if _is_valid_pin(db_pin, actor=actor, site_id=site_id):
            return str(db_pin["base_sha256"]), str(db_pin["work_sha256"])
    return None


def valid_dialog_mode(raw: Any) -> str:
    """Validate and normalize a persisted ``dialog_mode`` token."""
    from ecom_ops.bot.dialog_state import normalize_dialog_mode

    return normalize_dialog_mode(raw)


def valid_task_scratchpad(
    raw: Any,
    *,
    site_id: str | None = None,
) -> dict[str, Any] | None:
    """Validate and re-sanitize a persisted ``TaskScratchpad`` dict."""
    from ecom_ops.bot.dialog_state import validate_task_scratchpad

    return validate_task_scratchpad(raw, site_id=site_id)


def get_session_dialog_mode(session: dict[str, Any] | None) -> str:
    """Read validated ``dialog_mode`` from session or ``wp_ops_context``."""
    if not isinstance(session, dict):
        return "idle"
    if session.get("dialog_mode"):
        return valid_dialog_mode(session.get("dialog_mode"))
    ctx = session.get("wp_ops_context")
    if isinstance(ctx, dict) and ctx.get("dialog_mode"):
        return valid_dialog_mode(ctx.get("dialog_mode"))
    return "idle"


def set_session_dialog_mode(session: dict[str, Any], mode: Any) -> str:
    """Store validated ``dialog_mode`` on session (and ``wp_ops_context`` when present)."""
    clean = valid_dialog_mode(mode)
    session["dialog_mode"] = clean
    ctx = session.get("wp_ops_context")
    if isinstance(ctx, dict):
        ctx["dialog_mode"] = clean
    return clean


def get_session_task_scratchpad(
    session: dict[str, Any] | None,
    *,
    site_id: str | None = None,
) -> dict[str, Any] | None:
    """Read validated ``task_scratchpad`` from session, ``wp_ops_context``, or ``active_wp_review``."""
    if not isinstance(session, dict):
        return None
    candidates: list[Any] = [session.get("task_scratchpad")]
    ctx = session.get("wp_ops_context")
    if isinstance(ctx, dict):
        candidates.append(ctx.get("task_scratchpad"))
    rev = session.get("active_wp_review")
    if isinstance(rev, dict):
        candidates.append(rev.get("task_scratchpad"))
    for cand in candidates:
        valid = valid_task_scratchpad(cand, site_id=site_id)
        if valid is not None:
            return valid
    return None


def set_session_task_scratchpad(
    session: dict[str, Any],
    scratchpad: Any,
    *,
    site_id: str | None = None,
) -> dict[str, Any] | None:
    """Persist validated ``task_scratchpad`` canonically on ``session['task_scratchpad']``."""
    valid = valid_task_scratchpad(scratchpad, site_id=site_id)
    ctx = session.get("wp_ops_context")
    if isinstance(ctx, dict):
        ctx.pop("task_scratchpad", None)
    rev = session.get("active_wp_review")
    if isinstance(rev, dict):
        rev.pop("task_scratchpad", None)
    if valid is None:
        session.pop("task_scratchpad", None)
        return None
    session["task_scratchpad"] = valid
    return valid


def prune_mismatched_wp_session(
    session: dict[str, Any],
    *,
    actor: str,
    channel: str,
    conversation_id: str,
) -> tuple[dict[str, Any], list[str]]:
    """Prune mismatched ``wp_ops_context``, ``active_wp_review``, and ``wp_review_hashes`` in-place.

    Returns ``(session_updates, pop_session_keys)`` ready for atomic store persistence.
    """
    updates: dict[str, Any] = {}
    pop_keys: list[str] = []
    wp_pruned = False

    context = session.get("wp_ops_context")
    if context is not None and not context_matches(
        context,
        actor=actor,
        channel=channel,
        conversation_id=conversation_id,
    ):
        session.pop("wp_ops_context", None)
        pop_keys.append("wp_ops_context")
        wp_pruned = True

    kept, hashes_changed = prune_review_hashes(session, actor=actor)
    if hashes_changed:
        if kept:
            updates["wp_review_hashes"] = kept
        else:
            pop_keys.append("wp_review_hashes")

    active_review = session.get("active_wp_review")
    if (
        active_review is not None
        and valid_active_wp_review(
            active_review,
            actor=actor,
            channel=channel,
            conversation_id=conversation_id,
        )
        is None
    ):
        session.pop("active_wp_review", None)
        pop_keys.append("active_wp_review")
        wp_pruned = True

    if wp_pruned:
        if "dialog_mode" in session:
            session.pop("dialog_mode", None)
            pop_keys.append("dialog_mode")
        if "task_scratchpad" in session:
            session.pop("task_scratchpad", None)
            pop_keys.append("task_scratchpad")

    return updates, pop_keys


def valid_action_outcome(
    raw: Any,
    *,
    site_id: str | None = None,
    ttl_seconds: int = ACTION_OUTCOME_TTL_SECONDS,
) -> dict[str, Any] | None:
    """Validate and return a bounded, zero-PII ``last_action_outcome`` record."""
    if not isinstance(raw, dict):
        return None
    action = str(raw.get("action") or "").strip().lower()
    if not action or not _SAFE_ACTION_NAME_RE.fullmatch(action):
        return None
    raw_site = str(raw.get("site_id") or "").strip().lower()
    if raw_site and not SITE_ID_TOKEN_RE.fullmatch(raw_site):
        raw_site = ""
    if site_id and raw_site and raw_site != str(site_id).strip().lower():
        return None
    raw_pid = str(raw.get("plan_id") or "").strip().lower()
    if raw_pid and not (REVIEW_PLAN_ID_RE.fullmatch(raw_pid) or FILE_PLAN_ID_RE.fullmatch(raw_pid)):
        raw_pid = ""
    err_cls = str(raw.get("error_class") or "").strip()
    if err_cls and not _SAFE_ERROR_CLASS_RE.fullmatch(err_cls):
        err_cls = ""
    msg = _HTML_TAG_RE.sub("", str(raw.get("message") or ""))
    msg = " ".join(msg.split())[:240]
    if msg and contains_real_pii(msg):
        msg = ""
    ts_raw = str(raw.get("timestamp") or "").strip()
    if ts_raw:
        try:
            dt = datetime.fromisoformat(ts_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            if (datetime.now(UTC) - dt).total_seconds() > ttl_seconds:
                return None
        except ValueError:
            return None
    return {
        "action": action,
        "plan_id": raw_pid,
        "site_id": raw_site,
        "batch_id": _normalize_batch_id(raw.get("batch_id")) or "",
        "ok": bool(raw.get("ok")),
        "error_class": err_cls,
        "message": msg,
        "timestamp": ts_raw or datetime.now(UTC).isoformat(),
    }


__all__ = [
    "ACTION_OUTCOME_TTL_SECONDS",
    "ACTIVE_WP_REVIEW_TTL_SECONDS",
    "FILE_PLAN_ID_RE",
    "MAX_REVIEW_HASH_CACHE",
    "PENDING_WP_TASK_TTL_SECONDS",
    "REVIEW_PLAN_ID_RE",
    "SITE_ID_TOKEN_RE",
    "build_pending_wp_task",
    "build_pre_clarify_snapshot",
    "drop_review_hash",
    "get_session_dialog_mode",
    "get_session_task_scratchpad",
    "is_allowed_chat_image_path",
    "merge_active_wp_review",
    "pick_followup_images",
    "prune_mismatched_wp_session",
    "prune_review_hashes",
    "resolve_pinned_hashes",
    "set_session_dialog_mode",
    "set_session_task_scratchpad",
    "valid_action_outcome",
    "valid_active_wp_review",
    "valid_dialog_mode",
    "valid_pending_wp_task",
    "valid_pre_clarify_snapshot",
    "valid_task_scratchpad",
    "validate_chat_image_paths",
    "with_review_hashes",
]
