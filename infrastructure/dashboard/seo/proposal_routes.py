"""SEO Studio meta-fix and batch-fix proposal, apply, and rollback dashboard routes."""

from __future__ import annotations

import json
from typing import Any

from flask import Blueprint, Response, g, redirect, request, url_for

from auth import _auth_required, _dashboard_actor
from ecom_ops.rbac import AccessDenied
from support import _data_dir, _flash, _safe_exc_text

from . import common
from .common import (
    _VALID_BATCH_SCOPES,
    _VALID_FIX_TYPES,
    _VALID_TARGET_TYPES,
    SEO_AUDIT_ID_RE,
    SEO_BATCH_ID_RE,
    SEO_PLAN_ID_RE,
    SITE_ID_RE,
    _can_apply_fix,
    _can_propose_fix,
    _can_rollback_batch,
    _forbidden,
    _is_denied_result,
    _load_sites_list,
    _parse_market,
    _resolve_site_id,
    _safe_seo_next,
    _safe_service_call,
)


def register_proposal_routes(bp: Blueprint) -> None:
    """Register SEO fix-plan (`seom-*`) and batch-plan (`seob-*`) routes on ``bp``."""

    @bp.route("/seo/batches/from-audit", methods=["POST"])
    @_auth_required
    def seo_batch_from_audit():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_propose_fix(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        site_id = _resolve_site_id(sites, request.form.get("site_id"))
        audit_id = (request.form.get("audit_id") or "").strip()
        fallback = (
            url_for("seo.seo_audit_detail", audit_id=audit_id)
            if SEO_AUDIT_ID_RE.fullmatch(audit_id)
            else url_for("seo.seo_hub", site=site_id)
        )
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        if not SEO_AUDIT_ID_RE.fullmatch(audit_id):
            _flash("Ogiltigt audit-ID för batch-plan.", "error")
            return redirect(next_url)

        scope = (request.form.get("scope") or "all").strip().lower()
        if scope not in _VALID_BATCH_SCOPES:
            scope = "all"
        try:
            limit = max(1, min(int(request.form.get("limit") or 20), 50))
        except ValueError:
            limit = 20

        svc = common._seo_service()
        fn = getattr(svc, "propose_batch_from_audit", None)
        if not callable(fn):
            _flash("Batch-fixplaner är inte tillgängliga i denna version.", "error")
            return redirect(next_url)

        try:
            res = fn(
                site_id=site_id,
                audit_id=audit_id,
                scope=scope,
                limit=limit,
                actor=g.actor["name"],
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Kunde inte skapa batch-fixplan: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)

        if not isinstance(res, dict) or not res.get("ok"):
            if _is_denied_result(res):
                return _forbidden()
            _flash(str((res or {}).get("message") or "Kunde inte skapa batch-fixplan."), "error")
            return redirect(next_url)

        batch = res.get("batch") or {}
        batch_id = str(batch.get("batch_id") or "")
        item_count = len(batch.get("items") or [])
        _flash(
            f"Batch-fixplan {batch_id} skapad ({item_count} objekt, scope={scope}) — väntar på Oscar-godkännande.",
            "ok",
        )
        return redirect(next_url)

    @bp.route("/seo/batches/<batch_id>/apply", methods=["POST"])
    @_auth_required
    def seo_batch_apply(batch_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_apply_fix(actor_obj):
            return _forbidden()
        if not SEO_BATCH_ID_RE.fullmatch(str(batch_id or "")):
            return Response("Okänd batch-plan", 404)

        fallback = url_for("seo.seo_hub")
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        svc = common._seo_service()
        get_fn = getattr(svc, "get_fix_batch", None)
        apply_fn = getattr(svc, "apply_batch", None)
        if not callable(get_fn) or not callable(apply_fn):
            _flash("Batch-applicering är inte tillgänglig.", "error")
            return redirect(next_url)

        batch = get_fn(batch_id)
        if not batch:
            return Response("Batch-plan hittades inte", 404)

        site_id = (request.form.get("site_id") or str(batch.get("site_id") or "")).strip()
        expected_sha256 = (request.form.get("expected_sha256") or "").strip()

        try:
            res = apply_fn(
                site_id=site_id,
                batch_id=batch_id,
                expected_sha256=expected_sha256,
                actor=g.actor["name"],
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Batch-applicering misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)

        if _is_denied_result(res):
            return _forbidden()

        if isinstance(res, dict) and res.get("ok"):
            applied_n = int(res.get("applied_count") or 0)
            failed_n = int(res.get("failed_count") or 0)
            _flash(
                f"Batch-plan {batch_id} applicerad ({applied_n} lyckades, {failed_n} misslyckades). Change Vault batch_id={batch_id}.",
                "ok",
            )
        else:
            _flash(
                str((res or {}).get("message") or "Batch-plan kunde inte appliceras."),
                "error",
            )
        return redirect(next_url)

    @bp.route("/seo/batches/<batch_id>/rollback", methods=["POST"])
    @_auth_required
    def seo_batch_rollback(batch_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_rollback_batch(actor_obj):
            return _forbidden()
        if not SEO_BATCH_ID_RE.fullmatch(str(batch_id or "")):
            return Response("Okänd batch-plan", 404)

        fallback = url_for("seo.seo_hub")
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        svc = common._seo_service()
        batch = _safe_service_call(svc, "get_fix_batch", batch_id, default=None)
        site_id = (
            request.form.get("site_id")
            or (str(batch.get("site_id") or "") if isinstance(batch, dict) else "")
        ).strip()
        if not site_id or not SITE_ID_RE.fullmatch(site_id):
            return Response("Okänd webbplats för batch", 404)

        confirm_batch_id = (request.form.get("confirm_batch_id") or batch_id).strip()
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        rsvc = ChangeRollbackService(data_dir=_data_dir())
        fn = getattr(rsvc, "execute_batch_rollback", None)
        if not callable(fn):
            _flash("Batch-återställning är inte tillgänglig i denna version.", "error")
            return redirect(next_url)

        try:
            res = fn(
                site_id,
                batch_id,
                actor=g.actor["name"],
                confirm_batch_id=confirm_batch_id,
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Batch-återställning misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)

        if isinstance(res, dict):
            if _is_denied_result(res):
                return _forbidden()
            if res.get("ok"):
                rolled = res.get("rolled_back_count")
                suffix = f" ({rolled} ändringar)" if rolled is not None else ""
                _flash(f"Batch {batch_id} återställd via Change Vault{suffix}.", "ok")
            else:
                _flash(str(res.get("message") or "Batch-återställning misslyckades."), "error")
        else:
            data = getattr(res, "data", None) or {}
            if data.get("error_class") == "AccessDenied":
                return _forbidden()
            _flash(
                str(getattr(res, "message", "") or f"Batch {batch_id} återställd."),
                "ok" if getattr(res, "ok", False) else "error",
            )
        return redirect(next_url)

    @bp.route("/seo/fixes/propose", methods=["POST"])
    @_auth_required
    def seo_fix_propose():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_propose_fix(actor_obj):
            return _forbidden()

        fallback = url_for("seo.seo_hub")
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        sites = _load_sites_list()
        site_id = _resolve_site_id(sites, request.form.get("site_id"))
        fix_type = (request.form.get("fix_type") or "seo_meta").strip().lower()
        if fix_type not in _VALID_FIX_TYPES:
            _flash("Ogiltig fix_type.", "error")
            return redirect(next_url)

        target_type = (request.form.get("target_type") or "product").strip().lower()
        if target_type not in _VALID_TARGET_TYPES:
            _flash("Ogiltig target_type.", "error")
            return redirect(next_url)

        target_id = (request.form.get("target_id") or "").strip()
        if not target_id:
            _flash("Ange target_id (t.ex. produkt-, sid- eller media-ID).", "error")
            return redirect(next_url)

        market = _parse_market(request.form.get("market"))
        summary = (request.form.get("summary") or "").strip()

        proposed: dict[str, Any] = {}
        raw_json = (request.form.get("proposed_json") or "").strip()
        if raw_json:
            try:
                loaded = json.loads(raw_json)
                if not isinstance(loaded, dict):
                    raise ValueError("JSON måste vara ett objekt.")
                proposed.update(loaded)
            except Exception as exc:
                _flash(f"Ogiltig JSON i föreslagna fält: {_safe_exc_text(exc)}", "error")
                return redirect(next_url)
        else:
            for field_name in (
                "meta_title",
                "meta_description",
                "focus_keyphrase",
                "canonical",
                "robots",
                "slug",
                "alt_text",
                "title",
                "caption",
                "description",
                "schema_type",
            ):
                val = (request.form.get(field_name) or "").strip()
                if val:
                    proposed[field_name] = val

        if not proposed:
            _flash("Ange minst ett föreslaget SEO-fält för fixplanen.", "error")
            return redirect(next_url)

        try:
            res = common._seo_service().propose_fix(
                site_id=site_id,
                actor=g.actor["name"],
                fix_type=fix_type,
                target_type=target_type,
                target_id=target_id,
                proposed=proposed,
                summary=summary,
                market=market,
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Kunde inte skapa fixplan: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)

        if not res.get("ok"):
            if _is_denied_result(res):
                return _forbidden()
            _flash(str(res.get("message") or "Kunde inte skapa fixplan."), "error")
            return redirect(next_url)

        plan = res.get("plan") or {}
        plan_id = str(plan.get("plan_id") or "")
        _flash(
            f"Granskningsbar SEO-fixplan {plan_id} skapad (väntar på Oscar-godkännande).",
            "ok",
        )
        return redirect(next_url)

    @bp.route("/seo/fixes/<plan_id>/apply", methods=["POST"])
    @_auth_required
    def seo_fix_apply(plan_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_apply_fix(actor_obj):
            return _forbidden()
        if not SEO_PLAN_ID_RE.fullmatch(str(plan_id or "")):
            return Response("Okänd fixplan", 404)

        fallback = url_for("seo.seo_hub")
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)
        svc = common._seo_service()
        plan = svc.get_fix_plan(plan_id)
        if not plan:
            return Response("Fixplan hittades inte", 404)

        site_id = (request.form.get("site_id") or str(plan.get("site_id") or "")).strip()
        expected_sha256 = (request.form.get("expected_sha256") or "").strip()

        try:
            res = svc.apply_fix(
                site_id=site_id,
                plan_id=plan_id,
                actor=g.actor["name"],
                expected_sha256=expected_sha256,
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Applicering misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)

        if _is_denied_result(res):
            return _forbidden()

        if res.get("ok"):
            chg = str(res.get("change_id") or "")
            detail = f" (Change Vault: {chg})" if chg else ""
            _flash(f"SEO-fixplan {plan_id} applicerad{detail}.", "ok")
        else:
            _flash(str(res.get("message") or "SEO-fixplan kunde inte appliceras."), "error")
        return redirect(next_url)


__all__ = ["register_proposal_routes"]
