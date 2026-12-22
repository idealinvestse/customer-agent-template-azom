"""Hardening & coverage tests for Azom Ops Bridge v2.0.0 across SFTP deploy,
DeployOrchestrator, ChangeRollbackService, PluginOps, SEO/ShopIntel, HealthChecker,
and Dashboard WP routes/templates.
"""

from __future__ import annotations

import base64
import io
import json
import stat
import struct
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import paramiko
import pytest
from _helpers import (
    MOCK_REGISTRY,
    REPO_ROOT,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    passing_catalog,
    seed_mock_child_theme,
    write_theme_file,
)
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
from ecom_ops.integrations.wordpress import InMemoryWpTransport, WordPressClient
from ecom_ops.integrations.wp.bridge_client import (
    BridgeError,
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.integrations.wp.sftp_deploy_transport import (
    SshDeployTransport,
    stored_deploy_key_path,
)
from ecom_ops.rbac import clear_rbac_cache, resolve_actor
from ecom_ops.seo.models import SeoFixBatch, canonical_sha256
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.shop_intel.collectors import collect_shop_signals
from ecom_ops.shop_intel.config import load_shop_intel_config
from ecom_ops.wp_ops.backup import BackupService
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.connectors import MockRest, MockUptime
from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator
from ecom_ops.wp_ops.file_paths import TransportError
from ecom_ops.wp_ops.health import HealthChecker
from ecom_ops.wp_ops.models import Site
from ecom_ops.wp_ops.plugin_service import PluginOpsService
from ecom_ops.wp_ops.policy import WpOpsPolicy
from ecom_ops.wp_ops.review_plan import ReviewPlans, VerifiedTheme
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.ssh_settings import save_deploy_ssh
from ecom_ops.wp_ops.store import WpOpsStore
from ecom_ops.wp_ops.tools.plugins import handle_plugin_diagnostics
from ecom_ops.wp_ops.tools.types import ToolContext


def _make_site(
    site_id: str = "azom-no",
    *,
    environment: str = "production",
    woocommerce: bool = True,
    files_root: str = "/var/www/shop",
    ssh_host: str = "azom.no",
    host_public_key: str = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockHostKeyForTestingOnly1234567890",
) -> Site:
    return Site(
        id=site_id,
        display_name=f"Site {site_id}",
        canonical_url=f"https://{ssh_host}/",
        environment=environment,
        business_owner="customer",
        hosting_provider="unconfigured",
        wordpress_version="6.7",
        php_version="8.3",
        woocommerce=woocommerce,
        critical_urls=(f"https://{ssh_host}/",),
        maintenance_window="not agreed",
        secret_ref=f"WP_SECRET_{site_id.upper().replace('-', '_')}",
        alert_owner="oscar",
        alert_confirmations=2,
        check_interval_seconds=60,
        timeout_seconds=10,
        dedupe_window_seconds=30,
        retention_days=7,
        capabilities={},
        files_root=files_root,
        ssh_host=ssh_host,
        host_public_key=host_public_key,
    )


def _ed25519_host_key_str() -> str:
    pub = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw
    )
    blob = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", len(pub)) + pub
    return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")


def _seed_ready_review_plan(
    data_dir: Path,
    *,
    site_id: str = "mock-staging",
    slug: str = "azom-child",
    old_text: str = ".btn { background: #111; color: #fff; }",
    new_text: str = ".btn { background: #222; color: #fff; }",
) -> tuple[str, str, str]:
    seed_mock_child_theme(data_dir, site_id=site_id, slug=slug)
    plans = ReviewPlans(data_dir=data_dir, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        site_id,
        "theme",
        slug,
        actor="oscar",
        summary=f"Review plan for {slug}",
        verified_theme=VerifiedTheme(slug, "parent-base"),
    )
    assert opened.ok is True
    plan_id = opened.data["plan_id"]
    patched = plans.patch_file(
        site_id,
        plan_id,
        "style.css",
        old_text,
        new_text,
        actor="oscar",
    )
    assert patched.ok is True
    checked = plans.run_checks(site_id, plan_id, actor="oscar")
    assert checked.ok is True
    row = plans.get(plan_id, site_id=site_id)
    assert row is not None
    return plan_id, row["base_sha256"], row["work_sha256"]


class _FakeSftpHandle(io.BytesIO):
    def __init__(self, store: dict[str, bytes], path: str, mode: str) -> None:
        self._store = store
        self._path = path
        self._mode = mode
        initial = store.get(path, b"") if "r" in mode else b""
        super().__init__(initial)

    def close(self) -> None:
        if "w" in self._mode:
            self._store[self._path] = self.getvalue()
        super().close()

    def __exit__(self, *args: Any) -> None:
        self.close()


class _FakeSftpClient:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.dirs: set[str] = {
            "/var",
            "/var/www",
            "/var/www/staging",
            "/var/www/staging/wp-content",
            "/var/www/staging/wp-content/themes",
            "/var/www/staging/wp-content/themes/azom-child",
        }
        self.fail_on_tmp_write_for: set[str] = set()
        self.fail_on_remove_for: set[str] = set()

    def lstat(self, path: str) -> SimpleNamespace:
        if path in self.files:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=len(self.files[path]))
        if path in self.dirs or any(k.startswith(path.rstrip("/") + "/") for k in self.files):
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_size=0)
        raise FileNotFoundError(path)

    def mkdir(self, path: str, mode: int = 0o755) -> None:
        del mode
        self.dirs.add(path)

    def open(self, path: str, mode: str) -> _FakeSftpHandle:
        if "r" in mode and path not in self.files:
            raise FileNotFoundError(path)
        if "w" in mode:
            for needle in self.fail_on_tmp_write_for:
                if needle in path:
                    raise OSError("Simulated SFTP connection drop during write")
        return _FakeSftpHandle(self.files, path, mode)

    def posix_rename(self, src: str, dst: str) -> None:
        self.files[dst] = self.files.pop(src)

    def remove(self, path: str) -> None:
        if path in self.fail_on_remove_for:
            raise OSError("Simulated SFTP drop during remove")
        self.files.pop(path, None)


def _setup_dashboard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_fn=None):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "mock-staging-secret-1234567890")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()
    if seed_fn is not None:
        seed_fn(tmp_path)
    app = load_dashboard_app()
    app.config["TESTING"] = True
    return app, app.test_client()


# --------------------------------------------------------------------------- #
# 1. SshDeployTransport hardening (Paramiko mocks + reconnect rollback)
# --------------------------------------------------------------------------- #


def test_sftp_deploy_validate_config_all_fail_closed_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _make_site()
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_DEPLOY_SSH", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    tr_disabled = SshDeployTransport(
        site,
        tmp_path,
        deploy_user="azom-wp-deployer",
        deploy_host="azom.no",
        deploy_port=22,
        files_root="/var/www/shop",
        host_public_key=_ed25519_host_key_str(),
    )
    with pytest.raises(TransportError, match="SshDeployDisabled"):
        tr_disabled._validate_config()

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    tr_ok = SshDeployTransport(
        site,
        tmp_path,
        deploy_user="azom-wp-deployer",
        deploy_host="azom.no",
        deploy_port=2222,
        files_root="/var/www/shop",
        host_public_key=_ed25519_host_key_str(),
    )
    assert tr_ok._validate_config() == ("azom.no", "azom-wp-deployer", 2222)

    bad_cases: list[tuple[dict[str, Any], str]] = [
        ({"deploy_host": "not a host"}, "SshHostRefused"),
        ({"host_public_key": ""}, "SshHostKeyMissing"),
        ({"deploy_user": "root"}, "SshUserRefused"),
        ({"deploy_user": "azom-wp-reader"}, "SshDeployUserRequired"),
        ({"deploy_port": 70000}, "SshFailed"),
        ({"files_root": "/var/www"}, "PathRejected"),
    ]
    for overrides, expected_err in bad_cases:
        kw: dict[str, Any] = {
            "deploy_user": "azom-wp-deployer",
            "deploy_host": "azom.no",
            "deploy_port": 22,
            "files_root": "/var/www/shop",
            "host_public_key": _ed25519_host_key_str(),
            **overrides,
        }
        tr_bad = SshDeployTransport(site, tmp_path, **kw)
        with pytest.raises(TransportError, match=expected_err):
            tr_bad._validate_config()


def test_sftp_deploy_load_deploy_key_errors_and_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _make_site()
    tr = SshDeployTransport(site, tmp_path, deploy_user="azom-wp-deployer")

    # Missing key
    with pytest.raises(TransportError, match="SshDeployIdentityMissing"):
        tr._load_deploy_key()

    key_dir = tmp_path / "ssh-deploy-keys"
    key_dir.mkdir(parents=True, exist_ok=True)
    key_path = stored_deploy_key_path(tmp_path, site.id)
    key_path.write_text("DEPLOY-KEY-BYTES", encoding="utf-8")

    # Symlink key rejected via fake Path object
    class _FakePath:
        def __init__(
            self,
            *,
            d_mode: int = stat.S_IFDIR | 0o700,
            k_mode: int = stat.S_IFREG | 0o600,
            symlink: bool = False,
            raw: bytes = b"DEPLOY-KEY",
        ) -> None:
            self._d_mode = d_mode
            self._k_mode = k_mode
            self._symlink = symlink
            self._raw = raw
            self.parent = SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=self._d_mode))

        def lstat(self) -> SimpleNamespace:
            return SimpleNamespace(st_mode=self._k_mode)

        def is_symlink(self) -> bool:
            return self._symlink

        def read_bytes(self) -> bytes:
            return self._raw

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.stored_deploy_key_path",
        lambda _dd, _sid: _FakePath(symlink=True),
    )
    with pytest.raises(TransportError, match="SshIdentityRejected"):
        tr._load_deploy_key()

    # Symlink parent directory rejected
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.stored_deploy_key_path",
        lambda _dd, _sid: _FakePath(d_mode=stat.S_IFLNK | 0o777),
    )
    with pytest.raises(TransportError, match="SshIdentityRejected"):
        tr._load_deploy_key()

    # POSIX group/other permission checks (emulate posix without mutating global os.name)
    import ecom_ops.integrations.wp.sftp_deploy_transport as sftp_deploy_mod

    monkeypatch.setattr(sftp_deploy_mod, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.stored_deploy_key_path",
        lambda _dd, _sid: _FakePath(d_mode=stat.S_IFDIR | 0o755),
    )
    with pytest.raises(TransportError, match="SshIdentityPermissions"):
        tr._load_deploy_key()

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.stored_deploy_key_path",
        lambda _dd, _sid: _FakePath(d_mode=stat.S_IFDIR | 0o700, k_mode=stat.S_IFREG | 0o644),
    )
    with pytest.raises(TransportError, match="SshIdentityPermissions"):
        tr._load_deploy_key()

    # Reuse of *-wp-reader private key refused
    reader_dir = tmp_path / "ssh-keys"
    reader_dir.mkdir(parents=True, exist_ok=True)
    reader_key = reader_dir / site.id
    reader_key.write_bytes(b"SHARED-PRIVATE-KEY")
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.stored_deploy_key_path",
        lambda _dd, _sid: _FakePath(raw=b"SHARED-PRIVATE-KEY"),
    )
    with pytest.raises(TransportError, match="SshDeployKeyReuseRefused"):
        tr._load_deploy_key()

    # Distinct key succeeds via mocked paramiko.PKey.from_path
    fake_pkey = object()
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.stored_deploy_key_path",
        lambda _dd, _sid: _FakePath(raw=b"UNIQUE-DEPLOY-KEY"),
    )
    monkeypatch.setattr(paramiko.PKey, "from_path", lambda _p: fake_pkey)
    assert tr._load_deploy_key() is fake_pkey


def test_sftp_deploy_parse_host_key_types_and_invalid(tmp_path: Path) -> None:
    site = _make_site()
    rsa_key = paramiko.RSAKey.generate(2048)
    ecdsa_key = paramiko.ECDSAKey.generate()
    ed_str = _ed25519_host_key_str()

    for line, expected_prefix in (
        (f"ssh-rsa {rsa_key.get_base64()}", "ssh-rsa"),
        (ed_str, "ssh-ed25519"),
        (f"{ecdsa_key.get_name()} {ecdsa_key.get_base64()}", "ecdsa-sha2-"),
    ):
        tr = SshDeployTransport(site, tmp_path, host_public_key=line)
        parsed = tr._parse_host_key("azom.no")
        assert parsed.get_name().startswith(expected_prefix)

    for bad_key in ("", "onlyonefield", "ssh-ed25519 not-valid-base64!!!"):
        tr_bad = SshDeployTransport(site, tmp_path, host_public_key=bad_key)
        with pytest.raises(TransportError, match="SshHostKeyMissing"):
            tr_bad._parse_host_key("azom.no")


def test_sftp_deploy_session_host_mismatch_auth_fail_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_DEPLOY_SSH", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    expected_str = _ed25519_host_key_str()
    mismatch_key = paramiko.RSAKey.generate(2048)
    site = _make_site()
    tr = SshDeployTransport(
        site,
        tmp_path,
        deploy_user="azom-wp-deployer",
        deploy_host="azom.no",
        deploy_port=22,
        files_root="/var/www/shop",
        host_public_key=expected_str,
    )
    expected_pkey = tr._parse_host_key("azom.no")
    monkeypatch.setattr(tr, "_load_deploy_key", lambda: object())

    events: list[str] = []

    class _FakeSock:
        def close(self) -> None:
            events.append("sock.close")

    class _FakeTransport:
        def __init__(self, sock: Any) -> None:
            self.sock = sock
            self._sec = SimpleNamespace(key_types=())
            self.banner_timeout = 0
            self.auth_timeout = 0
            self._remote_key = mismatch_key
            self._authed = False

        def get_security_options(self) -> Any:
            return self._sec

        def start_client(self, timeout: int = 10) -> None:
            events.append(f"start_client:{timeout}")

        def get_remote_server_key(self) -> Any:
            return self._remote_key

        def auth_publickey(self, user: str, pkey: Any) -> None:
            events.append(f"auth:{user}")

        def is_authenticated(self) -> bool:
            return self._authed

        def close(self) -> None:
            events.append("transport.close")

    class _FakeSftp:
        def get_channel(self) -> Any:
            return SimpleNamespace(settimeout=lambda _t: None)

        def close(self) -> None:
            events.append("sftp.close")

    monkeypatch.setattr("ecom_ops.integrations.wp.sftp_deploy_transport.socket.create_connection", lambda *_a, **_k: _FakeSock())
    monkeypatch.setattr("ecom_ops.integrations.wp.sftp_deploy_transport.Transport", _FakeTransport)

    # 1. Host key mismatch raises and still closes transport
    with pytest.raises(TransportError, match="SshHostKeyMismatch"):
        with tr._session():
            pass
    assert "transport.close" in events

    # 2. Matching host key + failed authentication raises SshAuthenticationFailed and cleans up
    events.clear()
    matching_remote = SimpleNamespace(
        get_name=lambda: expected_pkey.get_name(),
        asbytes=lambda: expected_pkey.asbytes(),
    )

    class _AuthFailTransport(_FakeTransport):
        def get_remote_server_key(self) -> Any:
            return matching_remote

    monkeypatch.setattr("ecom_ops.integrations.wp.sftp_deploy_transport.Transport", _AuthFailTransport)
    with pytest.raises(TransportError, match="SshAuthenticationFailed"):
        with tr._session():
            pass
    assert "transport.close" in events

    # 3. Authenticated session that raises inside body closes both sftp and transport
    events.clear()

    class _AuthedTransport(_AuthFailTransport):
        def auth_publickey(self, user: str, pkey: Any) -> None:
            self._authed = True

    monkeypatch.setattr("ecom_ops.integrations.wp.sftp_deploy_transport.Transport", _AuthedTransport)
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.sftp_deploy_transport.SFTPClient.from_transport",
        lambda _t: _FakeSftp(),
    )
    with pytest.raises(RuntimeError, match="boom"):
        with tr._session():
            raise RuntimeError("boom")
    assert events == ["start_client:10", "sftp.close", "transport.close"]


def test_sftp_deploy_atomic_apply_bundle_reconnects_on_rollback_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _make_site("mock-staging", environment="staging", files_root="/var/www/staging")
    existing = "/var/www/staging/wp-content/themes/azom-child/style.css"
    new_file = "/var/www/staging/wp-content/themes/azom-child/extra.css"
    shared_files: dict[str, bytes] = {existing: b"/* before */"}

    sftp_first = _FakeSftpClient(shared_files)
    sftp_second = _FakeSftpClient(shared_files)
    # Fail during rollback on the first dropped connection, then succeed on reconnect
    sftp_first.fail_on_remove_for.add(new_file)
    sftp_second.files = sftp_first.files

    sessions = iter([sftp_first, sftp_second])
    session_calls = 0

    tr = SshDeployTransport(site, tmp_path, deploy_user="azom-wp-deployer", files_root="/var/www/staging")

    @contextmanager
    def _fake_session():
        nonlocal session_calls
        session_calls += 1
        s = next(sessions)
        yield s
        sftp_second.files = s.files

    monkeypatch.setattr(tr, "_session", _fake_session)

    with pytest.raises(TransportError, match="PostDeployHealthFailed"):
        tr.atomic_apply_bundle(
            [
                ("write", existing, b"/* broken */"),
                ("create", new_file, b"/* new */"),
            ],
            health_check_fn=lambda: False,
        )

    assert session_calls == 2
    assert sftp_second.files[existing] == b"/* before */"
    assert new_file not in sftp_second.files


# --------------------------------------------------------------------------- #
# 2. DeployOrchestrator hardening (sftp_deploy, bridge fail/dry_run, canary_paths)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        ("confirmed", "rolled_back"),
        ("partial", "failed"),
        ("invalid_flag", "failed"),
        ("unrelated", "failed"),
        ("partial_response", "failed"),
        ("invalid_response", "failed"),
    ],
)
def test_bridge_file_canary_exception_records_only_confirmed_reverts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, expected_status: str
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    site = "mock-staging"
    plan, base, work = _seed_ready_review_plan(tmp_path)
    transport = InMemoryWpBridgeTransport(site_id=site, base_url="https://staging.example.test")
    css = tmp_path / "wp_files_mock" / site / "wp-content" / "themes" / "azom-child" / "style.css"
    transport.files["theme/azom-child/style.css"] = css.read_bytes()
    before = dict(transport.files)
    transport.fail_canary_paths["/shop/"] = {"status": 500}
    client = WpBridgeClient(site_id=site, transport=transport)
    apply = client.apply_files

    def apply_once(**kwargs: Any) -> dict[str, Any]:
        try:
            return apply(**kwargs)
        except BridgeError as exc:
            assert exc.bridge_response and exc.error_code == "canary_probe_failed"
            if outcome == "partial_response":
                return {"ok": False, "auto_reverted": True, "rollback_errors": ["style.css"]}
            if outcome == "invalid_response":
                return {"ok": False, "auto_reverted": "false"}
            exc.bridge_response["private"] = "excluded-response-field"
            if outcome == "partial":
                exc.bridge_response["rollback_errors"] = ["style.css"]
            if outcome == "invalid_flag":
                exc.bridge_response["auto_reverted"] = "false"
            if outcome == "unrelated":
                exc.error_code = "write_failed"
            raise

    monkeypatch.setattr(client, "apply_files", apply_once)
    orch = DeployOrchestrator(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    result = orch.deploy_workspace(
        site,
        plan,
        actor="oscar",
        base_sha256=base,
        work_sha256=work,
        transport_mode="bridge",
        bridge_client=client,
        canary_paths=["/", "/shop/"],
    )
    assert not result.ok and result.data["error_class"] == "BridgeDeployFailed"
    assert not result.data["executed"] and transport.files == before
    assert len(transport.snapshots) == 1
    row = orch.ledger.list_changes(site, limit=1)[0]
    assert row["status"] == expected_status
    assert bool(result.data.get("auto_reverted")) == (outcome == "confirmed")
    if outcome == "confirmed":
        assert result.data["change_id"] == row["change_id"]
        assert result.data["http_status"] == 500
    assert "excluded-response-field" not in repr(result.data)
    assert "excluded-response-field" not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


def test_deploy_orchestrator_sftp_mode_bridge_failures_dry_run_and_canary_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)

    # 1. sftp_deploy dry_run + full sftp_deploy path
    plan_sftp, base_s, work_s = _seed_ready_review_plan(tmp_path)
    site_staging = _make_site("mock-staging", environment="staging", files_root="/var/www/mock-staging")
    target_abs = "/var/www/mock-staging/wp-content/themes/azom-child/style.css"
    orig_style_bytes = (
        tmp_path / "wp_files_mock" / "mock-staging" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    fake_sftp = _FakeSftpClient({target_abs: orig_style_bytes})
    fake_sftp.dirs.update(
        {
            "/var/www/mock-staging",
            "/var/www/mock-staging/wp-content",
            "/var/www/mock-staging/wp-content/themes",
            "/var/www/mock-staging/wp-content/themes/azom-child",
        }
    )
    dt = SshDeployTransport(site_staging, tmp_path, deploy_user="azom-wp-deployer", files_root="/var/www/mock-staging")

    @contextmanager
    def _sftp_ctx():
        yield fake_sftp

    monkeypatch.setattr(dt, "_session", _sftp_ctx)

    orch = DeployOrchestrator(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    sftp_dry = orch.deploy_workspace(
        "mock-staging",
        plan_sftp,
        actor="oscar",
        base_sha256=base_s,
        work_sha256=work_s,
        transport_mode="sftp_deploy",
        deploy_transport=dt,
        dry_run=True,
    )
    assert sftp_dry.ok is True
    assert sftp_dry.data["dry_run"] is True
    assert sftp_dry.data["executed"] is False
    assert sftp_dry.data["transport"] == "sftp_deploy"

    sftp_live = orch.deploy_workspace(
        "mock-staging",
        plan_sftp,
        actor="oscar",
        base_sha256=base_s,
        work_sha256=work_s,
        transport_mode="sftp_deploy",
        deploy_transport=dt,
        health_check_fn=lambda: True,
    )
    assert sftp_live.ok is True
    assert sftp_live.data["transport"] == "sftp_deploy"
    assert b"#222" in fake_sftp.files[target_abs]
    sftp_row = ChangeLedger(data_dir=tmp_path).get_change("mock-staging", sftp_live.data["change_id"])
    assert sftp_row is not None and sftp_row["status"] == "applied"

    # 2. Bridge dry_run=True preflight + canary_paths passthrough
    plan_br, base_b, work_b = _seed_ready_review_plan(tmp_path)
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    tr.files["theme/azom-child/style.css"] = orig_style_bytes
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)

    calls: list[dict[str, Any]] = []
    orig_apply = bc.apply_files

    def _spy_apply(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return orig_apply(**kwargs)

    monkeypatch.setattr(bc, "apply_files", _spy_apply)

    br_dry = orch.deploy_workspace(
        "mock-staging",
        plan_br,
        actor="oscar",
        base_sha256=base_b,
        work_sha256=work_b,
        transport_mode="bridge",
        bridge_client=bc,
        dry_run=True,
        canary_paths=["/", "/checkout/"],
    )
    assert br_dry.ok is True
    assert br_dry.data["dry_run"] is True
    assert br_dry.data["executed"] is False
    assert br_dry.data["canary_paths"] == ["/", "/checkout/"]
    assert len(calls) == 1 and calls[0]["dry_run"] is True
    assert calls[0]["canary_paths"] == ["/", "/checkout/"]

    # 3. Bridge failure returning ok=False marks ChangeLedger failed / rolled_back
    calls.clear()

    def _fail_on_write(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        if kwargs.get("dry_run"):
            return orig_apply(**kwargs)
        return {"ok": False, "http_status": 500, "auto_reverted": True, "error": "Canary 500"}

    monkeypatch.setattr(bc, "apply_files", _fail_on_write)
    br_fail = orch.deploy_workspace(
        "mock-staging",
        plan_br,
        actor="oscar",
        base_sha256=base_b,
        work_sha256=work_b,
        transport_mode="bridge",
        bridge_client=bc,
    )
    assert br_fail.ok is False
    assert br_fail.data["error_class"] == "BridgeDeployFailed"
    assert br_fail.data["canary_paths"] == ["/"]
    latest_row = ChangeLedger(data_dir=tmp_path).list_changes("mock-staging", limit=5)[0]
    assert latest_row["status"] == "rolled_back"

    # Woo site (mock-shop) requires staging-first approval when AZOM_WP_STAGING_FIRST_REQUIRED=1, and defaults canary_paths to full funnel
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    plan_woo, base_w, work_w = _seed_ready_review_plan(tmp_path, site_id="mock-shop")
    tr_woo = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_woo.files["theme/azom-child/style.css"] = orig_style_bytes
    bc_woo = WpBridgeClient(site_id="mock-shop", transport=tr_woo)
    direct_blocked = orch.deploy_workspace(
        "mock-shop",
        plan_woo,
        actor="oscar",
        base_sha256=base_w,
        work_sha256=work_w,
        transport_mode="bridge",
        bridge_client=bc_woo,
    )
    assert direct_blocked.ok is False
    assert direct_blocked.data["error_class"] == "StagingApprovalRequired"

    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    tr_woo_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_woo_stg.files["theme/azom-child/style.css"] = orig_style_bytes
    bc_woo_stg = WpBridgeClient(site_id="mock-staging", transport=tr_woo_stg)
    promo_svc = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_dep = promo_svc.deploy_to_staging(
        "mock-shop",
        plan_woo,
        base_sha256=base_w,
        work_sha256=work_w,
        actor="oscar",
        transport_mode="bridge",
        bridge_client=bc_woo_stg,
    )
    assert stg_dep.ok is True
    stg_app = promo_svc.approve_staging_review("mock-shop", plan_woo, work_sha256=work_w, actor="jonatan")
    assert stg_app.ok is True

    woo_ok = orch.deploy_workspace(
        "mock-shop",
        plan_woo,
        actor="oscar",
        base_sha256=base_w,
        work_sha256=work_w,
        transport_mode="bridge",
        bridge_client=bc_woo,
    )
    assert woo_ok.ok is True
    assert woo_ok.data["canary_paths"] == ["/", "/shop/", "/cart/", "/checkout/"]

    # 4. Bridge raising exception marks ChangeLedger status="failed"
    def _raise_on_write(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("dry_run"):
            return orig_apply(**kwargs)
        raise RuntimeError("bridge socket timeout")

    monkeypatch.setattr(bc, "apply_files", _raise_on_write)
    br_exc = orch.deploy_workspace(
        "mock-staging",
        plan_br,
        actor="oscar",
        base_sha256=base_b,
        work_sha256=work_b,
        transport_mode="bridge",
        bridge_client=bc,
    )
    assert br_exc.ok is False
    assert br_exc.data["error_class"] == "BridgeDeployFailed"
    latest_exc_row = ChangeLedger(data_dir=tmp_path).list_changes("mock-staging", limit=5)[0]
    assert latest_exc_row["status"] == "failed"


# --------------------------------------------------------------------------- #
# 3. ChangeRollbackService hardening
# --------------------------------------------------------------------------- #


def test_rollback_service_live_nested_drift_sftp_bridge_toggle_and_new_categories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_PLUGIN_MUTATE_KILL", raising=False)
    monkeypatch.delenv("AZOM_SEO_KILL", raising=False)

    ledger = ChangeLedger(data_dir=tmp_path)
    svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)

    # A. Live Bridge drift detection on nested '/' path (inc/foo.php) + live Bridge file rollback
    tr.files["theme/azom-child/inc/foo.php"] = b"<?php // drifted\n"
    nested_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="file_edit",
        transport="bridge",
        actor="oscar",
        summary="Edited nested inc/foo.php",
        target_ref="theme:azom-child",
        file_entries=[{"path": "inc/foo.php", "op": "updated"}],
        before_files={"inc/foo.php": b"<?php // before\n"},
        after_files={"inc/foo.php": b"<?php // after\n"},
        metadata={"kind": "theme", "slug": "azom-child"},
    )
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_RESTORE_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_SSH", raising=False)
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "s" * 40)
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda _site: bc,
    )

    prev_drift = svc.preview_rollback("mock-staging", nested_row["change_id"], actor="oscar", bridge_client=bc)
    assert prev_drift["ok"] is True
    assert prev_drift["drift_detected"] is True
    assert "inc/foo.php" in prev_drift["drift_note"]
    assert prev_drift["can_rollback"] is False
    assert prev_drift["block_reason"] == "PostChangeDriftDetected"

    blocked_live = svc.execute_rollback(
        "mock-staging",
        nested_row["change_id"],
        actor="oscar",
        expected_before_sha256=nested_row["before_sha256"],
    )
    assert blocked_live.ok is False
    assert blocked_live.data["error_class"] == "PostChangeDriftDetected"

    # Live file rollback via Bridge (no deploy SSH configured) succeeds with explicit Oscar drift override
    rb_live_bridge = svc.execute_rollback(
        "mock-staging",
        nested_row["change_id"],
        actor="oscar",
        expected_before_sha256=nested_row["before_sha256"],
        allow_drift_override=True,
    )
    assert rb_live_bridge.ok is True
    assert rb_live_bridge.data["transport"] == "bridge"
    assert rb_live_bridge.data["live_calls"] is True
    assert tr.files["theme/azom-child/inc/foo.php"] == b"<?php // before\n"

    # B. Live SFTP file rollback when *-wp-deployer key & overlay are configured
    site_staging = _make_site("mock-staging", environment="staging", files_root="/var/www/mock-staging")
    save_deploy_ssh(
        tmp_path,
        site_staging,
        deploy_ssh_user="azom-wp-deployer",
        files_root="/var/www/mock-staging",
        ssh_host="mock-staging.example.test",
        ssh_port="22",
        host_public_key=_ed25519_host_key_str(),
        private_key="-----BEGIN OPENSSH PRIVATE KEY-----\nDEPLOY\n-----END OPENSSH PRIVATE KEY-----\n",
    )
    monkeypatch.setenv("AZOM_WP_DEPLOY_SSH", "1")
    sftp_target = "/var/www/mock-staging/wp-content/themes/azom-child/inc/bar.php"
    fake_sftp = _FakeSftpClient({sftp_target: b"<?php // after\n"})
    fake_sftp.dirs.update(
        {
            "/var/www/mock-staging",
            "/var/www/mock-staging/wp-content",
            "/var/www/mock-staging/wp-content/themes",
            "/var/www/mock-staging/wp-content/themes/azom-child",
        }
    )

    @contextmanager
    def _sftp_sess(_self):
        yield fake_sftp

    monkeypatch.setattr(SshDeployTransport, "_session", _sftp_sess)
    sftp_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="workspace_deploy",
        transport="sftp_deploy",
        actor="oscar",
        summary="Deploy inc/bar.php",
        target_ref="theme:azom-child",
        file_entries=[{"path": "inc/bar.php", "op": "updated"}],
        before_files={"inc/bar.php": b"<?php // original\n"},
        after_files={"inc/bar.php": b"<?php // after\n"},
        metadata={"kind": "theme", "slug": "azom-child"},
    )
    rb_live_sftp = svc.execute_rollback(
        "mock-staging",
        sftp_row["change_id"],
        actor="oscar",
        expected_before_sha256=sftp_row["before_sha256"],
    )
    assert rb_live_sftp.ok is True
    assert rb_live_sftp.data["transport"] == "sftp_deploy"
    assert fake_sftp.files[sftp_target] == b"<?php // original\n"

    # C. plugin_toggle rollback via bridge.toggle_plugin AND fallback to WP REST
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_SSH", raising=False)
    toggle_bridge_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_toggle",
        transport="bridge",
        actor="oscar",
        summary="Deactivated contact-form-7",
        target_ref="plugin:contact-form-7/wp-contact-form-7.php",
        before_data={"plugin_file": "contact-form-7/wp-contact-form-7.php", "active": True},
        after_data={"plugin_file": "contact-form-7/wp-contact-form-7.php", "active": False},
        metadata={"plugin_file": "contact-form-7/wp-contact-form-7.php"},
    )
    rb_tb = svc.execute_rollback(
        "mock-staging",
        toggle_bridge_row["change_id"],
        actor="oscar",
        expected_before_sha256=toggle_bridge_row["before_sha256"],
        bridge_client=bc,
    )
    assert rb_tb.ok is True
    assert rb_tb.data["transport"] == "bridge"
    assert tr.plugins["contact-form-7/wp-contact-form-7.php"]["active"] is True

    wp_rest = WordPressClient(base_url="https://mock.local", transport=InMemoryWpTransport())
    wp_rest.set_plugin_status("akismet/akismet", "inactive")
    toggle_rest_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_toggle",
        transport="wp_rest",
        actor="oscar",
        summary="Deactivated akismet via REST",
        target_ref="plugin:akismet/akismet",
        before_data={"plugin": "akismet/akismet", "status": "active"},
        after_data={"plugin": "akismet/akismet", "status": "inactive"},
        metadata={"plugin": "akismet/akismet"},
    )
    rb_tr = svc.execute_rollback(
        "mock-staging",
        toggle_rest_row["change_id"],
        actor="oscar",
        expected_before_sha256=toggle_rest_row["before_sha256"],
        wp_client=wp_rest,
    )
    assert rb_tr.ok is True
    assert rb_tr.data["transport"] == "wp_rest"

    # D. wp_option rollback
    orig_opt = bc.get_options(keys=["blogdescription"])
    upd_opt = bc.apply_options(
        change_id="chg-opt-1",
        options={"blogdescription": "Ny beskrivning"},
        expected_before_sha256=orig_opt["sha256"],
    )
    opt_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="wp_option",
        transport="bridge",
        actor="oscar",
        summary="Changed blogdescription",
        target_ref="options:blogdescription",
        before_data={"options": orig_opt["options"], "sha256": orig_opt["sha256"]},
        after_data={"options": upd_opt["after"], "sha256": upd_opt["after_sha256"]},
        metadata={"after_sha256": upd_opt["after_sha256"]},
    )
    rb_opt = svc.execute_rollback(
        "mock-staging",
        opt_row["change_id"],
        actor="oscar",
        expected_before_sha256=opt_row["before_sha256"],
        bridge_client=bc,
    )
    assert rb_opt.ok is True
    assert bc.get_options(keys=["blogdescription"])["options"] == orig_opt["options"]

    # E. seo_redirect rollback
    orig_red = bc.seo_redirects()
    upd_red = bc.seo_apply_redirects(
        change_id="chg-red-1",
        rules=[{"op": "upsert", "source": "/gammal", "target": "/ny", "status_code": 301, "enabled": True}],
        expected_before_sha256=orig_red["before_sha256"],
    )
    red_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="seo_redirect",
        transport="bridge",
        actor="oscar",
        summary="Added redirect /gammal -> /ny",
        target_ref="seo:redirects",
        before_data={"redirects": orig_red["redirects"], "before_sha256": orig_red["before_sha256"]},
        after_data={"redirects": upd_red["after"]["redirects"], "after_sha256": upd_red["after_sha256"]},
        metadata={"after_sha256": upd_red["after_sha256"]},
    )
    rb_red = svc.execute_rollback(
        "mock-staging",
        red_row["change_id"],
        actor="oscar",
        expected_before_sha256=red_row["before_sha256"],
        bridge_client=bc,
    )
    assert rb_red.ok is True
    assert all(r["source"] != "/gammal" for r in bc.seo_redirects()["redirects"])

    # F. theme_styles rollback
    orig_css = bc.get_custom_styles(kind="custom_css")
    upd_css = bc.apply_custom_styles(
        change_id="chg-css-1",
        kind="custom_css",
        content="body { background: #000; }",
        expected_before_sha256=orig_css["sha256"],
    )
    css_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="theme_styles",
        transport="bridge",
        actor="oscar",
        summary="Updated custom_css",
        target_ref="theme:custom_css",
        before_data={"kind": "custom_css", "content": orig_css["content"], "sha256": orig_css["sha256"]},
        after_data={"kind": "custom_css", "content": upd_css["after"], "sha256": upd_css["after_sha256"]},
        metadata={"kind": "custom_css", "after_sha256": upd_css["after_sha256"]},
    )
    rb_css = svc.execute_rollback(
        "mock-staging",
        css_row["change_id"],
        actor="oscar",
        expected_before_sha256=css_row["before_sha256"],
        bridge_client=bc,
    )
    assert rb_css.ok is True
    assert bc.get_custom_styles(kind="custom_css")["content"] == orig_css["content"]

    # G. preview_batch_rollback partial errors (corrupted snapshot blocks batch)
    batch_id = "Batch.Partial:01"
    r1 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="seo_meta",
        transport="bridge",
        actor="oscar",
        summary="Item 1",
        target_ref="product:501",
        before_data={"object_type": "product", "object_id": 501, "meta_title": "A"},
        after_data={"object_type": "product", "object_id": 501, "meta_title": "B"},
        batch_id=batch_id,
    )
    tr.seo_entities_store.setdefault(
        ("product", 501), {"object_type": "product", "object_id": 501}
    )["meta_title"] = "B"
    r2 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="seo_meta",
        transport="bridge",
        actor="oscar",
        summary="Item 2 corrupted",
        target_ref="product:502",
        before_data={"object_type": "product", "object_id": 502, "meta_title": "C"},
        after_data={"object_type": "product", "object_id": 502, "meta_title": "D"},
        batch_id=batch_id,
    )
    # Corrupt r2's snapshot file so verify_snapshot fails
    snap_path = ledger.snapshots.change_dir("mock-staging", r2["change_id"]) / "before.json"
    snap_path.write_text('{"corrupted": true}', encoding="utf-8")

    b_prev = svc.preview_batch_rollback("mock-staging", batch_id, actor="oscar", bridge_client=bc)
    assert b_prev["ok"] is True
    assert b_prev["total"] == 2
    assert b_prev["rollbackable_count"] == 1
    assert b_prev["blocked_count"] == 1
    assert b_prev["can_rollback"] is False
    assert b_prev["block_reason"] in {"SnapshotCorrupted", "SnapshotDigestMismatch", "DigestMismatch"}
    assert r1["change_id"] in b_prev["change_ids"]


# --------------------------------------------------------------------------- #
# 4. plugin_diagnostics, plugin_exec, tools/plugins hardening
# --------------------------------------------------------------------------- #


def test_plugin_diagnostics_wsod_sftp_fallback_unavailable_and_tool_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))

    class _DownBridge:
        is_live = True

        def plugin_diagnostics(self, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError("HTTP 500 WSOD")

    class _FakeDt:
        def read_debug_log_tail(self, max_lines: int = 80) -> dict[str, Any]:
            del max_lines
            return {"ok": True, "lines": ["[fatal] Out of memory in broken.php"]}

        def list_quarantined(self) -> dict[str, Any]:
            return {
                "ok": True,
                "plugins": [{"target": "broken", "quarantine_name": "broken.azom-quarantine-1234abcd"}],
                "mu_plugins": [],
            }

    # 1. WSOD SFTP fallback reads debug_log_tail + quarantined plugins
    psvc = PluginOpsService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda _s: _DownBridge(),
        deploy_transport_factory=lambda _s: _FakeDt(),
    )
    res_fb = psvc.plugin_diagnostics("mock-staging", actor="oscar", log_lines=20)
    assert res_fb.ok is True
    assert res_fb.data["source"] == "sftp_fallback"
    assert res_fb.data["debug_log_tail"] == ["[fatal] Out of memory in broken.php"]
    assert res_fb.data["quarantined"]["plugins"][0]["target"] == "broken"

    # 2. Live mode with Bridge failing and no SFTP deploy transport -> DiagnosticsUnavailable
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    psvc_unavail = PluginOpsService(
        data_dir=tmp_path,
        registry_path=REPO_ROOT / "config" / "wp_sites.yaml",
        bridge_factory=lambda _s: _DownBridge(),
        deploy_transport_factory=lambda _s: None,
    )
    res_unavail = psvc_unavail.plugin_diagnostics("azom-no", actor="oscar")
    assert res_unavail.ok is False
    assert res_unavail.data["error_class"] == "DiagnosticsUnavailable"

    # 3. wp_plugin_diagnostics reads modified_gmt / bytes / plugin_file / error_message & source
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    fake_diag_svc = SimpleNamespace(
        plugin_diagnostics=lambda _sid, **_kw: SimpleNamespace(
            ok=True,
            data={
                "paused_plugins": [
                    {
                        "slug": "broken-plugin",
                        "plugin_file": "broken-plugin/broken.php",
                        "error_message": "Fatal error in broken.php",
                    }
                ],
                "debug_log_tail": ["PHP Fatal error: syntax error"],
                "hook_map": {
                    "init": [
                        {
                            "priority": 10,
                            "callback": "broken_init",
                            "source": "plugin:broken-plugin",
                        }
                    ]
                },
                "available_backups": [
                    {
                        "backup_id": "pbackup-chg-1234567890ab-broken-plugin.zip",
                        "slug": "broken-plugin",
                        "modified_gmt": "2026-12-01T10:00:00Z",
                        "bytes": 4096,
                    }
                ],
                "bridge_health": {"bridge_version": "2.0.0"},
                "sftp_rescue_available": True,
                "live_calls": False,
            },
        )
    )
    fake_tools = SimpleNamespace(
        service=fake_diag_svc,
        _site_model=lambda _sid: None,
        _scrub_bounded=lambda _site, text, max_len=200: str(text)[:max_len],
    )
    out = handle_plugin_diagnostics(
        fake_tools,
        ToolContext(actor="oscar", site_id="mock-staging"),
        {"hooks": ["init"], "log_lines": 20},
    )
    payload = out.data
    assert payload["ok"] is True
    assert payload["paused_plugins"][0]["plugin_file"] == "broken-plugin/broken.php"
    assert payload["paused_plugins"][0]["error"] == "Fatal error in broken.php"
    assert payload["available_backups"][0]["created_at"] == "2026-12-01T10:00:00Z"
    assert payload["available_backups"][0]["size_bytes"] == 4096
    assert payload["hook_map"]["init"][0]["source"] == "plugin:broken-plugin"


def test_plugin_exec_rollback_http_500_records_rollback_probe_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_PLUGIN_MUTATE_KILL", raising=False)

    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)
    psvc = PluginOpsService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda _s: bc,
    )

    # Seed update change with backup_id
    upd = bc.update_plugin(
        change_id="chg-112233445566",
        plugin_file="wordpress-seo/wp-seo.php",
        target_version="24.0",
    )
    chg_row = psvc.ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_update",
        transport="bridge",
        actor="oscar",
        summary="Updated Yoast",
        target_ref="plugin:wordpress-seo",
        before_data={"slug": "wordpress-seo", "plugin_file": "wordpress-seo/wp-seo.php", "backup_id": upd["backup_id"]},
        after_data={"slug": "wordpress-seo", "plugin_file": "wordpress-seo/wp-seo.php", "version": "24.0"},
        metadata={"slug": "wordpress-seo", "plugin_file": "wordpress-seo/wp-seo.php", "backup_id": upd["backup_id"]},
    )

    plan = psvc.plan_plugin_recovery(
        "mock-staging",
        actor="oscar",
        slug="wordpress-seo",
        action="rollback_snapshot",
        change_id=chg_row["change_id"],
    )
    assert plan.ok is True
    plan_id = plan.data["plan_id"]
    plan_sha = plan.data["plan_sha256"]

    def _raise_500(**_kw: Any) -> dict[str, Any]:
        raise BridgeError(
            "HTTP 500 canary probe failed",
            status=500,
            error_code="canary_probe_failed",
            bridge_response={
                "ok": False,
                "http_status": 500,
                "error_code": "canary_probe_failed",
                "error": "Post-rollback canary 500",
                "restored_version": "23.4",
            },
        )

    monkeypatch.setattr(bc, "rollback_plugin", _raise_500)

    res = psvc.execute_plugin_recovery_plan(
        "mock-staging",
        plan_id,
        actor="oscar",
        expected_sha256=plan_sha,
    )
    assert res.ok is False
    assert res.data["error_class"] == "RollbackFailed"
    rec_cid = res.data["change_id"]
    row = psvc.ledger.get_change("mock-staging", rec_cid)
    assert row is not None
    assert row["category"] == "plugin_rollback"
    assert row["status"] == "rollback_probe_failed"
    assert row["metadata"]["http_status"] == 500


# --------------------------------------------------------------------------- #
# 5. seo/service.py, seo/service_proposals.py, shop_intel/collectors.py
# --------------------------------------------------------------------------- #


def test_seo_pagination_compensating_rollback_chunked_batch_and_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AZOM_SEO_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    # Seed 115 products + media so pagination fetches > 1 page (limit=100 per page)
    base_ent = dict(tr.seo_entities_store[("product", 501)])
    base_med = dict(tr.seo_media_store[101])
    for idx in range(1000, 1115):
        ent = {
            **base_ent,
            "object_id": idx,
            "slug": f"prod-{idx}",
            "title": f"Prod {idx}",
            "meta_title": f"Meta {idx}",
        }
        ent["before_sha256"] = canonical_sha256(
            {
                k: str(ent.get(k) or "") if k != "robots" else (str(ent.get(k) or "") or "index,follow")
                for k in (
                    "title",
                    "slug",
                    "excerpt",
                    "meta_title",
                    "meta_description",
                    "focus_keyphrase",
                    "canonical",
                    "robots",
                    "og_title",
                    "og_description",
                    "schema_type",
                )
            }
        )
        tr.seo_entities_store[("product", idx)] = ent
        med = {**base_med, "media_id": idx, "filename": f"img-{idx}.jpg", "alt_text": f"Alt {idx}"}
        tr.seo_media_store[idx] = med

    bc = WpBridgeClient(site_id="mock-staging", transport=tr)
    woo = WooCommerceClient(base_url="https://mock.local", transport=InMemoryWooTransport())
    wp = WordPressClient(base_url="https://mock.local", transport=InMemoryWpTransport())

    seo_svc = SeoStudioService(
        data_dir=tmp_path,
        bridge_client_factory=lambda _s: bc,
        woo_client_factory=lambda **_k: woo,
        wp_client_factory=lambda **_k: wp,
    )

    # 1. Multi-page pagination beyond page=1
    site = seo_svc._resolve_site("mock-staging", market="no")
    _ov, ents, meds, _cats, _srcs = seo_svc._load_entities_and_media(site, market="no", limit=115)
    assert len(ents) == 115
    assert len(meds) == 115

    # 2. Split-transport compensating Bridge rollback on WooCommerce REST error
    orig_meta_title = tr.seo_entities_store[("product", 501)]["meta_title"]
    prop = seo_svc.propose_fix(
        site_id="mock-staging",
        fix_type="product_seo",
        target_type="product",
        target_id="501",
        proposed={"meta_title": "Ny Split Titel", "short_description": "Ny kort beskrivning"},
        summary="Split-transport test",
        actor="jonatan",
    )
    assert prop["ok"] is True
    pid = prop["plan"]["plan_id"]
    psha = prop["plan"]["plan_sha256"]

    def _boom_woo(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("Woo REST 502 Bad Gateway")

    monkeypatch.setattr(woo, "update_product", _boom_woo)
    fail_apply = seo_svc.apply_fix(site_id="mock-staging", plan_id=pid, actor="oscar", expected_sha256=psha)
    assert fail_apply["ok"] is False
    assert fail_apply["compensating_rollback"]["ok"] is True
    # Bridge value was compensated back to original
    assert tr.seo_entities_store[("product", 501)]["meta_title"] == orig_meta_title
    # Plan returned to pending
    assert seo_svc.get_fix_plan(pid)["status"] == "pending"

    # 3. Chunked 50+ item apply_batch (55 Bridge meta items + 1 woo_content_fields + 1 wp_content_fields)
    monkeypatch.undo()
    woo2 = WooCommerceClient(base_url="https://mock.local", transport=InMemoryWooTransport())
    seo_svc2 = SeoStudioService(
        data_dir=tmp_path,
        bridge_client_factory=lambda _s: bc,
        woo_client_factory=lambda **_k: woo2,
        wp_client_factory=lambda **_k: wp,
    )
    batch_items: list[dict[str, Any]] = [
        {
            "fix_type": "seo_meta",
            "target_type": "product",
            "target_id": str(idx),
            "proposed": {"meta_title": f"Opt {idx}"},
            "summary": f"Meta {idx}",
        }
        for idx in range(1000, 1055)
    ]
    batch_items.append(
        {
            "fix_type": "product_seo",
            "target_type": "product",
            "target_id": "501",
            "proposed": {"short_description": "Uppdaterad kort beskrivning via batch"},
            "summary": "Woo content fields",
        }
    )
    batch_items.append(
        {
            "fix_type": "page_seo",
            "target_type": "page",
            "target_id": "2",
            "proposed": {"content": "<p>Uppdaterad WP-text via batch</p>"},
            "summary": "WP content fields",
        }
    )

    batch_chunks: list[int] = []
    orig_batch_meta = bc.seo_batch_update_meta

    def _spy_batch_meta(*, change_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        batch_chunks.append(len(items))
        return orig_batch_meta(change_id=change_id, items=items)

    monkeypatch.setattr(bc, "seo_batch_update_meta", _spy_batch_meta)
    def _save_batch(svc_obj: SeoStudioService, batch_id_str: str, raw_items: list[dict[str, Any]]) -> str:
        pinned_items: list[dict[str, Any]] = []
        hash_items: list[dict[str, Any]] = []
        for idx_i, raw_i in enumerate(raw_items, start=1):
            before, bsha = svc_obj._fetch_current_target_state(
                site,
                fix_type=raw_i["fix_type"],
                target_type=raw_i["target_type"],
                target_id=raw_i["target_id"],
                market="no",
                proposed=raw_i["proposed"],
            )
            pinned_items.append(
                {
                    "index": idx_i,
                    "fix_type": raw_i["fix_type"],
                    "target_type": raw_i["target_type"],
                    "target_id": raw_i["target_id"],
                    "url": "",
                    "summary": raw_i.get("summary") or f"{raw_i['target_type']}:{raw_i['target_id']}",
                    "issue_codes": [],
                    "before": before,
                    "proposed": raw_i["proposed"],
                    "before_sha256": bsha,
                    "status": "pending",
                    "change_id": "",
                    "error": "",
                }
            )
            hash_items.append(
                {
                    "fix_type": raw_i["fix_type"],
                    "target_type": raw_i["target_type"],
                    "target_id": raw_i["target_id"],
                    "before_sha256": bsha,
                    "proposed": raw_i["proposed"],
                }
            )
        manifest_sha = canonical_sha256(
            {
                "batch_id": batch_id_str,
                "site_id": site.id,
                "audit_id": "seoa-test-1",
                "market": "no",
                "scope": "all",
                "items": hash_items,
            }
        )
        now_dt = datetime.now(UTC)
        batch_obj = SeoFixBatch(
            batch_id=batch_id_str,
            site_id=site.id,
            audit_id="seoa-test-1",
            market="no",
            scope="all",
            summary=f"Batch {batch_id_str}",
            items=pinned_items,
            item_count=len(pinned_items),
            plan_sha256=manifest_sha,
            status="pending",
            executed=False,
            approval_required=True,
            created_at=now_dt.isoformat(),
            expires_at=(now_dt + timedelta(hours=12)).isoformat(),
            actor="jonatan",
        )
        svc_obj.store.save_fix_batch(batch_obj.to_dict())
        return manifest_sha

    bid = "seob-test57-0001"
    bsha = _save_batch(seo_svc2, bid, batch_items)

    apply_b = seo_svc2.apply_batch(site_id="mock-staging", batch_id=bid, actor="oscar", expected_sha256=bsha)
    assert apply_b["ok"] is True
    assert apply_b["applied_count"] == 57
    assert batch_chunks == [50, 5]
    assert woo2.get_product("501")["short_description"] == "Uppdaterad kort beskrivning via batch"

    # 4. 404 rest_no_route legacy fallback to per-item seo_update_meta
    def _legacy_404(**_k: Any) -> dict[str, Any]:
        raise BridgeError("No route was found", status=404, error_code="rest_no_route")

    monkeypatch.setattr(bc, "seo_batch_update_meta", _legacy_404)
    per_item_calls: list[int] = []
    orig_single_meta = bc.seo_update_meta

    def _spy_single(**kwargs: Any) -> dict[str, Any]:
        per_item_calls.append(int(kwargs["object_id"]))
        return orig_single_meta(**kwargs)

    monkeypatch.setattr(bc, "seo_update_meta", _spy_single)
    leg_bid = "seob-legacy404-01"
    leg_sha = _save_batch(
        seo_svc2,
        leg_bid,
        [
            {
                "fix_type": "seo_meta",
                "target_type": "product",
                "target_id": "1060",
                "proposed": {"meta_title": "Legacy Fallback Title"},
            }
        ],
    )
    res_leg = seo_svc2.apply_batch(
        site_id="mock-staging",
        batch_id=leg_bid,
        actor="oscar",
        expected_sha256=leg_sha,
    )
    assert res_leg["ok"] is True
    assert per_item_calls == [1060]


def test_shop_intel_collectors_theme_resolution_bridge_first_rbac_and_sensitive_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    site = _make_site("mock-staging", environment="staging", files_root="/var/www/staging")
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    # Provide health["theme"] dict + sensitive file alongside safe theme file
    tr.files["theme/azom-child/style.css"] = b"/* Azom Child */\n"
    tr.files["theme/azom-child/.env"] = b"DB_PASSWORD=topsecret\n"
    tr.files["theme/azom-child/wp-config.php"] = b"<?php define('DB_PASSWORD', 'secret');\n"
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)
    orig_health = bc.health

    def _health_with_theme_dict() -> dict[str, Any]:
        h = orig_health()
        h["theme"] = {"stylesheet": "azom-child", "parent": "twentytwentyfive"}
        return h

    monkeypatch.setattr(bc, "health", _health_with_theme_dict)
    monkeypatch.setattr(
        bc,
        "shop_intel_bundle",
        lambda: {
            "ok": True,
            "health": _health_with_theme_dict(),
            "woo_config": bc.woo_config(),
            "theme_architecture": bc.theme_architecture(),
            "security_audit": bc.security_audit(),
            "performance": bc.performance_diagnostics(),
            "seo_overview": bc.seo_overview(),
            "plugins": bc.plugin_inventory(include_updates=False),
        },
    )

    cfg = load_shop_intel_config()
    woo = WooCommerceClient(base_url="https://mock.local", transport=InMemoryWooTransport())
    # Empty themes list from WP REST so health["theme"] resolution is exercised
    wp = WordPressClient(base_url="https://mock.local", transport=InMemoryWpTransport())
    monkeypatch.setattr(wp, "list_themes", lambda: [])

    # 1. Oscar (WP_OPS_ADMIN) uses Bridge files_tree + get_snapshot and excludes sensitive_relative()
    sig_oscar = collect_shop_signals(
        site,
        actor=resolve_actor("oscar"),
        domains=("theme_architecture", "security_posture", "platform_rules"),
        mode="full",
        cfg=cfg,
        data_dir=tmp_path,
        woo_client_factory=lambda **_k: woo,
        wp_client_factory=lambda **_k: wp,
        bridge_client_factory=lambda _s: bc,
    )
    assert sig_oscar["theme_files"]["sftp_source"] == "wp_bridge"
    assert "style.css" in sig_oscar["theme_files"]["files"]
    assert ".env" not in sig_oscar["theme_files"]["files"]
    assert "wp-config.php" not in sig_oscar["theme_files"]["files"]
    assert "wp_bridge:shop_intel_bundle" in sig_oscar["sources"]

    # 2. Jonatan (viewer, lacks WP_OPS_OPERATE/ADMIN) gets skipped_rbac for theme files
    sig_jonatan = collect_shop_signals(
        site,
        actor=resolve_actor("jonatan"),
        domains=("theme_architecture", "security_posture"),
        mode="full",
        cfg=cfg,
        data_dir=tmp_path,
        woo_client_factory=lambda **_k: woo,
        wp_client_factory=lambda **_k: wp,
        bridge_client_factory=lambda _s: bc,
    )
    assert sig_jonatan["theme_files"] == {"sftp_source": "skipped_rbac", "files": {}}


# --------------------------------------------------------------------------- #
# 6. wp_ops/health.py HealthChecker gating
# --------------------------------------------------------------------------- #


def test_health_checker_mock_default_and_strict_live_bridge_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    store = WpOpsStore(tmp_path / "wp_ops_state.json")
    policy = WpOpsPolicy(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    backups = BackupService(store=store, policy=policy)

    factory_calls = 0
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)

    def _factory(_site: Site) -> WpBridgeClient:
        nonlocal factory_calls
        factory_calls += 1
        return bc

    checker = HealthChecker(
        store=store,
        policy=policy,
        backups=backups,
        uptime=MockUptime(),
        rest=MockRest(),
        bridge_factory=_factory,
    )

    # 1. Mock mode default: never calls bridge_factory, live_calls=False
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    res_mock = checker.run_checks("mock-staging", actor="oscar", scheduled=True)
    assert res_mock.ok is True
    assert factory_calls == 0
    assert res_mock.data["live_calls"] is False
    assert "bridge_health" not in res_mock.data

    # 2. Live mode WITHOUT AZOM_WP_BRIDGE_ENABLED=1: still does NOT call bridge_factory
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("AZOM_WP_BRIDGE_ENABLED", raising=False)
    policy_live = WpOpsPolicy(registry_path=REPO_ROOT / "config" / "wp_sites.yaml", data_dir=tmp_path)
    checker_live = HealthChecker(
        store=store,
        policy=policy_live,
        backups=BackupService(store=store, policy=policy_live),
        uptime=MockUptime(),
        rest=MockRest(),
        bridge_factory=_factory,
    )
    res_no_bridge = checker_live.run_checks("azom-no", actor="oscar", scheduled=True)
    assert res_no_bridge.ok is True
    assert factory_calls == 0
    assert res_no_bridge.data["live_calls"] is False

    # 3. Live mode WITH AZOM_WP_BRIDGE_ENABLED=1: enriches bridge_health & security_audit
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    res_live = checker_live.run_checks("azom-no", actor="oscar", scheduled=True)
    assert res_live.ok is True
    assert factory_calls == 1
    assert "bridge_health" in res_live.data
    assert "security_audit" in res_live.data
    assert any(c["check"] == "security_audit" for c in res_live.data["checks"])


# --------------------------------------------------------------------------- #
# 7. Dashboard /wp/* routes & template assertions
# --------------------------------------------------------------------------- #


def test_dashboard_wp_v2_routes_rbac_csrf_banners_and_single_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id = "Batch.V2:01"

    def _seed(data_dir: Path) -> None:
        ledger = ChangeLedger(data_dir=data_dir)
        ledger.record_change(
            site_id="mock-staging",
            environment="staging",
            category="seo_meta",
            transport="bridge",
            actor="oscar",
            summary="Batch change V2",
            target_ref="product:501",
            before_data={"object_type": "product", "object_id": 501, "meta_title": "Before"},
            after_data={"object_type": "product", "object_id": 501, "meta_title": "After"},
            batch_id=batch_id,
        )
        write_theme_file(data_dir, "mock-staging", "azom-child", "style.css", "body { color: #111; }")

    _app, client = _setup_dashboard(tmp_path, monkeypatch, seed_fn=_seed)
    jonatan = dashboard_auth_headers(client, "jonatan")
    oscar = dashboard_auth_headers(client, "oscar")

    # 1. Jonatan POST /bridge/health allowed
    h_resp = client.post("/wp/mock-staging/bridge/health", headers=jonatan)
    assert h_resp.status_code in (200, 302)

    # 2. BATCH_ID_RE accepts uppercase / ':' / '.' on changes filter & batch rollback
    chg_resp = client.get(f"/wp/mock-staging/changes?batch_id={batch_id}", headers=jonatan)
    assert chg_resp.status_code == 200
    assert batch_id in chg_resp.get_data(as_text=True)

    # 3. GET /plugins calls plugin_inventory ONLY ONCE
    inv_calls = 0
    orig_inv = PluginOpsService.plugin_inventory

    def _spy_inv(self: PluginOpsService, *args: Any, **kwargs: Any):
        nonlocal inv_calls
        inv_calls += 1
        return orig_inv(self, *args, **kwargs)

    monkeypatch.setattr(PluginOpsService, "plugin_inventory", _spy_inv)
    plg_resp = client.get("/wp/mock-staging/plugins", headers=jonatan)
    assert plg_resp.status_code == 200
    assert inv_calls == 1

    # 4. POST /plugins/toggle Oscar-only, CSRF enforced, self-protects azom-ops-bridge
    assert (
        client.post(
            "/wp/mock-staging/plugins/toggle",
            data={"plugin_file": "contact-form-7/wp-contact-form-7.php", "active": "1"},
            headers=jonatan,
        ).status_code
        == 403
    )
    oscar_no_csrf = {k: v for k, v in oscar.items() if k != "X-CSRF-Token"}
    assert (
        client.post(
            "/wp/mock-staging/plugins/toggle",
            data={"plugin_file": "contact-form-7/wp-contact-form-7.php", "active": "1"},
            headers=oscar_no_csrf,
        ).status_code
        == 400
    )
    self_prot = client.post(
        "/wp/mock-staging/plugins/toggle",
        data={"plugin_file": "azom-ops-bridge/azom-ops-bridge.php", "active": "0"},
        headers=oscar,
        follow_redirects=True,
    )
    assert self_prot.status_code == 200
    assert "självskyddat" in self_prot.get_data(as_text=True)

    ok_toggle = client.post(
        "/wp/mock-staging/plugins/toggle",
        data={"plugin_file": "contact-form-7/wp-contact-form-7.php", "active": "1"},
        headers=oscar,
    )
    assert ok_toggle.status_code in (200, 302)

    # 5. diagnostics / canary / gc / jobs/<id> routes & RBAC / CSRF
    diag_json = client.get("/wp/mock-staging/bridge/diagnostics?format=json", headers=jonatan)
    assert diag_json.status_code == 200
    diag_data = diag_json.get_json()
    assert diag_data["ok"] is True
    assert "woo_config" in diag_data["diagnostics"]

    diag_html = client.get("/wp/mock-staging/bridge/diagnostics", headers=jonatan)
    assert diag_html.status_code == 200

    canary_j = client.post("/wp/mock-staging/bridge/canary", data={"canary_paths": "/,/shop/"}, headers=jonatan)
    assert canary_j.status_code in (200, 302)
    assert client.post("/wp/mock-staging/bridge/canary", headers=oscar_no_csrf).status_code == 400

    assert client.post("/wp/mock-staging/bridge/gc", headers=jonatan).status_code == 403
    assert client.post("/wp/mock-staging/bridge/gc", headers=oscar_no_csrf).status_code == 400
    assert client.post("/wp/mock-staging/bridge/gc", headers=oscar).status_code in (200, 302)

    assert client.get("/wp/mock-staging/bridge/jobs/missing-job-1", headers=jonatan).status_code == 404

    # 6. Version-drift & vault_in_uploads banners across wp_changes, wp_site, wp_plugins
    cache_path = tmp_path / "wp_bridge_health.json"
    cache_path.write_text(
        json.dumps(
            {
                "mock-staging": {
                    "mock_mode": True,
                    "checked_at": "2026-12-02T12:00:00+00:00",
                    "health": {"bridge_version": "1.2.0", "vault_in_uploads": True},
                }
            }
        ),
        encoding="utf-8",
    )
    changes_banner_html = client.get("/wp/mock-staging/changes", headers=jonatan).get_data(as_text=True)
    assert 'data-bridge-version-drift="true"' in changes_banner_html
    assert 'data-vault-in-uploads="true"' in changes_banner_html

    site_banner_html = client.get("/wp/mock-staging", headers=jonatan).get_data(as_text=True)
    assert 'data-bridge-version-drift="true"' in site_banner_html
    assert 'data-vault-in-uploads="true"' in site_banner_html
    assert 'data-bridge-ops-card="true"' in site_banner_html

    def _drifted_inv(self: PluginOpsService, *args: Any, **kwargs: Any):
        res = orig_inv(self, *args, **kwargs)
        if res.ok and isinstance(res.data, dict):
            for p in res.data.get("plugins") or []:
                if p.get("is_bridge"):
                    p["version"] = "1.2.0"
        return res

    monkeypatch.setattr(PluginOpsService, "plugin_inventory", _drifted_inv)
    plugins_banner_html = client.get("/wp/mock-staging/plugins", headers=jonatan).get_data(as_text=True)
    assert 'data-bridge-version-drift="true"' in plugins_banner_html

    # 7. files_routes Bridge-first tree/search + no hidden content input in wp_files.html
    monkeypatch.setattr("wp.files_routes._bridge_active", lambda: True)
    tr_files = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    tr_files.files["theme/azom-child/style.css"] = b".hero { color: #0f0; }\n"
    tr_files.files["theme/azom-child/inc/helpers.php"] = b"<?php // azom helper\n"
    bc_files = WpBridgeClient(site_id="mock-staging", transport=tr_files)
    monkeypatch.setattr(WpOpsService, "_bridge_client_for_site", lambda _self, _site: bc_files)

    tree_resp = client.get("/wp/mock-staging/files?kind=theme&slug=azom-child", headers=oscar)
    assert tree_resp.status_code == 200
    tree_html = tree_resp.get_data(as_text=True)
    assert "inc/helpers.php" in tree_html

    search_resp = client.get("/wp/mock-staging/files?kind=theme&slug=azom-child&q=azom", headers=oscar)
    assert search_resp.status_code == 200
    search_html = search_resp.get_data(as_text=True)
    assert "data-files-search-results" in search_html
    assert "inc/helpers.php" in search_html

    file_edit_resp = client.get(
        "/wp/mock-staging/files?kind=theme&slug=azom-child&path=style.css", headers=oscar
    )
    assert file_edit_resp.status_code == 200
    file_edit_html = file_edit_resp.get_data(as_text=True)
    assert '<input type="hidden" name="content"' not in file_edit_html
    wp_files_src = (REPO_ROOT / "infrastructure" / "dashboard" / "templates" / "wp_files.html").read_text(
        encoding="utf-8"
    )
    assert '<input type="hidden" name="content"' not in wp_files_src
