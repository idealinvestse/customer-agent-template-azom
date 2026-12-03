"""Progress detail/outcome formatting, provenance labels, and review notices for WP tools."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS
from ecom_ops.wp_ops.review_knowledge import TEMPLATE_CONTEXTS
from ecom_ops.wp_ops.tools.registry import (
    ALL_FILE_TOOLS,
    TOOL_REGISTRY,
    WORKSPACE_TOOLS,
    WP_TOOL_NAMES,
    default_outcome,
)
from ecom_ops.wp_ops.tools.types import (
    FILE_PATH_RE,
    FILE_PLAN_RE,
    INTEL_SLUG_RE,
    PREVIEW_FOCUS_SECTIONS,
    PRODUCT_ID_RE,
    RESEARCH_ID_RE,
    REVIEW_PLAN_RE,
    SITE_ID_RE,
)
from ecom_ops.wp_ops.tools.validation import error_class_token, short_text
from ecom_ops.wp_ops.tools.workspace_io import safe_sandbox_preview_url

_PLUGIN_PLAN_RE = re.compile(r"^(?:plu|pau|plr)-[a-f0-9]{12}$")
_SEO_ID_RE = re.compile(r"^(?:seoa|seom|seos|seoc|seol)-[a-f0-9]{12}$")
_CHANGE_ID_RE = re.compile(r"^chg-[a-f0-9]{12}$")
_SEO_DETAIL_TOKENS = frozenset(
    {
        "site",
        "technical",
        "page",
        "product",
        "media",
        "links",
        "cannibalization",
        "seo_meta",
        "media_alt",
        "product_seo",
        "page_seo",
        "schema_jsonld",
    }
)
_PLUGIN_DETAIL_TOKENS = frozenset(
    {
        "single",
        "selected",
        "all",
        "policy",
        "security_only",
        "patch_only",
        "minor_safe",
        "non_critical_only",
        "disable_all",
        "custom",
        "rollback_snapshot",
        "deactivate",
        "quarantine_sftp",
        "restore_from_quarantine",
    }
)

_RESEARCH_OUTCOME_FALLBACKS: dict[str, str] = {
    "web_search": "webbsök klar",
    "web_fetch_extract": "webbsida hämtad",
    "web_research_start": "research startad",
    "web_research_status": "research-status hämtad",
    "web_research_get": "research-brief hämtad",
    "wp_workspace_attach_research": "research kopplad till arbetsyta",
}


def safe_tool_detail(
    name: str,
    arguments: dict[str, Any],
    site_id: str | None,
) -> str | None:
    """Build a safe status detail (site_id + validated path/plan_id/slug/topic). Never files_root or code."""
    parts: list[str] = []
    raw_site = arguments.get("site_id") if isinstance(arguments.get("site_id"), str) else site_id
    if isinstance(raw_site, str) and SITE_ID_RE.fullmatch(raw_site):
        parts.append(raw_site)
    if name in ALL_FILE_TOOLS or name in WP_TOOL_NAMES:
        raw_plan = arguments.get("plan_id") or arguments.get("source_plan_id") or arguments.get("base_plan_id")
        if isinstance(raw_plan, str) and (
            REVIEW_PLAN_RE.fullmatch(raw_plan)
            or FILE_PLAN_RE.fullmatch(raw_plan)
            or _PLUGIN_PLAN_RE.fullmatch(raw_plan)
            or _SEO_ID_RE.fullmatch(raw_plan)
        ):
            parts.append(raw_plan)
        for seo_key in ("audit_id", "strategy_id", "campaign_id", "package_id"):
            raw_seo = arguments.get(seo_key)
            if isinstance(raw_seo, str) and _SEO_ID_RE.fullmatch(raw_seo.strip()):
                parts.append(raw_seo.strip())
        for seo_tok_key in ("scope", "fix_type"):
            raw_tok = arguments.get(seo_tok_key)
            if isinstance(raw_tok, str) and raw_tok in _SEO_DETAIL_TOKENS:
                parts.append(raw_tok)
        raw_cid = arguments.get("change_id")
        if isinstance(raw_cid, str) and _CHANGE_ID_RE.fullmatch(raw_cid.strip()):
            parts.append(raw_cid.strip())
        raw_path = arguments.get("path")
        raw_prod_path = arguments.get("product_path")
        if isinstance(raw_path, str) and raw_path and FILE_PATH_RE.fullmatch(raw_path):
            parts.append(raw_path[:60])
        elif isinstance(raw_prod_path, str) and raw_prod_path.startswith("/") and len(raw_prod_path) <= 80:
            parts.append(raw_prod_path[:60])
        else:
            kind = arguments.get("kind")
            slug = arguments.get("slug")
            theme_slug = arguments.get("theme_slug")
            if kind in {"theme", "plugin", "mu_plugin"} and isinstance(slug, str) and INTEL_SLUG_RE.fullmatch(slug):
                parts.append(f"{kind}/{slug}")
            elif isinstance(slug, str) and INTEL_SLUG_RE.fullmatch(slug):
                parts.append(slug)
            elif isinstance(theme_slug, str) and INTEL_SLUG_RE.fullmatch(theme_slug):
                parts.append(theme_slug)
        for detail_key in ("selection_mode", "policy", "preset", "action"):
            val = arguments.get(detail_key)
            if isinstance(val, str) and val in _PLUGIN_DETAIL_TOKENS:
                parts.append(val)
        raw_pid = arguments.get("product_id")
        if type(raw_pid) is int and raw_pid > 0:
            parts.append(f"#{raw_pid}")
        elif isinstance(raw_pid, str) and PRODUCT_ID_RE.fullmatch(raw_pid.strip()):
            parts.append(f"#{raw_pid.strip()}")
        topic = arguments.get("topic")
        if isinstance(topic, str) and topic in PLAYBOOK_TOPICS:
            parts.append(topic)
        ctx = arguments.get("context")
        if isinstance(ctx, str) and ctx in TEMPLATE_CONTEXTS:
            parts.append(ctx)
        focus_sec = arguments.get("focus_section")
        if isinstance(focus_sec, str) and focus_sec.strip().lower() in PREVIEW_FOCUS_SECTIONS:
            parts.append(focus_sec.strip().lower())
        raw_rid = arguments.get("research_id")
        if isinstance(raw_rid, str) and RESEARCH_ID_RE.fullmatch(raw_rid.strip()):
            parts.append(raw_rid.strip())
        if name in {"web_search", "web_fetch_extract", "web_research_start"}:
            prof = arguments.get("profile")
            if isinstance(prof, str) and INTEL_SLUG_RE.fullmatch(prof.strip()):
                parts.append(prof.strip())
        if name == "web_fetch_extract":
            raw_url = arguments.get("url")
            if isinstance(raw_url, str) and raw_url.strip():
                host = (urlsplit(raw_url.strip()).hostname or "").strip().lower()
                if host:
                    parts.append(host[:64])
    return " · ".join(parts) if parts else None


def _safe_tool_outcome(
    name: str,
    data: dict[str, Any],
    *,
    reads: int | None = None,
) -> str:
    """Table-driven outcome formatter for registered and research tools."""
    spec = TOOL_REGISTRY.get(name)
    if spec is not None:
        return spec.outcome(data, reads)
    if name in _RESEARCH_OUTCOME_FALLBACKS:
        st = short_text(data.get("status"), 24)
        return f"{_RESEARCH_OUTCOME_FALLBACKS[name]} ({st})" if st else _RESEARCH_OUTCOME_FALLBACKS[name]
    return default_outcome(data, reads)


def safe_tool_outcome(
    name: str,
    data: dict[str, Any],
    *,
    reads: int | None = None,
) -> str:
    """Summarize a tool result in safe Swedish without source excerpts or secrets."""
    if not isinstance(data, dict):
        return "resultat mottaget"
    if data.get("ok") is not True:
        err = error_class_token(data.get("error_class")) or "ToolFailed"
        if err in {"UpstreamTimeout", "TimeoutError"}:
            timeout_s = data.get("timeout_seconds")
            if isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool) and timeout_s > 0:
                return f"tidsgräns överskriden ({int(round(timeout_s))}s)"
            return "tidsgräns överskriden — verktyget svarade inte i tid"
        if err == "ToolTimeBudgetExceeded":
            return "verktygens tidsbudget nådd"
        return err
    return _safe_tool_outcome(name, data, reads=reads)


def provenance_for(name: str, data: dict[str, Any] | None) -> str:
    payload = data if isinstance(data, dict) else {}
    if bool(payload.get("live_calls")) or payload.get("provenance") == "live":
        return "live"
    if payload.get("ssh") is True or payload.get("source") == "sftp":
        return "live·sftp"
    if payload.get("ok") is False and not is_mock_mode():
        return ""
    if name in WORKSPACE_TOOLS or name in {"wp_open_review_workspace", "wp_list_workspaces"}:
        return "arbetsyta"
    return "mock"


def file_status_detail(arguments: dict[str, Any], sticky: str | None) -> str:
    site = arguments.get("site_id") if isinstance(arguments.get("site_id"), str) else (sticky or "")
    path = arguments.get("path") if isinstance(arguments.get("path"), str) else ""
    site = site.replace("\n", " ")[:64]
    path = path.replace("\n", " ").replace("\r", " ")[:80]
    return "|".join(part for part in (site, path) if part)


def review_notice(results: list[dict[str, Any]]) -> str:
    from ecom_ops.bot.dashboard_links import review_plan_url

    entries: dict[tuple[str, str], str] = {}
    previews: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    for result in results:
        if not isinstance(result, dict):
            continue
        plan_id = result.get("plan_id")
        site = result.get("site_id") if isinstance(result.get("site_id"), str) else "sajten"
        path = result.get("review_path")
        if isinstance(path, str) and path.startswith("/wp/") and isinstance(plan_id, str):
            risk = result.get("risk") if isinstance(result.get("risk"), str) else "okänd"
            key = (site, plan_id)
            existing = entries.get(key)
            if existing is None or risk != "okänd":
                entries[key] = risk
        if isinstance(plan_id, str) and REVIEW_PLAN_RE.fullmatch(plan_id):
            pv_url = (
                result.get("preview_url")
                if isinstance(result.get("preview_url"), str) and result.get("preview_url")
                else None
            )
            pv_path = (
                result.get("preview_path")
                if isinstance(result.get("preview_path"), str) and result.get("preview_path", "").startswith("/wp/")
                else None
            )
            pv_ready = result.get("preview_html_ready") is True
            nested = result.get("preview")
            if isinstance(nested, dict):
                if pv_url is None and isinstance(nested.get("preview_url"), str) and nested.get("preview_url"):
                    pv_url = nested["preview_url"]
                if (
                    pv_path is None
                    and isinstance(nested.get("preview_path"), str)
                    and nested.get("preview_path", "").startswith("/wp/")
                ):
                    pv_path = nested["preview_path"]
                if nested.get("preview_html_ready") is True:
                    pv_ready = True
            if pv_url or pv_path or pv_ready:
                resolved_url = pv_url or safe_sandbox_preview_url(site, plan_id)
                resolved_path = pv_path or f"/wp/{site}/reviews/{plan_id}/preview"
                previews[(site, plan_id)] = (resolved_url, resolved_path)
    lines: list[str] = []
    for (site, plan_id), risk in entries.items():
        url = review_plan_url(site, plan_id)
        link = f"{url}" if url else f"/wp/{site}/reviews/{plan_id} (kräver konfigurerad HTTPS-dashboard)"
        lines.append(
            f"Granskning {plan_id} på {site}, risk {risk}. "
            f"Öppna {link}; länken kräver inloggning och är inte en behörighet. Den godkänner inget."
        )
        if (site, plan_id) in previews:
            pv_url, pv_path = previews.pop((site, plan_id))
            if pv_url:
                lines.append(f"Testa redigerad sandboxsida ({plan_id}): {pv_url}")
            elif pv_path:
                lines.append(f"Testa redigerad sandboxsida ({plan_id}): {pv_path} (kräver inloggning i dashboarden)")
    for (_site, plan_id), (pv_url, pv_path) in previews.items():
        if pv_url:
            lines.append(f"Testa redigerad sandboxsida ({plan_id}): {pv_url}")
        elif pv_path:
            lines.append(f"Testa redigerad sandboxsida ({plan_id}): {pv_path} (kräver inloggning i dashboarden)")
    return "\n".join(lines)


_REL_WP_MD_LINK_RE = re.compile(r"\[([^\]\r\n]+)\]\((/wp/[^)\s]+)\)")


def with_review_notice(content: str, results: list[dict[str, Any]]) -> str:
    cleaned = _REL_WP_MD_LINK_RE.sub(r"\1", content or "")
    notice = review_notice(results)
    if not notice:
        return cleaned
    if not cleaned.strip():
        return notice
    return f"{cleaned.rstrip()}\n\n{notice}"


def format_file_results_sv(results: list[dict[str, Any]], reason: str) -> str:
    lines = [reason]
    for result in results:
        site_id = result.get("site_id") or "sajten"
        status = result.get("status") or result.get("error_class") or "unknown"
        path = ""
        plan = result.get("plan")
        if isinstance(plan, dict):
            path = str(plan.get("relative_path") or "")
        path = path or str(result.get("directory") or "")
        suffix = f" {path}" if path else ""
        lines.append(f"Filverktyg för {site_id}{suffix}: {status}.")
    return "\n".join(lines)


def stage_plan_id(data: dict[str, Any]) -> str | None:
    plan_id = data.get("plan_id")
    if (
        data.get("approval_required") is True
        and data.get("executed") is False
        and data.get("environment") == "staging"
        and data.get("risk") != "high"
        and isinstance(plan_id, str)
        and FILE_PLAN_RE.fullmatch(plan_id)
    ):
        return plan_id
    return None


__all__ = [
    "file_status_detail",
    "format_file_results_sv",
    "provenance_for",
    "review_notice",
    "safe_sandbox_preview_url",
    "safe_tool_detail",
    "safe_tool_outcome",
    "stage_plan_id",
    "with_review_notice",
]
