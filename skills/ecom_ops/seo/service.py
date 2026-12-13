"""SeoStudioService facade: audits, SHA-256 fix plans, Change Vault apply, strategies, campaigns, link packages."""

from __future__ import annotations

import hmac as hmac
import html as html_lib
import inspect as inspect
import logging
import math as math
import re
from collections.abc import Callable
from datetime import UTC as UTC
from datetime import datetime as datetime
from datetime import timedelta as timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin as urljoin

from ecom_ops.audit import log_action as log_action
from ecom_ops.rbac import AccessDenied as AccessDenied
from ecom_ops.seo.constants import (
    ALLOWED_LINK_TRANSITIONS,
    OSCAR_ONLY_LINK_STATUSES,
    SEO_SEVERITY_ORDER,
)
from ecom_ops.seo.constants import (
    LINK_PACKAGE_STATUSES as LINK_PACKAGE_STATUSES,
)
from ecom_ops.seo.constants import (
    VALID_AUDIT_SCOPES as VALID_AUDIT_SCOPES,
)
from ecom_ops.seo.constants import (
    VALID_FIX_TYPES as VALID_FIX_TYPES,
)
from ecom_ops.seo.constants import (
    VALID_TARGET_TYPES as VALID_TARGET_TYPES,
)
from ecom_ops.seo.content_audit import (
    analyze_gsc_quick_wins as analyze_gsc_quick_wins,
)
from ecom_ops.seo.content_audit import (
    audit_entities_on_page as audit_entities_on_page,
)
from ecom_ops.seo.content_audit import (
    audit_internal_links as audit_internal_links,
)
from ecom_ops.seo.content_audit import (
    audit_media_seo as audit_media_seo,
)
from ecom_ops.seo.content_audit import (
    compute_seo_score as compute_seo_score,
)
from ecom_ops.seo.content_audit import (
    detect_keyword_cannibalization as detect_keyword_cannibalization,
)
from ecom_ops.seo.models import (
    GSC_NOT_CONNECTED_NOTE as GSC_NOT_CONNECTED_NOTE,
)
from ecom_ops.seo.models import (
    SeoAuditReport as SeoAuditReport,
)
from ecom_ops.seo.models import (
    SeoFixBatch as SeoFixBatch,
)
from ecom_ops.seo.models import (
    SeoFixPlan as SeoFixPlan,
)
from ecom_ops.seo.models import (
    SeoIssue as SeoIssue,
)
from ecom_ops.seo.models import (
    canonical_sha256,
    normalize_market,
)
from ecom_ops.seo.models import (
    new_seo_id as new_seo_id,
)
from ecom_ops.seo.models import (
    utc_now_iso as utc_now_iso,
)
from ecom_ops.seo.planner import (
    build_campaign as build_campaign,
)
from ecom_ops.seo.planner import (
    build_link_package as build_link_package,
)
from ecom_ops.seo.planner import (
    build_strategy as build_strategy,
)
from ecom_ops.seo.planner import (
    draft_batch_fix_items as draft_batch_fix_items,
)
from ecom_ops.seo.planner import (
    render_link_package_brief as render_link_package_brief,
)
from ecom_ops.seo.planner import (
    validate_link_package_inputs as validate_link_package_inputs,
)
from ecom_ops.seo.policy import (
    FIX_PLAN_TTL_HOURS as FIX_PLAN_TTL_HOURS,
)
from ecom_ops.seo.policy import (
    classify_anchor as classify_anchor,
)
from ecom_ops.seo.policy import (
    evaluate_anchor_mix as evaluate_anchor_mix,
)
from ecom_ops.seo.policy import (
    evaluate_cumulative_anchor_mix as evaluate_cumulative_anchor_mix,
)
from ecom_ops.seo.policy import (
    require_link_package_approve as require_link_package_approve,
)
from ecom_ops.seo.policy import (
    require_link_package_draft as require_link_package_draft,
)
from ecom_ops.seo.policy import (
    require_seo_apply as require_seo_apply,
)
from ecom_ops.seo.policy import (
    require_seo_propose as require_seo_propose,
)
from ecom_ops.seo.policy import (
    require_seo_read as require_seo_read,
)
from ecom_ops.seo.policy import (
    seo_write_allowed as seo_write_allowed,
)
from ecom_ops.seo.research_bridge import (
    run_autonomous_seo_pipeline as run_autonomous_seo_pipeline,
)
from ecom_ops.seo.research_bridge import (
    vet_link_vendors_via_web as vet_link_vendors_via_web,
)
from ecom_ops.seo.service_audits import SeoAuditsMixin
from ecom_ops.seo.service_campaigns import SeoCampaignsMixin
from ecom_ops.seo.service_proposals import (
    _BRIDGE_MEDIA_FIELDS as _BRIDGE_MEDIA_FIELDS,
)
from ecom_ops.seo.service_proposals import (
    _BRIDGE_META_FIELDS as _BRIDGE_META_FIELDS,
)
from ecom_ops.seo.service_proposals import (
    _ENTITY_SNAPSHOT_KEYS as _ENTITY_SNAPSHOT_KEYS,
)
from ecom_ops.seo.service_proposals import (
    _MAX_BRIDGE_LOOKUP_PAGES as _MAX_BRIDGE_LOOKUP_PAGES,
)
from ecom_ops.seo.service_proposals import (
    _MEDIA_SNAPSHOT_KEYS as _MEDIA_SNAPSHOT_KEYS,
)
from ecom_ops.seo.service_proposals import (
    _NUMERIC_TARGET_TYPES as _NUMERIC_TARGET_TYPES,
)
from ecom_ops.seo.service_proposals import (
    _SCHEMA_FIELDS as _SCHEMA_FIELDS,
)
from ecom_ops.seo.service_proposals import (
    _WOO_PRODUCT_CONTENT_FIELDS as _WOO_PRODUCT_CONTENT_FIELDS,
)
from ecom_ops.seo.service_proposals import (
    _WP_POST_CONTENT_FIELDS as _WP_POST_CONTENT_FIELDS,
)
from ecom_ops.seo.service_proposals import (
    SeoProposalsMixin,
)
from ecom_ops.seo.service_proposals import (
    TargetNotFound as TargetNotFound,
)
from ecom_ops.seo.service_proposals import (
    _allowed_proposed_fields as _allowed_proposed_fields,
)
from ecom_ops.seo.service_proposals import (
    _entity_snapshot_sha256 as _entity_snapshot_sha256,
)
from ecom_ops.seo.service_proposals import (
    _media_snapshot_sha256 as _media_snapshot_sha256,
)
from ecom_ops.seo.store import SeoStudioStore
from ecom_ops.seo.technical import (
    analyze_html_seo as analyze_html_seo,
)
from ecom_ops.seo.technical import (
    analyze_robots_txt as analyze_robots_txt,
)
from ecom_ops.seo.technical import (
    analyze_sitemap_xml as analyze_sitemap_xml,
)
from ecom_ops.seo.technical import (
    audit_nordic_hreflang as audit_nordic_hreflang,
)
from ecom_ops.seo.technical import (
    audit_nordic_parity_matrix as audit_nordic_parity_matrix,
)
from ecom_ops.seo.technical import (
    crawl_site_pages as crawl_site_pages,
)
from ecom_ops.seo.technical import (
    expand_sitemap_index as expand_sitemap_index,
)
from ecom_ops.seo.technical import (
    fetch_public_seo_resource as fetch_public_seo_resource,
)
from ecom_ops.seo.technical import (
    mock_technical_fixtures as mock_technical_fixtures,
)
from ecom_ops.seo.technical import (
    verify_backlink_placement as verify_backlink_placement,
)
from ecom_ops.seo.vendors import (
    NORDIC_DISCLOSURE_CHECKLIST as NORDIC_DISCLOSURE_CHECKLIST,
)
from ecom_ops.seo.vendors import (
    get_vendor as get_vendor,
)
from ecom_ops.seo.vendors import (
    vet_vendor_candidate as vet_vendor_candidate,
)
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.locks import hold_mutation_locks as hold_mutation_locks
from ecom_ops.wp_ops.locks import hold_site as hold_site
from ecom_ops.wp_ops.models import Site
from ecom_ops.wp_ops.registry import load_sites, site_by_id

_log = logging.getLogger("ecom_ops.seo.service")
_ALLOWED_LINK_TRANSITIONS = ALLOWED_LINK_TRANSITIONS
_OSCAR_ONLY_LINK_STATUSES = OSCAR_ONLY_LINK_STATUSES
_SEVERITY_ORDER = SEO_SEVERITY_ORDER
_MAX_LIVE_HREFLANG_FETCHES = 5


def _strip_html_word_count(html_text: str) -> int:
    clean = html_lib.unescape(re.sub(r"<[^>]+>", " ", str(html_text or "")))
    return len(re.findall(r"[A-Za-z0-9ÅÄÖåäöØøÆæ]+", clean))


def _fallback_mock_entities(base_url: str) -> list[dict[str, Any]]:
    """Fallback mock Nordic CarPlay entities used if bridge lacks SEO endpoints."""
    origin = base_url.rstrip("/") or "https://mock-shop.example.test"
    return [
        {
            "object_type": "product",
            "object_id": 501,
            "title": "Azom CarPlay Skjerm Pro 9\"",
            "slug": "carplay-skarm-pro",
            "url": f"{origin}/produkt/carplay-skarm-pro/",
            "status": "publish",
            "word_count": 118,
            "excerpt": "Trådløs Apple CarPlay & Android Auto skjerm.",
            "meta_title": "Azom CarPlay Skjerm Pro 9\" – Trådløs Apple CarPlay & Android Auto til alle biler i Norge",
            "meta_description": "",
            "focus_keyphrase": "trådløs carplay skjerm",
            "canonical": f"{origin}/produkt/carplay-skarm-pro/",
            "robots": "index, follow",
            "og_title": "Azom CarPlay Skjerm Pro",
            "og_description": "",
            "schema_type": "Product",
            "internal_links": [
                {"href": f"{origin}/kategori/apple-carplay/", "anchor": "Apple CarPlay"},
                {"href": f"{origin}/guide/montera-carplay/", "anchor": "Läs mer"},
            ],
            "images_total": 3,
            "images_missing_alt": 1,
            "before_sha256": canonical_sha256({"object_id": 501, "meta_title": "long"}),
        },
        {
            "object_type": "product",
            "object_id": 502,
            "title": "Azom CarPlay Adapter Mini",
            "slug": "carplay-adapter-mini",
            "url": f"{origin}/produkt/carplay-adapter-mini/",
            "status": "publish",
            "word_count": 210,
            "excerpt": "Kompakt USB-adapter for trådløs CarPlay.",
            "meta_title": "Trådløs CarPlay Adapter Mini | Azom",
            "meta_description": "Gjør fabrikkmontert CarPlay trådløs på 10 sekunder med Azom Mini Adapter. Rask levering og 2 års garanti i hele Norge.",
            "focus_keyphrase": "trådløs carplay adapter",
            "canonical": f"{origin}/produkt/carplay-adapter-mini/",
            "robots": "index, follow",
            "og_title": "Azom CarPlay Adapter Mini",
            "og_description": "Trådløs CarPlay adapter",
            "schema_type": "Product",
            "internal_links": [],
            "images_total": 2,
            "images_missing_alt": 0,
            "before_sha256": canonical_sha256({"object_id": 502, "meta_title": "adapter"}),
        },
        {
            "object_type": "page",
            "object_id": 12,
            "title": "Apple CarPlay til Bil – Komplett Guide",
            "slug": "apple-carplay-guide",
            "url": f"{origin}/guide/montera-carplay/",
            "status": "publish",
            "word_count": 480,
            "excerpt": "Steg-for-steg guide for å montere trådløs CarPlay skjerm i bilen.",
            "meta_title": "Trådløs CarPlay Skjerm Guide | Azom",
            "meta_description": "Lær hvordan du monterer trådløs Apple CarPlay skjerm i eldre biler på 5 minutter uten verksted.",
            "focus_keyphrase": "trådløs carplay skjerm",
            "canonical": f"{origin}/guide/montera-carplay/",
            "robots": "index, follow",
            "og_title": "Monteringsguide CarPlay",
            "og_description": "Steg-for-steg montering",
            "schema_type": "Article",
            "internal_links": [
                {"href": f"{origin}/produkt/carplay-skarm-pro/", "anchor": "Azom CarPlay Skjerm Pro"},
            ],
            "images_total": 2,
            "images_missing_alt": 1,
            "before_sha256": canonical_sha256({"object_id": 12, "meta_title": "guide"}),
        },
        {
            "object_type": "page",
            "object_id": 15,
            "title": "Hjem – Azom",
            "slug": "",
            "url": f"{origin}/",
            "status": "publish",
            "word_count": 360,
            "excerpt": "Nordens enkleste plug & play CarPlay-løsninger.",
            "meta_title": "Azom – Trådløs Apple CarPlay & Android Auto",
            "meta_description": "Oppgrader bilen på 5 minutter med trådløs Apple CarPlay og Android Auto fra Azom. 2 års garanti og rask levering.",
            "focus_keyphrase": "azom carplay",
            "canonical": f"{origin}/",
            "robots": "index, follow",
            "og_title": "Azom CarPlay",
            "og_description": "Plug & play CarPlay",
            "schema_type": "Organization",
            "internal_links": [
                {"href": f"{origin}/produkt/carplay-skarm-pro/", "anchor": "CarPlay Skjerm Pro"},
                {"href": f"{origin}/guide/montera-carplay/", "anchor": "Monteringsguide"},
            ],
            "images_total": 1,
            "images_missing_alt": 0,
            "before_sha256": canonical_sha256({"object_id": 15, "meta_title": "home"}),
        },
    ]


def _fallback_mock_media(base_url: str) -> list[dict[str, Any]]:
    origin = base_url.rstrip("/") or "https://mock-shop.example.test"
    return [
        {
            "media_id": 301,
            "filename": "azom-carplay-skarm-pro.webp",
            "url": f"{origin}/wp-content/uploads/2026/11/azom-carplay-skarm-pro.webp",
            "mime_type": "image/webp",
            "alt_text": "Azom 9 tommers trådløs Apple CarPlay-skjerm montert på dashbord",
            "title": "Azom CarPlay Skjerm Pro",
            "caption": "",
            "description": "",
            "width": 1200,
            "height": 800,
            "filesize": 94_000,
            "attached_post_id": 501,
            "before_sha256": canonical_sha256({"media_id": 301, "alt_text": "ok"}),
        },
        {
            "media_id": 302,
            "filename": "IMG_4821.jpg",
            "url": f"{origin}/wp-content/uploads/2026/11/IMG_4821.jpg",
            "mime_type": "image/jpeg",
            "alt_text": "",
            "title": "CarPlay Pro i Volvo XC60",
            "caption": "",
            "description": "",
            "width": 0,
            "height": 0,
            "filesize": 640_000,
            "attached_post_id": 501,
            "before_sha256": canonical_sha256({"media_id": 302, "alt_text": ""}),
        },
        {
            "media_id": 303,
            "filename": "DSC_0094.png",
            "url": f"{origin}/wp-content/uploads/2026/11/DSC_0094.png",
            "mime_type": "image/png",
            "alt_text": "bild",
            "title": "CarPlay Adapter Mini USB-C",
            "caption": "",
            "description": "",
            "width": 1000,
            "height": 1000,
            "filesize": 310_000,
            "attached_post_id": 502,
            "before_sha256": canonical_sha256({"media_id": 303, "alt_text": "bild"}),
        },
    ]


class SeoStudioService(SeoAuditsMixin, SeoProposalsMixin, SeoCampaignsMixin):
    """High-level facade for SEO audits, SHA-256 fix plans, Change Vault writes, strategies, campaigns, and link packages."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        bridge_client_factory: Callable[[Site], Any] | None = None,
        wp_client_factory: Callable[..., Any] | None = None,
        woo_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.store = SeoStudioStore(data_dir=self.data_dir)
        self.ledger = ChangeLedger(data_dir=self.data_dir)
        self._bridge_client_factory = bridge_client_factory
        self._wp_client_factory = wp_client_factory
        self._woo_client_factory = woo_client_factory

    # --- Internal site/client resolvers ----------------------------------- #

    def _resolve_site(self, site_id: str, *, market: str | None = None) -> Site:
        sid = str(site_id or "").strip().lower()
        sites = load_sites(data_dir=self.data_dir, apply_overlay=False)
        found = site_by_id(sites, sid) if sid else None
        if found is not None:
            return found
        if not sid and sites:
            return sites[0]
        if not is_mock_mode():
            if sid:
                raise ValueError(
                    f"Unknown site_id {site_id!r} in live mode; register the site in wp_sites.yaml."
                )
            raise ValueError("No WordPress sites configured in live mode.")
        # Synthetic fallback site for custom site IDs in mock/tests ONLY
        if market:
            normalize_market(market)
        clean_sid = sid or "mock-shop"
        url = f"https://{clean_sid}.example.test"
        return Site(
            id=clean_sid,
            display_name=clean_sid,
            canonical_url=url,
            environment="staging" if "staging" in clean_sid else "production",
            business_owner="customer",
            hosting_provider="unknown",
            wordpress_version="6.7",
            php_version="8.3",
            woocommerce=True,
            critical_urls=(f"{url}/",),
            maintenance_window="not agreed",
            secret_ref=f"WP_SECRET_{clean_sid.upper().replace('-', '_')}",
            capabilities=(
                ("hosting_api", "unknown"),
                ("wp_cli", "unknown"),
                ("staging", "unknown"),
                ("backup", "unknown"),
                ("restore", "unknown"),
                ("uptime", "unknown"),
                ("security_scanner", "unknown"),
            ),
            alert_confirmations=2,
            check_interval_seconds=300,
            timeout_seconds=10.0,
            dedupe_window_seconds=30,
            retention_days=30,
            alert_owner="oscar",
            files_root="/var/www/mock",
            ssh_host=f"{clean_sid}.example.test",
        )

    def _resolve_site_and_market(
        self,
        site_id: str,
        market: str | None = None,
    ) -> tuple[Site, str]:
        """Resolve registered ``Site`` FIRST, then derive market from explicit arg or ``site.resolved_market()``."""
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = normalize_market(raw_mkt or "no")
        return site, mkt

    def _get_bridge(self, site: Site) -> Any | None:
        if self._bridge_client_factory is not None:
            return self._bridge_client_factory(site)
        try:
            from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

            return bridge_client_for_site(site)
        except Exception as exc:
            _log.debug("seo_bridge_unavailable", extra={"site_id": site.id, "error": str(exc)[:160]})
            return None

    def _get_wp_client(self, site: Site, *, market: str | None = None) -> Any | None:
        eff_mkt = str(market or "").strip().lower() or (
            site.resolved_market()
            if hasattr(site, "resolved_market") and callable(site.resolved_market)
            else ""
        ) or "no"
        if self._wp_client_factory is not None:
            return self._wp_client_factory(base_url=site.canonical_url, domain=eff_mkt)
        try:
            if is_mock_mode():
                from ecom_ops.integrations.wordpress import wp_client_from_env

                return wp_client_from_env(
                    base_url=site.canonical_url,
                    domain=eff_mkt,
                    use_mock=True,
                )
            from ecom_ops.integrations.wp.component_reads import wp_client_for_site

            return wp_client_for_site(
                site,
                fallback_to_env=(str(getattr(site, "environment", "") or "").lower() != "staging"),
            )
        except Exception as exc:
            _log.debug("seo_wp_client_unavailable", extra={"site_id": site.id, "error": str(exc)[:160]})
            return None

    def _get_woo_client(self, site: Site, *, market: str | None = None) -> Any | None:
        eff_mkt = str(market or "").strip().lower() or (
            site.resolved_market()
            if hasattr(site, "resolved_market") and callable(site.resolved_market)
            else ""
        ) or "no"
        if self._woo_client_factory is not None:
            return self._woo_client_factory(base_url=site.canonical_url, domain=eff_mkt)
        try:
            if is_mock_mode():
                from ecom_ops.integrations.woocommerce import client_from_env

                return client_from_env(
                    base_url=site.canonical_url,
                    domain=eff_mkt,
                    use_mock=True,
                )
            from ecom_ops.integrations.woocommerce import woo_client_for_site

            return woo_client_for_site(
                site,
                use_mock=False,
                fallback_to_env=(str(getattr(site, "environment", "") or "").lower() != "staging"),
            )
        except Exception as exc:
            _log.debug("seo_woo_client_unavailable", extra={"site_id": site.id, "error": str(exc)[:160]})
            return None

    def _load_entities_and_media(
        self,
        site: Site,
        *,
        market: str,
        limit: int,
        object_type: str = "all",
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        """Collect overview, entities, media, categories from Bridge with WP/Woo fallback."""
        sources: list[str] = []
        overview: dict[str, Any] = {
            "seo_plugin": "yoast",
            "seo_plugin_version": "",
            "blog_public": True,
            "permalink_structure": "/%postname%/",
            "home_url": site.canonical_url,
            "sitemap_urls": [f"{site.canonical_url.rstrip('/')}/sitemap_index.xml"],
            "robots_url": f"{site.canonical_url.rstrip('/')}/robots.txt",
            "multilingual": "wpml",
            "counts": {},
        }
        entities: list[dict[str, Any]] = []
        media: list[dict[str, Any]] = []
        categories: list[dict[str, Any]] = []

        bridge = self._get_bridge(site)
        if bridge is not None:
            max_pages = max(1, int(_MAX_BRIDGE_LOOKUP_PAGES))
            target_limit = max(1, int(limit or 50))
            entity_page_size = min(100, target_limit)
            media_target_limit = max(50, target_limit)
            media_page_size = min(100, media_target_limit)

            if hasattr(bridge, "seo_overview"):
                try:
                    ov = bridge.seo_overview()
                    if isinstance(ov, dict) and ov.get("ok"):
                        overview.update(ov)
                        sources.append("azom_ops_bridge:seo_overview")
                except Exception as exc:
                    _log.warning("seo_bridge_overview_failed", extra={"site_id": site.id, "error": str(exc)[:160]})
            if overview.get("blog_public") is False and hasattr(bridge, "health") and "wp_environment_type" not in overview:
                try:
                    h_res = bridge.health()
                    if isinstance(h_res, dict) and h_res.get("ok"):
                        for k in ("wp_environment_type", "bridge_env", "staging_guard_active", "azom_staging_guard"):
                            if k in h_res:
                                overview[k] = h_res[k]
                except Exception as exc:
                    _log.debug("seo_bridge_health_env_probe_failed", extra={"site_id": site.id, "error": str(exc)[:160]})
            if hasattr(bridge, "seo_entities"):
                ent_ok = False
                for page_num in range(1, max_pages + 1):
                    try:
                        res = bridge.seo_entities(
                            object_type=object_type,
                            limit=entity_page_size,
                            page=page_num,
                        )
                    except Exception:
                        break
                    if not isinstance(res, dict) or not res.get("ok"):
                        break
                    ent_ok = True
                    if res.get("seo_plugin"):
                        overview["seo_plugin"] = res["seo_plugin"]
                    batch = list(res.get("entities") or [])
                    entities.extend(batch)
                    total = int(res.get("total") or 0)
                    if (
                        not batch
                        or len(entities) >= target_limit
                        or (total > 0 and len(entities) >= total)
                        or (total == 0 and len(batch) < entity_page_size)
                    ):
                        break
                entities = entities[:target_limit]
                if ent_ok:
                    sources.append("azom_ops_bridge:seo_entities")
            if hasattr(bridge, "seo_media_inventory"):
                med_ok = False
                for page_num in range(1, max_pages + 1):
                    try:
                        mres = bridge.seo_media_inventory(
                            limit=media_page_size,
                            page=page_num,
                        )
                    except Exception:
                        break
                    if not isinstance(mres, dict) or not mres.get("ok"):
                        break
                    med_ok = True
                    batch = list(mres.get("media") or [])
                    media.extend(batch)
                    total = int(mres.get("total") or 0)
                    if (
                        not batch
                        or len(media) >= media_target_limit
                        or (total > 0 and len(media) >= total)
                        or (total == 0 and len(batch) < media_page_size)
                    ):
                        break
                media = media[:media_target_limit]
                if med_ok:
                    sources.append("azom_ops_bridge:seo_media")

        # Fallback to Woo/WP REST or mock fixtures if bridge did not provide entities/media
        if not entities:
            if is_mock_mode():
                entities = _fallback_mock_entities(site.canonical_url)
                sources.append("mock_seo_entities")
            else:
                wp = self._get_wp_client(site, market=market)
                if wp is not None:
                    if object_type in {"all", "page"} and hasattr(wp, "list_pages"):
                        try:
                            for page in wp.list_pages(per_page=min(25, limit)):
                                raw_p = page.raw if isinstance(page.raw, dict) else {}
                                content_obj = raw_p.get("content")
                                rendered = (
                                    content_obj.get("rendered", "")
                                    if isinstance(content_obj, dict)
                                    else str(content_obj or "")
                                )
                                entities.append(
                                    {
                                        "object_type": "page",
                                        "object_id": page.id,
                                        "title": page.title,
                                        "slug": str(raw_p.get("slug") or ""),
                                        "url": str(page.link or ""),
                                        "status": page.status,
                                        "word_count": _strip_html_word_count(rendered),
                                        "meta_title": "",
                                        "meta_description": "",
                                        "focus_keyphrase": "",
                                        "canonical": "",
                                        "robots": "",
                                        "internal_links": [],
                                    }
                                )
                            sources.append("wp_rest:pages")
                        except Exception as exc:
                            _log.warning("seo_wp_pages_fallback_failed", extra={"site_id": site.id, "error": str(exc)[:160]})
                    if object_type in {"all", "post"} and hasattr(wp, "list_posts"):
                        try:
                            for post in wp.list_posts(per_page=min(25, limit)):
                                raw_p = post.raw if isinstance(post.raw, dict) else {}
                                content_obj = raw_p.get("content")
                                rendered = (
                                    content_obj.get("rendered", "")
                                    if isinstance(content_obj, dict)
                                    else str(content_obj or "")
                                )
                                entities.append(
                                    {
                                        "object_type": "post",
                                        "object_id": post.id,
                                        "title": post.title,
                                        "slug": str(raw_p.get("slug") or ""),
                                        "url": str(post.link or ""),
                                        "status": post.status,
                                        "word_count": _strip_html_word_count(rendered),
                                        "meta_title": "",
                                        "meta_description": "",
                                        "focus_keyphrase": "",
                                        "canonical": "",
                                        "robots": "",
                                        "internal_links": [],
                                    }
                                )
                            sources.append("wp_rest:posts")
                        except Exception as exc:
                            _log.warning("seo_wp_posts_fallback_failed", extra={"site_id": site.id, "error": str(exc)[:160]})
                if object_type in {"all", "product"}:
                    woo_fb = self._get_woo_client(site, market=market)
                    if woo_fb is not None and hasattr(woo_fb, "list_products"):
                        try:
                            for prod in woo_fb.list_products(per_page=min(25, limit)):
                                if not isinstance(prod, dict):
                                    continue
                                desc_html = (
                                    f"{prod.get('short_description') or ''} "
                                    f"{prod.get('description') or ''}"
                                )
                                entities.append(
                                    {
                                        "object_type": "product",
                                        "object_id": int(prod.get("id") or 0),
                                        "title": str(prod.get("name") or ""),
                                        "slug": str(prod.get("slug") or ""),
                                        "url": str(prod.get("permalink") or ""),
                                        "status": str(prod.get("status") or "publish"),
                                        "word_count": _strip_html_word_count(desc_html),
                                        "meta_title": "",
                                        "meta_description": "",
                                        "focus_keyphrase": "",
                                        "canonical": "",
                                        "robots": "",
                                        "internal_links": [],
                                    }
                                )
                            sources.append("woo_rest:products")
                        except Exception as exc:
                            _log.warning("seo_woo_products_fallback_failed", extra={"site_id": site.id, "error": str(exc)[:160]})

        if not media:
            if is_mock_mode():
                media = _fallback_mock_media(site.canonical_url)
                sources.append("mock_seo_media")
            else:
                wp = self._get_wp_client(site, market=market)
                if wp is not None and hasattr(wp, "list_media"):
                    try:
                        raw_media = wp.list_media(per_page=min(50, limit))
                        for m in raw_media or []:
                            details = m.get("media_details") or {}
                            title_obj = m.get("title")
                            title_txt = title_obj.get("rendered", "") if isinstance(title_obj, dict) else str(title_obj or "")
                            media.append(
                                {
                                    "media_id": int(m.get("id") or 0),
                                    "filename": str(m.get("source_url") or "").rsplit("/", 1)[-1],
                                    "url": str(m.get("source_url") or ""),
                                    "mime_type": str(m.get("mime_type") or ""),
                                    "alt_text": str(m.get("alt_text") or ""),
                                    "title": title_txt,
                                    "width": int(details.get("width") or 0),
                                    "height": int(details.get("height") or 0),
                                    "filesize": int(details.get("filesize") or 0),
                                    "attached_post_id": m.get("post"),
                                }
                            )
                        sources.append("wp_rest:media")
                    except Exception as exc:
                        _log.warning("seo_wp_media_fallback_failed", extra={"site_id": site.id, "error": str(exc)[:160]})

        # Optional WooCommerce product categories
        woo = self._get_woo_client(site, market=market)
        if woo is not None and hasattr(woo, "list_product_categories"):
            try:
                cats = woo.list_product_categories(per_page=50, page=1)
                if isinstance(cats, list):
                    categories = cats
                    sources.append("woo_rest:categories")
            except Exception as exc:
                _log.warning("seo_woo_categories_failed", extra={"site_id": site.id, "error": str(exc)[:160]})

        return overview, entities, media, categories, sources

    def get_seo_diagnostics(
        self,
        site_id: str,
        actor: str = "jonatan",
        *,
        market: str | None = None,
    ) -> dict[str, Any]:
        """Return live Bridge SEO diagnostics (schema emitters, canonical mismatches, sitemaps) with graceful fallback."""
        require_seo_read(actor)
        site, _mkt = self._resolve_site_and_market(site_id, market)
        bridge = self._get_bridge(site)

        bridge_error = ""
        if bridge is not None and hasattr(bridge, "seo_diagnostics"):
            try:
                res = bridge.seo_diagnostics()
                if isinstance(res, dict) and res.get("ok"):
                    return {
                        **res,
                        "ok": True,
                        "site_id": site.id,
                        "source": "azom_ops_bridge",
                        "bridge_available": True,
                    }
                if isinstance(res, dict) and res.get("error"):
                    bridge_error = str(res["error"])[:200]
            except Exception as exc:
                bridge_error = str(exc)[:200]

        overview: dict[str, Any] = {}
        if bridge is not None and hasattr(bridge, "seo_overview"):
            try:
                ov = bridge.seo_overview()
                if isinstance(ov, dict) and ov.get("ok"):
                    overview = ov
            except Exception as exc:
                _log.debug("seo_diagnostics_overview_fallback_failed", extra={"site_id": site.id, "error": str(exc)[:160]})

        origin = str(overview.get("home_url") or site.canonical_url).rstrip("/")
        return {
            "ok": True,
            "site_id": site.id,
            "source": "fallback",
            "bridge_available": False,
            "seo_plugin": str(overview.get("seo_plugin") or "unknown"),
            "seo_plugin_version": str(overview.get("seo_plugin_version") or ""),
            "blog_public": bool(overview.get("blog_public", True)),
            "permalink_structure": str(overview.get("permalink_structure") or "/%postname%/"),
            "woo_permalinks": dict(overview.get("woo_permalinks") or {}),
            "schema_emitters": {
                "active_emitters": [],
                "duplicate_risk": False,
            },
            "sitemap_settings": {
                "wp_core_enabled": None,
                "plugin_enabled": None,
                "home_url": origin,
                "sitemap_urls": list(overview.get("sitemap_urls") or [f"{origin}/sitemap_index.xml"]),
            },
            "canonical_settings": {
                "home_url": origin,
                "site_url": site.canonical_url.rstrip("/"),
            },
            "canonical_mismatches": {
                "checked_count": 0,
                "mismatch_count": 0,
                "items": [],
            },
            "robots_txt_physical": False,
            "issues": [],
            "note": bridge_error or "Azom Ops Bridge seo_diagnostics är inte tillgänglig (fallback).",
        }

    def get_seo_redirects(
        self,
        site_id: str,
        actor: str = "jonatan",
        *,
        market: str | None = None,
    ) -> dict[str, Any]:
        """Return Bridge SEO redirects and virtual robots.txt with graceful fallback."""
        require_seo_read(actor)
        site, _mkt = self._resolve_site_and_market(site_id, market)
        bridge = self._get_bridge(site)

        bridge_error = ""
        if bridge is not None and hasattr(bridge, "seo_redirects"):
            try:
                res = bridge.seo_redirects()
                if isinstance(res, dict) and res.get("ok"):
                    return {
                        **res,
                        "ok": True,
                        "site_id": site.id,
                        "source": "azom_ops_bridge",
                        "bridge_available": True,
                    }
                if isinstance(res, dict) and res.get("error"):
                    bridge_error = str(res["error"])[:200]
            except Exception as exc:
                bridge_error = str(exc)[:200]

        robots_txt = ""
        if is_mock_mode():
            try:
                fixtures = mock_technical_fixtures(site.canonical_url)
                if isinstance(fixtures, dict):
                    robots_txt = str(fixtures.get("robots_txt") or "")
            except Exception as exc:
                _log.debug("seo_redirects_mock_robots_failed", extra={"site_id": site.id, "error": str(exc)[:160]})

        return {
            "ok": True,
            "site_id": site.id,
            "source": "fallback",
            "bridge_available": False,
            "provider": "none",
            "redirects": [],
            "total": 0,
            "before_sha256": "",
            "robots_txt": robots_txt,
            "robots_txt_physical": False,
            "note": bridge_error or "Azom Ops Bridge seo_redirects är inte tillgänglig (fallback).",
        }


__all__ = ["SeoStudioService", "TargetNotFound"]
