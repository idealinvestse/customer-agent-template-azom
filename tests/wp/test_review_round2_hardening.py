"""Round-2 review regressions: fail-closed verification, Telegram honesty, self-healing.

Covers the 9 findings from the 2026-12-14 code review of the Telegram
azom.dk incident fixes. Every test is a negative test: it must fail on the
old code that produced false-green approvals.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from ecom_ops.bot import chat_agent  # noqa: E402
from ecom_ops.bot.wp_session import build_pending_wp_task  # noqa: E402
from ecom_ops.wp_ops.models import WpOpsResult  # noqa: E402
from ecom_ops.wp_ops.review import capabilities  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.theme_cache import resolve_or_cache_parent_theme  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import (  # noqa: E402
    REQUIRED_STAGING_ORDER_SCENARIOS,
    _validate_staging_order_confirmation,
)
from ecom_ops.wp_ops.verification_policy import (  # noqa: E402
    _evaluate_pricing_or_images_criterion,
)
from ecom_ops.wp_ops.woo_dev_engine import render_order_confirmation_sandbox  # noqa: E402

_CLEAN_PHP = """<?php
add_action('woocommerce_thankyou', function ($order_id) {
    $order = wc_get_order($order_id);
    if (!$order) { return; }
    foreach ($order->get_items() as $item) { echo esc_html($item->get_name()); }
}, 20, 1);
"""


def _paid_fixture(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "scenario": "paid_order",
        "order_id": 101,
        "status": "processing",
        "is_paid": True,
        "valid_order_key": True,
        "currency": "NOK",
        "locale": "nb_NO",
        "total": 1290.00,
        "discount_total": 0.0,
        "shipping_total": 0.0,
        "tax_total": 0.0,
        "line_items": [
            {
                "product_id": 501,
                "sku": "CARPLAY-1",
                "name": "Tradlos CarPlay Skjerm",
                "quantity": 1,
                "unit_price": 1290.00,
                "line_total": 1290.00,
                "image_url": "https://cdn.example/img1.jpg",
            }
        ],
    }
    base.update(over)
    return base


def _runtime_result(html: str) -> dict[str, Any]:
    return {
        "runtime_executed": True,
        "rendered_html": html,
        "php_errors": [],
        "order_mutated_during_render": False,
        "order_mutations": [],
        "executed_hooks": [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}],
        "order_reads": [
            {"op": "get_items"},
            {"op": "key_is_valid"},
            {"op": "is_paid"},
            {"op": "get_customer_id"},
        ],
        "included_files": ["woocommerce/checkout/thankyou.php"],
        "reload_identical": True,
    }


# ---------------------------------------------------------------------------
# 1. Scoped pricing verification (woo_dev_engine + verification_policy)
# ---------------------------------------------------------------------------


def test_scoped_pricing_rejects_wrong_grand_total_in_total_block():
    fixture = _paid_fixture()
    # Correct amount appears as line-item price, but the scoped total block
    # shows a wrong grand total. Old document-wide substring search passed this.
    html = (
        '<ul><li>Tradlos CarPlay Skjerm x1 — 1290.00 NOK</li></ul>'
        '<table><tr class="order-total"><th>Totalt</th>'
        '<td><strong>99 999,00 NOK</strong></td></tr></table>'
    )
    out = render_order_confirmation_sandbox(
        {"woocommerce/checkout/thankyou.php": _CLEAN_PHP},
        fixture,
        runtime_result=_runtime_result(html),
    )
    assert out["pricing_verified"] is False
    issues = list(out.get("issues") or [])
    assert any(
        s in " ".join(issues)
        for s in (
            "totals_not_in_scoped_total_block",
            "conflicting_total_in_total_block",
            "totals_mismatch",
        )
    )
    assert out["passed"] is False


def test_scoped_pricing_accepts_correct_total_block():
    fixture = _paid_fixture()
    html = (
        '<ul><li>Tradlos CarPlay Skjerm x1 — 1290.00 NOK</li></ul>'
        '<table><tr class="order-total"><th>Totalt</th>'
        '<td><strong>1 290,00 NOK</strong></td></tr></table>'
    )
    out = render_order_confirmation_sandbox(
        {"woocommerce/checkout/thankyou.php": _CLEAN_PHP},
        fixture,
        runtime_result=_runtime_result(html),
    )
    assert out["pricing_verified"] is True
    assert "pricing_evidence" in out
    assert out["pricing_evidence"].get("grand_total_scoped_ok") is True


def test_pricing_policy_requires_every_paid_scenario():
    pf = {
        "runtime_verified": True,
        "work_sha256": "a" * 64,
        "scenario_results": [
            {"scenario": "paid_order", "passed": True, "pricing_verified": True, "issues": []},
            {
                "scenario": "coupon_and_shipping",
                "passed": False,
                "pricing_verified": False,
                "issues": ["totals_not_in_scoped_total_block"],
            },
            {"scenario": "multi_item_order", "passed": True, "pricing_verified": True, "issues": []},
        ],
    }
    state, ok, _detail = _evaluate_pricing_or_images_criterion(
        "order_pricing_and_totals_verified",
        pf=pf,
        pf_present=True,
        pf_sha_ok=True,
        conf=None,
        conf_present=False,
        conf_sha_ok=False,
    )
    assert ok is False
    assert state == "failed"


def test_pricing_policy_top_level_flag_cannot_override_scenario_failure():
    pf = {
        "runtime_verified": True,
        "pricing_verified": True,
        "issues": [],
        "work_sha256": "b" * 64,
        "scenario_results": [
            {"scenario": "paid_order", "passed": True, "pricing_verified": True, "issues": []},
            {
                "scenario": "coupon_and_shipping",
                "passed": True,
                "pricing_verified": False,
                "issues": ["conflicting_total_in_total_block"],
            },
            {"scenario": "multi_item_order", "passed": True, "pricing_verified": True, "issues": []},
        ],
    }
    _state, ok, _detail = _evaluate_pricing_or_images_criterion(
        "order_pricing_and_totals_verified",
        pf=pf,
        pf_present=True,
        pf_sha_ok=True,
        conf=None,
        conf_present=False,
        conf_sha_ok=False,
    )
    assert ok is False


# ---------------------------------------------------------------------------
# 2. Strict staging order-confirmation validation
# ---------------------------------------------------------------------------


def _valid_staging_oc(work_sha: str) -> dict[str, Any]:
    scenarios = {
        name: {
            "ok": True,
            "observed": True,
            "rendered_bytes": 2048,
            "template_used": "woocommerce/checkout/thankyou.php",
            "template_kind": "classic",
        }
        for name in REQUIRED_STAGING_ORDER_SCENARIOS
    }
    scenarios["mobile_layout"]["verification_method"] = "html_heuristic"
    scenarios["mobile_layout"]["visual_verified"] = False
    scenarios["mobile_layout"]["layout_usable"] = True
    return {
        "ok": True,
        "observed_verification": True,
        "staging_verified": True,
        "environment": "staging",
        "active_template": "woocommerce/checkout/thankyou.php",
        "template_kind": "classic",
        "work_sha256": work_sha,
        "scenarios": scenarios,
        "failed_scenarios": [],
        "cleanup_verified": True,
        "orphans_remaining": 0,
        "mail_blocked": True,
        "payments_blocked": True,
    }


def test_staging_validation_rejects_empty_incomplete_bridge_response():
    oc_res = {
        "ok": True,
        "active_template": None,
        "template_kind": None,
        "scenarios_passed": 0,
        "cleanup_verified": True,
    }
    valid, reason, _failed = _validate_staging_order_confirmation(oc_res, expected_work_sha256="c" * 64)
    assert valid is False
    assert reason in {
        "order_confirmation_not_observed",
        "order_confirmation_template_unresolved",
        "order_confirmation_scenarios_failed",
        "order_confirmation_work_sha_missing",
    }


def test_staging_validation_accepts_complete_observed_response():
    work_sha = "d" * 64
    valid, reason, failed = _validate_staging_order_confirmation(
        _valid_staging_oc(work_sha), expected_work_sha256=work_sha
    )
    assert valid is True
    assert reason == ""
    assert failed == []


def test_staging_validation_rejects_missing_scenarios_and_template():
    work_sha = "e" * 64
    oc_res = _valid_staging_oc(work_sha)
    oc_res["scenarios"] = dict(list(oc_res["scenarios"].items())[:3])
    valid, _reason, failed = _validate_staging_order_confirmation(oc_res, expected_work_sha256=work_sha)
    assert valid is False
    assert len(failed) == len(REQUIRED_STAGING_ORDER_SCENARIOS) - 3

    oc_res = _valid_staging_oc(work_sha)
    oc_res["template_kind"] = "builtin_fallback"
    valid, reason, _failed = _validate_staging_order_confirmation(oc_res, expected_work_sha256=work_sha)
    assert valid is False
    assert reason == "order_confirmation_template_unresolved"

    oc_res = _valid_staging_oc(work_sha)
    del oc_res["work_sha256"]
    valid, reason, _failed = _validate_staging_order_confirmation(oc_res, expected_work_sha256=work_sha)
    assert valid is False
    assert reason == "order_confirmation_work_sha_missing"


def test_staging_validation_rejects_synthetic_unobserved_scenario():
    work_sha = "f" * 64
    oc_res = _valid_staging_oc(work_sha)
    oc_res["scenarios"]["paid_order"] = {
        "ok": False,
        "observed": False,
        "rendered_bytes": 1200,
        "reason": "staging_render_not_installed_template",
    }
    valid, reason, failed = _validate_staging_order_confirmation(oc_res, expected_work_sha256=work_sha)
    assert valid is False
    assert reason == "order_confirmation_scenarios_failed"
    assert failed == ["paid_order"]


# ---------------------------------------------------------------------------
# 5. Telegram recheck honesty (chat_agent)
# ---------------------------------------------------------------------------


def _blocked_ctx(fp: str) -> dict[str, Any]:
    task = build_pending_wp_task(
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
            "environment_fingerprint": fp,
            "work_sha256": "a" * 64,
            "missing_capabilities": ["wpcs_php"],
        },
    )
    return {
        "site_id": "mock-shop",
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:42",
        "updated_at": datetime.now(UTC).isoformat(),
        "pending_wp_task": task,
    }


@pytest.mark.parametrize("status", ["tests_failed", "checks_incomplete"])
def test_telegram_recheck_keeps_blocker_on_failed_checks(status: str, tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    ctx = _blocked_ctx("a" * 64)
    chk = WpOpsResult(True, "ok", {"status": status, "work_sha256": "a" * 64})
    with (
        patch(
            "ecom_ops.wp_ops.review.capabilities.probe_host_capabilities_for_wp_plan",
            return_value={"environment_fingerprint": "b" * 64, "missing_capabilities": []},
        ),
        patch.object(ReviewPlans, "get", return_value={"work_sha256": "a" * 64}),
        patch.object(ReviewPlans, "run_checks", return_value=chk),
    ):
        result = chat_agent.run_chat(
            "Kolla servermiljön och kör om saknade kontroller för wr-111111111111",
            session={"wp_ops_context": ctx},
            site="mock-shop",
            actor="oscar",
            channel="telegram",
            conversation_id="telegram:42",
        )
    assert "gick igenom utan blockering" not in result.text
    assert "blockeringen kvarstår" in result.text
    pending = (result.wp_ops_context or {}).get("pending_wp_task") or {}
    assert isinstance(pending.get("blocker_decision"), dict)
    assert pending["blocker_decision"].get("last_check_status") == status


def test_telegram_recheck_clears_blocker_only_on_tests_passed(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    ctx = _blocked_ctx("a" * 64)
    check_run_meta = {
        "published": True,
        "run_id": "chk-11111111",
        "site_id": "mock-shop",
        "plan_id": "wr-111111111111",
        "work_sha256": "a" * 64,
        "environment_fingerprint": "b" * 64,
    }
    check_rows = [
        {
            "job": "php_lint",
            "status": "passed",
            "executed": True,
            "simulated": False,
            "exit_code": 0,
            "command": ["php", "-l", "functions.php"],
            "started_at": "2026-12-15T12:00:00Z",
            "finished_at": "2026-12-15T12:00:01Z",
            "policy": "required",
            "run_id": "chk-11111111",
            "site_id": "mock-shop",
            "plan_id": "wr-111111111111",
            "base_sha256": "0" * 64,
            "work_sha256": "a" * 64,
            "profile": "wp-review-catalog",
            "profile_version": "1",
        }
    ]
    chk_unpub = WpOpsResult(
        True,
        "ok",
        {
            "status": "tests_passed",
            "work_sha256": "a" * 64,
            "environment_fingerprint": "b" * 64,
            "missing_capabilities": [],
            "unavailable_jobs": [],
            "check_run": {**check_run_meta, "published": False},
            "checks": check_rows,
        },
    )
    with (
        patch(
            "ecom_ops.wp_ops.review.capabilities.probe_host_capabilities_for_wp_plan",
            return_value={"environment_fingerprint": "b" * 64, "missing_capabilities": []},
        ),
        patch.object(ReviewPlans, "get", return_value={"work_sha256": "a" * 64, "check_run": {**check_run_meta, "published": False}, "checks": check_rows}),
        patch.object(ReviewPlans, "run_checks", return_value=chk_unpub),
    ):
        denied_unpub = chat_agent.run_chat(
            "Kolla servermiljön och kör om saknade kontroller för wr-111111111111",
            session={"wp_ops_context": ctx},
            site="mock-shop",
            actor="oscar",
            channel="telegram",
            conversation_id="telegram:42",
        )
    assert "blockeringen kvarstår" in denied_unpub.text
    assert isinstance(((denied_unpub.wp_ops_context or {}).get("pending_wp_task") or {}).get("blocker_decision"), dict)

    chk = WpOpsResult(
        True,
        "ok",
        {
            "status": "tests_passed",
            "work_sha256": "a" * 64,
            "environment_fingerprint": "b" * 64,
            "missing_capabilities": [],
            "unavailable_jobs": [],
            "check_run": check_run_meta,
            "checks": check_rows,
        },
    )
    with (
        patch(
            "ecom_ops.wp_ops.review.capabilities.probe_host_capabilities_for_wp_plan",
            return_value={"environment_fingerprint": "b" * 64, "missing_capabilities": []},
        ),
        patch.object(ReviewPlans, "get", return_value={"work_sha256": "a" * 64, "check_run": check_run_meta, "checks": check_rows}),
        patch.object(ReviewPlans, "run_checks", return_value=chk),
    ):
        result = chat_agent.run_chat(
            "Kolla servermiljön och kör om saknade kontroller för wr-111111111111",
            session={"wp_ops_context": ctx},
            site="mock-shop",
            actor="oscar",
            channel="telegram",
            conversation_id="telegram:42",
        )
    assert "gick igenom utan blockering" in result.text
    pending = (result.wp_ops_context or {}).get("pending_wp_task") or {}
    assert "blocker_decision" not in pending


# ---------------------------------------------------------------------------
# 6. Strict WPCS report validation
# ---------------------------------------------------------------------------


def _wpcs_runtime():
    from ecom_ops.integrations.wp import wpcs_check as wpcs

    return wpcs


def test_wpcs_rejects_empty_report_and_incomplete_json(tmp_path, monkeypatch):
    wpcs = _wpcs_runtime()
    monkeypatch.setenv("AZOM_WP_RUNTIME_DIR", str(tmp_path))

    class _Proc:
        def __init__(self, code: int, out: str, err: str = ""):
            self.returncode = code
            self.stdout = out
            self.stderr = err

    runtime = {
        "available": True,
        "command_prefix": ["phpcs"],
        "installed_paths": "",
        "phpcs_version": "3.8.0",
        "wpcs_version": "3.0.0",
        "standard": "WordPress",
        "source": "test",
    }
    files = [("functions.php", "<?php echo 1;")]

    with (
        patch.object(wpcs, "resolve_wpcs_runtime", return_value=runtime),
        patch.object(wpcs.subprocess, "run", return_value=_Proc(0, "")),
    ):
        res = wpcs.run_wpcs_php(files, artifact_dir=None)
    assert res["status"] == "failed"
    assert res["reason"] == "wpcs_parse_error"

    with (
        patch.object(wpcs, "resolve_wpcs_runtime", return_value=runtime),
        patch.object(wpcs.subprocess, "run", return_value=_Proc(1, "{}")),
    ):
        res = wpcs.run_wpcs_php(files, artifact_dir=None)
    assert res["status"] == "failed"
    assert res["reason"] == "wpcs_parse_error"

    bad_totals = json.dumps({"files": {}, "totals": {"errors": 5, "warnings": 0}})
    with (
        patch.object(wpcs, "resolve_wpcs_runtime", return_value=runtime),
        patch.object(wpcs.subprocess, "run", return_value=_Proc(2, bad_totals)),
    ):
        res = wpcs.run_wpcs_php(files, artifact_dir=None)
    assert res["status"] == "failed"
    assert res["reason"] == "wpcs_parse_error"


def test_wpcs_accepts_complete_clean_report(tmp_path, monkeypatch):
    wpcs = _wpcs_runtime()
    monkeypatch.setenv("AZOM_WP_RUNTIME_DIR", str(tmp_path))

    class _Proc:
        returncode = 0
        stderr = ""
        stdout = json.dumps(
            {
                "files": {"functions.php": {"errors": 0, "warnings": 0, "messages": []}},
                "totals": {"errors": 0, "warnings": 0},
            }
        )

    runtime = {
        "available": True,
        "command_prefix": ["phpcs"],
        "installed_paths": "",
        "phpcs_version": "3.8.0",
        "wpcs_version": "3.0.0",
        "standard": "WordPress",
        "source": "test",
    }
    with (
        patch.object(wpcs, "resolve_wpcs_runtime", return_value=runtime),
        patch.object(wpcs.subprocess, "run", return_value=_Proc()),
    ):
        res = wpcs.run_wpcs_php([("functions.php", "<?php echo 1;")], artifact_dir=None)
    assert res["status"] == "passed"


# ---------------------------------------------------------------------------
# 7. Theme cache content re-verification
# ---------------------------------------------------------------------------


class _FakeSite:
    id = "mock-shop"
    files_root = ""


def test_theme_cache_invalidates_modified_cached_files(tmp_path):
    from ecom_ops.wp_ops.review.workspace_io import tree_hash

    cache_dir = tmp_path / "wp_theme_cache" / "mock-shop" / "storefront"
    cache_dir.mkdir(parents=True)
    (cache_dir / "style.css").write_text("/* Theme Name: Storefront */", encoding="utf-8")
    (cache_dir / "functions.php").write_text("<?php // v1", encoding="utf-8")
    digest = tree_hash(cache_dir)
    manifest = {
        "site_id": "mock-shop",
        "slug": "storefront",
        "source": "disk",
        "sha256": digest,
        "fetched_at": datetime.now(UTC).isoformat(),
        "fetched_epoch": datetime.now(UTC).timestamp(),
        "file_count": 2,
        "skipped_files": 0,
    }
    (cache_dir / ".azom_theme_cache_manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    fresh = resolve_or_cache_parent_theme(
        tmp_path, _FakeSite(), "storefront", transport=None, bridge_client=None, fetch=False
    )
    assert fresh["available"] is True
    assert fresh["verified_origin"] is True
    assert fresh["sha256"] == digest

    (cache_dir / "functions.php").write_text("<?php // v2 modified", encoding="utf-8")
    after = resolve_or_cache_parent_theme(
        tmp_path, _FakeSite(), "storefront", transport=None, bridge_client=None, fetch=False
    )
    assert after["available"] is False
    assert after["verified_origin"] is False
    assert after["sha256"] == ""


# ---------------------------------------------------------------------------
# 8. Stable plan-scoped environment fingerprint
# ---------------------------------------------------------------------------


def test_plan_scoped_capability_probe_is_deterministic(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    first = capabilities.probe_host_capabilities_for_wp_plan("mock-shop", "wr-000000000000")
    second = capabilities.probe_host_capabilities_for_wp_plan("mock-shop", "wr-000000000000")
    assert first["environment_fingerprint"]
    assert first["environment_fingerprint"] == second["environment_fingerprint"]
    assert "missing_capabilities" in first


# ---------------------------------------------------------------------------
# 9. Mobile staging evidence is explicitly heuristic-only
# ---------------------------------------------------------------------------


def test_mobile_staging_entry_marks_heuristic_without_visual_proof():
    work_sha = "9" * 64
    oc_res = _valid_staging_oc(work_sha)
    mobile = oc_res["scenarios"]["mobile_layout"]
    assert mobile["verification_method"] == "html_heuristic"
    assert mobile["visual_verified"] is False
    valid, _reason, _failed = _validate_staging_order_confirmation(
        oc_res, expected_work_sha256=work_sha
    )
    assert valid is True


def test_staging_bridge_marks_mobile_heuristic_in_source():
    bridge_path = (
        Path(__file__).resolve().parents[2]
        / "wordpress-plugin"
        / "azom-ops-bridge"
        / "includes"
        / "class-staging.php"
    )
    text = bridge_path.read_text(encoding="utf-8")
    assert "'verification_method'" in text
    assert "'visual_verified'" in text
    assert "safe_wp_insert_post_id" in text
    assert "synthetic_post_owned_by_run" in text
    assert "installed_render" in text
