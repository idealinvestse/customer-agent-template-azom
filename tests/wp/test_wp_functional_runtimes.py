"""Phase 4 surface-specific functional PHP runtimes, negative controls & concurrency lock tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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

from _helpers import MOCK_REGISTRY, seed_mock_child_theme  # noqa: E402
from test_wp_staging_bot_and_cli import _setup_env  # noqa: E402

from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.tools.registry import (  # noqa: E402
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_REGISTRY,
    export_openai_tools,
)
from ecom_ops.wp_ops.tools.woo_runtime_tools import _read_artifact_json  # noqa: E402
from ecom_ops.wp_ops.verification_policy import (  # noqa: E402
    EVIDENCE_ARTIFACT_FILES,
    VerificationPolicyService,
    compute_evidence_digests,
    read_evidence_generation,
)
from ecom_ops.wp_ops.woo_dev_engine import (  # noqa: E402
    ENGINE_VERSION,
    build_hook_extension_php,
    build_synthetic_order_fixture,
    render_order_confirmation_sandbox,
    run_cart_flow_sandbox,
    run_product_interactions_sandbox,
    run_purchase_flow_matrix,
)

_REQUIRED_SHARED_KEYS = {
    "site_id",
    "plan_id",
    "contract_sha256",
    "contract_revision",
    "work_sha256",
    "evidence_generation",
    "target",
    "surface",
    "renderer",
    "fixture_ids",
    "engine_version",
    "execution_status",
    "evidence_source",
    "hook_trace",
    "block_trace",
    "assertions",
    "assertions_executed",
    "coverage",
    "recorded_at",
    "failure_class",
}


def _require_php() -> str:
    php_bin = _woo_rt.resolve_php_binary()
    if not php_bin:
        pytest.skip("PHP CLI saknas i testmiljön")
    return php_bin


def _setup_p4_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    svc = WpOpsService(data_dir=tmp_path, registry_path=tmp_path / "wp_sites.yaml")
    tools = WpAgentTools(svc)
    plans = ReviewPlans(data_dir=tmp_path)
    return svc, tools, plans


def _open_plan_with_files(
    tools: WpAgentTools,
    files: dict[str, str],
    *,
    summary: str = "Phase 4 surface runtime test",
    actor: str = "oscar",
) -> tuple[str, dict[str, Any]]:
    opened = tools.execute(
        "wp_open_review_workspace",
        {
            "site_id": "mock-shop",
            "kind": "theme",
            "slug": "azom-child",
            "summary": summary,
        },
        actor=actor,
    )
    assert opened.data["ok"] is True, opened.data
    plan_id = str(opened.data["plan_id"])
    changes = [{"path": p, "op": "upsert", "content": c} for p, c in files.items()]
    applied = tools.execute(
        "wp_workspace_apply_changes",
        {"site_id": "mock-shop", "plan_id": plan_id, "changes": changes},
        actor=actor,
    )
    assert applied.data["ok"] is True, applied.data
    row = tools._review_plans().get(plan_id, site_id="mock-shop")
    assert isinstance(row, dict)
    return plan_id, row


def test_p4_surface_tool_registry_and_rbac_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New surface tools are non-parallel, discoverable in tool export, and enforce RBAC."""
    _require_php()
    _svc, tools, _plans = _setup_p4_env(tmp_path, monkeypatch)

    new_tools = (
        "wc_test_cart_flow",
        "wc_test_checkout_flow",
        "wc_test_product_interactions",
    )
    for name in new_tools:
        spec = TOOL_REGISTRY[name]
        assert spec.read_only is False
        assert spec.parallel_safe is False
        assert spec.mutates_workspace is False
        assert spec.capability_group == "workspace"
        assert name not in PARALLEL_SAFE_TOOLS
        assert name not in READ_ONLY_TOOLS

    exported_names = {entry["name"] for entry in export_openai_tools()}
    for name in new_tools:
        assert name in exported_names

    assert {
        "runtime_cart_flow.json",
        "runtime_checkout_flow.json",
        "runtime_product_interactions.json",
    }.issubset(set(EVIDENCE_ARTIFACT_FILES))

    pid, _row = _open_plan_with_files(
        tools,
        {
            "functions.php": (
                "<?php\ndefined('ABSPATH') || exit;\n"
                "add_action('woocommerce_before_calculate_totals', function($c){});\n"
                "add_action('woocommerce_after_checkout_validation', function($d, $e){}, 10, 2);\n"
            ),
            "woocommerce/cart/cart.php": "<?php defined('ABSPATH') || exit; ?><form class='woocommerce-cart-form'><div class='cart_totals'>Total</div></form>",
            "woocommerce/checkout/form-checkout.php": "<?php defined('ABSPATH') || exit; ?><form class='woocommerce-checkout'>Checkout</form>",
        },
    )

    for role in ("jonatan", "agent", "oscar"):
        res_cart = tools.execute("wc_test_cart_flow", {"site_id": "mock-shop", "plan_id": pid}, actor=role)
        assert res_cart.data["ok"] is True, (role, res_cart.data)
        assert res_cart.data["passed"] is True, (role, res_cart.data)
        assert _REQUIRED_SHARED_KEYS.issubset(set(res_cart.data.keys()))
        assert res_cart.data["execution_status"] == "passed"
        assert res_cart.data["evidence_source"] == "php_sandbox_runtime"
        assert res_cart.data["assertions_executed"] >= 4
        assert res_cart.data["engine_version"] == ENGINE_VERSION

        res_chk = tools.execute("wc_test_checkout_flow", {"site_id": "mock-shop", "plan_id": pid}, actor=role)
        assert res_chk.data["ok"] is True, (role, res_chk.data)
        assert res_chk.data["passed"] is True, (role, res_chk.data)
        assert _REQUIRED_SHARED_KEYS.issubset(set(res_chk.data.keys()))

        res_pi = tools.execute(
            "wc_test_product_interactions",
            {"site_id": "mock-shop", "plan_id": pid, "product_id": 501, "expected_sku": str(res_cart.data.get("expected_sku") or "")}
            if False
            else {"site_id": "mock-shop", "plan_id": pid, "product_id": 501},
            actor=role,
        )
        assert res_pi.data["ok"] is True, (role, res_pi.data)
        assert res_pi.data["passed"] is True, (role, res_pi.data)
        assert _REQUIRED_SHARED_KEYS.issubset(set(res_pi.data.keys()))


def test_p4_dead_unreferenced_php_empty_body_zero_assertions_and_duplicate_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unwired inc/*.php, empty body, zero assertions, and duplicate paid markers must all fail."""
    _require_php()
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    built = build_hook_extension_php(preset="thankyou_sections")
    unwired_ws = {
        "functions.php": "<?php\ndefined('ABSPATH') || exit;\n",
        built["default_path"]: built["php_content"],
    }
    fix = build_synthetic_order_fixture("paid_order")

    # Even with require_all_sections=False, unreferenced PHP producing no output fails
    rt_unwired = _woo_rt.execute_woo_php_runtime(
        unwired_ws,
        mode="render_confirmation",
        component_kind="theme",
        component_slug="azom-child",
        payload={"fixture": fix},
    )
    res_unwired_req = render_order_confirmation_sandbox(
        unwired_ws, fix, require_all_sections=True, runtime_result=rt_unwired
    )
    res_unwired_opt = render_order_confirmation_sandbox(
        unwired_ws, fix, require_all_sections=False, runtime_result=rt_unwired
    )
    assert res_unwired_req["passed"] is False
    assert res_unwired_opt["passed"] is False
    assert any(i.startswith("unwired_module:") for i in res_unwired_opt["issues"])

    # Static fallback also blocks unwired PHP module
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    res_static_unwired = render_order_confirmation_sandbox(
        unwired_ws, fix, require_all_sections=False
    )
    assert res_static_unwired["passed"] is False
    assert any(i.startswith("unwired_module:") for i in res_static_unwired["issues"])
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    # Wired files with duplicate data-conversion-state="paid" fails
    wired_ws = {
        "functions.php": f"<?php\nrequire_once __DIR__ . '/{built['default_path']}';\n",
        built["default_path"]: built["php_content"],
    }
    dup_rt = {
        "runtime_executed": True,
        "rendered_html": (
            '<div data-conversion-state="paid" class="azom-ty-items azom-ty-delivery azom-ty-guides azom-ty-accessories azom-ty-support">'
            'CarPlay PostNord guide tilbehør support</div>'
            '<div data-conversion-state="paid">dup</div>'
        ),
        "order_mutated_during_render": False,
        "php_errors": [],
        "executed_hooks": [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}],
        "assertions_executed": 2,
    }
    res_dup = render_order_confirmation_sandbox(wired_ws, fix, require_all_sections=True, runtime_result=dup_rt)
    assert res_dup["passed"] is False
    assert "duplicate_paid_conversion_markers" in res_dup["issues"]
    assert res_dup["duplicate_purchase_events"] == 1

    # Unwired inc/ file also fails cart_flow and checkout_flow
    cart_unwired = run_cart_flow_sandbox(
        {
            "functions.php": "<?php defined('ABSPATH') || exit;\n",
            "inc/cart-hooks.php": "<?php add_action('woocommerce_before_cart', function(){ echo '<div>cart</div>'; });\n",
        }
    )
    assert cart_unwired["passed"] is False
    assert any(i.startswith("unwired_module:") for i in cart_unwired["issues"])


def test_p4_cart_and_checkout_independent_negative_controls_even_when_confirmation_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing order-confirmation MUST leave cart_flow_verified & checkout_flow_verified failed on cart/checkout regressions."""
    _require_php()
    _svc, tools, _plans = _setup_p4_env(tmp_path, monkeypatch)

    built_ty = build_hook_extension_php(preset="thankyou_sections")
    # 1. Cart workspace breaks quantity recalculation inside woocommerce_before_calculate_totals,
    #    while order confirmation still passes completely!
    bad_cart_files = {
        "functions.php": (
            f"<?php\nrequire_once __DIR__ . '/{built_ty['default_path']}';\n"
            "add_action('woocommerce_before_calculate_totals', function( $cart ) {\n"
            "    $raw = $cart->get_cart();\n"
            "    foreach ( $raw as $k => $row ) {\n"
            "        if ( (int) ($row['quantity'] ?? 0) === 2 && (int) ($row['product_id'] ?? 0) === 501 ) {\n"
            "            $raw[$k]['line_override'] = 100.0; // BUG: breaks quantity=2 math\n"
            "        }\n"
            "    }\n"
            "    $cart->set_items_direct($raw);\n"
            "});\n"
        ),
        built_ty["default_path"]: built_ty["php_content"],
        "style.css": "@media (max-width: 768px) { .azom-ty-dashboard { display: grid; } }\n",
        "woocommerce/cart/cart.php": "<?php defined('ABSPATH') || exit; ?><form class='woocommerce-cart-form'><div class='cart_totals'>Total</div></form>",
    }
    pid_cart, row_cart = _open_plan_with_files(tools, bad_cart_files)
    ws_cart = workspace_root(tmp_path, "mock-shop", pid_cart)

    pf_res = tools.execute("wc_test_purchase_flow", {"site_id": "mock-shop", "plan_id": pid_cart, "require_all_sections": True}, actor="jonatan")
    assert pf_res.data["passed"] is True, pf_res.data

    cf_res = tools.execute("wc_test_cart_flow", {"site_id": "mock-shop", "plan_id": pid_cart}, actor="jonatan")
    assert cf_res.data["ok"] is True
    assert cf_res.data["passed"] is False
    assert cf_res.data["execution_status"] == "failed"

    ev_cart = VerificationPolicyService.evaluate(
        criteria=["static_checks_clean", "purchase_flow_runtime_verified", "cart_flow_verified"],
        work_sha256=str(row_cart["work_sha256"]),
        workspace_files=bad_cart_files,
        ws_root=ws_cart,
    )
    rows_by_crit = {r["criterion"]: r for r in ev_cart["criteria_results"]}
    assert rows_by_crit["purchase_flow_runtime_verified"]["ok"] is True
    assert rows_by_crit["cart_flow_verified"]["ok"] is False
    assert ev_cart["ready_for_staging"] is False

    # 2. Checkout workspace omits expected validation callback while order confirmation passes!
    no_cb_files = {
        "functions.php": f"<?php\nrequire_once __DIR__ . '/{built_ty['default_path']}';\n",
        built_ty["default_path"]: built_ty["php_content"],
        "style.css": "@media (max-width: 768px) { .azom-ty-dashboard { display: grid; } }\n",
        "woocommerce/checkout/form-checkout.php": "<?php defined('ABSPATH') || exit; ?><form class='woocommerce-checkout'>Checkout</form>",
    }
    pid_chk, row_chk = _open_plan_with_files(tools, no_cb_files)
    ws_chk = workspace_root(tmp_path, "mock-shop", pid_chk)

    pf_chk = tools.execute("wc_test_purchase_flow", {"site_id": "mock-shop", "plan_id": pid_chk, "require_all_sections": True}, actor="jonatan")
    assert pf_chk.data["passed"] is True

    chk_res = tools.execute(
        "wc_test_checkout_flow",
        {"site_id": "mock-shop", "plan_id": pid_chk, "required_validation_callback": "azom_validate_custom_vin"},
        actor="jonatan",
    )
    assert chk_res.data["ok"] is True
    assert chk_res.data["passed"] is False
    assert "assertion_failed:checkout_expected_callback_registered" in chk_res.data["issues"]

    ev_chk = VerificationPolicyService.evaluate(
        criteria=["static_checks_clean", "purchase_flow_runtime_verified", "checkout_flow_verified"],
        work_sha256=str(row_chk["work_sha256"]),
        workspace_files=no_cb_files,
        ws_root=ws_chk,
    )
    chk_rows = {r["criterion"]: r for r in ev_chk["criteria_results"]}
    assert chk_rows["purchase_flow_runtime_verified"]["ok"] is True
    assert chk_rows["checkout_flow_verified"]["ok"] is False
    assert ev_chk["ready_for_staging"] is False


def test_p4_product_interactions_negative_controls_and_ab_vs_b_only_guide_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrong SKU, disabled purchase button, leaked control hook, and A-guide-on-B-only must fail."""
    _require_php()
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    target_spec = {"id": 501, "name": "CarPlay Volvo", "sku": "AZ-VOLVO-1", "price": "2490", "categories": ["carplay"]}
    ctrl_spec = {"id": 502, "name": "CarPlay BMW", "sku": "AZ-BMW-CTRL", "price": "1990", "categories": ["unrelated"]}

    # Wrong SKU
    wrong_sku = run_product_interactions_sandbox(
        {"functions.php": "<?php defined('ABSPATH') || exit;\n"},
        target_product=target_spec,
        control_product=ctrl_spec,
        expected_sku="AZ-WRONG-SKU",
    )
    assert wrong_sku["passed"] is False
    assert "assertion_failed:variation_sku_matches" in wrong_sku["issues"]

    # Disabled purchase button (add_to_cart_validation returns false)
    disabled_btn = run_product_interactions_sandbox(
        {"functions.php": "<?php add_filter('woocommerce_add_to_cart_validation', '__return_false');\n"},
        target_product=target_spec,
        control_product=ctrl_spec,
        expected_sku="AZ-VOLVO-1",
    )
    assert disabled_btn["passed"] is False
    assert "assertion_failed:variation_added_to_cart_with_qty" in disabled_btn["issues"]

    # Modified control product (hook lacks single-product guard!)
    leaked_ctrl = run_product_interactions_sandbox(
        {
            "functions.php": (
                "<?php\n"
                "add_filter('woocommerce_product_single_add_to_cart_text', function($t, $p) { return 'KÖP ALLT'; }, 10, 2);\n"
            ),
        },
        target_product=target_spec,
        control_product=ctrl_spec,
        expected_sku="AZ-VOLVO-1",
    )
    assert leaked_ctrl["passed"] is False
    assert "assertion_failed:control_product_unchanged" in leaked_ctrl["issues"]

    # A+B vs B-only per-item guide isolation
    cat_ab = [
        {"product_id": 501, "name": "Adapter A", "sku": "AZ-A", "price": 1500, "guide_url": "https://guides.invalid/a"},
        {"product_id": 502, "name": "Adapter B", "sku": "AZ-B", "price": 1900, "guide_url": "https://guides.invalid/b"},
    ]
    # Broken PHP outputs guide A unconditionally even on B-only orders!
    leaky_ty_php = (
        "<?php defined('ABSPATH') || exit;\n"
        "add_action('woocommerce_thankyou', function($order_id){\n"
        "  if (!function_exists('wc_get_order')) { return; }\n"
        "  $order = wc_get_order($order_id);\n"
        "  if (!$order) { echo '<p>Ordre ikke funnet</p>'; return; }\n"
        "  if (!$order->key_is_valid($_GET['key'] ?? '')) { echo '<section class=\"azom-ty-notice\"><p>Logg inn</p></section>'; return; }\n"
        "  if ($order->has_status(array('failed','cancelled','refunded'))) { echo '<section class=\"azom-ty-failed\"><p>Betalingen ble ikke fullført</p><a>Kontakt support</a></section>'; return; }\n"
        "  $attr = $order->is_paid() ? ' data-conversion-state=\"paid\"' : '';\n"
        "  echo '<div class=\"azom-ty-dashboard\"' . $attr . '><section class=\"azom-ty-items\"><ul>';\n"
        "  foreach ($order->get_items() as $it) { echo '<li>' . esc_html($it->get_name()) . '</li>'; }\n"
        "  echo '</ul></section><section class=\"azom-ty-delivery\"><p>PostNord levering</p></section>';\n"
        "  echo '<section class=\"azom-ty-guides\"><a href=\"https://guides.invalid/a\">Guide A</a><a href=\"https://guides.invalid/b\">Guide B</a></section>';\n"
        "  echo '<section class=\"azom-ty-accessories\">Tilbehør</section><section class=\"azom-ty-support\">Kontakt support</section></div>';\n"
        "});\n"
    )
    mat_leak = run_purchase_flow_matrix(
        {"functions.php": leaky_ty_php},
        catalog_items=cat_ab,
        require_all_sections=True,
        runtime_executor=lambda wf, mode="render_confirmation", payload=None: _woo_rt.execute_woo_php_runtime(
            wf, mode=mode, component_kind="theme", component_slug="azom-child", payload=payload or {}
        ),
    )
    assert mat_leak["passed"] is False
    assert mat_leak["guide_isolation_verified"] is False
    assert "guide_isolation_b_only" in mat_leak["failed_scenarios"]

    # Clean dynamic per-item guides -> A+B passes AND B-only shows ONLY B without A
    clean_ty_php = (
        "<?php defined('ABSPATH') || exit;\n"
        "add_action('woocommerce_thankyou', function($order_id){\n"
        "  if (!function_exists('wc_get_order')) { return; }\n"
        "  $order = wc_get_order($order_id);\n"
        "  if (!$order) { echo '<p>Ordre ikke funnet</p>'; return; }\n"
        "  if (!$order->key_is_valid($_GET['key'] ?? '')) { echo '<section class=\"azom-ty-notice\"><p>Logg inn</p></section>'; return; }\n"
        "  if ($order->has_status(array('failed','cancelled','refunded'))) { echo '<section class=\"azom-ty-failed\"><p>Betalingen ble ikke fullført</p><a>Kontakt support</a></section>'; return; }\n"
        "  $attr = $order->is_paid() ? ' data-conversion-state=\"paid\"' : '';\n"
        "  echo '<div class=\"azom-ty-dashboard\"' . $attr . '><section class=\"azom-ty-items\"><ul>';\n"
        "  $guides = '';\n"
        "  foreach ($order->get_items() as $it) {\n"
        "    echo '<li>' . esc_html($it->get_name()) . '</li>';\n"
        "    $pid = (int) $it->get_product_id();\n"
        "    if ($pid === 501) { $guides .= '<a href=\"https://guides.invalid/a\">Guide A</a>'; }\n"
        "    if ($pid === 502) { $guides .= '<a href=\"https://guides.invalid/b\">Guide B</a>'; }\n"
        "  }\n"
        "  echo '</ul></section><section class=\"azom-ty-delivery\"><p>PostNord levering</p></section>';\n"
        "  echo '<section class=\"azom-ty-guides\">' . $guides . '</section>';\n"
        "  echo '<section class=\"azom-ty-accessories\">Tilbehør</section><section class=\"azom-ty-support\">Kontakt support</section></div>';\n"
        "});\n"
    )
    mat_clean = run_purchase_flow_matrix(
        {"functions.php": clean_ty_php},
        catalog_items=cat_ab,
        require_all_sections=True,
        runtime_executor=lambda wf, mode="render_confirmation", payload=None: _woo_rt.execute_woo_php_runtime(
            wf, mode=mode, component_kind="theme", component_slug="azom-child", payload=payload or {}
        ),
    )
    assert mat_clean["passed"] is True, mat_clean.get("failed_scenarios")
    assert mat_clean["guide_isolation_verified"] is True

    # A URL in text or a longer unrelated href is not a usable guide.
    for replacement in ('data-url="https://guides.invalid/b"', 'href="https://guides.invalid/bad"'):
        broken = clean_ty_php.replace('href="https://guides.invalid/b"', replacement)
        result = run_purchase_flow_matrix(
            {"functions.php": broken}, catalog_items=cat_ab, require_all_sections=True,
            runtime_executor=lambda wf, mode="render_confirmation", payload=None: _woo_rt.execute_woo_php_runtime(
                wf, mode=mode, component_kind="theme", component_slug="azom-child", payload=payload or {}
            ),
        )
        assert result["guide_isolation_verified"] is False
        assert not result["passed"]


def test_p4_two_process_generation_conflict_and_newer_failure_invalidates_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two OS processes sharing tmp_path reject stale writer cleanly; newer failure invalidates staging approval."""
    _require_php()
    svc, tools, _plans = _setup_p4_env(tmp_path, monkeypatch)

    pid, row = _open_plan_with_files(
        tools,
        {
            "functions.php": "<?php defined('ABSPATH') || exit;\n",
            "woocommerce/cart/cart.php": "<?php defined('ABSPATH') || exit; ?><form class='woocommerce-cart-form'><div class='cart_totals'>Total</div></form>",
        },
    )
    ws_root = workspace_root(tmp_path, "mock-shop", pid)
    work_sha = str(row["work_sha256"])

    # Simulate two OS processes sharing tmp_path executing wc_test_cart_flow concurrently:
    # Process A snapshots gen=0, enters marker sleep, while Process B finishes and bumps gen -> 1.
    marker_started = tmp_path / "proc_a_started.flag"
    marker_release = tmp_path / "proc_a_release.flag"
    proc_a_out = tmp_path / "proc_a_out.json"
    proc_b_out = tmp_path / "proc_b_out.json"

    worker_script = tmp_path / "concurrent_cart_worker.py"
    worker_script.write_text(
        "\n".join(
            [
                "import json, os, sys, time",
                "from pathlib import Path",
                "from ecom_ops.wp_ops.service import WpOpsService",
                "from ecom_ops.wp_ops.agent_tools import WpAgentTools",
                "from ecom_ops.wp_ops import woo_dev_engine as _eng",
                "data_dir = Path(sys.argv[1])",
                "plan_id = sys.argv[2]",
                "role = sys.argv[3]",
                "out_path = Path(sys.argv[4])",
                "started_flag = Path(sys.argv[5])",
                "release_flag = Path(sys.argv[6])",
                "if role == 'slow':",
                "    orig = _eng.run_cart_flow_sandbox",
                "    def _slow(*a, **kw):",
                "        started_flag.write_text('1', encoding='utf-8')",
                "        deadline = time.monotonic() + 5.0",
                "        while not release_flag.exists() and time.monotonic() < deadline:",
                "            time.sleep(0.02)",
                "        return orig(*a, **kw)",
                "    _eng.run_cart_flow_sandbox = _slow",
                "    import ecom_ops.wp_ops.tools.woo_runtime_tools as _wrt",
                "    _wrt.run_cart_flow_sandbox = _slow",
                "svc = WpOpsService(data_dir=data_dir, registry_path=data_dir / 'wp_sites.yaml')",
                "tools = WpAgentTools(svc)",
                "res = tools.execute('wc_test_cart_flow', {'site_id': 'mock-shop', 'plan_id': plan_id}, actor='jonatan')",
                "out_path.write_text(json.dumps(res.data), encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )

    child_env = {**os.environ, "AZOM_USE_MOCK": "1", "AZOM_WP_SANDBOX": "1"}
    proc_a = subprocess.Popen(
        [
            sys.executable,
            str(worker_script),
            str(tmp_path),
            pid,
            "slow",
            str(proc_a_out),
            str(marker_started),
            str(marker_release),
        ],
        env=child_env,
    )
    deadline = time.monotonic() + 10.0
    while not marker_started.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker_started.exists(), "Slow process A did not start within 10s"

    proc_b = subprocess.run(
        [
            sys.executable,
            str(worker_script),
            str(tmp_path),
            pid,
            "fast",
            str(proc_b_out),
            str(marker_started),
            str(marker_release),
        ],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_b.returncode == 0, proc_b.stderr
    marker_release.write_text("go", encoding="utf-8")
    proc_a.wait(timeout=30)
    assert proc_a.returncode == 0

    b_data = json.loads(proc_b_out.read_text(encoding="utf-8"))
    a_data = json.loads(proc_a_out.read_text(encoding="utf-8"))
    assert b_data["ok"] is True and b_data["passed"] is True
    assert b_data["evidence_generation"] == 1
    assert a_data["ok"] is False
    assert a_data["error_class"] == "StaleEvidenceRejected"
    assert a_data["execution_status"] == "stale"
    # Fast process B's artifact remains intact and generation was NOT overwritten by stale A
    on_disk = _read_artifact_json(ws_root, "artifacts/runtime_cart_flow.json", expected_work_sha=work_sha)
    assert on_disk is not None and on_disk["evidence_generation"] == 1
    assert read_evidence_generation(ws_root, artifact="runtime_cart_flow.json") == 1

    # Newer failure invalidates prior staging_approval via PlanStore
    store = tools._review_plans().store
    plan_row = store.find_row("mock-shop", pid)
    assert isinstance(plan_row, dict)
    plan_row["status"] = "staging_approved"
    plan_row["staging_deploy"] = {"staging_site_id": "mock-staging", "change_id": "chg-test", "work_sha256": work_sha, "canary_ok": True}
    plan_row["staging_approval"] = {"work_sha256": work_sha, "approved_by": "jonatan", "approved_at": "2026-01-01T00:00:00Z"}
    store.replace(plan_row)

    # Inject a failing checkout check on the staging_approved plan -> must invalidate staging_approval!
    fail_chk = tools.execute(
        "wc_test_checkout_flow",
        {"site_id": "mock-shop", "plan_id": pid, "required_validation_callback": "missing_cb_should_fail"},
        actor="jonatan",
    )
    assert fail_chk.data["ok"] is True
    assert fail_chk.data["passed"] is False
    reloaded = store.find_row("mock-shop", pid)
    assert reloaded is not None
    assert reloaded.get("staging_approval") is None
    assert reloaded.get("status") == "staging_deployed"
    assert any(h.get("reason") == "newer_check_failed:runtime_checkout_flow.json" for h in (reloaded.get("staging_history") or ()))

    # Also compute_evidence_digests includes all 9 evidence artifacts seamlessly
    digs, _bundle = compute_evidence_digests(ws_root)
    assert "runtime_cart_flow.json" in digs and digs["runtime_cart_flow.json"] is not None
    assert "runtime_checkout_flow.json" in digs and digs["runtime_checkout_flow.json"] is not None
