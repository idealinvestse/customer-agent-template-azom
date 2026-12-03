"""On-page HTML, metadata, heading, image, and JSON-LD schema SEO analyzers."""

from __future__ import annotations

import html as html_lib
import html.parser
import json
import logging
import re
import sys
from typing import Any
from urllib.parse import urljoin, urlparse

from ecom_ops.seo.models import SeoIssue
from ecom_ops.seo.policy import (
    ALT_TEXT_MAX,
    ALT_TEXT_MIN,
    META_DESC_MAX,
    META_DESC_MIN,
    SEO_TITLE_MAX,
    SEO_TITLE_MIN,
    is_generic_alt,
    is_generic_anchor,
    is_generic_filename,
)

_log = logging.getLogger("ecom_ops.seo.html_audit")


def _resolve_tech(name: str, local_val: Any, orig_val: Any) -> Any:
    """Prefer a monkeypatched attribute on ``ecom_ops.seo.technical`` when it differs from ``orig_val``."""
    facade = sys.modules.get("ecom_ops.seo.technical")
    if facade is not None and hasattr(facade, name):
        facade_val = getattr(facade, name)
        if facade_val is not orig_val:
            return facade_val
    return local_val


class _SeoHtmlParser(html.parser.HTMLParser):
    """Pure-Python parser extracting head metadata, headings, links, images, and JSON-LD."""

    def __init__(self, *, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.page_host = (urlparse(page_url).hostname or "").lower()
        self.html_lang = ""
        self.title_parts: list[str] = []
        self._in_title = False
        self._in_head = False
        self._in_body = False
        self._svg_depth = 0
        self.meta_description = ""
        self.meta_robots = ""
        self.canonical = ""
        self.og: dict[str, str] = {}
        self.twitter: dict[str, str] = {}
        self.hreflang: list[dict[str, str]] = []
        self.headings: list[dict[str, str]] = []
        self._heading_tag: str | None = None
        self._heading_parts: list[str] = []
        self.images: list[dict[str, Any]] = []
        self.internal_links: list[dict[str, Any]] = []
        self.external_links: list[dict[str, Any]] = []
        self._anchor_href: str | None = None
        self._anchor_rel: str = ""
        self._anchor_parts: list[str] = []
        self._anchor_fallback: str = ""
        self._anchor_img_alt: str = ""
        self.json_ld_raw: list[str] = []
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []
        self._skip_text_depth = 0
        self._body_text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        am = {str(k).lower(): (v or "") for k, v in attrs}

        if t == "svg":
            self._svg_depth += 1
            self._skip_text_depth += 1
            return
        if self._svg_depth > 0:
            return

        if t in {"script", "style", "noscript"}:
            self._skip_text_depth += 1
            if t == "script" and am.get("type", "").split(";", 1)[0].strip().lower() == "application/ld+json":
                self._in_json_ld = True
                self._json_ld_parts = []
            return

        if t == "head":
            self._in_head = True
            return
        if t == "body":
            self._in_head = False
            self._in_body = True
            return

        if t == "html" and not self.html_lang:
            self.html_lang = am.get("lang", "").strip()[:24]
        elif t == "title":
            if (self._in_head or not self._in_body) and not self.title_parts:
                self._in_title = True
        elif t == "meta":
            name = am.get("name", "").strip().lower()
            prop = am.get("property", "").strip().lower()
            content = am.get("content", "").strip()
            if name == "description" and not self.meta_description:
                self.meta_description = content
            elif name == "robots" and not self.meta_robots:
                self.meta_robots = content
            elif prop.startswith("og:") and content:
                self.og.setdefault(prop[3:], content)
            elif name.startswith("twitter:") and content:
                self.twitter.setdefault(name[8:], content)
        elif t == "link":
            rels = {r.strip().lower() for r in am.get("rel", "").split() if r.strip()}
            href = am.get("href", "").strip()
            if "canonical" in rels and href and not self.canonical:
                self.canonical = href
            if "alternate" in rels and am.get("hreflang", "").strip() and href:
                self.hreflang.append(
                    {
                        "hreflang": am.get("hreflang", "").strip(),
                        "href": urljoin(self.page_url, href),
                    }
                )
        elif t in {"h1", "h2", "h3"}:
            self._heading_tag = t
            self._heading_parts = []
        elif t == "img":
            raw_src = am.get("src", "").strip()
            lazy_src = am.get("data-src", "").strip() or am.get("data-lazy-src", "").strip()
            if (not raw_src or raw_src.lower().startswith("data:")) and lazy_src:
                src = lazy_src
            else:
                src = raw_src
            alt = am.get("alt", "").strip()
            width = am.get("width", "").strip()
            height = am.get("height", "").strip()
            filename = (
                ""
                if not src or src.lower().startswith("data:")
                else urlparse(src).path.rsplit("/", 1)[-1]
            )
            if self._anchor_href is not None and alt and not self._anchor_img_alt:
                self._anchor_img_alt = alt
            self.images.append(
                {
                    "src": src,
                    "filename": filename,
                    "alt": alt,
                    "width": width,
                    "height": height,
                    "missing_alt": not bool(alt),
                    "generic_alt": bool(alt) and is_generic_alt(alt),
                    "generic_filename": bool(filename) and is_generic_filename(filename),
                    "missing_dimensions": not (width and height),
                }
            )
        elif t == "a":
            href = am.get("href", "").strip()
            if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
                self._anchor_href = href
                self._anchor_rel = am.get("rel", "").strip().lower()
                self._anchor_parts = []
                self._anchor_fallback = am.get("aria-label", "").strip() or am.get("title", "").strip()
                self._anchor_img_alt = ""

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "svg":
            if self._svg_depth > 0:
                self._svg_depth -= 1
                self._skip_text_depth = max(0, self._skip_text_depth - 1)
            return
        if self._svg_depth > 0:
            return

        if t == "head":
            self._in_head = False
            return
        if t == "body":
            self._in_body = False
            return

        if t in {"script", "style", "noscript"}:
            if t == "script" and self._in_json_ld:
                self._in_json_ld = False
                raw = "".join(self._json_ld_parts).strip()
                if raw:
                    self.json_ld_raw.append(raw)
                self._json_ld_parts = []
            self._skip_text_depth = max(0, self._skip_text_depth - 1)
            return

        if t == "title":
            self._in_title = False
        elif t in {"h1", "h2", "h3"} and self._heading_tag == t:
            txt = " ".join(" ".join(self._heading_parts).split()).strip()
            if txt:
                self.headings.append({"tag": t, "text": txt[:200]})
            self._heading_tag = None
            self._heading_parts = []
        elif t == "a" and self._anchor_href is not None:
            href = urljoin(self.page_url, self._anchor_href)
            visible = " ".join(" ".join(self._anchor_parts).split()).strip()
            anchor_text = (visible or self._anchor_fallback or self._anchor_img_alt)[:160]
            host = (urlparse(href).hostname or "").lower()
            entry = {
                "href": href,
                "anchor": anchor_text,
                "rel": self._anchor_rel,
                "generic_anchor": bool(anchor_text) and is_generic_anchor(anchor_text),
            }
            if not host or host == self.page_host or host == f"www.{self.page_host}" or self.page_host == f"www.{host}":
                self.internal_links.append(entry)
            else:
                self.external_links.append(entry)
            self._anchor_href = None
            self._anchor_rel = ""
            self._anchor_parts = []
            self._anchor_fallback = ""
            self._anchor_img_alt = ""

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_parts.append(data)
            return
        if self._svg_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._in_head:
            return
        if self._heading_tag is not None:
            self._heading_parts.append(data)
        if self._anchor_href is not None:
            self._anchor_parts.append(data)
        if self._skip_text_depth == 0:
            self._body_text_parts.append(data)

    @property
    def word_count(self) -> int:
        text = " ".join(html_lib.unescape(" ".join(self._body_text_parts)).split())
        return len(re.findall(r"[A-Za-z0-9ÅÄÖåäöØøÆæ]+", text))


def _flatten_jsonld_items(parsed: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(parsed, list):
        for entry in parsed:
            items.extend(_flatten_jsonld_items(entry))
    elif isinstance(parsed, dict):
        if isinstance(parsed.get("@graph"), list):
            for node in parsed["@graph"]:
                if isinstance(node, dict):
                    items.append(node)
        else:
            items.append(parsed)
    return items


def _validate_jsonld_blocks(
    raw_blocks: list[str],
    *,
    url: str,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Parse and validate JSON-LD blocks for Product, BreadcrumbList, FAQPage, Organization, Article, HowTo."""
    blocks: list[dict[str, Any]] = []
    types_found: list[str] = []
    issues: list[dict[str, Any]] = []

    for idx, raw in enumerate(raw_blocks):
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            issues.append(
                SeoIssue(
                    code="invalid_jsonld",
                    severity="high",
                    category="schema",
                    title="Ogiltig JSON-LD strukturerad data",
                    detail=f"JSON-LD block #{idx + 1} kunde inte parsas: {exc.msg}",
                    url=url,
                    suggestion="Korrigera JSON-syntaxen i <script type=\"application/ld+json\">.",
                    fix_type="schema_jsonld",
                ).to_dict()
            )
            continue

        for node in _flatten_jsonld_items(decoded):
            raw_type = node.get("@type")
            node_types = raw_type if isinstance(raw_type, list) else ([raw_type] if raw_type else [])
            clean_types = [str(t) for t in node_types if t]
            for nt in clean_types:
                if nt not in types_found:
                    types_found.append(nt)
            blocks.append({"types": clean_types, "data": node})

            if "Product" in clean_types:
                missing_req = [k for k in ("name", "image", "offers") if not node.get(k)]
                if missing_req:
                    issues.append(
                        SeoIssue(
                            code="product_schema_incomplete",
                            severity="high",
                            category="schema",
                            title="Ofullständig Product JSON-LD",
                            detail=f"Product-schema saknar fält: {', '.join(missing_req)}.",
                            url=url,
                            suggestion="Lägg till name, image och offers (price, priceCurrency, availability) i Product-schemat.",
                            fix_type="schema_jsonld",
                        ).to_dict()
                    )
                if not node.get("sku"):
                    issues.append(
                        SeoIssue(
                            code="product_schema_missing_sku",
                            severity="medium",
                            category="schema",
                            title="Product JSON-LD saknar SKU",
                            detail="Product-schemat saknar 'sku' vilket försämrar produktmatchning i Google Shopping/Rich Results.",
                            url=url,
                            suggestion="Lägg till produktens SKU i Product JSON-LD.",
                            fix_type="schema_jsonld",
                        ).to_dict()
                    )
                offers = node.get("offers")
                offer_obj = offers[0] if isinstance(offers, list) and offers else offers
                if isinstance(offer_obj, dict):
                    miss_offer = [
                        k for k in ("price", "priceCurrency", "availability") if not offer_obj.get(k)
                    ]
                    if miss_offer:
                        issues.append(
                            SeoIssue(
                                code="product_offer_incomplete",
                                severity="high",
                                category="schema",
                                title="Ofullständig Product Offer i JSON-LD",
                                detail=f"offers saknar: {', '.join(miss_offer)}.",
                                url=url,
                                suggestion="Lägg till price, priceCurrency (NOK/SEK/DKK) och availability i offers.",
                                fix_type="schema_jsonld",
                            ).to_dict()
                        )

            if "BreadcrumbList" in clean_types:
                elements = node.get("itemListElement")
                if not isinstance(elements, list) or not elements:
                    issues.append(
                        SeoIssue(
                            code="breadcrumb_schema_empty",
                            severity="low",
                            category="schema",
                            title="Tom BreadcrumbList JSON-LD",
                            detail="BreadcrumbList saknar itemListElement.",
                            url=url,
                            suggestion="Populera itemListElement med position, name och item.",
                            fix_type="schema_jsonld",
                        ).to_dict()
                    )

            if "FAQPage" in clean_types:
                main_entity = node.get("mainEntity")
                if not isinstance(main_entity, list) or not main_entity:
                    issues.append(
                        SeoIssue(
                            code="faq_schema_empty",
                            severity="medium",
                            category="schema",
                            title="Tom FAQPage JSON-LD",
                            detail="FAQPage saknar frågor i mainEntity.",
                            url=url,
                            suggestion="Lägg till Question/Answer-objekt i FAQPage.mainEntity.",
                            fix_type="schema_jsonld",
                        ).to_dict()
                    )

            if "Organization" in clean_types:
                miss_org = [k for k in ("name", "url") if not node.get(k)]
                if miss_org:
                    issues.append(
                        SeoIssue(
                            code="org_schema_incomplete",
                            severity="low",
                            category="schema",
                            title="Ofullständig Organization JSON-LD",
                            detail=f"Organization saknar: {', '.join(miss_org)}.",
                            url=url,
                            suggestion="Komplettera Organization-schema med name, url och logo.",
                            fix_type="schema_jsonld",
                        ).to_dict()
                    )

            if any(t in clean_types for t in ("Article", "BlogPosting", "NewsArticle")):
                miss_art = [k for k in ("headline", "author", "datePublished") if not node.get(k)]
                if miss_art:
                    issues.append(
                        SeoIssue(
                            code="article_schema_incomplete",
                            severity="low",
                            category="schema",
                            title="Ofullständig Article JSON-LD",
                            detail=f"Article-schema saknar: {', '.join(miss_art)}.",
                            url=url,
                            suggestion="Lägg till headline, author och datePublished i Article JSON-LD.",
                            fix_type="schema_jsonld",
                        ).to_dict()
                    )

            if "HowTo" in clean_types and not node.get("step"):
                issues.append(
                    SeoIssue(
                        code="howto_schema_missing_steps",
                        severity="low",
                        category="schema",
                        title="HowTo JSON-LD saknar steg",
                        detail="HowTo-schema saknar 'step'-lista.",
                        url=url,
                        suggestion="Lägg till HowToStep-element i 'step'.",
                        fix_type="schema_jsonld",
                    ).to_dict()
                )

    return blocks, types_found, issues


def analyze_html_seo(
    html_text: str,
    url: str = "https://mock-shop.example.test/",
    *,
    response_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Analyze rendered HTML for technical/on-page/schema/hreflang/image SEO."""
    parser_cls = _resolve_tech("_SeoHtmlParser", _SeoHtmlParser, _ORIG_SEO_HTML_PARSER)
    parser = parser_cls(page_url=url)
    try:
        parser.feed(str(html_text or ""))
        parser.close()
    except Exception as exc:
        _log.debug("html_seo_parse_incomplete", extra={"url": url, "error": str(exc)[:160]})

    title = " ".join("".join(parser.title_parts).split()).strip()
    meta_desc = " ".join(parser.meta_description.split()).strip()
    hdrs = {str(k).lower(): str(v) for k, v in (response_headers or {}).items()}
    x_robots = hdrs.get("x-robots-tag", "").strip()
    robots_combined = f"{parser.meta_robots} {x_robots}".lower()
    noindex = "noindex" in robots_combined
    nofollow = "nofollow" in robots_combined

    canonical_abs = urljoin(url, parser.canonical) if parser.canonical else ""
    norm_url = url.rstrip("/")
    norm_canon = canonical_abs.rstrip("/")
    canonical_matches = bool(norm_canon and norm_canon == norm_url)

    h1s = [h["text"] for h in parser.headings if h["tag"] == "h1"]
    h2s = [h["text"] for h in parser.headings if h["tag"] == "h2"]
    h3s = [h["text"] for h in parser.headings if h["tag"] == "h3"]

    validate_fn = _resolve_tech(
        "_validate_jsonld_blocks", _validate_jsonld_blocks, _ORIG_VALIDATE_JSONLD_BLOCKS
    )
    schema_blocks, schema_types, schema_issues = validate_fn(parser.json_ld_raw, url=url)

    issues: list[dict[str, Any]] = list(schema_issues)

    # Title checks
    if not title:
        issues.append(
            SeoIssue(
                code="missing_title",
                severity="critical",
                category="technical",
                title="Saknar <title>-tagg",
                detail=f"Sidan {url} saknar en <title>-tagg.",
                url=url,
                suggestion=f"Lägg till en unik SEO-titel på {SEO_TITLE_MIN}–{SEO_TITLE_MAX} tecken med huvudsökordet.",
                fix_type="seo_meta",
            ).to_dict()
        )
    elif len(title) < SEO_TITLE_MIN:
        issues.append(
            SeoIssue(
                code="title_too_short",
                severity="medium",
                category="on_page",
                title="SEO-titel för kort",
                detail=f"Titeln '{title}' är {len(title)} tecken (rekommenderat {SEO_TITLE_MIN}–{SEO_TITLE_MAX}).",
                url=url,
                suggestion="Utöka titeln med huvudsökord och värdeerbjudande (30–60 tecken).",
                fix_type="seo_meta",
            ).to_dict()
        )
    elif len(title) > SEO_TITLE_MAX:
        issues.append(
            SeoIssue(
                code="title_too_long",
                severity="medium",
                category="on_page",
                title="SEO-titel för lång (risk för avklippning i SERP)",
                detail=f"Titeln är {len(title)} tecken (max rekommenderat {SEO_TITLE_MAX}).",
                url=url,
                suggestion="Korta ned titeln till 50–60 tecken med huvudsökordet tidigt.",
                fix_type="seo_meta",
            ).to_dict()
        )

    # Meta description checks
    if not meta_desc:
        issues.append(
            SeoIssue(
                code="missing_meta_description",
                severity="high",
                category="on_page",
                title="Saknar meta description",
                detail=f"Sidan {url} saknar meta description.",
                url=url,
                suggestion=f"Skriv en säljande meta description på {META_DESC_MIN}–{META_DESC_MAX} tecken med CTA.",
                fix_type="seo_meta",
            ).to_dict()
        )
    elif len(meta_desc) < META_DESC_MIN or len(meta_desc) > META_DESC_MAX:
        issues.append(
            SeoIssue(
                code="meta_description_length",
                severity="low",
                category="on_page",
                title="Meta description utanför optimalt spann",
                detail=f"Meta description är {len(meta_desc)} tecken (optimalt {META_DESC_MIN}–{META_DESC_MAX}).",
                url=url,
                suggestion=f"Justera längden till {META_DESC_MIN}–{META_DESC_MAX} tecken.",
                fix_type="seo_meta",
            ).to_dict()
        )

    # Robots / Canonical
    if noindex:
        issues.append(
            SeoIssue(
                code="page_noindex",
                severity="critical",
                category="technical",
                title="Sidan är markerad noindex",
                detail=f"Robots-direktiv ({parser.meta_robots or x_robots}) hindrar indexering på {url}.",
                url=url,
                suggestion="Ta bort noindex om sidan ska ranka organiskt.",
                fix_type="seo_meta",
            ).to_dict()
        )
    if not canonical_abs:
        issues.append(
            SeoIssue(
                code="missing_canonical",
                severity="high",
                category="technical",
                title="Saknar canonical-tagg",
                detail=f"Sidan {url} saknar <link rel=\"canonical\">.",
                url=url,
                suggestion="Lägg till en självrefererande canonical-URL.",
                fix_type="seo_meta",
            ).to_dict()
        )
    elif not canonical_matches:
        issues.append(
            SeoIssue(
                code="canonical_mismatch",
                severity="medium",
                category="technical",
                title="Canonical pekar på annan URL",
                detail=f"Canonical '{canonical_abs}' skiljer sig från sidans URL '{url}'.",
                url=url,
                suggestion="Verifiera att canonical avsiktligt pekar på en primär version.",
                fix_type="seo_meta",
            ).to_dict()
        )

    # Headings
    if len(h1s) == 0:
        issues.append(
            SeoIssue(
                code="missing_h1",
                severity="high",
                category="on_page",
                title="Saknar H1-rubrik",
                detail=f"Ingen H1 hittades på {url}.",
                url=url,
                suggestion="Lägg till exakt en tydlig H1 som matchar sidans huvudsökord.",
                fix_type="page_seo",
            ).to_dict()
        )
    elif len(h1s) > 1:
        issues.append(
            SeoIssue(
                code="multiple_h1",
                severity="medium",
                category="on_page",
                title="Flera H1-rubriker på samma sida",
                detail=f"{len(h1s)} st H1-rubriker hittades på {url}.",
                url=url,
                suggestion="Behåll en primär H1 och konvertera övriga till H2/H3.",
                fix_type="page_seo",
            ).to_dict()
        )

    # Open Graph
    missing_og = [k for k in ("title", "description", "image") if k not in parser.og]
    if missing_og:
        issues.append(
            SeoIssue(
                code="missing_open_graph",
                severity="low",
                category="technical",
                title="Ofullständiga Open Graph-taggar",
                detail=f"Saknar og:{', og:'.join(missing_og)} på {url}.",
                url=url,
                suggestion="Konfigurera OG-titel, beskrivning och bild i SEO-pluginet.",
                fix_type="seo_meta",
            ).to_dict()
        )

    # JSON-LD presence
    if not schema_blocks:
        issues.append(
            SeoIssue(
                code="missing_jsonld",
                severity="medium",
                category="schema",
                title="Saknar strukturerad data (JSON-LD)",
                detail=f"Inga <script type=\"application/ld+json\">-block hittades på {url}.",
                url=url,
                suggestion="Lägg till Organization/BreadcrumbList (samt Product/FAQPage på produktsidor).",
                fix_type="schema_jsonld",
            ).to_dict()
        )

    # Images
    missing_alt = [img for img in parser.images if img["missing_alt"]]
    generic_alt = [img for img in parser.images if img["generic_alt"]]
    missing_dims = [img for img in parser.images if img["missing_dimensions"]]
    bad_alt_len = [
        img
        for img in parser.images
        if img["alt"] and (len(img["alt"]) < ALT_TEXT_MIN or len(img["alt"]) > ALT_TEXT_MAX)
    ]
    if missing_alt:
        issues.append(
            SeoIssue(
                code="html_images_missing_alt",
                severity="high",
                category="media",
                title=f"{len(missing_alt)} bild(er) saknar alt-text",
                detail=f"Exempel: {missing_alt[0].get('filename') or missing_alt[0].get('src')}",
                url=url,
                suggestion="Lägg till beskrivande alt-texter (5–125 tecken) med produkt-/modellnamn.",
                fix_type="media_alt",
            ).to_dict()
        )
    if generic_alt:
        issues.append(
            SeoIssue(
                code="html_images_generic_alt",
                severity="medium",
                category="media",
                title=f"{len(generic_alt)} bild(er) har generisk alt-text",
                detail=f"Exempel: '{generic_alt[0]['alt']}'",
                url=url,
                suggestion="Byt ut generiska alt-texter mot beskrivande texter.",
                fix_type="media_alt",
            ).to_dict()
        )
    if missing_dims:
        issues.append(
            SeoIssue(
                code="html_images_missing_dimensions",
                severity="low",
                category="media",
                title=f"{len(missing_dims)} bild(er) saknar width/height (CLS-risk)",
                detail="Bilder utan explicita width/height-attribut kan orsaka layoutskiften (CLS).",
                url=url,
                suggestion="Säkerställ att <img>-taggar renderar explicita width- och height-attribut.",
            ).to_dict()
        )
    if bad_alt_len:
        issues.append(
            SeoIssue(
                code="html_images_alt_length",
                severity="low",
                category="media",
                title=f"{len(bad_alt_len)} bild(er) har alt-text utanför {ALT_TEXT_MIN}–{ALT_TEXT_MAX} tecken",
                detail=f"Exempel: '{bad_alt_len[0]['alt'][:60]}'",
                url=url,
                suggestion=f"Håll alt-texter mellan {ALT_TEXT_MIN} och {ALT_TEXT_MAX} tecken.",
                fix_type="media_alt",
            ).to_dict()
        )

    return {
        "url": url,
        "html_lang": parser.html_lang,
        "title": title,
        "title_length": len(title),
        "meta_description": meta_desc,
        "meta_description_length": len(meta_desc),
        "meta_robots": parser.meta_robots,
        "x_robots_tag": x_robots,
        "noindex": noindex,
        "nofollow": nofollow,
        "canonical": canonical_abs,
        "canonical_matches_url": canonical_matches,
        "og": parser.og,
        "twitter": parser.twitter,
        "hreflang": parser.hreflang,
        "headings": {
            "h1": h1s,
            "h2": h2s,
            "h3": h3s,
            "h1_count": len(h1s),
            "outline": parser.headings[:30],
        },
        "word_count": parser.word_count,
        "images_summary": {
            "total": len(parser.images),
            "missing_alt": len(missing_alt),
            "generic_alt": len(generic_alt),
            "missing_dimensions": len(missing_dims),
        },
        "images": parser.images[:50],
        "internal_links_count": len(parser.internal_links),
        "external_links_count": len(parser.external_links),
        "internal_links": parser.internal_links[:100],
        "json_ld_types": schema_types,
        "json_ld_count": len(schema_blocks),
        "issues": issues,
    }


def _extract_jsonld_currencies(html_text: str) -> list[str]:
    found: list[str] = []
    parser_cls = _resolve_tech("_SeoHtmlParser", _SeoHtmlParser, _ORIG_SEO_HTML_PARSER)
    parser = parser_cls(page_url="https://example.test/")
    try:
        parser.feed(str(html_text or ""))
        parser.close()
    except Exception:
        return found
    flatten_fn = _resolve_tech(
        "_flatten_jsonld_items", _flatten_jsonld_items, _ORIG_FLATTEN_JSONLD_ITEMS
    )
    for raw in parser.json_ld_raw:
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for node in flatten_fn(decoded):
            offers = node.get("offers")
            offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
            for offer in offer_list:
                if isinstance(offer, dict):
                    cur = str(offer.get("priceCurrency") or "").strip().upper()
                    if cur and cur not in found:
                        found.append(cur)
    return found


_ORIG_SEO_HTML_PARSER = _SeoHtmlParser
_ORIG_FLATTEN_JSONLD_ITEMS = _flatten_jsonld_items
_ORIG_VALIDATE_JSONLD_BLOCKS = _validate_jsonld_blocks

__all__ = [
    "_SeoHtmlParser",
    "_extract_jsonld_currencies",
    "_flatten_jsonld_items",
    "_validate_jsonld_blocks",
    "analyze_html_seo",
]
