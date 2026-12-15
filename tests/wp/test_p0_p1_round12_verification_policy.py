"""Round-12 review & audit remediation tests (P0.1-P0.3, P1.1-P1.5, P2.1-P2.2)."""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import MOCK_REGISTRY, seed_mock_child_theme  # noqa: E402
from test_chat_deploy_and_validation import _assert_menu_limits  # noqa: E402
from test_wp_staging_bot_and_cli import _extract_buttons, _setup_env  # noqa: E402

from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.integrations.wp.cdp_browser import PNG_MAGIC  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import (  # noqa: E402
    StagingPromotionService,
    _check_acceptance_gate,
)
from ecom_ops.wp_ops.tools.loops import run_bounded_file_tool_loop  # noqa: E402
from ecom_ops.wp_ops.tools.registry import (  # noqa: E402
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_REGISTRY,
)
from ecom_ops.wp_ops.tools.woo_runtime_tools import _read_artifact_json  # noqa: E402
from ecom_ops.wp_ops.verification_policy import (  # noqa: E402
    MANUAL_ACCEPTANCE_CRITERIA,
    REQUIRED_PURCHASE_FLOW_SCENARIOS,
    REQUIRED_VIEWPORT_CLASSES,
    VERIFIABLE_ACCEPTANCE_CRITERIA,
    VerificationPolicyService,
    classify_viewport_coverage,
    compute_evidence_digests,
    resolve_verification_profile,
)
from ecom_ops.wp_ops.woo_dev_engine import (  # noqa: E402
    ALL_PURCHASE_FLOW_SCENARIOS,
    evaluate_acceptance_criteria,
)

_CLEAN_THANKYOU_PHP = (
    "<?php\n"
    "defined( 'ABSPATH' ) || exit;\n"
    "function azom_ty_render_dynamic_sections( $order_id ) {\n"
    "    return '<div class=\"azom-ty-dashboard\"><section class=\"azom-ty-items\"><ul><li>CarPlay</li></ul></section></div>';\n"
    "}\n"
    "add_action( 'woocommerce_thankyou', function ( $order_id ) { echo wp_kses_post( azom_ty_render_dynamic_sections( $order_id ) ); }, 20 );\n"
)


def _setup_r12_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sandbox: str | None = "1",
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans, dict[str, WpBridgeClient]]:
    _setup_env(tmp_path, monkeypatch)
    if sandbox is None:
        monkeypatch.delenv("AZOM_WP_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("AZOM_WP_SANDBOX", sandbox)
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
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda site: bridges[site.id],
    )
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    return svc, tools, plans, bridges


def _install_faithful_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    def _sim(
        ws_files: dict[str, str],
        *,
        mode: str,
        payload: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        del ws_files
        p = dict(payload or {})
        if mode == "test_product":
            tgt = p.get("target_product") or {}
            ctrl = p.get("control_product") or {}
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "php_errors": [],
                "target_render": {
                    "product_id": int(tgt.get("id") or 501),
                    "single_button_text": "Kjøp nå",
                    "rendered_html": "<button>Kjøp nå</button>",
                    "summary_html": "<div>Kjøp nå</div>",
                },
                "control_render": {
                    "product_id": int(ctrl.get("id") or 999991),
                    "single_button_text": "Legg i handlekurv",
                    "rendered_html": "<h1>Control</h1>",
                    "summary_html": "",
                },
            }
        fx = p.get("fixture") or {}
        if fx.get("valid_order_key") is False:
            html = "<section>Ogiltig nyckel</section>"
        elif str(fx.get("status") or "").lower() in {"failed", "cancelled", "refunded"}:
            html = "<section>Betaling misslyckades — kontakt support</section>"
        else:
            conv = 'data-conversion-state="paid"' if fx.get("is_paid", True) else 'data-conversion-state="unpaid"'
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
            html = (
                f"<div class='azom-ty-dashboard' {conv}>"
                f"<section class='azom-ty-items'><ul>{items_html}</ul></section>"
                f"<section class='azom-ty-totals'>{breakdown_rows}{totals_html}</section>"
                "<section class='azom-ty-delivery'>Estimert levering 2-4 virkedager</section>"
                "<section class='azom-ty-guides'>Monteringsguide</section>"
                "<section class='azom-ty-accessories'>Kompatibelt tilbehør</section>"
                "<section class='azom-ty-support'><a href='/kontakt/'>Support</a></section>"
                "</div>"
            )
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

    monkeypatch.setattr(_woo_rt, "execute_woo_php_runtime", _sim)


def _install_fake_browser(monkeypatch: pytest.MonkeyPatch, *, ok: bool = True) -> None:
    widths = {
        "mobile_small": 360,
        "mobile_normal": 390,
        "mobile_large": 430,
        "tablet": 768,
        "laptop": 1366,
        "desktop": 1920,
    }

    def _fake_browser(
        _html: str,
        art_dir: Path,
        *,
        label: str = "sandbox",
        viewports: list[str] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        art_dir.mkdir(parents=True, exist_ok=True)
        chosen = list(viewports or ["mobile_small", "tablet", "desktop"])
        import re as _re

        _controls: list[dict[str, Any]] = []
        for _tok in sorted(set(_re.findall(r'class="([^"]+)"', _html or ""))):
            for _cls in _tok.split():
                _controls.append(
                    {
                        "selector": f".{_cls}",
                        "selectors": [f".{_cls}"],
                        "visible": bool(ok),
                        "aligned": bool(ok),
                        "interactive": bool(ok),
                        "width": 120 if ok else 0,
                        "height": 38 if ok else 0,
                    }
                )
        for _idm in sorted(set(_re.findall(r'id="([^"]+)"', _html or ""))):
            _controls.append(
                {
                    "selector": f"#{_idm}",
                    "selectors": [f"#{_idm}"],
                    "visible": bool(ok),
                    "aligned": bool(ok),
                    "interactive": bool(ok),
                    "width": 120 if ok else 0,
                    "height": 38 if ok else 0,
                }
            )
        vp_map: dict[str, Any] = {}
        for vp in chosen:
            vp_map[vp] = {
                "ok": ok,
                "width": widths.get(vp, 1280),
                "client_width": widths.get(vp, 1280),
                "scroll_width": widths.get(vp, 1280),
                "horizontal_overflow": not ok,
                "overlapping_elements": [],
                "controls": list(_controls),
            }
        return {
            "ok": ok,
            "browser_verified": True,
            "executed": True,
            "availability": "available",
            "label": label,
            "viewports": vp_map,
            "console_errors": [] if ok else ["TypeError: demo error"],
            "js_exceptions": [],
            "network_errors": [],
            "egress_attempts": [],
        }

    monkeypatch.setattr(_woo_rt, "run_sandbox_browser_audit", _fake_browser)


def _make_solid_png(
    path: Path,
    width: int,
    height: int,
    rgb: tuple[int, int, int],
    *,
    rect: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
) -> Path:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        import struct

        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    import struct

    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            px = rgb
            if rect is not None:
                rx0, ry0, rx1, ry1, r_rgb = rect
                if rx0 <= x < rx1 and ry0 <= y < ry1:
                    px = r_rgb
            row.extend(px)
        rows.append(bytes(row))
    idat = _chunk(b"IDAT", zlib.compress(b"".join(rows)))
    iend = _chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG_MAGIC + ihdr + idat + iend)
    return path


def _open_thankyou_plan(tools: WpAgentTools, plans: ReviewPlans) -> tuple[str, dict[str, Any]]:
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "R12 thankyou"},
        actor="oscar",
    )
    assert opened.data["ok"] is True
    plan_id = str(opened.data["plan_id"])
    assert tools.execute(
        "wp_workspace_hook_extension",
        {"site_id": "mock-shop", "plan_id": plan_id, "preset": "thankyou_sections", "wire_entrypoint": True},
        actor="oscar",
    ).data["ok"] is True
    assert tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [{"path": "style.css", "op": "upsert", "content": "@media (max-width: 768px) { .azom-ty-dashboard { display: grid; } }\n"}],
        },
        actor="oscar",
    ).data["ok"] is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    return plan_id, row


# ---------------------------------------------------------------------------
# P0.1: Unknown, empty & manual acceptance criteria
# ---------------------------------------------------------------------------


def test_p0_1_rejects_unknown_empty_and_whitespace_criteria_and_marks_manual_review() -> None:
    work_sha = "a" * 64
    files = {"functions.php": _CLEAN_THANKYOU_PHP}

    # Unknown / misspelled criteria must NEVER pass
    unk = evaluate_acceptance_criteria(
        criteria=["thankyou_page_works", "mobile_layout_perfect", "customer_order_data_correct"],
        work_sha256=work_sha,
        workspace_files=files,
    )
    assert unk["ready_for_staging"] is False
    assert unk["all_met"] is False
    assert set(unk["unknown_criteria"]) == {
        "thankyou_page_works",
        "mobile_layout_perfect",
        "customer_order_data_correct",
    }
    assert all(r["status"] == "unknown_criterion" and r["ok"] is False for r in unk["criteria_results"])
    assert "unknown_criterion:thankyou_page_works" in unk["blocking_reasons"]

    # Empty and whitespace-only lists must fail closed
    for bad_list in ([], ["   ", "\t\n"]):
        emp = evaluate_acceptance_criteria(
            criteria=bad_list,
            work_sha256=work_sha,
            workspace_files=files,
        )
        assert emp["ready_for_staging"] is False
        assert emp["all_met"] is False
        assert "empty_criteria_list" in emp["blocking_reasons"]

    # Registered manual criteria must emit requires_human_review & block agent approval
    assert "brand_copy_tone_review" in MANUAL_ACCEPTANCE_CRITERIA
    man_agent = evaluate_acceptance_criteria(
        criteria=["static_checks_clean", "brand_copy_tone_review"],
        work_sha256=work_sha,
        workspace_files=files,
        human_approved_criteria={"brand_copy_tone_review": "agent"},
    )
    assert man_agent["ready_for_staging"] is False
    assert "brand_copy_tone_review" in man_agent["pending_human_review"]
    assert "brand_copy_tone_review:requires_human_review" in man_agent["blocking_reasons"]
    row_man = next(r for r in man_agent["criteria_results"] if r["criterion"] == "brand_copy_tone_review")
    assert row_man["status"] == "requires_human_review"
    assert row_man["ok"] is False

    # Human reviewer sign-off ("jonatan" / "oscar") clears manual criterion
    man_human = evaluate_acceptance_criteria(
        criteria=["static_checks_clean", "brand_copy_tone_review"],
        work_sha256=work_sha,
        workspace_files=files,
        human_approved_criteria={"brand_copy_tone_review": "jonatan"},
    )
    assert man_human["ready_for_staging"] is True
    assert man_human["pending_human_review"] == []


# ---------------------------------------------------------------------------
# P0.2 & P0.3: Mandatory acceptance gate + evidence-digest invalidation
# ---------------------------------------------------------------------------


def test_p0_2_mandatory_acceptance_gate_default_and_p0_3_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even when AZOM_WP_SANDBOX is UNSET, default _check_acceptance_gate / deploy_to_staging MUST block!
    _svc, tools, plans, _bridges = _setup_r12_env(tmp_path, monkeypatch, sandbox=None)
    plan_id, row = _open_thankyou_plan(tools, plans)
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    work_sha = str(row["work_sha256"])

    gate_default = _check_acceptance_gate(ws_root, work_sha)
    assert gate_default is not None
    assert gate_default.data["error_class"] == "AcceptanceCriteriaUnmet"
    assert "acceptance_not_verified" in gate_default.data["blocking_reasons"]

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_blocked = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=work_sha,
        actor="oscar",
    )
    assert stg_blocked.ok is False
    assert stg_blocked.data["error_class"] == "AcceptanceCriteriaUnmet"

    # Now enable sandbox + full 10-scenario PHP + 3-class browser -> acceptance succeeds
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    _install_faithful_runtime(monkeypatch)
    _install_fake_browser(monkeypatch, ok=True)

    assert tools.execute("wc_test_purchase_flow", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["full_matrix_verified"] is True
    assert tools.execute("wc_runtime_render_confirmation", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["ok"] is True
    assert tools.execute("wp_browser_interact", {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "tablet", "desktop"]}, actor="jonatan").data["full_responsive_coverage"] is True
    assert tools.execute("wp_verify_change_scope", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan").data["ok"] is True
    acc_ok = tools.execute("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert acc_ok.data["ready_for_staging"] is True, acc_ok.data
    assert acc_ok.data["evidence_bundle_sha256"]

    # P0.3 Case 1: Subsequent failing browser test invalidates prior acceptance report
    _install_fake_browser(monkeypatch, ok=False)
    br_fail = tools.execute(
        "wp_browser_interact",
        {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "tablet", "desktop"]},
        actor="jonatan",
    )
    assert br_fail.data["ok"] is False

    acc_after = json.loads((ws_root / "artifacts" / "acceptance_verification.json").read_text(encoding="utf-8"))
    assert acc_after["invalidated"] is True
    assert acc_after["ready_for_staging"] is False
    assert acc_after["invalidated_by"] == "runtime_browser_audit.json"

    blocked_inv = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=work_sha,
        actor="oscar",
    )
    assert blocked_inv.ok is False
    assert blocked_inv.data["error_class"] == "AcceptanceCriteriaUnmet"

    # Heal browser, re-verify, deploy staging, human-approve, then tamper an underlying artifact BEFORE promote_to_production!
    _install_fake_browser(monkeypatch, ok=True)
    assert tools.execute("wp_browser_interact", {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "tablet", "desktop"]}, actor="jonatan").data["ok"] is True
    assert tools.execute("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan").data["ready_for_staging"] is True

    stg_ok = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=work_sha,
        actor="oscar",
    )
    assert stg_ok.ok is True
    assert promo.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK").ok is True

    # Simulate an underlying artifact edit on disk without re-running acceptance -> evidence_digests mismatch blocks promote_to_production & DeployOrchestrator!
    (ws_root / "artifacts" / "runtime_browser_audit.json").write_text(
        json.dumps({"ok": True, "browser_verified": True, "work_sha256": work_sha, "tampered": True, "viewports": {"mobile_small": {"ok": True, "width": 360}, "tablet": {"ok": True, "width": 768}, "desktop": {"ok": True, "width": 1920}}}),
        encoding="utf-8",
    )
    prod_blocked = promo.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=work_sha,
        actor="oscar",
    )
    assert prod_blocked.ok is False
    assert prod_blocked.data["error_class"] == "AcceptanceCriteriaUnmet"
    assert "acceptance_evidence_changed" in prod_blocked.data["blocking_reasons"]

    orch = DeployOrchestrator(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    orch_blocked = orch.deploy_workspace(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=work_sha,
        actor="oscar",
    )
    assert orch_blocked.ok is False
    assert orch_blocked.data["error_class"] == "AcceptanceCriteriaUnmet"


# ---------------------------------------------------------------------------
# P1.1, P1.2, P1.3, P1.5: Scenario matrix, profiles + floor, viewports, strict SHA
# ---------------------------------------------------------------------------


def test_p1_1_scenario_subset_p1_2_profiles_floor_p1_3_viewports_and_p1_5_strict_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools, plans, _bridges = _setup_r12_env(tmp_path, monkeypatch, sandbox="1")
    _install_faithful_runtime(monkeypatch)
    _install_fake_browser(monkeypatch, ok=True)
    assert REQUIRED_PURCHASE_FLOW_SCENARIOS == ALL_PURCHASE_FLOW_SCENARIOS

    plan_id, row = _open_thankyou_plan(tools, plans)
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    work_sha = str(row["work_sha256"])

    # P1.1: Single-scenario subset fails functional approval
    sub_pf = tools.execute(
        "wc_test_purchase_flow",
        {"site_id": "mock-shop", "plan_id": plan_id, "scenarios": ["paid_order"], "require_all_sections": True},
        actor="jonatan",
    )
    assert sub_pf.data["is_diagnostic_subset"] is True
    assert sub_pf.data["full_matrix_verified"] is False
    assert len(sub_pf.data["missing_required_scenarios"]) == 9

    # P1.3: Desktop-only and Mobile+Desktop-only fail full responsive coverage
    assert tools.execute("wc_runtime_render_confirmation", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["ok"] is True
    br_desk = tools.execute(
        "wp_browser_interact",
        {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["desktop"]},
        actor="jonatan",
    )
    assert br_desk.data["full_responsive_coverage"] is False
    assert br_desk.data["missing_viewport_classes"] == ["mobile", "tablet"]

    br_no_tab = tools.execute(
        "wp_browser_interact",
        {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "desktop"]},
        actor="jonatan",
    )
    assert br_no_tab.data["missing_viewport_classes"] == ["tablet"]
    cov_check = classify_viewport_coverage(br_no_tab.data)
    assert cov_check["covered_classes"] == ["mobile", "desktop"]
    assert cov_check["missing_classes"] == ["tablet"]
    assert tuple(REQUIRED_VIEWPORT_CLASSES) == ("mobile", "tablet", "desktop")

    # P1.2: Agent cannot strip mandatory profile criteria by passing a tiny list
    acc_attempt = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": plan_id, "criteria": ["static_checks_clean"]},
        actor="jonatan",
    )
    assert acc_attempt.data["profile"] == "thankyou_page"
    assert acc_attempt.data["ready_for_staging"] is False
    assert "purchase_flow_runtime_verified" in acc_attempt.data["enforced_floor_criteria"]
    assert "browser_responsive_verified" in acc_attempt.data["enforced_floor_criteria"]

    # P1.2: All 7 deterministic mission profiles resolve correctly
    assert resolve_verification_profile(workspace_files={"woocommerce/checkout/thankyou.php": _CLEAN_THANKYOU_PHP})["profile_id"] == "thankyou_page"
    assert resolve_verification_profile(workspace_files={"inc/p.php": "<?php // @azom-scope: single_product\nadd_filter('woocommerce_product_single_add_to_cart_text', 'f');"})["profile_id"] == "single_product"
    assert resolve_verification_profile(workspace_files={"woocommerce/checkout/form-checkout.php": "<?php echo 1;"})["profile_id"] == "checkout"
    assert resolve_verification_profile(workspace_files={"woocommerce/cart/cart.php": "<?php echo 1;"})["profile_id"] == "cart"
    assert resolve_verification_profile(workspace_files={}, page_draft={"title": "L", "slug": "l", "body_html": "<p>x</p>"})["profile_id"] == "landing_page"
    assert resolve_verification_profile(workspace_files={"functions.php": "<?php add_action('wp_head', 'x');"})["profile_id"] == "global_theme"
    assert resolve_verification_profile(workspace_files={"style.css": "body { color: #111; }"})["profile_id"] == "css_only"
    multi_p = resolve_verification_profile(
        workspace_files={
            "woocommerce/checkout/thankyou.php": _CLEAN_THANKYOU_PHP,
            "inc/p.php": "<?php // @azom-scope: single_product\nadd_filter('woocommerce_product_single_add_to_cart_text', 'f');",
        }
    )
    assert set(multi_p["detected_profiles"]) == {"thankyou_page", "single_product"}
    assert "product_runtime_verified" in multi_p["mandatory_criteria"]
    assert "purchase_flow_runtime_verified" in multi_p["mandatory_criteria"]

    # P1.5: Missing/empty work_sha256 on evidence or evaluate fails closed everywhere
    assert _read_artifact_json(ws_root, "artifacts/runtime_browser_audit.json", expected_work_sha=work_sha) is not None
    (ws_root / "artifacts" / "runtime_browser_audit.json").write_text(
        json.dumps({"ok": True, "browser_verified": True}),
        encoding="utf-8",
    )
    assert _read_artifact_json(ws_root, "artifacts/runtime_browser_audit.json", expected_work_sha=work_sha) is None

    bad_sha_eval = evaluate_acceptance_criteria(
        work_sha256="",
        workspace_files={"functions.php": _CLEAN_THANKYOU_PHP},
    )
    assert bad_sha_eval["ready_for_staging"] is False
    assert "invalid_or_missing_work_sha256" in bad_sha_eval["blocking_reasons"]

    missing_ev_sha = evaluate_acceptance_criteria(
        criteria=["static_checks_clean", "purchase_flow_runtime_verified"],
        work_sha256=work_sha,
        workspace_files={"functions.php": _CLEAN_THANKYOU_PHP},
        purchase_flow_result={"passed": True, "runtime_verified": True, "scenario_results": []},
    )
    assert missing_ev_sha["ready_for_staging"] is False
    assert "missing_evidence_sha256:purchase_flow" in missing_ev_sha["blocking_reasons"]


# ---------------------------------------------------------------------------
# P1.4: Registry flags, inspect_only mode, concurrency locks & serial drain
# ---------------------------------------------------------------------------


def test_p1_4_artifact_tools_non_parallel_inspect_only_locks_and_serial_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools, plans, _bridges = _setup_r12_env(tmp_path, monkeypatch, sandbox="1")
    _install_faithful_runtime(monkeypatch)
    _install_fake_browser(monkeypatch, ok=True)

    artifact_writers = {
        "wc_test_purchase_flow",
        "wc_runtime_render_confirmation",
        "wc_runtime_test_product",
        "wp_browser_interact",
        "wp_visual_regression",
        "wp_verify_change_scope",
        "wp_verify_acceptance_criteria",
    }
    for tname in artifact_writers:
        spec = TOOL_REGISTRY[tname]
        assert spec.read_only is False
        assert spec.parallel_safe is False
        assert tname not in READ_ONLY_TOOLS
        assert tname not in PARALLEL_SAFE_TOOLS

    plan_id, _row = _open_thankyou_plan(tools, plans)
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    acc_file = ws_root / "artifacts" / "acceptance_verification.json"
    assert not acc_file.exists()

    # mode="inspect_only" / persist=False must NOT write acceptance_verification.json
    insp = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": plan_id, "mode": "inspect_only", "persist": False},
        actor="jonatan",
    )
    assert insp.data["ok"] is True
    assert insp.data["persisted"] is False
    assert not acc_file.exists()

    # Concurrent verification calls serialize cleanly under plan_verify lock without corrupting evidence digests
    assert tools.execute("wc_runtime_render_confirmation", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["ok"] is True
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(
                tools.execute,
                "wc_test_purchase_flow",
                {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True},
                actor="jonatan",
            ),
            pool.submit(
                tools.execute,
                "wp_browser_interact",
                {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "tablet", "desktop"]},
                actor="jonatan",
            ),
            pool.submit(
                tools.execute,
                "wp_verify_change_scope",
                {"site_id": "mock-shop", "plan_id": plan_id},
                actor="jonatan",
            ),
            pool.submit(
                tools.execute,
                "wp_verify_acceptance_criteria",
                {"site_id": "mock-shop", "plan_id": plan_id},
                actor="jonatan",
            ),
        ]
        for f in futs:
            assert f.result().data["ok"] is True

    # Final serialized verify produces matching digests
    final_acc = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="jonatan",
    )
    assert final_acc.data["ready_for_staging"] is True
    digs, bundle = compute_evidence_digests(ws_root)
    assert final_acc.data["evidence_digests"] == digs
    assert final_acc.data["evidence_bundle_sha256"] == bundle

    # Mixed <tool_calls> batch with non-parallel verifiers executes ALL calls serially in run_bounded_file_tool_loop!
    mixed_batch = "<tool_calls>" + json.dumps(
        [
            {"name": "wp_runtime_inspect", "arguments": {"site_id": "mock-shop", "plan_id": plan_id}},
            {"name": "wc_test_purchase_flow", "arguments": {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}},
            {"name": "wp_verify_acceptance_criteria", "arguments": {"site_id": "mock-shop", "plan_id": plan_id}},
        ]
    ) + "</tool_calls>"
    executed_tools: list[str] = []
    loop_res = run_bounded_file_tool_loop(
        mixed_batch,
        [{"role": "user", "content": "Verifiera allt"}],
        complete=lambda _m: ("Alla tre verktyg körda sekventiellt.", 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:r12-serial",
        tools=tools,
        on_tool_executed=lambda n, _d: executed_tools.append(n),
    )
    assert loop_res.handled is True
    assert executed_tools == [
        "wp_runtime_inspect",
        "wc_test_purchase_flow",
        "wp_verify_acceptance_criteria",
    ]


# ---------------------------------------------------------------------------
# P2.1: Multi-viewport visual regression + diff_bbox + visual_regression_verified
# ---------------------------------------------------------------------------


def test_p2_1_multi_viewport_visual_regression_and_diff_bbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools, plans, _bridges = _setup_r12_env(tmp_path, monkeypatch, sandbox="1")
    plan_id, row = _open_thankyou_plan(tools, plans)
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    art_dir = ws_root / "artifacts"

    # Single pair with localized region diff computes diff_bbox
    b_single = _make_solid_png(art_dir / "before-single.png", 20, 20, (255, 255, 255))
    c_single = _make_solid_png(art_dir / "after-single.png", 20, 20, (255, 255, 255), rect=(5, 4, 10, 9, (255, 0, 0)))
    vr_single = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "baseline_screenshot": b_single.name,
            "candidate_screenshot": c_single.name,
            "max_diff_ratio": 0.01,
        },
        actor="jonatan",
    )
    assert vr_single.data["ok"] is False
    assert vr_single.data["diff_bbox"] == {
        "min_x": 5,
        "min_y": 4,
        "max_x": 9,
        "max_y": 8,
        "width": 5,
        "height": 5,
        "area_pct": 6.25,
    }
    assert vr_single.data["work_sha256"] == row["work_sha256"]

    # Multi-viewport passing batch across mobile_small, tablet, desktop
    for vp in ("mobile_small", "tablet", "desktop"):
        _make_solid_png(art_dir / f"before-{vp}.png", 16, 16, (240, 240, 240))
        _make_solid_png(art_dir / f"after-{vp}.png", 16, 16, (240, 240, 240))

    vr_multi = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "baseline_label": "before",
            "candidate_label": "after",
            "viewports": ["mobile_small", "tablet", "desktop"],
            "max_diff_ratio": 0.01,
        },
        actor="jonatan",
    )
    assert vr_multi.data["ok"] is True
    assert vr_multi.data["mode"] == "multi_viewport"
    assert vr_multi.data["status"] == "identical"
    assert "visual_regression_verified" in VERIFIABLE_ACCEPTANCE_CRITERIA

    acc_vis = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": plan_id, "criteria": ["visual_regression_verified"]},
        actor="jonatan",
    )
    vr_row = next(r for r in acc_vis.data["criteria_results"] if r["criterion"] == "visual_regression_verified")
    assert vr_row["status"] == "passed" and vr_row["ok"] is True


# ---------------------------------------------------------------------------
# P2.2: Telegram & Messenger test/review reports & summary inspection
# ---------------------------------------------------------------------------


def test_p2_2_telegram_reports_surface_profile_coverage_and_invalidation_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools, plans, _bridges = _setup_r12_env(tmp_path, monkeypatch, sandbox="1")
    _install_faithful_runtime(monkeypatch)
    _install_fake_browser(monkeypatch, ok=True)

    plan_id, row = _open_thankyou_plan(tools, plans)
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    art_dir = ws_root / "artifacts"

    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv.sqlite3"),
        proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"),
    )
    bot.handle(100, "/wp use mock-shop")

    # Tapping wpreview:stg_push BEFORE running acceptance fails closed with profile + blocking summary
    early_plan_rep = bot.handle(100, f"/wp plan {plan_id}")
    early_push = [b.payload for b in _extract_buttons(early_plan_rep) if b.payload and b.payload.startswith("wpreview:stg_push:")][0]
    blocked_stg = bot.handle_callback(100, early_push)
    assert "AcceptanceCriteriaUnmet" in blocked_stg.text
    assert "Verifieringsprofil: thankyou_page" in blocked_stg.text

    for vp in ("mobile_small", "tablet", "desktop"):
        _make_solid_png(art_dir / f"before-{vp}.png", 16, 16, (200, 200, 200))
        _make_solid_png(art_dir / f"after-{vp}.png", 16, 16, (200, 200, 200))

    assert tools.execute("wc_runtime_render_confirmation", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["ok"] is True
    assert tools.execute("wc_test_purchase_flow", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["ok"] is True
    assert tools.execute("wp_browser_interact", {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "tablet", "desktop"]}, actor="jonatan").data["ok"] is True
    assert tools.execute("wp_visual_regression", {"site_id": "mock-shop", "plan_id": plan_id, "baseline_label": "before", "candidate_label": "after", "viewports": ["mobile_small", "tablet", "desktop"]}, actor="jonatan").data["ok"] is True
    assert tools.execute("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan").data["ready_for_staging"] is True

    plan_rep = bot.handle(100, f"/wp plan {plan_id}")
    assert "Verifieringsprofil: thankyou_page" in plan_rep.text
    assert "Acceptans 8/8 (klar)" in plan_rep.text
    assert "10/10 scenarier (PHP-körd)" in plan_rep.text
    assert "mobile, tablet, desktop" in plan_rep.text
    assert "Visuell regression:" in plan_rep.text
    _assert_menu_limits(plan_rep.actions)

    # Deploy to staging and confirm verification report & /wp verify include rich summary
    stg_push = [b.payload for b in _extract_buttons(plan_rep) if b.payload and b.payload.startswith("wpreview:stg_push:")][0]
    stg_rep = bot.handle_callback(100, stg_push)
    assert "Verifieringsprofil: thankyou_page" in stg_rep.text
    assert "10/10 scenarier" in stg_rep.text
    _assert_menu_limits(stg_rep.actions)

    ver_rep = bot.handle(300, f"/wp verify {plan_id}")
    assert "Verifieringsprofil: thankyou_page" in ver_rep.text

    # Invalidate by running desktop-only browser check -> /wp plan surfaces incomplete coverage + invalidation warning!
    _ = tools.execute(
        "wp_browser_interact",
        {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["desktop"]},
        actor="jonatan",
    )
    snap = VerificationPolicyService.inspect_workspace_summary(ws_root, work_sha256=str(row["work_sha256"]))
    assert snap["acceptance_invalidated"] is True
    assert snap["browser_audit"]["missing_classes"] == ["mobile", "tablet"]
    plan_warn = bot.handle(100, f"/wp plan {plan_id}")
    assert "ogiltigförklarad" in plan_warn.text
    assert "ofullständig" in plan_warn.text
