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
    explicit_prov = str(payload.get("provenance") or "").strip().lower()
    if bool(payload.get("live_calls")) or explicit_prov == "live":
        return "live"
    if payload.get("ssh") is True or payload.get("source") == "sftp" or explicit_prov == "live·sftp":
        return "live·sftp"
    mock_active = is_mock_mode()
    if payload.get("ok") is False and not mock_active:
        return ""
    if not mock_active:
        if str(payload.get("staging_mirror_state") or "").strip().lower() == "unprovisioned":
            return "ej provisionerad"
        if name in WORKSPACE_TOOLS or name in {"wp_open_review_workspace", "wp_list_workspaces"}:
            return "arbetsyta"
        if explicit_prov in {"arbetsyta", "lokal", "ej provisionerad"}:
            return explicit_prov
        if explicit_prov == "config":
            return "lokal"
        return "lokal"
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
_FALSE_STAGING_READY_RE = re.compile(
    r"(?is)(?:knappen\s*['\"«»]?skicka\s+till\s+staging['\"«»]?\s*(?:är\s+(?:nu\s+)?)?(?:tillgänglig|upplåst|aktiverad|redo)|"
    r"['\"«»]?skicka\s+till\s+staging['\"«»]?\s*(?:är\s+(?:nu\s+)?)?(?:tillgänglig|upplåst|aktiverad|redo)|"
    r"du\s+kan\s+nu\s+(?:klicka\s+på\s+)?['\"«»]?skicka\s+till\s+staging['\"«»]?)"
)


def _staging_env_blocker(results: list[dict[str, Any]]) -> str:
    """Return a concise non-empty staging env blocker if any result shows staging unavailable."""
    for result in results:
        if not isinstance(result, dict):
            continue
        mirror_state = str(result.get("staging_mirror_state") or "").strip().lower()
        gates = result.get("gates") if isinstance(result.get("gates"), dict) else {}
        deploy_enabled = result.get("staging_deploy_enabled")
        if deploy_enabled is None and "staging_deploy_enabled" in gates:
            deploy_enabled = gates.get("staging_deploy_enabled")
        blocker = str(
            result.get("staging_blocker")
            or result.get("unprovisioned_reason")
            or ""
        ).strip()
        if mirror_state in {"unprovisioned", "unpaired", "live_blocked"}:
            return blocker or mirror_state
        if deploy_enabled is False:
            return blocker or "staging_deploy_disabled"
        if blocker:
            return blocker
    return ""


def with_review_notice(content: str, results: list[dict[str, Any]]) -> str:
    cleaned = _REL_WP_MD_LINK_RE.sub(r"\1", content or "")
    blocker = _staging_env_blocker(results)
    if blocker and _FALSE_STAGING_READY_RE.search(cleaned):
        cleaned = _FALSE_STAGING_READY_RE.sub(
            f"staging-kopian är ännu inte tillgänglig ({blocker})",
            cleaned,
        )
    notice = review_notice(results)
    if not notice:
        return cleaned
    if not cleaned.strip():
        return notice
    return f"{cleaned.rstrip()}\n\n{notice}"


_ERROR_CLASS_SV: dict[str, str] = {
    "PreviewPathRefused": "kassa-/varukorgssidor blockeras av PII-skyddet vid live-förhandsvisning",
    "RealPiiRefused": "utkastet innehöll möjlig persondata och blockerades",
    "InvalidToolArguments": "ogiltiga eller ofullständiga verktygsargument",
    "FileMissing": "begärd fil eller komponent hittades inte",
    "AccessDenied": "saknar behörighet för begärd åtgärd",
    "UpstreamTimeout": "tidsgräns överskriden mot sajten",
    "TimeoutError": "tidsgräns överskriden mot sajten",
    "ToolTimeBudgetExceeded": "tidsbudgeten för verktyg nåddes",
    "BridgeUnavailable": "Companion Bridge svarade inte",
    "BridgeHostMismatch": "Bridge-värdnamnet matchade inte registrerad sajt",
    "VersionsUnknown": "WordPress-/PHP-version saknas för syntetisk sandbox-smoke",
}

_CHECK_JOB_SV: dict[str, str] = {
    "php_lint": "PHP-syntax",
    "wpcs_php": "WPCS",
    "plugin_check": "plugin-check",
    "phpunit": "PHPUnit",
    "assets_lint": "CSS/JS-lint",
    "woo_static": "WooCommerce-statik",
    "browser_smoke": "sandbox-smoke",
    "egress_probe": "egress-kontroll",
    "page_draft_validate": "sidutkast",
}


def _summarize_check_result_sv(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "").strip().lower()
    checks = result.get("checks") if isinstance(result.get("checks"), list) else []
    passed_jobs: list[str] = []
    failed_jobs: list[str] = []
    unavailable_jobs: list[str] = []
    for row in checks:
        if not isinstance(row, dict):
            continue
        job = str(row.get("job") or "").strip()
        j_st = str(row.get("status") or "").strip().lower()
        if not job:
            continue
        label = _CHECK_JOB_SV.get(job, job)
        if j_st == "passed" and label not in passed_jobs:
            passed_jobs.append(label)
        elif j_st == "failed" and label not in failed_jobs:
            failed_jobs.append(label)
        elif j_st == "unavailable" and label not in unavailable_jobs:
            unavailable_jobs.append(label)

    if status == "tests_passed":
        if (
            result.get("staging_ready") is False
            or result.get("staging_deploy_enabled") is False
            or str(result.get("staging_mirror_state") or "").strip().lower()
            in {"unprovisioned", "unpaired", "live_blocked"}
        ):
            return "Kontroller: godkända i sandlådan (staging-kopian är ej aktiverad/provisionerad ännu)."
        return "Kontroller: godkända i sandlådan. Uppdragets krav granskas separat."
    if status == "tests_failed":
        if failed_jobs:
            return f"Kontroller: fel hittades i {', '.join(failed_jobs[:3])}."
        return "Kontroller: ett eller flera krav misslyckades — granska fynden i arbetsytan."
    if status == "checks_incomplete":
        if passed_jobs and unavailable_jobs:
            return (
                f"Kontroller: {', '.join(passed_jobs[:2])} OK, men host-kontroller saknas på servern "
                f"({', '.join(unavailable_jobs[:3])})."
            )
        if unavailable_jobs:
            return (
                f"Kontroller: ej kompletta eftersom host-kontroller saknas på servern "
                f"({', '.join(unavailable_jobs[:3])})."
            )
        return "Kontroller: ofullständiga (vissa serverkontroller är inte tillgängliga)."
    return ""


def format_file_results_sv(results: list[dict[str, Any]], reason: str) -> str:
    """Summarize WP tool outcomes into at most 4 concise, human-readable Swedish bullets."""
    header = (reason or "").strip() or "Sammanfattning av utförda steg:"
    if not results:
        return header

    sites: list[str] = []
    plan_ids: list[str] = []
    edited_paths: list[str] = []
    observed_work_shas: dict[str, str] = {}
    has_confirmed_edit = False
    has_preview = False
    inspected_count = 0
    latest_check_result: dict[str, Any] | None = None
    unprovisioned_staging: str = ""
    alt_staging_hint: str = ""
    unique_errors: list[str] = []

    for result in results:
        if not isinstance(result, dict):
            continue
        site = str(result.get("site_id") or "").strip()
        if site and site not in sites:
            sites.append(site)

        plan_id = str(result.get("plan_id") or "").strip()
        if plan_id and REVIEW_PLAN_RE.fullmatch(plan_id) and plan_id not in plan_ids:
            plan_ids.append(plan_id)

        cur_work_sha = str(result.get("work_sha256") or "").strip().lower()
        if plan_id and cur_work_sha:
            prev_sha = observed_work_shas.get(plan_id)
            if prev_sha is not None and prev_sha != cur_work_sha:
                has_confirmed_edit = True
            observed_work_shas[plan_id] = cur_work_sha

        plan = result.get("plan")
        is_confirmed_mutation = bool(
            result.get("ok") is True
            and (
                result.get("page_draft_saved") is True
                or result.get("design_reference_saved") is True
                or result.get("created")
                or result.get("updated")
                or result.get("replaced")
                or result.get("changed_paths")
                or int(result.get("files_changed") or 0) > 0
                or result.get("restored_files")
            )
        )
        if is_confirmed_mutation:
            has_confirmed_edit = True
        if isinstance(plan, dict) and is_confirmed_mutation:
            rel = str(plan.get("relative_path") or "").strip()
            if rel and rel not in edited_paths:
                edited_paths.append(rel)

        status = str(result.get("status") or "").strip().lower()
        if status in {"tests_passed", "checks_incomplete", "tests_failed"} or isinstance(
            result.get("checks"), list
        ):
            latest_check_result = result
        if status == "preview" or result.get("preview_html_ready") is True or result.get("screenshots"):
            has_preview = True
        if status in {"inspected", "read", "listed", "hierarchy", "ok", "built"} and result.get("ok") is True:
            inspected_count += 1

        if str(result.get("staging_mirror_state") or "").strip().lower() == "unprovisioned" or (
            result.get("staging_deploy_enabled") is False and result.get("staging_blocker")
        ):
            unprovisioned_staging = str(
                result.get("staging_url") or result.get("staging_site_id") or "staging-kopian"
            ).strip()

        if not alt_staging_hint:
            raw_hint = str(result.get("alternative_staging_hint_sv") or "").strip()
            if raw_hint:
                alt_staging_hint = raw_hint
            elif isinstance(result.get("available_staging_sites"), list) and result.get("available_staging_sites"):
                from ecom_ops.wp_ops.tools.bridge import format_provisioned_staging_alternatives_sv

                alt_staging_hint = format_provisioned_staging_alternatives_sv(result["available_staging_sites"])

        if result.get("ok") is False:
            err = error_class_token(result.get("error_class")) or ""
            if err and err not in unique_errors:
                unique_errors.append(err)

    bullets: list[str] = []
    site_label = ", ".join(sites[:2]) if sites else "sajten"

    # Bullet 1: Workspace / plans / inspection summary
    if plan_ids:
        state_bits: list[str] = []
        if has_confirmed_edit:
            state_bits.append("utkast uppdaterat")
        if edited_paths:
            state_bits.append(f"filer: {', '.join(edited_paths[:2])}")
        if has_preview:
            state_bits.append("förhandsvisning genererad")
        detail = f" ({', '.join(state_bits)})" if state_bits else ""
        bullets.append(f"• Arbetsyta på {site_label}: {', '.join(plan_ids[:3])}{detail}.")
    elif inspected_count > 0:
        bullets.append(f"• Underlag hämtat från {site_label} ({inspected_count} läs-/inspektionssteg).")

    # Bullet 2: Verification / checks status in clear Swedish
    if latest_check_result is not None:
        chk_line = _summarize_check_result_sv(latest_check_result)
        if chk_line:
            bullets.append(f"• {chk_line}")

    # Bullet 3: Staging mirror provisioning note if relevant
    if unprovisioned_staging:
        bullets.append(
            f"• Staging-kopia: {unprovisioned_staging} är registrerad men ännu inte provisionerad."
        )

    # Bullet 4: Unique blockers/errors in clear Swedish (never raw repeated error spam)
    if unique_errors:
        translated = [_ERROR_CLASS_SV.get(e, e) for e in unique_errors[:2]]
        bullets.append(f"• Hinder under körningen: {'; '.join(translated)}.")

    if not bullets:
        bullets.append(f"• Verktygskörning på {site_label} avslutad utan ytterligare ändringar.")

    body = "\n".join([header, *bullets[:4]])
    if alt_staging_hint and (
        unprovisioned_staging
        or "BridgeUnconfigured" in unique_errors
        or "StagingUnprovisioned" in unique_errors
    ):
        return f"{body}\n\n{alt_staging_hint}"
    return body


def stage_plan_id(data: dict[str, Any]) -> str | None:
    plan_id = data.get("plan_id")
    if (
        data.get("approval_required") is True
        and data.get("executed") is False
        and data.get("environment") == "staging"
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
