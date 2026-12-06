"""Audit, GSC quick-win, deep-crawl, Nordic parity, and audit-diff mixin for ``SeoStudioService``."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from ecom_ops.audit import log_action
from ecom_ops.seo.constants import SEO_SEVERITY_ORDER, VALID_AUDIT_SCOPES, VALID_TARGET_TYPES
from ecom_ops.seo.content_audit import (
    analyze_gsc_quick_wins,
    audit_entities_on_page,
    audit_internal_links,
    audit_media_seo,
    compute_seo_score,
    detect_keyword_cannibalization,
)
from ecom_ops.seo.models import (
    GSC_NOT_CONNECTED_NOTE,
    SeoAuditReport,
    SeoIssue,
    new_seo_id,
    normalize_market,
)
from ecom_ops.seo.policy import require_seo_read
from ecom_ops.seo.technical import (
    analyze_html_seo,
    analyze_robots_txt,
    analyze_sitemap_xml,
    audit_nordic_hreflang,
    audit_nordic_parity_matrix,
    crawl_site_pages,
    expand_sitemap_index,
    fetch_public_seo_resource,
    mock_technical_fixtures,
)
from ecom_ops.wp_ops.config import is_mock_mode

if TYPE_CHECKING:
    from ecom_ops.seo.market_map import MarketSyncMap
    from ecom_ops.wp_ops.models import Site

_MAX_LIVE_HREFLANG_FETCHES = 5


def _svc_attr(name: str, default: Any = None) -> Any:
    """Resolve a symbol from ``ecom_ops.seo.service`` so monkeypatches on the facade apply."""
    svc_mod = sys.modules.get("ecom_ops.seo.service")
    if svc_mod is not None and hasattr(svc_mod, name):
        return getattr(svc_mod, name)
    return default


class SeoAuditsMixin:
    """Audit, GSC quick-wins, deep crawl, Nordic parity, and audit-diff methods."""

    def run_audit(
        self,
        *,
        site_id: str,
        actor: str,
        scope: str = "site",
        target_id: str | None = None,
        path: str = "/",
        market: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Run a full or scoped SEO audit and persist the ``seoa-*`` report."""
        actor_obj = _svc_attr("require_seo_read", require_seo_read)(actor)
        valid_scopes = _svc_attr("VALID_AUDIT_SCOPES", VALID_AUDIT_SCOPES)
        valid_target_types = _svc_attr("VALID_TARGET_TYPES", VALID_TARGET_TYPES)
        clean_scope = str(scope or "site").strip().lower()
        if clean_scope not in valid_scopes:
            raise ValueError(
                f"Invalid audit scope {scope!r}. Allowed: {sorted(valid_scopes)}"
            )
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        clean_path = "/" + str(path or "/").lstrip("/")

        obj_filter = (
            "product"
            if clean_scope == "product"
            else ("page" if clean_scope == "page" else "all")
        )
        overview, entities, media, categories, data_sources = self._load_entities_and_media(
            site, market=mkt, limit=limit, object_type=obj_filter
        )

        # Filter to specific target_id when provided (fail explicit on unmatched target)
        target_not_found = False
        matched_target_url = ""
        if target_id is not None and str(target_id).strip():
            tid = str(target_id).strip()
            if clean_scope == "media":
                media = [m for m in media if str(m.get("media_id")) == tid]
                if not media:
                    target_not_found = True
            else:
                entities = [
                    e
                    for e in entities
                    if str(e.get("object_id")) == tid or str(e.get("slug")) == tid
                ]
                if not entities:
                    target_not_found = True
                else:
                    matched_target_url = str(entities[0].get("url") or "").strip()

        issue_cls = _svc_attr("SeoIssue", SeoIssue)
        fetch_res_fn = _svc_attr("fetch_public_seo_resource", fetch_public_seo_resource)
        analyze_html_fn = _svc_attr("analyze_html_seo", analyze_html_seo)
        analyze_robots_fn = _svc_attr("analyze_robots_txt", analyze_robots_txt)
        analyze_sitemap_fn = _svc_attr("analyze_sitemap_xml", analyze_sitemap_xml)
        mock_fixtures_fn = _svc_attr("mock_technical_fixtures", mock_technical_fixtures)
        hreflang_fn = _svc_attr("audit_nordic_hreflang", audit_nordic_hreflang)
        mock_mode_fn = _svc_attr("is_mock_mode", is_mock_mode)
        urljoin_fn = _svc_attr("urljoin", urljoin)

        all_issues: list[dict[str, Any]] = []
        technical_data: dict[str, Any] = {}
        on_page_data: dict[str, Any] = {}
        media_data: dict[str, Any] = {}
        links_data: dict[str, Any] = {}
        cannibalization_data: list[dict[str, Any]] = []

        if target_not_found:
            all_issues.append(
                issue_cls(
                    code="target_not_found",
                    severity="high",
                    category="technical",
                    title=f"Målobjekt '{target_id}' hittades inte för scope '{clean_scope}'",
                    detail=f"Inget matchande objekt med ID/slug '{target_id}' fanns på {site.id}.",
                    target_type=clean_scope if clean_scope in valid_target_types else "site",
                    target_id=str(target_id or ""),
                    suggestion="Verifiera objekt-ID eller kör en fullständig 'site'-audit.",
                ).to_dict()
            )

        # Technical SEO (HTML, JSON-LD, robots, sitemap, blog_public, Nordic hreflang)
        if clean_scope in {"site", "technical", "page", "product"} and not target_not_found:
            origin = str(overview.get("home_url") or site.canonical_url).rstrip("/")
            if clean_scope in {"product", "page"} and matched_target_url and clean_path == "/":
                target_url = (
                    matched_target_url
                    if matched_target_url.startswith(("http://", "https://"))
                    else urljoin_fn(f"{origin}/", matched_target_url.lstrip("/"))
                )
            else:
                target_url = f"{origin}{clean_path}"

            html_res = fetch_res_fn(target_url, site_id=site.id, market=mkt)
            if html_res.get("ok"):
                html_analysis = analyze_html_fn(
                    html_res["text"],
                    url=html_res.get("final_url") or target_url,
                    response_headers=html_res.get("headers"),
                )
            else:
                err_msg = str(html_res.get("message") or f"HTTP {html_res.get('status', 0)}")
                html_analysis = {
                    "url": target_url,
                    "fetch_error": err_msg,
                    "status": int(html_res.get("status") or 0),
                    "issues": [
                        issue_cls(
                            code="technical_fetch_failed",
                            severity="critical",
                            category="technical",
                            title="Kunde inte hämta sidans HTML för teknisk SEO-audit",
                            detail=f"Hämtning av {target_url} misslyckades: {err_msg}",
                            url=target_url,
                            suggestion="Kontrollera att webbplatsen svarar med HTTP 200 OK och inte blockerar granskning.",
                        ).to_dict()
                    ],
                }

            robots_url = str(overview.get("robots_url") or f"{origin}/robots.txt")
            robots_res = fetch_res_fn(robots_url, site_id=site.id, market=mkt)
            if robots_res.get("ok"):
                robots_analysis = analyze_robots_fn(robots_res.get("text", ""), site_url=origin)
            else:
                r_err = str(robots_res.get("message") or f"HTTP {robots_res.get('status', 0)}")
                robots_analysis = {
                    "robots_url": robots_url,
                    "blocks_entire_site": False,
                    "blocks_assets": False,
                    "blocks_products": False,
                    "disallows_wildcard": [],
                    "allows_wildcard": [],
                    "sitemaps": [],
                    "fetch_error": r_err,
                    "issues": [
                        issue_cls(
                            code="robots_fetch_failed",
                            severity="medium",
                            category="technical",
                            title="Kunde inte läsa robots.txt",
                            detail=f"Hämtning av {robots_url} misslyckades ({r_err}).",
                            url=robots_url,
                            suggestion="Publicera en giltig robots.txt (HTTP 200) som listar XML-sitemap.",
                        ).to_dict()
                    ],
                }

            sitemap_candidates = list(
                dict.fromkeys(
                    [
                        *(str(u).strip() for u in (overview.get("sitemap_urls") or []) if str(u).strip()),
                        *(str(u).strip() for u in (robots_analysis.get("sitemaps") or []) if str(u).strip()),
                        f"{origin}/sitemap_index.xml",
                        f"{origin}/wp-sitemap.xml",
                    ]
                )
            )
            primary_sm = sitemap_candidates[0]
            sitemap_analysis: dict[str, Any] | None = None
            last_sm_err = ""
            for sm_url in sitemap_candidates[:4]:
                sm_res = fetch_res_fn(sm_url, site_id=site.id, market=mkt)
                if not sm_res.get("ok"):
                    last_sm_err = str(sm_res.get("message") or f"HTTP {sm_res.get('status', 0)}")
                    continue
                candidate_analysis = analyze_sitemap_fn(sm_res.get("text", ""), sitemap_url=sm_url)
                sitemap_analysis = candidate_analysis
                if candidate_analysis.get("valid_xml"):
                    break
            if sitemap_analysis is None:
                sitemap_analysis = {
                    "sitemap_url": primary_sm,
                    "kind": "empty",
                    "valid_xml": False,
                    "url_count": 0,
                    "child_sitemaps": [],
                    "urls": [],
                    "non_https_urls": [],
                    "duplicate_urls": [],
                    "fetch_error": last_sm_err or "sitemap fetch failed",
                    "issues": [
                        issue_cls(
                            code="sitemap_fetch_failed",
                            severity="high",
                            category="technical",
                            title="XML-sitemap kunde inte hämtas",
                            detail=f"Ingen av sitemap-URL:erna ({', '.join(sitemap_candidates[:3])}) svarade med HTTP 200 ({last_sm_err}).",
                            url=primary_sm,
                            suggestion="Aktivera XML-sitemap i SEO-pluginet eller WordPress core (wp-sitemap.xml) och verifiera HTTP 200.",
                        ).to_dict()
                    ],
                }

            # Nordic hreflang cross-market check
            if mock_mode_fn():
                fx = mock_fixtures_fn(site_id=site.id, market=mkt, path=clean_path, base_url=origin)
                nordic_analyzed = {
                    u: analyze_html_fn(h, url=u) for u, h in fx["nordic_pages"].items()
                }
            else:
                primary_key = str(html_analysis.get("url") or target_url)
                nordic_analyzed = {primary_key: html_analysis}
                seen_alt_urls: set[str] = {primary_key.rstrip("/").lower()}
                fetched_alts = 0
                max_hreflang_fetches = _svc_attr("_MAX_LIVE_HREFLANG_FETCHES", _MAX_LIVE_HREFLANG_FETCHES)
                for hl_entry in html_analysis.get("hreflang") or []:
                    if fetched_alts >= max_hreflang_fetches:
                        break
                    alt_url = str(hl_entry.get("href") or "").strip()
                    if not alt_url.startswith("https://"):
                        continue
                    norm_alt = alt_url.rstrip("/").lower()
                    if norm_alt in seen_alt_urls:
                        continue
                    seen_alt_urls.add(norm_alt)
                    fetched_alts += 1
                    alt_res = fetch_res_fn(
                        alt_url,
                        use_mock=False,
                        site_id=site.id,
                        market=mkt,
                        timeout=8.0,
                    )
                    if alt_res.get("ok"):
                        alt_final = str(alt_res.get("final_url") or alt_url)
                        nordic_analyzed[alt_final] = analyze_html_fn(
                            alt_res["text"],
                            url=alt_final,
                            response_headers=alt_res.get("headers"),
                        )
            hreflang_audit = hreflang_fn(nordic_analyzed)

            tech_issues: list[dict[str, Any]] = []
            if overview.get("blog_public") is False:
                from urllib.parse import urlparse

                site_host = (urlparse(str(getattr(site, "canonical_url", "") or "")).hostname or "").lower()
                wp_env = str(overview.get("wp_environment_type") or "").strip().lower()
                br_env = str(overview.get("bridge_env") or "").strip().lower()
                is_staging_noindex = (
                    str(getattr(site, "environment", "") or "").strip().lower() == "staging"
                    or wp_env in {"staging", "development", "local"}
                    or br_env == "staging"
                    or bool(overview.get("staging_guard_active") or overview.get("azom_staging_guard"))
                    or site_host.startswith("staging.")
                    or ".staging." in site_host
                )
                tech_issues.append(
                    issue_cls(
                        code="wp_blog_public_disabled",
                        severity="info" if is_staging_noindex else "critical",
                        category="technical",
                        title=(
                            "WordPress 'blog_public' är avstängt (förväntat på staging)"
                            if is_staging_noindex
                            else "WordPress 'blog_public' är avstängt (Discourage search engines)"
                        ),
                        detail=(
                            "Staging-läge eller staging-guard är aktivt; indexering ska förbli avstängd tills lansering."
                            if is_staging_noindex
                            else "Inställningen 'Be sökmotorer att inte indexera denna webbplats' är aktiv."
                        ),
                        url=origin,
                        suggestion=(
                            "Aktivera sökmotorsynlighet först vid produktionslansering (cutover)."
                            if is_staging_noindex
                            else "Aktivera sökmotorsynlighet i WordPress (Inställningar -> Läsning)."
                        ),
                    ).to_dict()
                )
            tech_issues.extend(html_analysis.get("issues") or [])
            tech_issues.extend(robots_analysis.get("issues") or [])
            tech_issues.extend(sitemap_analysis.get("issues") or [])
            tech_issues.extend(hreflang_audit.get("issues") or [])

            technical_data = {
                "seo_plugin": overview.get("seo_plugin", "unknown"),
                "seo_plugin_version": overview.get("seo_plugin_version", ""),
                "blog_public": bool(overview.get("blog_public", True)),
                "permalink_structure": overview.get("permalink_structure", ""),
                "multilingual": overview.get("multilingual", ""),
                "html": html_analysis,
                "robots": robots_analysis,
                "sitemap": sitemap_analysis,
                "hreflang": hreflang_audit,
                "provenance": html_res.get("provenance", "mock"),
            }
            all_issues.extend(tech_issues)
            data_sources.append(f"technical_html:{html_res.get('provenance', 'mock')}")

        # On-page audit
        if clean_scope in {"site", "page", "product"}:
            on_page_fn = _svc_attr("audit_entities_on_page", audit_entities_on_page)
            try:
                on_page_data = on_page_fn(
                    entities,
                    categories=categories if clean_scope == "site" else None,
                    seo_plugin=str(overview.get("seo_plugin") or "yoast"),
                    market=mkt,
                )
            except TypeError:
                on_page_data = on_page_fn(
                    entities,
                    categories=categories if clean_scope == "site" else None,
                    seo_plugin=str(overview.get("seo_plugin") or "yoast"),
                )
            all_issues.extend(on_page_data.get("issues") or [])

        # Media SEO audit
        if clean_scope in {"site", "media"}:
            media_fn = _svc_attr("audit_media_seo", audit_media_seo)
            try:
                media_data = media_fn(media, market=mkt)
            except TypeError:
                media_data = media_fn(media)
            all_issues.extend(media_data.get("issues") or [])

        # Internal link graph
        if clean_scope in {"site", "links"}:
            links_data = _svc_attr("audit_internal_links", audit_internal_links)(
                entities, base_url=site.canonical_url
            )
            all_issues.extend(links_data.get("issues") or [])

        # Keyword cannibalization
        if clean_scope in {"site", "cannibalization"}:
            cannibalization_data, cann_issues = _svc_attr(
                "detect_keyword_cannibalization", detect_keyword_cannibalization
            )(entities)
            all_issues.extend(cann_issues)

        # GSC quick-wins enrichment (Proposal 2)
        gsc_not_connected = _svc_attr("GSC_NOT_CONNECTED_NOTE", GSC_NOT_CONNECTED_NOTE)
        gsc_status_data: dict[str, Any] = {}
        gsc_quick_wins_data: dict[str, Any] = {}
        gsc_note_text = gsc_not_connected
        if clean_scope in {"site", "gsc"}:
            gsc_status_data, gsc_quick_wins_data = self._fetch_gsc_quick_wins_internal(
                site,
                market=mkt,
                entities=entities,
                days=28,
            )
            mode = str(gsc_status_data.get("mode") or "mock")
            if gsc_status_data.get("connected") or mode == "mock":
                sd_cnt = int((gsc_quick_wins_data.get("summary") or {}).get("strike_distance_count", 0))
                lc_cnt = int((gsc_quick_wins_data.get("summary") or {}).get("low_ctr_count", 0))
                if mode == "live":
                    gsc_note_text = (
                        f"Google Search Console (GSC) ansluten (live): {sd_cnt} slagläges-sökord "
                        f"(pos 4–15) och {lc_cnt} låg-CTR-möjligheter analyserade."
                    )
                    data_sources.append("google_search_console:live")
                else:
                    gsc_note_text = (
                        f"{gsc_not_connected} (Mock-läge: {sd_cnt} simulerade slagläges-sökord "
                        f"och {lc_cnt} låg-CTR-fynd tillgängliga för förhandsvisning.)"
                    )
                    data_sources.append("google_search_console:mock")

        # Nordic parity scope (Proposal 3)
        parity_data: dict[str, Any] = {}
        if clean_scope == "parity":
            parity_res = self._run_nordic_parity_internal(site)
            parity_data = parity_res
            all_issues.extend(parity_res.get("issues") or [])
            data_sources.append("nordic_parity_matrix")

        # Deep crawl scope (Proposal 3)
        deep_crawl_data: dict[str, Any] = {}
        if clean_scope == "deep_crawl":
            crawl_res = self._run_deep_crawl_internal(site, max_pages=min(max(1, limit), 10), market=mkt)
            deep_crawl_data = crawl_res
            all_issues.extend(crawl_res.get("issues") or [])
            data_sources.append("deep_sitemap_crawl")

        # Deduplicate & sort issues by severity
        sev_order = _svc_attr("_SEVERITY_ORDER", SEO_SEVERITY_ORDER)
        all_issues.sort(key=lambda item: (sev_order.get(str(item.get("severity")), 9), str(item.get("code"))))
        score, grade = _svc_attr("compute_seo_score", compute_seo_score)(all_issues)

        sev_counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        for iss in all_issues:
            s = str(iss.get("severity") or "low").lower()
            if s in sev_counts:
                sev_counts[s] += 1

        summary = {
            "total_issues": len(all_issues),
            **sev_counts,
            "seo_plugin": overview.get("seo_plugin", "unknown"),
            "entities_audited": int(on_page_data.get("entities_audited", 0)),
            "media_audited": int(media_data.get("total_media", 0)),
            "missing_alt_count": int(media_data.get("missing_alt_count", 0)),
            "orphan_pages_count": int(links_data.get("orphan_count", 0)),
            "cannibalization_count": len(cannibalization_data),
            "gsc_strike_distance_count": int(
                (gsc_quick_wins_data.get("summary") or {}).get("strike_distance_count", 0)
            ),
            **({"target_not_found": True} if target_not_found else {}),
        }

        report_cls = _svc_attr("SeoAuditReport", SeoAuditReport)
        report = report_cls(
            audit_id=_svc_attr("new_seo_id", new_seo_id)("seoa"),
            site_id=site.id,
            market=mkt,
            scope=clean_scope,
            score=score,
            grade=grade,
            summary=summary,
            issues=all_issues,
            technical=technical_data,
            on_page=on_page_data,
            media=media_data,
            links=links_data,
            cannibalization=cannibalization_data,
            data_sources=list(dict.fromkeys(data_sources)),
            gsc_note=gsc_note_text,
            gsc_status=gsc_status_data,
            gsc_quick_wins=gsc_quick_wins_data,
            parity=parity_data,
            deep_crawl=deep_crawl_data,
        )
        payload = report.to_dict()
        self.store.save_audit(payload)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_audit_run",
            target=site.id,
            target_id=report.audit_id,
            details={"scope": clean_scope, "market": mkt, "score": score, "issues": len(all_issues)},
        )
        return {"ok": True, **payload}

    def get_audit(self, audit_id: str) -> dict[str, Any] | None:
        return self.store.get_audit(audit_id)

    def list_audits(self, site_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self.store.list_audits(site_id=site_id, limit=limit)

    def _fetch_gsc_quick_wins_internal(
        self,
        site: Site,
        *,
        market: str | None = None,
        entities: list[dict[str, Any]] | None = None,
        entities_loader: Callable[[], list[dict[str, Any]]] | None = None,
        days: int = 28,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Lazily load ``ecom_ops.integrations.gsc`` and compute quick-wins (mock-safe)."""
        mock = _svc_attr("is_mock_mode", is_mock_mode)()
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        eff_mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        status_info: dict[str, Any]
        rows: list[dict[str, Any]] = []

        try:
            from ecom_ops.integrations import gsc as gsc_mod

            if hasattr(gsc_mod, "gsc_status"):
                try:
                    status_info = dict(
                        gsc_mod.gsc_status(site_url=site.canonical_url, market=eff_mkt)
                    )
                except TypeError:
                    status_info = dict(gsc_mod.gsc_status())
            else:
                status_info = {}
            try:
                client = gsc_mod.gsc_client_from_env(
                    use_mock=mock,
                    site_url=site.canonical_url,
                    market=eff_mkt,
                )
            except TypeError:
                client = gsc_mod.gsc_client_from_env(use_mock=mock)
            resp = client.query_search_analytics(
                site_url=site.canonical_url,
                market=eff_mkt,
                days=int(days),
                row_limit=100,
            )
            if isinstance(resp, dict) and resp.get("ok"):
                rows = list(resp.get("rows") or [])
                status_info.setdefault("mode", resp.get("mode", "mock" if mock else "live"))
                status_info.setdefault("property_url", resp.get("property_url", site.canonical_url))
                status_info.setdefault("connected", status_info.get("mode") == "live")
            else:
                status_info.setdefault("mode", "mock" if mock else "live")
                status_info.setdefault("connected", False)
                if isinstance(resp, dict) and resp.get("error"):
                    status_info["error"] = str(resp["error"])
        except Exception as exc:
            if mock:
                origin = site.canonical_url.rstrip("/") or "https://mock-shop.example.test"
                status_info = {
                    "connected": False,
                    "mode": "mock",
                    "property_url": f"{origin}/",
                    "note": "Mock GSC-data (fallback)",
                }
                rows = [
                    {
                        "query": "trådløs carplay skjerm",
                        "page": f"{origin}/produkt/carplay-skarm-pro/",
                        "clicks": 38,
                        "impressions": 1450,
                        "ctr": 0.0262,
                        "position": 6.4,
                    },
                    {
                        "query": "trådløs carplay skjerm",
                        "page": f"{origin}/guide/montera-carplay/",
                        "clicks": 11,
                        "impressions": 620,
                        "ctr": 0.0177,
                        "position": 9.8,
                    },
                    {
                        "query": "apple carplay adapter bil",
                        "page": f"{origin}/produkt/carplay-adapter-mini/",
                        "clicks": 14,
                        "impressions": 890,
                        "ctr": 0.0157,
                        "position": 5.2,
                    },
                    {
                        "query": "montere carplay i eldre bil",
                        "page": f"{origin}/guide/montera-carplay/",
                        "clicks": 22,
                        "impressions": 1100,
                        "ctr": 0.02,
                        "position": 8.1,
                    },
                ]
            else:
                status_info = {
                    "connected": False,
                    "mode": "unavailable",
                    "property_url": site.canonical_url,
                    "error": str(exc)[:160],
                }
                rows = []

        resolved_entities: list[dict[str, Any]]
        if entities is not None:
            resolved_entities = entities
        elif rows and entities_loader is not None:
            resolved_entities = entities_loader()
        else:
            resolved_entities = []

        analysis = _svc_attr("analyze_gsc_quick_wins", analyze_gsc_quick_wins)(
            rows, entities=resolved_entities
        )
        return status_info, analysis

    def get_gsc_quick_wins(
        self,
        site_id: str,
        *,
        days: int = 28,
        actor: str = "jonatan",
        market: str | None = None,
    ) -> dict[str, Any]:
        """Return read-only GSC strike-distance, low-CTR, and query cannibalization opportunities."""
        _svc_attr("require_seo_read", require_seo_read)(actor)
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        gsc_status_data, analysis = self._fetch_gsc_quick_wins_internal(
            site,
            market=mkt,
            entities_loader=lambda: self._load_entities_and_media(
                site, market=mkt, limit=50
            )[1],
            days=days,
        )
        return {
            "ok": True,
            "site_id": site.id,
            "market": mkt,
            "days": int(days),
            "gsc_status": gsc_status_data,
            "strike_distance": analysis["strike_distance"],
            "low_ctr": analysis["low_ctr"],
            "cannibalization": analysis["cannibalization"],
            "summary": analysis["summary"],
        }

    def _run_deep_crawl_internal(
        self,
        site: Site,
        *,
        max_pages: int = 10,
        market: str = "no",
        fetcher: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        mock = _svc_attr("is_mock_mode", is_mock_mode)()
        fetch_res_fn = _svc_attr("fetch_public_seo_resource", fetch_public_seo_resource)
        expand_fn = _svc_attr("expand_sitemap_index", expand_sitemap_index)
        crawl_fn = _svc_attr("crawl_site_pages", crawl_site_pages)

        origin = site.canonical_url.rstrip("/")
        sitemap_urls: list[str] = []
        sm_issues: list[dict[str, Any]] = []
        for candidate in (f"{origin}/sitemap_index.xml", f"{origin}/sitemap.xml", f"{origin}/wp-sitemap.xml"):
            if fetcher is not None:
                sm_res = fetcher(candidate)
            else:
                sm_res = fetch_res_fn(
                    candidate,
                    use_mock=mock,
                    site_id=site.id,
                    market=market,
                )
            if isinstance(sm_res, dict) and sm_res.get("ok") and sm_res.get("text"):
                expanded = expand_fn(
                    str(sm_res["text"]),
                    max_children=5,
                    fetcher=fetcher,
                    use_mock=mock,
                    site_id=site.id,
                    market=market,
                    sitemap_url=candidate,
                )
                sm_issues.extend(expanded.get("issues") or [])
                if expanded.get("urls"):
                    sitemap_urls = list(expanded["urls"])
                    break

        if not sitemap_urls:
            sitemap_urls = [f"{origin}/"]

        crawl_res = crawl_fn(
            sitemap_urls,
            max_pages=max_pages,
            fetcher=fetcher,
            use_mock=mock,
            site_id=site.id,
            market=market,
        )
        all_issues = sm_issues + list(crawl_res.get("issues") or [])
        summary = dict(crawl_res.get("summary") or {})
        summary["sitemap_urls_found"] = len(sitemap_urls)
        summary["total_issues"] = len(all_issues)
        return {
            "ok": True,
            "site_id": site.id,
            "sitemap_urls": sitemap_urls,
            "crawled": crawl_res["crawled"],
            "issues": all_issues,
            "summary": summary,
        }

    def run_deep_crawl(
        self,
        site_id: str,
        *,
        max_pages: int = 10,
        actor: str = "jonatan",
        market: str | None = None,
        fetcher: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Expand XML sitemap index and crawl up to ``max_pages`` URLs for status, redirect, and noindex/canonical issues."""
        actor_obj = _svc_attr("require_seo_read", require_seo_read)(actor)
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        res = self._run_deep_crawl_internal(site, max_pages=max_pages, market=mkt, fetcher=fetcher)
        res["market"] = mkt
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_deep_crawl_run",
            target=site.id,
            details={"crawled": len(res["crawled"]), "issues": len(res["issues"])},
        )
        return res

    def _run_nordic_parity_internal(
        self,
        site: Site,
        *,
        market_pages: dict[str, Any] | None = None,
        site_ids: dict[str, str] | None = None,
        market_map: MarketSyncMap | None = None,
    ) -> dict[str, Any]:
        parity_fn = _svc_attr("audit_nordic_parity_matrix", audit_nordic_parity_matrix)
        translations_map: dict[str, dict[str, str]] | None = None
        if market_map is not None and hasattr(market_map, "export_hreflang_map"):
            exported = market_map.export_hreflang_map(key_format="short")
            if exported:
                translations_map = exported

        if market_pages is not None:
            result = parity_fn(market_pages, translations=translations_map)
            return {"ok": True, "site_id": site.id, **result}

        if site_ids:
            pages_map: dict[str, list[dict[str, Any]]] = {}
            entity_key_by_site_obj: dict[tuple[str, str, str], str] = {}
            if market_map is not None and hasattr(market_map, "list_mappings"):
                for mrow in market_map.list_mappings():
                    gkey = (
                        f"sku:{mrow['sku'].lower()}"
                        if mrow.get("sku")
                        else f"{mrow['source_type']}:{mrow['source_id']}"
                    )
                    entity_key_by_site_obj[
                        (mrow["source_site_id"], mrow["source_type"], str(mrow["source_id"]))
                    ] = gkey
                    entity_key_by_site_obj[
                        (mrow["target_site_id"], mrow["source_type"], str(mrow["target_id"]))
                    ] = gkey

            for raw_mkt, sid in site_ids.items():
                mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt)
                mkt_site = self._resolve_site(str(sid), market=mkt)
                _ov, entities, _media, _cats, _srcs = self._load_entities_and_media(
                    mkt_site, market=mkt, limit=200, object_type="all"
                )
                bucket: list[dict[str, Any]] = []
                for ent in entities:
                    otype = str(ent.get("object_type") or "")
                    oid = str(ent.get("object_id") or "")
                    mapped_key = entity_key_by_site_obj.get((mkt_site.id, otype, oid), "")
                    page_row: dict[str, Any] = {
                        "url": str(ent.get("url") or ""),
                        "slug": str(ent.get("slug") or ""),
                        "title": str(ent.get("title") or ""),
                        "meta_title": str(ent.get("meta_title") or ""),
                        "meta_description": str(ent.get("meta_description") or ""),
                        "text": str(ent.get("excerpt") or ""),
                    }
                    if mapped_key:
                        page_row["key"] = mapped_key
                    if ent.get("price_currency"):
                        page_row["price_currency"] = str(ent["price_currency"])
                    bucket.append(page_row)
                pages_map[mkt] = bucket

            result = parity_fn(pages_map, translations=translations_map)
            return {"ok": True, "site_id": site.id, "site_ids": dict(site_ids), **result}

        pages_map: dict[str, list[dict[str, Any]]]
        if _svc_attr("is_mock_mode", is_mock_mode)():
            mock_fixtures_fn = _svc_attr("mock_technical_fixtures", mock_technical_fixtures)
            fx_home = mock_fixtures_fn(site_id=site.id, market="no", path="/")
            fx_prod = mock_fixtures_fn(
                site_id=site.id, market="no", path="/produkt/carplay-skarm-pro/"
            )
            pages_map = {
                "se": [
                    {
                        "key": "/",
                        "url": "https://azom.se/",
                        "html": fx_home["nordic_pages"]["https://azom.se/"],
                        "price_currency": "SEK",
                    },
                    {
                        "key": "/produkt/carplay-skarm-pro",
                        "url": "https://azom.se/produkt/carplay-skarm-pro/",
                        "title": "Azom CarPlay Skärm Pro – Köp online",
                        "price_currency": "SEK",
                        "html": fx_prod["nordic_pages"]["https://azom.se/produkt/carplay-skarm-pro/"],
                    },
                ],
                "no": [
                    {
                        "key": "/",
                        "url": "https://azom.no/",
                        "html": fx_home["nordic_pages"]["https://azom.no/"],
                        "price_currency": "NOK",
                    },
                    {
                        "key": "/produkt/carplay-skarm-pro",
                        "url": "https://azom.no/produkt/carplay-skarm-pro/",
                        "title": "Azom CarPlay Skjerm Pro – Rask levering",
                        "text": "Köp trådløs CarPlay med fraktfritt tilbud.",
                        "price_currency": "NOK",
                    },
                ],
                "dk": [
                    {
                        "key": "/",
                        "url": "https://azom.dk/",
                        "html": fx_home["nordic_pages"]["https://azom.dk/"],
                        "price_currency": "DKK",
                    },
                ],
            }
        else:
            # Live mode: fetch homepage + hreflang alternates across configured/linked Nordic markets
            fetch_res_fn = _svc_attr("fetch_public_seo_resource", fetch_public_seo_resource)
            analyze_html_fn = _svc_attr("analyze_html_seo", analyze_html_seo)
            pages_map = {}
            home_url = f"{site.canonical_url.rstrip('/')}/"
            home_res = fetch_res_fn(home_url, use_mock=False, site_id=site.id)
            if home_res.get("ok"):
                parsed = analyze_html_fn(
                    home_res["text"],
                    url=home_res.get("final_url") or home_url,
                    response_headers=home_res.get("headers"),
                )
                lang_low = str(parsed.get("html_lang") or "").lower()
                fallback_mkt = (
                    site.resolved_market()
                    if hasattr(site, "resolved_market") and callable(site.resolved_market)
                    else ""
                ) or "no"
                primary_mkt = (
                    "se"
                    if lang_low.startswith("sv")
                    else (
                        "dk"
                        if lang_low.startswith("da")
                        else ("no" if lang_low.startswith(("nb", "nn", "no")) else fallback_mkt)
                    )
                )
                pages_map.setdefault(primary_mkt, []).append(
                    {"key": "/", "url": home_res.get("final_url") or home_url, "html": home_res["text"]}
                )
                for hl in (parsed.get("hreflang") or [])[:5]:
                    hl_code = str(hl.get("hreflang") or "").lower()
                    hl_url = str(hl.get("href") or "").strip()
                    if not hl_url.startswith("https://") or hl_code == "x-default":
                        continue
                    target_mkt = (
                        "se"
                        if hl_code.startswith("sv")
                        else ("dk" if hl_code.startswith("da") else ("no" if hl_code.startswith(("nb", "nn", "no")) else ""))
                    )
                    if not target_mkt or target_mkt in pages_map:
                        continue
                    alt_res = fetch_res_fn(hl_url, use_mock=False, site_id=site.id, market=target_mkt)
                    if alt_res.get("ok"):
                        pages_map.setdefault(target_mkt, []).append(
                            {"key": "/", "url": alt_res.get("final_url") or hl_url, "html": alt_res["text"]}
                        )

        result = parity_fn(pages_map, translations=translations_map)
        return {"ok": True, "site_id": site.id, **result}

    def run_nordic_parity(
        self,
        site_id: str,
        *,
        actor: str = "jonatan",
        market_pages: dict[str, Any] | None = None,
        site_ids: dict[str, str] | None = None,
        market_map: MarketSyncMap | None = None,
    ) -> dict[str, Any]:
        """Audit SE/NO/DK market parity (translations, Swedish/Norwegian leaks, currency, hreflang)."""
        actor_obj = _svc_attr("require_seo_read", require_seo_read)(actor)
        site = self._resolve_site(site_id)
        res = self._run_nordic_parity_internal(
            site,
            market_pages=market_pages,
            site_ids=site_ids,
            market_map=market_map,
        )
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_nordic_parity_run",
            target=site.id,
            details={"markets": res["markets"], "issues": len(res["issues"])},
        )
        return res

    @staticmethod
    def _issue_fingerprint(issue: dict[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(issue.get("code") or ""),
            str(issue.get("target_type") or ""),
            str(issue.get("target_id") or ""),
            str(issue.get("url") or "").rstrip("/"),
        )

    def diff_audits(
        self,
        site_id: str,
        *,
        latest_audit_id: str | None = None,
        previous_audit_id: str | None = None,
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Compare two persisted audits for a site and report score delta, new issues, and resolved issues."""
        _svc_attr("require_seo_read", require_seo_read)(actor)
        clean_sid = str(site_id or "").strip().lower()

        latest: dict[str, Any] | None = None
        previous: dict[str, Any] | None = None

        if latest_audit_id:
            latest = self.store.get_audit(latest_audit_id)
        if previous_audit_id:
            previous = self.store.get_audit(previous_audit_id)

        if latest is None or previous is None:
            history = self.store.list_audits(site_id=clean_sid, limit=30)
            if latest is None:
                site_scoped = [a for a in history if a.get("scope") == "site"]
                latest = site_scoped[0] if site_scoped else (history[0] if history else None)
            if latest is not None and previous is None:
                lid = latest.get("audit_id")
                lscope = latest.get("scope")
                same_scope = [
                    a for a in history if a.get("audit_id") != lid and a.get("scope") == lscope
                ]
                previous = same_scope[0] if same_scope else None

        if latest is None:
            return {
                "ok": True,
                "has_previous": False,
                "latest_id": "",
                "previous_id": None,
                "score_delta": 0,
                "new_issues": [],
                "resolved_issues": [],
                "summary": {
                    "latest_score": None,
                    "previous_score": None,
                    "score_delta": 0,
                    "new_issues_count": 0,
                    "resolved_issues_count": 0,
                },
            }

        if previous is None:
            return {
                "ok": True,
                "has_previous": False,
                "latest_id": str(latest["audit_id"]),
                "previous_id": None,
                "score_delta": 0,
                "new_issues": [],
                "resolved_issues": [],
                "summary": {
                    "latest_score": int(latest.get("score") or 0),
                    "latest_grade": str(latest.get("grade") or ""),
                    "previous_score": None,
                    "score_delta": 0,
                    "new_issues_count": 0,
                    "resolved_issues_count": 0,
                },
            }

        latest_map = {
            self._issue_fingerprint(iss): iss
            for iss in (latest.get("issues") or [])
            if isinstance(iss, dict)
        }
        prev_map = {
            self._issue_fingerprint(iss): iss
            for iss in (previous.get("issues") or [])
            if isinstance(iss, dict)
        }
        new_issues = [iss for fp, iss in latest_map.items() if fp not in prev_map]
        resolved_issues = [iss for fp, iss in prev_map.items() if fp not in latest_map]
        score_delta = int(latest.get("score") or 0) - int(previous.get("score") or 0)

        return {
            "ok": True,
            "has_previous": True,
            "latest_id": str(latest["audit_id"]),
            "previous_id": str(previous["audit_id"]),
            "score_delta": score_delta,
            "new_issues": new_issues,
            "resolved_issues": resolved_issues,
            "summary": {
                "latest_score": int(latest.get("score") or 0),
                "latest_grade": str(latest.get("grade") or ""),
                "previous_score": int(previous.get("score") or 0),
                "previous_grade": str(previous.get("grade") or ""),
                "score_delta": score_delta,
                "new_issues_count": len(new_issues),
                "resolved_issues_count": len(resolved_issues),
            },
        }


__all__ = ["SeoAuditsMixin", "_svc_attr"]
