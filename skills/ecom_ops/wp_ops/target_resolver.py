"""Unified target entity resolution, permalink resolution, and page/product verification."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse


def _norm_name(raw: Any) -> str:
    return " ".join(str(raw or "").split()).strip().lower()


def _norm_slug(raw: Any) -> str:
    return str(raw or "").strip().strip("/").lower()


def resolve_product_target(
    *,
    spec: Mapping[str, Any],
    current_product: Mapping[str, Any] | None,
    site_id: str,
    pid: str,
    staging_identities: list[dict[str, Any]] | None = None,
    require_staging_identity: bool = False,
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Fail-closed entity resolution checking ID, SKU, slug, expected_name (P1-4), and staging binding."""
    if not isinstance(current_product, Mapping) or not current_product:
        return None, (
            "ProductNotFound",
            f"Produkt #{pid} hittades inte på {site_id}.",
        )

    actual_id = str(current_product.get("id") or pid).strip()
    if pid and actual_id and actual_id != str(pid).strip():
        return None, (
            "ProductIdentityMismatch",
            f"Produkt-ID {actual_id} matchar inte förväntat produkt-ID {pid}.",
        )

    actual_slug = _norm_slug(current_product.get("slug"))
    actual_sku = str(current_product.get("sku") or "").strip().lower()
    actual_name = _norm_name(current_product.get("name"))

    exp_sku = str(spec.get("sku") or spec.get("expected_sku") or "").strip().lower()
    path_slug = _norm_slug(str(spec.get("product_path") or "").rsplit("/", 1)[-1])
    exp_slug = _norm_slug(spec.get("expected_slug")) or path_slug
    exp_name = _norm_name(spec.get("expected_name"))
    fields = spec.get("fields") if isinstance(spec.get("fields"), Mapping) else {}
    target_new_slug = _norm_slug(fields.get("slug"))

    stg_row: dict[str, Any] | None = None
    if require_staging_identity:
        matches: list[dict[str, Any]] = []
        for row in staging_identities or []:
            if not isinstance(row, dict):
                continue
            r_pid = str(row.get("product_id") or "").strip()
            r_sku = str(row.get("sku") or "").strip().lower()
            r_slug = _norm_slug(row.get("slug"))
            r_prev_slug = _norm_slug(row.get("previous_slug"))
            if (
                r_pid == pid
                or (actual_sku and r_sku and r_sku == actual_sku)
                or (actual_slug and r_slug and r_slug == actual_slug)
                or (actual_slug and r_prev_slug and r_prev_slug == actual_slug)
            ):
                matches.append(row)
        if not matches:
            return None, (
                "ProductIdentityMissing",
                f"Produkt #{pid} saknar kopplat godkänt staging-underlag — promotion nekas.",
            )
        if len(matches) > 1:
            return None, (
                "ProductIdentityAmbiguous",
                f"Produkt #{pid} matchar flera godkända staging-poster — promotion nekas.",
            )
        stg_row = matches[0]
        stg_slug = _norm_slug(stg_row.get("previous_slug") or stg_row.get("slug"))
        stg_sku = str(stg_row.get("sku") or "").strip().lower()
        if not (stg_slug or stg_sku) or not (actual_slug or actual_sku):
            return None, (
                "ProductIdentityMissing",
                f"Produkt #{pid} saknar obligatorisk produktidentitet (slug/SKU) i staging eller produktion — promotion nekas.",
            )
        if stg_slug and actual_slug != stg_slug:
            return None, (
                "ProductIdentityMismatch",
                f"Produkt #{pid} på {site_id} har slug '{actual_slug}' men staging hade '{stg_slug}'.",
            )
        if stg_sku and actual_sku != stg_sku:
            return None, (
                "ProductIdentityMismatch",
                f"Produkt #{pid} på {site_id} har SKU '{actual_sku}' men staging hade '{stg_sku}'.",
            )

    if exp_slug and actual_slug and actual_slug != exp_slug and target_new_slug != actual_slug:
        return None, (
            "ProductIdentityMismatch",
            f"Produkt #{pid} ({actual_slug}) matchar inte förväntad produktsökväg ({exp_slug}).",
        )
    if exp_sku and actual_sku != exp_sku:
        return None, (
            "ProductIdentityMismatch",
            f"Produkt #{pid} SKU '{actual_sku}' matchar inte förväntat SKU '{exp_sku}'.",
        )
    if exp_name and actual_name != exp_name:
        return None, (
            "ProductNameMismatch",
            (
                f"Produkt #{pid} har namn '{current_product.get('name') or ''}' "
                f"vilket inte matchar förväntat namn '{spec.get('expected_name') or ''}'."
            ),
        )

    return {
        "actual_slug": actual_slug,
        "actual_sku": actual_sku,
        "actual_name": str(current_product.get("name") or ""),
        "staging_row": stg_row,
    }, None


def resolve_page_target_mode(
    *,
    target_mode: str,
    action: str,
    existing_page_id: int | None,
    found_pid: int | None,
    before_status: str,
    effective_slug: str,
    site_id: str,
    requested_page_id: int | None,
    current_before_sha: str,
) -> tuple[str, str] | None:
    """Enforce fail-closed WordPress page target_mode semantics (P1-1)."""
    if (
        target_mode == "create_new"
        or (target_mode == "auto" and before_status == "publish")
    ) and existing_page_id is None and action == "update":
        return (
            "PageSlugConflict",
            (
                f"Sidan '/{effective_slug}/' finns redan på {site_id} "
                f"(ID #{found_pid or '?'}, status={before_status or 'okänd'}). "
                "Skapande av ny sida får inte skriva över en befintlig sida — använd "
                "target_mode='update_existing' med expected_before_sha256 eller target_mode='review_copy'."
            ),
        )
    if target_mode == "update_existing" and existing_page_id is None and action == "create":
        target_label = f"#{requested_page_id}" if requested_page_id else f"'/{effective_slug}/'"
        return (
            "PageNotFound",
            (
                f"Målsida {target_label} hittades inte på {site_id} för target_mode='update_existing' "
                "— skapande av en ny duplicerad sida tillåts inte."
            ),
        )
    return None


def resolve_product_permalink(
    product: Mapping[str, Any],
    *,
    site_canonical_url: str,
    fallback_slug: str = "",
) -> dict[str, Any]:
    """Resolve authoritative product permalink + path from WooCommerce readback (P1-3)."""
    verified_slug = _norm_slug(product.get("slug")) or _norm_slug(fallback_slug)
    site_parsed = urlparse(str(site_canonical_url or "").strip())
    expected_host = (site_parsed.hostname or "").strip().lower()
    base_url = str(site_canonical_url or "").strip().rstrip("/")

    for key in ("permalink", "url", "product_url"):
        raw = str(product.get(key) or "").strip()
        if not raw:
            continue
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        actual_host = (parsed.hostname or "").strip().lower()
        if expected_host and actual_host != expected_host:
            return {
                "slug": verified_slug,
                "permalink": raw,
                "path": parsed.path or "/",
                "source": key,
                "host_mismatch": True,
                "expected_host": expected_host,
                "actual_host": actual_host,
            }
        path = parsed.path or "/"
        if not path.startswith("/"):
            path = f"/{path}"
        return {
            "slug": verified_slug,
            "permalink": raw,
            "path": path,
            "source": key,
            "host_mismatch": False,
        }

    fallback_path = f"/product/{verified_slug}/" if verified_slug else ""
    fallback_full = f"{base_url}{fallback_path}" if (base_url and fallback_path) else ""
    return {
        "slug": verified_slug,
        "permalink": fallback_full,
        "path": fallback_path,
        "source": "slug_fallback" if fallback_path else "missing",
        "host_mismatch": False,
    }


def _norm_html_text(raw: Any) -> str:
    return " ".join(re.sub(r"\s+", " ", str(raw or "")).split()).strip()


def verify_target_content(
    *,
    expected_page: Mapping[str, Any],
    actual_page: Mapping[str, Any] | None,
    expected_page_id: int | None,
    expected_slug: str,
    expected_status: str,
    expected_after_sha256: str = "",
    target_site_url: str = "",
) -> dict[str, Any]:
    """Independent post-deploy page content readback verification (P1-2)."""
    if not isinstance(actual_page, Mapping) or not actual_page:
        return {
            "ok": False,
            "checked": True,
            "mismatches": ["page_unreadable"],
            "checked_fields": ["page_id", "slug", "title", "content", "status"],
            "actual_sha256": "",
            "expected_sha256": expected_after_sha256,
        }

    mismatches: list[str] = []
    checked_fields: list[str] = ["page_id", "slug", "title", "content", "status"]

    actual_id = actual_page.get("page_id") if actual_page.get("page_id") is not None else actual_page.get("id")
    if expected_page_id and actual_id is not None and int(actual_id) != int(expected_page_id):
        mismatches.append("page_id")

    actual_slug = _norm_slug(actual_page.get("slug"))
    exp_slug = _norm_slug(expected_slug)
    if exp_slug and actual_slug and actual_slug != exp_slug:
        mismatches.append("slug")

    actual_status = str(actual_page.get("status") or "").strip().lower()
    exp_status = str(expected_status or "").strip().lower()
    if exp_status and actual_status != exp_status:
        mismatches.append("status")

    actual_title = _norm_html_text(actual_page.get("title"))
    exp_title = _norm_html_text(expected_page.get("title"))
    if exp_title and actual_title != exp_title:
        mismatches.append("title")

    actual_content = _norm_html_text(actual_page.get("content"))
    exp_content = _norm_html_text(
        expected_page.get("gutenberg_body_only")
        or expected_page.get("content")
        or expected_page.get("body_html")
    )
    if exp_content and actual_content != exp_content:
        mismatches.append("content")

    exp_css = str(expected_page.get("page_css") or "").strip()
    if exp_css:
        checked_fields.append("page_css")
        if _norm_html_text(actual_page.get("page_css")) != _norm_html_text(exp_css):
            mismatches.append("page_css")

    exp_tpl = str(expected_page.get("page_template") or "").strip()
    if exp_tpl and exp_tpl != "default":
        checked_fields.append("page_template")
        if str(actual_page.get("page_template") or "").strip() != exp_tpl:
            mismatches.append("page_template")

    actual_url = str(actual_page.get("url") or actual_page.get("link") or "").strip()
    if target_site_url and actual_url:
        exp_host = (urlparse(target_site_url).hostname or "").strip().lower()
        act_host = (urlparse(actual_url).hostname or "").strip().lower()
        if exp_host and act_host and exp_host != act_host:
            mismatches.append("url_host")

    actual_sha = str(actual_page.get("sha256") or actual_page.get("after_sha256") or "").strip().lower()
    if not actual_sha and (actual_title or actual_content or actual_status):
        raw_str = (
            f"{str(actual_page.get('title') or '')}\n"
            f"{str(actual_page.get('content') or '')}\n"
            f"{str(actual_page.get('status') or '')}\n"
            f"{str(actual_page.get('page_css') or '')}\n"
            f"{str(actual_page.get('page_template') or '')}"
        )
        actual_sha = hashlib.sha256(raw_str.encode("utf-8")).hexdigest()

    exp_sha = str(expected_after_sha256 or "").strip().lower()
    if exp_sha and actual_sha and exp_sha != actual_sha:
        mismatches.append("content_hash")

    return {
        "ok": len(mismatches) == 0,
        "checked": True,
        "mismatches": list(dict.fromkeys(mismatches)),
        "checked_fields": checked_fields,
        "actual_sha256": actual_sha,
        "expected_sha256": exp_sha,
        "actual_url": actual_url,
    }


__all__ = [
    "resolve_page_target_mode",
    "resolve_product_permalink",
    "resolve_product_target",
    "verify_target_content",
]
