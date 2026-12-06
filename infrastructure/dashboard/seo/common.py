"""Shared RBAC, service-lookup, validation, and formatting helpers for SEO dashboard routes."""

from __future__ import annotations

import json
import logging
import math
import re
import sys
from typing import Any

from flask import Response, g

from ecom_ops.rbac import AccessDenied, Permission
from ecom_ops.runtime_env import env_flag
from ecom_ops.seo.constants import (
    LINK_PACKAGE_STATUSES,
    OSCAR_ONLY_LINK_STATUSES,
    SEO_AUDIT_ID_RE,
    SEO_BATCH_ID_RE,
    SEO_CAMPAIGN_ID_RE,
    SEO_FIX_ID_RE,
    SEO_LINK_PKG_ID_RE,
    SEO_STRATEGY_ID_RE,
    VALID_AUDIT_SCOPES,
    VALID_BATCH_SCOPES,
    VALID_CAMPAIGN_TYPES,
    VALID_EXPORT_FORMATS,
    VALID_FIX_TYPES,
    VALID_MARKETS,
    VALID_TARGET_TYPES,
    VALID_VENDOR_GOALS,
)
from ecom_ops.seo.policy import (
    require_link_package_approve,
    require_link_package_draft,
    require_seo_apply,
    require_seo_propose,
    require_seo_read,
)
from support import _dashboard_context, _data_dir, _fmt_dt, _is_mock

SITE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
SEO_PLAN_ID_RE = SEO_FIX_ID_RE
SEO_LINK_ID_RE = SEO_LINK_PKG_ID_RE
VENDOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
_VALID_VENDOR_GOALS = VALID_VENDOR_GOALS

_VALID_SCOPES = VALID_AUDIT_SCOPES
_VALID_BATCH_SCOPES = VALID_BATCH_SCOPES
_VALID_MARKETS = VALID_MARKETS
_VALID_FIX_TYPES = VALID_FIX_TYPES
_VALID_TARGET_TYPES = VALID_TARGET_TYPES
_VALID_CAMPAIGN_TYPES = frozenset(VALID_CAMPAIGN_TYPES)
_VALID_LINK_STATUSES = frozenset(LINK_PACKAGE_STATUSES)
_OSCAR_ONLY_LINK_STATUSES = OSCAR_ONLY_LINK_STATUSES
_VALID_EXPORT_FMTS = VALID_EXPORT_FORMATS

_FACADE_MODULES = ("infrastructure.dashboard.seo_routes", "seo_routes")
_log = logging.getLogger("azom.dashboard.seo")


def _default_seo_service():
    from ecom_ops.seo.service import SeoStudioService

    return SeoStudioService(data_dir=_data_dir())


def _seo_service():
    """Return an ``SeoStudioService`` instance, honoring monkeypatches on ``seo_routes``."""
    for mod_name in _FACADE_MODULES:
        facade = sys.modules.get(mod_name)
        if facade is None:
            continue
        candidate = getattr(facade, "_seo_service", None)
        if callable(candidate) and candidate not in (_seo_service, _default_seo_service):
            return candidate()
    return _default_seo_service()


def _forbidden() -> Response:
    return Response("Saknar behörighet", 403)


def _is_denied_result(res: Any) -> bool:
    return isinstance(res, dict) and res.get("error_class") == "AccessDenied"


def _policy_allows(policy_fn: Any, actor_obj: Any) -> bool:
    try:
        policy_fn(actor_obj)
    except AccessDenied:
        return False
    return True


def _can_read(actor_obj: Any) -> bool:
    return _policy_allows(require_seo_read, actor_obj)


def _can_suggest(actor_obj: Any) -> bool:
    return _policy_allows(require_link_package_draft, actor_obj)


def _can_propose_fix(actor_obj: Any) -> bool:
    return _policy_allows(require_seo_propose, actor_obj)


def _can_apply_fix(actor_obj: Any) -> bool:
    return bool(g.actor.get("is_oscar")) and _policy_allows(require_seo_apply, actor_obj)


def _can_rollback_batch(actor_obj: Any) -> bool:
    return (
        bool(g.actor.get("is_oscar"))
        and _policy_allows(require_seo_apply, actor_obj)
        and bool(actor_obj.has(Permission.WP_OPS_RESTORE))
    )


def _can_approve_links(actor_obj: Any) -> bool:
    return bool(g.actor.get("is_oscar")) and _policy_allows(require_link_package_approve, actor_obj)


def _can_run_autopilot(actor_obj: Any) -> bool:
    return _policy_allows(require_seo_read, actor_obj) and (
        _policy_allows(require_link_package_draft, actor_obj)
        or _policy_allows(require_link_package_approve, actor_obj)
    )


def _parse_bool_flag(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _site_default_market(
    sites: list[dict[str, str]],
    site_id: str | None,
    *,
    fallback: str = "no",
) -> str:
    clean_sid = str(site_id or "").strip().lower()
    if clean_sid:
        for row in sites or ():
            if str(row.get("id") or "").strip().lower() == clean_sid:
                mkt = str(row.get("market") or "").strip().lower()
                if mkt in _VALID_MARKETS:
                    return mkt
        if clean_sid.endswith(("-dk", "_dk")) or "-dk-" in clean_sid:
            return "dk"
        if clean_sid.endswith(("-se", "_se")) or "-se-" in clean_sid:
            return "se"
        if clean_sid.endswith(("-no", "_no")) or "-no-" in clean_sid:
            return "no"
    return fallback if fallback in _VALID_MARKETS else "no"


def _parse_market(
    raw: Any,
    *,
    default: str = "no",
    sites: list[dict[str, str]] | None = None,
    site_id: str | None = None,
) -> str:
    eff_default = (
        _site_default_market(sites, site_id, fallback=default)
        if (sites is not None and site_id)
        else default
    )
    market = str(raw or eff_default).strip().lower()
    return market if market in _VALID_MARKETS else eff_default


def _parse_web_research_form_flag(form: Any) -> bool:
    if "include_web_research" in form:
        return _parse_bool_flag(form.get("include_web_research"), default=True)
    if form.get("include_web_research_present"):
        return False
    return True


def _parse_budget_and_links(
    src: Any,
    *,
    default_budget: float = 15000.0,
    default_links: int = 6,
) -> tuple[float | None, int | None, str | None]:
    raw_budget = str(src.get("budget_sek") or src.get("budget") or "").strip()
    try:
        budget_sek = float(raw_budget) if raw_budget else float(default_budget)
    except ValueError:
        return None, None, "Ogiltig budget (ange ett belopp mellan 1 000 och 500 000 SEK)."
    if not math.isfinite(budget_sek) or budget_sek < 1000.0 or budget_sek > 500000.0:
        return None, None, "Budget måste vara ett ändligt belopp mellan 1 000 och 500 000 SEK."

    raw_links = str(src.get("link_count") or src.get("links") or "").strip()
    try:
        link_count = int(raw_links) if raw_links else int(default_links)
    except ValueError:
        return None, None, "Antal länkar måste vara ett heltal mellan 1 och 50."
    if link_count < 1 or link_count > 50:
        return None, None, "Antal länkar måste vara mellan 1 och 50."
    return budget_sek, link_count, None


def _safe_seo_next(raw: str | None, fallback: str) -> str:
    text = str(raw or "").strip()
    if not text or any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in text):
        return fallback
    text = text.split("#", 1)[0].strip()
    if text.startswith("/seo") and not text.startswith("//"):
        return text
    return fallback


def _load_sites_list() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    try:
        from urllib.parse import urlparse

        from ecom_ops.wp_ops.registry import load_sites

        for site in load_sites(data_dir=_data_dir()):
            canonical = str(getattr(site, "canonical_url", "") or "").strip()
            host = (urlparse(canonical).hostname or "").strip() if canonical else ""
            domain = host or str(getattr(site, "domain", "") or "").strip()
            resolved_mkt = (
                str(site.resolved_market() or "").strip().lower()
                if callable(getattr(site, "resolved_market", None))
                else str(getattr(site, "market", "") or "").strip().lower()
            )
            out.append(
                {
                    "id": str(site.id),
                    "display_name": str(getattr(site, "display_name", "") or site.id),
                    "environment": str(getattr(site, "environment", "") or "staging"),
                    "domain": domain,
                    "canonical_url": canonical,
                    "market": resolved_mkt,
                }
            )
    except Exception as exc:
        _log.warning("SEO _load_sites_list fallback: %s", type(exc).__name__)
    if not out:
        out.append(
            {
                "id": "mock-staging",
                "display_name": "Mock Staging",
                "environment": "staging",
                "domain": "staging.azom.example",
                "canonical_url": "https://staging.azom.example",
                "market": "no",
            }
        )
    return out


def _resolve_site_id(sites: list[dict[str, str]], requested: str | None) -> str:
    cand = str(requested or "").strip().lower()
    known = {s["id"] for s in sites}
    if cand and cand in known:
        return cand
    if cand and SITE_ID_RE.fullmatch(cand):
        return cand
    return sites[0]["id"] if sites else "mock-staging"


def _resolve_site_filter(sites: list[dict[str, str]], requested: str | None) -> str | None:
    cand = str(requested or "").strip().lower()
    if cand and cand in {s["id"] for s in sites}:
        return cand
    return None


def _seo_posture() -> dict[str, Any]:
    mock_mode = _is_mock()
    write_enabled = env_flag("AZOM_SEO_WRITE_ENABLED", default=False)
    seo_kill = env_flag("AZOM_SEO_KILL", default=False)
    deploy_kill = env_flag("AZOM_WP_DEPLOY_KILL", default=False)
    return {
        "mock_mode": mock_mode,
        "seo_write_enabled": write_enabled,
        "seo_kill_active": seo_kill,
        "deploy_kill_active": deploy_kill,
        "kill_switch_active": seo_kill or deploy_kill,
        "live_writes_open": (not mock_mode) and write_enabled and (not seo_kill) and (not deploy_kill),
    }


def _split_csv_or_lines(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[\r\n,]+", str(raw))
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _load_seo_research_jobs(actor: str, target_ref: str | None = None) -> list[dict[str, Any]]:
    try:
        from research_routes import load_linked_research_jobs

        if target_ref:
            return load_linked_research_jobs(actor=actor, target_ref=target_ref, limit=8)
        return load_linked_research_jobs(actor=actor, target_ref_prefix="seo:", limit=8)
    except Exception as exc:
        _log.warning("SEO linked research lookup failed: %s", type(exc).__name__)
        return []


def _safe_budget_int(raw: Any) -> int:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(val):
        return 0
    return int(max(0.0, min(val, 10_000_000.0)))


def _decorate_timestamps(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item["created_at_fmt"] = _fmt_dt(item.get("created_at"))
        if item.get("updated_at"):
            item["updated_at_fmt"] = _fmt_dt(item.get("updated_at"))
        if item.get("expires_at"):
            item["expires_at_fmt"] = _fmt_dt(item.get("expires_at"))
        if "budget_sek" in item:
            item["budget_sek_int"] = _safe_budget_int(item.get("budget_sek"))
        out.append(item)
    return out


def _build_diff_rows(before: Any, proposed: Any) -> list[dict[str, str]]:
    """Build structured Before vs. Proposed diff rows for template rendering."""
    b_map = before if isinstance(before, dict) else {}
    p_map = proposed if isinstance(proposed, dict) else {}
    rows: list[dict[str, str]] = []
    for key, p_val in p_map.items():
        b_val = b_map.get(key)
        b_str = (
            json.dumps(b_val, ensure_ascii=False)
            if isinstance(b_val, (dict, list))
            else ("" if b_val is None else str(b_val))
        )
        p_str = (
            json.dumps(p_val, ensure_ascii=False)
            if isinstance(p_val, (dict, list))
            else ("" if p_val is None else str(p_val))
        )
        rows.append(
            {
                "field": str(key),
                "before": b_str.strip() or "—",
                "after": p_str.strip() or "—",
            }
        )
    return rows


def _decorate_fix_plans(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = _decorate_timestamps(rows)
    for item in out:
        item["diff_rows"] = _build_diff_rows(item.get("before"), item.get("proposed"))
    return out


def _decorate_fix_batches(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = _decorate_timestamps(rows)
    for batch in out:
        raw_items = batch.get("items") if isinstance(batch.get("items"), list) else []
        dec_items: list[dict[str, Any]] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            copy = dict(it)
            copy["diff_rows"] = _build_diff_rows(
                copy.get("before") or copy.get("before_data"),
                copy.get("proposed") or copy.get("proposed_data"),
            )
            dec_items.append(copy)
        batch["items"] = dec_items
        batch["item_count"] = int(batch.get("item_count") or len(dec_items))
    return out


def _safe_service_call(
    svc: Any, method_name: str, *args: Any, default: Any = None, **kwargs: Any
) -> Any:
    fn = getattr(svc, method_name, None)
    if not callable(fn):
        return default
    try:
        return fn(*args, **kwargs)
    except AccessDenied:
        raise
    except Exception as exc:
        _log.warning("SEO service call %s failed: %s", method_name, type(exc).__name__)
        return default


def _seo_nav_tabs(
    selected_site: str,
    active_section: str,
    kpis: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    k = kpis if isinstance(kpis, dict) else {}
    return [
        {
            "label": "Översikt & Audit",
            "href": f"/seo?site={selected_site}",
            "active": active_section == "hub",
            "icon": "activity",
        },
        {
            "label": "Strategier",
            "href": f"/seo/strategies?site={selected_site}",
            "active": active_section == "strategies",
            "icon": "trending-up",
            "count": k.get("strategies_count"),
        },
        {
            "label": "Kampanjer",
            "href": f"/seo/campaigns?site={selected_site}",
            "active": active_section == "campaigns",
            "icon": "sliders",
            "count": k.get("campaigns_count"),
        },
        {
            "label": "Länkpaket",
            "href": f"/seo/link-packages?site={selected_site}",
            "active": active_section == "link_packages",
            "icon": "link",
            "count": k.get("link_packages_count"),
        },
        {
            "label": "Kvalitetssäkrade SEO-butiker",
            "href": f"/seo/vendors?site={selected_site}",
            "active": active_section == "vendors",
            "icon": "shield",
        },
        {
            "label": "Veckodigest",
            "href": f"/seo/digest?site={selected_site}",
            "active": active_section == "digest",
            "icon": "clipboard-list",
        },
    ]


def _seo_common_ctx(
    *,
    active_section: str,
    sites: list[dict[str, str]],
    selected_site: str,
    actor_obj: Any,
    **extra: Any,
) -> dict[str, Any]:
    known_site_ids = {s["id"] for s in sites}
    kpis_val = extra.get("kpis") if isinstance(extra.get("kpis"), dict) else None
    return _dashboard_context(
        active_seo_section=active_section,
        seo_nav_tabs=_seo_nav_tabs(selected_site, active_section, kpis_val),
        sites=sites,
        selected_site=selected_site,
        selected_site_market=_site_default_market(sites, selected_site),
        selected_site_registered=selected_site in known_site_ids,
        posture=_seo_posture(),
        can_suggest=_can_suggest(actor_obj),
        can_propose_fix=_can_propose_fix(actor_obj),
        can_apply_fix=_can_apply_fix(actor_obj),
        can_rollback_batch=_can_rollback_batch(actor_obj),
        can_approve_links=_can_approve_links(actor_obj),
        can_run_autopilot=_can_run_autopilot(actor_obj),
        **extra,
    )


__all__ = [
    "SEO_AUDIT_ID_RE",
    "SEO_BATCH_ID_RE",
    "SEO_CAMPAIGN_ID_RE",
    "SEO_FIX_ID_RE",
    "SEO_LINK_ID_RE",
    "SEO_LINK_PKG_ID_RE",
    "SEO_PLAN_ID_RE",
    "SEO_STRATEGY_ID_RE",
    "SITE_ID_RE",
    "VENDOR_ID_RE",
    "_OSCAR_ONLY_LINK_STATUSES",
    "_VALID_BATCH_SCOPES",
    "_VALID_CAMPAIGN_TYPES",
    "_VALID_EXPORT_FMTS",
    "_VALID_FIX_TYPES",
    "_VALID_LINK_STATUSES",
    "_VALID_MARKETS",
    "_VALID_SCOPES",
    "_VALID_TARGET_TYPES",
    "_VALID_VENDOR_GOALS",
    "_build_diff_rows",
    "_can_apply_fix",
    "_can_approve_links",
    "_can_propose_fix",
    "_can_read",
    "_can_rollback_batch",
    "_can_run_autopilot",
    "_can_suggest",
    "_decorate_fix_batches",
    "_decorate_fix_plans",
    "_decorate_timestamps",
    "_forbidden",
    "_is_denied_result",
    "_load_seo_research_jobs",
    "_load_sites_list",
    "_parse_bool_flag",
    "_parse_budget_and_links",
    "_parse_market",
    "_parse_web_research_form_flag",
    "_policy_allows",
    "_resolve_site_id",
    "_safe_budget_int",
    "_safe_seo_next",
    "_safe_service_call",
    "_seo_common_ctx",
    "_seo_nav_tabs",
    "_seo_posture",
    "_seo_service",
    "_site_default_market",
    "_split_csv_or_lines",
]
