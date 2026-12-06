"""Phase 2B tests: WooCommerce CRUD/batch/Omnibus/meta_data guards & MarketSyncMap."""

from __future__ import annotations

from pathlib import Path

import pytest

from ecom_ops.integrations.woocommerce import (
    InMemoryWooTransport,
    WooCommerceClient,
)
from ecom_ops.security import SecurityError
from ecom_ops.seo.market_map import MarketSyncMap


def _mock_woo() -> tuple[WooCommerceClient, InMemoryWooTransport]:
    transport = InMemoryWooTransport()
    return WooCommerceClient(base_url="https://azom.dk", transport=transport), transport


# --------------------------------------------------------------------------- #
# WooCommerce product write guards (Omnibus, meta_data, sku, relations)
# --------------------------------------------------------------------------- #


def test_update_product_omnibus_sale_price_and_meta_data_guards() -> None:
    woo, _tr = _mock_woo()

    # Omnibus guard: non-empty sale_price refused by default
    with pytest.raises(SecurityError, match="Omnibus guard"):
        woo.update_product("501", {"regular_price": "1490", "sale_price": "1190"})

    # Omnibus guard: sale_price >= regular_price refused even when explicitly enabled
    with pytest.raises(SecurityError, match="strictly lower"):
        woo.update_product(
            "501",
            {"regular_price": "1490", "sale_price": "1490"},
            allow_sale_price_write=True,
        )

    # Valid sale_price < regular_price succeeds when explicitly enabled
    res = woo.update_product(
        "501",
        {"regular_price": "1490", "sale_price": "1190"},
        allow_sale_price_write=True,
    )
    assert res["regular_price"] == "1490"
    assert res["sale_price"] == "1190"

    # Clearing sale_price="" is always allowed (no fake discount)
    cleared = woo.update_product("501", {"sale_price": ""})
    assert cleared["sale_price"] == ""

    # Fail-closed meta_data: refused without explicit allowlist
    with pytest.raises(SecurityError, match="allowed_meta_keys"):
        woo.update_product("501", {"meta_data": [{"key": "car_compat", "value": "Volvo"}]})

    # SEO plugin meta keys are ALWAYS forbidden even if listed in allowed_meta_keys
    for seo_key in ("_yoast_wpseo_title", "rank_math_title", "_aioseo_title", "_seopress_titles_title"):
        with pytest.raises(SecurityError, match="forbidden"):
            woo.update_product(
                "501",
                {"meta_data": [{"key": seo_key, "value": "Nope"}]},
                allowed_meta_keys=frozenset({seo_key}),
            )

    # Key outside allowlist refused
    with pytest.raises(SecurityError, match="Disallowed meta_data key"):
        woo.update_product(
            "501",
            {"meta_data": [{"key": "other_key", "value": "x"}]},
            allowed_meta_keys=frozenset({"car_compat"}),
        )

    # Allowed meta_data + categories/tags/attributes/upsell_ids/cross_sell_ids succeed; sku dropped
    updated = woo.update_product(
        "501",
        {
            "sku": "SHOULD-BE-DROPPED",
            "slug": "Trådløs Skærm & Tilbehør",
            "categories": [{"id": 15}],
            "tags": [{"id": 21}],
            "attributes": [{"id": 2, "name": "Bilmodel", "options": ["Volvo", "BMW"], "visible": True}],
            "upsell_ids": [502],
            "cross_sell_ids": [503],
            "meta_data": [{"key": "car_compat", "value": "Volvo XC60"}],
        },
        allowed_meta_keys=frozenset({"car_compat"}),
    )
    assert "sku" not in updated or updated.get("sku") != "SHOULD-BE-DROPPED"
    assert updated["slug"] == "traadloes-skaerm-tilbehoer"
    assert updated["categories"] == [{"id": 15}]
    assert updated["tags"] == [{"id": 21}]
    assert updated["upsell_ids"] == [502]
    assert updated["cross_sell_ids"] == [503]
    assert updated["meta_data"] == [{"key": "car_compat", "value": "Volvo XC60"}]


def test_create_product_and_batch_products_chunking() -> None:
    woo, tr = _mock_woo()

    # create_product defaults to draft and permits sku
    created = woo.create_product(
        {
            "name": "Azom CarPlay Skærm Pro",
            "slug": "CarPlay Skærm Øst",
            "sku": "AZ-CP-PRO-9",
            "regular_price": "1999",
        }
    )
    assert created["id"] > 0
    assert created["status"] == "draft"
    assert created["sku"] == "AZ-CP-PRO-9"
    assert created["slug"] == "carplay-skaerm-oest"

    # batch_products chunks >50 ops into multiple /products/batch requests
    tr.calls.clear()
    create_items = [{"name": f"Produkt {i}", "sku": f"SKU-{i}", "regular_price": "499"} for i in range(55)]
    batch_res = woo.batch_products(
        create=create_items,
        update=[{"id": 501, "name": "Azom Pro Headset DK", "slug": "azom-pro-headset-dk"}],
    )
    assert len(batch_res["create"]) == 55
    assert len(batch_res["update"]) == 1
    assert batch_res["update"][0]["name"] == "Azom Pro Headset DK"
    batch_calls = [c for c in tr.calls if c[1].endswith("/products/batch")]
    assert len(batch_calls) == 2  # 50 + 6


def test_variations_categories_tags_attributes_and_terms_crud() -> None:
    woo, tr = _mock_woo()

    # Batch create + update variations with Omnibus guard
    v_batch = woo.batch_product_variations(
        501,
        create=[
            {"sku": "AZ-501-BLK", "regular_price": "1490", "attributes": [{"name": "Farve", "option": "Sort"}]},
            {"sku": "AZ-501-SLV", "regular_price": "1590", "attributes": [{"name": "Farve", "option": "Sølv"}]},
        ],
    )
    assert len(v_batch["create"]) == 2
    vid = v_batch["create"][0]["id"]

    with pytest.raises(SecurityError, match="Omnibus guard"):
        woo.update_product_variation(501, vid, {"regular_price": "1490", "sale_price": "1290"})

    v_upd = woo.update_product_variation(
        501,
        vid,
        {"regular_price": "1490", "sale_price": "1290", "description": "Sort udgave"},
        allow_sale_price_write=True,
    )
    assert v_upd["sale_price"] == "1290"
    assert v_upd["description"] == "Sort udgave"
    assert len(woo.list_product_variations(501)) == 2

    # Categories create + update with Nordic slug transliteration
    cat = woo.create_product_category(
        {"name": "Trådløs CarPlay & Tilbehør", "slug": "Trådløs CarPlay Tilbehør", "display": "products"}
    )
    assert cat["slug"] == "traadloes-carplay-tilbehoer"
    cat_upd = woo.update_product_category(cat["id"], {"name": "Trådløs CarPlay", "slug": "trådløs-carplay"})
    assert cat_upd["slug"] == "traadloes-carplay"

    # Tags list / create / update
    assert len(woo.list_product_tags()) >= 1
    tag = woo.create_product_tag({"name": "Bakkamera & Skærm", "slug": "Bakkamera Skærm"})
    assert tag["slug"] == "bakkamera-skaerm"
    tag_upd = woo.update_product_tag(tag["id"], {"name": "Bakkamera", "slug": "bakkamera-tilbehør"})
    assert tag_upd["slug"] == "bakkamera-tilbehoer"

    # Global attribute update + attribute terms list/create/update
    attr_upd = woo.update_product_attribute(3, {"name": "Årgang", "slug": "pa_årgang"})
    assert attr_upd["name"] == "Årgang"
    assert attr_upd["slug"] == "pa_aargang"

    terms_before = woo.list_attribute_terms(2)
    assert len(terms_before) == 2
    term = woo.create_attribute_term(2, {"name": "Škoda / Citroën", "slug": "Børstet Stål"})
    assert term["slug"] == "boerstet-staal"
    term_upd = woo.update_attribute_term(2, term["id"], {"name": "Skoda", "slug": "skoda-årg"})
    assert term_upd["slug"] == "skoda-aarg"
    assert tr.attribute_terms["2"][str(term["id"])]["slug"] == "skoda-aarg"


# --------------------------------------------------------------------------- #
# MarketSyncMap (SQLite WAL, Day-2 diff, field_locks, hreflang, link rewriter)
# --------------------------------------------------------------------------- #


def test_market_sync_map_clone_seed_day2_diff_and_field_locks(tmp_path: Path) -> None:
    mmap = MarketSyncMap(data_dir=tmp_path)
    assert mmap.db_path == tmp_path / "market_sync.sqlite3"

    seed_res = mmap.seed_from_clone(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        target_base_url="https://staging.azom.dk",
        default_field_locks=["regular_price", "sale_price"],
        entities=[
            {
                "source_type": "product",
                "source_id": 501,
                "sku": "AZ-CP-PRO",
                "source_slug": "carplay-skjerm-pro",
                "source_url": "https://azom.no/produkt/carplay-skjerm-pro/",
                "fields": {"name": "CarPlay Skjerm Pro", "regular_price": "2490", "description": "NO desc"},
            },
            {
                "source_type": "page",
                "source_id": 12,
                "source_slug": "frakt-levering",
                "source_url": "https://azom.no/frakt-levering/",
                "fields": {"title": "Frakt & levering", "content": "Bring 1-3 virkedager"},
            },
        ],
    )
    assert seed_res["seeded_count"] == 2

    by_sku = mmap.get_by_sku("AZ-CP-PRO", source_site_id="azom-no", target_site_id="azom-dk-staging")
    assert by_sku is not None
    assert by_sku["target_id"] == "501"
    assert by_sku["status"] == "cloned"
    assert by_sku["field_locks"] == ["regular_price", "sale_price"]

    # Record DK translation & lock slug as well
    translated = mmap.record_translation(
        "azom-no",
        "product",
        501,
        "azom-dk-staging",
        target_slug="carplay-skaerm-pro",
        target_url="https://staging.azom.dk/produkt/carplay-skaerm-pro/",
        target_sha256="abc123",
        lock_fields=["slug"],
    )
    assert translated["status"] == "translated"
    assert translated["target_slug"] == "carplay-skaerm-pro"
    assert translated["field_locks"] == ["regular_price", "sale_price", "slug"]

    # Day-2 incremental diff: product 501 changed on NO, page 12 missing, product 502 is new
    diff = mmap.diff_source_changes(
        "azom-no",
        "azom-dk-staging",
        current_entities=[
            {
                "source_type": "product",
                "source_id": 501,
                "sku": "AZ-CP-PRO",
                "source_slug": "carplay-skjerm-pro",
                "fields": {
                    "name": "CarPlay Skjerm Pro v2",
                    "regular_price": "2690",
                    "sale_price": "2190",
                    "slug": "carplay-skjerm-pro-v2",
                    "description": "Updated NO desc",
                },
            },
            {
                "source_type": "product",
                "source_id": 502,
                "sku": "AZ-MINI",
                "source_slug": "carplay-adapter-mini",
                "fields": {"name": "CarPlay Adapter Mini"},
            },
        ],
    )
    assert diff["summary"]["new_count"] == 1
    assert diff["summary"]["changed_count"] == 1
    assert diff["summary"]["missing_count"] == 1

    changed = diff["changed"][0]
    assert changed["source_id"] == "501"
    # Locked DK-owned fields are stripped from syncable_fields and listed in skipped_locked_fields
    assert changed["skipped_locked_fields"] == ["regular_price", "sale_price", "slug"]
    assert changed["syncable_fields"] == {
        "name": "CarPlay Skjerm Pro v2",
        "description": "Updated NO desc",
    }


def test_market_sync_map_hreflang_and_internal_link_rewriter(tmp_path: Path) -> None:
    mmap = MarketSyncMap(data_dir=tmp_path)
    mmap.upsert_mapping(
        source_site_id="azom-no",
        source_type="product",
        source_id=501,
        target_site_id="azom-dk",
        target_id=501,
        sku="AZ-CP-PRO",
        source_slug="carplay-skjerm-pro",
        source_url="https://azom.no/produkt/carplay-skjerm-pro/",
        target_slug="carplay-skaerm-pro",
        target_url="https://azom.dk/produkt/carplay-skaerm-pro/",
        status="translated",
    )
    mmap.upsert_mapping(
        source_site_id="azom-no",
        source_type="page",
        source_id=12,
        target_site_id="azom-dk",
        target_id=12,
        source_slug="frakt-levering",
        source_url="https://azom.no/frakt-levering/",
        target_slug="fragt-levering",
        target_url="https://azom.dk/fragt-levering/",
        status="translated",
    )

    # Reciprocal hreflang export (BCP-47 and short market codes)
    mmap.upsert_hreflang_group(
        "sku:az-cp-pro",
        {
            "no": "https://azom.no/produkt/carplay-skjerm-pro/",
            "dk": "https://azom.dk/produkt/carplay-skaerm-pro/",
            "se": "https://azom.se/produkt/carplay-skarm-pro/",
        },
        x_default="https://azom.no/produkt/carplay-skjerm-pro/",
    )
    bcp = mmap.export_hreflang_map(key_format="bcp47")
    assert bcp["sku:az-cp-pro"]["nb-NO"] == "https://azom.no/produkt/carplay-skjerm-pro/"
    assert bcp["sku:az-cp-pro"]["da-DK"] == "https://azom.dk/produkt/carplay-skaerm-pro/"
    assert bcp["sku:az-cp-pro"]["x-default"] == "https://azom.no/produkt/carplay-skjerm-pro/"
    short = mmap.export_hreflang_map(key_format="short")
    assert short["sku:az-cp-pro"] == {
        "no": "https://azom.no/produkt/carplay-skjerm-pro/",
        "dk": "https://azom.dk/produkt/carplay-skaerm-pro/",
        "se": "https://azom.se/produkt/carplay-skarm-pro/",
    }

    # Internal link rewriter: HTML + Elementor JSON escaped + static uploads + unresolved detection
    html_sample = (
        '<a href="https://azom.no/produkt/carplay-skjerm-pro/">Skærm</a>'
        '<a href="https://azom.no/">Forside</a>'
        '<img src="https://azom.no/wp-content/uploads/2026/hero.webp">'
        '<a href="https://azom.no/ukendt-side/">Ukjent</a>'
    )
    rewritten_html, unresolved = mmap.rewrite_internal_links(
        html_sample,
        source_host="azom.no",
        target_host="azom.dk",
        source_site_id="azom-no",
        target_site_id="azom-dk",
    )
    assert "https://azom.dk/produkt/carplay-skaerm-pro/" in rewritten_html
    assert "https://azom.dk/" in rewritten_html
    assert "https://azom.dk/wp-content/uploads/2026/hero.webp" in rewritten_html
    assert unresolved == ["https://azom.no/ukendt-side/"]

    # Elementor JSON escaped URLs
    el_json = r'{"url":"https:\/\/azom.no\/frakt-levering\/","other":"https:\/\/azom.no\/mangler\/"}'
    rewritten_el, unresolved_el = mmap.rewrite_internal_links(
        el_json,
        source_host="azom.no",
        target_host="azom.dk",
        source_site_id="azom-no",
        target_site_id="azom-dk",
    )
    assert r"https:\/\/azom.dk\/fragt-levering\/" in rewritten_el
    assert unresolved_el == ["https://azom.no/mangler/"]
