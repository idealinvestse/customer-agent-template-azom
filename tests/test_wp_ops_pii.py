"""Unit tests for Danish CPR PII detection and Nordic ASCII slug transliteration."""

from __future__ import annotations

import pytest

from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
from ecom_ops.integrations.wordpress import InMemoryWpTransport, WordPressClient
from ecom_ops.security import SecurityError, transliterate_nordic_slug
from ecom_ops.wp_ops.pii import contains_real_pii, has_valid_dk_cpr
from ecom_ops.wp_ops.registry import load_sites, site_by_id
from ecom_ops.wp_ops.staging_promotion import _prepare_sanitized_page_draft


def test_dk_cpr_detection_and_false_positive_guards() -> None:
    assert has_valid_dk_cpr("280290-1234") is True
    assert has_valid_dk_cpr("290200-1234") is True  # leap day allowed
    assert contains_real_pii("Kunde CPR 280290-1234") is True
    assert contains_real_pii("280290\u200b-1234") is True
    assert contains_real_pii("280290%2D1234") is True
    assert contains_real_pii({"notes": ["290200-1234"]}) is True

    # Invalid calendar dates or unhyphenated 10-digit numbers (EAN/timestamps/order IDs) must not trigger
    assert has_valid_dk_cpr("310290-1234") is False
    assert contains_real_pii("310290-1234") is False
    assert contains_real_pii("1701234567") is False
    assert contains_real_pii("2802901234") is False


def test_transliterate_nordic_slug_and_client_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    assert transliterate_nordic_slug("trådløs-skærm-tilbehør") == "traadloes-skaerm-tilbehoer"
    assert transliterate_nordic_slug("Køb Bakkamera!") == "koeb-bakkamera"
    assert transliterate_nordic_slug("Azom Pro Headset 2026!") == "azom-pro-headset-2026"
    assert (
        transliterate_nordic_slug("guide/trådløs-skærm", allow_slash=True)
        == "guide/traadloes-skaerm"
    )
    assert transliterate_nordic_slug("!!!") == ""

    # Truncation trims trailing hyphen
    long_slug = transliterate_nordic_slug("ab-" * 50, max_len=10)
    assert len(long_slug) <= 10
    assert not long_slug.endswith("-")

    # WooCommerceClient.update_product
    woo = WooCommerceClient(base_url="https://mock.local", transport=InMemoryWooTransport())
    updated = woo.update_product("501", {"slug": "trådløs-skærm-tilbehør"})
    assert updated["slug"] == "traadloes-skaerm-tilbehoer"
    try:
        woo.update_product("501", {"slug": "!!!"})
    except SecurityError:
        pass
    else:
        raise AssertionError("Expected SecurityError for empty transliterated product slug")

    # WordPressClient.create_page & update_page
    wp = WordPressClient(base_url="https://mock.local", transport=InMemoryWpTransport())
    created = wp.create_page(title="Køb Guide", content="<p>Hej</p>", slug="Køb Bakkamera!")
    assert created["slug"] == "koeb-bakkamera"
    upd_page = wp.update_page(created["id"], slug="trådløs-skærm")
    assert upd_page.raw["slug"] == "traadloes-skaerm"

    # StagingPromotionService page_draft sanitization
    site = site_by_id(load_sites(), "mock-staging")
    assert site is not None
    sanitized, err = _prepare_sanitized_page_draft(
        {"title": "Guide", "slug": "guide/trådløs-skærm", "body_html": "<p>Dansk tekst</p>"},
        site,
    )
    assert err is None
    assert sanitized is not None
    assert sanitized["slug"] == "guide/traadloes-skaerm"
