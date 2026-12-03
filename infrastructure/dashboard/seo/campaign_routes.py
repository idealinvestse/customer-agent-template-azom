"""SEO Studio strategy, campaign, autopilot, vendor vetting, link-package, and export routes."""

from __future__ import annotations

import inspect
import json
import logging
import math
import re
from typing import Any

from flask import Blueprint, Response, g, redirect, render_template, request, url_for

from auth import _auth_required, _dashboard_actor
from ecom_ops.rbac import AccessDenied
from support import _flash, _fmt_dt, _safe_exc_text

from . import common
from .common import (
    _OSCAR_ONLY_LINK_STATUSES,
    _VALID_CAMPAIGN_TYPES,
    _VALID_EXPORT_FMTS,
    _VALID_LINK_STATUSES,
    _VALID_VENDOR_GOALS,
    SEO_LINK_ID_RE,
    VENDOR_ID_RE,
    _can_approve_links,
    _can_propose_fix,
    _can_read,
    _can_run_autopilot,
    _can_suggest,
    _decorate_timestamps,
    _forbidden,
    _is_denied_result,
    _load_sites_list,
    _parse_bool_flag,
    _parse_budget_and_links,
    _parse_market,
    _parse_web_research_form_flag,
    _resolve_site_filter,
    _resolve_site_id,
    _safe_budget_int,
    _safe_seo_next,
    _safe_service_call,
    _seo_common_ctx,
    _split_csv_or_lines,
)

_log = logging.getLogger("azom.dashboard.seo.campaign")


def _normalize_vendor_selection(raw: Any, pkg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize vendor vetting payload across fresh service responses and persisted link packages."""
    base: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    pkg_map = pkg if isinstance(pkg, dict) else {}
    persisted_summary = (
        pkg_map.get("vendor_vetting_summary")
        if isinstance(pkg_map.get("vendor_vetting_summary"), dict)
        else {}
    )
    persisted_candidates = (
        pkg_map.get("recommended_vendors")
        if isinstance(pkg_map.get("recommended_vendors"), list)
        else []
    )
    candidates = base.get("candidates") if isinstance(base.get("candidates"), list) else []
    if persisted_candidates and not candidates:
        candidates = persisted_candidates
    elif persisted_candidates and candidates:
        if all(isinstance(c, dict) and c.get("vendor_id") for c in persisted_candidates):
            candidates = persisted_candidates

    selected_vendor_id = str(
        pkg_map.get("selected_vendor_id")
        or base.get("selected_vendor_id")
        or persisted_summary.get("selected_vendor_id")
        or ""
    ).strip() or None

    recommended_tier = str(
        base.get("recommended_tier")
        or persisted_summary.get("recommended_tier")
        or ""
    ).strip()
    budget_warning = str(
        base.get("budget_warning")
        or persisted_summary.get("budget_warning")
        or ""
    ).strip()
    disclosure_checklist = (
        base.get("disclosure_checklist")
        if isinstance(base.get("disclosure_checklist"), list) and base.get("disclosure_checklist")
        else (
            persisted_summary.get("disclosure_checklist")
            if isinstance(persisted_summary.get("disclosure_checklist"), list)
            else []
        )
    )
    citations = (
        base.get("citations")
        if isinstance(base.get("citations"), list) and base.get("citations")
        else (
            persisted_summary.get("citations")
            if isinstance(persisted_summary.get("citations"), list)
            else []
        )
    )
    no_auto_purchase_notice = str(
        base.get("no_auto_purchase_notice")
        or persisted_summary.get("no_auto_purchase_notice")
        or "Strikt HITL: Azom köper aldrig länkar automatiskt. Oscar (MARKETING_MUTATE) godkänner underlaget för manuell beställning."
    ).strip()

    selected_vendor_obj: dict[str, Any] | None = None
    if selected_vendor_id:
        for cand in candidates:
            if isinstance(cand, dict) and str(cand.get("vendor_id") or "") == selected_vendor_id:
                selected_vendor_obj = cand
                break

    return {
        "ok": bool(base.get("ok", bool(candidates))),
        "blocked": bool(base.get("blocked") or persisted_summary.get("blocked")),
        "block_reason": str(base.get("block_reason") or persisted_summary.get("block_reason") or ""),
        "budget_warning": budget_warning,
        "recommended_tier": recommended_tier,
        "selected_vendor_id": selected_vendor_id,
        "selected_vendor": selected_vendor_obj,
        "candidates": [c for c in candidates if isinstance(c, dict)],
        "disclosure_checklist": [str(item) for item in disclosure_checklist if str(item).strip()],
        "no_auto_purchase_notice": no_auto_purchase_notice,
        "citations": [c for c in citations if isinstance(c, dict)],
    }


def _parse_link_targets(raw_text: str | None, raw_json: str | None) -> list[dict[str, Any]]:
    if raw_json and raw_json.strip():
        parsed = json.loads(raw_json)
        if not isinstance(parsed, list):
            raise ValueError("targets_json måste vara en JSON-lista.")
        return [dict(item) for item in parsed if isinstance(item, dict)]

    targets: list[dict[str, Any]] = []
    for line in str(raw_text or "").splitlines():
        clean = line.strip()
        if not clean:
            continue
        cols = [c.strip() for c in clean.split("|")]
        url = cols[0] if len(cols) >= 1 else ""
        keyword = cols[1] if len(cols) >= 2 else ""
        anchor_type = cols[2].lower() if len(cols) >= 3 and cols[2] else ""
        anchor_text = cols[3] if len(cols) >= 4 else ""
        if not url:
            continue
        entry: dict[str, Any] = {"target_url": url}
        if keyword:
            entry["keyword"] = keyword
            entry["primary_keyword"] = keyword
        if anchor_type:
            norm_at = {
                "partial": "partial_match",
                "exact": "exact_match",
                "url": "naked_url",
                "naked": "naked_url",
            }.get(anchor_type, anchor_type)
            entry["anchor_type"] = norm_at
        if anchor_text:
            entry["anchor_text"] = anchor_text
        targets.append(entry)
    return targets


def _load_recent_research_briefs(actor: str) -> list[dict[str, Any]]:
    try:
        from research_routes import _research_store

        store = _research_store()
        jobs = store.list_jobs(actor=actor, limit=20)
        out: list[dict[str, Any]] = []
        for job in jobs:
            spec = getattr(job, "spec", None)
            topic = getattr(spec, "topic", "") if spec is not None else ""
            out.append(
                {
                    "id": str(job.research_id),
                    "topic": str(topic or job.research_id),
                    "status": str(job.status),
                }
            )
        return out
    except Exception as exc:
        _log.warning("Failed to load recent research briefs: %s", type(exc).__name__)
        return []


def _format_targets_raw_prefill(targets: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        url = str(t.get("target_url") or t.get("url") or "").strip()
        kw = str(t.get("primary_keyword") or t.get("keyword") or "").strip()
        at = str(t.get("anchor_type") or "brand").strip()
        txt = str(t.get("anchor_text") or "").strip()
        if url:
            lines.append(f"{url} | {kw} | {at} | {txt}")
    return "\n".join(lines)


def _normalize_anchor_mix(pkg: dict[str, Any]) -> list[dict[str, Any]]:
    raw_mix = pkg.get("anchor_mix") if isinstance(pkg.get("anchor_mix"), dict) else {}
    buckets = (
        ("brand", "Varumärke (Brand)", "az-badge-ok"),
        ("naked_url", "Naken URL", "az-badge-ok"),
        ("generic", "Generisk (t.ex. läs mer)", "az-badge-info"),
        ("partial", "Partial-match", "az-badge-warn"),
        ("exact", "Exact-match", "az-badge-danger"),
    )
    pct_map = raw_mix.get("percentages") if isinstance(raw_mix.get("percentages"), dict) else raw_mix
    cnt_map = raw_mix.get("counts") if isinstance(raw_mix.get("counts"), dict) else {}
    rows: list[dict[str, Any]] = []
    for key, label, badge_cls in buckets:
        alt_key = f"{key}_pct"
        raw_pct = pct_map.get(key)
        if raw_pct is None:
            raw_pct = pct_map.get(alt_key)
        if raw_pct is None and key == "partial":
            raw_pct = pct_map.get("partial_match") or pct_map.get("partial_match_pct")
        if raw_pct is None and key == "exact":
            raw_pct = pct_map.get("exact_match") or pct_map.get("exact_match_pct")
        try:
            pct_val = float(raw_pct or 0.0)
        except (TypeError, ValueError):
            pct_val = 0.0
        if 0 < pct_val <= 1.0 and raw_mix.get("as_ratios"):
            pct_val *= 100.0
        pct_val = max(0.0, min(100.0, round(pct_val, 1)))
        cnt = cnt_map.get(key)
        if cnt is None and key == "partial":
            cnt = cnt_map.get("partial_match")
        if cnt is None and key == "exact":
            cnt = cnt_map.get("exact_match")
        rows.append(
            {
                "key": key,
                "label": label,
                "pct": pct_val,
                "count": cnt,
                "badge_cls": badge_cls,
            }
        )
    return rows


def register_campaign_routes(bp: Blueprint) -> None:
    """Register SEO strategy, campaign, autopilot, vendor, link-package, and export routes."""

    @bp.route("/seo/strategies", methods=["GET", "POST"])
    @_auth_required
    def seo_strategies():
        actor_obj = _dashboard_actor(g.actor)
        if request.method == "POST":
            if not _can_suggest(actor_obj):
                return _forbidden()
            sites = _load_sites_list()
            site_id = _resolve_site_id(sites, request.form.get("site_id"))
            title = (request.form.get("title") or "").strip()
            if not title:
                _flash("Ange en titel för SEO-strategin.", "error")
                return redirect(url_for("seo.seo_strategies", site=site_id))
            market = _parse_market(request.form.get("market"))
            focus_topics = _split_csv_or_lines(request.form.get("focus_topics"))
            goals = (request.form.get("goals") or "").strip()
            research_brief_id = (request.form.get("research_brief_id") or "").strip() or None
            try:
                res = common._seo_service().create_strategy(
                    site_id=site_id,
                    actor=g.actor["name"],
                    title=title,
                    market=market,
                    focus_topics=focus_topics or None,
                    goals=goals,
                    research_brief_id=research_brief_id,
                )
            except AccessDenied:
                return _forbidden()
            except Exception as exc:
                _flash(f"Kunde inte skapa strategi: {_safe_exc_text(exc)}", "error")
                return redirect(url_for("seo.seo_strategies", site=site_id))

            if not res.get("ok"):
                _flash(str(res.get("message") or "Kunde inte skapa strategi."), "error")
            else:
                sid = str((res.get("strategy") or {}).get("strategy_id") or "")
                _flash(f"SEO-strategi {sid} skapad.", "ok")
            return redirect(url_for("seo.seo_strategies", site=site_id))

        if not _can_read(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        requested_site = (request.args.get("site") or "").strip().lower()
        selected_site = _resolve_site_id(sites, requested_site)
        site_filter = _resolve_site_filter(sites, requested_site)
        svc = common._seo_service()
        strategies = _decorate_timestamps(svc.list_strategies(site_id=site_filter, limit=30))
        campaigns = _decorate_timestamps(svc.list_campaigns(site_id=site_filter, limit=30))
        briefs = _load_recent_research_briefs(g.actor["name"])
        return render_template(
            "seo/strategy_campaign.html",
            **_seo_common_ctx(
                active_section="strategies",
                sites=sites,
                selected_site=selected_site,
                actor_obj=actor_obj,
                active_tab="strategies",
                kpis={"strategies_count": len(strategies), "campaigns_count": len(campaigns)},
                strategies=strategies,
                campaigns=campaigns,
                research_briefs=briefs,
            ),
        )

    @bp.route("/seo/campaigns", methods=["GET", "POST"])
    @_auth_required
    def seo_campaigns():
        actor_obj = _dashboard_actor(g.actor)
        if request.method == "POST":
            if not _can_suggest(actor_obj):
                return _forbidden()
            sites = _load_sites_list()
            site_id = _resolve_site_id(sites, request.form.get("site_id"))
            name = (request.form.get("name") or "").strip()
            if not name:
                _flash("Ange ett namn för SEO-kampanjen.", "error")
                return redirect(url_for("seo.seo_campaigns", site=site_id))
            market = _parse_market(request.form.get("market"))
            strategy_id = (request.form.get("strategy_id") or "").strip() or None
            campaign_type = (request.form.get("campaign_type") or "commercial").strip().lower()
            if campaign_type not in _VALID_CAMPAIGN_TYPES:
                campaign_type = "commercial"
            target_keywords = _split_csv_or_lines(request.form.get("target_keywords"))
            target_urls = _split_csv_or_lines(request.form.get("target_urls"))
            objective = (request.form.get("objective") or "").strip()
            research_brief_id = (request.form.get("research_brief_id") or "").strip() or None

            try:
                res = common._seo_service().create_campaign(
                    site_id=site_id,
                    actor=g.actor["name"],
                    name=name,
                    market=market,
                    strategy_id=strategy_id,
                    target_keywords=target_keywords or None,
                    target_urls=target_urls or None,
                    campaign_type=campaign_type,
                    objective=objective,
                    research_brief_id=research_brief_id,
                )
            except AccessDenied:
                return _forbidden()
            except Exception as exc:
                _flash(f"Kunde inte skapa kampanj: {_safe_exc_text(exc)}", "error")
                return redirect(url_for("seo.seo_campaigns", site=site_id))

            if not res.get("ok"):
                _flash(str(res.get("message") or "Kunde inte skapa kampanj."), "error")
            else:
                cid = str((res.get("campaign") or {}).get("campaign_id") or "")
                _flash(f"SEO-kampanj {cid} skapad.", "ok")
            return redirect(url_for("seo.seo_campaigns", site=site_id))

        if not _can_read(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        requested_site = (request.args.get("site") or "").strip().lower()
        selected_site = _resolve_site_id(sites, requested_site)
        site_filter = _resolve_site_filter(sites, requested_site)
        svc = common._seo_service()
        strategies = _decorate_timestamps(svc.list_strategies(site_id=site_filter, limit=30))
        campaigns = _decorate_timestamps(svc.list_campaigns(site_id=site_filter, limit=30))
        briefs = _load_recent_research_briefs(g.actor["name"])
        return render_template(
            "seo/strategy_campaign.html",
            **_seo_common_ctx(
                active_section="campaigns",
                sites=sites,
                selected_site=selected_site,
                actor_obj=actor_obj,
                active_tab="campaigns",
                kpis={"strategies_count": len(strategies), "campaigns_count": len(campaigns)},
                strategies=strategies,
                campaigns=campaigns,
                research_briefs=briefs,
            ),
        )

    @bp.route("/seo/autopilot", methods=["POST"])
    @_auth_required
    def seo_run_autopilot():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_run_autopilot(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        site_id = _resolve_site_id(sites, request.form.get("site_id"))
        fallback = url_for("seo.seo_hub", site=site_id)
        next_url = _safe_seo_next(request.form.get("next_url"), fallback)

        topic = (request.form.get("topic") or "").strip()[:240]
        market = _parse_market(request.form.get("market"))

        budget_sek, link_count, err_msg = _parse_budget_and_links(request.form)
        if err_msg or budget_sek is None or link_count is None:
            _flash(err_msg or "Ogiltig budget eller antal länkar.", "error")
            return redirect(next_url)

        include_web_research = _parse_web_research_form_flag(request.form)

        include_batch_fixes = _parse_bool_flag(
            request.form.get("include_batch_fixes"), default=False
        )
        if include_batch_fixes and not _can_propose_fix(actor_obj):
            return _forbidden()
        requested_vendor_id = (
            request.form.get("selected_vendor_id") or request.form.get("vendor_id") or ""
        ).strip().lower()
        if requested_vendor_id and not VENDOR_ID_RE.fullmatch(requested_vendor_id):
            _flash("Ogiltigt leverantörs-ID för SEO-butik.", "error")
            return redirect(next_url)

        svc = common._seo_service()
        fn = getattr(svc, "run_seo_autopilot", None)
        if not callable(fn):
            _flash("Autonom SEO-pipeline är inte tillgänglig i denna version.", "error")
            return redirect(next_url)

        try:
            res = fn(
                site_id,
                topic=topic,
                market=market,
                budget_sek=budget_sek,
                link_count=link_count,
                include_web_research=include_web_research,
                include_vendor_vetting=True,
                include_batch_fixes=include_batch_fixes,
                actor=g.actor["name"],
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Autonom SEO-pipeline misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(next_url)

        if not isinstance(res, dict) or not res.get("ok"):
            if _is_denied_result(res):
                return _forbidden()
            _flash(
                str((res or {}).get("message") or "Autonom SEO-pipeline misslyckades."),
                "error",
            )
            return redirect(next_url)

        audit_id = str((res.get("audit") or {}).get("audit_id") or "")
        strategy_id = str((res.get("strategy") or {}).get("strategy_id") or "")
        campaign_id = str((res.get("campaign") or {}).get("campaign_id") or "")
        pkg = res.get("link_package") or {}
        pkg_id = str(pkg.get("package_id") or "")
        vsel = res.get("vendor_selection") or {}
        selected_vendor = str(
            pkg.get("selected_vendor_id") or vsel.get("selected_vendor_id") or ""
        ).strip()

        if requested_vendor_id and SEO_LINK_ID_RE.fullmatch(pkg_id):
            sel_fn = getattr(svc, "select_link_package_vendor", None)
            if callable(sel_fn):
                try:
                    sel_res = sel_fn(pkg_id, vendor_id=requested_vendor_id, actor=g.actor["name"])
                    if isinstance(sel_res, dict) and sel_res.get("ok"):
                        selected_vendor = requested_vendor_id
                except AccessDenied:
                    return _forbidden()
                except Exception as exc:
                    _log.warning("Autopilot vendor select failed for %s: %s", pkg_id, type(exc).__name__)
                    _flash(
                        f"Vald SEO-butik '{requested_vendor_id}' kunde inte kopplas automatiskt.",
                        "warn",
                    )

        batch_id = str((res.get("batch_fix") or {}).get("batch_id") or "")
        parts = [
            f"SEO Autopilot ({market.upper()}) klar:",
            f"Audit {audit_id}" if audit_id else "",
            f"Strategi {strategy_id}" if strategy_id else "",
            f"Kampanj {campaign_id}" if campaign_id else "",
            f"Länkpaket {pkg_id}" if pkg_id else "",
            f"Vald SEO-butik: {selected_vendor}" if selected_vendor else "",
            f"Batch-förhandsvisning: {batch_id}" if batch_id else "",
        ]
        summary_text = " · ".join(p for p in parts if p)
        _flash(f"{summary_text} (strikt HITL-utkast — inga externa köp gjorda).", "ok")
        if SEO_LINK_ID_RE.fullmatch(pkg_id):
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id, autopilot="1"))
        return redirect(url_for("seo.seo_hub", site=site_id))

    @bp.route("/seo/vendors", methods=["GET", "POST"])
    @_auth_required
    def seo_vendors():
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()

        src = request.form if request.method == "POST" else request.args
        sites = _load_sites_list()
        selected_site = _resolve_site_id(sites, src.get("site") or src.get("site_id"))
        market = _parse_market(src.get("market"))
        goal = (src.get("goal") or "organic_growth").strip().lower()
        if goal not in _VALID_VENDOR_GOALS:
            goal = "organic_growth"

        budget_sek, link_count, err_msg = _parse_budget_and_links(src)
        if err_msg or budget_sek is None or link_count is None:
            if (
                request.method == "POST"
                or src.get("budget_sek")
                or src.get("budget")
                or src.get("link_count")
                or src.get("links")
            ):
                _flash(err_msg or "Ogiltig budget eller antal länkar.", "error")
            budget_sek = 15000.0
            link_count = 6

        if request.method == "POST":
            include_web_research = _parse_web_research_form_flag(request.form)
        else:
            raw_web = src.get("include_web_research")
            if raw_web is None:
                raw_web = src.get("web_research")
            include_web_research = _parse_bool_flag(raw_web, default=True)

        svc = common._seo_service()
        try:
            raw_res = _safe_service_call(
                svc,
                "vet_link_vendors",
                market=market,
                budget_sek=budget_sek,
                link_count=link_count,
                goal=goal,
                include_web_research=include_web_research,
                actor=g.actor["name"],
                default={},
            )
        except AccessDenied:
            return _forbidden()
        if _is_denied_result(raw_res):
            return _forbidden()

        vendor_selection = _normalize_vendor_selection(raw_res)
        unit_sek = int(round(budget_sek / max(link_count, 1)))
        return render_template(
            "seo/vendors.html",
            **_seo_common_ctx(
                active_section="vendors",
                sites=sites,
                selected_site=selected_site,
                actor_obj=actor_obj,
                market=market,
                budget_sek=int(budget_sek),
                link_count=link_count,
                unit_sek=unit_sek,
                goal=goal,
                include_web_research=include_web_research,
                vendor_selection=vendor_selection,
            ),
        )

    @bp.route("/seo/link-packages", methods=["GET", "POST"])
    @_auth_required
    def seo_link_packages():
        actor_obj = _dashboard_actor(g.actor)
        if request.method == "POST":
            if not _can_suggest(actor_obj):
                return _forbidden()
            sites = _load_sites_list()
            site_id = _resolve_site_id(sites, request.form.get("site_id"))
            name = (request.form.get("name") or "").strip()
            if not name:
                _flash("Ange ett namn för länkpaketet.", "error")
                return redirect(url_for("seo.seo_link_packages", site=site_id))
            market = _parse_market(request.form.get("market"))
            campaign_id = (request.form.get("campaign_id") or "").strip() or None
            budget_sek, link_count, err_msg = _parse_budget_and_links(request.form)
            if err_msg or budget_sek is None or link_count is None:
                _flash(err_msg or "Ogiltig budget eller antal länkar.", "error")
                return redirect(url_for("seo.seo_link_packages", site=site_id))
            notes = (request.form.get("notes") or "").strip()
            selected_vendor_id = (
                request.form.get("selected_vendor_id") or request.form.get("vendor_id") or ""
            ).strip().lower() or None
            if selected_vendor_id and not VENDOR_ID_RE.fullmatch(selected_vendor_id):
                _flash("Ogiltigt leverantörs-ID för SEO-butik.", "error")
                return redirect(url_for("seo.seo_link_packages", site=site_id))

            try:
                targets = _parse_link_targets(
                    request.form.get("targets_raw"),
                    request.form.get("targets_json"),
                )
            except Exception as exc:
                _flash(f"Ogiltiga mål-rader för länkpaketet: {exc}", "error")
                return redirect(url_for("seo.seo_link_packages", site=site_id))

            svc = common._seo_service()
            create_kwargs: dict[str, Any] = {
                "site_id": site_id,
                "actor": g.actor["name"],
                "name": name,
                "market": market,
                "campaign_id": campaign_id,
                "budget_sek": budget_sek,
                "link_count": link_count,
                "targets": targets or None,
                "notes": notes,
            }
            try:
                sig = inspect.signature(svc.create_link_package)
                if selected_vendor_id and "selected_vendor_id" in sig.parameters:
                    create_kwargs["selected_vendor_id"] = selected_vendor_id
            except (TypeError, ValueError):
                pass

            try:
                res = svc.create_link_package(**create_kwargs)
            except AccessDenied:
                return _forbidden()
            except Exception as exc:
                _flash(f"Kunde inte skapa länkpaket: {_safe_exc_text(exc)}", "error")
                return redirect(url_for("seo.seo_link_packages", site=site_id))

            if not res.get("ok"):
                _flash(str(res.get("message") or "Kunde inte skapa länkpaket."), "error")
                return redirect(url_for("seo.seo_link_packages", site=site_id))

            pkg = res.get("package") or {}
            pkg_id = str(pkg.get("package_id") or "")
            if (
                selected_vendor_id
                and SEO_LINK_ID_RE.fullmatch(pkg_id)
                and str(pkg.get("selected_vendor_id") or "") != selected_vendor_id
            ):
                sel_fn = getattr(svc, "select_link_package_vendor", None)
                if callable(sel_fn):
                    try:
                        sel_res = sel_fn(pkg_id, vendor_id=selected_vendor_id, actor=g.actor["name"])
                        if isinstance(sel_res, dict) and not sel_res.get("ok"):
                            _flash(
                                str(
                                    sel_res.get("message")
                                    or f"Vald SEO-butik '{selected_vendor_id}' kunde inte kopplas."
                                ),
                                "warn",
                            )
                    except AccessDenied:
                        return _forbidden()
                    except Exception as exc:
                        _log.warning("Vendor attach failed for %s: %s", pkg_id, type(exc).__name__)
                        _flash(
                            f"Vald SEO-butik '{selected_vendor_id}' kunde inte kopplas.",
                            "warn",
                        )

            if pkg.get("guardrail_blocked"):
                _flash(
                    f"Länkpaket {pkg_id} skapat som utkast — men anti-spam-guardrails flaggade risker som måste åtgärdas före granskning.",
                    "warn",
                )
            else:
                _flash(f"Länkpaket {pkg_id} skapat som utkast (inga externa köp görs automatiskt).", "ok")
            if SEO_LINK_ID_RE.fullmatch(pkg_id):
                return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))
            return redirect(url_for("seo.seo_link_packages", site=site_id))

        if not _can_read(actor_obj):
            return _forbidden()

        sites = _load_sites_list()
        requested_site = (request.args.get("site") or "").strip().lower()
        selected_site = _resolve_site_id(sites, requested_site)
        site_filter = _resolve_site_filter(sites, requested_site)
        prefill_market = _parse_market(request.args.get("market"))
        prefill_budget, prefill_links, _ = _parse_budget_and_links(request.args)
        prefill_budget_val = float(prefill_budget) if prefill_budget is not None else 15000.0
        prefill_links_val = int(prefill_links) if prefill_links is not None else 6
        prefill_vendor = (request.args.get("vendor") or "").strip().lower()
        if prefill_vendor and not VENDOR_ID_RE.fullmatch(prefill_vendor):
            prefill_vendor = ""

        svc = common._seo_service()
        packages = _decorate_timestamps(svc.list_link_packages(site_id=site_filter, limit=30))
        campaigns = _decorate_timestamps(svc.list_campaigns(site_id=site_filter, limit=30))
        cumulative_anchor_mix = _safe_service_call(
            svc,
            "evaluate_site_cumulative_anchor_mix",
            selected_site,
            actor=g.actor["name"],
            default={},
        )
        if not isinstance(cumulative_anchor_mix, dict):
            cumulative_anchor_mix = {}

        raw_vendors = _safe_service_call(
            svc,
            "vet_link_vendors",
            market=prefill_market,
            budget_sek=prefill_budget_val,
            link_count=prefill_links_val,
            include_web_research=False,
            actor=g.actor["name"],
            default={},
        )
        vendor_selection = _normalize_vendor_selection(raw_vendors)

        return render_template(
            "seo/link_packages.html",
            **_seo_common_ctx(
                active_section="link_packages",
                sites=sites,
                selected_site=selected_site,
                actor_obj=actor_obj,
                kpis={"link_packages_count": len(packages), "campaigns_count": len(campaigns)},
                packages=packages,
                campaigns=campaigns,
                cumulative_anchor_mix=cumulative_anchor_mix,
                vendor_selection=vendor_selection,
                prefill_market=prefill_market,
                prefill_budget=int(prefill_budget_val),
                prefill_links=prefill_links_val,
                prefill_vendor=prefill_vendor,
            ),
        )

    @bp.route("/seo/link-packages/<pkg_id>", methods=["GET"])
    @_auth_required
    def seo_link_package_detail(pkg_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)

        svc = common._seo_service()
        pkg = svc.get_link_package(pkg_id)
        if not pkg:
            return Response("Länkpaket hittades inte", 404)

        pkg_view = dict(pkg)
        pkg_view["created_at_fmt"] = _fmt_dt(pkg_view.get("created_at"))
        pkg_view["updated_at_fmt"] = _fmt_dt(pkg_view.get("updated_at"))
        pkg_view["budget_sek_int"] = _safe_budget_int(pkg_view.get("budget_sek"))
        anchor_rows = _normalize_anchor_mix(pkg_view)
        sites = _load_sites_list()
        site_id = str(pkg_view.get("site_id") or _resolve_site_id(sites, None))

        cumulative_anchor_mix = pkg_view.get("cumulative_anchor_mix")
        if not isinstance(cumulative_anchor_mix, dict) or not cumulative_anchor_mix:
            cumulative_anchor_mix = _safe_service_call(
                svc,
                "evaluate_site_cumulative_anchor_mix",
                site_id,
                include_package_id=pkg_id,
                actor=g.actor["name"],
                default={},
            )
        if not isinstance(cumulative_anchor_mix, dict):
            cumulative_anchor_mix = {}

        pkg_market = _parse_market(pkg_view.get("market"))
        pkg_budget = float(pkg_view["budget_sek_int"]) if pkg_view["budget_sek_int"] >= 1000 else 15000.0
        pkg_links = int(pkg_view.get("link_count") or 6)
        pkg_links = max(1, min(pkg_links, 50))
        fresh_vendors = _safe_service_call(
            svc,
            "vet_link_vendors",
            market=pkg_market,
            budget_sek=pkg_budget,
            link_count=pkg_links,
            include_web_research=False,
            actor=g.actor["name"],
            default={},
        )
        vendor_selection = _normalize_vendor_selection(fresh_vendors, pkg=pkg_view)

        raw_targets = pkg_view.get("targets") if isinstance(pkg_view.get("targets"), list) else []
        targets_raw_prefill = _format_targets_raw_prefill(raw_targets)

        ver_by_idx: dict[int, dict[str, Any]] = {}
        ver_by_url: dict[str, dict[str, Any]] = {}
        ver_report = pkg_view.get("verification_report") or pkg_view.get("verification")
        ver_list: list[Any] = []
        if isinstance(ver_report, dict) and isinstance(ver_report.get("results"), list):
            ver_list = ver_report["results"]
        elif isinstance(pkg_view.get("verification_results"), list):
            ver_list = pkg_view["verification_results"]
        for idx_i, entry in enumerate(ver_list):
            if not isinstance(entry, dict):
                continue
            t_idx = entry.get("target_index")
            if isinstance(t_idx, int):
                ver_by_idx[t_idx] = entry
            else:
                ver_by_idx[idx_i + 1] = entry
            p_url = str(entry.get("published_url") or "").strip()
            if p_url:
                ver_by_url[p_url] = entry

        warnings = pkg_view.get("guardrail_warnings") or []
        blocked = bool(pkg_view.get("guardrail_blocked"))
        guardrail_tone = "danger" if blocked else ("warn" if warnings else "ok")
        guardrail_label = (
            "Blockerad av anti-spam-guardrail"
            if blocked
            else ("Varningar att granska" if warnings else "Naturlig ankarprofil (OK)")
        )

        return render_template(
            "seo/link_package_detail.html",
            **_seo_common_ctx(
                active_section="link_packages",
                sites=sites,
                selected_site=site_id,
                actor_obj=actor_obj,
                pkg=pkg_view,
                anchor_rows=anchor_rows,
                cumulative_anchor_mix=cumulative_anchor_mix,
                vendor_selection=vendor_selection,
                autopilot_banner=request.args.get("autopilot") == "1",
                targets_raw_prefill=targets_raw_prefill,
                ver_by_idx=ver_by_idx,
                ver_by_url=ver_by_url,
                guardrail_tone=guardrail_tone,
                guardrail_label=guardrail_label,
            ),
        )

    @bp.route("/seo/link-packages/<pkg_id>/vendor", methods=["POST"])
    @_auth_required
    def seo_link_package_select_vendor(pkg_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_suggest(actor_obj):
            return _forbidden()
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)

        svc = common._seo_service()
        pkg = svc.get_link_package(pkg_id)
        if pkg is None:
            return Response("Länkpaket hittades inte", 404)

        vendor_id = (
            request.form.get("vendor_id") or request.form.get("selected_vendor_id") or ""
        ).strip().lower()
        if not vendor_id or not VENDOR_ID_RE.fullmatch(vendor_id):
            _flash("Ange ett giltigt leverantörs-ID för kvalitetssäkrad SEO-butik.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if str(pkg.get("status") or "").lower() != "draft":
            _flash(
                "Vald SEO-butik kan endast ändras medan länkpaketet har status 'draft'.",
                "error",
            )
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        fn = getattr(svc, "select_link_package_vendor", None)
        if not callable(fn):
            _flash("Byte av SEO-butik är inte tillgängligt i denna version.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        try:
            res = fn(pkg_id, vendor_id=vendor_id, actor=g.actor["name"])
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Kunde inte uppdatera vald SEO-butik: {_safe_exc_text(exc)}", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if _is_denied_result(res):
            return _forbidden()
        if isinstance(res, dict) and res.get("ok"):
            _flash(f"Vald SEO-butik för {pkg_id} uppdaterad till '{vendor_id}'.", "ok")
        else:
            _flash(
                str((res or {}).get("message") or "Kunde inte uppdatera vald SEO-butik."),
                "error",
            )
        return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

    @bp.route("/seo/link-packages/<pkg_id>/edit", methods=["POST"])
    @_auth_required
    def seo_link_package_edit(pkg_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_suggest(actor_obj):
            return _forbidden()
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)

        svc = common._seo_service()
        if svc.get_link_package(pkg_id) is None:
            return Response("Länkpaket hittades inte", 404)

        fn = getattr(svc, "update_link_package_draft", None)
        if not callable(fn):
            _flash("Utkastredigering är inte tillgänglig i denna version.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        name = (request.form.get("name") or "").strip() or None
        notes = request.form.get("notes")
        if notes is not None:
            notes = notes.strip()
        raw_budget = (request.form.get("budget_sek") or "").strip()
        budget_sek: float | None = None
        if raw_budget:
            try:
                budget_sek = float(raw_budget)
            except ValueError:
                _flash("Ogiltig budget (ange 1 000–500 000 SEK).", "error")
                return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))
            if not math.isfinite(budget_sek) or budget_sek < 1000.0 or budget_sek > 500000.0:
                _flash("Budget måste vara mellan 1 000 och 500 000 SEK.", "error")
                return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        targets: list[dict[str, Any]] | None = None
        raw_targets = request.form.get("targets_raw")
        raw_json = request.form.get("targets_json")
        if (raw_targets and raw_targets.strip()) or (raw_json and raw_json.strip()):
            try:
                targets = _parse_link_targets(raw_targets, raw_json)
            except Exception as exc:
                _flash(f"Ogiltiga mål-rader: {exc}", "error")
                return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        try:
            res = fn(
                pkg_id,
                name=name,
                budget_sek=budget_sek,
                targets=targets,
                notes=notes,
                actor=g.actor["name"],
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Kunde inte uppdatera utkast: {_safe_exc_text(exc)}", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if _is_denied_result(res):
            return _forbidden()
        if isinstance(res, dict) and res.get("ok"):
            _flash(f"Utkast {pkg_id} uppdaterat och omräknat mot guardrails.", "ok")
        else:
            _flash(str((res or {}).get("message") or "Kunde inte uppdatera utkast."), "error")
        return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

    @bp.route("/seo/link-packages/<pkg_id>/deliver", methods=["POST"])
    @_auth_required
    def seo_link_package_deliver(pkg_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_approve_links(actor_obj):
            return _forbidden()
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)

        svc = common._seo_service()
        if svc.get_link_package(pkg_id) is None:
            return Response("Länkpaket hittades inte", 404)

        fn = getattr(svc, "record_link_delivery", None)
        if not callable(fn):
            _flash("Leveransregistrering är inte tillgänglig i denna version.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        try:
            target_index = int(request.form.get("target_index") or "1")
        except ValueError:
            _flash("Ogiltigt target_index.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))
        published_url = (request.form.get("published_url") or "").strip()
        published_at = (request.form.get("published_at") or "").strip()
        if (
            not published_url
            or not published_url.startswith(("https://", "http://"))
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in published_url)
        ):
            _flash("Ange en giltig publicerad URL (https://...).", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        try:
            res = fn(
                pkg_id,
                target_index=target_index,
                published_url=published_url,
                published_at=published_at,
                actor=g.actor["name"],
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Leveransregistrering misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if _is_denied_result(res):
            return _forbidden()
        if isinstance(res, dict) and res.get("ok"):
            _flash(f"Levererad URL registrerad för mål #{target_index}.", "ok")
        else:
            _flash(str((res or {}).get("message") or "Kunde inte registrera levererad URL."), "error")
        return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

    @bp.route("/seo/link-packages/<pkg_id>/verify", methods=["POST"])
    @_auth_required
    def seo_link_package_verify(pkg_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)

        svc = common._seo_service()
        if svc.get_link_package(pkg_id) is None:
            return Response("Länkpaket hittades inte", 404)

        fn = getattr(svc, "verify_link_package", None)
        if not callable(fn):
            _flash("Länkverifiering är inte tillgänglig i denna version.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        try:
            res = fn(pkg_id, actor=g.actor["name"])
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Placeringverifiering misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if _is_denied_result(res):
            return _forbidden()
        if isinstance(res, dict) and res.get("ok"):
            verified_n = int(res.get("verified_count") or 0)
            issue_n = int(res.get("issue_count") or 0)
            tone = "ok" if issue_n == 0 else "warn"
            _flash(
                f"Länkverifiering klar för {pkg_id}: {verified_n} verifierade placeringar, {issue_n} avvikelser.",
                tone,
            )
        else:
            _flash(str((res or {}).get("message") or "Länkverifiering misslyckades."), "error")
        return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

    @bp.route("/seo/link-packages/<pkg_id>/status", methods=["POST"])
    @_auth_required
    def seo_link_package_status(pkg_id: str):
        actor_obj = _dashboard_actor(g.actor)
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)

        new_status = (request.form.get("new_status") or request.form.get("status") or "").strip().lower()
        note = (request.form.get("note") or "").strip()

        if new_status not in _VALID_LINK_STATUSES:
            _flash("Ogiltig målstatus för länkpaket.", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if new_status in _OSCAR_ONLY_LINK_STATUSES:
            if not _can_approve_links(actor_obj):
                return _forbidden()
        else:
            if not _can_suggest(actor_obj):
                return _forbidden()

        svc = common._seo_service()
        if svc.get_link_package(pkg_id) is None:
            return Response("Länkpaket hittades inte", 404)

        try:
            res = svc.transition_link_package(
                package_id=pkg_id,
                actor=g.actor["name"],
                new_status=new_status,
                note=note,
            )
        except AccessDenied:
            return _forbidden()
        except Exception as exc:
            _flash(f"Statusändring misslyckades: {_safe_exc_text(exc)}", "error")
            return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

        if _is_denied_result(res):
            return _forbidden()

        if res.get("ok"):
            _flash(f"Länkpaket {pkg_id} uppdaterat till status '{new_status}'.", "ok")
        else:
            _flash(str(res.get("message") or "Statusändring blockerades."), "error")
        return redirect(url_for("seo.seo_link_package_detail", pkg_id=pkg_id))

    @bp.route("/seo/link-packages/<pkg_id>/export.<fmt>", methods=["GET"])
    @_auth_required
    def seo_link_package_export(pkg_id: str, fmt: str):
        actor_obj = _dashboard_actor(g.actor)
        if not _can_read(actor_obj):
            return _forbidden()
        if not SEO_LINK_ID_RE.fullmatch(str(pkg_id or "")):
            return Response("Okänt länkpaket", 404)
        clean_fmt = str(fmt or "").strip().lower()
        if clean_fmt not in _VALID_EXPORT_FMTS:
            return Response("Okänt exportformat", 404)

        svc = common._seo_service()
        if svc.get_link_package(pkg_id) is None:
            return Response("Länkpaket hittades inte", 404)

        try:
            filename, mimetype, body = svc.export_link_package(pkg_id, fmt=clean_fmt)
        except KeyError:
            return Response("Länkpaket hittades inte", 404)
        except ValueError:
            return Response("Okänt exportformat", 404)

        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", str(filename or f"{pkg_id}.{clean_fmt}"))
        return Response(
            body,
            mimetype=mimetype,
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )


__all__ = [
    "_format_targets_raw_prefill",
    "_load_recent_research_briefs",
    "_normalize_anchor_mix",
    "_normalize_vendor_selection",
    "_parse_link_targets",
    "register_campaign_routes",
]
