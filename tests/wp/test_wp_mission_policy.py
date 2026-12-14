"""Phase 1 (P0) regressions for authoritative change-impact detection and non-downgradable policy."""

from __future__ import annotations

import json
import shutil
import sys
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
    dashboard_auth_headers,
    load_dashboard_app,
    passing_catalog,
    seed_mock_child_theme,
)
from test_wp_staging_bot_and_cli import _run_cli, _setup_env  # noqa: E402

from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.change_impact import analyze_workspace_change_impact  # noqa: E402
from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, tree_hash  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.verification_policy import (  # noqa: E402
    VerificationPolicyService,
    compute_evidence_digests,
    resolve_verification_profile,
)


@pytest.mark.parametrize("variant", ["new_php", "existing_php"])
def test_existing_php_edit_with_new_css_requires_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    """Editing an existing functions.php while adding style.css must still require thankyou_page confirmation."""
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    root = tmp_path / variant
    base_dir = root / "base"
    work_dir = root / "work"
    art_dir = root / "artifacts"
    base_dir.mkdir(parents=True)
    work_dir.mkdir(parents=True)
    art_dir.mkdir(parents=True)

    if variant == "existing_php":
        (base_dir / "functions.php").write_text("<?php\n", encoding="utf-8")

    (work_dir / "style.css").write_text(".azom-ty-box { color: #111; }\n", encoding="utf-8")
    (work_dir / "functions.php").write_text(
        "<?php\nadd_action('woocommerce_thankyou', 'azom_render_custom_ty');\n",
        encoding="utf-8",
    )

    work_sha256 = tree_hash(work_dir)
    profile_info = resolve_verification_profile(ws_root=root)
    gate = VerificationPolicyService.check_promotion_gate(root, work_sha256)

    assert "thankyou_page" in profile_info["detected_profiles"]
    assert gate is not None
    assert "acceptance_not_verified" in gate["blocking_reasons"]


def test_deletion_removed_hook_unchanged_woo_block_and_price_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detect deletions, removed callbacks, block templates, and price filters while ignoring unchanged Woo files."""
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    # 1. Deletion of Woo thankyou override + new CSS -> thankyou_page required
    del_root = tmp_path / "del_root"
    (del_root / "base" / "woocommerce" / "checkout").mkdir(parents=True)
    (del_root / "work").mkdir(parents=True)
    (del_root / "artifacts").mkdir(parents=True)
    (del_root / "base" / "woocommerce" / "checkout" / "thankyou.php").write_text(
        "<?php echo 'old ty';\n", encoding="utf-8"
    )
    (del_root / "work" / "style.css").write_text("body { color: #111; }\n", encoding="utf-8")
    del_prof = resolve_verification_profile(ws_root=del_root)
    assert "thankyou_page" in del_prof["detected_profiles"]
    assert del_prof["functional_woo"] is True

    # 2. Removing a thankyou hook inside an existing functions.php -> still caught via base signals
    rem_root = tmp_path / "rem_root"
    (rem_root / "base").mkdir(parents=True)
    (rem_root / "work").mkdir(parents=True)
    (rem_root / "artifacts").mkdir(parents=True)
    (rem_root / "base" / "functions.php").write_text(
        "<?php\nadd_action('woocommerce_before_thankyou', 'azom_ty_pre');\n",
        encoding="utf-8",
    )
    (rem_root / "work" / "functions.php").write_text("<?php\n", encoding="utf-8")
    rem_impact = analyze_workspace_change_impact(ws_root=rem_root)
    assert "thankyou_page" in rem_impact.detected_profiles
    assert any("hook:woocommerce_before_thankyou" in s for s in rem_impact.changes[0].removed_signals)

    # 3. Payment-specific thankyou action -> thankyou_page
    gw_prof = resolve_verification_profile(
        workspace_files={"functions.php": "<?php\nadd_action('woocommerce_thankyou_klarna_payments', 'azom_kp');\n"}
    )
    assert "thankyou_page" in gw_prof["detected_profiles"]

    # 4. Unchanged unrelated Woo PHP files in base & work + CSS edit ONLY -> css_only (not functional Woo!)
    unch_root = tmp_path / "unch_root"
    (unch_root / "base").mkdir(parents=True)
    (unch_root / "work").mkdir(parents=True)
    (unch_root / "artifacts").mkdir(parents=True)
    woo_php = "<?php\nadd_action('woocommerce_thankyou', 'existing_untouched');\n"
    (unch_root / "base" / "functions.php").write_text(woo_php, encoding="utf-8")
    (unch_root / "work" / "functions.php").write_text(woo_php, encoding="utf-8")
    (unch_root / "work" / "style.css").write_text(".badge { border-radius: 6px; }\n", encoding="utf-8")
    unch_prof = resolve_verification_profile(ws_root=unch_root)
    assert unch_prof["detected_profiles"] == ["css_only"]
    assert unch_prof["functional_woo"] is False
    assert VerificationPolicyService.check_promotion_gate(unch_root, tree_hash(unch_root / "work")) is None

    # 5. Block-only order confirmation template -> thankyou_page
    blk_prof = resolve_verification_profile(
        workspace_files={
            "templates/order-confirmation.html": "<!-- wp:woocommerce/order-confirmation-summary /-->\n"
        }
    )
    assert "thankyou_page" in blk_prof["detected_profiles"]

    # 6. Unscoped woocommerce_get_price_html -> single_product + global_theme + catalog_wide_impact
    price_prof = resolve_verification_profile(
        workspace_files={
            "functions.php": "<?php\nadd_filter('woocommerce_get_price_html', function($h){ return $h; });\n"
        }
    )
    assert "single_product" in price_prof["detected_profiles"]
    assert "global_theme" in price_prof["detected_profiles"]
    assert price_prof["catalog_wide_impact"] is True


def test_union_explicit_non_downgrade_unknown_woo_binary_and_commercial_separation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce union across mixed files, block unknown/binary inputs, and keep commercial catalog separate."""
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    mixed = resolve_verification_profile(
        workspace_files={
            "inc/checkout.php": "<?php\nadd_action('woocommerce_after_checkout_validation', 'azom_val');\n",
            "inc/product.php": "<?php\nadd_action('woocommerce_single_product_summary', 'azom_prod');\n",
        },
        explicit_profile="css_only",
    )
    assert {"checkout", "single_product", "css_only"}.issubset(set(mixed["detected_profiles"]))
    assert mixed["profile_id"] == "checkout"
    assert "checkout_flow_verified" in mixed["mandatory_criteria"]
    assert "product_runtime_verified" in mixed["mandatory_criteria"]

    # Unknown Woo hook must trigger blocking reason & fail gate
    unk_root = tmp_path / "unk_root"
    (unk_root / "base").mkdir(parents=True)
    (unk_root / "work").mkdir(parents=True)
    (unk_root / "artifacts").mkdir(parents=True)
    (unk_root / "work" / "functions.php").write_text(
        "<?php\nadd_action('woocommerce_mystery_undocumented_hook', 'azom_unk');\n",
        encoding="utf-8",
    )
    unk_gate = VerificationPolicyService.check_promotion_gate(unk_root, tree_hash(unk_root / "work"))
    assert unk_gate is not None
    assert "unknown_woo_behavior:hook:woocommerce_mystery_undocumented_hook" in unk_gate["blocking_reasons"]

    # Binary content in work/ must never be silently skipped
    bin_root = tmp_path / "bin_root"
    (bin_root / "base").mkdir(parents=True)
    (bin_root / "work").mkdir(parents=True)
    (bin_root / "artifacts").mkdir(parents=True)
    (bin_root / "work" / "payload.php").write_bytes(b"<?php\n\x00binary_payload")
    bin_gate = VerificationPolicyService.check_promotion_gate(bin_root, tree_hash(bin_root / "work"))
    assert bin_gate is not None
    assert "uninspectable_change:payload.php:binary" in bin_gate["blocking_reasons"]

    # Pure commercial catalog edits vs display overlay separation
    cat_prof = resolve_verification_profile(
        workspace_files={},
        product_edits={"product_id": 501, "regular_price": "1290", "stock_quantity": 8},
    )
    assert cat_prof["profile_id"] == "product_catalog"
    assert "product_catalog_fields_verified" in cat_prof["mandatory_criteria"]
    assert "browser_responsive_verified" not in cat_prof["mandatory_criteria"]

    disp_prof = resolve_verification_profile(
        workspace_files={},
        product_edits={"product_id": 501, "button_text": "Köp nu"},
    )
    assert "single_product" in disp_prof["detected_profiles"]


def test_require_acceptance_criteria_modes_and_legitimate_report_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """require_acceptance_criteria=False never weakens policy; True tightens non-Woo; valid reports pass."""
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    root = tmp_path / "gate_modes"
    (root / "base").mkdir(parents=True)
    (root / "work").mkdir(parents=True)
    (root / "artifacts").mkdir(parents=True)
    ty_php = (
        "<?php\n"
        "defined('ABSPATH') || exit;\n"
        "function azom_ty_box($order_id) { echo '<div>Ok</div>'; }\n"
        "add_action('woocommerce_thankyou', 'azom_ty_box');\n"
    )
    (root / "work" / "functions.php").write_text(ty_php, encoding="utf-8")
    work_sha = tree_hash(root / "work")

    for req_flag in (None, False, True):
        gate = VerificationPolicyService.check_promotion_gate(
            root, work_sha, require_acceptance_criteria=req_flag
        )
        assert gate is not None
        assert "acceptance_not_verified" in gate["blocking_reasons"]

    # Non-functional CSS edit: None/False allowed, True requires acceptance report
    css_root = tmp_path / "css_modes"
    (css_root / "base").mkdir(parents=True)
    (css_root / "work").mkdir(parents=True)
    (css_root / "artifacts").mkdir(parents=True)
    (css_root / "work" / "style.css").write_text(".hero { color: #0a7; }\n", encoding="utf-8")
    css_sha = tree_hash(css_root / "work")
    assert VerificationPolicyService.check_promotion_gate(css_root, css_sha, require_acceptance_criteria=None) is None
    assert VerificationPolicyService.check_promotion_gate(css_root, css_sha, require_acceptance_criteria=False) is None
    css_strict = VerificationPolicyService.check_promotion_gate(css_root, css_sha, require_acceptance_criteria=True)
    assert css_strict is not None and "acceptance_not_verified" in css_strict["blocking_reasons"]

    # Complete acceptance report for thankyou_page passes check_promotion_gate
    sec_ok = {
        "purchased_items": True,
        "estimated_delivery": True,
        "installation_guides": True,
        "accessories_upsells": True,
        "support_cta": True,
    }
    pf = {
        "passed": True,
        "runtime_verified": True,
        "full_matrix_verified": True,
        "work_sha256": work_sha,
        "scenario_results": [
            {"scenario": s, "passed": True, "order_mutated_during_render": False, "sections_present": sec_ok}
            for s in (
                "paid_order",
                "pending_order",
                "failed_order",
                "guest_checkout",
                "logged_in_customer",
                "invalid_order_key",
                "multi_item_order",
                "coupon_and_shipping",
                "reload_idempotency",
                "responsive_mobile_desktop",
            )
        ],
    }
    br = {
        "ok": True,
        "browser_verified": True,
        "work_sha256": work_sha,
        "console_errors": [],
        "js_exceptions": [],
        "network_errors": [],
        "viewports": {
            "mobile_small": {"ok": True, "width": 360},
            "tablet": {"ok": True, "width": 768},
            "desktop": {"ok": True, "width": 1920},
        },
    }
    sc = {"ok": True, "scope_verified": True, "work_sha256": work_sha, "findings": []}
    (root / "artifacts" / "runtime_purchase_flow.json").write_text(json.dumps(pf), encoding="utf-8")
    (root / "artifacts" / "runtime_browser_audit.json").write_text(json.dumps(br), encoding="utf-8")
    (root / "artifacts" / "runtime_scope_check.json").write_text(json.dumps(sc), encoding="utf-8")

    eval_res = VerificationPolicyService.evaluate(
        work_sha256=work_sha,
        workspace_files={"functions.php": ty_php},
        ws_root=root,
        purchase_flow_result=pf,
        browser_audit_result=br,
        scope_result=sc,
        enforce_profile_floor=True,
    )
    digests, bundle = compute_evidence_digests(root)
    eval_res["evidence_digests"] = digests
    eval_res["evidence_bundle_sha256"] = bundle
    (root / "artifacts" / "acceptance_verification.json").write_text(
        json.dumps(eval_res), encoding="utf-8"
    )
    assert VerificationPolicyService.check_promotion_gate(root, work_sha) is None


def test_blocked_paths_zero_writes_and_wp_analyze_change_impact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Blocked Woo plans write zero remote changes across Service, Bot, CLI, Dashboard, and Orchestrator."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    # Seed an existing functions.php BEFORE opening the plan
    from _helpers import write_theme_file

    write_theme_file(tmp_path, "mock-shop", "azom-child", "functions.php", "<?php\n")
    write_theme_file(tmp_path, "mock-staging", "azom-child", "functions.php", "<?php\n")

    transport_writes: list[dict[str, Any]] = []
    bridges = {
        "mock-staging": WpBridgeClient(
            site_id="mock-staging",
            transport=InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test"),
        ),
        "mock-shop": WpBridgeClient(
            site_id="mock-shop",
            transport=InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test"),
        ),
    }
    for sid, bc in bridges.items():
        orig_apply = bc.apply_files
        orig_call = bc.transport.call  # type: ignore[attr-defined]

        def _make_apply_spy(s_id: str, orig_fn: Any) -> Any:
            def _spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
                transport_writes.append({"site": s_id, "op": "apply_files", "args": args})
                return orig_fn(*args, **kwargs)

            return _spy

        def _make_call_spy(s_id: str, orig_fn: Any) -> Any:
            def _spy(method: str, path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
                if str(method).upper() not in {"GET", "HEAD"}:
                    transport_writes.append({"site": s_id, "op": f"{method}:{path}"})
                return orig_fn(method, path, *args, **kwargs)

            return _spy

        monkeypatch.setattr(bc, "apply_files", _make_apply_spy(sid, orig_apply))
        monkeypatch.setattr(bc.transport, "call", _make_call_spy(sid, orig_call))
    monkeypatch.setattr("ecom_ops.wp_ops.staging_promotion.bridge_client_for_site", lambda site: bridges[site.id])
    monkeypatch.setattr("ecom_ops.wp_ops.deploy_orchestrator.bridge_client_for_site", lambda site: bridges[site.id])
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)

    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Existing functions.php + new CSS",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True
    plan_id = str(opened.data["plan_id"])
    assert plans.patch_file(
        "mock-shop",
        plan_id,
        "functions.php",
        "<?php\n",
        "<?php\nadd_action('woocommerce_thankyou', 'azom_p0_ty');\n",
        actor="oscar",
    ).ok is True
    assert plans.create_file(
        "mock-shop",
        plan_id,
        "extra-ty.css",
        ".azom-ty { color: #222; }\n",
        actor="oscar",
    ).ok is True
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha = str(row["base_sha256"])
    work_sha = str(row["work_sha256"])

    # Read tool wp_analyze_change_impact reports accurate impact
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    imp = tools.execute("wp_analyze_change_impact", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert imp.data["ok"] is True
    assert "thankyou_page" in imp.data["detected_profiles"]
    assert "purchase_flow_runtime_verified" in imp.data["missing_criteria"]

    # 1. Service direct call (even with require_acceptance_criteria=False)
    res_svc = svc.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        require_acceptance_criteria=False,
    )
    assert res_svc.ok is False and res_svc.data["error_class"] == "AcceptanceCriteriaUnmet"

    # 2. Bot callback
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=ConversationStore(tmp_path / "conv.json"), proposal_store=jstore)
    jstore.bind_callback_proposal(
        100,
        f"wpreview:stg_push:{plan_id}",
        actor="oscar",
        payload={"site_id": "mock-shop", "plan_id": plan_id, "base_sha256": base_sha, "work_sha256": work_sha},
        ttl_seconds=300,
    )
    res_bot = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "AcceptanceCriteriaUnmet" in res_bot.text

    # 3. CLI
    rc, cli_out = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "staging-deploy",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc != 0
    assert cli_out.get("ok") is False
    assert (cli_out.get("data") or {}).get("error_class") == "AcceptanceCriteriaUnmet"

    # 4. Dashboard POST route
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar_hdr = dashboard_auth_headers(client, "oscar")
    dash_resp = client.post(
        f"/wp/mock-shop/reviews/{plan_id}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha},
        headers=oscar_hdr,
    )
    assert "AcceptanceCriteriaUnmet" in dash_resp.get_data(as_text=True)

    # 5. Direct DeployOrchestrator targeting staging (mock-staging) AND prod (mock-shop)
    stg_plan = plans.open(
        "mock-staging",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Direct staging orchestrator blocked",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert stg_plan.ok is True
    spid = str(stg_plan.data["plan_id"])
    assert plans.patch_file(
        "mock-staging",
        spid,
        "functions.php",
        "<?php\n",
        "<?php\nadd_action('woocommerce_thankyou', 'azom_stg_direct');\n",
        actor="oscar",
    ).ok is True
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    assert plans.run_checks("mock-staging", spid, actor="oscar").ok is True
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    srow = plans.get(spid, site_id="mock-staging")
    assert srow is not None and srow["status"] == "tests_passed"
    orch = DeployOrchestrator(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    orch_stg = orch.deploy_workspace(
        "mock-staging",
        spid,
        actor="oscar",
        base_sha256=str(srow["base_sha256"]),
        work_sha256=str(srow["work_sha256"]),
        require_acceptance_criteria=False,
    )
    assert orch_stg.ok is False and orch_stg.data["error_class"] == "AcceptanceCriteriaUnmet"
    assert transport_writes == []
    from _helpers import mock_wp_content

    assert (mock_wp_content(tmp_path, "mock-staging") / "themes" / "azom-child" / "functions.php").read_text(encoding="utf-8") == "<?php\n"
    assert (mock_wp_content(tmp_path, "mock-shop") / "themes" / "azom-child" / "functions.php").read_text(encoding="utf-8") == "<?php\n"
