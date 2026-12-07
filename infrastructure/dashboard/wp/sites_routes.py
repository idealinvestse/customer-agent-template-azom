"""Stateless site list, detail, check, backup, restore-drill, and staging-mirror routes."""

from __future__ import annotations

import logging
from typing import Any

from flask import Flask, Response, g, redirect, render_template, request, url_for

from auth import _auth_required
from support import _dashboard_context, _flash, _flash_q, _fmt_dt

from .changes_routes import (
    _load_cached_site_payload,
    _save_cached_site_payload,
    bridge_package_info,
)
from .common import (
    SITE_ID_RE,
    can_drill,
    can_read_wp,
    can_run,
    file_admin,
    is_denied,
    redirect_site,
    review_ops,
    safe_http_url,
    safe_review_id,
    wp_service,
)
from .review_routes import site_review_plans

_log = logging.getLogger("azom.dashboard.wp.sites")
_STAGING_SAFETY_CACHE_FILE = "wp_staging_safety.json"


def _normalize_staging_safety(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    gw_raw = raw.get("payment_gateways_safe")
    if isinstance(gw_raw, dict):
        gateways_safe = bool(gw_raw.get("safe"))
        unsafe_gateways = [str(g_id) for g_id in (gw_raw.get("unsafe_gateways") or []) if str(g_id).strip()]
    else:
        gateways_safe = bool(gw_raw)
        unsafe_gateways = []
    sync_raw = raw.get("sync_metadata") if isinstance(raw.get("sync_metadata"), dict) else {}
    synced_at = str(sync_raw.get("synced_at") or "").strip()
    source_host = str(sync_raw.get("source_host") or "").strip()
    return {
        "ok": bool(raw.get("ok")),
        "safe_for_staging_deploy": bool(raw.get("safe_for_staging_deploy")),
        "wp_environment_type": str(raw.get("wp_environment_type") or "okänd"),
        "noindex_ok": bool(raw.get("noindex_ok")),
        "mail_sink_active": bool(raw.get("mail_sink_active")),
        "gateways_safe": gateways_safe,
        "unsafe_gateways": unsafe_gateways,
        "webhooks_paused": bool(raw.get("webhooks_paused")),
        "active_webhooks_count": int(raw.get("active_webhooks_count") or 0),
        "staging_guard_active": bool(raw.get("staging_guard_active")),
        "synced_at": synced_at,
        "synced_at_fmt": _fmt_dt(synced_at) if synced_at else "",
        "source_host": source_host,
        "blocking_reasons": [str(r) for r in (raw.get("blocking_reasons") or []) if str(r).strip()],
    }


def _sanitize_queue_rows(raw_rows: object, *, admin: bool) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        pid = safe_review_id(item.get("plan_id"))
        sid = str(item.get("site_id") or "").strip()
        if not pid or not SITE_ID_RE.fullmatch(sid):
            continue
        sd = item.get("staging_deploy") if isinstance(item.get("staging_deploy"), dict) else {}
        sa = item.get("staging_approval") if isinstance(item.get("staging_approval"), dict) else {}
        preview_url = safe_http_url(sd.get("staging_page_url")) or safe_http_url(sd.get("preview_url"))
        out.append(
            {
                "plan_id": pid,
                "site_id": sid,
                "kind": str(item.get("kind") or ""),
                "slug": str(item.get("slug") or ""),
                "status": str(item.get("status") or ""),
                "summary": str(item.get("summary") or "") if admin else "",
                "preview_url": preview_url,
                "staging_change_id": str(sd.get("change_id") or ""),
                "canary_ok": sd.get("canary_ok") is True if sd else None,
                "deployed_at_fmt": _fmt_dt(sd.get("deployed_at")) if sd.get("deployed_at") else "",
                "approved_by": str(sa.get("approved_by") or ""),
                "approved_at_fmt": _fmt_dt(sa.get("approved_at")) if sa.get("approved_at") else "",
            }
        )
    return out


def _staging_mirror_context(
    svc: Any,
    site_id: str,
    site: dict[str, Any] | None,
    *,
    actor: str,
    admin: bool,
) -> dict[str, Any] | None:
    if not site:
        return None
    from ecom_ops.runtime_env import (
        allow_prod_page_publish,
        env_flag,
        staging_deploy_enabled,
        staging_first_required,
        staging_safety_required,
    )
    from ecom_ops.wp_ops.config import is_mock_mode
    from ecom_ops.wp_ops.deploy_orchestrator import live_deploy_enabled
    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    preflight = StagingPromotionService(
        data_dir=svc.data_dir,
        registry_path=svc.registry_path,
    ).staging_preflight(site_id)

    if is_mock_mode():
        res = svc.staging_status(site_id, actor=actor)
        st_data = (res.data or {}) if res.ok else {}
        cached_box = _load_cached_site_payload(
            svc.data_dir, _STAGING_SAFETY_CACHE_FILE, "staging_safety", site_id
        )
        raw_safety = st_data.get("staging_safety")
        safety_error = str(st_data.get("safety_error") or "")
        if raw_safety is None and isinstance(cached_box, dict):
            raw_safety = cached_box.get("staging_safety")
            safety_error = safety_error or str(cached_box.get("safety_error") or "")
        gates = dict(st_data.get("gates") or {})
        return {
            "paired": bool(st_data.get("paired")),
            "production_site_id": str(st_data.get("production_site_id") or ""),
            "production_url": safe_http_url(st_data.get("production_url")),
            "staging_site_id": str(st_data.get("staging_site_id") or ""),
            "staging_url": safe_http_url(st_data.get("staging_url")),
            "staging_safety": _normalize_staging_safety(raw_safety),
            "safety_error": safety_error,
            "staging_mirror_state": str(st_data.get("staging_mirror_state") or preflight.get("staging_mirror_state") or ""),
            "staging_bridge_configured": bool(st_data.get("staging_bridge_configured", preflight.get("staging_bridge_configured"))),
            "unprovisioned_reason": str(st_data.get("unprovisioned_reason") or preflight.get("unprovisioned_reason") or ""),
            "missing_flags": list(preflight.get("missing_flags") or []),
            "missing_env": list(preflight.get("missing_env") or []),
            "can_push": bool(preflight.get("can_push")),
            "blocker_code": str(preflight.get("blocker_code") or ""),
            "blocker_summary": str(preflight.get("summary_sv") or ""),
            "pending_staging_review": _sanitize_queue_rows(
                st_data.get("pending_staging_review"), admin=admin
            ),
            "ready_for_promotion": _sanitize_queue_rows(
                st_data.get("ready_for_promotion"), admin=admin
            ),
            "gates": {
                "mock_mode": bool(gates.get("mock_mode", True)),
                "staging_first_required": bool(gates.get("staging_first_required", staging_first_required())),
                "staging_deploy_enabled": bool(gates.get("staging_deploy_enabled", staging_deploy_enabled())),
                "staging_safety_required": bool(gates.get("staging_safety_required", staging_safety_required())),
                "live_deploy_enabled": bool(gates.get("live_deploy_enabled", live_deploy_enabled())),
                "allow_prod_page_publish": bool(gates.get("allow_prod_page_publish", allow_prod_page_publish())),
                "deploy_kill_active": bool(gates.get("deploy_kill_active", env_flag("AZOM_WP_DEPLOY_KILL"))),
            },
        }

    # Live mode: never perform unrequested outbound HTTP on GET; render registry pairing,
    # local promotion queues, active gates, and last cached safety check from POST /staging/check.
    from ecom_ops.wp_ops.registry import (
        load_sites,
        paired_production_site,
        paired_staging_site,
        site_by_id,
    )

    prod_site = None
    staging_site = None
    try:
        all_sites = load_sites(svc.registry_path, data_dir=svc.data_dir)
        reg_site = site_by_id(all_sites, site_id)
        if reg_site is not None:
            if reg_site.environment == "production":
                prod_site = reg_site
                staging_site = paired_staging_site(all_sites, reg_site.id)
            else:
                staging_site = reg_site
                prod_site = paired_production_site(all_sites, reg_site.id)
    except Exception as exc:
        _log.warning("Staging registry lookup failed (%s): %s", site_id, type(exc).__name__)
        prod_site = None
        staging_site = None

    cached_box: dict[str, Any] = {}
    if staging_site is not None:
        cached_box = _load_cached_site_payload(
            svc.data_dir, _STAGING_SAFETY_CACHE_FILE, "staging_safety", staging_site.id
        )
    if (not cached_box) and (staging_site is None or staging_site.id != site_id):
        cached_box = _load_cached_site_payload(
            svc.data_dir, _STAGING_SAFETY_CACHE_FILE, "staging_safety", site_id
        )
    raw_safety = cached_box.get("staging_safety") if isinstance(cached_box, dict) else None
    safety_error = str(cached_box.get("safety_error") or "") if isinstance(cached_box, dict) else ""

    relevant_ids = []
    for candidate in (site_id, prod_site.id if prod_site else "", staging_site.id if staging_site else ""):
        if candidate and candidate not in relevant_ids:
            relevant_ids.append(candidate)
    raw_pending: list[dict[str, Any]] = []
    raw_ready: list[dict[str, Any]] = []
    ops = review_ops()
    seen_plan_ids: set[str] = set()
    for rel_id in relevant_ids:
        listed = ops.describe_site_plans(rel_id, actor=actor, check_preview_html=False)
        if not listed.ok:
            continue
        for item in (listed.data or {}).get("plans") or []:
            if not isinstance(item, dict) or item.get("superseded_by"):
                continue
            pid = safe_review_id(item.get("plan_id"))
            if not pid or pid in seen_plan_ids:
                continue
            st = str(item.get("status") or "")
            if st == "staging_deployed":
                seen_plan_ids.add(pid)
                raw_pending.append(item)
            elif st == "staging_approved":
                seen_plan_ids.add(pid)
                raw_ready.append(item)

    paired_val = bool(prod_site is not None and staging_site is not None)
    norm_safety = _normalize_staging_safety(raw_safety)
    if not paired_val:
        live_mirror_state = "unpaired"
    elif not preflight.get("staging_bridge_configured"):
        live_mirror_state = "unprovisioned"
    elif isinstance(norm_safety, dict) and norm_safety.get("safe_for_staging_deploy") is True:
        live_mirror_state = "live_ready"
    elif norm_safety is not None or safety_error:
        live_mirror_state = "live_blocked"
    else:
        live_mirror_state = "configured"

    return {
        "paired": paired_val,
        "production_site_id": prod_site.id if prod_site is not None else "",
        "production_url": safe_http_url(prod_site.canonical_url) if prod_site is not None else "",
        "staging_site_id": staging_site.id if staging_site is not None else "",
        "staging_url": safe_http_url(staging_site.canonical_url) if staging_site is not None else "",
        "staging_safety": norm_safety,
        "safety_error": safety_error,
        "staging_mirror_state": live_mirror_state,
        "staging_bridge_configured": bool(preflight.get("staging_bridge_configured")),
        "unprovisioned_reason": str(preflight.get("unprovisioned_reason") or ""),
        "missing_flags": list(preflight.get("missing_flags") or []),
        "missing_env": list(preflight.get("missing_env") or []),
        "can_push": bool(preflight.get("can_push")),
        "blocker_code": str(preflight.get("blocker_code") or ""),
        "blocker_summary": str(preflight.get("summary_sv") or ""),
        "pending_staging_review": _sanitize_queue_rows(raw_pending, admin=admin),
        "ready_for_promotion": _sanitize_queue_rows(raw_ready, admin=admin),
        "gates": {
            "mock_mode": False,
            "staging_first_required": staging_first_required(),
            "staging_deploy_enabled": staging_deploy_enabled(),
            "staging_safety_required": staging_safety_required(),
            "live_deploy_enabled": live_deploy_enabled(),
            "allow_prod_page_publish": allow_prod_page_publish(),
            "deploy_kill_active": env_flag("AZOM_WP_DEPLOY_KILL"),
        },
    }


def register_sites_routes(app: Flask) -> None:
    @app.route("/wp")
    @_auth_required
    def wp_sites():
        result = wp_service().list_sites(actor=g.actor["name"])
        if is_denied(result):
            return Response("Saknar behörighet", 403)
        sites = (result.data or {}).get("sites") or []
        return render_template(
            "wp_sites.html",
            **_dashboard_context(
                sites=sites,
                bridge_pkg=bridge_package_info(),
                can_admin=file_admin() and bool(g.actor.get("is_oscar")),
                error=None if result.ok else result.message,
            ),
        )

    @app.route("/wp/<site_id>")
    @_auth_required
    def wp_site_detail(site_id: str):
        svc = wp_service()
        result = svc.show_site(site_id, actor=g.actor["name"])
        if is_denied(result):
            return Response("Saknar behörighet", 403)
        if not result.ok and (result.data or {}).get("error_class") == "UnknownSite":
            return Response("Okänd webbplats", 404)
        data = result.data or {}
        site = data.get("site")
        admin = file_admin()
        review_plans = site_review_plans(site_id, actor=g.actor["name"], admin=admin) if site else []
        staging_mirror = _staging_mirror_context(
            svc, site_id, site, actor=g.actor["name"], admin=admin
        )
        wp_research_allowed = bool(admin or can_drill())
        wp_research_jobs: list[dict] = []
        if site and wp_research_allowed:
            try:
                from research_routes import load_linked_research_jobs

                site_jobs = load_linked_research_jobs(
                    actor=g.actor["name"],
                    target_ref=f"wp_site:{site_id}",
                    limit=10,
                )
                plan_jobs = load_linked_research_jobs(
                    actor=g.actor["name"],
                    target_ref_prefix=f"wp:{site_id}:",
                    limit=10,
                )
                seen_ids: set[str] = set()
                for item in [*site_jobs, *plan_jobs]:
                    jid = str(item.get("research_id") or "")
                    if jid and jid not in seen_ids:
                        seen_ids.add(jid)
                        wp_research_jobs.append(item)
                wp_research_jobs = wp_research_jobs[:10]
            except Exception as exc:
                _log.warning("Failed to load WP site research jobs (%s): %s", site_id, type(exc).__name__)
                wp_research_jobs = []
        return render_template(
            "wp_site.html",
            **_dashboard_context(
                site=site,
                checks=data.get("checks") or [],
                incidents=data.get("incidents") or [],
                backups=data.get("backups") or [],
                drills=data.get("drills") or [],
                staging_targets=data.get("staging_targets") or [],
                review_plans=review_plans,
                staging_mirror=staging_mirror,
                can_run=can_run(site),
                can_drill=can_drill(),
                can_read_wp=can_read_wp(),
                can_admin=admin and bool(g.actor.get("is_oscar")),
                wp_research_allowed=wp_research_allowed,
                can_wp_research=wp_research_allowed,
                wp_research_jobs=wp_research_jobs,
                error=None if result.ok else result.message,
            ),
        )

    @app.route("/wp/<site_id>/staging/check", methods=["POST"])
    @_auth_required
    def wp_site_staging_check(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        svc = wp_service()
        result = svc.staging_status(site_id, actor=g.actor["name"])
        if is_denied(result):
            return Response("Saknar behörighet", 403)
        if not result.ok and (result.data or {}).get("error_class") == "UnknownSite":
            return Response("Okänd webbplats", 404)
        data = result.data or {}
        safety = data.get("staging_safety")
        safety_error = str(data.get("safety_error") or "")
        stg_id = str(data.get("staging_site_id") or "")
        prod_id = str(data.get("production_site_id") or "")
        if result.ok:
            cache_entry = {
                "staging_safety": safety if isinstance(safety, dict) else None,
                "safety_error": safety_error,
            }
            cache_keys: list[str] = []
            for candidate in (site_id, stg_id, prod_id):
                if candidate and candidate not in cache_keys and SITE_ID_RE.fullmatch(candidate):
                    cache_keys.append(candidate)
            for key in cache_keys:
                _save_cached_site_payload(
                    svc.data_dir, _STAGING_SAFETY_CACHE_FILE, "staging_safety", key, cache_entry
                )
        if not result.ok:
            msg = result.message or "Kunde inte kontrollera staging-säkerhet."
            _flash(msg, "error")
            return redirect(url_for("wp_site_detail", site_id=site_id) + f"?{_flash_q(err=msg)}")
        if not data.get("paired") and not stg_id:
            msg = f"Ingen kopplad staging-kopia konfigurerad för {site_id}."
            _flash(msg, "error")
            return redirect(url_for("wp_site_detail", site_id=site_id) + f"?{_flash_q(err=msg)}")
        if isinstance(safety, dict) and safety.get("safe_for_staging_deploy") is True:
            msg = f"Staging-säkerhet OK för {stg_id or site_id} (noindex, mail_sink, betalväxlar och webhooks verifierade)."
            _flash(msg, "ok")
            return redirect(url_for("wp_site_detail", site_id=site_id) + f"?{_flash_q(msg)}")
        if str(data.get("staging_mirror_state") or "").strip().lower() == "unprovisioned":
            unprov_reason = str(data.get("unprovisioned_reason") or "ej provisionerad")
            msg = f"Staging-kopian {stg_id or site_id} är inte provisionerad ({unprov_reason})."
            _flash(msg, "error")
            return redirect(url_for("wp_site_detail", site_id=site_id) + f"?{_flash_q(err=msg)}")
        reasons = ", ".join(str(r) for r in ((safety or {}).get("blocking_reasons") or []) if str(r).strip())
        detail = reasons or safety_error or "ej verifierad"
        msg = f"Staging-säkerhet spärrad för {stg_id or site_id}: {detail}"
        _flash(msg, "error")
        return redirect(url_for("wp_site_detail", site_id=site_id) + f"?{_flash_q(err=msg)}")

    @app.route("/wp/<site_id>/check", methods=["POST"])
    @_auth_required
    def wp_site_check(site_id: str):
        result = wp_service().run_checks(site_id, actor=g.actor["name"])
        if is_denied(result):
            return Response("Saknar behörighet", 403)
        if not result.ok and (result.data or {}).get("error_class") == "UnknownSite":
            return Response("Okänd webbplats", 404)
        _flash(result.message, "ok" if result.ok else "error")
        frag = _flash_q(result.message) if result.ok else _flash_q(err=result.message)
        return redirect(url_for("wp_site_detail", site_id=site_id) + f"?{frag}")

    @app.route("/wp/<site_id>/backup", methods=["POST"])
    @_auth_required
    def wp_site_backup(site_id: str):
        result = wp_service().create_backup(site_id, actor=g.actor["name"])
        return redirect_site(site_id, result)

    @app.route("/wp/<site_id>/restore-drill", methods=["POST"])
    @_auth_required
    def wp_restore_drill(site_id: str):
        result = wp_service().restore_drill(
            request.form.get("backup_id") or "",
            target_site_id=request.form.get("target_site_id") or "",
            actor=g.actor["name"],
        )
        return redirect_site(site_id, result)
