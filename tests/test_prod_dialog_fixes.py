"""Regression tests for the 2026-12-04 production dialog analysis fixes."""

from __future__ import annotations

import json

from ecom_ops.bot.wp_intents import WP_CODE_INTENT_RE
from ecom_ops.integrations.woocommerce import client_from_env
from ecom_ops.model_router.base import native_tools_enabled
from ecom_ops.wp_ops.review.risk import review_risk, tree_risk
from ecom_ops.wp_ops.tools.arg_normalizer import normalize_tool_arguments


def test_product_copy_with_frakt_is_not_high_risk() -> None:
    text = json.dumps({"description": "<p>Gratis frakt med hjemlevering.</p>"})
    assert review_risk("product_edits.json", text) == "low"
    assert tree_risk("theme-child", [("product_edits.json", text.encode())]) == "low"


def test_order_risk_still_applies_to_other_files() -> None:
    assert review_risk("includes/shipping.php", "<?php // x") == "high"


def test_bulk_catalog_review_routes_to_wp_intent() -> None:
    msg = "Tjena, kan du på azom.no gå igenom alla produkter och se om det är några felstavningar"
    assert WP_CODE_INTENT_RE.search(msg)
    assert WP_CODE_INTENT_RE.search("granska samtliga Volvo produkter")


def test_native_tools_follows_dashboard_override(tmp_path, monkeypatch) -> None:
    from ecom_ops.feature_flags import clear_feature_flags_cache, save_feature_flag

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AZOM_NATIVE_TOOLS", raising=False)
    clear_feature_flags_cache()
    assert native_tools_enabled() is False
    save_feature_flag("AZOM_NATIVE_TOOLS", True, data_dir=tmp_path)
    assert native_tools_enabled() is True
    save_feature_flag("AZOM_NATIVE_TOOLS", False, data_dir=tmp_path)
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    assert native_tools_enabled() is False
    save_feature_flag("AZOM_NATIVE_TOOLS", None, data_dir=tmp_path)
    assert native_tools_enabled() is True
    clear_feature_flags_cache()


def test_list_products_category_filter_and_page() -> None:
    client = client_from_env(use_mock=True)
    cats = client.transport.request(
        "GET", client._url("/wp-json/wc/v3/products/categories"), auth=client._auth()
    )
    assert cats, "mock catalog should expose categories"
    slug = cats[0]["slug"]
    cid = client.find_category_id(slug)
    assert cid == cats[0]["id"]
    assert client.find_category_id("does-not-exist-xyz") is None
    everything = client.list_products(per_page=100)
    filtered = client.list_products(per_page=100, category=cid)
    assert len(filtered) <= len(everything)
    for row in filtered:
        assert any(c.get("id") == cid for c in row.get("categories", []))
    assert client.list_products(per_page=1, page=999, category=cid) == []


def test_list_products_alias_normalization() -> None:
    schema = {
        "properties": {
            "site_id": {"type": "string"},
            "search": {"type": "string"},
            "limit": {"type": "integer"},
            "category": {"type": "string"},
            "page": {"type": "integer"},
        }
    }
    out = normalize_tool_arguments(
        "wp_list_products", {"category_slug": "volvo", "page_number": "2"}, schema
    )
    assert out == {"category": "volvo", "page": 2}
