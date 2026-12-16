"""Fix-plan (``seom-*``) and batch fix-plan (``seob-*``) propose/apply/vault mixin for ``SeoStudioService``."""

from __future__ import annotations

import hmac
import inspect
import logging
import sqlite3
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ecom_ops import clock as wall_clock
from ecom_ops.audit import log_action
from ecom_ops.rbac import AccessDenied
from ecom_ops.seo.constants import VALID_FIX_TYPES, VALID_TARGET_TYPES
from ecom_ops.seo.models import (
    SeoFixBatch,
    SeoFixPlan,
    canonical_sha256,
    new_seo_id,
    normalize_market,
    utc_now_iso,
)
from ecom_ops.seo.planner import draft_batch_fix_items
from ecom_ops.seo.policy import (
    FIX_PLAN_TTL_HOURS,
    require_seo_apply,
    require_seo_propose,
    seo_write_allowed,
)
from ecom_ops.seo.service_audits import _svc_attr
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks, hold_site

if TYPE_CHECKING:
    from ecom_ops.wp_ops.models import Site

_log = logging.getLogger("ecom_ops.seo.proposals")


class TargetNotFound(ValueError):
    """Raised fail-closed when a live SEO fix target cannot be found."""


_BRIDGE_META_FIELDS: frozenset[str] = frozenset(
    {
        "meta_title",
        "meta_description",
        "focus_keyphrase",
        "canonical",
        "robots",
        "og_title",
        "og_description",
        "schema_type",
        "slug",
        "title",
        "excerpt",
    }
)
_BRIDGE_MEDIA_FIELDS: frozenset[str] = frozenset({"alt_text", "title", "caption", "description"})
_WOO_PRODUCT_CONTENT_FIELDS: frozenset[str] = frozenset(
    {"name", "description", "short_description", "slug"}
)
_WP_POST_CONTENT_FIELDS: frozenset[str] = frozenset({"title", "content", "excerpt", "slug"})
_SCHEMA_FIELDS: frozenset[str] = frozenset({"schema_type", "schema_json"})
_NUMERIC_TARGET_TYPES: frozenset[str] = frozenset({"product", "page", "post", "media", "term"})

_ENTITY_SNAPSHOT_KEYS: tuple[str, ...] = (
    "title",
    "slug",
    "excerpt",
    "meta_title",
    "meta_description",
    "focus_keyphrase",
    "canonical",
    "robots",
    "og_title",
    "og_description",
    "schema_type",
)
_MEDIA_SNAPSHOT_KEYS: tuple[str, ...] = ("alt_text", "title", "caption", "description")
_MAX_BRIDGE_LOOKUP_PAGES = 20


def _entity_snapshot_sha256(before: dict[str, Any]) -> str:
    """Hash exact 11 keys matching ``class-seo.php::read_entity_seo_snapshot``."""
    keys = _svc_attr("_ENTITY_SNAPSHOT_KEYS", _ENTITY_SNAPSHOT_KEYS)
    snap = {k: str(before.get(k) or "") for k in keys}
    if not snap["robots"]:
        snap["robots"] = "index,follow"
    return _svc_attr("canonical_sha256", canonical_sha256)(snap)


def _media_snapshot_sha256(before: dict[str, Any]) -> str:
    """Hash exact 4 keys matching ``class-seo.php::read_media_snapshot``."""
    keys = _svc_attr("_MEDIA_SNAPSHOT_KEYS", _MEDIA_SNAPSHOT_KEYS)
    snap = {k: str(before.get(k) or "") for k in keys}
    return _svc_attr("canonical_sha256", canonical_sha256)(snap)


def _allowed_proposed_fields(fix_type: str, target_type: str) -> frozenset[str]:
    bridge_media = _svc_attr("_BRIDGE_MEDIA_FIELDS", _BRIDGE_MEDIA_FIELDS)
    bridge_meta = _svc_attr("_BRIDGE_META_FIELDS", _BRIDGE_META_FIELDS)
    woo_fields = _svc_attr("_WOO_PRODUCT_CONTENT_FIELDS", _WOO_PRODUCT_CONTENT_FIELDS)
    wp_fields = _svc_attr("_WP_POST_CONTENT_FIELDS", _WP_POST_CONTENT_FIELDS)
    schema_fields = _svc_attr("_SCHEMA_FIELDS", _SCHEMA_FIELDS)

    if target_type == "media":
        if fix_type != "media_alt":
            raise ValueError(
                f"fix_type={fix_type!r} is not allowed for target_type='media' (use 'media_alt')"
            )
        return bridge_media
    if fix_type == "media_alt":
        raise ValueError(
            f"fix_type='media_alt' requires target_type='media', got {target_type!r}"
        )
    if target_type == "product":
        if fix_type == "seo_meta":
            return bridge_meta
        if fix_type == "product_seo":
            return bridge_meta | woo_fields
        if fix_type == "schema_jsonld":
            return schema_fields
        raise ValueError(f"fix_type={fix_type!r} is not supported for target_type='product'")
    if target_type in {"page", "post"}:
        if fix_type == "seo_meta":
            return bridge_meta
        if fix_type == "page_seo":
            return bridge_meta | wp_fields
        if fix_type == "schema_jsonld":
            return schema_fields
        raise ValueError(f"fix_type={fix_type!r} is not supported for target_type={target_type!r}")
    if target_type == "term":
        if fix_type == "seo_meta":
            return bridge_meta
        raise ValueError(f"fix_type={fix_type!r} is not supported for target_type='term'")
    if target_type in {"category", "site"}:
        if fix_type == "seo_meta":
            return bridge_meta
        if fix_type == "schema_jsonld":
            return schema_fields
        raise ValueError(f"fix_type={fix_type!r} is not supported for target_type={target_type!r}")
    raise ValueError(f"Unsupported target_type {target_type!r}")


def _write_gate_failure(gate_reason: str) -> tuple[str, str]:
    err_cls = "SeoKillSwitchActive" if "kill" in gate_reason else "SeoWriteDisabled"
    msg = (
        "SEO-skrivningar är stoppade av kill-switch (AZOM_SEO_KILL / AZOM_WP_DEPLOY_KILL)."
        if "kill" in gate_reason
        else "Live SEO-skrivning är avstängd (kräver AZOM_SEO_WRITE_ENABLED=1 i processmiljön)."
    )
    return err_cls, msg


def _finalize_vault_snapshots(
    *,
    is_media: bool,
    target_type: str,
    target_id: str,
    before: dict[str, Any],
    after_data: dict[str, Any],
    ledger_meta: dict[str, Any],
) -> str:
    vault_category = "media_alt" if is_media else "seo_meta"
    int_tid = int(target_id) if target_id.isdigit() else target_id
    if vault_category == "media_alt":
        before.setdefault("media_id", int_tid)
        after_data.setdefault("media_id", int_tid)
        ledger_meta["media_id"] = int_tid
    else:
        before.setdefault("object_type", target_type)
        before.setdefault("object_id", int_tid)
        after_data.setdefault("object_type", target_type)
        after_data.setdefault("object_id", int_tid)
        ledger_meta["object_type"] = target_type
        ledger_meta["object_id"] = int_tid
    return vault_category


_SEO_BATCH_CHUNK_SIZE = 50


def _is_legacy_batch_unsupported(exc: Exception) -> bool:
    """Return True when a Bridge batch endpoint is missing on a legacy v1.2 plugin."""
    if isinstance(exc, (NotImplementedError, AttributeError)):
        return True
    err_code = str(getattr(exc, "error_code", "") or "").lower()
    msg = str(exc).lower()
    return err_code == "rest_no_route" or "rest_no_route" in msg or "404" in msg


def _is_legacy_batch_unsupported_response(res: Any) -> bool:
    if not isinstance(res, dict) or res.get("ok", True):
        return False
    code = str(res.get("error_code") or "").lower()
    err = str(res.get("error") or "").lower()
    return code == "rest_no_route" or "rest_no_route" in err or "404" in err


def _plan_target_writes(
    *,
    fix_type: str,
    target_type: str,
    target_id: str,
    proposed: dict[str, Any],
    has_bridge_meta: bool,
    has_bridge_media: bool,
    has_woo_update: bool,
    has_wp_media_update: bool,
    has_wp_entity_update: bool,
    bridge_media_fields: frozenset[str],
    bridge_meta_fields: frozenset[str],
    woo_content_fields: frozenset[str],
    wp_content_fields: frozenset[str],
    schema_fields: frozenset[str],
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Compute per-transport field splits and validate transport coverage before mutating."""
    if not proposed:
        return None, ("UnsupportedFields", "SEO-fixplanen innehåller inga fält att ändra.")

    is_media = fix_type == "media_alt" or target_type == "media"
    media_fields: dict[str, Any] = {}
    bridge_fields: dict[str, Any] = {}
    bridge_covers_schema_json = False
    woo_fields: dict[str, Any] = {}
    wp_fields: dict[str, Any] = {}

    if is_media:
        if not target_id.isdigit() or int(target_id) <= 0:
            return None, ("UnsupportedFields", f"Ogiltigt numeriskt media-ID: {target_id!r}.")
        media_fields = {k: v for k, v in proposed.items() if k in bridge_media_fields}
        extra_media = sorted(set(proposed) - set(media_fields))
        if extra_media or not media_fields:
            return None, (
                "UnsupportedFields",
                f"Ej stödda mediafält i fixplan: {extra_media or list(proposed)}.",
            )
        if not has_bridge_media and not has_wp_media_update:
            return None, (
                "NoTransportAvailable",
                "Varken Azom Ops Bridge eller WP REST är tillgänglig för media_alt-skrivning.",
            )
    else:
        if target_type not in {"product", "page", "post", "term"} or not target_id.isdigit() or int(target_id) <= 0:
            return None, (
                "UnsupportedFields",
                f"Automatisk skrivning stöds inte för target_type='{target_type}' (target_id='{target_id}').",
            )
        if has_bridge_meta:
            bridge_fields = {k: v for k, v in proposed.items() if k in bridge_meta_fields}
            if (
                "schema_type" not in bridge_fields
                and fix_type == "schema_jsonld"
                and isinstance(proposed.get("schema_json"), dict)
                and str(proposed["schema_json"].get("@type") or "").strip()
            ):
                bridge_fields["schema_type"] = str(proposed["schema_json"]["@type"]).strip()
                bridge_covers_schema_json = True

        remaining = {
            k: v
            for k, v in proposed.items()
            if k not in bridge_fields and not (k == "schema_json" and bridge_covers_schema_json)
        }
        if remaining:
            if target_type == "term":
                return None, (
                    "UnsupportedFields",
                    f"Term-skrivning stöder bara Bridge SEO-meta fält (ej: {', '.join(sorted(remaining))}).",
                )
            if target_type == "product":
                woo_fields = {k: v for k, v in remaining.items() if k in woo_content_fields}
                unmapped = sorted(set(remaining) - set(woo_fields))
                if unmapped:
                    err_cls = (
                        "NoTransportAvailable"
                        if (not has_bridge_meta and set(unmapped) <= (bridge_meta_fields | schema_fields))
                        else "UnsupportedFields"
                    )
                    return None, (
                        err_cls,
                        f"Fält saknar skrivtransport för product: {', '.join(unmapped)}.",
                    )
                if not has_woo_update:
                    return None, (
                        "NoTransportAvailable",
                        "WooCommerce REST-klient är inte tillgänglig för produktskrivning.",
                    )
            else:
                wp_fields = {k: v for k, v in remaining.items() if k in wp_content_fields}
                unmapped = sorted(set(remaining) - set(wp_fields))
                if unmapped:
                    err_cls = (
                        "NoTransportAvailable"
                        if (not has_bridge_meta and set(unmapped) <= (bridge_meta_fields | schema_fields))
                        else "UnsupportedFields"
                    )
                    return None, (
                        err_cls,
                        f"Fält saknar skrivtransport för {target_type}: {', '.join(unmapped)}.",
                    )
                if not has_wp_entity_update:
                    return None, (
                        "NoTransportAvailable",
                        f"WordPress REST-klient är inte tillgänglig för {target_type}-skrivning.",
                    )

        if not bridge_fields and not woo_fields and not wp_fields:
            return None, (
                "NoTransportAvailable",
                "Ingen skrivtransport kunde applicera de föreslagna fälten.",
            )

    return {
        "is_media": is_media,
        "media_fields": media_fields,
        "bridge_fields": bridge_fields,
        "bridge_covers_schema_json": bridge_covers_schema_json,
        "woo_fields": woo_fields,
        "wp_fields": wp_fields,
    }, None


def _proposed_matches_state(proposed: dict[str, Any], cur_state: dict[str, Any]) -> bool:
    """Return True when all proposed SEO/media/content fields match ``cur_state``."""
    if not proposed:
        return False
    for k, val in proposed.items():
        if k not in cur_state and str(val or "") != "":
            return False
        if str(cur_state.get(k) or "") != str(val or ""):
            return False
    return True


def _redirects_match_rules(rules: list[dict[str, Any]], cur_redirects: list[dict[str, Any]]) -> bool:
    """Return True when every proposed redirect rule is present in ``cur_redirects``."""
    if not rules:
        return False
    cur_by_src = {
        str(r.get("source") or ""): r
        for r in cur_redirects
        if isinstance(r, dict) and r.get("source")
    }
    for rule in rules:
        if not isinstance(rule, dict):
            return False
        src = str(rule.get("source") or "")
        cur = cur_by_src.get(src)
        if cur is None:
            return False
        if str(cur.get("target") or "") != str(rule.get("target") or ""):
            return False
        if "status_code" in rule and "status_code" in cur:
            if int(cur["status_code"]) != int(rule["status_code"]):
                return False
    return True


class SeoProposalsMixin:
    """Fix-plan (``seom-*``) and batch fix-plan (``seob-*``) methods."""

    @staticmethod
    def _bridge_lookup_media(bridge: Any, target_id: int) -> dict[str, Any] | None:
        if bridge is None or not hasattr(bridge, "seo_media_inventory"):
            return None
        # Try single-target lookup first (Contract #2), fall back to paginated scan
        try:
            direct = bridge.seo_media_inventory(media_id=target_id, limit=1, page=1)
            if isinstance(direct, dict) and direct.get("ok"):
                for item in direct.get("media") or []:
                    if str(item.get("media_id")) == str(target_id):
                        return item
                if direct.get("total", 0) == 0:
                    return None
        except TypeError:
            pass
        except Exception as exc:
            _log.warning("bridge_lookup_media_direct_failed", extra={"media_id": target_id, "error": str(exc)[:160]})
            return None

        max_pages = _svc_attr("_MAX_BRIDGE_LOOKUP_PAGES", _MAX_BRIDGE_LOOKUP_PAGES)
        for page in range(1, max_pages + 1):
            try:
                mres = bridge.seo_media_inventory(limit=100, page=page)
            except Exception as exc:
                _log.warning("bridge_lookup_media_page_failed", extra={"page": page, "error": str(exc)[:160]})
                return None
            if not isinstance(mres, dict) or not mres.get("ok"):
                return None
            batch = mres.get("media") or []
            for item in batch:
                if str(item.get("media_id")) == str(target_id):
                    return item
            total = int(mres.get("total") or 0)
            if len(batch) < 100 or (total > 0 and page * 100 >= total):
                break
        return None

    @staticmethod
    def _bridge_lookup_entity(
        bridge: Any,
        *,
        target_type: str,
        target_id: int,
        taxonomy: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if bridge is None or not hasattr(bridge, "seo_entities"):
            return None, "yoast"
        obj_filter = target_type if target_type in {"product", "page", "post", "term"} else "all"
        # Try single-target lookup first (Contract #2), fall back to paginated scan
        try:
            extra_kw: dict[str, Any] = {}
            if obj_filter == "term" and taxonomy:
                extra_kw["taxonomy"] = taxonomy
            direct = bridge.seo_entities(
                object_type=obj_filter, object_id=target_id, limit=1, page=1, **extra_kw
            )
            if isinstance(direct, dict) and direct.get("ok"):
                seo_plugin = str(direct.get("seo_plugin") or "yoast")
                for ent in direct.get("entities") or []:
                    ent_type = str(ent.get("object_type") or "")
                    if str(ent.get("object_id")) == str(target_id) and (
                        target_type in {"site", "category"} or ent_type == target_type
                    ):
                        return ent, seo_plugin
                if direct.get("total", 0) == 0:
                    return None, seo_plugin
        except TypeError:
            pass
        except Exception as exc:
            _log.warning(
                "bridge_lookup_entity_direct_failed",
                extra={"target_type": target_type, "target_id": target_id, "error": str(exc)[:160]},
            )
            return None, "yoast"

        last_plugin = "yoast"
        max_pages = _svc_attr("_MAX_BRIDGE_LOOKUP_PAGES", _MAX_BRIDGE_LOOKUP_PAGES)
        for page in range(1, max_pages + 1):
            try:
                page_extra_kw: dict[str, Any] = {}
                if obj_filter == "term" and taxonomy:
                    page_extra_kw["taxonomy"] = taxonomy
                try:
                    eres = bridge.seo_entities(
                        object_type=obj_filter, limit=100, page=page, **page_extra_kw
                    )
                except TypeError:
                    eres = bridge.seo_entities(object_type=obj_filter, limit=100, page=page)
            except Exception as exc:
                _log.warning(
                    "bridge_lookup_entity_page_failed",
                    extra={"target_type": target_type, "page": page, "error": str(exc)[:160]},
                )
                return None, last_plugin
            if not isinstance(eres, dict) or not eres.get("ok"):
                return None, last_plugin
            last_plugin = str(eres.get("seo_plugin") or last_plugin)
            batch = eres.get("entities") or []
            for ent in batch:
                ent_type = str(ent.get("object_type") or "")
                if str(ent.get("object_id")) == str(target_id) and (
                    target_type in {"site", "category"} or ent_type == target_type
                ):
                    return ent, last_plugin
            total = int(eres.get("total") or 0)
            if len(batch) < 100 or (total > 0 and page * 100 >= total):
                break
        return None, last_plugin

    def _capture_rest_content_fields(
        self,
        site: Site,
        *,
        target_type: str,
        target_id: int,
        market: str,
        proposed: dict[str, Any] | None,
        before: dict[str, Any],
    ) -> bool:
        """Populate REST content fields (``name``/``description``/``short_description``/``content``) when proposed or needed."""
        props = proposed or {}
        if target_type == "product" and (
            any(k in props for k in ("name", "description", "short_description")) or not before
        ):
            woo = self._get_woo_client(site, market=market)
            if woo is not None and hasattr(woo, "get_product"):
                try:
                    prod = woo.get_product(target_id)
                    if isinstance(prod, dict) and prod.get("id"):
                        before.setdefault("object_type", "product")
                        before.setdefault("object_id", int(prod["id"]))
                        before["name"] = str(prod.get("name") or before.get("title") or "")
                        before.setdefault("title", before["name"])
                        before.setdefault("slug", str(prod.get("slug") or ""))
                        before["description"] = str(prod.get("description") or "")
                        before["short_description"] = str(prod.get("short_description") or "")
                        return True
                except Exception as exc:
                    _log.warning("capture_woo_product_failed", extra={"target_id": target_id, "error": str(exc)[:160]})
        elif target_type in {"page", "post"} and ("content" in props or not before):
            wp = self._get_wp_client(site, market=market)
            if wp is not None:
                try:
                    post_obj = (
                        wp.get_page(target_id)
                        if target_type == "page" and hasattr(wp, "get_page")
                        else (wp.get_post(target_id) if hasattr(wp, "get_post") else None)
                    )
                    if post_obj is not None and int(getattr(post_obj, "id", 0) or 0) > 0:
                        raw_p = post_obj.raw if isinstance(post_obj.raw, dict) else {}
                        content_obj = raw_p.get("content")
                        content_val = (
                            content_obj.get("raw") or content_obj.get("rendered") or ""
                            if isinstance(content_obj, dict)
                            else str(content_obj or "")
                        )
                        excerpt_obj = raw_p.get("excerpt")
                        excerpt_val = (
                            excerpt_obj.get("raw") or excerpt_obj.get("rendered") or ""
                            if isinstance(excerpt_obj, dict)
                            else str(excerpt_obj or "")
                        )
                        before.setdefault("object_type", target_type)
                        before.setdefault("object_id", int(post_obj.id))
                        before.setdefault("title", str(post_obj.title or ""))
                        before.setdefault("slug", str(raw_p.get("slug") or ""))
                        before.setdefault("excerpt", str(excerpt_val))
                        before["content"] = str(content_val)
                        return True
                except Exception as exc:
                    _log.warning(
                        "capture_wp_content_failed",
                        extra={"target_type": target_type, "target_id": target_id, "error": str(exc)[:160]},
                    )
        return False

    def _fetch_current_target_state(
        self,
        site: Site,
        *,
        fix_type: str,
        target_type: str,
        target_id: str,
        market: str,
        proposed: dict[str, Any] | None = None,
        taxonomy: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Read current before-state & before_sha256 for the target entity/media."""
        bridge = self._get_bridge(site)
        mock_mode = _svc_attr("is_mock_mode", is_mock_mode)()
        target_not_found_cls = _svc_attr("TargetNotFound", TargetNotFound)
        media_sha_fn = _svc_attr("_media_snapshot_sha256", _media_snapshot_sha256)
        entity_sha_fn = _svc_attr("_entity_snapshot_sha256", _entity_snapshot_sha256)
        entity_keys = _svc_attr("_ENTITY_SNAPSHOT_KEYS", _ENTITY_SNAPSHOT_KEYS)

        if fix_type == "media_alt" or target_type == "media":
            mid = int(target_id) if str(target_id).isdigit() else 0
            if mid > 0:
                item = self._bridge_lookup_media(bridge, mid)
                if item is not None:
                    before = {
                        "media_id": int(item["media_id"]),
                        "alt_text": str(item.get("alt_text") or ""),
                        "title": str(item.get("title") or ""),
                        "caption": str(item.get("caption") or ""),
                        "description": str(item.get("description") or ""),
                    }
                    bsha = str(item.get("before_sha256") or media_sha_fn(before))
                    return before, bsha

                # WP REST single-media lookup
                wp = self._get_wp_client(site, market=market)
                if wp is not None and hasattr(wp, "get_media"):
                    try:
                        m = wp.get_media(mid)
                        if isinstance(m, dict) and int(m.get("id") or 0) == mid:
                            def _rendered(val: Any) -> str:
                                if isinstance(val, dict):
                                    return str(val.get("raw") or val.get("rendered") or "")
                                return str(val or "")

                            before = {
                                "media_id": mid,
                                "alt_text": str(m.get("alt_text") or ""),
                                "title": _rendered(m.get("title")),
                                "caption": _rendered(m.get("caption")),
                                "description": _rendered(m.get("description")),
                            }
                            return before, media_sha_fn(before)
                    except Exception as exc:
                        _log.warning("wp_get_media_failed", extra={"media_id": mid, "error": str(exc)[:160]})

            # Mock fixtures strictly gated on is_mock_mode()
            if not mock_mode:
                raise target_not_found_cls(
                    f"TargetNotFound: media:{target_id} hittades inte på '{site.id}' i live-läge."
                )
            fallback_media_fn = _svc_attr("_fallback_mock_media")
            for item in fallback_media_fn(site.canonical_url):
                if str(item.get("media_id")) == str(target_id):
                    before = {
                        "media_id": int(item["media_id"]),
                        "alt_text": str(item.get("alt_text") or ""),
                        "title": str(item.get("title") or ""),
                        "caption": str(item.get("caption") or ""),
                        "description": str(item.get("description") or ""),
                    }
                    return before, str(item.get("before_sha256") or media_sha_fn(before))
            before = {
                "media_id": mid if mid > 0 else target_id,
                "alt_text": "",
                "title": "",
                "caption": "",
                "description": "",
            }
            return before, media_sha_fn(before)

        # Entity SEO meta / product / page / post / term / schema
        obj_int = int(target_id) if str(target_id).isdigit() else 0
        term_tax = (
            (taxonomy or str((proposed or {}).get("taxonomy") or "") or "product_cat").strip().lower()
            if target_type == "term"
            else None
        )
        if obj_int > 0 and target_type in {"product", "page", "post", "term"}:
            ent, seo_plugin = self._bridge_lookup_entity(
                bridge, target_type=target_type, target_id=obj_int,
                taxonomy=term_tax,
            )
            if ent is not None:
                before = {
                    "seo_plugin": seo_plugin,
                    "object_type": str(ent.get("object_type") or target_type),
                    "object_id": int(ent["object_id"]),
                    "title": str(ent.get("title") or ""),
                    "slug": str(ent.get("slug") or ""),
                    "excerpt": str(ent.get("excerpt") or ""),
                    "meta_title": str(ent.get("meta_title") or ""),
                    "meta_description": str(ent.get("meta_description") or ""),
                    "focus_keyphrase": str(ent.get("focus_keyphrase") or ""),
                    "canonical": str(ent.get("canonical") or ""),
                    "robots": str(ent.get("robots") or ""),
                    "og_title": str(ent.get("og_title") or ""),
                    "og_description": str(ent.get("og_description") or ""),
                    "schema_type": str(ent.get("schema_type") or ""),
                }
                if target_type == "term":
                    before["taxonomy"] = str(ent.get("taxonomy") or term_tax or "product_cat")
                self._capture_rest_content_fields(
                    site,
                    target_type=target_type,
                    target_id=obj_int,
                    market=market,
                    proposed=proposed,
                    before=before,
                )
                bsha = str(ent.get("before_sha256") or entity_sha_fn(before))
                return before, bsha

            # Live/mock WP/Woo REST fallback lookup when bridge did not return entity
            rest_before: dict[str, Any] = {}
            if self._capture_rest_content_fields(
                site,
                target_type=target_type,
                target_id=obj_int,
                market=market,
                proposed=proposed,
                before=rest_before,
            ):
                rest_before.setdefault("seo_plugin", "yoast")
                for k in entity_keys:
                    rest_before.setdefault(k, "")
                return rest_before, entity_sha_fn(rest_before)

        if not mock_mode:
            raise target_not_found_cls(
                f"TargetNotFound: {target_type}:{target_id} hittades inte på '{site.id}' i live-läge."
            )

        fallback_entities_fn = _svc_attr("_fallback_mock_entities")
        for ent in fallback_entities_fn(site.canonical_url):
            if str(ent.get("object_id")) == str(target_id):
                before = {
                    "seo_plugin": "yoast",
                    "object_type": str(ent.get("object_type") or target_type),
                    "object_id": int(ent["object_id"]),
                    "title": str(ent.get("title") or ""),
                    "slug": str(ent.get("slug") or ""),
                    "excerpt": str(ent.get("excerpt") or ""),
                    "meta_title": str(ent.get("meta_title") or ""),
                    "meta_description": str(ent.get("meta_description") or ""),
                    "focus_keyphrase": str(ent.get("focus_keyphrase") or ""),
                    "canonical": str(ent.get("canonical") or ""),
                    "robots": str(ent.get("robots") or ""),
                    "og_title": str(ent.get("og_title") or ""),
                    "og_description": str(ent.get("og_description") or ""),
                    "schema_type": str(ent.get("schema_type") or ""),
                }
                if target_type == "term":
                    before["taxonomy"] = str(ent.get("taxonomy") or term_tax or "product_cat")
                if obj_int > 0 and target_type in {"product", "page", "post"}:
                    self._capture_rest_content_fields(
                        site,
                        target_type=target_type,
                        target_id=obj_int,
                        market=market,
                        proposed=proposed,
                        before=before,
                    )
                return before, str(ent.get("before_sha256") or entity_sha_fn(before))

        before = {
            "seo_plugin": "yoast",
            "object_type": target_type,
            "object_id": obj_int if obj_int > 0 else target_id,
            "title": "",
            "slug": "",
            "excerpt": "",
            "meta_title": "",
            "meta_description": "",
            "focus_keyphrase": "",
            "canonical": "",
            "robots": "",
            "og_title": "",
            "og_description": "",
            "schema_type": "",
        }
        if target_type == "term":
            before["taxonomy"] = term_tax or "product_cat"
        return before, entity_sha_fn(before)

    def propose_fix(
        self,
        *,
        site_id: str,
        actor: str,
        fix_type: str,
        target_type: str,
        target_id: str | int,
        proposed: dict[str, Any],
        summary: str = "",
        market: str | None = None,
        taxonomy: str | None = None,
    ) -> dict[str, Any]:
        """Create an immutable, SHA-256-pinned SEO fix plan (``seom-*``) — never executes."""
        actor_obj = _svc_attr("require_seo_propose", require_seo_propose)(actor)
        valid_fixes = _svc_attr("VALID_FIX_TYPES", VALID_FIX_TYPES)
        valid_targets = _svc_attr("VALID_TARGET_TYPES", VALID_TARGET_TYPES)
        numeric_targets = _svc_attr("_NUMERIC_TARGET_TYPES", _NUMERIC_TARGET_TYPES)

        clean_fix = str(fix_type or "").strip().lower()
        if clean_fix not in valid_fixes:
            raise ValueError(f"Invalid fix_type {fix_type!r}. Allowed: {sorted(valid_fixes)}")
        clean_target_type = str(target_type or "").strip().lower()
        if clean_target_type not in valid_targets:
            raise ValueError(
                f"Invalid target_type {target_type!r}. Allowed: {sorted(valid_targets)}"
            )
        if not isinstance(proposed, dict) or not proposed:
            raise ValueError("proposed must be a non-empty dict of fields to change")

        tid = str(target_id).strip()
        if not tid:
            raise ValueError("target_id must not be empty")
        if clean_target_type in numeric_targets:
            if not tid.isdigit() or int(tid) <= 0:
                raise ValueError(
                    f"target_id must be a positive integer for target_type={clean_target_type!r}, got {target_id!r}"
                )

        allowed_fields = _svc_attr("_allowed_proposed_fields", _allowed_proposed_fields)(
            clean_fix, clean_target_type
        )
        disallowed = sorted(k for k in proposed if k not in allowed_fields)
        if disallowed:
            raise ValueError(
                f"Unsupported proposed field(s) {disallowed} for fix_type={clean_fix!r}, "
                f"target_type={clean_target_type!r}. Allowed: {sorted(allowed_fields)}"
            )
        if clean_fix == "schema_jsonld" and "schema_json" in proposed:
            sj = proposed["schema_json"]
            if not isinstance(sj, dict) or not str(sj.get("@type") or "").strip():
                raise ValueError("schema_json must be a JSON object with a non-empty '@type'")

        clean_tax: str | None = None
        if clean_target_type == "term":
            clean_tax = (taxonomy or "product_cat").strip().lower()
            if clean_tax not in {"product_cat", "product_tag"}:
                raise ValueError(
                    f"Invalid taxonomy {taxonomy!r} for target_type='term'. Allowed: ['product_cat', 'product_tag']"
                )

        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")

        before, before_sha = self._fetch_current_target_state(
            site,
            fix_type=clean_fix,
            target_type=clean_target_type,
            target_id=tid,
            market=mkt,
            proposed=proposed,
            taxonomy=clean_tax,
        )
        ttl_hours = _svc_attr("FIX_PLAN_TTL_HOURS", FIX_PLAN_TTL_HOURS)
        now_dt = wall_clock.now()
        expires_dt = now_dt + timedelta(hours=ttl_hours)

        clean_summary = (
            " ".join(str(summary or "").strip().split())
            or f"SEO-fix ({clean_fix}) på {clean_target_type} #{tid}"
        )
        plan_id = _svc_attr("new_seo_id", new_seo_id)("seom")
        hash_material = {
            "plan_id": plan_id,
            "site_id": site.id,
            "market": mkt,
            "fix_type": clean_fix,
            "target_type": clean_target_type,
            "target_id": tid,
            "before_sha256": before_sha,
            "proposed": proposed,
        }
        if clean_tax is not None:
            hash_material["taxonomy"] = clean_tax
        plan_sha = _svc_attr("canonical_sha256", canonical_sha256)(hash_material)

        plan_cls = _svc_attr("SeoFixPlan", SeoFixPlan)
        plan = plan_cls(
            plan_id=plan_id,
            site_id=site.id,
            market=mkt,
            fix_type=clean_fix,
            target_type=clean_target_type,
            target_id=tid,
            summary=clean_summary,
            before=before,
            proposed=dict(proposed),
            before_sha256=before_sha,
            plan_sha256=plan_sha,
            status="pending",
            executed=False,
            approval_required=True,
            created_at=now_dt.isoformat(),
            expires_at=expires_dt.isoformat(),
            actor=actor_obj.name,
        )
        plan_dict = plan.to_dict()
        self.store.save_fix_plan(plan_dict)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_fix_proposed",
            target=site.id,
            target_id=plan_id,
            details={
                "fix_type": clean_fix,
                "target_type": clean_target_type,
                "target_id": tid,
                "plan_sha256": plan_sha,
            },
        )
        return {"ok": True, "plan": plan_dict}

    def get_fix_plan(self, plan_id: str) -> dict[str, Any] | None:
        return self.store.get_fix_plan(plan_id)

    def list_fix_plans(self, site_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        return self.store.list_fix_plans(site_id=site_id, limit=limit)

    def apply_fix(
        self,
        *,
        site_id: str,
        plan_id: str,
        actor: str,
        expected_sha256: str,
    ) -> dict[str, Any]:
        """Apply a SHA-256-pinned SEO fix plan (Oscar ``WP_OPS_ADMIN`` ONLY) with Change Vault snapshot."""
        log_fn = _svc_attr("log_action", log_action)
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)
        lock_timeout_cls = _svc_attr("LockTimeout", LockTimeout)

        def _err(
            error_class: str,
            message: str,
            *,
            compensating_rollback: dict[str, Any] | None = None,
            **extra: Any,
        ) -> dict[str, Any]:
            out: dict[str, Any] = {
                "ok": False,
                "plan_id": str(plan_id or ""),
                "change_id": "",
                "executed": False,
                "live_calls": False,
                "error_class": error_class,
                "message": message,
            }
            if compensating_rollback is not None:
                out["compensating_rollback"] = compensating_rollback
            out.update(extra)
            return out

        try:
            actor_obj = _svc_attr("require_seo_apply", require_seo_apply)(actor)
        except access_denied_cls as exc:
            log_fn(
                actor=str(actor or "unknown"),
                action="seo_fix_apply_denied",
                target=site_id,
                target_id=plan_id,
                success=False,
                details={"reason": str(exc)},
            )
            return _err("AccessDenied", str(exc))

        allowed, gate_reason = _svc_attr("seo_write_allowed", seo_write_allowed)()
        if not allowed:
            err_cls, msg = _write_gate_failure(gate_reason)
            log_fn(
                actor=actor_obj.name,
                action="seo_fix_apply_blocked",
                target=site_id,
                target_id=plan_id,
                success=False,
                details={"reason": gate_reason},
            )
            return _err(err_cls, msg)

        initial_plan = self.store.get_fix_plan(plan_id)
        if initial_plan is None:
            return _err("PlanNotFound", f"SEO-fixplan '{plan_id}' hittades inte.")
        if str(initial_plan.get("site_id", "")).lower() != str(site_id or "").strip().lower():
            return _err(
                "SiteMismatch",
                f"Planen tillhör '{initial_plan.get('site_id')}', inte '{site_id}'.",
            )

        try:
            site = self._resolve_site(
                str(initial_plan["site_id"]),
                market=initial_plan.get("market") or None,
            )
        except Exception as exc:
            return _err(type(exc).__name__, str(exc)[:200])

        bridge_media_fields = _svc_attr("_BRIDGE_MEDIA_FIELDS", _BRIDGE_MEDIA_FIELDS)
        bridge_meta_fields = _svc_attr("_BRIDGE_META_FIELDS", _BRIDGE_META_FIELDS)
        woo_content_fields = _svc_attr("_WOO_PRODUCT_CONTENT_FIELDS", _WOO_PRODUCT_CONTENT_FIELDS)
        wp_content_fields = _svc_attr("_WP_POST_CONTENT_FIELDS", _WP_POST_CONTENT_FIELDS)
        schema_fields = _svc_attr("_SCHEMA_FIELDS", _SCHEMA_FIELDS)

        stack = ExitStack()
        try:
            stack.enter_context(
                hold_mut_fn(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks")
            )
            stack.enter_context(hold_site_fn(site.id))
        except lock_timeout_cls as exc:
            stack.close()
            return _err("LockTimeout", exc.message)
        except Exception:
            stack.close()
            raise
        with stack:
            plan = self.store.get_fix_plan(plan_id)
            if plan is None:
                return _err("PlanNotFound", f"SEO-fixplan '{plan_id}' hittades inte.")
            if plan.get("status") == "applying" and not plan.get("executed"):
                if not hmac.compare_digest(
                    str(expected_sha256 or "").strip(), str(plan.get("plan_sha256") or "")
                ):
                    return _err(
                        "PlanHashMismatch",
                        "SHA-256-hash matchar inte planen — avstämning avbruten.",
                    )
                fix_type = str(plan.get("fix_type") or "")
                target_type = str(plan.get("target_type") or "")
                target_id = str(plan.get("target_id") or "")
                proposed = dict(plan.get("proposed") or {})
                before = dict(plan.get("before") or {})
                before_sha = str(plan.get("before_sha256") or "")
                plan_market = (
                    str(plan.get("market") or "").strip().lower()
                    or (site.resolved_market() if hasattr(site, "resolved_market") and callable(site.resolved_market) else "")
                    or "no"
                )
                pending_cid = str(plan.get("pending_change_id") or "")
                is_media = fix_type == "media_alt" or target_type == "media"
                try:
                    cur_state, cur_sha = self._fetch_current_target_state(
                        site,
                        fix_type=fix_type,
                        target_type=target_type,
                        target_id=target_id,
                        market=plan_market,
                        proposed=proposed,
                        taxonomy=before.get("taxonomy") if target_type == "term" else None,
                    )
                except Exception as exc:
                    return _err(
                        "ReconciliationUnavailable",
                        f"Kunde inte läsa fjärrläge för avstämning: {str(exc)[:200]}",
                        reconciled=False,
                    )
                live_calls = gate_reason == "live"
                rec_after = {**before, **cur_state, **proposed}
                rec_meta: dict[str, Any] = {
                    "plan_id": plan_id,
                    "plan_sha256": plan["plan_sha256"],
                    "fix_type": fix_type,
                    "target_type": target_type,
                    "target_id": target_id,
                    "market": plan_market,
                    "domain": plan_market,
                    "live_calls": live_calls,
                    "applied_fields": sorted(proposed.keys()),
                    "reconciled": True,
                }
                if target_type == "term":
                    resolved_tax = str(before.get("taxonomy") or "product_cat").strip().lower()
                    rec_meta["taxonomy"] = resolved_tax
                    rec_after.setdefault("taxonomy", resolved_tax)
                vault_category = _finalize_vault_snapshots(
                    is_media=is_media,
                    target_type=target_type,
                    target_id=target_id,
                    before=before,
                    after_data=rec_after,
                    ledger_meta=rec_meta,
                )
                if _proposed_matches_state(proposed, cur_state):
                    change_id = self._finalize_vault_applied(
                        pending_change_id=pending_cid or None,
                        site_id=site.id,
                        environment=site.environment,
                        category=vault_category,
                        transport="reconciled",
                        actor=actor_obj.name,
                        summary=plan["summary"],
                        target_ref=f"{target_type}:{target_id}",
                        before_data=before,
                        after_data=rec_after,
                        metadata=rec_meta,
                        verification_status="reconciled_after",
                    )
                    done_plan = {
                        **plan,
                        "status": "applied",
                        "executed": True,
                        "reconciled": True,
                        "applied_change_id": change_id,
                        "applied_at": _svc_attr("utc_now_iso", utc_now_iso)(),
                    }
                    self.store.compare_and_swap_fix_plan(
                        plan_id, expected_status="applying", new_plan=done_plan
                    )
                    log_fn(
                        actor=actor_obj.name,
                        action="seo_fix_reconciled",
                        target=site.id,
                        target_id=plan_id,
                        success=True,
                        details={"change_id": change_id, "category": vault_category, "live_calls": live_calls},
                    )
                    return {
                        "ok": True,
                        "reconciled": True,
                        "plan_id": plan_id,
                        "change_id": change_id,
                        "executed": True,
                        "live_calls": live_calls,
                        "transport": "reconciled",
                        "error_class": "",
                        "message": f"Avbruten SEO-fix avstämd mot fjärrläget och slutförd ({change_id}).",
                    }
                if before_sha and hmac.compare_digest(cur_sha, before_sha):
                    self._finalize_vault_non_applied(
                        site_id=site.id,
                        change_id=pending_cid or None,
                        status="write_failed",
                        verification_status="reconciled_unchanged",
                        metadata_updates={"reconciled_unchanged": True, "write_outcome_unknown": False},
                    )
                    restored_plan = {k: v for k, v in plan.items() if k != "pending_change_id"}
                    restored_plan["status"] = "pending"
                    restored_plan["executed"] = False
                    self.store.compare_and_swap_fix_plan(
                        plan_id, expected_status="applying", new_plan=restored_plan
                    )
                    return _err(
                        "ReconciledUnchanged",
                        "Fjärrläget var oförändrat; planen återställdes till pending för omkörning.",
                        reconciled=True,
                        plan_status="pending",
                    )
                self._finalize_vault_non_applied(
                    site_id=site.id,
                    change_id=pending_cid or None,
                    status="write_outcome_unknown",
                    verification_status="reconciliation_drift",
                    metadata_updates={"reconciliation_drift": True, "write_outcome_unknown": True},
                )
                return _err(
                    "ReconciliationDrift",
                    "Fjärrläget matchar varken före- eller efter-snapshot; manuell granskning krävs.",
                    reconciled=False,
                )

            if plan.get("status") != "pending" or plan.get("executed"):
                return _err("PlanAlreadyApplied", f"Planen har redan status '{plan.get('status')}'.")

            # Strict fail-closed expiry check (reject missing, malformed, or timezone-naive)
            raw_exp = str(plan.get("expires_at") or "").strip()
            if not raw_exp:
                return _err("InvalidPlan", "SEO-fixplanen saknar utgångsdatum (expires_at).")
            try:
                exp_dt = datetime.fromisoformat(raw_exp)
            except ValueError:
                return _err("InvalidPlan", "SEO-fixplanen har ogiltigt utgångsdatum (expires_at).")
            if exp_dt.tzinfo is None or exp_dt.utcoffset() is None:
                return _err("InvalidPlan", "SEO-fixplanens utgångsdatum saknar tidszon (UTC krävs).")
            if wall_clock.now() > exp_dt.astimezone(UTC):
                expired_plan = {**plan, "status": "expired"}
                self.store.compare_and_swap_fix_plan(
                    plan_id, expected_status="pending", new_plan=expired_plan
                )
                return _err("PlanExpired", "SEO-fixplanen har löpt ut (12h TTL). Skapa en ny plan.")

            if not hmac.compare_digest(
                str(expected_sha256 or "").strip(), str(plan.get("plan_sha256") or "")
            ):
                return _err(
                    "PlanHashMismatch",
                    "SHA-256-hash matchar inte planen — applicering avbruten.",
                )

            fix_type = str(plan.get("fix_type") or "")
            target_type = str(plan.get("target_type") or "")
            target_id = str(plan.get("target_id") or "")
            proposed = dict(plan.get("proposed") or {})
            before = dict(plan.get("before") or {})
            before_sha = str(plan.get("before_sha256") or "")
            if not proposed:
                return _err("UnsupportedFields", "SEO-fixplanen innehåller inga fält att ändra.")

            live_calls = gate_reason == "live"
            bridge = self._get_bridge(site)
            plan_market = (
                str(plan.get("market") or "").strip().lower()
                or (site.resolved_market() if hasattr(site, "resolved_market") and callable(site.resolved_market) else "")
                or "no"
            )

            has_bridge_media = bridge is not None and hasattr(bridge, "seo_update_media")
            has_bridge_meta = bridge is not None and hasattr(bridge, "seo_update_meta")
            is_media_target = fix_type == "media_alt" or target_type == "media"
            wp_client: Any = None
            woo_client: Any = None
            has_wp_media_update = False
            has_wp_entity_update = False
            has_woo_update = False

            if is_media_target and not has_bridge_media:
                wp_client = self._get_wp_client(site, market=plan_market)
                has_wp_media_update = wp_client is not None and hasattr(wp_client, "update_media")
            elif not is_media_target and target_type == "product":
                woo_client = self._get_woo_client(site, market=plan_market)
                has_woo_update = woo_client is not None and hasattr(woo_client, "update_product")
            elif not is_media_target and target_type in {"page", "post"}:
                wp_client = self._get_wp_client(site, market=plan_market)
                needed_fn = "update_page" if target_type == "page" else "update_post"
                has_wp_entity_update = wp_client is not None and hasattr(wp_client, needed_fn)

            write_plan, plan_err = _plan_target_writes(
                fix_type=fix_type,
                target_type=target_type,
                target_id=target_id,
                proposed=proposed,
                has_bridge_meta=has_bridge_meta,
                has_bridge_media=has_bridge_media,
                has_woo_update=has_woo_update,
                has_wp_media_update=has_wp_media_update,
                has_wp_entity_update=has_wp_entity_update,
                bridge_media_fields=bridge_media_fields,
                bridge_meta_fields=bridge_meta_fields,
                woo_content_fields=woo_content_fields,
                wp_content_fields=wp_content_fields,
                schema_fields=schema_fields,
            )
            if plan_err is not None or write_plan is None:
                err_cls, err_msg = plan_err or ("NoTransportAvailable", "Ingen skrivtransport.")
                return _err(err_cls, err_msg)

            is_media = bool(write_plan["is_media"])
            media_fields = dict(write_plan["media_fields"])
            bridge_fields = dict(write_plan["bridge_fields"])
            bridge_covers_schema_json = bool(write_plan["bridge_covers_schema_json"])
            woo_fields = dict(write_plan["woo_fields"])
            wp_fields = dict(write_plan["wp_fields"])

            # Atomically claim the plan ("pending" -> "applying") and prepare WAL entry BEFORE remote writes
            claiming_plan = {**plan, "status": "applying"}
            if not self.store.compare_and_swap_fix_plan(
                plan_id, expected_status="pending", new_plan=claiming_plan
            ):
                return _err("PlanAlreadyApplied", "Planen har redan påbörjats eller applicerats.")

            applied_fields: set[str] = set()
            transports_used: list[str] = []
            after_data: dict[str, Any] = {**before, **proposed}
            bridge_mutated = False
            bridge_before: dict[str, Any] = dict(before)
            bridge_after: dict[str, Any] = {}
            bridge_after_sha = ""
            pending_change_id: str | None = None

            pre_meta: dict[str, Any] = {
                "plan_id": plan_id,
                "plan_sha256": plan["plan_sha256"],
                "fix_type": fix_type,
                "target_type": target_type,
                "target_id": target_id,
                "market": plan_market,
                "domain": plan_market,
                "live_calls": live_calls,
            }
            if target_type == "term":
                resolved_tax = str(before.get("taxonomy") or "product_cat").strip().lower()
                pre_meta["taxonomy"] = resolved_tax
                after_data.setdefault("taxonomy", resolved_tax)
            pre_category = _finalize_vault_snapshots(
                is_media=is_media,
                target_type=target_type,
                target_id=target_id,
                before=dict(before),
                after_data=dict(after_data),
                ledger_meta=pre_meta,
            )
            planned_transport = (
                "bridge"
                if ((is_media and has_bridge_media) or bridge_fields)
                else ("woo_rest" if woo_fields else "wp_rest")
            )
            try:
                pending_change_id = self._prepare_vault_change(
                    site_id=site.id,
                    environment=site.environment,
                    category=pre_category,
                    transport=planned_transport,
                    actor=actor_obj.name,
                    summary=plan["summary"],
                    target_ref=f"{target_type}:{target_id}",
                    before_data=before,
                    intended_after=after_data,
                    metadata=pre_meta,
                )
                if pending_change_id:
                    claiming_plan = {**claiming_plan, "pending_change_id": pending_change_id}
                    self.store.compare_and_swap_fix_plan(
                        plan_id, expected_status="applying", new_plan=claiming_plan
                    )
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as prep_exc:
                self.store.compare_and_swap_fix_plan(
                    plan_id, expected_status="applying", new_plan=plan
                )
                log_fn(
                    actor=actor_obj.name,
                    action="seo_fix_apply_failed",
                    target=site.id,
                    target_id=plan_id,
                    success=False,
                    details={"error": f"prepare_change:{str(prep_exc)[:180]}"},
                )
                return _err(
                    type(prep_exc).__name__,
                    f"Kunde inte förbereda Change Vault-logg innan skrivning: {str(prep_exc)[:200]}",
                )

            try:
                if is_media:
                    media_int = int(target_id)
                    if has_bridge_media:
                        res = bridge.seo_update_media(
                            change_id=plan_id,
                            media_id=media_int,
                            fields=media_fields,
                            expected_before_sha256=before_sha,
                        )
                        if not isinstance(res, dict) or not res.get("ok", True):
                            raise RuntimeError(str((res or {}).get("error") or "Bridge media update failed"))
                        if res.get("after"):
                            after_data = {**after_data, **dict(res["after"])}
                        if res.get("before"):
                            before = {**before, **dict(res["before"])}
                        applied_fields.update(media_fields.keys())
                        transports_used.append("bridge")
                    else:
                        wp_client.update_media(
                            media_int,
                            alt_text=media_fields.get("alt_text"),
                            title=media_fields.get("title"),
                            caption=media_fields.get("caption"),
                            description=media_fields.get("description"),
                        )
                        applied_fields.update(media_fields.keys())
                        transports_used.append("wp_rest")
                else:
                    obj_int = int(target_id)
                    term_tax = (
                        str(before.get("taxonomy") or "product_cat").strip().lower()
                        if target_type == "term"
                        else None
                    )
                    if bridge_fields:
                        meta_kw: dict[str, Any] = {}
                        if target_type == "term" and term_tax:
                            meta_kw["taxonomy"] = term_tax
                        res = bridge.seo_update_meta(
                            change_id=plan_id,
                            object_type=target_type,
                            object_id=obj_int,
                            fields=bridge_fields,
                            expected_before_sha256=before_sha,
                            **meta_kw,
                        )
                        if not isinstance(res, dict) or not res.get("ok", True):
                            raise RuntimeError(str((res or {}).get("error") or "Bridge meta update failed"))
                        if res.get("after"):
                            bridge_after = dict(res["after"])
                            after_data = {**after_data, **bridge_after}
                        if res.get("before"):
                            bridge_before = dict(res["before"])
                            before = {**before, **bridge_before}
                        bridge_after_sha = str(res.get("after_sha256") or "")
                        bridge_mutated = True
                        applied_fields.update(bridge_fields.keys())
                        if bridge_covers_schema_json:
                            applied_fields.add("schema_json")
                        transports_used.append("bridge")

                    self._apply_rest_entity_writes(
                        target_type=target_type,
                        obj_int=obj_int,
                        woo_client=woo_client,
                        wp_client=wp_client,
                        woo_fields=woo_fields,
                        wp_fields=wp_fields,
                        after_data=after_data,
                        applied_fields=applied_fields,
                        transports_used=transports_used,
                    )

                missing_applied = sorted(set(proposed) - applied_fields)
                if not applied_fields or missing_applied:
                    raise RuntimeError(
                        f"UnsupportedFields: inte alla föreslagna fält skrevs ({', '.join(missing_applied)})"
                    )
            except Exception as exc:
                comp_info: dict[str, Any] | None = None
                if bridge_mutated:
                    comp_info = self._compensate_bridge_meta(
                        site=site,
                        bridge=bridge,
                        actor_name=actor_obj.name,
                        ref_id=plan_id,
                        fix_type=fix_type,
                        target_type=target_type,
                        target_id=target_id,
                        market=plan_market,
                        live_calls=live_calls,
                        bridge_fields=bridge_fields,
                        bridge_meta_fields=bridge_meta_fields,
                        bridge_before=bridge_before,
                        bridge_after=bridge_after or after_data,
                        bridge_after_sha=bridge_after_sha,
                        failure_error=str(exc)[:200],
                        extra_meta={"plan_id": plan_id, "plan_sha256": str(plan.get("plan_sha256") or "")},
                    )
                self._finalize_vault_non_applied(
                    site_id=site.id,
                    change_id=pending_change_id,
                    status="rolled_back" if (comp_info and comp_info.get("ok")) else "write_failed",
                    verification_status="write_failed",
                    metadata_updates={"write_outcome_unknown": False, "error": str(exc)[:200]},
                )
                self.store.compare_and_swap_fix_plan(
                    plan_id, expected_status="applying", new_plan=plan
                )
                log_details: dict[str, Any] = {"error": str(exc)[:200]}
                if comp_info is not None:
                    log_details["compensating_rollback"] = comp_info
                log_fn(
                    actor=actor_obj.name,
                    action="seo_fix_apply_failed",
                    target=site.id,
                    target_id=plan_id,
                    success=False,
                    details=log_details,
                )
                return _err(
                    type(exc).__name__,
                    f"Kunde inte applicera SEO-fix: {str(exc)[:200]}",
                    compensating_rollback=comp_info,
                )

            transport_used = "+".join(transports_used) if transports_used else "bridge"
            ledger_meta: dict[str, Any] = {
                "plan_id": plan_id,
                "plan_sha256": plan["plan_sha256"],
                "fix_type": fix_type,
                "target_type": target_type,
                "target_id": target_id,
                "market": plan_market,
                "domain": plan_market,
                "live_calls": live_calls,
                "applied_fields": sorted(applied_fields),
            }
            if target_type == "term":
                resolved_tax = str(before.get("taxonomy") or "product_cat").strip().lower()
                ledger_meta["taxonomy"] = resolved_tax
                after_data.setdefault("taxonomy", resolved_tax)
            vault_category = _finalize_vault_snapshots(
                is_media=is_media,
                target_type=target_type,
                target_id=target_id,
                before=before,
                after_data=after_data,
                ledger_meta=ledger_meta,
            )

            try:
                change_id = self._finalize_vault_applied(
                    pending_change_id=pending_change_id,
                    site_id=site.id,
                    environment=site.environment,
                    category=vault_category,
                    transport=transport_used,
                    actor=actor_obj.name,
                    summary=plan["summary"],
                    target_ref=f"{target_type}:{target_id}",
                    before_data=before,
                    after_data=after_data,
                    metadata=ledger_meta,
                )
                applied_plan = {
                    **claiming_plan,
                    "status": "applied",
                    "executed": True,
                    "applied_change_id": change_id,
                    "applied_at": _svc_attr("utc_now_iso", utc_now_iso)(),
                }
                if not self.store.compare_and_swap_fix_plan(
                    plan_id, expected_status="applying", new_plan=applied_plan
                ):
                    raise RuntimeError("Plan CAS transition applying->applied failed")
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as post_exc:
                _log.warning(
                    "seo_fix_post_write_persist_failed",
                    extra={"plan_id": plan_id, "site_id": site.id, "error": str(post_exc)[:160]},
                )
                self._finalize_vault_non_applied(
                    site_id=site.id,
                    change_id=pending_change_id,
                    status="write_outcome_unknown",
                    verification_status="post_write_persist_failed",
                    metadata_updates={"write_outcome_unknown": True, "error_class": type(post_exc).__name__},
                )
                return _err(
                    "PostWritePersistenceFailed",
                    f"Fjärrskrivning utfördes men lokal kvittering misslyckades ({type(post_exc).__name__}). Kör om för avstämning.",
                    remote_applied=True,
                    pending_change_id=pending_change_id or "",
                    needs_reconciliation=True,
                )

            log_fn(
                actor=actor_obj.name,
                action="seo_fix_applied",
                target=site.id,
                target_id=plan_id,
                success=True,
                details={
                    "change_id": change_id,
                    "category": vault_category,
                    "transport": transport_used,
                    "live_calls": live_calls,
                },
            )
            return {
                "ok": True,
                "plan_id": plan_id,
                "change_id": change_id,
                "executed": True,
                "live_calls": live_calls,
                "transport": transport_used,
                "error_class": "",
                "message": f"SEO-fix applicerad och sparad i Change Vault ({change_id}).",
            }

    # --- Batch Fix-Plan Workflows (seob-*) -------------------------------- #

    @staticmethod
    def _apply_rest_entity_writes(
        *,
        target_type: str,
        obj_int: int,
        woo_client: Any,
        wp_client: Any,
        woo_fields: dict[str, Any],
        wp_fields: dict[str, Any],
        after_data: dict[str, Any],
        applied_fields: set[str],
        transports_used: list[str],
    ) -> None:
        """Apply WooCommerce/WordPress REST content writes for a single entity target."""
        if woo_fields:
            woo_client.update_product(obj_int, woo_fields)
            after_data.update(woo_fields)
            applied_fields.update(woo_fields.keys())
            transports_used.append("woo_rest")

        if wp_fields:
            if target_type == "page":
                wp_client.update_page(
                    obj_int,
                    title=wp_fields.get("title"),
                    content=wp_fields.get("content"),
                    excerpt=wp_fields.get("excerpt"),
                    slug=wp_fields.get("slug"),
                )
            else:
                wp_client.update_post(
                    obj_int,
                    title=wp_fields.get("title"),
                    content=wp_fields.get("content"),
                    excerpt=wp_fields.get("excerpt"),
                    slug=wp_fields.get("slug"),
                )
            after_data.update(wp_fields)
            applied_fields.update(wp_fields.keys())
            transports_used.append("wp_rest")

    def _compensate_bridge_meta(
        self,
        *,
        site: Site,
        bridge: Any,
        actor_name: str,
        ref_id: str,
        fix_type: str,
        target_type: str,
        target_id: str,
        market: str,
        live_calls: bool,
        bridge_fields: dict[str, Any],
        bridge_meta_fields: frozenset[str],
        bridge_before: dict[str, Any],
        bridge_after: dict[str, Any],
        bridge_after_sha: str,
        failure_error: str,
        batch_id: str | None = None,
        extra_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Restore Bridge meta values after a split-transport REST failure and record a Change Vault trace."""
        restore_fields = {
            k: str(bridge_before.get(k) or "")
            for k in bridge_fields
            if k in bridge_meta_fields
        }
        comp_ok = False
        comp_err = ""
        comp_after: dict[str, Any] = dict(bridge_after)

        if restore_fields and bridge is not None and hasattr(bridge, "seo_update_meta"):
            rb_cid = f"{ref_id}-rb".replace(":", "-")[:80]
            try:
                comp_res = bridge.seo_update_meta(
                    change_id=rb_cid,
                    object_type=target_type,
                    object_id=int(target_id),
                    fields=restore_fields,
                    expected_before_sha256=bridge_after_sha,
                )
                comp_ok = isinstance(comp_res, dict) and bool(comp_res.get("ok", True))
                if comp_ok and isinstance(comp_res, dict) and comp_res.get("after"):
                    comp_after = dict(comp_res["after"])
                elif comp_ok:
                    comp_after = dict(bridge_before)
                elif isinstance(comp_res, dict):
                    comp_err = str(comp_res.get("error") or "Compensating bridge rollback failed")[:200]
            except Exception as rb_exc:
                comp_ok = False
                comp_err = str(rb_exc)[:200]
        else:
            comp_err = "No restorable bridge meta fields or bridge unavailable"

        rb_vault_id = ""
        try:
            ledger_meta: dict[str, Any] = {
                **(extra_meta or {}),
                "fix_type": fix_type,
                "target_type": target_type,
                "target_id": target_id,
                "market": market,
                "domain": market,
                "live_calls": live_calls,
                "restored_fields": sorted(restore_fields.keys()),
                "compensating_rollback": True,
                "compensating_ok": comp_ok,
                "compensating_error": comp_err,
                "failure_error": failure_error,
            }
            _finalize_vault_snapshots(
                is_media=False,
                target_type=target_type,
                target_id=target_id,
                before=dict(bridge_before),
                after_data=comp_after,
                ledger_meta=ledger_meta,
            )
            chg = self._record_change_with_optional_batch(
                batch_id=batch_id,
                site_id=site.id,
                environment=site.environment,
                category="seo_meta",
                transport="bridge",
                actor=actor_name,
                summary=f"Kompenserande rollback efter split-transport-fel ({ref_id})",
                target_ref=f"{target_type}:{target_id}",
                before_data=bridge_before,
                after_data=comp_after,
                status="rolled_back" if comp_ok else "failed",
                metadata=ledger_meta,
            )
            rb_vault_id = str(chg.get("change_id") or "")
        except Exception as vault_exc:
            _log.warning(
                "compensating_vault_record_failed",
                extra={"ref_id": ref_id, "error": str(vault_exc)[:160]},
            )
            if not comp_err:
                comp_err = f"Change Vault trace failed: {str(vault_exc)[:140]}"

        return {
            "attempted": True,
            "ok": comp_ok,
            "change_id": rb_vault_id,
            "error": comp_err,
        }

    def _prepare_vault_change(
        self,
        *,
        site_id: str,
        environment: str,
        category: str,
        transport: str,
        actor: str,
        summary: str,
        target_ref: str,
        before_data: dict[str, Any],
        intended_after: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        batch_id: str | None = None,
    ) -> str | None:
        """Create a pre-write WAL entry in Change Vault when supported by the ledger."""
        if not hasattr(self.ledger, "prepare_change"):
            return None
        meta = dict(metadata or {})
        if intended_after:
            meta.setdefault("intended_after", dict(intended_after))
        if batch_id:
            meta["batch_id"] = batch_id
        kw: dict[str, Any] = {
            "site_id": site_id,
            "environment": environment,
            "category": category,
            "transport": transport,
            "actor": actor,
            "summary": summary,
            "target_ref": target_ref,
            "before_data": before_data,
            "metadata": meta,
        }
        if batch_id:
            try:
                sig = inspect.signature(self.ledger.prepare_change)
                if "batch_id" in sig.parameters:
                    kw["batch_id"] = batch_id
            except (TypeError, ValueError):
                pass
        row = self.ledger.prepare_change(**kw)
        return str(row["change_id"])

    def _finalize_vault_applied(
        self,
        *,
        pending_change_id: str | None,
        batch_id: str | None = None,
        site_id: str,
        environment: str,
        category: str,
        transport: str,
        actor: str,
        summary: str,
        target_ref: str,
        before_data: dict[str, Any],
        after_data: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        verification_status: str = "verified",
    ) -> str:
        """Finalize an existing prepared WAL entry as applied, or record a fresh entry."""
        if pending_change_id and hasattr(self.ledger, "finalize_change"):
            meta_updates = {
                **dict(metadata or {}),
                "write_accepted": True,
                "write_outcome_unknown": False,
            }
            if batch_id:
                meta_updates["batch_id"] = batch_id
            row = self.ledger.finalize_change(
                site_id,
                pending_change_id,
                status="applied",
                after_data=after_data,
                verification_status=verification_status,
                metadata_updates=meta_updates,
            )
            if isinstance(row, dict) and row.get("change_id"):
                return str(row["change_id"])
            return pending_change_id
        row = self._record_change_with_optional_batch(
            batch_id=batch_id,
            site_id=site_id,
            environment=environment,
            category=category,
            transport=transport,
            actor=actor,
            summary=summary,
            target_ref=target_ref,
            before_data=before_data,
            after_data=after_data,
            metadata=metadata,
        )
        return str(row["change_id"])

    def _finalize_vault_non_applied(
        self,
        *,
        site_id: str,
        change_id: str | None,
        status: str,
        verification_status: str,
        metadata_updates: dict[str, Any] | None = None,
    ) -> None:
        """Best-effort finalize a prepared Change Vault row on failure/abort/unknown outcome."""
        if not change_id or not hasattr(self.ledger, "finalize_change"):
            return
        try:
            self.ledger.finalize_change(
                site_id,
                change_id,
                status=status,
                verification_status=verification_status,
                metadata_updates=metadata_updates or {},
            )
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            _log.warning(
                "seo_finalize_non_applied_failed",
                extra={"site_id": site_id, "change_id": change_id, "error": str(exc)[:160]},
            )

    def _record_change_with_optional_batch(
        self,
        *,
        batch_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Call ChangeLedger.record_change, passing ``batch_id`` kwarg when supported."""
        meta = dict(kwargs.get("metadata") or {})
        if batch_id:
            meta["batch_id"] = batch_id
        kwargs["metadata"] = meta
        if batch_id:
            try:
                sig = inspect.signature(self.ledger.record_change)
                if "batch_id" in sig.parameters:
                    kwargs["batch_id"] = batch_id
            except (TypeError, ValueError):
                pass
        return self.ledger.record_change(**kwargs)

    def propose_batch_from_audit(
        self,
        site_id: str,
        audit_id: str,
        *,
        scope: str = "all",
        limit: int = 20,
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Generate a SHA-256-pinned batch fix plan (``seob-*``) from an audit report — never applies."""
        actor_obj = _svc_attr("require_seo_propose", require_seo_propose)(actor)
        audit = self.store.get_audit(audit_id)
        if audit is None:
            raise ValueError(f"SEO audit not found: {audit_id!r}")
        if str(audit.get("site_id") or "").lower() != str(site_id or "").strip().lower():
            raise ValueError(
                f"Audit {audit_id!r} belongs to site {audit.get('site_id')!r}, not {site_id!r}"
            )

        mkt = _svc_attr("normalize_market", normalize_market)(str(audit.get("market") or "no"))
        site = self._resolve_site(site_id, market=mkt)
        _overview, entities, media, _cats, _sources = self._load_entities_and_media(
            site, market=mkt, limit=max(50, int(limit or 20))
        )
        drafted = _svc_attr("draft_batch_fix_items", draft_batch_fix_items)(
            audit,
            entities,
            media,
            market=mkt,
            scope=scope,
            limit=limit,
        )
        allowed_fn = _svc_attr("_allowed_proposed_fields", _allowed_proposed_fields)
        target_not_found_cls = _svc_attr("TargetNotFound", TargetNotFound)

        pinned_items: list[dict[str, Any]] = []
        hash_items: list[dict[str, Any]] = []
        for idx, raw_item in enumerate(drafted, start=1):
            fix_type = str(raw_item["fix_type"]).strip().lower()
            target_type = str(raw_item["target_type"]).strip().lower()
            target_id = str(raw_item["target_id"]).strip()
            proposed = dict(raw_item.get("proposed") or {})
            if not proposed:
                continue
            allowed = allowed_fn(fix_type, target_type)
            proposed = {k: v for k, v in proposed.items() if k in allowed}
            if not proposed:
                continue
            try:
                before, before_sha = self._fetch_current_target_state(
                    site,
                    fix_type=fix_type,
                    target_type=target_type,
                    target_id=target_id,
                    market=mkt,
                    proposed=proposed,
                )
            except target_not_found_cls:
                continue

            pinned_items.append(
                {
                    "index": idx,
                    "fix_type": fix_type,
                    "target_type": target_type,
                    "target_id": target_id,
                    "url": str(raw_item.get("url") or ""),
                    "summary": str(raw_item.get("summary") or f"{fix_type} {target_type}:{target_id}"),
                    "issue_codes": list(raw_item.get("issue_codes") or []),
                    "before": before,
                    "proposed": proposed,
                    "before_sha256": before_sha,
                    "status": "pending",
                    "change_id": "",
                    "error": "",
                }
            )
            hash_items.append(
                {
                    "fix_type": fix_type,
                    "target_type": target_type,
                    "target_id": target_id,
                    "before_sha256": before_sha,
                    "proposed": proposed,
                }
            )

        if not pinned_items:
            raise ValueError(
                f"Inga åtgärdbara batch-objekt hittades i audit {audit_id!r} för scope={scope!r}."
            )

        ttl_hours = _svc_attr("FIX_PLAN_TTL_HOURS", FIX_PLAN_TTL_HOURS)
        now_dt = wall_clock.now()
        expires_dt = now_dt + timedelta(hours=ttl_hours)
        batch_id = _svc_attr("new_seo_id", new_seo_id)("seob")
        manifest_sha = _svc_attr("canonical_sha256", canonical_sha256)(
            {
                "batch_id": batch_id,
                "site_id": site.id,
                "audit_id": audit_id,
                "market": mkt,
                "scope": str(scope or "all").strip().lower(),
                "items": hash_items,
            }
        )
        batch_cls = _svc_attr("SeoFixBatch", SeoFixBatch)
        batch = batch_cls(
            batch_id=batch_id,
            site_id=site.id,
            audit_id=audit_id,
            market=mkt,
            scope=str(scope or "all").strip().lower(),
            summary=f"SEO-batch ({scope}, {len(pinned_items)} objekt) från {audit_id}",
            items=pinned_items,
            item_count=len(pinned_items),
            plan_sha256=manifest_sha,
            status="pending",
            executed=False,
            approval_required=True,
            created_at=now_dt.isoformat(),
            expires_at=expires_dt.isoformat(),
            actor=actor_obj.name,
        )
        batch_dict = batch.to_dict()
        self.store.save_fix_batch(batch_dict)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_batch_proposed",
            target=site.id,
            target_id=batch_id,
            details={
                "audit_id": audit_id,
                "scope": batch.scope,
                "item_count": len(pinned_items),
                "plan_sha256": manifest_sha,
            },
        )
        return {"ok": True, "batch": batch_dict}

    def list_fix_batches(self, site_id: str | None = None, *, limit: int = 30) -> list[dict[str, Any]]:
        return self.store.list_fix_batches(site_id=site_id, limit=limit)

    def get_fix_batch(self, batch_id: str) -> dict[str, Any] | None:
        return self.store.get_fix_batch(batch_id)

    def apply_batch(
        self,
        site_id: str,
        batch_id: str,
        *,
        expected_sha256: str,
        actor: str = "oscar",
    ) -> dict[str, Any]:
        """Apply a SHA-256-pinned batch fix plan (Oscar ``WP_OPS_ADMIN`` ONLY) with per-item drift check & shared Change Vault ``batch_id``."""
        log_fn = _svc_attr("log_action", log_action)
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)

        def _err(
            error_class: str,
            message: str,
            *,
            batch_obj: dict[str, Any] | None = None,
            applied_count: int = 0,
            failed_count: int = 0,
            change_ids: list[str] | None = None,
            **extra: Any,
        ) -> dict[str, Any]:
            out: dict[str, Any] = {
                "ok": False,
                "batch_id": str(batch_id or ""),
                "batch": batch_obj,
                "applied_count": applied_count,
                "failed_count": failed_count,
                "change_ids": list(change_ids or []),
                "executed": applied_count > 0,
                "error_class": error_class,
                "message": message,
            }
            out.update(extra)
            return out

        try:
            actor_obj = _svc_attr("require_seo_apply", require_seo_apply)(actor)
        except access_denied_cls as exc:
            log_fn(
                actor=str(actor or "unknown"),
                action="seo_batch_apply_denied",
                target=site_id,
                target_id=batch_id,
                success=False,
                details={"reason": str(exc)},
            )
            return _err("AccessDenied", str(exc))

        allowed, gate_reason = _svc_attr("seo_write_allowed", seo_write_allowed)()
        if not allowed:
            err_cls, msg = _write_gate_failure(gate_reason)
            log_fn(
                actor=actor_obj.name,
                action="seo_batch_apply_blocked",
                target=site_id,
                target_id=batch_id,
                success=False,
                details={"reason": gate_reason},
            )
            return _err(err_cls, msg)

        initial = self.store.get_fix_batch(batch_id)
        if initial is None:
            return _err("BatchNotFound", f"SEO-batch '{batch_id}' hittades inte.")
        if str(initial.get("site_id") or "").lower() != str(site_id or "").strip().lower():
            return _err(
                "SiteMismatch",
                f"Batchen tillhör '{initial.get('site_id')}', inte '{site_id}'.",
                batch_obj=initial,
            )

        try:
            site = self._resolve_site(
                str(initial["site_id"]),
                market=initial.get("market") or None,
            )
        except Exception as exc:
            return _err(type(exc).__name__, str(exc)[:200], batch_obj=initial)

        bridge_media_fields = _svc_attr("_BRIDGE_MEDIA_FIELDS", _BRIDGE_MEDIA_FIELDS)
        bridge_meta_fields = _svc_attr("_BRIDGE_META_FIELDS", _BRIDGE_META_FIELDS)
        woo_content_fields = _svc_attr("_WOO_PRODUCT_CONTENT_FIELDS", _WOO_PRODUCT_CONTENT_FIELDS)
        wp_content_fields = _svc_attr("_WP_POST_CONTENT_FIELDS", _WP_POST_CONTENT_FIELDS)
        schema_fields = _svc_attr("_SCHEMA_FIELDS", _SCHEMA_FIELDS)

        stack = ExitStack()
        lock_timeout_cls = _svc_attr("LockTimeout", LockTimeout)
        try:
            stack.enter_context(
                hold_mut_fn(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks")
            )
            stack.enter_context(hold_site_fn(site.id))
        except lock_timeout_cls as exc:
            stack.close()
            return _err("LockTimeout", exc.message)
        except Exception:
            stack.close()
            raise
        with stack:
            batch = self.store.get_fix_batch(batch_id)
            if batch is None:
                return _err("BatchNotFound", f"SEO-batch '{batch_id}' hittades inte.")
            if batch.get("status") == "applying" and not batch.get("executed"):
                if not hmac.compare_digest(
                    str(expected_sha256 or "").strip(), str(batch.get("plan_sha256") or "")
                ):
                    return _err(
                        "PlanHashMismatch",
                        "SHA-256-hash matchar inte batchen — avstämning avbruten.",
                        batch_obj=batch,
                    )
                live_calls = gate_reason == "live"
                batch_market = (
                    str(batch.get("market") or "").strip().lower()
                    or (site.resolved_market() if hasattr(site, "resolved_market") and callable(site.resolved_market) else "")
                    or "no"
                )
                rec_items: list[dict[str, Any]] = []
                rec_cids: list[str] = []
                rec_applied = 0
                rec_unchanged = 0
                rec_drift = 0
                for raw_item in list(batch.get("items") or []):
                    item = dict(raw_item)
                    if item.get("status") == "applied" and item.get("change_id"):
                        rec_applied += 1
                        rec_cids.append(str(item["change_id"]))
                        rec_items.append(item)
                        continue
                    fix_type = str(item.get("fix_type") or "")
                    target_type = str(item.get("target_type") or "")
                    target_id = str(item.get("target_id") or "")
                    proposed = dict(item.get("proposed") or {})
                    before = dict(item.get("before") or {})
                    before_sha = str(item.get("before_sha256") or "")
                    pending_cid = str(item.get("pending_change_id") or "")
                    is_media = fix_type == "media_alt" or target_type == "media"
                    try:
                        cur_state, cur_sha = self._fetch_current_target_state(
                            site,
                            fix_type=fix_type,
                            target_type=target_type,
                            target_id=target_id,
                            market=batch_market,
                            proposed=proposed,
                            taxonomy=before.get("taxonomy") if target_type == "term" else None,
                        )
                    except Exception as exc:
                        rec_drift += 1
                        item["status"] = "failed"
                        item["error"] = f"ReconciliationUnavailable: {str(exc)[:160]}"
                        rec_items.append(item)
                        continue
                    if _proposed_matches_state(proposed, cur_state):
                        rec_after = {**before, **cur_state, **proposed}
                        rec_meta: dict[str, Any] = {
                            "batch_id": batch_id,
                            "audit_id": str(batch.get("audit_id") or ""),
                            "plan_sha256": str(batch.get("plan_sha256") or ""),
                            "fix_type": fix_type,
                            "target_type": target_type,
                            "target_id": target_id,
                            "market": batch_market,
                            "domain": batch_market,
                            "live_calls": live_calls,
                            "applied_fields": sorted(proposed.keys()),
                            "reconciled": True,
                        }
                        vcat = _finalize_vault_snapshots(
                            is_media=is_media,
                            target_type=target_type,
                            target_id=target_id,
                            before=before,
                            after_data=rec_after,
                            ledger_meta=rec_meta,
                        )
                        cid = self._finalize_vault_applied(
                            pending_change_id=pending_cid or None,
                            batch_id=batch_id,
                            site_id=site.id,
                            environment=site.environment,
                            category=vcat,
                            transport="reconciled",
                            actor=actor_obj.name,
                            summary=str(item.get("summary") or f"Batch {batch_id} {target_type}:{target_id}"),
                            target_ref=f"{target_type}:{target_id}",
                            before_data=before,
                            after_data=rec_after,
                            metadata=rec_meta,
                            verification_status="reconciled_after",
                        )
                        rec_cids.append(cid)
                        rec_applied += 1
                        item["status"] = "applied"
                        item["change_id"] = cid
                        item["error"] = ""
                    elif before_sha and hmac.compare_digest(cur_sha, before_sha):
                        self._finalize_vault_non_applied(
                            site_id=site.id,
                            change_id=pending_cid or None,
                            status="write_failed",
                            verification_status="reconciled_unchanged",
                            metadata_updates={"reconciled_unchanged": True, "write_outcome_unknown": False},
                        )
                        rec_unchanged += 1
                        item.pop("pending_change_id", None)
                        item["status"] = "pending"
                        item["error"] = ""
                    else:
                        self._finalize_vault_non_applied(
                            site_id=site.id,
                            change_id=pending_cid or None,
                            status="write_outcome_unknown",
                            verification_status="reconciliation_drift",
                            metadata_updates={"reconciliation_drift": True, "write_outcome_unknown": True},
                        )
                        rec_drift += 1
                        item["status"] = "drift"
                        item["error"] = "ReconciliationDrift"
                    rec_items.append(item)

                if rec_applied > 0 and rec_unchanged == 0 and rec_drift == 0:
                    done_batch = {
                        **batch,
                        "items": rec_items,
                        "status": "applied",
                        "executed": True,
                        "reconciled": True,
                        "applied_count": rec_applied,
                        "failed_count": 0,
                        "applied_change_ids": rec_cids,
                        "applied_at": _svc_attr("utc_now_iso", utc_now_iso)(),
                    }
                    self.store.compare_and_swap_fix_batch(
                        batch_id, expected_status="applying", new_batch=done_batch
                    )
                    return {
                        "ok": True,
                        "reconciled": True,
                        "batch_id": batch_id,
                        "batch": done_batch,
                        "applied_count": rec_applied,
                        "failed_count": 0,
                        "change_ids": rec_cids,
                        "executed": True,
                        "live_calls": live_calls,
                        "error_class": "",
                        "message": f"Batch {batch_id} avstämd mot fjärrläget ({rec_applied} ändringar).",
                    }
                if rec_applied == 0 and rec_drift == 0 and rec_unchanged > 0:
                    restored_batch = {
                        **batch,
                        "items": rec_items,
                        "status": "pending",
                        "executed": False,
                    }
                    self.store.compare_and_swap_fix_batch(
                        batch_id, expected_status="applying", new_batch=restored_batch
                    )
                    return _err(
                        "ReconciledUnchanged",
                        "Batchens fjärrläge var oförändrat; batchen återställdes till pending för omkörning.",
                        batch_obj=restored_batch,
                        reconciled=True,
                        plan_status="pending",
                    )
                partial_batch = {
                    **batch,
                    "items": rec_items,
                    "applied_count": rec_applied,
                    "failed_count": rec_drift + rec_unchanged,
                    "applied_change_ids": rec_cids,
                }
                self.store.compare_and_swap_fix_batch(
                    batch_id, expected_status="applying", new_batch=partial_batch
                )
                return _err(
                    "ReconciliationDrift",
                    "Batchens fjärrläge matchar inte entydigt före/efter; manuell granskning krävs.",
                    batch_obj=partial_batch,
                    applied_count=rec_applied,
                    failed_count=rec_drift + rec_unchanged,
                    change_ids=rec_cids,
                    reconciled=False,
                )

            if batch.get("status") != "pending" or batch.get("executed"):
                return _err(
                    "BatchAlreadyApplied",
                    f"Batchen har redan status '{batch.get('status')}'.",
                    batch_obj=batch,
                )

            raw_exp = str(batch.get("expires_at") or "").strip()
            if not raw_exp:
                return _err("InvalidBatch", "SEO-batchen saknar utgångsdatum.", batch_obj=batch)
            try:
                exp_dt = datetime.fromisoformat(raw_exp)
            except ValueError:
                return _err("InvalidBatch", "SEO-batchen har ogiltigt utgångsdatum.", batch_obj=batch)
            if exp_dt.tzinfo is None or exp_dt.utcoffset() is None:
                return _err("InvalidBatch", "SEO-batchens utgångsdatum saknar UTC-tidszon.", batch_obj=batch)
            if wall_clock.now() > exp_dt.astimezone(UTC):
                expired = {**batch, "status": "expired"}
                self.store.compare_and_swap_fix_batch(
                    batch_id, expected_status="pending", new_batch=expired
                )
                return _err(
                    "BatchExpired",
                    "SEO-batchen har löpt ut (12h TTL). Skapa en ny batch.",
                    batch_obj=expired,
                )

            if not hmac.compare_digest(
                str(expected_sha256 or "").strip(), str(batch.get("plan_sha256") or "")
            ):
                return _err(
                    "PlanHashMismatch",
                    "SHA-256-hash matchar inte batchen — applicering avbruten.",
                    batch_obj=batch,
                )

            claiming = {**batch, "status": "applying"}
            if not self.store.compare_and_swap_fix_batch(
                batch_id, expected_status="pending", new_batch=claiming
            ):
                return _err(
                    "BatchAlreadyApplied",
                    "Batchen har redan påbörjats eller applicerats.",
                    batch_obj=self.store.get_fix_batch(batch_id),
                )

            live_calls = gate_reason == "live"
            bridge = self._get_bridge(site)
            batch_market = (
                str(batch.get("market") or "").strip().lower()
                or (site.resolved_market() if hasattr(site, "resolved_market") and callable(site.resolved_market) else "")
                or "no"
            )
            has_bridge_meta = bridge is not None and hasattr(bridge, "seo_update_meta")
            has_bridge_media = bridge is not None and hasattr(bridge, "seo_update_media")

            _wp_client_cache: list[Any] = []
            _woo_client_cache: list[Any] = []

            def _get_wp() -> Any:
                if not _wp_client_cache:
                    _wp_client_cache.append(self._get_wp_client(site, market=batch_market))
                return _wp_client_cache[0]

            def _get_woo() -> Any:
                if not _woo_client_cache:
                    _woo_client_cache.append(self._get_woo_client(site, market=batch_market))
                return _woo_client_cache[0]

            # Phase A: Validate transport splits and run per-item drift checks before mutating
            tasks: list[dict[str, Any]] = []
            for raw_item in list(batch.get("items") or []):
                item = dict(raw_item)
                fix_type = str(item.get("fix_type") or "")
                target_type = str(item.get("target_type") or "")
                target_id = str(item.get("target_id") or "")
                proposed = dict(item.get("proposed") or {})
                before = dict(item.get("before") or {})
                expected_before_sha = str(item.get("before_sha256") or "")
                is_media_guess = fix_type == "media_alt" or target_type == "media"

                wp_client: Any = None
                woo_client: Any = None
                has_wp_media_update = False
                has_wp_entity_update = False
                has_woo_update = False

                if is_media_guess and not has_bridge_media:
                    wp_client = _get_wp()
                    has_wp_media_update = wp_client is not None and hasattr(wp_client, "update_media")
                elif not is_media_guess and target_type == "product":
                    # Only probe Woo client when non-bridge fields are present (or bridge is absent)
                    if not has_bridge_meta or any(k not in bridge_meta_fields for k in proposed):
                        woo_client = _get_woo()
                        has_woo_update = woo_client is not None and hasattr(woo_client, "update_product")
                elif not is_media_guess and target_type in {"page", "post"}:
                    if not has_bridge_meta or any(k not in bridge_meta_fields for k in proposed):
                        wp_client = _get_wp()
                        needed_fn = "update_page" if target_type == "page" else "update_post"
                        has_wp_entity_update = wp_client is not None and hasattr(wp_client, needed_fn)

                task: dict[str, Any] = {
                    "item": item,
                    "fix_type": fix_type,
                    "target_type": target_type,
                    "target_id": target_id,
                    "proposed": proposed,
                    "before": before,
                    "after_data": {**before, **proposed},
                    "expected_before_sha": expected_before_sha,
                    "write_plan": None,
                    "wp_client": wp_client,
                    "woo_client": woo_client,
                    "applied_fields": set(),
                    "transports_used": [],
                    "bridge_done": False,
                    "bridge_before": dict(before),
                    "bridge_after": {},
                    "bridge_after_sha": "",
                    "pending_change_id": None,
                    "error": "",
                }

                write_plan, plan_err = _plan_target_writes(
                    fix_type=fix_type,
                    target_type=target_type,
                    target_id=target_id,
                    proposed=proposed,
                    has_bridge_meta=has_bridge_meta,
                    has_bridge_media=has_bridge_media,
                    has_woo_update=has_woo_update,
                    has_wp_media_update=has_wp_media_update,
                    has_wp_entity_update=has_wp_entity_update,
                    bridge_media_fields=bridge_media_fields,
                    bridge_meta_fields=bridge_meta_fields,
                    woo_content_fields=woo_content_fields,
                    wp_content_fields=wp_content_fields,
                    schema_fields=schema_fields,
                )
                if plan_err is not None or write_plan is None:
                    err_cls, err_msg = plan_err or ("NoTransportAvailable", "Ingen skrivtransport.")
                    task["error"] = f"{err_cls}: {err_msg}"[:200]
                    tasks.append(task)
                    continue

                task["write_plan"] = write_plan
                try:
                    _cur_before, cur_sha = self._fetch_current_target_state(
                        site,
                        fix_type=fix_type,
                        target_type=target_type,
                        target_id=target_id,
                        market=batch_market,
                        proposed=proposed,
                    )
                    if expected_before_sha and not hmac.compare_digest(cur_sha, expected_before_sha):
                        raise RuntimeError("DriftDetected: målobjektet ändrades sedan batchen skapades")
                    pre_meta: dict[str, Any] = {
                        "batch_id": batch_id,
                        "audit_id": str(batch.get("audit_id") or ""),
                        "plan_sha256": str(batch.get("plan_sha256") or ""),
                        "fix_type": fix_type,
                        "target_type": target_type,
                        "target_id": target_id,
                        "market": batch_market,
                        "domain": batch_market,
                        "live_calls": live_calls,
                    }
                    pre_cat = _finalize_vault_snapshots(
                        is_media=bool(write_plan["is_media"]),
                        target_type=target_type,
                        target_id=target_id,
                        before=dict(before),
                        after_data=dict(task["after_data"]),
                        ledger_meta=pre_meta,
                    )
                    task["pending_change_id"] = self._prepare_vault_change(
                        site_id=site.id,
                        environment=site.environment,
                        category=pre_cat,
                        transport="bridge" if has_bridge_meta or has_bridge_media else "wp_rest",
                        actor=actor_obj.name,
                        summary=str(item.get("summary") or f"Batch {batch_id} {target_type}:{target_id}"),
                        target_ref=f"{target_type}:{target_id}",
                        before_data=before,
                        intended_after=task["after_data"],
                        metadata=pre_meta,
                        batch_id=batch_id,
                    )
                    if task["pending_change_id"]:
                        item["pending_change_id"] = task["pending_change_id"]
                except Exception as exc:
                    task["error"] = str(exc)[:200]
                tasks.append(task)

            claiming_items = [t["item"] for t in tasks]
            self.store.compare_and_swap_fix_batch(
                batch_id, expected_status="applying", new_batch={**claiming, "items": claiming_items}
            )

            # Phase B: Chunked Bridge batch writes (<= 50 items) with legacy-only per-item fallback
            def _record_bridge_result(t: dict[str, Any], row: dict[str, Any], *, is_media_kind: bool) -> None:
                if is_media_kind:
                    if row.get("after"):
                        t["after_data"] = {**t["after_data"], **dict(row["after"])}
                    if row.get("before"):
                        t["before"] = {**t["before"], **dict(row["before"])}
                    t["applied_fields"].update(t["write_plan"]["media_fields"].keys())
                else:
                    if row.get("after"):
                        t["bridge_after"] = dict(row["after"])
                        t["after_data"] = {**t["after_data"], **t["bridge_after"]}
                    if row.get("before"):
                        t["bridge_before"] = dict(row["before"])
                        t["before"] = {**t["before"], **t["bridge_before"]}
                    t["bridge_after_sha"] = str(row.get("after_sha256") or "")
                    t["applied_fields"].update(t["write_plan"]["bridge_fields"].keys())
                    if t["write_plan"]["bridge_covers_schema_json"]:
                        t["applied_fields"].add("schema_json")
                t["transports_used"].append("bridge")
                t["bridge_done"] = True

            def _run_bridge_batch_phase(
                phase_tasks: list[dict[str, Any]],
                *,
                is_media_kind: bool,
                batch_method: str,
                single_method: str,
                change_prefix: str,
            ) -> None:
                use_batch = bridge is not None and hasattr(bridge, batch_method)
                fail_label = "Bridge media update failed" if is_media_kind else "Bridge meta update failed"
                for chunk_idx, start in enumerate(range(0, len(phase_tasks), _SEO_BATCH_CHUNK_SIZE), start=1):
                    chunk = phase_tasks[start : start + _SEO_BATCH_CHUNK_SIZE]
                    fallback_to_single = not use_batch
                    if use_batch:
                        if is_media_kind:
                            payload_items = [
                                {
                                    "media_id": int(t["target_id"]),
                                    "fields": dict(t["write_plan"]["media_fields"]),
                                    **(
                                        {"expected_before_sha256": t["expected_before_sha"]}
                                        if t["expected_before_sha"]
                                        else {}
                                    ),
                                }
                                for t in chunk
                            ]
                        else:
                            payload_items = [
                                {
                                    "object_type": t["target_type"],
                                    "object_id": int(t["target_id"]),
                                    **(
                                        {"taxonomy": str(tax)}
                                        if t["target_type"] == "term"
                                        and (
                                            tax := (
                                                t.get("taxonomy")
                                                or (t.get("item") or {}).get("taxonomy")
                                                or (t.get("proposed") or {}).get("taxonomy")
                                            )
                                        )
                                        else {}
                                    ),
                                    "fields": dict(t["write_plan"]["bridge_fields"]),
                                    **(
                                        {"expected_before_sha256": t["expected_before_sha"]}
                                        if t["expected_before_sha"]
                                        else {}
                                    ),
                                }
                                for t in chunk
                            ]
                        try:
                            bres = getattr(bridge, batch_method)(
                                change_id=f"{batch_id}-{change_prefix}{chunk_idx}",
                                items=payload_items,
                            )
                            results = bres.get("results") if isinstance(bres, dict) else None
                            if isinstance(results, list) and len(results) == len(chunk):
                                for t, row in zip(chunk, results, strict=True):
                                    if isinstance(row, dict) and row.get("ok", True):
                                        _record_bridge_result(t, row, is_media_kind=is_media_kind)
                                    else:
                                        t["error"] = str((row or {}).get("error") or fail_label)[:200]
                                continue
                            if _is_legacy_batch_unsupported_response(bres):
                                use_batch = False
                                fallback_to_single = True
                            else:
                                raw_err = bres.get("error") if isinstance(bres, dict) else ""
                                err_msg = str(
                                    raw_err or f"{fail_label} (invalid batch response)"
                                )[:200]
                                for t in chunk:
                                    t["error"] = err_msg
                                continue
                        except Exception as exc:
                            if _is_legacy_batch_unsupported(exc):
                                use_batch = False
                                fallback_to_single = True
                            else:
                                _log.warning(
                                    "seo_batch_chunk_failed",
                                    extra={"batch_id": batch_id, "method": batch_method, "error": str(exc)[:200]},
                                )
                                err_msg = str(exc)[:200] or fail_label
                                for t in chunk:
                                    t["error"] = err_msg
                                continue

                    if fallback_to_single:
                        for t in chunk:
                            try:
                                if is_media_kind:
                                    res = getattr(bridge, single_method)(
                                        change_id=f"{batch_id}-{t['target_id']}",
                                        media_id=int(t["target_id"]),
                                        fields=dict(t["write_plan"]["media_fields"]),
                                        expected_before_sha256=t["expected_before_sha"],
                                    )
                                else:
                                    tax = (
                                        t.get("taxonomy")
                                        or (t.get("item") or {}).get("taxonomy")
                                        or (t.get("proposed") or {}).get("taxonomy")
                                    )
                                    res = getattr(bridge, single_method)(
                                        change_id=f"{batch_id}-{t['target_id']}",
                                        object_type=t["target_type"],
                                        object_id=int(t["target_id"]),
                                        fields=dict(t["write_plan"]["bridge_fields"]),
                                        expected_before_sha256=t["expected_before_sha"],
                                        taxonomy=str(tax) if t["target_type"] == "term" and tax else None,
                                    )
                                if not isinstance(res, dict) or not res.get("ok", True):
                                    raise RuntimeError(str((res or {}).get("error") or fail_label))
                                _record_bridge_result(t, res, is_media_kind=is_media_kind)
                            except Exception as exc:
                                t["error"] = str(exc)[:200]

            media_bridge_tasks = [
                t
                for t in tasks
                if not t["error"]
                and t["write_plan"] is not None
                and t["write_plan"]["is_media"]
                and has_bridge_media
            ]
            _run_bridge_batch_phase(
                media_bridge_tasks,
                is_media_kind=True,
                batch_method="seo_batch_update_media",
                single_method="seo_update_media",
                change_prefix="med",
            )

            meta_bridge_tasks = [
                t
                for t in tasks
                if not t["error"]
                and t["write_plan"] is not None
                and not t["write_plan"]["is_media"]
                and bool(t["write_plan"]["bridge_fields"])
                and has_bridge_meta
            ]
            _run_bridge_batch_phase(
                meta_bridge_tasks,
                is_media_kind=False,
                batch_method="seo_batch_update_meta",
                single_method="seo_update_meta",
                change_prefix="meta",
            )

            # Phase C: Execute remaining WP/Woo REST writes + record per-item Change Vault entries
            applied_count = 0
            failed_count = 0
            change_ids: list[str] = []
            updated_items: list[dict[str, Any]] = []

            for t in tasks:
                item = t["item"]
                fix_type = t["fix_type"]
                target_type = t["target_type"]
                target_id = t["target_id"]
                proposed = t["proposed"]

                if t["error"] or t["write_plan"] is None:
                    failed_count += 1
                    item["status"] = "failed"
                    item["error"] = t["error"] or "Okänt batchfel"
                    updated_items.append(item)
                    continue

                wp_plan = t["write_plan"]
                is_media = bool(wp_plan["is_media"])
                try:
                    if is_media and not t["bridge_done"]:
                        media_fields = wp_plan["media_fields"]
                        t["wp_client"].update_media(
                            int(target_id),
                            alt_text=media_fields.get("alt_text"),
                            title=media_fields.get("title"),
                            caption=media_fields.get("caption"),
                            description=media_fields.get("description"),
                        )
                        t["applied_fields"].update(media_fields.keys())
                        t["transports_used"].append("wp_rest")
                    elif not is_media:
                        self._apply_rest_entity_writes(
                            target_type=target_type,
                            obj_int=int(target_id),
                            woo_client=t["woo_client"],
                            wp_client=t["wp_client"],
                            woo_fields=wp_plan["woo_fields"],
                            wp_fields=wp_plan["wp_fields"],
                            after_data=t["after_data"],
                            applied_fields=t["applied_fields"],
                            transports_used=t["transports_used"],
                        )

                    missing_applied = sorted(set(proposed) - t["applied_fields"])
                    if not t["applied_fields"] or missing_applied:
                        raise RuntimeError(
                            f"UnsupportedFields: inte alla föreslagna fält skrevs ({', '.join(missing_applied)})"
                        )

                    transport_used = "+".join(t["transports_used"]) if t["transports_used"] else "bridge"
                    ledger_meta: dict[str, Any] = {
                        "batch_id": batch_id,
                        "audit_id": str(batch.get("audit_id") or ""),
                        "plan_sha256": str(batch.get("plan_sha256") or ""),
                        "fix_type": fix_type,
                        "target_type": target_type,
                        "target_id": target_id,
                        "market": batch_market,
                        "domain": batch_market,
                        "live_calls": live_calls,
                        "applied_fields": sorted(t["applied_fields"]),
                    }
                    vault_category = _finalize_vault_snapshots(
                        is_media=is_media,
                        target_type=target_type,
                        target_id=target_id,
                        before=t["before"],
                        after_data=t["after_data"],
                        ledger_meta=ledger_meta,
                    )

                    cid = self._finalize_vault_applied(
                        pending_change_id=t.get("pending_change_id"),
                        batch_id=batch_id,
                        site_id=site.id,
                        environment=site.environment,
                        category=vault_category,
                        transport=transport_used,
                        actor=actor_obj.name,
                        summary=str(item.get("summary") or f"Batch {batch_id} {target_type}:{target_id}"),
                        target_ref=f"{target_type}:{target_id}",
                        before_data=t["before"],
                        after_data=t["after_data"],
                        metadata=ledger_meta,
                    )
                    change_ids.append(cid)
                    applied_count += 1
                    item["status"] = "applied"
                    item["change_id"] = cid
                    item["error"] = ""
                except Exception as exc:
                    comp_info = None
                    if t["bridge_done"] and not is_media:
                        comp_info = self._compensate_bridge_meta(
                            site=site,
                            bridge=bridge,
                            actor_name=actor_obj.name,
                            ref_id=f"{batch_id}:{target_id}",
                            fix_type=fix_type,
                            target_type=target_type,
                            target_id=target_id,
                            market=batch_market,
                            live_calls=live_calls,
                            bridge_fields=wp_plan["bridge_fields"],
                            bridge_meta_fields=bridge_meta_fields,
                            bridge_before=t["bridge_before"],
                            bridge_after=t["bridge_after"] or t["after_data"],
                            bridge_after_sha=t["bridge_after_sha"],
                            failure_error=str(exc)[:200],
                            batch_id=batch_id,
                            extra_meta={"batch_id": batch_id, "plan_sha256": str(batch.get("plan_sha256") or "")},
                        )
                    self._finalize_vault_non_applied(
                        site_id=site.id,
                        change_id=t.get("pending_change_id"),
                        status="rolled_back" if (comp_info and comp_info.get("ok")) else "write_failed",
                        verification_status="write_failed",
                        metadata_updates={"write_outcome_unknown": False, "error": str(exc)[:200]},
                    )
                    failed_count += 1
                    item["status"] = "failed"
                    item["error"] = str(exc)[:200]

                updated_items.append(item)

            final_status = (
                "applied"
                if (applied_count > 0 and failed_count == 0)
                else ("partial" if applied_count > 0 else "failed")
            )
            batch["items"] = updated_items
            batch["status"] = final_status
            batch["executed"] = applied_count > 0
            batch["applied_count"] = applied_count
            batch["failed_count"] = failed_count
            batch["applied_change_ids"] = change_ids
            batch["applied_at"] = _svc_attr("utc_now_iso", utc_now_iso)()
            try:
                if not self.store.compare_and_swap_fix_batch(
                    batch_id, expected_status="applying", new_batch=batch
                ):
                    raise RuntimeError("Batch CAS transition applying->final failed")
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as post_exc:
                _log.warning(
                    "seo_batch_post_write_persist_failed",
                    extra={"batch_id": batch_id, "site_id": site.id, "error": str(post_exc)[:160]},
                )
                return _err(
                    "PostWritePersistenceFailed",
                    f"Batchskrivning utfördes men lokal kvittering misslyckades ({type(post_exc).__name__}).",
                    batch_obj=self.store.get_fix_batch(batch_id),
                    applied_count=applied_count,
                    failed_count=failed_count,
                    change_ids=change_ids,
                    remote_applied=applied_count > 0,
                    needs_reconciliation=True,
                )

            log_fn(
                actor=actor_obj.name,
                action="seo_batch_applied",
                target=site.id,
                target_id=batch_id,
                success=failed_count == 0 and applied_count > 0,
                details={
                    "status": final_status,
                    "applied_count": applied_count,
                    "failed_count": failed_count,
                    "change_ids": change_ids,
                    "live_calls": live_calls,
                },
            )
            ok_flag = applied_count > 0 and failed_count == 0
            return {
                "ok": ok_flag,
                "batch_id": batch_id,
                "batch": batch,
                "applied_count": applied_count,
                "failed_count": failed_count,
                "change_ids": change_ids,
                "executed": applied_count > 0,
                "live_calls": live_calls,
                "error_class": "" if ok_flag else ("PartialBatchFailure" if applied_count > 0 else "BatchApplyFailed"),
                "message": (
                    f"Batch {batch_id} applicerad ({applied_count} ändringar i Change Vault)."
                    if ok_flag
                    else f"Batch {batch_id}: {applied_count} applicerade, {failed_count} misslyckades."
                ),
            }

    def propose_batch_items(
        self,
        site_id: str,
        *,
        items: list[dict[str, Any]],
        market: str | None = None,
        summary: str = "",
        actor: str = "jonatan",
        source_ref: str = "",
    ) -> dict[str, Any]:
        """Create a SHA-256-pinned batch fix plan (``seob-*``) from explicit translation/SEO items."""
        actor_obj = _svc_attr("require_seo_propose", require_seo_propose)(actor)
        valid_fixes = _svc_attr("VALID_FIX_TYPES", VALID_FIX_TYPES)
        valid_targets = _svc_attr("VALID_TARGET_TYPES", VALID_TARGET_TYPES)
        numeric_targets = _svc_attr("_NUMERIC_TARGET_TYPES", _NUMERIC_TARGET_TYPES)
        allowed_fn = _svc_attr("_allowed_proposed_fields", _allowed_proposed_fields)

        if not isinstance(items, list) or not items:
            raise ValueError("items must be a non-empty list of batch fix specs")
        if len(items) > 200:
            raise ValueError("items batch exceeds maximum of 200 entries")

        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")

        pinned_items: list[dict[str, Any]] = []
        hash_items: list[dict[str, Any]] = []
        seen_fix_types: set[str] = set()

        for idx, raw in enumerate(items, start=1):
            if not isinstance(raw, dict):
                raise ValueError(f"Batch item #{idx} must be a dict")
            fix_type = str(raw.get("fix_type") or "").strip().lower()
            if fix_type not in valid_fixes:
                raise ValueError(f"Invalid fix_type {fix_type!r} in item #{idx}")
            target_type = str(raw.get("target_type") or "").strip().lower()
            if target_type not in valid_targets:
                raise ValueError(f"Invalid target_type {target_type!r} in item #{idx}")
            target_id = str(raw.get("target_id") if raw.get("target_id") is not None else "").strip()
            if not target_id:
                raise ValueError(f"target_id is required in item #{idx}")
            if target_type in numeric_targets and (not target_id.isdigit() or int(target_id) <= 0):
                raise ValueError(
                    f"target_id must be a positive integer for target_type={target_type!r} in item #{idx}"
                )

            raw_proposed = raw.get("proposed")
            if not isinstance(raw_proposed, dict) or not raw_proposed:
                raise ValueError(f"proposed must be a non-empty dict in item #{idx}")
            allowed_fields = allowed_fn(fix_type, target_type)
            disallowed = sorted(k for k in raw_proposed if k not in allowed_fields)
            if disallowed:
                raise ValueError(
                    f"Unsupported proposed field(s) {disallowed} for fix_type={fix_type!r}, "
                    f"target_type={target_type!r} in item #{idx}"
                )

            clean_tax = ""
            if target_type == "term":
                clean_tax = str(raw.get("taxonomy") or "product_cat").strip().lower()
                if clean_tax not in {"product_cat", "product_tag"}:
                    raise ValueError(
                        f"Invalid taxonomy {clean_tax!r} in item #{idx}; allowed: product_cat, product_tag"
                    )

            proposed = dict(raw_proposed)
            before, before_sha = self._fetch_current_target_state(
                site,
                fix_type=fix_type,
                target_type=target_type,
                target_id=target_id,
                market=mkt,
                proposed=proposed,
                taxonomy=clean_tax or None,
            )
            if clean_tax:
                before["taxonomy"] = clean_tax

            seen_fix_types.add(fix_type)
            pinned_entry: dict[str, Any] = {
                "index": idx,
                "fix_type": fix_type,
                "target_type": target_type,
                "target_id": target_id,
                "url": str(raw.get("url") or ""),
                "summary": str(raw.get("summary") or f"{fix_type} {target_type}:{target_id}"),
                "issue_codes": list(raw.get("issue_codes") or []),
                "before": before,
                "proposed": proposed,
                "before_sha256": before_sha,
                "status": "pending",
                "change_id": "",
                "error": "",
            }
            if clean_tax:
                pinned_entry["taxonomy"] = clean_tax
            pinned_items.append(pinned_entry)

            hash_entry: dict[str, Any] = {
                "fix_type": fix_type,
                "target_type": target_type,
                "target_id": target_id,
                "before_sha256": before_sha,
                "proposed": proposed,
            }
            if clean_tax:
                hash_entry["taxonomy"] = clean_tax
            hash_items.append(hash_entry)

        scope = (
            "media_alt"
            if seen_fix_types == {"media_alt"}
            else ("seo_meta" if seen_fix_types == {"seo_meta"} else "all")
        )
        ttl_hours = _svc_attr("FIX_PLAN_TTL_HOURS", FIX_PLAN_TTL_HOURS)
        now_dt = wall_clock.now()
        expires_dt = now_dt + timedelta(hours=ttl_hours)
        batch_id = _svc_attr("new_seo_id", new_seo_id)("seob")
        clean_ref = str(source_ref or "").strip()[:80]
        manifest_sha = _svc_attr("canonical_sha256", canonical_sha256)(
            {
                "batch_id": batch_id,
                "site_id": site.id,
                "audit_id": clean_ref,
                "market": mkt,
                "scope": scope,
                "items": hash_items,
            }
        )
        clean_summary = (
            " ".join(str(summary or "").split())[:220]
            or f"SEO-översättningsbatch ({len(pinned_items)} objekt)"
        )
        batch_cls = _svc_attr("SeoFixBatch", SeoFixBatch)
        batch = batch_cls(
            batch_id=batch_id,
            site_id=site.id,
            audit_id=clean_ref,
            market=mkt,
            scope=scope,
            summary=clean_summary,
            items=pinned_items,
            item_count=len(pinned_items),
            plan_sha256=manifest_sha,
            status="pending",
            executed=False,
            approval_required=True,
            created_at=now_dt.isoformat(),
            expires_at=expires_dt.isoformat(),
            actor=actor_obj.name,
        )
        batch_dict = batch.to_dict()
        self.store.save_fix_batch(batch_dict)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_batch_proposed",
            target=site.id,
            target_id=batch_id,
            details={
                "source_ref": clean_ref,
                "scope": scope,
                "item_count": len(pinned_items),
                "plan_sha256": manifest_sha,
            },
        )
        return {"ok": True, "batch": batch_dict}

    # --- Redirect Proposals & Apply (seor-*) ------------------------------ #

    @staticmethod
    def _validate_redirect_rules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(rules, list) or not rules:
            raise ValueError("rules must be a non-empty list of redirect dicts")
        if len(rules) > 100:
            raise ValueError("Redirect batch exceeds maximum of 100 rules")
        allowed_codes = {301, 302, 307, 308, 410, 451}
        validated: list[dict[str, Any]] = []
        for idx, raw in enumerate(rules, start=1):
            if not isinstance(raw, dict):
                raise ValueError(f"Redirect rule #{idx} must be a dict")
            op = str(raw.get("op") or "upsert").strip().lower()
            if op not in {"upsert", "delete"}:
                raise ValueError(f"Invalid redirect op {op!r} in rule #{idx}")
            source = str(raw.get("source") or "").strip()
            if not source.startswith("/") or "//" in source or "\x00" in source or ".." in source:
                raise ValueError(f"Invalid redirect source {source!r} in rule #{idx}")
            code = int(raw.get("status_code") or 301)
            if code not in allowed_codes:
                raise ValueError(f"Unsupported redirect status_code {code} in rule #{idx}")
            target = str(raw.get("target") or "").strip()
            if op != "delete":
                if code in {410, 451}:
                    target = ""
                else:
                    if not target or not (
                        target.startswith("/") or target.startswith(("https://", "http://"))
                    ):
                        raise ValueError(f"Invalid redirect target {target!r} in rule #{idx}")
                    if target.startswith("/") and target.rstrip("/") == source.rstrip("/"):
                        raise ValueError(f"Redirect self-loop in rule #{idx}: {source!r}")
            validated.append(
                {
                    "op": op,
                    "source": source,
                    "target": target,
                    "status_code": code,
                    "enabled": bool(raw.get("enabled", True)),
                }
            )
        return validated

    def propose_redirects(
        self,
        site_id: str,
        *,
        rules: list[dict[str, Any]],
        mode: str = "merge",
        market: str | None = None,
        summary: str = "",
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Create a SHA-256-pinned redirect plan (``seor-*``) backed by Bridge ``GET /seo/redirects``."""
        actor_obj = _svc_attr("require_seo_propose", require_seo_propose)(actor)
        clean_mode = str(mode or "merge").strip().lower()
        if clean_mode not in {"merge", "replace"}:
            raise ValueError("mode must be 'merge' or 'replace'")
        clean_rules = self._validate_redirect_rules(rules)
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")

        bridge = self._get_bridge(site)
        before_provider = "none"
        before_rules: list[dict[str, Any]] = []
        before_sha = ""
        if bridge is not None and hasattr(bridge, "seo_redirects"):
            snap = bridge.seo_redirects()
            if isinstance(snap, dict) and snap.get("ok"):
                before_provider = str(snap.get("provider") or "option")
                before_rules = list(snap.get("redirects") or [])
                before_sha = str(snap.get("before_sha256") or "")
        if not before_sha:
            before_sha = _svc_attr("canonical_sha256", canonical_sha256)(
                {"provider": before_provider, "redirects": before_rules}
            )

        ttl_hours = _svc_attr("FIX_PLAN_TTL_HOURS", FIX_PLAN_TTL_HOURS)
        now_dt = wall_clock.now()
        expires_dt = now_dt + timedelta(hours=ttl_hours)
        plan_id = f"seor-{uuid.uuid4().hex[:12]}"
        plan_sha = _svc_attr("canonical_sha256", canonical_sha256)(
            {
                "plan_id": plan_id,
                "site_id": site.id,
                "market": mkt,
                "mode": clean_mode,
                "before_sha256": before_sha,
                "rules": clean_rules,
            }
        )
        clean_summary = (
            " ".join(str(summary or "").split())[:220]
            or f"SEO-omdirigeringar ({len(clean_rules)} regler, {clean_mode})"
        )
        plan_dict: dict[str, Any] = {
            "plan_id": plan_id,
            "site_id": site.id,
            "market": mkt,
            "mode": clean_mode,
            "summary": clean_summary,
            "provider": before_provider,
            "before": {"provider": before_provider, "redirects": before_rules},
            "rules": clean_rules,
            "before_sha256": before_sha,
            "plan_sha256": plan_sha,
            "status": "pending",
            "executed": False,
            "approval_required": True,
            "created_at": now_dt.isoformat(),
            "expires_at": expires_dt.isoformat(),
            "actor": actor_obj.name,
            "applied_change_id": "",
            "applied_at": "",
        }
        self.store.save_redirect_plan(plan_dict)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_redirects_proposed",
            target=site.id,
            target_id=plan_id,
            details={
                "rule_count": len(clean_rules),
                "mode": clean_mode,
                "plan_sha256": plan_sha,
            },
        )
        return {"ok": True, "plan": plan_dict}

    def get_redirect_plan(self, plan_id: str) -> dict[str, Any] | None:
        return self.store.get_redirect_plan(plan_id)

    def list_redirect_plans(
        self, site_id: str | None = None, *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return self.store.list_redirect_plans(site_id=site_id, limit=limit)

    def apply_redirects(
        self,
        site_id: str,
        plan_id: str,
        *,
        expected_sha256: str,
        actor: str = "oscar",
    ) -> dict[str, Any]:
        """Apply a SHA-256-pinned redirect plan (Oscar ``WP_OPS_ADMIN`` ONLY) with Change Vault snapshot."""
        log_fn = _svc_attr("log_action", log_action)
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)
        lock_timeout_cls = _svc_attr("LockTimeout", LockTimeout)

        def _err(error_class: str, message: str, **extra: Any) -> dict[str, Any]:
            out: dict[str, Any] = {
                "ok": False,
                "plan_id": str(plan_id or ""),
                "change_id": "",
                "executed": False,
                "live_calls": False,
                "error_class": error_class,
                "message": message,
            }
            out.update(extra)
            return out

        try:
            actor_obj = _svc_attr("require_seo_apply", require_seo_apply)(actor)
        except access_denied_cls as exc:
            log_fn(
                actor=str(actor or "unknown"),
                action="seo_redirects_apply_denied",
                target=site_id,
                target_id=plan_id,
                success=False,
                details={"reason": str(exc)},
            )
            return _err("AccessDenied", str(exc))

        allowed, gate_reason = _svc_attr("seo_write_allowed", seo_write_allowed)()
        if not allowed:
            err_cls, msg = _write_gate_failure(gate_reason)
            return _err(err_cls, msg)

        initial = self.store.get_redirect_plan(plan_id)
        if initial is None:
            return _err("PlanNotFound", f"Redirect-plan '{plan_id}' hittades inte.")
        if str(initial.get("site_id") or "").lower() != str(site_id or "").strip().lower():
            return _err(
                "SiteMismatch",
                f"Redirect-planen tillhör '{initial.get('site_id')}', inte '{site_id}'.",
            )

        site = self._resolve_site(
            str(initial["site_id"]),
            market=initial.get("market") or None,
        )
        stack = ExitStack()
        try:
            stack.enter_context(
                hold_mut_fn(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks")
            )
            stack.enter_context(hold_site_fn(site.id))
        except lock_timeout_cls as exc:
            stack.close()
            return _err("LockTimeout", exc.message)
        except Exception:
            stack.close()
            raise
        with stack:
            plan = self.store.get_redirect_plan(plan_id)
            if plan is None:
                return _err("PlanNotFound", f"Redirect-plan '{plan_id}' hittades inte.")
            if plan.get("status") == "applying" and not plan.get("executed"):
                if not hmac.compare_digest(
                    str(expected_sha256 or "").strip(), str(plan.get("plan_sha256") or "")
                ):
                    return _err("PlanHashMismatch", "SHA-256-hash matchar inte redirect-planen.")
                bridge = self._get_bridge(site)
                if bridge is None or not hasattr(bridge, "seo_redirects"):
                    return _err(
                        "ReconciliationUnavailable",
                        "Azom Ops Bridge (seo_redirects) saknas för avstämning.",
                        reconciled=False,
                    )
                try:
                    snap_cur = bridge.seo_redirects() or {}
                except Exception as exc:
                    return _err(
                        "ReconciliationUnavailable",
                        f"Kunde inte läsa omdirigeringar för avstämning ({type(exc).__name__}).",
                        reconciled=False,
                    )
                cur_redirects = [
                    r for r in list(snap_cur.get("redirects") or []) if isinstance(r, dict)
                ]
                before_snap = dict(plan.get("before") or {})
                before_rules = [
                    r for r in list(before_snap.get("redirects") or []) if isinstance(r, dict)
                ]
                before_sha = str(plan.get("before_sha256") or "")
                rules = list(plan.get("rules") or [])
                pending_cid = str(plan.get("pending_change_id") or "")
                live_calls = gate_reason == "live"
                provider_name = str(
                    snap_cur.get("provider") or before_snap.get("provider") or plan.get("provider") or "option"
                )
                before_vault = {
                    "provider": str(before_snap.get("provider") or plan.get("provider") or "option"),
                    "redirects": before_rules,
                    "before_sha256": str(before_snap.get("before_sha256") or before_sha),
                }
                cur_sha = str(snap_cur.get("before_sha256") or snap_cur.get("sha256") or "")
                if _redirects_match_rules(rules, cur_redirects):
                    after_vault = {
                        "provider": provider_name,
                        "redirects": cur_redirects,
                        "after_sha256": cur_sha,
                    }
                    change_id = self._finalize_vault_applied(
                        pending_change_id=pending_cid or None,
                        site_id=site.id,
                        environment=site.environment,
                        category="seo_redirect",
                        transport="reconciled",
                        actor=actor_obj.name,
                        summary=str(plan.get("summary") or f"SEO-omdirigeringar ({len(rules)} regler)"),
                        target_ref=f"seo_redirect:{plan_id}",
                        before_data=before_vault,
                        after_data=after_vault,
                        metadata={
                            "plan_id": plan_id,
                            "plan_sha256": str(plan.get("plan_sha256") or ""),
                            "mode": str(plan.get("mode") or "merge"),
                            "rule_count": len(rules),
                            "after_sha256": cur_sha,
                            "live_calls": live_calls,
                            "reconciled": True,
                        },
                        verification_status="reconciled_after",
                    )
                    done_plan = {
                        **plan,
                        "status": "applied",
                        "executed": True,
                        "reconciled": True,
                        "applied_change_id": change_id,
                        "applied_at": _svc_attr("utc_now_iso", utc_now_iso)(),
                    }
                    self.store.compare_and_swap_redirect_plan(
                        plan_id, expected_status="applying", new_plan=done_plan
                    )
                    return {
                        "ok": True,
                        "reconciled": True,
                        "plan_id": plan_id,
                        "change_id": change_id,
                        "executed": True,
                        "live_calls": live_calls,
                        "after_sha256": cur_sha,
                        "error_class": "",
                        "message": f"Avbruten redirect-plan avstämd och slutförd ({change_id}).",
                    }
                if (before_sha and cur_sha and hmac.compare_digest(cur_sha, before_sha)) or (
                    cur_redirects == before_rules
                ):
                    self._finalize_vault_non_applied(
                        site_id=site.id,
                        change_id=pending_cid or None,
                        status="write_failed",
                        verification_status="reconciled_unchanged",
                        metadata_updates={"reconciled_unchanged": True, "write_outcome_unknown": False},
                    )
                    restored = {k: v for k, v in plan.items() if k != "pending_change_id"}
                    restored["status"] = "pending"
                    restored["executed"] = False
                    self.store.compare_and_swap_redirect_plan(
                        plan_id, expected_status="applying", new_plan=restored
                    )
                    return _err(
                        "ReconciledUnchanged",
                        "Fjärrläget var oförändrat; redirect-planen återställdes till pending.",
                        reconciled=True,
                        plan_status="pending",
                    )
                self._finalize_vault_non_applied(
                    site_id=site.id,
                    change_id=pending_cid or None,
                    status="write_outcome_unknown",
                    verification_status="reconciliation_drift",
                    metadata_updates={"reconciliation_drift": True, "write_outcome_unknown": True},
                )
                return _err(
                    "ReconciliationDrift",
                    "Omdirigeringarnas fjärrläge matchar varken före eller efter; manuell granskning krävs.",
                    reconciled=False,
                )

            if plan.get("status") != "pending" or plan.get("executed"):
                return _err("PlanAlreadyApplied", f"Planen har redan status '{plan.get('status')}'.")

            raw_exp = str(plan.get("expires_at") or "").strip()
            if not raw_exp:
                return _err("InvalidPlan", "Redirect-planen saknar utgångsdatum.")
            try:
                exp_dt = datetime.fromisoformat(raw_exp)
            except ValueError:
                return _err("InvalidPlan", "Redirect-planen har ogiltigt utgångsdatum.")
            if exp_dt.tzinfo is None or exp_dt.utcoffset() is None:
                return _err("InvalidPlan", "Redirect-planens utgångsdatum saknar UTC-tidszon.")
            if wall_clock.now() > exp_dt.astimezone(UTC):
                self.store.compare_and_swap_redirect_plan(
                    plan_id, expected_status="pending", new_plan={**plan, "status": "expired"}
                )
                return _err("PlanExpired", "Redirect-planen har löpt ut (12h TTL). Skapa en ny plan.")

            if not hmac.compare_digest(
                str(expected_sha256 or "").strip(), str(plan.get("plan_sha256") or "")
            ):
                return _err("PlanHashMismatch", "SHA-256-hash matchar inte redirect-planen.")

            bridge = self._get_bridge(site)
            if bridge is None or not hasattr(bridge, "seo_apply_redirects"):
                return _err(
                    "NoTransportAvailable",
                    "Azom Ops Bridge (seo_apply_redirects) är inte tillgänglig.",
                )

            claiming_redir = {**plan, "status": "applying"}
            if not self.store.compare_and_swap_redirect_plan(
                plan_id, expected_status="pending", new_plan=claiming_redir
            ):
                return _err("PlanAlreadyApplied", "Redirect-planen har redan påbörjats eller applicerats.")

            live_calls = gate_reason == "live"
            before_sha = str(plan.get("before_sha256") or "")
            rules = list(plan.get("rules") or [])
            before_snap = dict(plan.get("before") or {})
            before_vault = {
                "provider": str(before_snap.get("provider") or plan.get("provider") or "option"),
                "redirects": list(before_snap.get("redirects") or []),
                "before_sha256": str(before_snap.get("before_sha256") or before_sha),
            }
            intended_redirects = {
                "provider": before_vault["provider"],
                "rules": rules,
                "redirects": rules,
            }
            pending_change_id: str | None = None
            try:
                pending_change_id = self._prepare_vault_change(
                    site_id=site.id,
                    environment=site.environment,
                    category="seo_redirect",
                    transport="bridge",
                    actor=actor_obj.name,
                    summary=str(plan.get("summary") or f"SEO-omdirigeringar ({len(rules)} regler)"),
                    target_ref=f"seo_redirect:{plan_id}",
                    before_data=before_vault,
                    intended_after=intended_redirects,
                    metadata={
                        "plan_id": plan_id,
                        "plan_sha256": str(plan.get("plan_sha256") or ""),
                        "mode": str(plan.get("mode") or "merge"),
                        "rule_count": len(rules),
                        "live_calls": live_calls,
                    },
                )
                if pending_change_id:
                    claiming_redir = {**claiming_redir, "pending_change_id": pending_change_id}
                    self.store.compare_and_swap_redirect_plan(
                        plan_id, expected_status="applying", new_plan=claiming_redir
                    )
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as prep_exc:
                self.store.compare_and_swap_redirect_plan(
                    plan_id, expected_status="applying", new_plan=plan
                )
                log_fn(
                    actor=actor_obj.name,
                    action="seo_redirects_apply_failed",
                    target=site.id,
                    target_id=plan_id,
                    success=False,
                    details={"error": f"prepare_change:{str(prep_exc)[:180]}"},
                )
                return _err(
                    type(prep_exc).__name__,
                    f"Kunde inte förbereda Change Vault-logg innan skrivning: {str(prep_exc)[:200]}",
                )

            try:
                apply_fn = bridge.seo_apply_redirects
                sig = inspect.signature(apply_fn)
                call_kw: dict[str, Any] = {
                    "change_id": plan_id,
                    "rules": rules,
                    "expected_before_sha256": before_sha,
                }
                if "mode" in sig.parameters:
                    call_kw["mode"] = str(plan.get("mode") or "merge")
                res = apply_fn(**call_kw)
                if not isinstance(res, dict) or not res.get("ok"):
                    raise RuntimeError(str((res or {}).get("error") or "Bridge redirect apply failed"))
            except Exception as exc:
                self._finalize_vault_non_applied(
                    site_id=site.id,
                    change_id=pending_change_id,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={"write_outcome_unknown": False, "error": str(exc)[:200]},
                )
                self.store.compare_and_swap_redirect_plan(
                    plan_id, expected_status="applying", new_plan=plan
                )
                log_fn(
                    actor=actor_obj.name,
                    action="seo_redirects_apply_failed",
                    target=site.id,
                    target_id=plan_id,
                    success=False,
                    details={"error": str(exc)[:200]},
                )
                return _err(type(exc).__name__, f"Kunde inte applicera omdirigeringar: {str(exc)[:200]}")

            before_snap = dict(res.get("before") or plan.get("before") or {})
            after_snap = dict(res.get("after") or {})
            after_sha = str(res.get("after_sha256") or "")
            before_vault = {
                "provider": str(before_snap.get("provider") or plan.get("provider") or "option"),
                "redirects": list(before_snap.get("redirects") or []),
                "before_sha256": str(res.get("before_sha256") or before_sha),
            }
            after_vault = {
                "provider": str(after_snap.get("provider") or res.get("provider") or before_vault["provider"]),
                "redirects": list(after_snap.get("redirects") or []),
                "after_sha256": after_sha,
            }
            try:
                change_id = self._finalize_vault_applied(
                    pending_change_id=pending_change_id,
                    site_id=site.id,
                    environment=site.environment,
                    category="seo_redirect",
                    transport="bridge",
                    actor=actor_obj.name,
                    summary=str(plan.get("summary") or f"SEO-omdirigeringar ({len(rules)} regler)"),
                    target_ref=f"seo_redirect:{plan_id}",
                    before_data=before_vault,
                    after_data=after_vault,
                    metadata={
                        "plan_id": plan_id,
                        "plan_sha256": str(plan.get("plan_sha256") or ""),
                        "mode": str(plan.get("mode") or "merge"),
                        "rule_count": len(rules),
                        "after_sha256": after_sha,
                        "live_calls": live_calls,
                    },
                )
                applied_redir = {
                    **claiming_redir,
                    "status": "applied",
                    "executed": True,
                    "applied_change_id": change_id,
                    "applied_at": _svc_attr("utc_now_iso", utc_now_iso)(),
                }
                if not self.store.compare_and_swap_redirect_plan(
                    plan_id, expected_status="applying", new_plan=applied_redir
                ):
                    raise RuntimeError("Redirect plan CAS transition applying->applied failed")
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as post_exc:
                _log.warning(
                    "seo_redirects_post_write_persist_failed",
                    extra={"plan_id": plan_id, "site_id": site.id, "error": str(post_exc)[:160]},
                )
                self._finalize_vault_non_applied(
                    site_id=site.id,
                    change_id=pending_change_id,
                    status="write_outcome_unknown",
                    verification_status="post_write_persist_failed",
                    metadata_updates={"write_outcome_unknown": True, "error_class": type(post_exc).__name__},
                )
                return _err(
                    "PostWritePersistenceFailed",
                    f"Omdirigeringar applicerades men lokal kvittering misslyckades ({type(post_exc).__name__}).",
                    remote_applied=True,
                    pending_change_id=pending_change_id or "",
                    needs_reconciliation=True,
                )

            log_fn(
                actor=actor_obj.name,
                action="seo_redirects_applied",
                target=site.id,
                target_id=plan_id,
                success=True,
                details={
                    "change_id": change_id,
                    "rule_count": len(rules),
                    "live_calls": live_calls,
                },
            )
            return {
                "ok": True,
                "plan_id": plan_id,
                "change_id": change_id,
                "executed": True,
                "live_calls": live_calls,
                "after_sha256": after_sha,
                "error_class": "",
                "message": f"Omdirigeringar applicerade och sparade i Change Vault ({change_id}).",
            }


__all__ = [
    "SeoProposalsMixin",
    "TargetNotFound",
    "_BRIDGE_MEDIA_FIELDS",
    "_BRIDGE_META_FIELDS",
    "_ENTITY_SNAPSHOT_KEYS",
    "_MAX_BRIDGE_LOOKUP_PAGES",
    "_MEDIA_SNAPSHOT_KEYS",
    "_NUMERIC_TARGET_TYPES",
    "_SCHEMA_FIELDS",
    "_WOO_PRODUCT_CONTENT_FIELDS",
    "_WP_POST_CONTENT_FIELDS",
    "_allowed_proposed_fields",
    "_entity_snapshot_sha256",
    "_media_snapshot_sha256",
]
