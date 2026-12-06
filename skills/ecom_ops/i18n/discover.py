"""SiteDiscoveryEngine: automated full-surface discovery across Woo, WP, Bridge, and Media."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ecom_ops.i18n.asset_scanner import scan_media_records
from ecom_ops.i18n.service import classify_legal_template
from ecom_ops.i18n.store import canonical_sha256
from ecom_ops.seo.market_map import VALID_ENTITY_TYPES, MarketSyncMap

_log = logging.getLogger("ecom_ops.i18n.discover")

_NORWEGIAN_PHP_HINTS: tuple[str, ...] = (
    "Handlekurv",
    "Kjøp nå",
    "Fri frakt",
    "Rask levering",
    "virkedager",
    "angrerett",
    "reklamasjonsrett",
    "årsmodell",
)

_SITE_STRING_MANDATORY_ENTITY_MAP: dict[str, str] = {
    "menus": "navigation",
    "fse_templates": "footer",
    "woo_emails": "woo_email",
    "seo_globals": "seo_template",
    "woo_store_strings": "site_string",
    "widgets": "site_string",
    "theme_mods": "site_string",
}

_PO_FILE_RE = re.compile(
    r"^(?:(?P<dir>loco/plugins|loco/themes|loco_plugin|loco_theme|wp_plugin|wp_theme|plugins|themes|plugin|theme)/)?"
    r"(?P<domain>[a-z0-9][a-z0-9_-]*)-(?P<locale>[a-z]{2,3}_[A-Z]{2})\.po$",
    re.I,
)
_THEME_BUNDLED_PO_RE = re.compile(
    r"^theme/(?P<slug>[a-z0-9][a-z0-9_-]*)/languages/(?P<locale>[a-z]{2,3}_[A-Z]{2})\.po$",
    re.I,
)
_DA_FILE_DOMAIN_RE = re.compile(
    r"^(?:(?:loco/plugins|loco/themes|wp_plugin|wp_theme|plugins|themes|plugin|theme)/)?"
    r"(?P<domain>[a-z0-9][a-z0-9_-]*)-da_DK\.(?:po|mo|l10n\.php)$",
    re.I,
)
_SKIP_THIRD_PARTY_PLUGIN_DOMAINS = frozenset(
    {
        "akismet",
        "advanced-custom-fields",
        "all-in-one-seo-pack",
        "captcha-code-authentication",
        "cookie-law-info",
        "elementor",
        "updraftplus",
        "wordfence",
        "wp-mail-smtp",
        "loco-translate",
        "google-site-kit",
        "insert-headers-and-footers",
        "no-right-click-images-plugin",
        "woocommerce",
        "health-check",
        "query-monitor",
    }
)
_LANG_TO_WP_LOCALE: dict[str, str] = {
    "nb": "nb_NO",
    "no": "nb_NO",
    "da": "da_DK",
    "sv": "sv_SE",
}


def _rendered_text(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("raw") or val.get("rendered") or "")
    return str(val or "")


def _scope_for_po_dir(dir_part: str | None) -> str:
    clean = str(dir_part or "").strip().lower()
    mapping = {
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
    }
    return mapping.get(clean, "loco_theme")


@dataclass
class DiscoveryManifest:
    """Structured wave-ordered discovery output across all WordPress/WooCommerce surfaces."""

    source_site_id: str
    target_site_id: str
    mode: str
    source_lang: str = "nb"
    target_lang: str = "da"
    items: list[dict[str, Any]] = field(default_factory=list)
    surface_counts: dict[str, int] = field(default_factory=dict)
    seeded_mappings: int = 0
    skipped_locked: int = 0
    skipped_unchanged: int = 0
    language_pack_status: dict[str, Any] = field(default_factory=dict)
    asset_manifest: dict[str, Any] = field(default_factory=dict)
    hardcoded_php_candidates: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "source_site_id": self.source_site_id,
            "target_site_id": self.target_site_id,
            "mode": self.mode,
            "source_lang": self.source_lang,
            "target_lang": self.target_lang,
            "total_items": len(self.items),
            "surface_counts": dict(self.surface_counts),
            "seeded_mappings": self.seeded_mappings,
            "skipped_locked": self.skipped_locked,
            "skipped_unchanged": self.skipped_unchanged,
            "language_pack_status": dict(self.language_pack_status),
            "asset_manifest": dict(self.asset_manifest),
            "hardcoded_php_candidates": list(self.hardcoded_php_candidates),
            "warnings": list(self.warnings),
            "items": list(self.items),
        }


class SiteDiscoveryEngine:
    """Discovers every translatable surface of a WordPress/WooCommerce store in wave order."""

    def __init__(
        self,
        *,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        market_map: MarketSyncMap | None = None,
        data_dir: Path | None = None,
        fx_rate: float = 0.65,
        rounding: str = "nearest_10_minus_1",
        max_pages: int = 20,
    ) -> None:
        self.woo = woo_client
        self.wp = wp_client
        self.bridge = bridge_client
        self.market_map = market_map or MarketSyncMap(data_dir=data_dir)
        self.fx_rate = float(fx_rate)
        self.rounding = str(rounding or "nearest_10_minus_1")
        self.max_pages = max(1, int(max_pages))

    def _paginate(self, fetch_fn: Any, *, per_page: int = 50, **kwargs: Any) -> list[Any]:
        rows: list[Any] = []
        for page in range(1, self.max_pages + 1):
            batch = fetch_fn(per_page=per_page, page=page, **kwargs)
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < per_page:
                break
        return rows

    def _check_incremental_fields(
        self,
        *,
        mode: str,
        source_site_id: str,
        target_site_id: str,
        entity_type: str,
        source_id: str,
        field_map: dict[str, str],
        manifest: DiscoveryManifest,
    ) -> set[str]:
        """Return the subset of field names eligible for translation."""
        if not field_map:
            return set()
        if entity_type not in VALID_ENTITY_TYPES:
            return set(field_map.keys())
        # Honor explicit MarketSyncMap field locks whenever a prior mapping exists.
        existing = self.market_map.get_by_source(
            source_site_id, entity_type, source_id, target_site_id
        )
        if existing is None:
            return set(field_map.keys())
        locked = set(existing.get("field_locks") or [])
        if mode != "incremental":
            allowed = set(field_map.keys()) - locked
            manifest.skipped_locked += len(set(field_map.keys()) & locked)
            return allowed

        diff = self.market_map.diff_source_changes(
            source_site_id,
            target_site_id,
            [
                {
                    "source_type": entity_type,
                    "source_id": source_id,
                    "source_sha256": canonical_sha256(field_map),
                    "fields": field_map,
                }
            ],
        )
        if diff.get("unchanged"):
            manifest.skipped_unchanged += len(field_map)
            return set()
        if diff.get("changed"):
            ch = diff["changed"][0]
            manifest.skipped_locked += len(ch.get("skipped_locked_fields") or [])
            return set((ch.get("syncable_fields") or {}).keys())
        return set(field_map.keys()) - locked

    @staticmethod
    def _add_item(
        manifest: DiscoveryManifest,
        *,
        surface: str,
        entity_type: str,
        source_entity_id: str,
        field_path: str,
        source_text: str,
        wave: int,
        content_kind: str,
        sku: str = "",
        target_entity_id: str = "",
        context: dict[str, Any] | None = None,
    ) -> None:
        if not str(source_text or "").strip():
            return
        ctx = dict(context or {})
        ctx["wave"] = int(wave)
        ctx["content_kind"] = str(content_kind)
        ctx["surface"] = surface
        manifest.items.append(
            {
                "entity_type": entity_type,
                "source_entity_id": str(source_entity_id),
                "target_entity_id": str(target_entity_id or source_entity_id),
                "sku": str(sku or ""),
                "field_path": field_path,
                "source_text": str(source_text),
                "source_sha256": canonical_sha256(str(source_text)),
                "context": ctx,
            }
        )
        manifest.surface_counts[surface] = manifest.surface_counts.get(surface, 0) + 1

    def discover_site(
        self,
        source_site_id: str,
        target_site_id: str,
        *,
        mode: str = "full",
        waves: Iterable[int] | None = None,
        source_lang: str = "nb",
        target_lang: str = "da",
    ) -> DiscoveryManifest:
        """Discover all store surfaces in strict dependency wave order (Waves 1..4)."""
        clean_mode = str(mode or "full").strip().lower()
        if clean_mode not in {"full", "incremental"}:
            raise ValueError(f"Unsupported discovery mode: {mode!r}")
        active_waves = set(int(w) for w in waves) if waves is not None else {1, 2, 3, 4}
        manifest = DiscoveryManifest(
            source_site_id=source_site_id,
            target_site_id=target_site_id,
            mode=clean_mode,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        seed_rows: list[dict[str, Any]] = []

        # Shared fetched collections (read once, reused across Waves 1 & 2)
        products: list[dict[str, Any]] = []
        pages: list[Any] = []
        posts: list[Any] = []

        if self.woo is not None and ({1, 2} & active_waves):
            try:
                products = self._paginate(self.woo.list_products, per_page=50)
            except Exception as exc:
                manifest.warnings.append(f"woo_list_products_failed:{type(exc).__name__}")

        if self.wp is not None and ({1, 2} & active_waves):
            try:
                pages = self._paginate(self.wp.list_pages, per_page=50)
            except Exception as exc:
                manifest.warnings.append(f"wp_list_pages_failed:{type(exc).__name__}")
            try:
                posts = self._paginate(self.wp.list_posts, per_page=50)
            except Exception as exc:
                manifest.warnings.append(f"wp_list_posts_failed:{type(exc).__name__}")

        # ------------------------------------------------------------------ #
        # WAVE 1: Canonical taxonomy, titles, slugs, pricing, language packs
        # ------------------------------------------------------------------ #
        if 1 in active_waves:
            self._discover_wave1_woo_taxonomy(
                source_site_id, target_site_id, clean_mode, manifest, seed_rows
            )
            self._discover_wave1_wp_taxonomy(
                source_site_id, target_site_id, clean_mode, manifest, seed_rows
            )
            self._discover_wave1_products(
                source_site_id, target_site_id, clean_mode, products, manifest, seed_rows
            )
            self._discover_wave1_wp_titles(
                source_site_id, target_site_id, clean_mode, pages, "page", manifest, seed_rows
            )
            self._discover_wave1_wp_titles(
                source_site_id, target_site_id, clean_mode, posts, "post", manifest, seed_rows
            )
            self._discover_language_packs(manifest)

        # ------------------------------------------------------------------ #
        # WAVE 2: Long descriptions, custom attrs, variations, Gutenberg, Elementor
        # ------------------------------------------------------------------ #
        if 2 in active_waves:
            self._discover_wave2_products_and_variations(
                source_site_id, target_site_id, clean_mode, products, manifest
            )
            self._discover_wave2_wp_bodies(
                source_site_id, target_site_id, clean_mode, pages, "page", manifest
            )
            self._discover_wave2_wp_bodies(
                source_site_id, target_site_id, clean_mode, posts, "post", manifest
            )
            self._discover_wave2_elementor(
                source_site_id, target_site_id, clean_mode, manifest, seed_rows
            )

        # ------------------------------------------------------------------ #
        # WAVE 3: Site strings (menus, widgets, theme_mods, FSE, emails, globals) + .po
        # ------------------------------------------------------------------ #
        if 3 in active_waves:
            self._discover_wave3_site_strings(manifest)
            self._discover_wave3_gettext_catalogs(manifest)
            self._discover_hardcoded_php_candidates(manifest)

        # ------------------------------------------------------------------ #
        # WAVE 4: SEO meta (products/pages/posts/terms) + Media alt + Visual assets
        # ------------------------------------------------------------------ #
        if 4 in active_waves:
            self._discover_wave4_seo_and_media(manifest)

        # Seed MarketSyncMap on full discovery (preserves any existing field locks)
        if clean_mode == "full" and seed_rows:
            valid_seeds = [
                {
                    **row,
                    "source_type": row["entity_type"],
                    "source_sha256": row.get("source_hash", ""),
                }
                for row in seed_rows
                if row.get("entity_type") in VALID_ENTITY_TYPES
            ]
            if valid_seeds:
                seed_res = self.market_map.seed_from_clone(
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entities=valid_seeds,
                )
                manifest.seeded_mappings = int(seed_res.get("seeded_count") or 0)

        # Deterministic ordering by wave -> entity_type -> source_entity_id -> field_path
        manifest.items.sort(
            key=lambda it: (
                int((it.get("context") or {}).get("wave") or 9),
                str(it.get("entity_type") or ""),
                str(it.get("source_entity_id") or ""),
                str(it.get("field_path") or ""),
            )
        )
        return manifest

    def _discover_wave1_woo_taxonomy(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        manifest: DiscoveryManifest,
        seed_rows: list[dict[str, Any]],
    ) -> None:
        if self.woo is None:
            return
        # Product categories
        if hasattr(self.woo, "list_product_categories"):
            try:
                cats = self._paginate(self.woo.list_product_categories, per_page=50)
            except Exception as exc:
                cats = []
                manifest.warnings.append(f"woo_categories_failed:{type(exc).__name__}")
            for cat in cats:
                cid = str(cat.get("id") or "")
                if not cid:
                    continue
                name = str(cat.get("name") or "").strip()
                slug = str(cat.get("slug") or "").strip()
                desc = str(cat.get("description") or "").strip()
                seed_rows.append(
                    {
                        "entity_type": "product_cat",
                        "source_id": cid,
                        "source_slug": slug,
                        "source_hash": canonical_sha256({"name": name, "description": desc}),
                    }
                )
                fmap = {"name": name}
                if desc:
                    fmap["description"] = desc
                allowed = self._check_incremental_fields(
                    mode=mode,
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entity_type="product_cat",
                    source_id=cid,
                    field_map=fmap,
                    manifest=manifest,
                )
                if "name" in allowed:
                    self._add_item(
                        manifest,
                        surface="woo_categories",
                        entity_type="category",
                        source_entity_id=cid,
                        field_path="name",
                        source_text=name,
                        wave=1,
                        content_kind="category_name",
                        context={"source_slug": slug, "taxonomy": "product_cat"},
                    )
                if "description" in allowed and desc:
                    self._add_item(
                        manifest,
                        surface="woo_categories",
                        entity_type="category",
                        source_entity_id=cid,
                        field_path="description",
                        source_text=desc,
                        wave=1,
                        content_kind="product_desc",
                        context={"source_slug": slug, "taxonomy": "product_cat"},
                    )

        # Product tags
        if hasattr(self.woo, "list_product_tags"):
            try:
                tags = self._paginate(self.woo.list_product_tags, per_page=50)
            except Exception as exc:
                tags = []
                manifest.warnings.append(f"woo_tags_failed:{type(exc).__name__}")
            for tag in tags:
                tid = str(tag.get("id") or "")
                if not tid:
                    continue
                name = str(tag.get("name") or "").strip()
                slug = str(tag.get("slug") or "").strip()
                desc = str(tag.get("description") or "").strip()
                seed_rows.append(
                    {
                        "entity_type": "product_tag",
                        "source_id": tid,
                        "source_slug": slug,
                        "source_hash": canonical_sha256({"name": name, "description": desc}),
                    }
                )
                fmap = {"name": name}
                if desc:
                    fmap["description"] = desc
                allowed = self._check_incremental_fields(
                    mode=mode,
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entity_type="product_tag",
                    source_id=tid,
                    field_map=fmap,
                    manifest=manifest,
                )
                if "name" in allowed:
                    self._add_item(
                        manifest,
                        surface="woo_tags",
                        entity_type="tag",
                        source_entity_id=tid,
                        field_path="name",
                        source_text=name,
                        wave=1,
                        content_kind="tag_name",
                        context={"source_slug": slug, "taxonomy": "product_tag"},
                    )
                if "description" in allowed and desc:
                    self._add_item(
                        manifest,
                        surface="woo_tags",
                        entity_type="tag",
                        source_entity_id=tid,
                        field_path="description",
                        source_text=desc,
                        wave=1,
                        content_kind="product_desc",
                        context={"source_slug": slug, "taxonomy": "product_tag"},
                    )

        # Global product attributes & terms
        if hasattr(self.woo, "list_product_attributes"):
            try:
                attrs = self.woo.list_product_attributes()
            except Exception as exc:
                attrs = []
                manifest.warnings.append(f"woo_attributes_failed:{type(exc).__name__}")
            for attr in attrs:
                aid = str(attr.get("id") or "")
                if not aid:
                    continue
                aname = str(attr.get("name") or "").strip()
                aslug = str(attr.get("slug") or "").strip()
                self._add_item(
                    manifest,
                    surface="woo_attributes",
                    entity_type="attribute",
                    source_entity_id=aid,
                    field_path="name",
                    source_text=aname,
                    wave=1,
                    content_kind="attribute_name",
                    context={"source_slug": aslug, "preserve_slug": True},
                )
                if hasattr(self.woo, "list_attribute_terms"):
                    try:
                        terms = self._paginate(self.woo.list_attribute_terms, per_page=100, attribute_id=aid)
                    except TypeError:
                        try:
                            terms = self.woo.list_attribute_terms(aid)
                        except Exception as exc:
                            _log.debug("woo_attr_terms_fallback_failed aid=%s err=%s", aid, type(exc).__name__)
                            terms = []
                    except Exception as exc:
                        _log.debug("woo_attr_terms_failed aid=%s err=%s", aid, type(exc).__name__)
                        terms = []
                    for term in terms:
                        tid = str(term.get("id") or "")
                        tname = str(term.get("name") or "").strip()
                        if tid and tname:
                            self._add_item(
                                manifest,
                                surface="woo_attribute_terms",
                                entity_type="attribute_term",
                                source_entity_id=f"{aid}:{tid}",
                                field_path="name",
                                source_text=tname,
                                wave=1,
                                content_kind="attribute_name",
                                context={
                                    "attribute_id": int(aid) if aid.isdigit() else aid,
                                    "term_id": int(tid) if tid.isdigit() else tid,
                                    "source_slug": str(term.get("slug") or ""),
                                    "preserve_slug": True,
                                },
                            )

    def _discover_wave1_wp_taxonomy(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        manifest: DiscoveryManifest,
        seed_rows: list[dict[str, Any]],
    ) -> None:
        if self.wp is None:
            return
        for method_name, etype, surface, ckind in (
            ("list_categories", "wp_category", "wp_categories", "category_name"),
            ("list_tags", "wp_tag", "wp_tags", "tag_name"),
        ):
            if not hasattr(self.wp, method_name):
                continue
            try:
                rows = self._paginate(getattr(self.wp, method_name), per_page=50)
            except Exception as exc:
                manifest.warnings.append(f"wp_{surface}_failed:{type(exc).__name__}")
                continue
            for row in rows:
                tid = str(row.get("id") or "")
                name = str(row.get("name") or "").strip()
                slug = str(row.get("slug") or "").strip()
                desc = str(row.get("description") or "").strip()
                if not tid or not name:
                    continue
                seed_rows.append(
                    {
                        "entity_type": etype,
                        "source_id": tid,
                        "source_slug": slug,
                        "source_hash": canonical_sha256({"name": name, "description": desc}),
                    }
                )
                fmap = {"name": name}
                if desc:
                    fmap["description"] = desc
                allowed = self._check_incremental_fields(
                    mode=mode,
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entity_type=etype,
                    source_id=tid,
                    field_map=fmap,
                    manifest=manifest,
                )
                if "name" in allowed:
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=etype,
                        source_entity_id=tid,
                        field_path="name",
                        source_text=name,
                        wave=1,
                        content_kind=ckind,
                        context={"source_slug": slug},
                    )
                if "description" in allowed and desc:
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=etype,
                        source_entity_id=tid,
                        field_path="description",
                        source_text=desc,
                        wave=1,
                        content_kind="product_desc",
                        context={"source_slug": slug},
                    )

    def _discover_wave1_products(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        products: list[dict[str, Any]],
        manifest: DiscoveryManifest,
        seed_rows: list[dict[str, Any]],
    ) -> None:
        for prod in products:
            pid = str(prod.get("id") or "")
            if not pid:
                continue
            name = str(prod.get("name") or "").strip()
            slug = str(prod.get("slug") or "").strip()
            sku = str(prod.get("sku") or "").strip()
            reg_price = str(prod.get("regular_price") or prod.get("price") or "").strip()
            sale_price = str(prod.get("sale_price") or "").strip()
            short_desc = str(prod.get("short_description") or "").strip()
            desc = str(prod.get("description") or "").strip()

            seed_rows.append(
                {
                    "entity_type": "product",
                    "source_id": pid,
                    "sku": sku,
                    "source_slug": slug,
                    "source_hash": canonical_sha256(
                        {
                            "name": name,
                            "short_description": short_desc,
                            "description": desc,
                            "regular_price": reg_price,
                        }
                    ),
                }
            )
            fmap: dict[str, str] = {}
            if name:
                fmap["name"] = name
            if reg_price:
                fmap["regular_price"] = reg_price
            allowed = self._check_incremental_fields(
                mode=mode,
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                entity_type="product",
                source_id=pid,
                field_map=fmap,
                manifest=manifest,
            )
            if "name" in allowed and name:
                self._add_item(
                    manifest,
                    surface="woo_products",
                    entity_type="product",
                    source_entity_id=pid,
                    sku=sku,
                    field_path="name",
                    source_text=name,
                    wave=1,
                    content_kind="product_title",
                    context={"source_slug": slug},
                )
            if "regular_price" in allowed and reg_price:
                existing = self.market_map.get_by_source(
                    source_site_id, "product", pid, target_site_id
                )
                locked_fields = list((existing or {}).get("field_locks") or [])
                pricing_payload = json.dumps(
                    {
                        "regular_price": reg_price,
                        "sale_price": sale_price,
                        "fx_rate": self.fx_rate,
                        "rounding": self.rounding,
                        "clear_sale_on_launch": True,
                        "locked_fields": locked_fields,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                self._add_item(
                    manifest,
                    surface="woo_pricing",
                    entity_type="product",
                    source_entity_id=pid,
                    sku=sku,
                    field_path="pricing",
                    source_text=pricing_payload,
                    wave=1,
                    content_kind="product_pricing",
                    context={"source_slug": slug, "regular_price": reg_price, "sale_price": sale_price},
                )

    def _discover_wave1_wp_titles(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        entries: list[Any],
        entity_type: str,
        manifest: DiscoveryManifest,
        seed_rows: list[dict[str, Any]],
    ) -> None:
        surface = "wp_pages" if entity_type == "page" else "wp_posts"
        for entry in entries:
            raw = entry.raw if hasattr(entry, "raw") and isinstance(entry.raw, dict) else (entry if isinstance(entry, dict) else {})
            eid = str(raw.get("id") or getattr(entry, "id", "") or "")
            if not eid:
                continue
            title = str(getattr(entry, "title", "") or _rendered_text(raw.get("title"))).strip()
            slug = str(raw.get("slug") or "").strip()
            if not slug and raw.get("link"):
                slug = str(raw["link"]).rstrip("/").rsplit("/", 1)[-1]
            legal_tpl = classify_legal_template(slug=slug, title=title) if entity_type == "page" else None

            seed_rows.append(
                {
                    "entity_type": entity_type,
                    "source_id": eid,
                    "source_slug": slug,
                    "source_hash": canonical_sha256({"title": title, "slug": slug}),
                }
            )
            allowed = self._check_incremental_fields(
                mode=mode,
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                entity_type=entity_type,
                source_id=eid,
                field_map={"title": title} if title else {},
                manifest=manifest,
            )
            if "title" in allowed and title:
                ctx: dict[str, Any] = {"source_slug": slug}
                if legal_tpl:
                    ctx["is_legal_page_title"] = True
                self._add_item(
                    manifest,
                    surface=surface,
                    entity_type=entity_type,
                    source_entity_id=eid,
                    field_path="title",
                    source_text=title,
                    wave=1,
                    content_kind="page_title",
                    context=ctx,
                )

    def _discover_language_packs(self, manifest: DiscoveryManifest) -> None:
        if self.bridge is None or not hasattr(self.bridge, "i18n_packs_list"):
            return
        try:
            packs = self.bridge.i18n_packs_list()
        except Exception as exc:
            manifest.warnings.append(f"bridge_packs_list_failed:{type(exc).__name__}")
            return
        if not isinstance(packs, dict):
            return
        active = str(packs.get("active_locale") or "")
        files = list(packs.get("files") or [])
        has_da = any("da_dk" in str(f.get("path") or "").lower() for f in files if isinstance(f, dict))
        manifest.language_pack_status = {
            "active_locale": active,
            "active_theme_slug": str(packs.get("active_theme_slug") or ""),
            "active_theme_text_domain": str(packs.get("active_theme_text_domain") or ""),
            "needs_da_dk_pack": (active != "da_DK") or not has_da,
            "files_count": len(files),
            "available_updates": list(packs.get("available_updates") or []),
            "files": files,
        }

    def _discover_wave2_products_and_variations(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        products: list[dict[str, Any]],
        manifest: DiscoveryManifest,
    ) -> None:
        for prod in products:
            pid = str(prod.get("id") or "")
            if not pid:
                continue
            sku = str(prod.get("sku") or "").strip()
            slug = str(prod.get("slug") or "").strip()
            short_desc = str(prod.get("short_description") or "").strip()
            desc = str(prod.get("description") or "").strip()
            fmap: dict[str, str] = {}
            if short_desc:
                fmap["short_description"] = short_desc
            if desc:
                fmap["description"] = desc
            allowed = self._check_incremental_fields(
                mode=mode,
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                entity_type="product",
                source_id=pid,
                field_map=fmap,
                manifest=manifest,
            )
            if "short_description" in allowed and short_desc:
                self._add_item(
                    manifest,
                    surface="woo_products",
                    entity_type="product",
                    source_entity_id=pid,
                    sku=sku,
                    field_path="short_description",
                    source_text=short_desc,
                    wave=2,
                    content_kind="product_desc",
                    context={"source_slug": slug, "parent_entity_type": "product", "parent_entity_id": pid},
                )
            if "description" in allowed and desc:
                self._add_item(
                    manifest,
                    surface="woo_products",
                    entity_type="product",
                    source_entity_id=pid,
                    sku=sku,
                    field_path="description",
                    source_text=desc,
                    wave=2,
                    content_kind="product_desc",
                    context={"source_slug": slug, "parent_entity_type": "product", "parent_entity_id": pid},
                )

            # Custom per-product attributes (id == 0)
            for idx, attr in enumerate(prod.get("attributes") or []):
                if not isinstance(attr, dict) or int(attr.get("id") or 0) != 0:
                    continue
                aname = str(attr.get("name") or "").strip()
                if aname:
                    self._add_item(
                        manifest,
                        surface="woo_custom_attributes",
                        entity_type="product",
                        source_entity_id=pid,
                        sku=sku,
                        field_path=f"custom_attr:{idx}:name",
                        source_text=aname,
                        wave=2,
                        content_kind="attribute_name",
                        context={"attr_index": idx, "parent_entity_type": "product", "parent_entity_id": pid},
                    )
                for oidx, opt in enumerate(attr.get("options") or []):
                    opt_s = str(opt or "").strip()
                    if opt_s:
                        self._add_item(
                            manifest,
                            surface="woo_custom_attributes",
                            entity_type="product",
                            source_entity_id=pid,
                            sku=sku,
                            field_path=f"custom_attr:{idx}:option:{oidx}",
                            source_text=opt_s,
                            wave=2,
                            content_kind="attribute_name",
                            context={
                                "attr_index": idx,
                                "option_index": oidx,
                                "parent_entity_type": "product",
                                "parent_entity_id": pid,
                            },
                        )

            # Variations
            if self.woo is not None and hasattr(self.woo, "list_product_variations"):
                try:
                    variations = self.woo.list_product_variations(pid)
                except Exception as exc:
                    _log.debug("woo_variations_failed pid=%s err=%s", pid, type(exc).__name__)
                    variations = []
                for var in variations:
                    vid = str(var.get("id") or "")
                    if not vid:
                        continue
                    vdesc = str(var.get("description") or "").strip()
                    vsku = str(var.get("sku") or sku).strip()
                    vreg = str(var.get("regular_price") or var.get("price") or "").strip()
                    vsale = str(var.get("sale_price") or "").strip()
                    if vdesc:
                        self._add_item(
                            manifest,
                            surface="woo_variations",
                            entity_type="variation",
                            source_entity_id=f"{pid}:{vid}",
                            sku=vsku,
                            field_path="description",
                            source_text=vdesc,
                            wave=2,
                            content_kind="product_desc",
                            context={
                                "product_id": pid,
                                "variation_id": vid,
                                "parent_entity_type": "product",
                                "parent_entity_id": pid,
                            },
                        )
                    if vreg:
                        vprice_json = json.dumps(
                            {
                                "regular_price": vreg,
                                "sale_price": vsale,
                                "fx_rate": self.fx_rate,
                                "rounding": self.rounding,
                                "clear_sale_on_launch": True,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        self._add_item(
                            manifest,
                            surface="woo_variations",
                            entity_type="variation",
                            source_entity_id=f"{pid}:{vid}",
                            sku=vsku,
                            field_path="pricing",
                            source_text=vprice_json,
                            wave=2,
                            content_kind="product_pricing",
                            context={"product_id": pid, "variation_id": vid},
                        )

    def _discover_wave2_wp_bodies(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        entries: list[Any],
        entity_type: str,
        manifest: DiscoveryManifest,
    ) -> None:
        surface = "wp_pages" if entity_type == "page" else "wp_posts"
        getter = (
            getattr(self.wp, "get_page", None)
            if entity_type == "page"
            else getattr(self.wp, "get_post", None)
        )
        for entry in entries:
            raw = entry.raw if hasattr(entry, "raw") and isinstance(entry.raw, dict) else (entry if isinstance(entry, dict) else {})
            eid = str(raw.get("id") or getattr(entry, "id", "") or "")
            if not eid:
                continue
            # Prefer context="edit" so Gutenberg raw block markup is preserved.
            full_raw = raw
            if getter is not None:
                try:
                    full_obj = getter(eid, context="edit")
                    if hasattr(full_obj, "raw") and isinstance(full_obj.raw, dict):
                        full_raw = full_obj.raw
                except Exception as exc:
                    _log.debug("wp_get_context_edit_failed type=%s id=%s err=%s", entity_type, eid, type(exc).__name__)
            title = str(getattr(entry, "title", "") or _rendered_text(full_raw.get("title"))).strip()
            slug = str(full_raw.get("slug") or "").strip()
            if not slug and full_raw.get("link"):
                slug = str(full_raw["link"]).rstrip("/").rsplit("/", 1)[-1]
            content = _rendered_text(full_raw.get("content")).strip()
            excerpt = _rendered_text(full_raw.get("excerpt")).strip()
            legal_tpl = classify_legal_template(slug=slug, title=title) if entity_type == "page" else None

            fmap: dict[str, str] = {}
            if content:
                fmap["content"] = content
            if excerpt:
                fmap["excerpt"] = excerpt
            allowed = self._check_incremental_fields(
                mode=mode,
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                entity_type=entity_type,
                source_id=eid,
                field_map=fmap,
                manifest=manifest,
            )
            if "content" in allowed and content:
                if legal_tpl:
                    self._add_item(
                        manifest,
                        surface="legal_pages",
                        entity_type="legal_page",
                        source_entity_id=eid,
                        field_path="content",
                        source_text=content,
                        wave=2,
                        content_kind="legal_page",
                        context={
                            "source_slug": slug,
                            "title": title,
                            "legal_template": legal_tpl,
                            "wp_entity_type": entity_type,
                        },
                    )
                else:
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=entity_type,
                        source_entity_id=eid,
                        field_path="content",
                        source_text=content,
                        wave=2,
                        content_kind="page_html",
                        context={
                            "source_slug": slug,
                            "title": title,
                            "parent_entity_type": entity_type,
                            "parent_entity_id": eid,
                        },
                    )
            if "excerpt" in allowed and excerpt:
                self._add_item(
                    manifest,
                    surface=surface,
                    entity_type=entity_type,
                    source_entity_id=eid,
                    field_path="excerpt",
                    source_text=excerpt,
                    wave=2,
                    content_kind="page_html",
                    context={
                        "source_slug": slug,
                        "parent_entity_type": entity_type,
                        "parent_entity_id": eid,
                    },
                )

    def _discover_wave2_elementor(
        self,
        source_site_id: str,
        target_site_id: str,
        mode: str,
        manifest: DiscoveryManifest,
        seed_rows: list[dict[str, Any]],
    ) -> None:
        if self.bridge is None or not hasattr(self.bridge, "i18n_elementor_list"):
            return
        try:
            listing = self.bridge.i18n_elementor_list(
                post_types=["page", "post", "product", "elementor_library"],
                limit=100,
                page=1,
            )
        except Exception as exc:
            manifest.warnings.append(f"bridge_elementor_list_failed:{type(exc).__name__}")
            return
        if not isinstance(listing, dict) or not listing.get("ok"):
            return

        for post_meta in list(listing.get("posts") or []):
            if not isinstance(post_meta, dict):
                continue
            pid = int(post_meta.get("post_id") or 0)
            if pid <= 0:
                continue
            ptype = str(post_meta.get("post_type") or "page")
            slug = str(post_meta.get("slug") or "")
            seed_rows.append(
                {
                    "entity_type": "elementor_library" if ptype == "elementor_library" else ptype,
                    "source_id": str(pid),
                    "source_slug": slug,
                    "source_hash": canonical_sha256(post_meta),
                }
            )
            try:
                el = self.bridge.i18n_elementor_get(post_id=pid)
            except Exception as exc:
                manifest.warnings.append(f"bridge_elementor_get_{pid}_failed:{type(exc).__name__}")
                continue
            if not isinstance(el, dict) or not el.get("ok"):
                continue
            before_sha = str(el.get("before_sha256") or "")
            for entry in list(el.get("entries") or []):
                if not isinstance(entry, dict):
                    continue
                node_id = str(entry.get("node_id") or "")
                fld = str(entry.get("field") or "")
                path = str(entry.get("path") or "")
                rep_id = str(entry.get("repeater_id") or "")
                kind = str(entry.get("kind") or "text")
                val = str(entry.get("value") or "")
                if not node_id or not fld or not val.strip():
                    continue
                # Link URLs are rewritten deterministically via MarketSyncMap, not LLM-translated.
                is_url = kind == "url" or fld == "link.url"
                fp = f"elementor:{node_id}:{rep_id}:{fld}" if rep_id else f"elementor:{node_id}:{fld}"
                surface = "elementor_library" if ptype == "elementor_library" else "elementor"
                if is_url:
                    manifest.items.append(
                        {
                            "entity_type": "elementor_link",
                            "source_entity_id": str(pid),
                            "target_entity_id": str(pid),
                            "sku": "",
                            "field_path": fp,
                            "source_text": val,
                            "source_sha256": canonical_sha256(val),
                            "status": "tm_hit",
                            "translated_text": val,
                            "context": {
                                "wave": 3,
                                "surface": surface,
                                "content_kind": "link_url",
                                "post_id": pid,
                                "post_type": ptype,
                                "node_id": node_id,
                                "field": fld,
                                "path": path,
                                "repeater_id": rep_id,
                                "before_sha256": before_sha,
                                "rewrite_link_only": True,
                            },
                        }
                    )
                    manifest.surface_counts[surface] = manifest.surface_counts.get(surface, 0) + 1
                    continue

                self._add_item(
                    manifest,
                    surface=surface,
                    entity_type="elementor",
                    source_entity_id=str(pid),
                    field_path=fp,
                    source_text=val,
                    wave=2,
                    content_kind="elementor_html" if kind == "html" else "ui_string",
                    context={
                        "post_id": pid,
                        "post_type": ptype,
                        "node_id": node_id,
                        "field": fld,
                        "path": path,
                        "repeater_id": rep_id,
                        "before_sha256": before_sha,
                        "review_scope": "homepage" if ptype == "elementor_library" else "",
                    },
                )

    def _discover_wave3_site_strings(self, manifest: DiscoveryManifest) -> None:
        if self.bridge is None or not hasattr(self.bridge, "i18n_site_strings_get"):
            return
        try:
            snap = self.bridge.i18n_site_strings_get(scope="all")
        except Exception as exc:
            manifest.warnings.append(f"bridge_site_strings_failed:{type(exc).__name__}")
            return
        if not isinstance(snap, dict) or not snap.get("ok"):
            return
        before_sha = str(snap.get("before_sha256") or "")
        for idx, item in enumerate(list(snap.get("items") or [])):
            if not isinstance(item, dict):
                continue
            scope = str(item.get("scope") or "").strip().lower()
            if not scope:
                continue
            etype = _SITE_STRING_MANDATORY_ENTITY_MAP.get(scope, "site_string")
            surface = f"site_strings:{scope}"

            if scope == "menus":
                mid = str(item.get("id") or idx)
                ptype = str(item.get("post_type") or "nav_menu_item")
                for mf, ckind in (("title", "menu"), ("attr_title", "menu"), ("content", "page_html")):
                    val = str(item.get(mf) or "").strip()
                    if val:
                        self._add_item(
                            manifest,
                            surface=surface,
                            entity_type=etype,
                            source_entity_id=f"menu:{mid}",
                            field_path=f"{scope}:{mid}:{mf}",
                            source_text=val,
                            wave=3,
                            content_kind=ckind,
                            context={
                                "site_string_scope": scope,
                                "id": int(mid) if mid.isdigit() else mid,
                                "post_type": ptype,
                                "field": mf,
                                "before_sha256": before_sha,
                                "review_scope": "navigation",
                            },
                        )
                menu_url = str(item.get("url") or "").strip()
                if menu_url:
                    manifest.items.append(
                        {
                            "entity_type": "site_string_link",
                            "source_entity_id": f"menu:{mid}",
                            "target_entity_id": f"menu:{mid}",
                            "sku": "",
                            "field_path": f"{scope}:{mid}:url",
                            "source_text": menu_url,
                            "source_sha256": canonical_sha256(menu_url),
                            "status": "tm_hit",
                            "translated_text": menu_url,
                            "context": {
                                "wave": 3,
                                "surface": surface,
                                "content_kind": "link_url",
                                "site_string_scope": scope,
                                "id": int(mid) if mid.isdigit() else mid,
                                "post_type": ptype,
                                "field": "url",
                                "before_sha256": before_sha,
                                "rewrite_link_only": True,
                            },
                        }
                    )
                    manifest.surface_counts[surface] = manifest.surface_counts.get(surface, 0) + 1
            elif scope == "fse_templates":
                fid = str(item.get("id") or idx)
                for ff, ckind in (("title", "ui_string"), ("content", "page_html")):
                    val = str(item.get(ff) or "").strip()
                    if val:
                        self._add_item(
                            manifest,
                            surface=surface,
                            entity_type=etype,
                            source_entity_id=f"fse:{fid}",
                            field_path=f"{scope}:{fid}:{ff}",
                            source_text=val,
                            wave=3,
                            content_kind=ckind,
                            context={
                                "site_string_scope": scope,
                                "id": int(fid) if fid.isdigit() else fid,
                                "post_type": str(item.get("post_type") or "wp_template_part"),
                                "field": ff,
                                "before_sha256": before_sha,
                                "review_scope": "footer",
                            },
                        )
            elif scope == "widgets":
                opt = str(item.get("option") or "")
                inst_id = int(item.get("instance_id") or 0)
                wf = str(item.get("field") or "")
                val = str(item.get("value") or "").strip()
                if opt and wf and val:
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=etype,
                        source_entity_id=f"widget:{opt}:{inst_id}",
                        field_path=f"{scope}:{opt}:{inst_id}:{wf}",
                        source_text=val,
                        wave=3,
                        content_kind="page_html" if wf != "title" and "<" in val else "widget",
                        context={
                            "site_string_scope": scope,
                            "option": opt,
                            "instance_id": inst_id,
                            "field": wf,
                            "before_sha256": before_sha,
                        },
                    )
            elif scope == "theme_mods":
                key = str(item.get("key") or "")
                val = str(item.get("value") or "").strip()
                if key and val:
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=etype,
                        source_entity_id=f"theme_mod:{key}",
                        field_path=f"{scope}:{key}",
                        source_text=val,
                        wave=3,
                        content_kind="theme_mod",
                        context={
                            "site_string_scope": scope,
                            "key": key,
                            "before_sha256": before_sha,
                        },
                    )
            elif scope == "seo_globals":
                opt = str(item.get("option") or "")
                key = str(item.get("key") or item.get("field") or "")
                val = str(item.get("value") or "").strip()
                if opt and key and val:
                    ckind = "seo_title" if "title" in key.lower() else "ui_string"
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=etype,
                        source_entity_id=f"{scope}:{opt}",
                        field_path=f"{scope}:{opt}:{key}",
                        source_text=val,
                        wave=3,
                        content_kind=ckind,
                        context={
                            "site_string_scope": scope,
                            "option": opt,
                            "key": key,
                            "before_sha256": before_sha,
                        },
                    )
            elif scope in {"woo_emails", "woo_store_strings"}:
                opt = str(item.get("option") or "")
                fld = str(item.get("field") or "value")
                pid = int(item.get("post_id") or 0)
                val = str(item.get("value") or "").strip()
                if opt and val:
                    ckind = "woo_email" if scope == "woo_emails" else "ui_string"
                    eid_full = f"{scope}:{opt}:{pid}" if pid > 0 else f"{scope}:{opt}"
                    fpath_full = f"{scope}:{opt}:{pid}:{fld}" if pid > 0 else f"{scope}:{opt}:{fld}"
                    ctx: dict[str, Any] = {
                        "site_string_scope": scope,
                        "option": opt,
                        "field": fld,
                        "before_sha256": before_sha,
                        "review_scope": "woo_emails" if scope == "woo_emails" else "",
                    }
                    if pid > 0:
                        ctx["post_id"] = pid
                    self._add_item(
                        manifest,
                        surface=surface,
                        entity_type=etype,
                        source_entity_id=eid_full,
                        field_path=fpath_full,
                        source_text=val,
                        wave=3,
                        content_kind=ckind,
                        context=ctx,
                    )

    def _discover_wave3_gettext_catalogs(self, manifest: DiscoveryManifest) -> None:
        if self.bridge is None or not hasattr(self.bridge, "i18n_catalog_get"):
            return
        files = list(manifest.language_pack_status.get("files") or [])
        if not files and hasattr(self.bridge, "i18n_packs_list"):
            self._discover_language_packs(manifest)
            files = list(manifest.language_pack_status.get("files") or [])

        src_locale = _LANG_TO_WP_LOCALE.get(str(manifest.source_lang or "nb").lower(), "nb_NO")
        dst_locale = _LANG_TO_WP_LOCALE.get(str(manifest.target_lang or "da").lower(), "da_DK")
        active_theme_slug = str(manifest.language_pack_status.get("active_theme_slug") or "").strip()
        active_theme_td = str(manifest.language_pack_status.get("active_theme_text_domain") or "").strip()
        active_theme_ids = {s.lower() for s in (active_theme_slug, active_theme_td) if s}

        da_dk_domains: set[str] = set()
        for frow in files:
            if not isinstance(frow, dict):
                continue
            fpath = str(frow.get("path") or "").replace("\\", "/")
            dm = _DA_FILE_DOMAIN_RE.match(fpath)
            if dm:
                da_dk_domains.add(dm.group("domain").lower())

        # Each candidate: (read_scope, read_domain, read_locale, target_scope, target_domain, target_locale)
        candidates: list[tuple[str, str, str, str, str, str]] = []
        skipped_catalogs: list[dict[str, str]] = []
        for frow in files:
            if not isinstance(frow, dict):
                continue
            fpath = str(frow.get("path") or "").replace("\\", "/")
            tm = _THEME_BUNDLED_PO_RE.match(fpath)
            if tm:
                slug = tm.group("slug")
                loc = tm.group("locale")
                if active_theme_ids and slug.lower() not in active_theme_ids:
                    skipped_catalogs.append({"path": fpath, "reason": "inactive_theme"})
                    continue
                if loc.lower() == src_locale.lower():
                    candidates.append(("theme", slug, loc, "wp_theme", active_theme_td or slug, dst_locale))
                else:
                    skipped_catalogs.append({"path": fpath, "reason": f"non_source_locale:{loc}"})
                continue
            m = _PO_FILE_RE.match(fpath)
            if m:
                scope = _scope_for_po_dir(m.group("dir"))
                domain = m.group("domain")
                locale = m.group("locale")
                if scope in {"wp_theme", "theme"}:
                    if active_theme_ids and domain.lower() not in active_theme_ids:
                        skipped_catalogs.append({"path": fpath, "reason": "inactive_theme"})
                        continue
                    if locale.lower() != src_locale.lower():
                        skipped_catalogs.append({"path": fpath, "reason": f"non_source_locale:{locale}"})
                        continue
                if scope in {"wp_plugin", "plugin"}:
                    if locale.lower() == dst_locale.lower():
                        skipped_catalogs.append({"path": fpath, "reason": "already_target_locale"})
                        continue
                    if locale.lower() != src_locale.lower():
                        skipped_catalogs.append({"path": fpath, "reason": f"non_source_locale:{locale}"})
                        continue
                    if domain.lower() in da_dk_domains:
                        skipped_catalogs.append({"path": fpath, "reason": "da_dk_pack_present"})
                        continue
                    if domain.lower() in _SKIP_THIRD_PARTY_PLUGIN_DOMAINS:
                        skipped_catalogs.append({"path": fpath, "reason": "third_party_plugin_skip"})
                        continue
                candidates.append((scope, domain, locale, scope, domain, dst_locale))

        # Fallback probe for active theme catalog in mock/default installations when packs list has none
        if not candidates and not skipped_catalogs and hasattr(self.bridge, "theme_architecture"):
            try:
                arch = self.bridge.theme_architecture(include_theme_json=False)
                theme_meta = (arch or {}).get("theme") if isinstance((arch or {}).get("theme"), dict) else {}
                active_slug = str((arch or {}).get("stylesheet") or theme_meta.get("stylesheet") or "twentytwentyfive").strip()
            except Exception as exc:
                _log.debug("bridge_theme_arch_fallback err=%s", type(exc).__name__)
                active_slug = "twentytwentyfive"
            if active_slug:
                candidates.append(("loco_theme", active_slug, dst_locale, "loco_theme", active_slug, dst_locale))

        seen: set[tuple[str, str, str, str]] = set()
        catalog_meta: list[dict[str, str]] = []
        for read_scope, read_domain, read_locale, target_scope, target_domain, target_locale in candidates:
            key = (read_scope, read_domain, read_locale, target_scope)
            if key in seen:
                continue
            seen.add(key)
            try:
                cat = self.bridge.i18n_catalog_get(
                    scope=read_scope, domain=read_domain, locale=read_locale, fmt="po"
                )
            except Exception as exc:
                _log.debug("bridge_catalog_get_failed domain=%s err=%s", read_domain, type(exc).__name__)
                continue
            if not isinstance(cat, dict) or not cat.get("ok"):
                continue
            po_text = str(cat.get("raw_po") or cat.get("po_content") or cat.get("po") or "").strip()
            if not po_text:
                continue
            resolved_domain = target_domain
            if read_scope == "theme":
                td = str(cat.get("text_domain") or "").strip()
                if td:
                    resolved_domain = td
            catalog_meta.append(
                {
                    "scope": target_scope,
                    "domain": resolved_domain,
                    "locale": target_locale,
                    "source_scope": read_scope,
                    "source_domain": read_domain,
                    "source_locale": read_locale,
                }
            )
            self._add_item(
                manifest,
                surface="gettext_catalogs",
                entity_type="gettext_po",
                source_entity_id=f"{target_scope}:{resolved_domain}",
                field_path=f"po:{target_scope}:{resolved_domain}:{target_locale}",
                source_text=po_text,
                wave=3,
                content_kind="gettext_po",
                context={
                    "catalog_scope": target_scope,
                    "domain": resolved_domain,
                    "locale": target_locale,
                    "source_scope": read_scope,
                    "source_domain": read_domain,
                    "source_locale": read_locale,
                    "before_sha256": str(cat.get("before_sha256") or ""),
                },
            )
        manifest.language_pack_status["catalogs_discovered"] = catalog_meta
        manifest.language_pack_status["skipped_catalogs"] = skipped_catalogs

    def _discover_hardcoded_php_candidates(self, manifest: DiscoveryManifest) -> None:
        if self.bridge is None:
            return
        if not (hasattr(self.bridge, "theme_architecture") and hasattr(self.bridge, "files_search")):
            return
        try:
            arch = self.bridge.theme_architecture(include_theme_json=False)
            theme_meta = (arch or {}).get("theme") if isinstance((arch or {}).get("theme"), dict) else {}
            slug = str((arch or {}).get("stylesheet") or theme_meta.get("stylesheet") or "").strip()
        except Exception as exc:
            _log.debug("bridge_theme_arch_php_scan_failed err=%s", type(exc).__name__)
            return
        if not slug:
            return

        source_domain_hint = "azom.no"
        search_targets: list[tuple[str, str, tuple[str, ...]]] = [
            ("theme", slug, (*_NORWEGIAN_PHP_HINTS, source_domain_hint)),
        ]
        if hasattr(self.bridge, "health"):
            try:
                hp = self.bridge.health(require_host=False)
                for pinfo in list((hp or {}).get("active_plugins") or []):
                    if not isinstance(pinfo, dict):
                        continue
                    pf = str(pinfo.get("plugin") or "")
                    pslug = pf.split("/", 1)[0].strip() if "/" in pf else pf.removesuffix(".php")
                    if pslug.startswith("azom-") and pslug != "azom-ops-bridge":
                        search_targets.append(("plugin", pslug, (*_NORWEGIAN_PHP_HINTS, source_domain_hint)))
            except Exception as exc:
                _log.debug("bridge_health_php_scan_failed err=%s", type(exc).__name__)

        seen_keys: set[tuple[str, str, str, int]] = set()
        for kind, target_slug, terms in search_targets:
            for phrase in terms:
                try:
                    res = self.bridge.files_search(
                        kind=kind,
                        slug=target_slug,
                        query=phrase,
                        mode="literal",
                        max_matches=25,
                        context_lines=0,
                    )
                except Exception as exc:
                    _log.debug("bridge_files_search_failed slug=%s phrase=%s err=%s", target_slug, phrase, type(exc).__name__)
                    continue
                for m in list((res or {}).get("matches") or []):
                    if not isinstance(m, dict):
                        continue
                    path = str(m.get("path") or m.get("file") or "")
                    line = int(m.get("line") or 0)
                    if not path.lower().endswith(".php"):
                        continue
                    k = (kind, target_slug, path, line)
                    if k in seen_keys:
                        continue
                    seen_keys.add(k)
                    manifest.hardcoded_php_candidates.append(
                        {
                            "kind": kind,
                            "slug": target_slug,
                            "path": path,
                            "line": line,
                            "matched_term": phrase,
                            "snippet": str(m.get("snippet") or m.get("text") or m.get("line_text") or "")[:160],
                        }
                    )

    def _discover_wave4_seo_and_media(self, manifest: DiscoveryManifest) -> None:
        if self.bridge is None:
            return
        # SEO entities (product/page/post + product_cat/product_tag terms), fully paginated
        if hasattr(self.bridge, "seo_entities"):
            queries: list[dict[str, Any]] = [
                {"object_type": "all", "taxonomy": None},
                {"object_type": "term", "taxonomy": "product_cat"},
                {"object_type": "term", "taxonomy": "product_tag"},
            ]
            for q in queries:
                collected_ents: list[dict[str, Any]] = []
                for page_num in range(1, self.max_pages + 1):
                    try:
                        kwargs: dict[str, Any] = {"object_type": q["object_type"], "limit": 100, "page": page_num}
                        if q["taxonomy"]:
                            kwargs["taxonomy"] = q["taxonomy"]
                        res = self.bridge.seo_entities(**kwargs)
                    except Exception as exc:
                        _log.debug("bridge_seo_entities_failed q=%s page=%s err=%s", q["object_type"], page_num, type(exc).__name__)
                        break
                    if not isinstance(res, dict) or not res.get("ok"):
                        break
                    batch = [e for e in list(res.get("entities") or []) if isinstance(e, dict)]
                    if not batch:
                        break
                    collected_ents.extend(batch)
                    total_avail = int(res.get("total") or 0)
                    if len(batch) < 100 or (total_avail > 0 and len(collected_ents) >= total_avail):
                        break

                seen_ent_ids: set[tuple[str, str]] = set()
                for ent in collected_ents:
                    otype = str(ent.get("object_type") or q["object_type"])
                    oid = str(ent.get("object_id") or "")
                    tax = str(ent.get("taxonomy") or q["taxonomy"] or "")
                    if not oid or (otype, oid) in seen_ent_ids:
                        continue
                    seen_ent_ids.add((otype, oid))
                    for fld, ckind in (
                        ("meta_title", "seo_title"),
                        ("meta_description", "seo_meta_desc"),
                        ("focus_keyphrase", "ui_string"),
                        ("og_title", "seo_title"),
                        ("og_description", "seo_meta_desc"),
                    ):
                        val = str(ent.get(fld) or "").strip()
                        if val:
                            self._add_item(
                                manifest,
                                surface="seo_meta",
                                entity_type="seo_meta",
                                source_entity_id=f"{otype}:{oid}",
                                field_path=f"{otype}:{oid}:{fld}",
                                source_text=val,
                                wave=4,
                                content_kind=ckind,
                                context={
                                    "target_type": otype,
                                    "target_id": oid,
                                    "taxonomy": tax,
                                    "seo_field": fld,
                                    "parent_entity_type": "category" if otype == "term" else otype,
                                    "parent_entity_id": oid,
                                },
                            )

        # Media alt/title/caption + visual asset manifest (paginated across all media attachments)
        media_records: list[dict[str, Any]] = []
        if hasattr(self.bridge, "seo_media_inventory"):
            seen_mids: set[str] = set()
            for page_num in range(1, self.max_pages + 1):
                try:
                    mres = self.bridge.seo_media_inventory(limit=100, page=page_num)
                except Exception as exc:
                    manifest.warnings.append(f"bridge_media_inventory_failed:{type(exc).__name__}")
                    break
                if not isinstance(mres, dict) or not mres.get("ok"):
                    break
                raw_media = mres.get("media") if "media" in mres else mres.get("items")
                batch = [r for r in (raw_media or []) if isinstance(r, dict)]
                if not batch:
                    break
                added = 0
                for rec in batch:
                    mid_key = str(rec.get("media_id") or rec.get("id") or "")
                    if mid_key and mid_key in seen_mids:
                        continue
                    if mid_key:
                        seen_mids.add(mid_key)
                    media_records.append(rec)
                    added += 1
                total_avail = int(mres.get("total") or 0)
                if len(batch) < 100 or added == 0 or (total_avail > 0 and len(media_records) >= total_avail):
                    break
        elif self.wp is not None and hasattr(self.wp, "list_media"):
            try:
                media_records = self._paginate(self.wp.list_media, per_page=50)
            except Exception as exc:
                manifest.warnings.append(f"wp_list_media_failed:{type(exc).__name__}")

        for rec in media_records:
            mid = str(rec.get("media_id") or rec.get("id") or "")
            if not mid:
                continue
            alt_text = str(rec.get("alt_text") or "").strip()
            title = _rendered_text(rec.get("title")).strip()
            caption = _rendered_text(rec.get("caption")).strip()
            attached = str(rec.get("attached_post_id") or rec.get("post") or "")
            if alt_text:
                self._add_item(
                    manifest,
                    surface="media_alt",
                    entity_type="media_alt",
                    source_entity_id=mid,
                    field_path="alt_text",
                    source_text=alt_text,
                    wave=4,
                    content_kind="media_alt",
                    context={
                        "media_id": mid,
                        "parent_entity_type": "product",
                        "parent_entity_id": attached,
                    },
                )
            if title and not title.lower().startswith(("img_", "dsc", "screenshot_")):
                self._add_item(
                    manifest,
                    surface="media_alt",
                    entity_type="media_alt",
                    source_entity_id=mid,
                    field_path="title",
                    source_text=title,
                    wave=4,
                    content_kind="ui_string",
                    context={"media_id": mid},
                )
            if caption:
                self._add_item(
                    manifest,
                    surface="media_alt",
                    entity_type="media_alt",
                    source_entity_id=mid,
                    field_path="caption",
                    source_text=caption,
                    wave=4,
                    content_kind="ui_string",
                    context={"media_id": mid},
                )

        manifest.asset_manifest = scan_media_records(media_records, site_id=manifest.source_site_id)
