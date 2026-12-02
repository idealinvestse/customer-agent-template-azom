"""Compatibility, identity, and monkeypatch-contract tests for SEO technical split."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ecom_ops.seo import crawl_audit, html_audit, technical

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_technical_py_line_count_under_800() -> None:
    tech_path = REPO_ROOT / "skills" / "ecom_ops" / "seo" / "technical.py"
    lines = tech_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 800, f"technical.py has {len(lines)} lines, expected < 800"
    assert len(lines) < 700, f"technical.py has {len(lines)} lines, expected < 700"

    html_lines = (REPO_ROOT / "skills" / "ecom_ops" / "seo" / "html_audit.py").read_text(
        encoding="utf-8"
    ).splitlines()
    crawl_lines = (REPO_ROOT / "skills" / "ecom_ops" / "seo" / "crawl_audit.py").read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(html_lines) > 200
    assert len(crawl_lines) > 200


def test_technical_reexports_identity_from_html_and_crawl_audit() -> None:
    html_symbols = (
        "_SeoHtmlParser",
        "_flatten_jsonld_items",
        "_validate_jsonld_blocks",
        "analyze_html_seo",
        "_extract_jsonld_currencies",
    )
    for name in html_symbols:
        assert getattr(technical, name) is getattr(html_audit, name), name

    crawl_symbols = (
        "_MAX_SEO_FETCH_BYTES",
        "_ALLOWED_SEO_MIMES",
        "_EXPECTED_MARKET_CURRENCY",
        "_SWEDISH_LEAK_RE",
        "_mock_origin",
        "mock_technical_fixtures",
        "fetch_public_seo_resource",
        "expand_sitemap_index",
        "_mock_crawl_fetch",
        "crawl_site_pages",
        "_page_canonical_key",
        "audit_nordic_parity_matrix",
        "_norm_link_target",
        "verify_backlink_placement",
        "pinned_https_request",
        "is_mock_mode",
        "normalize_market",
    )
    for name in crawl_symbols:
        assert getattr(technical, name) is getattr(crawl_audit, name), name

    expected_all = {
        "analyze_html_seo",
        "analyze_robots_txt",
        "analyze_sitemap_xml",
        "audit_nordic_hreflang",
        "audit_nordic_parity_matrix",
        "crawl_site_pages",
        "expand_sitemap_index",
        "fetch_public_seo_resource",
        "mock_technical_fixtures",
        "verify_backlink_placement",
    }
    assert set(technical.__all__) == expected_all


def test_on_page_html_audit_and_technical_monkeypatch_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_html = """<!doctype html>
    <html lang="sv-SE">
    <head>
      <title>Azom Trådlös CarPlay-skärm för Volvo &amp; VW</title>
      <meta name="description" content="Uppgradera bilen med trådlös Apple CarPlay och Android Auto på 5 minuter. 2 års garanti och snabb leverans i Sverige.">
      <link rel="canonical" href="https://azom.se/produkt/carplay/">
      <meta property="og:title" content="Azom CarPlay">
      <meta property="og:description" content="Plug and play CarPlay">
      <meta property="og:image" content="https://azom.se/img/hero.webp">
      <script type="application/ld+json">
      {"@type": "Product", "name": "CarPlay Pro", "sku": "AZ-1", "image": "https://azom.se/img/hero.webp",
       "offers": {"@type": "Offer", "price": "2490", "priceCurrency": "SEK", "availability": "https://schema.org/InStock"}}
      </script>
    </head>
    <body>
      <h1>Trådlös CarPlay-skärm</h1>
      <img src="/img/hero.webp" alt="CarPlay-skärm monterad i bil" width="800" height="600">
      <a href="/guide/">Monteringsguide</a>
    </body>
    </html>"""

    direct = html_audit.analyze_html_seo(sample_html, "https://azom.se/produkt/carplay/")
    via_tech = technical.analyze_html_seo(sample_html, "https://azom.se/produkt/carplay/")
    assert direct == via_tech
    assert direct["title"] == "Azom Trådlös CarPlay-skärm för Volvo & VW"
    assert direct["canonical_matches_url"] is True
    assert direct["json_ld_types"] == ["Product"]
    assert html_audit._extract_jsonld_currencies(sample_html) == ["SEK"]

    seen_urls: list[str] = []

    class _SpyParser(html_audit._SeoHtmlParser):
        def __init__(self, *, page_url: str) -> None:
            seen_urls.append(page_url)
            super().__init__(page_url=page_url)

    monkeypatch.setattr(technical, "_SeoHtmlParser", _SpyParser)
    technical.analyze_html_seo(sample_html, "https://azom.se/spy-test/")
    assert seen_urls == ["https://azom.se/spy-test/"]


def test_crawl_audit_functions_and_technical_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = crawl_audit.mock_technical_fixtures(site_id="mock-shop", market="no", path="/")
    assert fx["market"] == "no"
    assert "Azom" in fx["html"]

    monkeypatch.setattr(technical, "is_mock_mode", lambda: False)
    monkeypatch.setattr(
        technical,
        "pinned_https_request",
        lambda url, **_kw: (
            200,
            {"content-type": "text/html; charset=utf-8"},
            b"<!doctype html><html><head><title>Live Azom Test Page Title Long Enough</title></head><body><h1>Hej</h1></body></html>",
            url,
        ),
    )

    fetched = crawl_audit.fetch_public_seo_resource("https://azom.se/")
    assert fetched["ok"] is True
    assert fetched["provenance"] == "live"

    crawl_res = crawl_audit.crawl_site_pages(
        ["https://azom.se/"],
        max_pages=2,
        use_mock=True,
        site_id="mock-shop",
        market="se",
    )
    assert crawl_res["summary"]["crawled_count"] == 1
    assert crawl_res["summary"]["ok_count"] == 1

    index_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex>
      <sitemap><loc>https://azom.no/post-sitemap.xml</loc></sitemap>
    </sitemapindex>"""
    expanded = crawl_audit.expand_sitemap_index(
        index_xml,
        fetcher=lambda _u: (
            '<?xml version="1.0"?><urlset><url><loc>https://azom.no/guide/</loc>'
            "<lastmod>2026-11-20</lastmod></url></urlset>"
        ),
    )
    assert expanded["ok"] is True
    assert expanded["urls"] == ["https://azom.no/guide/"]

    parity = crawl_audit.audit_nordic_parity_matrix(
        {
            "se": {"/": {"url": "https://azom.se/", "title": "Azom Trådlös CarPlay", "currency": "SEK"}},
            "no": {"/": {"url": "https://azom.no/", "title": "Azom Trådløs CarPlay", "currency": "NOK"}},
            "dk": {"/": {"url": "https://azom.dk/", "title": "Azom Trådløs CarPlay", "currency": "DKK"}},
        }
    )
    assert parity["summary"]["total_pages"] == 1
    assert parity["summary"]["wrong_currency"] == 0

    verified = crawl_audit.verify_backlink_placement(
        "https://motorblogg.no/carplay-review/",
        expected_target_url="https://azom.no/",
        expected_anchor="Azom",
        use_mock=True,
    )
    assert verified["ok"] is True
    assert verified["verified"] is True

    # Monkeypatching audit_nordic_hreflang on technical is respected by crawl_audit.audit_nordic_parity_matrix
    hreflang_calls: list[dict[str, Any]] = []

    def _fake_hreflang(pages: dict[str, Any]) -> dict[str, Any]:
        hreflang_calls.append(pages)
        return {
            "checked_urls": list(pages),
            "markets_covered": ["se"],
            "reciprocal_pairs_count": 0,
            "missing_self_ref": [],
            "missing_x_default": [],
            "missing_return_links": [],
            "noindex_conflicts": [],
            "ambiguous_codes": [],
            "issues": [],
        }

    monkeypatch.setattr(technical, "audit_nordic_hreflang", _fake_hreflang)
    crawl_audit.audit_nordic_parity_matrix(
        {
            "se": {
                "/": {
                    "url": "https://azom.se/",
                    "title": "Azom",
                    "hreflang": [{"hreflang": "sv-SE", "href": "https://azom.se/"}],
                }
            }
        }
    )
    assert len(hreflang_calls) == 1
