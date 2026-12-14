"""Tests for Wave B wp_i18n_* agent tools, CLI commands, skill card, and playbooks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ecom_ops import cli
from ecom_ops.bot.wp_turn import format_wp_capabilities_lines
from ecom_ops.skill_loader import get_skill, list_skills
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS, get_playbook, select_playbooks
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.registry import (
    ALL_FILE_TOOLS,
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_CAPABILITIES,
    TOOL_REGISTRY,
    UNTRUSTED_OUTPUT_TOOLS,
    WP_TOOL_LABELS,
    WP_TOOL_NAMES,
    WP_TOOL_SHORT_LABELS,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MOCK_REGISTRY = REPO_ROOT / "config" / "wp_sites.mock.yaml"

I18N_RO_TOOLS = {
    "wp_i18n_discover",
    "wp_i18n_status",
    "wp_i18n_verify_staging",
    "wp_i18n_scan_assets",
}
I18N_EXEC_TOOLS = {
    "wp_i18n_plan_wave",
    "wp_i18n_run_wave",
    "wp_i18n_apply_staging",
}
I18N_ALL_TOOLS = I18N_RO_TOOLS | I18N_EXEC_TOOLS


def _make_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WpAgentTools:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.delenv("AZOM_I18N_KILL", raising=False)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    return WpAgentTools(service=svc)


def _run_cli(
    argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.delenv("AZOM_I18N_KILL", raising=False)
    code = cli.main(argv)
    out = capsys.readouterr().out.strip()
    return code, json.loads(out) if out else {}


def test_i18n_tools_registry_metadata_and_capabilities() -> None:
    assert len(TOOL_REGISTRY) == 119
    assert I18N_ALL_TOOLS.issubset(TOOL_REGISTRY)
    assert set(TOOL_CAPABILITIES["i18n"]) == I18N_ALL_TOOLS
    assert I18N_ALL_TOOLS.issubset(ALL_FILE_TOOLS)
    assert I18N_ALL_TOOLS.isdisjoint(WP_TOOL_NAMES)
    assert I18N_ALL_TOOLS.issubset(UNTRUSTED_OUTPUT_TOOLS)

    assert I18N_RO_TOOLS.issubset(READ_ONLY_TOOLS)
    assert I18N_RO_TOOLS.issubset(PARALLEL_SAFE_TOOLS)
    assert I18N_EXEC_TOOLS.isdisjoint(READ_ONLY_TOOLS)
    assert I18N_EXEC_TOOLS.isdisjoint(PARALLEL_SAFE_TOOLS)

    for name in sorted(I18N_ALL_TOOLS):
        spec = TOOL_REGISTRY[name]
        assert spec.capability_group == "i18n"
        assert spec.expose_to_llm is True
        assert spec.in_file_schemas is True
        assert spec.in_extra_file_tools is True
        assert spec.schema.get("additionalProperties") is False
        props = spec.schema.get("properties") or {}
        for pname, pdef in props.items():
            assert str(pdef.get("description") or "").strip(), f"{name}.{pname} missing description"
        assert WP_TOOL_LABELS[name].strip()
        assert WP_TOOL_SHORT_LABELS[name].strip()

    caps = format_wp_capabilities_lines()
    for name in sorted(I18N_ALL_TOOLS):
        assert name in caps


def test_nordic_localization_skill_and_playbooks_wired() -> None:
    names = [s["name"] for s in list_skills()]
    assert len(names) == 17
    assert "nordic-localization" in names

    sk = get_skill("nordic-localization", max_chars=None)
    assert sk["ok"] is True
    assert "staging.azom.dk" in sk["content"]
    assert "Omnibus" in sk["content"]

    assert len(PLAYBOOK_TOPICS) == 27
    pb_loc = get_playbook("i18n_market_localization")
    pb_ver = get_playbook("i18n_staging_verification")
    assert pb_loc["ok"] is True
    assert pb_ver["ok"] is True
    assert "wp_i18n_discover" in pb_loc["tools"]
    assert "wp_i18n_apply_staging" in pb_loc["tools"]
    assert "wp_i18n_verify_staging" in pb_ver["tools"]
    assert "wp_i18n_scan_assets" in pb_ver["tools"]

    assert select_playbooks("Kör wp_i18n_discover och totalöversätt azom.no till danska")[0]["topic"] == "i18n_market_localization"
    assert select_playbooks("Kör wp_i18n_verify_staging på staging.azom.dk för bokmålsläckage")[0]["topic"] == "i18n_staging_verification"


def test_i18n_tools_rbac_and_fail_closed_production_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)

    # Viewer (jonatan) may run read-only tools
    disc = tools.execute(
        "wp_i18n_discover",
        {"site_id": "mock-shop", "target_site_id": "mock-staging", "mode": "full"},
        actor="jonatan",
    )
    assert disc.data["ok"] is True
    assert disc.data["total_items"] > 0

    # Viewer (jonatan) is DENIED on all 3 execution tools
    for tool_name, args in (
        ("wp_i18n_plan_wave", {"site_id": "mock-staging", "source_site_id": "mock-shop"}),
        ("wp_i18n_run_wave", {"site_id": "mock-staging", "source_site_id": "mock-shop", "max_items": 5}),
        ("wp_i18n_apply_staging", {"site_id": "mock-staging", "job_id": "i18n-aaaaaaaaaaaa"}),
    ):
        denied = tools.execute(tool_name, args, actor="jonatan")
        assert denied.data["ok"] is False
        assert denied.data["error_class"] == "AccessDenied"

    # Even Oscar (WP_OPS_ADMIN) is HARD-BLOCKED from targeting production (mock-shop)
    for tool_name, args in (
        ("wp_i18n_plan_wave", {"site_id": "mock-shop", "source_site_id": "mock-shop"}),
        ("wp_i18n_run_wave", {"site_id": "mock-shop", "source_site_id": "mock-shop", "max_items": 5}),
        ("wp_i18n_apply_staging", {"site_id": "mock-shop", "job_id": "i18n-aaaaaaaaaaaa"}),
    ):
        refused = tools.execute(tool_name, args, actor="oscar")
        assert refused.data["ok"] is False
        assert refused.data["error_class"] == "ProductionWriteRefused"


def test_i18n_tools_end_to_end_staging_lifecycle_and_kill_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)

    # 1. Discover & scan assets (read-only)
    disc = tools.execute(
        "wp_i18n_discover",
        {"site_id": "mock-shop", "target_site_id": "mock-staging", "mode": "full"},
        actor="jonatan",
    )
    assert disc.data["ok"] is True
    assert disc.data["total_items"] > 0
    assert isinstance(disc.data["surface_counts"], dict)

    assets = tools.execute("wp_i18n_scan_assets", {"site_id": "mock-shop", "limit": 50}, actor="jonatan")
    assert assets.data["ok"] is True
    assert assets.data["total_scanned"] >= 0
    assert "flagged_count" in assets.data

    # 2. Plan wave on mock-staging (operator/agent allowed on staging)
    planned = tools.execute(
        "wp_i18n_plan_wave",
        {"site_id": "mock-staging", "source_site_id": "mock-shop", "mode": "full"},
        actor="agent",
    )
    assert planned.data["ok"] is True
    job_id = planned.data["job_id"]
    assert job_id.startswith("i18n-")
    assert planned.data["total_items"] > 0

    # 3. Run bounded wave on that exact job_id
    ran = tools.execute(
        "wp_i18n_run_wave",
        {"site_id": "mock-staging", "job_id": job_id, "max_items": 12},
        actor="agent",
    )
    assert ran.data["ok"] is True
    assert ran.data["job_id"] == job_id

    # 4. Status reflects job, wave 0, budget, and MarketSyncMap counts
    st = tools.execute(
        "wp_i18n_status",
        {"site_id": "mock-staging", "job_id": job_id},
        actor="jonatan",
    )
    assert st.data["ok"] is True
    assert st.data["job"]["job_id"] == job_id
    assert len(st.data["waves"]) >= 1
    assert "budget" in st.data
    assert st.data["market_sync_map"]["total_mappings"] >= 0

    # 5. Kill-switch blocks staging apply even in mock mode
    monkeypatch.setenv("AZOM_WP_I18N_KILL", "1")
    killed = tools.execute(
        "wp_i18n_apply_staging",
        {"site_id": "mock-staging", "job_id": job_id},
        actor="oscar",
    )
    assert killed.data["ok"] is False
    assert killed.data["error_class"] == "I18nKillSwitchActive"
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)

    # 6. Apply to staging succeeds and returns Change Vault batch_id
    applied = tools.execute(
        "wp_i18n_apply_staging",
        {"site_id": "mock-staging", "job_id": job_id, "source_host": "azom.no"},
        actor="oscar",
    )
    assert applied.data["ok"] is True
    assert str(applied.data.get("batch_id") or "").startswith("i18nb-")
    assert applied.data["environment"] == "staging"

    # 7. Closed-loop staging verification returns SiteReadinessReport
    verified = tools.execute(
        "wp_i18n_verify_staging",
        {"site_id": "mock-staging", "job_id": job_id, "source_host": "azom.no"},
        actor="jonatan",
    )
    assert verified.data["ok"] is True
    assert isinstance(verified.data["readiness_score"], (int, float))
    assert "coverage_pct" in verified.data
    assert "next_wave_items" in verified.data

    # 8. Autonomous multi-wave orchestration via wp_i18n_run_wave
    auto = tools.execute(
        "wp_i18n_run_wave",
        {
            "site_id": "mock-staging",
            "source_site_id": "mock-shop",
            "apply_to_staging": True,
            "max_waves": 2,
            "max_items": 8,
            "target_readiness_score": 95.0,
        },
        actor="oscar",
    )
    assert auto.data["ok"] is True
    assert auto.data["apply_to_staging"] is True
    assert auto.data["waves_executed"] >= 1
    assert str(auto.data["job_id"]).startswith("i18n-")


def test_i18n_cli_wave_b_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. i18n discover (read-only, jonatan allowed)
    code, disc = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "i18n",
            "discover",
            "--source-site",
            "mock-shop",
            "--target-site",
            "mock-staging",
            "--mode",
            "full",
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code == 0
    assert disc["ok"] is True
    assert disc["total_items"] > 0

    # 2. i18n orchestrate (viewer jonatan denied)
    code_deny, deny_res = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "i18n",
            "orchestrate",
            "--source-site",
            "mock-shop",
            "--target-site",
            "mock-staging",
            "--max-waves",
            "1",
            "--max-items",
            "6",
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code_deny == 1
    assert deny_res["ok"] is False

    # 3. i18n orchestrate --apply-staging targeting production mock-shop -> fail-closed!
    code_prod, prod_res = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "i18n",
            "orchestrate",
            "--source-site",
            "mock-shop",
            "--target-site",
            "mock-shop",
            "--apply-staging",
            "--max-waves",
            "1",
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code_prod == 1
    assert prod_res["ok"] is False

    # 4. i18n orchestrate --apply-staging on mock-staging -> succeeds
    code_orch, orch = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "i18n",
            "orchestrate",
            "--source-site",
            "mock-shop",
            "--target-site",
            "mock-staging",
            "--mode",
            "full",
            "--apply-staging",
            "--max-waves",
            "2",
            "--target-readiness",
            "95.0",
            "--max-items",
            "8",
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code_orch == 0
    assert orch["ok"] is True
    job_id = orch["job_id"]
    assert job_id.startswith("i18n-")

    # 5. i18n apply-staging --dry-run on mock-staging
    code_app, app = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "i18n",
            "apply-staging",
            "--site",
            "mock-staging",
            "--job",
            job_id,
            "--source-site",
            "mock-shop",
            "--dry-run",
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code_app == 0
    assert app["ok"] is True
    assert app["dry_run"] is True

    # 6. i18n apply-staging targeting production mock-shop -> fail-closed!
    code_app_prod, app_prod = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "i18n",
            "apply-staging",
            "--site",
            "mock-shop",
            "--job",
            job_id,
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code_app_prod == 1
    assert app_prod["ok"] is False

    # 7. i18n verify-staging on mock-staging
    code_ver, ver = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "i18n",
            "verify-staging",
            "--site",
            "mock-staging",
            "--source-site",
            "mock-shop",
            "--job",
            job_id,
        ],
        tmp_path,
        monkeypatch,
        capsys,
    )
    assert code_ver == 0
    assert ver["ok"] is True
    assert isinstance(ver["readiness_score"], (int, float))
