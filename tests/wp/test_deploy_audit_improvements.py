"""Regression tests for all 5 deployment audit improvements."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from _helpers import (
    MOCK_REGISTRY,
    REPO_ROOT,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    passing_catalog,
    seed_mock_child_theme,
)

from ecom_ops.bot.quick_replies import build_fallback_quick_replies
from ecom_ops.bot.wp_turn import WpTurnState, append_wp_context_blocks
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService
from ecom_ops.wp_ops.tools.arg_normalizer import normalize_tool_arguments
from ecom_ops.wp_ops.tools.loop_state import TURN_IMMUTABLE_READ_TOOLS
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY


def _setup_mock_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:shop-pass")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:stg-pass")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    clear_rbac_cache()


def test_paired_staging_auto_resolves_prod_workspace_without_breaking_prod_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging site queries resolve paired production workspaces, while prod->staging stays isolated."""
    _setup_mock_env(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    prod_open = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Checkout order confirmation",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert prod_open.ok is True
    prod_pid = prod_open.data["plan_id"]

    stg_open = plans.open(
        "mock-staging",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Staging-only workspace",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert stg_open.ok is True
    stg_pid = stg_open.data["plan_id"]

    tools = WpAgentTools()

    # 1. Staging querying paired production workspace succeeds cleanly (zero UnknownPlan)
    via_stg = tools.execute(
        "wp_workspace_status",
        {"site_id": "mock-staging", "plan_id": prod_pid},
        actor="oscar",
        sticky_site_id="mock-staging",
    )
    assert via_stg.data["ok"] is True
    assert via_stg.data["site_id"] == "mock-shop"
    assert via_stg.data["resolved_workspace_site_id"] == "mock-shop"

    # 2. Production querying staging-owned workspace MUST still fail closed (UnknownPlan)
    via_prod = tools.execute(
        "wp_workspace_status",
        {"site_id": "mock-shop", "plan_id": stg_pid},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert via_prod.data["ok"] is False
    assert via_prod.data["error_class"] == "UnknownPlan"


def test_wp_turn_injects_live_dashboard_promotion_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wp_turn injects authoritative ReviewPlans promotion status even if last_action_outcome is stale."""
    _setup_mock_env(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Design preview",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    pid = opened.data["plan_id"]
    ws = workspace_root(tmp_path, "mock-shop", pid)
    (ws / "work" / "page_draft.json").write_text(
        json.dumps(
            {
                "title": "Tak for din ordre",
                "slug": "tak-preview",
                "body_html": "<section class='azom-order-preview'><h1>Tak</h1></section>",
                "page_css": ".azom-order-preview { padding: 16px; }",
                "page_type": "thankyou",
            }
        ),
        encoding="utf-8",
    )
    plans.run_checks("mock-shop", pid, actor="oscar")
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    base_sha, work_sha = row["base_sha256"], row["work_sha256"]

    svc = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert svc.deploy_to_staging("mock-shop", pid, base_sha256=base_sha, work_sha256=work_sha, actor="oscar").ok
    assert svc.approve_staging_review("mock-shop", pid, work_sha256=work_sha, actor="oscar").ok
    prod_res = svc.promote_to_production("mock-shop", pid, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert prod_res.ok

    state = WpTurnState(
        wp_ops_context="",
        has_wp_site_context=True,
        prior_active_review=None,
        explicit_site_id="mock-shop",
        site_id="mock-shop",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=True,
        has_vision_wp_intent=False,
        inbound_images=(),
        valid_images=(),
        auto_attached_images=(),
        active_wp_review_out={"site_id": "mock-shop", "latest_plan_id": pid},
        clarify_ctx_wp_code=None,
        clarify_ctx_wp_drift=None,
        has_wp_code_intent=False,
        has_wp_drift_intent=False,
        prompt_mode="wp_coder",
        default_profile_id="wp_coder",
        last_action_outcome={
            "action": "wpreview:stg_ok",
            "plan_id": pid,
            "site_id": "mock-shop",
            "ok": True,
            "message": "Staging-granskning godkänd",
        },
    )
    block = append_wp_context_blocks("", state)
    assert "status=deployed" in block
    assert "Promoverad till produktion av oscar" in block
    assert prod_res.data["change_id"] in block
    assert "fristående designutkast (page_draft.json)" in block


def test_promote_to_production_warns_when_prod_and_staging_share_backup_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promoting a published staging page_draft to a shared backup-domain prod as draft emits warning."""
    _setup_mock_env(tmp_path, monkeypatch)
    reg_file = tmp_path / "shared_sites.yaml"
    reg_file.write_text(
        MOCK_REGISTRY.read_text(encoding="utf-8").replace(
            "https://mock-shop.example.test", "https://shared-backup.example.test"
        ).replace(
            "https://mock-staging.example.test", "https://shared-backup.example.test"
        ),
        encoding="utf-8",
    )
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    plans = ReviewPlans(data_dir=tmp_path, registry_path=reg_file)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Landing draft",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    pid = opened.data["plan_id"]
    ws = workspace_root(tmp_path, "mock-shop", pid)
    (ws / "work" / "page_draft.json").write_text(
        json.dumps(
            {
                "title": "Test Sida",
                "slug": "test-sida",
                "body_html": "<section><h1>Test</h1></section>",
                "page_css": "section { padding: 8px; }",
            }
        ),
        encoding="utf-8",
    )
    plans.run_checks("mock-shop", pid, actor="oscar")
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    base_sha, work_sha = row["base_sha256"], row["work_sha256"]

    svc = StagingPromotionService(data_dir=tmp_path, registry_path=reg_file)
    assert svc.deploy_to_staging("mock-shop", pid, base_sha256=base_sha, work_sha256=work_sha, actor="oscar", page_status="publish").ok
    assert svc.approve_staging_review("mock-shop", pid, work_sha256=work_sha, actor="jonatan").ok
    res = svc.promote_to_production("mock-shop", pid, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert res.ok is True
    assert res.data["shared_backup_domain_warning"] is True
    assert "delar backupdomän" in res.message


def test_wc_template_overrides_audit_enriches_checkout_flow_and_search_normalizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wc_template_overrides_audit includes checkout_flow; wp_search_component normalizes filename slugs & caches."""
    _setup_mock_env(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    child_dir = tmp_path / "wp_files_mock" / "mock-staging" / "wp-content" / "themes" / "azom-child"
    (child_dir / "page-checkout.php").write_text(
        "<?php do_action('woocommerce_thankyou'); ?>\n", encoding="utf-8"
    )

    tools = WpAgentTools()
    monkeypatch.setattr(
        tools,
        "_site_model",
        lambda sid: SimpleNamespace(
            id=sid,
            files_root="/var/www/mock-staging",
            woo_version="9.4.2",
            wordpress_version="6.7.1",
            environment="staging",
            staging_site_id="",
            production_site_id="mock-shop",
            canonical_url="https://mock-staging.example.test",
        )
        if sid == "mock-staging"
        else None,
    )
    out = tools.execute(
        "wc_template_overrides_audit",
        {"site_id": "mock-staging", "theme_slug": "azom-child"},
        actor="oscar",
    )
    assert out.data["ok"] is True
    assert isinstance(out.data.get("checkout_flow"), dict)
    cf = out.data["checkout_flow"]
    assert cf["checkout_page_slug"] == "kasse"
    assert cf["klarna_checkout_active"] is True
    assert any(t["hook"] == "woocommerce_thankyou" for t in cf["thankyou_hooks"])
    assert any(p["slug"] == "gtm4wp" for p in cf["tracking_plugins"])
    assert out.data["woo_currency"] == "NOK"
    assert len(out.data["enabled_payment_gateways"]) == 1

    # wp_search_component normalizes slug="page-checkout.php" -> path="page-checkout.php" + active theme
    spec = TOOL_REGISTRY["wp_search_component"]
    norm_fn = normalize_tool_arguments(
        "wp_search_component",
        {"slug": "page-checkout.php", "query": "woocommerce_thankyou"},
        spec.schema,
    )
    assert norm_fn == {"path": "page-checkout.php", "query": "woocommerce_thankyou"}

    norm_combo = normalize_tool_arguments(
        "wp_search_component",
        {"plan_id": "wr-1234567890ab", "kind": "theme", "slug": "azom-child", "query": "btn"},
        spec.schema,
    )
    assert norm_combo == {"plan_id": "wr-1234567890ab", "query": "btn"}

    search_out = tools.execute(
        "wp_search_component",
        {"site_id": "mock-staging", "slug": "page-checkout.php", "query": "woocommerce_thankyou"},
        actor="oscar",
    )
    assert search_out.data["ok"] is True
    assert search_out.data["hits"]

    assert "wp_plugin_diagnostics" in TURN_IMMUTABLE_READ_TOOLS
    assert "wp_build_sample_data" in TURN_IMMUTABLE_READ_TOOLS


def test_smart_quick_replies_and_standalone_page_notice_in_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Visually verified integration narration suggests template wiring; dashboard warns standalone page_draft."""
    qset = build_fallback_quick_replies(
        text="Designen ser bra ut. Nästa steg är att koppla den till den riktiga orderbekräftelsen och verifiera GA4 och Meta.",
        actor_can_wp_operate=True,
        active_wp_review={"site_id": "azom-dk", "latest_plan_id": "wr-4b13c03a95b7"},
        preview_rendered_changes=True,
        visual_health_ok=True,
    )
    assert qset is not None
    assert qset.options[0].label == "🔗 Koppla till Woo-mall"
    assert "wc_template_overrides_audit" in qset.options[0].reply_text
    assert qset.options[1].label == "📊 Visa planstatus"

    # Dashboard renders standalone page notice while keeping strict CSP
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-secret")
    clear_dashboard_password_env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    clear_rbac_cache()
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    pid = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Thankyou draft",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    ).data["plan_id"]
    ws = workspace_root(tmp_path, "mock-shop", pid)
    (ws / "work" / "page_draft.json").write_text(
        json.dumps(
            {
                "title": "Tak for din ordre",
                "slug": "tak-draft",
                "body_html": "<section><h1>Tak</h1></section>",
                "page_css": "section { padding: 8px; }",
                "page_type": "thankyou",
            }
        ),
        encoding="utf-8",
    )
    plans.run_checks("mock-shop", pid, actor="oscar")

    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar_hdr = dashboard_auth_headers(client, "oscar")
    html = client.get(f"/wp/mock-shop/reviews/{pid}", headers=oscar_hdr).get_data(as_text=True)
    assert 'data-standalone-page-notice="true"' in html
    assert "ändrar inte WooCommerces aktiva kassa-/orderbekräftelsemall" in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html, re.I)
