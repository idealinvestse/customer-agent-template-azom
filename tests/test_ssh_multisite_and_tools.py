"""Tests for multi-site SSH/SFTP hardening, wp_vps_health, and bot /health."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ecom_ops.actions.ssh_ops import SSHOpsService
from ecom_ops.bot.openclaw_commands import CommandContext, cmd_health
from ecom_ops.escalation import EscalationService
from ecom_ops.integrations.ssh import _has_exact_host_pin, resolve_ssh_target
from ecom_ops.security import SSH_ALLOWLIST
from ecom_ops.telemetry import Telemetry
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.ssh_settings import SettingsRejected, describe_deploy_ssh, save_deploy_ssh
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService
from ecom_ops.wp_ops.tools.components import _should_bridge_fallback


class _Store:
    def get(self, _chat_id: int | str) -> dict:
        return {}


def test_resolve_ssh_target_multisite_env_and_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SSH_USER", "azom-ssh-reader")
    monkeypatch.setenv("SSH_HOST", "135.181.45.193")
    monkeypatch.setenv("SSH_HOST_AZOM_DK", "37.27.213.76")
    monkeypatch.setenv("SSH_IDENTITY_FILE_AZOM_DK", "/var/lib/azom/ssh-health-keys/azom-dk")

    dk = resolve_ssh_target(site="azom-dk", data_dir=tmp_path)
    assert dk["host"] == "37.27.213.76"
    assert dk["identity_file"] == "/var/lib/azom/ssh-health-keys/azom-dk"
    assert dk["user"] == "azom-ssh-reader"

    (tmp_path / "ssh-health-keys").mkdir(parents=True)
    no_key = tmp_path / "ssh-health-keys" / "azom-no"
    no_key.write_text("dummy\n", encoding="utf-8")
    (tmp_path / "wp_ssh.json").write_text(
        json.dumps({"sites": {"azom-no": {"ssh_host": "198.51.100.10"}}}),
        encoding="utf-8",
    )
    monkeypatch.delenv("SSH_HOST_AZOM_NO", raising=False)
    no_target = resolve_ssh_target(site="azom-no", data_dir=tmp_path)
    assert no_target["host"] == "198.51.100.10"
    assert no_target["identity_file"] == str(no_key.resolve())


def test_has_exact_host_pin_supports_multiple_hosts_and_fails_closed(tmp_path: Path) -> None:
    kh = tmp_path / "known_hosts"
    kh.write_text(
        "# azom servers\n"
        "135.181.45.193 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyNo\n"
        "37.27.213.76 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyDk\n",
        encoding="utf-8",
    )
    assert _has_exact_host_pin(kh, "135.181.45.193", 22) is True
    assert _has_exact_host_pin(kh, "37.27.213.76", 22) is True
    assert _has_exact_host_pin(kh, "192.0.2.99", 22) is False

    # Wildcard or hashed line must fail closed for all hosts
    kh.write_text(
        "*.azom.no ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyNo\n"
        "37.27.213.76 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyDk\n",
        encoding="utf-8",
    )
    assert _has_exact_host_pin(kh, "37.27.213.76", 22) is False


def test_ssh_allowlist_and_escalation_redaction(tmp_path: Path, ssh_client) -> None:
    for svc_cmd in (
        "systemctl is-active php8.2-fpm",
        "systemctl is-active php8.3-fpm",
        "systemctl is-active php8.4-fpm",
        "systemctl is-active apache2",
        "systemctl is-active redis-server",
    ):
        assert svc_cmd in SSH_ALLOWLIST

    esc = EscalationService(store_path=tmp_path / "esc.jsonl", notifiers=[])
    tel = Telemetry(path=tmp_path / "tel.jsonl")
    svc = SSHOpsService(client=ssh_client, telemetry=tel, escalation=esc)
    res = svc.run("cat /var/www/wp-config.php", site="azom-dk", actor="oscar")
    assert not res.ok
    assert res.escalated
    records = (tmp_path / "esc.jsonl").read_text(encoding="utf-8").splitlines()
    payload = json.loads(records[-1])
    details = payload["details"]
    assert "command" not in details
    assert "command_sha256" in details


def test_should_bridge_fallback_matches_actual_sftp_errors() -> None:
    for err in ("SshIdentityMissing", "SshHostKeyMissing", "SshFailed", "SshAuthenticationFailed"):
        assert _should_bridge_fallback(WpOpsResult(False, "fail", {"error_class": err})) is True


def test_deploy_ssh_describe_and_user_rotation_policy(tmp_path: Path) -> None:
    site = Site(
        id="azom-dk",
        display_name="Azom DK",
        canonical_url="https://azom.dk",
        environment="production",
        business_owner="Azom",
        hosting_provider="hetzner",
        wordpress_version="",
        php_version="",
        woocommerce=True,
        critical_urls=("https://azom.dk/",),
        maintenance_window="not agreed",
        secret_ref="WP_SECRET_AZOM_DK",
        capabilities={},
        alert_confirmations=2,
        check_interval_seconds=300,
        timeout_seconds=10,
        dedupe_window_seconds=30,
        retention_days=30,
        alert_owner="oscar",
        files_root="/var/www/azom.dk",
        ssh_host="37.27.213.76",
    )
    key1 = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
        "QyNTUxOQAAACBmockkeyone000000000000000000000000000001\n"
        "-----END OPENSSH PRIVATE KEY-----"
    )
    host_pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    save_deploy_ssh(
        tmp_path,
        site,
        deploy_ssh_user="azom-wp-deployer",
        host_public_key=host_pub,
        private_key=key1,
    )
    view = describe_deploy_ssh(site, tmp_path, include_paths=True)
    assert view["host_public_key"] == host_pub
    assert view["host_key_fingerprint"].startswith("SHA256:")
    assert view["overlay_error"] == ""

    # Rotating deploy_ssh_user without supplying a fresh key must be refused
    with pytest.raises(SettingsRejected):
        save_deploy_ssh(
            tmp_path,
            site,
            deploy_ssh_user="azom-alt-wp-deployer",
        )

    # Corrupt deploy overlay surfaces overlay_error cleanly
    (tmp_path / "wp_deploy_ssh.json").write_text("{bad json", encoding="utf-8")
    corrupt_view = describe_deploy_ssh(site, tmp_path, include_paths=False)
    assert corrupt_view["host_public_key"] == ""
    assert corrupt_view["overlay_error"]


def test_staging_promotion_unprovisioned_reason_uses_site_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.delenv("WP_BRIDGE_SECRET_MOCK_STAGING", raising=False)
    monkeypatch.delenv("WP_BRIDGE_SECRET_AZOM_DK_STAGING", raising=False)

    _svc = WpOpsService(data_dir=tmp_path)
    promo = StagingPromotionService(data_dir=tmp_path)
    status = promo.staging_status("azom-dk", actor="jonatan")
    assert status.ok is True
    reason = status.data["unprovisioned_reason"]
    assert reason == "missing_staging_bridge_secret:WP_BRIDGE_SECRET_AZOM_DK_STAGING"
    assert "Site(" not in reason


def test_wp_vps_health_tool_and_bot_cmd_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path))

    out = tools.execute("wp_vps_health", {"site_id": "mock-shop"}, actor="jonatan")
    assert out.data["ok"] is True
    assert out.data["site_id"] == "mock-shop"
    assert out.data["provenance"] == "mock"
    assert len(out.data["checks"]) == 4
    assert all(c["ok"] for c in out.data["checks"])

    # Viewer/agent allowed, unknown/denied actor blocked
    denied = tools.execute("wp_vps_health", {"site_id": "mock-shop"}, actor="anonymous_guest")
    assert denied.data["ok"] is False
    assert denied.data["error_class"] == "AccessDenied"

    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:jonatan")
    ctx = CommandContext(
        chat_id=100,
        text="/health azom-dk",
        args="azom-dk",
        store=_Store(),
        channel="telegram",
    )
    reply = cmd_health(ctx)
    assert "SSH health (azom-dk):" in reply
    assert "load" in reply
    assert "used" in reply
