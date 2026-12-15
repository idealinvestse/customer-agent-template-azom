"""Bounded, typed WordPress operations tools for the chat agent.

Every tool resolves a registered site through ``WpOpsService`` and runs under
its server-side RBAC checks. This module is a thin compatibility facade over
``ecom_ops.wp_ops.tools``; it exposes reads and non-executable plan previews
only, with no shell, PHP, update, or restore execution path.
"""

from __future__ import annotations

import hashlib
import os
import time  # noqa: F401 — preserved monkeypatch target (agent_tools.time.monotonic)
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ecom_ops.agent_loop_controller import (
    BudgetExtension as BudgetExtension,
)
from ecom_ops.agent_loop_controller import (
    CallDecision as CallDecision,
)
from ecom_ops.agent_loop_controller import (
    DynamicLoopController as DynamicLoopController,
)
from ecom_ops.agent_loop_controller import (
    LoopProfileConfig as LoopProfileConfig,
)
from ecom_ops.agent_loop_controller import (
    load_loop_profiles as load_loop_profiles,
)
from ecom_ops.audit import log_action
from ecom_ops.wp_ops.config import is_mock_mode, ssh_files_enabled
from ecom_ops.wp_ops.file_changes import (
    rest_reads_allowed as rest_reads_allowed,
)
from ecom_ops.wp_ops.file_policy import (
    is_safe_pure_css_file as is_safe_pure_css_file,
)
from ecom_ops.wp_ops.html_sanitize import (
    UNSAFE_PRODUCT_HTML_RE as _UNSAFE_PRODUCT_HTML_RE,  # noqa: F401
)
from ecom_ops.wp_ops.html_sanitize import (
    sanitize_page_draft_html as sanitize_page_draft_html,
)
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.pii import contains_real_pii, normalize_pii_text
from ecom_ops.wp_ops.registry import load_sites, paired_production_site, site_by_id
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.arg_normalizer import (
    RAW_CONTENT_ARG_KEYS as _RAW_CONTENT_ARG_KEYS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.arg_normalizer import (
    enrich_invalid_tool_arguments as _enrich_invalid_tool_arguments,
)
from ecom_ops.wp_ops.tools.arg_normalizer import (
    normalize_tool_arguments as _normalize_tool_arguments_for_schema,
)
from ecom_ops.wp_ops.tools.arg_normalizer import (
    strip_outer_backticks as _strip_outer_backticks,
)
from ecom_ops.wp_ops.tools.catalog import (
    handle_get_product,
    handle_list_products,
    parse_numeric_price,
    parse_product_id,
)
from ecom_ops.wp_ops.tools.components import (
    component_rest_source as component_rest_source,
)
from ecom_ops.wp_ops.tools.components import (
    has_site_rest_credentials as _has_site_rest_credentials,  # noqa: F401
)
from ecom_ops.wp_ops.tools.components import (
    load_live_plugin_rows as load_live_plugin_rows,
)
from ecom_ops.wp_ops.tools.components import (
    load_live_theme_rows as load_live_theme_rows,
)
from ecom_ops.wp_ops.tools.components import (
    same_configured_host as _same_configured_host,
)
from ecom_ops.wp_ops.tools.components import (
    walk_component_tree,
)
from ecom_ops.wp_ops.tools.context import (
    _valid_context as _valid_context,  # noqa: F401
)
from ecom_ops.wp_ops.tools.context import (
    context_for_storage as context_for_storage,
)
from ecom_ops.wp_ops.tools.context import (
    context_matches as context_matches,
)
from ecom_ops.wp_ops.tools.drift import (
    PLAN_LOCK as _PLAN_LOCK,  # noqa: F401
)
from ecom_ops.wp_ops.tools.drift import (
    load_plans as _drift_load_plans,
)
from ecom_ops.wp_ops.tools.drift import (
    read_plan_rows as _drift_read_plan_rows,
)
from ecom_ops.wp_ops.tools.drift import (
    store_plan as _drift_store_plan,
)
from ecom_ops.wp_ops.tools.guides import (
    WP_DRIFT_TOOL_GUIDE as WP_DRIFT_TOOL_GUIDE,
)
from ecom_ops.wp_ops.tools.guides import (
    WP_TOOL_GUIDE as WP_TOOL_GUIDE,
)
from ecom_ops.wp_ops.tools.guides import (
    render_wp_tool_guide as render_wp_tool_guide,
)
from ecom_ops.wp_ops.tools.html_parse import (
    extract_html_by_selector,
    strip_html_plain,
)
from ecom_ops.wp_ops.tools.loop_state import (
    MAX_MULTI_VARIANT_ATTACHMENTS as _MAX_MULTI_VARIANT_ATTACHMENTS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.loop_state import (
    PRIMARY_SHOT_ORDER as _PRIMARY_SHOT_ORDER,  # noqa: F401
)
from ecom_ops.wp_ops.tools.loop_state import (
    compact_older_file_messages as _compact_older_file_messages,  # noqa: F401
)
from ecom_ops.wp_ops.tools.loop_state import (
    primary_attachment as _primary_attachment,  # noqa: F401
)
from ecom_ops.wp_ops.tools.loop_state import (
    read_cache_key as _read_cache_key,  # noqa: F401
)
from ecom_ops.wp_ops.tools.loops import (
    run_bounded_file_tool_loop as run_bounded_file_tool_loop,
)
from ecom_ops.wp_ops.tools.loops import (
    run_bounded_wp_tool_loop as run_bounded_wp_tool_loop,
)
from ecom_ops.wp_ops.tools.loops import (
    tool_name_from as tool_name_from,
)
from ecom_ops.wp_ops.tools.pages import (
    handle_get_page,
    handle_list_pages,
)
from ecom_ops.wp_ops.tools.preview import (
    site_for_preview,
    workspace_product_path,
)
from ecom_ops.wp_ops.tools.progress import (
    file_status_detail as _file_status_detail,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    format_file_results_sv as _format_file_results_sv,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    provenance_for as _provenance_for,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    review_notice as _review_notice,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    safe_sandbox_preview_url as _safe_sandbox_preview_url,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    safe_tool_detail as _safe_tool_detail,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    safe_tool_outcome as _safe_tool_outcome,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    stage_plan_id as _stage_plan_id,  # noqa: F401
)
from ecom_ops.wp_ops.tools.progress import (
    with_review_notice as _with_review_notice,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    ALL_FILE_TOOLS as ALL_FILE_TOOLS,
)
from ecom_ops.wp_ops.tools.registry import (
    DEEP_PHASE_TOOLS as _DEEP_PHASE_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    EXTRA_FILE_TOOLS as EXTRA_FILE_TOOLS,
)
from ecom_ops.wp_ops.tools.registry import (
    FE_PLAN_TOOLS as _FE_PLAN_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    FILE_TOOL_NAMES as FILE_TOOL_NAMES,
)
from ecom_ops.wp_ops.tools.registry import (
    FILE_TOOL_SCHEMAS as FILE_TOOL_SCHEMAS,
)
from ecom_ops.wp_ops.tools.registry import (
    PARALLEL_SAFE_TOOLS as PARALLEL_SAFE_TOOLS,
)
from ecom_ops.wp_ops.tools.registry import (
    READ_BUDGET_TOOLS as _READ_BUDGET_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    SEARCH_BUDGET_TOOLS as _SEARCH_BUDGET_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    TOOL_REGISTRY,
)
from ecom_ops.wp_ops.tools.registry import (
    UNTRUSTED_OUTPUT_TOOLS as _UNTRUSTED_OUTPUT_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    WEB_FETCH_BUDGET_TOOLS as _WEB_FETCH_BUDGET_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    WEB_SEARCH_BUDGET_TOOLS as _WEB_SEARCH_BUDGET_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    WORKSPACE_MUTATING_TOOLS as _WORKSPACE_MUTATING_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    WORKSPACE_TOOLS as _WORKSPACE_TOOLS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    WP_TOOL_LABELS as _WP_TOOL_LABELS,  # noqa: F401
)
from ecom_ops.wp_ops.tools.registry import (
    WP_TOOL_NAMES as WP_TOOL_NAMES,
)
from ecom_ops.wp_ops.tools.registry import (
    WP_TOOL_SCHEMAS as WP_TOOL_SCHEMAS,
)
from ecom_ops.wp_ops.tools.scrub import (
    scrub_bounded,
    scrub_keep_newlines,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_CALLS as FILE_LOOP_HARD_MAX_CALLS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_READS as FILE_LOOP_HARD_MAX_READS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_RECOVERY_RETRIES as FILE_LOOP_HARD_MAX_RECOVERY_RETRIES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_SEARCHES as FILE_LOOP_HARD_MAX_SEARCHES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_SECONDS as FILE_LOOP_HARD_MAX_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_TOTAL_BYTES as FILE_LOOP_HARD_MAX_TOTAL_BYTES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_HARD_MAX_WALL_SECONDS as FILE_LOOP_HARD_MAX_WALL_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_CALLS as FILE_LOOP_MAX_CALLS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_CONTINUATION_NUDGES as FILE_LOOP_MAX_CONTINUATION_NUDGES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_READS as FILE_LOOP_MAX_READS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_RECOVERY_RETRIES as FILE_LOOP_MAX_RECOVERY_RETRIES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_RESULT_BYTES as FILE_LOOP_MAX_RESULT_BYTES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_SEARCHES as FILE_LOOP_MAX_SEARCHES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_SECONDS as FILE_LOOP_MAX_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_TOTAL_BYTES as FILE_LOOP_MAX_TOTAL_BYTES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_WALL_SECONDS as FILE_LOOP_MAX_WALL_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_WEB_FETCHES as FILE_LOOP_MAX_WEB_FETCHES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_WEB_SEARCHES as FILE_LOOP_MAX_WEB_SEARCHES,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_WEB_SECONDS as FILE_LOOP_MAX_WEB_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MIN_WEB_REMAINING_SECONDS as FILE_LOOP_MIN_WEB_REMAINING_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_PLAN_RE as _FILE_PLAN,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_READ_DEFAULT as _FILE_READ_DEFAULT,  # noqa: F401
)
from ecom_ops.wp_ops.tools.types import (
    FILE_READ_MAX as _FILE_READ_MAX,  # noqa: F401
)
from ecom_ops.wp_ops.tools.types import (
    INTEL_SLUG_RE as _INTEL_SLUG,  # noqa: F401
)
from ecom_ops.wp_ops.tools.types import (
    PRODUCT_ID_RE as _PRODUCT_ID_RE,  # noqa: F401
)
from ecom_ops.wp_ops.tools.types import (
    RECOVERY_ERROR_CLASSES as _RECOVERY_ERROR_CLASSES,  # noqa: F401
)
from ecom_ops.wp_ops.tools.types import (
    RESEARCH_ID_RE as _RESEARCH_ID_RE,
)
from ecom_ops.wp_ops.tools.types import (
    REVIEW_PLAN_RE as _REVIEW_PLAN,
)
from ecom_ops.wp_ops.tools.types import (
    SITE_ID_RE as _SITE_ID,
)
from ecom_ops.wp_ops.tools.types import (
    SOFT_RECOVERY_ERROR_CLASSES as SOFT_RECOVERY_ERROR_CLASSES,
)
from ecom_ops.wp_ops.tools.types import (
    TRANSIENT_READ_ERROR_CLASSES as TRANSIENT_READ_ERROR_CLASSES,
)
from ecom_ops.wp_ops.tools.types import (
    VARIANT_GROUP_RE as _VARIANT_GROUP,  # noqa: F401
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_HARD_MAX_CALLS as WP_TOOL_HARD_MAX_CALLS,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_HARD_MAX_RECOVERY_RETRIES as WP_TOOL_HARD_MAX_RECOVERY_RETRIES,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_HARD_MAX_SECONDS as WP_TOOL_HARD_MAX_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_HARD_MAX_TOTAL_BYTES as WP_TOOL_HARD_MAX_TOTAL_BYTES,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_HARD_MAX_WALL_SECONDS as WP_TOOL_HARD_MAX_WALL_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_MAX_AGE_SECONDS as WP_TOOL_MAX_AGE_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_MAX_CALLS as WP_TOOL_MAX_CALLS,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_MAX_RESULT_BYTES as WP_TOOL_MAX_RESULT_BYTES,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_MAX_SECONDS as WP_TOOL_MAX_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_MAX_TOTAL_BYTES as WP_TOOL_MAX_TOTAL_BYTES,
)
from ecom_ops.wp_ops.tools.types import (
    WP_TOOL_MAX_WALL_SECONDS as WP_TOOL_MAX_WALL_SECONDS,
)
from ecom_ops.wp_ops.tools.types import (
    ToolContext,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.types import (
    ToolLoopResult as ToolLoopResult,
)
from ecom_ops.wp_ops.tools.validation import (
    _error,
    _error_class,
    _safe_failure,
)
from ecom_ops.wp_ops.tools.validation import (
    _format_results_sv as _format_results_sv,  # noqa: F401
)
from ecom_ops.wp_ops.tools.validation import (
    _parse_tool_call as _parse_tool_call,  # noqa: F401
)
from ecom_ops.wp_ops.tools.validation import (
    _utf8_window as _utf8_window,  # noqa: F401
)
from ecom_ops.wp_ops.tools.validation import (
    parse_tool_calls as parse_tool_calls,
)
from ecom_ops.wp_ops.tools.workspace import (
    read_workspace_text_files,
    workspace_parent_slug,
)

_WEB_RESEARCH_AUDIT_TOOLS = frozenset(
    {
        "web_search",
        "web_fetch_extract",
        "web_research_start",
        "web_research_status",
        "web_research_get",
        "wp_workspace_attach_research",
    }
)


def _audit_details(
    name: str,
    known: bool,
    args: dict[str, Any],
    data: dict[str, Any],
    plan_id: str | None,
) -> dict[str, Any]:
    """Build metadata-only audit details (never raw queries, full URLs, or excerpts)."""
    live_calls = data.get("live_calls") is True or data.get("provenance") == "live"
    details: dict[str, Any] = {
        "tool": name if known else "unknown",
        "result_class": data.get("error_class") or data.get("status"),
        "plan_id": plan_id,
        "live_calls": live_calls,
    }
    if name not in _WEB_RESEARCH_AUDIT_TOOLS:
        return details

    raw_profile = data.get("profile_id") or args.get("profile")
    profile_id = str(raw_profile).strip()[:64] if isinstance(raw_profile, str) and raw_profile.strip() else None

    raw_query = args.get("query")
    query_hash = (
        hashlib.sha256(raw_query.strip().encode("utf-8")).hexdigest()[:16]
        if name == "web_search" and isinstance(raw_query, str) and raw_query.strip()
        else None
    )

    domain = data.get("domain") if isinstance(data.get("domain"), str) else None
    if not domain and name == "web_fetch_extract" and isinstance(args.get("url"), str):
        host = (urlsplit(args["url"].strip()).hostname or "").strip().lower()
        domain = host[:120] if host else None

    result_count = data.get("hits_count")
    if not isinstance(result_count, int):
        result_count = data.get("citations_count") if isinstance(data.get("citations_count"), int) else None

    ev_status = data.get("evidence_status")
    evidence_status = str(ev_status)[:32] if isinstance(ev_status, str) and ev_status else None

    raw_rid = data.get("research_id") or args.get("research_id")
    research_id = (
        raw_rid.strip()
        if isinstance(raw_rid, str) and _RESEARCH_ID_RE.fullmatch(raw_rid.strip())
        else None
    )

    details.update(
        {
            "profile_id": profile_id,
            "query_hash": query_hash,
            "domain": domain,
            "result_count": result_count,
            "evidence_status": evidence_status,
            "research_id": research_id,
        }
    )
    return details


def _normalize_tool_arguments(
    arguments: dict[str, Any],
    *,
    name: str = "",
    schema: dict[str, Any] | None = None,
    site_canonical_url: str | None = None,
    site_aliases: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Strip ``None`` values, outer backticks, and apply safe aliases/coercions when schema is provided."""
    return _normalize_tool_arguments_for_schema(
        name,
        arguments,
        schema,
        site_canonical_url=site_canonical_url,
        site_aliases=site_aliases,
    )


_LIVE_SFTP_TRAP_TOOLS = frozenset(
    {
        "wp_list_component_tree",
        "wp_list_theme_plugin_files",
        "wp_read_theme_plugin_file",
        "wp_search_component",
        "wp_code_index",
    }
)
_LIVE_SFTP_TRAP_HINT = (
    "Live SFTP-källäsning är avstängd på denna server (AZOM_WP_FILES_SSH=0), så installerade "
    "tema-/pluginfiler kan inte läsas från filträdet. Upprepa inte källträdssökningar — inspektera "
    "live-DOM med wp_fetch_page_html och wp_inspect_element, och bygg CSS-, sid- eller "
    "produktändringar direkt i wp_open_review_workspace."
)


def _enrich_live_sftp_trap(
    name: str,
    arguments: Any,
    output: ToolOutput,
) -> ToolOutput:
    """Guide the model away from unmounted ``wp_files_mock`` lookups when live SFTP is disabled."""
    if name not in _LIVE_SFTP_TRAP_TOOLS:
        return output
    if is_mock_mode() or ssh_files_enabled():
        return output
    data = output.data
    if not isinstance(data, dict):
        return output
    if data.get("source_scope") == "workspace" or (
        isinstance(arguments, dict) and arguments.get("plan_id") is not None
    ):
        return output
    is_file_missing = data.get("ok") is False and data.get("error_class") == "FileMissing"
    is_empty_ok = data.get("ok") is True and (
        data.get("entries") == []
        or data.get("files") == []
        or data.get("hits") == []
        or data.get("matches") == []
    )
    if not (is_file_missing or is_empty_ok):
        return output
    enriched = dict(data)
    enriched["ssh_files_enabled"] = False
    enriched["recovery_tool"] = "wp_inspect_element"
    enriched["hint"] = _LIVE_SFTP_TRAP_HINT
    return ToolOutput(
        enriched,
        site_id=output.site_id,
        operation_ids=output.operation_ids,
        attachments=output.attachments,
        review_stage_plan_id=output.review_stage_plan_id,
    )


class WpAgentTools:
    """Server-side WordPress tool dispatcher with strict argument checks."""

    def __init__(self, service: WpOpsService | None = None) -> None:
        self.service = service or WpOpsService()
        self._active_mission_contract: dict[str, Any] | None = None
        self._active_chat_binding: str = ""

    def set_mission_context(
        self,
        contract: dict[str, Any] | None,
        *,
        chat_binding: str = "",
    ) -> None:
        self._active_mission_contract = dict(contract) if isinstance(contract, dict) else None
        self._active_chat_binding = str(chat_binding or "")[:120]

    def execute(
        self,
        name: str,
        arguments: Any,
        *,
        actor: str,
        sticky_site_id: str | None = None,
        channel: str = "",
        conversation_id: str = "",
        mission_contract: dict[str, Any] | None = None,
        chat_binding: str = "",
        bound_plan_id: str | None = None,
    ) -> ToolOutput:
        raw_output = self._execute(
            name,
            arguments,
            actor=actor,
            sticky_site_id=sticky_site_id,
            channel=channel,
            conversation_id=conversation_id,
            mission_contract=mission_contract,
            chat_binding=chat_binding,
            bound_plan_id=bound_plan_id,
        )
        spec_for_enrich = TOOL_REGISTRY.get(name)
        output = _enrich_invalid_tool_arguments(
            name,
            spec_for_enrich.schema if spec_for_enrich is not None else None,
            _enrich_live_sftp_trap(name, arguments, raw_output),
        )
        args = arguments if isinstance(arguments, dict) else {}
        site_id = output.site_id or args.get("site_id") or sticky_site_id
        target_id = site_id if isinstance(site_id, str) and _SITE_ID.fullmatch(site_id) else None
        plan = output.data.get("plan") if isinstance(output.data, dict) else None
        known = name in WP_TOOL_SCHEMAS or name in ALL_FILE_TOOLS
        plan_id = plan.get("plan_id") if isinstance(plan, dict) else None
        if plan_id is None and isinstance(output.data.get("plan_id"), str):
            plan_id = output.data.get("plan_id")
        data = output.data if isinstance(output.data, dict) else {}
        if target_id is None:
            raw_rid = data.get("research_id") or args.get("research_id")
            if isinstance(raw_rid, str) and _RESEARCH_ID_RE.fullmatch(raw_rid.strip()):
                target_id = raw_rid.strip()
        try:
            log_action(
                actor=actor,
                action=f"wp_agent_tool_{name}" if known else "wp_agent_tool_rejected",
                target="wp_sites",
                target_id=target_id,
                success=data.get("ok") is True,
                details=_audit_details(name, known, args, data, plan_id),
            )
        except Exception:
            return ToolOutput(_error("AuditUnavailable"), output.site_id)
        return output

    def _invalid_tool_args(
        self,
        name: str,
        schema: dict[str, Any],
        *,
        unexpected: list[str] | None = None,
        missing: list[str] | None = None,
        hint: str | None = None,
    ) -> ToolOutput:
        sorted_allowed = sorted(schema.get("properties", {}))
        required_list = list(schema.get("required", []))
        err = _error("InvalidToolArguments")
        err["allowed_arguments"] = sorted_allowed
        if required_list:
            err["required_arguments"] = required_list
        hints: list[str] = []
        if unexpected:
            err["unexpected_arguments"] = unexpected
            hints.append(f"Okända argument för {name}: {', '.join(unexpected)}.")
        if missing:
            err["missing_arguments"] = missing
            hints.append(f"Saknade obligatoriska argument för {name}: {', '.join(missing)}.")
        if hint:
            hints.append(hint)
        if unexpected or missing:
            hints.append(f"Tillåtna argument: {', '.join(sorted_allowed) or 'inga'}.")
        if hints:
            err["hint"] = " ".join(hints)
        return _enrich_invalid_tool_arguments(name, schema, ToolOutput(err))

    def _site_canonical_url_hint(
        self,
        arguments: dict[str, Any],
        *,
        sticky_site_id: str | None = None,
        actor: str | None = None,
    ) -> str | None:
        raw_sid = arguments.get("site_id")
        cand = (
            _strip_outer_backticks(raw_sid)
            if isinstance(raw_sid, str) and raw_sid.strip()
            else sticky_site_id
        )
        if not isinstance(cand, str) or not _SITE_ID.fullmatch(cand):
            if actor:
                cand = self._resolve_single_live_site(actor)
        if not isinstance(cand, str) or not _SITE_ID.fullmatch(cand):
            return None
        try:
            site_model = self._site_model(cand)
        except Exception:
            return None
        if site_model is None:
            return None
        url = str(getattr(site_model, "canonical_url", "") or "").strip()
        return url or None

    def _site_url_and_aliases_hint(
        self,
        arguments: dict[str, Any],
        *,
        sticky_site_id: str | None = None,
        actor: str | None = None,
    ) -> tuple[str | None, tuple[str, ...]]:
        raw_sid = arguments.get("site_id")
        cand = (
            _strip_outer_backticks(raw_sid)
            if isinstance(raw_sid, str) and raw_sid.strip()
            else sticky_site_id
        )
        if not isinstance(cand, str) or not _SITE_ID.fullmatch(cand):
            if actor:
                cand = self._resolve_single_live_site(actor)
        if not isinstance(cand, str) or not _SITE_ID.fullmatch(cand):
            return None, ()
        try:
            site_model = self._site_model(cand)
        except Exception:
            return None, ()
        if site_model is None:
            return None, ()
        url = str(getattr(site_model, "canonical_url", "") or "").strip() or None
        aliases = tuple(str(a) for a in (getattr(site_model, "aliases", ()) or ()) if str(a).strip())
        return url, aliases

    def _validate_and_normalize_args(
        self,
        name: str,
        arguments: dict[str, Any],
        schema: dict[str, Any],
        *,
        site_canonical_url: str | None = None,
        site_aliases: tuple[str, ...] = (),
        bound_plan_id: str | None = None,
        allow_plan_auto_bind: bool = False,
    ) -> tuple[dict[str, Any] | None, ToolOutput | None]:
        raw_kind = str(arguments.get("kind") or "").strip().lower() if isinstance(arguments, dict) else ""
        raw_slug = str(arguments.get("slug") or "").strip() if isinstance(arguments, dict) else ""
        preserve_target_conflict = False
        if (
            name == "wp_search_component"
            and isinstance(arguments, dict)
            and arguments.get("plan_id") is not None
            and ("kind" in arguments or "slug" in arguments)
            and raw_kind != "plugin"
            and "." not in raw_slug
            and "/" not in raw_slug
        ):
            try:
                plan_row = self._review_plans().get(str(arguments["plan_id"]))
            except (OSError, KeyError, TypeError, ValueError):
                plan_row = None
            if (
                plan_row is None
                or (raw_kind and raw_kind != str(plan_row.get("kind") or ""))
                or (raw_slug and raw_slug != str(plan_row.get("slug") or ""))
            ):
                preserve_target_conflict = True
        cleaned_args = _normalize_tool_arguments(
            arguments,
            name=name,
            schema=schema,
            site_canonical_url=site_canonical_url,
            site_aliases=site_aliases,
        )
        if preserve_target_conflict:
            if "kind" in arguments and arguments.get("kind") is not None:
                cleaned_args["kind"] = raw_kind or str(arguments["kind"])
            if "slug" in arguments and arguments.get("slug") is not None:
                cleaned_args["slug"] = raw_slug or str(arguments["slug"])
        allowed_keys = set(schema.get("properties", {}))
        required_list = list(schema.get("required", []))
        if (
            allow_plan_auto_bind
            and isinstance(bound_plan_id, str)
            and _REVIEW_PLAN.fullmatch(bound_plan_id.strip())
            and "plan_id" not in cleaned_args
            and ("plan_id" in required_list or "plan_id" in allowed_keys)
        ):
            cleaned_args["plan_id"] = bound_plan_id.strip().lower()
        unexpected = sorted(set(cleaned_args) - allowed_keys)
        missing = [key for key in required_list if key not in cleaned_args]
        if unexpected or missing:
            return None, self._invalid_tool_args(
                name,
                schema,
                unexpected=unexpected or None,
                missing=missing or None,
            )
        return cleaned_args, None

    def _execute(
        self,
        name: str,
        arguments: Any,
        *,
        actor: str,
        sticky_site_id: str | None = None,
        channel: str = "",
        conversation_id: str = "",
        mission_contract: dict[str, Any] | None = None,
        chat_binding: str = "",
        bound_plan_id: str | None = None,
    ) -> ToolOutput:
        if not isinstance(arguments, dict):
            return ToolOutput(_error("InvalidToolRequest"))
        spec = TOOL_REGISTRY.get(name)
        if spec is None:
            return ToolOutput(_error("InvalidToolRequest"))
        if spec.in_file_schemas:
            return self._execute_file(
                name,
                arguments,
                actor=actor,
                sticky_site_id=sticky_site_id,
                channel=channel,
                conversation_id=conversation_id,
                mission_contract=mission_contract,
                chat_binding=chat_binding,
                bound_plan_id=bound_plan_id,
            )
        eff_contract = (
            mission_contract
            if isinstance(mission_contract, dict)
            else self._active_mission_contract
        )
        eff_binding = (
            str(chat_binding or "").strip()
            or self._active_chat_binding
            or (f"{channel}:{conversation_id}" if (channel and conversation_id) else "")
        )
        site_url_hint, site_aliases_hint = self._site_url_and_aliases_hint(
            arguments, sticky_site_id=sticky_site_id, actor=actor
        )
        cleaned_args, invalid_out = self._validate_and_normalize_args(
            name,
            arguments,
            spec.schema,
            site_canonical_url=site_url_hint,
            site_aliases=site_aliases_hint,
        )
        if invalid_out is not None:
            return invalid_out
        assert cleaned_args is not None
        if not spec.requires_site:
            ctx = ToolContext(
                actor=actor,
                sticky_site_id=sticky_site_id,
                channel=channel,
                conversation_id=conversation_id,
                mission_contract=eff_contract,
                chat_binding=eff_binding,
            )
            return spec.handler(self, ctx, cleaned_args)

        site_id = cleaned_args.get("site_id", sticky_site_id)
        if site_id is None:
            site_id = self._resolve_single_live_site(actor)
        if not isinstance(site_id, str) or not _SITE_ID.fullmatch(site_id):
            return self._site_required_error(actor)

        site_result = self.service.show_site(site_id, actor=actor)
        if not site_result.ok:
            return ToolOutput(_safe_failure(site_result))
        site_record = (site_result.data or {}).get("site")
        if not isinstance(site_record, dict):
            return ToolOutput(_error("SiteUnavailable"))

        ctx = ToolContext(
            actor=actor,
            site_id=site_id,
            sticky_site_id=sticky_site_id,
            channel=channel,
            conversation_id=conversation_id,
            mission_contract=eff_contract,
            chat_binding=eff_binding,
        )
        return spec.handler(self, ctx, cleaned_args, site_result=site_result, site_record=site_record)

    def _execute_file(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        actor: str,
        sticky_site_id: str | None,
        channel: str = "",
        conversation_id: str = "",
        mission_contract: dict[str, Any] | None = None,
        chat_binding: str = "",
        bound_plan_id: str | None = None,
    ) -> ToolOutput:
        spec = TOOL_REGISTRY.get(name)
        if spec is None or not spec.in_file_schemas:
            return ToolOutput(_error("InvalidToolRequest"))
        schema = spec.schema
        eff_contract = (
            mission_contract
            if isinstance(mission_contract, dict)
            else self._active_mission_contract
        )
        eff_binding = (
            str(chat_binding or "").strip()
            or self._active_chat_binding
            or (f"{channel}:{conversation_id}" if (channel and conversation_id) else "")
        )
        site_url_hint, site_aliases_hint = self._site_url_and_aliases_hint(
            arguments, sticky_site_id=sticky_site_id, actor=actor
        )
        had_explicit_plan_arg = any(
            k in arguments and arguments.get(k) is not None
            for k in ("plan_id", "workspace_id", "review_id", "base_plan_id", "source_plan_id", "from_plan_id")
        )
        allow_auto_bind = (
            spec.plan_kind != "fe"
            and (
                "plan_id" in (schema.get("required") or [])
                or bool(spec.workspace_tool)
            )
        )
        cleaned_args, invalid_out = self._validate_and_normalize_args(
            name,
            arguments,
            schema,
            site_canonical_url=site_url_hint,
            site_aliases=site_aliases_hint,
            bound_plan_id=bound_plan_id,
            allow_plan_auto_bind=allow_auto_bind,
        )
        if invalid_out is not None:
            return invalid_out
        assert cleaned_args is not None
        auto_bound_pid = (
            cleaned_args.get("plan_id")
            if (allow_auto_bind and not had_explicit_plan_arg and isinstance(cleaned_args.get("plan_id"), str))
            else None
        )
        if "plan_id" in cleaned_args:
            plan_id = cleaned_args.get("plan_id")
            expected_plan = _FILE_PLAN if spec.plan_kind == "fe" else _REVIEW_PLAN
            if not isinstance(plan_id, str):
                return self._invalid_tool_args(name, schema, hint="plan_id måste vara en textsträng.")
            cleaned_pid = plan_id.strip().strip("`")
            if not expected_plan.fullmatch(cleaned_pid):
                return self._invalid_tool_args(name, schema, hint="Ogiltigt plan_id-format.")
            cleaned_args["plan_id"] = cleaned_pid

        if not spec.requires_site:
            ctx = ToolContext(
                actor=actor,
                sticky_site_id=sticky_site_id,
                channel=channel,
                conversation_id=conversation_id,
                mission_contract=eff_contract,
                chat_binding=eff_binding,
            )
            return _enrich_invalid_tool_arguments(name, schema, spec.handler(self, ctx, cleaned_args))

        site_id = cleaned_args.get("site_id", sticky_site_id)
        if site_id is None:
            site_id = self._resolve_single_live_site(actor)
        if not isinstance(site_id, str) or not _SITE_ID.fullmatch(site_id):
            return self._site_required_error(actor)

        resolved_workspace_site_id = ""
        pid_arg = cleaned_args.get("plan_id")
        if (
            isinstance(pid_arg, str)
            and _REVIEW_PLAN.fullmatch(pid_arg)
            and spec.plan_kind != "fe"
        ):
            resolved_site = self._resolve_paired_prod_for_plan(site_id, pid_arg)
            if resolved_site != site_id:
                site_id = resolved_site
                cleaned_args["site_id"] = resolved_site
                resolved_workspace_site_id = resolved_site

        ctx = ToolContext(
            actor=actor,
            site_id=site_id,
            sticky_site_id=sticky_site_id,
            channel=channel,
            conversation_id=conversation_id,
            mission_contract=eff_contract,
            chat_binding=eff_binding,
        )
        if spec.workspace_tool:
            res_out = spec.handler(self, ctx, cleaned_args, ops=self._review_plans())
        else:
            res_out = spec.handler(self, ctx, cleaned_args)
        if (
            auto_bound_pid
            and isinstance(res_out.data, dict)
        ):
            res_out.data["auto_bound_plan_id"] = auto_bound_pid
        if (
            resolved_workspace_site_id
            and isinstance(res_out.data, dict)
            and res_out.data.get("ok") is True
        ):
            res_out.data["resolved_workspace_site_id"] = resolved_workspace_site_id
        return _enrich_invalid_tool_arguments(name, schema, res_out)

    # --- Preserved compatibility & monkeypatch delegation hooks ---

    def _resolve_paired_prod_for_plan(self, site_id: str, plan_id: str) -> str:
        """Resolve a staging-queried wr-* plan to its paired production site when absent on staging."""
        try:
            sites = load_sites(
                getattr(self.service, "registry_path", None),
                data_dir=getattr(self.service, "data_dir", None),
            )
            cur = site_by_id(sites, site_id)
            if cur is None or cur.environment != "staging":
                return site_id
            plans = self._review_plans()
            if plans.get(plan_id, site_id=site_id) is not None:
                return site_id
            prod = paired_production_site(sites, site_id)
            if prod is not None and plans.get(plan_id, site_id=prod.id) is not None:
                return prod.id
        except Exception:
            return site_id
        return site_id

    def _site_model(self, site_id: str) -> Site | None:
        try:
            sites = load_sites(
                getattr(self.service, "registry_path", None),
                data_dir=getattr(self.service, "data_dir", None),
            )
        except Exception:
            return None
        return site_by_id(sites, site_id)

    def _resolve_single_live_site(self, actor: str) -> str | None:
        if is_mock_mode():
            return None
        try:
            listed = self.service.list_sites(actor=actor)
        except Exception:
            return None
        if not listed.ok or not isinstance(listed.data, dict):
            return None
        ids = [
            str(row["id"])
            for row in listed.data.get("sites") or []
            if isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and _SITE_ID.fullmatch(row["id"])
        ]
        return ids[0] if len(ids) == 1 else None

    def _site_required_error(self, actor: str) -> ToolOutput:
        err = _error("SiteRequired")
        available: list[str] = []
        try:
            listed = self.service.list_sites(actor=actor)
            if listed.ok and isinstance(listed.data, dict):
                for row in listed.data.get("sites") or []:
                    if isinstance(row, dict):
                        sid = row.get("id")
                        if isinstance(sid, str) and _SITE_ID.fullmatch(sid):
                            available.append(sid)
        except Exception:
            available = []
        if available:
            err["available_sites"] = available[:10]
            if len(available) == 1:
                err["hint"] = (
                    f"Ange site_id='{available[0]}' i nästa verktygsanrop (enda registrerade sajten)."
                )
            else:
                err["hint"] = (
                    f"Ange site_id (tillgängliga: {', '.join(available[:10])}) i nästa verktygsanrop."
                )
        else:
            err["recovery_tool"] = "wp_list_sites"
            err["hint"] = "Ange site_id eller kör wp_list_sites först."
        return ToolOutput(err)

    def _review_plans(self):
        from ecom_ops.wp_ops.review_plan import ReviewPlans

        return ReviewPlans(
            data_dir=self.service.data_dir,
            registry_path=self.service.registry_path,
            clock=self.service.clock,
            transport_factory=self.service.files_factory,
        )

    def _file_result(self, result: WpOpsResult, site_id: str | None) -> ToolOutput:
        if not result.ok:
            failure = _safe_failure(result)
            data = result.data or {}
            if data.get("error_class"):
                failure["error_class"] = _error_class(data.get("error_class")) or failure["error_class"]
            review_path = data.get("review_path")
            if isinstance(review_path, str) and review_path.startswith("/wp/"):
                for key in ("review_path", "plan_id", "site_id", "risk", "login_required", "status"):
                    if key not in data:
                        continue
                    if key == "status" and failure.get("status") == "denied":
                        continue
                    failure[key] = data[key]
            return ToolOutput(failure, site_id)
        data = dict(result.data or {})
        data.setdefault("ok", True)
        for hidden in ("diff", "new_text", "source", "work_text", "files", "comments"):
            data.pop(hidden, None)
        plan = data.get("plan")
        if isinstance(plan, dict):
            data["plan"] = {
                key: value for key, value in plan.items() if key not in {"path", "diff", "new_text"}
            }
        out_site = (
            data.get("site_id")
            if isinstance(data.get("site_id"), str) and _SITE_ID.fullmatch(data["site_id"])
            else site_id
        )
        return ToolOutput(data, site_id=out_site)

    def _scrub_bounded(self, site_obj: Site | None, text: Any, *, max_len: int) -> str:
        return scrub_bounded(site_obj, text, max_len=max_len)

    def _scrub_keep_newlines(self, site_obj: Site | None, text: Any, *, max_bytes: int) -> tuple[str, bool]:
        return scrub_keep_newlines(site_obj, text, max_bytes=max_bytes)

    def _site_for_preview(self, site_id: str, actor: str) -> tuple[Site | None, ToolOutput | None]:
        return site_for_preview(self, site_id, actor)

    def _workspace_product_path(self, site_id: str, plan_id: str) -> str | None:
        return workspace_product_path(self.service.data_dir, site_id, plan_id)

    @staticmethod
    def _extract_html_by_selector(raw_html: str, selector: str) -> tuple[str, int]:
        return extract_html_by_selector(raw_html, selector)

    @staticmethod
    def _strip_html_plain(value: Any) -> str:
        return strip_html_plain(value)

    @staticmethod
    def _parse_product_id(value: Any) -> int | None:
        return parse_product_id(value)

    @staticmethod
    def _parse_numeric_price(raw_price: Any) -> float | None:
        return parse_numeric_price(raw_price)

    @staticmethod
    def _normalize_pii_text(raw: str) -> str:
        return normalize_pii_text(raw)

    @staticmethod
    def _contains_real_pii(value: Any) -> bool:
        """Detect real customer PII (non-synthetic emails, Nordic phones, national IDs) in keys & values."""
        return contains_real_pii(value)

    def _workspace_parent_slug(self, site_id: str, plan_id: str, *, actor: str) -> str | None:
        return workspace_parent_slug(self, site_id, plan_id, actor=actor)

    def _read_workspace_text_files(
        self,
        site_id: str,
        plan_id: str,
        *,
        rel_prefix: str = "",
        allowed_exts: frozenset[str] | None = None,
        site_obj: Site | None = None,
    ) -> tuple[dict[str, str], bool]:
        return read_workspace_text_files(
            self,
            site_id,
            plan_id,
            rel_prefix=rel_prefix,
            allowed_exts=allowed_exts,
            site_obj=site_obj,
        )

    @staticmethod
    def _walk_component_tree(
        transport: Any,
        base_dir: str,
        *,
        max_depth: int,
        max_entries: int,
        max_woo_overrides: int = 0,
    ) -> tuple[list[str], list[dict[str, str]], list[str], bool, bool]:
        return walk_component_tree(
            transport,
            base_dir,
            max_depth=max_depth,
            max_entries=max_entries,
            max_woo_overrides=max_woo_overrides,
        )

    def _safe_site_get_json(
        self,
        site_obj: Site,
        endpoint_path: str,
        *,
        params: dict[str, Any] | None = None,
        use_wp_auth: bool = False,
        timeout: float = 10.0,
    ) -> Any | None:
        """Read-only SSRF-safe HTTPS GET to a registered site's REST endpoint."""
        from ecom_ops.integrations.wp.http_guard import fetch_site_rest_json

        return fetch_site_rest_json(
            site_obj,
            endpoint_path,
            params=params,
            use_wp_auth=use_wp_auth,
            timeout=timeout,
        )

    def _try_woo_client_read(self, site_obj: Site) -> Any | None:
        """Build a live WooCommerceClient for strictly read-only GETs when configured."""
        if not rest_reads_allowed():
            return None
        ck = (os.environ.get("WOO_CONSUMER_KEY") or "").strip()
        cs = (os.environ.get("WOO_CONSUMER_SECRET") or "").strip()
        if not ck or not cs:
            return None
        configured_base = (os.environ.get("WOO_BASE_URL") or "").strip()
        if configured_base and not _same_configured_host(site_obj.canonical_url):
            return None
        try:
            from ecom_ops.integrations.woocommerce import WooCommerceClient

            return WooCommerceClient(
                base_url=site_obj.canonical_url,
                consumer_key=ck,
                consumer_secret=cs,
                timeout=10.0,
            )
        except Exception:
            return None

    @staticmethod
    def _mock_woo_client() -> Any:
        from ecom_ops.integrations.woocommerce import client_from_env

        return client_from_env(use_mock=True)

    @staticmethod
    def _mock_wp_client() -> Any:
        from ecom_ops.integrations import wp_client_from_env

        return wp_client_from_env(use_mock=True)

    @staticmethod
    def _fetch_live_html(site_obj: Site, path: str, *, use_cache: bool = False) -> dict[str, Any]:
        from ecom_ops.integrations.wp_live_preview import fetch_live_html

        if use_cache:
            return fetch_live_html(site_obj, path, use_cache=True)
        return fetch_live_html(site_obj, path)

    @staticmethod
    def _validate_preview_path(path: str) -> str:
        from ecom_ops.integrations.wp_live_preview import validate_preview_path

        return validate_preview_path(path)

    @staticmethod
    def _allowed_site_hosts(site_host: str) -> frozenset[str]:
        from ecom_ops.integrations.wp_live_preview import _allowed_site_hosts

        return _allowed_site_hosts(site_host)

    @staticmethod
    def _static_asset_hosts() -> frozenset[str]:
        from ecom_ops.integrations.wp_live_preview import _STATIC_ASSET_HOSTS

        return _STATIC_ASSET_HOSTS

    def _list_products(self, site_id: str, arguments: dict[str, Any], *, actor: str) -> ToolOutput:
        return handle_list_products(self, ToolContext(actor=actor, site_id=site_id), arguments)

    def _get_product(self, site_id: str, arguments: dict[str, Any], *, actor: str) -> ToolOutput:
        return handle_get_product(self, ToolContext(actor=actor, site_id=site_id), arguments)

    def _list_pages(self, site_id: str, arguments: dict[str, Any], *, actor: str) -> ToolOutput:
        return handle_list_pages(self, ToolContext(actor=actor, site_id=site_id), arguments)

    def _get_page(self, site_id: str, arguments: dict[str, Any], *, actor: str) -> ToolOutput:
        return handle_get_page(self, ToolContext(actor=actor, site_id=site_id), arguments)

    def _store_plan(self, record: dict[str, Any]) -> None:
        _drift_store_plan(self.service.data_dir, record)

    def _load_plans(self) -> list[dict[str, Any]]:
        return _drift_load_plans(self.service.data_dir)

    @staticmethod
    def _read_plan_rows(path: Path) -> list[dict[str, Any]]:
        return _drift_read_plan_rows(path)
