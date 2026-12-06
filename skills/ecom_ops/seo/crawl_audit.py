"""Site crawl, mock fixtures, SSRF-safe fetch, Nordic parity matrix, and backlink verification."""

from __future__ import annotations

import html as html_lib
import importlib
import logging
import re
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from ecom_ops.integrations._http_guard import pinned_https_request
from ecom_ops.seo.html_audit import (
    _extract_jsonld_currencies,
    _SeoHtmlParser,
    analyze_html_seo,
)
from ecom_ops.seo.models import SeoIssue, normalize_market
from ecom_ops.wp_ops.config import is_mock_mode

_log = logging.getLogger("ecom_ops.seo.crawl_audit")
_MAX_SEO_FETCH_BYTES = 1_500_000
_ALLOWED_SEO_MIMES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "application/xml",
        "text/xml",
        "application/rss+xml",
    }
)

_EXPECTED_MARKET_CURRENCY: dict[str, str] = {
    "se": "SEK",
    "no": "NOK",
    "dk": "DKK",
}

_SWEDISH_LEAK_RE = re.compile(
    r"\b(k[ö]p|erbjudande|kundtj[ä]nst|fraktfritt)\b",
    re.I,
)

# High-signal Bokmål / Norway-only terms that are not valid Danish
_NORWEGIAN_LEAK_RE = re.compile(
    r"\b(handlekurv|nettbutikk|butikk|kj[øo]p|kj[øo]pe|kj[øo]per|angrerett|kj[øo]psvilk[åa]r|"
    r"skjerm|skjermer|ryggekamera|virkedager|frakt|fraktfritt|personvern|sp[øo]rsm[åa]l|"
    r"velge|brukervennlig|vipps|norge|org\.?\s*nr)\b",
    re.I,
)
# Case-sensitive NOK check so valid Danish adverb "nok" ("enough") never false-positives
_NORWEGIAN_CURRENCY_LEAK_RE = re.compile(r"\bNOK\b")

_ORIG_PINNED_HTTPS_REQUEST = pinned_https_request
_ORIG_IS_MOCK_MODE = is_mock_mode
_ORIG_NORMALIZE_MARKET = normalize_market
_ORIG_ANALYZE_HTML_SEO = analyze_html_seo
_ORIG_EXTRACT_JSONLD_CURRENCIES = _extract_jsonld_currencies
_ORIG_SEO_HTML_PARSER = _SeoHtmlParser
_ORIG_MAX_SEO_FETCH_BYTES = _MAX_SEO_FETCH_BYTES
_ORIG_ALLOWED_SEO_MIMES = _ALLOWED_SEO_MIMES


def _tech_mod() -> Any:
    mod = sys.modules.get("ecom_ops.seo.technical")
    if mod is None:
        mod = importlib.import_module("ecom_ops.seo.technical")
    return mod


def _resolve_tech(name: str, local_val: Any, orig_val: Any) -> Any:
    """Prefer a monkeypatched attribute on ``ecom_ops.seo.technical`` when it differs from ``orig_val``."""
    facade = sys.modules.get("ecom_ops.seo.technical")
    if facade is not None and hasattr(facade, name):
        facade_val = getattr(facade, name)
        if facade_val is not orig_val:
            return facade_val
    return local_val


# --------------------------------------------------------------------------- #
# Deterministic Mock Fixtures & SSRF-Safe Live Fetch Wrapper
# --------------------------------------------------------------------------- #


def _mock_origin(market: str, base_url: str = "") -> str:
    if base_url and base_url.startswith("https://"):
        return base_url.rstrip("/")
    norm_mkt = _resolve_tech("normalize_market", normalize_market, _ORIG_NORMALIZE_MARKET)
    mkt = norm_mkt(market)
    return {"no": "https://azom.no", "se": "https://azom.se", "dk": "https://azom.dk"}[mkt]


def mock_technical_fixtures(
    *,
    site_id: str = "mock-shop",
    market: str = "no",
    path: str = "/",
    base_url: str = "",
) -> dict[str, Any]:
    """Deterministic Nordic CarPlay mock HTML, robots.txt, sitemap, and cross-market hreflang."""
    norm_mkt = _resolve_tech("normalize_market", normalize_market, _ORIG_NORMALIZE_MARKET)
    origin_fn = _resolve_tech("_mock_origin", _mock_origin, _ORIG_MOCK_ORIGIN)
    mkt = norm_mkt(market)
    origin = origin_fn(mkt, base_url)
    clean_path = "/" + str(path or "/").lstrip("/")
    page_url = f"{origin}{clean_path}"

    # Nordic cross-market mock pages (intentionally includes realistic fixable issues:
    # - Product JSON-LD missing sku
    # - 1 image missing alt and width/height
    # - DK alternate missing return link to NO + missing x-default on DK)
    no_url = "https://azom.no/" if clean_path == "/" else f"https://azom.no{clean_path}"
    se_url = "https://azom.se/" if clean_path == "/" else f"https://azom.se{clean_path}"
    dk_url = "https://azom.dk/" if clean_path == "/" else f"https://azom.dk{clean_path}"

    html_no = f"""<!doctype html>
<html lang="nb-NO">
<head>
  <title>Azom Trådløs Apple CarPlay &amp; Android Auto Skjerm til Bil | Rask Levering i Norge</title>
  <meta name="description" content="Oppgrader bilen med trådløs Apple CarPlay og Android Auto fra Azom. Plug &amp; play-montering på 5 minutter, 2 års garanti og rask levering i hele Norge.">
  <meta name="robots" content="index, follow">
  <link rel="canonical" href="{no_url}">
  <link rel="alternate" hreflang="nb-NO" href="{no_url}">
  <link rel="alternate" hreflang="sv-SE" href="{se_url}">
  <link rel="alternate" hreflang="da-DK" href="{dk_url}">
  <link rel="alternate" hreflang="x-default" href="{no_url}">
  <meta property="og:title" content="Azom Trådløs CarPlay Skjerm">
  <meta property="og:description" content="Plug &amp; play CarPlay og Android Auto for eldre og nyere biler.">
  <meta property="og:image" content="{origin}/wp-content/uploads/carplay-pro-hero.webp">
  <script type="application/ld+json">
  {{
    "@context": "https://schema.org",
    "@graph": [
      {{
        "@type": "Organization",
        "name": "Azom",
        "url": "https://azom.no",
        "logo": "https://azom.no/wp-content/uploads/azom-logo.webp"
      }},
      {{
        "@type": "Product",
        "name": "Azom CarPlay Skjerm Pro 9\\"",
        "image": "https://azom.no/wp-content/uploads/carplay-pro-hero.webp",
        "offers": {{
          "@type": "Offer",
          "price": "2490",
          "priceCurrency": "NOK",
          "availability": "https://schema.org/InStock"
        }}
      }},
      {{
        "@type": "BreadcrumbList",
        "itemListElement": [
          {{"@type": "ListItem", "position": 1, "name": "Hjem", "item": "https://azom.no/"}},
          {{"@type": "ListItem", "position": 2, "name": "Apple CarPlay", "item": "https://azom.no/kategori/apple-carplay/"}}
        ]
      }}
    ]
  }}
  </script>
</head>
<body>
  <h1>Trådløs Apple CarPlay &amp; Android Auto skjerm til din bil</h1>
  <p>Azom leverer markedets enkleste plug-and-play CarPlay-skjermer og adaptere for nordiske bilister. Passer Volvo, Volkswagen, Toyota, BMW, Audi og de fleste biler med 12V-uttak.</p>
  <h2>Hvorfor velge Azom CarPlay?</h2>
  <p>Rask oppstart, skarpt IPS-panel, ryggekamera-støtte og norsk kundeservice.</p>
  <img src="{origin}/wp-content/uploads/carplay-pro-hero.webp" alt="Azom 9 tommers trådløs CarPlay-skjerm montert på dashbord" width="1200" height="800">
  <img src="{origin}/wp-content/uploads/IMG_4821.jpg" alt="">
  <a href="{origin}/produkt/carplay-skarm-pro/">Azom CarPlay Skjerm Pro</a>
  <a href="{origin}/guide/montera-carplay/">Les mer</a>
</body>
</html>"""

    html_se = f"""<!doctype html>
<html lang="sv-SE">
<head>
  <title>Azom Trådlös CarPlay-skärm &amp; Adapter för Bil | Azom.se</title>
  <meta name="description" content="Uppgradera din bil med trådlös Apple CarPlay och Android Auto. Enkel montering på 5 minuter, snabb leverans i Sverige och 2 års garanti hos Azom.">
  <meta name="robots" content="index, follow">
  <link rel="canonical" href="{se_url}">
  <link rel="alternate" hreflang="nb-NO" href="{no_url}">
  <link rel="alternate" hreflang="sv-SE" href="{se_url}">
  <link rel="alternate" hreflang="da-DK" href="{dk_url}">
  <link rel="alternate" hreflang="x-default" href="{no_url}">
  <meta property="og:title" content="Azom Trådlös CarPlay-skärm">
  <meta property="og:description" content="Plug &amp; play CarPlay och Android Auto för svenska bilister.">
  <meta property="og:image" content="https://azom.se/wp-content/uploads/carplay-pro-hero.webp">
</head>
<body>
  <h1>Trådlös Apple CarPlay &amp; Android Auto skärm för bil</h1>
  <p>Montera trådlös CarPlay i din bil utan verktyg. Kompatibel med iOS och Android.</p>
  <a href="https://azom.se/produkt/carplay-skarm-pro/">Se CarPlay Skärm Pro</a>
</body>
</html>"""

    html_dk = f"""<!doctype html>
<html lang="da-DK">
<head>
  <title>Azom Trådløs CarPlay Skærm til Bil | Azom.dk</title>
  <meta name="description" content="Få trådløs Apple CarPlay og Android Auto i din bil på 5 minutter. Hurtig levering i Danmark og 2 års garanti fra Azom.">
  <meta name="robots" content="index, follow">
  <link rel="canonical" href="{dk_url}">
  <link rel="alternate" hreflang="da-DK" href="{dk_url}">
  <link rel="alternate" hreflang="sv-SE" href="{se_url}">
</head>
<body>
  <h1>Trådløs CarPlay skærm til bil</h1>
  <p>Plug-and-play opgradering til ældre biler i Danmark.</p>
</body>
</html>"""

    robots_txt = (
        "User-agent: *\n"
        "Disallow: /wp-admin/\n"
        "Disallow: /cart/\n"
        "Disallow: /checkout/\n"
        "Allow: /wp-admin/admin-ajax.php\n"
        f"Sitemap: {origin}/sitemap_index.xml\n"
    )

    sitemap_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{origin}/</loc><lastmod>2026-11-20</lastmod></url>
  <url><loc>{origin}/kategori/apple-carplay/</loc><lastmod>2026-11-20</lastmod></url>
  <url><loc>{origin}/produkt/carplay-skarm-pro/</loc><lastmod>2026-11-22</lastmod></url>
  <url><loc>{origin}/produkt/carplay-adapter-mini/</loc><lastmod>2026-11-21</lastmod></url>
  <url><loc>{origin}/guide/montera-carplay/</loc><lastmod>2026-11-18</lastmod></url>
</urlset>"""

    primary_html = {"no": html_no, "se": html_se, "dk": html_dk}[mkt]
    return {
        "site_id": site_id,
        "market": mkt,
        "origin": origin,
        "page_url": page_url,
        "html": primary_html,
        "robots_txt": robots_txt,
        "sitemap_xml": sitemap_xml,
        "nordic_pages": {
            no_url: html_no,
            se_url: html_se,
            dk_url: html_dk,
        },
    }


def fetch_public_seo_resource(
    url: str,
    *,
    use_mock: bool | None = None,
    site_id: str = "mock-shop",
    market: str = "no",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch a public HTML/robots/sitemap URL via SSRF-safe DNS-pinned HTTPS or mock fixtures."""
    mock_fn = _resolve_tech("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
    mock = mock_fn() if use_mock is None else bool(use_mock)
    if mock:
        parsed = urlparse(str(url or ""))
        path = parsed.path or "/"
        origin = f"https://{parsed.netloc}" if parsed.netloc else ""
        fixtures_fn = _resolve_tech(
            "mock_technical_fixtures", mock_technical_fixtures, _ORIG_MOCK_TECHNICAL_FIXTURES
        )
        fx = fixtures_fn(site_id=site_id, market=market, path=path, base_url=origin)
        if path.endswith("robots.txt"):
            return {
                "ok": True,
                "status": 200,
                "url": url,
                "final_url": url,
                "headers": {"content-type": "text/plain; charset=utf-8"},
                "text": fx["robots_txt"],
                "provenance": "mock",
            }
        if path.endswith(".xml"):
            return {
                "ok": True,
                "status": 200,
                "url": url,
                "final_url": url,
                "headers": {"content-type": "application/xml; charset=utf-8"},
                "text": fx["sitemap_xml"],
                "provenance": "mock",
            }
        return {
            "ok": True,
            "status": 200,
            "url": url,
            "final_url": fx["page_url"],
            "headers": {"content-type": "text/html; charset=utf-8"},
            "text": fx["html"],
            "provenance": "mock",
        }

    request_fn = _resolve_tech(
        "pinned_https_request", pinned_https_request, _ORIG_PINNED_HTTPS_REQUEST
    )
    max_bytes = _resolve_tech(
        "_MAX_SEO_FETCH_BYTES", _MAX_SEO_FETCH_BYTES, _ORIG_MAX_SEO_FETCH_BYTES
    )
    allowed_mimes = _resolve_tech(
        "_ALLOWED_SEO_MIMES", _ALLOWED_SEO_MIMES, _ORIG_ALLOWED_SEO_MIMES
    )
    try:
        status, resp_headers, raw, final_url = request_fn(
            url,
            method="GET",
            headers={
                "User-Agent": "AzomSeoStudio/1.0 (read-only technical audit)",
                "Accept": "text/html,application/xhtml+xml,application/xml,text/plain;q=0.9",
            },
            connect_timeout=5.0,
            read_timeout=float(timeout),
            max_redirects=3,
            max_raw_bytes=max_bytes,
            max_decompressed_bytes=max_bytes * 2,
            allowed_content_types=allowed_mimes,
        )
        ct_header = ""
        for hk, hv in (resp_headers or {}).items():
            if str(hk).lower() == "content-type":
                ct_header = str(hv)
                break
        charset_m = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", ct_header, re.I)
        encoding = charset_m.group(1) if charset_m else "utf-8"
        try:
            text = raw.decode(encoding, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        is_ok = 200 <= status < 300
        return {
            "ok": is_ok,
            "status": status,
            "url": url,
            "final_url": final_url,
            "headers": resp_headers,
            "text": text,
            "provenance": "live",
            **({"message": f"HTTP {status}"} if not is_ok else {}),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": 0,
            "url": url,
            "final_url": url,
            "headers": {},
            "text": "",
            "provenance": "live",
            "error_class": type(exc).__name__,
            "message": str(exc)[:200],
        }


# --------------------------------------------------------------------------- #
# Deep Multi-Page Sitemap Crawl (Proposal 3)
# --------------------------------------------------------------------------- #


def expand_sitemap_index(
    xml_text: str,
    *,
    max_children: int = 5,
    fetcher: Callable[[str], Any] | None = None,
    use_mock: bool | None = None,
    site_id: str = "mock-shop",
    market: str = "no",
    sitemap_url: str = "",
) -> dict[str, Any]:
    """Expand a sitemap or ``<sitemapindex>`` into concrete page URLs (up to ``max_children`` children)."""
    analyze_sm = _tech_mod().analyze_sitemap_xml
    sm = analyze_sm(xml_text, sitemap_url=sitemap_url)
    issues: list[dict[str, Any]] = list(sm.get("issues") or [])
    if not sm.get("valid_xml"):
        return {
            "ok": False,
            "kind": sm.get("kind", "invalid"),
            "child_sitemaps": [],
            "urls": [],
            "entries": [],
            "issues": issues,
        }

    if sm.get("kind") == "urlset":
        entries = list(sm.get("urls") or [])
        return {
            "ok": True,
            "kind": "urlset",
            "child_sitemaps": [],
            "urls": [str(e.get("loc") or "") for e in entries if e.get("loc")],
            "entries": entries,
            "issues": issues,
        }

    # sitemapindex: fetch up to max_children child sitemaps
    cap = max(1, min(int(max_children or 5), 25))
    children = list(sm.get("child_sitemaps") or [])[:cap]
    mock_fn = _resolve_tech("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
    mock = mock_fn() if use_mock is None else bool(use_mock)
    fetch_fn = _resolve_tech(
        "fetch_public_seo_resource", fetch_public_seo_resource, _ORIG_FETCH_PUBLIC_SEO_RESOURCE
    )
    all_entries: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for child_url in children:
        raw_res: Any
        if fetcher is not None:
            raw_res = fetcher(child_url)
        else:
            raw_res = fetch_fn(
                child_url,
                use_mock=mock,
                site_id=site_id,
                market=market,
            )
        if isinstance(raw_res, str):
            child_ok = True
            child_xml = raw_res
        elif isinstance(raw_res, dict):
            child_ok = bool(raw_res.get("ok", True))
            child_xml = str(raw_res.get("text") or "")
        else:
            child_ok = False
            child_xml = ""

        if not child_ok or not child_xml.strip():
            issues.append(
                SeoIssue(
                    code="sitemap_child_fetch_failed",
                    severity="medium",
                    category="technical",
                    title=f"Kunde inte hämta undersitemap {child_url}",
                    detail=f"Undersitemapen i sitemap_index svarade inte med giltig XML ({child_url}).",
                    url=child_url,
                    suggestion="Verifiera att alla undersitemaps i sitemap_index svarar med HTTP 200 och giltig XML.",
                ).to_dict()
            )
            continue

        child_sm = analyze_sm(child_xml, sitemap_url=child_url)
        issues.extend(child_sm.get("issues") or [])
        for entry in child_sm.get("urls") or []:
            loc = str(entry.get("loc") or "").strip()
            if loc and loc not in seen_urls:
                seen_urls.add(loc)
                all_entries.append(entry)

    return {
        "ok": True,
        "kind": "sitemapindex",
        "child_sitemaps": children,
        "urls": [str(e.get("loc") or "") for e in all_entries if e.get("loc")],
        "entries": all_entries,
        "issues": issues,
    }


def _mock_crawl_fetch(url: str, *, site_id: str = "mock-shop", market: str = "no") -> dict[str, Any]:
    """Deterministic multi-page mock crawler response with realistic statuses & SEO edge cases."""
    parsed = urlparse(str(url or ""))
    path = (parsed.path or "/").rstrip("/") or "/"
    origin_fn = _resolve_tech("_mock_origin", _mock_origin, _ORIG_MOCK_ORIGIN)
    fixtures_fn = _resolve_tech(
        "mock_technical_fixtures", mock_technical_fixtures, _ORIG_MOCK_TECHNICAL_FIXTURES
    )
    origin = f"https://{parsed.netloc}" if parsed.netloc else origin_fn(market)

    if any(tok in path.lower() for tok in ("/404", "/utgatt", "/broken")):
        return {
            "ok": False,
            "status": 404,
            "url": url,
            "final_url": url,
            "redirect_chain": [],
            "headers": {"content-type": "text/html; charset=utf-8"},
            "text": "<!doctype html><html><head><title>404 Not Found</title></head><body><h1>404</h1></body></html>",
            "provenance": "mock",
        }
    if any(tok in path.lower() for tok in ("/500", "/error")):
        return {
            "ok": False,
            "status": 500,
            "url": url,
            "final_url": url,
            "redirect_chain": [],
            "headers": {"content-type": "text/html; charset=utf-8"},
            "text": "Internal Server Error",
            "provenance": "mock",
        }
    if any(tok in path.lower() for tok in ("/old-", "/gammal-")):
        final_u = f"{origin}/produkt/carplay-skarm-pro/"
        return {
            "ok": True,
            "status": 200,
            "url": url,
            "final_url": final_u,
            "redirect_chain": [url, f"{origin}/produkt/carplay-old/", final_u],
            "headers": {"content-type": "text/html; charset=utf-8"},
            "text": fixtures_fn(
                site_id=site_id,
                market=market,
                path="/produkt/carplay-skarm-pro/",
                base_url=origin,
            )["html"],
            "provenance": "mock",
        }
    if "noindex" in path.lower():
        return {
            "ok": True,
            "status": 200,
            "url": url,
            "final_url": url,
            "redirect_chain": [],
            "headers": {"content-type": "text/html; charset=utf-8"},
            "text": (
                '<!doctype html><html lang="nb-NO"><head>'
                "<title>Test Noindex Sida | Azom</title>"
                '<meta name="robots" content="noindex, follow">'
                f'<link rel="canonical" href="{origin}/">'
                "</head><body><h1>Noindex sida</h1></body></html>"
            ),
            "provenance": "mock",
        }

    fx = fixtures_fn(site_id=site_id, market=market, path=path, base_url=origin)
    return {
        "ok": True,
        "status": 200,
        "url": url,
        "final_url": url,
        "redirect_chain": [],
        "headers": {"content-type": "text/html; charset=utf-8"},
        "text": fx["html"],
        "provenance": "mock",
    }


def crawl_site_pages(
    urls: list[str],
    *,
    max_pages: int = 10,
    fetcher: Callable[[str], dict[str, Any]] | None = None,
    use_mock: bool | None = None,
    site_id: str = "mock-shop",
    market: str = "no",
) -> dict[str, Any]:
    """Crawl up to ``max_pages`` sitemap/site URLs for 4xx/5xx, redirect chains, and noindex/canonical conflicts."""
    cap = max(1, min(int(max_pages or 10), 50))
    unique_urls = list(dict.fromkeys(str(u).strip() for u in (urls or []) if str(u).strip()))[:cap]
    mock_fn = _resolve_tech("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
    mock = mock_fn() if use_mock is None else bool(use_mock)
    mock_fetch_fn = _resolve_tech("_mock_crawl_fetch", _mock_crawl_fetch, _ORIG_MOCK_CRAWL_FETCH)
    fetch_fn = _resolve_tech(
        "fetch_public_seo_resource", fetch_public_seo_resource, _ORIG_FETCH_PUBLIC_SEO_RESOURCE
    )
    analyze_html_fn = _resolve_tech("analyze_html_seo", analyze_html_seo, _ORIG_ANALYZE_HTML_SEO)

    crawled: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    ok_count = 0
    err_4xx = 0
    err_5xx = 0
    redirect_count = 0
    noindex_count = 0
    canonical_conflict_count = 0

    for target_url in unique_urls:
        if fetcher is not None:
            res = fetcher(target_url)
        elif mock:
            res = mock_fetch_fn(target_url, site_id=site_id, market=market)
        else:
            res = fetch_fn(
                target_url,
                use_mock=False,
                site_id=site_id,
                market=market,
            )

        status = int(res.get("status") or 0)
        final_url = str(res.get("final_url") or target_url).strip()
        raw_chain = list(res.get("redirect_chain") or [])
        norm_req = target_url.rstrip("/")
        norm_fin = final_url.rstrip("/")
        redirected = bool(raw_chain and len(raw_chain) >= 2) or (norm_fin != norm_req) or (300 <= status < 400)
        redirect_hops = max(len(raw_chain) - 1, 1 if redirected else 0)
        page_issue_codes: list[str] = []

        if status in {404, 410}:
            err_4xx += 1
            page_issue_codes.append("crawl_http_404")
            issues.append(
                SeoIssue(
                    code="crawl_http_404",
                    severity="high",
                    category="technical",
                    title=f"Sitemap-URL svarar HTTP {status}",
                    detail=f"{target_url} returnerade HTTP {status} vid crawl.",
                    url=target_url,
                    suggestion="Ta bort döda URL:er från XML-sitemapen eller lägg in 301-redirect till motsvarande aktiv sida.",
                ).to_dict()
            )
        elif 400 <= status < 500:
            err_4xx += 1
            page_issue_codes.append("crawl_http_4xx")
            issues.append(
                SeoIssue(
                    code="crawl_http_4xx",
                    severity="high",
                    category="technical",
                    title=f"Klientfel HTTP {status} på crawlad URL",
                    detail=f"{target_url} returnerade HTTP {status}.",
                    url=target_url,
                    suggestion="Kontrollera åtkomst/behörighet eller ta bort URL:en ur sitemapen.",
                ).to_dict()
            )
        elif status >= 500 or (status == 0 and not res.get("ok")):
            err_5xx += 1
            page_issue_codes.append("crawl_http_5xx")
            issues.append(
                SeoIssue(
                    code="crawl_http_5xx",
                    severity="critical",
                    category="technical",
                    title=f"Serverfel (HTTP {status or 'timeout'}) på {target_url}",
                    detail=f"Crawl av {target_url} misslyckades ({res.get('message') or f'HTTP {status}'}).",
                    url=target_url,
                    suggestion="Kontrollera PHP/WooCommerce-felloggar och säkerställ HTTP 200 OK.",
                ).to_dict()
            )

        if redirected:
            redirect_count += 1
            if redirect_hops >= 2 or (300 <= status < 400):
                page_issue_codes.append("crawl_redirect_chain")
                issues.append(
                    SeoIssue(
                        code="crawl_redirect_chain",
                        severity="medium",
                        category="technical",
                        title=f"Redirect-kedja ({redirect_hops} hopp) på sitemap-URL",
                        detail=f"{target_url} omdirigerades till {final_url} ({redirect_hops} hopp).",
                        url=target_url,
                        suggestion="Peka direkt på slut-URL:en i sitemap och internlänkar utan redirect-kedjor.",
                    ).to_dict()
                )
            else:
                page_issue_codes.append("crawl_sitemap_redirect")
                issues.append(
                    SeoIssue(
                        code="crawl_sitemap_redirect",
                        severity="medium",
                        category="technical",
                        title="Sitemap-URL omdirigerar till annan URL",
                        detail=f"{target_url} omdirigerade till {final_url}.",
                        url=target_url,
                        suggestion="Uppdatera sitemapen så endast slutliga kanoniska 200-URL:er inkluderas.",
                    ).to_dict()
                )

        page_noindex = False
        canonical_url = ""
        canonical_matches = True
        page_title = ""
        word_count = 0

        if 200 <= status < 300:
            ok_count += 1
            html_info = analyze_html_fn(
                str(res.get("text") or ""),
                url=final_url or target_url,
                response_headers=res.get("headers") if isinstance(res.get("headers"), dict) else None,
            )
            page_noindex = bool(html_info.get("noindex"))
            canonical_url = str(html_info.get("canonical") or "")
            canonical_matches = bool(html_info.get("canonical_matches_url", True)) if canonical_url else True
            page_title = str(html_info.get("title") or "")
            word_count = int(html_info.get("word_count") or 0)

            if page_noindex and canonical_url and not canonical_matches:
                noindex_count += 1
                canonical_conflict_count += 1
                page_issue_codes.append("crawl_noindex_canonical_conflict")
                issues.append(
                    SeoIssue(
                        code="crawl_noindex_canonical_conflict",
                        severity="critical",
                        category="technical",
                        title="Konflikt: sitemap-URL har både noindex och avvikande canonical",
                        detail=f"{target_url} har noindex och canonical -> {canonical_url}.",
                        url=target_url,
                        suggestion="Ta bort sidan ur sitemapen eller korrigera både robots (index, follow) och canonical.",
                        fix_type="seo_meta",
                    ).to_dict()
                )
            else:
                if page_noindex:
                    noindex_count += 1
                    page_issue_codes.append("crawl_sitemap_noindex")
                    issues.append(
                        SeoIssue(
                            code="crawl_sitemap_noindex",
                            severity="critical",
                            category="technical",
                            title="Sitemap-URL är markerad noindex",
                            detail=f"{target_url} finns i sitemapen men har noindex-direktiv.",
                            url=target_url,
                            suggestion="Ta bort noindex om sidan ska indexeras, eller exkludera sidan ur XML-sitemapen.",
                            fix_type="seo_meta",
                        ).to_dict()
                    )
                if canonical_url and not canonical_matches:
                    canonical_conflict_count += 1
                    page_issue_codes.append("crawl_canonical_conflict")
                    issues.append(
                        SeoIssue(
                            code="crawl_canonical_conflict",
                            severity="high",
                            category="technical",
                            title="Canonical-konflikt på sitemap-URL",
                            detail=f"Sitemap-URL {target_url} har canonical som pekar på {canonical_url}.",
                            url=target_url,
                            suggestion="Säkerställ att XML-sitemapen endast innehåller självrefererande kanoniska URL:er.",
                            fix_type="seo_meta",
                        ).to_dict()
                    )

        crawled.append(
            {
                "url": target_url,
                "final_url": final_url,
                "status": status,
                "ok": 200 <= status < 300,
                "redirect_hops": redirect_hops,
                "noindex": page_noindex,
                "canonical": canonical_url,
                "canonical_matches": canonical_matches,
                "title": page_title,
                "word_count": word_count,
                "issue_codes": page_issue_codes,
            }
        )

    summary = {
        "crawled_count": len(crawled),
        "ok_count": ok_count,
        "error_4xx_count": err_4xx,
        "error_5xx_count": err_5xx,
        "redirect_count": redirect_count,
        "noindex_count": noindex_count,
        "canonical_conflict_count": canonical_conflict_count,
        "total_issues": len(issues),
    }
    return {
        "crawled": crawled,
        "issues": issues,
        "summary": summary,
    }


# --------------------------------------------------------------------------- #
# Nordic SE/NO/DK Parity Matrix (Proposal 3)
# --------------------------------------------------------------------------- #


def _page_canonical_key(page: dict[str, Any]) -> str:
    if page.get("key"):
        return str(page["key"]).strip().lower()
    path = str(page.get("path") or "").strip()
    if not path and page.get("url"):
        path = urlparse(str(page["url"])).path or "/"
    if not path and page.get("slug"):
        path = "/" + str(page["slug"]).strip("/") + "/"
    return ("/" + path.lstrip("/")).rstrip("/") or "/"


def audit_nordic_parity_matrix(
    market_pages: dict[str, Any],
    translations: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Audit SE/NO/DK parity: untranslated pages, Swedish word leaks on NO/DK, priceCurrency, and hreflang."""
    norm_mkt = _resolve_tech("normalize_market", normalize_market, _ORIG_NORMALIZE_MARKET)
    analyze_html_fn = _resolve_tech("analyze_html_seo", analyze_html_seo, _ORIG_ANALYZE_HTML_SEO)
    extract_curr_fn = _resolve_tech(
        "_extract_jsonld_currencies", _extract_jsonld_currencies, _ORIG_EXTRACT_JSONLD_CURRENCIES
    )
    hreflang_fn = _tech_mod().audit_nordic_hreflang

    normalized_by_market: dict[str, dict[str, dict[str, Any]]] = {}
    markets_order: list[str] = []

    for raw_mkt, pages_val in (market_pages or {}).items():
        mkt = norm_mkt(raw_mkt)
        if mkt not in markets_order:
            markets_order.append(mkt)
        bucket = normalized_by_market.setdefault(mkt, {})
        if isinstance(pages_val, list):
            page_iter = [p for p in pages_val if isinstance(p, dict)]
        elif isinstance(pages_val, dict):
            if any(k in pages_val for k in ("url", "html", "title", "slug", "path")):
                page_iter = [pages_val]
            else:
                page_iter = [
                    {**p, "key": p.get("key") or str(k)}
                    for k, p in pages_val.items()
                    if isinstance(p, dict)
                ]
        else:
            page_iter = []

        for page in page_iter:
            pkey = _page_canonical_key(page)
            bucket[pkey] = dict(page)

    # Also build canonical keys from optional translations map {key: {se: url, no: url, dk: url}}
    all_keys: list[str] = []
    for k in (translations or {}):
        ck = str(k).strip().lower()
        if ck and ck not in all_keys:
            all_keys.append(ck)
    for mkt in markets_order:
        for pk in normalized_by_market.get(mkt, {}):
            if pk not in all_keys:
                all_keys.append(pk)

    target_markets = [m for m in ("se", "no", "dk") if m in markets_order] or ["se", "no", "dk"]
    if len(target_markets) < 3 and (translations or len(markets_order) >= 2):
        for m in ("se", "no", "dk"):
            if m not in target_markets:
                target_markets.append(m)

    issues: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    hreflang_pages: dict[str, dict[str, Any]] = {}

    missing_translations = 0
    swedish_leaks = 0
    norwegian_leaks = 0
    wrong_currency = 0

    for pkey in all_keys:
        row_markets: dict[str, dict[str, Any]] = {}
        se_page = normalized_by_market.get("se", {}).get(pkey)
        se_title_norm = " ".join(str((se_page or {}).get("title") or "").strip().lower().split())

        for mkt in target_markets:
            page = normalized_by_market.get(mkt, {}).get(pkey)
            # Also allow matching via translations map URL
            if page is None and translations and isinstance(translations.get(pkey), dict):
                mapped_u = str(translations[pkey].get(mkt) or "").strip()
                if mapped_u:
                    mapped_path = ("/" + (urlparse(mapped_u).path or "/").lstrip("/")).rstrip("/") or "/"
                    page = normalized_by_market.get(mkt, {}).get(mapped_path)

            if page is None:
                missing_translations += 1
                row_markets[mkt] = {"present": False, "url": "", "currency": "", "leaks": []}
                issues.append(
                    SeoIssue(
                        code="parity_missing_translation",
                        severity="high",
                        category="hreflang",
                        title=f"Saknar översatt sida för {mkt.upper()}: {pkey}",
                        detail=f"Sidan '{pkey}' finns på annan nordisk marknad men saknas på {mkt.upper()}.",
                        url=pkey,
                        suggestion=f"Skapa och lokalisera motsvarande {mkt.upper()}-sida och koppla med ömsesidig hreflang.",
                    ).to_dict()
                )
                continue

            page_url = str(page.get("url") or pkey).strip()
            html_text = str(page.get("html") or "")
            parsed_html: dict[str, Any] | None = None
            if html_text:
                parsed_html = analyze_html_fn(html_text, url=page_url)
                if parsed_html.get("hreflang"):
                    hreflang_pages[page_url] = parsed_html
            elif page.get("hreflang"):
                hreflang_pages[page_url] = {
                    "noindex": bool(page.get("noindex", False)),
                    "hreflang": list(page.get("hreflang") or []),
                }

            title = str(page.get("title") or (parsed_html or {}).get("title") or "").strip()
            meta_title = str(page.get("meta_title") or "").strip()
            meta_desc = str(page.get("meta_description") or (parsed_html or {}).get("meta_description") or "").strip()
            body_text = str(page.get("text") or "")
            if not body_text and html_text:
                body_text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html_text, flags=re.I | re.S)
                body_text = re.sub(r"<style\b[^>]*>.*?</style>", " ", body_text, flags=re.I | re.S)
                body_text = html_lib.unescape(re.sub(r"<[^>]+>", " ", body_text))

            # Untranslated check (exact copy of SE title on NO/DK when title is substantive)
            untranslated = False
            if mkt in {"no", "dk"} and se_title_norm and len(se_title_norm) >= 12:
                cur_title_norm = " ".join(title.lower().split())
                if cur_title_norm == se_title_norm and any(ch in cur_title_norm for ch in ("ä", "ö")):
                    untranslated = True
                    missing_translations += 1
                    issues.append(
                        SeoIssue(
                            code="parity_untranslated_page",
                            severity="high",
                            category="on_page",
                            title=f"Oöversatt svensk titel på {mkt.upper()}-sida ({pkey})",
                            detail=f"Sidan {page_url} har samma svenska titel som SE: '{title}'.",
                            url=page_url,
                            suggestion=f"Lokalisera titel, meta description och brödtext till {mkt.upper()}.",
                            fix_type="seo_meta",
                        ).to_dict()
                    )

            # Swedish word leaks on NO/DK
            leaks: list[str] = []
            no_leaks: list[str] = []
            if mkt in {"no", "dk"}:
                combined_copy = f"{title} {meta_title} {meta_desc} {body_text}"
                leaks = sorted({m.group(1).lower() for m in _SWEDISH_LEAK_RE.finditer(combined_copy)})
                if leaks:
                    swedish_leaks += 1
                    issues.append(
                        SeoIssue(
                            code="parity_swedish_leak",
                            severity="high",
                            category="on_page",
                            title=f"Svenska ord läcker på {mkt.upper()}-sida ({', '.join(leaks)})",
                            detail=f"{page_url} innehåller svenska ord: {', '.join(leaks)}.",
                            url=page_url,
                            suggestion=f"Byt ut svenska ord mot korrekt lokalisering för {mkt.upper()}.",
                            fix_type="seo_meta",
                        ).to_dict()
                    )
                if mkt == "dk":
                    no_hits = {m.group(1).lower() for m in _NORWEGIAN_LEAK_RE.finditer(combined_copy)}
                    if _NORWEGIAN_CURRENCY_LEAK_RE.search(combined_copy):
                        no_hits.add("NOK")
                    no_leaks = sorted(no_hits)
                    if no_leaks:
                        norwegian_leaks += 1
                        issues.append(
                            SeoIssue(
                                code="parity_norwegian_leak",
                                severity="high",
                                category="on_page",
                                title=f"Norska (bokmål) ord läcker på DK-sida ({', '.join(no_leaks)})",
                                detail=f"{page_url} innehåller norska/bokmål-ord: {', '.join(no_leaks)}.",
                                url=page_url,
                                suggestion="Översätt kvarvarande norska/bokmål-ord till idiomatisk danska (da-DK).",
                                fix_type="seo_meta",
                            ).to_dict()
                        )

            # Currency check (JSON-LD priceCurrency or explicit price_currency/currency)
            expected_cur = _EXPECTED_MARKET_CURRENCY[mkt]
            currencies: list[str] = []
            for ck in ("price_currency", "priceCurrency", "currency"):
                cv = str(page.get(ck) or "").strip().upper()
                if cv and cv not in currencies:
                    currencies.append(cv)
            if html_text:
                for cv in extract_curr_fn(html_text):
                    if cv not in currencies:
                        currencies.append(cv)

            wrong_curs = [c for c in currencies if c != expected_cur]
            if wrong_curs:
                wrong_currency += 1
                issues.append(
                    SeoIssue(
                        code="parity_wrong_currency",
                        severity="critical",
                        category="schema",
                        title=f"Fel JSON-LD priceCurrency ({', '.join(wrong_curs)}) på {mkt.upper()}-sida",
                        detail=f"{page_url} rapporterar {', '.join(wrong_curs)} men {mkt.upper()} kräver {expected_cur}.",
                        url=page_url,
                        suggestion=f"Korrigera Product JSON-LD priceCurrency till '{expected_cur}'.",
                        fix_type="schema_jsonld",
                    ).to_dict()
                )

            row_markets[mkt] = {
                "present": True,
                "url": page_url,
                "title": title,
                "currency": currencies[0] if currencies else "",
                "currency_ok": not bool(wrong_curs),
                "leaks": leaks,
                "norwegian_leaks": no_leaks,
                "untranslated": untranslated,
            }

        rows.append({"key": pkey, "markets": row_markets})

    hreflang_report = hreflang_fn(hreflang_pages) if hreflang_pages else {
        "checked_urls": [],
        "markets_covered": [],
        "reciprocal_pairs_count": 0,
        "missing_self_ref": [],
        "missing_x_default": [],
        "missing_return_links": [],
        "noindex_conflicts": [],
        "ambiguous_codes": [],
        "issues": [],
    }
    hreflang_issues = list(hreflang_report.get("issues") or [])
    issues.extend(hreflang_issues)

    return {
        "markets": target_markets,
        "rows": rows,
        "hreflang": hreflang_report,
        "issues": issues,
        "summary": {
            "total_pages": len(rows),
            "markets_checked": len(target_markets),
            "missing_translations": missing_translations,
            "swedish_leaks": swedish_leaks,
            "norwegian_leaks": norwegian_leaks,
            "wrong_currency": wrong_currency,
            "hreflang_issues": len(hreflang_issues),
            "total_issues": len(issues),
        },
    }


# --------------------------------------------------------------------------- #
# Live Backlink Placement Verifier (Proposal 4)
# --------------------------------------------------------------------------- #


def _norm_link_target(raw_url: str) -> tuple[str, str]:
    parsed = urlparse(str(raw_url or "").strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = ("/" + (parsed.path or "/").lstrip("/")).rstrip("/") or "/"
    return host, path


def verify_backlink_placement(
    published_url: str,
    *,
    expected_target_url: str,
    expected_anchor: str = "",
    fetcher: Callable[[str], dict[str, Any]] | None = None,
    use_mock: bool = True,
) -> dict[str, Any]:
    """Verify a published backlink placement: HTTP 200, indexable, target URL present, anchor & rel."""
    pub_url = str(published_url or "").strip()
    exp_target = str(expected_target_url or "").strip()
    exp_anchor = " ".join(str(expected_anchor or "").strip().split())

    fetch_fn = _resolve_tech(
        "fetch_public_seo_resource", fetch_public_seo_resource, _ORIG_FETCH_PUBLIC_SEO_RESOURCE
    )
    analyze_html_fn = _resolve_tech("analyze_html_seo", analyze_html_seo, _ORIG_ANALYZE_HTML_SEO)
    parser_cls = _resolve_tech("_SeoHtmlParser", _SeoHtmlParser, _ORIG_SEO_HTML_PARSER)

    if fetcher is not None:
        res = fetcher(pub_url)
    elif use_mock:
        low_pub = pub_url.lower()
        if "404" in low_pub or "missing-page" in low_pub:
            res = {"ok": False, "status": 404, "url": pub_url, "final_url": pub_url, "headers": {}, "text": ""}
        elif "noindex" in low_pub:
            res = {
                "ok": True,
                "status": 200,
                "url": pub_url,
                "final_url": pub_url,
                "headers": {"content-type": "text/html"},
                "text": (
                    '<!doctype html><html><head><title>Artikel</title>'
                    '<meta name="robots" content="noindex, follow"></head>'
                    f'<body><p>Se <a href="{exp_target}">{exp_anchor or "Azom"}</a>.</p></body></html>'
                ),
            }
        elif "nofollow" in low_pub:
            res = {
                "ok": True,
                "status": 200,
                "url": pub_url,
                "final_url": pub_url,
                "headers": {"content-type": "text/html"},
                "text": (
                    '<!doctype html><html><head><title>Artikel</title></head>'
                    f'<body><p>Se <a href="{exp_target}" rel="nofollow">{exp_anchor or "Azom"}</a>.</p></body></html>'
                ),
            }
        elif "nolink" in low_pub:
            res = {
                "ok": True,
                "status": 200,
                "url": pub_url,
                "final_url": pub_url,
                "headers": {"content-type": "text/html"},
                "text": "<!doctype html><html><head><title>Artikel utan länk</title></head><body><p>Ingen länk här.</p></body></html>",
            }
        else:
            res = {
                "ok": True,
                "status": 200,
                "url": pub_url,
                "final_url": pub_url,
                "headers": {"content-type": "text/html"},
                "text": (
                    '<!doctype html><html><head><title>Redaktionell artikel om CarPlay</title></head>'
                    "<body><h1>Uppgradera bilen</h1>"
                    f'<p>Läs mer hos <a href="{exp_target}">{exp_anchor or "Azom"}</a> för enkel montering.</p>'
                    "</body></html>"
                ),
            }
    else:
        res = fetch_fn(pub_url, use_mock=False)

    status = int(res.get("status") or 0)
    http_ok = 200 <= status < 300
    issues: list[str] = []

    if not http_ok:
        issues.append(f"http_status_{status or 'error'}")
        return {
            "ok": False,
            "verified": False,
            "published_url": pub_url,
            "expected_target_url": exp_target,
            "expected_anchor": exp_anchor,
            "http_status": status,
            "http_ok": False,
            "indexable": False,
            "link_found": False,
            "found_href": "",
            "found_anchor": "",
            "anchor_match": False,
            "rel_type": "unknown",
            "rel_attributes": [],
            "issues": issues,
        }

    html_text = str(res.get("text") or "")
    final_url = str(res.get("final_url") or pub_url)
    hdrs = res.get("headers") if isinstance(res.get("headers"), dict) else {}
    html_info = analyze_html_fn(html_text, url=final_url, response_headers=hdrs)
    indexable = not bool(html_info.get("noindex"))
    if not indexable:
        issues.append("page_noindex")

    # Parse all links (internal + external) directly with _SeoHtmlParser so external links are never truncated
    parser = parser_cls(page_url=final_url)
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as exc:
        _log.debug("backlink_html_parse_incomplete", extra={"url": final_url, "error": str(exc)[:160]})

    exp_host, exp_path = _norm_link_target(exp_target)
    matched: dict[str, Any] | None = None
    for link in parser.external_links + parser.internal_links:
        lh, lp = _norm_link_target(str(link.get("href") or ""))
        if lh == exp_host and lp == exp_path:
            matched = link
            break

    link_found = matched is not None
    found_href = str(matched.get("href") or "") if matched else ""
    found_anchor = " ".join(str(matched.get("anchor") or "").strip().split()) if matched else ""
    raw_rel = str(matched.get("rel") or "") if matched else ""
    rel_attrs = sorted({r.strip().lower() for r in raw_rel.split() if r.strip()})

    if not link_found:
        issues.append("target_link_missing")
        rel_type = "none"
        anchor_match = False
    else:
        if "sponsored" in rel_attrs:
            rel_type = "sponsored"
        elif "ugc" in rel_attrs:
            rel_type = "ugc"
        elif "nofollow" in rel_attrs:
            rel_type = "nofollow"
        else:
            rel_type = "dofollow"

        if not exp_anchor:
            anchor_match = True
        else:
            anchor_match = found_anchor.lower() == exp_anchor.lower()
            if not anchor_match:
                issues.append("anchor_mismatch")

    ok = bool(http_ok and indexable and link_found)
    verified = bool(ok and anchor_match)
    return {
        "ok": ok,
        "verified": verified,
        "published_url": pub_url,
        "expected_target_url": exp_target,
        "expected_anchor": exp_anchor,
        "http_status": status,
        "http_ok": http_ok,
        "indexable": indexable,
        "link_found": link_found,
        "found_href": found_href,
        "found_anchor": found_anchor,
        "anchor_match": anchor_match,
        "rel_type": rel_type,
        "rel_attributes": rel_attrs,
        "issues": issues,
    }


_ORIG_MOCK_ORIGIN = _mock_origin
_ORIG_MOCK_TECHNICAL_FIXTURES = mock_technical_fixtures
_ORIG_FETCH_PUBLIC_SEO_RESOURCE = fetch_public_seo_resource
_ORIG_MOCK_CRAWL_FETCH = _mock_crawl_fetch

__all__ = [
    "_ALLOWED_SEO_MIMES",
    "_EXPECTED_MARKET_CURRENCY",
    "_MAX_SEO_FETCH_BYTES",
    "_SWEDISH_LEAK_RE",
    "_mock_crawl_fetch",
    "_mock_origin",
    "_norm_link_target",
    "_page_canonical_key",
    "audit_nordic_parity_matrix",
    "crawl_site_pages",
    "expand_sitemap_index",
    "fetch_public_seo_resource",
    "mock_technical_fixtures",
    "verify_backlink_placement",
]
