"""Regression tests for the Round 13 audit (P0/P1/P2/P3), one block per finding."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.wp._helpers import MOCK_REGISTRY, seed_mock_child_theme
from tests.wp.test_wp_staging_promotion import _seed_prod_code_plan, _setup_mock_env

# ---------------------------------------------------------------------------
# P0-1: live staging render must be attainable for code/product deploys
# ---------------------------------------------------------------------------


def test_p0_1_live_code_deploy_render_attestation_fetches_staging_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.integrations import wp_live_preview
    from ecom_ops.wp_ops import staging_promotion as promotion

    site = SimpleNamespace(id="mirror", canonical_url="https://mirror.invalid")
    calls: list[tuple[str, str]] = []

    def fetch(target: Any, path: str, *, use_cache: bool) -> dict[str, Any]:
        calls.append((target.id, path))
        return {
            "status": 200,
            "final_url": f"https://mirror.invalid{path}",
            "html": "<main><h1>Trådlös CarPlay Skärm</h1></main>",
        }

    monkeypatch.setattr(wp_live_preview, "fetch_live_html", fetch)
    monkeypatch.setattr(wp_live_preview, "live_preview_enabled", lambda: True)
    monkeypatch.setattr(promotion, "is_mock_mode", lambda: False)
    deploy = {
        "staging_site_id": "mirror",
        "work_sha256": "a" * 64,
        "artifact_kinds": ["code"],
        "product_results": [
            {"product_id": 501, "slug": "tradlos-carplay", "name": "Trådlös CarPlay Skärm"}
        ],
    }
    got = promotion._read_staging_render(site, deploy, tmp_path)
    assert got["ok"] is True, got
    assert got["target_ids"] == ["501"]
    # The product's own page must be attested, never just the staging origin.
    assert calls == [("mirror", "/product/tradlos-carplay/")]

    # Sandbox-marker HTML is still rejected.
    monkeypatch.setattr(
        wp_live_preview,
        "fetch_live_html",
        lambda target, path, *, use_cache: {
            "status": 200,
            "final_url": f"https://mirror.invalid{path}",
            "html": "<main data-azom-sandbox-preview>x</main>",
        },
    )
    assert promotion._read_staging_render(site, deploy, tmp_path)["ok"] is False


# ---------------------------------------------------------------------------
# P0-2: deploy_verification_failed lifecycle protection
# ---------------------------------------------------------------------------


def test_p0_2_deploy_verification_failed_never_expires_or_becomes_editable() -> None:
    from ecom_ops.wp_ops.review.store import (
        _NON_EDITABLE,
        _NON_EXPIRING_STATUSES,
        _PROTECTED_STAGING_OR_LIVE_STATUSES,
        effective_expires_at,
    )

    assert "deploy_verification_failed" in _NON_EXPIRING_STATUSES
    assert "deploy_verification_failed" in _NON_EDITABLE
    assert "deploy_verification_failed" in _PROTECTED_STAGING_OR_LIVE_STATUSES
    row = {
        "status": "deploy_verification_failed",
        "created_at": "2020-01-01T00:00:00+00:00",
        "expires_at": "2020-01-01T12:00:00+00:00",
    }
    # Non-expiring statuses have no expiry deadline at all.
    assert effective_expires_at(row) is None


# ---------------------------------------------------------------------------
# P0-3: production gate enforces acceptance for mission-track plans in live
# ---------------------------------------------------------------------------


def test_p0_3_live_production_gate_requires_acceptance_for_mission_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops import verification_policy as vp

    root = tmp_path / "ws"
    (root / "work").mkdir(parents=True)
    (root / "work" / "style.css").write_text(".x{color:red}\n", encoding="utf-8")
    (root / "base").mkdir()
    (root / "base" / "style.css").write_text(".x{color:blue}\n", encoding="utf-8")
    mc = {"mission_contract": {"contract_sha256": "b" * 64, "requirements": []}}
    (root / "manifest.json").write_text(
        json.dumps({"plan_id": "wr-aaaaaaaaaaaa", "site_id": "mock-shop", **mc}), encoding="utf-8"
    )
    monkeypatch.setattr(vp, "is_mock_mode", lambda: False)
    monkeypatch.delenv("AZOM_WP_SANDBOX", raising=False)
    gate = vp.VerificationPolicyService.check_promotion_gate(
        root,
        "c" * 64,
        environment="production",
        plan_row={"mission_contract": {"contract_sha256": "b" * 64}},
    )
    assert gate is not None
    assert "acceptance_not_verified" in gate["blocking_reasons"]


# ---------------------------------------------------------------------------
# P0-4 / P3-2: visual regression server-side policy
# ---------------------------------------------------------------------------


def _solid_png(path: Path, rgb: tuple[int, int, int], size: int = 20) -> None:
    from ecom_ops.integrations.wp.png_composite import _encode_png_rgb

    raw = bytearray()
    for _ in range(size * size):
        raw.extend(rgb)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_encode_png_rgb(size, size, raw))


def test_p0_4_threshold_cap_blank_force_and_fail_closed_controls(tmp_path: Path) -> None:
    from ecom_ops.integrations.wp import woo_runtime as woo_rt

    art = tmp_path / "artifacts"
    base = art / "base-desktop.png"
    cand = art / "cand-desktop.png"
    _solid_png(base, (255, 255, 255))
    _solid_png(cand, (255, 255, 255))
    # Blank candidate must be rejected in intent mode even when caller disables it.
    blank = woo_rt.compare_png_visual_regression(
        base,
        cand,
        max_diff_ratio=1.0,
        allowed_regions=[{"name": "hero", "selector": ".hero", "bbox": {"x": 0, "y": 0, "width": 10, "height": 10}}],
        reject_blank=False,
    )
    assert blank["ok"] is False
    assert blank["status"] == "blank_screenshot_rejected"
    # Server-side cap: a full-frame diff can never pass via max_diff_ratio=1.0.
    _solid_png(cand, (200, 30, 30))
    capped = woo_rt.compare_png_visual_regression(base, cand, max_diff_ratio=1.0)
    assert capped["ok"] is False
    assert capped["max_diff_ratio"] <= 0.05

    # Required control with NO measured metrics must fail closed.
    _pattern_png(base, size=20)
    _pattern_png(cand, size=20)
    res = woo_rt.compare_png_visual_regression(
        base,
        cand,
        allowed_regions=[{"name": "hero", "selector": ".hero", "bbox": {"x": 0, "y": 0, "width": 10, "height": 10}}],
        required_visible_controls=[{"selector": ".buy-btn", "region": "hero", "visible": True, "width": 140, "height": 42}],
    )
    assert res["ok"] is False
    assert ".buy-btn" in (res.get("hidden_required_controls") or [])


def _pattern_png(path: Path, size: int = 40, *, invert: bool = False) -> None:
    from ecom_ops.integrations.wp.png_composite import _encode_png_rgb

    raw = bytearray()
    for y in range(size):
        for x in range(size):
            v = 255 - ((x * 7 + y * 13) % 200) if invert else ((x * 7 + y * 13) % 200)
            raw.extend((v, 255 - v, (x + y) % 256))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_encode_png_rgb(size, size, raw))


def test_p0_4_multi_viewport_scaling_and_intended_change_needs_pixels(tmp_path: Path) -> None:
    from ecom_ops.integrations.wp import woo_runtime as woo_rt

    art = tmp_path / "artifacts"
    art.mkdir(parents=True)
    for vp in ("mobile_small", "desktop"):
        _pattern_png(art / f"base-{vp}.png", size=40)
        _pattern_png(art / f"cand-{vp}.png", size=40)
    same = woo_rt.compare_multi_viewport_visual_regression(
        art,
        baseline_label="base",
        candidate_label="cand",
        viewports=["mobile_small", "desktop"],
        allowed_regions=[{"name": "hero", "selector": ".hero", "bbox": {"x": 0, "y": 0, "width": 10, "height": 10}}],
    )
    assert same["verified"] is True
    assert same["status"] == "identical"  # zero changed pixels: never "intended"

    # Desktop-sized bbox (1920-wide) scaled onto a 360px mobile capture is valid.
    from ecom_ops.integrations.wp.png_composite import _encode_png_rgb

    def _rect_png(path: Path, w: int, h: int, rect: tuple[int, int, int, int] | None) -> None:
        raw = bytearray()
        for y in range(h):
            for x in range(w):
                if rect and rect[0] <= x < rect[0] + rect[2] and rect[1] <= y < rect[1] + rect[3]:
                    raw.extend((255, 0, 0))
                else:
                    v = (x * 3 + y * 5) % 200
                    raw.extend((v, 255 - v, (x + y) % 256))
        path.write_bytes(_encode_png_rgb(w, h, raw))

    _rect_png(art / "base-mobile_small.png", 360, 740, None)
    _rect_png(art / "cand-mobile_small.png", 360, 740, (19, 69, 150, 274))
    _rect_png(art / "base-desktop.png", 1920, 1080, None)
    _rect_png(art / "cand-desktop.png", 1920, 1080, (100, 100, 800, 400))
    scaled = woo_rt.compare_multi_viewport_visual_regression(
        art,
        baseline_label="base",
        candidate_label="cand",
        viewports=["mobile_small", "desktop"],
        allowed_regions=[{"name": "hero", "selector": ".hero", "bbox": {"x": 100, "y": 100, "width": 800, "height": 400}}],
    )
    assert scaled["verified"] is True, scaled.get("status")
    assert scaled["status"] == "intended_change_verified"


# ---------------------------------------------------------------------------
# P0-5: purchase-flow order truth (real PHP harness)
# ---------------------------------------------------------------------------


def _php_available() -> bool:
    from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

    return resolve_php_binary() is not None


pytestmark_php = pytest.mark.skipif(not _php_available(), reason="PHP binary unavailable")


@pytestmark_php
def test_p0_5_static_thankyou_html_without_order_reads_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    from ecom_ops.integrations.wp.woo_runtime import execute_woo_php_runtime
    from ecom_ops.wp_ops.woo_dev_engine import render_order_confirmation_sandbox

    static_php = (
        "<?php\n"
        "add_action('woocommerce_thankyou', function($oid){\n"
        "  echo '<section class=\"azom-ty-items\"><ul><li>TrÃ¥dlÃ¸s CarPlay-skjerm Volvo XC60</li></ul></section>';\n"
        "  echo '<section>PostNord levering 2â€“4 virkedager</section>';\n"
        "  echo '<section>Monteringsguide video</section>';\n"
        "  echo '<section>TilbehÃ¸r og support kontakt</section>';\n"
        "});\n"
    )
    from ecom_ops.wp_ops.woo_dev_engine import build_synthetic_order_fixture

    fx = build_synthetic_order_fixture("paid_order")
    res = render_order_confirmation_sandbox(
        {"functions.php": static_php},
        fx,
        runtime_executor=lambda files, mode, payload: execute_woo_php_runtime(
            files, mode=mode, payload=payload
        ),
    )
    assert res["runtime_executed"] is True, res.get("issues")
    assert res["passed"] is False
    assert "order_items_not_read" in res["issues"]


@pytestmark_php
def test_p0_5_missing_order_scenario_does_not_leak_or_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    from ecom_ops.integrations.wp.woo_runtime import execute_woo_php_runtime
    from ecom_ops.wp_ops.woo_dev_engine import build_synthetic_order_fixture

    tpl = (
        "<?php\n"
        "add_action('woocommerce_thankyou', function($oid){\n"
        "  $o = wc_get_order($oid);\n"
        "  if (!$o) { echo '<p>Ingen ordre funnet.</p>'; return; }\n"
        "  foreach ($o->get_items() as $it) { echo esc_html($it->get_name()); }\n"
        "});\n"
    )
    fx = build_synthetic_order_fixture("missing_order")
    assert fx["missing_order"] is True and fx["order_id"] == 0
    res = execute_woo_php_runtime(
        {"functions.php": tpl}, mode="render_confirmation", payload={"fixture": dict(fx)}
    )
    assert res["runtime_executed"] is True, res
    assert res["missing_order"] is True
    assert "TrÃ¥dlÃ¸s" not in str(res.get("rendered_html") or "")
    assert not res.get("php_errors")


@pytestmark_php
def test_p0_5_reload_renders_twice_in_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    from ecom_ops.integrations.wp.woo_runtime import execute_woo_php_runtime
    from ecom_ops.wp_ops.woo_dev_engine import build_synthetic_order_fixture

    tpl = "<?php\nadd_action('woocommerce_thankyou', function($oid){ echo '<p>OK</p>'; });\n"
    fx = build_synthetic_order_fixture("reload_idempotency")
    assert fx["reload_count"] == 2
    res = execute_woo_php_runtime(
        {"functions.php": tpl}, mode="render_confirmation", payload={"fixture": dict(fx)}
    )
    assert res["runtime_executed"] is True, res
    assert res.get("reload_identical") is True
    assert res.get("reload_second_sha256")


# ---------------------------------------------------------------------------
# P1-1 / P1-2: sandbox isolation, wired files, variation ids, DOM audit
# ---------------------------------------------------------------------------


def test_p1_1_scan_catches_css_smuggled_php_dns_and_ob_end() -> None:
    from ecom_ops.integrations.wp.woo_runtime import (
        _php_hardening_args,
        scan_php_sandbox_violations,
    )

    files = {
        "assets/x.css": "<?php exec('id'); ?>",
        "functions.php": "<?php $r = dns_get_record('example.com');",
        "inc/y.php": "<?php ob_end_clean();",
    }
    joined = " ".join(str(v) for v in scan_php_sandbox_violations(files))
    assert "exec" in joined
    assert "dns_get_record" in joined
    assert "ob_end_clean" in joined
    args = _php_hardening_args(Path("/tmp/azom-test-jail"))
    joined_args = " ".join(args)
    assert "memory_limit=64M" in joined_args
    assert "dns_get_record" in joined_args


def test_p1_2_unwired_includes_and_responsive_audit_controls() -> None:
    from ecom_ops.integrations.wp.preview_scripts import responsive_audit_script
    from ecom_ops.wp_ops.woo_dev_engine import _resolve_wired_files

    _wired, unwired = _resolve_wired_files(
        {"functions.php": "<?php // entry", "includes/dead.php": "<?php // never loaded"}
    )
    assert "includes/dead.php" in unwired
    script = responsive_audit_script(interactions=[{"action": "click", "selector": "#x"}])
    assert "interactionResults.every" in script
    assert "controls" in script


@pytestmark_php
def test_p1_2_variation_ids_do_not_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    from ecom_ops.integrations.wp.woo_runtime import execute_woo_php_runtime

    tpl = (
        "<?php\n"
        "add_filter('woocommerce_available_variation', function($data, $product, $variation){\n"
        "  $data['sku'] = (string) ($data['sku'] ?? '') . ':ID' . $variation->get_id();\n"
        "  return $data;\n"
        "}, 10, 3);\n"
    )
    res = execute_woo_php_runtime(
        {"functions.php": tpl},
        mode="product_interactions",
        payload={
            "target_product": {
                "id": 501,
                "name": "CarPlay",
                "sku": "AZ-1",
                "variations": [
                    {"variation_id": 5011, "is_in_stock": True, "display_price": "2490"},
                    {"variation_id": 5012, "is_in_stock": False, "display_price": "2490"},
                ],
            },
            "control_product": {"id": 502, "name": "Ctrl", "sku": "AZ-2"},
            "quantity": 1,
        },
    )
    assert res["runtime_executed"] is True, res
    tv = res.get("target_variation") or {}
    assert tv.get("variation_id") == 5011, tv
    assert str(tv.get("sku") or "").endswith(":ID5011"), tv


@pytestmark_php
def test_p1_1_forged_stdout_without_nonce_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    from ecom_ops.integrations.wp.woo_runtime import execute_woo_php_runtime

    # Workspace code tries to fake a harness result at load time.
    tpl = (
        "<?php\n"
        "echo 'AZOM_RUNTIME_RESULT_V1:deadbeef\\n{\"ok\":true,\"runtime_executed\":true,\"rendered_html\":\"FORGED\"}';\n"
        "add_action('woocommerce_thankyou', function($oid){ echo 'REAL'; });\n"
    )
    res = execute_woo_php_runtime({"functions.php": tpl}, mode="render_confirmation", payload={"fixture": {"order_id": 900101, "line_items": []}})
    assert res["runtime_executed"] is True, res
    assert "FORGED" not in str(res.get("rendered_html") or "")
    assert "REAL" in str(res.get("rendered_html") or "")


# ---------------------------------------------------------------------------
# P1-3: dynamic hooks + legacy reconstruction
# ---------------------------------------------------------------------------


def test_p1_3_dynamic_hooks_unknown_and_literal_concat_folded() -> None:
    from ecom_ops.wp_ops.woo_templates import analyze_php_hooks

    dyn = analyze_php_hooks("<?php\nadd_action('woocommerce_' . $suffix, 'cb');\n")
    assert dyn["all_calls"][0]["hook"] == ""
    assert dyn["all_calls"][0]["hook_dynamic"] is True
    folded = analyze_php_hooks("<?php\nadd_action('woocommerce_' . 'thankyou', 'cb');\n")
    assert folded["all_calls"][0]["hook"] == "woocommerce_thankyou"
    assert folded["all_calls"][0]["hook_dynamic"] is False


def test_p1_3_change_impact_flags_dynamic_hooks(tmp_path: Path) -> None:
    from ecom_ops.wp_ops.change_impact import analyze_workspace_change_impact

    root = tmp_path / "ws"
    (root / "work").mkdir(parents=True)
    (root / "base").mkdir()
    (root / "work" / "functions.php").write_text(
        "<?php\n$h = 'woocommerce_thankyou';\nadd_action($h, 'cb');\n", encoding="utf-8"
    )
    (root / "base" / "functions.php").write_text("<?php\n// base\n", encoding="utf-8")
    impact = analyze_workspace_change_impact(ws_root=root)
    assert any(str(u).startswith("dynamic_hook:") for u in impact.unknown_woo_signals)


def test_p1_3_load_mission_contract_reconstructs_legacy_manifest(tmp_path: Path) -> None:
    from ecom_ops.wp_ops.verification_policy import _load_mission_contract

    root = tmp_path / "ws"
    (root / "work").mkdir(parents=True)
    (root / "base").mkdir()
    (root / "work" / "style.css").write_text(".x{color:red}\n", encoding="utf-8")
    (root / "base" / "style.css").write_text(".x{color:blue}\n", encoding="utf-8")
    (root / "manifest.json").write_text(
        json.dumps({"plan_id": "wr-aaaaaaaaaaaa", "site_id": "mock-shop", "summary": "Legacy CSS"}),
        encoding="utf-8",
    )
    mc = _load_mission_contract(root, None)
    assert mc is not None
    assert mc["legacy_reconstructed"] is True


# ---------------------------------------------------------------------------
# P1-4: planner repair budget, discovery steps, verification tools, model fn
# ---------------------------------------------------------------------------


def test_p1_4_repair_budget_persists_and_discovery_passes_on_mutation(tmp_path: Path) -> None:
    from ecom_ops.wp_ops.mission_contract import propose_mission_contract
    from ecom_ops.wp_ops.mission_planner import MissionStepPlanner

    ws = tmp_path / "ws"
    (ws / "base").mkdir(parents=True)
    (ws / "work").mkdir(parents=True)
    (ws / "work" / "style.css").write_text(".x{color:red}\n", encoding="utf-8")
    (ws / "base" / "style.css").write_text(".x{color:blue}\n", encoding="utf-8")
    contract = propose_mission_contract(
        "Skapa en ny tacksida fÃ¶r mock-shop med leveranstid, installationsguide och kontaktknapp. BehÃ¥ll sidhuvud.",
        site_id="mock-shop",
        plan_id="wr-111111111111",
    )
    planner = MissionStepPlanner.load_or_build(
        ws,
        plan_id="wr-111111111111",
        site_id="mock-shop",
        mission_contract=contract,
        work_sha256="d" * 64,
    )
    for _ in range(2):
        planner.record_tool_outcome(
            "wc_runtime_render_confirmation",
            {},
            {"ok": True, "passed": False},
            work_sha256="d" * 64,
        )
    planner.reconcile(work_sha256="e" * 64)
    allowed, used = planner.can_retry_signature("wc_runtime_render_confirmation:verdict:passed=False")
    assert allowed is False and used == 2
    planner.reconcile(work_sha256="f" * 64, has_existing_mutations=True)
    probes = {s["step_id"]: s for s in planner.steps}
    for sid in ("render_probe", "inspect_product"):
        if sid in probes:
            assert probes[sid]["state"] == "passed", sid


def test_p1_4_default_verification_tools_cover_wc_and_browser() -> None:
    from ecom_ops.agent_loop_controller import DEFAULT_VERIFICATION_TOOLS

    for name in (
        "wc_test_purchase_flow",
        "wc_test_cart_flow",
        "wc_test_checkout_flow",
        "wc_test_product_interactions",
        "wc_runtime_test_product",
        "wp_browser_interact",
        "wp_visual_regression",
        "wp_verify_acceptance_criteria",
        "wp_verify_mission_completion",
    ):
        assert name in DEFAULT_VERIFICATION_TOOLS, name


def test_p1_4_model_extract_fn_reports_missing_subscription_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.bot import wp_turn
    from ecom_ops.model_router import get_model_router, reset_model_router
    from ecom_ops.wp_ops.mission_contract import propose_mission_contract

    reset_model_router()
    try:
        router = get_model_router()
        monkeypatch.setattr(router, "preferred_route_id", lambda: "definitely-not-a-route")
        fn = wp_turn._mission_model_extract_fn()
        with pytest.raises(RuntimeError, match="no_subscription_route"):
            fn("lÃ¤gg till leveranstid pÃ¥ tacksidan")
        mc = propose_mission_contract(
            "lÃ¤gg till leveranstid pÃ¥ tacksidan", site_id="mock-shop", model_extract_fn=fn
        )
        assert str(mc["route_status"]).startswith("unavailable")
    finally:
        reset_model_router()


def test_p1_4_clarify_combined_text_keeps_turn1_requirements() -> None:
    # The wp_turn fix feeds clarification context + follow-up into one text;
    # verify the deterministic extractor sees both halves through that path.
    from ecom_ops.wp_ops.mission_contract import propose_mission_contract

    combined = (
        "KLARGJORT SCOPE\nUrsprunglig begÃ¤ran: lÃ¤gg till leveranstid och "
        "per-produkt monteringsguide pÃ¥ tacksidan fÃ¶r BMW\nVal: Ja, bÃ¥da"
    )
    mc = propose_mission_contract(combined, site_id="mock-shop")
    _ids = [str(r.get("requirement_id") or "") for r in mc["requirements"]]
    assert "delivery_estimate_displayed" in _ids
    assert "per_product_installation_guides" in _ids


# ---------------------------------------------------------------------------
# P1-5: criterion phase gate, replay scoping, observation invalidation
# ---------------------------------------------------------------------------


def test_p1_5_post_production_criterion_cannot_be_approved_in_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, pid, _base, work = _seed_prod_code_plan(tmp_path)
    from ecom_ops.wp_ops.mission_contract import propose_mission_contract
    from ecom_ops.wp_ops.service import WpOpsService

    mc = propose_mission_contract(
        "Verifiera live betalningsgateway manuellt efter deploy", site_id="mock-shop", actor="jonatan"
    )
    bound = plans.bind_mission_contract("mock-shop", pid, dict(mc), actor="jonatan")
    assert bound.ok is True, bound.data
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    res = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).record_criterion_review(
        "mock-shop",
        pid,
        criterion="live_payment_gateway_manual_check",
        decision="approved",
        work_sha256=str(row["work_sha256"]),
        actor="jonatan",
    )
    assert res.ok is False
    assert "PostProduction" in str(res.data.get("error_class") or res.data)


def test_p1_5_missing_staging_observation_invalidates_staging_reviews(tmp_path: Path) -> None:
    from ecom_ops.wp_ops.verification_policy import (
        _disk_staging_observation_sha,
        load_trusted_criterion_reviews,
    )

    root = tmp_path / "ws"
    root.mkdir()
    assert _disk_staging_observation_sha(root) == "__missing_staging_observation__"
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "plan_id": "wr-aaaaaaaaaaaa",
                "criterion_reviews": {
                    "visual_design_human_signoff": {
                        "criterion": "visual_design_human_signoff",
                        "decision": "approved",
                        "work_sha256": "a" * 64,
                        "staging_change_id": "stg-1",
                        "staging_observation_sha256": "f" * 64,
                        "reviewed_by": "jonatan",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    trusted = load_trusted_criterion_reviews(
        root,
        work_sha256="a" * 64,
        staging_change_id="stg-1",
        staging_observation_sha256=_disk_staging_observation_sha(root),
    )
    assert trusted["visual_design_human_signoff"]["trusted_status"] == "stale"


def test_p1_5_replay_scoped_to_same_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, pid, _base, _work = _seed_prod_code_plan(tmp_path)
    from ecom_ops.wp_ops.mission_contract import propose_mission_contract
    from ecom_ops.wp_ops.service import WpOpsService

    mc = propose_mission_contract("sidhuvud ska bevaras", site_id="mock-shop", actor="jonatan")
    assert "preserve_site_header" in [str(r.get("requirement_id") or "") for r in mc["requirements"]]
    assert plans.bind_mission_contract("mock-shop", pid, dict(mc), actor="jonatan").ok is True
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    sha1 = str(row["work_sha256"])
    first = svc.record_criterion_review(
        "mock-shop",
        pid,
        criterion="visual_regression_verified",
        decision="approved",
        work_sha256=sha1,
        actor="jonatan",
        callback_token=f"wpreview:cok:{pid}:x1",
    )
    assert first.ok is True, first.data
    replay = svc.record_criterion_review(
        "mock-shop",
        pid,
        criterion="visual_regression_verified",
        decision="approved",
        work_sha256=sha1,
        actor="jonatan",
        callback_token=f"wpreview:cok:{pid}:x1",
    )
    assert replay.ok is False
    # After a workspace change the same static button token must work again.
    patched = plans.patch_file("mock-shop", pid, "style.css", "#0a7", "#0b8", actor="oscar")
    assert patched.ok is True, patched.data
    row2 = plans.get(pid, site_id="mock-shop")
    assert row2 is not None
    again = svc.record_criterion_review(
        "mock-shop",
        pid,
        criterion="visual_regression_verified",
        decision="approved",
        work_sha256=str(row2["work_sha256"]),
        actor="jonatan",
        callback_token=f"wpreview:cok:{pid}:x1",
    )
    assert again.ok is True, again.data


# ---------------------------------------------------------------------------
# P1-6: generation bump, plan-scoped cache keys, registration flags
# ---------------------------------------------------------------------------


def test_p1_6_reset_bumps_evidence_generation(tmp_path: Path) -> None:
    from ecom_ops.integrations.wp.woo_runtime import reset_plan_runtime

    root = tmp_path / "ws"
    root.mkdir()
    (root / ".evidence_generation.json").write_text(
        json.dumps({"runtime_browser_audit": 3}), encoding="utf-8"
    )
    out = reset_plan_runtime(root)
    assert out["ok"] is True
    gen = json.loads((root / ".evidence_generation.json").read_text(encoding="utf-8"))
    assert gen["runtime_browser_audit"] == 4


def test_p1_6_turn_cache_keys_are_plan_scoped() -> None:
    from ecom_ops.wp_ops.tools.loop_state import FileLoopState, turn_cache_key

    k1 = turn_cache_key("wp_search_component", "mock-shop", {"query": "hero", "plan_id": "wr-aaaaaaaaaaaa"})
    k2 = turn_cache_key("wp_search_component", "mock-shop", {"query": "hero", "plan_id": "wr-bbbbbbbbbbbb"})
    assert k1 is not None and k2 is not None and k1 != k2
    from ecom_ops.wp_ops.tools.types import ToolOutput

    state = FileLoopState()
    _args = {"plan_id": "wr-aaaaaaaaaaaa"}
    _key = turn_cache_key("wp_verify_mission_completion", "mock-shop", _args)
    assert _key is not None
    state.put_cached(_key, ToolOutput(data={"ok": True, "ready_for_staging": False}))
    n = state.invalidate_plan("wr-aaaaaaaaaaaa")
    assert n >= 1
    assert state.get_cached(_key) is None


def test_p1_6_render_confirmation_tool_is_serialized() -> None:
    # Parallel-safe only because artifact writes hold the verification lock;
    # unlocked parallel writes to artifacts/ were the P1-6 defect.
    import inspect

    from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY
    from ecom_ops.wp_ops.tools.woo_dev import handle_render_order_confirmation

    spec = TOOL_REGISTRY["wc_render_order_confirmation"]
    assert spec.parallel_safe is True
    src = inspect.getsource(handle_render_order_confirmation)
    lock_at = src.find("hold_workspace_verification_lock")
    write_at = src.find("runtime_last_confirmation.html")
    assert 0 <= lock_at < write_at


# ---------------------------------------------------------------------------
# P2: status report, Swedish parser, PII at write, block/gateway, freeze
# ---------------------------------------------------------------------------


def test_p2_status_report_does_not_resurrect_approved_criteria(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops import verification_policy as vp
    from ecom_ops.wp_ops.status_report_sv import build_mission_status_report_sv

    monkeypatch.setattr(
        vp.VerificationPolicyService,
        "inspect_workspace_summary",
        classmethod(lambda cls, root, **kw: {"pending_human_review": ["resurrected_crit"], "ready_for_staging": False}),
    )
    monkeypatch.setattr(
        vp.VerificationPolicyService,
        "check_promotion_gate",
        classmethod(lambda cls, root, sha, **kw: {"error_class": "X", "blocking_reasons": ["acceptance_not_verified"]}),
    )
    root = tmp_path / "ws"
    (root / "work").mkdir(parents=True)
    (root / "work" / "style.css").write_text(".x{}\n", encoding="utf-8")
    (root / "base").mkdir()
    (root / "manifest.json").write_text(json.dumps({"plan_id": "wr-aaaaaaaaaaaa"}), encoding="utf-8")
    report = build_mission_status_report_sv(
        site_id="mock-shop",
        plan_id="wr-aaaaaaaaaaaa",
        plan_row={"status": "checks_incomplete", "work_sha256": "a" * 64},
        ws_root=root,
        actor="jonatan",
        pending_reviews_data={
            "pending_reviews": [{"criterion": "some_crit", "actionable_now": True, "ok": True, "status": "passed"}]
        },
    )
    joined = "\n".join(str(x) for x in report.get("missing_items_sv") or [])
    assert "resurrected_crit" not in joined


def test_p2_swedish_utan_phrase_and_hex_colour_parsing() -> None:
    from ecom_ops.wp_ops.mission_contract import (
        merge_mission_update,
        propose_mission_contract,
    )

    mc = propose_mission_contract(
        "lÃ¤gg till leveranstid och monteringsguide pÃ¥ tacksidan utan att rÃ¶ra sidhuvud eller installationsguide",
        site_id="mock-shop",
        actor="jonatan",
    )
    merged = merge_mission_update(
        mc,
        "utan att rÃ¶ra sidhuvud eller installationsguide",
        site_id="mock-shop",
        channel="telegram",
        actor="jonatan",
        from_user=True,
    )
    _merged_ids = [str(r.get("requirement_id") or "") for r in merged["requirements"]]
    assert "preserve_site_header" in _merged_ids
    assert "per_product_installation_guides" in _merged_ids

    hex_mc = propose_mission_contract("byt knappfÃ¤rg till #003366 fÃ¶r produktsidan", site_id="mock-shop")
    assert "003366" not in hex_mc["target_ids"]
    assert "003366" not in (hex_mc.get("target_skus") or [])


def test_p2_pii_redacted_before_disk_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    from ecom_ops.wp_ops.review.plans import ReviewPlans
    from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme

    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Kontakt kund per kundsugen@example.se om hero",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened.data
    pid = str(opened.data["plan_id"])
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    assert "kundsugen@example.se" not in str(row.get("summary") or "")
    commented = plans.comment("mock-shop", pid, "Ring +47 41234567 om detta", actor="oscar")
    assert commented.ok is True, commented.data
    row2 = plans.get(pid, site_id="mock-shop")
    assert row2 is not None
    joined = " ".join(str(c.get("text") or "") for c in (row2.get("comments") or []))
    assert "41234567" not in joined


def test_p2_block_template_requires_real_gutenberg_blocks() -> None:
    from ecom_ops.wp_ops.woo_dev_engine import validate_block_template

    fake = (
        "<!-- obs: woocommerce/order-confirmation-status och "
        "woocommerce/order-confirmation-summary nÃ¤mns hÃ¤r --><p>Hej</p>"
    )
    res = validate_block_template("templates/order-confirmation.html", fake)
    assert res["ok"] is False
    assert any("missing_gutenberg_block" in f for f in res["findings"])


def test_p2_gateway_builder_surfaces_flagged() -> None:
    from ecom_ops.wp_ops.woo_dev_engine import _run_surface_php

    _files, _unwired, _rt, unsupported = _run_surface_php(
        {"functions.php": "<?php // vipps checkout + klarna payments"},
        mode="render_confirmation",
        payload={},
        runtime_executor=lambda files, **kw: {},
    )
    assert any("klarna" in u or "vipps" in u for u in unsupported)


def test_p2_sandbox_html_freezes_animations_and_clock() -> None:
    from ecom_ops.integrations.wp.woo_runtime import _wrap_sandbox_html

    html = _wrap_sandbox_html("<p>hi</p>")
    assert "azom-sandbox-freeze" in html
    assert "animation-duration:0.001s" in html
    assert "Date.now=function" in html


# ---------------------------------------------------------------------------
# P3: documentation counts + png decompression bound
# ---------------------------------------------------------------------------


def test_p3_doc_counts_match_registry() -> None:
    from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS
    from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY, UNTRUSTED_OUTPUT_TOOLS

    cs = Path("docs/CURRENT_STATE.md").read_text(encoding="utf-8")
    assert f"TOOL_REGISTRY={len(TOOL_REGISTRY)}" in cs
    assert f"PLAYBOOK_TOPICS={len(PLAYBOOK_TOPICS)}" in cs
    wo = Path("docs/WORKPRESS_OPS.md")
    assert not wo.exists()  # typo guard: real file below
    wo = Path("docs/WORDPRESS_OPS.md").read_text(encoding="utf-8")
    assert "v2.2.0" not in wo
    assert "55** REST" in wo or "**55** REST" in wo
    gr = Path("docs/WP_SKILL_GUARDRAILS.md").read_text(encoding="utf-8")
    assert f"`{len(UNTRUSTED_OUTPUT_TOOLS)}` `ToolSpec`" in gr
    so = Path("docs/SYSTEM_OVERVIEW.md").read_text(encoding="utf-8")
    assert "**166**" not in so


def test_p3_png_decode_rejects_oversized_idat() -> None:
    from ecom_ops.integrations.wp.png_composite import _decode_png_rgb, _encode_png_rgb

    ok_raw = bytearray()
    for _ in range(4):
        ok_raw.extend((10, 20, 30))
    good = _encode_png_rgb(2, 2, ok_raw)
    assert _decode_png_rgb(good) is not None

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    bomb = zlib.compress(b"\x00" * 2_000_000)
    bad = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", bomb) + chunk(b"IEND", b"")
    assert _decode_png_rgb(bad) is None
