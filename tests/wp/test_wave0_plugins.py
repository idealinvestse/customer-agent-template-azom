"""Wave 0 regression and contract tests for V0-1 (AUTOUPDATE_PRESETS) and V0-4 (plugin RBAC)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from _helpers import (
    REPO_ROOT,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
)

from ecom_ops import cli as ecom_cli
from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.plugin_policy import (
    AUTOUPDATE_PRESET_CHOICES,
    AUTOUPDATE_PRESETS,
    BRIDGE_PLUGIN_SLUG,
    evaluate_autoupdate_drift,
    normalize_autoupdate_preset,
    validate_autoupdate_policy,
)
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY, WP_TOOL_SCHEMAS

ALL_SIX_PRESETS: tuple[str, ...] = (
    "disable_all",
    "all_off",
    "non_critical_only",
    "allowlist_only",
    "security_only",
    "custom",
)


def _setup_dashboard_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "mock-staging-secret-1234567890")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "mock-shop-secret-1234567890")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()
    app = load_dashboard_app()
    app.config["TESTING"] = True
    return app, app.test_client()


def _extract_plan_id_and_sha(payload: dict[str, Any]) -> tuple[str, str]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    plan = data.get("plan") if isinstance(data.get("plan"), dict) else data
    pid = str(plan.get("plan_id") or data.get("plan_id") or "")
    sha = str(plan.get("plan_sha256") or data.get("plan_sha256") or "")
    return pid, sha


def test_canonical_autoupdate_presets_and_tool_schema_parity() -> None:
    assert set(AUTOUPDATE_PRESET_CHOICES) == set(ALL_SIX_PRESETS)
    assert AUTOUPDATE_PRESETS == frozenset(
        {"all_off", "non_critical_only", "allowlist_only", "security_only", "custom"}
    )
    assert normalize_autoupdate_preset("disable_all") == "all_off"
    assert normalize_autoupdate_preset("  DISABLE_ALL  ") == "all_off"
    assert normalize_autoupdate_preset("all_off") == "all_off"
    assert normalize_autoupdate_preset("non_critical_only") == "non_critical_only"
    assert normalize_autoupdate_preset("allowlist_only") == "allowlist_only"
    assert normalize_autoupdate_preset("security_only") == "security_only"
    assert normalize_autoupdate_preset("custom") == "custom"
    assert normalize_autoupdate_preset(None) == "non_critical_only"
    with pytest.raises(ValueError, match="Unsupported auto-update preset"):
        normalize_autoupdate_preset("unknown_preset")

    schema_enum = TOOL_REGISTRY["wp_plan_plugin_autoupdate"].schema["properties"]["preset"]["enum"]
    assert tuple(schema_enum) == AUTOUPDATE_PRESET_CHOICES

    parser = ecom_cli.build_parser()
    cli_text = parser.format_help()
    assert "wp" in cli_text

    # Verify board #23: inventory & mu-plugins tools are exposed in WP_TOOL_SCHEMAS
    assert "wp_plugin_inventory" in WP_TOOL_SCHEMAS
    assert "wp_mu_plugins_and_dropins" in WP_TOOL_SCHEMAS


def test_validate_and_drift_semantics_for_all_six_presets() -> None:
    tr = InMemoryWpBridgeTransport(site_id="mock-staging")
    tr.plugins["wordpress-seo/wp-seo.php"]["security_advisory"] = True
    tr.plugins["woocommerce/woocommerce.php"]["security_advisory"] = True
    tr.plugins["azom-ops-bridge/azom-ops-bridge.php"]["security_advisory"] = True
    plugins = list(tr.plugins.values())

    # 1. disable_all -> all_off disables litespeed-cache (currently auto_update=True)
    pol_dis = validate_autoupdate_policy("mock-staging", {"preset": "disable_all"})
    assert pol_dis["preset"] == "all_off"
    assert BRIDGE_PLUGIN_SLUG in pol_dis["deny_slugs"]
    drift_dis = evaluate_autoupdate_drift(plugins, pol_dis)
    assert {c["slug"]: c["enabled"] for c in drift_dis["desired_changes"]} == {
        "litespeed-cache": False
    }

    # 2. all_off behaves identically
    pol_off = validate_autoupdate_policy("mock-staging", {"preset": "all_off"})
    assert evaluate_autoupdate_drift(plugins, pol_off)["desired_changes"] == drift_dis["desired_changes"]

    # 3. security_only: enables only plugins with security_advisory, protects bridge & critical when allow_critical=False
    pol_sec = validate_autoupdate_policy(
        "mock-staging", {"preset": "security_only", "allow_critical": False}
    )
    drift_sec = evaluate_autoupdate_drift(plugins, pol_sec)
    changes_sec = {c["slug"]: c["enabled"] for c in drift_sec["desired_changes"]}
    assert changes_sec == {"litespeed-cache": False, "wordpress-seo": True}
    assert "woocommerce" not in changes_sec
    assert "azom-ops-bridge" not in changes_sec
    assert any("security_only" in w for w in drift_sec["override_warnings"])

    # With allow_critical=True, woocommerce security advisory is allowed, azom-ops-bridge STILL protected
    pol_sec_crit = validate_autoupdate_policy(
        "mock-staging", {"preset": "security_only", "allow_critical": True}
    )
    drift_sec_crit = evaluate_autoupdate_drift(plugins, pol_sec_crit)
    changes_sec_crit = {c["slug"]: c["enabled"] for c in drift_sec_crit["desired_changes"]}
    assert changes_sec_crit["woocommerce"] is True
    assert "azom-ops-bridge" not in changes_sec_crit

    # 4. custom requires explicit allow_slugs or changes
    with pytest.raises(ValueError, match="custom"):
        validate_autoupdate_policy("mock-staging", {"preset": "custom"})
    with pytest.raises(ValueError, match="custom"):
        validate_autoupdate_policy(
            "mock-staging",
            {"preset": "custom", "allow_slugs": ["woocommerce"], "allow_critical": False},
        )
    pol_custom = validate_autoupdate_policy(
        "mock-staging",
        {"preset": "custom", "allow_slugs": ["contact-form-7"], "allow_critical": False},
    )
    drift_custom = evaluate_autoupdate_drift(plugins, pol_custom)
    changes_custom = {c["slug"]: c["enabled"] for c in drift_custom["desired_changes"]}
    assert changes_custom == {"litespeed-cache": False, "contact-form-7": True}


def test_service_and_wp_tool_support_all_six_autoupdate_presets(
    tmp_path: Path, wp_env, wp_service_tools
) -> None:
    wp_env(mock="1", files_ssh="0")
    svc, tools = wp_service_tools(mock="1", files_ssh="0", sandbox="0", reset_router=True)

    # Policy presets through wp_plan_plugin_autoupdate tool (except custom without changes)
    for preset in ("disable_all", "all_off", "non_critical_only", "allowlist_only", "security_only"):
        res = tools.execute(
            "wp_plan_plugin_autoupdate",
            {"site_id": "mock-staging", "preset": preset},
            actor="oscar",
        )
        assert res.data["ok"] is True, (preset, res.data)
        assert str(res.data["plan_id"]).startswith("pau-")
        expected_canon = "all_off" if preset == "disable_all" else preset
        assert res.data["plan"]["preset"] == expected_canon

    # custom without changes and without stored allow_slugs fails cleanly
    custom_missing = tools.execute(
        "wp_plan_plugin_autoupdate",
        {"site_id": "mock-staging", "preset": "custom"},
        actor="oscar",
    )
    assert custom_missing.data["ok"] is False
    assert custom_missing.data["error_class"] == "InvalidPlanArguments"

    # custom with changes succeeds and can be executed end-to-end
    custom_ok = tools.execute(
        "wp_plan_plugin_autoupdate",
        {
            "site_id": "mock-staging",
            "preset": "custom",
            "changes": [{"plugin_file": "wordpress-seo/wp-seo.php", "enabled": True}],
        },
        actor="oscar",
    )
    assert custom_ok.data["ok"] is True, custom_ok.data
    assert custom_ok.data["plan"]["preset"] == "custom"

    # Invalid preset rejected by tool validation
    bad_tool = tools.execute(
        "wp_plan_plugin_autoupdate",
        {"site_id": "mock-staging", "preset": "bogus_preset"},
        actor="oscar",
    )
    assert bad_tool.data["ok"] is False
    assert bad_tool.data["error_class"] == "InvalidToolArguments"

    # Service: disable_all -> all_off executes cleanly with SHA verification
    tr = InMemoryWpBridgeTransport(site_id="mock-staging")
    local_svc = WpOpsService(
        data_dir=tmp_path / "svc",
        bridge_factory=lambda site: WpBridgeClient(site_id=site.id, transport=tr),
    )
    pau_dis = local_svc.plan_plugin_autoupdate("mock-staging", actor="oscar", preset="disable_all")
    assert pau_dis.ok is True
    assert pau_dis.data["plan"]["preset"] == "all_off"
    exec_dis = local_svc.execute_plugin_autoupdate_plan(
        "mock-staging",
        pau_dis.data["plan_id"],
        actor="oscar",
        expected_sha256=pau_dis.data["plan_sha256"],
    )
    assert exec_dis.ok is True
    assert tr.plugins["litespeed-cache/litespeed-cache.php"]["auto_update"] is False

    # Service: custom with stored allow_slugs works without explicit changes
    saved = local_svc.save_autoupdate_policy(
        "mock-staging",
        actor="oscar",
        policy={"preset": "custom", "allow_slugs": ["contact-form-7"]},
    )
    assert saved.ok is True
    pau_stored = local_svc.plan_plugin_autoupdate("mock-staging", actor="oscar", preset="custom")
    assert pau_stored.ok is True
    assert any(
        c["slug"] == "contact-form-7" and c["enabled"] is True
        for c in pau_stored.data["changes"]
    )

    # Service: custom rejects empty changes list & protects bridge / critical
    empty_custom = local_svc.plan_plugin_autoupdate(
        "mock-staging", actor="oscar", preset="custom", changes=[]
    )
    assert empty_custom.ok is False and empty_custom.data["error_class"] == "InvalidPlanArguments"

    bridge_custom = local_svc.plan_plugin_autoupdate(
        "mock-staging",
        actor="oscar",
        preset="custom",
        changes=[{"plugin_file": "azom-ops-bridge/azom-ops-bridge.php", "enabled": True}],
        allow_critical=True,
    )
    assert bridge_custom.ok is False and bridge_custom.data["error_class"] == "BridgeSelfProtectionRefused"


def test_cli_autoupdate_accepts_all_six_presets_and_validates_custom(
    wp_env, capsys: pytest.CaptureFixture[str]
) -> None:
    wp_env(mock="1", files_ssh="0")

    for preset in ("disable_all", "all_off", "non_critical_only", "allowlist_only", "security_only"):
        rc = ecom_cli.main(
            [
                "--mock",
                "--actor",
                "oscar",
                "wp",
                "plugins-autoupdate",
                "--id",
                "mock-staging",
                "--plan",
                "--preset",
                preset,
            ]
        )
        assert rc == 0, preset
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        pid, sha = _extract_plan_id_and_sha(out)
        assert re.fullmatch(r"pau-[a-f0-9]{12}", pid)
        assert len(sha) == 64

    # custom without --changes-json returns exit code 1 with InvalidPlanArguments
    rc_missing = ecom_cli.main(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "plugins-autoupdate",
            "--id",
            "mock-staging",
            "--plan",
            "--preset",
            "custom",
        ]
    )
    assert rc_missing == 1
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing["ok"] is False
    assert out_missing["data"]["error_class"] == "InvalidPlanArguments"

    # custom with --changes-json succeeds
    rc_custom = ecom_cli.main(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "plugins-autoupdate",
            "--id",
            "mock-staging",
            "--plan",
            "--preset",
            "custom",
            "--changes-json",
            '[{"plugin_file":"contact-form-7/wp-contact-form-7.php","enabled":true}]',
        ]
    )
    assert rc_custom == 0
    out_custom = json.loads(capsys.readouterr().out)
    assert out_custom["ok"] is True
    assert out_custom["data"]["plan"]["preset"] == "custom"


def test_dashboard_autoupdate_presets_and_plan_update_operate_rbac_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, client = _setup_dashboard_client(tmp_path, monkeypatch)
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")

    # All 5 non-custom presets succeed on dashboard POST /plugins/autoupdate/plan
    for preset in ("disable_all", "all_off", "non_critical_only", "allowlist_only", "security_only"):
        resp = client.post(
            "/wp/mock-staging/plugins/autoupdate/plan",
            data={"preset": preset},
            headers=oscar,
            follow_redirects=True,
        )
        assert resp.status_code == 200, preset
        html = resp.get_data(as_text=True)
        assert "Auto-uppdateringsplan skapad:" in html, (preset, html)

    # custom without changes_json flashes clear validation error
    custom_err = client.post(
        "/wp/mock-staging/plugins/autoupdate/plan",
        data={"preset": "custom"},
        headers=oscar,
        follow_redirects=True,
    )
    assert custom_err.status_code == 200
    assert "custom" in custom_err.get_data(as_text=True).lower()

    # custom with changes_json succeeds
    custom_ok = client.post(
        "/wp/mock-staging/plugins/autoupdate/plan",
        data={
            "preset": "custom",
            "changes_json": '[{"plugin_file":"wordpress-seo/wp-seo.php","enabled":true}]',
        },
        headers=oscar,
        follow_redirects=True,
    )
    assert custom_ok.status_code == 200
    assert "Auto-uppdateringsplan skapad:" in custom_ok.get_data(as_text=True)

    # Invalid preset fails closed with flash error
    bad_preset = client.post(
        "/wp/mock-staging/plugins/autoupdate/plan",
        data={"preset": "not_a_real_preset"},
        headers=oscar,
        follow_redirects=True,
    )
    assert bad_preset.status_code == 200
    assert "Ogiltig auto-uppdateringspreset" in bad_preset.get_data(as_text=True)

    # V0-4 RBAC sync on /wp/<site_id>/plugins/plan-update:
    # Viewer (jonatan) still denied on staging and production
    assert (
        client.post(
            "/wp/mock-staging/plugins/plan-update",
            data={"selection_mode": "policy", "policy": "non_critical_only"},
            headers=jonatan,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/wp/mock-shop/plugins/plan-update",
            data={"selection_mode": "policy", "policy": "non_critical_only"},
            headers=jonatan,
        ).status_code
        == 403
    )

    # Operator (WP_OPS_OPERATE, e.g. agent) allowed on staging (non-critical), denied on critical or prod
    import auth as dash_auth

    orig_auth = dash_auth._authenticate

    def _auth_with_operator(username: str, password: str):
        if (username or "").strip().lower() == "agent" and password == "agent":
            return {"name": "agent", "role": "operator", "is_oscar": False}
        return orig_auth(username, password)

    monkeypatch.setattr(dash_auth, "_authenticate", _auth_with_operator)
    operator = dashboard_auth_headers(client, "agent")

    op_staging = client.post(
        "/wp/mock-staging/plugins/plan-update",
        data={"selection_mode": "policy", "policy": "non_critical_only"},
        headers=operator,
        follow_redirects=True,
    )
    assert op_staging.status_code == 200
    assert "Uppdateringsplan skapad:" in op_staging.get_data(as_text=True)

    op_staging_crit = client.post(
        "/wp/mock-staging/plugins/plan-update",
        data={"selection_mode": "all", "include_critical": "1"},
        headers=operator,
    )
    assert op_staging_crit.status_code == 403

    op_prod = client.post(
        "/wp/mock-shop/plugins/plan-update",
        data={"selection_mode": "policy", "policy": "non_critical_only"},
        headers=operator,
    )
    assert op_prod.status_code == 403

    # Operator remains denied on admin-only diagnostics & autoupdate routes
    assert (
        client.post(
            "/wp/mock-staging/plugins/diagnostics",
            data={"hooks": "init", "log_lines": "20"},
            headers=operator,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/wp/mock-staging/plugins/autoupdate/plan",
            data={"preset": "non_critical_only"},
            headers=operator,
        ).status_code
        == 403
    )
