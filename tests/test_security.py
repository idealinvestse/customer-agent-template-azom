"""Security validation tests."""

import pytest

from ecom_ops.security import (
    SECRET_ENV_KEYS,
    SecurityError,
    assert_no_path_traversal,
    is_critical_ssh_command,
    is_ssh_allowlisted,
    redact_secrets,
    validate_email,
    validate_order_id,
    validate_order_status,
    validate_site,
)


def test_validate_order_id_ok():
    assert validate_order_id("1001") == "1001"
    assert validate_order_id(42) == "42"


def test_validate_order_id_bad():
    with pytest.raises(SecurityError):
        validate_order_id("abc")
    with pytest.raises(SecurityError):
        validate_order_id("../etc/passwd")


def test_validate_order_status():
    assert validate_order_status("Completed") == "completed"
    with pytest.raises(SecurityError):
        validate_order_status("shipped-yesterday")


def test_validate_site_and_email():
    assert validate_site("azom") == "azom"
    with pytest.raises(SecurityError):
        validate_site("../x")
    assert validate_email("a@b.co") == "a@b.co"
    with pytest.raises(SecurityError):
        validate_email("not-an-email")


def test_ssh_allowlist_and_critical():
    assert is_ssh_allowlisted("uptime")
    assert is_ssh_allowlisted("df -h")
    assert is_critical_ssh_command("rm -rf /")
    assert is_critical_ssh_command("sed -i 's/a/b/' file.php")
    assert is_critical_ssh_command("vim wp-config.php")
    assert not is_critical_ssh_command("uptime")


def test_redact_secrets():
    payload = {"token": "abc", "nested": {"api_key": "x", "ok": 1}}
    red = redact_secrets(payload)
    assert red["token"] == "***REDACTED***"
    assert red["nested"]["api_key"] == "***REDACTED***"
    assert red["nested"]["ok"] == 1


def test_redact_secrets_google_gsc_and_dynamic_wp_woo_env_values(monkeypatch):
    for key in (
        "WORDPRESS_APP_PASSWORD",
        "GOOGLE_ADS_DEVELOPER_TOKEN",
        "GOOGLE_OAUTH_ACCESS_TOKEN",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GSC_OAUTH_CLIENT_SECRET",
        "GSC_OAUTH_ACCESS_TOKEN",
        "GSC_OAUTH_REFRESH_TOKEN",
    ):
        assert key in SECRET_ENV_KEYS

    monkeypatch.setenv("GOOGLE_ADS_DEVELOPER_TOKEN", "dev_token_secret_xyz")
    monkeypatch.setenv("GSC_OAUTH_ACCESS_TOKEN", "gsc_access_secret_123")
    monkeypatch.setenv("GOOGLE_OAUTH_REFRESH_TOKEN", "google_refresh_secret_456")
    monkeypatch.setenv("WP_SECRET_AZOM_NO", "azom:wp_app_pw_98765432")
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO", "bridge_hmac_secret_abcdef")
    monkeypatch.setenv("WOO_SECRET_AZOM_NO", "ck_1234567890abcdef:cs_fedcba0987654321")
    monkeypatch.setenv("GSC_OAUTH_CLIENT_ID", "public-client-id-12345")

    dict_red = redact_secrets(
        (
            {"GOOGLE_ADS_DEVELOPER_TOKEN": "raw-dev-val", "wp_bridge_secret_custom": "raw-bridge"},
            {"GSC_OAUTH_CLIENT_ID": "public-client-id-12345"},
        )
    )
    assert dict_red[0]["GOOGLE_ADS_DEVELOPER_TOKEN"] == "***REDACTED***"
    assert dict_red[0]["wp_bridge_secret_custom"] == "***REDACTED***"
    assert dict_red[1]["GSC_OAUTH_CLIENT_ID"] == "public-client-id-12345"

    raw_msg = (
        "upstream failed with dev_token_secret_xyz and gsc_access_secret_123 and "
        "google_refresh_secret_456 plus wp_app_pw_98765432, bridge_hmac_secret_abcdef, "
        "cs_fedcba0987654321; client=public-client-id-12345"
    )
    scrubbed = redact_secrets(raw_msg)
    for secret in (
        "dev_token_secret_xyz",
        "gsc_access_secret_123",
        "google_refresh_secret_456",
        "wp_app_pw_98765432",
        "bridge_hmac_secret_abcdef",
        "cs_fedcba0987654321",
    ):
        assert secret not in scrubbed
    assert "public-client-id-12345" in scrubbed


def test_security_validators_reject_non_str_and_drive_relative_paths():
    for fn, bad in (
        (validate_order_status, None),
        (validate_site, 123),
        (validate_email, None),
        (assert_no_path_traversal, None),
        (assert_no_path_traversal, "C:relative.txt"),
    ):
        with pytest.raises(SecurityError):
            fn(bad)
    assert is_ssh_allowlisted(None) is False  # type: ignore[arg-type]
    assert is_critical_ssh_command(None) is True  # type: ignore[arg-type]


def test_drive_relative_input_is_rejected_with_an_active_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_WORKSPACE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for name in ("C:inside.txt", "z:other.txt", "D:"):
        with pytest.raises(SecurityError):
            assert_no_path_traversal(name)
    assert assert_no_path_traversal("src/app.py") == "src/app.py"
    local = str(tmp_path / "inside.txt")
    assert assert_no_path_traversal(local) == local
