"""Tests for Oscar runtime feature flags (`feature_flags.py`, `/oscar/flags`, `/shop-intel`)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH_DIR = ROOT / "infrastructure" / "dashboard"


class _CspAuditParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.bad_scripts: list[str] = []
        self.inline_styles: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "script" and not attr_map.get("src"):
            self.bad_scripts.append("inline <script> without src")
        for k, v in attrs:
            if k.lower().startswith("on"):
                self.bad_scripts.append(f"inline handler {k}={v!r}")
            if k.lower() == "style":
                self.inline_styles.append(str(v))


def _load_dashboard_app():
    if str(ROOT / "skills") not in sys.path:
        sys.path.insert(0, str(ROOT / "skills"))
    if str(DASH_DIR) not in sys.path:
        sys.path.insert(0, str(DASH_DIR))
    for name in (
        "azom_dashboard_flags",
        "auth",
        "cases_routes",
        "core_routes",
        "health_routes",
        "marketing_routes",
        "oauth_routes",
        "oscar_routes",
        "research_routes",
        "secret_probes",
        "seo_routes",
        "settings_store",
        "shop_intel_routes",
        "status",
        "support",
        "webhooks",
        "wp",
        "wp_routes",
    ):
        sys.modules.pop(name, None)
    for key in [k for k in list(sys.modules) if k.startswith(("wp.", "infrastructure.dashboard.wp"))]:
        sys.modules.pop(key, None)

    spec = importlib.util.spec_from_file_location("azom_dashboard_flags", DASH_DIR / "app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["azom_dashboard_flags"] = mod
    spec.loader.exec_module(mod)
    mod._configure_secret_key()
    mod.app.config["TESTING"] = True
    return mod


def _basic_headers(user: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{user}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _csrf_for(client, user: str = "oscar") -> str:
    resp = client.get("/oscar" if user == "oscar" else "/", headers=_basic_headers(user))
    assert resp.status_code == 200
    m = re.search(r'(?:name="_csrf"\s+value|data-logout-csrf)="([^"]+)"', resp.get_data(as_text=True))
    assert m, "CSRF token missing in page"
    return m.group(1)


@pytest.fixture()
def flags_env(tmp_path: Path, monkeypatch):
    from ecom_ops.feature_flags import clear_feature_flags_cache
    from ecom_ops.runtime_env import reset_bootstrap_for_tests

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    for k in (
        "AZOM_SHOP_INTEL_LIVE_ENABLED",
        "AZOM_SHOP_INTEL_KILL",
        "AZOM_SHOP_INTEL_INJECT",
        "AZOM_WP_BRIDGE_ENABLED",
        "AZOM_WP_DEPLOY_KILL",
        "AZOM_WPORG_INTEL",
    ):
        monkeypatch.delenv(k, raising=False)
    clear_feature_flags_cache()
    reset_bootstrap_for_tests()
    yield tmp_path
    clear_feature_flags_cache()
    reset_bootstrap_for_tests()


def test_protected_overlay_keys_and_apply_overlays_stay_closed(flags_env: Path, monkeypatch):
    from ecom_ops.runtime_env import PROTECTED_OVERLAY_KEYS, apply_overlays, overlay_key_allowed

    assert "AZOM_SHOP_INTEL_LIVE_ENABLED" in PROTECTED_OVERLAY_KEYS
    assert "AZOM_WP_BRIDGE_ENABLED" in PROTECTED_OVERLAY_KEYS
    assert "AZOM_USE_MOCK" in PROTECTED_OVERLAY_KEYS
    assert overlay_key_allowed("AZOM_SHOP_INTEL_LIVE_ENABLED") is False

    (flags_env / "runtime.env").write_text("AZOM_SHOP_INTEL_LIVE_ENABLED=1\n", encoding="utf-8")
    (flags_env / "secrets.env").write_text("AZOM_WP_BRIDGE_ENABLED=1\n", encoding="utf-8")
    applied = apply_overlays(data_dir=flags_env)
    assert applied == []
    assert "AZOM_SHOP_INTEL_LIVE_ENABLED" not in os.environ
    assert "AZOM_WP_BRIDGE_ENABLED" not in os.environ


def test_feature_flags_store_crud_perms_and_kill_precedence(flags_env: Path, monkeypatch):
    from ecom_ops.feature_flags import (
        TOGGLEABLE_FEATURE_FLAGS,
        effective_flag_rows,
        feature_flags_path,
        reset_all_feature_flags,
        save_feature_flag,
    )
    from ecom_ops.integrations.wp.bridge_client import bridge_enabled
    from ecom_ops.runtime_env import env_flag
    from ecom_ops.shop_intel.config import shop_intel_inject_enabled, shop_intel_live_enabled
    from ecom_ops.wp_ops.config import wporg_intel_live_enabled

    assert len(TOGGLEABLE_FEATURE_FLAGS) == 19
    assert shop_intel_live_enabled() is False
    assert bridge_enabled() is False
    assert shop_intel_inject_enabled() is True
    assert wporg_intel_live_enabled() is False

    # Protected/kill-switch flags must be rejected
    for forbidden in ("AZOM_USE_MOCK", "AZOM_NULL_SEND", "AZOM_SHOP_INTEL_KILL", "AZOM_WP_DEPLOY_KILL", "UNKNOWN_KEY"):
        with pytest.raises(ValueError):
            save_feature_flag(forbidden, True, data_dir=flags_env)

    # Toggle live flags cleanly without modifying os.environ
    save_feature_flag("AZOM_SHOP_INTEL_LIVE_ENABLED", True, actor="oscar", data_dir=flags_env)
    save_feature_flag("AZOM_WP_BRIDGE_ENABLED", True, actor="oscar", data_dir=flags_env)
    save_feature_flag("AZOM_SHOP_INTEL_INJECT", False, actor="oscar", data_dir=flags_env)
    save_feature_flag("AZOM_WPORG_INTEL", True, actor="oscar", data_dir=flags_env)

    path = feature_flags_path(flags_env)
    assert path.is_file()
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600

    assert env_flag("AZOM_SHOP_INTEL_LIVE_ENABLED") is True
    assert shop_intel_live_enabled() is True
    assert bridge_enabled() is True
    assert shop_intel_inject_enabled() is False
    assert wporg_intel_live_enabled() is True

    # Process-env kill switch always wins
    monkeypatch.setenv("AZOM_SHOP_INTEL_KILL", "1")
    assert shop_intel_live_enabled() is False
    monkeypatch.delenv("AZOM_SHOP_INTEL_KILL")
    assert shop_intel_live_enabled() is True

    # AZOM_USE_MOCK=1 always wins
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    assert shop_intel_live_enabled() is False
    assert bridge_enabled() is False
    monkeypatch.setenv("AZOM_USE_MOCK", "0")

    # Inherit removes override
    save_feature_flag("AZOM_SHOP_INTEL_INJECT", None, actor="oscar", data_dir=flags_env)
    assert shop_intel_inject_enabled() is True
    rows = {r["key"]: r for r in effective_flag_rows(data_dir=flags_env)}
    assert rows["AZOM_SHOP_INTEL_LIVE_ENABLED"]["source"] == "dashboard"
    assert rows["AZOM_SHOP_INTEL_INJECT"]["source"] == "default"

    assert reset_all_feature_flags(actor="oscar", data_dir=flags_env) == 3
    assert shop_intel_live_enabled() is False


def test_dashboard_oscar_flags_rbac_csrf_csp_and_shop_intel_shortcut(flags_env: Path):
    from ecom_ops.shop_intel.config import shop_intel_live_enabled

    mod = _load_dashboard_app()
    client = mod.app.test_client()
    oscar = _basic_headers("oscar")
    jonatan = _basic_headers("jonatan")

    # Viewer (Jonatan) is denied /oscar/flags GET & POST (even with valid CSRF)
    j_csrf = _csrf_for(client, "jonatan")
    assert client.get("/oscar/flags", headers=jonatan).status_code == 403
    assert client.post(
        "/oscar/flags",
        data={"_csrf": j_csrf, "key": "AZOM_SHOP_INTEL_LIVE_ENABLED", "action": "enable"},
        headers=jonatan,
    ).status_code == 403

    # /shop-intel shows fail-closed banner; Oscar sees 1-click enable button, Jonatan does not
    si_j = client.get("/shop-intel", headers=jonatan)
    assert si_j.status_code == 200
    si_j_html = si_j.get_data(as_text=True)
    assert "Live-läge är spärrat (fail-closed)" in si_j_html
    assert "Aktivera live-insamling nu" not in si_j_html

    si_o = client.get("/shop-intel", headers=oscar)
    assert si_o.status_code == 200
    si_o_html = si_o.get_data(as_text=True)
    assert "Live-läge är spärrat (fail-closed)" in si_o_html
    assert "Aktivera live-insamling nu" in si_o_html

    # Oscar GET /oscar/flags passes strict CSP & lists all groups + kill switches
    get_resp = client.get("/oscar/flags", headers=oscar)
    assert get_resp.status_code == 200
    html = get_resp.get_data(as_text=True)
    assert 'data-oscar-flags="true"' in html
    assert "AZOM_SHOP_INTEL_LIVE_ENABLED" in html
    assert "AZOM_WP_BRIDGE_ENABLED" in html
    assert 'data-kill-switches="true"' in html
    parser = _CspAuditParser()
    parser.feed(html)
    assert parser.bad_scripts == []
    assert parser.inline_styles == []

    # Missing CSRF is rejected with 400
    assert client.post(
        "/oscar/flags",
        data={"key": "AZOM_SHOP_INTEL_LIVE_ENABLED", "action": "enable"},
        headers=oscar,
    ).status_code == 400

    csrf = _csrf_for(client, "oscar")

    # Protected key returns 400 JSON
    bad = client.post(
        "/oscar/flags",
        data={"_csrf": csrf, "key": "AZOM_USE_MOCK", "action": "enable"},
        headers={**oscar, "Accept": "application/json"},
    )
    assert bad.status_code == 400

    # Open-redirect next_url is ignored cleanly; valid local next_url redirects to /shop-intel
    ok_resp = client.post(
        "/oscar/flags",
        data={
            "_csrf": csrf,
            "key": "AZOM_SHOP_INTEL_LIVE_ENABLED",
            "action": "enable",
            "next_url": "/shop-intel?site_id=azom-no",
        },
        headers=oscar,
    )
    assert ok_resp.status_code == 302
    assert "/shop-intel?site_id=azom-no" in (ok_resp.headers.get("Location") or "")
    assert shop_intel_live_enabled() is True

    # /shop-intel banner is now gone!
    si_after = client.get("/shop-intel", headers=oscar)
    assert si_after.status_code == 200
    assert "Live-läge är spärrat (fail-closed)" not in si_after.get_data(as_text=True)

    # Audit log records the change
    audit_path = flags_env / "audit.jsonl"
    assert audit_path.is_file()
    entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("action") == "feature_flag_update" and e.get("target_id") == "AZOM_SHOP_INTEL_LIVE_ENABLED" for e in entries)

    # Disabling via POST works immediately
    off_resp = client.post(
        "/oscar/flags",
        data={"_csrf": csrf, "key": "AZOM_SHOP_INTEL_LIVE_ENABLED", "action": "disable"},
        headers={**oscar, "Accept": "application/json"},
    )
    assert off_resp.status_code == 200
    assert shop_intel_live_enabled() is False

    # Evil next_url is rejected safely back to /oscar/flags
    evil = client.post(
        "/oscar/flags",
        data={
            "_csrf": csrf,
            "key": "AZOM_SHOP_INTEL_LIVE_ENABLED",
            "action": "enable",
            "next_url": "https://evil.example/phish",
        },
        headers=oscar,
    )
    assert evil.status_code == 302
    assert (evil.headers.get("Location") or "").startswith("/oscar/flags")
