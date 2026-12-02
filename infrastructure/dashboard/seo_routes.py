"""Compatibility facade for dedicated SEO Studio (/seo) dashboard routes.

The route modules and shared helpers live under ``infrastructure/dashboard/seo/``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_DASH_DIR = str(Path(__file__).resolve().parent)
if _DASH_DIR not in sys.path:
    sys.path.insert(0, _DASH_DIR)

_seo_pkg = sys.modules.get("seo")
if _seo_pkg is not None and (
    getattr(_seo_pkg, "_AUTH_MOD", None) is not sys.modules.get("auth")
    or getattr(_seo_pkg, "_SUPPORT_MOD", None) is not sys.modules.get("support")
):
    sys.modules.pop("seo", None)
    for _mod_key in [k for k in list(sys.modules) if k.startswith("seo.")]:
        sys.modules.pop(_mod_key, None)

from seo import bp, register_seo_routes, seo_bp  # noqa: E402
from seo.audit_routes import (  # noqa: E402
    _build_gsc_note,
    _compute_hub_kpis,
    _load_drift_digest,
    _load_recent_seo_changes,
    _load_seo_panel_cache,
    _render_seo_hub,
    _save_seo_panel_cache,
    _seo_panel_cache_path,
)
from seo.campaign_routes import (  # noqa: E402
    _format_targets_raw_prefill,
    _load_recent_research_briefs,
    _normalize_anchor_mix,
    _normalize_vendor_selection,
    _parse_link_targets,
)
from seo.common import (  # noqa: E402
    _OSCAR_ONLY_LINK_STATUSES,
    _VALID_BATCH_SCOPES,
    _VALID_CAMPAIGN_TYPES,
    _VALID_EXPORT_FMTS,
    _VALID_FIX_TYPES,
    _VALID_LINK_STATUSES,
    _VALID_MARKETS,
    _VALID_SCOPES,
    _VALID_TARGET_TYPES,
    _VALID_VENDOR_GOALS,
    SEO_AUDIT_ID_RE,
    SEO_BATCH_ID_RE,
    SEO_CAMPAIGN_ID_RE,
    SEO_FIX_ID_RE,
    SEO_LINK_ID_RE,
    SEO_LINK_PKG_ID_RE,
    SEO_PLAN_ID_RE,
    SEO_STRATEGY_ID_RE,
    SITE_ID_RE,
    VENDOR_ID_RE,
    _build_diff_rows,
    _can_apply_fix,
    _can_approve_links,
    _can_propose_fix,
    _can_read,
    _can_rollback_batch,
    _can_run_autopilot,
    _can_suggest,
    _decorate_fix_batches,
    _decorate_fix_plans,
    _decorate_timestamps,
    _forbidden,
    _is_denied_result,
    _load_seo_research_jobs,
    _load_sites_list,
    _parse_bool_flag,
    _parse_budget_and_links,
    _parse_market,
    _parse_web_research_form_flag,
    _policy_allows,
    _resolve_site_id,
    _safe_budget_int,
    _safe_seo_next,
    _safe_service_call,
    _seo_common_ctx,
    _seo_nav_tabs,
    _seo_posture,
    _seo_service,
    _split_csv_or_lines,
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
    "_build_gsc_note",
    "_can_apply_fix",
    "_can_approve_links",
    "_can_propose_fix",
    "_can_read",
    "_can_rollback_batch",
    "_can_run_autopilot",
    "_can_suggest",
    "_compute_hub_kpis",
    "_decorate_fix_batches",
    "_decorate_fix_plans",
    "_decorate_timestamps",
    "_forbidden",
    "_format_targets_raw_prefill",
    "_is_denied_result",
    "_load_drift_digest",
    "_load_recent_research_briefs",
    "_load_recent_seo_changes",
    "_load_seo_panel_cache",
    "_load_seo_research_jobs",
    "_load_sites_list",
    "_normalize_anchor_mix",
    "_normalize_vendor_selection",
    "_parse_bool_flag",
    "_parse_budget_and_links",
    "_parse_link_targets",
    "_parse_market",
    "_parse_web_research_form_flag",
    "_policy_allows",
    "_render_seo_hub",
    "_resolve_site_id",
    "_safe_budget_int",
    "_safe_seo_next",
    "_safe_service_call",
    "_save_seo_panel_cache",
    "_seo_common_ctx",
    "_seo_nav_tabs",
    "_seo_panel_cache_path",
    "_seo_posture",
    "_seo_service",
    "_split_csv_or_lines",
    "bp",
    "register_seo_routes",
    "seo_bp",
]
