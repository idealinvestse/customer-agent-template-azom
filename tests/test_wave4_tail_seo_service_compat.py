"""Compatibility, line-budget, and monkeypatch tests for the Wave 4 SEO service split."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import ecom_ops.seo as seo_pkg
import ecom_ops.seo.service as seo_service_mod
from ecom_ops.seo.service import SeoStudioService, TargetNotFound
from ecom_ops.seo.service_audits import SeoAuditsMixin
from ecom_ops.seo.service_campaigns import SeoCampaignsMixin
from ecom_ops.seo.service_proposals import (
    SeoProposalsMixin,
)
from ecom_ops.seo.service_proposals import (
    TargetNotFound as ProposalsTargetNotFound,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_seo_service_line_count_and_mixin_mro() -> None:
    service_path = REPO_ROOT / "skills" / "ecom_ops" / "seo" / "service.py"
    lines = service_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 1300

    for name in ("service_audits.py", "service_proposals.py", "service_campaigns.py"):
        assert (REPO_ROOT / "skills" / "ecom_ops" / "seo" / name).is_file()

    assert issubclass(SeoStudioService, SeoAuditsMixin)
    assert issubclass(SeoStudioService, SeoProposalsMixin)
    assert issubclass(SeoStudioService, SeoCampaignsMixin)


def test_seo_service_reexports_and_api_surface() -> None:
    assert issubclass(TargetNotFound, ValueError)
    assert TargetNotFound is ProposalsTargetNotFound
    assert seo_pkg.SeoStudioService is SeoStudioService
    assert set(seo_service_mod.__all__) >= {"SeoStudioService", "TargetNotFound"}

    expected_module_symbols = (
        "TargetNotFound",
        "SeoStudioService",
        "load_sites",
        "site_by_id",
        "is_mock_mode",
        "fetch_public_seo_resource",
        "analyze_html_seo",
        "analyze_robots_txt",
        "analyze_sitemap_xml",
        "audit_nordic_hreflang",
        "audit_nordic_parity_matrix",
        "crawl_site_pages",
        "expand_sitemap_index",
        "mock_technical_fixtures",
        "verify_backlink_placement",
        "analyze_gsc_quick_wins",
        "audit_entities_on_page",
        "audit_internal_links",
        "audit_media_seo",
        "compute_seo_score",
        "detect_keyword_cannibalization",
        "draft_batch_fix_items",
        "build_strategy",
        "build_campaign",
        "build_link_package",
        "render_link_package_brief",
        "validate_link_package_inputs",
        "evaluate_anchor_mix",
        "evaluate_cumulative_anchor_mix",
        "classify_anchor",
        "vet_link_vendors_via_web",
        "run_autonomous_seo_pipeline",
        "get_vendor",
        "vet_vendor_candidate",
        "require_seo_read",
        "require_seo_propose",
        "require_seo_apply",
        "require_link_package_draft",
        "require_link_package_approve",
        "seo_write_allowed",
        "_allowed_proposed_fields",
        "_entity_snapshot_sha256",
        "_media_snapshot_sha256",
        "_fallback_mock_entities",
        "_fallback_mock_media",
    )
    for sym in expected_module_symbols:
        assert hasattr(seo_service_mod, sym), sym

    expected_methods = (
        "run_audit",
        "get_audit",
        "list_audits",
        "get_gsc_quick_wins",
        "run_deep_crawl",
        "run_nordic_parity",
        "diff_audits",
        "propose_fix",
        "get_fix_plan",
        "list_fix_plans",
        "apply_fix",
        "propose_batch_from_audit",
        "list_fix_batches",
        "get_fix_batch",
        "apply_batch",
        "create_strategy",
        "list_strategies",
        "get_strategy",
        "create_campaign",
        "list_campaigns",
        "get_campaign",
        "evaluate_site_cumulative_anchor_mix",
        "create_link_package",
        "list_link_packages",
        "get_link_package",
        "update_link_package_draft",
        "record_link_delivery",
        "verify_link_package",
        "transition_link_package",
        "export_link_package",
        "vet_link_vendors",
        "select_link_package_vendor",
        "run_seo_autopilot",
    )
    for method in expected_methods:
        assert callable(getattr(SeoStudioService, method)), method


def test_audits_proposals_campaigns_end_to_end_and_target_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    svc = SeoStudioService(data_dir=tmp_path)

    # 1. Audits mixin
    audit1 = svc.run_audit(site_id="mock-shop", actor="jonatan", scope="site", market="no")
    assert audit1["ok"] is True
    assert audit1["audit_id"].startswith("seoa-")
    assert svc.get_audit(audit1["audit_id"]) is not None
    assert len(svc.list_audits(site_id="mock-shop")) == 1

    gsc = svc.get_gsc_quick_wins("mock-shop", actor="jonatan", market="no")
    assert gsc["ok"] is True
    assert "strike_distance" in gsc

    crawl = svc.run_deep_crawl("mock-shop", max_pages=3, actor="jonatan", market="no")
    assert crawl["ok"] is True
    assert crawl["crawled"]

    parity = svc.run_nordic_parity("mock-shop", actor="jonatan")
    assert parity["ok"] is True

    audit2 = svc.run_audit(site_id="mock-shop", actor="jonatan", scope="site", market="no")
    diff = svc.diff_audits(
        "mock-shop",
        latest_audit_id=audit2["audit_id"],
        previous_audit_id=audit1["audit_id"],
        actor="jonatan",
    )
    assert diff["ok"] is True
    assert diff["has_previous"] is True

    # 2. Proposals mixin (single fix + batch)
    prop = svc.propose_fix(
        site_id="mock-shop",
        actor="jonatan",
        fix_type="seo_meta",
        target_type="product",
        target_id=501,
        proposed={"meta_title": "Azom CarPlay Skjerm Pro 9\"", "meta_description": "Kort beskrivning"},
        summary="Test meta fix",
        market="no",
    )
    assert prop["ok"] is True
    plan = prop["plan"]
    assert svc.get_fix_plan(plan["plan_id"]) is not None
    assert len(svc.list_fix_plans(site_id="mock-shop")) == 1

    applied = svc.apply_fix(
        site_id="mock-shop",
        plan_id=plan["plan_id"],
        actor="oscar",
        expected_sha256=plan["plan_sha256"],
    )
    assert applied["ok"] is True
    assert applied["executed"] is True
    assert applied["change_id"].startswith("chg-")

    batch_res = svc.propose_batch_from_audit(
        "mock-shop", audit1["audit_id"], scope="all", limit=5, actor="jonatan"
    )
    assert batch_res["ok"] is True
    batch = batch_res["batch"]
    assert svc.get_fix_batch(batch["batch_id"]) is not None
    assert len(svc.list_fix_batches(site_id="mock-shop")) == 1

    # 3. Campaigns mixin (strategy, campaign, vendors, link package, autopilot)
    strat = svc.create_strategy(
        site_id="mock-shop", actor="jonatan", title="NO CarPlay Q2", market="no"
    )
    assert strat["ok"] is True
    sid = strat["strategy"]["strategy_id"]
    assert svc.get_strategy(sid) is not None
    assert len(svc.list_strategies(site_id="mock-shop")) == 1

    camp = svc.create_campaign(
        site_id="mock-shop",
        actor="jonatan",
        name="CarPlay Pro Launch",
        strategy_id=sid,
        market="no",
    )
    assert camp["ok"] is True
    cid = camp["campaign"]["campaign_id"]
    assert svc.get_campaign(cid) is not None
    assert len(svc.list_campaigns(site_id="mock-shop")) == 1

    vendors = svc.vet_link_vendors(market="no", budget_sek=15000.0, link_count=6, actor="jonatan")
    assert vendors["candidates"]

    pkg_res = svc.create_link_package(
        site_id="mock-shop",
        actor="jonatan",
        name="NO Link Pack",
        market="no",
        campaign_id=cid,
        budget_sek=15000.0,
        link_count=4,
    )
    assert pkg_res["ok"] is True
    pid = pkg_res["package"]["package_id"]
    assert svc.get_link_package(pid) is not None
    assert len(svc.list_link_packages(site_id="mock-shop")) == 1

    upd = svc.update_link_package_draft(pid, notes="Uppdaterat utkast", actor="jonatan")
    assert upd["ok"] is True

    fname, ctype, body = svc.export_link_package(pid, fmt="md", actor="jonatan")
    assert fname.endswith(".md")
    assert "markdown" in ctype
    assert "NO Link Pack" in body

    autopilot = svc.run_seo_autopilot(
        "mock-shop",
        topic="Trådlös CarPlay",
        market="no",
        include_web_research=False,
        include_vendor_vetting=True,
        actor="jonatan",
    )
    assert autopilot["ok"] is True

    # 4. TargetNotFound in live mode when target is absent
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    with pytest.raises(TargetNotFound):
        svc._fetch_current_target_state(
            _dummy_live_site(),
            fix_type="seo_meta",
            target_type="product",
            target_id="99999999",
            market="no",
        )


def _dummy_live_site() -> Any:
    from ecom_ops.wp_ops.models import Site

    return Site(
        id="live-test",
        display_name="live-test",
        canonical_url="https://live.example.test",
        environment="production",
        business_owner="customer",
        hosting_provider="unknown",
        wordpress_version="6.7",
        php_version="8.3",
        woocommerce=True,
        critical_urls=("https://live.example.test/",),
        maintenance_window="not agreed",
        secret_ref="WP_SECRET_LIVE_TEST",
        capabilities=(("staging", "unknown"),),
        alert_confirmations=2,
        check_interval_seconds=300,
        timeout_seconds=10.0,
        dedupe_window_seconds=30,
        retention_days=30,
        alert_owner="oscar",
        files_root="/var/www/live",
        ssh_host="live.example.test",
    )


def test_monkeypatching_facade_module_symbols_propagates_to_mixins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    svc = SeoStudioService(data_dir=tmp_path)

    seen_urls: list[str] = []

    def fake_fetch(url: str, **_kw: Any) -> dict[str, Any]:
        seen_urls.append(url)
        return {
            "ok": True,
            "status": 200,
            "url": url,
            "final_url": url,
            "headers": {},
            "text": "<html><head><title>Patched</title></head><body>Hi</body></html>",
            "provenance": "mock",
        }

    monkeypatch.setattr(seo_service_mod, "fetch_public_seo_resource", fake_fetch)
    rep = svc.run_audit(site_id="mock-shop", actor="jonatan", scope="technical", market="no")
    assert rep["ok"] is True
    assert seen_urls

    monkeypatch.setattr(
        seo_service_mod,
        "seo_write_allowed",
        lambda: (False, "kill_switch"),
    )
    prop = svc.propose_fix(
        site_id="mock-shop",
        actor="jonatan",
        fix_type="seo_meta",
        target_type="product",
        target_id=501,
        proposed={"meta_title": "Test"},
        market="no",
    )
    blocked = svc.apply_fix(
        site_id="mock-shop",
        plan_id=prop["plan"]["plan_id"],
        actor="oscar",
        expected_sha256=prop["plan"]["plan_sha256"],
    )
    assert blocked["ok"] is False
    assert blocked["error_class"] == "SeoKillSwitchActive"

    monkeypatch.setattr(
        seo_service_mod,
        "vet_link_vendors_via_web",
        lambda *_a, **_kw: {
            "ok": True,
            "candidates": [{"vendor_id": "patched-shop"}],
            "selected_vendor_id": "patched-shop",
            "recommended_tier": "patched",
            "web_vetting_used": False,
        },
    )
    vet = svc.vet_link_vendors(market="no", actor="jonatan")
    assert vet["selected_vendor_id"] == "patched-shop"

    monkeypatch.setattr(
        seo_service_mod,
        "run_autonomous_seo_pipeline",
        lambda *_a, **_kw: {"ok": True, "patched_autopilot": True},
    )
    auto = svc.run_seo_autopilot("mock-shop", actor="jonatan")
    assert auto["patched_autopilot"] is True
