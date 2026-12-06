"""Regression tests for multi-site (azom-dk / azom-no / azom-no-staging) Woo/WP, GSC,
SEO Studio, Shop Intel, CLI, Actions, Cases, Marketing, and Dashboard SEO fixes.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops.security import SecurityError
from ecom_ops.wp_ops.models import parse_site


def _make_azom_sites():
    base = {
        "business_owner": "customer",
        "hosting_provider": "intelliserve",
        "wordpress_version": "6.7",
        "php_version": "8.3",
        "woocommerce": True,
        "maintenance_window": "Sunday 02:00-04:00 CET",
    }
    no_site = parse_site(
        {
            **base,
            "id": "azom-no",
            "display_name": "Azom NO",
            "canonical_url": "https://azom.no",
            "critical_urls": ["https://azom.no/"],
            "environment": "production",
            "staging_site_id": "azom-no-staging",
            "market": "no",
            "secret_ref": "WP_SECRET_AZOM_NO",
        }
    )
    no_stg = parse_site(
        {
            **base,
            "id": "azom-no-staging",
            "display_name": "Azom NO Staging",
            "canonical_url": "https://staging.azom.no",
            "critical_urls": ["https://staging.azom.no/"],
            "environment": "staging",
            "production_site_id": "azom-no",
            "market": "no",
            "secret_ref": "WP_SECRET_AZOM_NO_STAGING",
        }
    )
    dk_site = parse_site(
        {
            **base,
            "id": "azom-dk",
            "display_name": "Azom DK",
            "canonical_url": "https://azomdk.staging.intelliserve.se",
            "critical_urls": ["https://azomdk.staging.intelliserve.se/"],
            "environment": "production",
            "market": "dk",
            "secret_ref": "WP_SECRET_AZOM_DK",
        }
    )
    return (no_site, no_stg, dk_site)


# --------------------------------------------------------------------------- #
# 1 & 2. WooCommerce + WordPress fail-closed multi-site credential isolation
# --------------------------------------------------------------------------- #


def test_woo_client_refuses_half_pair_and_cross_site_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.integrations.woocommerce import client_from_env

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    for k in (
        "WOO_BASE_URL",
        "WOO_BASE_URL_NO",
        "WOO_BASE_URL_DK",
        "WOO_CONSUMER_KEY",
        "WOO_CONSUMER_SECRET",
        "WOO_CONSUMER_KEY_NO",
        "WOO_CONSUMER_SECRET_NO",
        "WOO_CONSUMER_KEY_DK",
        "WOO_CONSUMER_SECRET_DK",
        "WOO_SECRET_AZOM_DK",
    ):
        monkeypatch.delenv(k, raising=False)

    # Half-pair: DK key + unscoped secret MUST fail closed
    monkeypatch.setenv("WOO_CONSUMER_KEY", "ck_unscoped")
    monkeypatch.setenv("WOO_CONSUMER_SECRET", "cs_unscoped")
    monkeypatch.setenv("WOO_CONSUMER_KEY_DK", "ck_dk_only")
    with pytest.raises(SecurityError, match="Incomplete WooCommerce credentials for domain DK"):
        client_from_env(use_mock=False, domain="dk")

    # Cross-site multi-store env: NO creds set + unscoped set -> DK MUST NOT fall back to NO/unscoped
    monkeypatch.delenv("WOO_CONSUMER_KEY_DK", raising=False)
    monkeypatch.setenv("WOO_BASE_URL", "https://azom.no")
    monkeypatch.setenv("WOO_CONSUMER_KEY_NO", "ck_no")
    monkeypatch.setenv("WOO_CONSUMER_SECRET_NO", "cs_no")
    with pytest.raises(SecurityError, match="refusing cross-site fallback"):
        client_from_env(use_mock=False, domain="dk")

    # Staging host MUST NOT inherit unscoped creds even when single-site
    monkeypatch.delenv("WOO_BASE_URL", raising=False)
    monkeypatch.delenv("WOO_CONSUMER_KEY_NO", raising=False)
    monkeypatch.delenv("WOO_CONSUMER_SECRET_NO", raising=False)
    with pytest.raises(SecurityError, match="refusing cross-site fallback"):
        client_from_env(
            use_mock=False,
            base_url="https://azomdk.staging.intelliserve.se",
            domain="dk",
        )

    # Full DK pair + normalized domain token ("azom-dk" / "https://azom.dk") succeeds
    monkeypatch.setenv("WOO_CONSUMER_KEY_DK", "ck_dk_ok")
    monkeypatch.setenv("WOO_CONSUMER_SECRET_DK", "cs_dk_ok")
    c = client_from_env(
        use_mock=False,
        base_url="https://azomdk.staging.intelliserve.se",
        domain="azom-dk",
    )
    assert c.consumer_key == "ck_dk_ok"
    assert c.consumer_secret == "cs_dk_ok"


def test_wp_client_refuses_half_pair_and_cross_site_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.integrations.wordpress import wp_client_from_env

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    for k in (
        "WP_BASE_URL",
        "WOO_BASE_URL",
        "WP_BASE_URL_NO",
        "WP_BASE_URL_DK",
        "WP_USERNAME",
        "WP_APP_PASSWORD",
        "WP_USERNAME_NO",
        "WP_APP_PASSWORD_NO",
        "WP_USERNAME_DK",
        "WP_APP_PASSWORD_DK",
        "WP_SECRET_AZOM_DK",
    ):
        monkeypatch.delenv(k, raising=False)

    # Half-pair: DK username + unscoped app password MUST fail closed
    monkeypatch.setenv("WP_USERNAME", "unscoped_user")
    monkeypatch.setenv("WP_APP_PASSWORD", "unscoped_pass")
    monkeypatch.setenv("WP_USERNAME_DK", "dk_user_only")
    with pytest.raises(SecurityError, match="Incomplete WordPress credentials for domain DK"):
        wp_client_from_env(use_mock=False, domain="dk")

    # Cross-site multi-store env: NO creds present -> DK MUST NOT fall back to unscoped
    monkeypatch.delenv("WP_USERNAME_DK", raising=False)
    monkeypatch.setenv("WP_USERNAME_NO", "no_user")
    monkeypatch.setenv("WP_APP_PASSWORD_NO", "no_pass")
    with pytest.raises(SecurityError, match="refusing cross-site fallback"):
        wp_client_from_env(use_mock=False, domain="dk")

    # Full DK pair + normalized domain token succeeds
    monkeypatch.setenv("WP_USERNAME_DK", "dk_user_ok")
    monkeypatch.setenv("WP_APP_PASSWORD_DK", "dk_pass_ok")
    wp = wp_client_from_env(
        use_mock=False,
        base_url="https://azomdk.staging.intelliserve.se",
        domain="azom-dk",
    )
    assert wp.username == "dk_user_ok"
    assert wp.app_password == "dk_pass_ok"


# --------------------------------------------------------------------------- #
# 3. GSC explicit site_url/market override + azomdk.staging.intelliserve.se
# --------------------------------------------------------------------------- #


def test_gsc_infer_market_and_explicit_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from ecom_ops.integrations.gsc import _infer_market, gsc_client_from_env

    for k in (
        "AZOM_GSC_PROPERTY_URL",
        "AZOM_GSC_PROPERTY_URL_NO",
        "AZOM_GSC_PROPERTY_URL_SE",
        "AZOM_GSC_PROPERTY_URL_DK",
        "GSC_PROPERTY_URL",
        "GSC_PROPERTY_URL_NO",
        "GSC_PROPERTY_URL_SE",
        "GSC_PROPERTY_URL_DK",
    ):
        monkeypatch.delenv(k, raising=False)

    assert _infer_market("https://azomdk.staging.intelliserve.se") == "dk"
    assert _infer_market("https://azom-dk.example.se") == "dk"
    assert _infer_market("https://azom.se") == "se"

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_GSC_PROPERTY_URL_NO", "sc-domain:azom.no")
    monkeypatch.setenv("AZOM_GSC_PROPERTY_URL_DK", "sc-domain:azom.dk")

    # Constructor defaults to NO, but query_search_analytics(market="dk") MUST override it
    client = gsc_client_from_env(use_mock=True)
    assert client.property_url == "sc-domain:azom.no"
    res = client.query_search_analytics(
        site_url="https://azomdk.staging.intelliserve.se",
        market="dk",
        days=28,
    )
    assert res["ok"] is True
    assert res["property_url"] == "sc-domain:azom.dk"
    assert any("danmark" in r["query"].lower() or "bedste" in r["query"].lower() for r in res["rows"])


# --------------------------------------------------------------------------- #
# 4. SEO Studio multi-site market derivation, per-site creds, localized audit,
#    staging blog_public downgrade, digest norwegian_leaks, tools _infer_market
# --------------------------------------------------------------------------- #


def test_seo_service_derives_dk_market_and_uses_per_site_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.seo.service import SeoStudioService

    sites = _make_azom_sites()
    dk_site = sites[2]

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setattr("ecom_ops.seo.service.load_sites", lambda **_kw: sites)

    svc = SeoStudioService(data_dir=tmp_path)
    res = svc.run_audit(site_id="azom-dk", actor="jonatan", scope="site")
    assert res["ok"] is True
    assert res["site_id"] == "azom-dk"
    assert res["market"] == "dk"

    # Live client resolution MUST use WOO_SECRET_AZOM_DK and WP_SECRET_AZOM_DK (never NO creds)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WOO_CONSUMER_KEY_NO", "ck_no_wrong")
    monkeypatch.setenv("WOO_CONSUMER_SECRET_NO", "cs_no_wrong")
    monkeypatch.setenv("WOO_SECRET_AZOM_DK", "ck_dk_secret:cs_dk_secret")
    monkeypatch.setenv("WP_USERNAME_NO", "wp_no_wrong")
    monkeypatch.setenv("WP_APP_PASSWORD_NO", "wp_no_pass_wrong")
    monkeypatch.setenv("WP_SECRET_AZOM_DK", "wp_dk_secret:app_dk_secret")

    woo = svc._get_woo_client(dk_site)
    wp = svc._get_wp_client(dk_site)
    assert woo is not None
    assert woo.consumer_key == "ck_dk_secret"
    assert woo.consumer_secret == "cs_dk_secret"
    assert woo.base_url == "https://azomdk.staging.intelliserve.se"
    assert wp is not None
    assert wp.username == "wp_dk_secret"
    assert wp.app_password == "app_dk_secret"
    assert wp.base_url == "https://azomdk.staging.intelliserve.se"


def test_seo_content_audit_localized_da_no_se_and_jsonld_fallback() -> None:
    from ecom_ops.seo.content_audit import (
        audit_entities_on_page,
        audit_media_seo,
        build_product_jsonld,
    )

    entities = [
        {
            "object_type": "product",
            "object_id": "101",
            "title": "CarPlay Pro",
            "slug": "carplay-pro",
            "url": "https://azom.dk/produkt/carplay-pro/",
            "status": "publish",
            "word_count": 200,
            "meta_title": "Pro",
            "meta_description": "",
            "focus_keyphrase": "carplay",
        }
    ]
    dk_res = audit_entities_on_page(entities, market="dk")
    desc_issues = [i for i in dk_res["issues"] if i["code"] == "missing_meta_description"]
    assert desc_issues
    dk_desc = desc_issues[0]["proposed_fields"]["meta_description"]
    assert "Opdag" in dk_desc and "Danmark" in dk_desc
    assert "Upptäck" not in dk_desc

    title_issues = [i for i in dk_res["issues"] if i["code"] == "meta_title_too_short"]
    assert title_issues
    assert "Trådløs" in title_issues[0]["proposed_fields"]["meta_title"]

    media_res = audit_media_seo(
        [{"media_id": 5, "filename": "carplay.webp", "mime_type": "image/webp", "alt_text": ""}],
        market="dk",
    )
    alt_issues = [i for i in media_res["issues"] if i["code"] == "media_missing_alt"]
    assert alt_issues
    assert "produktbillede" in alt_issues[0]["proposed_fields"]["alt_text"]

    jld_dk = build_product_jsonld({"id": 1, "name": "CarPlay", "price": "1999"}, market="dk")
    assert jld_dk["offers"]["priceCurrency"] == "DKK"


def test_seo_blog_public_downgraded_on_staging_and_digest_has_norwegian_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.seo.digest import build_seo_plugin_drift_digest
    from ecom_ops.seo.service import SeoStudioService

    sites = _make_azom_sites()
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setattr("ecom_ops.seo.service.load_sites", lambda **_kw: sites)

    class _StagingBridge:
        def seo_overview(self) -> dict[str, Any]:
            return {
                "ok": True,
                "seo_plugin": "yoast",
                "blog_public": False,
                "wp_environment_type": "staging",
            }

        def seo_entities(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "entities": [], "total": 0}

        def seo_media_inventory(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "media": [], "total": 0}

    svc = SeoStudioService(data_dir=tmp_path, bridge_client_factory=lambda _s: _StagingBridge())
    dk_audit = svc.run_audit(site_id="azom-dk", actor="jonatan", scope="technical")
    bp_issues = [i for i in dk_audit["issues"] if i["code"] == "wp_blog_public_disabled"]
    assert len(bp_issues) == 1
    assert bp_issues[0]["severity"] == "info"

    digest = build_seo_plugin_drift_digest(
        "azom-dk",
        actor="jonatan",
        data_dir=tmp_path,
        seo_service=svc,
        parity_result={
            "markets": ["se", "no", "dk"],
            "summary": {
                "total_pages": 4,
                "missing_translations": 1,
                "swedish_leaks": 0,
                "norwegian_leaks": 3,
                "wrong_currency": 0,
                "hreflang_issues": 0,
                "total_issues": 4,
            },
        },
    )
    assert digest["parity_summary"]["norwegian_leaks"] == 3
    assert "norskläckage: 3" in digest["markdown"]


def test_seo_tool_infer_market_prefers_site_resolved_market() -> None:
    from ecom_ops.wp_ops.tools.seo import _infer_market

    dk_stg = parse_site(
        {
            "id": "azom-dk-staging",
            "display_name": "Azom DK Staging",
            "canonical_url": "https://azomdk.staging.intelliserve.se",
            "critical_urls": ["https://azomdk.staging.intelliserve.se/"],
            "environment": "staging",
            "business_owner": "customer",
            "hosting_provider": "intelliserve",
            "wordpress_version": "6.7",
            "php_version": "8.3",
            "woocommerce": True,
            "maintenance_window": "Sunday 02:00-04:00 CET",
            "market": "dk",
            "secret_ref": "WP_SECRET_AZOM_DK_STAGING",
        }
    )
    assert _infer_market("azom-dk-staging", None, site_obj=dk_stg) == "dk"
    assert _infer_market("azom-dk-staging", None) == "dk"
    assert _infer_market("azom-dk-staging", "se", site_obj=dk_stg) == "se"


# --------------------------------------------------------------------------- #
# 5. Shop Intel market classification, per-site creds, Danish analyzer,
#    staging blog_public downgrade
# --------------------------------------------------------------------------- #


def test_shop_intel_dk_market_creds_and_danish_analyzer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.shop_intel.analyzer import analyze_shop_signals
    from ecom_ops.shop_intel.collectors import (
        _default_woo_client,
        _default_wp_client,
        _market_for_site,
    )
    from ecom_ops.shop_intel.models import VALID_DOMAINS

    _, _, dk_site = _make_azom_sites()
    assert _market_for_site(dk_site) == "dk"

    # Live per-site secret binding
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WOO_SECRET_AZOM_DK", "ck_si_dk:cs_si_dk")
    monkeypatch.setenv("WP_SECRET_AZOM_DK", "wp_si_dk:app_si_dk")
    woo = _default_woo_client(dk_site, market="dk")
    wp = _default_wp_client(dk_site, market="dk")
    assert woo is not None and woo.consumer_key == "ck_si_dk"
    assert wp is not None and wp.username == "wp_si_dk"

    # Danish policies, USPs, CTAs, DAO carrier, Danish payment/shipping plugins, staging blog_public
    signals = {
        "site": {
            "id": "azom-dk",
            "display_name": "Azom DK",
            "canonical_url": "https://azomdk.staging.intelliserve.se",
            "environment": "production",
            "market": "dk",
        },
        "woo": {
            "settings_groups": {
                "general": [
                    {"id": "woocommerce_currency", "value": "DKK"},
                    {"id": "woocommerce_default_country", "value": "DK"},
                ]
            },
            "shipping_zones": [
                {
                    "id": 1,
                    "name": "Danmark",
                    "methods": [
                        {"id": 1, "method_id": "flat_rate", "title": "DAO Pakkeshop", "enabled": True, "settings": {}}
                    ],
                }
            ],
            "payment_gateways": [{"id": "quickpay_mobilepay", "title": "MobilePay", "enabled": True}],
            "products": [
                {
                    "id": 10,
                    "name": "Trådløs CarPlay Skærm",
                    "status": "publish",
                    "price": "1999",
                    "description": (
                        "Fri fragt over 499 kr. Hurtig levering i Danmark, 14 dages fortrydelsesret, "
                        "2 års reklamationsret. Betal med MobilePay eller Dankort. "
                        "Køb nu, Læg i kurv, Læs mere, Bestil eller Kontakt os."
                    ),
                    "short_description": "Trådløs CarPlay til din bil.",
                    "categories": [{"id": 1, "name": "CarPlay"}],
                    "images": [{"src": "https://azom.dk/img.webp"}],
                }
            ],
            "categories": [],
            "attributes": [],
            "webhooks": [],
            "tax_classes": [],
            "system_status": {},
        },
        "wp": {
            "settings": {"title": "Azom Danmark", "language": "da_DK"},
            "pages": [
                {"id": 1, "slug": "fragt-og-levering", "title": "Fragt og levering", "content": "Fri fragt over 499 kr. Levering 1-3 hverdage."},
                {"id": 2, "slug": "privatlivspolitik", "title": "Privatlivspolitik", "content": "Persondata og GDPR."},
                {"id": 3, "slug": "handelsbetingelser", "title": "Handelsbetingelser", "content": "2 års garanti og 14 dages fortrydelsesret."},
                {"id": 4, "slug": "retur", "title": "Retur", "content": "30 dages retur."},
                {"id": 5, "slug": "om-os", "title": "Om os", "content": "Azom Danmark."},
                {"id": 6, "slug": "ofte-stillede-sporgsmal", "title": "Ofte stillede spørgsmål", "content": "FAQ."},
            ],
            "posts": [],
            "themes": [],
            "templates": [],
            "plugins": [
                {"plugin": "woocommerce-quickpay/woocommerce-quickpay.php", "name": "QuickPay", "status": "active"},
                {"plugin": "pensopay/pensopay.php", "name": "PensoPay", "status": "active"},
                {"plugin": "dao-fragt/dao-fragt.php", "name": "DAO Fragt", "status": "active"},
            ],
            "namespaces": [],
        },
        "bridge": {
            "health": {"ok": True, "wp_environment_type": "staging", "bridge_env": "staging"},
            "seo_overview": {"ok": True, "blog_public": False},
            "plugin_inventory": {},
            "woo_config": {},
            "theme_architecture": {},
            "security_audit": {},
            "performance": {},
        },
        "theme_files": {"sftp_source": "unavailable", "files": {}},
    }

    dossier, _facts, findings, _diffs = analyze_shop_signals(
        run_id="si-1234567890ab",
        site_id="azom-dk",
        signals=signals,
        domains=VALID_DOMAINS,
    )
    security_score = dossier["security_posture"]["security_score"]
    assert "DAO" in dossier["platform_rules"]["carriers"]
    assert dossier["policies_legal"]["missing_policies"] == []
    assert dossier["policies_legal"]["extracted_rules"].get("free_shipping_threshold") == 499
    assert "Fri frakt" in dossier["brand_voice_copy"]["usp_phrases"]
    assert "Snabb leverans" in dossier["brand_voice_copy"]["usp_phrases"]
    assert "Trygg betalning" in dossier["brand_voice_copy"]["usp_phrases"]
    assert "Köp nu" in dossier["brand_voice_copy"]["cta_vocabulary"]
    assert "Lägg i varukorg" in dossier["brand_voice_copy"]["cta_vocabulary"]
    assert "Läs mer" in dossier["brand_voice_copy"]["cta_vocabulary"]
    assert "Kontakta oss" in dossier["brand_voice_copy"]["cta_vocabulary"]
    assert "Beställ" in dossier["brand_voice_copy"]["cta_vocabulary"]

    plugin_cats = {p["slug"]: p["group"] for p in dossier["plugins_ecosystem"]["plugins"]}
    assert plugin_cats["woocommerce-quickpay"] == "payment"
    assert plugin_cats["pensopay"] == "payment"
    assert plugin_cats["dao-fragt"] == "shipping"

    bp = [f for f in findings if f.code == "BLOG_PUBLIC_DISABLED"]
    assert len(bp) == 1
    assert bp[0].severity == "info"
    assert security_score == 100


# --------------------------------------------------------------------------- #
# 6 & 7. CLI defaults, Actions domain derivation, Cases domain forwarding,
#        Shop Intel context isolation, Marketing staging/currency guards
# --------------------------------------------------------------------------- #


def test_cli_seo_market_defaults_none_and_actions_derive_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.actions.order_status import OrderStatusService
    from ecom_ops.actions.product_desc import ProductDescService
    from ecom_ops.cli import build_parser

    parser = build_parser()
    for cmd in (
        ["seo", "audit", "--site", "azom-dk"],
        ["seo", "redirects-propose", "--site", "azom-dk", "--rules-json", "[]"],
        [
            "seo",
            "fix-propose",
            "--site",
            "azom-dk",
            "--fix-type",
            "seo_meta",
            "--target-type",
            "product",
            "--target-id",
            "1",
            "--json-fields",
            '{"meta_title":"X"}',
        ],
        ["seo", "strategy", "--site", "azom-dk", "--title", "DK"],
        ["seo", "campaign", "--site", "azom-dk", "--name", "DK"],
        ["seo", "link-pack", "--site", "azom-dk", "--name", "DK"],
        ["seo", "vendors"],
    ):
        parsed = parser.parse_args(cmd)
        assert parsed.market is None

    # OrderStatusService & ProductDescService derive domain from site="azom.dk"
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    seen_domains: list[str | None] = []
    from ecom_ops.integrations import woocommerce as woo_mod

    orig_from_env = woo_mod.client_from_env

    def _spy_woo(*, base_url=None, use_mock=None, domain=None, timeout=30.0):
        seen_domains.append(domain)
        return orig_from_env(base_url=base_url, use_mock=True, domain=domain, timeout=timeout)

    monkeypatch.setattr("ecom_ops.actions.order_status.client_from_env", _spy_woo)
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", _spy_woo)

    os_svc = OrderStatusService()
    os_res = os_svc.update(order_id="1001", status="completed", site="azom-dk", actor="oscar")
    assert os_res.ok is True
    assert "dk" in seen_domains

    seen_domains.clear()
    pd_svc = ProductDescService()
    pd_res = pd_svc.generate(product_id="501", language="da", site="azom-dk", actor="oscar", allow_llm=False)
    assert pd_res.ok is True
    assert "dk" in seen_domains


def test_cases_ingest_and_drafting_pass_domain_to_support_and_no_se_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.actions.support import SupportCategory, SupportResult, resolve_shop_intel_context
    from ecom_ops.cases.drafting import regenerate_draft
    from ecom_ops.cases.ingest import ingest_message
    from ecom_ops.cases.mailboxes import MailboxConfig
    from ecom_ops.cases.service import CaseService
    from ecom_ops.cases.store import CaseStore
    from ecom_ops.integrations.mail import MailMessage

    # resolve_shop_intel_context MUST NOT leak azom-dk (.intelliserve.se) into domain="se"
    sites = _make_azom_sites()
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setattr("ecom_ops.wp_ops.registry.load_sites", lambda apply_overlay=False: sites)
    monkeypatch.setattr(
        "ecom_ops.shop_intel.build_tailored_context",
        lambda sid, purpose="support_draft", **_kw: f"[CTX site={sid}]" if sid == "azom-dk" else None,
    )
    assert resolve_shop_intel_context(site="azom", domain="se") is None
    assert resolve_shop_intel_context(site="azom", domain="dk") == "[CTX site=azom-dk]"

    # cases/ingest.py & cases/drafting.py MUST forward domain="dk" to support.handle()
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    svc = CaseService(store=CaseStore(tmp_path / "cases.db"))
    captured_domains: list[str | None] = []

    def _fake_handle(message: str, **kwargs: Any) -> SupportResult:
        captured_domains.append(kwargs.get("domain"))
        return SupportResult(
            ok=True,
            category=SupportCategory.ORDER_STATUS,
            reply="Hej! Vi tjekker din ordre.",
            order_id=None,
            escalated=False,
            ticket_id=None,
            message="ok",
        )

    monkeypatch.setattr(svc.support, "handle", _fake_handle)
    mb_dk = MailboxConfig(
        id="support_dk",
        label="Support DK",
        address="support@azom.dk",
        site="azom",
        market="dk",
        language="da",
        enabled=True,
    )
    msg = MailMessage(
        uid="u1",
        message_id="<dk-1@example.dk>",
        from_addr="kunde@example.dk",
        subject="Hvor er min ordre?",
        body="Hej, jeg venter på min pakke.",
    )
    case = ingest_message(svc, mb_dk, msg, actor=SimpleNamespace(name="agent"), client=SimpleNamespace(), use_mock=True)
    assert case is not None
    assert captured_domains == ["dk"]

    captured_domains.clear()
    regen_res = regenerate_draft(svc, case.id, actor="jonatan", use_mock=True)
    assert regen_res.ok is True
    assert captured_domains == ["dk"]


def test_marketing_skips_staging_urls_and_separates_currencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.actions.marketing import MarketingService

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WOO_BASE_URL", "https://azom.no")
    monkeypatch.setenv("WOO_BASE_URL_DK", "https://azomdk.staging.intelliserve.se")
    monkeypatch.delenv("WOO_BASE_URL_SE", raising=False)
    monkeypatch.delenv("WOO_BASE_URL_NO", raising=False)
    monkeypatch.delenv("WOO_BASE_URL_FI", raising=False)

    queried_urls: list[str] = []

    class _FakeWoo:
        def __init__(self, base_url: str, orders: list[dict[str, Any]]) -> None:
            self.base_url = base_url
            self._orders = orders

        def list_orders(self, **_kw: Any) -> list[dict[str, Any]]:
            queried_urls.append(self.base_url)
            return list(self._orders)

    def _fake_client(*, use_mock=None, domain=None, **_kw: Any) -> _FakeWoo:
        if domain == "dk":
            return _FakeWoo(
                "https://azomdk.staging.intelliserve.se",
                [{"id": 999, "total": "9999.00", "currency": "DKK"}],
            )
        if domain == "se":
            return _FakeWoo(
                "https://azom.se",
                [{"id": 201, "total": "500.00", "currency": "SEK"}],
            )
        return _FakeWoo(
            "https://azom.no",
            [{"id": 101, "total": "1000.00", "currency": "NOK"}],
        )

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", _fake_client)

    class _FakeAds:
        def digest(self, *, days: int = 7) -> dict[str, Any]:
            return {"cost": 100.0, "currency": "SEK", "conversions": 1.0}

    class _FakeGa4:
        def digest(self, *, days: int = 7) -> dict[str, Any]:
            return {"ecommerce_purchases": 1}

    msvc = MarketingService(ga4=_FakeGa4(), ads=_FakeAds(), merchant=SimpleNamespace(), use_mock=False)
    orders = msvc._woo_orders_in_window(days=7)
    # Staging DK URL MUST be skipped
    assert "https://azomdk.staging.intelliserve.se" not in queried_urls
    assert len(orders) == 1
    assert orders[0]["currency"] == "NOK"

    # Now add live SE store -> multi-currency NOK + SEK MUST NOT be blindly summed
    monkeypatch.setenv("WOO_BASE_URL_SE", "https://azom.se")
    mer_res = msvc.mer(days=7, actor="jonatan")
    assert mer_res.ok is True
    assert mer_res.data is not None
    assert mer_res.data["currency_mixed"] is True
    assert mer_res.data["woo_revenue_by_currency"] == {"NOK": 1000.0, "SEK": 500.0}
    # MER uses matching SEK revenue (500 / 100 = 5.0), NOT (1000 + 500) / 100 = 15.0
    assert mer_res.data["woo_revenue"] == 500.0
    assert mer_res.data["mer"] == 5.0


# --------------------------------------------------------------------------- #
# 8. Dashboard SEO site list hostname/market & default market resolution
# --------------------------------------------------------------------------- #


def test_dashboard_seo_common_loads_canonical_host_and_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    dash_dir = str(Path(__file__).resolve().parents[1] / "infrastructure" / "dashboard")
    if dash_dir not in sys.path:
        sys.path.insert(0, dash_dir)

    from infrastructure.dashboard.seo.common import (
        _load_sites_list,
        _parse_market,
        _site_default_market,
    )

    sites = _make_azom_sites()
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("ecom_ops.wp_ops.registry.load_sites", lambda **_kw: sites)

    loaded = _load_sites_list()
    dk_row = next(r for r in loaded if r["id"] == "azom-dk")
    assert dk_row["domain"] == "azomdk.staging.intelliserve.se"
    assert dk_row["market"] == "dk"
    assert _site_default_market(loaded, "azom-dk") == "dk"
    assert _parse_market(None, sites=loaded, site_id="azom-dk") == "dk"
    assert _parse_market("se", sites=loaded, site_id="azom-dk") == "se"
    assert json.dumps(loaded)  # serializable
