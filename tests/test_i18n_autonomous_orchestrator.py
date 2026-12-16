"""End-to-end tests for Wave B autonomous total-site i18n discovery, staging apply, verifier, and orchestrator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ecom_ops.i18n.applier import ProductionWriteRefused, StagingTranslationApplier
from ecom_ops.i18n.config import I18nQaConfig, LocalizationConfig
from ecom_ops.i18n.discover import SiteDiscoveryEngine
from ecom_ops.i18n.orchestrator import SiteLocalizationOrchestrator
from ecom_ops.i18n.service import LocalizationService
from ecom_ops.i18n.store import I18nStore
from ecom_ops.i18n.verifier import StagingLocalizationVerifier
from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
from ecom_ops.integrations.wordpress import InMemoryWpTransport, WordPressClient
from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.seo.market_map import MarketSyncMap
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService


def _seed_full_mock_stack(tmp_path: Path) -> dict[str, Any]:
    woo_tr = InMemoryWooTransport()
    # Enrich mock Woo store with realistic Norwegian catalog + custom attrs + variations + tags + terms
    woo_tr.products["501"] = {
        "id": 501,
        "name": "Trådløs CarPlay Skjerm Pro",
        "slug": "tradlos-carplay-skjerm-pro",
        "sku": "AZ-CP-501",
        "regular_price": "1990",
        "sale_price": "1490",
        "price": "1490",
        "short_description": "<p>Rask levering og enkel montering for bilen.</p>",
        "description": (
            '<p>Kjøp trådløs CarPlay skjerm. Se mer på '
            '<a href="https://azom.no/produkt/tradlos-carplay-skjerm-pro/">produktsiden</a>.</p>'
        ),
        "attributes": [
            {"id": 0, "name": "Skjermstørrelse", "options": ["7 tommer", "10 tommer"]},
        ],
        "categories": [{"id": 15, "name": "CarPlay Skjermer", "slug": "carplay-skjermer"}],
    }
    woo_tr.variations["501"] = {
        "601": {
            "id": 601,
            "sku": "AZ-CP-501-7",
            "regular_price": "1990",
            "sale_price": "1590",
            "description": "Rask levering av 7-tommers skjerm.",
        }
    }
    woo_tr.categories["15"] = {
        "id": 15,
        "name": "CarPlay Skjermer",
        "slug": "carplay-skjermer",
        "description": "Stort utvalg av trådløs CarPlay.",
        "parent": 0,
        "count": 1,
    }
    woo_tr.tags["25"] = {
        "id": 25,
        "name": "Ryggekamera",
        "slug": "ryggekamera",
        "description": "Skjermer med ryggekamera.",
        "count": 1,
    }
    woo_tr.attribute_terms["1"] = {
        "10": {"id": 10, "name": "Svart", "slug": "svart", "count": 1},
    }

    wp_tr = InMemoryWpTransport()
    wp_tr.posts[2] = {
        "id": 2,
        "type": "page",
        "title": {"rendered": "Kjøpsvilkår"},
        "slug": "kjopsvilkar",
        "status": "publish",
        "link": "https://azom.no/kjopsvilkar/",
        "content": {"raw": "<p>Norske kjøpsvilkår med 5 års reklamasjonsrett.</p>", "rendered": "<p>Norske kjøpsvilkår med 5 års reklamasjonsrett.</p>"},
        "excerpt": {"rendered": ""},
        "author": 1,
    }
    wp_tr.posts[3] = {
        "id": 3,
        "type": "post",
        "title": {"rendered": "Monteringsguide for bil"},
        "slug": "monteringsguide-bil",
        "status": "publish",
        "link": "https://azom.no/monteringsguide-bil/",
        "content": {
            "raw": '<p>Rask og enkel montering. Kjøp <a href="https://azom.no/produkt/tradlos-carplay-skjerm-pro/">skjerm her</a>.</p>',
            "rendered": '<p>Rask og enkel montering. Kjøp <a href="https://azom.no/produkt/tradlos-carplay-skjerm-pro/">skjerm her</a>.</p>',
        },
        "excerpt": {"rendered": "Enkel guide for trådløs CarPlay."},
        "author": 1,
    }

    bt = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    # Seed a product_cat term on the bridge so SEO term batch succeeds
    bt.seo_entities_store[("term", 15)] = {
        "object_type": "term",
        "taxonomy": "product_cat",
        "object_id": 15,
        "title": "CarPlay Skjermer",
        "slug": "carplay-skjermer",
        "excerpt": "",
        "meta_title": "CarPlay Skjermer | Azom",
        "meta_description": "Kjøp trådløs CarPlay skjerm med rask levering.",
        "focus_keyphrase": "carplay skjerm",
        "canonical": "",
        "robots": "index,follow",
        "og_title": "",
        "og_description": "",
        "schema_type": "",
    }
    # Ensure media 101 has Norwegian alt text to discover & translate
    bt.seo_media_store[101]["alt_text"] = "Trådløs CarPlay skjerm med rask levering"
    bt.seo_media_store[101]["filename"] = "banner-gratis-frakt-vipps.png"

    woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr, domain="dk")
    wp = WordPressClient(base_url="https://mock-staging.example.test", transport=wp_tr, domain="dk")
    bc = WpBridgeClient(site_id="mock-staging", transport=bt)

    seo_svc = SeoStudioService(
        data_dir=tmp_path,
        bridge_client_factory=lambda _site: bc,
        woo_client_factory=lambda base_url="https://mock-staging.example.test", domain="dk": woo,
        wp_client_factory=lambda base_url="https://mock-staging.example.test", domain="dk": wp,
    )
    market_map = MarketSyncMap(data_dir=tmp_path)
    store = I18nStore(data_dir=tmp_path)
    ledger = ChangeLedger(data_dir=tmp_path)

    return {
        "woo_tr": woo_tr,
        "wp_tr": wp_tr,
        "bt": bt,
        "woo": woo,
        "wp": wp,
        "bc": bc,
        "seo_svc": seo_svc,
        "market_map": market_map,
        "store": store,
        "ledger": ledger,
    }


def test_wordpress_blog_categories_tags_and_long_post_limit() -> None:
    wp_tr = InMemoryWpTransport()
    wp = WordPressClient(base_url="https://mock-staging.example.test", transport=wp_tr)

    cats = wp.list_categories()
    assert len(cats) == 1
    upd_cat = wp.update_category(1, name="Årskøb & Øvelser", slug="årskøb-øvelser", description="Danske guides")
    assert upd_cat["name"] == "Årskøb & Øvelser"
    assert upd_cat["slug"] == "aarskoeb-oevelser"

    tags = wp.list_tags()
    assert len(tags) == 1
    upd_tag = wp.update_tag(1, name="Trådløs CarPlay", slug="trådløs-carplay")
    assert upd_tag["slug"] == "traadloes-carplay"

    # Long guide (> 8,000 chars) succeeds with new default max_content_len=131_072
    long_html = "<p>" + ("Dansk monteringsguide til CarPlay. " * 400) + "</p>"
    assert len(long_html) > 12_000
    updated_post = wp.update_post(1, title="Lang guide", content=long_html)
    assert updated_post.id == 1
    assert len(wp_tr.posts[1]["content"]) > 12_000


def test_full_surface_discovery_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    stack = _seed_full_mock_stack(tmp_path)

    engine = SiteDiscoveryEngine(
        woo_client=stack["woo"],
        wp_client=stack["wp"],
        bridge_client=stack["bc"],
        market_map=stack["market_map"],
        data_dir=tmp_path,
    )
    manifest = engine.discover_site("mock-shop", "mock-staging", mode="full")

    assert manifest.seeded_mappings >= 5
    surfaces = set(manifest.surface_counts.keys())
    for expected_surface in (
        "woo_categories",
        "woo_tags",
        "woo_attributes",
        "woo_attribute_terms",
        "woo_products",
        "woo_pricing",
        "woo_custom_attributes",
        "woo_variations",
        "wp_categories",
        "wp_tags",
        "wp_pages",
        "wp_posts",
        "legal_pages",
        "elementor",
        "elementor_library",
        "site_strings:menus",
        "site_strings:widgets",
        "site_strings:theme_mods",
        "site_strings:fse_templates",
        "site_strings:woo_emails",
        "site_strings:seo_globals",
        "site_strings:woo_store_strings",
        "gettext_catalogs",
        "seo_meta",
        "media_alt",
    ):
        assert expected_surface in surfaces, f"Missing discovered surface: {expected_surface}"

    # Verify strict wave ordering
    waves = [int(it["context"]["wave"]) for it in manifest.items]
    assert waves == sorted(waves)
    # Legal page auto-classified as handelsbetingelser
    legal_items = [it for it in manifest.items if it["entity_type"] == "legal_page"]
    assert legal_items and legal_items[0]["context"]["legal_template"] == "handelsbetingelser"
    # Visual asset scanner flagged Norwegian banner
    assert manifest.asset_manifest.get("flagged_count", 0) >= 1
    assert manifest.language_pack_status.get("needs_da_dk_pack") is True


def test_applier_refuses_production_site_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    stack = _seed_full_mock_stack(tmp_path)
    svc = LocalizationService(store=stack["store"], data_dir=tmp_path)
    planned = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-shop",  # production site!
        items=[
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "name",
                "source_text": "Trådløs CarPlay Skjerm",
                "context": {"content_kind": "product_title"},
            }
        ],
        actor="oscar",
    )
    job_id = planned["job"]["job_id"]
    svc.run(job_id=job_id, actor="oscar")

    applier = StagingTranslationApplier(
        store=stack["store"],
        market_map=stack["market_map"],
        ledger=stack["ledger"],
        woo_client=stack["woo"],
        wp_client=stack["wp"],
        bridge_client=stack["bc"],
        seo_service=stack["seo_svc"],
        data_dir=tmp_path,
    )
    with pytest.raises(ProductionWriteRefused):
        applier.apply_job(job_id, actor="oscar")

    orch = SiteLocalizationOrchestrator(
        service=svc,
        applier=applier,
        woo_client=stack["woo"],
        wp_client=stack["wp"],
        bridge_client=stack["bc"],
        seo_service=stack["seo_svc"],
        store=stack["store"],
        market_map=stack["market_map"],
        ledger=stack["ledger"],
        data_dir=tmp_path,
    )
    with pytest.raises(ProductionWriteRefused):
        orch.run_autonomous("mock-shop", "mock-shop", actor="oscar", apply_to_staging=True)


def test_dependency_ordered_staging_apply_link_rewrite_and_change_vault_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    stack = _seed_full_mock_stack(tmp_path)

    discovery = SiteDiscoveryEngine(
        woo_client=stack["woo"],
        wp_client=stack["wp"],
        bridge_client=stack["bc"],
        market_map=stack["market_map"],
        data_dir=tmp_path,
    )
    manifest = discovery.discover_site("mock-shop", "mock-staging", mode="full")
    svc = LocalizationService(store=stack["store"], data_dir=tmp_path)
    planned = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        items=manifest.items,
        mode="full",
        actor="oscar",
    )
    job_id = planned["job"]["job_id"]
    svc.run(
        job_id=job_id,
        actor="oscar",
        legal_replacements={
            "{{AZOM_DK_COMPANY_NAME}}": "Azom Danmark ApS",
            "{{AZOM_DK_CVR}}": "12345678",
            "{{AZOM_DK_RETURN_ADDRESS}}": "Industrivej 1, 2605 Brøndby",
            "{{AZOM_DK_SUPPORT_EMAIL}}": "support@azom.dk",
            "{{AZOM_DK_SUPPORT_PHONE}}": "+45 31 00 00 00",
        },
    )

    applier = StagingTranslationApplier(
        store=stack["store"],
        market_map=stack["market_map"],
        ledger=stack["ledger"],
        woo_client=stack["woo"],
        wp_client=stack["wp"],
        bridge_client=stack["bc"],
        seo_service=stack["seo_svc"],
        data_dir=tmp_path,
    )
    res = applier.apply_job(
        job_id,
        actor="oscar",
        source_host="azom.no",
        target_host="mock-staging.example.test",
        include_needs_review=True,
        apply_packs=True,
        propose_redirects=True,
    )
    assert res["ok"] is True, f"Apply errors: {res.get('errors')}"
    assert res["batch_id"].startswith("i18nb-")
    assert res["applied_counts"].get("woo_products", 0) >= 1
    assert res["applied_counts"].get("woo_categories", 0) >= 1
    assert res["applied_counts"].get("elementor", 0) >= 1
    assert res["applied_counts"].get("site_strings", 0) >= 1
    assert res["applied_counts"].get("gettext_catalogs", 0) >= 1
    assert res["applied_counts"].get("seo_and_media", 0) >= 1

    # Product 501: Danish title, Omnibus sale_price stripped, DKK price converted, internal link rewritten!
    p501 = stack["woo_tr"].products["501"]
    assert "Skærm" in p501["name"]
    assert p501["sale_price"] == ""
    assert int(p501["regular_price"]) < 1990
    assert "https://azom.no/" not in p501["description"]
    assert "https://mock-staging.example.test/produkt/" in p501["description"]

    # Hreflang group populated
    hreflang = stack["market_map"].export_hreflang_map(key_format="bcp47")
    assert any("nb-NO" in m and "da-DK" in m for m in hreflang.values())

    # Menu URL rewritten (/handlekurv/ -> /kurv/)
    menu_701 = next(m for m in stack["bt"].site_strings_store["menus"] if m["id"] == 701)
    assert menu_701["url"] == "/kurv/"

    # Elementor global header (post 301) patched & link rewritten
    hdr_widget = stack["bt"].elementor_store[301][0]["elements"][0]["settings"]
    assert "fragt" in hdr_widget["before_text"].lower()
    assert hdr_widget["link"]["url"] == "/fragt-og-levering/"

    # Change Vault batch rollback restores Elementor, site_strings, catalog, product, page
    rb = ChangeRollbackService(data_dir=tmp_path)
    rb_res = rb.execute_batch_rollback(
        "mock-staging",
        res["batch_id"],
        actor="oscar",
        confirm_batch_id=res["batch_id"],
        bridge_client=stack["bc"],
        woo_client=stack["woo"],
        wp_client=stack["wp"],
    )
    assert rb_res["ok"] is True
    assert rb_res["rolled_back_count"] >= 4
    assert stack["woo_tr"].products["501"]["name"] == "Trådløs CarPlay Skjerm Pro"
    assert stack["bt"].elementor_store[301][0]["elements"][0]["settings"]["before_text"] == "Gratis frakt over"


def test_closed_loop_verifier_and_autonomous_wave2_self_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    stack = _seed_full_mock_stack(tmp_path)

    # 1. Direct verifier check catches Bokmål, 5-year NO law, azom.no link, wrong lang/currency & PHP fatal
    verifier = StagingLocalizationVerifier(
        woo_client=stack["woo"],
        wp_client=stack["wp"],
        bridge_client=stack["bc"],
        source_host="azom.no",
    )
    bad_report = verifier.verify_site(
        "mock-staging",
        rendered_pages={
            "/": {
                "status_code": 200,
                "html": (
                    '<html lang="nb-NO"><body>'
                    '<script type="application/ld+json">{"priceCurrency":"NOK"}</script>'
                    '<p>Kjøp skjerm med 5 års reklamasjonsrett på '
                    '<a href="https://azom.no/produkt/x/">azom.no</a>.</p>'
                    "</body></html>"
                ),
            },
            "/broken/": {"status_code": 500, "html": "Fatal error: Allowed memory size exhausted"},
        },
        scan_live_surfaces=False,
    )
    assert bad_report.converged is False
    assert bad_report.readiness_score < 95.0
    assert bad_report.defect_breakdown.get("bokmal_leak", 0) >= 1
    assert bad_report.defect_breakdown.get("market_leak", 0) >= 1
    assert bad_report.defect_breakdown.get("html_or_locale", 0) >= 1
    assert bad_report.defect_breakdown.get("runtime_or_render", 0) >= 1
    assert len(bad_report.next_wave_items) >= 2

    # 2. Autonomous multi-wave convergence: Wave 1 emits a residual Bokmål leak;
    #    orchestrator detects it via verifier, requeues with diagnostics, and Wave 2 repairs & converges!
    tiny_woo_tr = InMemoryWooTransport()
    tiny_woo_tr.products = {
        "501": {
            "id": 501,
            "name": "Trådløs CarPlay Skjerm",
            "slug": "tradlos-carplay-skjerm",
            "sku": "AZ-501",
            "regular_price": "1990",
            "sale_price": "",
            "short_description": "Rask levering",
            "description": "",
        }
    }
    tiny_woo_tr.categories = {}
    tiny_woo_tr.tags = {}
    tiny_woo_tr.product_attributes = []
    tiny_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=tiny_woo_tr)

    store = I18nStore(data_dir=tmp_path / "wave2")
    svc = LocalizationService(
        store=store,
        data_dir=tmp_path / "wave2",
        config=LocalizationConfig(qa=I18nQaConfig(sample_rate=0.0)),
    )
    real_run = svc.run
    call_count = {"n": 0}

    def _flaky_then_clean_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        call_count["n"] += 1
        out = real_run(*args, **kwargs)
        if call_count["n"] == 1:
            # Simulate Wave 1 leaving a Bokmål leak in short_description
            for it in store.list_items(kwargs["job_id"]):
                if it["field_path"] == "short_description":
                    store.update_item(
                        it["item_id"],
                        status="passed",
                        translated_text="Kjøp nå med rask levering",
                    )
        return out

    monkeypatch.setattr(svc, "run", _flaky_then_clean_run)

    orch = SiteLocalizationOrchestrator(
        service=svc,
        woo_client=tiny_woo,
        store=store,
        market_map=MarketSyncMap(data_dir=tmp_path / "wave2"),
        ledger=ChangeLedger(data_dir=tmp_path / "wave2"),
        data_dir=tmp_path / "wave2",
    )
    res = orch.run_autonomous(
        "mock-shop",
        "mock-staging",
        actor="oscar",
        mode="full",
        apply_to_staging=True,
        max_waves=3,
        waves=[1, 2],
        propose_redirects=False,
    )
    assert res["ok"] is True
    assert res["waves_executed"] == 2
    assert res["status"] == "converged_awaiting_human_signoff"
    assert res["readiness_report"]["converged"] is True
    assert res["readiness_report"]["defect_count"] == 0
    assert len(res["waves"]) == 3  # Wave 0 (discover) + Wave 1 (leak) + Wave 2 (converged)
    assert "hurtig levering" in tiny_woo_tr.products["501"]["short_description"].lower()


def test_orchestrator_stagnation_breaker_and_budget_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    tiny_woo_tr = InMemoryWooTransport()
    tiny_woo_tr.products = {
        "501": {
            "id": 501,
            "name": "Trådløs CarPlay Skjerm",
            "slug": "tradlos-carplay-skjerm",
            "sku": "AZ-501",
            "regular_price": "1990",
            "sale_price": "",
            "short_description": "Rask levering",
            "description": "",
        }
    }
    tiny_woo_tr.categories = {}
    tiny_woo_tr.tags = {}
    tiny_woo_tr.product_attributes = []
    tiny_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=tiny_woo_tr)

    # 1. Stagnation circuit breaker: persistent leak across Wave 1 & Wave 2 stops at Wave 2
    store = I18nStore(data_dir=tmp_path / "stag")
    svc = LocalizationService(store=store, data_dir=tmp_path / "stag")
    real_run = svc.run

    def _always_leaking_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        out = real_run(*args, **kwargs)
        for it in store.list_items(kwargs["job_id"]):
            if it["field_path"] == "short_description":
                store.update_item(it["item_id"], status="passed", translated_text="Kjøp skjerm med Vipps")
        return out

    monkeypatch.setattr(svc, "run", _always_leaking_run)
    orch = SiteLocalizationOrchestrator(
        service=svc,
        woo_client=tiny_woo,
        store=store,
        market_map=MarketSyncMap(data_dir=tmp_path / "stag"),
        ledger=ChangeLedger(data_dir=tmp_path / "stag"),
        data_dir=tmp_path / "stag",
    )
    stag_res = orch.run_autonomous(
        "mock-shop",
        "mock-staging",
        actor="oscar",
        apply_to_staging=False,
        max_waves=5,
        waves=[1, 2],
    )
    assert stag_res["status"] == "stalled_needs_human"
    assert stag_res["waves_executed"] == 2  # Stopped by stagnation breaker before hitting max_waves=5

    # 2. Budget pause: when budget tracker denies spend, orchestrator pauses cleanly
    store_b = I18nStore(data_dir=tmp_path / "bud")
    svc_b = LocalizationService(store=store_b, data_dir=tmp_path / "bud")
    monkeypatch.setattr(svc_b.budget, "can_spend", lambda **_kw: (False, "per_job_usd_cap_exceeded"))
    orch_b = SiteLocalizationOrchestrator(
        service=svc_b,
        woo_client=tiny_woo,
        store=store_b,
        market_map=MarketSyncMap(data_dir=tmp_path / "bud"),
        ledger=ChangeLedger(data_dir=tmp_path / "bud"),
        data_dir=tmp_path / "bud",
    )
    bud_res = orch_b.run_autonomous(
        "mock-shop",
        "mock-staging",
        actor="oscar",
        apply_to_staging=False,
        max_waves=3,
        waves=[1],
    )
    assert bud_res["status"] == "paused_budget"


def test_day2_incremental_run_preserves_market_sync_field_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    woo_tr = InMemoryWooTransport()
    woo_tr.products = {
        "501": {
            "id": 501,
            "name": "Trådløs CarPlay Skjerm",
            "slug": "tradlos-carplay-skjerm",
            "sku": "AZ-501",
            "regular_price": "1990",
            "sale_price": "",
            "short_description": "Rask levering",
            "description": "<p>Enkel montering i bil.</p>",
        }
    }
    woo_tr.categories = {}
    woo_tr.tags = {}
    woo_tr.product_attributes = []
    woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr)

    mmap = MarketSyncMap(data_dir=tmp_path)
    mmap.upsert_mapping(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        source_type="product",
        source_id="501",
        target_id="501",
        sku="AZ-501",
        source_slug="tradlos-carplay-skjerm",
        target_slug="dansk-laast-slug",
        source_sha256="old-hash",
    )
    # Danish team manually locked regular_price and slug on staging!
    mmap.lock_fields("mock-shop", "product", "501", "mock-staging", ["regular_price", "slug"])
    woo_tr.products["501"]["regular_price"] = "1199"
    woo_tr.products["501"]["slug"] = "dansk-laast-slug"

    # Day-2: Norwegian source description changed
    woo_tr.products["501"]["description"] = "<p>Ny oppdatert beskrivelse med rask levering.</p>"

    orch = SiteLocalizationOrchestrator(
        woo_client=woo,
        market_map=mmap,
        store=I18nStore(data_dir=tmp_path),
        ledger=ChangeLedger(data_dir=tmp_path),
        data_dir=tmp_path,
    )
    res = orch.run_autonomous(
        "mock-shop",
        "mock-staging",
        actor="oscar",
        mode="incremental",
        apply_to_staging=True,
        max_waves=2,
        waves=[1, 2],
        propose_redirects=False,
    )
    assert res["ok"] is True
    assert res["discovery_summary"]["skipped_locked"] >= 1
    # Locked DK price and slug stayed 100% untouched!
    assert woo_tr.products["501"]["regular_price"] == "1199"
    assert woo_tr.products["501"]["slug"] == "dansk-laast-slug"
    # Unlocked description was translated and updated!
    assert "hurtig levering" in woo_tr.products["501"]["description"].lower()


def test_discovery_real_site_gap_fixes_and_chunking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from ecom_ops.i18n.applier import StagingTranslationApplier
    from ecom_ops.i18n.discover import SiteDiscoveryEngine
    from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr.active_theme_slug = "azom-no-woocommerce-26-1-5"
    tr.active_theme_text_domain = "azom-no-woocommerce"
    tr.site_strings_store["theme_mods"]["sidebars_widgets"] = {"data": {"wp_inactive_widgets": ["search-2"]}}
    tr.site_strings_store["woo_store_strings"]["wc_fields_billing"] = {
        "billing_first_name": {"label": "Fornavn", "placeholder": "Fornavn"},
    }
    tr.site_strings_store["woo_store_strings"]["fkcart_settings"] = {"cart_heading": "Handlekurven"}
    tr.site_strings_store["woo_store_strings"]["_wapf_fieldgroup"] = {
        3264: {"fields": [{"label": "Velg farge:", "options": {"choices": [{"label": "Svart"}]}}]}
    }
    tr.i18n_catalogs = {
        ("theme", "azom-no-woocommerce-26-1-5", "nb_NO"): {
            "po": 'msgid ""\nmsgstr ""\n"X-Domain: azom-no-woocommerce\\n"\n\nmsgid "Handlekurv"\nmsgstr "Handlekurv"\n',
            "entries": [{"context": "", "msgid": "Handlekurv", "msgstr": "Handlekurv"}],
        },
        ("wp_plugin", "elementor", "nb_NO"): {
            "po": 'msgid ""\nmsgstr ""\n\nmsgid "Edit"\nmsgstr "Rediger"\n',
            "entries": [{"context": "", "msgid": "Edit", "msgstr": "Rediger"}],
        },
        ("wp_plugin", "custom-pay-helper", "nb_NO"): {
            "po": 'msgid ""\nmsgstr ""\n\nmsgid "Betal"\nmsgstr "Betal"\n',
            "entries": [{"context": "", "msgid": "Betal", "msgstr": "Betal"}],
        },
    }

    bridge = WpBridgeClient(site_id="mock-staging", transport=tr)

    monkeypatch.setattr(bridge, "theme_architecture", lambda **_kw: {"stylesheet": "azom-no-woocommerce-26-1-5"})
    monkeypatch.setattr(
        bridge,
        "health",
        lambda **_kw: {"ok": True, "active_plugins": [{"plugin": "azom-og-tags/azom-og-tags.php"}]},
    )

    def _fake_files_search(*, kind: str, slug: str, query: str, **_kw: Any) -> dict[str, Any]:
        if kind == "theme" and query == "Handlekurv":
            return {"ok": True, "matches": [{"file": "archive-product.php", "line": 180, "snippet": "Handlekurv"}]}
        if kind == "plugin" and slug == "azom-og-tags" and query == "azom.no":
            return {"ok": True, "matches": [{"file": "azom-og-tags.php", "line": 17, "snippet": "https://azom.no/"}]}
        return {"ok": True, "matches": []}

    monkeypatch.setattr(bridge, "files_search", _fake_files_search)

    def _fake_seo_entities(*, object_type: str, limit: int = 50, page: int = 1, **_kw: Any) -> dict[str, Any]:
        if object_type != "all":
            return {"ok": True, "entities": [], "total": 0}
        all_rows = [
            {"object_type": "product", "object_id": idx, "meta_title": f"Produkt {idx}"}
            for idx in range(1, 121)
        ]
        start = (page - 1) * limit
        return {"ok": True, "entities": all_rows[start : start + limit], "total": 120}

    monkeypatch.setattr(bridge, "seo_entities", _fake_seo_entities)

    def _fake_media_inv(*, limit: int = 50, page: int = 1) -> dict[str, Any]:
        all_rows = [
            {"media_id": idx, "alt_text": f"Bilde {idx}", "url": f"https://example.test/{idx}.jpg"}
            for idx in range(1, 131)
        ]
        start = (page - 1) * limit
        return {"ok": True, "media": all_rows[start : start + limit], "total": 130}

    monkeypatch.setattr(bridge, "seo_media_inventory", _fake_media_inv)

    engine = SiteDiscoveryEngine(bridge_client=bridge, data_dir=tmp_path, max_pages=10)
    manifest = engine.discover_site("mock-shop", "mock-staging", mode="full", waves=[3, 4])

    # 1. Bundled theme nb_NO.po mapped to wp_theme/azom-no-woocommerce/da_DK; elementor skipped; custom plugin kept
    po_items = [it for it in manifest.items if it["entity_type"] == "gettext_po"]
    po_ids = {it["source_entity_id"] for it in po_items}
    assert "wp_theme:azom-no-woocommerce" in po_ids
    assert "wp_plugin:custom-pay-helper" in po_ids
    assert "wp_plugin:elementor" not in po_ids

    # 2. sidebars_widgets excluded; checkout/fkcart/wapf discovered with post_id intact
    assert not any("sidebars_widgets" in it["field_path"] for it in manifest.items)
    wapf_items = [it for it in manifest.items if "_wapf_fieldgroup" in it["field_path"]]
    assert len(wapf_items) == 2
    assert wapf_items[0]["context"]["post_id"] == 3264

    # 3. Hardcoded PHP candidates read from `file` key for theme + azom-og-tags plugin
    php_paths = {(c["kind"], c["path"]) for c in manifest.hardcoded_php_candidates}
    assert ("theme", "archive-product.php") in php_paths
    assert ("plugin", "azom-og-tags.php") in php_paths

    # 4. Paginated seo_entities (120) and seo_media_inventory (130)
    assert manifest.surface_counts["seo_meta"] == 120
    assert manifest.surface_counts["media_alt"] == 130
    assert manifest.asset_manifest["total_scanned"] == 130

    # 5. Chunked site_strings apply (>200 updates)
    store = I18nStore(data_dir=tmp_path)
    applier = StagingTranslationApplier(store=store, bridge_client=bridge, data_dir=tmp_path)
    tr.site_strings_store["woo_store_strings"]["fkcart_settings"] = {
        k: f"NO {k}" for k in (
            "cart_heading", "coupon_placeholder_text", "coupon_heading", "coupon_button_text",
            "saving_text", "continue_shopping_text", "checkout_button_text",
        )
    }
    updates_205 = [
        {
            "item_id": f"i18ni-chunk-{n:03d}",
            "entity_type": "site_string",
            "source_entity_id": "woo_store_strings:fkcart_settings",
            "field_path": f"woo_store_strings:fkcart_settings:n{n}",
            "source_text": "Handlekurven",
            "translated_text": f"Kurv {n}",
            "status": "passed",
            "context_json": json.dumps(
                {
                    "site_string_scope": "woo_store_strings",
                    "option": "fkcart_settings",
                    "field": "cart_heading",
                }
            ),
        }
        for n in range(205)
    ]
    job = store.create_job(source_site_id="mock-shop", target_site_id="mock-staging", mode="full")
    monkeypatch.setattr(store, "list_items", lambda _jid: updates_205)
    monkeypatch.setattr(store, "update_item", lambda *_a, **_kw: None)
    monkeypatch.setattr(store, "recompute_job_counts", lambda *_a, **_kw: None)
    apply_res = applier.apply_job(job["job_id"], dry_run=False)
    assert apply_res["ok"] is True
    assert apply_res["applied_counts"]["site_strings"] == 205
    assert tr.site_strings_store["woo_store_strings"]["fkcart_settings"]["cart_heading"] == "Kurv 204"


def test_orchestrator_qa_sampling_deterministic_with_explicit_sample_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    for rate in (0.0, 1.0):
        sub = tmp_path / f"rate_{str(rate).replace('.', '_')}"
        tiny_woo_tr = InMemoryWooTransport()
        tiny_woo_tr.products = {
            "501": {
                "id": 501,
                "name": "Trådløs CarPlay Skjerm",
                "slug": "tradlos-carplay-skjerm",
                "sku": "AZ-501",
                "regular_price": "1990",
                "sale_price": "",
                "short_description": "Rask levering",
                "description": "",
            }
        }
        tiny_woo_tr.categories = {}
        tiny_woo_tr.tags = {}
        tiny_woo_tr.product_attributes = []
        tiny_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=tiny_woo_tr)
        store = I18nStore(data_dir=sub)
        svc = LocalizationService(
            store=store,
            data_dir=sub,
            config=LocalizationConfig(qa=I18nQaConfig(sample_rate=rate)),
        )
        orch = SiteLocalizationOrchestrator(
            service=svc,
            woo_client=tiny_woo,
            store=store,
            market_map=MarketSyncMap(data_dir=sub),
            ledger=ChangeLedger(data_dir=sub),
            data_dir=sub,
        )
        res = orch.run_autonomous(
            "mock-shop",
            "mock-staging",
            actor="oscar",
            mode="full",
            apply_to_staging=True,
            max_waves=1,
            waves=[1],
            propose_redirects=False,
        )
        assert res["ok"] is True
        reviews = [
            r for r in store.list_reviews(job_id=res["job_id"]) if r.get("sample_bucket") == "random_sample"
        ]
        if rate == 0.0:
            assert len(reviews) == 0
        else:
            assert len(reviews) >= 1

