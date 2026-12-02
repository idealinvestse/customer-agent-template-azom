"""Compatibility tests for the Wave 4 split of infrastructure/dashboard/seo_routes.py."""

from __future__ import annotations

import base64
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

REPO_ROOT = Path(__file__).resolve().parents[1]
DASH_DIR = REPO_ROOT / "infrastructure" / "dashboard"
SEO_FACADE = DASH_DIR / "seo_routes.py"
SEO_PKG_DIR = DASH_DIR / "seo"


def _basic_auth(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")
    return {"Authorization": f"Basic {tok}"}


def _load_fresh_dashboard_app():
    if str(REPO_ROOT / "skills") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "skills"))
    if str(DASH_DIR) not in sys.path:
        sys.path.insert(0, str(DASH_DIR))
    for key in [
        k
        for k in list(sys.modules)
        if k
        in {
            "app",
            "auth",
            "cases_routes",
            "core_routes",
            "google_oauth_routes",
            "health_routes",
            "marketing_routes",
            "oauth_routes",
            "oscar_routes",
            "research_routes",
            "secret_probes",
            "seo",
            "seo_routes",
            "settings_store",
            "shop_intel_routes",
            "status",
            "support",
            "webhooks",
            "wp",
            "wp_routes",
        }
        or k.startswith(("seo.", "wp.", "infrastructure.dashboard"))
    ]:
        sys.modules.pop(key, None)

    dash_app = importlib.import_module("app")
    app = dash_app.create_app()
    app.config["TESTING"] = True
    return app


def test_seo_routes_facade_is_thin_and_package_modules_exist() -> None:
    lines = SEO_FACADE.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 300, f"seo_routes.py must stay under 300 lines, got {len(lines)}"
    assert len(lines) <= 250, f"seo_routes.py facade expected <= 250 lines, got {len(lines)}"

    for mod_name in (
        "__init__.py",
        "common.py",
        "audit_routes.py",
        "proposal_routes.py",
        "campaign_routes.py",
    ):
        assert (SEO_PKG_DIR / mod_name).is_file(), f"Missing seo/{mod_name}"


def test_seo_routes_registers_exact_blueprint_rules_and_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jon-pw")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "osc-pw")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-wave4-seo-compat-secret")
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")

    app1 = _load_fresh_dashboard_app()
    app2 = _load_fresh_dashboard_app()
    assert app1 is not app2
    assert "seo" in app2.blueprints

    rule_map: dict[tuple[str, str], set[str]] = {}
    for rule in app2.url_map.iter_rules():
        if rule.endpoint.startswith("seo."):
            methods = {m for m in (rule.methods or set()) if m not in {"HEAD", "OPTIONS"}}
            rule_map[(rule.rule, rule.endpoint)] = methods

    expected: dict[tuple[str, str], set[str]] = {
        ("/seo", "seo.seo_hub"): {"GET"},
        ("/seo/digest", "seo.seo_digest"): {"GET"},
        ("/seo/parity", "seo.seo_run_parity"): {"GET", "POST"},
        ("/seo/deep-crawl", "seo.seo_run_deep_crawl"): {"POST"},
        ("/seo/audit", "seo.seo_run_audit"): {"POST"},
        ("/seo/audit/<audit_id>", "seo.seo_audit_detail"): {"GET"},
        ("/seo/batches/from-audit", "seo.seo_batch_from_audit"): {"POST"},
        ("/seo/batches/<batch_id>/apply", "seo.seo_batch_apply"): {"POST"},
        ("/seo/batches/<batch_id>/rollback", "seo.seo_batch_rollback"): {"POST"},
        ("/seo/fixes/propose", "seo.seo_fix_propose"): {"POST"},
        ("/seo/fixes/<plan_id>/apply", "seo.seo_fix_apply"): {"POST"},
        ("/seo/strategies", "seo.seo_strategies"): {"GET", "POST"},
        ("/seo/campaigns", "seo.seo_campaigns"): {"GET", "POST"},
        ("/seo/autopilot", "seo.seo_run_autopilot"): {"POST"},
        ("/seo/vendors", "seo.seo_vendors"): {"GET", "POST"},
        ("/seo/link-packages", "seo.seo_link_packages"): {"GET", "POST"},
        ("/seo/link-packages/<pkg_id>", "seo.seo_link_package_detail"): {"GET"},
        ("/seo/link-packages/<pkg_id>/vendor", "seo.seo_link_package_select_vendor"): {"POST"},
        ("/seo/link-packages/<pkg_id>/edit", "seo.seo_link_package_edit"): {"POST"},
        ("/seo/link-packages/<pkg_id>/deliver", "seo.seo_link_package_deliver"): {"POST"},
        ("/seo/link-packages/<pkg_id>/verify", "seo.seo_link_package_verify"): {"POST"},
        ("/seo/link-packages/<pkg_id>/status", "seo.seo_link_package_status"): {"POST"},
        ("/seo/link-packages/<pkg_id>/export.<fmt>", "seo.seo_link_package_export"): {"GET"},
    }
    assert rule_map == expected


def test_seo_routes_reexports_blueprint_and_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    _load_fresh_dashboard_app()

    seo_routes = importlib.import_module("seo_routes")
    infra_seo_routes = importlib.import_module("infrastructure.dashboard.seo_routes")

    assert seo_routes.bp is seo_routes.seo_bp
    assert infra_seo_routes.bp is infra_seo_routes.seo_bp
    assert seo_routes.bp is infra_seo_routes.bp

    expected_symbols = (
        "bp",
        "seo_bp",
        "register_seo_routes",
        "SITE_ID_RE",
        "SEO_PLAN_ID_RE",
        "SEO_LINK_ID_RE",
        "VENDOR_ID_RE",
        "_VALID_SCOPES",
        "_VALID_BATCH_SCOPES",
        "_VALID_MARKETS",
        "_VALID_FIX_TYPES",
        "_VALID_TARGET_TYPES",
        "_VALID_VENDOR_GOALS",
        "_VALID_CAMPAIGN_TYPES",
        "_VALID_LINK_STATUSES",
        "_OSCAR_ONLY_LINK_STATUSES",
        "_VALID_EXPORT_FMTS",
        "_seo_service",
        "_policy_allows",
        "_can_read",
        "_can_suggest",
        "_can_propose_fix",
        "_can_apply_fix",
        "_can_rollback_batch",
        "_can_approve_links",
        "_can_run_autopilot",
        "_parse_bool_flag",
        "_parse_budget_and_links",
        "_normalize_vendor_selection",
        "_safe_seo_next",
        "_load_sites_list",
        "_resolve_site_id",
        "_seo_posture",
        "_split_csv_or_lines",
        "_parse_link_targets",
        "_load_recent_research_briefs",
        "_load_seo_research_jobs",
        "_safe_budget_int",
        "_decorate_timestamps",
        "_build_diff_rows",
        "_decorate_fix_plans",
        "_decorate_fix_batches",
        "_seo_panel_cache_path",
        "_load_seo_panel_cache",
        "_save_seo_panel_cache",
        "_load_recent_seo_changes",
        "_format_targets_raw_prefill",
        "_safe_service_call",
        "_load_drift_digest",
        "_build_gsc_note",
        "_seo_common_ctx",
        "_compute_hub_kpis",
        "_normalize_anchor_mix",
        "_render_seo_hub",
    )
    for sym in expected_symbols:
        assert hasattr(seo_routes, sym), f"seo_routes missing {sym}"
        assert hasattr(infra_seo_routes, sym), f"infrastructure.dashboard.seo_routes missing {sym}"

    # Verify fresh Flask app registration works directly via seo_routes.register_seo_routes
    standalone = Flask(__name__)
    seo_routes.register_seo_routes(standalone)
    assert "seo" in standalone.blueprints


def test_seo_service_lookup_honors_monkeypatch_on_facade_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jon-pw")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "osc-pw")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-wave4-seo-monkeypatch-secret")
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")

    app = _load_fresh_dashboard_app()
    import seo.common as seo_common
    from ecom_ops.seo.service import SeoStudioService

    # Default unpatched lookup returns a real SeoStudioService
    default_svc = seo_common._seo_service()
    assert isinstance(default_svc, SeoStudioService)

    calls: list[str] = []

    class _StubSeoService:
        def list_audits(self, **_kw):
            calls.append("list_audits")
            return []

        def list_fix_plans(self, **_kw):
            return []

        def list_fix_batches(self, **_kw):
            return []

        def list_strategies(self, **_kw):
            return []

        def list_campaigns(self, **_kw):
            return []

        def list_link_packages(self, **_kw):
            return []

        def get_gsc_quick_wins(self, *_a, **_kw):
            return {}

        def diff_audits(self, *_a, **_kw):
            return {}

        def run_nordic_parity(self, *_a, **_kw):
            return {"ok": False}

        def vet_link_vendors(self, **_kw):
            calls.append("vet_link_vendors")
            return {"ok": True, "candidates": []}

    stub = _StubSeoService()
    importlib.import_module("infrastructure.dashboard.seo_routes")
    client = app.test_client()

    with monkeypatch.context() as mp:
        mp.setattr("infrastructure.dashboard.seo_routes._seo_service", lambda: stub)
        assert seo_common._seo_service() is stub
        resp = client.get("/seo", headers=_basic_auth("jonatan", "jon-pw"))
        assert resp.status_code == 200
        assert "list_audits" in calls

    # Also verify direct patch on top-level seo_routes works
    calls.clear()
    with monkeypatch.context() as mp:
        mp.setattr("seo_routes._seo_service", lambda: stub)
        assert seo_common._seo_service() is stub
        resp2 = client.get("/seo/vendors", headers=_basic_auth("jonatan", "jon-pw"))
        assert resp2.status_code == 200
        assert "vet_link_vendors" in calls

    # Keep SimpleNamespace imported check clean
    assert SimpleNamespace(ok=True).ok is True
