"""Round-8 P0 & P1 test suite: Safe Page Builder, 3-Layer Product Edits, Dynamic Woo Thank You & 12 Woo Dev Tools."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import MOCK_REGISTRY, seed_mock_child_theme  # noqa: E402
from test_wp_staging_bot_and_cli import _setup_env  # noqa: E402

from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    BridgeError,
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402
from ecom_ops.wp_ops.static_checks import run_static_checks  # noqa: E402
from ecom_ops.wp_ops.tools.registry import (  # noqa: E402
    ALL_FILE_TOOLS,
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_REGISTRY,
)
from ecom_ops.wp_ops.woo_dev_engine import (  # noqa: E402
    ALL_PURCHASE_FLOW_SCENARIOS,
    resolve_render_context,
)
from ecom_ops.wp_ops.woo_templates import audit_overrides  # noqa: E402


def _setup_workspace_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans, dict[str, WpBridgeClient]]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    bridges = {
        sid: WpBridgeClient(
            site_id=sid,
            transport=InMemoryWpBridgeTransport(site_id=sid, base_url=f"https://{sid}.example.test"),
        )
        for sid in ("mock-shop", "mock-staging")
    }
    monkeypatch.setattr("ecom_ops.wp_ops.staging_promotion.bridge_client_for_site", lambda site: bridges[site.id])
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    return svc, tools, plans, bridges


def _open_passing_plan(
    tools: WpAgentTools,
    plans: ReviewPlans,
    *,
    summary: str = "Round 8 test",
    actor: str = "oscar",
) -> str:
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": summary},
        actor=actor,
    )
    assert opened.data["ok"] is True, opened.data
    plan_id = str(opened.data["plan_id"])
    return plan_id


# ---------------------------------------------------------------------------
# P0.1: Never overwrite/unpublish existing published pages unintentionally
# ---------------------------------------------------------------------------


def test_p0_1_bridge_and_promotion_prevent_slug_overwrite_downgrade_and_meta_clobber(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, bridges = _setup_workspace_env(tmp_path, monkeypatch)

    for sid in ("mock-staging", "mock-shop"):
        bridges[sid].pages_upsert(
            slug="om-oss",
            title="Om Oss Live",
            content="<!-- wp:paragraph --><p>Befintlig publicerad sida</p><!-- /wp:paragraph -->",
            status="publish",
            page_css=".om-oss { color: #111; }",
            page_template="template-landing.php",
            mode="create_only",
            allow_prod_publish=True,
        )

    # Direct Bridge create_only collision + status downgrade refusal + meta preservation
    with pytest.raises(BridgeError) as slug_exc:
        bridges["mock-staging"].pages_upsert(
            slug="om-oss",
            title="Kollision",
            content="<p>Krock</p>",
            status="draft",
            mode="create_only",
        )
    assert slug_exc.value.status == 409
    assert slug_exc.value.error_code == "page_slug_exists"

    with pytest.raises(BridgeError) as dg_exc:
        bridges["mock-staging"].pages_upsert(
            slug="om-oss",
            title="Downgrade",
            content="<p>Nedgradera</p>",
            status="draft",
            mode="update_only",
            allow_status_downgrade=False,
        )
    assert dg_exc.value.status == 409
    assert dg_exc.value.error_code == "page_status_downgrade_refused"

    # Update without page_css/page_template preserves existing meta
    upd = bridges["mock-staging"].pages_upsert(
        slug="om-oss",
        title="Om Oss Uppdaterad",
        content="<!-- wp:paragraph --><p>Ny text</p><!-- /wp:paragraph -->",
        status="draft",
        mode="update_only",
        preserve_existing_status=True,
    )
    assert upd["status"] == "publish"
    stg_page = next(p for p in bridges["mock-staging"].transport.pages_store.values() if p["slug"] == "om-oss")  # type: ignore[attr-defined]
    assert stg_page["page_css"] == ".om-oss { color: #111; }"
    assert stg_page["page_template"] == "template-landing.php"

    # Workspace page_draft defaults target_mode to create_new and fails closed on collision
    plan_id = _open_passing_plan(tools, plans, summary="Slug conflict check")
    draft_res = tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "slug": "om-oss",
            "title": "Rival Om Oss",
            "body_html": "<section><h1>Ny Om Oss</h1></section>",
        },
        actor="oscar",
    )
    assert draft_res.data["ok"] is True
    assert draft_res.data["target_mode"] == "create_new"
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    conflict = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=row["work_sha256"],
        actor="oscar",
    )
    assert conflict.ok is False
    assert (conflict.data or {}).get("error_class") == "PageSlugConflict"

    # Switching to review_copy creates a non-colliding -review-<suffix> copy leaving published page intact
    rc_res = tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "slug": "om-oss",
            "title": "Granskningskopia Om Oss",
            "body_html": "<section><h1>Granskningsutkast</h1></section>",
            "target_mode": "review_copy",
        },
        actor="oscar",
    )
    assert rc_res.data["ok"] is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row2 = plans.get(plan_id, site_id="mock-shop")
    assert row2 is not None
    stg_ok = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row2["base_sha256"],
        work_sha256=row2["work_sha256"],
        actor="oscar",
    )
    assert stg_ok.ok is True, stg_ok
    assert "-review-" in str(stg_ok.data.get("staging_page_url") or "")
    assert "/om-oss/" not in str(stg_ok.data.get("staging_page_url") or "")
    assert stg_page["title"] == "Om Oss Uppdaterad"
    assert stg_page["status"] == "publish"


# ---------------------------------------------------------------------------
# P0.2: 100% of approved preview edits map to deployable artifacts
# ---------------------------------------------------------------------------


def test_p0_2_unmapped_preview_edits_fail_closed_and_pass_once_hook_covered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, _bridges = _setup_workspace_env(tmp_path, monkeypatch)
    plan_id = _open_passing_plan(tools, plans, summary="Product preview edits")

    edit_res = tools.execute(
        "wp_workspace_product_edit",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "product_id": 501,
            "product_path": "/produkt/azom-pro-headset/",
            "button_text": "Köp direkt",
            "badge_text": "Bästsäljare",
        },
        actor="oscar",
    )
    assert edit_res.data["ok"] is True, edit_res.data
    assert "button_text" in edit_res.data["preview_only_fields"]
    assert "deploy_coverage_warning" in edit_res.data

    cov_bad = tools.execute(
        "wp_verify_deploy_coverage",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="jonatan",
    )
    assert cov_bad.data["all_changes_deployable"] is False
    assert set(cov_bad.data["unmapped_preview_fields"]) == {"button_text", "badge_text"}

    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    woo_tr = InMemoryWooTransport()
    woo_cli = WooCommerceClient(base_url="https://mock-shop.example.test", transport=woo_tr)
    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda _s: woo_cli,
    )
    blocked = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=row["work_sha256"],
        actor="oscar",
    )
    assert blocked.ok is False
    assert (blocked.data or {}).get("error_class") == "UnmappedPreviewEdits"

    # P0.4: Missing scope on product preset fails closed with ScopeRequired
    no_scope = tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_button_text",
            "config": {"product_id": 501, "button_text": "Köp direkt"},
        },
        actor="oscar",
    )
    assert no_scope.data["ok"] is False
    assert no_scope.data["error_class"] == "ScopeRequired"

    # Now add deployable single_product PHP hooks for both UI fields on #501
    h1 = tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_button_text",
            "scope": "single_product",
            "config": {"product_id": 501, "button_text": "Köp direkt"},
        },
        actor="oscar",
    )
    assert h1.data["ok"] is True, h1.data
    h2 = tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_badge",
            "scope": "single_product",
            "config": {"product_id": 501, "badge_text": "Bästsäljare"},
        },
        actor="oscar",
    )
    assert h2.data["ok"] is True, h2.data

    cov_ok = tools.execute(
        "wp_verify_deploy_coverage",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="jonatan",
    )
    assert cov_ok.data["all_changes_deployable"] is True
    assert cov_ok.data["coverage_pct"] == 100.0
    assert cov_ok.data["unmapped_preview_fields"] == []

    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row2 = plans.get(plan_id, site_id="mock-shop")
    assert row2 is not None
    deployed = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row2["base_sha256"],
        work_sha256=row2["work_sha256"],
        actor="oscar",
    )
    assert deployed.ok is True, deployed


# ---------------------------------------------------------------------------
# P0.3: Visual display price vs commercial regular_price/sale_price + callouts
# ---------------------------------------------------------------------------


def test_p0_3_commercial_vs_display_price_and_telegram_callout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, _bridges = _setup_workspace_env(tmp_path, monkeypatch)
    plan_id = _open_passing_plan(tools, plans, summary="Price separation test")

    # Legacy "price" without regular_price/hook is refused as AmbiguousDisplayPrice
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    (ws_root / "work" / "product_edits.json").write_text(
        json.dumps({"schema_version": 1, "product_id": 501, "price": "1990 kr"}),
        encoding="utf-8",
    )
    assert plans.refresh("mock-shop", plan_id, actor="oscar").ok is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    r1 = plans.get(plan_id, site_id="mock-shop")
    assert r1 is not None

    woo_stg = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    woo_prod = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda s: woo_stg if s.id == "mock-staging" else woo_prod,
    )
    amb_res = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=r1["base_sha256"], work_sha256=r1["work_sha256"], actor="oscar"
    )
    assert amb_res.ok is False
    assert (amb_res.data or {}).get("error_class") == "AmbiguousDisplayPrice"

    # Visual display_price_text WITH product_display_price hook leaves commercial price untouched
    edit_disp = tools.execute(
        "wp_workspace_product_edit",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "product_id": 501,
            "product_path": "/produkt/azom-pro-headset/",
            "display_price_text": "1 290 kr (inkl. mva)",
        },
        actor="oscar",
    )
    assert edit_disp.data["ok"] is True, edit_disp.data
    assert edit_disp.data["commercial_price_change"] is False
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_display_price",
            "scope": "single_product",
            "config": {"product_id": 501, "display_price_text": "1 290 kr (inkl. mva)"},
        },
        actor="oscar",
    ).data["ok"] is True

    # Adding explicit commercial regular_price updates staging price AND renders Telegram callout
    edit_comm = tools.execute(
        "wp_workspace_product_edit",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "product_id": 501,
            "product_path": "/produkt/azom-pro-headset/",
            "display_price_text": "1 890 kr (inkl. mva)",
            "regular_price": "1890",
            "sale_price": "1590",
        },
        actor="oscar",
    )
    assert edit_comm.data["ok"] is True, edit_comm.data
    assert edit_comm.data["commercial_price_change"] is True
    assert "commercial_price_warning" in edit_comm.data
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_display_price",
            "scope": "single_product",
            "config": {"product_id": 501, "display_price_text": "1 890 kr (inkl. mva)"},
        },
        actor="oscar",
    ).data["ok"] is True

    from ecom_ops.bot.wp_handlers import _workspace_product_callout_lines

    callout_lines = _workspace_product_callout_lines("mock-shop", plan_id, data_dir=tmp_path)
    assert any("KOMMERSIELL PRISÄNDRING" in line and "1890" in line for line in callout_lines), callout_lines

    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    r2 = plans.get(plan_id, site_id="mock-shop")
    assert r2 is not None
    stg_res = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=r2["base_sha256"], work_sha256=r2["work_sha256"], actor="oscar"
    )
    assert stg_res.ok is True, stg_res
    assert woo_stg.get_product("501")["regular_price"] == "1890"
    assert woo_stg.get_product("501")["sale_price"] == "1590"


# ---------------------------------------------------------------------------
# P0.4: expected_before_sha256 drift enforcement on staging & prod pages
# ---------------------------------------------------------------------------


def test_p0_4_expected_before_sha256_drift_blocks_stale_promote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, bridges = _setup_workspace_env(tmp_path, monkeypatch)
    plan_id = _open_passing_plan(tools, plans, summary="Drift check")

    # Seed published page on prod & staging and target it with update_existing + allow_status_downgrade=True
    base_res_prod = bridges["mock-shop"].pages_upsert(
        slug="kampanj",
        title="Kampanj v1",
        content="<!-- wp:paragraph --><p>Baseline</p><!-- /wp:paragraph -->",
        status="draft",
        mode="create_only",
    )
    bridges["mock-staging"].pages_upsert(
        slug="kampanj",
        title="Kampanj v1",
        content="<!-- wp:paragraph --><p>Baseline</p><!-- /wp:paragraph -->",
        status="draft",
        mode="create_only",
    )
    assert tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "slug": "kampanj",
            "title": "Kampanj v2",
            "body_html": "<section><h2>Uppdaterad kampanj</h2></section>",
            "target_mode": "update_existing",
            "expected_before_sha256": base_res_prod["after_sha256"],
            "allow_status_downgrade": True,
        },
        actor="oscar",
    ).data["ok"] is True

    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_ok = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=row["base_sha256"], work_sha256=row["work_sha256"], actor="oscar"
    )
    assert stg_ok.ok is True, stg_ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=row["work_sha256"], actor="jonatan", note="Ser bra ut"
    ).ok is True

    # External edit hits production BEFORE promote runs -> expected_before_sha256 MUST fail closed
    bridges["mock-shop"].pages_upsert(
        slug="kampanj",
        title="Kampanj v1.5 (manuell ändring)",
        content="<!-- wp:paragraph --><p>Manuellt ändrad</p><!-- /wp:paragraph -->",
        status="draft",
        mode="update_only",
    )
    drift_res = promo.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=row["work_sha256"],
        actor="oscar",
    )
    assert drift_res.ok is False
    assert (drift_res.data or {}).get("error_class") == "page_drift_detected"


# ---------------------------------------------------------------------------
# P1.1–P1.3: Dynamic Thank You context & comment/string/heredoc hook check
# ---------------------------------------------------------------------------


def test_p1_thankyou_context_and_php_comment_string_heredoc_hook_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, _bridges = _setup_workspace_env(tmp_path, monkeypatch)

    ctx = resolve_render_context(
        path="/checkout/order-received/1234/?key=wc_order_test",
        theme_slug="azom-child",
        theme_files={"woocommerce/checkout/thankyou.php": "<?php defined('ABSPATH') || exit;"},
    )
    assert ctx["context"] == "woo_order_confirmation"
    assert ctx["do_not_use_page_draft"] is True

    evasion_php = """<?php
defined( 'ABSPATH' ) || exit;
// do_action( 'woocommerce_thankyou', $order->get_id() );
# do_action( 'woocommerce_thankyou', $order->get_id() );
/* do_action( 'woocommerce_thankyou', $order->get_id() ); */
$s1 = 'do_action( "woocommerce_thankyou", $order->get_id() )';
$s2 = "do_action( 'woocommerce_thankyou', $order->get_id() )";
$h1 = <<<'NOWDOC'
do_action( 'woocommerce_thankyou', $order->get_id() );
NOWDOC;
$h2 = <<<HEREDOC
do_action( 'woocommerce_thankyou', $order->get_id() );
HEREDOC;
echo '<h1>Tack</h1>';
"""
    ov = audit_overrides({"woocommerce/checkout/thankyou.php": evasion_php})
    assert ov["missing_thankyou_hooks"] == ["woocommerce/checkout/thankyou.php"]
    st = run_static_checks({"woocommerce/checkout/thankyou.php": evasion_php}, component_kind="theme")
    assert st["ok"] is False
    assert any(f["rule"] == "missing_woocommerce_thankyou_hook" for f in st["findings"])

    # Missing 2nd arg ($order->get_id()) also caught cleanly
    no_arg_php = "<?php defined('ABSPATH') || exit; do_action('woocommerce_thankyou');"
    ov_no_arg = audit_overrides({"woocommerce/checkout/thankyou.php": no_arg_php})
    assert "missing_thankyou_order_id_arg" in ov_no_arg["items"][0]["hook_warnings"]

    # Inside real ReviewPlans workspace, real run_catalog MUST fail on fake commented hook
    from ecom_ops.wp_ops.review.checks import run_catalog

    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", run_catalog)
    plan_id = _open_passing_plan(tools, plans, summary="Thankyou hook check")
    assert tools.execute(
        "wp_workspace_create_file",
        {"site_id": "mock-shop", "plan_id": plan_id, "path": "woocommerce/checkout/thankyou.php", "content": evasion_php},
        actor="oscar",
    ).data["ok"] is True
    bad_check = plans.run_checks("mock-shop", plan_id, actor="oscar")
    assert bad_check.data["status"] == "tests_failed"
    assert any(
        c["job"] == "woo_static" and c["status"] == "failed"
        for c in (bad_check.data.get("checks") or [])
    )

    # Executable hook passes static check & override audit
    good_php = "<?php\ndefined('ABSPATH') || exit;\nif ($order) {\n    do_action( 'woocommerce_thankyou', $order->get_id() );\n}\n"
    assert audit_overrides({"woocommerce/checkout/thankyou.php": good_php})["missing_thankyou_hooks"] == []
    assert run_static_checks({"woocommerce/checkout/thankyou.php": good_php}, component_kind="theme")["ok"] is True


# ---------------------------------------------------------------------------
# P1.4–P1.7: All 12 tools, RBAC, zero-PII, 10 purchase-flow scenarios & coverage
# ---------------------------------------------------------------------------


def test_p1_all_12_tools_rbac_zero_pii_10_scenarios_and_compare_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, _bridges = _setup_workspace_env(tmp_path, monkeypatch)

    twelve_tools = {
        "wp_resolve_render_context",
        "wp_inspect_page_builder",
        "wc_inspect_checkout_flow",
        "wc_inspect_product_layout",
        "wc_inspect_active_hooks",
        "wc_build_order_fixture",
        "wp_workspace_block_template",
        "wp_workspace_hook_extension",
        "wc_render_order_confirmation",
        "wc_test_purchase_flow",
        "wp_compare_rendered_changes",
        "wp_verify_deploy_coverage",
    }
    assert twelve_tools.issubset(TOOL_REGISTRY)
    assert twelve_tools.issubset(ALL_FILE_TOOLS)
    ro_nine = twelve_tools - {"wp_workspace_block_template", "wp_workspace_hook_extension", "wc_test_purchase_flow"}
    assert ro_nine.issubset(READ_ONLY_TOOLS)
    assert ro_nine.issubset(PARALLEL_SAFE_TOOLS)
    assert "wc_test_purchase_flow" not in READ_ONLY_TOOLS
    assert "wc_test_purchase_flow" not in PARALLEL_SAFE_TOOLS

    plan_id = _open_passing_plan(tools, plans, summary="All 12 woo dev tools")

    # Jonatan (viewer) can run all 6 preview_catalog tools & is denied on both workspace mutators
    for tname, args in (
        ("wp_resolve_render_context", {"site_id": "mock-shop", "path": "/checkout/order-received/"}),
        ("wp_inspect_page_builder", {"site_id": "mock-shop"}),
        ("wc_inspect_checkout_flow", {"site_id": "mock-shop"}),
        ("wc_inspect_product_layout", {"site_id": "mock-shop", "product_id": 501}),
        ("wc_inspect_active_hooks", {"site_id": "mock-shop", "hook_filter": "thankyou"}),
        ("wc_build_order_fixture", {"site_id": "mock-shop", "scenario": "paid_order", "product_count": 2}),
    ):
        res = tools.execute(tname, args, actor="jonatan")
        assert res.data["ok"] is True, (tname, res.data)

    for mut_tool, margs in (
        ("wp_workspace_block_template", {"site_id": "mock-shop", "plan_id": plan_id, "template_name": "order-confirmation"}),
        ("wp_workspace_hook_extension", {"site_id": "mock-shop", "plan_id": plan_id, "preset": "thankyou_sections"}),
    ):
        denied = tools.execute(mut_tool, margs, actor="jonatan")
        assert denied.data["ok"] is False
        assert denied.data["error_class"] == "AccessDenied"

    # Zero-PII refusal in block template & hook extension (agent denied on prod, oscar executes)
    pii_tpl = tools.execute(
        "wp_workspace_block_template",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "template_name": "order-confirmation",
            "content": "<!-- wp:paragraph --><p>kund@gmail.com</p><!-- /wp:paragraph -->",
        },
        actor="oscar",
    )
    assert pii_tpl.data["ok"] is False
    assert pii_tpl.data["error_class"] == "RealPiiRefused"

    # Oscar creates block template + hook extension (auto-wiring functions.php)
    bt = tools.execute(
        "wp_workspace_block_template",
        {"site_id": "mock-shop", "plan_id": plan_id, "template_name": "order-confirmation"},
        actor="oscar",
    )
    assert bt.data["ok"] is True, bt.data
    assert bt.data["path"] == "templates/order-confirmation.html"

    hx = tools.execute(
        "wp_workspace_hook_extension",
        {"site_id": "mock-shop", "plan_id": plan_id, "preset": "thankyou_sections"},
        actor="oscar",
    )
    assert hx.data["ok"] is True, hx.data
    assert hx.data["path"] == "inc/azom-thankyou_sections.php"
    assert hx.data["wired_entrypoint"] == "functions.php"

    # Without responsive CSS yet, render_order_confirmation reports missing_mobile_responsive_css
    pre_r = tools.execute(
        "wc_render_order_confirmation",
        {"site_id": "mock-shop", "plan_id": plan_id, "scenario": "paid_order", "require_all_sections": True},
        actor="jonatan",
    )
    assert pre_r.data["ok"] is True and pre_r.data["passed"] is False
    assert "missing_mobile_responsive_css" in pre_r.data["issues"]

    # Add responsive CSS to style.css -> single scenario & full 10-scenario suite pass
    css_up = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [
                {
                    "path": "style.css",
                    "op": "upsert",
                    "content": "/* Child Theme */\n@media (max-width: 768px) { .azom-ty-dashboard { display: grid; grid-template-columns: 1fr; } }\n",
                }
            ],
        },
        actor="oscar",
    )
    assert css_up.data["ok"] is True, css_up.data

    # Fail-closed honesty: without isolated PHP runtime, render_order_confirmation refuses functional pass
    no_rt = tools.execute(
        "wc_render_order_confirmation",
        {"site_id": "mock-shop", "plan_id": plan_id, "scenario": "paid_order", "require_all_sections": True},
        actor="jonatan",
    )
    assert no_rt.data["ok"] is True
    assert no_rt.data["passed"] is False
    assert no_rt.data["runtime_verified"] is False
    assert no_rt.data["functional_approval"] == "blocked_runtime_unavailable"

    # Inject faithful isolated PHP runtime simulator for Round-8 lifecycle check
    def _round8_php_runtime(ws_files: dict[str, str], *, mode: str, payload: dict | None = None, **_kw: object) -> dict[str, object]:
        del mode
        p = payload or {}
        fx = p.get("fixture") or {}
        if fx.get("valid_order_key") is False:
            html = "<section class='azom-ty-error'>Ogiltig ordernyckel — orderdetaljer dolda.</section>"
        elif str(fx.get("status") or "").lower() in {"failed", "cancelled", "refunded"}:
            html = "<section class='azom-ty-failed'>Betalningen misslyckades. Prøv igjen eller kontakt support.</section>"
        else:
            conv = 'data-conversion-state="paid"' if fx.get("is_paid", True) else 'data-conversion-state="unpaid"'
            ty_code = ws_files.get("inc/azom-thankyou_sections.php", "")
            has_sec = bool(ty_code and "woocommerce_thankyou" in ty_code)
            cur = str(fx.get("currency") or "NOK")
            items_html = "".join(
                f"<li>{it.get('name')} &times; {int(it.get('quantity') or 1)} — "
                f"{float(it.get('line_total') or it.get('unit_price') or 0.0):.2f} {cur}</li>"
                for it in (fx.get("line_items") or [])
            )
            total_val = float(fx.get("total") or 0.0)
            disc_val = float(fx.get("discount_total") or 0.0)
            ship_val = float(fx.get("shipping_total") or 0.0)
            tax_val = float(fx.get("tax_total") or 0.0)
            breakdown_rows = ""
            if disc_val > 0:
                breakdown_rows += f"<span>Rabat: {disc_val:.2f} {cur}</span>"
            if ship_val > 0:
                breakdown_rows += f"<span>Frakt: {ship_val:.2f} {cur}</span>"
            if tax_val > 0:
                breakdown_rows += f"<span>Moms: {tax_val:.2f} {cur}</span>"
            totals_html = (
                "<table class='order-total'>"
                f"<tr><th>Totalt</th><td><strong>{total_val:.2f} {cur}</strong></td></tr>"
                "</table>"
            )
            if has_sec:
                html = (
                    f"<div class='azom-ty-dashboard' {conv}>"
                    f"<div class='azom-ty-items'><ul>{items_html}</ul></div>"
                    f"<div class='azom-ty-totals'>{breakdown_rows}{totals_html}</div>"
                    "<div class='azom-ty-delivery'>PostNord 2-4 virkedager</div>"
                    "<div class='azom-ty-guides'>Monteringsguide</div>"
                    "<div class='azom-ty-accessories'>Tilbehør &amp; upsells</div>"
                    "<div class='azom-ty-support'><a href='/kontakt/'>Kontakt support</a></div>"
                    "</div>"
                )
            else:
                html = f"<div {conv}>{items_html}</div>"
        return {
            "ok": True,
            "runtime_executed": True,
            "availability": "available",
            "evidence_class": "runtime_execution",
            "rendered_html": html,
            "order_mutated_during_render": False,
            "order_mutations": [],
            "php_errors": [],
            "executed_hooks": [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}],
        }

    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.execute_woo_php_runtime", _round8_php_runtime)

    # Verify all 4 read-only workspace tools as Jonatan (viewer)
    single_r = tools.execute(
        "wc_render_order_confirmation",
        {"site_id": "mock-shop", "plan_id": plan_id, "scenario": "paid_order", "require_all_sections": True},
        actor="jonatan",
    )
    assert single_r.data["ok"] is True and single_r.data["passed"] is True, single_r.data
    assert single_r.data["runtime_verified"] is True

    matrix = tools.execute(
        "wc_test_purchase_flow",
        {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True},
        actor="jonatan",
    )
    assert matrix.data["ok"] is True
    assert matrix.data["passed"] is True, matrix.data
    assert matrix.data["runtime_verified"] is True
    assert matrix.data["total_count"] == len(ALL_PURCHASE_FLOW_SCENARIOS) == 10
    assert matrix.data["passed_count"] == 10
    assert matrix.data["disarmed_side_effects"] == {"payments": True, "emails": True, "live_tracking": True}

    cov = tools.execute(
        "wp_verify_deploy_coverage",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="jonatan",
    )
    assert cov.data["ok"] is True and cov.data["all_changes_deployable"] is True
    assert cov.data["coverage_pct"] == 100.0

    cmp_res = tools.execute(
        "wp_compare_rendered_changes",
        {"site_id": "mock-shop", "plan_id": plan_id, "path": "/checkout/order-received/"},
        actor="jonatan",
    )
    assert cmp_res.data["ok"] is True
    assert cmp_res.data["stages"]["preview"]["available"] is True
    assert cmp_res.data["stages"]["staging"]["available"] is False
