"""StagingTranslationApplier: fail-closed staging-only, dependency-ordered writer with Change Vault."""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from ecom_ops.i18n.pricing import localize_product_pricing
from ecom_ops.i18n.store import I18nStore, canonical_sha256
from ecom_ops.security import SecurityError, transliterate_nordic_slug
from ecom_ops.seo.market_map import VALID_ENTITY_TYPES, MarketSyncMap
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.registry import load_sites, site_by_id

_log = logging.getLogger("ecom_ops.i18n.applier")


class ProductionWriteRefused(SecurityError):
    """Raised fail-closed whenever an automated i18n apply targets a non-staging site."""


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _path_prefix_for_entity(entity_type: str) -> str:
    et = str(entity_type or "").strip().lower()
    if et == "product":
        return "/produkt/"
    if et in {"category", "product_cat"}:
        return "/produktkategori/"
    if et in {"tag", "product_tag"}:
        return "/produkttag/"
    if et == "wp_category":
        return "/kategori/"
    if et == "wp_tag":
        return "/tag/"
    return "/"


def _new_bridge_change_id() -> str:
    return f"chg-{uuid.uuid4().hex[:12]}"


def _batch_failed_ids(resp: Any, requested_ids: set[str]) -> set[str]:
    """Per-item batch validation: Woo can return HTTP 200 with per-item errors.

    An id is failed when its row carries ``error`` or when a returned
    ``update`` list does not confirm it at all.
    """
    if not isinstance(resp, dict):
        return set()
    update_rows = resp.get("update")
    if not isinstance(update_rows, list):
        return set()
    failed: set[str] = set()
    returned: set[str] = set()
    for row in update_rows:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or "")
        if rid:
            returned.add(rid)
        if row.get("error"):
            failed.add(rid or "?")
    failed |= {rid for rid in requested_ids if rid not in returned}
    return failed


class StagingTranslationApplier:
    """Applies translated i18n job items to a staging mirror in dependency order with Change Vault."""

    def __init__(
        self,
        *,
        store: I18nStore | None = None,
        market_map: MarketSyncMap | None = None,
        ledger: ChangeLedger | None = None,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        seo_service: Any = None,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.registry_path = registry_path
        self.store = store or I18nStore(data_dir=data_dir)
        self.market_map = market_map or MarketSyncMap(data_dir=data_dir)
        self.ledger = ledger or ChangeLedger(data_dir=data_dir)
        self.woo = woo_client
        self.wp = wp_client
        self.bridge = bridge_client
        self.seo = seo_service

    def _resolve_and_verify_staging(self, target_site_id: str, target_site: Any = None) -> Any:
        site = target_site
        if site is None:
            sites = load_sites(self.registry_path, data_dir=self.data_dir)
            site = site_by_id(sites, target_site_id)
        if site is None:
            raise ProductionWriteRefused(
                f"Target site {target_site_id!r} not found in site registry; refusing i18n apply."
            )
        if target_site is not None and str(getattr(site, "id", "") or "") != str(target_site_id):
            raise ProductionWriteRefused(
                f"Target site mismatch: i18n job targets {target_site_id!r} but the "
                f"client/site is {getattr(site, 'id', '?')!r}; refusing apply."
            )
        env = str(getattr(site, "environment", "") or "").strip().lower()
        if env != "staging":
            raise ProductionWriteRefused(
                f"Refusing autonomous i18n apply to non-staging site {site.id!r} (environment={env!r}). "
                "Only staging sites may be written by StagingTranslationApplier."
            )
        return site

    def resolve_target_entity(
        self,
        *,
        source_site_id: str,
        target_site_id: str,
        entity_type: str,
        source_id: str,
        sku: str = "",
    ) -> tuple[str, str | None]:
        """Resolve the target-market entity id for a source entity.

        An existing MarketSyncMap mapping always wins (markets diverge after
        cloning); a conflicting stored SKU is a hard identity conflict. With
        no mapping, the verified-clone identity (same id) is the fallback.
        Returns ``(target_id, error)``.
        """
        existing = self.market_map.get_by_source(
            source_site_id, entity_type, source_id, target_site_id
        )
        if existing is not None:
            target_id = str(existing.get("target_id") or "").strip()
            existing_sku = str(existing.get("sku") or "").strip()
            if sku and existing_sku and sku != existing_sku:
                return "", f"target_identity_conflict:{entity_type}:{source_id}"
            if target_id:
                return target_id, None
        return str(source_id), None

    @staticmethod
    def _enforce_write_gates(*, dry_run: bool) -> None:
        if _env_true("AZOM_WP_DEPLOY_KILL") or _env_true("AZOM_WP_I18N_KILL"):
            raise SecurityError(
                "i18n staging apply blocked by kill switch (AZOM_WP_I18N_KILL / AZOM_WP_DEPLOY_KILL)."
            )
        if not is_mock_mode() and not dry_run and not _env_true("AZOM_WP_I18N_WRITE_ENABLED"):
            raise SecurityError(
                "Live staging i18n apply requires AZOM_WP_I18N_WRITE_ENABLED=1 in process env."
            )

    def _rewrite_link_or_path(
        self,
        raw_url: str,
        *,
        source_site_id: str,
        target_site_id: str,
        source_host: str,
        target_host: str,
    ) -> tuple[str, list[str]]:
        url = str(raw_url or "").strip()
        if not url:
            return url, []
        if url.startswith(("https://", "http://")):
            return self.market_map.rewrite_internal_links(
                url,
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                source_host=source_host,
                target_host=target_host,
            )
        if url.startswith("/"):
            synthetic = f"https://{source_host}{url}"
            rewritten, unresolved = self.market_map.rewrite_internal_links(
                synthetic,
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                source_host=source_host,
                target_host=target_host,
            )
            prefix = f"https://{target_host}"
            if rewritten.startswith(prefix):
                rel = rewritten[len(prefix) :] or "/"
            else:
                rel = url
            # Relative nav links like /handlekurv/ -> /kurv/ or /butikk/ -> /butik/
            common_rel_map = {
                "/handlekurv/": "/kurv/",
                "/handlekurv": "/kurv/",
                "/butikk/": "/butik/",
                "/butikk": "/butik/",
                "/kasse/": "/kasse/",
                "/min-konto/": "/min-konto/",
                "/frakt/": "/fragt-og-levering/",
            }
            if rel in common_rel_map:
                return common_rel_map[rel], []
            if rel != url:
                return rel, []
            return rel, unresolved
        return url, []

    def _is_field_locked(
        self,
        source_site_id: str,
        target_site_id: str,
        entity_type: str,
        source_id: str,
        field_name: str,
    ) -> bool:
        if entity_type not in VALID_ENTITY_TYPES:
            return False
        row = self.market_map.get_by_source(source_site_id, entity_type, source_id, target_site_id)
        if row is None:
            return False
        locks = set(row.get("field_locks") or [])
        return field_name in locks

    def apply_job(
        self,
        job_id: str,
        *,
        actor: str = "oscar",
        target_site: Any = None,
        source_host: str = "azom.no",
        target_host: str = "",
        include_needs_review: bool = False,
        dry_run: bool = False,
        apply_packs: bool = False,
        propose_redirects: bool = True,
    ) -> dict[str, Any]:
        """Apply eligible translated items from ``job_id`` to staging in dependency order."""
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job_not_found", "job_id": job_id}

        source_site_id = str(job["source_site_id"])
        target_site_id = str(job["target_site_id"])
        site = self._resolve_and_verify_staging(target_site_id, target_site=target_site)
        self._enforce_write_gates(dry_run=dry_run)

        resolved_target_host = target_host.strip().lower()
        if not resolved_target_host:
            from urllib.parse import urlparse

            resolved_target_host = (urlparse(str(site.canonical_url or "")).hostname or target_site_id).lower()

        eligible = {"passed", "approved", "tm_hit"}
        if include_needs_review:
            eligible.add("needs_review")

        all_items = self.store.list_items(job_id)
        items: list[dict[str, Any]] = []
        blocked_mandatory_item_ids: list[str] = []
        for it in all_items:
            st = str(it.get("status") or "")
            if st not in eligible:
                continue
            if str(it.get("risk_tier") or "") == "mandatory_100" and not include_needs_review:
                human_approved = st == "approved" or (
                    st in {"tm_hit", "skipped_locked"} and int(it.get("human_locked") or 0) == 1
                )
                if not human_approved:
                    blocked_mandatory_item_ids.append(str(it["item_id"]))
                    continue
            items.append(it)

        batch_id = f"i18nb-{job_id.split('-', 1)[-1]}"
        applied_counts: dict[str, int] = {}
        change_ids: list[str] = []
        unresolved_links: list[str] = []
        redirect_candidates: list[dict[str, Any]] = []
        applied_item_ids: list[str] = []
        failed_item_ids: list[str] = list(blocked_mandatory_item_ids)
        unknown_item_ids: list[str] = []
        skipped_locked = 0
        errors: list[str] = (
            [f"mandatory_review_required:{len(blocked_mandatory_item_ids)}"]
            if blocked_mandatory_item_ids
            else []
        )
        seo_batch_id = ""
        redirect_plan_id = ""

        def _bump(key: str, count: int = 1) -> None:
            applied_counts[key] = applied_counts.get(key, 0) + count

        def _ctx(it: dict[str, Any]) -> dict[str, Any]:
            try:
                raw = json.loads(it.get("context_json") or "{}")
                return raw if isinstance(raw, dict) else {}
            except json.JSONDecodeError:
                return {}

        # Index items by entity_type
        by_type: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            by_type.setdefault(str(it["entity_type"]), []).append(it)

        # ------------------------------------------------------------------ #
        # STEP 1: Taxonomies & Attributes (commit translated slugs to MarketSyncMap FIRST)
        # ------------------------------------------------------------------ #
        if self.woo is not None:
            # Woo categories
            cat_groups: dict[str, list[dict[str, Any]]] = {}
            for it in by_type.get("category", []):
                cat_groups.setdefault(str(it["source_entity_id"]), []).append(it)
            for cid, citems in cat_groups.items():
                fields: dict[str, Any] = {}
                src_slug = ""
                for it in citems:
                    fp = str(it["field_path"])
                    c = _ctx(it)
                    src_slug = src_slug or str(c.get("source_slug") or "")
                    if self._is_field_locked(source_site_id, target_site_id, "product_cat", cid, fp):
                        skipped_locked += 1
                        continue
                    fields[fp] = str(it["translated_text"] or "")
                if "name" in fields and not self._is_field_locked(
                    source_site_id, target_site_id, "product_cat", cid, "slug"
                ):
                    dst_slug = transliterate_nordic_slug(fields["name"], max_len=120)
                    if dst_slug:
                        fields["slug"] = dst_slug
                if not fields:
                    continue
                target_cid, resolve_err = self.resolve_target_entity(
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entity_type="product_cat",
                    source_id=cid,
                )
                if resolve_err:
                    errors.append(f"woo_category_{cid}:{resolve_err}")
                    failed_item_ids.extend(str(x["item_id"]) for x in citems)
                    continue
                if not dry_run and hasattr(self.woo, "update_product_category"):
                    try:
                        self.woo.update_product_category(target_cid, fields)
                    except Exception as exc:
                        errors.append(f"woo_category_{target_cid}:{type(exc).__name__}")
                        continue
                dst_slug = str(fields.get("slug") or src_slug)
                if not dry_run:
                    self.market_map.upsert_mapping(
                        source_site_id=source_site_id,
                        target_site_id=target_site_id,
                        source_type="product_cat",
                        source_id=cid,
                        target_id=target_cid,
                        source_slug=src_slug,
                        target_slug=dst_slug,
                        source_sha256=canonical_sha256(fields),
                        status="translated",
                    )
                if src_slug and dst_slug and src_slug != dst_slug:
                    redirect_candidates.append(
                        {
                            "op": "upsert",
                            "source": f"/produkt-kategori/{src_slug}/",
                            "target": f"/produktkategori/{dst_slug}/",
                            "status_code": 301,
                        }
                    )
                _bump("woo_categories")
                applied_item_ids.extend(str(x["item_id"]) for x in citems)

            # Woo tags
            tag_groups: dict[str, list[dict[str, Any]]] = {}
            for it in by_type.get("tag", []):
                tag_groups.setdefault(str(it["source_entity_id"]), []).append(it)
            for tid, titems in tag_groups.items():
                fields = {}
                src_slug = ""
                for it in titems:
                    fp = str(it["field_path"])
                    src_slug = src_slug or str(_ctx(it).get("source_slug") or "")
                    if self._is_field_locked(source_site_id, target_site_id, "product_tag", tid, fp):
                        skipped_locked += 1
                        continue
                    fields[fp] = str(it["translated_text"] or "")
                if "name" in fields and not self._is_field_locked(
                    source_site_id, target_site_id, "product_tag", tid, "slug"
                ):
                    dst_slug = transliterate_nordic_slug(fields["name"], max_len=120)
                    if dst_slug:
                        fields["slug"] = dst_slug
                if not fields:
                    continue
                target_tid, resolve_err = self.resolve_target_entity(
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entity_type="product_tag",
                    source_id=tid,
                )
                if resolve_err:
                    errors.append(f"woo_tag_{tid}:{resolve_err}")
                    failed_item_ids.extend(str(x["item_id"]) for x in titems)
                    continue
                if not dry_run and hasattr(self.woo, "update_product_tag"):
                    try:
                        self.woo.update_product_tag(target_tid, fields)
                    except Exception as exc:
                        errors.append(f"woo_tag_{target_tid}:{type(exc).__name__}")
                        continue
                if not dry_run:
                    self.market_map.upsert_mapping(
                        source_site_id=source_site_id,
                        target_site_id=target_site_id,
                        source_type="product_tag",
                        source_id=tid,
                        target_id=target_tid,
                        source_slug=src_slug,
                        target_slug=str(fields.get("slug") or src_slug),
                        status="translated",
                    )
                _bump("woo_tags")
                applied_item_ids.extend(str(x["item_id"]) for x in titems)

            # Global attributes (preserve pa_* slug)
            for it in by_type.get("attribute", []):
                aid = str(it["source_entity_id"])
                name_val = str(it["translated_text"] or "").strip()
                if not name_val:
                    continue
                if not dry_run and hasattr(self.woo, "update_product_attribute"):
                    try:
                        self.woo.update_product_attribute(aid, {"name": name_val})
                    except Exception as exc:
                        errors.append(f"woo_attr_{aid}:{type(exc).__name__}")
                        continue
                _bump("woo_attributes")
                applied_item_ids.append(str(it["item_id"]))

            # Global attribute terms (preserve term slug so variation bindings remain intact)
            for it in by_type.get("attribute_term", []):
                c = _ctx(it)
                aid = str(c.get("attribute_id") or str(it["source_entity_id"]).split(":", 1)[0])
                tid = str(c.get("term_id") or str(it["source_entity_id"]).split(":", 1)[-1])
                name_val = str(it["translated_text"] or "").strip()
                if not name_val:
                    continue
                if not dry_run and hasattr(self.woo, "update_attribute_term"):
                    try:
                        self.woo.update_attribute_term(aid, tid, {"name": name_val})
                    except Exception as exc:
                        errors.append(f"woo_attr_term_{aid}_{tid}:{type(exc).__name__}")
                        continue
                _bump("woo_attribute_terms")
                applied_item_ids.append(str(it["item_id"]))

        # WP blog categories & tags
        if self.wp is not None:
            for etype, method_name, surface in (
                ("wp_category", "update_category", "wp_categories"),
                ("wp_tag", "update_tag", "wp_tags"),
            ):
                groups: dict[str, list[dict[str, Any]]] = {}
                for it in by_type.get(etype, []):
                    groups.setdefault(str(it["source_entity_id"]), []).append(it)
                for tid, titems in groups.items():
                    kwargs: dict[str, Any] = {}
                    src_slug = ""
                    for it in titems:
                        fp = str(it["field_path"])
                        src_slug = src_slug or str(_ctx(it).get("source_slug") or "")
                        if self._is_field_locked(source_site_id, target_site_id, etype, tid, fp):
                            skipped_locked += 1
                            continue
                        kwargs[fp] = str(it["translated_text"] or "")
                    if "name" in kwargs and not self._is_field_locked(
                        source_site_id, target_site_id, etype, tid, "slug"
                    ):
                        dst_slug = transliterate_nordic_slug(kwargs["name"], max_len=120)
                        if dst_slug:
                            kwargs["slug"] = dst_slug
                    if not kwargs:
                        continue
                    if not dry_run and hasattr(self.wp, method_name):
                        try:
                            getattr(self.wp, method_name)(tid, **kwargs)
                        except Exception as exc:
                            errors.append(f"{surface}_{tid}:{type(exc).__name__}")
                            continue
                    _bump(surface)
                    applied_item_ids.extend(str(x["item_id"]) for x in titems)

        # ------------------------------------------------------------------ #
        # STEP 2A: Pre-commit canonical product & page/post slugs to MarketSyncMap
        # so ALL Wave 2/3/4 internal link rewrites resolve the final Danish slugs!
        # ------------------------------------------------------------------ #
        prod_groups: dict[str, list[dict[str, Any]]] = {}
        for it in by_type.get("product", []):
            prod_groups.setdefault(str(it["source_entity_id"]), []).append(it)

        prod_slugs: dict[str, tuple[str, str]] = {}
        prod_target_ids: dict[str, str] = {}
        for pid, pitems in prod_groups.items():
            src_slug = ""
            name_val = ""
            sku = ""
            for it in pitems:
                c = _ctx(it)
                src_slug = src_slug or str(c.get("source_slug") or "")
                sku = sku or str(it.get("sku") or "")
                if str(it["field_path"]) == "name":
                    name_val = str(it["translated_text"] or "").strip()
            existing = self.market_map.get_by_source(
                source_site_id, "product", pid, target_site_id
            )
            slug_locked = self._is_field_locked(
                source_site_id, target_site_id, "product", pid, "slug"
            )
            if slug_locked and existing and existing.get("target_slug"):
                dst_slug = str(existing["target_slug"])
            elif name_val:
                dst_slug = transliterate_nordic_slug(name_val, max_len=120) or src_slug
            else:
                dst_slug = str((existing or {}).get("target_slug") or src_slug)
            prod_slugs[pid] = (src_slug, dst_slug)
            target_pid, resolve_err = self.resolve_target_entity(
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                entity_type="product",
                source_id=pid,
                sku=sku,
            )
            if resolve_err:
                errors.append(f"woo_product_{pid}:{resolve_err}")
                failed_item_ids.extend(str(x["item_id"]) for x in pitems)
                prod_target_ids[pid] = ""
                continue
            prod_target_ids[pid] = target_pid
            if not dry_run:
                self.market_map.upsert_mapping(
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    source_type="product",
                    source_id=pid,
                    target_id=target_pid,
                    sku=sku,
                    source_slug=src_slug,
                    source_url=f"https://{source_host}/produkt/{src_slug}/" if src_slug else "",
                    target_slug=dst_slug,
                    target_url=f"https://{resolved_target_host}/produkt/{dst_slug}/" if dst_slug else "",
                    status="mapped",
                )
            if src_slug and dst_slug and not dry_run:
                self.market_map.upsert_hreflang_group(
                    f"product:{sku or pid}",
                    {
                        "nb-NO": f"https://{source_host}/produkt/{src_slug}/",
                        "da-DK": f"https://{resolved_target_host}/produkt/{dst_slug}/",
                    },
                )
                if src_slug != dst_slug:
                    redirect_candidates.append(
                        {
                            "op": "upsert",
                            "source": f"/produkt/{src_slug}/",
                            "target": f"/produkt/{dst_slug}/",
                            "status_code": 301,
                        }
                    )

        wp_doc_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for etype in ("page", "post", "legal_page"):
            for it in by_type.get(etype, []):
                c = _ctx(it)
                real_type = str(c.get("wp_entity_type") or ("page" if etype == "legal_page" else etype))
                wp_doc_groups.setdefault((real_type, str(it["source_entity_id"])), []).append(it)

        wp_doc_slugs: dict[tuple[str, str], tuple[str, str]] = {}
        wp_target_ids: dict[tuple[str, str], str] = {}
        for (real_type, eid), ditems in wp_doc_groups.items():
            src_slug = ""
            title_val = ""
            for it in ditems:
                c = _ctx(it)
                src_slug = src_slug or str(c.get("source_slug") or "")
                if str(it["field_path"]) == "title":
                    title_val = str(it["translated_text"] or "").strip()
            existing = self.market_map.get_by_source(
                source_site_id, real_type, eid, target_site_id
            )
            slug_locked = self._is_field_locked(
                source_site_id, target_site_id, real_type, eid, "slug"
            )
            if slug_locked and existing and existing.get("target_slug"):
                dst_slug = str(existing["target_slug"])
            elif title_val:
                dst_slug = transliterate_nordic_slug(title_val, max_len=120) or src_slug
            else:
                dst_slug = str((existing or {}).get("target_slug") or src_slug)
            wp_doc_slugs[(real_type, eid)] = (src_slug, dst_slug)
            target_eid, resolve_err = self.resolve_target_entity(
                source_site_id=source_site_id,
                target_site_id=target_site_id,
                entity_type=real_type,
                source_id=eid,
            )
            if resolve_err:
                errors.append(f"wp_{real_type}_{eid}:{resolve_err}")
                failed_item_ids.extend(str(x["item_id"]) for x in ditems)
                wp_target_ids[(real_type, eid)] = ""
                continue
            wp_target_ids[(real_type, eid)] = target_eid
            if not dry_run:
                self.market_map.upsert_mapping(
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    source_type=real_type,
                    source_id=eid,
                    target_id=target_eid,
                    source_slug=src_slug,
                    source_url=f"https://{source_host}/{src_slug}/" if src_slug else "",
                    target_slug=dst_slug,
                    target_url=f"https://{resolved_target_host}/{dst_slug}/" if dst_slug else "",
                    status="mapped",
                )
            if src_slug and dst_slug and not dry_run:
                self.market_map.upsert_hreflang_group(
                    f"{real_type}:{eid}",
                    {
                        "nb-NO": f"https://{source_host}/{src_slug}/",
                        "da-DK": f"https://{resolved_target_host}/{dst_slug}/",
                    },
                )
                if src_slug != dst_slug:
                    redirect_candidates.append(
                        {
                            "op": "upsert",
                            "source": f"/{src_slug}/",
                            "target": f"/{dst_slug}/",
                            "status_code": 301,
                        }
                    )

        # ------------------------------------------------------------------ #
        # STEP 2B: Apply Woo Products (batch_products + Omnibus pricing + Change Vault)
        # ------------------------------------------------------------------ #
        if self.woo is not None and prod_groups:
            batch_updates: list[dict[str, Any]] = []
            prod_before_map: dict[str, dict[str, Any]] = {}
            prod_item_map: dict[str, list[str]] = {}
            for pid, pitems in prod_groups.items():
                target_pid = prod_target_ids.get(pid, pid)
                if not target_pid:
                    continue  # identity conflict already reported in STEP 2A
                patch: dict[str, Any] = {
                    "id": int(target_pid) if target_pid.isdigit() else target_pid
                }
                custom_attrs: dict[int, dict[str, Any]] = {}
                used_ids: list[str] = []
                for it in pitems:
                    fp = str(it["field_path"])
                    val = str(it["translated_text"] or "")
                    if fp == "pricing":
                        if self._is_field_locked(
                            source_site_id, target_site_id, "product", pid, "regular_price"
                        ):
                            skipped_locked += 1
                            continue
                        try:
                            pdata = json.loads(val) if val.strip().startswith("{") else {}
                        except json.JSONDecodeError:
                            pdata = {}
                        if not pdata:
                            c = _ctx(it)
                            res = localize_product_pricing(
                                {
                                    "regular_price": c.get("regular_price", ""),
                                    "sale_price": c.get("sale_price", ""),
                                }
                            )
                            pdata = res.to_dict()
                        if pdata.get("regular_price"):
                            patch["regular_price"] = str(pdata["regular_price"])
                        if (
                            ("sale_price" in pdata and str(pdata.get("sale_price") or "") == "")
                            or pdata.get("sale_stripped_by_omnibus")
                        ):
                            patch["sale_price"] = ""
                        used_ids.append(str(it["item_id"]))
                        continue

                    if fp.startswith("custom_attr:"):
                        c = _ctx(it)
                        aidx = int(c.get("attr_index") or 0)
                        entry = custom_attrs.setdefault(aidx, {"options": {}})
                        if ":option:" in fp:
                            oidx = int(c.get("option_index") or 0)
                            entry["options"][oidx] = val
                        else:
                            entry["name"] = val
                        used_ids.append(str(it["item_id"]))
                        continue

                    if self._is_field_locked(source_site_id, target_site_id, "product", pid, fp):
                        skipped_locked += 1
                        continue
                    if fp in {"short_description", "description"} and val:
                        val, unres = self.market_map.rewrite_internal_links(
                            val,
                            source_site_id=source_site_id,
                            target_site_id=target_site_id,
                            source_host=source_host,
                            target_host=resolved_target_host,
                        )
                        unresolved_links.extend(unres)
                    patch[fp] = val
                    used_ids.append(str(it["item_id"]))

                _src_s, dst_s = prod_slugs.get(pid, ("", ""))
                if dst_s and "name" in patch and not self._is_field_locked(
                    source_site_id, target_site_id, "product", pid, "slug"
                ):
                    patch["slug"] = dst_s

                before_snap: dict[str, Any] = {}
                if hasattr(self.woo, "get_product"):
                    try:
                        before_snap = dict(self.woo.get_product(target_pid) or {})
                    except Exception as exc:
                        _log.debug("woo_get_product_before_failed pid=%s err=%s", pid, type(exc).__name__)
                        before_snap = {}

                if custom_attrs and before_snap:
                    orig_attrs = [dict(a) for a in (before_snap.get("attributes") or []) if isinstance(a, dict)]
                    for aidx, upd in custom_attrs.items():
                        if 0 <= aidx < len(orig_attrs):
                            if "name" in upd:
                                orig_attrs[aidx]["name"] = upd["name"]
                            if upd["options"]:
                                opts = list(orig_attrs[aidx].get("options") or [])
                                for oidx, oval in upd["options"].items():
                                    if 0 <= oidx < len(opts):
                                        opts[oidx] = oval
                                orig_attrs[aidx]["options"] = opts
                    patch["attributes"] = orig_attrs

                if len(patch) > 1:
                    batch_updates.append(patch)
                    prod_before_map[pid] = before_snap
                    prod_item_map[pid] = used_ids

            if batch_updates:
                target_to_source = {
                    str(prod_target_ids.get(src_pid, src_pid)): src_pid
                    for src_pid in prod_item_map
                }
                applied_patches: list[dict[str, Any]] = []
                if dry_run:
                    applied_patches = list(batch_updates)
                else:
                    try:
                        resp = self.woo.batch_products(update=batch_updates, allow_empty=True)
                        failed_ids = _batch_failed_ids(
                            resp, {str(patch["id"]) for patch in batch_updates}
                        )
                        for patch in batch_updates:
                            if str(patch["id"]) in failed_ids:
                                src_pid = target_to_source.get(str(patch["id"]), str(patch["id"]))
                                errors.append(f"woo_product_{patch['id']}:batch_item_rejected")
                                failed_item_ids.extend(prod_item_map.get(src_pid, []))
                            else:
                                applied_patches.append(patch)
                    except Exception:
                        for single_patch in batch_updates:
                            try:
                                resp = self.woo.batch_products(update=[single_patch], allow_empty=True)
                                if str(single_patch["id"]) in _batch_failed_ids(
                                    resp, {str(single_patch["id"])}
                                ):
                                    src_pid = target_to_source.get(
                                        str(single_patch["id"]), str(single_patch["id"])
                                    )
                                    errors.append(f"woo_product_{single_patch['id']}:batch_item_rejected")
                                    failed_item_ids.extend(prod_item_map.get(src_pid, []))
                                    continue
                                applied_patches.append(single_patch)
                            except Exception as single_exc:
                                src_pid = target_to_source.get(
                                    str(single_patch["id"]), str(single_patch["id"])
                                )
                                failed_item_ids.extend(prod_item_map.get(src_pid, []))
                                errors.append(
                                    f"woo_product_{single_patch.get('id')}:{type(single_exc).__name__}"
                                )
                    # Readback: only confirmed patches count as applied.
                    if hasattr(self.woo, "get_product"):
                        confirmed: list[dict[str, Any]] = []
                        for patch in applied_patches:
                            src_pid = target_to_source.get(str(patch["id"]), str(patch["id"]))
                            try:
                                actual = dict(self.woo.get_product(str(patch["id"])) or {})
                            except Exception:
                                actual = {}
                            mismatch = False
                            for key in ("name", "slug", "regular_price", "sale_price"):
                                if key in patch and str(actual.get(key) or "") != str(patch.get(key) or ""):
                                    mismatch = True
                                    break
                            if mismatch:
                                errors.append(f"woo_product_{patch['id']}:readback_mismatch")
                                failed_item_ids.extend(prod_item_map.get(src_pid, []))
                            else:
                                confirmed.append(patch)
                        applied_patches = confirmed
                for patch in applied_patches:
                    target_pid_applied = str(patch["id"])
                    pid = target_to_source.get(target_pid_applied, target_pid_applied)
                    if not dry_run:
                        before_data = {
                            k: prod_before_map.get(pid, {}).get(k)
                            for k in patch
                            if k != "id"
                        }
                        after_data = {k: v for k, v in patch.items() if k != "id"}
                        chg = self.ledger.record_change(
                            site_id=site.id,
                            environment=site.environment,
                            category="product",
                            transport="woo_rest",
                            actor=actor,
                            summary=f"i18n DK product #{target_pid_applied}",
                            target_ref=f"product:{target_pid_applied}",
                            before_data=before_data,
                            after_data=after_data,
                            metadata={
                                "job_id": job_id,
                                "product_id": target_pid_applied,
                                "source_product_id": pid,
                            },
                            batch_id=batch_id,
                        )
                        change_ids.append(chg["change_id"])
                    if not dry_run:
                        self.market_map.record_translation(
                            source_site_id,
                            "product",
                            pid,
                            target_site_id,
                            target_slug=str(patch.get("slug") or prod_slugs.get(pid, ("", ""))[1]),
                            source_sha256=canonical_sha256(patch),
                            status="translated",
                        )
                    _bump("woo_products")
                    applied_item_ids.extend(prod_item_map.get(pid, []))

        # Woo variations
        if self.woo is not None and by_type.get("variation"):
            var_by_prod: dict[str, dict[str, dict[str, Any]]] = {}
            var_item_ids: list[str] = []
            var_items_by_key: dict[tuple[str, str], list[str]] = {}
            for it in by_type["variation"]:
                c = _ctx(it)
                pid = str(c.get("product_id") or str(it["source_entity_id"]).split(":", 1)[0])
                vid = str(c.get("variation_id") or str(it["source_entity_id"]).split(":", 1)[-1])
                vpatch = var_by_prod.setdefault(pid, {}).setdefault(
                    vid, {"id": int(vid) if vid.isdigit() else vid}
                )
                fp = str(it["field_path"])
                val = str(it["translated_text"] or "")
                if fp == "pricing":
                    try:
                        pdata = json.loads(val) if val.strip().startswith("{") else {}
                    except json.JSONDecodeError:
                        pdata = {}
                    if pdata.get("regular_price"):
                        vpatch["regular_price"] = str(pdata["regular_price"])
                    if (
                        ("sale_price" in pdata and str(pdata.get("sale_price") or "") == "")
                        or pdata.get("sale_stripped_by_omnibus")
                    ):
                        vpatch["sale_price"] = ""
                else:
                    val, unres = self.market_map.rewrite_internal_links(
                        val,
                        source_site_id=source_site_id,
                        target_site_id=target_site_id,
                        source_host=source_host,
                        target_host=resolved_target_host,
                    )
                    unresolved_links.extend(unres)
                    vpatch[fp] = val
                var_item_ids.append(str(it["item_id"]))
                var_items_by_key.setdefault((pid, vid), []).append(str(it["item_id"]))

            for pid, vmap in var_by_prod.items():
                updates = [v for v in vmap.values() if len(v) > 1]
                if not updates:
                    continue
                target_pid, resolve_err = self.resolve_target_entity(
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    entity_type="product",
                    source_id=pid,
                )
                if resolve_err or not target_pid:
                    errors.append(f"woo_variations_{pid}:{resolve_err or 'unresolved_target'}")
                    for vid_key in vmap:
                        failed_item_ids.extend(var_items_by_key.get((pid, vid_key), []))
                    continue
                if dry_run:
                    _bump("woo_variations", len(updates))
                    applied_item_ids.extend(
                        iid
                        for vid_key in vmap
                        for iid in var_items_by_key.get((pid, vid_key), [])
                    )
                    continue
                if hasattr(self.woo, "batch_product_variations"):
                    before_vars: dict[str, dict[str, Any]] = {}
                    if hasattr(self.woo, "list_product_variations"):
                        try:
                            for vrow in self.woo.list_product_variations(target_pid) or []:
                                before_vars[str((vrow or {}).get("id") or "")] = dict(vrow or {})
                        except Exception:
                            before_vars = {}
                    try:
                        resp = self.woo.batch_product_variations(target_pid, update=updates)
                    except Exception as exc:
                        # The write may or may not have landed: never claim it.
                        errors.append(f"woo_variations_{target_pid}:{type(exc).__name__}")
                        for vid_key in vmap:
                            unknown_item_ids.extend(var_items_by_key.get((pid, vid_key), []))
                        continue
                    failed_vids = _batch_failed_ids(resp, {str(v["id"]) for v in updates})
                    for vpatch_row in updates:
                        vid_key = str(vpatch_row["id"])
                        item_ids = var_items_by_key.get((pid, vid_key), [])
                        if vid_key in failed_vids:
                            errors.append(f"woo_variation_{vid_key}:batch_item_rejected")
                            failed_item_ids.extend(item_ids)
                            continue
                        before_var = {
                            k: before_vars.get(vid_key, {}).get(k)
                            for k in vpatch_row
                            if k != "id"
                        }
                        after_var = {k: v for k, v in vpatch_row.items() if k != "id"}
                        chg = self.ledger.record_change(
                            site_id=site.id,
                            environment=site.environment,
                            category="product_variation",
                            transport="woo_rest",
                            actor=actor,
                            summary=f"i18n DK variation #{vid_key} (product #{target_pid})",
                            target_ref=f"product:{target_pid}:variation:{vid_key}",
                            before_data=before_var,
                            after_data=after_var,
                            metadata={
                                "job_id": job_id,
                                "product_id": target_pid,
                                "variation_id": vid_key,
                                "source_product_id": pid,
                            },
                            batch_id=batch_id,
                        )
                        change_ids.append(chg["change_id"])
                        applied_item_ids.extend(item_ids)
                    _bump(
                        "woo_variations",
                        sum(1 for v in updates if str(v["id"]) not in failed_vids),
                    )
                else:
                    applied_item_ids.extend(
                        iid
                        for vid_key in vmap
                        for iid in var_items_by_key.get((pid, vid_key), [])
                    )
                    _bump("woo_variations", len(updates))

        # ------------------------------------------------------------------ #
        # STEP 2C: Apply WP Pages & Posts (with link rewrite + Change Vault)
        # ------------------------------------------------------------------ #
        if self.wp is not None and wp_doc_groups:
            for (real_type, eid), ditems in wp_doc_groups.items():
                kwargs: dict[str, Any] = {}
                used_ids: list[str] = []
                for it in ditems:
                    fp = str(it["field_path"])
                    if self._is_field_locked(source_site_id, target_site_id, real_type, eid, fp):
                        skipped_locked += 1
                        continue
                    val = str(it["translated_text"] or "")
                    if fp in {"content", "excerpt"} and val:
                        val, unres = self.market_map.rewrite_internal_links(
                            val,
                            source_site_id=source_site_id,
                            target_site_id=target_site_id,
                            source_host=source_host,
                            target_host=resolved_target_host,
                        )
                        unresolved_links.extend(unres)
                    kwargs[fp] = val
                    used_ids.append(str(it["item_id"]))

                _src_s, dst_s = wp_doc_slugs.get((real_type, eid), ("", ""))
                if dst_s and "title" in kwargs and not self._is_field_locked(
                    source_site_id, target_site_id, real_type, eid, "slug"
                ):
                    kwargs["slug"] = dst_s
                if not kwargs:
                    continue

                target_eid = wp_target_ids.get((real_type, eid), eid)
                if not target_eid:
                    continue  # identity conflict already reported in STEP 2A
                before_doc: dict[str, Any] = {}
                getter = self.wp.get_page if real_type == "page" else self.wp.get_post
                updater = self.wp.update_page if real_type == "page" else self.wp.update_post
                try:
                    raw_obj = getter(target_eid, context="edit")
                    raw_dict = raw_obj.raw if hasattr(raw_obj, "raw") and isinstance(raw_obj.raw, dict) else {}
                    before_doc = {
                        "page_id" if real_type == "page" else "post_id": int(target_eid) if target_eid.isdigit() else target_eid,
                        "title": getattr(raw_obj, "title", ""),
                        "content": (raw_dict.get("content") or {}).get("raw")
                        or (raw_dict.get("content") or {}).get("rendered")
                        or "",
                        "slug": raw_dict.get("slug") or "",
                    }
                except Exception as exc:
                    _log.debug("wp_get_before_failed type=%s id=%s err=%s", real_type, eid, type(exc).__name__)
                    before_doc = {"page_id" if real_type == "page" else "post_id": int(target_eid) if target_eid.isdigit() else target_eid}

                if not dry_run:
                    try:
                        updater(target_eid, **kwargs)
                    except Exception as exc:
                        errors.append(f"wp_{real_type}_{target_eid}:{type(exc).__name__}")
                        continue
                    after_doc = {**before_doc, **kwargs}
                    chg = self.ledger.record_change(
                        site_id=site.id,
                        environment=site.environment,
                        category="page" if real_type == "page" else "post",
                        transport="wp_rest",
                        actor=actor,
                        summary=f"i18n DK {real_type} #{target_eid}",
                        target_ref=f"{real_type}:{target_eid}",
                        before_data=before_doc,
                        after_data=after_doc,
                        metadata={
                            "job_id": job_id,
                            f"{real_type}_id": int(target_eid) if target_eid.isdigit() else target_eid,
                            f"source_{real_type}_id": eid,
                        },
                        batch_id=batch_id,
                    )
                    change_ids.append(chg["change_id"])
                if not dry_run:
                    self.market_map.record_translation(
                        source_site_id,
                        real_type,
                        eid,
                        target_site_id,
                        target_slug=dst_s,
                        source_sha256=canonical_sha256(kwargs),
                        status="translated",
                    )
                _bump("wp_pages" if real_type == "page" else "wp_posts")
                applied_item_ids.extend(used_ids)

        # ------------------------------------------------------------------ #
        # STEP 3: Bridge Elementor, Site Strings, Packs & Gettext .po Catalogs
        # ------------------------------------------------------------------ #
        if self.bridge is not None:
            # 3A: Elementor patches grouped per post_id (incl. elementor_library!)
            el_by_post: dict[int, list[dict[str, Any]]] = {}
            for it in [*by_type.get("elementor", []), *by_type.get("elementor_link", [])]:
                c = _ctx(it)
                pid = int(c.get("post_id") or it["source_entity_id"])
                el_by_post.setdefault(pid, []).append(it)

            for pid, eitems in el_by_post.items():
                patches: list[dict[str, Any]] = []
                before_sha = ""
                for it in eitems:
                    c = _ctx(it)
                    before_sha = before_sha or str(c.get("before_sha256") or "")
                    val = str(it["translated_text"] or it["source_text"] or "")
                    if c.get("rewrite_link_only") or str(c.get("field") or "") == "link.url":
                        val, unres = self._rewrite_link_or_path(
                            str(it["source_text"] or ""),
                            source_site_id=source_site_id,
                            target_site_id=target_site_id,
                            source_host=source_host,
                            target_host=resolved_target_host,
                        )
                        unresolved_links.extend(unres)
                    else:
                        val, unres = self.market_map.rewrite_internal_links(
                            val,
                            source_site_id=source_site_id,
                            target_site_id=target_site_id,
                            source_host=source_host,
                            target_host=resolved_target_host,
                        )
                        unresolved_links.extend(unres)
                    patch_row: dict[str, Any] = {
                        "node_id": str(c.get("node_id") or ""),
                        "field": str(c.get("field") or ""),
                        "value": val,
                    }
                    if c.get("path"):
                        patch_row["path"] = str(c["path"])
                    if c.get("repeater_id"):
                        patch_row["repeater_id"] = str(c["repeater_id"])
                    if patch_row["node_id"] and patch_row["field"]:
                        patches.append(patch_row)

                if not patches:
                    continue
                # Refresh current before_sha256 from staging before apply to avoid stale digest
                try:
                    cur = self.bridge.i18n_elementor_get(post_id=pid)
                    if isinstance(cur, dict) and cur.get("before_sha256"):
                        before_sha = str(cur["before_sha256"])
                except Exception as exc:
                    _log.debug("bridge_elementor_get_refresh_failed pid=%s err=%s", pid, type(exc).__name__)
                bridge_cid = _new_bridge_change_id()
                try:
                    res = self.bridge.i18n_elementor_apply(
                        change_id=bridge_cid,
                        post_id=pid,
                        patches=patches,
                        expected_before_sha256=before_sha,
                        dry_run=dry_run,
                    )
                except Exception as exc:
                    errors.append(f"elementor_{pid}:{type(exc).__name__}")
                    continue
                if not isinstance(res, dict) or not res.get("ok"):
                    errors.append(f"elementor_{pid}:{(res or {}).get('error_code', 'apply_failed')}")
                    continue
                if not dry_run:
                    chg = self.ledger.record_change(
                        site_id=site.id,
                        environment=site.environment,
                        category="i18n_elementor",
                        transport="bridge",
                        actor=actor,
                        summary=f"i18n DK Elementor post #{pid} ({len(patches)} patches)",
                        target_ref=f"elementor:{pid}",
                        before_data={"post_id": pid, "before_sha256": before_sha},
                        after_data={
                            "post_id": pid,
                            "bridge_change_id": bridge_cid,
                            "after_sha256": str(res.get("after_sha256") or ""),
                            "patches_applied": len(patches),
                        },
                        metadata={"job_id": job_id, "bridge_change_id": bridge_cid, "post_id": pid},
                        batch_id=batch_id,
                    )
                    change_ids.append(chg["change_id"])
                _bump("elementor", len(patches))
                applied_item_ids.extend(str(x["item_id"]) for x in eitems)

            # 3B: Site strings (menus, widgets, theme_mods, fse_templates, woo_emails, seo_globals, woo_store_strings)
            ss_items = [
                it
                for et in ("navigation", "footer", "woo_email", "seo_template", "site_string", "site_string_link")
                for it in by_type.get(et, [])
            ]
            if ss_items and hasattr(self.bridge, "i18n_site_strings_apply"):
                ss_updates: list[dict[str, Any]] = []
                for it in ss_items:
                    c = _ctx(it)
                    sc = str(c.get("site_string_scope") or "").strip().lower()
                    if not sc:
                        continue
                    val = str(it["translated_text"] or it["source_text"] or "")
                    if c.get("rewrite_link_only") or str(c.get("field") or "") == "url":
                        val, unres = self._rewrite_link_or_path(
                            str(it["source_text"] or ""),
                            source_site_id=source_site_id,
                            target_site_id=target_site_id,
                            source_host=source_host,
                            target_host=resolved_target_host,
                        )
                        unresolved_links.extend(unres)
                    else:
                        val, unres = self.market_map.rewrite_internal_links(
                            val,
                            source_site_id=source_site_id,
                            target_site_id=target_site_id,
                            source_host=source_host,
                            target_host=resolved_target_host,
                        )
                        unresolved_links.extend(unres)
                    upd: dict[str, Any] = {"scope": sc, "value": val}
                    for k in ("id", "post_id", "option", "instance_id", "key", "field"):
                        if k in c and c[k] not in (None, ""):
                            upd[k] = c[k]
                    ss_updates.append(upd)

                if ss_updates:
                    chunk_size = 200
                    all_ss_ok = True
                    for offset in range(0, len(ss_updates), chunk_size):
                        chunk_upds = ss_updates[offset : offset + chunk_size]
                        before_sha = ""
                        try:
                            snap = self.bridge.i18n_site_strings_get(scope="all")
                            if isinstance(snap, dict) and snap.get("before_sha256"):
                                before_sha = str(snap["before_sha256"])
                        except Exception as exc:
                            _log.debug("bridge_site_strings_refresh_failed err=%s", type(exc).__name__)
                        bridge_cid = _new_bridge_change_id()
                        try:
                            res = self.bridge.i18n_site_strings_apply(
                                change_id=bridge_cid,
                                scope="all",
                                updates=chunk_upds,
                                expected_before_sha256=before_sha,
                                dry_run=dry_run,
                            )
                        except Exception as exc:
                            errors.append(f"site_strings:{type(exc).__name__}")
                            all_ss_ok = False
                            break
                        if isinstance(res, dict) and res.get("ok"):
                            if not dry_run:
                                chg = self.ledger.record_change(
                                    site_id=site.id,
                                    environment=site.environment,
                                    category="i18n_site_strings",
                                    transport="bridge",
                                    actor=actor,
                                    summary=f"i18n DK site strings ({len(chunk_upds)} updates)",
                                    target_ref="site_strings:all",
                                    before_data={"scope": "all", "before_sha256": before_sha},
                                    after_data={
                                        "scope": "all",
                                        "bridge_change_id": bridge_cid,
                                        "after_sha256": str(res.get("after_sha256") or ""),
                                        "updates_count": len(chunk_upds),
                                    },
                                    metadata={"job_id": job_id, "bridge_change_id": bridge_cid, "scope": "all"},
                                    batch_id=batch_id,
                                )
                                change_ids.append(chg["change_id"])
                            _bump("site_strings", len(chunk_upds))
                        else:
                            errors.append(f"site_strings:{(res or {}).get('error_code', 'apply_failed')}")
                            all_ss_ok = False
                            break
                    if all_ss_ok:
                        applied_item_ids.extend(str(x["item_id"]) for x in ss_items)

            # 3C: Language packs install (optional)
            if apply_packs and hasattr(self.bridge, "i18n_packs_install"):
                try:
                    pres = self.bridge.i18n_packs_install(
                        locale="da_DK",
                        pack_type="core",
                        switch_locale=True,
                        dry_run=dry_run,
                    )
                    if isinstance(pres, dict) and pres.get("ok"):
                        _bump("language_packs")
                except Exception as exc:
                    errors.append(f"language_packs:{type(exc).__name__}")

            # 3D: Gettext .po catalogs
            for it in by_type.get("gettext_po", []):
                c = _ctx(it)
                scope = str(c.get("catalog_scope") or "loco_theme")
                domain = str(c.get("domain") or "twentytwentyfive")
                locale = str(c.get("locale") or "da_DK")
                po_val = str(it["translated_text"] or "")
                if not po_val.strip():
                    continue
                before_sha = ""
                try:
                    cur = self.bridge.i18n_catalog_get(scope=scope, domain=domain, locale=locale, fmt="po")
                    if isinstance(cur, dict) and cur.get("before_sha256"):
                        before_sha = str(cur["before_sha256"])
                except Exception as exc:
                    _log.debug("bridge_catalog_refresh_failed domain=%s err=%s", domain, type(exc).__name__)
                bridge_cid = _new_bridge_change_id()
                try:
                    res = self.bridge.i18n_catalog_apply(
                        change_id=bridge_cid,
                        scope=scope,
                        domain=domain,
                        locale=locale,
                        po_content=po_val,
                        expected_before_sha256=before_sha,
                        dry_run=dry_run,
                    )
                except Exception as exc:
                    errors.append(f"gettext_po_{domain}:{type(exc).__name__}")
                    continue
                if isinstance(res, dict) and res.get("ok"):
                    if not dry_run:
                        chg = self.ledger.record_change(
                            site_id=site.id,
                            environment=site.environment,
                            category="i18n_catalog",
                            transport="bridge",
                            actor=actor,
                            summary=f"i18n DK catalog {scope}/{domain} ({locale})",
                            target_ref=f"catalog:{scope}:{domain}:{locale}",
                            before_data={"scope": scope, "domain": domain, "locale": locale, "before_sha256": before_sha},
                            after_data={
                                "scope": scope,
                                "domain": domain,
                                "locale": locale,
                                "bridge_change_id": bridge_cid,
                                "after_sha256": str(res.get("after_sha256") or ""),
                            },
                            metadata={
                                "job_id": job_id,
                                "bridge_change_id": bridge_cid,
                                "scope": scope,
                                "domain": domain,
                                "locale": locale,
                            },
                            batch_id=batch_id,
                        )
                        change_ids.append(chg["change_id"])
                    _bump("gettext_catalogs")
                    applied_item_ids.append(str(it["item_id"]))
                else:
                    errors.append(f"gettext_po_{domain}:{(res or {}).get('error_code', 'apply_failed')}")

        # ------------------------------------------------------------------ #
        # STEP 4: SEO Meta, Media Alt & 301 Redirects via SeoStudioService
        # ------------------------------------------------------------------ #
        seo_batch_items: list[dict[str, Any]] = []
        seo_item_ids: list[str] = []

        # Group seo_meta items per (target_type, target_id, taxonomy)
        seo_grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
        for it in by_type.get("seo_meta", []):
            c = _ctx(it)
            ttype = str(c.get("target_type") or "")
            tid = str(c.get("target_id") or "")
            tax = str(c.get("taxonomy") or "")
            fld = str(c.get("seo_field") or "")
            val = str(it["translated_text"] or "").strip()
            if not (ttype and tid and fld and val):
                continue
            if fld == "canonical":
                val, unres = self.market_map.rewrite_internal_links(
                    val,
                    source_site_id=source_site_id,
                    target_site_id=target_site_id,
                    source_host=source_host,
                    target_host=resolved_target_host,
                )
                unresolved_links.extend(unres)
            bucket = seo_grouped.setdefault((ttype, tid, tax), {})
            bucket[fld] = val
            seo_item_ids.append(str(it["item_id"]))

        for (ttype, tid, tax), fields in seo_grouped.items():
            entry: dict[str, Any] = {
                "fix_type": "seo_meta",
                "target_type": ttype,
                "target_id": int(tid) if tid.isdigit() else tid,
                "proposed": fields,
                "summary": f"i18n DK SEO {ttype} #{tid}",
            }
            if ttype == "term":
                entry["taxonomy"] = tax or "product_cat"
            seo_batch_items.append(entry)

        # Group media_alt items per media_id
        media_grouped: dict[str, dict[str, Any]] = {}
        for it in by_type.get("media_alt", []):
            mid = str(it["source_entity_id"])
            fp = str(it["field_path"])
            val = str(it["translated_text"] or "").strip()
            if not (mid and fp and val):
                continue
            media_grouped.setdefault(mid, {})[fp] = val
            seo_item_ids.append(str(it["item_id"]))

        for mid, mfields in media_grouped.items():
            seo_batch_items.append(
                {
                    "fix_type": "media_alt",
                    "target_type": "media",
                    "target_id": int(mid) if mid.isdigit() else mid,
                    "proposed": mfields,
                    "summary": f"i18n DK media #{mid}",
                }
            )

        if self.seo is not None and seo_batch_items:
            if not dry_run:
                seo_chunk_size = 50
                seo_all_ok = True
                for offset in range(0, len(seo_batch_items), seo_chunk_size):
                    chunk = seo_batch_items[offset : offset + seo_chunk_size]
                    try:
                        prop = self.seo.propose_batch_items(
                            site.id,
                            items=chunk,
                            market="dk",
                            summary=f"i18n DK SEO & media ({job_id}) [{offset // seo_chunk_size + 1}]",
                            actor=actor,
                            source_ref=job_id,
                        )
                        if isinstance(prop, dict) and prop.get("ok"):
                            b = prop["batch"]
                            seo_batch_id = str(b["batch_id"])
                            app = self.seo.apply_batch(
                                site.id,
                                seo_batch_id,
                                expected_sha256=str(b["plan_sha256"]),
                                actor=actor,
                            )
                            if isinstance(app, dict) and app.get("ok"):
                                change_ids.extend(list(app.get("change_ids") or []))
                                _bump("seo_and_media", int(app.get("applied_count") or len(chunk)))
                            else:
                                errors.append(f"seo_batch_apply:{(app or {}).get('error_class', 'failed')}")
                                seo_all_ok = False
                                break
                    except Exception as exc:
                        errors.append(f"seo_batch:{type(exc).__name__}")
                        seo_all_ok = False
                        break
                if seo_all_ok:
                    applied_item_ids.extend(seo_item_ids)
            else:
                _bump("seo_and_media", len(seo_batch_items))

        # Optional 301 redirects for changed slugs
        if propose_redirects and self.seo is not None and redirect_candidates and hasattr(self.seo, "propose_redirects"):
            dedup_rules: list[dict[str, Any]] = []
            seen_src: set[str] = set()
            for r in redirect_candidates:
                s = str(r["source"])
                if s not in seen_src and s.rstrip("/") != str(r["target"]).rstrip("/"):
                    seen_src.add(s)
                    dedup_rules.append(r)
            if dedup_rules and not dry_run:
                try:
                    rprop = self.seo.propose_redirects(
                        site.id,
                        rules=dedup_rules[:100],
                        mode="merge",
                        market="dk",
                        summary=f"i18n NO->DK slug redirects ({job_id})",
                        actor=actor,
                    )
                    if isinstance(rprop, dict) and rprop.get("ok"):
                        rplan = rprop["plan"]
                        redirect_plan_id = str(rplan["plan_id"])
                        rapp = self.seo.apply_redirects(
                            site.id,
                            redirect_plan_id,
                            expected_sha256=str(rplan["plan_sha256"]),
                            actor=actor,
                        )
                        if isinstance(rapp, dict) and rapp.get("ok"):
                            if rapp.get("change_id"):
                                change_ids.append(str(rapp["change_id"]))
                            _bump("redirects", len(dedup_rules))
                        else:
                            errors.append(f"seo_redirects_apply:{(rapp or {}).get('error_class', 'failed')}")
                except Exception as exc:
                    errors.append(f"seo_redirects:{type(exc).__name__}")
            elif dedup_rules and dry_run:
                _bump("redirects", len(dedup_rules))

        # Mark applied items in I18nStore (only confirmed writes are applied;
        # rejected batch items fail, timed-out writes stay outcome_unknown).
        if not dry_run:
            _failed_set = set(failed_item_ids)
            _unknown_set = set(unknown_item_ids)
            for iid in dict.fromkeys(applied_item_ids):
                if iid not in _failed_set and iid not in _unknown_set:
                    self.store.update_item(iid, status="applied")
            for iid in dict.fromkeys(failed_item_ids):
                self.store.update_item(iid, status="failed")
            for iid in dict.fromkeys(unknown_item_ids):
                self.store.update_item(iid, status="outcome_unknown")
            if applied_item_ids or failed_item_ids or unknown_item_ids:
                self.store.recompute_job_counts(job_id)

        dedup_unresolved = list(dict.fromkeys(unresolved_links))
        return {
            "ok": len(errors) == 0,
            "job_id": job_id,
            "site_id": site.id,
            "environment": site.environment,
            "dry_run": dry_run,
            "batch_id": batch_id,
            "applied_counts": applied_counts,
            "applied_items_count": len(
                [
                    iid
                    for iid in dict.fromkeys(applied_item_ids)
                    if iid not in set(failed_item_ids) and iid not in set(unknown_item_ids)
                ]
            ),
            "failed_item_ids": list(dict.fromkeys(failed_item_ids)),
            "unknown_item_ids": list(dict.fromkeys(unknown_item_ids)),
            "change_ids": change_ids,
            "seo_batch_id": seo_batch_id,
            "redirect_plan_id": redirect_plan_id,
            "unresolved_source_links": dedup_unresolved,
            "skipped_locked": skipped_locked,
            "errors": errors,
        }
