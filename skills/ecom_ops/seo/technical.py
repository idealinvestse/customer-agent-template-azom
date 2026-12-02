"""Technical SEO analyzers: HTML <head>/JSON-LD, robots.txt, XML sitemaps, Nordic hreflang."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import unquote, urlparse

from ecom_ops.integrations._http_guard import pinned_https_request as pinned_https_request
from ecom_ops.seo.crawl_audit import (
    _ALLOWED_SEO_MIMES as _ALLOWED_SEO_MIMES,
)
from ecom_ops.seo.crawl_audit import (
    _EXPECTED_MARKET_CURRENCY as _EXPECTED_MARKET_CURRENCY,
)
from ecom_ops.seo.crawl_audit import (
    _MAX_SEO_FETCH_BYTES as _MAX_SEO_FETCH_BYTES,
)
from ecom_ops.seo.crawl_audit import (
    _SWEDISH_LEAK_RE as _SWEDISH_LEAK_RE,
)
from ecom_ops.seo.crawl_audit import (
    _mock_crawl_fetch as _mock_crawl_fetch,
)
from ecom_ops.seo.crawl_audit import (
    _mock_origin as _mock_origin,
)
from ecom_ops.seo.crawl_audit import (
    _norm_link_target as _norm_link_target,
)
from ecom_ops.seo.crawl_audit import (
    _page_canonical_key as _page_canonical_key,
)
from ecom_ops.seo.crawl_audit import (
    audit_nordic_parity_matrix as audit_nordic_parity_matrix,
)
from ecom_ops.seo.crawl_audit import (
    crawl_site_pages as crawl_site_pages,
)
from ecom_ops.seo.crawl_audit import (
    expand_sitemap_index as expand_sitemap_index,
)
from ecom_ops.seo.crawl_audit import (
    fetch_public_seo_resource as fetch_public_seo_resource,
)
from ecom_ops.seo.crawl_audit import (
    mock_technical_fixtures as mock_technical_fixtures,
)
from ecom_ops.seo.crawl_audit import (
    verify_backlink_placement as verify_backlink_placement,
)
from ecom_ops.seo.html_audit import (
    _extract_jsonld_currencies as _extract_jsonld_currencies,
)
from ecom_ops.seo.html_audit import (
    _flatten_jsonld_items as _flatten_jsonld_items,
)
from ecom_ops.seo.html_audit import (
    _SeoHtmlParser as _SeoHtmlParser,
)
from ecom_ops.seo.html_audit import (
    _validate_jsonld_blocks as _validate_jsonld_blocks,
)
from ecom_ops.seo.html_audit import (
    analyze_html_seo as analyze_html_seo,
)
from ecom_ops.seo.models import (
    SeoIssue as SeoIssue,
)
from ecom_ops.seo.models import (
    normalize_market as normalize_market,
)
from ecom_ops.seo.policy import (
    ALT_TEXT_MAX as ALT_TEXT_MAX,
)
from ecom_ops.seo.policy import (
    ALT_TEXT_MIN as ALT_TEXT_MIN,
)
from ecom_ops.seo.policy import (
    META_DESC_MAX as META_DESC_MAX,
)
from ecom_ops.seo.policy import (
    META_DESC_MIN as META_DESC_MIN,
)
from ecom_ops.seo.policy import (
    SEO_TITLE_MAX as SEO_TITLE_MAX,
)
from ecom_ops.seo.policy import (
    SEO_TITLE_MIN as SEO_TITLE_MIN,
)
from ecom_ops.seo.policy import (
    is_generic_alt as is_generic_alt,
)
from ecom_ops.seo.policy import (
    is_generic_anchor as is_generic_anchor,
)
from ecom_ops.seo.policy import (
    is_generic_filename as is_generic_filename,
)
from ecom_ops.wp_ops.config import is_mock_mode as is_mock_mode

_NORDIC_HREFLANG_NORMALIZE: dict[str, str] = {
    "nb": "nb-NO",
    "nb-no": "nb-NO",
    "no": "nb-NO",
    "no-no": "nb-NO",
    "nn": "nn-NO",
    "nn-no": "nn-NO",
    "sv": "sv-SE",
    "sv-se": "sv-SE",
    "se": "sv-SE",
    "da": "da-DK",
    "da-dk": "da-DK",
    "dk": "da-DK",
    "x-default": "x-default",
}

_PRODUCT_ROBOTS_SECTIONS: tuple[str, ...] = (
    "/produkt",
    "/product",
    "/products",
    "/produkter",
    "/shop",
    "/butik",
    "/butikk",
    "/handlekurv",
    "/kasse",
)


def _robots_blocks_section(rule: str, sections: tuple[str, ...]) -> bool:
    r = str(rule or "").strip()
    if not r or "?" in r:
        return False
    clean = r.rstrip("*").rstrip("/")
    return clean in sections


def analyze_robots_txt(robots_text: str, *, site_url: str = "") -> dict[str, Any]:
    """Parse and audit ``robots.txt`` for crawl blockers and sitemap declarations."""
    lines = str(robots_text or "").splitlines()
    current_agents: list[str] = []
    seen_rule_in_group = False
    disallows_all: list[str] = []
    disallows_googlebot: list[str] = []
    allows: list[str] = []
    sitemaps: list[str] = []
    issues: list[dict[str, Any]] = []

    for raw_line in lines:
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = [p.strip() for p in line.split(":", 1)]
        low_key = key.lower()
        if low_key == "user-agent":
            agent = val.lower()
            if seen_rule_in_group or not current_agents:
                current_agents = [agent]
                seen_rule_in_group = False
            elif agent not in current_agents:
                current_agents.append(agent)
        elif low_key == "disallow":
            seen_rule_in_group = True
            if val:
                if "*" in current_agents:
                    disallows_all.append(val)
                if "googlebot" in current_agents:
                    disallows_googlebot.append(val)
        elif low_key == "allow":
            seen_rule_in_group = True
            if "*" in current_agents and val:
                allows.append(val)
        elif low_key == "sitemap" and val:
            sitemaps.append(val)

    effective_disallows = disallows_all + disallows_googlebot
    blocks_entire_site = "/" in effective_disallows
    blocks_assets = any(
        d.startswith(("/wp-content/uploads", "/wp-content/themes", "/wp-includes/js"))
        for d in effective_disallows
    )
    blocks_products = any(
        _robots_blocks_section(d, _PRODUCT_ROBOTS_SECTIONS) for d in effective_disallows
    )

    robots_url = f"{site_url.rstrip('/')}/robots.txt" if site_url else "/robots.txt"
    if not str(robots_text or "").strip():
        issues.append(
            SeoIssue(
                code="robots_empty",
                severity="medium",
                category="technical",
                title="robots.txt är tom eller saknas",
                detail="Ingen robots.txt kunde läsas.",
                url=robots_url,
                suggestion="Publicera en tydlig robots.txt som tillåter crawl av produkter/kategorier och listar XML-sitemap.",
            ).to_dict()
        )
    if blocks_entire_site:
        issues.append(
            SeoIssue(
                code="robots_blocks_all",
                severity="critical",
                category="technical",
                title="robots.txt blockerar hela webbplatsen (Disallow: /)",
                detail="User-agent: * har Disallow: /, vilket stoppar sökmotorer från att crawla sajten.",
                url=robots_url,
                suggestion="Ta bort 'Disallow: /' i robots.txt (kontrollera även WordPress 'blog_public').",
            ).to_dict()
        )
    if blocks_assets:
        issues.append(
            SeoIssue(
                code="robots_blocks_assets",
                severity="high",
                category="technical",
                title="robots.txt blockerar statiska resurser/bilder",
                detail="Blockering av uploads/themes/CSS/JS försämrar Googles rendering.",
                url=robots_url,
                suggestion="Tillåt /wp-content/uploads/ och tema-resurser i robots.txt.",
            ).to_dict()
        )
    if blocks_products:
        issues.append(
            SeoIssue(
                code="robots_blocks_products",
                severity="critical",
                category="technical",
                title="robots.txt blockerar produkt- eller butiks-URL:er",
                detail="Produkt- eller shop-sökvägar är blockerade i robots.txt.",
                url=robots_url,
                suggestion="Ta bort Disallow-regler för produkt- och kategorisökvägar.",
            ).to_dict()
        )
    if not sitemaps:
        issues.append(
            SeoIssue(
                code="robots_missing_sitemap",
                severity="medium",
                category="technical",
                title="robots.txt saknar Sitemap-direktiv",
                detail="Ingen Sitemap:-rad hittades i robots.txt.",
                url=robots_url,
                suggestion="Lägg till 'Sitemap: https://<domän>/sitemap_index.xml' i robots.txt.",
            ).to_dict()
        )

    return {
        "robots_url": robots_url,
        "blocks_entire_site": blocks_entire_site,
        "blocks_assets": blocks_assets,
        "blocks_products": blocks_products,
        "disallows_wildcard": disallows_all,
        "allows_wildcard": allows,
        "sitemaps": sitemaps,
        "issues": issues,
    }


def analyze_sitemap_xml(xml_text: str, *, sitemap_url: str = "") -> dict[str, Any]:
    """Parse and audit an XML sitemap or sitemap index safely."""
    raw = str(xml_text or "").lstrip("\ufeff").strip()
    issues: list[dict[str, Any]] = []
    if not raw:
        issues.append(
            SeoIssue(
                code="sitemap_empty",
                severity="high",
                category="technical",
                title="XML-sitemap saknas eller är tom",
                detail=f"Ingen XML-data hittades vid {sitemap_url or 'sitemap'}.",
                url=sitemap_url,
                suggestion="Aktivera XML-sitemap i SEO-pluginet (t.ex. Yoast/RankMath) och länka från robots.txt.",
            ).to_dict()
        )
        return {
            "sitemap_url": sitemap_url,
            "kind": "empty",
            "valid_xml": False,
            "url_count": 0,
            "child_sitemaps": [],
            "urls": [],
            "non_https_urls": [],
            "duplicate_urls": [],
            "issues": issues,
        }

    # Refuse DTD / XXE constructs defensively
    if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        issues.append(
            SeoIssue(
                code="sitemap_dtd_refused",
                severity="high",
                category="technical",
                title="XML-sitemap innehåller otillåten DTD/ENTITY-deklaration",
                detail="DTD/ENTITY-deklarationer i XML-sitemaps avvisas av säkerhetsskäl.",
                url=sitemap_url,
                suggestion="Generera en ren standard-XML-sitemap utan DOCTYPE/ENTITY.",
            ).to_dict()
        )
        return {
            "sitemap_url": sitemap_url,
            "kind": "invalid",
            "valid_xml": False,
            "url_count": 0,
            "child_sitemaps": [],
            "urls": [],
            "non_https_urls": [],
            "duplicate_urls": [],
            "issues": issues,
        }

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        issues.append(
            SeoIssue(
                code="sitemap_invalid_xml",
                severity="high",
                category="technical",
                title="Ogiltig XML i sitemap",
                detail=f"XML-parsningsfel: {exc}",
                url=sitemap_url,
                suggestion="Kontrollera att inga PHP-varningar eller HTML läcker ut i sitemap-svaret.",
            ).to_dict()
        )
        return {
            "sitemap_url": sitemap_url,
            "kind": "invalid",
            "valid_xml": False,
            "url_count": 0,
            "child_sitemaps": [],
            "urls": [],
            "non_https_urls": [],
            "duplicate_urls": [],
            "issues": issues,
        }

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    root_name = _local(root.tag)
    if root_name not in {"sitemapindex", "urlset"}:
        issues.append(
            SeoIssue(
                code="sitemap_invalid_xml",
                severity="high",
                category="technical",
                title="XML-svaret är inte en giltig sitemap",
                detail=f"Rot-elementet <{root_name}> är varken <urlset> eller <sitemapindex>.",
                url=sitemap_url,
                suggestion="Kontrollera att sitemap-URL:en returnerar en standard XML-sitemap (inte HTML/RSS).",
            ).to_dict()
        )
        return {
            "sitemap_url": sitemap_url,
            "kind": "invalid",
            "valid_xml": False,
            "url_count": 0,
            "child_sitemaps": [],
            "urls": [],
            "non_https_urls": [],
            "duplicate_urls": [],
            "issues": issues,
        }

    child_sitemaps: list[str] = []
    urls: list[dict[str, Any]] = []
    seen_locs: set[str] = set()
    duplicates: list[str] = []
    non_https: list[str] = []
    missing_lastmod = 0

    if root_name == "sitemapindex":
        kind = "sitemapindex"
        for child in root:
            if _local(child.tag) != "sitemap":
                continue
            loc = ""
            for sub in child:
                if _local(sub.tag) == "loc" and sub.text:
                    loc = sub.text.strip()
            if loc:
                child_sitemaps.append(loc)
                if loc.lower().startswith("http://"):
                    non_https.append(loc)
    else:
        kind = "urlset"
        for child in root:
            if _local(child.tag) != "url":
                continue
            loc = ""
            lastmod = ""
            for sub in child:
                lt = _local(sub.tag)
                if lt == "loc" and sub.text:
                    loc = sub.text.strip()
                elif lt == "lastmod" and sub.text:
                    lastmod = sub.text.strip()
            if not loc:
                continue
            if loc in seen_locs:
                duplicates.append(loc)
            seen_locs.add(loc)
            if loc.lower().startswith("http://"):
                non_https.append(loc)
            if not lastmod:
                missing_lastmod += 1
            urls.append({"loc": loc, "lastmod": lastmod})

    if (kind == "urlset" and not urls) or (kind == "sitemapindex" and not child_sitemaps):
        issues.append(
            SeoIssue(
                code="sitemap_empty",
                severity="high",
                category="technical",
                title="XML-sitemap innehåller inga URL:er",
                detail=f"Sitemapen vid {sitemap_url or 'sitemap'} är giltig XML men saknar poster.",
                url=sitemap_url,
                suggestion="Kontrollera sitemap-inställningarna i SEO-pluginet och generera om sitemapen.",
            ).to_dict()
        )

    if non_https:
        issues.append(
            SeoIssue(
                code="sitemap_non_https",
                severity="high",
                category="technical",
                title=f"{len(non_https)} HTTP-URL:er (ej HTTPS) i sitemap",
                detail=f"Exempel: {non_https[0]}",
                url=sitemap_url,
                suggestion="Uppdatera WordPress siteurl/home till HTTPS och rensa sitemap-cache.",
            ).to_dict()
        )
    if duplicates:
        issues.append(
            SeoIssue(
                code="sitemap_duplicate_urls",
                severity="medium",
                category="technical",
                title=f"{len(duplicates)} duplicerade URL:er i sitemap",
                detail=f"Exempel: {duplicates[0]}",
                url=sitemap_url,
                suggestion="Ta bort duplicerade poster från XML-sitemapen.",
            ).to_dict()
        )
    if kind == "urlset" and urls and missing_lastmod == len(urls):
        issues.append(
            SeoIssue(
                code="sitemap_missing_lastmod",
                severity="low",
                category="technical",
                title="Sitemap saknar <lastmod>-datum",
                detail="Alla URL:er i sitemapen saknar <lastmod>.",
                url=sitemap_url,
                suggestion="Aktivera <lastmod> i SEO-pluginets sitemap-inställningar.",
            ).to_dict()
        )

    return {
        "sitemap_url": sitemap_url,
        "kind": kind,
        "valid_xml": True,
        "url_count": len(urls) if kind == "urlset" else len(child_sitemaps),
        "child_sitemaps": child_sitemaps[:50],
        "urls": urls[:100],
        "non_https_urls": non_https[:20],
        "duplicate_urls": duplicates[:20],
        "issues": issues,
    }


def _norm_hreflang_code(code: str) -> str:
    low = str(code or "").strip().lower().replace("_", "-")
    return _NORDIC_HREFLANG_NORMALIZE.get(low, low)


def _norm_hreflang_url(raw_url: str) -> str:
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.hostname:
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname.lower()
        port = f":{parsed.port}" if parsed.port and parsed.port not in {80, 443} else ""
        path = unquote(parsed.path or "/").rstrip("/")
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{scheme}://{host}{port}{path}{query}"
    return unquote(raw).rstrip("/")


def audit_nordic_hreflang(pages_by_url: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Audit SE/NO/DK cross-market hreflang symmetry, self-ref, x-default, and noindex conflicts."""
    norm_pages: dict[str, dict[str, Any]] = {
        _norm_hreflang_url(url): data for url, data in (pages_by_url or {}).items()
    }
    missing_self_ref: list[str] = []
    missing_x_default: list[str] = []
    missing_return_links: list[dict[str, str]] = []
    noindex_conflicts: list[dict[str, str]] = []
    ambiguous_codes: list[dict[str, str]] = []
    reciprocal_pairs: list[tuple[str, str]] = []
    markets_covered: set[str] = set()
    issues: list[dict[str, Any]] = []

    for page_url, analysis in norm_pages.items():
        links = list(analysis.get("hreflang") or [])
        if not links:
            continue

        codes_seen: set[str] = set()
        hrefs_seen: set[str] = set()
        for entry in links:
            raw_code = str(entry.get("hreflang") or "").strip()
            target = _norm_hreflang_url(str(entry.get("href") or ""))
            norm_code = _norm_hreflang_code(raw_code)
            codes_seen.add(norm_code)
            if target:
                hrefs_seen.add(target)

            if raw_code.lower() in {"se", "dk"}:
                ambiguous_codes.append({"url": page_url, "code": raw_code, "expected": norm_code})
            if norm_code.startswith(("nb", "nn")):
                markets_covered.add("no")
            elif norm_code.startswith("sv"):
                markets_covered.add("se")
            elif norm_code.startswith("da"):
                markets_covered.add("dk")

            if target and target != page_url and target in norm_pages:
                target_analysis = norm_pages[target]
                if target_analysis.get("noindex"):
                    noindex_conflicts.append({"from": page_url, "to": target, "hreflang": raw_code})
                target_hrefs = {
                    _norm_hreflang_url(str(x.get("href") or ""))
                    for x in (target_analysis.get("hreflang") or [])
                }
                if page_url in target_hrefs:
                    pair = tuple(sorted((page_url, target)))
                    if pair not in reciprocal_pairs:
                        reciprocal_pairs.append(pair)
                else:
                    missing_return_links.append(
                        {"from": page_url, "to": target, "hreflang": raw_code}
                    )

        if page_url not in hrefs_seen:
            missing_self_ref.append(page_url)
        if "x-default" not in codes_seen:
            missing_x_default.append(page_url)

    for url in missing_self_ref:
        issues.append(
            SeoIssue(
                code="hreflang_missing_self_ref",
                severity="high",
                category="hreflang",
                title="Hreflang saknar självreferens",
                detail=f"{url} listar hreflang-alternativ men pekar inte på sig själv.",
                url=url,
                suggestion="Lägg till en självrefererande <link rel=\"alternate\" hreflang=\"...\"> på sidan.",
            ).to_dict()
        )
    for url in missing_x_default:
        issues.append(
            SeoIssue(
                code="hreflang_missing_x_default",
                severity="medium",
                category="hreflang",
                title="Hreflang saknar x-default",
                detail=f"{url} saknar fallback-tagg hreflang=\"x-default\".",
                url=url,
                suggestion="Lägg till hreflang=\"x-default\" som pekar på huvudmarknaden.",
            ).to_dict()
        )
    for miss in missing_return_links:
        issues.append(
            SeoIssue(
                code="hreflang_missing_reciprocity",
                severity="high",
                category="hreflang",
                title="Bruten hreflang-reciprocitet mellan nordiska marknader",
                detail=f"{miss['from']} pekar på {miss['to']} ({miss['hreflang']}), men saknar returlänk tillbaka.",
                url=miss["from"],
                suggestion="Säkerställ ömsesidiga hreflang-länkar mellan NO (nb-NO), SE (sv-SE) och DK (da-DK).",
            ).to_dict()
        )
    for conflict in noindex_conflicts:
        issues.append(
            SeoIssue(
                code="hreflang_noindex_conflict",
                severity="critical",
                category="hreflang",
                title="Hreflang-alternativ är markerat noindex",
                detail=f"{conflict['from']} pekar med hreflang={conflict['hreflang']} på {conflict['to']} som har noindex.",
                url=conflict["to"],
                suggestion="Ta bort noindex på målsidan eller ta bort den från hreflang-klustret.",
            ).to_dict()
        )
    for amb in ambiguous_codes:
        issues.append(
            SeoIssue(
                code="hreflang_invalid_code",
                severity="medium",
                category="hreflang",
                title=f"Felaktig hreflang-språkkod '{amb['code']}'",
                detail=f"Använd ISO 639-1 språkkod '{amb['expected']}' istället för landskoden '{amb['code']}'.",
                url=amb["url"],
                suggestion=f"Byt hreflang=\"{amb['code']}\" till hreflang=\"{amb['expected']}\".",
            ).to_dict()
        )

    return {
        "checked_urls": list(norm_pages.keys()),
        "markets_covered": sorted(markets_covered),
        "reciprocal_pairs_count": len(reciprocal_pairs),
        "missing_self_ref": missing_self_ref,
        "missing_x_default": missing_x_default,
        "missing_return_links": missing_return_links,
        "noindex_conflicts": noindex_conflicts,
        "ambiguous_codes": ambiguous_codes,
        "issues": issues,
    }


__all__ = [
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
]
