"""SEO Studio hub, audit, parity, deep-crawl, and drift-digest dashboard routes."""

from __future__ import annotations

import inspect
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from flask import Blueprint, Response, g, redirect, render_template, request, url_for

from auth import _auth_required, _dashboard_actor
from ecom_ops.rbac import AccessDenied
from support import _data_dir, _flash, _fmt_dt, _is_mock, _safe_exc_text

from . import common
from .common import (
    _VALID_SCOPES,
    SEO_AUDIT_ID_RE,
    _can_read,
    _decorate_fix_batches,
    _decorate_fix_plans,
    _decorate_timestamps,
    _forbidden,
    _is_denied_result,
    _load_seo_research_jobs,
    _load_sites_list,
    _parse_market,
    _resolve_site_filter,
    _resolve_site_id,
    _safe_seo_next,
    _safe_service_call,
    _seo_common_ctx,
    _site_default_market,
)

_log = logging.getLogger("azom.dashboard.seo.audit")


def _seo_panel_cache_path():
    return _data_dir() / "seo_panel_cache.json"


def _load_seo_panel_cache(site_id: str, key: str) -> dict[str, Any]:
    path = _seo_panel_cache_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        site_map = raw.get(site_id) if isinstance(raw, dict) else None
        entry = site_map.get(key) if isinstance(site_map, dict) else None
        if not isinstance(entry, dict):
            return {}
        if bool(entry.get("mock_mode")) != bool(_is_mock()):
            return {}
        payload = entry.get("payload")
        return dict(payload) if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        _log.warning("Failed to load seo_panel_cache (%s): %s", key, type(exc).__name__)
        return {}


def _save_seo_panel_cache(site_id: str, key: str, payload: dict[str, Any]) -> None:
    path = _seo_panel_cache_path()
    try:
        from ecom_ops.wp_ops.locks import advisory_file_lock

        path.parent.mkdir(parents=True, exist_ok=True)
        with advisory_file_lock(path.with_suffix(".json.lock"), mode=0o600):
            existing: dict[str, Any] = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing = loaded
                except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                    _log.warning("Resetting corrupt seo_panel_cache: %s", type(exc).__name__)
                    existing = {}
            site_map = existing.get(site_id)
            if not isinstance(site_map, dict):
                site_map = {}
            site_map[key] = {"mock_mode": bool(_is_mock()), "payload": payload}
            existing[site_id] = site_map
            text = json.dumps(existing, indent=2, ensure_ascii=False, default=str)
            fd, tmp_name = tempfile.mkstemp(prefix=".seo_panel_cache.", suffix=".tmp", dir=str(path.parent))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(tmp_path, path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
    except Exception as exc:
        _log.warning("Failed to save seo_panel_cache (%s): %s", key, type(exc).__name__)


def _load_recent_seo_changes(site_id: str, *, limit: int = 8) -> list[dict[str, Any]]:
    try:
        from ecom_ops.wp_ops.change_ledger import ChangeLedger

        rows = ChangeLedger(data_dir=_data_dir()).list_changes(site_id, limit=40)
        seo_rows: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("category") or "") in {"seo_meta", "media_alt"}:
                copy = dict(row)
                copy["created_at_fmt"] = _fmt_dt(copy.get("created_at"))
                seo_rows.append(copy)
            if len(seo_rows) >= limit:
                break
        return seo_rows
    except Exception as exc:
        _log.warning("Failed to load recent SEO changes for %s: %s", site_id, type(exc).__name__)
        return []


def _load_drift_digest(
    site_id: str,
    actor: str,
    *,
    days: int = 7,
    gsc_result: dict[str, Any] | None = None,
    parity_result: dict[str, Any] | None = None,
    include_live_probes: bool = True,
) -> dict[str, Any]:
    try:
        from ecom_ops.seo.digest import build_seo_plugin_drift_digest

        kwargs: dict[str, Any] = {
            "actor": actor,
            "days": days,
            "data_dir": _data_dir(),
        }
        sig = inspect.signature(build_seo_plugin_drift_digest)
        if "gsc_result" in sig.parameters and gsc_result is not None:
            kwargs["gsc_result"] = gsc_result
        if "parity_result" in sig.parameters and parity_result is not None:
            kwargs["parity_result"] = parity_result
        if "include_live_probes" in sig.parameters:
            kwargs["include_live_probes"] = include_live_probes
        res = build_seo_plugin_drift_digest(site_id, **kwargs)
        return dict(res) if isinstance(res, dict) else {}
    except Exception as exc:
        _log.warning("Failed to build SEO drift digest for %s: %s", site_id, type(exc).__name__)
        return {}


def _build_gsc_note(audits: list[dict[str, Any]], gsc_data: dict[str, Any]) -> str:
    gsc_status = gsc_data.get("gsc_status") if isinstance(gsc_data.get("gsc_status"), dict) else {}
    mode = str(gsc_status.get("mode") or ("mock" if _is_mock() else "")).lower()
    if gsc_status.get("connected") or mode == "live":
        return (
            "Google Search Console (GSC) är anslutet i skrivskyddat läge (webmasters.readonly). "
            "Strike-distance quick-wins och låg-CTR-signaler kombineras med WordPress/WooCommerce, Bridge, GA4 och Ads."
        )
    if mode == "mock" or gsc_data.get("ok"):
        return (
            "Google Search Console (GSC) körs i mock-läge (AZOM_USE_MOCK=1). "
            "Signaler för strike-distance quick-wins bygger på offline-fixtures + WordPress/WooCommerce + Azom Ops Bridge + GA4 + Google Ads."
        )
    if audits and audits[0].get("gsc_note"):
        return str(audits[0].get("gsc_note"))
    return (
        "Google Search Console (GSC) är inte anslutet ännu. "
        "Signaler och rekommendationer bygger på WordPress/WooCommerce + Azom Ops Bridge + GA4 + Google Ads + Web Research."
    )


def _compute_hub_kpis(
    audits: list[dict[str, Any]],
    fix_plans: list[dict[str, Any]],
    strategies: list[dict[str, Any]],
    campaigns: list[dict[str, Any]],
    link_packages: list[dict[str, Any]],
) -> dict[str, Any]:
    latest = audits[0] if audits else None
    latest_score: int | None = None
    latest_grade = ""
    critical_findings = 0
    missing_alt = 0

    if isinstance(latest, dict):
        raw_score = latest.get("score")
        if isinstance(raw_score, (int, float)):
            latest_score = int(raw_score)
        latest_grade = str(latest.get("grade") or "")
        summary = latest.get("summary") if isinstance(latest.get("summary"), dict) else {}
        issues = latest.get("issues") if isinstance(latest.get("issues"), list) else []
        if "critical" in summary or "high" in summary:
            critical_findings = int(summary.get("critical") or 0) + int(summary.get("high") or 0)
        else:
            critical_findings = sum(
                1
                for iss in issues
                if isinstance(iss, dict)
                and str(iss.get("severity") or "").lower() in {"critical", "high", "error"}
            )
        media = latest.get("media") if isinstance(latest.get("media"), dict) else {}
        if "missing_alt_count" in media:
            missing_alt = int(media.get("missing_alt_count") or 0)
        elif "missing_alt" in summary:
            missing_alt = int(summary.get("missing_alt") or 0)
        elif isinstance(media.get("missing_alt"), list):
            missing_alt = len(media["missing_alt"])
        elif isinstance(media.get("items"), list):
            missing_alt = sum(
                1
                for m in media["items"]
                if isinstance(m, dict) and not str(m.get("alt_text") or "").strip()
            )

    pending_fixes = sum(
        1
        for fp in fix_plans
        if isinstance(fp, dict) and str(fp.get("status") or "pending").lower() == "pending"
    )
    ready_links = sum(
        1
        for lp in link_packages
        if isinstance(lp, dict) and str(lp.get("status") or "").lower() == "ready_for_review"
    )
    approved_links = sum(
        1
        for lp in link_packages
        if isinstance(lp, dict)
        and str(lp.get("status") or "").lower()
        in {"approved_for_manual_order", "ordered_external", "delivered"}
    )
    return {
        "latest_audit_id": str(latest.get("audit_id") or "") if isinstance(latest, dict) else "",
        "latest_score": latest_score,
        "latest_grade": latest_grade,
        "critical_findings": critical_findings,
        "missing_alt": missing_alt,
        "strategies_count": len(strategies),
        "campaigns_count": len(campaigns),
        "link_packages_count": len(link_packages),
        "ready_links_count": ready_links,
        "approved_links_count": approved_links,
        "pending_fixes_count": pending_fixes,
    }


def _render_seo_hub(
    *,
    actor_obj: Any,
    active_section: str = "hub",
    digest_focus: bool = False,
):
    sites = _load_sites_list()
    requested_site = (request.args.get("site") or "").strip().lower()
    selected_site = _resolve_site_id(sites, requested_site)
    site_filter = _resolve_site_filter(sites, requested_site)

    svc = common._seo_service()
    actor_name = g.actor["name"]
    audits = _decorate_timestamps(svc.list_audits(site_id=site_filter, limit=20))
    fix_plans = _decorate_fix_plans(svc.list_fix_plans(site_id=site_filter, limit=30))
    raw_batches = _safe_service_call(
        svc, "list_fix_batches", site_id=site_filter, limit=20, default=[]
    )
    fix_batches = _decorate_fix_batches(raw_batches if isinstance(raw_batches, list) else [])
    strategies = _decorate_timestamps(svc.list_strategies(site_id=site_filter, limit=20))
    campaigns = _decorate_timestamps(svc.list_campaigns(site_id=site_filter, limit=20))
    link_packages = _decorate_timestamps(svc.list_link_packages(site_id=site_filter, limit=20))
    kpis = _compute_hub_kpis(audits, fix_plans, strategies, campaigns, link_packages)
    kpis["pending_batches_count"] = sum(
        1
        for fb in fix_batches
        if isinstance(fb, dict) and str(fb.get("status") or "pending").lower() == "pending"
    )
    research_jobs = _load_seo_research_jobs(actor_name)

    selected_market = _site_default_market(sites, selected_site)
    gsc_fn = getattr(svc, "get_gsc_quick_wins", None)
    gsc_kwargs: dict[str, Any] = {"days": 28, "actor": actor_name}
    if callable(gsc_fn):
        try:
            gsc_params = inspect.signature(gsc_fn).parameters
            if "market" in gsc_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in gsc_params.values()
            ):
                gsc_kwargs["market"] = selected_market
        except (TypeError, ValueError) as exc:
            _log.debug("gsc_quick_wins signature check skipped: %s", type(exc).__name__)
    gsc_data = _safe_service_call(
        svc, "get_gsc_quick_wins", selected_site, default={}, **gsc_kwargs
    )
    if not isinstance(gsc_data, dict):
        gsc_data = {}

    audit_diff = _safe_service_call(
        svc, "diff_audits", selected_site, actor=actor_name, default={}
    )
    if not isinstance(audit_diff, dict):
        audit_diff = {}

    parity_data = _load_seo_panel_cache(selected_site, "parity")
    if not parity_data and _is_mock():
        p_res = _safe_service_call(
            svc, "run_nordic_parity", selected_site, actor=actor_name, default={}
        )
        if isinstance(p_res, dict) and p_res.get("ok"):
            parity_data = p_res

    deep_crawl_data = _load_seo_panel_cache(selected_site, "deep_crawl")

    raw_days = request.args.get("days")
    try:
        digest_days = max(1, min(int(raw_days), 90)) if raw_days else 7
    except ValueError:
        digest_days = 7
    is_registered_site = selected_site in {s["id"] for s in sites}
    if is_registered_site:
        if digest_focus or _is_mock():
            digest_data = _load_drift_digest(
                selected_site,
                actor_name,
                days=digest_days,
                gsc_result=gsc_data,
                parity_result=parity_data or None,
                include_live_probes=True,
            )
            if digest_data and not _is_mock():
                _save_seo_panel_cache(selected_site, "digest", digest_data)
        else:
            digest_data = _load_seo_panel_cache(selected_site, "digest")
            if not digest_data:
                digest_data = _load_drift_digest(
                    selected_site,
                    actor_name,
                    days=digest_days,
                    gsc_result=gsc_data,
                    parity_result=parity_data or None,
                    include_live_probes=False,
                )
    else:
        digest_data = {}
    recent_seo_changes = (
        _load_recent_seo_changes(selected_site, limit=8) if is_registered_site else []
    )
    gsc_note = _build_gsc_note(audits, gsc_data)

    return render_template(
        "seo/hub.html",
        **_seo_common_ctx(
            active_section=active_section,
            sites=sites,
            selected_site=selected_site,
            actor_obj=actor_obj,
            audits=audits,
            fix_plans=fix_plans,
            fix_batches=fix_batches,
            strategies=strategies,
            campaigns=campaigns,
            link_packages=link_packages,
            kpis=kpis,
            gsc_note=gsc_note,
            gsc_data=gsc_data,
            audit_diff=audit_diff,
            parity_data=parity_data,
            deep_crawl_data=deep_crawl_data,
            digest_data=digest_data,
            digest_focus=digest_focus,
            recent_seo_changes=recent_seo_changes,
            seo_research_jobs=research_jobs,
        ),
    )


def register_audit_routes(bp: Blueprint) -> None:
    """Register SEO hub, digest, parity, deep-crawl, and audit routes on ``bp``."""

    @bp.route("/seo", methods=["GET"])
    @_auth_required
    def seo_hub():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        return _render_seo_hub(actor_obj=actor_obj, active_section="hub", digest_focus=False)

    @bp.route("/seo/digest", methods=["GET"])
    @_auth_required
    def seo_digest():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        fmt = (request.args.get("format") or "").strip().lower()
        if fmt == "json" or (
            request.accept_mimetypes.best == "application/json"
            and "text/html" not in str(request.headers.get("Accept") or "")
        ):
            sites = _load_sites_list()
            selected_site = _resolve_site_id(sites, request.args.get("site"))
            raw_days = request.args.get("days")
            try:
                days = max(1, min(int(raw_days), 90)) if raw_days else 7
            except ValueError:
                days = 7
            payload = _load_drift_digest(selected_site, g.actor["name"], days=days)
            if not payload:
                payload = {
                    "ok": False,
                    "site_id": selected_site,
                    "message": "Drift-digest är inte tillgänglig ännu.",
                }
            return Response(
                json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                mimetype="application/json",
                headers={"Cache-Control": "no-store"},
            )
        return _render_seo_hub(actor_obj=actor_obj, active_section="digest", digest_focus=True)

    @bp.route("/seo/parity", methods=["GET", "POST"])
    @_auth_required
    def seo_run_parity():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        if request.method == "GET":
            return _render_seo_hub(actor_obj=actor_obj, active_section="hub", digest_focus=False)

        sites = _load_sites_list()
        site_id = _resolve_site_id(sites, request.form.get("site_id"))
        fallback = url_for("seo.seo_hub", site=site_id)
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        svc = common._seo_service()
        fn = getattr(svc, "run_nordic_parity", None)
        if not callable(fn):
            _flash("Nordisk SE/NO/DK-paritetskontroll är inte tillgänglig.", "error")
            return redirect(next_url)
        try:
            res = fn(site_id=site_id, actor=g.actor["name"])
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Paritetskontroll misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)
        if not isinstance(res, dict) or not res.get("ok"):
            if _is_denied_result(res):
                return _forbidden()
            _flash(str((res or {}).get("message") or "Paritetskontroll misslyckades."), "error")
            return redirect(next_url)
        _save_seo_panel_cache(site_id, "parity", res)
        issue_n = len(res.get("issues") or [])
        markets = ", ".join(str(m).upper() for m in (res.get("markets") or [])) or "SE/NO/DK"
        _flash(f"Nordisk paritetskontroll ({markets}) klar — {issue_n} avvikelser identifierade.", "ok")
        return redirect(next_url)

    @bp.route("/seo/deep-crawl", methods=["POST"])
    @_auth_required
    def seo_run_deep_crawl():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        site_id = _resolve_site_id(sites, request.form.get("site_id"))
        fallback = url_for("seo.seo_hub", site=site_id)
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        try:
            max_pages = max(1, min(int(request.form.get("max_pages") or 10), 25))
        except ValueError:
            max_pages = 10
        svc = common._seo_service()
        fn = getattr(svc, "run_deep_crawl", None)
        if not callable(fn):
            _flash("Djup flersidig crawl är inte tillgänglig.", "error")
            return redirect(next_url)
        crawl_kwargs: dict[str, Any] = {
            "site_id": site_id,
            "max_pages": max_pages,
            "actor": g.actor["name"],
        }
        try:
            crawl_params = inspect.signature(fn).parameters
            if "market" in crawl_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in crawl_params.values()
            ):
                crawl_kwargs["market"] = _site_default_market(sites, site_id)
        except (TypeError, ValueError) as exc:
            _log.debug("run_deep_crawl signature check skipped: %s", type(exc).__name__)
        try:
            res = fn(**crawl_kwargs)
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Djup crawl misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)
        if not isinstance(res, dict) or not res.get("ok"):
            if _is_denied_result(res):
                return _forbidden()
            _flash(str((res or {}).get("message") or "Djup crawl misslyckades."), "error")
            return redirect(next_url)
        _save_seo_panel_cache(site_id, "deep_crawl", res)
        crawled_n = len(res.get("crawled") or [])
        issues_n = len(res.get("issues") or [])
        _flash(f"Djup crawl klar — {crawled_n} sidor kontrollerade, {issues_n} tekniska fynd.", "ok")
        return redirect(next_url)

    @bp.route("/seo/audit", methods=["POST"])
    @_auth_required
    def seo_run_audit():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        site_id = _resolve_site_id(sites, request.form.get("site_id"))
        scope = (request.form.get("scope") or "site").strip().lower()
        if scope not in _VALID_SCOPES:
            scope = "site"
        market = _parse_market(request.form.get("market"), sites=sites, site_id=site_id)
        path = (request.form.get("path") or "/").strip() or "/"
        target_id = (request.form.get("target_id") or "").strip() or None

        try:
            res = common._seo_service().run_audit(
                site_id=site_id,
                actor=g.actor["name"],
                scope=scope,
                target_id=target_id,
                path=path,
                market=market,
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"SEO-audit misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(url_for("seo.seo_hub"))

        if not res.get("ok"):
            if _is_denied_result(res):
                return _forbidden()
            _flash(str(res.get("message") or "SEO-audit misslyckades."), "error")
            return redirect(url_for("seo.seo_hub"))

        audit_id = str(res.get("audit_id") or "")
        score = res.get("score")
        grade = res.get("grade") or ""
        _flash(f"SEO-audit {audit_id} klar — poäng {score}/100 ({grade}).", "ok")
        if SEO_AUDIT_ID_RE.fullmatch(audit_id):
            return redirect(url_for("seo.seo_audit_detail", audit_id=audit_id))
        return redirect(url_for("seo.seo_hub"))

    @bp.route("/seo/audit/<audit_id>", methods=["GET"])
    @_auth_required
    def seo_audit_detail(audit_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        if not SEO_AUDIT_ID_RE.fullmatch(str(audit_id or "")):
            return Response("Okänd SEO-audit", 404)

        svc = common._seo_service()
        audit = svc.get_audit(audit_id)
        if not audit:
            return Response("SEO-audit hittades inte", 404)

        audit_view = dict(audit)
        audit_view["created_at_fmt"] = _fmt_dt(audit_view.get("created_at"))
        sites = _load_sites_list()
        site_id = str(audit_view.get("site_id") or _resolve_site_id(sites, None))
        site_meta = next((s for s in sites if s["id"] == site_id), {})
        fix_plans = _decorate_fix_plans(svc.list_fix_plans(site_id=site_id, limit=20))
        raw_batches = _safe_service_call(
            svc, "list_fix_batches", site_id=site_id, limit=10, default=[]
        )
        fix_batches = _decorate_fix_batches(raw_batches if isinstance(raw_batches, list) else [])
        audit_diff = _safe_service_call(
            svc,
            "diff_audits",
            site_id,
            latest_audit_id=audit_id,
            actor=g.actor["name"],
            default={},
        )
        if not isinstance(audit_diff, dict):
            audit_diff = {}
        research_jobs = _load_seo_research_jobs(g.actor["name"], target_ref=f"seo:audit:{audit_id}")

        return render_template(
            "seo/audit_detail.html",
            **_seo_common_ctx(
                active_section="hub",
                sites=sites,
                selected_site=site_id,
                actor_obj=actor_obj,
                audit=audit_view,
                site_domain=str(site_meta.get("domain") or f"{site_id}.example"),
                audit_diff=audit_diff,
                fix_plans=fix_plans,
                fix_batches=fix_batches,
                seo_research_jobs=research_jobs,
            ),
        )


__all__ = [
    "_build_gsc_note",
    "_compute_hub_kpis",
    "_load_drift_digest",
    "_load_recent_seo_changes",
    "_load_seo_panel_cache",
    "_render_seo_hub",
    "_save_seo_panel_cache",
    "_seo_panel_cache_path",
    "register_audit_routes",
]
