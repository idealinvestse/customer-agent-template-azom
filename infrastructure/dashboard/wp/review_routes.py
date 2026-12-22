"""Stateless review-plan read-model, HITL action, and artifact routes."""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Callable
from typing import Any

from flask import Flask, Response, g, render_template, request, url_for

from auth import _auth_required
from support import _dashboard_context, _fmt_dt

from .common import (
    REVIEW_ID_RE,
    SITE_ID_RE,
    can_drill,
    can_read_wp,
    file_admin,
    review_http,
    review_ops,
    safe_http_url,
    safe_review_id,
    safe_variant_group,
    sanitize_draft_page,
    scrub_page_draft_meta,
    scrub_posted,
    scrub_preview_meta,
    wp_service,
)

_log = logging.getLogger("azom.dashboard.wp.review")
_ALLOWED_TRANSPORTS = frozenset({"auto", "bridge", "sftp_deploy"})
_ALLOWED_STAGING_PAGE_STATUSES = frozenset({"publish", "draft"})


def _posted_transport_mode() -> str:
    mode = (request.form.get("transport_mode") or "auto").strip().lower()
    return mode if mode in _ALLOWED_TRANSPORTS else "auto"
_PROD_UNTOUCHED_ERRORS = frozenset(
    {
        "BackupNotVerified",
        "RestoreNotInMvp",
        "StagingApprovalRequired",
        "StagingRenderVerificationRequired",
        "CriterionRejected",
        "StagingMirrorNotConfigured",
        "StagingUnsafe",
        "StagingUnprovisioned",
        "StagingDeployDisabled",
        "StagingNotDeployed",
        "StagingCanaryFailed",
        "AgentCannotSelfApproveStaging",
        "ProdPagePublishDisabled",
        "ProductionSiteRequired",
        "LiveDeployDisabled",
        "DeployKillSwitchActive",
        "DigestMismatch",
        "GlobalScopeApprovalRequired",
        "AcceptanceCriteriaUnmet",
        "PromotionPartialBlocked",
        "ProductionNotIsolated",
        "MultiArtifactPromotionRequired",
        "NoChange",
    }
)


def _is_human_reviewer() -> bool:
    actor_name = str(g.actor.get("name") or "").strip().lower()
    return bool(can_read_wp() and actor_name and actor_name != "agent")


def _sanitize_staging_observation(site_id: str, raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    return {
        "verdict": str(raw.get("verdict") or "").strip()[:30],
        "render_verified": raw.get("render_verified") is True,
        "origin_distinct": raw.get("origin_distinct") is True,
        "no_prod_redirect": raw.get("no_prod_redirect") is True,
        "readback_matched": raw.get("readback_matched") is True,
        "active_theme": scrub_posted(site_id, str(raw.get("active_theme") or "").strip())[:80],
        "evidence_source": str(raw.get("evidence_source") or "").strip()[:48],
        "verified_at": str(raw.get("verified_at") or "").strip()[:40],
        "verified_at_fmt": _fmt_dt(raw.get("verified_at")),
        "verified_by": scrub_posted(site_id, str(raw.get("verified_by") or "").strip())[:60],
        "blocking_reasons": [
            scrub_posted(site_id, str(r))[:80]
            for r in (raw.get("blocking_reasons") or [])[:10]
            if str(r).strip()
        ],
    }


def _sanitize_pending_reviews_payload(site_id: str, raw: object) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return [], "", {}
    phase = str(raw.get("evaluation_phase") or "").strip()[:32]
    obs = _sanitize_staging_observation(site_id, raw.get("staging_observation"))
    rows: list[dict[str, Any]] = []
    for item in raw.get("pending_reviews") or []:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "criterion": str(item.get("criterion") or "").strip()[:64],
                "title": scrub_posted(site_id, str(item.get("title") or "").strip())[:160],
                "earliest_phase": str(item.get("earliest_phase") or "").strip()[:24],
                "status": str(item.get("status") or "").strip()[:32],
                "ok": item.get("ok") is True,
                "actionable_now": item.get("actionable_now") is True,
                "reviewed_by": scrub_posted(site_id, str(item.get("reviewed_by") or "").strip())[:60],
                "reviewed_at_fmt": _fmt_dt(item.get("reviewed_at")),
                "invalidation_reason": str(item.get("invalidation_reason") or "").strip()[:48],
                "note": scrub_posted(site_id, str(item.get("note") or "").strip())[:240],
            }
        )
    return rows, phase, obs


def _sanitize_staging_deploy(site_id: str, raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    staging_page_url = safe_http_url(raw.get("staging_page_url"))
    preview_url = safe_http_url(raw.get("preview_url"))
    live_url = staging_page_url or preview_url
    return {
        "staging_site_id": str(raw.get("staging_site_id") or "").strip(),
        "work_sha256": str(raw.get("work_sha256") or "").strip(),
        "base_sha256": str(raw.get("base_sha256") or "").strip(),
        "change_id": str(raw.get("change_id") or "").strip(),
        "change_ids": [str(c) for c in (raw.get("change_ids") or []) if str(c).strip()],
        "transport": str(raw.get("transport") or "").strip(),
        "deployed_by": scrub_posted(site_id, str(raw.get("deployed_by") or "").strip())[:60],
        "deployed_at": str(raw.get("deployed_at") or "").strip()[:40],
        "deployed_at_fmt": _fmt_dt(raw.get("deployed_at")),
        "preview_url": preview_url,
        "staging_page_url": staging_page_url,
        "live_url": live_url,
        "staging_page_id": raw.get("staging_page_id"),
        "staging_page_status": str(raw.get("staging_page_status") or "").strip()[:30],
        "canary_ok": raw.get("canary_ok") is True,
        "canary_results": [dict(r) for r in (raw.get("canary_results") or []) if isinstance(r, dict)],
        "artifact_kinds": [str(k) for k in (raw.get("artifact_kinds") or []) if str(k).strip()],
        "safety_verified": raw.get("safety_verified") is True,
        "high_risk_warning": raw.get("high_risk_warning") is True,
        "high_risk_backup_change_id": (
            str(raw.get("high_risk_backup_change_id") or "").strip()
            if re.fullmatch(r"^chg-[a-f0-9]{12}$", str(raw.get("high_risk_backup_change_id") or "").strip())
            else ""
        ),
        "global_scope_components": [
            {
                "path": scrub_posted(site_id, str(g.get("path") or ""))[:120],
                "scope": str(g.get("scope") or "global")[:40],
                "reason": str(g.get("reason") or "")[:60],
            }
            for g in list(raw.get("global_scope_components") or [])[:10]
            if isinstance(g, dict)
        ],
    }


def _sanitize_post_deploy_verification(site_id: str, raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in {"passed", "warn", "failed"}:
        verdict = "warn"
    raw_http = raw.get("page_http_status")
    page_http = raw_http if isinstance(raw_http, int) else None
    return {
        "verdict": verdict,
        "target": str(raw.get("target") or "").strip()[:24],
        "target_site_id": str(raw.get("target_site_id") or "").strip()[:64],
        "bridge_ok": raw.get("bridge_ok") if isinstance(raw.get("bridge_ok"), bool) else None,
        "canary_passed": int(raw.get("canary_passed") or 0),
        "canary_total": int(raw.get("canary_total") or 0),
        "page_status": str(raw.get("page_status") or "").strip()[:24],
        "page_http_status": page_http,
        "page_check_status": str(raw.get("page_check_status") or "").strip()[:32],
        "change_id": (
            str(raw.get("change_id") or "").strip()
            if re.fullmatch(r"^chg-[a-f0-9]{12}$", str(raw.get("change_id") or "").strip())
            else ""
        ),
        "snapshot_recorded": bool(raw.get("snapshot_recorded")),
        "verified_at": str(raw.get("verified_at") or "").strip()[:40],
        "verified_at_fmt": _fmt_dt(raw.get("verified_at")),
        "verified_by": scrub_posted(site_id, str(raw.get("verified_by") or "").strip())[:60],
    }


def _sanitize_staging_approval(site_id: str, raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    return {
        "staging_site_id": str(raw.get("staging_site_id") or "").strip(),
        "staging_change_id": str(raw.get("staging_change_id") or "").strip(),
        "work_sha256": str(raw.get("work_sha256") or "").strip(),
        "approved_by": scrub_posted(site_id, str(raw.get("approved_by") or "").strip())[:60],
        "approved_at": str(raw.get("approved_at") or "").strip()[:40],
        "approved_at_fmt": _fmt_dt(raw.get("approved_at")),
        "note": scrub_posted(site_id, str(raw.get("note") or "").strip())[:500],
        "global_scope_confirmed": raw.get("global_scope_confirmed") is True,
    }


def _sanitize_production_promotion(site_id: str, raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    return {
        "production_site_id": str(raw.get("production_site_id") or "").strip(),
        "staging_site_id": str(raw.get("staging_site_id") or "").strip(),
        "staging_change_id": str(raw.get("staging_change_id") or "").strip(),
        "staging_approved_by": scrub_posted(site_id, str(raw.get("staging_approved_by") or "").strip())[:60],
        "staging_approved_at": str(raw.get("staging_approved_at") or "").strip()[:40],
        "staging_approved_at_fmt": _fmt_dt(raw.get("staging_approved_at")),
        "change_id": str(raw.get("change_id") or "").strip(),
        "change_ids": [str(c) for c in (raw.get("change_ids") or []) if str(c).strip()],
        "work_sha256": str(raw.get("work_sha256") or "").strip(),
        "base_sha256": str(raw.get("base_sha256") or "").strip(),
        "transport": str(raw.get("transport") or "").strip(),
        "promoted_by": scrub_posted(site_id, str(raw.get("promoted_by") or "").strip())[:60],
        "promoted_at": str(raw.get("promoted_at") or "").strip()[:40],
        "promoted_at_fmt": _fmt_dt(raw.get("promoted_at")),
        "artifact_kinds": [str(k) for k in (raw.get("artifact_kinds") or []) if str(k).strip()],
        "canary_ok": raw.get("canary_ok") is True,
        "canary_results": [dict(r) for r in (raw.get("canary_results") or []) if isinstance(r, dict)],
        "prod_page_id": raw.get("prod_page_id"),
        "prod_page_url": safe_http_url(raw.get("prod_page_url")),
        "prod_page_status": str(raw.get("prod_page_status") or "").strip()[:30],
        "high_risk_warning": raw.get("high_risk_warning") is True,
        "high_risk_backup_change_id": (
            str(raw.get("high_risk_backup_change_id") or "").strip()
            if re.fullmatch(r"^chg-[a-f0-9]{12}$", str(raw.get("high_risk_backup_change_id") or "").strip())
            else ""
        ),
        "global_scope_confirmed": raw.get("global_scope_confirmed") is True,
        "global_scope_components": [
            {
                "path": scrub_posted(site_id, str(g.get("path") or ""))[:120],
                "scope": str(g.get("scope") or "global")[:40],
                "reason": str(g.get("reason") or "")[:60],
            }
            for g in list(raw.get("global_scope_components") or [])[:10]
            if isinstance(g, dict)
        ],
    }


def _make_post_deploy_health(
    site_obj: Any,
    *,
    site_id: str,
    transport_mode: str,
    registry_path: Any,
) -> Callable[[dict[str, Any] | None], bool]:
    def _post_deploy_health(bridge_result: dict[str, Any] | None = None) -> bool:
        from ecom_ops.integrations.wp.bridge_client import (
            bridge_client_for_site,
            bridge_enabled,
        )
        from ecom_ops.wp_ops.config import is_mock_mode
        from ecom_ops.wp_ops.registry import load_sites, site_by_id

        if isinstance(bridge_result, dict):
            c_results = bridge_result.get("canary_results")
            if isinstance(c_results, list) and c_results:
                return all(
                    bool(cr.get("ok")) and not cr.get("fatal_detected")
                    for cr in c_results
                    if isinstance(cr, dict)
                )
            if bridge_result.get("http_status") is not None:
                try:
                    code = int(bridge_result["http_status"])
                    return 200 <= code < 400 and not bool(bridge_result.get("fatal_detected"))
                except (TypeError, ValueError):
                    return False

        if is_mock_mode():
            return True
        live_site = site_obj or site_by_id(load_sites(registry_path), site_id)
        if (
            live_site is not None
            and transport_mode in {"auto", "bridge"}
            and bridge_enabled()
            and bridge_client_for_site(live_site) is not None
        ):
            return True
        url = str(getattr(live_site, "canonical_url", "") or "").strip()
        if not url:
            return False
        try:
            from ecom_ops.integrations._http_guard import pinned_https_request

            status_code, _headers, _body, _final_url = pinned_https_request(
                url,
                method="GET",
                connect_timeout=5.0,
                read_timeout=10.0,
            )
            return 200 <= int(status_code) < 400
        except Exception as exc:
            _log.warning("Post-deploy health probe failed for %s: %s", site_id, type(exc).__name__)
            return False

    return _post_deploy_health


def build_live_overlay_comparison(
    live_overlay_shots: list[str],
    *,
    standalone: bool = False,
) -> dict[str, list[dict[str, str]]]:
    """Group live-overlay or standalone-page screenshots into Compare, Fokus, Desktop, and Mobil sections."""
    present = set(live_overlay_shots)
    compare_items: list[dict[str, str]] = []
    for name, label in (
        ("compare-desktop.png", "Jämförelsebild — Desktop"),
        ("compare-mobile.png", "Jämförelsebild — Mobil"),
    ):
        if name in present:
            compare_items.append({"name": name, "label": label, "role": "compare"})

    focus_items: list[dict[str, str]] = []
    focus_labels = (
        (
            ("change-desktop.png", "Dator — fokus"),
            ("focus-desktop.png", "Dator — fokus"),
            ("change-mobile.png", "Mobil — fokus"),
            ("focus-mobile.png", "Mobil — fokus"),
        )
        if standalone
        else (
            ("change-desktop.png", "Dator — markerad ändring"),
            ("focus-desktop.png", "Dator — fokus på ändringen"),
            ("change-mobile.png", "Mobil — markerad ändring"),
            ("focus-mobile.png", "Mobil — fokus på ändringen"),
        )
    )
    for name, label in focus_labels:
        if name in present:
            focus_items.append({"name": name, "label": label, "role": "focus"})

    desktop_items: list[dict[str, str]] = []
    if not standalone and "live-desktop.png" in present:
        desktop_items.append({"name": "live-desktop.png", "label": "Live (före)", "role": "live"})
    if "preview-desktop.png" in present:
        desktop_items.append(
            {
                "name": "preview-desktop.png",
                "label": "Desktop-förhandsvisning" if standalone else "Förhandsvisning (efter)",
                "role": "preview",
            }
        )

    mobile_items: list[dict[str, str]] = []
    if not standalone and "live-mobile.png" in present:
        mobile_items.append({"name": "live-mobile.png", "label": "Live (före)", "role": "live"})
    if "preview-mobile.png" in present:
        mobile_items.append(
            {
                "name": "preview-mobile.png",
                "label": "Mobil-förhandsvisning" if standalone else "Förhandsvisning (efter)",
                "role": "preview",
            }
        )

    return {
        "compare": compare_items,
        "focus": focus_items,
        "desktop": desktop_items,
        "mobile": mobile_items,
    }


def site_review_plans(
    site_id: str, *, actor: str, admin: bool, limit: int = 20
) -> list[dict[str, object]]:
    """Return recent wr-* review plans for a site via canonical ``ReviewPlans.describe_site_plans``."""
    if not can_read_wp():
        return []
    listed = review_ops().describe_site_plans(site_id, actor=actor, check_preview_html=admin)
    if not listed.ok:
        return []
    raw_plans = (listed.data or {}).get("plans") or []
    rows: list[dict[str, object]] = []
    for item in raw_plans:
        if not isinstance(item, dict):
            continue
        pid = safe_review_id(item.get("plan_id"))
        if not pid:
            continue
        summary = str(item.get("summary") or "") if admin else ""
        rows.append(
            {
                "plan_id": pid,
                "site_id": str(item.get("site_id") or site_id),
                "kind": str(item.get("kind") or ""),
                "slug": str(item.get("slug") or ""),
                "status": str(item.get("status") or ""),
                "risk": str(item.get("risk") or "low"),
                "created_at": str(item.get("created_at") or ""),
                "created_at_fmt": _fmt_dt(item.get("created_at")),
                "superseded_by": safe_review_id(item.get("superseded_by")),
                "forked_from": safe_review_id(item.get("forked_from")),
                "variant_group": safe_variant_group(item.get("variant_group")),
                "summary": summary,
                "has_interactive_preview": bool(item.get("has_preview_html")) if admin else False,
                "is_standalone_page": bool(item.get("is_standalone")),
            }
        )
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows[:limit]


def render_review(
    site_id: str,
    plan_id: str,
    *,
    error_class: str = "",
    result: dict | None = None,
    result_obj: object | None = None,
    action_name: str = "",
):
    if not REVIEW_ID_RE.fullmatch(plan_id):
        return Response("Okänd plan", 404)
    admin = file_admin()
    drill = can_drill()
    ops = review_ops()
    shown = ops.describe_plan(site_id, plan_id, actor=g.actor["name"], include_diff=admin)
    blocked = review_http(shown)
    if blocked is not None:
        return blocked
    site_display_name = site_id
    reg_site = None
    paired_staging_id = ""
    paired_staging_url = ""
    paired_prod_id = ""
    try:
        from ecom_ops.wp_ops.registry import (
            load_sites,
            paired_production_site,
            paired_staging_site,
            site_by_id,
        )

        all_sites = load_sites(ops.registry_path, data_dir=ops.data_dir)
        reg_site = site_by_id(all_sites, site_id)
        if reg_site is not None:
            if getattr(reg_site, "display_name", ""):
                site_display_name = str(reg_site.display_name)
            if reg_site.environment == "production":
                paired_prod_id = reg_site.id
                stg_site = paired_staging_site(all_sites, reg_site.id)
                if stg_site is not None:
                    paired_staging_id = stg_site.id
                    paired_staging_url = safe_http_url(stg_site.canonical_url)
            else:
                paired_staging_id = reg_site.id
                paired_staging_url = safe_http_url(reg_site.canonical_url)
                prod_site = paired_production_site(all_sites, reg_site.id)
                if prod_site is not None:
                    paired_prod_id = prod_site.id
    except Exception as exc:
        _log.warning("Registry lookup failed in render_review (%s): %s", site_id, type(exc).__name__)
        site_display_name = site_id
        reg_site = None
    payload = shown.data or {}
    plan = dict(payload.get("plan") or {})
    if not admin:
        plan["summary"] = ""
    superseded_by = safe_review_id(plan.get("superseded_by"))
    forked_from = safe_review_id(plan.get("forked_from"))
    variant_group = safe_variant_group(plan.get("variant_group"))
    plan["superseded_by"] = superseded_by
    plan["forked_from"] = forked_from
    plan["variant_group"] = variant_group

    sibling_variants: list[dict[str, object]] = []
    if variant_group:
        all_site_plans = site_review_plans(site_id, actor=g.actor["name"], admin=admin, limit=100)
        matching = [row for row in all_site_plans if row.get("variant_group") == variant_group]
        matching.sort(key=lambda r: str(r.get("created_at") or ""))
        if len(matching) > 1:
            for idx, row in enumerate(matching, start=1):
                sibling_variants.append(
                    {
                        **row,
                        "index": idx,
                        "is_current": row.get("plan_id") == plan_id,
                    }
                )

    diff = str(payload.get("diff") or "") if admin else ""
    screenshots = list(plan.get("artifacts") or []) if admin else []
    sandbox_screenshots = [name for name in screenshots if name.startswith(("base-", "work-"))]
    live_overlay_screenshots = [
        name
        for name in screenshots
        if name.startswith(("compare-", "live-", "preview-", "change-", "focus-"))
    ]
    has_interactive_preview = bool(plan.get("has_preview_html")) if admin else False
    browser_passed = any(
        isinstance(row, dict)
        and row.get("job") == "browser_smoke"
        and row.get("status") == "passed"
        and row.get("executed") is True
        for row in (plan.get("checks") or [])
    )
    has_sandbox_smoke = bool(sandbox_screenshots and browser_passed)
    has_live_overlay_preview = bool(live_overlay_screenshots)
    has_rendered_preview = has_sandbox_smoke or has_live_overlay_preview
    preview_meta = (
        scrub_preview_meta(site_id, plan.get("preview_meta"))
        if admin and (has_live_overlay_preview or has_interactive_preview)
        else {}
    )
    page_draft = scrub_page_draft_meta(site_id, plan.get("page_draft_meta")) if admin else {}
    draft_page = sanitize_draft_page(site_id, plan.get("draft_page")) if admin else {}
    if draft_page:
        plan["draft_page"] = draft_page
    is_standalone_page = (
        bool(page_draft or preview_meta.get("preview_kind") == "standalone_page")
        if admin
        else bool(plan.get("is_standalone"))
    )
    synthetic_data = bool(
        preview_meta.get("synthetic_data")
        or page_draft.get("synthetic_data")
        or is_standalone_page
    )
    live_overlay_comparison = build_live_overlay_comparison(
        live_overlay_screenshots,
        standalone=is_standalone_page,
    )
    staging_deploy = _sanitize_staging_deploy(site_id, plan.get("staging_deploy"))
    staging_approval = _sanitize_staging_approval(site_id, plan.get("staging_approval"))
    production_promotion = _sanitize_production_promotion(site_id, plan.get("production_promotion"))
    is_oscar = bool(admin and g.actor.get("is_oscar"))
    is_human_reviewer = _is_human_reviewer()
    plan_status = str(plan.get("status") or "")
    plan_work_sha = str(plan.get("work_sha256") or "")
    plan_env = str(plan.get("environment") or (reg_site.environment if reg_site is not None else ""))
    is_production_site = plan_env == "production"
    has_paired_staging = bool(paired_staging_id)
    staging_approved_exact = bool(
        plan_status == "staging_approved"
        and bool(plan_work_sha)
        and has_paired_staging
        and staging_approval.get("work_sha256") == plan_work_sha
        and staging_deploy.get("work_sha256") == plan_work_sha
        and staging_deploy.get("canary_ok") is True
        and staging_deploy.get("staging_site_id") == paired_staging_id
        and staging_approval.get("staging_site_id") == paired_staging_id
        and bool(staging_deploy.get("change_id"))
        and staging_approval.get("staging_change_id") == staging_deploy.get("change_id")
        and bool(staging_approval.get("approved_by"))
        and str(staging_approval.get("approved_by") or "").strip().lower() != "agent"
        and not superseded_by
    )
    from ecom_ops.runtime_env import allow_prod_page_publish, staging_first_required
    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    staging_svc = StagingPromotionService(
        data_dir=ops.data_dir,
        registry_path=ops.registry_path,
    )
    staging_preflight = staging_svc.staging_preflight(site_id)
    staging_env_ready = bool(staging_preflight.get("can_push"))

    effective_global_scope_components = list(staging_deploy.get("global_scope_components") or [])
    has_non_code_artifacts = False
    if admin or is_human_reviewer:
        scope_summary = staging_svc.plan_review_scope_summary(site_id, plan_id, plan)
        has_non_code_artifacts = bool(scope_summary.get("has_non_code_artifacts"))
        raw_globals = list(scope_summary.get("global_scope_components") or [])
        effective_global_scope_components = [
            {
                "path": scrub_posted(site_id, str(g.get("path") or ""))[:120],
                "scope": str(g.get("scope") or "global")[:40],
                "reason": str(g.get("reason") or "")[:60],
            }
            for g in raw_globals[:10]
            if isinstance(g, dict)
        ]
    production_ready = bool(getattr(reg_site, "production_ready", True) if reg_site is not None else True)

    can_deploy_to_staging = bool(
        is_oscar
        and has_paired_staging
        and staging_env_ready
        and plan_status in {"tests_passed", "staged", "staging_deployed"}
        and not superseded_by
    )
    can_staging_review = bool(
        is_human_reviewer
        and plan_status == "staging_deployed"
        and not superseded_by
    )
    can_promote_to_prod = bool(
        is_oscar
        and is_production_site
        and has_paired_staging
        and staging_approved_exact
        and not superseded_by
    )

    prod_page_publish_allowed = bool(allow_prod_page_publish())
    staging_first_req = bool(staging_first_required())
    has_page_draft = bool(page_draft or is_standalone_page)

    pending_criterion_reviews: list[dict[str, Any]] = []
    criterion_evaluation_phase = ""
    staging_observation_summary: dict[str, Any] = _sanitize_staging_observation(
        site_id, plan.get("staging_render_verification")
    )
    mission_status_sv: dict[str, Any] = {}
    if can_read_wp():
        try:
            pr_res = wp_service().get_pending_reviews(site_id, plan_id, actor=g.actor["name"])
            if pr_res.ok and isinstance(pr_res.data, dict):
                pending_criterion_reviews, criterion_evaluation_phase, obs_s = _sanitize_pending_reviews_payload(
                    site_id, pr_res.data
                )
                if obs_s:
                    staging_observation_summary = obs_s
        except Exception as exc:
            _log.warning("Pending criterion review lookup failed (%s): %s", plan_id, type(exc).__name__)
        try:
            sv_res = wp_service().mission_status_sv(site_id, plan_id, actor=g.actor["name"])
            if sv_res.ok and isinstance(sv_res.data, dict):
                mission_status_sv = dict(sv_res.data)
        except Exception as exc:
            _log.warning("Mission status SV lookup failed (%s): %s", plan_id, type(exc).__name__)
    can_criterion_review = bool(is_human_reviewer and not superseded_by)

    outcome = result or {}
    effective_err = error_class or str(outcome.get("error_class") or "")
    review_feedback = None
    if result_obj is not None:
        fb_cid = str(outcome.get("change_id") or "").strip()
        fb_change_url = ""
        if fb_cid and fb_cid.startswith("chg-"):
            try:
                fb_change_url = url_for("wp_change_detail", site_id=site_id, change_id=fb_cid)
            except Exception:
                fb_change_url = f"/wp/{site_id}/changes/{fb_cid}"
        review_feedback = {
            "ok": bool(getattr(result_obj, "ok", False)),
            "action": action_name,
            "message": str(getattr(result_obj, "message", "") or ""),
            "error_class": effective_err,
            "change_id": fb_cid,
            "change_url": fb_change_url,
            "production_untouched": (
                action_name
                in {"production", "deploy_staging", "staging_approve", "staging_reject", "criterion_review", "verify_deploy"}
                or effective_err in _PROD_UNTOUCHED_ERRORS
            ),
        }
    wp_research_allowed = bool(admin or drill)
    wp_research_jobs: list[dict] = []
    if wp_research_allowed:
        try:
            from research_routes import load_linked_research_jobs

            wp_research_jobs = load_linked_research_jobs(
                actor=g.actor["name"],
                target_ref=f"wp:{site_id}:{plan_id}",
                extra_ids=list(plan.get("research_ids") or []),
                limit=10,
            )
        except Exception as exc:
            _log.warning("Failed to load WP review research jobs (%s): %s", plan_id, type(exc).__name__)
            wp_research_jobs = []
    return render_template(
        "wp_review.html",
        **_dashboard_context(
            plan=plan,
            site_display_name=site_display_name,
            diff=diff,
            can_review=admin,
            can_drill=drill,
            is_oscar=is_oscar,
            is_human_reviewer=is_human_reviewer,
            is_production_site=is_production_site,
            paired_staging_id=paired_staging_id,
            paired_staging_url=paired_staging_url,
            paired_prod_id=paired_prod_id,
            has_paired_staging=has_paired_staging,
            staging_deploy=staging_deploy,
            staging_approval=staging_approval,
            production_promotion=production_promotion,
            global_scope_components=effective_global_scope_components,
            has_non_code_artifacts=has_non_code_artifacts,
            production_ready=production_ready,
            last_post_deploy_verification=_sanitize_post_deploy_verification(
                site_id, plan.get("last_post_deploy_verification")
            ),
            can_verify_deploy=bool(
                can_read_wp() and (staging_deploy or production_promotion)
            ),
            staging_approved_exact=staging_approved_exact,
            staging_preflight=staging_preflight,
            can_deploy_to_staging=can_deploy_to_staging,
            can_staging_review=can_staging_review,
            can_promote_to_prod=can_promote_to_prod,
            prod_page_publish_allowed=prod_page_publish_allowed,
            staging_first_required=staging_first_req,
            has_page_draft=has_page_draft,
            pending_criterion_reviews=pending_criterion_reviews,
            criterion_evaluation_phase=criterion_evaluation_phase,
            staging_observation_summary=staging_observation_summary,
            can_criterion_review=can_criterion_review,
            mission_status_sv=mission_status_sv,
            wp_research_allowed=wp_research_allowed,
            can_wp_research=wp_research_allowed,
            wp_research_jobs=wp_research_jobs,
            comments=list(plan.get("comments") or []),
            sandbox=dict(plan.get("sandbox") or {}),
            expires_at_fmt=_fmt_dt(plan.get("expires_at")),
            review_feedback=review_feedback,
            screenshots=sandbox_screenshots,
            sandbox_screenshots=sandbox_screenshots,
            live_overlay_screenshots=live_overlay_screenshots,
            live_overlay_comparison=live_overlay_comparison,
            preview_meta=preview_meta,
            page_draft=page_draft,
            draft_page=draft_page,
            is_standalone_page=is_standalone_page,
            synthetic_data=synthetic_data,
            has_sandbox_smoke=has_sandbox_smoke,
            has_live_overlay_preview=has_live_overlay_preview,
            has_rendered_preview=has_rendered_preview,
            has_interactive_preview=has_interactive_preview,
            superseded_by=superseded_by,
            forked_from=forked_from,
            variant_group=variant_group,
            sibling_variants=sibling_variants,
            error_class=effective_err,
            executed=outcome.get("executed") is True,
            bytes_copied=False,
            restore=str(outcome.get("restore") or ""),
            label=str(outcome.get("label") or plan.get("label") or ""),
            live_calls=False,
        ),
    )


def _posted_hashes() -> tuple[str, str]:
    return request.form.get("base_sha256") or "", request.form.get("work_sha256") or ""


def run_review_action(
    site_id: str,
    plan_id: str,
    *,
    require_fn: Callable[[], bool],
    action_name: str,
    action_fn: Callable[[Any], Any],
    default_error_class: str = "",
):
    """Shared validation, RBAC gate, execution, and re-render dispatcher for review POST routes."""
    if not REVIEW_ID_RE.fullmatch(plan_id):
        return Response("Okänd plan", 404)
    if not require_fn():
        return Response("Saknar behörighet", 403)
    result = action_fn(review_ops())
    blocked = review_http(result)
    if blocked is not None:
        return blocked
    data = result.data or {}
    return render_review(
        site_id,
        plan_id,
        error_class=str(data.get("error_class") or default_error_class),
        result=data,
        result_obj=result,
        action_name=action_name,
    )


def _post_review_push_draft(site_id: str, plan_id: str):
    if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
        return Response("Okänd plan", 404)
    if not (file_admin() and g.actor.get("is_oscar")):
        return Response("Saknar behörighet", 403)
    base, work = _posted_hashes()
    if not base.strip() or not work.strip():
        return render_review(
            site_id,
            plan_id,
            error_class="DigestMismatch",
            result={"error_class": "DigestMismatch"},
            action_name="push_draft",
        )
    raw_result = wp_service().push_page_draft(
        site_id,
        plan_id,
        actor=g.actor["name"],
        base_sha256=base,
        work_sha256=work,
    )
    if isinstance(raw_result, dict):
        ok = bool(raw_result.get("ok"))
        err_cls = str(raw_result.get("error_class") or "")
        msg = str(
            raw_result.get("message")
            or ("WordPress-utkast skapat (status=draft)." if ok else err_cls or "Kunde inte skicka utkast.")
        )
        if err_cls == "AccessDenied":
            return Response("Saknar behörighet", 403)
        if err_cls in {"UnknownSite", "UnknownPlan", "StalePlan"}:
            return Response("Okänd plan", 404)
        if err_cls == "Expired":
            return Response("Planen har gått ut", 403)

        class _DictOutcome:
            def __init__(self, ok_val: bool, message_val: str) -> None:
                self.ok = ok_val
                self.message = message_val

        return render_review(
            site_id,
            plan_id,
            error_class=err_cls if not ok else "",
            result=raw_result,
            result_obj=_DictOutcome(ok, msg),
            action_name="push_draft",
        )
    blocked = review_http(raw_result)
    if blocked is not None:
        return blocked
    data = getattr(raw_result, "data", None) or {}
    return render_review(
        site_id,
        plan_id,
        error_class=str(data.get("error_class") or ""),
        result=data,
        result_obj=raw_result,
        action_name="push_draft",
    )


def register_review_routes(app: Flask) -> None:
    @app.route("/wp/<site_id>/reviews/<plan_id>")
    @_auth_required
    def wp_review(site_id: str, plan_id: str):
        return render_review(site_id, plan_id)

    @app.route("/wp/<site_id>/reviews/<plan_id>/comment", methods=["POST"])
    @_auth_required
    def wp_review_comment(site_id: str, plan_id: str):
        return run_review_action(
            site_id,
            plan_id,
            require_fn=file_admin,
            action_name="comment",
            action_fn=lambda ops: ops.comment(
                site_id, plan_id, request.form.get("text") or "", actor=g.actor["name"]
            ),
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/staging", methods=["POST"])
    @_auth_required
    def wp_review_staging(site_id: str, plan_id: str):
        base, work = _posted_hashes()
        return run_review_action(
            site_id,
            plan_id,
            require_fn=file_admin,
            action_name="staging",
            action_fn=lambda ops: ops.approve_staging(
                site_id, plan_id, actor=g.actor["name"], base_sha256=base, work_sha256=work
            ),
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/production", methods=["POST"])
    @_auth_required
    def wp_review_production(site_id: str, plan_id: str):
        base, work = _posted_hashes()
        return run_review_action(
            site_id,
            plan_id,
            require_fn=file_admin,
            action_name="production",
            default_error_class="BackupNotVerified",
            action_fn=lambda ops: ops.request_production(
                site_id, plan_id, actor=g.actor["name"], base_sha256=base, work_sha256=work
            ),
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/checks", methods=["POST"])
    @_auth_required
    def wp_review_checks(site_id: str, plan_id: str):
        return run_review_action(
            site_id,
            plan_id,
            require_fn=can_drill,
            action_name="checks",
            action_fn=lambda ops: ops.run_checks(site_id, plan_id, actor=g.actor["name"]),
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/extend", methods=["POST"])
    @_auth_required
    def wp_review_extend(site_id: str, plan_id: str):
        return run_review_action(
            site_id,
            plan_id,
            require_fn=file_admin,
            action_name="extend",
            action_fn=lambda ops: ops.extend(site_id, plan_id, actor=g.actor["name"]),
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/push-draft", methods=["POST"])
    @_auth_required
    def wp_review_push_draft(site_id: str, plan_id: str):
        return _post_review_push_draft(site_id, plan_id)

    @app.route("/wp/<site_id>/reviews/<plan_id>/deploy-live", methods=["POST"])
    @_auth_required
    def wp_review_deploy_live(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        base, work = _posted_hashes()
        transport_mode = _posted_transport_mode()
        from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator
        from ecom_ops.wp_ops.registry import load_sites, site_by_id

        ops = review_ops()
        orch = DeployOrchestrator(
            data_dir=ops.data_dir,
            registry_path=ops.registry_path,
        )
        site_obj = site_by_id(load_sites(ops.registry_path, data_dir=ops.data_dir), site_id)
        from ecom_ops.wp_ops.models import resolve_site_canary_paths

        raw_canary = (request.form.get("canary_paths") or "").strip()
        if raw_canary:
            canary_paths = resolve_site_canary_paths(
                site_obj,
                explicit=[p.strip() for p in raw_canary.split(",")][:6],
            )
        else:
            canary_paths = resolve_site_canary_paths(site_obj)

        _post_deploy_health = _make_post_deploy_health(
            site_obj,
            site_id=site_id,
            transport_mode=transport_mode,
            registry_path=ops.registry_path,
        )

        from ecom_ops.runtime_env import staging_first_required

        confirm_global_scope = (
            (request.form.get("confirm_global_scope") or "").strip().lower()
            in {"1", "true", "yes", "on"}
        ) or (not staging_first_required())
        deploy_kwargs: dict[str, Any] = {
            "actor": g.actor["name"],
            "base_sha256": base,
            "work_sha256": work,
            "transport_mode": transport_mode,
            "health_check_fn": _post_deploy_health,
        }
        sig = inspect.signature(orch.deploy_workspace)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "canary_paths" in sig.parameters or has_varkw:
            deploy_kwargs["canary_paths"] = canary_paths
        if "confirm_global_scope" in sig.parameters or has_varkw:
            deploy_kwargs["confirm_global_scope"] = confirm_global_scope

        result = orch.deploy_workspace(
            site_id,
            plan_id,
            **deploy_kwargs,
        )
        blocked = review_http(result)
        if blocked is not None:
            return blocked
        data = result.data or {}
        return render_review(
            site_id,
            plan_id,
            error_class=str(data.get("error_class") or ""),
            result=data,
            result_obj=result,
            action_name="deploy_live",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/deploy-staging", methods=["POST"])
    @_auth_required
    def wp_review_deploy_staging(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        base, work = _posted_hashes()
        transport_mode = _posted_transport_mode()
        page_status = (request.form.get("page_status") or "publish").strip().lower()
        if page_status not in _ALLOWED_STAGING_PAGE_STATUSES:
            page_status = "publish"
        svc = wp_service()
        target_staging = None
        try:
            from ecom_ops.wp_ops.registry import load_sites, paired_staging_site, site_by_id

            all_sites = load_sites(svc.registry_path, data_dir=svc.data_dir)
            cur = site_by_id(all_sites, site_id)
            if cur is not None:
                target_staging = cur if cur.environment == "staging" else paired_staging_site(all_sites, cur.id)
        except Exception as exc:
            _log.warning("Staging target lookup failed (%s): %s", site_id, type(exc).__name__)
            target_staging = None
        health_fn = _make_post_deploy_health(
            target_staging,
            site_id=target_staging.id if target_staging is not None else site_id,
            transport_mode=transport_mode,
            registry_path=svc.registry_path,
        )
        result = svc.deploy_to_staging(
            site_id,
            plan_id,
            base_sha256=base,
            work_sha256=work,
            actor=g.actor["name"],
            transport_mode=transport_mode,
            page_status=page_status,
            health_check_fn=health_fn,
        )
        blocked = review_http(result)
        if blocked is not None:
            return blocked
        data = result.data or {}
        if result.ok and data.get("executed") is True:
            try:
                svc.verify_deployment(
                    site_id, plan_id, target="staging", actor=g.actor["name"]
                )
            except Exception as exc:
                _log.debug("Auto post-staging verify skipped (%s)", type(exc).__name__)
        return render_review(
            site_id,
            plan_id,
            error_class=str(data.get("error_class") or ""),
            result=data,
            result_obj=result,
            action_name="deploy_staging",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/staging-approve", methods=["POST"])
    @_auth_required
    def wp_review_staging_approve(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not _is_human_reviewer():
            return Response("Saknar behörighet", 403)
        work = (request.form.get("work_sha256") or "").strip()
        note = (request.form.get("note") or "").strip()
        confirm_global = (request.form.get("confirm_global_scope") or "").strip().lower() in {"1", "true", "yes", "on"}
        result = wp_service().approve_staging_review(
            site_id,
            plan_id,
            work_sha256=work,
            actor=g.actor["name"],
            note=note,
            confirm_global_scope=confirm_global,
        )
        blocked = review_http(result)
        if blocked is not None:
            return blocked
        data = result.data or {}
        return render_review(
            site_id,
            plan_id,
            error_class=str(data.get("error_class") or ""),
            result=data,
            result_obj=result,
            action_name="staging_approve",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/staging-reject", methods=["POST"])
    @_auth_required
    def wp_review_staging_reject(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not _is_human_reviewer():
            return Response("Saknar behörighet", 403)
        rollback = (request.form.get("rollback") or "").strip().lower() in {"1", "true", "yes", "on"}
        if rollback and not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        work = (request.form.get("work_sha256") or "").strip()
        note = (request.form.get("note") or "").strip()
        result = wp_service().reject_staging_review(
            site_id,
            plan_id,
            work_sha256=work,
            actor=g.actor["name"],
            note=note,
            rollback=rollback,
        )
        blocked = review_http(result)
        if blocked is not None:
            return blocked
        data = result.data or {}
        return render_review(
            site_id,
            plan_id,
            error_class=str(data.get("error_class") or ""),
            result=data,
            result_obj=result,
            action_name="staging_reject",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/criterion-review", methods=["POST"])
    @_auth_required
    def wp_review_criterion_review(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not _is_human_reviewer():
            return Response("Saknar behörighet", 403)
        criterion = (request.form.get("criterion") or "").strip()
        decision = (request.form.get("decision") or "").strip().lower()
        work = (request.form.get("work_sha256") or "").strip()
        note = (request.form.get("note") or "").strip()
        result = wp_service().record_criterion_review(
            site_id,
            plan_id,
            criterion=criterion,
            decision=decision,
            work_sha256=work,
            actor=g.actor["name"],
            note=note,
        )
        blocked = review_http(result)
        if blocked is not None:
            return blocked
        data = result.data or {}
        return render_review(
            site_id,
            plan_id,
            error_class=str(data.get("error_class") or ""),
            result=data,
            result_obj=result,
            action_name="criterion_review",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/promote-prod", methods=["POST"])
    @_auth_required
    def wp_review_promote_prod(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        base, work = _posted_hashes()
        transport_mode = _posted_transport_mode()
        publish_page = (request.form.get("publish_page") or "").strip().lower() in {"1", "true", "yes", "on"}
        confirm_global = (request.form.get("confirm_global_scope") or "").strip().lower() in {"1", "true", "yes", "on"}
        svc = wp_service()
        prod_site = None
        try:
            from ecom_ops.wp_ops.registry import load_sites, site_by_id

            prod_site = site_by_id(load_sites(svc.registry_path, data_dir=svc.data_dir), site_id)
        except Exception as exc:
            _log.warning("Prod site lookup failed (%s): %s", site_id, type(exc).__name__)
            prod_site = None
        health_fn = _make_post_deploy_health(
            prod_site,
            site_id=site_id,
            transport_mode=transport_mode,
            registry_path=svc.registry_path,
        )
        result = svc.promote_to_production(
            site_id,
            plan_id,
            base_sha256=base,
            work_sha256=work,
            actor=g.actor["name"],
            transport_mode=transport_mode,
            publish_page=publish_page,
            confirm_global_scope=confirm_global,
            health_check_fn=health_fn,
        )
        blocked = review_http(result)
        if blocked is not None:
            return blocked
        data = result.data or {}
        if result.ok and data.get("executed") is True:
            try:
                svc.verify_deployment(
                    site_id, plan_id, target="production", actor=g.actor["name"]
                )
            except Exception as exc:
                _log.debug("Auto post-prod verify skipped (%s)", type(exc).__name__)
        return render_review(
            site_id,
            plan_id,
            error_class=str(data.get("error_class") or ""),
            result=data,
            result_obj=result,
            action_name="promote_prod",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/verify-deploy", methods=["POST"])
    @_auth_required
    def wp_review_verify_deploy(site_id: str, plan_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not REVIEW_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd plan", 404)
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        result = wp_service().verify_deployment(
            site_id, plan_id, target="auto", actor=g.actor["name"]
        )
        data = result.data or {}
        err_cls = str(data.get("error_class") or "")
        if err_cls == "AccessDenied":
            return Response("Saknar behörighet", 403)
        if err_cls in {"UnknownSite", "UnknownPlan"}:
            return Response(result.message or "Okänd plan", 404)
        return render_review(
            site_id,
            plan_id,
            error_class=err_cls,
            result=data,
            result_obj=result,
            action_name="verify_deploy",
        )

    @app.route("/wp/<site_id>/reviews/<plan_id>/artifact/<name>")
    @_auth_required
    def wp_review_artifact(site_id: str, plan_id: str, name: str):
        if not REVIEW_ID_RE.fullmatch(plan_id):
            return Response("Okänd plan", 404)
        if not file_admin():
            return Response("Saknar behörighet", 403)
        path, err = review_ops().artifact_file(site_id, plan_id, name, actor=g.actor["name"])
        if err is not None or path is None:
            blocked = review_http(err) if err is not None else None
            if blocked is not None:
                return blocked
            return Response("Okänd artefakt", 404)
        return Response(
            path.read_bytes(),
            mimetype="image/png",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
