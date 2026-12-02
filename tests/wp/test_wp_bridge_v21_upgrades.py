"""Focused regression and contract tests for Azom Ops Bridge v2.1.0 & stack upgrades."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _helpers import (
    CONFIG_DIR,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
)

from ecom_ops import cli
from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.rbac import clear_rbac_cache, resolve_actor
from ecom_ops.seo.constants import VALID_META_TARGET_TYPES
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.seo.technical import _PRODUCT_ROBOTS_SECTIONS, analyze_robots_txt
from ecom_ops.shop_intel import load_shop_intel_config
from ecom_ops.shop_intel.analyzer import analyze_shop_signals
from ecom_ops.shop_intel.collectors import collect_shop_signals
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.models import WpOpsResult, resolve_site_canary_paths
from ecom_ops.wp_ops.plugin_service import canary_paths_for_plugin
from ecom_ops.wp_ops.registry import load_sites
from ecom_ops.wp_ops.service import WpOpsService


def test_azom_no_localized_canary_paths_and_robots_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    sites = load_sites(CONFIG_DIR / "wp_sites.yaml")
    azom = next(s for s in sites if s.id == "azom-no")
    assert azom.canary_paths == ("/", "/butikk/", "/handlekurv/", "/kasse/")
    assert resolve_site_canary_paths(azom) == ["/", "/butikk/", "/handlekurv/", "/kasse/"]

    no_canary_site = replace(azom, id="nor-fallback", canary_paths=())
    resolved_diag = resolve_site_canary_paths(
        no_canary_site,
        woo_essential_pages={
            "shop": {"url": "https://azom.no/butikk/", "ok": True},
            "cart": {"url": "https://azom.no/handlekurv/", "ok": True},
            "checkout": {"url": "https://azom.no/kasse/", "ok": True},
        },
    )
    assert resolved_diag == ["/", "/butikk/", "/handlekurv/", "/kasse/"]

    plugin_row = {"slug": "woocommerce", "plugin_file": "woocommerce/woocommerce.php", "critical": True}
    assert canary_paths_for_plugin(plugin_row, is_woocommerce_site=True, site=azom) == [
        "/",
        "/butikk/",
        "/handlekurv/",
        "/kasse/",
    ]

    for sect in ("/butikk", "/handlekurv", "/kasse"):
        assert sect in _PRODUCT_ROBOTS_SECTIONS
    robots_audit = analyze_robots_txt("User-agent: *\nDisallow: /kasse/\n", site_url="https://azom.no")
    assert any(i.get("code") == "robots_blocks_products" for i in robots_audit["issues"])


def test_seo_v21_term_seo_hyphen_fallback_and_sitemap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(CONFIG_DIR))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    assert "term" in VALID_META_TARGET_TYPES

    tr = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr.seo_entities_store[("term", 401)] = {
        "object_type": "term",
        "object_id": 401,
        "taxonomy": "product_cat",
        "title": "CarPlay Adaptere",
        "slug": "carplay-adaptere",
        "url": "https://mock-shop.example.test/produktkategori/carplay-adaptere/",
        "status": "publish",
        "word_count": 120,
        "excerpt": "Kategori för trådlösa CarPlay-adaptrar.",
        "meta_title": "CarPlay",
        "meta_description": "",
        "focus_keyphrase": "",
        "canonical": "",
        "robots": "index,follow",
        "og_title": "",
        "og_description": "",
        "schema_type": "CollectionPage",
        "internal_links": [],
        "images_total": 0,
        "images_missing_alt": 0,
    }
    client = WpBridgeClient(site_id="mock-shop", transport=tr)
    term_res = client.seo_update_meta(
        change_id="seob-term-001",
        object_type="term",
        object_id=401,
        taxonomy="product_cat",
        fields={"meta_title": "CarPlay Kategori", "meta_description": "Kategoribeskrivning"},
    )
    assert term_res["ok"] is True
    assert term_res["after"]["meta_title"] == "CarPlay Kategori"

    seo_svc = SeoStudioService(data_dir=tmp_path)
    diag = seo_svc.get_seo_diagnostics(site_id="mock-shop", actor="jonatan")
    assert diag["ok"] is True

    seen_candidates: list[str] = []

    def _fetcher(url: str) -> dict[str, Any]:
        seen_candidates.append(url)
        if url.endswith("/sitemap.xml"):
            return {
                "ok": True,
                "status": 200,
                "text": "<urlset><url><loc>https://mock-shop.example.test/p1</loc></url></urlset>",
            }
        return {"ok": False, "status": 404, "text": ""}

    site = SimpleNamespace(id="mock-shop", canonical_url="https://mock-shop.example.test")
    crawl = seo_svc._run_deep_crawl_internal(site, max_pages=2, market="se", fetcher=_fetcher)
    assert any(u.endswith("/sitemap.xml") for u in seen_candidates)
    assert any(c.get("final_url", "").endswith("/p1") for c in crawl.get("crawled") or [])


def test_shop_intel_v21_bridge_mapping_unwrap_and_security_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))

    tr = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    base_client = WpBridgeClient(site_id="mock-shop", transport=tr)

    class _CustomBridge:
        def __getattr__(self, name: str) -> Any:
            return getattr(base_client, name)

        def security_audit(self, *, include_checksums: bool = False) -> dict[str, Any]:
            res = base_client.security_audit(include_checksums=include_checksums)
            res["constants"]["wp_debug_display"] = True
            res["public_probes"] = [
                {
                    "target": "wp-content/azom-ops-vault/.htaccess",
                    "status": 200,
                    "publicly_readable": True,
                    "ok": False,
                }
            ]
            return res

        def woo_config(self) -> dict[str, Any]:
            res = base_client.woo_config()
            summary = res.setdefault("settings_summary", {})
            summary["allowed_countries"] = "specific"
            summary["specific_allowed_countries"] = ["NO", "SE"]
            res["tax_classes"] = [{"slug": "standard", "name": "Standard", "rate_percent": 25.0}]
            res["shipping_zones"] = [
                {
                    "zone_id": 1,
                    "zone_name": "Norge",
                    "locations": ["NO"],
                    "methods": [
                        {
                            "instance_id": 10,
                            "method_id": "free_shipping",
                            "title": "Fri frakt",
                            "enabled": True,
                            "settings": {"min_amount": "999", "requires": "min_amount"},
                        }
                    ],
                }
            ]
            res["action_scheduler"] = {
                "counts": {"failed": 12, "pending": 1},
                "top_failing_hooks": ["wc_webhook_deliver"],
            }
            return res

        def shop_intel_bundle(self) -> dict[str, Any]:
            res = base_client.shop_intel_bundle()
            res["security_audit"] = self.security_audit(include_checksums=False)
            res["woo_config"] = self.woo_config()
            return res

        def get_snapshot(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("snapshot read timeout")

    sites = load_sites(CONFIG_DIR / "wp_sites.mock.yaml")
    site = next(s for s in sites if s.id == "mock-shop")

    signals = collect_shop_signals(
        site=site,
        actor=resolve_actor("jonatan"),
        mode="quick",
        domains=["platform_rules", "theme_architecture", "security_posture"],
        cfg=load_shop_intel_config(),
        data_dir=tmp_path,
        woo_client_factory=lambda **_kw: None,
        bridge_client_factory=lambda _s: _CustomBridge(),
    )
    signals["wp"]["themes"] = [
        {
            "stylesheet": "child-theme",
            "template": "parent-theme",
            "status": "active",
            "name": {"rendered": "Child Theme Rendered"},
            "version": "1.2",
        }
    ]
    dossier, _facts, findings, _diffs = analyze_shop_signals(
        run_id="si-v21test",
        site_id=site.id,
        signals=signals,
        domains=["platform_rules", "theme_architecture", "security_posture"],
        prev_run=None,
    )
    assert dossier["theme_architecture"]["active_theme_name"] == "Child Theme Rendered"
    assert dossier["platform_rules"]["allowed_countries"] == ["NO", "SE"]
    assert dossier["platform_rules"]["action_scheduler"]["counts"]["failed"] == 12
    assert any(tc.get("rate_percent") == 25.0 for tc in dossier["platform_rules"]["tax_classes"])
    assert any(fs.get("min_amount") == 999.0 for fs in dossier["platform_rules"]["free_shipping_thresholds"])

    codes = {f.code for f in findings}
    assert {"WP_DEBUG_DISPLAY_ON", "VAULT_PUBLICLY_EXPOSED", "ACTION_SCHEDULER_FAILURES"}.issubset(codes)


def test_drift_security_and_components_bridge_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))

    svc = WpOpsService(registry_path=CONFIG_DIR / "wp_sites.mock.yaml", data_dir=tmp_path)
    tools = WpAgentTools(svc)

    # Unconfigured mock site stays fail-closed
    unconf = tools.execute("wp_security_findings", {"site_id": "mock-shop"}, actor="jonatan")
    assert unconf.data["status"] == "unknown"
    assert unconf.data["coverage"] == "not_configured"

    # When AZOM_WP_BRIDGE_ENABLED=1 is set, wp_security_findings queries Bridge
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    with_bridge = tools.execute("wp_security_findings", {"site_id": "mock-shop"}, actor="jonatan")
    assert with_bridge.data["coverage"] == "wp_bridge"
    assert with_bridge.data["status"] in {"ok", "attention"}

    # Force SshDisabled so component tools exercise the Bridge fallback path
    ssh_err = WpOpsResult(False, "SSH disabled", {"error_class": "SshDisabled", "live_calls": False})
    monkeypatch.setattr(svc, "list_components", lambda *a, **kw: ssh_err)
    monkeypatch.setattr(svc, "read_file", lambda *a, **kw: ssh_err)
    monkeypatch.setattr(svc, "list_component_tree", lambda *a, **kw: ssh_err)
    monkeypatch.setattr(svc, "search_component", lambda *a, **kw: ssh_err)

    listed = tools.execute("wp_list_components", {"site_id": "mock-shop", "kind": "plugin"}, actor="jonatan")
    assert listed.data.get("ok") is True
    assert listed.data.get("transport") == "wp_bridge"

    overview = tools.execute("wp_theme_overview", {"site_id": "mock-shop"}, actor="jonatan")
    assert overview.data.get("ok") is True

    read_f = tools.execute(
        "wp_read_theme_plugin_file",
        {"site_id": "mock-shop", "kind": "theme", "slug": "twentytwentyfive", "path": "style.css"},
        actor="oscar",
    )
    assert read_f.data.get("ok") is True
    assert read_f.data.get("source") == "wp_bridge"
    assert read_f.data.get("transport") == "wp_bridge"

    tree = tools.execute(
        "wp_list_component_tree",
        {"site_id": "mock-shop", "kind": "theme", "slug": "twentytwentyfive"},
        actor="jonatan",
    )
    assert tree.data.get("ok") is True
    assert tree.data.get("transport") == "wp_bridge"

    searched = tools.execute(
        "wp_search_component",
        {"site_id": "mock-shop", "kind": "theme", "slug": "twentytwentyfive", "query": "mock"},
        actor="jonatan",
    )
    assert searched.data.get("ok") is True
    assert searched.data.get("transport") == "wp_bridge"

    # Nested job.job_id extraction in service.bridge_job_create + bridge_seo_diagnostics
    job_res = svc.bridge_job_create(
        "mock-shop",
        kind="seo_batch_meta",
        params={"change_id": "seob-test-1", "items": [{"object_type": "product", "object_id": 201, "fields": {"meta_title": "X"}}]},
        sync_fallback=True,
        actor="oscar",
    )
    assert job_res.ok is True
    audit_lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    last_job_audit = [json.loads(line) for line in audit_lines if '"wp_ops_bridge_job_create"' in line][-1]
    assert last_job_audit["details"]["job_id"]

    sdiag = svc.bridge_seo_diagnostics("mock-shop", actor="jonatan")
    assert sdiag.ok is True


def test_dashboard_http_logging_vault_badge_capabilities_jobs_and_scoped_cache_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(CONFIG_DIR))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()

    (tmp_path / "wp_bridge_health.json").write_text(
        json.dumps(
            {
                "mock-staging": {
                    "mock_mode": True,
                    "checked_at": "2026-12-02T00:00:00+00:00",
                    "health": {
                        "bridge_version": "2.1.0",
                        "schema_version": 2,
                        "vault_outside_webroot": True,
                        "zip_archive_available": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")

    with caplog.at_level(logging.WARNING, logger="azom.dashboard.http"):
        resp_403 = client.get("/wp/bridge/download-zip", headers=jonatan)
        assert resp_403.status_code == 403
    assert any("GET /wp/bridge/download-zip -> 403" in rec.message for rec in caplog.records)

    assert client.get("/wp/mock-staging/bridge/diagnostics", headers=oscar).status_code == 200
    changes_html = client.get("/wp/mock-staging/changes", headers=oscar).get_data(as_text=True)
    assert "utanför webroot" in changes_html
    assert 'data-bridge-capabilities="true"' in changes_html
    assert 'name="scope"' in changes_html

    m = re.search(r'name="_csrf"\s+value="([^"]+)"', changes_html)
    assert m is not None
    flush_resp = client.post(
        "/wp/mock-staging/bridge/cache-flush",
        headers=oscar,
        data={"_csrf": m.group(1), "scope": "urls", "targets": "/butikk/,/kasse/"},
    )
    assert flush_resp.status_code in (200, 302)


def test_cli_v21_wp_bridge_and_seo_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(CONFIG_DIR))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))

    for argv in (
        ["--mock", "--actor", "jonatan", "wp", "bridge-capabilities", "--id", "mock-shop"],
        ["--mock", "--actor", "jonatan", "wp", "bridge-revisions", "--id", "mock-shop"],
        ["--mock", "--actor", "jonatan", "wp", "bridge-diag", "--id", "mock-shop", "--kind", "seo"],
        ["--mock", "--actor", "jonatan", "wp", "bridge-jobs", "--id", "mock-shop"],
        ["--mock", "--actor", "oscar", "wp", "cache-flush", "--id", "mock-shop", "--scope", "urls", "--urls", "/butikk/"],
        ["--mock", "--actor", "jonatan", "seo", "diagnostics", "--site", "mock-shop"],
        ["--mock", "--actor", "jonatan", "seo", "redirects", "--site", "mock-shop"],
    ):
        rc = cli.main(argv)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out.get("ok") is True
