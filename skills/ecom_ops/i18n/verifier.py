"""StagingLocalizationVerifier: closed-loop staging verification and SiteReadinessReport."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ecom_ops.i18n.config import GlossaryPack, MarketPack, load_glossary, load_market_pack
from ecom_ops.i18n.extractors import parse_po_file
from ecom_ops.i18n.validators import validate_translation

_log = logging.getLogger("ecom_ops.i18n.verifier")

_HTML_LANG_RE = re.compile(r"<html\b[^>]*\blang\s*=\s*[\"']([^\"']+)[\"']", re.I)
_PRICE_CURRENCY_RE = re.compile(r'"priceCurrency"\s*:\s*"([A-Z]{3})"', re.I)
_PHP_FATAL_RE = re.compile(
    r"(?:Fatal error:|Parse error:|Uncaught (?:Error|Exception)|There has been a critical error on this website)",
    re.I,
)
_UNRENDERED_SHORTCODE_RE = re.compile(
    r"\[(?:vc_row|vc_column|elementor-template|contact-form-7|wpforms|et_pb_section|av_section)\b",
    re.I,
)
_STRIP_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>[\s\S]*?</(?:script|style)>", re.I)
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


def _rendered_text(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("raw") or val.get("rendered") or "")
    return str(val or "")


def _bucket_error(code: str) -> str:
    c = str(code or "").lower()
    if c.startswith("bokmal_postposed"):
        return "bokmal_postposed_possessive"
    if c.startswith("bokmal_"):
        return "bokmal_leak"
    if c.startswith("swedish_"):
        return "swedish_taint"
    if c.startswith("false_friend"):
        return "false_friend"
    if c.startswith("market_"):
        return "market_leak"
    if c.startswith("unresolved_market"):
        return "unresolved_placeholder"
    if c.startswith("unresolved_source_link"):
        return "unresolved_link"
    if c.startswith(("wrong_html_lang", "wrong_price_currency")):
        return "html_or_locale"
    if c.startswith(("php_fatal", "unrendered_shortcode", "http_error")):
        return "runtime_or_render"
    if c.startswith("empty_"):
        return "missing_translation"
    return "other"


@dataclass
class SiteReadinessReport:
    """Deterministic readiness & leak report for a localized staging mirror."""

    site_id: str
    readiness_score: float
    coverage_pct: float
    converged: bool
    target_readiness_score: float = 95.0
    total_checked: int = 0
    clean_count: int = 0
    defect_count: int = 0
    verification_complete: bool = True
    incomplete_surfaces: list[str] = field(default_factory=list)
    surface_coverage: dict[str, dict[str, Any]] = field(default_factory=dict)
    defect_breakdown: dict[str, int] = field(default_factory=dict)
    defects: list[dict[str, Any]] = field(default_factory=list)
    next_wave_items: list[dict[str, Any]] = field(default_factory=list)
    rendered_html_checks: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "site_id": self.site_id,
            "readiness_score": round(self.readiness_score, 2),
            "coverage_pct": round(self.coverage_pct, 2),
            "converged": self.converged,
            "target_readiness_score": self.target_readiness_score,
            "total_checked": self.total_checked,
            "clean_count": self.clean_count,
            "defect_count": self.defect_count,
            "verification_complete": self.verification_complete,
            "incomplete_surfaces": list(self.incomplete_surfaces),
            "surface_coverage": dict(self.surface_coverage),
            "defect_breakdown": dict(self.defect_breakdown),
            "defects": list(self.defects),
            "next_wave_items": list(self.next_wave_items),
            "rendered_html_checks": list(self.rendered_html_checks),
        }


class StagingLocalizationVerifier:
    """Closed-loop staging verifier scanning APIs, Bridge state, and rendered HTML for leaks."""

    def __init__(
        self,
        *,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        glossary: GlossaryPack | None = None,
        market_pack: MarketPack | None = None,
        source_host: str = "azom.no",
    ) -> None:
        self.woo = woo_client
        self.wp = wp_client
        self.bridge = bridge_client
        self.glossary = glossary or load_glossary()
        self.market_pack = market_pack or load_market_pack("dk")
        self.source_host = str(source_host or "azom.no").strip().lower()

    def _scan_text(
        self,
        text: str,
        *,
        content_kind: str = "ui_string",
        allow_unresolved_placeholders: bool = False,
    ) -> list[str]:
        val = validate_translation(
            text,
            text,
            content_kind=content_kind,
            glossary=self.glossary,
            market_pack=self.market_pack,
            allow_unresolved_placeholders=allow_unresolved_placeholders,
            check_spec_invariance=False,
        )
        errors = list(val.hard_errors)
        if self.source_host and self.source_host in text.lower():
            tag = f"unresolved_source_link:{self.source_host}"
            if tag not in errors:
                errors.append(tag)
        return errors

    def verify_site(
        self,
        target_site_id: str,
        *,
        rendered_pages: dict[str, dict[str, Any] | str] | None = None,
        unresolved_links: Sequence[str] = (),
        target_readiness_score: float = 95.0,
        job_items: Sequence[dict[str, Any]] | None = None,
        scan_live_surfaces: bool = True,
    ) -> SiteReadinessReport:
        """Scan staging surfaces and rendered HTML, returning a SiteReadinessReport + next_wave_items."""
        surface_stats: dict[str, dict[str, int]] = {}
        defect_breakdown: dict[str, int] = {}
        defects: list[dict[str, Any]] = []
        next_wave_map: dict[tuple[str, str, str], list[str]] = {}
        rendered_results: list[dict[str, Any]] = []
        total_checked = 0
        clean_count = 0
        incomplete_surfaces: list[str] = []

        def _mark_incomplete(surface: str) -> None:
            if surface not in incomplete_surfaces:
                incomplete_surfaces.append(surface)

        def _fetch_all_pages(fetch_page: Any, *, per_page: int = 100, max_pages: int = 50) -> list[Any]:
            """Fetch every page; a failure or page cap marks the surface incomplete."""
            rows: list[Any] = []
            page = 1
            while page <= max_pages:
                try:
                    batch = fetch_page(page=page, per_page=per_page)
                except Exception as exc:
                    _log.debug("verify_pagination_failed err=%s", type(exc).__name__)
                    raise
                batch = list(batch or [])
                rows.extend(batch)
                if len(batch) < per_page:
                    return rows
                page += 1
            raise TimeoutError("pagination_page_cap_reached")

        def _record_check(
            *,
            surface: str,
            entity_type: str,
            entity_id: str,
            field_path: str,
            errors: Sequence[str],
            snippet: str = "",
        ) -> None:
            nonlocal total_checked, clean_count
            total_checked += 1
            st = surface_stats.setdefault(surface, {"checked": 0, "clean": 0, "defects": 0})
            st["checked"] += 1
            clean_errs = [str(e) for e in errors if str(e or "").strip()]
            if not clean_errs:
                clean_count += 1
                st["clean"] += 1
                return
            st["defects"] += 1
            for code in clean_errs:
                b = _bucket_error(code)
                defect_breakdown[b] = defect_breakdown.get(b, 0) + 1
            defects.append(
                {
                    "surface": surface,
                    "entity_type": entity_type,
                    "entity_id": str(entity_id),
                    "field_path": field_path,
                    "errors": clean_errs,
                    "snippet": " ".join(str(snippet or "").split())[:160],
                }
            )
            key = (entity_type, str(entity_id), field_path)
            existing = next_wave_map.setdefault(key, [])
            for code in clean_errs:
                if code not in existing:
                    existing.append(code)

        # 1. Scan translated job_items directly when supplied (works in dry-run & post-apply)
        if job_items is not None:
            for it in job_items:
                st = str(it.get("status") or "")
                if st in {"skipped_locked"}:
                    continue
                etype = str(it.get("entity_type") or "")
                eid = str(it.get("source_entity_id") or "")
                fp = str(it.get("field_path") or "")
                if fp == "pricing" or etype in {"elementor_link", "site_string_link"}:
                    continue
                txt = str(it.get("translated_text") or "")
                ckind = "ui_string"
                if etype == "gettext_po":
                    ckind = "gettext_po"
                elif etype == "legal_page":
                    ckind = "legal_page"
                errs: list[str] = []
                if st in {"failed", "rejected"}:
                    errs.append(f"item_status:{st}")
                if not txt.strip():
                    errs.append("empty_translation")
                else:
                    errs.extend(
                        self._scan_text(
                            txt,
                            content_kind=ckind,
                            allow_unresolved_placeholders=(etype == "legal_page"),
                        )
                    )
                _record_check(
                    surface=f"job:{etype}",
                    entity_type=etype,
                    entity_id=eid,
                    field_path=fp,
                    errors=errs,
                    snippet=txt,
                )

        # 2. Live/mock staging surface re-reads
        if scan_live_surfaces:
            # 2a. Woo products & categories
            if self.woo is not None:
                try:
                    for prod in _fetch_all_pages(lambda *, page, per_page: self.woo.list_products(per_page=per_page, page=page)):
                        pid = str(prod.get("id") or "")
                        for fld in ("name", "short_description", "description"):
                            val = str(prod.get(fld) or "").strip()
                            if not val:
                                continue
                            _record_check(
                                surface="woo_products",
                                entity_type="product",
                                entity_id=pid,
                                field_path=fld,
                                errors=self._scan_text(val, content_kind="product_desc" if fld != "name" else "product_title"),
                                snippet=val,
                            )
                except Exception as exc:
                    _log.debug("verify_woo_products_failed err=%s", type(exc).__name__)
                    _mark_incomplete("woo_products")
                if hasattr(self.woo, "list_product_categories"):
                    try:
                        for cat in _fetch_all_pages(lambda *, page, per_page: self.woo.list_product_categories(per_page=per_page, page=page)):
                            cid = str(cat.get("id") or "")
                            for fld in ("name", "description"):
                                val = str(cat.get(fld) or "").strip()
                                if not val:
                                    continue
                                _record_check(
                                    surface="woo_categories",
                                    entity_type="category",
                                    entity_id=cid,
                                    field_path=fld,
                                    errors=self._scan_text(val, content_kind="category_name"),
                                    snippet=val,
                                )
                    except Exception as exc:
                        _log.debug("verify_woo_categories_failed err=%s", type(exc).__name__)
                        _mark_incomplete("woo_categories")

            # 2b. WP pages & posts
            if self.wp is not None:
                for etype, method in (("page", "list_pages"), ("post", "list_posts")):
                    if not hasattr(self.wp, method):
                        continue
                    try:
                        for doc in _fetch_all_pages(lambda *, page, per_page, _m=method: getattr(self.wp, _m)(per_page=per_page, page=page)):
                            raw = doc.raw if hasattr(doc, "raw") and isinstance(doc.raw, dict) else {}
                            did = str(raw.get("id") or getattr(doc, "id", "") or "")
                            title = str(getattr(doc, "title", "") or _rendered_text(raw.get("title"))).strip()
                            content = _rendered_text(raw.get("content")).strip()
                            if title:
                                _record_check(
                                    surface=f"wp_{etype}s",
                                    entity_type=etype,
                                    entity_id=did,
                                    field_path="title",
                                    errors=self._scan_text(title, content_kind="page_title"),
                                    snippet=title,
                                )
                            if content:
                                _record_check(
                                    surface=f"wp_{etype}s",
                                    entity_type=etype,
                                    entity_id=did,
                                    field_path="content",
                                    errors=self._scan_text(
                                        content,
                                        content_kind="page_html",
                                        allow_unresolved_placeholders=("{{AZOM_DK_" in content),
                                    ),
                                    snippet=content,
                                )
                    except Exception as exc:
                        _log.debug("verify_wp_%ss_failed err=%s", etype, type(exc).__name__)
                        _mark_incomplete(f"wp_{etype}s")

            # 2c. Bridge Elementor, site-strings, catalogs, SEO entities, media alt
            if self.bridge is not None:
                if hasattr(self.bridge, "i18n_elementor_list") and hasattr(self.bridge, "i18n_elementor_get"):
                    try:
                        el_posts: list[Any] = []
                        _el_page = 1
                        while _el_page <= 50:
                            el_list = self.bridge.i18n_elementor_list(
                                post_types=["page", "post", "product", "elementor_library"],
                                limit=100,
                                page=_el_page,
                            )
                            _batch = list((el_list or {}).get("posts") or [])
                            el_posts.extend(_batch)
                            if len(_batch) < 100:
                                break
                            _el_page += 1
                        else:
                            raise TimeoutError("pagination_page_cap_reached")
                        for pm in el_posts:
                            pid = int(pm.get("post_id") or 0)
                            if pid <= 0:
                                continue
                            el = self.bridge.i18n_elementor_get(post_id=pid)
                            for ent in list((el or {}).get("entries") or []):
                                fld = str(ent.get("field") or "")
                                val = str(ent.get("value") or "").strip()
                                nid = str(ent.get("node_id") or "")
                                rid = str(ent.get("repeater_id") or "")
                                if not val:
                                    continue
                                fp = f"elementor:{nid}:{rid}:{fld}" if rid else f"elementor:{nid}:{fld}"
                                if ent.get("kind") == "url" or fld == "link.url":
                                    errs = (
                                        [f"unresolved_source_link:{val}"]
                                        if self.source_host in val.lower()
                                        else []
                                    )
                                else:
                                    errs = self._scan_text(
                                        val,
                                        content_kind="elementor_html" if ent.get("kind") == "html" else "ui_string",
                                    )
                                _record_check(
                                    surface="elementor",
                                    entity_type="elementor",
                                    entity_id=str(pid),
                                    field_path=fp,
                                    errors=errs,
                                    snippet=val,
                                )
                    except Exception as exc:
                        _log.debug("verify_elementor_failed err=%s", type(exc).__name__)
                        _mark_incomplete("elementor")

                if hasattr(self.bridge, "i18n_site_strings_get"):
                    try:
                        ss = self.bridge.i18n_site_strings_get(scope="all")
                        for idx, item in enumerate(list((ss or {}).get("items") or [])):
                            sc = str(item.get("scope") or "")
                            if sc == "menus":
                                mid = str(item.get("id") or idx)
                                for mf in ("title", "attr_title", "content"):
                                    val = str(item.get(mf) or "").strip()
                                    if val:
                                        _record_check(
                                            surface="site_strings",
                                            entity_type="navigation",
                                            entity_id=f"menu:{mid}",
                                            field_path=f"{sc}:{mid}:{mf}",
                                            errors=self._scan_text(val, content_kind="menu"),
                                            snippet=val,
                                        )
                            elif sc == "fse_templates":
                                fid = str(item.get("id") or idx)
                                for ff in ("title", "content"):
                                    val = str(item.get(ff) or "").strip()
                                    if val:
                                        _record_check(
                                            surface="site_strings",
                                            entity_type="footer",
                                            entity_id=f"fse:{fid}",
                                            field_path=f"{sc}:{fid}:{ff}",
                                            errors=self._scan_text(val, content_kind="page_html"),
                                            snippet=val,
                                        )
                            else:
                                val = str(item.get("value") or "").strip()
                                if not val:
                                    continue
                                opt = str(item.get("option") or item.get("key") or idx)
                                fld = str(item.get("field") or "value")
                                et = "woo_email" if sc == "woo_emails" else ("seo_template" if sc == "seo_globals" else "site_string")
                                _record_check(
                                    surface="site_strings",
                                    entity_type=et,
                                    entity_id=f"{sc}:{opt}",
                                    field_path=f"{sc}:{opt}:{fld}",
                                    errors=self._scan_text(val, content_kind="ui_string"),
                                    snippet=val,
                                )
                    except Exception as exc:
                        _log.debug("verify_site_strings_failed err=%s", type(exc).__name__)
                        _mark_incomplete("site_strings")

                if hasattr(self.bridge, "i18n_catalog_get"):
                    try:
                        packs = self.bridge.i18n_packs_list() if hasattr(self.bridge, "i18n_packs_list") else {}
                        files = list((packs or {}).get("files") or [])
                        probes: list[tuple[str, str, str]] = []
                        for f in files:
                            fp = str(f.get("path") or "").replace("\\", "/")
                            m = re.match(
                                r"^(?:(loco/plugins|loco/themes|loco_plugin|loco_theme|wp_plugin|wp_theme|plugins|themes|plugin|theme)/)?([a-z0-9_-]+)-([a-z]{2,3}_[A-Z]{2})\.po$",
                                fp,
                                re.I,
                            )
                            if m:
                                sc = {
                                    "loco/plugins": "loco_plugin",
                                    "loco_plugin": "loco_plugin",
                                    "loco/themes": "loco_theme",
                                    "loco_theme": "loco_theme",
                                    "plugins": "wp_plugin",
                                    "wp_plugin": "wp_plugin",
                                    "themes": "wp_theme",
                                    "wp_theme": "wp_theme",
                                    "plugin": "plugin",
                                    "theme": "theme",
                                }.get((m.group(1) or "").lower(), "loco_theme")
                                probes.append((sc, m.group(2), m.group(3)))
                        if not probes:
                            probes.append(("loco_theme", "twentytwentyfive", "da_DK"))
                        for sc, dom, loc in probes:
                            cat = self.bridge.i18n_catalog_get(scope=sc, domain=dom, locale=loc, fmt="po")
                            if not isinstance(cat, dict) or not cat.get("ok"):
                                continue
                            po_text = str(cat.get("raw_po") or cat.get("po_content") or cat.get("po") or "")
                            entries = parse_po_file(po_text)
                            po_errs: list[str] = []
                            for e in entries:
                                if e.msgid == "" and e.msgctxt is None:
                                    continue
                                check_str = e.msgstr or " ".join(e.msgstr_plural.values())
                                if check_str.strip():
                                    po_errs.extend(self._scan_text(check_str, content_kind="ui_string"))
                            _record_check(
                                surface="gettext_catalogs",
                                entity_type="gettext_po",
                                entity_id=f"{sc}:{dom}",
                                field_path=f"po:{sc}:{dom}:{loc}",
                                errors=list(dict.fromkeys(po_errs)),
                                snippet=po_text[:120],
                            )
                    except Exception as exc:
                        _log.debug("verify_catalogs_failed err=%s", type(exc).__name__)
                        _mark_incomplete("gettext_catalogs")

                if hasattr(self.bridge, "seo_entities"):
                    try:
                        seo_ents: list[Any] = []
                        _seo_page = 1
                        while _seo_page <= 50:
                            res = self.bridge.seo_entities(object_type="all", limit=100, page=_seo_page)
                            _batch = list((res or {}).get("entities") or [])
                            seo_ents.extend(_batch)
                            if len(_batch) < 100:
                                break
                            _seo_page += 1
                        else:
                            raise TimeoutError("pagination_page_cap_reached")
                        for ent in seo_ents:
                            otype = str(ent.get("object_type") or "product")
                            oid = str(ent.get("object_id") or "")
                            for fld, ckind in (("meta_title", "seo_title"), ("meta_description", "seo_meta_desc")):
                                val = str(ent.get(fld) or "").strip()
                                if not val:
                                    continue
                                _record_check(
                                    surface="seo_meta",
                                    entity_type="seo_meta",
                                    entity_id=f"{otype}:{oid}",
                                    field_path=f"{otype}:{oid}:{fld}",
                                    errors=self._scan_text(val, content_kind=ckind),
                                    snippet=val,
                                )
                    except Exception as exc:
                        _log.debug("verify_seo_entities_failed err=%s", type(exc).__name__)
                        _mark_incomplete("seo_meta")

                if hasattr(self.bridge, "seo_media_inventory"):
                    try:
                        _media_batches: list[Any] = []
                        _med_page = 1
                        while _med_page <= 50:
                            mres = self.bridge.seo_media_inventory(limit=100, page=_med_page)
                            _mb = (
                                (mres or {}).get("media")
                                if isinstance(mres, dict) and "media" in mres
                                else (mres or {}).get("items")
                            )
                            _media_batches.extend(list(_mb or []))
                            if len(list(_mb or [])) < 100:
                                break
                            _med_page += 1
                        else:
                            raise TimeoutError("pagination_page_cap_reached")
                        mres = {"media": _media_batches}
                        raw_media = (
                            (mres or {}).get("media")
                            if isinstance(mres, dict) and "media" in mres
                            else (mres or {}).get("items")
                        )
                        for rec in list(raw_media or []):
                            mid = str(rec.get("media_id") or "")
                            alt = str(rec.get("alt_text") or "").strip()
                            if not alt:
                                continue
                            _record_check(
                                surface="media_alt",
                                entity_type="media_alt",
                                entity_id=mid,
                                field_path="alt_text",
                                errors=self._scan_text(alt, content_kind="media_alt"),
                                snippet=alt,
                            )
                    except Exception as exc:
                        _log.debug("verify_seo_media_failed err=%s", type(exc).__name__)
                        _mark_incomplete("media_alt")

        # 3. Unresolved internal links reported by applier
        for link in unresolved_links:
            _record_check(
                surface="internal_links",
                entity_type="link",
                entity_id=link[:80],
                field_path="href",
                errors=[f"unresolved_source_link:{link}"],
                snippet=link,
            )

        # 4. Rendered HTML canary checks (status, lang, priceCurrency, PHP fatal, shortcodes, leaks)
        for path, raw_snap in (rendered_pages or {}).items():
            if isinstance(raw_snap, dict):
                status_code = int(raw_snap.get("status_code") or 200)
                html = str(raw_snap.get("html") or "")
            else:
                status_code = 200
                html = str(raw_snap or "")
            page_errs: list[str] = []
            if status_code >= 400:
                page_errs.append(f"http_error:{status_code}")
            if _PHP_FATAL_RE.search(html):
                page_errs.append("php_fatal_detected")
            if _UNRENDERED_SHORTCODE_RE.search(html):
                page_errs.append("unrendered_shortcode_detected")
            lang_m = _HTML_LANG_RE.search(html)
            if lang_m:
                lang_val = lang_m.group(1).strip().lower()
                if not lang_val.startswith("da"):
                    page_errs.append(f"wrong_html_lang:{lang_val}")
            for cur_m in _PRICE_CURRENCY_RE.finditer(html):
                cur = cur_m.group(1).upper()
                if cur != "DKK":
                    page_errs.append(f"wrong_price_currency:{cur}")
            for href_m in _HREF_RE.finditer(html):
                href = href_m.group(1).strip()
                if self.source_host and self.source_host in href.lower():
                    page_errs.append(f"unresolved_source_link:{href}")
            visible = re.sub(r"<[^>]+>", " ", _STRIP_SCRIPT_STYLE_RE.sub(" ", html))
            if visible.strip():
                page_errs.extend(self._scan_text(visible, content_kind="page_html"))
            dedup_page_errs = list(dict.fromkeys(page_errs))
            rendered_results.append(
                {
                    "path": path,
                    "status_code": status_code,
                    "ok": len(dedup_page_errs) == 0,
                    "errors": dedup_page_errs,
                }
            )
            _record_check(
                surface="rendered_html",
                entity_type="rendered_page",
                entity_id=path,
                field_path="html",
                errors=dedup_page_errs,
                snippet=visible[:160],
            )

        # Build surface coverage percentages
        surface_coverage: dict[str, dict[str, Any]] = {}
        for surf, st in sorted(surface_stats.items()):
            chk = st["checked"]
            surface_coverage[surf] = {
                "checked": chk,
                "clean": st["clean"],
                "defects": st["defects"],
                "coverage_pct": round(100.0 * st["clean"] / max(1, chk), 2),
            }

        defect_count = len(defects)
        verification_complete = not incomplete_surfaces
        coverage_pct = round(100.0 * clean_count / max(1, total_checked), 2) if total_checked else 0.0
        # Weighted readiness score: base coverage minus penalty per severe defect
        penalty = (
            defect_breakdown.get("runtime_or_render", 0) * 15.0
            + defect_breakdown.get("market_leak", 0) * 8.0
            + defect_breakdown.get("unresolved_link", 0) * 5.0
            + defect_breakdown.get("bokmal_leak", 0) * 3.0
            + defect_breakdown.get("bokmal_postposed_possessive", 0) * 3.0
            + defect_breakdown.get("swedish_taint", 0) * 3.0
            + defect_breakdown.get("false_friend", 0) * 2.0
            + defect_breakdown.get("html_or_locale", 0) * 6.0
        )
        readiness_score = round(max(0.0, min(100.0, coverage_pct - min(50.0, penalty))), 2)
        if total_checked == 0:
            readiness_score = 0.0
        converged = bool(
            defect_count == 0
            and total_checked > 0
            and verification_complete
            and readiness_score >= float(target_readiness_score)
        )

        next_wave_items = [
            {
                "entity_type": etype,
                "source_entity_id": eid,
                "field_path": fp,
                "diagnostics": errs,
            }
            for (etype, eid, fp), errs in sorted(next_wave_map.items())
        ]

        return SiteReadinessReport(
            site_id=target_site_id,
            readiness_score=readiness_score,
            coverage_pct=coverage_pct,
            converged=converged,
            target_readiness_score=float(target_readiness_score),
            total_checked=total_checked,
            clean_count=clean_count,
            defect_count=defect_count,
            surface_coverage=surface_coverage,
            defect_breakdown=defect_breakdown,
            defects=defects,
            next_wave_items=next_wave_items,
            rendered_html_checks=rendered_results,
            verification_complete=verification_complete,
            incomplete_surfaces=list(incomplete_surfaces),
        )
