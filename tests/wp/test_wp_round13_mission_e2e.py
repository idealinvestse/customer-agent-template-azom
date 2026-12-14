"""End-to-end Round 13 acceptance tests: Thank You reference mission, repair, resume, withdrawal & surface parity."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import (  # noqa: E402
    MOCK_REGISTRY,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    passing_catalog,
    seed_mock_child_theme,
)
from test_p0_p1_round12_verification_policy import _install_fake_browser  # noqa: E402
from test_wp_staging_bot_and_cli import _run_cli, _setup_env  # noqa: E402
from test_wp_visual_intent_and_status_sv import _write_rect_png  # noqa: E402

from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.messenger_adapter import reply_to_messenger_messages  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.bot.wp_handlers import bind_criterion_callback_proposals  # noqa: E402
from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.rbac import clear_rbac_cache  # noqa: E402
from ecom_ops.wp_ops.agent_tools import (  # noqa: E402
    WpAgentTools,
    run_bounded_file_tool_loop,
)
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.mission_contract import (  # noqa: E402
    canonicalize_mission_contract,
    propose_mission_contract,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.verification_policy import VerificationPolicyService  # noqa: E402

_PRODUCT_A_GUIDE = "/monteringsguide/volvo/"
_PRODUCT_B_GUIDE = "/monteringsguide/bmw-video/"


def _require_php() -> str:
    php_bin = _woo_rt.resolve_php_binary()
    if not php_bin:
        pytest.skip("PHP CLI saknas i testmiljön")
    return php_bin


def _ty_functions_php() -> str:
    return (
        "<?php\n"
        "defined('ABSPATH') || exit;\n"
        "require_once __DIR__ . '/inc/thankyou-panel.php';\n"
        "add_action('wp_enqueue_scripts', function() { wp_enqueue_style('azom-child-ty', get_stylesheet_directory_uri() . '/style.css'); });\n"
    )


def _ty_style_css() -> str:
    return (
        "/*\nTheme Name: Azom Child\nTemplate: storefront\n*/\n"
        ".azom-ty-dashboard { display: grid; gap: 16px; padding: 16px; }\n"
        ".site-header { padding: 12px 16px; background: #141e32; color: #fff; }\n"
        "@media (max-width: 768px) { .azom-ty-dashboard { grid-template-columns: 1fr; } }\n"
    )


def _ty_panel_php(*, omit_product_b: bool) -> str:
    guide_b_branch = (
        ""
        if omit_product_b
        else (
            "        elseif (strpos($name, 'bmw') !== false || (int)$pid === 502) {\n"
            f"            $guides[] = ['name' => $item['name'], 'url' => '{_PRODUCT_B_GUIDE}', 'label' => 'Installationsguide BMW CarPlay (B)'];\n"
            "        }\n"
        )
    )
    return (
        "<?php\n"
        "defined('ABSPATH') || exit;\n"
        "add_action('woocommerce_thankyou', function($order_id) {\n"
        "    if (!$order_id || !function_exists('wc_get_order')) { return; }\n"
        "    $order = wc_get_order($order_id);\n"
        "    if (!$order || !is_object($order)) { return; }\n"
        "    $status = method_exists($order, 'get_status') ? strtolower((string)$order->get_status()) : 'completed';\n"
        "    if (!$order->key_is_valid($_GET['key'] ?? '')) { echo '<section class=\"azom-ty-notice\">Logg inn</section>'; return; }\n"
        "    if (!in_array($status, ['processing', 'completed', 'pending', 'on-hold'], true)) {\n"
        "        echo '<section class=\"azom-ty-error\"><p>Betalningen kunde inte bekräftas. Kontakta support.</p></section>';\n"
        "        return;\n"
        "    }\n"
        "    $items = method_exists($order, 'get_items') ? $order->get_items() : [];\n"
        "    $guides = [];\n"
        "    foreach ($items as $it) {\n"
        "        $pid = is_array($it) ? ($it['product_id'] ?? 0) : (method_exists($it, 'get_product_id') ? $it->get_product_id() : 0);\n"
        "        $iname = is_array($it) ? (string)($it['name'] ?? '') : (method_exists($it, 'get_name') ? (string)$it->get_name() : '');\n"
        "        $low = strtolower($iname);\n"
        "        $item = ['name' => $iname];\n"
        "        if (strpos($low, 'volvo') !== false || (int)$pid === 501) {\n"
        f"            $guides[] = ['name' => $iname, 'url' => '{_PRODUCT_A_GUIDE}', 'label' => 'Installationsguide Volvo CarPlay (A)'];\n"
        "        }\n"
        f"{guide_b_branch.replace('$name', '$low')}"
        "    }\n"
        "    echo '<header class=\"site-header\"><span>AZOM Store Header</span></header>';\n"
        "    echo '<div class=\"azom-ty-dashboard\" data-conversion-state=\"' . ($order->is_paid() ? 'paid' : 'pending') . '\">';\n"
        "    echo '<section class=\"azom-ty-items\"><h3>Köpta produkter</h3><ul>';\n"
        "    foreach ($items as $it) {\n"
        "        $iname = is_array($it) ? (string)($it['name'] ?? '') : (method_exists($it, 'get_name') ? (string)$it->get_name() : '');\n"
        "        $qty = is_array($it) ? (int)($it['quantity'] ?? 1) : (method_exists($it, 'get_quantity') ? (int)$it->get_quantity() : 1);\n"
        "        echo '<li>' . htmlspecialchars($iname) . ' x' . $qty . '</li>';\n"
        "    }\n"
        "    echo '</ul></section>';\n"
        "    $ship = method_exists($order, 'get_shipping_method') ? (string)$order->get_shipping_method() : '';\n"
        "    echo '<section class=\"azom-ty-delivery\"><p>Beräknad leveranstid: ' . htmlspecialchars($ship) . '</p></section>';\n"
        "    echo '<section class=\"azom-ty-guides\">';\n"
        "    foreach ($guides as $g) {\n"
        "        echo '<a href=\"' . htmlspecialchars($g['url']) . '\">' . htmlspecialchars($g['label']) . '</a> ';\n"
        "    }\n"
        "    echo '</section>';\n"
        "    echo '<section class=\"azom-ty-accessories\"><h4>Kompatibla tillbehör (#503)</h4><span>USB-C Ljudkabel</span></section>';\n"
        "    echo '<section class=\"azom-ty-support\"><a class=\"azom-support-btn\" href=\"/kontakt/\">Kontakta support</a></section>';\n"
        "    echo '</div>';\n"
        "}, 10, 1);\n"
    )


def _setup_r13_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    _install_fake_browser(monkeypatch, ok=True)
    seed_mock_child_theme(tmp_path, site_id="mock-shop", slug="azom-child")
    seed_mock_child_theme(tmp_path, site_id="mock-staging", slug="azom-child")
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    return svc, tools, plans


def test_round13_e2e_thankyou_reference_mission_repair_resume_withdrawal_and_staging_prod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_php()
    t0 = time.monotonic()
    tool_calls_used = 0
    repairs_count = 0

    def _call(name: str, args: dict[str, Any], *, actor: str = "agent") -> Any:
        nonlocal tool_calls_used
        tool_calls_used += 1
        return tools.execute(name, args, actor=actor)

    svc, tools, plans = _setup_r13_env(tmp_path, monkeypatch)

    # 1. Resolve renderer/owner & stop on unsupported third-party builder; persist contract
    ctx_classic = _call("wp_resolve_render_context", {"site_id": "mock-shop", "page_type": "thankyou"}, actor="jonatan")
    assert ctx_classic.data["ok"] is True

    builder_chk = _call(
        "wp_inspect_page_builder",
        {"site_id": "mock-shop", "include_pages": True},
        actor="jonatan",
    )
    assert builder_chk.data["ok"] is True

    unsupported_mc = propose_mission_contract(
        user_text="Skapa ny tacksida med skarp kortdebitering",
        site_id="mock-shop",
        plan_id="wr-111111111111",
        renderer="classic",

    )
    # Also ensure unsupported renderer stops cleanly via verification policy
    assert canonicalize_mission_contract(
        {
            **unsupported_mc,
            "requirements": [{"requirement_id": "unsupported_third_party_builder"}],
        }
    )["requirements"][0]["verification_method"] == "unsupported_blocked"

    # Open isolated workspace
    opened = _call(
        "wp_open_review_workspace",
        {
            "site_id": "mock-shop",
            "kind": "theme",
            "slug": "azom-child",
            "summary": "Ny tacksida med produkter, leveranstid, guider per produkt, tillbehör och kontaktknapp",
        },
        actor="agent",
    )
    assert opened.data["ok"] is True, opened.data
    pid = str(opened.data["plan_id"])

    contract = canonicalize_mission_contract(
        {
            "mission_id": f"ty-{pid}",
            "mission_summary": "Tacksida för mock-shop med produkter A+B, leveranstid, guider, tillbehör & kontaktknapp",
            "site_id": "mock-shop",
            "plan_id": pid,
            "contract_revision": 1,
            "renderer": "classic",
            "target_type": "thankyou_page",
            "requirements": [
                {"requirement_id": "order_items_and_quantities"},
                {"requirement_id": "delivery_estimate_displayed"},
                {"requirement_id": "per_product_installation_guides"},
                {"requirement_id": "relevant_accessories_upsell"},
                {"requirement_id": "support_contact_cta"},
                {"requirement_id": "order_status_error_isolation"},
                {"requirement_id": "preserve_site_header"},
                {"requirement_id": "staging_visual_signoff"},
            ],
        }
    )
    assert plans.store.bind_mission_contract("mock-shop", pid, contract).ok is True

    # 2. Attempt 1: intentionally omit Product B's guide -> MUST fail specific requirement & refuse staging/prod deploy
    assert _call(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "changes": [
                {"path": "functions.php", "op": "upsert", "content": _ty_functions_php()},
                {"path": "style.css", "op": "upsert", "content": _ty_style_css()},
                {"path": "inc/thankyou-panel.php", "op": "upsert", "content": _ty_panel_php(omit_product_b=True)},
            ],
        },
        actor="agent",
    ).data["ok"] is True
    assert _call("wp_workspace_static_checks", {"site_id": "mock-shop", "plan_id": pid}, actor="agent").data["ok"] is True

    from functools import partial

    from ecom_ops.wp_ops import woo_dev_engine as engine
    from ecom_ops.wp_ops.tools import woo_runtime_tools

    catalog = [
        {"product_id": 501, "name": "Volvo Adapter A", "guide_url": _PRODUCT_A_GUIDE, "price": 1500},
        {"product_id": 502, "name": "BMW Adapter B", "guide_url": _PRODUCT_B_GUIDE, "price": 1900},
    ]

    pf_bad = _call(
        "wc_test_purchase_flow",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "require_all_sections": True,
        },
        actor="agent",
    )
    assert pf_bad.data["passed"] is False
    assert pf_bad.data["guide_isolation_verified"] is False
    assert "missing_product_guide" in ",".join(pf_bad.data.get("issues") or []) or any(
        not r.get("passed") for r in (pf_bad.data.get("scenario_results") or [])
    )

    acc_bad = _call("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": pid}, actor="agent")
    assert acc_bad.data["ready_for_staging"] is False
    bad_row = plans.get(pid, site_id="mock-shop")
    assert bad_row is not None
    # Zero deployment writes allowed while broken!
    no_stg = svc.deploy_to_staging(
        "mock-shop",
        pid,
        base_sha256=str(bad_row["base_sha256"]),
        work_sha256=str(bad_row["work_sha256"]),
        actor="oscar",
    )
    assert no_stg.ok is False
    assert ChangeLedger(tmp_path).list_changes(site_id="mock-shop") == []
    assert ChangeLedger(tmp_path).list_changes(site_id="mock-staging") == []

    # Repair: add Product B guide & re-verify A+B AND B-only isolation in real PHP
    repairs_count += 1
    assert _call(
        "wp_workspace_patch_file",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "path": "inc/thankyou-panel.php",
            "old_text": _ty_panel_php(omit_product_b=True),
            "new_text": _ty_panel_php(omit_product_b=False),
        },
        actor="agent",
    ).data["ok"] is True
    assert _call("wp_workspace_run_checks", {"site_id": "mock-shop", "plan_id": pid}, actor="agent").data["ok"] is True

    pf_good = _call(
        "wc_test_purchase_flow",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "require_all_sections": True,
        },
        actor="agent",
    )
    assert pf_good.data["passed"] is True, [(r["scenario"],r.get("issues")) for r in pf_good.data["scenario_results"] if not r["passed"]]
    assert pf_good.data["guide_isolation_verified"] is True
    assert pf_good.data["runtime_verified"] is True
    assert pf_good.data["passed_count"] == pf_good.data["total_count"] == 10

    # Also test classic + block confirmation renders explicitly & confirm B-only hides A's guide
    monkeypatch.setattr(woo_runtime_tools, "build_synthetic_order_fixture",
                        partial(engine.build_synthetic_order_fixture, catalog_items=catalog[1:]))
    b_only_render = _call(
        "wc_runtime_render_confirmation",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
        },
        actor="agent",
    )
    assert b_only_render.data["ok"] is True, b_only_render.data
    assert _PRODUCT_B_GUIDE in b_only_render.data["rendered_html"]
    assert _PRODUCT_A_GUIDE not in b_only_render.data["rendered_html"]

    # Block renderer confirmation check
    block_files = {
        "functions.php": _ty_functions_php(),
        "inc/thankyou-panel.php": _ty_panel_php(omit_product_b=False),
        "templates/order-confirmation.html": "<p>Block fixture</p>",
    }
    blk_render = _woo_rt.execute_woo_php_runtime(
        block_files, mode="render_confirmation", component_kind="theme", component_slug="azom-child",
        payload={"fixture": engine.build_synthetic_order_fixture("paid_order", catalog_items=catalog[:1])},
    )
    assert "Block fixture" in blk_render["rendered_html"]
    assert _PRODUCT_A_GUIDE in blk_render["rendered_html"]
    assert _PRODUCT_B_GUIDE not in blk_render["rendered_html"]

    # 3. Scope, deploy coverage, responsive CDP & protected header visual check + "Fortsätt" interrupt/resume
    assert _call("wp_verify_change_scope", {"site_id": "mock-shop", "plan_id": pid, "intended_scope": "global"}, actor="agent").data["ok"] is True
    assert _call("wp_verify_deploy_coverage", {"site_id": "mock-shop", "plan_id": pid}, actor="agent").data["all_changes_deployable"] is True
    assert _call(
        "wp_browser_interact",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "html": b_only_render.data["rendered_html"],
            "viewports": ["mobile_small", "tablet", "desktop"],
        },
        actor="agent",
    ).data["ok"] is True

    ws_root = workspace_root(tmp_path, "mock-shop", pid)
    art_dir = ws_root / "artifacts"
    # Header y=0..6 stays protected (identical), while thankyou panel y=10..26 changes inside allowed box
    _write_rect_png(art_dir / "ty-base-desktop.png", 40, 40, (250, 250, 250), (0, 0, 40, 6, (20, 30, 50)), (10, 10, 26, 26, (220, 220, 220)))
    _write_rect_png(art_dir / "ty-after-desktop.png", 40, 40, (250, 250, 250), (0, 0, 40, 6, (20, 30, 50)), (10, 10, 26, 26, (15, 118, 110)))
    assert _call(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "baseline_screenshot": "ty-base-desktop.png",
            "candidate_screenshot": "ty-after-desktop.png",
            "allowed_regions": [{"name": "thankyou_panel", "selector": ".azom-ty-dashboard", "bbox": {"x": 10, "y": 10, "width": 16, "height": 16}}],
            "protected_regions": [{"name": "site_header", "selector": "header.site-header", "bbox": {"x": 0, "y": 0, "width": 40, "height": 6}}],
            "required_visible_controls": [{"selector": ".azom-support-btn", "region": "thankyou_panel", "visible": True, "width": 120, "height": 38, "aligned": True, "interactive": True}],
        },
        actor="agent",
    ).data["ok"] is True

    # Simulate budget interruption -> "Fortsätt" resume executes next required step cleanly
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_MAX_CALLS", 1)
    monkeypatch.setattr("ecom_ops.wp_ops.agent_tools.FILE_LOOP_MAX_CALLS", 1)
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_HARD_MAX_CALLS", 1)
    first_turn = run_bounded_file_tool_loop(
        f'<tool_call>{{"name":"wp_verify_mission_completion","arguments":{{"site_id":"mock-shop","plan_id":"{pid}"}}}}</tool_call>',
        [{"role": "user", "content": "Verifiera tacksidan"}],
        complete=lambda _m: ("Paused on budget", 0.0),
        actor="agent",
        channel="telegram",
        conversation_id="telegram:r13-resume",
        tools=tools,
        context={"site_id": "mock-shop"},
        allow_wp_first=True,
    )
    assert first_turn.stop_reason in {"incomplete", "call_budget"}, first_turn.content
    assert pid in first_turn.content
    assert "forts" in first_turn.content.lower()
    resumed = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=resumed)
    assert resumed.mission_status_sv("mock-shop", pid, actor="agent").data["state"] == "incomplete"

    # Finalize acceptance before late withdrawal test
    verdict = _call("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": pid}, actor="agent").data
    assert verdict["ready_for_staging"] is True, verdict.get("blocking_reasons")
    assert svc.mission_status_sv("mock-shop", pid, actor="agent").data["state"] == "ready_for_staging"

    # Inject late failing browser audit on SAME work_sha256 -> readiness withdrawn in BOTH chat status & gate!
    _install_fake_browser(monkeypatch, ok=False)
    late_br = _call(
        "wp_browser_interact",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "html": b_only_render.data["rendered_html"],
            "viewports": ["mobile_small", "tablet", "desktop"],
        },
        actor="agent",
    )
    assert late_br.data["ok"] is False
    assert svc.mission_status_sv("mock-shop", pid, actor="agent").data["state"] == "incomplete"
    cur_row = plans.get(pid, site_id="mock-shop")
    assert cur_row is not None
    assert VerificationPolicyService.check_promotion_gate(ws_root, str(cur_row["work_sha256"]), plan_row=cur_row) is not None

    # Recover with fresh passing browser audit & re-verify acceptance
    _install_fake_browser(monkeypatch, ok=True)
    assert _call(
        "wp_browser_interact",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "html": b_only_render.data["rendered_html"],
            "viewports": ["mobile_small", "tablet", "desktop"],
        },
        actor="agent",
    ).data["ok"] is True
    verdict = _call("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": pid}, actor="agent").data
    assert verdict["ready_for_staging"] is True, verdict.get("blocking_reasons")

    # Mock staging -> independent render -> human criterion approval -> staging sign-off -> Oscar prod promote -> verify prod
    cur_row = plans.get(pid, site_id="mock-shop")
    assert cur_row is not None
    bsha = str(cur_row["base_sha256"])
    wsha = str(cur_row["work_sha256"])
    staged = svc.deploy_to_staging("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar")
    assert staged.ok, staged.message
    # Render a fresh copy from the mock staging Bridge, outside the sandbox workspace.
    import base64

    promotion = svc._staging_promotion()
    _, _, staging_site, error = promotion._resolve_pair("mock-shop")
    assert error is None and staging_site is not None
    bridge = promotion._bridge_for(staging_site)
    assert bridge is not None and not bridge.is_live
    deployed_files = {}
    for rel in ("functions.php", "inc/thankyou-panel.php", "style.css"):
        snap = bridge.get_snapshot(kind="theme_file", slug="azom-child", path=rel)
        assert snap["exists"]
        deployed_files[rel] = base64.b64decode(snap["content"], validate=True).decode()
    observed = _woo_rt.execute_woo_php_runtime(
        deployed_files, mode="render_confirmation", component_kind="theme", component_slug="azom-child",
        payload={"fixture": engine.build_synthetic_order_fixture("paid_order", catalog_items=catalog[1:])},
    )
    assert _PRODUCT_B_GUIDE in observed["rendered_html"]
    assert _PRODUCT_A_GUIDE not in observed["rendered_html"]
    assert not svc.verify_staging_render("mock-staging", pid, actor="jonatan").ok
    assert not svc.get_pending_reviews("mock-staging", pid, actor="jonatan").ok
    assert not svc.mission_status_sv("mock-staging", pid, actor="jonatan").ok
    assert _call(
        "wp_verify_staging_render",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "fixture_ids": ["staging_synthetic_paid_order"],
            "render_probe": {"active_theme": "azom-child", "deployed_work_sha256": wsha, "html": observed["rendered_html"]},
        },
        actor="jonatan",
    ).data["ok"] is True
    assert svc.record_criterion_review(
        "mock-shop",
        pid,
        criterion="visual_design_human_signoff",
        decision="approved",
        work_sha256=wsha,
        actor="jonatan",
        note="Godkänd på staging inkl. bevarat sidhuvud",
    ).ok is True
    assert svc.verify_deployment("mock-shop", pid, target="staging", actor="oscar").ok
    assert svc.approve_staging_review("mock-shop", pid, work_sha256=wsha, actor="jonatan", note="Staging OK").ok is True
    prom = svc.promote_to_production("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar")
    assert prom.ok is True, prom.data
    assert svc.mission_status_sv("mock-shop", pid, actor="oscar").data["state"] == "deployed"
    ver_prod = svc.verify_deployment("mock-shop", pid, target="production", actor="oscar")
    assert ver_prod.ok is True

    final_sv = svc.mission_status_sv("mock-shop", pid, actor="oscar").data
    assert final_sv["state"] == "production_verified"
    elapsed_s = round(time.monotonic() - t0, 3)
    report = _call("wp_verify_mission_completion", {"site_id": "mock-shop", "plan_id": pid}).data
    assert {r["requirement_id"] for r in report["requirements"]} == {
        r["requirement_id"] for r in contract["requirements"]
    }
    assert all(r["ok"] for r in report["requirements"]), report["missing_criteria"]
    assert repairs_count == 1
    assert tool_calls_used >= 10
    assert elapsed_s > 0


def test_round13_e2e_surface_target_isolation_expired_callback_and_channel_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _require_php()
    svc, tools, plans = _setup_r13_env(tmp_path, monkeypatch)

    # 1. Single-SKU + control-SKU interaction isolation + product+cart + checkout surfaces
    prod_pid_res = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Produkt + varukorg + kassa"},
        actor="agent",
    )
    prod_pid = str(prod_pid_res.data["plan_id"])
    assert tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": prod_pid,
            "changes": [
                {
                    "path": "functions.php",
                    "op": "upsert",
                    "content": (
                        "<?php\ndefined('ABSPATH') || exit;\n"
                        "add_action('woocommerce_before_calculate_totals', function($c){});\n"
                        "add_action('woocommerce_after_checkout_validation', function($d, $e){}, 10, 2);\n"
                    ),
                },
                {"path": "style.css", "op": "upsert", "content": _ty_style_css()},
            ],
        },
        actor="agent",
    ).data["ok"] is True

    pi = tools.execute(
        "wc_test_product_interactions",
        {"site_id": "mock-shop", "plan_id": prod_pid, "product_id": 501, "control_product_id": 999991},
        actor="agent",
    )
    assert pi.data["passed"] is True
    assert pi.data["target"]["product_id"] == 501
    assert pi.data["control_render"]["product_id"] == 999991

    cf = tools.execute("wc_test_cart_flow", {"site_id": "mock-shop", "plan_id": prod_pid}, actor="agent")
    assert cf.data["passed"] is True
    chk = tools.execute("wc_test_checkout_flow", {"site_id": "mock-shop", "plan_id": prod_pid}, actor="agent")
    assert chk.data["passed"] is True

    # 2. Content-only page_draft + CSS-only workspace detection isolation
    page_pid = str(
        tools.execute(
            "wp_open_review_workspace",
            {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Kampanjsida page_draft"},
            actor="agent",
        ).data["plan_id"]
    )
    assert tools.execute(
        "wp_workspace_page_draft",
        {"site_id": "mock-shop", "plan_id": page_pid, "slug": "kampanj-carplay", "title": "CarPlay Guide", "body_html": "<p>Trygg guide</p>"},
        actor="agent",
    ).data["ok"] is True
    assert "landing_page" in tools.execute("wp_analyze_change_impact", {"site_id": "mock-shop", "plan_id": page_pid}, actor="jonatan").data["detected_profiles"]

    css_pid = str(
        tools.execute(
            "wp_open_review_workspace",
            {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Ren CSS-knappfärg"},
            actor="oscar",
        ).data["plan_id"]
    )
    assert tools.execute(
        "wp_workspace_patch_file",
        {
            "site_id": "mock-shop",
            "plan_id": css_pid,
            "path": "style.css",
            "old_text": ".btn { background: #111; color: #fff; }",
            "new_text": ".btn { background: #0f766e; color: #fff; }\n@media (max-width: 768px) { .btn { width: 100%; } }",
        },
        actor="oscar",
    ).data["ok"] is True
    assert tools.execute("wp_analyze_change_impact", {"site_id": "mock-shop", "plan_id": css_pid}, actor="jonatan").data["primary_profile_id"] == "css_only"

    assert tools.execute("wp_workspace_run_checks", {"site_id": "mock-shop", "plan_id": css_pid}, actor="oscar").data["ok"] is True
    # 3. Cross-site target switch & expired callback isolation
    assert tools.execute("wp_verify_change_scope", {"site_id": "mock-shop", "plan_id": css_pid, "intended_scope": "global"}, actor="oscar").data["ok"] is True
    assert tools.execute("wp_browser_interact", {"site_id": "mock-shop", "plan_id": css_pid, "html": "<button class='btn'>OK</button>", "viewports": ["mobile_small", "tablet", "desktop"]}, actor="oscar").data["ok"] is True
    assert tools.execute("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": css_pid}, actor="oscar").data["ready_for_staging"] is True
    css_row = plans.get(css_pid, site_id="mock-shop")
    assert css_row is not None
    wsha = str(css_row["work_sha256"])
    bsha = str(css_row["base_sha256"])

    # Switching target site in follow-up must fail (never cross targets)
    cross_stg = svc.deploy_to_staging("mock-staging", css_pid, base_sha256=bsha, work_sha256=wsha, actor="oscar")
    assert cross_stg.ok is False

    # Expired callback rejected fail-closed
    store = ConversationStore(tmp_path / "conv.sqlite3")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=store, proposal_store=jstore)
    cb_ok, _cb_no = bind_criterion_callback_proposals(
        bot,
        300,
        plan=css_row,
        actor="jonatan",
        criterion="visual_design_human_signoff",
        ttl_seconds=0,
    )
    with monkeypatch.context() as clock:
        expired_at = time.time() + 120
        clock.setattr("ecom_ops.bot.job_store._now", lambda: expired_at)
        expired_rep = bot.handle_callback(300, cb_ok)
    assert "gått ut" in expired_rep.text.lower() or "saknas" in expired_rep.text.lower()

    # 4. Identical status verdict parity across Telegram, Messenger, Dashboard & CLI after staging + render check
    assert svc.deploy_to_staging("mock-shop", css_pid, base_sha256=bsha, work_sha256=wsha, actor="oscar").ok is True
    assert svc.verify_staging_render("mock-shop", css_pid, actor="jonatan", render_probe={"active_theme": "azom-child"}).ok is True

    expected_state = svc.mission_status_sv("mock-shop", css_pid, actor="jonatan").data["state"]
    assert expected_state == "staging_verified"

    tg_plan = bot.handle(300, f"/wp plan {css_pid}")
    assert "Staging verifierad" in tg_plan.text
    msg_payloads = reply_to_messenger_messages(tg_plan)
    assert any("Staging verifierad" in (m.get("text") or m.get("attachment", {}).get("payload", {}).get("text") or "") for m in msg_payloads)

    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()
    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    dash_html = client.get(f"/wp/mock-shop/reviews/{css_pid}", headers=dashboard_auth_headers(client, "jonatan")).get_data(as_text=True)
    assert f'data-mission-status-sv="{expected_state}"' in dash_html

    rc_cli, cli_data = _run_cli(["--mock", "--actor", "jonatan", "wp", "staging-status", "--id", "mock-shop"], capsys)
    assert rc_cli == 0
    assert any(r["plan_id"] == css_pid and r["state"] == expected_state for r in cli_data["data"]["active_plan_statuses_sv"])
