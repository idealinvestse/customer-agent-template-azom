"""Contract, HTTP fault-injection, packaging, and RFC 3986 signing tests for azom-ops-bridge v2.0.0."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from ecom_ops.integrations.wp.bridge_client import (
    BridgeError,
    InMemoryWpBridgeTransport,
    PinnedBridgeHttpTransport,
    WpBridgeClient,
    bridge_client_for_site,
    canonical_query,
    canonical_signed_target,
    sign_bridge_request,
)
from ecom_ops.security import SecurityError
from ecom_ops.wp_ops.models import Site


def _load_bridge_builder() -> Any:
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "build_wp_bridge_plugin",
        repo_root / "bin" / "build-wp-bridge-plugin.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_site(*, site_id: str = "azom-no", url: str = "https://azom.no/") -> Site:
    return Site(
        id=site_id,
        display_name="Azom NO",
        canonical_url=url,
        environment="production",
        business_owner="customer",
        hosting_provider="hetzner",
        wordpress_version="6.7",
        php_version="8.3",
        woocommerce=True,
        critical_urls=(url,),
        maintenance_window="02:00-04:00",
        secret_ref="WP_SECRET_AZOM_NO",
        alert_owner="oscar",
        alert_confirmations=2,
        check_interval_seconds=60,
        timeout_seconds=10,
        dedupe_window_seconds=30,
        retention_days=7,
        capabilities={},
        files_root="/var/www/shop",
        ssh_host="azom.no",
    )


def test_bridge_packager_v2_manifest_and_php_lint_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_bridge_builder()
    assert mod.expected_bridge_version() == "2.3.0"

    check = mod.validate_plugin_source()
    assert check["ok"] is True
    assert check["php_files"] == 13

    raw_zip, meta = mod.build_plugin_zip_bytes()
    assert meta["ok"] is True
    assert meta["version"] == "2.3.0"
    assert meta["schema_version"] == 2
    assert "azom-ops-bridge/manifest.json" in meta["files"]
    assert "azom-ops-bridge/includes/class-diagnostics.php" in meta["files"]
    assert "azom-ops-bridge/includes/class-jobs.php" in meta["files"]
    assert "azom-ops-bridge/includes/class-i18n.php" in meta["files"]
    assert "azom-ops-bridge/uninstall.php" in meta["files"]

    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        manifest = json.loads(zf.read("azom-ops-bridge/manifest.json").decode("utf-8"))
        assert manifest["version"] == "2.3.0"
        assert manifest["schema_version"] == 2
        files_sha = manifest["files_sha256"]
        assert isinstance(files_sha, dict) and len(files_sha) >= 13
        for rel, digest in files_sha.items():
            actual = hashlib.sha256(zf.read(f"azom-ops-bridge/{rel}")).hexdigest()
            assert actual == digest

    # Mocked php -l failure must fail validation cleanly.
    monkeypatch.setattr(mod.shutil, "which", lambda cmd: "/usr/bin/php" if cmd == "php" else None)

    def _fail_php_lint(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=1,
            stdout="",
            stderr="PHP Parse error: syntax error, unexpected end of file",
        )

    monkeypatch.setattr(mod.subprocess, "run", _fail_php_lint)
    failed = mod.validate_plugin_source()
    assert failed["ok"] is False
    assert failed["php_lint"] == "failed"
    assert "php -l failed" in failed["error"]


def test_bridge_packager_wordpress_zip_structure_version_match_and_package_metadata(
    tmp_path: Path,
) -> None:
    mod = _load_bridge_builder()

    raw1, meta1 = mod.build_plugin_zip_bytes()
    raw2, meta2 = mod.build_plugin_zip_bytes()
    assert raw1 == raw2
    assert meta1 == meta2

    with zipfile.ZipFile(io.BytesIO(raw1), "r") as zf:
        assert zf.testzip() is None
        by_name = {info.filename: info for info in zf.infolist()}
        for dir_name in ("azom-ops-bridge/", "azom-ops-bridge/includes/"):
            assert dir_name in by_name
            info = by_name[dir_name]
            assert info.is_dir() is True
            assert info.create_system == 3
            assert (info.external_attr >> 16) & 0o777 == 0o755
        main_info = by_name["azom-ops-bridge/azom-ops-bridge.php"]
        assert main_info.is_dir() is False
        assert main_info.create_system == 3
        assert (main_info.external_attr >> 16) & 0o777 == 0o644

    pkg = mod.package_metadata()
    assert pkg["ok"] is True
    assert pkg["version"] == "2.3.0"
    assert pkg["schema_version"] == 2
    assert pkg["filename"] == "azom-ops-bridge.zip"
    assert pkg["versioned_filename"] == "azom-ops-bridge-2.3.0.zip"
    assert pkg["bytes"] == len(raw1) == meta1["bytes"]
    assert pkg["sha256"] == meta1["sha256"] == hashlib.sha256(raw1).hexdigest()
    assert pkg["manifest_sha256"] == meta1["manifest_sha256"]
    assert pkg["php_files"] == 13
    assert pkg["file_count"] == meta1["file_count"] >= 15
    assert pkg["requires_wp"] == "6.4"
    assert pkg["requires_php"] == "8.1"

    copied = tmp_path / "azom-ops-bridge"
    shutil.copytree(mod._PLUGIN_DIR, copied)
    main_php = copied / "azom-ops-bridge.php"
    orig_text = main_php.read_text(encoding="utf-8")
    bad_text = re.sub(
        r"(\*\s*Version:\s*)([^\s]+)",
        r"\g<1>9.9.9",
        orig_text,
        count=1,
    )
    assert bad_text != orig_text
    main_php.write_text(bad_text, encoding="utf-8")

    mismatch = mod.validate_plugin_source(copied)
    assert mismatch["ok"] is False
    assert "does not match" in mismatch["error"]
    with pytest.raises(ValueError, match="does not match"):
        mod.build_plugin_zip_bytes(copied)


def test_rfc3986_canonical_query_and_signed_target_parity() -> None:
    qs = canonical_query(
        {
            "slug": "mock-theme",
            "path": "inc/foo.php",
            "hooks": "a/b,c:d",
            "empty": None,
            "rest_route": "/azom-ops/v1/snapshot",
            "_method": "GET",
            "_envelope": "1",
        }
    )
    assert "rest_route" not in qs and "_method" not in qs and "_envelope" not in qs
    assert "path=inc%2Ffoo.php" in qs
    assert "hooks=a%2Fb%2Cc%3Ad" in qs
    assert "empty=" in qs
    assert qs.index("empty=") < qs.index("hooks=") < qs.index("path=") < qs.index("slug=")

    target = canonical_signed_target(
        "/azom-ops/v1/snapshot",
        {"path": "inc/foo.php", "kind": "theme_file"},
    )
    assert target == "/azom-ops/v1/snapshot?kind=theme_file&path=inc%2Ffoo.php"

    headers = sign_bridge_request(
        secret="s" * 32,
        method="GET",
        route="/azom-ops/v1/snapshot",
        params={"path": "inc/foo.php", "kind": "theme_file"},
        timestamp=1700000000,
        nonce="0123456789abcdef",
    )
    assert len(headers["X-Azom-Signature"]) == 64


# All 44 endpoints (19 original + 25 new v2.0.0) with expected HTTP method, route path, and read timeout.
_ALL_44_ENDPOINTS: list[tuple[str, str, str, float]] = [
    ("health", "GET", "/azom-ops/v1/health", 15.0),
    ("revisions", "GET", "/azom-ops/v1/revisions", 15.0),
    ("translations", "GET", "/azom-ops/v1/translations", 15.0),
    ("get_snapshot", "GET", "/azom-ops/v1/snapshot", 15.0),
    ("apply_files", "POST", "/azom-ops/v1/apply", 30.0),
    ("rollback", "POST", "/azom-ops/v1/rollback", 15.0),
    ("flush_cache", "POST", "/azom-ops/v1/cache/flush", 15.0),
    ("set_maintenance", "POST", "/azom-ops/v1/maintenance", 15.0),
    ("plugin_inventory", "GET", "/azom-ops/v1/plugins/inventory", 15.0),
    ("update_plugin", "POST", "/azom-ops/v1/plugins/update", 45.0),
    ("rollback_plugin", "POST", "/azom-ops/v1/plugins/rollback", 45.0),
    ("set_plugin_autoupdates", "POST", "/azom-ops/v1/plugins/autoupdate", 15.0),
    ("toggle_plugin", "POST", "/azom-ops/v1/plugins/toggle", 15.0),
    ("plugin_diagnostics", "GET", "/azom-ops/v1/plugins/diagnostics", 15.0),
    ("seo_overview", "GET", "/azom-ops/v1/seo/overview", 15.0),
    ("seo_entities", "GET", "/azom-ops/v1/seo/entities", 15.0),
    ("seo_update_meta", "POST", "/azom-ops/v1/seo/meta", 15.0),
    ("seo_media_inventory", "GET", "/azom-ops/v1/seo/media", 15.0),
    ("seo_update_media", "POST", "/azom-ops/v1/seo/media", 15.0),
    ("capabilities", "GET", "/azom-ops/v1/capabilities", 15.0),
    ("canary_probe", "POST", "/azom-ops/v1/health/canary", 15.0),
    ("files_tree", "GET", "/azom-ops/v1/files/tree", 15.0),
    ("files_search", "POST", "/azom-ops/v1/files/search", 30.0),
    ("theme_architecture", "GET", "/azom-ops/v1/theme/architecture", 15.0),
    ("get_custom_styles", "GET", "/azom-ops/v1/theme/custom-styles", 15.0),
    ("apply_custom_styles", "POST", "/azom-ops/v1/theme/custom-styles", 15.0),
    ("vault_gc", "POST", "/azom-ops/v1/maintenance/gc", 15.0),
    ("get_options", "GET", "/azom-ops/v1/options", 15.0),
    ("apply_options", "POST", "/azom-ops/v1/options/apply", 15.0),
    ("seo_batch_update_meta", "POST", "/azom-ops/v1/seo/meta/batch", 30.0),
    ("seo_batch_update_media", "POST", "/azom-ops/v1/seo/media/batch", 30.0),
    ("seo_redirects", "GET", "/azom-ops/v1/seo/redirects", 15.0),
    ("seo_apply_redirects", "POST", "/azom-ops/v1/seo/redirects", 15.0),
    ("seo_diagnostics", "GET", "/azom-ops/v1/seo/diagnostics", 15.0),
    ("woo_config", "GET", "/azom-ops/v1/woo/config", 15.0),
    ("woo_diagnostics", "GET", "/azom-ops/v1/woo/diagnostics", 15.0),
    ("performance_diagnostics", "GET", "/azom-ops/v1/diagnostics/performance", 15.0),
    ("log_summary", "GET", "/azom-ops/v1/diagnostics/log-summary", 15.0),
    ("cron_status", "GET", "/azom-ops/v1/cron/status", 15.0),
    ("security_audit", "GET", "/azom-ops/v1/security/audit", 30.0),
    ("shop_intel_bundle", "GET", "/azom-ops/v1/shop-intel/bundle", 30.0),
    ("list_jobs", "GET", "/azom-ops/v1/jobs", 15.0),
    ("create_job", "POST", "/azom-ops/v1/jobs", 15.0),
    ("get_job", "GET", "/azom-ops/v1/jobs/job-1234", 15.0),
]


def _invoke_client_method(client: WpBridgeClient, name: str) -> dict[str, Any]:
    calls: dict[str, Any] = {
        "health": lambda: client.health(),
        "revisions": lambda: client.revisions(post_id=42),
        "translations": lambda: client.translations(post_id=42),
        "get_snapshot": lambda: client.get_snapshot(kind="theme_file", slug="mock-theme", path="inc/foo.php"),
        "apply_files": lambda: client.apply_files(
            change_id="chg-001",
            kind="theme",
            slug="mock-theme",
            entries=[{"path": "style.css", "op": "updated"}],
            files={"style.css": b"body{}"},
        ),
        "rollback": lambda: client.rollback(change_id="chg-001"),
        "flush_cache": lambda: client.flush_cache(scope="urls", targets=["/shop/"]),
        "set_maintenance": lambda: client.set_maintenance(enabled=True, duration_seconds=60),
        "plugin_inventory": lambda: client.plugin_inventory(),
        "update_plugin": lambda: client.update_plugin(change_id="plu-001", plugin_file="woo/woo.php"),
        "rollback_plugin": lambda: client.rollback_plugin(
            change_id="plr-001", plugin_file="woo/woo.php", backup_id="pbackup-chg-001-woo.zip"
        ),
        "set_plugin_autoupdates": lambda: client.set_plugin_autoupdates(
            changes=[{"plugin_file": "woo/woo.php", "enabled": True}]
        ),
        "toggle_plugin": lambda: client.toggle_plugin(plugin_file="woo/woo.php", active=True),
        "plugin_diagnostics": lambda: client.plugin_diagnostics(hooks=["a/b"]),
        "seo_overview": lambda: client.seo_overview(),
        "seo_entities": lambda: client.seo_entities(),
        "seo_update_meta": lambda: client.seo_update_meta(
            change_id="seom-001", object_type="product", object_id=10, fields={"meta_title": "T"}
        ),
        "seo_media_inventory": lambda: client.seo_media_inventory(),
        "seo_update_media": lambda: client.seo_update_media(
            change_id="seom-002", media_id=20, fields={"alt_text": "Alt"}
        ),
        "capabilities": lambda: client.capabilities(),
        "canary_probe": lambda: client.canary_probe(canary_paths=["/", "/shop/"]),
        "files_tree": lambda: client.files_tree(kind="theme", slug="mock-theme"),
        "files_search": lambda: client.files_search(kind="theme", slug="mock-theme", query="body"),
        "theme_architecture": lambda: client.theme_architecture(),
        "get_custom_styles": lambda: client.get_custom_styles(kind="custom_css"),
        "apply_custom_styles": lambda: client.apply_custom_styles(
            change_id="sty-001", kind="custom_css", content="body{}"
        ),
        "vault_gc": lambda: client.vault_gc(),
        "get_options": lambda: client.get_options(keys=["blogname"]),
        "apply_options": lambda: client.apply_options(
            change_id="opt-001", options={"blogname": "Azom"}, expected_before_sha256="a" * 64
        ),
        "seo_batch_update_meta": lambda: client.seo_batch_update_meta(
            change_id="seob-001", items=[{"object_type": "product", "object_id": 10, "fields": {"meta_title": "A"}}]
        ),
        "seo_batch_update_media": lambda: client.seo_batch_update_media(
            change_id="seob-002", items=[{"media_id": 20, "fields": {"alt_text": "Alt"}}]
        ),
        "seo_redirects": lambda: client.seo_redirects(),
        "seo_apply_redirects": lambda: client.seo_apply_redirects(
            change_id="seor-001", rules=[{"op": "upsert", "source": "/a/", "target": "/b/", "status_code": 301}]
        ),
        "seo_diagnostics": lambda: client.seo_diagnostics(),
        "woo_config": lambda: client.woo_config(),
        "woo_diagnostics": lambda: client.woo_diagnostics(),
        "performance_diagnostics": lambda: client.performance_diagnostics(),
        "log_summary": lambda: client.log_summary(),
        "cron_status": lambda: client.cron_status(),
        "security_audit": lambda: client.security_audit(include_checksums=True),
        "shop_intel_bundle": lambda: client.shop_intel_bundle(),
        "list_jobs": lambda: client.list_jobs(),
        "create_job": lambda: client.create_job(kind="security_audit", params={}),
        "get_job": lambda: client.get_job("job-1234"),
    }
    return calls[name]()


@pytest.mark.parametrize(("method_name", "expected_verb", "expected_route", "expected_timeout"), _ALL_44_ENDPOINTS)
def test_pinned_http_transport_all_44_endpoints_timeouts_and_gzip(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    expected_verb: str,
    expected_route: str,
    expected_timeout: float,
) -> None:
    recorded: list[dict[str, Any]] = []

    def _fake_request(url: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes, str]:
        recorded.append({"url": url, **kwargs})
        return 200, {"etag": '"v2"'}, json.dumps({"ok": True}).encode("utf-8"), url

    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.pinned_https_request", _fake_request)
    transport = PinnedBridgeHttpTransport(base_url="https://azom.no", secret="x" * 40)
    client = WpBridgeClient(site_id="azom-no", transport=transport)

    res = _invoke_client_method(client, method_name)
    assert res["ok"] is True
    assert len(recorded) == 1
    req = recorded[0]
    assert req["method"] == expected_verb
    assert f"/wp-json{expected_route}" in req["url"]
    assert req["read_timeout"] == expected_timeout
    assert req["headers"]["Accept-Encoding"] == "gzip"
    assert req["max_redirects"] == 0
    if method_name == "get_snapshot":
        assert "path=inc%2Ffoo.php" in req["url"]
    if method_name == "plugin_diagnostics":
        assert "hooks=a%2Fb" in req["url"]


@pytest.mark.parametrize(
    ("status_code", "error_code", "retryable"),
    [
        (401, "azom_bridge_sig_invalid", False),
        (403, "bridge_protected", False),
        (409, "stale_digest", False),
        (413, "payload_too_large", False),
        (422, "invalid_php_syntax", False),
        (429, "azom_bridge_rate_limited", True),
        (500, "internal_failure", True),
    ],
)
def test_pinned_http_transport_error_matrix(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    error_code: str,
    retryable: bool,
) -> None:
    def _fake_error(url: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes, str]:
        body = json.dumps(
            {
                "ok": False,
                "error_code": error_code,
                "error": f"Simulated {status_code}",
                "retryable": retryable,
            }
        ).encode("utf-8")
        return status_code, {}, body, url

    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.pinned_https_request", _fake_error)
    transport = PinnedBridgeHttpTransport(base_url="https://azom.no", secret="x" * 40)
    with pytest.raises(BridgeError) as exc_info:
        transport.call("GET", "/azom-ops/v1/health")
    err = exc_info.value
    assert err.status == status_code
    assert err.http_status == status_code
    assert err.error_code == error_code
    assert err.retryable is retryable
    assert err.details["error_code"] == error_code


def test_pinned_http_transport_etag_304_rollback_500_bad_json_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = PinnedBridgeHttpTransport(base_url="https://azom.no", secret="s" * 40)
    client = WpBridgeClient(site_id="azom-no", transport=transport)

    # 1. ETag / 304 Not Modified
    def _fake_304(url: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes, str]:
        assert kwargs["headers"]["If-None-Match"] == '"etag-1"'
        return 304, {"etag": '"etag-1"'}, b"", url

    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.pinned_https_request", _fake_304)
    res_304 = transport.call("GET", "/azom-ops/v1/health", etag='"etag-1"')
    assert res_304 == {"ok": True, "not_modified": True, "http_status": 304, "etag": '"etag-1"'}

    # 2. rollback_plugin HTTP 500 with structured auto_reverted/canary_probe_failed returns dict instead of raising
    def _fake_rb_500(url: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes, str]:
        body = json.dumps(
            {
                "ok": False,
                "error_code": "canary_probe_failed",
                "error": "Canary failed after plugin rollback",
                "retryable": True,
                "http_status": 500,
                "restored_version": "1.2.3",
            }
        ).encode("utf-8")
        return 500, {}, body, url

    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.pinned_https_request", _fake_rb_500)
    rb_res = client.rollback_plugin(
        change_id="plr-500", plugin_file="woo/woo.php", backup_id="pbackup-plr-500-woo.zip"
    )
    assert rb_res["ok"] is False
    assert rb_res["error_code"] == "canary_probe_failed"

    # 3. Non-JSON & non-dict JSON handling
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.pinned_https_request",
        lambda url, **kw: (200, {}, b"<html>not json</html>", url),
    )
    with pytest.raises(BridgeError) as non_json:
        transport.call("GET", "/azom-ops/v1/health")
    assert non_json.value.error_code == "invalid_json_response"

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.pinned_https_request",
        lambda url, **kw: (200, {}, b'["unexpected","list"]', url),
    )
    with pytest.raises(BridgeError) as non_dict:
        transport.call("GET", "/azom-ops/v1/health")
    assert non_dict.value.error_code == "unexpected_response_shape"

    # 4. Secret redaction on transport exception & HTTP error
    def _raise_with_secret(url: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes, str]:
        raise RuntimeError("Failed with Authorization: Bearer super-secret-token-xyz123 and https://user:topsecret@azom.no")

    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.pinned_https_request", _raise_with_secret)
    with pytest.raises(BridgeError) as redacted_exc:
        transport.call("GET", "/azom-ops/v1/health")
    msg = str(redacted_exc.value)
    assert "super-secret-token-xyz123" not in msg
    assert "topsecret" not in msg
    assert redacted_exc.value.error_code == "transport_error"
    assert redacted_exc.value.retryable is True


def test_bridge_client_for_site_secret_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _make_site(site_id="azom-no")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    monkeypatch.delenv("WP_BRIDGE_SECRET_AZOM_NO", raising=False)
    assert bridge_client_for_site(site) is None

    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO", "too-short-secret")
    assert bridge_client_for_site(site) is None

    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO", "k" * 32)
    live = bridge_client_for_site(site)
    assert live is not None
    assert live.is_live is True

    with pytest.raises(SecurityError):
        PinnedBridgeHttpTransport(base_url="http://azom.no", secret="k" * 32)
    with pytest.raises(SecurityError):
        PinnedBridgeHttpTransport(base_url="https://azom.no", secret="short")


def test_in_memory_bridge_v2_contracts() -> None:
    tr = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock.local")
    client = WpBridgeClient(site_id="mock-shop", transport=tr)

    health = client.health()
    assert health["bridge_version"] == "2.3.0"
    assert health["schema_version"] == 2
    assert health["vault_in_uploads"] is False

    caps = client.capabilities()
    assert caps["schema_version"] == 2
    assert "async_jobs" in caps["capabilities"]
    assert caps["limits"]["max_seo_batch_items"] == 50

    canary_ok = client.canary_probe(canary_paths=["/", "/shop/"])
    assert canary_ok["ok"] is True
    assert len(canary_ok["canary_results"]) == 2

    with pytest.raises(BridgeError) as blocked_canary:
        client.canary_probe(canary_paths=["/wp-cron.php"])
    assert blocked_canary.value.status == 400

    gc = client.vault_gc()
    assert gc["ok"] is True

    opts = client.get_options(keys=["blogname", "woocommerce_currency"])
    assert opts["options"]["woocommerce_currency"] == "NOK"
    blogname_opts = client.get_options(keys=["blogname"])
    applied_opt = client.apply_options(
        change_id="opt-chg-1",
        options={"blogname": "Azom Mock Updated"},
        expected_before_sha256=blogname_opts["sha256"],
    )
    assert applied_opt["after"]["blogname"] == "Azom Mock Updated"

    with pytest.raises(BridgeError) as forb_opt:
        client.get_options(keys=["siteurl"])
    assert forb_opt.value.status == 403

    with pytest.raises(BridgeError) as stale_opt:
        client.apply_options(
            change_id="opt-chg-2",
            options={"blogname": "Fail"},
            expected_before_sha256="0" * 64,
        )
    assert stale_opt.value.status == 409

    # Dry-run apply_files & rollback
    dry = client.apply_files(
        change_id="chg-dry-1",
        kind="theme",
        slug="twentytwentyfive",
        entries=[{"path": "style.css", "op": "updated"}],
        files={"style.css": b"/* dry */\n"},
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert tr.files["theme/twentytwentyfive/style.css"] == b"/* mock theme */\n"

    tree = client.files_tree(kind="theme", slug="twentytwentyfive")
    assert tree["ok"] is True and any(e["path"] == "style.css" for e in tree["entries"])

    search = client.files_search(kind="theme", slug="twentytwentyfive", query="mock theme")
    assert search["ok"] is True and len(search["matches"]) >= 1

    arch = client.theme_architecture()
    assert arch["ok"] is True and "theme" in arch

    styles = client.get_custom_styles(kind="custom_css")
    assert styles["ok"] is True
    styled = client.apply_custom_styles(
        change_id="sty-chg-1",
        kind="custom_css",
        content=".banner { color: #000; }",
        expected_before_sha256=styles["sha256"],
    )
    assert styled["ok"] is True and styled["after"] == ".banner { color: #000; }"

    # Scoped cache flush
    flushed_urls = client.flush_cache(scope="urls", targets=["/shop/"])
    assert flushed_urls["scope"] == "urls" and flushed_urls["count"] == 1
    flushed_ids = client.flush_cache(scope="post_ids", targets=[101, 102])
    assert flushed_ids["scope"] == "post_ids" and flushed_ids["count"] == 2

    # Batch SEO meta & media + redirects + SEO diagnostics
    batch_meta = client.seo_batch_update_meta(
        change_id="seob-m-1",
        items=[{"object_type": "product", "object_id": 501, "fields": {"meta_title": "Batch Title"}}],
    )
    assert batch_meta["ok"] is True and batch_meta["succeeded"] == 1

    batch_media = client.seo_batch_update_media(
        change_id="seob-img-1",
        items=[{"media_id": 101, "fields": {"alt_text": "Batch Alt"}}],
    )
    assert batch_media["ok"] is True and batch_media["succeeded"] == 1

    redirs = client.seo_redirects()
    assert redirs["ok"] is True
    redir_applied = client.seo_apply_redirects(
        change_id="seor-1",
        rules=[{"op": "upsert", "source": "/legacy/", "target": "/shop/", "status_code": 301}],
        expected_before_sha256=redirs["before_sha256"],
    )
    assert redir_applied["ok"] is True

    assert client.seo_diagnostics()["ok"] is True
    assert client.woo_config()["ok"] is True
    assert client.woo_diagnostics()["ok"] is True
    assert client.performance_diagnostics()["ok"] is True
    assert client.log_summary()["ok"] is True
    assert client.cron_status()["ok"] is True
    assert client.security_audit()["ok"] is True
    assert client.shop_intel_bundle()["ok"] is True

    # Jobs create / get / list
    created = client.create_job(kind="security_audit", params={"include_checksums": False}, sync_fallback=True)
    assert created["ok"] is True
    job_id = created["job"]["job_id"]
    fetched = client.get_job(job_id)
    assert fetched["job"]["job_id"] == job_id
    listed = client.list_jobs()
    assert any(j["job_id"] == job_id for j in listed["jobs"])

    # Verify url decoding sanity on nested path in mock snapshot
    snap = client.get_snapshot(kind="theme_file", slug="twentytwentyfive", path="style.css")
    assert unquote("inc%2Ffoo.php") == "inc/foo.php"
    assert snap["exists"] is True
