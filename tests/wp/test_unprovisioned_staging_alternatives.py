"""Offline tests for suggesting active provisioned staging sites on unprovisioned errors."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _helpers import REPO_ROOT

from ecom_ops.bot.wp_handlers import handle_wp_staging_command
from ecom_ops.bot.wp_turn import WpTurnState, append_wp_context_blocks
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.bridge import (
    append_unprovisioned_staging_hint_sv,
    format_provisioned_staging_alternatives_sv,
    handle_bridge_health,
    handle_staging_status,
    list_provisioned_staging_sites,
)
from ecom_ops.wp_ops.tools.progress import format_file_results_sv
from ecom_ops.wp_ops.tools.types import ToolContext


def _write_multi_market_registry(path: Path) -> Path:
    path.write_text(
        """
sites:
  - id: azom-no
    display_name: Azom Norge (azom.no)
    canonical_url: https://azom.no
    critical_urls:
      - https://azom.no/
    environment: production
    staging_site_id: azom-no-staging
    market: no
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: ""
    php_version: ""
    woocommerce: true
    maintenance_window: "not agreed"
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 300
    timeout_seconds: 10
    dedupe_window_seconds: 30
    secret_ref: WP_SECRET_AZOM_NO
    capabilities:
      hosting_api: unknown
      wp_cli: unknown
      staging: unknown
      backup: unknown
      restore: unknown
      uptime: unknown
      security_scanner: unknown
  - id: azom-no-staging
    display_name: Azom Norge Staging (staging.azom.no)
    canonical_url: https://staging.azom.no
    critical_urls:
      - https://staging.azom.no/
    environment: staging
    production_site_id: azom-no
    market: no
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: ""
    php_version: ""
    woocommerce: true
    maintenance_window: "not agreed"
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 300
    timeout_seconds: 10
    dedupe_window_seconds: 30
    secret_ref: WP_SECRET_AZOM_NO_STAGING
    capabilities:
      hosting_api: unknown
      wp_cli: unknown
      staging: unknown
      backup: unknown
      restore: unknown
      uptime: unknown
      security_scanner: unknown
  - id: azom-dk
    display_name: Azom Danmark (azom.dk)
    canonical_url: https://azomdk.staging.intelliserve.se
    critical_urls:
      - https://azomdk.staging.intelliserve.se/
    environment: production
    production_ready: false
    staging_site_id: azom-dk-staging
    market: dk
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: ""
    php_version: ""
    woocommerce: true
    maintenance_window: "not agreed"
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 300
    timeout_seconds: 10
    dedupe_window_seconds: 30
    secret_ref: WP_SECRET_AZOM_DK
    capabilities:
      hosting_api: unknown
      wp_cli: unknown
      staging: unknown
      backup: unknown
      restore: unknown
      uptime: unknown
      security_scanner: unknown
  - id: azom-dk-staging
    display_name: Azom Danmark Staging (azomdk.staging.intelliserve.se)
    canonical_url: https://azomdk.staging.intelliserve.se
    critical_urls:
      - https://azomdk.staging.intelliserve.se/
    environment: staging
    production_site_id: azom-dk
    market: dk
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: ""
    php_version: ""
    woocommerce: true
    maintenance_window: "not agreed"
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 300
    timeout_seconds: 10
    dedupe_window_seconds: 30
    secret_ref: WP_SECRET_AZOM_DK_STAGING
    capabilities:
      hosting_api: unknown
      wp_cli: unknown
      staging: unknown
      backup: unknown
      restore: unknown
      uptime: unknown
      security_scanner: unknown
""".lstrip(),
        encoding="utf-8",
    )
    return path


def _configure_live_dk_only_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for src in (REPO_ROOT / "config").glob("*.yaml"):
        if src.name.startswith("wp_sites"):
            continue
        (cfg_dir / src.name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    reg = _write_multi_market_registry(cfg_dir / "wp_sites.yaml")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_DK", "d" * 64)
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_DK_STAGING", "s" * 64)
    monkeypatch.delenv("WP_BRIDGE_SECRET_AZOM_NO_STAGING", raising=False)
    monkeypatch.delenv("WP_SECRET_AZOM_NO_STAGING", raising=False)
    clear_rbac_cache()
    return reg


def test_list_provisioned_staging_sites_live_mode_and_secret_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _configure_live_dk_only_env(monkeypatch, tmp_path)

    sites = list_provisioned_staging_sites(
        exclude_site_ids={"azom-no-staging"},
        registry_path=reg,
    )
    assert len(sites) == 1
    assert sites[0]["site_id"] == "azom-dk-staging"
    assert sites[0]["canonical_url"] == "https://azomdk.staging.intelliserve.se"
    assert "ssss" not in str(sites)
    assert "dddd" not in str(sites)

    excluded = list_provisioned_staging_sites(
        exclude_site_ids={"azom-dk-staging"},
        registry_path=reg,
    )
    assert excluded == []

    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "0")
    assert list_provisioned_staging_sites(registry_path=reg) == []


def test_format_provisioned_staging_alternatives_sv_single_multiple_and_empty() -> None:
    assert format_provisioned_staging_alternatives_sv([]) == ""
    assert format_provisioned_staging_alternatives_sv([{"canonical_url": "https://x.test"}]) == ""

    single = format_provisioned_staging_alternatives_sv(
        [{"site_id": "azom-dk-staging", "canonical_url": "https://azomdk.staging.intelliserve.se"}]
    )
    assert "en annan aktiv staging-sajt finns redo" in single
    assert "`azom-dk-staging` (https://azomdk.staging.intelliserve.se)" in single
    assert "/reset" in single

    multi = format_provisioned_staging_alternatives_sv(
        [
            {"site_id": "azom-dk-staging", "canonical_url": "https://azomdk.staging.intelliserve.se"},
            {"site_id": "mock-staging", "canonical_url": ""},
        ]
    )
    assert "andra aktiva staging-sajter som är redo" in multi
    assert "`azom-dk-staging` (https://azomdk.staging.intelliserve.se)" in multi
    assert "`mock-staging`" in multi


def test_append_unprovisioned_staging_hint_sv_idempotent_and_noop_for_provisioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _configure_live_dk_only_env(monkeypatch, tmp_path)

    base_reply = "WordPress-bryggan för staging.azom.no är inte konfigurerad (`BridgeUnconfigured`)."
    hinted = append_unprovisioned_staging_hint_sv(
        base_reply,
        site_id="azom-no-staging",
        registry_path=reg,
    )
    assert hinted != base_reply
    assert "`azom-dk-staging` (https://azomdk.staging.intelliserve.se)" in hinted

    assert (
        append_unprovisioned_staging_hint_sv(hinted, site_id="azom-no-staging", registry_path=reg)
        == hinted
    )

    already_host = "Menade du azomdk.staging.intelliserve.se?"
    assert (
        append_unprovisioned_staging_hint_sv(
            already_host, site_id="azom-no-staging", registry_path=reg
        )
        == already_host
    )

    assert (
        append_unprovisioned_staging_hint_sv(
            "Kunde inte läsa just den här sidan.", site_id="azom-dk-staging", registry_path=reg
        )
        == "Kunde inte läsa just den här sidan."
    )


def test_handle_bridge_health_unconfigured_includes_alternative_staging_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _configure_live_dk_only_env(monkeypatch, tmp_path)
    svc = WpOpsService(registry_path=reg, data_dir=tmp_path / "data")
    tools = WpAgentTools(service=svc)
    ctx = ToolContext(actor="oscar", site_id="azom-no-staging")

    out = handle_bridge_health(tools, ctx, {})
    assert out.data["ok"] is False
    assert out.data["error_class"] == "BridgeUnconfigured"
    assert out.data["available_staging_sites"] == [
        {
            "site_id": "azom-dk-staging",
            "canonical_url": "https://azomdk.staging.intelliserve.se",
            "display_name": "Azom Danmark Staging (azomdk.staging.intelliserve.se)",
            "market": "dk",
        }
    ]
    assert "azom-dk-staging" in out.data["alternative_staging_hint_sv"]


def test_handle_staging_status_unprovisioned_includes_alternative_staging_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _configure_live_dk_only_env(monkeypatch, tmp_path)
    svc = WpOpsService(registry_path=reg, data_dir=tmp_path / "data")
    tools = WpAgentTools(service=svc)
    ctx = ToolContext(actor="oscar", site_id="azom-no-staging")

    out = handle_staging_status(tools, ctx, {})
    assert out.data["ok"] is True
    assert out.data["staging_mirror_state"] == "unprovisioned"
    assert out.data["available_staging_sites"][0]["site_id"] == "azom-dk-staging"
    assert "https://azomdk.staging.intelliserve.se" in out.data["alternative_staging_hint_sv"]


def test_format_file_results_sv_surfaces_alternative_staging_hint() -> None:
    hint = format_provisioned_staging_alternatives_sv(
        [{"site_id": "azom-dk-staging", "canonical_url": "https://azomdk.staging.intelliserve.se"}]
    )
    rendered = format_file_results_sv(
        [
            {
                "ok": False,
                "site_id": "azom-no-staging",
                "error_class": "BridgeUnconfigured",
                "alternative_staging_hint_sv": hint,
            },
            {
                "ok": True,
                "site_id": "azom-no-staging",
                "staging_mirror_state": "unprovisioned",
                "staging_url": "https://staging.azom.no",
                "alternative_staging_hint_sv": hint,
            },
        ],
        "Kontrollen blockerades.",
    )
    assert "staging.azom.no" in rendered
    assert "`azom-dk-staging` (https://azomdk.staging.intelliserve.se)" in rendered


def test_append_wp_context_blocks_injects_alternatives_for_unprovisioned_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_live_dk_only_env(monkeypatch, tmp_path)
    state = WpTurnState(
        wp_ops_context={"site_id": "azom-no-staging"},
        has_wp_site_context=True,
        prior_active_review=None,
        explicit_site_id="",
        site_id="azom-no-staging",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=False,
        has_vision_wp_intent=False,
        inbound_images=[],
        valid_images=[],
        auto_attached_images=False,
        active_wp_review_out=None,
        clarify_ctx_wp_code=False,
        clarify_ctx_wp_drift=False,
        has_wp_code_intent=True,
        has_wp_drift_intent=False,
        prompt_mode="chat_wp_file",
        default_profile_id="wp_coder",
    )

    out_block = append_wp_context_blocks("", state)
    assert "azom-dk-staging (https://azomdk.staging.intelliserve.se)" in out_block
    assert "Byt ALDRIG sajt automatiskt" in out_block


def test_handle_wp_staging_command_unprovisioned_includes_active_staging_alternative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _configure_live_dk_only_env(monkeypatch, tmp_path)
    orig_init = WpOpsService.__init__

    def _patched_init(self: WpOpsService, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("registry_path", reg)
        kwargs.setdefault("data_dir", tmp_path / "data")
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(WpOpsService, "__init__", _patched_init)

    fake_handler = SimpleNamespace(sessions={})
    reply = handle_wp_staging_command(fake_handler, "123", "oscar", ["/wp", "azom-no-staging"])
    assert "LIVE · staging ej provisionerad" in reply.text
    assert "`azom-dk-staging` (https://azomdk.staging.intelliserve.se)" in reply.text
