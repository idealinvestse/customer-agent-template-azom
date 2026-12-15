"""Regression tests covering the 2026-12-14 azom.dk Telegram incident root causes & P0/P1 fixes."""

from __future__ import annotations

import base64
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from ecom_ops.bot import chat_agent, handlers_callbacks  # noqa: E402
from ecom_ops.bot.quick_replies import (  # noqa: E402
    MAX_BLOCKER_QUICK_REPLIES,
    MAX_LABEL_CHARS,
    MAX_QUICK_REPLIES,
    build_fallback_quick_replies,
)
from ecom_ops.bot.reply import quick_reply_actions  # noqa: E402
from ecom_ops.bot.wp_session import build_pending_wp_task  # noqa: E402
from ecom_ops.integrations.wp.woo_runtime import (  # noqa: E402
    execute_woo_php_runtime,
    resolve_php_binary,
)
from ecom_ops.model_router import circuit_breaker  # noqa: E402
from ecom_ops.model_router.base import (  # noqa: E402
    ModelRequest,
    ModelResult,
    validate_image_bytes,
)
from ecom_ops.model_router.errors import ModelConfigError  # noqa: E402
from ecom_ops.model_router.router import ModelRouter  # noqa: E402
from ecom_ops.telemetry import Telemetry  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.mission_contract import (  # noqa: E402
    implied_profiles_and_criteria,
    merge_mission_update,
    propose_mission_contract,
)
from ecom_ops.wp_ops.mission_planner import (  # noqa: E402
    MAX_TOTAL_MISSION_REPAIRS,
    MissionStepPlanner,
    semantic_tree_hash,
)
from ecom_ops.wp_ops.review import capabilities, check_executor  # noqa: E402
from ecom_ops.wp_ops.review.checks import run_job as _orig_run_job  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review_workspace import VerifiedTheme  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.tools.arg_normalizer import normalize_tool_arguments  # noqa: E402
from ecom_ops.wp_ops.tools.loop_controller import WpLoopController  # noqa: E402
from ecom_ops.wp_ops.tools.loop_state import _compact_oversized_payload  # noqa: E402
from ecom_ops.wp_ops.tools.loops import (  # noqa: E402
    LoopBudget,
    _execute_file_tool_step,
    _file_loop_policy,
    _PhaseCompleter,
)
from ecom_ops.wp_ops.tools.progress import format_file_results_sv  # noqa: E402
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY  # noqa: E402
from ecom_ops.wp_ops.tools.types import ToolOutput  # noqa: E402
from ecom_ops.wp_ops.verification_policy import VerificationPolicyService  # noqa: E402
from ecom_ops.wp_ops.woo_dev_engine import (  # noqa: E402
    run_cart_flow_sandbox,
    run_checkout_flow_sandbox,
    run_product_interactions_sandbox,
)

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8n8AAAAASUVORK5CYII="
)

_CLEAN_THANKYOU_PHP = """<?php
if ( ! defined( 'ABSPATH' ) ) {
    exit;
}
function azom_dk_thankyou_cb( $order_id ) {
    if ( ! function_exists( 'wc_get_order' ) || ! function_exists( 'wc_price' ) || ! class_exists( 'WC_Order' ) ) {
        return;
    }
    $order = wc_get_order( absint( $order_id ) );
    if ( ! $order instanceof WC_Order ) {
        return;
    }
    echo '<style>@media (max-width: 768px) { .azom-ty { display: grid; } }</style>';
    echo '<section class="azom-ty">';
    foreach ( $order->get_items() as $item ) {
        echo '<li>' . esc_html( $item->get_name() ) . '</li>';
    }
    echo '</section>';
}
add_action( 'woocommerce_thankyou', 'azom_dk_thankyou_cb', 20, 1 );
"""

_CLEAN_STYLE_CSS = """/* Theme Name: Azom DK Child
Version: 1.0.0
*/
@media (max-width: 768px) { .azom-ty { display: grid; } }
"""


def _criterion(eval_res: dict[str, Any], criterion_id: str) -> dict[str, Any]:
    for row in eval_res.get("criteria_results") or ():
        if isinstance(row, dict) and row.get("criterion") == criterion_id:
            return row
    raise AssertionError(f"Missing criterion {criterion_id!r} in {eval_res.get('criteria_results')!r}")


def _seed_mock_shop_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, WpOpsService, str]:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    reg_file = reg_dir / "wp_sites.yaml"
    common = [
        "    woocommerce: true",
        "    canary_paths:",
        "      - /",
        "    maintenance_window: 'not agreed'",
        "    business_owner: Azom",
        "    hosting_provider: hetzner",
        "    alert_owner: oscar",
        "    alert_confirmations: 2",
        "    check_interval_seconds: 300",
        "    timeout_seconds: 10",
        "    dedupe_window_seconds: 30",
        "    capabilities:",
        "      hosting_api: unknown",
        "      wp_cli: unknown",
        "      staging: available",
        "      backup: available",
        "      restore: unknown",
        "      uptime: available",
        "      security_scanner: available",
    ]
    reg_file.write_text(
        "\n".join(
            [
                "sites:",
                "  - id: mock-shop",
                "    display_name: Mock Shop DK",
                "    environment: production",
                "    market: dk",
                "    canonical_url: https://mock-shop.invalid",
                "    critical_urls:",
                "      - https://mock-shop.invalid/",
                "    staging_site_id: mock-staging",
                "    files_root: /var/www/mock-shop",
                "    secret_ref: WP_SECRET_MOCK_SHOP",
                *common,
                "  - id: mock-staging",
                "    display_name: Mock Staging DK",
                "    environment: staging",
                "    market: dk",
                "    canonical_url: https://staging.mock-shop.invalid",
                "    critical_urls:",
                "      - https://staging.mock-shop.invalid/",
                "    production_site_id: mock-shop",
                "    files_root: /var/www/mock-staging",
                "    secret_ref: WP_SECRET_MOCK_STAGING",
                *common,
            ]
        ),
        encoding="utf-8",
    )
    theme_dir = data_dir / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-dk-child"
    theme_dir.mkdir(parents=True, exist_ok=True)
    (theme_dir / "style.css").write_text(_CLEAN_STYLE_CSS, encoding="utf-8")
    (theme_dir / "functions.php").write_text(_CLEAN_THANKYOU_PHP, encoding="utf-8")
    parent_dir = data_dir / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "store"
    parent_dir.mkdir(parents=True, exist_ok=True)
    (parent_dir / "style.css").write_text("/* Theme Name: Store */\n", encoding="utf-8")

    svc = WpOpsService(registry_path=reg_file, data_dir=data_dir)
    plans = ReviewPlans(data_dir=data_dir, registry_path=reg_file)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-dk-child",
        actor="oscar",
        summary="DK thankyou",
        verified_theme=VerifiedTheme("azom-dk-child", "store"),
    )
    assert opened.ok is True, opened
    plan_id = str(opened.data["plan_id"])
    return reg_file, data_dir, svc, plan_id


# ---------------------------------------------------------------------------
# 1. DK multi-turn MissionContract & VerificationPolicyService enforcement
# ---------------------------------------------------------------------------


def test_dk_multiturn_contract_merges_and_enforces_pricing_and_images() -> None:
    initial = propose_mission_contract(
        "Designa en ny dansk thankyou-sida för azom.dk",
        site_id="mock-shop",
        plan_id="wr-aaaaaaaaaaaa",
    )
    assert initial["locale"] == "da_DK"
    assert initial["store_currency"] == "DKK"

    updated = merge_mission_update(
        initial,
        "Jag vill se priser och totalsumma samt bilder på produkterna.",
        actor="oscar",
        channel="telegram",
        site_id="mock-shop",
    )
    req_ids = [r["requirement_id"] for r in updated["requirements"]]
    assert updated["contract_revision"] > initial["contract_revision"]
    assert "order_items_and_quantities" in req_ids
    assert "order_status_error_isolation" in req_ids
    assert "order_prices_and_totals" in req_ids
    assert "product_images_displayed" in req_ids

    _profiles, criteria, _manual = implied_profiles_and_criteria(updated)
    assert "order_pricing_and_totals_verified" in criteria
    assert "order_product_images_verified" in criteria

    ws_files = {"style.css": _CLEAN_STYLE_CSS, "functions.php": _CLEAN_THANKYOU_PHP}
    work_sha = "a" * 64
    policy = VerificationPolicyService()

    failing = policy.evaluate(
        work_sha256=work_sha,
        workspace_files=ws_files,
        mission_contract=updated,
        confirmation_render_result={
            "ok": True,
            "passed": True,
            "runtime_executed": True,
            "runtime_verified": True,
            "work_sha256": work_sha,
            "pricing_verified": False,
            "images_verified": False,
            "image_issues": ["product_images_not_rendered"],
            "totals_consistent": True,
            "sections_present": {
                "purchased_items": True,
                "estimated_delivery": True,
                "installation_guides": True,
                "accessories_upsells": True,
                "support_cta": True,
            },
        },
    )
    assert failing["all_met"] is False
    assert _criterion(failing, "order_pricing_and_totals_verified")["ok"] is False
    assert _criterion(failing, "order_product_images_verified")["ok"] is False

    passing = policy.evaluate(
        work_sha256=work_sha,
        workspace_files=ws_files,
        mission_contract=updated,
        purchase_flow_result={
            "ok": True,
            "passed": True,
            "runtime_executed": True,
            "runtime_verified": True,
            "work_sha256": work_sha,
            "currency": "DKK",
            "scenario_results": [
                {
                    "scenario": sc,
                    "passed": True,
                    "runtime_executed": True,
                    "pricing_verified": True,
                    "currency": "DKK",
                    "pricing_evidence": {"scoped": True},
                }
                for sc in ("paid_order", "multi_item_order", "coupon_and_shipping")
            ],
        },
        confirmation_render_result={
            "ok": True,
            "passed": True,
            "runtime_executed": True,
            "runtime_verified": True,
            "work_sha256": work_sha,
            "pricing_verified": True,
            "images_verified": True,
            "image_issues": [],
            "totals_consistent": True,
            "currency": "DKK",
            "sections_present": {
                "purchased_items": True,
                "estimated_delivery": True,
                "installation_guides": True,
                "accessories_upsells": True,
                "support_cta": True,
            },
        },
    )
    assert _criterion(passing, "order_pricing_and_totals_verified")["ok"] is True
    assert _criterion(passing, "order_product_images_verified")["ok"] is True


# ---------------------------------------------------------------------------
# 2. Capability preflight, no host-path leak & targeted check reuse
# ---------------------------------------------------------------------------


def test_capability_preflight_no_host_path_leak_and_targeted_check_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reg_file, data_dir, svc, plan_id = _seed_mock_shop_env(tmp_path, monkeypatch)
    empty_rt = tmp_path / "empty_runtime"
    empty_rt.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AZOM_WP_RUNTIME_DIR", str(empty_rt))
    monkeypatch.setattr(check_executor, "sandbox_enabled", lambda: False)

    wpcs_state = {"available": False}

    def _fake_wpcs_runtime(*, runtime_dir: Path | None = None) -> dict[str, Any]:
        if wpcs_state["available"]:
            return {
                "available": True,
                "source": "mock_wpcs",
                "phpcs_version": "3.11.0",
                "wpcs_version": "3.1.0",
                "standard": "WordPress",
                "reason": "",
            }
        return {
            "available": False,
            "source": "none",
            "phpcs_version": "",
            "wpcs_version": "",
            "standard": "WordPress",
            "reason": "isolated_phpcs_runtime_unavailable",
        }

    monkeypatch.setattr(capabilities, "resolve_wpcs_runtime", _fake_wpcs_runtime)

    cap = capabilities.probe_host_capabilities(runtime_dir=empty_rt)
    assert cap["capabilities"]["wpcs_php"]["available"] is False
    assert any(
        isinstance(m, dict) and m.get("job") == "wpcs_php"
        for m in cap["missing_capabilities"]
    )
    assert len(str(cap["environment_fingerprint"])) == 64

    php_bin = resolve_php_binary()
    if php_bin:
        monkeypatch.setenv("AZOM_WP_RUNTIME_DIR", str(Path(php_bin).parent.parent))
        monkeypatch.setattr(capabilities, "resolve_php_binary", lambda **_kw: php_bin)
        monkeypatch.setattr("ecom_ops.integrations.wp.php_lint.resolve_php_binary", lambda **_kw: php_bin)

    plans_obj = ReviewPlans(data_dir=data_dir, registry_path=reg_file)
    created_php = plans_obj.create_file(
        "mock-shop",
        plan_id,
        "inc/thankyou.php",
        _CLEAN_THANKYOU_PHP,
        actor="oscar",
    )
    assert created_php.ok is True

    tools = WpAgentTools(svc)
    first_out = tools.execute(
        "wp_workspace_run_checks",
        {"plan_id": plan_id},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    encoded = json.dumps(first_out.data, ensure_ascii=False)
    assert "artifact_dir" not in first_out.data
    assert str(tmp_path) not in encoded
    wpcs_rows = [r for r in first_out.data.get("checks") or () if r.get("job") == "wpcs_php"]
    assert wpcs_rows and wpcs_rows[0]["status"] == "unavailable"
    assert wpcs_rows[0]["reason"] == "isolated_phpcs_runtime_unavailable"

    # Flip WPCS capability availability so environment_fingerprint changes while work_sha256 stays identical.
    wpcs_state["available"] = True
    called_jobs: list[str] = []

    def _spy_run_job(
        job: str,
        kind: str,
        files: list[tuple[str, str]],
        risk: str,
        *,
        artifact_dir: Path | None = None,
        runtime_dir: Path | None = None,
    ) -> dict:
        called_jobs.append(job)
        if job == "wpcs_php":
            return {"job": "wpcs_php", "status": "passed", "summary": "WPCS ok", "findings": []}
        return _orig_run_job(job, kind, files, risk, artifact_dir=artifact_dir)

    monkeypatch.setattr(check_executor, "run_job", _spy_run_job)
    rerun = check_executor.execute_checks(plans_obj, "mock-shop", plan_id, actor="oscar", force=False)
    assert rerun.ok is True
    if php_bin:
        assert "php_lint" in (rerun.data.get("reused_jobs") or ())
        assert "php_lint" not in called_jobs
    assert "woo_static" in (rerun.data.get("reused_jobs") or ())
    assert "wpcs_php" in (rerun.data.get("rerun_jobs") or ())
    assert "woo_static" not in called_jobs
    assert "wpcs_php" in called_jobs


# ---------------------------------------------------------------------------
# 3. Cause-based self-healing, cosmetic guard & sandbox auto-rollback
# ---------------------------------------------------------------------------


def test_cause_grouped_self_healing_cosmetic_guard_and_sandbox_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws_root = tmp_path / "planner_ws"
    (ws_root / "work").mkdir(parents=True, exist_ok=True)
    (ws_root / "base").mkdir(parents=True, exist_ok=True)
    (ws_root / "artifacts").mkdir(parents=True, exist_ok=True)
    (ws_root / "work" / "functions.php").write_text("<?php\nfunction azom_demo() { return 1; }\n", encoding="utf-8")
    sem_1 = semantic_tree_hash(ws_root)

    # Whitespace + comment only edit preserves semantic_tree_hash.
    (ws_root / "work" / "functions.php").write_text(
        "<?php\n// cosmetic comment\nfunction azom_demo()   {\n    return 1;\n}\n",
        encoding="utf-8",
    )
    sem_2 = semantic_tree_hash(ws_root)
    assert sem_1 == sem_2

    # Meaningful code change changes semantic_tree_hash.
    (ws_root / "work" / "functions.php").write_text("<?php\nfunction azom_demo() { return 2; }\n", encoding="utf-8")
    sem_3 = semantic_tree_hash(ws_root)
    assert sem_3 != sem_1

    contract = propose_mission_contract("Skapa dansk tacksida", site_id="mock-shop", plan_id="wr-bbbbbbbbbbbb")
    planner = MissionStepPlanner.load_or_build(
        ws_root,
        plan_id="wr-bbbbbbbbbbbb",
        site_id="mock-shop",
        mission_contract=contract,
        work_sha256="a" * 64,
    )
    r1 = planner.record_tool_outcome(
        "wc_runtime_render_confirmation",
        {},
        {"ok": True, "passed": False, "issues": ["missing_template"]},
        work_sha256="a" * 64,
    )
    r2 = planner.record_tool_outcome(
        "wc_runtime_render_confirmation",
        {},
        {"ok": True, "passed": False, "issues": ["php_runtime_error"]},
        work_sha256="b" * 64,
    )
    assert r1["failure_signature"] != r2["failure_signature"]
    assert r1["repair_attempts"] == 1
    assert r2["repair_attempts"] == 1
    assert r2["repair_cap_reached"] is False
    assert r2["total_repairs"] == 2

    # Distinct failures up to MAX_TOTAL_MISSION_REPAIRS (6) hit the overall mission repair cap cleanly.
    for idx, issue in enumerate(["totals_mismatch", "image_missing", "ownership_leak", "static_check_failed"]):
        last = planner.record_tool_outcome(
            "wc_runtime_render_confirmation",
            {},
            {"ok": True, "passed": False, "issues": [issue]},
            work_sha256=f"{idx + 1}" * 64,
        )
    assert last["total_repairs"] == MAX_TOTAL_MISSION_REPAIRS == 6
    assert (
        planner.next_guidance(
            actor="oscar",
            site_id="mock-shop",
            phase="build",
            remaining_calls=5,
        )["blocked"]
        is True
    )

    # Sandbox edit snapshot & CAS-pinned rollback
    reg_file, data_dir, _svc, plan_id = _seed_mock_shop_env(tmp_path / "rb", monkeypatch)
    plans_obj = ReviewPlans(data_dir=data_dir, registry_path=reg_file)
    created = plans_obj.create_file("mock-shop", plan_id, "inc/helper.php", "<?php\nreturn 1;\n", actor="agent")
    assert created.ok is True
    patched = plans_obj.patch_file(
        "mock-shop", plan_id, "inc/helper.php", "return 1;", "return 2;", actor="agent"
    )
    assert patched.ok is True
    work_sha = str(plans_obj.workspace_status("mock-shop", plan_id, actor="agent").data["work_sha256"])

    stale_res = plans_obj.rollback_last_sandbox_edit(
        "mock-shop", plan_id, expected_work_sha256="0" * 64, actor="agent"
    )
    assert stale_res.ok is False
    assert stale_res.data["error_class"] == "RevisionStale"

    rolled = plans_obj.rollback_last_sandbox_edit("mock-shop", plan_id, expected_work_sha256=work_sha, actor="agent")
    assert rolled.ok is True
    after_read = plans_obj.workspace_read_file("mock-shop", plan_id, "inc/helper.php", actor="agent")
    assert after_read.ok is True
    assert "return 1;" in after_read.data["content"]
    assert "return 2;" not in after_read.data["content"]
    disk_file = data_dir / "wp_workspaces" / "mock-shop" / plan_id / "work" / "inc" / "helper.php"
    assert disk_file.read_text(encoding="utf-8") == "<?php\nreturn 1;\n"


# ---------------------------------------------------------------------------
# 4. invalid_image validation, ModelRouter short-circuit & text-mode recovery
# ---------------------------------------------------------------------------


def test_invalid_image_validation_router_short_circuit_and_phase_completer_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        validate_image_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    assert validate_image_bytes(_TINY_PNG) == ("image/png", ".png")

    class _InvalidImgRoute:
        provider = "openai"
        route_id = "chatgpt_oauth"

        def is_configured(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"route_id": self.route_id}

        def complete(self, request: ModelRequest, *, telemetry: Telemetry | None = None) -> ModelResult:
            raise ModelConfigError("Invalid image payload", code="invalid_image")

    class _SecondaryRoute:
        provider = "openrouter"
        route_id = "openrouter"

        def __init__(self) -> None:
            self.calls = 0

        def is_configured(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"route_id": self.route_id}

        def complete(self, request: ModelRequest, *, telemetry: Telemetry | None = None) -> ModelResult:
            self.calls += 1
            return ModelResult(content="should not run", provider=self.provider, route_id=self.route_id, model="m")

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "router_data"))
    monkeypatch.setenv("AZOM_MODEL_ROUTE_ORDER", "chatgpt_oauth,openrouter")
    circuit_breaker.reset_breaker()
    router = ModelRouter()
    primary = _InvalidImgRoute()
    secondary = _SecondaryRoute()
    router.chatgpt = primary  # type: ignore[assignment]
    router.openrouter = secondary  # type: ignore[assignment]

    with pytest.raises(ModelConfigError) as exc_info:
        router.complete(
            ModelRequest(messages=[{"role": "user", "content": "hej"}]),
            telemetry=Telemetry(path=tmp_path / "tel.jsonl"),
        )
    assert exc_info.value.code == "invalid_image"
    assert secondary.calls == 0
    assert circuit_breaker.status_snapshot() == {}

    seen_calls: list[list[dict[str, Any]]] = []
    visual_opened: list[bool] = []

    def _completer(msgs: list[dict[str, Any]]) -> tuple[str, float]:
        seen_calls.append(msgs)
        has_img = any(
            isinstance(m.get("images"), list)
            or (
                isinstance(m.get("content"), list)
                and any(isinstance(b, dict) and b.get("type") == "image_url" for b in m["content"])
            )
            for m in msgs
        )
        if has_img:
            raise ModelConfigError("Corrupt PNG", code="invalid_image")
        return "text-mode recovered", 0.0

    completer = _PhaseCompleter(
        complete=_completer,
        complete_deep=None,
        on_phase_change=None,
        on_visual_check_open=lambda: visual_opened.append(True),
    )
    tiny_b64 = base64.b64encode(_TINY_PNG).decode("ascii")
    tiny_url = f"data:image/png;base64,{tiny_b64}"
    wrapped = completer.select_safe("wp_preview_page", calls=1)
    reply_txt, cost = wrapped(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Granska"},
                    {"type": "image_url", "image_url": {"url": tiny_url}},
                ],
                "images": [tiny_url],
            }
        ]
    )
    assert (reply_txt, cost) == ("text-mode recovered", 0.0)
    assert len(visual_opened) >= 1 and all(visual_opened)
    assert len(seen_calls) == 2
    assert "images" not in seen_calls[1][0]
    assert all(
        not (isinstance(b, dict) and b.get("type") == "image_url")
        for b in seen_calls[1][0]["content"]
    )


# ---------------------------------------------------------------------------
# 5. Arg normalizer, single-plan auto-bind, diagnostic compaction & timeouts
# ---------------------------------------------------------------------------


def test_arg_normalizer_autobind_diagnostic_compaction_and_timeout_reconciliation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _reg_file, _data_dir, svc, plan_id = _seed_mock_shop_env(tmp_path, monkeypatch)

    norm = normalize_tool_arguments(
        "wp_workspace_hook_extension",
        {
            "slug": "azom-ty",
            "priority": "20",
            "code": "<?php\necho 'keep   spaces';\n",
        },
        schema=TOOL_REGISTRY["wp_workspace_hook_extension"].schema,
    )
    assert norm["module_slug"] == "azom-ty"
    assert norm["hook_priority"] == 20
    assert norm["custom_php"] == "<?php\necho 'keep   spaces';\n"

    tools = WpAgentTools(svc)
    read_out = tools.execute(
        "wp_workspace_read_file",
        {"path": "style.css"},
        actor="oscar",
        sticky_site_id="mock-shop",
        bound_plan_id=plan_id,
    )
    assert read_out.data["ok"] is True
    assert read_out.data["auto_bound_plan_id"] == plan_id

    big_err = {
        "ok": False,
        "error_class": "RuntimeError",
        "verdict": {"failure_class": "php_runtime_error", "check_passed": False},
        "php_errors": [{"message": "Call to undefined method WC_Order::missing()"}],
        "failed_scenarios": ["paid_order"],
        "missing_capabilities": ["wpcs_php"],
        "rendered_html": "<div>" + ("x" * 9000) + "</div>",
        "extra_trace": ["step"] * 400,
    }
    compacted_res = _compact_oversized_payload(big_err, 1800)
    assert compacted_res is not None
    compacted, _encoded, size_b = compacted_res
    assert size_b <= 1800
    assert compacted["verdict"]["failure_class"] == "php_runtime_error"
    assert compacted["php_errors"] == [{"message": "Call to undefined method WC_Order::missing()"}]
    assert compacted["failed_scenarios"] == ["paid_order"]
    assert compacted["missing_capabilities"] == ["wpcs_php"]

    # Read-only timeout retries once; mutating write NEVER blindly replays on timeout.
    import ecom_ops.wp_ops.tools.loops as loops_mod

    ro_calls = 0

    def _ro_timeout_then_ok(fn: Any, *, timeout_s: float | None, site_id: str | None, tool_name: str) -> tuple[ToolOutput, bool]:
        nonlocal ro_calls
        ro_calls += 1
        if ro_calls == 1:
            return ToolOutput({"ok": False, "error_class": "ToolTimeout"}, site_id=site_id), True
        return ToolOutput({"ok": True, "content": "ok"}, site_id=site_id), False

    monkeypatch.setattr(loops_mod, "_execute_with_timeout", _ro_timeout_then_ok)
    ro_reconciled: list[str] = []
    ro_out, _ = _execute_file_tool_step(
        loop_tools=tools,
        name="wp_workspace_read_file",
        arguments={"plan_id": plan_id, "path": "style.css"},
        actor="oscar",
        safe_site="mock-shop",
        channel="telegram",
        conversation_id="telegram:1",
        read_cache={},
        budget=LoopBudget(policy=_file_loop_policy()),
        using_preview_bonus=False,
        timeout_s=5.0,
        reconcile_timeout_fn=lambda n, _a: ro_reconciled.append(n),
    )
    assert ro_calls == 2
    assert ro_out.data["ok"] is True
    assert ro_reconciled == []

    wr_calls = 0

    def _write_always_timeout(fn: Any, *, timeout_s: float | None, site_id: str | None, tool_name: str) -> tuple[ToolOutput, bool]:
        nonlocal wr_calls
        wr_calls += 1
        return ToolOutput({"ok": False, "error_class": "ToolTimeout"}, site_id=site_id), True

    monkeypatch.setattr(loops_mod, "_execute_with_timeout", _write_always_timeout)
    wr_reconciled: list[str] = []
    wr_timed_out: list[bool] = []
    wr_out, _ = _execute_file_tool_step(
        loop_tools=tools,
        name="wp_workspace_patch_file",
        arguments={"plan_id": plan_id, "relative_path": "style.css", "old_text": "1", "new_text": "2"},
        actor="oscar",
        safe_site="mock-shop",
        channel="telegram",
        conversation_id="telegram:1",
        read_cache={},
        budget=LoopBudget(policy=_file_loop_policy()),
        using_preview_bonus=False,
        timeout_s=5.0,
        timed_out_out=wr_timed_out,
        reconcile_timeout_fn=lambda n, _a: wr_reconciled.append(n),
    )
    assert wr_calls == 1
    assert wr_timed_out == [True]
    assert wr_reconciled == ["wp_workspace_patch_file"]
    assert "blint igen" in str(wr_out.data.get("hint") or "").lower()


# ---------------------------------------------------------------------------
# 6. Honest Telegram blocker UX & idempotent Fortsätt short-circuit
# ---------------------------------------------------------------------------


def test_honest_telegram_blocker_ux_quick_replies_and_idempotent_continue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "bot_data"))

    # No confirmed mutation -> never claim "utkast uppdaterat".
    res_sv = format_file_results_sv(
        [{"plan_id": "wr-111111111111", "ok": False, "status": "checks_incomplete", "error_class": "CapabilitiesMissing"}],
        "tool_error",
    )
    assert "utkast uppdaterat" not in res_sv.lower()

    # Blocked WpLoopController.partial omits pointless "svara «fortsätt»".
    ctrl = WpLoopController(None, 2)
    partial_msg = ctrl.partial(
        "tool_error",
        blocker_decision={
            "blocked": True,
            "reason_sv": "WPCS saknas i miljön.",
            "next_step_sv": "Kolla miljön igen efter aktivering.",
        },
    )
    assert "svara «fortsätt»" not in partial_msg.lower()
    assert "WPCS saknas" in partial_msg

    # 3-button blocker_recovery quick replies vs legacy 2-button fallback.
    blocker_qr = build_fallback_quick_replies(
        text="Blockerad på miljökontroll",
        actor_can_wp_operate=True,
        pending_wp_task={"site_id": "mock-shop", "plan_id": "wr-111111111111", "stop_reason": "blocked"},
        blocker_decision={"blocked": True, "summary_sv": "Miljön saknar WPCS", "failure_class": "environment_missing"},
    )
    assert blocker_qr is not None
    assert blocker_qr.source == "blocker_recovery"
    assert len(blocker_qr.options) == MAX_BLOCKER_QUICK_REPLIES == 3
    assert all(len(o.label) <= MAX_LABEL_CHARS for o in blocker_qr.options)
    assert [o.label for o in blocker_qr.options] == [
        "🎨 Visa design",
        "🔧 Teknisk diagnos",
        "🔄 Kolla miljön igen",
    ]
    markup = quick_reply_actions("qr-abcdef012345", blocker_qr)
    cbs = [btn.payload for row in markup.rows for btn in row]
    assert cbs == ["qr:qr-abcdef012345:1", "qr:qr-abcdef012345:2", "qr:qr-abcdef012345:3"]
    assert all(handlers_callbacks._QUICK_REPLY_CB_RE.fullmatch(cb) for cb in cbs)

    legacy_qr = build_fallback_quick_replies(
        text="Miljökontroll ej tillgänglig",
        actor_can_wp_operate=True,
        pending_wp_task={"site_id": "mock-shop", "plan_id": "wr-111111111111", "stop_reason": "host_check_unavailable"},
        blocker_decision=None,
    )
    assert legacy_qr is not None
    assert legacy_qr.source == "fallback_pending_wp_task_blocked"
    assert len(legacy_qr.options) <= MAX_QUICK_REPLIES

    # Pure "fortsätt" against persisted blocked task short-circuits with 0 LLM calls.
    llm_calls = 0

    class _CountingRouter:
        def any_configured(self) -> bool:
            return True

        def has_route_outside_openrouter_budget(self) -> bool:
            return True

        def preferred_route_id(self, profile: str = "chat") -> str:
            return "mock"

        def complete(self, *_a: Any, **_kw: Any) -> ModelResult:
            nonlocal llm_calls
            llm_calls += 1
            return ModelResult(content="LLM should not run", provider="mock", route_id="mock", model="m")

        def complete_profile(self, *_a: Any, **_kw: Any) -> ModelResult:
            nonlocal llm_calls
            llm_calls += 1
            return ModelResult(content="LLM should not run", provider="mock", route_id="mock", model="m")

    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _CountingRouter())
    monkeypatch.setattr(
        chat_agent,
        "chat_completion",
        lambda *_a, **_kw: _CountingRouter().complete(),
    )
    cur_fp = capabilities.probe_host_capabilities()["environment_fingerprint"]
    blocked_task = build_pending_wp_task(
        site_id="mock-shop",
        plan_id="wr-111111111111",
        stop_reason="host_check_unavailable",
        non_retryable_blocker="environment_missing",
        blocker_decision={
            "blocked": True,
            "blocker_kind": "environment_missing",
            "reason_code": "host_check_unavailable",
            "reason_sv": "Miljön saknar WPCS.",
            "next_step_sv": "Kolla miljön igen.",
            "environment_fingerprint": cur_fp,
        },
    )
    wp_ops_ctx = {
        "site_id": "mock-shop",
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:42",
        "updated_at": datetime.now(UTC).isoformat(),
        "pending_wp_task": blocked_task,
    }
    result = chat_agent.run_chat(
        "fortsätt",
        session={"wp_ops_context": wp_ops_ctx},
        site="mock-shop",
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:42",
    )
    assert llm_calls == 0
    assert result.quick_replies is not None
    assert result.quick_replies.source == "blocker_recovery"
    assert "{'job'" not in result.text
    assert "WPCS" in result.text or "diagnos" in result.text.lower()


# ---------------------------------------------------------------------------
# 7. Generalized Woo surfaces & criteria_results list[dict] regression
# ---------------------------------------------------------------------------


def test_generalized_woo_surfaces_and_criteria_results_list_dict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    # Content page contract recognition
    page_contract = propose_mission_contract(
        "Skapa en ny landningssida med kampanjerbjudande",
        site_id="mock-shop",
        plan_id="wr-cccccccccccc",
    )
    assert page_contract["target_type"] == "content_page"
    assert any(r["requirement_id"] == "content_page_draft_verified" for r in page_contract["requirements"])

    # Real PHP surface tests when PHP CLI is installed
    if resolve_php_binary() is not None:
        cart_broken = run_cart_flow_sandbox(
            {"style.css": _CLEAN_STYLE_CSS, "functions.php": "<?php\n// clean\n"},
            break_quantity_recalc=True,
            runtime_executor=execute_woo_php_runtime,
        )
        assert cart_broken["passed"] is False

        cart_ok = run_cart_flow_sandbox(
            {"style.css": _CLEAN_STYLE_CSS, "functions.php": "<?php\n// clean\n"},
            break_quantity_recalc=False,
            runtime_executor=execute_woo_php_runtime,
        )
        assert cart_ok["passed"] is True

        prod_ok = run_product_interactions_sandbox(
            {"style.css": _CLEAN_STYLE_CSS, "functions.php": "<?php\n// clean\n"},
            target_product={"id": 501, "name": "CarPlay Pro", "sku": "CP-PRO", "price": "1290"},
            expected_sku="CP-PRO",
            runtime_executor=execute_woo_php_runtime,
        )
        assert prod_ok["runtime_executed"] is True

        chk_fail = run_checkout_flow_sandbox(
            {"style.css": _CLEAN_STYLE_CSS, "functions.php": "<?php\n// missing hook\n"},
            required_validation_callback="azom_validate_missing_cb",
            runtime_executor=execute_woo_php_runtime,
        )
        assert chk_fail["passed"] is False

    # criteria_results must be list[dict] and integrate cleanly with MissionStepPlanner without .items() AttributeError.
    ws_files = {"style.css": _CLEAN_STYLE_CSS, "functions.php": _CLEAN_THANKYOU_PHP}
    work_sha = "a" * 64
    eval_res = VerificationPolicyService().evaluate(
        work_sha256=work_sha,
        workspace_files=ws_files,
    )
    assert isinstance(eval_res["criteria_results"], list)
    assert all(isinstance(r, dict) for r in eval_res["criteria_results"])

    ws_root = tmp_path / "crit_ws"
    (ws_root / "work").mkdir(parents=True, exist_ok=True)
    planner = MissionStepPlanner.load_or_build(
        ws_root,
        plan_id="wr-dddddddddddd",
        site_id="mock-shop",
        policy_eval=eval_res,
        work_sha256=work_sha,
    )
    planner.reconcile(work_sha256=work_sha, policy_eval=eval_res)
