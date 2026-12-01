"""End-to-end tests proving a non-Nordic store can be instantiated purely via profile.yaml."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.profile import clear_profile_cache, load_profile
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.research.clarifier import build_research_spec
from ecom_ops.research.engine import (
    ResearchEngine,
    _default_research_site,
    _fallback_planner_prompt,
    _fallback_synth_prompt,
    resolve_taint_for_target_ref,
)
from ecom_ops.research.evaluator import classify_source_type
from ecom_ops.research.models import SourceType
from ecom_ops.research.profiles import get_profile, recommend_profile
from ecom_ops.seo.models import get_valid_markets, normalize_market
from ecom_ops.seo.planner import (
    build_campaign,
    build_link_package,
    build_strategy,
    draft_batch_fix_items,
)
from ecom_ops.seo.policy import classify_anchor, evaluate_anchor_mix, recommend_natural_anchors
from ecom_ops.seo.research_bridge import gather_seo_serp_context
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.seo.vendors import match_vendors_for_link_package
from ecom_ops.shop_intel.service import ShopIntelService
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.registry import load_sites
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.catalog import (
    _distinctive_search_plan,
    extract_products_from_html,
    infer_site_currency,
    product_path_from_url,
)
from ecom_ops.wp_ops.tools.types import product_link_path_re

_FORBIDDEN_AZOM_LEAKS = ("azom", "carplay", "volvo", "bmw")


def _assert_no_azom_leak(payload: Any) -> None:
    blob = json.dumps(payload, ensure_ascii=False).lower()
    for term in _FORBIDDEN_AZOM_LEAKS:
        assert term not in blob, f"Unexpected Azom/CarPlay leak ({term!r}) in: {blob[:500]}"


@pytest.fixture
def modehaus_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    repo_cfg = Path(__file__).resolve().parents[1] / "config"
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    shutil.copytree(repo_cfg, cfg_dir)
    data_dir.mkdir()

    (cfg_dir / "profile.yaml").write_text(
        "\n".join(
            [
                "customer: modehaus",
                "brand: ModeHaus",
                "markets: [de, at]",
                "languages: [de, de]",
                "default_currency: EUR",
                "default_site_id: modehaus-de",
                "domains: [modehaus.de, modehaus.at]",
                "product_path_prefixes: [artikel, shop]",
                "domain_topics: [mode, jackor]",
                "niche_terms: [winterjacken, damenmode]",
                "generic_search_stop_tokens: [mode, jackor, winter, damen, herren]",
                "sample_order_prefix: MH-TEST",
                "sample_cities: [Berlin, München]",
                "free_shipping_threshold: 150.0",
                "actors:",
                "  viewer: jonatan",
                "  admin: oscar",
                "  operator: agent",
                'order_status_url_template: "https://modehaus.de/bestellstatus/?order_id={order_id}"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (cfg_dir / "wp_sites.mock.yaml").write_text(
        "\n".join(
            [
                "sites:",
                "  - id: modehaus-de",
                '    display_name: "ModeHaus DE"',
                '    canonical_url: "https://modehaus.de"',
                "    environment: production",
                "    business_owner: customer",
                "    hosting_provider: hetzner",
                '    wordpress_version: "6.7"',
                '    php_version: "8.3"',
                "    woocommerce: true",
                '    critical_urls: ["https://modehaus.de/"]',
                '    maintenance_window: "02:00-04:00 CET"',
                "    secret_ref: WP_SECRET_MODEHAUS_DE",
                "    capabilities:",
                "      hosting_api: unknown",
                "      wp_cli: unknown",
                "      staging: unknown",
                "      backup: unknown",
                "      restore: unknown",
                "      uptime: unknown",
                "      security_scanner: unknown",
                "    alert_confirmations: 2",
                "    check_interval_seconds: 300",
                "    timeout_seconds: 10.0",
                "    dedupe_window_seconds: 30",
                "    retention_days: 30",
                "    alert_owner: oscar",
                "    files_root: /var/www/modehaus",
                "    ssh_host: modehaus.de",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("AZOM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("WP_SECRET_MODEHAUS_DE", "mh-secret-token-xyz-9999")
    clear_profile_cache()
    clear_rbac_cache()
    try:
        yield {"cfg": cfg_dir, "data": data_dir}
    finally:
        clear_profile_cache()
        clear_rbac_cache()


def test_profile_fields_and_cache_clearing(modehaus_env: dict[str, Path]) -> None:
    prof = load_profile()
    assert prof.customer == "modehaus"
    assert prof.brand == "ModeHaus"
    assert prof.markets == ("de", "at")
    assert prof.default_currency == "EUR"
    assert prof.default_site_id == "modehaus-de"
    assert prof.product_path_prefixes == ("artikel", "shop")
    assert prof.domain_topics == ("mode", "jackor")
    assert prof.sample_order_prefix == "MH-TEST"
    assert prof.sample_cities == ("Berlin", "München")
    assert prof.free_shipping_threshold == 150.0
    assert prof.domain_for_market("de") == "modehaus.de"
    assert prof.domain_for_market("at") == "modehaus.at"
    assert "modehaus" in prof.generic_search_stop_tokens
    assert "azom" not in prof.generic_search_stop_tokens
    assert "carplay" not in prof.generic_search_stop_tokens

    # clear_profile_cache() allows immediate re-read
    clear_profile_cache()
    assert load_profile().brand == "ModeHaus"


def test_wp_sample_data_and_catalog_for_modehaus(
    modehaus_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    review_svc = WpOpsService(
        data_dir=modehaus_env["data"],
        registry_path=modehaus_env["cfg"] / "wp_sites.mock.yaml",
    )
    tools = WpAgentTools(review_svc)

    class _ModeHausMockWoo:
        def list_products(self, *, per_page: int = 15, search: str | None = None) -> list[dict[str, Any]]:
            rows = [
                {
                    "id": 701,
                    "name": "ModeHaus Alpen Winterjacke",
                    "slug": "alpen-winterjacke",
                    "permalink": "https://modehaus.de/artikel/alpen-winterjacke/",
                    "price": "129.00",
                    "regular_price": "149.00",
                    "status": "publish",
                    "sku": "MH-JACK-701",
                },
                {
                    "id": 702,
                    "name": "ModeHaus Wollmantel Berlin",
                    "slug": "wollmantel-berlin",
                    "permalink": "https://modehaus.de/shop/wollmantel-berlin/",
                    "price": "199.00",
                    "status": "publish",
                    "sku": "MH-MANT-702",
                },
            ]
            if search:
                q = search.lower()
                return [r for r in rows if q in r["name"].lower() or q in r["slug"].lower()]
            return rows[:per_page]

        def get_product(self, product_id: int) -> dict[str, Any]:
            for r in self.list_products():
                if r["id"] == product_id:
                    return r
            raise KeyError(product_id)

    monkeypatch.setattr(tools, "_mock_woo_client", lambda: _ModeHausMockWoo())

    # 1. wp_build_sample_data uses MH-TEST, EUR, Berlin/München, threshold=150
    sample_res = tools.execute(
        "wp_build_sample_data",
        {"site_id": "modehaus-de", "scenario": "thankyou", "product_ids": [701], "product_count": 1},
        actor="oscar",
    )
    assert sample_res.data["ok"] is True
    assert sample_res.data["currency"] == "EUR"
    order = sample_res.data["sample_order"]
    assert order["order_number"] == "MH-TEST-1042"
    assert "AZ-TEST-1042" not in json.dumps(sample_res.data)
    assert order["currency"] == "EUR"
    assert "EUR" in order["shipping"]  # 129 < 150 -> paid shipping
    addr = sample_res.data["sample_customer"]["shipping_address"]
    assert "Oslo" not in addr and "Stockholm" not in addr
    assert "Berlin" in addr

    # 2. wp_list_products & wp_get_product handle /artikel/, /shop/, EUR & stop tokens
    listed = tools.execute(
        "wp_list_products",
        {"site_id": "modehaus-de", "search": "ModeHaus jackor alpen"},
        actor="jonatan",
    )
    assert listed.data["ok"] is True
    assert listed.data["count"] == 1
    assert listed.data["products"][0]["path"] == "/artikel/alpen-winterjacke/"
    assert listed.data["products"][0]["currency"] == "EUR"

    fb_q, distinctive, _ = _distinctive_search_plan("ModeHaus jackor alpen")
    assert fb_q == "alpen"
    assert "modehaus" not in distinctive

    detail = tools.execute(
        "wp_get_product",
        {"site_id": "modehaus-de", "path": "/artikel/alpen-winterjacke/"},
        actor="jonatan",
    )
    assert detail.data["ok"] is True
    assert detail.data["product"]["currency"] == "EUR"
    assert detail.data["product"]["path"] == "/artikel/alpen-winterjacke/"

    # 3. URL & currency inference helpers
    assert product_link_path_re().fullmatch("/artikel/alpen-winterjacke/")
    assert product_link_path_re().fullmatch("/shop/wollmantel-berlin/")
    assert product_path_from_url(tools, "", fallback_slug="neu-mantel") == "/artikel/neu-mantel/"

    base_site = load_sites(apply_overlay=False)[0]
    de_site = replace(base_site, id="mh-de", canonical_url="https://modehaus.de")
    uk_site = replace(base_site, id="mh-uk", canonical_url="https://modehaus.uk")
    us_site = replace(base_site, id="mh-us", canonical_url="https://modehaus.us")
    com_site = replace(base_site, id="mh-com", canonical_url="https://modehaus.com")
    assert infer_site_currency(de_site) == "EUR"
    assert infer_site_currency(uk_site) == "GBP"
    assert infer_site_currency(us_site) == "USD"
    assert infer_site_currency(com_site) == "EUR"  # uses profile.default_currency

    html = '<a href="https://modehaus.de/artikel/alpen-winterjacke/">Alpen Winterjacke</a>'
    extracted = extract_products_from_html(tools, de_site, html)
    assert len(extracted) == 1
    assert extracted[0]["slug"] == "alpen-winterjacke"


def test_research_for_modehaus_without_azom_leak(modehaus_env: dict[str, Path]) -> None:
    taint = resolve_taint_for_target_ref("wp_site:modehaus-de", modehaus_env["data"])
    assert taint is not None
    assert "mh-secret-token-xyz-9999" in taint.secrets
    assert "https://modehaus.de" in taint.secrets
    _assert_no_azom_leak(list(taint.secrets))

    assert _default_research_site() == "modehaus-de"
    planner_prompt = _fallback_planner_prompt()
    synth_prompt = _fallback_synth_prompt()
    assert "ModeHaus" in planner_prompt
    assert "ModeHaus" in synth_prompt
    _assert_no_azom_leak({"planner": planner_prompt, "synth": synth_prompt})

    comp_prof = get_profile("competitor_market")
    spec_prof = get_profile("product_spec_deep")
    assert comp_prof.market_defaults == ("DE", "AT")
    assert spec_prof.market_defaults == ("en", "DE", "AT")
    _assert_no_azom_leak(
        {
            "comp": [comp_prof.title, comp_prof.description, comp_prof.goal, list(comp_prof.query_templates)],
            "spec": [spec_prof.title, spec_prof.description, spec_prof.goal, list(spec_prof.query_templates)],
        }
    )

    rec = recommend_profile("Konkurrentanalys jackor marknad")
    assert rec.id == "competitor_market"

    spec = build_research_spec("Marknadsanalys damenmode", [], [], site_id="modehaus-de")
    assert spec.markets == ["DE"]
    assert spec.country == "DE"
    assert spec.locale == "de"

    assert (
        classify_source_type("https://partner-fashion.de/artikel/mantel/", "partner-fashion.de", comp_prof)
        == SourceType.COMPETITOR_STORE
    )

    engine = ResearchEngine()
    assert engine is not None


def test_shop_intel_for_modehaus(modehaus_env: dict[str, Path]) -> None:
    class _ModeHausWoo:
        def get_settings_group(self, group_id: str) -> list[dict[str, Any]]:
            if group_id == "general":
                return [
                    {"id": "woocommerce_currency", "value": "EUR"},
                    {"id": "woocommerce_default_country", "value": "DE"},
                ]
            if group_id == "tax":
                return [{"id": "woocommerce_default_tax_rate_percent", "value": "19.0"}]
            return []

        def list_shipping_zones(self) -> list[dict[str, Any]]:
            return [{"id": 1, "name": "Deutschland"}]

        def list_shipping_zone_methods(self, _zid: Any) -> list[dict[str, Any]]:
            return [
                {
                    "id": 1,
                    "method_id": "free_shipping",
                    "title": "DHL Kostenloser Versand",
                    "enabled": True,
                    "settings": {"min_amount": {"value": "150"}},
                }
            ]

        def list_payment_gateways(self) -> list[dict[str, Any]]:
            return [{"id": "paypal", "title": "PayPal", "enabled": True}]

        def list_tax_classes(self) -> list[dict[str, Any]]:
            return [{"slug": "standard", "name": "Standard 19%", "rate_percent": 19.0}]

        def list_all_products(self, **_kw: Any) -> list[dict[str, Any]]:
            return [
                {
                    "id": 701,
                    "name": "ModeHaus Alpen Winterjacke",
                    "slug": "alpen-winterjacke",
                    "price": "129.00",
                    "regular_price": "149.00",
                    "status": "publish",
                    "sku": "MH-701",
                    "description": "<p>Warme Winterjacke aus nachhaltiger Wolle und schnellem DHL-Versand.</p>",
                    "short_description": "<p>14 Tage Widerrufsrecht.</p>",
                    "categories": [{"id": 10, "name": "Winterjacken", "slug": "winterjacken"}],
                    "images": [{"src": "https://modehaus.de/wp-content/uploads/jacke.jpg"}],
                }
            ]

        def list_product_categories(self, **_kw: Any) -> list[dict[str, Any]]:
            return [{"id": 10, "name": "Winterjacken", "slug": "winterjacken", "count": 1}]

        def list_product_attributes(self) -> list[dict[str, Any]]:
            return [{"id": 1, "name": "Größe", "slug": "groesse"}]

        def list_webhooks(self, **_kw: Any) -> list[dict[str, Any]]:
            return []

    class _ModeHausWp:
        class _Transport:
            posts = {1: {}, 2: {}}

        transport = _Transport()

        def get_settings(self) -> dict[str, Any]:
            return {
                "title": "ModeHaus",
                "description": "Moderne Mode & Jacken",
                "language": "de_DE",
            }

        def list_themes(self) -> list[dict[str, Any]]:
            return [{"stylesheet": "modehaus-theme", "name": "ModeHaus Theme", "version": "2.1.0", "status": "active"}]

        def list_templates(self) -> list[dict[str, Any]]:
            return []

        def list_plugins(self) -> list[dict[str, Any]]:
            return [{"plugin": "woocommerce/woocommerce.php", "name": "WooCommerce", "version": "9.0", "status": "active"}]

        def discover_namespaces(self) -> list[str]:
            return ["wc/v3", "wp/v2"]

        def list_pages(self, **_kw: Any) -> list[Any]:
            return []

        def list_posts(self, **_kw: Any) -> list[Any]:
            return []

    svc = ShopIntelService(
        data_dir=modehaus_env["data"],
        woo_client_factory=lambda **_kw: _ModeHausWoo(),
        wp_client_factory=lambda **_kw: _ModeHausWp(),
        bridge_client_factory=lambda _s: None,
    )
    res = svc.run_learning(site_id="modehaus-de", actor="jonatan", mode="full")
    assert res["ok"] is True
    dossier = res["dossier"]
    assert res["run"]["site_id"] == "modehaus-de"
    assert dossier["platform_rules"]["currency"] == "EUR"
    assert dossier["platform_rules"]["default_country"] == "DE"
    assert dossier["platform_rules"]["default_tax_rate_percent"] == 19.0
    assert "DHL" in dossier["platform_rules"]["carriers"]
    assert "de" in (dossier.get("brand_voice_copy") or {}).get("languages", [])
    assert "frakt" in (dossier.get("policies_legal") or {}).get("found_categories", [])
    _assert_no_azom_leak(dossier)


def test_seo_for_modehaus_de_market(modehaus_env: dict[str, Path]) -> None:
    assert get_valid_markets() == frozenset({"de", "at"})
    assert normalize_market("de") == "de"
    assert normalize_market("at") == "at"
    assert normalize_market(None) == "de"
    with pytest.raises(ValueError, match="Unsupported market"):
        normalize_market("no")

    strat = build_strategy(site_id="modehaus-de", actor="jonatan", title="", market="de")
    assert strat["market"] == "de"
    assert strat["market_positioning"]["currency"] == "EUR"
    assert strat["market_positioning"]["primary_domain"] == "modehaus.de"
    _assert_no_azom_leak(strat)

    camp = build_campaign(site_id="modehaus-de", actor="jonatan", name="", market="de")
    assert camp["market"] == "de"
    assert any("modehaus.de" in row["url"] for row in camp["url_keyword_map"])
    _assert_no_azom_leak(camp)

    anchors = recommend_natural_anchors(None, market="de", link_count=6)
    assert len(anchors) == 6
    assert classify_anchor("ModeHaus", market="de") == "brand"
    mix = evaluate_anchor_mix(anchors, market="de", link_count=6)
    assert mix.guardrail_blocked is False
    _assert_no_azom_leak(anchors)

    pkg = build_link_package(
        site_id="modehaus-de",
        actor="jonatan",
        name="ModeHaus DE Q2",
        market="de",
        budget_sek=12000.0,
        link_count=6,
    )
    assert pkg["market"] == "de"
    assert pkg["guardrail_blocked"] is False
    _assert_no_azom_leak(pkg)

    vendors = match_vendors_for_link_package("de", 12000.0, 6)
    assert vendors["ok"] is True
    assert any("UWG" in item for item in vendors["disclosure_checklist"])

    batch_items = draft_batch_fix_items(
        {
            "issues": [
                {
                    "code": "missing_meta_title",
                    "target_type": "product",
                    "target_id": "701",
                    "url": "https://modehaus.de/artikel/alpen-winterjacke/",
                },
                {
                    "code": "missing_meta_description",
                    "target_type": "product",
                    "target_id": "701",
                    "url": "https://modehaus.de/artikel/alpen-winterjacke/",
                },
                {
                    "code": "media_missing_alt",
                    "target_type": "media",
                    "target_id": "801",
                    "url": "https://modehaus.de/wp-content/uploads/alpen-jacke.jpg",
                },
            ]
        },
        [
            {
                "object_type": "product",
                "object_id": 701,
                "title": "Alpen Winterjacke",
                "slug": "alpen-winterjacke",
                "url": "https://modehaus.de/artikel/alpen-winterjacke/",
            }
        ],
        [
            {
                "media_id": 801,
                "filename": "alpen-winterjacke.jpg",
                "title": "Alpen Winterjacke",
                "attached_post_id": 701,
            }
        ],
        market="de",
    )
    assert len(batch_items) == 2
    _assert_no_azom_leak(batch_items)

    seo_svc = SeoStudioService(data_dir=modehaus_env["data"])
    created_strat = seo_svc.create_strategy(
        site_id="modehaus-de",
        actor="jonatan",
        title="ModeHaus DE Q2",
        market="de",
    )
    assert created_strat["ok"] is True
    assert created_strat["strategy"]["market"] == "de"
    _assert_no_azom_leak(created_strat)

    serp_ctx = gather_seo_serp_context(
        "modehaus-de",
        topic="Winterjacken",
        market="de",
        actor="jonatan",
        data_dir=modehaus_env["data"],
    )
    assert serp_ctx["ok"] is True
    assert serp_ctx["market"] == "de"
    _assert_no_azom_leak(
        {
            "query": serp_ctx["query"],
            "content_gaps": serp_ctx["content_gaps"],
            "recommended_angles": serp_ctx["recommended_angles"],
        }
    )
