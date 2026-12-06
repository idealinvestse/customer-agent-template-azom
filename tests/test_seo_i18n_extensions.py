"""Phase 2B tests: SEO Studio propose_batch_items, redirects workflow, and Bokmål leak parity."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
from ecom_ops.integrations.wordpress import InMemoryWpTransport, WordPressClient
from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.seo.crawl_audit import audit_nordic_parity_matrix
from ecom_ops.seo.market_map import MarketSyncMap
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService


def _make_service(
    tmp_path: Path,
    *,
    bridge_transport: InMemoryWpBridgeTransport | None = None,
) -> tuple[SeoStudioService, InMemoryWpBridgeTransport, InMemoryWooTransport]:
    bt = bridge_transport or InMemoryWpBridgeTransport()
    woo_tr = InMemoryWooTransport()
    wp_tr = InMemoryWpTransport()

    def _bridge_factory(site: Any) -> WpBridgeClient:
        return WpBridgeClient(site_id=site.id, transport=bt)

    def _woo_factory(base_url: str = "https://mock.local", domain: str = "dk") -> WooCommerceClient:
        return WooCommerceClient(base_url=base_url, transport=woo_tr, domain=domain)

    def _wp_factory(base_url: str = "https://mock.local", domain: str = "dk") -> WordPressClient:
        return WordPressClient(base_url=base_url, transport=wp_tr, domain=domain)

    svc = SeoStudioService(
        data_dir=tmp_path,
        bridge_client_factory=_bridge_factory,
        woo_client_factory=_woo_factory,
        wp_client_factory=_wp_factory,
    )
    return svc, bt, woo_tr


def test_propose_batch_items_apply_and_batch_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    svc, bt, woo_tr = _make_service(tmp_path)

    # Seed a mock product_cat term on the in-memory bridge so term lookup succeeds
    bt.seo_entities_store[("term", 15)] = {
        "object_type": "term",
        "taxonomy": "product_cat",
        "object_id": 15,
        "title": "Trådløs CarPlay",
        "slug": "tradlos-carplay",
        "excerpt": "Norsk kategori",
        "meta_title": "Trådløs CarPlay NO",
        "meta_description": "Norsk beskrivelse",
        "focus_keyphrase": "trådløs carplay",
        "canonical": "",
        "robots": "index,follow",
        "og_title": "",
        "og_description": "",
        "schema_type": "",
    }

    proposed = svc.propose_batch_items(
        "mock-shop",
        actor="jonatan",
        market="dk",
        source_ref="i18n-no-dk-001",
        summary="Dansk SEO-oversættelse",
        items=[
            {
                "fix_type": "product_seo",
                "target_type": "product",
                "target_id": 501,
                "proposed": {
                    "meta_title": "Azom CarPlay Skærm Pro | Azom.dk",
                    "meta_description": "Få trådløs Apple CarPlay i din bil med hurtig levering i Danmark.",
                    "name": "Azom CarPlay Skærm Pro",
                },
                "summary": "Dansk produkt-SEO #501",
            },
            {
                "fix_type": "seo_meta",
                "target_type": "term",
                "target_id": 15,
                "taxonomy": "product_cat",
                "proposed": {
                    "title": "Trådløs CarPlay",
                    "slug": "traadloes-carplay",
                    "meta_title": "Trådløs CarPlay Adapter | Azom.dk",
                },
                "summary": "Dansk kategori-SEO #15",
            },
            {
                "fix_type": "media_alt",
                "target_type": "media",
                "target_id": 101,
                "proposed": {"alt_text": "Azom trådløs CarPlay-skærm monteret i Volvo XC60"},
                "summary": "Dansk alt-tekst #101",
            },
        ],
    )
    assert proposed["ok"] is True
    batch = proposed["batch"]
    assert batch["batch_id"].startswith("seob-")
    assert batch["item_count"] == 3
    assert batch["audit_id"] == "i18n-no-dk-001"

    # Jonatan cannot apply
    denied = svc.apply_batch(
        "mock-shop",
        batch["batch_id"],
        expected_sha256=batch["plan_sha256"],
        actor="jonatan",
    )
    assert denied["ok"] is False
    assert denied["error_class"] == "AccessDenied"

    # Oscar applies batch
    applied = svc.apply_batch(
        "mock-shop",
        batch["batch_id"],
        expected_sha256=batch["plan_sha256"],
        actor="oscar",
    )
    assert applied["ok"] is True
    assert applied["applied_count"] == 3
    assert len(applied["change_ids"]) == 3
    assert woo_tr.products["501"]["name"] == "Azom CarPlay Skærm Pro"
    assert bt.seo_media_store[101]["alt_text"] == "Azom trådløs CarPlay-skærm monteret i Volvo XC60"

    # Batch rollback via ChangeRollbackService restores all 3 changes
    rb_svc = ChangeRollbackService(data_dir=tmp_path)
    bc = WpBridgeClient(site_id="mock-shop", transport=bt)
    woo = WooCommerceClient(base_url="https://mock-shop.example.test", transport=woo_tr, domain="dk")
    rb_res = rb_svc.execute_batch_rollback(
        "mock-shop",
        batch["batch_id"],
        actor="oscar",
        confirm_batch_id=batch["batch_id"],
        bridge_client=bc,
        woo_client=woo,
    )
    assert rb_res["ok"] is True
    assert rb_res["rolled_back_count"] == 3
    assert woo_tr.products["501"]["name"] == "Azom Pro Headset"
    assert bt.seo_media_store[101]["alt_text"] == ""


def test_propose_and_apply_redirects_with_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    svc, bt, _woo = _make_service(tmp_path)

    # Validation rejects self-loop and bad status code
    with pytest.raises(ValueError, match="self-loop"):
        svc.propose_redirects(
            "mock-shop",
            actor="jonatan",
            rules=[{"op": "upsert", "source": "/produkt/x/", "target": "/produkt/x/", "status_code": 301}],
        )
    with pytest.raises(ValueError, match="Unsupported redirect status_code"):
        svc.propose_redirects(
            "mock-shop",
            actor="jonatan",
            rules=[{"op": "upsert", "source": "/a/", "target": "/b/", "status_code": 200}],
        )

    prop = svc.propose_redirects(
        "mock-shop",
        actor="jonatan",
        market="dk",
        summary="NO -> DK slug redirects",
        rules=[
            {
                "op": "upsert",
                "source": "/produkt/carplay-skjerm-pro/",
                "target": "/produkt/carplay-skaerm-pro/",
                "status_code": 301,
            }
        ],
    )
    assert prop["ok"] is True
    plan = prop["plan"]
    assert plan["plan_id"].startswith("seor-")
    assert svc.get_redirect_plan(plan["plan_id"]) is not None
    assert len(svc.list_redirect_plans("mock-shop")) == 1

    # Hash mismatch fails closed
    bad_hash = svc.apply_redirects(
        "mock-shop",
        plan["plan_id"],
        expected_sha256="0" * 64,
        actor="oscar",
    )
    assert bad_hash["ok"] is False
    assert bad_hash["error_class"] == "PlanHashMismatch"

    # Jonatan denied
    denied = svc.apply_redirects(
        "mock-shop",
        plan["plan_id"],
        expected_sha256=plan["plan_sha256"],
        actor="jonatan",
    )
    assert denied["ok"] is False
    assert denied["error_class"] == "AccessDenied"

    # Oscar applies
    applied = svc.apply_redirects(
        "mock-shop",
        plan["plan_id"],
        expected_sha256=plan["plan_sha256"],
        actor="oscar",
    )
    assert applied["ok"] is True
    assert applied["change_id"].startswith("chg-")
    assert any(
        r.get("source") == "/produkt/carplay-skjerm-pro/"
        for r in bt.seo_redirects_store
    )

    # Change Vault rollback removes the newly added redirect rule
    rb_svc = ChangeRollbackService(data_dir=tmp_path)
    chg = svc.ledger.get_change("mock-shop", applied["change_id"])
    assert chg is not None and chg["category"] == "seo_redirect"
    bc = WpBridgeClient(site_id="mock-shop", transport=bt)
    rb = rb_svc.execute_rollback(
        "mock-shop",
        applied["change_id"],
        actor="oscar",
        expected_before_sha256=chg["before_sha256"],
        bridge_client=bc,
    )
    assert rb.ok is True
    assert not any(r.get("source") == "/produkt/carplay-skjerm-pro/" for r in bt.seo_redirects_store)


def test_norwegian_leak_detection_and_cross_site_catalog_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")

    # 1. Direct audit_nordic_parity_matrix checks for Bokmål leaks on DK without Danish false positives
    matrix = audit_nordic_parity_matrix(
        {
            "no": [
                {
                    "key": "sku:az-1",
                    "url": "https://azom.no/produkt/carplay-skjerm/",
                    "title": "CarPlay Skjerm Pro",
                    "text": "Legg i handlekurv. Betal med Vipps. 2490 NOK. Ryggekamera inkludert.",
                    "price_currency": "NOK",
                },
                {
                    "key": "sku:az-2",
                    "url": "https://azom.no/produkt/adapter/",
                    "title": "CarPlay Adapter",
                    "text": "Rask levering i Norge.",
                    "price_currency": "NOK",
                },
            ],
            "dk": [
                {
                    "key": "sku:az-1",
                    "url": "https://azom.dk/produkt/carplay-skaerm/",
                    "title": "CarPlay Skjerm Pro",
                    "text": "Læg i handlekurv med ryggekamera og angrerett. Pris 1999 NOK.",
                    "price_currency": "DKK",
                },
                {
                    "key": "sku:az-2",
                    "url": "https://azom.dk/produkt/adapter/",
                    "title": "CarPlay Adapter",
                    "text": "Det er nok til din bil. Hvorfor vælge trådløs skærm med bakkamera og 14 dages fortrydelsesret?",
                    "price_currency": "DKK",
                },
            ],
        }
    )
    assert matrix["summary"]["norwegian_leaks"] == 1
    no_leak_issues = [i for i in matrix["issues"] if i["code"] == "parity_norwegian_leak"]
    assert len(no_leak_issues) == 1
    assert no_leak_issues[0]["url"] == "https://azom.dk/produkt/carplay-skaerm/"
    assert "handlekurv" in no_leak_issues[0]["detail"]
    assert "NOK" in no_leak_issues[0]["detail"]

    # Clean Danish page ("nok" lowercase, "hvorfor", "skærm", "bakkamera", "fortrydelsesret") has ZERO Norwegian leaks
    row_az2 = next(r for r in matrix["rows"] if r["key"] == "sku:az-2")
    assert row_az2["markets"]["dk"]["norwegian_leaks"] == []

    # 2. Cross-site run_nordic_parity with site_ids + MarketSyncMap
    bt_no = InMemoryWpBridgeTransport(site_id="azom-no", base_url="https://azom.no")
    bt_dk = InMemoryWpBridgeTransport(site_id="azom-dk", base_url="https://azom.dk")
    bt_no.seo_entities_store = {
        ("product", 501): {
            "object_type": "product",
            "object_id": 501,
            "title": "Azom CarPlay Skjerm Pro",
            "slug": "carplay-skjerm-pro",
            "url": "https://azom.no/produkt/carplay-skjerm-pro/",
            "excerpt": "Trådløs skjerm med ryggekamera.",
            "meta_title": "Azom CarPlay Skjerm Pro",
            "meta_description": "Kjøp i nettbutikk.",
        }
    }
    bt_dk.seo_entities_store = {
        ("product", 501): {
            "object_type": "product",
            "object_id": 501,
            "title": "Azom CarPlay Skærm Pro",
            "slug": "carplay-skaerm-pro",
            "url": "https://azom.dk/produkt/carplay-skaerm-pro/",
            "excerpt": "Trådløs skærm med handlekurv og Vipps.",
            "meta_title": "Azom CarPlay Skærm Pro",
            "meta_description": "Hurtig levering i Danmark.",
        }
    }

    def _multi_bridge(site: Any) -> WpBridgeClient:
        tr = bt_dk if "dk" in site.id else bt_no
        return WpBridgeClient(site_id=site.id, transport=tr)

    svc = SeoStudioService(data_dir=tmp_path, bridge_client_factory=_multi_bridge)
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

    parity = svc.run_nordic_parity(
        "azom-no",
        actor="jonatan",
        site_ids={"no": "azom-no", "dk": "azom-dk"},
        market_map=mmap,
    )
    assert parity["ok"] is True
    assert parity["summary"]["norwegian_leaks"] == 1
    assert any(r["key"] == "sku:az-cp-pro" for r in parity["rows"])
