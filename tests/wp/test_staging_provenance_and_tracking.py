"""Tests for Wave 2 staging provenance, Swedish progress/fallback formatting, and Woo thank-you/tracking intel."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops.bot.wp_handlers import handle_wp_staging_command
from ecom_ops.shop_intel.analyzer import (
    _analyze_plugins_ecosystem,
    _classify_plugin,
    compute_drift_and_security,
)
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS, get_playbook, select_playbooks
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService
from ecom_ops.wp_ops.tools.bridge import _staging_status_outcome
from ecom_ops.wp_ops.tools.progress import format_file_results_sv, provenance_for
from ecom_ops.wp_ops.woo_templates import audit_overrides


def _write_dk_registry(path: Path) -> Path:
    path.write_text(
        """
sites:
  - id: azom-dk
    display_name: Azom Danmark (azom.dk)
    canonical_url: https://azom.dk
    environment: production
    market: dk
    staging_site_id: azom-dk-staging
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: ""
    php_version: ""
    woocommerce: true
    critical_urls:
      - https://azom.dk/
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_AZOM_DK
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 300
    timeout_seconds: 10
    dedupe_window_seconds: 30
    capabilities:
      hosting_api: unknown
      wp_cli: unknown
      staging: unknown
      backup: unknown
      restore: unknown
      uptime: unknown
      security_scanner: unknown
  - id: azom-dk-staging
    display_name: Azom Danmark Staging (staging.azom.dk)
    canonical_url: https://staging.azom.dk
    environment: staging
    market: dk
    production_site_id: azom-dk
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: ""
    php_version: ""
    woocommerce: true
    critical_urls:
      - https://staging.azom.dk/
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_AZOM_DK_STAGING
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 300
    timeout_seconds: 10
    dedupe_window_seconds: 30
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


def test_staging_status_live_unprovisioned_is_never_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _write_dk_registry(tmp_path / "wp_sites.yaml")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_DK", "x" * 40)
    monkeypatch.delenv("WP_BRIDGE_SECRET_AZOM_DK_STAGING", raising=False)
    monkeypatch.delenv("WP_SECRET_AZOM_DK_STAGING", raising=False)

    svc = WpOpsService(data_dir=tmp_path, registry_path=reg)
    tools = WpAgentTools(service=svc)

    out = tools.execute("wp_staging_status", {"site_id": "azom-dk"}, actor="oscar")
    data = out.data
    assert data["ok"] is True
    assert data["paired"] is True
    assert data["live_calls"] is False
    assert data["prod_bridge_configured"] is True
    assert data["staging_bridge_configured"] is False
    assert data["staging_mirror_state"] == "unprovisioned"
    assert data["unprovisioned_reason"].startswith("missing_staging_bridge_secret:")
    assert "x" * 10 not in data["unprovisioned_reason"]
    assert data["provenance"] == "config"
    assert data["gates"]["mock_mode"] is False

    # Progress badge & outcome formatter must clearly show unprovisioned, NEVER "mock".
    assert _staging_status_outcome(data, None) == "staging-kopia ej provisionerad (azom-dk-staging)"
    assert provenance_for("wp_staging_status", data) == "ej provisionerad"


def test_staging_status_live_ready_and_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _write_dk_registry(tmp_path / "wp_sites.yaml")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    class _FakeLiveBridge:
        is_live = True

        def __init__(self, safe: bool) -> None:
            self._safe = safe

        def staging_safety(self) -> dict[str, Any]:
            return {
                "ok": True,
                "safe_for_staging_deploy": self._safe,
                "wp_environment_type": "staging",
                "bridge_env": "staging",
                "is_staging": True,
                "blog_public": 0,
                "noindex_ok": True,
                "mail_sink_active": True,
                "webhooks_paused": True,
                "staging_guard_active": True,
                "blocking_reasons": [] if self._safe else ["mail_sink_inactive"],
            }

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=reg)
    res_ready = promo.staging_status(
        "azom-dk",
        actor="oscar",
        bridge_client=_FakeLiveBridge(True),  # type: ignore[arg-type]
        prod_bridge_client=_FakeLiveBridge(True),  # type: ignore[arg-type]
    )
    assert res_ready.ok is True
    assert res_ready.data["staging_mirror_state"] == "live_ready"
    assert res_ready.data["provenance"] == "live"
    assert res_ready.data["live_calls"] is True
    assert provenance_for("wp_staging_status", res_ready.data) == "live"

    res_blocked = promo.staging_status(
        "azom-dk",
        actor="oscar",
        bridge_client=_FakeLiveBridge(False),  # type: ignore[arg-type]
        prod_bridge_client=_FakeLiveBridge(True),  # type: ignore[arg-type]
    )
    assert res_blocked.ok is True
    assert res_blocked.data["staging_mirror_state"] == "live_blocked"
    assert _staging_status_outcome(res_blocked.data, None) == "staging-kopia blockerad (azom-dk-staging)"


def test_provenance_for_never_returns_mock_in_live_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert provenance_for("wp_get_playbook", {"ok": True, "live_calls": False}) == "lokal"
    assert provenance_for("wp_list_sites", {"ok": True, "live_calls": False}) == "lokal"
    assert provenance_for("wp_workspace_status", {"ok": True, "live_calls": False}) == "arbetsyta"
    assert (
        provenance_for(
            "wp_staging_status",
            {"ok": True, "live_calls": False, "staging_mirror_state": "unprovisioned", "provenance": "config"},
        )
        == "ej provisionerad"
    )
    assert provenance_for("wp_list_sites", {"ok": False, "live_calls": False}) == ""

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    assert provenance_for("wp_list_sites", {"ok": True, "live_calls": False}) == "mock"
    assert provenance_for("wp_list_workspaces", {"ok": True, "live_calls": False}) == "arbetsyta"


def test_handle_wp_staging_command_live_unprovisioned_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = _write_dk_registry(tmp_path / "wp_sites.yaml")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_DK", "y" * 40)
    monkeypatch.delenv("WP_BRIDGE_SECRET_AZOM_DK_STAGING", raising=False)
    monkeypatch.delenv("WP_SECRET_AZOM_DK_STAGING", raising=False)

    orig_init = WpOpsService.__init__

    def _patched_init(self: WpOpsService, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("registry_path", reg)
        kwargs.setdefault("data_dir", tmp_path)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(WpOpsService, "__init__", _patched_init)

    fake_handler = SimpleNamespace(sessions={})
    reply = handle_wp_staging_command(fake_handler, "123", "oscar", ["/wp", "azom-dk"])
    assert "(MOCK)" not in reply.text
    assert "LIVE · staging ej provisionerad" in reply.text
    assert "WP_BRIDGE_SECRET_AZOM_DK_STAGING" in reply.text or "WP_SECRET_AZOM_DK_STAGING" in reply.text
    assert "azom-staging-guard" in reply.text


def test_format_file_results_sv_clean_swedish_bullets_no_raw_spam() -> None:
    results = [
        {"ok": True, "site_id": "azom-dk", "status": "ok", "staging_mirror_state": "unprovisioned", "staging_url": "https://staging.azom.dk"},
        {"ok": False, "site_id": "azom-dk", "error_class": "PreviewPathRefused"},
        {"ok": False, "site_id": "azom-dk", "error_class": "PreviewPathRefused"},
        {"ok": True, "site_id": "azom-dk", "plan_id": "wr-6c710ce5275c", "status": "validated", "page_draft_saved": True},
        {"ok": True, "site_id": "azom-dk", "plan_id": "wr-6c710ce5275c", "status": "preview", "preview_html_ready": True},
        {
            "ok": True,
            "site_id": "azom-dk",
            "plan_id": "wr-6c710ce5275c",
            "status": "checks_incomplete",
            "checks": [
                {"job": "php_lint", "status": "passed"},
                {"job": "wpcs_php", "status": "unavailable"},
                {"job": "egress_probe", "status": "unavailable"},
            ],
        },
        {"ok": True, "status": None},
    ]
    rendered = format_file_results_sv(results, "Delvis klart efter verktygskörning.")
    assert "Filverktyg för" not in rendered
    assert "unknown." not in rendered
    assert "checks_incomplete." not in rendered
    assert "wr-6c710ce5275c" in rendered
    assert "PHP-syntax OK" in rendered
    assert "host-kontroller saknas på servern" in rendered
    assert "ej provisionerad" in rendered or "inte provisionerad" in rendered
    assert "PII-skyddet" in rendered
    bullets = [line for line in rendered.splitlines() if line.startswith("• ")]
    assert 1 <= len(bullets) <= 4


def test_shop_intel_tracking_and_funnelkit_classification_and_findings() -> None:
    assert _classify_plugin("funnel-builder", "FunnelKit Funnel Builder") == "funnel_checkout"
    assert _classify_plugin("duracelltomi-google-tag-manager", "GTM4WP") == "analytics_tracking"
    assert _classify_plugin("pixelyoursite", "PixelYourSite") == "analytics_tracking"
    assert _classify_plugin("facebook-for-woocommerce", "Facebook for WooCommerce") == "analytics_tracking"
    assert _classify_plugin("woocommerce-google-analytics-integration", "WooCommerce Google Analytics") == "analytics_tracking"
    assert _classify_plugin("complianz-gdpr", "Complianz GDPR/CCPA") == "consent"

    signals = {
        "bridge": {
            "plugin_inventory": {
                "plugins": [
                    {"slug": "funnel-builder", "name": "FunnelKit Funnel Builder", "active": True, "version": "3.4.0"},
                    {"slug": "funnel-builder-pro", "name": "FunnelKit Funnel Builder Pro", "active": True, "version": "3.4.0"},
                    {"slug": "pixelyoursite", "name": "PixelYourSite", "active": True, "version": "9.6.0"},
                    {"slug": "complianz-gdpr", "name": "Complianz GDPR", "active": True, "version": "7.1.0"},
                ]
            }
        },
        "wp": {"namespaces": []},
        "woo": {"webhooks": []},
    }
    eco = _analyze_plugins_ecosystem(signals)
    assert "funnel-builder" in eco["groups"]["funnel_checkout"]
    assert "pixelyoursite" in eco["groups"]["analytics_tracking"]
    assert "complianz-gdpr" in eco["groups"]["consent"]
    ts = eco["tracking_stack"]
    assert ts["funnelkit_active"] is True
    assert ts["double_counting_risk"] is True
    assert set(ts["emitter_families"]) == {"funnelkit", "pixelyoursite"}

    # Same family only (funnel-builder + funnel-builder-pro) must NOT falsely flag double counting.
    single_family_signals = {
        "bridge": {
            "plugin_inventory": {
                "plugins": [
                    {"slug": "funnel-builder", "name": "FunnelKit", "active": True, "version": "3.4.0"},
                    {"slug": "funnel-builder-pro", "name": "FunnelKit Pro", "active": True, "version": "3.4.0"},
                ]
            }
        },
        "wp": {"namespaces": []},
        "woo": {"webhooks": []},
    }
    eco_single = _analyze_plugins_ecosystem(single_family_signals)
    assert eco_single["tracking_stack"]["double_counting_risk"] is False

    # Drift & security findings detect double-counting, FunnelKit conflict, and missing thankyou hook.
    woo_audit = audit_overrides(
        {
            "woocommerce/checkout/thankyou.php": "<?php\n// @version 8.1.0\n// Custom thank you without action hook\necho 'Tak';\n"
        }
    )
    assert woo_audit["missing_thankyou_hooks"] == ["woocommerce/checkout/thankyou.php"]
    assert woo_audit["items"][0]["missing_thankyou_hook"] is True
    assert "missing_woocommerce_thankyou_hook" in woo_audit["items"][0]["hook_warnings"]

    _sec, findings, _diffs = compute_drift_and_security(
        run_id="si-test123456",
        site_id="azom-dk",
        dossier={
            "plugins_ecosystem": eco,
            "theme_architecture": {"woo_overrides": woo_audit},
            "policies_legal": {},
            "catalog_pricing": {},
            "platform_rules": {},
        },
        signals={"site": {"environment": "production", "canonical_url": "https://azom.dk"}, "bridge": {}},
        prev_run=None,
    )
    codes = {f.code: f.severity for f in findings}
    assert codes["MULTIPLE_TRACKING_EMITTERS"] == "medium"
    assert codes["FUNNELKIT_THANKYOU_OVERRIDE_PRESENT"] == "medium"
    assert codes["MISSING_WOOCOMMERCE_THANKYOU_HOOK"] == "high"


def test_woo_thankyou_audit_passes_when_hook_present() -> None:
    audit = audit_overrides(
        {
            "woocommerce/checkout/thankyou.php": (
                "<?php\n// @version 8.1.0\n"
                "do_action( 'woocommerce_thankyou', $order->get_id() );\n"
            )
        }
    )
    assert audit["missing_thankyou_hooks"] == []
    assert audit["items"][0]["missing_thankyou_hook"] is False
    assert "hook_warnings" not in audit["items"][0]


def test_playbooks_cover_funnelkit_and_conversion_tracking_without_topic_drift() -> None:
    assert len(PLAYBOOK_TOPICS) == 25
    matched = select_playbooks(
        "Bygg en ny WooCommerce tacksida på azom-dk med FunnelKit och koppla GA4, Google Ads och Meta Pixel"
    )
    matched_topics = [m["topic"] for m in matched]
    assert "woo_template_overrides" in matched_topics
    assert "new_page_and_sample_data" in matched_topics

    woo_pb = get_playbook("woo_template_overrides")
    joined_woo = " ".join(woo_pb["steps"] + woo_pb["anti_patterns"]).lower()
    assert "woocommerce_thankyou" in joined_woo
    assert "funnelkit" in joined_woo
    assert "dubbelr" in joined_woo

    page_pb = get_playbook("new_page_and_sample_data")
    joined_page = " ".join(page_pb["steps"] + page_pb["anti_patterns"]).lower()
    assert "funnelkit" in joined_page
    assert "page_draft.json" in joined_page
