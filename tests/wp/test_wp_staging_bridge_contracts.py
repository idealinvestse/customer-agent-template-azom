"""Contract, packaging, static security, and PHP runtime tests for Bridge v2.2.0 and azom-staging-guard."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BRIDGE_DIR = _REPO_ROOT / "wordpress-plugin" / "azom-ops-bridge"
_GUARD_FILE = _REPO_ROOT / "wordpress-plugin" / "azom-staging-guard" / "azom-staging-guard.php"


def _load_bridge_builder() -> Any:
    spec = importlib.util.spec_from_file_location(
        "build_wp_bridge_plugin",
        _REPO_ROOT / "bin" / "build-wp-bridge-plugin.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _find_php_binary() -> Path | None:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        pinned = Path(local_app_data) / "azom" / "wp-runtime" / "php" / "php.exe"
        try:
            if pinned.is_file():
                return pinned
        except OSError:
            pass
    which_php = shutil.which("php")
    return Path(which_php) if which_php else None


def test_bridge_v220_packager_includes_staging_class_and_excludes_mu_guard() -> None:
    mod = _load_bridge_builder()
    assert mod.expected_bridge_version() == "2.3.0"

    check = mod.validate_plugin_source()
    assert check["ok"] is True
    assert check["version"] == "2.3.0"
    assert check["php_files"] == 13

    raw_zip, meta = mod.build_plugin_zip_bytes()
    assert meta["ok"] is True
    assert meta["version"] == "2.3.0"
    assert meta["schema_version"] == 2
    assert meta["php_files"] == 13
    assert "azom-ops-bridge/includes/class-staging.php" in meta["files"]
    assert "azom-ops-bridge/includes/class-i18n.php" in meta["files"]
    assert not any("azom-staging-guard" in entry for entry in meta["files"])

    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        assert zf.testzip() is None
        manifest = json.loads(zf.read("azom-ops-bridge/manifest.json").decode("utf-8"))
        assert manifest["version"] == "2.3.0"
        assert manifest["schema_version"] == 2
        files_sha = manifest["files_sha256"]
        assert "includes/class-staging.php" in files_sha
        assert "includes/class-i18n.php" in files_sha
        for rel, digest in files_sha.items():
            actual = hashlib.sha256(zf.read(f"azom-ops-bridge/{rel}")).hexdigest()
            assert actual == digest

    pkg = mod.package_metadata()
    assert pkg["version"] == "2.3.0"
    assert pkg["versioned_filename"] == "azom-ops-bridge-2.3.0.zip"
    assert pkg["schema_version"] == 2
    assert pkg["php_files"] == 13


def test_bridge_v220_php_contracts_routes_health_and_staging_class() -> None:
    main_php = (_BRIDGE_DIR / "azom-ops-bridge.php").read_text(encoding="utf-8")
    health_php = (_BRIDGE_DIR / "includes" / "class-health.php").read_text(encoding="utf-8")
    staging_php = (_BRIDGE_DIR / "includes" / "class-staging.php").read_text(encoding="utf-8")
    snapshots_php = (_BRIDGE_DIR / "includes" / "class-snapshots.php").read_text(encoding="utf-8")
    ops_php = (_BRIDGE_DIR / "includes" / "class-ops.php").read_text(encoding="utf-8")
    readme_txt = (_BRIDGE_DIR / "readme.txt").read_text(encoding="utf-8")

    assert "Version:     2.3.0" in main_php
    assert "define('AZOM_OPS_BRIDGE_VERSION', '2.3.0');" in main_php
    assert "Stable tag: 2.3.0" in readme_txt
    assert "includes/class-staging.php" in main_php
    assert "'/staging/safety'" in main_php
    assert "'/files/manifest'" in main_php
    assert "'/pages/upsert'" in main_php
    assert "maybe_output_page_css" in main_php

    for field in ("wp_environment_type", "bridge_env", "home_host"):
        assert f"'{field}'" in health_php
    for cap in ("staging_safety", "files_manifest", "pages_upsert"):
        assert f"'{cap}'" in health_php

    for code in (
        "not_staging_environment",
        "search_engines_not_blocked",
        "outbound_mail_not_sunk",
        "live_payment_gateways_active",
        "active_woo_webhooks",
        "prod_publish_requires_explicit_flag",
        "page_drift_detected",
        "invalid_page_css",
        "validate_page_css",
        "_azom_page_css",
        "_wp_page_template",
        "'created'",
        "'before'",
    ):
        assert code in staging_php

    # Regression (#40 #10c): never trust generic has_filter('pre_wp_mail') for mail_sink_active.
    staging_code_no_comments = "\n".join(
        line for line in staging_php.splitlines() if not line.lstrip().startswith("//")
    )
    assert "has_filter('pre_wp_mail')" not in staging_code_no_comments
    assert "AZOM_STAGING_MAIL_SINK" in staging_php

    # Expanded Nordic/Woo payment gateways and test-mode flags in class-staging.php.
    for gw_id in (
        "kco",
        "klarna_payments",
        "vipps",
        "stripe",
        "svea_checkout",
        "paypal",
        "ppcp-gateway",
        "dibs_easy",
        "nets_easy",
        "woocommerce_payments",
    ):
        assert f"'{gw_id}'" in staging_php
    for flag in (
        "testmode",
        "sandbox",
        "sandbox_on",
        "developermode",
        "testmode_no",
        "testmode_se",
        "testmode_fi",
        "testmode_dk",
    ):
        assert f"'{flag}'" in staging_php

    # Loopback probe override in class-ops.php and page snapshot rollback in class-snapshots.php.
    assert "AZOM_BRIDGE_PROBE_BASE_URL" in ops_php
    assert "resolve_probe_base_url" in ops_php
    assert "rollback_page_snapshot" in snapshots_php
    assert "wp_trash_post" in snapshots_php


def test_staging_guard_mu_plugin_static_security_and_hooks() -> None:
    mod = _load_bridge_builder()
    assert _GUARD_FILE.is_file(), f"Missing staging guard MU-plugin: {_GUARD_FILE}"
    src = _GUARD_FILE.read_text(encoding="utf-8")

    # Must have ABSPATH guard and zero banned PHP functions.
    assert mod._ABSPATH_RE.search(src) is not None
    code_only = mod._strip_php_comments_and_strings(src)
    assert mod._BANNED_PHP_RE.search(code_only) is None

    # Fail-safe activation gate & defined constants.
    assert "wp_get_environment_type() === 'staging'" in src
    assert "AZOM_STAGING_GUARD_FORCE" in src
    assert "AZOM_STAGING_GUARD_ACTIVE" in src
    assert "AZOM_STAGING_MAIL_SINK" in src
    assert "AZOM_STAGING_ALLOWED_GATEWAYS" in src

    # Required hooks and staging banner text.
    for token in (
        "pre_wp_mail",
        "woocommerce_mail_callback",
        "woocommerce_webhook_should_deliver",
        "woocommerce_available_payment_gateways",
        "pre_option_blog_public",
        "robots_txt",
        "send_headers",
        "X-Robots-Tag: noindex, nofollow, noarchive",
        "admin_bar_menu",
        "STAGING-KOPIA — Ej produktion",
    ):
        assert token in src

    for gw_id in (
        "kco",
        "klarna_payments",
        "vipps",
        "stripe",
        "svea_checkout",
        "paypal",
        "ppcp-gateway",
        "dibs_easy",
        "nets_easy",
        "woocommerce_payments",
    ):
        assert f"'{gw_id}'" in src
    for flag in (
        "testmode",
        "sandbox",
        "sandbox_on",
        "developermode",
        "testmode_no",
        "testmode_se",
        "testmode_fi",
        "testmode_dk",
    ):
        assert f"'{flag}'" in src


def test_php_runtime_lint_and_unit_suite_when_php_available() -> None:
    php_bin = _find_php_binary()
    if php_bin is None:
        return

    php_targets = sorted(_BRIDGE_DIR.rglob("*.php")) + [_GUARD_FILE]
    for pf in php_targets:
        proc = subprocess.run(
            [str(php_bin), "-l", str(pf)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"php -l failed on {pf}: {proc.stderr or proc.stdout}"

    suite = subprocess.run(
        [str(php_bin), str(_REPO_ROOT / "tests" / "php" / "run_tests.php")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert suite.returncode == 0, f"PHP test suite failed:\n{suite.stdout}\n{suite.stderr}"
    assert "0 failed" in suite.stdout


def test_bridge_client_pages_upsert_and_retry_classification(monkeypatch) -> None:
    import pytest

    from ecom_ops.integrations.wp import bridge_client as bc

    tr = bc.InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    client = bc.WpBridgeClient(site_id="mock-staging", transport=tr)

    with pytest.raises(bc.BridgeError) as missing_exc:
        client.pages_upsert(slug="missing", title="Missing", content="<p>x</p>", page_id=9999)
    assert missing_exc.value.status == 404
    assert missing_exc.value.error_code == "page_not_found"

    with pytest.raises(bc.BridgeError) as bad_css_exc:
        client.pages_upsert(slug="bad-css", title="Bad CSS", content="<p>x</p>", page_css="</style><script>alert(1)</script>")
    assert bad_css_exc.value.status == 400
    assert bad_css_exc.value.error_code == "invalid_page_css"

    with pytest.raises(bc.BridgeError) as bad_timeout:
        bc.PinnedBridgeHttpTransport(base_url="https://azom.no", secret="s" * 40, timeout=0)
    assert bad_timeout.value.error_code == "invalid_timeout"

    http_tr = bc.PinnedBridgeHttpTransport(base_url="https://azom.no", secret="s" * 40)
    monkeypatch.setattr(
        bc,
        "pinned_https_request",
        lambda *_a, **_kw: (429, {}, b'{"code":"rate_limited","message":"Too many requests"}', "https://azom.no"),
    )
    with pytest.raises(bc.BridgeError) as rl_exc:
        http_tr.call("GET", "/azom-ops/v1/health")
    assert rl_exc.value.status == 429
    assert rl_exc.value.retryable is True

    monkeypatch.setattr(
        bc,
        "pinned_https_request",
        lambda *_a, **_kw: (429, {}, b"<html>Too Many Requests</html>", "https://azom.no"),
    )
    with pytest.raises(bc.BridgeError) as rl_html_exc:
        http_tr.call("GET", "/azom-ops/v1/health")
    assert rl_html_exc.value.error_code == "invalid_json_response"
    assert rl_html_exc.value.retryable is True


def test_find_php_binary_handles_restricted_localappdata(monkeypatch) -> None:
    def _deny(self: Path) -> bool:
        raise PermissionError("access denied")

    monkeypatch.setenv("LOCALAPPDATA", "C:/restricted")
    monkeypatch.setattr(Path, "is_file", _deny)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert _find_php_binary() is None
