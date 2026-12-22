"""Pure state, budget, attachment, and review-metadata trackers for WP tool loops."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ecom_ops.wp_ops.tools.progress import stage_plan_id, with_review_notice
from ecom_ops.wp_ops.tools.registry import (
    READ_BUDGET_TOOLS,
    SEARCH_BUDGET_TOOLS,
    WEB_FETCH_BUDGET_TOOLS,
    WEB_SEARCH_BUDGET_TOOLS,
    WORKSPACE_MUTATING_TOOLS,
)
from ecom_ops.wp_ops.tools.types import (
    INTEL_SLUG_RE,
    PRODUCT_ID_RE,
    RECOVERY_ERROR_CLASSES,
    RESEARCH_ID_RE,
    REVIEW_PLAN_RE,
    SITE_ID_RE,
    VARIANT_GROUP_RE,
    WEB_FETCH_MAX_RESULT_BYTES,
    WEB_RESEARCH_GET_MAX_RESULT_BYTES,
    WEB_SEARCH_MAX_RESULT_BYTES,
    ToolLoopResult,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.validation import error_payload

if TYPE_CHECKING:
    from ecom_ops.agent_loop_controller import BudgetExtension, DynamicLoopController

logger = logging.getLogger(__name__)

TOOL_RESULT_BYTE_CAPS: dict[str, int] = {
    "web_search": WEB_SEARCH_MAX_RESULT_BYTES,
    "web_fetch_extract": WEB_FETCH_MAX_RESULT_BYTES,
    "web_research_get": WEB_RESEARCH_GET_MAX_RESULT_BYTES,
}

MAX_STEERS = 3
MAX_MULTI_VARIANT_ATTACHMENTS = 6
PRIMARY_SHOT_ORDER = (
    "compare-desktop.png",
    "focus-desktop.png",
    "change-desktop.png",
    "preview-desktop.png",
    "work-desktop.png",
)


def primary_attachment(paths: list[str]) -> str | None:
    """Return the highest-priority screenshot attachment from a plan's paths."""
    if not paths:
        return None
    for preferred in PRIMARY_SHOT_ORDER:
        for item in paths:
            if item.replace("\\", "/").endswith(f"/{preferred}") or item == preferred:
                return item
    return paths[0]


TURN_IMMUTABLE_READ_TOOLS: frozenset[str] = frozenset(
    {
        "wp_read_theme_plugin_file",
        "wp_theme_overview",
        "wp_plugin_overview",
        "wp_plugin_inventory",
        "wp_list_components",
        "wp_list_component_tree",
        "wp_list_pages",
        "wp_list_products",
        "wp_list_workspaces",
        "wp_code_index",
        "wp_search_component",
        "wp_template_hierarchy",
        "wc_template_overrides_audit",
        "wp_component_context",
        "wp_playbook",
        "wp_site_status",
        "wp_staging_status",
        "wp_bridge_health",
        "wp_vps_health",
        "wp_mu_plugins_and_dropins",
        "wp_list_translations",
        "wp_change_history",
        "wp_plugin_diagnostics",
        "wp_build_sample_data",
        "wp_woo_config",
        "wp_woo_diagnostics",
        "wp_get_product",
        "wp_get_page",
        "wp_fetch_page_html",
        "web_search",
        "web_fetch_extract",
    }
)
WORKSPACE_SCOPED_READ_TOOLS: frozenset[str] = frozenset(
    {
        "wp_workspace_read_file",
        "wp_workspace_list_files",
        "wp_workspace_diff",
        "wp_workspace_status",
        "wp_workspace_static_checks",
        "wp_workspace_run_checks",
        "wp_preview_page",
        "wp_analyze_change_impact",
        "wp_verify_mission_completion",
        "wp_get_pending_reviews",
    }
)
_LOWER_NORM_ARG_KEYS: frozenset[str] = frozenset(
    {"kind", "slug", "theme_slug", "topic", "context", "domain", "scope", "profile", "locale"}
)
_INT_ONLY_ARG_KEYS: frozenset[str] = frozenset(
    {"offset", "limit", "start_line", "end_line", "max_results", "max_chars", "freshness_days", "product_id", "page_id"}
)


def _freeze_cache_value(key: str, value: Any) -> tuple[bool, Any]:
    """Normalize an argument value into a hashable cache component, rejecting bool for int fields."""
    if value is None:
        return True, None
    if key in _INT_ONLY_ARG_KEYS:
        if isinstance(value, bool):
            return False, None
        if isinstance(value, int):
            if key == "offset" and value == 0:
                return True, None
            return True, value
        if isinstance(value, str) and value.strip().isdigit():
            parsed = int(value.strip())
            if key == "offset" and parsed == 0:
                return True, None
            return True, parsed
        return False, None
    if isinstance(value, bool):
        return True, value
    if isinstance(value, (int, float)):
        return True, value
    if isinstance(value, str):
        cleaned = value.strip()
        return True, (cleaned.lower() if key in _LOWER_NORM_ARG_KEYS else cleaned)
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for elem in value:
            ok_elem, norm_elem = _freeze_cache_value(key, elem)
            if not ok_elem:
                return False, None
            items.append(norm_elem)
        return True, tuple(items)
    if isinstance(value, Mapping):
        pairs: list[tuple[str, Any]] = []
        for sub_k in sorted(str(k) for k in value):
            ok_sub, norm_sub = _freeze_cache_value(sub_k, value[sub_k])
            if not ok_sub:
                return False, None
            if norm_sub is not None:
                pairs.append((sub_k, norm_sub))
        return True, tuple(pairs)
    return False, None


def read_cache_key(
    site_id: str | None,
    arguments: dict[str, Any],
) -> tuple[str | int | None, ...] | None:
    """Build a hashable cache key for identical within-turn file reads."""
    raw_offset = arguments.get("offset")
    if isinstance(raw_offset, bool):
        return None
    norm_offset = None if raw_offset == 0 else raw_offset
    raw_site = site_id.strip().lower() if isinstance(site_id, str) and site_id.strip() else site_id
    raw_kind = arguments.get("kind")
    norm_kind = raw_kind.strip().lower() if isinstance(raw_kind, str) else raw_kind
    raw_slug = arguments.get("slug")
    norm_slug = raw_slug.strip().lower() if isinstance(raw_slug, str) else raw_slug
    raw_path = arguments.get("path")
    norm_path = raw_path.strip() if isinstance(raw_path, str) else raw_path
    parts = (
        raw_site,
        norm_kind,
        norm_slug,
        norm_path,
        norm_offset,
        arguments.get("limit"),
        arguments.get("start_line"),
        arguments.get("end_line"),
    )
    if all(
        part is None or (isinstance(part, (str, int)) and not isinstance(part, bool))
        for part in parts
    ):
        return parts
    return None


def web_cache_key(
    name: str,
    arguments: dict[str, Any],
) -> tuple[Any, ...] | None:
    """Build a hashable cache key for identical within-turn web search/fetch calls."""
    if name == "web_search":
        hints = arguments.get("domain_hints")
        if isinstance(hints, list):
            norm_hints: Any = tuple(str(d).strip().lower() for d in hints)
        elif isinstance(hints, str):
            norm_hints = hints.strip().lower()
        elif hints is None:
            norm_hints = None
        else:
            return None
        parts: tuple[Any, ...] = (
            "web_search",
            str(arguments.get("query") or "").strip().lower(),
            arguments.get("profile") or "deep_general",
            arguments.get("locale"),
            arguments.get("freshness_days"),
            arguments.get("max_results", 5),
            norm_hints,
        )
    elif name == "web_fetch_extract":
        parts = (
            "web_fetch_extract",
            str(arguments.get("url") or "").strip(),
            arguments.get("profile") or "deep_general",
            arguments.get("focus_question"),
            arguments.get("max_chars", 5000),
        )
    else:
        return None
    if all(
        part is None or isinstance(part, (str, int, tuple)) and not isinstance(part, bool)
        for part in parts
    ):
        return parts
    return None


def turn_cache_key(
    name: str,
    site_id: str | None,
    arguments: Mapping[str, Any] | None,
    *,
    plan_epochs: Mapping[str, int] | None = None,
    plan_contract_shas: Mapping[str, str] | None = None,
    plan_work_shas: Mapping[str, str] | None = None,
    contract_sha256: str = "",
    work_sha256: str = "",
) -> tuple[Any, ...] | None:
    """Build a canonical turn-level cache key supporting live and workspace-epoch-scoped reads."""
    args = dict(arguments) if isinstance(arguments, Mapping) else {}
    if name in {"web_search", "web_fetch_extract"}:
        w_key = web_cache_key(name, args)
        return (name, None, None, 0, w_key) if w_key is not None else None

    raw_site = args.get("site_id") if isinstance(args.get("site_id"), str) else site_id
    norm_site = raw_site.strip().lower() if isinstance(raw_site, str) and raw_site.strip() else None

    if name == "wp_read_theme_plugin_file":
        r_key = read_cache_key(norm_site, args)
        return (name, norm_site, None, 0, r_key) if r_key is not None else None

    # Status can change via another channel without a workspace edit.
    if name == "wp_workspace_status":
        return None

    if name == "wp_workspace_run_checks" and args.get("force") is True:
        return None

    is_live = name in TURN_IMMUTABLE_READ_TOOLS
    is_workspace = name in WORKSPACE_SCOPED_READ_TOOLS
    plan_id: str | None = None
    # Workspace-scoped reads that also live in the "immutable" set must key on
    # plan_id (epoch/sha), never on site alone — otherwise one plan's cached
    # result leaks into another plan's identical query within the same turn.
    if name in {"wp_search_component", "wp_code_index", "wp_list_component_tree", "wc_template_overrides_audit"}:
        raw_pid_live = args.get("plan_id")
        if isinstance(raw_pid_live, str) and raw_pid_live.strip():
            is_live = False
            is_workspace = True
            plan_id = raw_pid_live.strip()
    if name in {"wp_inspect_element", "wp_preview_page"}:
        raw_pid = args.get("plan_id")
        if isinstance(raw_pid, str) and raw_pid.strip():
            is_workspace = True
            plan_id = raw_pid.strip()
        else:
            is_workspace = False
            is_live = True
    elif is_workspace:
        raw_pid = args.get("plan_id")
        if not isinstance(raw_pid, str) or not raw_pid.strip():
            return None
        plan_id = raw_pid.strip()

    if not (is_live or is_workspace):
        return None

    epoch = int((plan_epochs or {}).get(plan_id, 0)) if plan_id is not None else 0
    c_sha = str(
        contract_sha256 or ((plan_contract_shas or {}).get(plan_id, "") if plan_id is not None else "")
    ).strip().lower()[:16]
    w_sha = str(
        work_sha256 or ((plan_work_shas or {}).get(plan_id, "") if plan_id is not None else "")
    ).strip().lower()[:16]
    norm_items: list[tuple[str, Any]] = []
    for k in sorted(str(key) for key in args):
        if k == "site_id":
            continue
        ok_val, norm_val = _freeze_cache_value(k, args[k])
        if not ok_val:
            return None
        if norm_val is not None:
            norm_items.append((k, norm_val))
    if c_sha or w_sha:
        return (name, norm_site, plan_id, epoch, c_sha, w_sha, tuple(norm_items))
    return (name, norm_site, plan_id, epoch, tuple(norm_items))


_UNTRUSTED_TAG_LINE_RE = re.compile(r"^\s*<<<\s*(?:END_)?UNTRUSTED_[A-Z0-9_]+[^>]*>>>\s*$")
_UNTRUSTED_TAG_ANY_RE = re.compile(r"<<<\s*(?:END_)?UNTRUSTED_[A-Z0-9_]+[^>]*>>>")
_COMPACT_PRESERVE_KEYS: tuple[str, ...] = (
    "ok",
    "status",
    "error_class",
    "site_id",
    "plan_id",
    "variant_group",
    "path",
    "preview_path",
    "preview_url",
    "preview_mode",
    "preview_rendered_changes",
    "visual_health_ok",
    "changed_files",
    "base_sha256",
    "work_sha256",
    "selector",
    "found",
    "selector_matched",
    "suggested_selectors",
    "truncated",
    "next_offset",
    "next_line",
    "hint",
)
_COMPACT_LIST_SUMMARY_KEYS: tuple[str, ...] = (
    "products",
    "pages",
    "files",
    "hits",
    "entries",
    "items",
    "matches",
)
_BULKY_ASSISTANT_ARG_KEYS: frozenset[str] = frozenset(
    {"new_text", "old_text", "content", "html", "css", "preview_shim", "body"}
)
_ASSISTANT_TOOL_TAG_RE = re.compile(r"(?is)(<tool_calls?\b[^>]*>)(.*?)(</tool_calls?>)")
_COMPACTED_IMAGE_PLACEHOLDER = "[komprimerad tidigare skärmdump — redan granskad]"


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate prompt tokens across text and multimodal image messages."""
    total_chars = 0
    image_tokens = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    total_chars += len(str(part))
                    continue
                if part.get("type") == "image_url":
                    image_tokens += 2000
                elif isinstance(part.get("text"), str):
                    total_chars += len(part["text"])
                else:
                    total_chars += len(str(part))
    return int(total_chars / 3.5) + image_tokens


def _compact_list_sample(rows: list[Any], *, max_items: int = 3) -> list[Any]:
    sample: list[Any] = []
    for item in rows[:max_items]:
        if isinstance(item, dict):
            ident = (
                item.get("path")
                or item.get("slug")
                or item.get("id")
                or item.get("name")
                or item.get("selector")
            )
            if ident is not None:
                sample.append(str(ident)[:60])
        elif isinstance(item, (str, int, float)):
            sample.append(str(item)[:60])
    return sample


def _summarize_json_payload(raw_json: str, *, max_chars: int = 750) -> str | None:
    """Build a compact key-preserving JSON summary for older tool results."""
    try:
        obj = json.loads(raw_json)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    summary: dict[str, Any] = {}
    for key in _COMPACT_PRESERVE_KEYS:
        if key not in obj or obj[key] is None:
            continue
        val = obj[key]
        if key == "hint" and isinstance(val, str) and len(val) > 200:
            summary[key] = val[:200] + "…"
        elif key == "changed_files" and isinstance(val, list):
            summary[key] = [
                (str(e.get("path"))[:80] if isinstance(e, dict) and e.get("path") else str(e)[:80])
                for e in val[:10]
            ]
        elif key == "suggested_selectors" and isinstance(val, list):
            summary[key] = [str(s)[:80] for s in val[:5]]
        else:
            summary[key] = val
    for lkey in _COMPACT_LIST_SUMMARY_KEYS:
        val = obj.get(lkey)
        if isinstance(val, list):
            summary[f"{lkey}_count"] = len(val)
            sample = _compact_list_sample(val)
            if sample:
                summary[f"{lkey}_sample"] = sample
    if not summary:
        return None
    encoded = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > max_chars:
        return encoded[:max_chars] + "…"
    return encoded


def _compact_tool_call_obj(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_compact_tool_call_obj(item) for item in obj]
    if not isinstance(obj, dict):
        return obj
    out = dict(obj)
    args = out.get("arguments")
    if isinstance(args, dict):
        new_args: dict[str, Any] = {}
        for k, v in args.items():
            if k in _BULKY_ASSISTANT_ARG_KEYS and isinstance(v, str) and len(v) > 200:
                new_args[k] = f"[omitted {len(v.encode('utf-8'))} bytes]"
            elif k == "changes" and isinstance(v, list):
                compacted_changes: list[Any] = []
                for ch in v[:12]:
                    if isinstance(ch, dict):
                        cdict = dict(ch)
                        for bk in _BULKY_ASSISTANT_ARG_KEYS:
                            if isinstance(cdict.get(bk), str) and len(cdict[bk]) > 200:
                                cdict[bk] = f"[omitted {len(cdict[bk].encode('utf-8'))} bytes]"
                        compacted_changes.append(cdict)
                    else:
                        compacted_changes.append(ch)
                new_args[k] = compacted_changes
            else:
                new_args[k] = v
        out["arguments"] = new_args
    return out


def _compact_assistant_message(content: str) -> str:
    """Compact bulky assistant ``<tool_call>`` payloads while preserving tool names and targets."""
    if "<tool_call" in content.lower():
        changed = False

        def _replace_tag(match: re.Match[str]) -> str:
            nonlocal changed
            open_t, inner, close_t = match.group(1), match.group(2), match.group(3)
            try:
                parsed = json.loads(inner.strip())
            except Exception:
                return match.group(0)
            compacted = _compact_tool_call_obj(parsed)
            encoded = json.dumps(compacted, ensure_ascii=False, separators=(",", ":"))
            if len(encoded) < len(inner):
                changed = True
                return f"{open_t}{encoded}{close_t}"
            return match.group(0)

        rewritten = _ASSISTANT_TOOL_TAG_RE.sub(_replace_tag, content)
        if changed:
            if len(rewritten) > 1200:
                return rewritten[:1200] + "\n...[kortad historik]"
            return rewritten
    return content[:800] + "\n...[kortad historik]"


def _strip_old_multimodal_images(messages: list[dict[str, Any]], *, keep_recent_images: int = 2) -> None:
    """Replace base64 ``image_url`` blocks and stale ``images`` lists in older messages."""
    cutoff = max(1, len(messages) - keep_recent_images)
    for idx in range(1, cutoff):
        msg = messages[idx]
        if not isinstance(msg, dict):
            continue
        if isinstance(msg.get("images"), (list, tuple)) and msg["images"]:
            msg.pop("images", None)
            if isinstance(msg.get("content"), str) and _COMPACTED_IMAGE_PLACEHOLDER not in msg["content"]:
                msg["content"] = f"{msg['content']}\n{_COMPACTED_IMAGE_PLACEHOLDER}".strip()
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        has_image = any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)
        if not has_image:
            continue
        new_parts: list[Any] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                new_parts.append({"type": "text", "text": _COMPACTED_IMAGE_PLACEHOLDER})
            else:
                new_parts.append(part)
        msg["content"] = new_parts


def _compact_text_range(messages: list[dict[str, Any]], cutoff: int) -> None:
    for idx in range(1, cutoff):
        msg = messages[idx]
        if not isinstance(msg, dict):
            continue
        raw_content = msg.get("content")
        if not isinstance(raw_content, str):
            continue
        content = raw_content
        role = msg.get("role")
        if content.startswith("Server tool result for ") and len(content) > 900:
            brace_idx = content.find("{")
            if brace_idx != -1:
                prefix = content[:brace_idx].strip()
                raw_json = content[brace_idx:].strip()
                summarized = _summarize_json_payload(raw_json, max_chars=750)
                if summarized is not None:
                    msg["content"] = f"{prefix} [komprimerad tidigare resultat: {summarized}]"
                else:
                    msg["content"] = f"{prefix} [komprimerad tidigare resultat: {raw_json[:450]}...]"
            else:
                msg["content"] = f"{content[:250].strip()} [komprimerad tidigare resultat: ...]"
        elif content.startswith(("Untrusted file-tool data.", "Untrusted source-file data")) and len(content) > 900:
            if "{" in content:
                head, _, tail = content.partition("{")
                summarized = _summarize_json_payload("{" + tail, max_chars=700)
                if summarized is not None:
                    msg["content"] = f"{head.strip()} [komprimerad tidigare läsning: {summarized}]"
                else:
                    msg["content"] = f"{head.strip()} [komprimerad tidigare läsning: {{{tail[:450]}...]"
            else:
                msg["content"] = f"{content[:200].strip()} [komprimerad tidigare läsning: ...]"
        elif content.startswith("Untrusted tool data for ") and len(content) > 900:
            first_line, _, rest = content.partition("\n")
            lines = [ln for ln in rest.splitlines() if ln.strip()]
            open_tag = lines[0].strip() if lines and _UNTRUSTED_TAG_LINE_RE.match(lines[0]) else ""
            close_tag = (
                lines[-1].strip()
                if len(lines) >= 2 and _UNTRUSTED_TAG_LINE_RE.match(lines[-1])
                else ""
            )
            inner_lines = lines[1:-1] if (open_tag and close_tag) else lines
            cleaned_body = _UNTRUSTED_TAG_ANY_RE.sub("", "\n".join(inner_lines)).strip()
            summarized = _summarize_json_payload(cleaned_body, max_chars=700)
            snippet = summarized if summarized is not None else f"{cleaned_body[:450]}..."
            if open_tag and close_tag:
                msg["content"] = (
                    f"{first_line.strip()}\n"
                    f"{open_tag}\n"
                    f"[komprimerad tidigare data: {snippet}]\n"
                    f"{close_tag}"
                )
            else:
                msg["content"] = f"{first_line.strip()} [komprimerad tidigare data: {snippet}]"
        elif role == "assistant" and len(content) > 1000:
            msg["content"] = _compact_assistant_message(content)


def compact_file_loop_messages(
    messages: list[dict[str, Any]],
    *,
    target_tokens: int = 12_000,
    hard_tokens: int = 16_000,
    keep_recent: int = 4,
    calls: int = 0,
) -> None:
    """Token-aware, artifact-lossless context compaction for bounded tool loops."""
    if len(messages) <= 2:
        return
    _strip_old_multimodal_images(messages, keep_recent_images=2)
    est_tokens = estimate_messages_tokens(messages)
    if est_tokens <= target_tokens and calls < 4 and len(messages) <= 10:
        return
    cutoff = max(1, len(messages) - max(2, keep_recent))
    if cutoff > 1:
        _compact_text_range(messages, cutoff)
    if estimate_messages_tokens(messages) > hard_tokens and len(messages) > 3:
        aggressive_cutoff = max(1, len(messages) - 2)
        if aggressive_cutoff > cutoff:
            _compact_text_range(messages, aggressive_cutoff)


def compact_older_file_messages(messages: list[dict[str, Any]]) -> None:
    """Backward-compatible compaction wrapper preserving legacy prefixes and nonce framing."""
    if len(messages) <= 2:
        return
    _strip_old_multimodal_images(messages, keep_recent_images=2)
    if len(messages) <= 10 and estimate_messages_tokens(messages) <= 12_000:
        return
    compact_file_loop_messages(messages, target_tokens=12_000, hard_tokens=16_000, keep_recent=4, calls=10)


@dataclass(frozen=True)
class LoopPolicy:
    """Immutable per-run base budget limits and hard safety ceilings for a bounded WordPress tool loop."""

    max_calls: int
    max_seconds: float
    max_result_bytes: int
    max_total_bytes: int
    max_reads: int | None = None
    max_searches: int | None = None
    max_web_searches: int | None = None
    max_web_fetches: int | None = None
    max_web_seconds: float | None = None
    min_web_remaining_seconds: float = 0.0
    max_recovery_retries: int = 0
    max_wall_seconds: float | None = None
    step_prefix: str = "wp"
    profile: str = "wp_file"
    override_locks: frozenset[str] = frozenset()
    hard_max_calls: int | None = None
    hard_max_seconds: float | None = None
    hard_max_total_bytes: int | None = None
    hard_max_reads: int | None = None
    hard_max_searches: int | None = None
    hard_max_web_searches: int | None = None
    hard_max_web_fetches: int | None = None
    hard_max_web_seconds: float | None = None
    hard_max_recovery_retries: int | None = None
    hard_max_wall_seconds: float | None = None


_BULKY_LIST_FIELDS = (
    "products",
    "pages",
    "items",
    "matches",
    "entries",
    "hits",
    "files",
    "scenario_results",
    "checks",
    "findings",
    "root_causes",
    "criteria_results",
    "thankyou_hooks",
    "checkout_hooks",
)
_BULKY_TEXT_FIELDS = (
    "html",
    "outer_html",
    "html_excerpt",
    "excerpt",
    "content",
    "unified_diff",
    "rendered_html",
    "diff",
    "stdout",
    "stderr",
    "css",
    "body_html",
    "page_css",
)
_BULKY_ITEM_TEXT_FIELDS = (
    "description",
    "short_description",
    "content",
    "excerpt",
    "html",
    "outer_html",
    "html_excerpt",
    "snippet",
    "line",
    "text",
)


def _encode_json_bytes(data: dict[str, Any]) -> tuple[str, int]:
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return encoded, len(encoded.encode("utf-8"))


def _truncate_text_preserving_untrusted_close(raw_val: str, cap: int) -> str:
    if cap <= 0:
        return ""
    if len(raw_val) <= cap:
        return raw_val
    last_line = raw_val.rstrip().splitlines()[-1].strip() if raw_val.strip() else ""
    if _UNTRUSTED_TAG_LINE_RE.match(last_line) and cap > len(last_line) + 16:
        body_cap = cap - len(last_line) - 2
        return f"{raw_val[:body_cap]}…\n{last_line}"
    return raw_val[:cap] + "…"


_PRESERVED_PAYLOAD_KEYS = frozenset(
    {
        "ok",
        "site_id",
        "plan_id",
        "status",
        "error_class",
        "hint",
        "verdict",
        "php_errors",
        "failed_scenarios",
        "root_cause",
        "missing_capabilities",
        "environment_fingerprint",
        "artifact_path",
    }
)


def _compact_diagnostic_fallback(data: dict[str, Any], max_allowed: int) -> tuple[dict[str, Any], str, int] | None:
    """Return a slim diagnostic payload preserving key verdict/error fields when ``ok=False`` still overflows."""
    if data.get("ok") is not False:
        return None
    slim: dict[str, Any] = {"truncated": True}
    for key in sorted(_PRESERVED_PAYLOAD_KEYS):
        if key not in data or data[key] is None:
            continue
        val = data[key]
        if isinstance(val, str) and len(val) > 240:
            slim[key] = val[:240] + "…"
        elif isinstance(val, list):
            slim[key] = [
                (str(item)[:160] + "…" if isinstance(item, str) and len(item) > 160 else item)
                for item in val[:8]
            ]
        else:
            slim[key] = val
    encoded, size = _encode_json_bytes(slim)
    if size <= max_allowed:
        return slim, encoded, size
    for list_k in ("php_errors", "failed_scenarios", "missing_capabilities"):
        if isinstance(slim.get(list_k), list):
            slim[list_k] = slim[list_k][:2]
    encoded, size = _encode_json_bytes(slim)
    return (slim, encoded, size) if size <= max_allowed else None


def _compact_nested_value(
    val: Any,
    *,
    str_cap: int,
    list_cap: int,
    depth: int = 0,
) -> Any:
    """Recursively bound arbitrarily nested strings and lists so ok=True tool responses fit."""
    if isinstance(val, str):
        return _truncate_text_preserving_untrusted_close(val, str_cap)
    if depth >= 6:
        if isinstance(val, list):
            return val[: min(2, list_cap)]
        if isinstance(val, dict):
            return {
                k: (v if isinstance(v, (bool, int, float)) or v is None else str(v)[:80])
                for k, v in list(val.items())[:8]
            }
        return val
    if isinstance(val, list):
        return [
            _compact_nested_value(item, str_cap=str_cap, list_cap=list_cap, depth=depth + 1)
            for item in val[:list_cap]
        ]
    if isinstance(val, dict):
        return {
            k: _compact_nested_value(v, str_cap=str_cap, list_cap=list_cap, depth=depth + 1)
            for k, v in val.items()
        }
    return val


def _compact_oversized_payload(
    data: dict[str, Any], max_allowed: int
) -> tuple[dict[str, Any], str, int] | None:
    """Compact known bulky list/text fields (with recursive nested fallback) to fit ``max_allowed``."""
    is_ok_true = data.get("ok") is True
    is_ok_false = data.get("ok") is False
    if not (is_ok_true or is_ok_false):
        return None
    present_text = [k for k in _BULKY_TEXT_FIELDS if isinstance(data.get(k), str) and data.get(k)]
    present_lists = [k for k in _BULKY_LIST_FIELDS if isinstance(data.get(k), list) and data.get(k)]
    if present_text or present_lists:
        compacted = dict(data)
        compacted["truncated"] = True
        compacted["truncated_fields"] = sorted({*present_text, *present_lists})

        for cap in (16000, 8000, 4000, 1500, 600, 200, 0):
            if not present_text:
                break
            for field_name in present_text:
                raw_val = str(data.get(field_name) or "")
                compacted[field_name] = _truncate_text_preserving_untrusted_close(raw_val, cap)
            encoded, size = _encode_json_bytes(compacted)
            if size <= max_allowed:
                return compacted, encoded, size

        if present_lists:
            for field_name in present_lists:
                rows = []
                for item in data[field_name]:
                    if isinstance(item, dict):
                        row = dict(item)
                        for tk in _BULKY_ITEM_TEXT_FIELDS:
                            if isinstance(row.get(tk), str) and len(row[tk]) > 160:
                                row[tk] = row[tk][:160] + "…"
                        rows.append(row)
                    else:
                        rows.append(item)
                compacted[field_name] = rows
            encoded, size = _encode_json_bytes(compacted)
            if size <= max_allowed:
                return compacted, encoded, size

            max_len = max(len(compacted[f]) for f in present_lists)
            keep = max_len
            while keep > 0:
                next_keep = max(1, keep // 2) if keep > 1 else 0
                if next_keep == keep:
                    next_keep = 0
                keep = next_keep
                for field_name in present_lists:
                    compacted[field_name] = compacted[field_name][:keep]
                encoded, size = _encode_json_bytes(compacted)
                if size <= max_allowed:
                    return compacted, encoded, size

    # Generic recursive fallback for arbitrarily nested payloads (e.g. wp_inspect_element / Woo dumps).
    # Contract: only nested containers (lists/dicts) may be bounded here. A top-level scalar string in an
    # unknown field is opaque (e.g. a token, a full file or a serialized blob); cutting it would hand the agent
    # a silently corrupted value marked ok=True, so such payloads fail closed with ToolResultTooLarge instead.
    container_keys = [
        k
        for k, v in data.items()
        if k not in _PRESERVED_PAYLOAD_KEYS and isinstance(v, (list, dict)) and v
    ]
    if not container_keys:
        return _compact_diagnostic_fallback(data, max_allowed)
    for str_cap, list_cap in ((2000, 25), (800, 12), (300, 6), (120, 3), (60, 2)):
        candidate: dict[str, Any] = {}
        for k, v in data.items():
            if k in container_keys:
                candidate[k] = _compact_nested_value(v, str_cap=str_cap, list_cap=list_cap, depth=0)
            else:
                candidate[k] = v
        candidate["truncated"] = True
        candidate["truncated_fields"] = sorted(container_keys)
        encoded, size = _encode_json_bytes(candidate)
        if size <= max_allowed:
            return candidate, encoded, size
    return _compact_diagnostic_fallback(data, max_allowed)


@dataclass
class LoopBudget:
    """Mutable call, byte, time, recovery, cost, and steer accounting for one loop run."""

    policy: LoopPolicy
    calls: int = 0
    reads: int = 0
    searches: int = 0
    web_searches: int = 0
    web_fetches: int = 0
    web_seconds: float = 0.0
    recovery_retries: int = 0
    total_attempts: int = 0
    total_bytes: int = 0
    tool_seconds: float = 0.0
    wall_seconds: float = 0.0
    followup_cost: float = 0.0
    steer_count: int = 0
    dynamic: DynamicLoopController | None = None
    on_extension: Callable[[BudgetExtension], None] | None = None

    @property
    def effective_max_calls(self) -> int:
        if self.dynamic is not None:
            return self.dynamic.effective_max_calls
        return self.policy.max_calls

    @property
    def effective_max_reads(self) -> int | None:
        if self.dynamic is not None and self.dynamic.effective_max_reads is not None:
            return self.dynamic.effective_max_reads
        return self.policy.max_reads

    @property
    def effective_max_searches(self) -> int | None:
        if self.dynamic is not None and self.dynamic.effective_max_searches is not None:
            return self.dynamic.effective_max_searches
        return self.policy.max_searches

    @property
    def effective_max_web_searches(self) -> int | None:
        if self.dynamic is not None and self.dynamic.effective_max_web_searches is not None:
            return self.dynamic.effective_max_web_searches
        return self.policy.max_web_searches

    @property
    def effective_max_web_fetches(self) -> int | None:
        if self.dynamic is not None and self.dynamic.effective_max_web_fetches is not None:
            return self.dynamic.effective_max_web_fetches
        return self.policy.max_web_fetches

    @property
    def effective_max_web_seconds(self) -> float | None:
        if self.dynamic is not None and self.dynamic.effective_max_web_seconds is not None:
            return self.dynamic.effective_max_web_seconds
        return self.policy.max_web_seconds

    @property
    def effective_max_seconds(self) -> float:
        if self.dynamic is not None and self.dynamic.effective_max_tool_seconds is not None:
            return self.dynamic.effective_max_tool_seconds
        return self.policy.max_seconds

    @property
    def effective_max_wall_seconds(self) -> float:
        if self.dynamic is not None and self.dynamic.effective_max_wall_seconds is not None:
            return self.dynamic.effective_max_wall_seconds
        return (
            self.policy.max_wall_seconds
            if self.policy.max_wall_seconds is not None
            else self.policy.max_seconds
        )

    @property
    def effective_max_total_bytes(self) -> int:
        if self.dynamic is not None and self.dynamic.effective_max_total_bytes is not None:
            return self.dynamic.effective_max_total_bytes
        return self.policy.max_total_bytes

    @property
    def effective_max_recovery_retries(self) -> int:
        if self.dynamic is not None:
            return self.dynamic.effective_max_recovery_retries
        return self.policy.max_recovery_retries

    def remaining_call_seconds(self, name: str, wall_elapsed: float) -> float:
        """Clamp dispatch to the turn deadline and absolute active-time limits."""
        remaining = self.effective_max_wall_seconds - wall_elapsed
        tool_limit = self.dynamic.hard_max_tool_seconds if self.dynamic else self.policy.hard_max_seconds
        if tool_limit is None:
            tool_limit = self.effective_max_seconds
        remaining = min(remaining, tool_limit - self.tool_seconds)
        if name in WEB_SEARCH_BUDGET_TOOLS or name in WEB_FETCH_BUDGET_TOOLS:
            web_limit = self.dynamic.hard_max_web_seconds if self.dynamic else self.policy.hard_max_web_seconds
            if web_limit is None:
                web_limit = self.effective_max_web_seconds
            if web_limit is not None:
                remaining = min(remaining, web_limit - self.web_seconds)
        return max(0.0, remaining)

    def accept_steers(self, steers: list[str]) -> list[str]:
        """Accept up to ``MAX_STEERS`` cumulative user steers in this turn."""
        if not steers or self.steer_count >= MAX_STEERS:
            return []
        accepted = steers[: max(0, MAX_STEERS - self.steer_count)]
        self.steer_count += len(accepted)
        return accepted

    def add_cost(self, cost: float | None) -> None:
        self.followup_cost += float(cost or 0.0)

    def record_wp_call(
        self,
        elapsed: float,
        *,
        counted_as_recovery: bool = False,
        charge_time: bool = True,
    ) -> bool:
        """Record one WP-loop call and return True when the time budget is exceeded."""
        if charge_time:
            self.tool_seconds += elapsed
        if counted_as_recovery:
            self.recovery_retries += 1
        else:
            self.calls += 1
        return self.tool_seconds > self.effective_max_seconds

    def check_file_pre_call(
        self,
        name: str,
        *,
        skip_read_check: bool = False,
        skip_search_check: bool = False,
    ) -> tuple[str, str, bool] | None:
        """Check file-loop read, search, and active-time budgets before executing a tool."""
        max_reads = self.effective_max_reads
        if (
            not skip_read_check
            and max_reads is not None
            and name in READ_BUDGET_TOOLS
            and self.reads >= max_reads
        ):
            return (
                "Filverktygets läsgräns är nådd. Ingen fil ändrades.",
                f"max {max_reads} läsningar",
                False,
            )
        max_searches = self.effective_max_searches
        if (
            not skip_search_check
            and max_searches is not None
            and name in SEARCH_BUDGET_TOOLS
            and self.searches >= max_searches
        ):
            return (
                "Filverktygets sökgräns är nådd. Ingen fil ändrades.",
                f"max {max_searches} sökningar",
                False,
            )
        max_seconds = self.effective_max_seconds
        if self.tool_seconds > max_seconds:
            return (
                "Tidsgränsen för filverktyg nåddes. Ingen fil ändrades.",
                f"max {int(max_seconds)} sekunder",
                True,
            )
        return None

    def check_web_pre_call(
        self,
        name: str,
        *,
        extra_web_searches: int = 0,
        extra_web_fetches: int = 0,
    ) -> dict[str, Any] | None:
        """Guard web search/fetch sub-budgets and remaining wall-time before executing."""
        is_web_search = name in WEB_SEARCH_BUDGET_TOOLS
        is_web_fetch = name in WEB_FETCH_BUDGET_TOOLS
        if not (is_web_search or is_web_fetch):
            return None
        remaining = self.effective_max_seconds - self.tool_seconds
        if self.policy.min_web_remaining_seconds > 0 and remaining < self.policy.min_web_remaining_seconds:
            err = error_payload("WebTimeBudgetInsufficient")
            err["hint"] = (
                "Mindre än 8 sekunder kvar i denna verktygsvända. "
                "Starta asynkron research med web_research_start eller fortsätt direkt med insamlad data."
            )
            return err
        max_web_s = self.effective_max_web_seconds
        if max_web_s is not None and self.web_seconds >= max_web_s:
            err = error_payload("WebTimeBudgetExceeded")
            err["hint"] = (
                f"Webbsökningens tidsbudget ({int(max_web_s)}s) är förbrukad. "
                "Fortsätt med insamlad data eller starta web_research_start."
            )
            return err
        max_web_searches = self.effective_max_web_searches
        if (
            is_web_search
            and max_web_searches is not None
            and (self.web_searches + max(0, int(extra_web_searches))) >= max_web_searches
        ):
            err = error_payload("WebSearchBudgetExceeded")
            err["hint"] = (
                f"Max antal webbsökningar i denna vända ({max_web_searches}) är nått. "
                "Fortsätt med insamlad data eller starta web_research_start."
            )
            return err
        max_web_fetches = self.effective_max_web_fetches
        if (
            is_web_fetch
            and max_web_fetches is not None
            and (self.web_fetches + max(0, int(extra_web_fetches))) >= max_web_fetches
        ):
            err = error_payload("WebFetchBudgetExceeded")
            err["hint"] = (
                f"Max antal webbsidhämtningar i denna vända ({max_web_fetches}) är nått. "
                "Fortsätt med insamlad data eller starta web_research_start."
            )
            return err
        return None

    def record_file_call(
        self,
        name: str,
        *,
        ok: bool,
        error_class: str | None,
        elapsed: float,
        using_preview_bonus: bool,
        web_cache_hit: bool = False,
        cache_hit: bool = False,
        charge_time: bool = True,
        counted_as_recovery: bool | None = None,
        skip_read_charge: bool = False,
    ) -> bool:
        """Record one file-loop tool execution with recovery-retry, cache, batch-time, and preview-bonus handling."""
        is_cached = bool(cache_hit or web_cache_hit)
        if charge_time and not is_cached:
            self.tool_seconds += elapsed
        if counted_as_recovery is None:
            is_recovery = (
                not ok
                and error_class in RECOVERY_ERROR_CLASSES
                and self.recovery_retries < self.effective_max_recovery_retries
                and not using_preview_bonus
            )
        else:
            is_recovery = bool(counted_as_recovery) and not using_preview_bonus
        if is_recovery:
            self.recovery_retries += 1
        elif not using_preview_bonus:
            if not is_cached:
                self.calls += 1
                if name in READ_BUDGET_TOOLS and not skip_read_charge:
                    self.reads += 1
                if name in SEARCH_BUDGET_TOOLS:
                    self.searches += 1
                if name in WEB_SEARCH_BUDGET_TOOLS:
                    self.web_searches += 1
                    if charge_time:
                        self.web_seconds += elapsed
                if name in WEB_FETCH_BUDGET_TOOLS:
                    self.web_fetches += 1
                    if charge_time:
                        self.web_seconds += elapsed
        return is_recovery

    def enforce_result_size(
        self,
        output: ToolOutput,
        *,
        fallback_site_id: str | None,
        tool_name: str | None = None,
    ) -> tuple[ToolOutput, str]:
        """Enforce per-result, per-tool, and cumulative UTF-8 byte caps, returning (output, encoded_json)."""
        encoded, size = _encode_json_bytes(output.data)
        max_allowed = self.policy.max_result_bytes
        if tool_name in TOOL_RESULT_BYTE_CAPS:
            max_allowed = min(max_allowed, TOOL_RESULT_BYTE_CAPS[tool_name])
        if size > max_allowed:
            compacted = _compact_oversized_payload(output.data, max_allowed)
            if compacted is not None:
                compacted_data, encoded, size = compacted
                output = ToolOutput(
                    compacted_data,
                    site_id=output.site_id,
                    operation_ids=output.operation_ids,
                    attachments=output.attachments,
                    review_stage_plan_id=output.review_stage_plan_id,
                )
            else:
                output = ToolOutput(error_payload("ToolResultTooLarge"), site_id=output.site_id)
                encoded = json.dumps(output.data, separators=(",", ":"))
                size = len(encoded.encode("utf-8"))
        if self.total_bytes + size > self.effective_max_total_bytes and self.dynamic is not None:
            ext = self.dynamic.maybe_extend(
                "total_bytes",
                wall_elapsed_s=self.wall_seconds,
                tool_elapsed_s=self.tool_seconds,
            )
            if ext is not None and self.on_extension is not None:
                try:
                    self.on_extension(ext)
                except Exception as exc:
                    logger.debug("on_extension callback failed: %s", type(exc).__name__)
        if self.total_bytes + size > self.effective_max_total_bytes:
            output = ToolOutput(error_payload("ToolResultBudgetExceeded"), site_id=fallback_site_id)
            encoded = json.dumps(output.data, separators=(",", ":"))
            size = len(encoded.encode("utf-8"))
        self.total_bytes += size
        return output, encoded


_SAFE_DISCOVERY_NOTE_RE = re.compile(r"[^A-Za-z0-9._:/\- ()+]")


def _clean_discovery_token(raw: str, max_len: int) -> str:
    cleaned = _SAFE_DISCOVERY_NOTE_RE.sub("", (raw or "").strip())
    return cleaned[:max_len].strip()


@dataclass
class FileLoopState:
    """Mutable per-turn caches and preview/workspace state for ``run_bounded_file_tool_loop``."""

    read_cache: dict[tuple[str | int | None, ...], ToolOutput] = field(default_factory=dict)
    web_cache: dict[tuple[Any, ...], ToolOutput] = field(default_factory=dict)
    turn_cache: dict[tuple[Any, ...], ToolOutput] = field(default_factory=dict)
    plan_epochs: dict[str, int] = field(default_factory=dict)
    plan_contract_shas: dict[str, str] = field(default_factory=dict)
    plan_work_shas: dict[str, str] = field(default_factory=dict)
    mission_verified_plans: set[str] = field(default_factory=set)
    active_planners: dict[str, Any] = field(default_factory=dict)
    patched_plan_id: str | None = None
    preview_ran: bool = False
    checks_ran: bool = False
    preview_bonus_used: bool = False
    completed_tools: list[str] = field(default_factory=list)
    read_files: list[str] = field(default_factory=list)
    discovery_notes: list[str] = field(default_factory=list)
    cache_hits: int = 0
    timeout_count: int = 0
    reconciliation_state: str = ""
    reconcile_error: str = ""
    ambiguous_write_targets: dict[str, set[str]] = field(default_factory=dict)
    verified_progress_bonus_used: int = 0

    def cache_key(self, name: str, site: str | None, args: Mapping[str, Any]) -> tuple[Any, ...] | None:
        return turn_cache_key(
            name, site, args, plan_epochs=self.plan_epochs,
            plan_contract_shas=self.plan_contract_shas, plan_work_shas=self.plan_work_shas,
        )

    def get_cached(self, key: tuple[Any, ...] | None) -> ToolOutput | None:
        if key is None:
            return None
        return self.turn_cache.get(key)

    def put_cached(self, key: tuple[Any, ...] | None, output: ToolOutput) -> None:
        if key is None or output.data.get("ok") is not True:
            return
        if len(self.turn_cache) >= 256 and key not in self.turn_cache:
            with contextlib.suppress(StopIteration):
                self.turn_cache.pop(next(iter(self.turn_cache)), None)
        self.turn_cache[key] = output

    def invalidate_plan(self, plan_id: str) -> int:
        """Increment workspace epoch for ``plan_id`` and purge stale cached entries for that plan."""
        clean = str(plan_id or "").strip()
        if not clean:
            return 0
        new_epoch = self.plan_epochs.get(clean, 0) + 1
        self.plan_epochs[clean] = new_epoch
        self.plan_work_shas.pop(clean, None)
        self.mission_verified_plans.discard(clean)
        stale_keys = [k for k in self.turn_cache if len(k) >= 3 and k[2] == clean]
        for k in stale_keys:
            self.turn_cache.pop(k, None)
        return new_epoch

    def record_completed(self, name: str) -> None:
        if name and name not in self.completed_tools:
            self.completed_tools.append(name)

    def record_read_file(self, rel_path: str) -> None:
        cleaned = _clean_discovery_token(rel_path, 160)
        if cleaned and cleaned not in self.read_files and len(self.read_files) < 16:
            self.read_files.append(cleaned)

    def record_discovery_note(self, note: str) -> None:
        cleaned = _clean_discovery_token(note, 120)
        if cleaned and cleaned not in self.discovery_notes and len(self.discovery_notes) < 10:
            self.discovery_notes.append(cleaned)


@dataclass
class ReviewMetaTracker:
    """Tracks active review plan metadata across a file-tool turn."""

    plan_ids: list[str] = field(default_factory=list)
    latest_plan_id: str | None = None
    variant_group: str | None = None
    product_id: int | None = None
    preview_path: str | None = None
    focus_selector: str | None = None
    theme_slug: str | None = None
    changed_files: list[str] = field(default_factory=list)
    research_ids: list[str] = field(default_factory=list)
    page_draft: dict[str, Any] | None = None
    plan_variant_groups: dict[str, str] = field(default_factory=dict)
    plan_parents: dict[str, str] = field(default_factory=dict)

    def record(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
        *,
        site_id: str | None,
        review_plans_fn: Callable[[], Any] | None = None,
    ) -> None:
        if data.get("ok") is not True:
            return
        self._record_research_ids(args, data)
        raw_pid = self._extract_plan_id(args, data)
        if raw_pid:
            if raw_pid not in self.plan_ids:
                self.plan_ids.append(raw_pid)
            self.latest_plan_id = raw_pid
        self._record_lineage(tool_name, args, data, raw_pid=raw_pid)
        self._record_variant_group(
            tool_name,
            args,
            data,
            raw_pid=raw_pid,
            site_id=site_id,
            review_plans_fn=review_plans_fn,
        )
        self._record_product_and_path(tool_name, args, data)
        self._record_focus_and_theme(tool_name, args, data)
        self._record_changed_files(tool_name, args, data)
        self._record_page_draft(data)

    def _record_lineage(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
        *,
        raw_pid: str | None,
    ) -> None:
        if not raw_pid:
            return
        parent_candidates: list[Any] = [
            data.get("forked_from"),
            data.get("base_plan_id"),
            args.get("base_plan_id"),
        ]
        if tool_name == "wp_workspace_fork":
            parent_candidates.append(args.get("plan_id"))
        for cand in parent_candidates:
            if isinstance(cand, str):
                clean = cand.strip()
                if REVIEW_PLAN_RE.fullmatch(clean) and clean != raw_pid:
                    self.plan_parents[raw_pid] = clean
                    return

    @staticmethod
    def _extract_plan_id(args: dict[str, Any], data: dict[str, Any]) -> str | None:
        raw_pid = data.get("plan_id")
        if isinstance(raw_pid, str) and REVIEW_PLAN_RE.fullmatch(raw_pid):
            return raw_pid
        arg_pid = args.get("plan_id")
        if isinstance(arg_pid, str) and REVIEW_PLAN_RE.fullmatch(arg_pid):
            return arg_pid
        return None

    def _record_variant_group(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
        *,
        raw_pid: str | None,
        site_id: str | None,
        review_plans_fn: Callable[[], Any] | None,
    ) -> None:
        raw_vg = data.get("variant_group") or args.get("variant_group")
        if isinstance(raw_vg, str) and VARIANT_GROUP_RE.fullmatch(raw_vg.strip()):
            clean_vg = raw_vg.strip()
            self.variant_group = clean_vg
            if raw_pid:
                self.plan_variant_groups[raw_pid] = clean_vg
            return
        if (
            raw_pid
            and raw_pid not in self.plan_variant_groups
            and tool_name == "wp_preview_page"
            and review_plans_fn is not None
            and isinstance(site_id, str)
            and SITE_ID_RE.fullmatch(site_id)
        ):
            try:
                prow = review_plans_fn().get(raw_pid, site_id=site_id)
                if isinstance(prow, dict):
                    stored_vg = str(prow.get("variant_group") or "").strip()
                    if stored_vg and VARIANT_GROUP_RE.fullmatch(stored_vg):
                        self.plan_variant_groups[raw_pid] = stored_vg
                        if not self.variant_group:
                            self.variant_group = stored_vg
            except Exception as exc:
                logger.debug("variant_group lookup failed for %s: %s", raw_pid, type(exc).__name__)

    def _record_product_and_path(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
    ) -> None:
        matched_list_product: dict[str, Any] | None = None
        if tool_name == "wp_list_products" and isinstance(data.get("products"), list):
            items = [row for row in data["products"] if isinstance(row, dict)]
            if len(items) == 1:
                matched_list_product = items[0]
            elif len(items) > 1 and isinstance(args.get("search"), str) and args["search"].strip():
                search_tok = args["search"].strip().lower()
                exact_matches = [
                    row
                    for row in items
                    if str(row.get("id") or "").strip() == search_tok
                    or (str(row.get("sku") or "").strip().lower() == search_tok and search_tok != "")
                ]
                if len(exact_matches) == 1:
                    matched_list_product = exact_matches[0]

        raw_prod = data.get("product_id") or args.get("product_id")
        if raw_prod is None and isinstance(data.get("product"), dict):
            raw_prod = data["product"].get("id")
        if raw_prod is None and matched_list_product is not None:
            raw_prod = matched_list_product.get("id")
        if type(raw_prod) is int and raw_prod > 0:
            self.product_id = raw_prod
        elif isinstance(raw_prod, str) and PRODUCT_ID_RE.fullmatch(raw_prod.strip()):
            self.product_id = int(raw_prod.strip())

        candidate_path = None
        if tool_name in {"wp_preview_page", "wp_inspect_element", "wp_fetch_page_html"}:
            candidate_path = data.get("path")
        if not candidate_path and tool_name == "wp_get_product":
            if isinstance(data.get("product"), dict):
                candidate_path = data["product"].get("path")
            if not candidate_path:
                candidate_path = args.get("path")
        if not candidate_path and matched_list_product is not None:
            candidate_path = matched_list_product.get("path")
        if not candidate_path:
            candidate_path = data.get("preview_path") or args.get("product_path")
        if (
            isinstance(candidate_path, str)
            and candidate_path.startswith("/")
            and not candidate_path.startswith("/wp/")
            and len(candidate_path) <= 240
        ):
            # Do not let a diagnostic homepage HTML fetch clobber an active standalone page draft path.
            if not (
                tool_name == "wp_fetch_page_html"
                and self.page_draft is not None
                and candidate_path.strip() == "/"
            ):
                self.preview_path = candidate_path

    def _record_focus_and_theme(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
    ) -> None:
        raw_focus = data.get("focus_selector") or args.get("focus_selector")
        if not raw_focus and tool_name == "wp_inspect_element":
            raw_focus = args.get("selector")
        if isinstance(raw_focus, str) and raw_focus.strip() and len(raw_focus.strip()) <= 200:
            clean_focus = raw_focus.strip()
            if not (
                tool_name == "wp_fetch_page_html"
                and self.page_draft is not None
                and clean_focus.lower() in {"head", "html", "body"}
            ):
                self.focus_selector = clean_focus

        comp_kind = data.get("component_kind") or args.get("kind")
        if comp_kind == "theme" or tool_name in {"wp_theme_overview", "wp_template_hierarchy"}:
            if data.get("theme_relationship") == "no_child" and (
                data.get("active_theme") or data.get("parent_theme_slug")
            ):
                raw_slug = data.get("active_theme") or data.get("parent_theme_slug")
            else:
                raw_slug = (
                    data.get("active_theme")
                    or data.get("theme_slug")
                    or data.get("component_slug")
                    or data.get("slug")
                    or args.get("slug")
                    or args.get("theme_slug")
                )
            if isinstance(raw_slug, str) and INTEL_SLUG_RE.fullmatch(raw_slug):
                self.theme_slug = raw_slug

    def _record_changed_files(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
    ) -> None:
        raw_changed = data.get("changed_files")
        if isinstance(raw_changed, list):
            for entry in raw_changed:
                rel = entry.get("path") if isinstance(entry, dict) else entry
                if isinstance(rel, str) and rel and rel not in self.changed_files:
                    self.changed_files.append(rel)
        elif tool_name in WORKSPACE_MUTATING_TOOLS:
            mut_file = data.get("path") or args.get("path")
            if isinstance(mut_file, str) and mut_file and mut_file not in self.changed_files:
                self.changed_files.append(mut_file)

    def _record_research_ids(self, args: dict[str, Any], data: dict[str, Any]) -> None:
        candidates: list[Any] = [data.get("research_id"), args.get("research_id")]
        raw_list = data.get("research_ids")
        if isinstance(raw_list, list):
            candidates.extend(raw_list)
        plan_obj = data.get("plan")
        if isinstance(plan_obj, dict) and isinstance(plan_obj.get("research_ids"), list):
            candidates.extend(plan_obj["research_ids"])
        for item in candidates:
            if isinstance(item, str):
                rid = item.strip().lower()
                if RESEARCH_ID_RE.fullmatch(rid) and rid not in self.research_ids:
                    self.research_ids.append(rid)

    def _record_page_draft(self, data: dict[str, Any]) -> None:
        raw_draft = data.get("page_draft")
        if isinstance(raw_draft, dict) and raw_draft.get("slug"):
            slug = str(raw_draft.get("slug") or "").strip().strip("/")
            self.page_draft = {
                "slug": slug,
                "title": str(raw_draft.get("title") or ""),
                "page_type": str(raw_draft.get("page_type") or "custom"),
                "preview_kind": str(data.get("preview_kind") or "standalone_page"),
            }
            explicit_path = str(data.get("path") or "").strip()
            if slug and (not explicit_path or explicit_path == "/" or not self.preview_path):
                self.preview_path = f"/{slug}/"
            draft_focus = raw_draft.get("focus_selector")
            if isinstance(draft_focus, str) and draft_focus.strip() and len(draft_focus.strip()) <= 200:
                self.focus_selector = draft_focus.strip()

    def build(self, *, site_id: str | None, attachments: list[str]) -> dict[str, Any] | None:
        if not (self.plan_ids or self.product_id or self.preview_path or self.page_draft):
            return None
        meta_out: dict[str, Any] = {
            "site_id": site_id if isinstance(site_id, str) else None,
            "plan_ids": list(self.plan_ids[-10:]),
            "latest_plan_id": self.latest_plan_id or (self.plan_ids[-1] if self.plan_ids else None),
            "variant_group": self.variant_group,
            "product_id": self.product_id,
            "preview_path": self.preview_path,
            "focus_selector": self.focus_selector,
            "theme_slug": self.theme_slug,
            "changed_files": list(self.changed_files[-20:]),
            "preview_images": list(attachments),
        }
        if self.research_ids:
            meta_out["research_ids"] = list(self.research_ids[-10:])
        if self.page_draft is not None:
            meta_out["page_draft"] = dict(self.page_draft)
        return meta_out


@dataclass
class AttachmentTracker:
    """Tracks preview screenshot attachments, fork-parent dedup, revision replacement, and comparison sheets."""

    attachments: list[str] = field(default_factory=list)
    plan_attachments: dict[str, list[str]] = field(default_factory=dict)
    other_attachments: list[str] = field(default_factory=list)
    plan_parents: dict[str, str] = field(default_factory=dict)
    plan_variant_groups: dict[str, str] = field(default_factory=dict)

    def _lookup_plan_row(
        self,
        plan_id: str,
        *,
        site_id: str | None,
        review_plans_fn: Callable[[], Any] | None,
    ) -> dict[str, Any] | None:
        if (
            review_plans_fn is None
            or not isinstance(site_id, str)
            or SITE_ID_RE.fullmatch(site_id) is None
        ):
            return None
        try:
            row = review_plans_fn().get(plan_id, site_id=site_id)
            return row if isinstance(row, dict) else None
        except Exception:
            return None

    def _drop_superseded_ancestors(
        self,
        child_plan_id: str,
        *,
        child_vg: str,
        site_id: str | None,
        review_plans_fn: Callable[[], Any] | None,
    ) -> None:
        visited: set[str] = {child_plan_id}
        anc = self.plan_parents.get(child_plan_id)
        hops = 0
        while anc and anc not in visited and hops < 10:
            visited.add(anc)
            hops += 1
            anc_vg = self.plan_variant_groups.get(anc, "")
            if not anc_vg:
                anc_row = self._lookup_plan_row(anc, site_id=site_id, review_plans_fn=review_plans_fn)
                if anc_row is not None:
                    raw_anc_vg = str(anc_row.get("variant_group") or "").strip()
                    if raw_anc_vg and VARIANT_GROUP_RE.fullmatch(raw_anc_vg):
                        anc_vg = raw_anc_vg
                        self.plan_variant_groups[anc] = anc_vg
                    raw_anc_parent = str(anc_row.get("forked_from") or "").strip()
                    if (
                        raw_anc_parent
                        and REVIEW_PLAN_RE.fullmatch(raw_anc_parent)
                        and raw_anc_parent != anc
                        and anc not in self.plan_parents
                    ):
                        self.plan_parents[anc] = raw_anc_parent
            same_variant_group = bool(child_vg) and child_vg == anc_vg
            if not same_variant_group and anc in self.plan_attachments:
                self.plan_attachments.pop(anc, None)
            anc = self.plan_parents.get(anc)

    def record(
        self,
        tool_name: str,
        args: dict[str, Any],
        data: dict[str, Any],
        new_paths: tuple[str, ...],
        *,
        site_id: str | None = None,
        variant_group: str | None = None,
        plan_variant_groups: dict[str, str] | None = None,
        review_plans_fn: Callable[[], Any] | None = None,
        base_plan_id: str | None = None,
        plan_parents: dict[str, str] | None = None,
    ) -> None:
        if plan_variant_groups:
            for pid, vg in plan_variant_groups.items():
                if isinstance(pid, str) and isinstance(vg, str) and vg.strip():
                    self.plan_variant_groups[pid] = vg.strip()
        if plan_parents:
            for child_pid, parent_pid in plan_parents.items():
                if (
                    isinstance(child_pid, str)
                    and isinstance(parent_pid, str)
                    and REVIEW_PLAN_RE.fullmatch(parent_pid)
                    and child_pid != parent_pid
                ):
                    self.plan_parents[child_pid] = parent_pid

        if not new_paths:
            return
        raw_plan = data.get("plan_id") or args.get("plan_id")
        if isinstance(raw_plan, str) and REVIEW_PLAN_RE.fullmatch(raw_plan):
            resolved_vg = self.plan_variant_groups.get(raw_plan, "")
            for vg_cand in (data.get("variant_group"), args.get("variant_group")):
                if isinstance(vg_cand, str) and VARIANT_GROUP_RE.fullmatch(vg_cand.strip()):
                    resolved_vg = vg_cand.strip()
                    self.plan_variant_groups[raw_plan] = resolved_vg
                    break

            parent_id = self.plan_parents.get(raw_plan, "")
            for parent_cand in (
                base_plan_id,
                data.get("base_plan_id"),
                data.get("forked_from"),
                args.get("base_plan_id"),
            ):
                if isinstance(parent_cand, str):
                    clean_p = parent_cand.strip()
                    if REVIEW_PLAN_RE.fullmatch(clean_p) and clean_p != raw_plan:
                        parent_id = clean_p
                        self.plan_parents[raw_plan] = parent_id
                        break

            if not parent_id or not resolved_vg:
                plan_row = self._lookup_plan_row(
                    raw_plan, site_id=site_id, review_plans_fn=review_plans_fn
                )
                if plan_row is not None:
                    if not parent_id:
                        row_parent = str(plan_row.get("forked_from") or "").strip()
                        if REVIEW_PLAN_RE.fullmatch(row_parent) and row_parent != raw_plan:
                            parent_id = row_parent
                            self.plan_parents[raw_plan] = parent_id
                    if not resolved_vg:
                        row_vg = str(plan_row.get("variant_group") or "").strip()
                        if row_vg and VARIANT_GROUP_RE.fullmatch(row_vg):
                            resolved_vg = row_vg
                            self.plan_variant_groups[raw_plan] = resolved_vg

            if parent_id:
                self._drop_superseded_ancestors(
                    raw_plan,
                    child_vg=resolved_vg,
                    site_id=site_id,
                    review_plans_fn=review_plans_fn,
                )

            replace_existing = (
                tool_name == "wp_preview_page"
                or (tool_name == "wp_workspace_run_checks" and data.get("preview_status") == "ok")
                or raw_plan not in self.plan_attachments
            )
            if replace_existing:
                self.plan_attachments[raw_plan] = list(new_paths)
            else:
                merged_plan = list(self.plan_attachments[raw_plan])
                for item in new_paths:
                    if item not in merged_plan:
                        merged_plan.append(item)
                self.plan_attachments[raw_plan] = merged_plan
        else:
            for item in new_paths:
                if item not in self.other_attachments:
                    self.other_attachments.append(item)
        self.rebuild(
            tool_name,
            new_paths,
            is_standalone_preview=(data.get("preview_kind") == "standalone_page"),
            site_id=site_id,
            variant_group=variant_group,
            plan_variant_groups=self.plan_variant_groups,
            review_plans_fn=review_plans_fn,
        )

    def rebuild(
        self,
        latest_tool: str,
        latest_paths: tuple[str, ...],
        *,
        is_standalone_preview: bool = False,
        site_id: str | None = None,
        variant_group: str | None = None,
        plan_variant_groups: dict[str, str] | None = None,
        review_plans_fn: Callable[[], Any] | None = None,
    ) -> None:
        merged_vgs = dict(self.plan_variant_groups)
        if plan_variant_groups:
            merged_vgs.update(plan_variant_groups)
        if len(self.plan_attachments) > 1:
            self.attachments = self._merge_multi_plan(
                site_id=site_id,
                variant_group=variant_group,
                plan_variant_groups=merged_vgs,
                review_plans_fn=review_plans_fn,
            )
            return
        if len(self.plan_attachments) == 1:
            only_shots = list(next(iter(self.plan_attachments.values())))
            cap = MAX_MULTI_VARIANT_ATTACHMENTS if is_standalone_preview else 4
            combined = only_shots + [p for p in self.other_attachments if p not in only_shots]
            self.attachments = combined[:cap]
            return
        if latest_tool == "wp_preview_page":
            cap = MAX_MULTI_VARIANT_ATTACHMENTS if is_standalone_preview else 4
            self.attachments = (
                list(latest_paths) + [p for p in self.other_attachments if p not in latest_paths]
            )[:cap]
            return
        self.attachments = list(self.other_attachments)[:4]

    def _merge_multi_plan(
        self,
        *,
        site_id: str | None,
        variant_group: str | None,
        plan_variant_groups: dict[str, str],
        review_plans_fn: Callable[[], Any] | None,
    ) -> list[str]:
        merged: list[str] = []
        if (
            isinstance(site_id, str)
            and SITE_ID_RE.fullmatch(site_id)
            and variant_group
            and review_plans_fn is not None
        ):
            grouped_plans = [
                pid
                for pid in self.plan_attachments
                if plan_variant_groups.get(pid) == variant_group
            ]
            if len(grouped_plans) >= 2:
                try:
                    comp_path = review_plans_fn().build_variant_comparison(site_id, grouped_plans)
                    if comp_path is not None and comp_path.is_file():
                        merged.append(str(comp_path))
                except Exception as exc:
                    logger.debug("build_variant_comparison failed for %s: %s", site_id, type(exc).__name__)
        for shots in self.plan_attachments.values():
            primary = primary_attachment(shots)
            if primary and primary not in merged and len(merged) < MAX_MULTI_VARIANT_ATTACHMENTS:
                merged.append(primary)
        for shots in reversed(list(self.plan_attachments.values())):
            for item in shots:
                if len(merged) >= MAX_MULTI_VARIANT_ATTACHMENTS:
                    break
                if item not in merged:
                    merged.append(item)
        for item in self.other_attachments:
            if len(merged) >= MAX_MULTI_VARIANT_ATTACHMENTS:
                break
            if item not in merged:
                merged.append(item)
        return merged[:MAX_MULTI_VARIANT_ATTACHMENTS]


@dataclass
class LoopResultBuilder:
    """Assembles ``ToolLoopResult`` instances from shared loop state without duplication."""

    budget: LoopBudget
    site_id: str | None = None
    operation_ids: list[str] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    stage_plan_id: str | None = None
    review_stage_plan_id: str | None = None
    attachments: AttachmentTracker = field(default_factory=AttachmentTracker)
    review_meta: ReviewMetaTracker = field(default_factory=ReviewMetaTracker)
    include_file_fields: bool = False
    stop_reason: str | None = None
    draft_plan_id: str | None = None
    completed_tools: list[str] = field(default_factory=list)
    read_files: list[str] = field(default_factory=list)
    discovery_notes: list[str] = field(default_factory=list)
    cache_hits: int = 0
    timeout_count: int = 0
    reconciliation_state: str = ""
    reconcile_error: str = ""
    ambiguous_write_targets: dict[str, set[str]] = field(default_factory=dict)
    verified_progress_bonus_used: int = 0
    tool_timings_ms: list[dict[str, Any]] = field(default_factory=list)
    tool_error_count: int = 0
    tool_error_classes: dict[str, int] = field(default_factory=dict)
    slow_tool_count: int = 0
    max_tool_ms: int = 0
    check_outcomes: dict[str, int] = field(default_factory=dict)
    non_retryable_blocker: str | None = None
    blocker_decision: dict[str, Any] | None = None
    visual_check_open: bool = False
    reconciliation_state: str = ""

    @property
    def safe_site_id(self) -> str | None:
        return self.site_id if isinstance(self.site_id, str) else None

    def record_completed_tool(self, name: str) -> None:
        if name and name not in self.completed_tools:
            self.completed_tools.append(name)

    def record_timing(
        self,
        *,
        tool: str,
        elapsed_s: float,
        ok: bool,
        error_class: str | None = None,
        cached: bool = False,
        status: str | None = None,
    ) -> None:
        """Record zero-PII tool timing entry (capped at 40 items, prioritizing failed/slow entries)."""
        ms_val = int(max(0.0, float(elapsed_s)) * 1000)
        if ms_val > self.max_tool_ms:
            self.max_tool_ms = ms_val
        if ms_val >= 5000:
            self.slow_tool_count += 1
        if not ok:
            self.tool_error_count += 1
            err_key = str(error_class or "ToolFailed")[:60]
            self.tool_error_classes[err_key] = self.tool_error_classes.get(err_key, 0) + 1
        clean_status = str(status or "").strip().lower()[:40] or None
        if str(tool) in {"wp_workspace_run_checks", "wp_workspace_static_checks"} and clean_status:
            self.check_outcomes[clean_status] = self.check_outcomes.get(clean_status, 0) + 1

        entry: dict[str, Any] = {
            "tool": str(tool),
            "ms": ms_val,
            "ok": bool(ok),
            "error_class": error_class,
            "cached": bool(cached),
        }
        if clean_status:
            entry["status"] = clean_status
        if len(self.tool_timings_ms) < 40:
            self.tool_timings_ms.append(entry)
            return
        # Prioritize failed or slow (>=5s) entries when cap is reached by evicting an earlier fast-ok row.
        if (not ok) or ms_val >= 5000 or clean_status in {"checks_incomplete", "tests_failed"}:
            for idx, existing in enumerate(self.tool_timings_ms):
                if (
                    existing.get("ok") is True
                    and int(existing.get("ms") or 0) < 5000
                    and existing.get("status") not in {"checks_incomplete", "tests_failed"}
                ):
                    self.tool_timings_ms[idx] = entry
                    break

    def update_from_output(
        self,
        name: str,
        output: ToolOutput,
        *,
        track_stage_plans: bool = False,
    ) -> None:
        self.results.append(output.data)
        if output.data.get("ok") is True:
            self.record_completed_tool(name)
        if track_stage_plans:
            chosen = stage_plan_id(output.data)
            if chosen:
                self.stage_plan_id = chosen
            if output.review_stage_plan_id and REVIEW_PLAN_RE.fullmatch(output.review_stage_plan_id):
                self.review_stage_plan_id = output.review_stage_plan_id
            elif (
                name in WORKSPACE_MUTATING_TOOLS
                and output.data.get("ok") is True
                and not (name == "wp_workspace_bulk_replace" and output.data.get("dry_run") is True)
                and self.review_stage_plan_id is not None
                and output.data.get("plan_id") == self.review_stage_plan_id
            ):
                # Invalidating staged approval when a workspace mutation modifies the same plan.
                self.review_stage_plan_id = None
        if output.site_id:
            self.site_id = output.site_id
        if output.operation_ids:
            self.operation_ids = list(output.operation_ids[:20])

    def build(
        self,
        handled: bool,
        content: str,
        *,
        model_error: bool = False,
        exc: Exception | None = None,
        append_review_notice: bool = False,
        stop_reason: str | None = None,
    ) -> ToolLoopResult:
        final_content = with_review_notice(content, self.results) if append_review_notice else content
        err_cls = type(exc).__name__ if exc is not None else None
        err_code = (str(getattr(exc, "code", "") or "") or None) if exc is not None else None
        resolved_stop_reason = stop_reason if stop_reason is not None else self.stop_reason
        completed = tuple(self.completed_tools)
        dyn = self.budget.dynamic
        eff_max_calls = self.budget.effective_max_calls
        ext_used = dyn.extensions_used if dyn is not None else 0
        ext_reasons = tuple(ev.reason for ev in dyn.extension_events) if dyn is not None else ()
        rec_retries = max(self.budget.recovery_retries, dyn.recovery_retries_used if dyn is not None else 0)
        breaker = dyn.breaker_tripped if dyn is not None else None
        read_files_tuple = tuple(self.read_files[-16:])
        theme_slug = self.review_meta.theme_slug
        notes_tuple = tuple(self.discovery_notes[-10:])
        wall_seconds = float(self.budget.wall_seconds)
        workflow_phase = dyn.phase if dyn is not None else None
        cache_hits = int(self.cache_hits)
        timeout_count = int(self.timeout_count)
        timings_tuple = tuple(self.tool_timings_ms[:40])
        tool_error_count = int(self.tool_error_count)
        tool_error_classes = dict(self.tool_error_classes) if self.tool_error_classes else None
        slow_tool_count = int(self.slow_tool_count)
        max_tool_ms = int(self.max_tool_ms)
        check_outcomes = dict(self.check_outcomes) if self.check_outcomes else None
        non_retryable_blocker = (
            self.non_retryable_blocker
            or (getattr(dyn, "non_retryable_blocker", None) if dyn is not None else None)
        )
        blocker_decision = dict(self.blocker_decision) if isinstance(self.blocker_decision, dict) else None
        visual_check_open = bool(self.visual_check_open)
        if not self.include_file_fields:
            return ToolLoopResult(
                handled,
                final_content,
                tuple(self.results),
                self.site_id,
                tuple(self.operation_ids),
                self.budget.calls,
                self.budget.tool_seconds,
                self.budget.followup_cost,
                model_error,
                model_error_class=err_cls,
                model_error_code=err_code,
                stop_reason=resolved_stop_reason,
                completed_tools=completed,
                effective_max_calls=eff_max_calls,
                extensions_used=ext_used,
                extension_reasons=ext_reasons,
                recovery_retries=rec_retries,
                breaker_tripped=breaker,
                read_files=read_files_tuple,
                theme_slug=theme_slug,
                discovery_notes=notes_tuple,
                wall_seconds=wall_seconds,
                workflow_phase=workflow_phase,
                cache_hits=cache_hits,
                timeout_count=timeout_count,
                tool_timings_ms=timings_tuple,
                tool_error_count=tool_error_count,
                tool_error_classes=tool_error_classes,
                slow_tool_count=slow_tool_count,
                max_tool_ms=max_tool_ms,
                check_outcomes=check_outcomes,
                non_retryable_blocker=non_retryable_blocker,
                blocker_decision=blocker_decision,
                visual_check_open=visual_check_open,
                reconciliation_state=str(self.reconciliation_state or ""),
            )
        return ToolLoopResult(
            handled,
            final_content,
            tuple(self.results),
            self.site_id,
            tuple(self.operation_ids),
            self.budget.calls,
            self.budget.tool_seconds,
            self.budget.followup_cost,
            model_error,
            self.stage_plan_id,
            attachments=tuple(self.attachments.attachments),
            review_stage_plan_id=self.review_stage_plan_id,
            model_error_class=err_cls,
            model_error_code=err_code,
            active_review_meta=self.review_meta.build(
                site_id=self.site_id,
                attachments=self.attachments.attachments,
            ),
            stop_reason=resolved_stop_reason,
            completed_tools=completed,
            draft_plan_id=self.draft_plan_id,
            effective_max_calls=eff_max_calls,
            extensions_used=ext_used,
            extension_reasons=ext_reasons,
            recovery_retries=rec_retries,
            breaker_tripped=breaker,
            read_files=read_files_tuple,
            theme_slug=theme_slug,
            discovery_notes=notes_tuple,
            wall_seconds=wall_seconds,
            workflow_phase=workflow_phase,
            cache_hits=cache_hits,
            timeout_count=timeout_count,
            tool_timings_ms=timings_tuple,
            tool_error_count=tool_error_count,
            tool_error_classes=tool_error_classes,
            slow_tool_count=slow_tool_count,
            max_tool_ms=max_tool_ms,
            check_outcomes=check_outcomes,
            non_retryable_blocker=non_retryable_blocker,
            blocker_decision=blocker_decision,
            visual_check_open=visual_check_open,
            reconciliation_state=str(self.reconciliation_state or ""),
        )


__all__ = [
    "AttachmentTracker",
    "FileLoopState",
    "LoopBudget",
    "LoopPolicy",
    "LoopResultBuilder",
    "MAX_MULTI_VARIANT_ATTACHMENTS",
    "MAX_STEERS",
    "PRIMARY_SHOT_ORDER",
    "ReviewMetaTracker",
    "TOOL_RESULT_BYTE_CAPS",
    "TURN_IMMUTABLE_READ_TOOLS",
    "WORKSPACE_SCOPED_READ_TOOLS",
    "compact_file_loop_messages",
    "compact_older_file_messages",
    "estimate_messages_tokens",
    "primary_attachment",
    "read_cache_key",
    "turn_cache_key",
    "web_cache_key",
]
