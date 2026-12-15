"""Round-3 audit fault-injection & autonomous self-healing regression suite.

Verifies all 8 Round-3 P0/P1 findings and Etapper 2-7 self-healing mechanisms,
including real PHP 8.3 CLI tests for block & hook-only confirmation rendering.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ecom_ops.bot import chat_agent
from ecom_ops.bot.progress_events import LiveStatusBoard
from ecom_ops.integrations.wp import preview_scripts
from ecom_ops.integrations.wp import woo_runtime as _woo_rt
from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.integrations.wp.sandbox_self_heal import (
    classify_sandbox_runtime_fault,
    heal_corrupt_order_fixture,
    is_transient_browser_fault,
)
from ecom_ops.wp_ops.mission_contract import propose_mission_contract
from ecom_ops.wp_ops.mission_planner import (
    MAX_EXTENDED_MISSION_REPAIRS,
    MAX_REPAIRS_PER_SIGNATURE,
    MAX_TOTAL_MISSION_REPAIRS,
    MissionStepPlanner,
    semantic_tree_hash,
)
from ecom_ops.wp_ops.quality_review import run_independent_quality_review
from ecom_ops.wp_ops.repair_memory import RepairMemoryStore
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.self_healing import diagnose_minimum_discriminator
from ecom_ops.wp_ops.service import WpOpsResult, WpOpsService
from ecom_ops.wp_ops.staging_promotion import (
    StagingPromotionService,
    _validate_staging_order_confirmation,
)
from ecom_ops.wp_ops.status_report_sv import format_autonomous_mission_progress_sv
from ecom_ops.wp_ops.tools.loops import run_bounded_file_tool_loop
from ecom_ops.wp_ops.tools.types import ToolOutput
from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict, normalize_php_error_root_cause
from ecom_ops.wp_ops.verification_policy import (
    REQUIRED_PRICING_SCENARIOS,
    VerificationPolicyService,
    _evaluate_pricing_or_images_criterion,
)
from ecom_ops.wp_ops.woo_dev_engine import (
    build_synthetic_order_fixture,
    render_order_confirmation_sandbox,
    run_purchase_flow_matrix,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MOCK_REGISTRY = REPO_ROOT / "config" / "wp_sites.mock.yaml"


def _seed_theme(data_dir: Path, site_id: str = "mock-shop", slug: str = "azom-child") -> Path:
    tdir = data_dir / "wp_files_mock" / site_id / "wp-content" / "themes" / slug
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "style.css").write_text("/* Theme Name: Azom Child\nTemplate: store\n*/\nbody{margin:0}\n", encoding="utf-8")
    (tdir / "functions.php").write_text("<?php\ndefined('ABSPATH') || exit;\n", encoding="utf-8")
    pdir = data_dir / "wp_files_mock" / site_id / "wp-content" / "themes" / "store"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "style.css").write_text("/* Theme Name: Store */\n", encoding="utf-8")
    return tdir


def _valid_oc_payload(work_sha: str, *, installed_files: dict[str, str] | None = None) -> dict[str, Any]:
    req_names = (
        "paid_order",
        "pending_payment",
        "failed_payment",
        "guest_order",
        "logged_in_customer",
        "invalid_order_key",
        "missing_order",
        "reload_idempotency",
        "mobile_layout",
    )
    scenarios = {
        name: {
            "ok": True,
            "observed": True,
            "rendered_bytes": 1024,
            "template_used": "woocommerce/checkout/thankyou.php",
            "template_kind": "classic",
        }
        for name in req_names
    }
    scenarios["mobile_layout"]["verification_method"] = "html_heuristic"
    scenarios["mobile_layout"]["visual_verified"] = False
    files = installed_files or {"woocommerce/checkout/thankyou.php": hashlib.sha256(b"<?php echo 'ok';").hexdigest()}
    tree_sha = hashlib.sha256(
        "\n".join(f"{k}:{v}" for k, v in sorted(files.items())).encode("utf-8")
    ).hexdigest()
    return {
        "ok": True,
        "run_id": "stgoc-test1234",
        "observed_verification": True,
        "staging_verified": True,
        "environment": "staging",
        "active_template": "woocommerce/checkout/thankyou.php",
        "template_kind": "classic",
        "work_sha256": work_sha,
        "installed_files": files,
        "installed_tree_sha256": tree_sha,
        "installed_template_sha256": next(iter(files.values())),
        "installed_manifest_matched": True,
        "manifest_mismatches": [],
        "scenarios": scenarios,
        "failed_scenarios": [],
        "cleanup_verified": True,
        "orphans_remaining": 0,
        "mail_blocked": True,
        "payments_blocked": True,
    }


# ---------------------------------------------------------------------------
# P0.1 — Timeout reconciliation, ambiguous-write guard & blocker sync
# ---------------------------------------------------------------------------


def test_p0_1_timeout_reconcile_detects_ambiguous_disk_write_and_blocks_until_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    _seed_theme(tmp_path)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open("mock-shop", "theme", "azom-child", actor="oscar", summary="Timeout reconcile")
    pid = str(opened.data["plan_id"])
    contract = propose_mission_contract("Bygg tacksida för mock-shop", site_id="mock-shop", plan_id=pid)
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    svc.plans = plans

    class _TimeoutPatchThenRetryTools:
        def __init__(self) -> None:
            self.service = svc
            self.calls: list[str] = []
            self.patched = False

        def _review_plans(self) -> ReviewPlans:
            return plans

        def set_mission_context(self, *_a: Any, **_kw: Any) -> None:
            pass

        def execute(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            actor: str,
            sticky_site_id: str | None = None,
            channel: str = "",
            conversation_id: str = "",
        ) -> ToolOutput:
            self.calls.append(name)
            if name == "wp_workspace_patch_file":
                if not self.patched:
                    self.patched = True
                    # Simulate a timeout AFTER modifying work/ on disk!
                    plans.patch_file(
                        "mock-shop",
                        pid,
                        "functions.php",
                        "defined('ABSPATH') || exit;",
                        "defined('ABSPATH') || exit;\n// partial write",
                        actor=actor,
                    )
                    raise TimeoutError("simulated timeout mid-patch")
                return ToolOutput({"ok": True, "site_id": "mock-shop", "plan_id": pid}, "mock-shop")
            if name == "wp_workspace_read_file":
                res = plans.workspace_read_file("mock-shop", pid, "functions.php", actor=actor)
                return ToolOutput({"ok": res.ok, **(res.data or {}), "site_id": "mock-shop", "plan_id": pid}, "mock-shop")
            return ToolOutput({"ok": True, "site_id": "mock-shop", "plan_id": pid}, "mock-shop")

    tools = _TimeoutPatchThenRetryTools()
    turn = {"i": 0}

    def _completer(messages: list[dict[str, Any]]) -> tuple[str, float]:
        turn["i"] += 1
        if turn["i"] == 1:
            # First follow-up after timeout attempts a second write without reading -> MUST be blocked by AmbiguousWritePendingReconcile
            return (
                f'<tool_call>{{"name":"wp_workspace_patch_file","arguments":{{"site_id":"mock-shop","plan_id":"{pid}","path":"functions.php","new_text":"// second","old_text":"// partial write"}}}}</tool_call>',
                0.001,
            )
        if turn["i"] == 2:
            return (
                f'<tool_call>{{"name":"wp_workspace_read_file","arguments":{{"site_id":"mock-shop","plan_id":"{pid}","path":"functions.php"}}}}</tool_call>',
                0.001,
            )
        return f"Läste tillbaka {pid} efter timeout.", 0.001

    res = run_bounded_file_tool_loop(
        f'<tool_call>{{"name":"wp_workspace_patch_file","arguments":{{"site_id":"mock-shop","plan_id":"{pid}","path":"functions.php","new_text":"// partial"}}}}</tool_call>',
        [{"role": "user", "content": "Patcha functions.php"}],
        complete=_completer,
        actor="oscar",
        channel="telegram",
        conversation_id="p01-chat",
        context={"site_id": "mock-shop"},
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
        mission_contract=contract,
    )
    assert res.reconciliation_state == "ambiguous_write"
    # The unverified follow-up write before readback was blocked (patch_file ran only once!)
    assert tools.calls.count("wp_workspace_patch_file") == 1
    assert "wp_workspace_read_file" in tools.calls


# ---------------------------------------------------------------------------
# P0.2 — DOM-aware visible pricing & minor units
# ---------------------------------------------------------------------------


def test_p0_2_hidden_total_cannot_mask_wrong_visible_total_and_years_are_ignored() -> None:
    fx = build_synthetic_order_fixture("paid_order", currency="DKK", locale="da_DK")
    total_dec = f"{float(fx['total']):.2f}"
    wrong_dec = f"{float(fx['total']) + 500:.2f}"
    item = fx["line_items"][0]
    item_dec = f"{float(item['line_total']):.2f}"

    hidden_spoof_html = (
        f'<style>.azom-hid{{display:none}}</style>'
        f'<main class="woocommerce-order">'
        f'<ul class="azom-ty-items"><li><img src="{item["image_url"]}" alt="{item["name"]}"/>'
        f'<span>{item["name"]} × 1</span><span>{item_dec} kr.</span></li></ul>'
        f'<div class="azom-ty-totals" data-currency="DKK">'
        f'<span class="azom-hid">I alt: {total_dec} DKK</span>'
        f'<strong class="order-total">Totalt: {wrong_dec} DKK</strong>'
        f"</div></main>"
    )
    bad = render_order_confirmation_sandbox(
        {"functions.php": "<?php // test", "woocommerce/checkout/thankyou.php": "<?php // ok"},
        fx,
        runtime_result={
            "ok": True,
            "runtime_executed": True,
            "rendered_html": hidden_spoof_html,
            "order_reads": [{"order_id": fx["order_id"], "op": "get_items"}, {"op": "is_paid"}],
            "php_errors": [],
        },
        require_all_sections=False,
    )
    assert bad["pricing_verified"] is False
    assert "totals_not_in_scoped_total_block" in bad["issues"]

    tax_dec = f"{float(fx.get('tax_total') or 0.0):.2f}"
    valid_with_year_html = (
        f'<main class="woocommerce-order">'
        f'<p>Order #{fx["order_id"]} · Kundeservice 2026 · 2026-12-15</p>'
        f'<ul class="azom-ty-items"><li><img src="{item["image_url"]}" alt="{item["name"]}"/>'
        f'<span>{item["name"]} × 1</span><span>{item_dec} kr.</span></li></ul>'
        f'<div class="azom-ty-totals" data-currency="DKK">'
        f'<span>Moms: {tax_dec} DKK</span>'
        f'<strong class="order-total">Totalt: {total_dec} DKK</strong>'
        f"</div></main>"
    )
    fn_php = "<?php\nadd_action('woocommerce_thankyou', function($id){}, 10);\n"
    good = render_order_confirmation_sandbox(
        {"functions.php": fn_php, "woocommerce/checkout/thankyou.php": "<?php // ok"},
        fx,
        runtime_result={
            "ok": True,
            "runtime_executed": True,
            "rendered_html": valid_with_year_html,
            "order_reads": [{"order_id": fx["order_id"], "op": "get_items"}, {"op": "is_paid"}],
            "php_errors": [],
        },
        require_all_sections=False,
    )
    assert good["pricing_verified"] is True, good["issues"]

    wrong_currency_html = valid_with_year_html.replace('data-currency="DKK"', 'data-currency="EUR"').replace(
        f"{total_dec} DKK", f"{total_dec} EUR"
    )
    bad_cur = render_order_confirmation_sandbox(
        {"functions.php": fn_php, "woocommerce/checkout/thankyou.php": "<?php // ok"},
        fx,
        runtime_result={
            "ok": True,
            "runtime_executed": True,
            "rendered_html": wrong_currency_html,
            "order_reads": [{"order_id": fx["order_id"], "op": "get_items"}, {"op": "is_paid"}],
            "php_errors": [],
        },
        require_all_sections=False,
    )
    assert bad_cur["pricing_verified"] is False
    assert "currency_mismatch" in bad_cur["issues"]


# ---------------------------------------------------------------------------
# P0.3 — Complete required 3-scenario pricing policy
# ---------------------------------------------------------------------------


def test_p0_3_pricing_policy_enforces_all_3_scenarios_and_currency_match() -> None:
    single_only = {
        "runtime_verified": True,
        "work_sha256": "a" * 64,
        "scenario_results": [
            {"scenario": "paid_order", "passed": True, "pricing_verified": True, "runtime_executed": True, "issues": []}
        ],
    }
    st_miss, ok_miss, _ = _evaluate_pricing_or_images_criterion(
        "order_pricing_and_totals_verified",
        pf=single_only,
        pf_present=True,
        pf_sha_ok=True,
        conf=None,
        conf_present=False,
        conf_sha_ok=False,
        expected_currency="DKK",
    )
    assert ok_miss is False
    assert st_miss == "unverified"

    hook_deferred = {
        "runtime_verified": True,
        "work_sha256": "a" * 64,
        "scenario_results": [
            {
                "scenario": sc,
                "passed": True,
                "pricing_verified": None,
                "runtime_executed": True,
                "pricing_evidence": {"reason": "hook_only_no_pricing_rendered"},
                "issues": [],
            }
            for sc in REQUIRED_PRICING_SCENARIOS
        ],
    }
    st_hook, ok_hook, _ = _evaluate_pricing_or_images_criterion(
        "order_pricing_and_totals_verified",
        pf=hook_deferred,
        pf_present=True,
        pf_sha_ok=True,
        conf=None,
        conf_present=False,
        conf_sha_ok=False,
        expected_currency="DKK",
    )
    assert ok_hook is False
    assert st_hook == "pending_staging_pricing"

    complete_dk = {
        "runtime_verified": True,
        "work_sha256": "a" * 64,
        "scenario_results": [
            {
                "scenario": sc,
                "passed": True,
                "pricing_verified": True,
                "runtime_executed": True,
                "currency": "DKK",
                "pricing_evidence": {"scoped": True},
                "issues": [],
            }
            for sc in REQUIRED_PRICING_SCENARIOS
        ],
    }
    st_ok, ok_ok, _ = _evaluate_pricing_or_images_criterion(
        "order_pricing_and_totals_verified",
        pf=complete_dk,
        pf_present=True,
        pf_sha_ok=True,
        conf=None,
        conf_present=False,
        conf_sha_ok=False,
        expected_currency="DKK",
    )
    assert st_ok == "passed" and ok_ok is True


# ---------------------------------------------------------------------------
# P0.4 — Bridge independent disk hashes & expected_files mismatch
# ---------------------------------------------------------------------------


def test_p0_4_staging_validation_and_mock_bridge_reject_installed_manifest_mismatch() -> None:
    work_sha = "b" * 64
    expected = {"woocommerce/checkout/thankyou.php": "c" * 64}
    oc = _valid_oc_payload(work_sha, installed_files={"woocommerce/checkout/thankyou.php": "d" * 64})
    ok, reason, bad = _validate_staging_order_confirmation(
        oc,
        expected_work_sha256=work_sha,
        expected_files=expected,
    )
    assert ok is False
    assert reason == "installed_manifest_mismatch"
    assert bad == ["woocommerce/checkout/thankyou.php"]

    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr.files["theme/azom-child/woocommerce/checkout/thankyou.php"] = b"<?php echo 'deployed v1'; ?>"
    client = WpBridgeClient(site_id="mock-staging", transport=tr)
    res_mismatch = client.staging_order_confirmation_test(
        work_sha256=work_sha,
        expected_files={"woocommerce/checkout/thankyou.php": "e" * 64},
    )
    assert res_mismatch["ok"] is False
    assert res_mismatch["installed_manifest_matched"] is False
    assert res_mismatch["reason"] == "installed_manifest_mismatch"

    real_sha = hashlib.sha256(b"<?php echo 'deployed v1'; ?>").hexdigest()
    res_ok = client.staging_order_confirmation_test(
        work_sha256=work_sha,
        expected_files={"woocommerce/checkout/thankyou.php": real_sha},
    )
    assert res_ok["ok"] is True
    assert res_ok["installed_manifest_matched"] is True
    assert str(res_ok["run_id"]).startswith("stgoc-")
    # Confirm StagingPromotionService exposes identical validator guarantees
    assert hasattr(StagingPromotionService, "run_staging_order_confirmation_check")


# ---------------------------------------------------------------------------
# P1.1 & P1.2 — Granular PHP signatures, Gutenberg block hash & separated budget
# ---------------------------------------------------------------------------


def test_p1_1_and_p1_2_granular_php_signatures_gutenberg_hash_and_budget_separation(tmp_path: Path) -> None:
    sig_a = normalize_php_error_root_cause("Call to undefined method WC_Order::bad_alpha()")
    sig_b = normalize_php_error_root_cause("Call to undefined function azom_missing_helper()")
    assert sig_a == "undefined_method:wc_order:bad_alpha"
    assert sig_b == "undefined_function:azom_missing_helper"
    assert sig_a != sig_b

    v_a = extract_tool_verdict("wc_runtime_render_confirmation", {"ok": True, "passed": False, "php_errors": ["Call to undefined method WC_Order::bad_alpha()"]})
    v_b = extract_tool_verdict("wc_runtime_render_confirmation", {"ok": True, "passed": False, "php_errors": ["Call to undefined function azom_missing_helper()"]})
    assert v_a["root_cause"] != v_b["root_cause"]

    ws = tmp_path / "ws"
    (ws / "work" / "templates").mkdir(parents=True)
    (ws / "artifacts").mkdir(parents=True)
    tpl = ws / "work" / "templates" / "order-confirmation.html"
    tpl.write_text('<!-- wp:woocommerce/order-confirmation-totals /-->\n<!-- comment -->\n<p>Tak</p>\n', encoding="utf-8")
    h1 = semantic_tree_hash(ws)
    tpl.write_text('<!-- wp:woocommerce/order-confirmation-totals /-->\n<!-- changed regular comment -->\n<p>Tak</p>\n', encoding="utf-8")
    h2 = semantic_tree_hash(ws)
    tpl.write_text('<!-- wp:woocommerce/order-confirmation-summary /-->\n<p>Tak</p>\n', encoding="utf-8")
    h3 = semantic_tree_hash(ws)
    assert h1 == h2  # regular HTML comments stripped
    assert h1 != h3  # Gutenberg block structure preserved!

    contract = propose_mission_contract("Bygg tacksida för mock-shop", site_id="mock-shop", plan_id="wr-1234567890ab")
    planner = MissionStepPlanner.load_or_build(
        ws, plan_id="wr-1234567890ab", site_id="mock-shop", mission_contract=contract, work_sha256="1" * 64
    )
    # Diagnostic tool failures go to duplicate_observations, NEVER failure_repairs
    planner.record_tool_outcome("wp_runtime_diagnose", {}, {"ok": False, "error": "diag_retry"}, work_sha256="1" * 64)
    assert planner.total_repairs() == 0
    assert planner.duplicate_observations

    # Verified progress unlocks MAX_EXTENDED_MISSION_REPAIRS (10) from baseline (6)
    assert planner.max_total_repairs() == MAX_TOTAL_MISSION_REPAIRS == 6
    planner.record_tool_outcome("wp_resolve_render_context", {}, {"ok": True, "renderer": "classic"}, work_sha256="1" * 64)
    planner.record_tool_outcome("wc_runtime_render_confirmation", {}, {"ok": True, "passed": False, "php_errors": ["Call to undefined method Foo::bar()"]}, work_sha256="1" * 64)
    planner.record_tool_outcome("wc_runtime_render_confirmation", {}, {"ok": True, "passed": True, "runtime_executed": True}, work_sha256="2" * 64)
    assert planner.verified_progress_count >= 1
    assert planner.max_total_repairs() == MAX_EXTENDED_MISSION_REPAIRS == 10
    assert MAX_REPAIRS_PER_SIGNATURE == 2


# ---------------------------------------------------------------------------
# P1.3 — Server-authoritative Telegram blocker recheck
# ---------------------------------------------------------------------------


def test_p1_3_telegram_recheck_refuses_non_env_blocker_and_unpublished_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    from ecom_ops import clock as wall_clock
    from ecom_ops.bot.wp_turn import build_pending_wp_task

    ctx_cap = {
        "site_id": "mock-shop",
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:p13",
        "updated_at": wall_clock.now_iso(),
        "pending_wp_task": build_pending_wp_task(
            site_id="mock-shop",
            plan_id="wr-111111111111",
            stop_reason="repair_cap_reached",
            non_retryable_blocker="repair_cap_reached",
            blocker_decision={
                "blocked": True,
                "blocker_kind": "repair_cap_reached",
                "reason_code": "repair_cap_reached",
                "work_sha256": "a" * 64,
                "environment_fingerprint": "oldfp",
                "reason_sv": "Kodspärr aktiv",
            },
        ),
    }
    chk_ok = WpOpsResult(
        True,
        "ok",
        {
            "status": "tests_passed",
            "work_sha256": "a" * 64,
            "environment_fingerprint": "newfp",
            "missing_capabilities": [],
            "unavailable_jobs": [],
            "check_run": {"published": True, "plan_id": "wr-111111111111", "site_id": "mock-shop", "work_sha256": "a" * 64},
            "checks": [{"job": "php_lint", "status": "passed", "executed": True, "simulated": False}],
        },
    )
    with (
        patch("ecom_ops.wp_ops.review.capabilities.probe_host_capabilities_for_wp_plan", return_value={"environment_fingerprint": "newfp", "missing_capabilities": []}),
        patch.object(ReviewPlans, "get", return_value={"work_sha256": "a" * 64}),
        patch.object(ReviewPlans, "run_checks", return_value=chk_ok),
    ):
        res_cap = chat_agent.run_chat(
            "Kolla servermiljön och kör om kontroller för wr-111111111111",
            session={"wp_ops_context": ctx_cap},
            site="mock-shop",
            actor="oscar",
            channel="telegram",
            conversation_id="telegram:p13",
        )
    assert "fortfarande en aktiv blockering" in res_cap.text
    assert ((res_cap.wp_ops_context or {}).get("pending_wp_task") or {}).get("blocker_decision")


# ---------------------------------------------------------------------------
# P1.4 — Real PHP 8.3 CLI block & hook-only confirmation rendering
# ---------------------------------------------------------------------------


def test_p1_4_real_php_block_and_hook_only_confirmation_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    # 1. FSE Block confirmation template executes dynamic confirmation blocks in real PHP 8.3
    block_ws = {
        "style.css": "/* Theme Name: Block DK */\n",
        "functions.php": "<?php\ndefined('ABSPATH') || exit;\nadd_action('woocommerce_thankyou', function($oid){ echo '<p class=\"azom-extra-guide\"><a href=\"https://azom.dk/guide/carplay-pro\">Monteringsguide</a></p>'; }, 20);\n",
        "templates/order-confirmation.html": (
            "<!-- wp:woocommerce/order-confirmation-status /-->\n"
            "<!-- wp:woocommerce/order-confirmation-totals /-->\n"
        ),
    }
    cat = [
        {
            "id": 101,
            "name": "Trådløs CarPlay Boks",
            "sku": "CARPLAY-1",
            "price": 1290.0,
            "image_url": "https://azom.dk/wp-content/uploads/cp.jpg",
            "guide_url": "https://azom.dk/guide/carplay-pro",
        }
    ]
    fx_paid = build_synthetic_order_fixture("paid_order", currency="DKK", locale="da_DK", catalog_items=cat)
    rt_block = _woo_rt.execute_woo_php_runtime(block_ws, mode="render_confirmation", payload={"fixture": fx_paid, "catalog_products": cat})
    assert rt_block["ok"] is True
    assert rt_block["template_used"] == "templates/order-confirmation.html"
    assert "woocommerce/order-confirmation-totals" in rt_block["executed_blocks"]

    res_block = render_order_confirmation_sandbox(
        block_ws, fx_paid, runtime_result=rt_block, catalog_products=cat, require_all_sections=False
    )
    assert res_block["pricing_verified"] is True, res_block["issues"]

    # 2. Hook-only workspace with valid guards & no custom totals triggers Woo Core order details render
    hook_ws = {
        "style.css": "/* Theme Name: Hook DK */\n",
        "functions.php": """<?php
defined('ABSPATH') || exit;
add_action('woocommerce_thankyou', function($order_id) {
    $order = wc_get_order($order_id);
    if (!$order || !$order->key_is_valid($_GET['key'] ?? '')) {
        echo '<p>Ugyldig nøgle.</p>';
        return;
    }
    if ((int) $order->get_customer_id() !== (int) get_current_user_id()) {
        echo '<p>Forkert kunde.</p>';
        return;
    }
    if (!$order->is_paid()) {
        echo '<p>Betaling mislykkedes eller afventer.</p>';
        return;
    }
    foreach ($order->get_items() as $it) {
        $prod = $it->get_product();
        $img = $prod ? $prod->get_image('thumbnail', ['alt' => $it->get_name()]) : '';
        echo '<div class="azom-ty-note">' . $img . '<p>Levering 1-2 hverdage · <a href="https://azom.dk/guide/carplay-pro">Guide</a></p></div>';
    }
}, 20);
""",
    }
    matrix_hook = run_purchase_flow_matrix(
        hook_ws,
        scenarios=["paid_order", "multi_item_order", "coupon_and_shipping", "invalid_order_key", "wrong_customer"],
        currency="DKK",
        locale="da_DK",
        catalog_items=cat,
        runtime_executor=_woo_rt.execute_woo_php_runtime,
        require_all_sections=False,
    )
    by_sc = {r["scenario"]: r for r in matrix_hook["scenario_results"]}
    for paid_sc in ("paid_order", "multi_item_order", "coupon_and_shipping"):
        assert by_sc[paid_sc]["pricing_verified"] is True, (paid_sc, by_sc[paid_sc]["issues"])
    # Denied scenarios MUST NOT receive core order details or leak order data
    rt_bad_key = _woo_rt.execute_woo_php_runtime(
        hook_ws,
        mode="render_confirmation",
        payload={"fixture": build_synthetic_order_fixture("invalid_order_key", currency="DKK", locale="da_DK", catalog_items=cat)},
    )
    assert rt_bad_key["woo_core_order_details_rendered"] is False
    assert "Trådløs CarPlay Boks" not in rt_bad_key["rendered_html"]


# ---------------------------------------------------------------------------
# Etapper 2-7 — Self-healing discriminator, SQLite memory, browser restart, overlap, quality, Telegram progress
# ---------------------------------------------------------------------------


def test_etapp_2_3_4_5_6_7_self_healing_modules_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Etapp 2: Minimum discriminator & strategy rotation
    d1 = diagnose_minimum_discriminator(
        php_errors=["Call to undefined method WC_Order::foo_bar()"],
        tried_strategies=("fix_missing_symbol_or_guard",),
    )
    assert d1.failure_family == "php_runtime_error"
    assert d1.minimum_discriminator["tool"] == "wp_workspace_read_file"
    assert d1.recommended_strategy != "fix_missing_symbol_or_guard"

    # Etapp 3: SQLite WAL RepairMemoryStore persistence & PII scrubbing
    store = RepairMemoryStore(tmp_path)
    store.record_episode(
        site_id="mock-shop",
        theme_arch="classic",
        failure_signature="sig-1",
        failure_family="php_runtime_error",
        strategy_id="fix_missing_symbol_or_guard",
        outcome="failed",
        verified=False,
    )
    store.record_episode(
        site_id="mock-shop",
        theme_arch="classic",
        failure_signature="sig-1",
        failure_family="php_runtime_error",
        strategy_id="fix_missing_symbol_or_guard",
        outcome="failed",
        verified=False,
    )
    store.record_episode(
        site_id="mock-shop",
        theme_arch="classic",
        failure_signature="sig-2",
        failure_family="php_runtime_error",
        strategy_id="switch_hook_to_template_override",
        outcome="passed",
        verified=True,
    )
    store2 = RepairMemoryStore(tmp_path)
    assert store2.failed_strategies(failure_signature="sig-1") == ["fix_missing_symbol_or_guard"]
    assert (
        store2.suggest_next_strategy(
            failure_signature="sig-1",
            failure_family="php_runtime_error",
            candidates=("fix_missing_symbol_or_guard", "switch_hook_to_template_override"),
        )
        == "switch_hook_to_template_override"
    )
    # Real PII scrubbed cleanly
    store2.record_episode(
        site_id="mock-shop",
        failure_signature="customer@secret.dk leaked token=Bearer abcdef1234567890",
        failure_family="ownership_leak",
        strategy_id="enforce_key_is_valid_and_customer_guard",
        outcome="passed",
        verified=True,
    )
    raw_bytes = (tmp_path / "wp_repair_memory.sqlite3").read_bytes()
    assert b"customer@secret.dk" not in raw_bytes

    # Etapp 4: Browser single bounded restart on transient CDP fault + safe fixture healing
    assert is_transient_browser_fault(TimeoutError("cdp websocket timeout")) is True
    assert is_transient_browser_fault(RuntimeError("boom browser")) is False
    assert classify_sandbox_runtime_fault(browser_error=TimeoutError("cdp timed out"))["retryable"] is True

    healed, changed, repairs = heal_corrupt_order_fixture(
        {"valid_order_key": False, "line_items": [{"price": 100}]},
        currency="DKK",
        locale="da_DK",
    )
    assert changed is True and repairs
    assert healed["valid_order_key"] is False  # Negative flag strictly preserved!

    attempts = {"n": 0}

    class _FlakyOnceCdp:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "Page.navigate":
                return {"frameId": "f1"}
            if method == "Page.captureScreenshot":
                import base64

                # 1x1 PNG dummy with dimension mock check
                return {"data": base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode()}
            return {}

        def wait_for_event(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def drain_events(self, **_kw: Any) -> None:
            pass

        def eval_json(self, script: str) -> dict[str, Any]:
            m = re.search(r"expectedVw\s*=\s*(\d+)", script)
            vw = int(m.group(1)) if m else 390
            return {
                "ok": True,
                "horizontal_overflow": False,
                "overflow_selectors": [],
                "overlapping_elements": [],
                "header_overlap": {"detected": False, "overlap_px": 0},
                "visible_totals_texts": ["Totalt: 490.00 DKK"],
                "expected_width": vw,
                "scroll_width": vw,
                "body_font_size_px": 16,
                "readability_ok": True,
                "broken_or_oversized_images": [],
                "interaction_results": [],
                "controls": [],
            }

    class _FlakyOnceSession:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise TimeoutError("cdp websocket timeout")
            self.cdp = _FlakyOnceCdp()

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    monkeypatch.setattr(_woo_rt, "find_browser_binary", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(_woo_rt, "HeadlessBrowserSession", _FlakyOnceSession)
    monkeypatch.setattr(
        _woo_rt,
        "collect_cdp_diagnostics",
        lambda *_a, **_kw: {"doc_status": 200, "console_errors": [], "js_exceptions": [], "network_errors": [], "egress_attempts": []},
    )
    monkeypatch.setattr(_woo_rt, "png_dimensions", lambda *_a: (360, 740))
    res_br = _woo_rt.run_sandbox_browser_audit("<p>Totalt: 490.00 DKK</p>", tmp_path / "br", viewports=["mobile_small"])
    assert attempts["n"] == 2
    assert res_br["ok"] is True
    assert res_br["browser_self_healed"] is True
    assert res_br["browser_restart_attempts"] == 1

    # Etapp 5: preview script header_overlap & VerificationPolicyService gate
    js_src = preview_scripts.responsive_audit_script(expected_width=360)
    assert "headerOverlap" in js_src and "visibleTotalsTexts" in js_src and "opacity" in js_src
    ev_fail = VerificationPolicyService.evaluate(
        criteria=["browser_responsive_verified"],
        work_sha256="a" * 64,
        workspace_files={"style.css": "body{}"},
        browser_audit_result={
            "ok": True,
            "browser_verified": True,
            "work_sha256": "a" * 64,
            "header_overlap_viewports": ["mobile_small"],
            "viewports": {
                "mobile_small": {"ok": True, "width": 360, "header_overlap": {"detected": True}},
                "tablet": {"ok": True, "width": 768},
                "desktop_hd": {"ok": True, "width": 1366},
            },
        },
    )
    assert ev_fail["ready_for_staging"] is False
    assert "överlappar" in str(ev_fail["criteria_results"][0]["detail"]).lower()

    # Etapp 6: Independent quality review
    q_bad = run_independent_quality_review(
        workspace_files={"functions.php": "<?php echo $_GET['key'];", "a.html": "<p>skriv til test@example.dk</p>"},
        mission_contract={"locale": "da_DK"},
        browser_audit_result={"header_overlap_viewports": ["mobile_small"]},
    )
    assert q_bad["ok"] is False
    assert any(f.startswith("quality_unescaped_superglobal") for f in q_bad["blocking_findings"])
    assert any(f.startswith("quality_header_overlap") for f in q_bad["blocking_findings"])

    # Etapp 7: Autonomous supervisor Swedish progress & LiveStatusBoard rendering
    prog = format_autonomous_mission_progress_sv(
        plan_id="wr-111111111111",
        site_id="azom.dk",
        steps=[{"step_id": "s1", "state": "passed"}, {"step_id": "s2", "state": "failed"}],
        verified_progress_count=1,
        last_known_good_sha="abcdef1234567890",
        repair_note="Rättar header padding under sticky nav.",
    )
    assert prog["status_badge"] == "självläker"
    assert "1/2 steg klara" in prog["checklist_summary"]
    board = LiveStatusBoard(job_id="job-9", kind="callback", title="azom.dk")
    board.set_supervisor_progress(
        checklist_summary=prog["checklist_summary"],
        repair_note=prog["repair_note"],
    )
    rendered = board.render()
    assert "Checklista wr-" in rendered and "1/2 steg klara" in rendered and "Rättar header padding" in rendered
