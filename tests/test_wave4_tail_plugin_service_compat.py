"""Compatibility, monkeypatch-contract, and lifecycle flow tests for split ``plugin_service``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.wp_ops import plugin_diagnostics, plugin_exec, plugin_plans, plugin_service
from ecom_ops.wp_ops.models import fail_result
from ecom_ops.wp_ops.plugin_diagnostics import PluginDiagnosticsMixin
from ecom_ops.wp_ops.plugin_exec import PluginExecMixin
from ecom_ops.wp_ops.plugin_plans import PluginPlansMixin
from ecom_ops.wp_ops.plugin_service import PluginOpsService

REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_mock_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "0")
    monkeypatch.setenv("AZOM_WP_PLUGIN_MUTATE_KILL", "0")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "mock-staging-secret-1234567890")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "mock-shop-secret-1234567890")


def test_plugin_service_line_count_under_900_and_mixins_present() -> None:
    src_path = REPO_ROOT / "skills" / "ecom_ops" / "wp_ops" / "plugin_service.py"
    lines = src_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 900, f"plugin_service.py has {len(lines)} lines (>= 900)"

    assert issubclass(PluginOpsService, PluginDiagnosticsMixin)
    assert issubclass(PluginOpsService, PluginPlansMixin)
    assert issubclass(PluginOpsService, PluginExecMixin)
    assert plugin_service.__all__ == ["PluginOpsService"]


def test_plugin_service_preserves_all_public_and_internal_api_symbols() -> None:
    module_symbols = (
        "_PLAN_TTL",
        "_PLU_RE",
        "_PAU_RE",
        "_PLR_RE",
        "_RECOVERY_ACTIONS",
        "_QUARANTINE_MARKER",
        "_QUARANTINE_NAME_RE",
        "_STORE_LOCK",
        "WOO_FUNNEL_CANARY_PATHS",
        "DEFAULT_CANARY_PATHS",
        "_FUNNEL_PLUGIN_KEYWORDS",
        "canary_paths_for_plugin",
        "_canonical_sha256",
        "_kill_switch_block",
        "PluginOpsService",
        "fetch_component_intel",
        "is_mock_mode",
        "env_flag",
        "hold_site",
        "advisory_file_lock",
        "atomic_write_text",
        "plan_expired",
        "redact_secret_text",
        "select_plugin_updates",
        "evaluate_autoupdate_drift",
        "validate_autoupdate_policy",
        "default_autoupdate_policy",
        "normalize_autoupdate_preset",
        "valid_change_id",
        "fail_result",
        "ok_result",
    )
    for name in module_symbols:
        assert hasattr(plugin_service, name), f"plugin_service missing {name}"

    expected_methods = (
        "__init__",
        "_now",
        "_update_plans_path",
        "_autoupdate_plans_path",
        "_recovery_plans_path",
        "_policies_path",
        "_audit",
        "_require",
        "_resolve_site",
        "_bridge_client",
        "_deploy_transport",
        "_mock_local_tree",
        "_load_json_dict",
        "_load_plans",
        "_save_plans",
        "_append_plan",
        "_update_plan",
        "_find_plan",
        "plugin_inventory",
        "mu_plugins_and_dropins",
        "plugin_diagnostics",
        "plan_plugin_updates",
        "list_plugin_update_plans",
        "execute_plugin_update_plan",
        "get_autoupdate_policy",
        "save_autoupdate_policy",
        "check_autoupdate_drift",
        "plan_plugin_autoupdate",
        "execute_plugin_autoupdate_plan",
        "plan_plugin_recovery",
        "execute_plugin_recovery_plan",
        "quarantine_plugin",
        "unquarantine_plugin",
        "_validate_quarantine_target",
        "_quarantine_locked",
        "_unquarantine_locked",
        "_mock_quarantine",
        "_mock_unquarantine",
        "_mock_list_quarantined",
        "_mock_read_debug_log",
    )
    for method_name in expected_methods:
        assert callable(getattr(PluginOpsService, method_name, None)), method_name

    assert PluginOpsService.plugin_inventory is plugin_diagnostics.PluginDiagnosticsMixin.plugin_inventory
    assert PluginOpsService.plan_plugin_updates is plugin_plans.PluginPlansMixin.plan_plugin_updates
    assert PluginOpsService.execute_plugin_update_plan is plugin_exec.PluginExecMixin.execute_plugin_update_plan


def test_plugin_service_inventory_plan_exec_quarantine_and_recovery_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    tr = InMemoryWpBridgeTransport(site_id="mock-staging")
    svc = PluginOpsService(
        data_dir=tmp_path,
        bridge_factory=lambda site: WpBridgeClient(site_id=site.id, transport=tr),
    )

    inv = svc.plugin_inventory("mock-staging", actor="jonatan", include_updates=True)
    assert inv.ok is True
    assert inv.data["summary"]["total"] >= 1

    mu_res = svc.mu_plugins_and_dropins("mock-staging", actor="jonatan")
    assert mu_res.ok is True
    assert mu_res.data["dropins_read_only"] is True

    diag_non_admin = svc.plugin_diagnostics("mock-staging", actor="jonatan")
    assert diag_non_admin.ok is True
    assert diag_non_admin.data["debug_log_redacted"] is True

    diag_admin = svc.plugin_diagnostics("mock-staging", actor="oscar")
    assert diag_admin.ok is True
    assert diag_admin.data["debug_log_redacted"] is False

    # Update plan -> list -> execute -> recovery rollback_snapshot
    plan_res = svc.plan_plugin_updates(
        "mock-staging",
        actor="oscar",
        policy="non_critical_only",
        canary=True,
    )
    assert plan_res.ok is True
    plan_id = plan_res.data["plan_id"]
    plan_sha = plan_res.data["plan_sha256"]
    assert plan_id.startswith("plu-")

    listed = svc.list_plugin_update_plans("mock-staging", actor="jonatan")
    assert listed.ok is True
    assert any(p["plan_id"] == plan_id for p in listed.data["plans"])

    exec_res = svc.execute_plugin_update_plan(
        "mock-staging",
        plan_id,
        actor="oscar",
        expected_sha256=plan_sha,
    )
    assert exec_res.ok is True
    assert exec_res.data["executed"] is True
    first_step = exec_res.data["results"][0]

    rec_plan = svc.plan_plugin_recovery(
        "mock-staging",
        actor="oscar",
        slug=first_step["slug"],
        action="rollback_snapshot",
        change_id=first_step["change_id"],
    )
    assert rec_plan.ok is True
    rec_exec = svc.execute_plugin_recovery_plan(
        "mock-staging",
        rec_plan.data["plan_id"],
        actor="oscar",
        expected_sha256=rec_plan.data["plan_sha256"],
    )
    assert rec_exec.ok is True
    assert rec_exec.data["executed"] is True

    # Auto-update policy -> drift -> plan -> execute
    save_pol = svc.save_autoupdate_policy(
        "mock-staging",
        actor="oscar",
        policy={"preset": "all_off", "allow_critical": False},
    )
    assert save_pol.ok is True
    got_pol = svc.get_autoupdate_policy("mock-staging", actor="jonatan")
    assert got_pol.ok is True
    assert got_pol.data["policy"]["preset"] == "all_off"

    drift = svc.check_autoupdate_drift("mock-staging", actor="jonatan")
    assert drift.ok is True

    pau_plan = svc.plan_plugin_autoupdate("mock-staging", actor="oscar", preset="all_off")
    assert pau_plan.ok is True
    pau_exec = svc.execute_plugin_autoupdate_plan(
        "mock-staging",
        pau_plan.data["plan_id"],
        actor="oscar",
        expected_sha256=pau_plan.data["plan_sha256"],
    )
    assert pau_exec.ok is True

    # Local mock tree quarantine & unquarantine
    site, err = svc._resolve_site("mock-staging")
    assert err is None and site is not None
    tree = svc._mock_local_tree(site)
    plugin_dir = tree._local_checked(f"{tree.remote_root}/wp-content/plugins/akismet")
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "akismet.php").write_text("<?php // akismet", encoding="utf-8")

    q_res = svc.quarantine_plugin("mock-staging", "akismet", actor="oscar")
    assert q_res.ok is True
    q_name = q_res.data["quarantine_name"]
    uq_res = svc.unquarantine_plugin(
        "mock-staging", "akismet", actor="oscar", quarantine_name=q_name
    )
    assert uq_res.ok is True


def test_plugin_service_honors_monkeypatches_on_plugin_service_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    svc = PluginOpsService(data_dir=tmp_path)

    intel_calls: list[str] = []

    def _fake_intel(kind: str, slug: str, installed_version: str = "") -> dict[str, Any]:
        intel_calls.append(f"{kind}:{slug}:{installed_version}")
        return {"patched": True, "slug": slug}

    monkeypatch.setattr(plugin_service, "fetch_component_intel", _fake_intel)
    inv = svc.plugin_inventory("mock-staging", actor="jonatan", include_wporg=True)
    assert inv.ok is True
    assert intel_calls
    non_bridge = [p for p in inv.data["plugins"] if not p.get("is_bridge")]
    assert non_bridge[0]["wporg"]["patched"] is True

    canary_calls: list[str] = []

    def _fake_canary(item: dict[str, Any], *, is_woocommerce_site: bool = True) -> list[str]:
        canary_calls.append(str(item.get("slug") or ""))
        return ["/custom-canary/"]

    monkeypatch.setattr(plugin_service, "canary_paths_for_plugin", _fake_canary)
    plan_res = svc.plan_plugin_updates(
        "mock-staging",
        actor="oscar",
        policy="non_critical_only",
        canary=True,
    )
    assert plan_res.ok is True
    assert canary_calls
    assert plan_res.data["canary_paths"] == ["/custom-canary/"]

    monkeypatch.setattr(
        plugin_service,
        "_kill_switch_block",
        lambda: fail_result("PatchedKillSwitch", "Patched kill switch.", executed=False),
    )
    blocked = svc.execute_plugin_update_plan(
        "mock-staging",
        plan_res.data["plan_id"],
        actor="oscar",
        expected_sha256=plan_res.data["plan_sha256"],
    )
    assert blocked.ok is False
    assert blocked.data["error_class"] == "PatchedKillSwitch"

    # Also verify monkeypatching is_mock_mode & env_flag on plugin_service affects exec gates
    monkeypatch.setattr(plugin_service, "_kill_switch_block", lambda: None)
    monkeypatch.setattr(plugin_service, "is_mock_mode", lambda: False)
    monkeypatch.setattr(plugin_service, "env_flag", lambda _name: False)
    live_blocked = svc.execute_plugin_update_plan(
        "mock-staging",
        plan_res.data["plan_id"],
        actor="oscar",
        expected_sha256=plan_res.data["plan_sha256"],
    )
    assert live_blocked.ok is False
    assert live_blocked.data["error_class"] == "PluginUpdatesDisabled"

    # And monkeypatching redact_secret_text on plugin_service affects diagnostics
    monkeypatch.setattr(plugin_service, "is_mock_mode", lambda: True)
    monkeypatch.setattr(plugin_service, "redact_secret_text", lambda s: f"[REDACTED]{s}")
    diag = svc.plugin_diagnostics("mock-staging", actor="oscar")
    assert diag.ok is True
    assert all(line.startswith("[REDACTED]") for line in diag.data["debug_log_tail"])
