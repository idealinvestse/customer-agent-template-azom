"""4-stage WordPress Staging Mirror & Production Promotion Engine.

Enforces the fail-closed lifecycle:
    Sandbox (wr-*) -> Paired Staging Mirror -> Human Sign-Off -> Production Promotion

All HTTP traffic stays strictly inside ``ecom_ops.integrations`` (Bridge, WP REST,
WooCommerce REST). Staging mirrors use isolated credentials and safety verification
(``GET /azom-ops/v1/staging/safety``) so production secrets and hosts are never mixed.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import functools
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ecom_ops import clock as wall_clock
from ecom_ops.audit import log_action
from ecom_ops.integrations.wp.bridge_client import (
    BridgeError,
    BridgeHostMismatch,
    WpBridgeClient,
    bridge_client_for_site,
    bridge_enabled,
    bridge_secret_env_name,
    resolve_bridge_secret,
)
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.runtime_env import (
    allow_prod_page_publish,
    env_flag,
    staging_deploy_enabled,
    staging_first_required,
    staging_safety_required,
)
from ecom_ops.security import transliterate_nordic_slug
from ecom_ops.wp_ops.change_ledger import ChangeLedger, record_high_risk_pre_backup
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator, live_deploy_enabled
from ecom_ops.wp_ops.direct_write_policy import (
    DirectWritePolicyError,
    SnapshotRequiredError,
    _extract_client_base_url,
    _is_monkeypatched,
    accepts_kwarg,
    build_verified_site_context,
    extract_wp_item_snapshot_fields,
    guard_unresolved_target_writes,
    is_definitive_write_rejection,
    reconcile_product_write_exception,
    reconcile_wp_write_exception,
    validate_required_snapshot,
    validate_wp_item_snapshot,
    verify_client_url_binding,
    verify_independent_product_readback,
    verify_independent_wp_readback,
    verify_product_fields,
)
from ecom_ops.wp_ops.file_policy import is_safe_pure_css_file
from ecom_ops.wp_ops.html_sanitize import sanitize_page_draft_html
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks
from ecom_ops.wp_ops.models import (
    Site,
    WpOpsResult,
    fail_result,
    ok_result,
    resolve_site_canary_paths,
)
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.registry import (
    check_production_isolation,
    load_sites,
    paired_production_site,
    paired_staging_site,
    site_by_id,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.preview_coordinator import _load_page_draft, _load_product_edits
from ecom_ops.wp_ops.review.store import (
    _SANDBOX_ONLY_FILES,
    _STAGING_TTL,
    _TERMINAL,
    _diff_ops,
    check_staging_approval,
    effective_expires_at,
    public_plan,
)
from ecom_ops.wp_ops.review.workspace_io import ReviewError, workspace_root, write_manifest

_PRICE_NUM_RE = re.compile(r"\d+(?:[.,]\d{1,2})?")
_ALLOWED_PAGE_STATUSES = frozenset({"draft", "publish", "private"})
_PROMOTION_LOCK_TIMEOUT_S = 120.0
_PARTIAL_BLOCKED = "blocked"
_LOG = logging.getLogger(__name__)
_PARTIAL_RESOLVED = "resolved"


@contextlib.contextmanager
def _hold_promotion_locks(*keys: str) -> Iterator[None]:
    """Acquire outer promotion execution locks in deterministic order (never nests inside PlanStore locks)."""
    with hold_mutation_locks(*keys, timeout=_PROMOTION_LOCK_TIMEOUT_S):
        yield


def _lock_timeout_guard(fn: Callable[..., WpOpsResult]) -> Callable[..., WpOpsResult]:
    """Turn a busy-lock ``LockTimeout`` into a classified (``unavailable``) failed result."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> WpOpsResult:
        try:
            return fn(*args, **kwargs)
        except LockTimeout as exc:
            return fail_result("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

    return wrapper


def _attach_partial_state(
    res: WpOpsResult,
    applied_change_ids: list[str],
    *,
    live_calls: bool,
    item_outcomes: list[dict[str, Any]] | None = None,
    batch_id: str | None = None,
    target_site_id: str | None = None,
) -> WpOpsResult:
    data = dict(res.data or {})
    data["partial_applied_change_ids"] = list(applied_change_ids)
    if applied_change_ids:
        data["executed"] = True
        data["applied_change_ids"] = list(applied_change_ids)
    if item_outcomes is not None:
        outcomes = [dict(row) for row in item_outcomes]
        data["item_outcomes"] = outcomes
        data["total_planned_count"] = len(outcomes)
        data["applied_count"] = sum(1 for row in outcomes if row.get("status") == "applied")
    if batch_id:
        data["batch_id"] = str(batch_id)
    if target_site_id:
        data["target_site_id"] = str(target_site_id)
    if live_calls:
        data["live_calls"] = True
    return WpOpsResult(False, res.message, data)


def _finalize_item_outcomes(
    planned_items: list[dict[str, Any]],
    recorded: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Expand recorded execution outcomes to cover every planned item in order."""
    by_ref: dict[str, dict[str, Any]] = {}
    extra: list[dict[str, Any]] = []
    for row in recorded:
        ref = str(row.get("target_ref") or "")
        if ref and ref not in by_ref:
            by_ref[ref] = dict(row)
        else:
            extra.append(dict(row))
    out: list[dict[str, Any]] = []
    for plan_item in planned_items:
        ref = str(plan_item.get("target_ref") or "")
        matched = by_ref.pop(ref, None)
        if matched is not None:
            out.append(matched)
        else:
            out.append(
                {
                    "kind": str(plan_item.get("kind") or ""),
                    "target_ref": ref,
                    "label": str(plan_item.get("label") or ref),
                    "status": "not_attempted",
                    "change_id": "",
                    "error_class": "",
                }
            )
    if by_ref:
        out.extend(by_ref.values())
    if extra:
        out.extend(extra)
    return out


def _promotion_partial_block(plan: dict[str, Any], *, plan_id: str, site_id: str) -> WpOpsResult | None:
    """Fail closed while a ``promotion_partial`` marker exists that no human resolved.

    Any unknown, malformed or legacy marker value counts as blocked.
    """
    if "promotion_partial" not in plan or plan.get("promotion_partial") is None:
        return None
    marker = plan.get("promotion_partial")
    if isinstance(marker, dict) and marker.get("state") == _PARTIAL_RESOLVED:
        return None
    return fail_result(
        "PromotionPartialBlocked",
        "Planen har en delvis genomförd produktionspromovering. Jonatan eller Oscar måste granska "
        "produktionssajten och lösa spärren manuellt innan ny promovering.",
        executed=False,
        plan_id=plan_id,
        site_id=site_id,
        promotion_partial=True,
    )


def _normalize_price(raw: Any) -> str:
    text = str(raw or "").strip().replace(" ", "").replace("\u00a0", "")
    match = _PRICE_NUM_RE.search(text)
    if not match:
        return ""
    return match.group(0).replace(",", ".")


def _extract_woo_product_updates(raw_edits: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize ``work/product_edits.json`` into a list of WooCommerce REST update specs."""
    rows: list[dict[str, Any]] = []
    if isinstance(raw_edits.get("products"), list):
        candidates = [item for item in raw_edits["products"] if isinstance(item, dict)]
    else:
        candidates = [raw_edits]
    for item in candidates:
        fields: dict[str, Any] = {}
        if item.get("name") is not None:
            fields["name"] = str(item["name"])
        elif item.get("title") is not None:
            fields["name"] = str(item["title"])
        if item.get("description") is not None:
            fields["description"] = str(item["description"])
        if item.get("short_description") is not None:
            fields["short_description"] = str(item["short_description"])
        if item.get("regular_price") is not None:
            norm = _normalize_price(item["regular_price"])
            if norm:
                fields["regular_price"] = norm
        if item.get("sale_price") is not None:
            if str(item["sale_price"]).strip() == "":
                fields["sale_price"] = ""
            else:
                norm_sale = _normalize_price(item["sale_price"])
                if norm_sale:
                    fields["sale_price"] = norm_sale
        if item.get("stock_quantity") is not None:
            raw_qty = item["stock_quantity"]
            if isinstance(raw_qty, bool):
                raise ValueError("stock_quantity must be an integer")
            qty = int(raw_qty)
            if qty < 0 or qty > 999999:
                raise ValueError("stock_quantity out of range")
            fields["stock_quantity"] = qty
        if item.get("stock_status") is not None:
            fields["stock_status"] = str(item["stock_status"])
        if item.get("status") is not None:
            fields["status"] = str(item["status"])
        if item.get("slug") is not None:
            fields["slug"] = str(item["slug"])
        if not fields:
            continue
        rows.append(
            {
                "product_id": item.get("product_id"),
                "product_path": str(item.get("product_path") or ""),
                "sku": str(item.get("sku") or item.get("expected_sku") or "").strip(),
                "expected_slug": str(item.get("expected_slug") or "").strip(),
                "expected_name": str(item.get("expected_name") or "").strip(),
                "expected_before_sha256": str(item.get("expected_before_sha256") or "").strip(),
                "fields": fields,
            }
        )
    return rows


def _resolve_plan_global_scope_components(
    root: Path,
    plan: dict[str, Any] | None = None,
    *,
    changed_paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve global-scope components from ``staging_deploy`` or changed workspace files."""
    if isinstance(plan, dict):
        sd = plan.get("staging_deploy")
        if isinstance(sd, dict) and sd.get("global_scope_components"):
            return [dict(g) for g in sd["global_scope_components"] if isinstance(g, dict)]
    from ecom_ops.wp_ops.woo_dev_engine import detect_global_scope_components

    work_dir = root / "work"
    workspace_code_files = _collect_workspace_code_files(work_dir)
    diff_paths = (
        changed_paths
        if changed_paths is not None
        else [e[1] for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES]
    )
    return detect_global_scope_components(workspace_code_files, changed_paths=diff_paths)


def _collect_workspace_code_files(work_dir: Path) -> dict[str, str]:
    """Read non-sandbox code and template text files under ``work_dir`` for coverage verification."""
    out: dict[str, str] = {}
    if not work_dir.is_dir():
        return out
    allowed_exts = (".php", ".phtml", ".inc", ".html", ".css", ".json")
    for p in sorted(work_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(work_dir).as_posix()
        if rel in _SANDBOX_ONLY_FILES or not rel.lower().endswith(allowed_exts):
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if len(raw) > 256 * 1024 or b"\x00" in raw:
            continue
        out[rel] = raw.decode("utf-8", errors="replace")
    return out


def _validate_product_edits(
    raw_edits: dict[str, Any],
    *,
    workspace_files: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]] | None, WpOpsResult | None]:
    """Validate PII, deploy-coverage, commercial price clarity, and Woo REST specs before mutation."""
    from ecom_ops.wp_ops.woo_dev_engine import analyze_product_edits_coverage

    if contains_real_pii(raw_edits):
        return None, fail_result(
            "RealPiiRefused",
            "Produktändringarna innehåller riktig kunddata/PII och nekas.",
            executed=False,
        )
    try:
        specs = _extract_woo_product_updates(raw_edits)
    except (ValueError, TypeError):
        return None, fail_result(
            "InvalidProductEdits",
            "product_edits.json innehåller ogiltiga fältvärden (t.ex. stock_quantity måste vara ett heltal).",
            executed=False,
        )
    cov = analyze_product_edits_coverage(raw_edits, workspace_files=workspace_files)
    ambiguous_prices = list(cov.get("ambiguous_price_fields") or [])
    if ambiguous_prices:
        return None, fail_result(
            "AmbiguousDisplayPrice",
            (
                f"Fältet {', '.join(ambiguous_prices)} i product_edits.json är endast ett visuellt visningspris "
                "och ändrar INTE WooCommerce regular_price. Använd 'regular_price'/'sale_price' för "
                "kommersiell prisändring eller lägg till en woocommerce_get_price_html-hook i arbetsytan "
                "med wp_workspace_hook_extension(preset='product_display_price')."
            ),
            executed=False,
            ambiguous_fields=ambiguous_prices,
        )
    unmapped = list(cov.get("unmapped_preview_fields") or [])
    if unmapped:
        return None, fail_result(
            "UnmappedPreviewEdits",
            (
                f"Visuella förhandsgranskningsfält i product_edits.json saknar deployerbar "
                f"kodartifakt: {', '.join(unmapped)}. Generera deploybara hooks/mallar med "
                "wp_workspace_hook_extension och verifiera med wp_verify_deploy_coverage före staging."
            ),
            executed=False,
            unmapped_fields=unmapped,
        )
    if not specs and not cov.get("covered_visual_fields"):
        return None, fail_result(
            "InvalidProductEdits",
            "product_edits.json innehåller inga tillåtna WooCommerce-fält.",
            executed=False,
        )
    return specs, None


_PAGE_TARGET_MODES = frozenset({"auto", "create_new", "update_existing", "review_copy"})
_PAGE_SHA_RE = re.compile(r"^[a-f0-9]{64}$")


def _prepare_sanitized_page_draft(
    draft: dict[str, Any], target_site: Site
) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
    """Validate, sanitize HTML/CSS, and verify zero real PII for ``work/page_draft.json``."""
    from ecom_ops.integrations.wp_live_preview import _STATIC_ASSET_HOSTS, _allowed_site_hosts

    title = " ".join(str(draft.get("title") or "").split()).strip()[:200]
    slug = transliterate_nordic_slug(
        str(draft.get("slug") or ""),
        max_len=199,
        allow_slash=True,
        allow_underscore=True,
    )
    raw_body = str(draft.get("body_html") or "")
    page_css = str(draft.get("page_css") or "")
    page_template = str(draft.get("page_template") or "").strip()[:120]
    raw_mode = str(draft.get("target_mode") or "auto").strip().lower()
    if raw_mode not in _PAGE_TARGET_MODES:
        return None, fail_result(
            "InvalidDraft",
            f"Ogiltigt target_mode i page_draft.json: {raw_mode!r}",
            executed=False,
        )
    target_page_id: int | None = None
    raw_tpid = draft.get("target_page_id")
    if raw_tpid is not None and str(raw_tpid).strip() != "":
        if isinstance(raw_tpid, bool):
            return None, fail_result("InvalidDraft", "target_page_id måste vara ett heltal.", executed=False)
        try:
            parsed_tpid = int(raw_tpid)
        except (TypeError, ValueError):
            return None, fail_result("InvalidDraft", "target_page_id måste vara ett heltal.", executed=False)
        if parsed_tpid <= 0:
            return None, fail_result("InvalidDraft", "target_page_id måste vara större än 0.", executed=False)
        target_page_id = parsed_tpid

    expected_before_sha = str(draft.get("expected_before_sha256") or "").strip().lower()
    if expected_before_sha and _PAGE_SHA_RE.fullmatch(expected_before_sha) is None:
        return None, fail_result(
            "InvalidDraft",
            "expected_before_sha256 i page_draft.json måste vara 64 hex-tecken.",
            executed=False,
        )
    preserve_existing_meta = bool(draft.get("preserve_existing_meta", True))
    clear_page_css = bool(draft.get("clear_page_css", False))
    clear_page_template = bool(draft.get("clear_page_template", False))
    allow_status_downgrade = bool(draft.get("allow_status_downgrade", False))
    synthetic_ctx = (
        draft.get("synthetic_context") if isinstance(draft.get("synthetic_context"), dict) else {}
    )

    if not title or not raw_body.strip():
        return None, fail_result(
            "InvalidDraft",
            "page_draft.json saknar titel eller innehåll.",
            executed=False,
        )
    if page_css.strip() and not is_safe_pure_css_file("page-draft.css", page_css):
        return None, fail_result(
            "UnsafeCssRefused",
            "page_css innehåller otillåten CSS.",
            executed=False,
        )

    parsed_site = urlparse(str(target_site.canonical_url or ""))
    site_host = (parsed_site.hostname or "").strip().lower().rstrip(".")
    allowed_hosts = (
        (_allowed_site_hosts(site_host) | _STATIC_ASSET_HOSTS)
        if site_host
        else _STATIC_ASSET_HOSTS
    )
    sanitized_body = sanitize_page_draft_html(raw_body, allowed_hosts=allowed_hosts)
    if not sanitized_body.strip():
        return None, fail_result("InvalidDraft", "Sanerat sidutkast är tomt.", executed=False)

    if any(
        contains_real_pii(field)
        for field in (title, raw_body, sanitized_body, page_css, synthetic_ctx)
    ):
        return None, fail_result(
            "RealPiiRefused",
            "Sidutkastet innehåller riktig kunddata/PII och nekas.",
            executed=False,
        )

    safe_css = re.sub(r"</style", r"<\/style", page_css.strip(), flags=re.IGNORECASE)
    style_block = f"<style>\n{safe_css}\n</style>\n" if safe_css else ""
    gutenberg_html = f"<!-- wp:html -->\n{style_block}{sanitized_body}\n<!-- /wp:html -->"
    gutenberg_body_only = f"<!-- wp:html -->\n{sanitized_body}\n<!-- /wp:html -->"
    return {
        "title": title,
        "slug": slug,
        "page_css": page_css.strip(),
        "page_template": page_template,
        "target_mode": raw_mode,
        "target_page_id": target_page_id,
        "expected_before_sha256": expected_before_sha,
        "preserve_existing_meta": preserve_existing_meta,
        "clear_page_css": clear_page_css,
        "clear_page_template": clear_page_template,
        "allow_status_downgrade": allow_status_downgrade,
        "sanitized_body": sanitized_body,
        "gutenberg_html": gutenberg_html,
        "gutenberg_body_only": gutenberg_body_only,
    }, None


def _compute_manifest_parity(
    prod_manifest: dict[str, Any], staging_manifest: dict[str, Any]
) -> dict[str, Any]:
    prod_files = prod_manifest.get("files") if isinstance(prod_manifest.get("files"), dict) else {}
    stg_files = (
        staging_manifest.get("files") if isinstance(staging_manifest.get("files"), dict) else {}
    )
    prod_keys = set(prod_files.keys())
    stg_keys = set(stg_files.keys())
    only_in_prod = sorted(prod_keys - stg_keys)
    only_in_stg = sorted(stg_keys - prod_keys)
    changed = sorted(k for k in (prod_keys & stg_keys) if prod_files[k] != stg_files[k])
    return {
        "in_sync": not (only_in_prod or only_in_stg or changed),
        "prod_count": len(prod_files),
        "staging_count": len(stg_files),
        "only_in_production": only_in_prod,
        "only_in_staging": only_in_stg,
        "changed_files": changed,
        "truncated": bool(prod_manifest.get("truncated") or staging_manifest.get("truncated")),
    }


def _collect_bridge_readback_verification(
    target_site: Site,
    bc: WpBridgeClient | None,
    code_ops: list[tuple[str, str, bytes | None, bool]],
    *,
    component_kind: str,
    component_slug: str,
    page_after_sha256: str = "",
    product_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Independently read back written code/page/product artifacts from ``target_site``."""
    checked: list[dict[str, Any]] = []
    if bc is not None and code_ops and component_kind and component_slug:
        snap_kind = (
            "theme_file"
            if component_kind == "theme"
            else ("mu_plugin_file" if component_kind == "mu_plugin" else "plugin_file")
        )
        for op, rel, new_bytes, _in_base in code_ops[:30]:
            if op == "delete" or new_bytes is None:
                continue
            expected_sha = hashlib.sha256(new_bytes).hexdigest()
            actual_sha = ""
            matched = False
            try:
                if hasattr(bc, "get_snapshot"):
                    rb = bc.get_snapshot(kind=snap_kind, slug=component_slug, path=rel)
                    if isinstance(rb, dict) and rb.get("exists") is not False:
                        raw_b64 = str(rb.get("content") or "")
                        raw_b = base64.b64decode(raw_b64, validate=True)
                        actual_sha = hashlib.sha256(raw_b).hexdigest()
                        reported_sha = str(rb.get("sha256") or "")
                        matched = (
                            bool(rb.get("exists", True))
                            and actual_sha == expected_sha
                            and (not reported_sha or reported_sha == actual_sha)
                        )
                elif hasattr(bc, "read_file"):
                    rb = bc.read_file(component_kind, component_slug, rel)
                    raw_txt = rb.get("content") if isinstance(rb, dict) else ""
                    if isinstance(raw_txt, str):
                        actual_sha = hashlib.sha256(raw_txt.encode("utf-8")).hexdigest()
                        matched = actual_sha == expected_sha
            except (BridgeError, OSError, ValueError, binascii.Error):
                actual_sha = ""
                matched = False
            checked.append(
                {
                    "path": rel,
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "matched": matched,
                }
            )

    bundle_parts = [f"{r['path']}:{r['actual_sha256']}" for r in sorted(checked, key=lambda x: x["path"])]
    if page_after_sha256:
        bundle_parts.append(f"page:{page_after_sha256}")
    for pr in list(product_results or ()):
        if isinstance(pr, dict) and pr.get("product_id"):
            bundle_parts.append(f"product:{pr.get('product_id')}:{pr.get('after_fields_sha256') or pr.get('verified')}")
    bundle_sha256 = hashlib.sha256("\n".join(bundle_parts).encode("utf-8")).hexdigest() if bundle_parts else ""
    files_ok = all(item["matched"] for item in checked) if checked else None
    return {
        "evidence_source": "bridge_readback",
        "site_id": target_site.id,
        "files_checked": len(checked),
        "files_matched": files_ok,
        "checked_files": checked,
        "page_after_sha256": page_after_sha256,
        "bundle_sha256": bundle_sha256,
    }


def _check_acceptance_gate(
    root: Path,
    work_sha256: str,
    *,
    require_acceptance_criteria: bool = False,
) -> WpOpsResult | None:
    """Enforce persisted acceptance verification when run or when explicitly required."""
    acc_path = root / "artifacts" / "acceptance_verification.json"
    if acc_path.is_symlink() or not acc_path.is_file():
        if require_acceptance_criteria:
            return fail_result(
                "AcceptanceCriteriaUnmet",
                "Acceptanskriterier har inte verifierats (kör wp_verify_acceptance_criteria före staging).",
                executed=False,
                blocking_reasons=["acceptance_not_verified"],
            )
        return None
    try:
        doc = json.loads(acc_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return fail_result(
            "AcceptanceCriteriaUnmet",
            "Acceptansverifiering i arbetsytan är korrupt eller oläsbar.",
            executed=False,
            blocking_reasons=["acceptance_unreadable"],
        )
    if not isinstance(doc, dict):
        return fail_result(
            "AcceptanceCriteriaUnmet",
            "Acceptansverifiering saknar giltigt format.",
            executed=False,
            blocking_reasons=["acceptance_invalid"],
        )
    if str(doc.get("work_sha256") or "") != work_sha256:
        return fail_result(
            "AcceptanceCriteriaUnmet",
            "Acceptansverifieringen gäller en äldre arbetsyterevision — kör om wp_verify_acceptance_criteria.",
            executed=False,
            blocking_reasons=["acceptance_stale_revision"],
        )
    if doc.get("ready_for_staging") is not True:
        return fail_result(
            "AcceptanceCriteriaUnmet",
            "Alla acceptanskriterier är inte uppfyllda ännu.",
            executed=False,
            blocking_reasons=list(doc.get("blocking_reasons") or ["acceptance_criteria_failed"]),
        )
    return None


def _staging_unprovisioned_details(
    staging_site: Site,
) -> tuple[str, list[str], list[str], str]:
    """Return ``(reason, missing_env, missing_flags, swedish_message)`` for an unprovisioned mirror."""
    expected_env = bridge_secret_env_name(staging_site.id)
    stg_url = str(staging_site.canonical_url or "").strip()
    target_label = f"{staging_site.id} ({stg_url})" if stg_url else staging_site.id
    _sec_name, sec_val = resolve_bridge_secret(staging_site)
    missing_env = [expected_env] if len(sec_val) < 32 else []
    if not bridge_enabled():
        return (
            "bridge_disabled",
            missing_env,
            ["AZOM_WP_BRIDGE_ENABLED"],
            (
                f"Staging-kopian {target_label} är inte provisionerad för live-deploy: "
                "Companion Bridge är avstängd (kräver AZOM_WP_BRIDGE_ENABLED=1"
                + (f" och {expected_env}" if missing_env else "")
                + " i servermiljön)."
            ),
        )
    return (
        f"missing_staging_bridge_secret:{expected_env}",
        missing_env or [expected_env],
        [],
        (
            f"Staging-kopian {target_label} är inte provisionerad för live-deploy: "
            f"Bridge-hemlighet {expected_env} (>= 32 tecken) saknas i serverns .env "
            "(och kontrollera att DNS/TLS + azom-staging-guard är uppsatta)."
        ),
    )


class StagingPromotionService:
    """Orchestrates Staging Mirror status, deploy, human review sign-off, and prod promotion."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        bridge_factory: Callable[[Site], Any] | None = None,
        deploy_transport_factory: Callable[[Site], Any] | None = None,
        wp_client_factory: Callable[[Site], Any] | None = None,
        woo_client_factory: Callable[[Site], Any] | None = None,
        files_factory: Callable[[Site], Any] | None = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.registry_path = registry_path
        self.clock = clock or (lambda: wall_clock.now())
        self.bridge_factory = bridge_factory
        self.deploy_transport_factory = deploy_transport_factory
        self.wp_client_factory = wp_client_factory
        self.woo_client_factory = woo_client_factory
        self.files_factory = files_factory
        self.plans = ReviewPlans(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
            transport_factory=self.files_factory,
        )
        self.orchestrator = DeployOrchestrator(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
        )
        self.ledger = ChangeLedger(data_dir=self.data_dir)

    def _now(self) -> datetime:
        current = self.clock()
        return current.replace(tzinfo=UTC) if current.tzinfo is None else current

    def _fail_partial(
        self,
        site_id: str,
        plan_id: str,
        res: WpOpsResult,
        change_ids: list[str],
        *,
        live_calls: bool,
        actor: str,
        locked_plan: dict[str, Any] | None = None,
        item_outcomes: list[dict[str, Any]] | None = None,
        batch_id: str | None = None,
        target_site_id: str | None = None,
    ) -> WpOpsResult:
        """Fail a promotion; persist ``promotion_partial`` when production was already written."""
        failed = _attach_partial_state(
            res,
            change_ids,
            live_calls=live_calls,
            item_outcomes=item_outcomes,
            batch_id=batch_id,
            target_site_id=target_site_id,
        )
        data = dict(failed.data or {})
        if not (change_ids or data.get("executed") is True):
            return failed
        marker: dict[str, Any] = {
            "state": _PARTIAL_BLOCKED,
            "error_class": str(data.get("error_class") or "PromotionFailed"),
            "change_ids": list(change_ids),
            "batch_id": str(batch_id or ""),
            "target_site_id": str(target_site_id or ""),
            "item_outcomes": list(data.get("item_outcomes") or []),
            "applied_count": int(data.get("applied_count") or 0),
            "total_planned_count": int(data.get("total_planned_count") or 0),
            "failed_at": self._now().isoformat(),
            "failed_by": actor,
        }
        persisted = True
        try:
            if locked_plan is not None:
                self._store_partial(site_id, plan_id, locked_plan, marker)
            else:
                with self.plans._locks(site_id, plan_id):
                    plan = self.plans._row(site_id, plan_id)
                    if plan is None:
                        persisted = False
                    else:
                        self._store_partial(site_id, plan_id, plan, marker)
        except (OSError, ValueError, ReviewError):
            persisted = False
        data.update(promotion_partial=True, partial_persisted=persisted, partial_change_ids=list(change_ids))
        log_action(
            actor=actor,
            action="wp_production_promote",
            target="wp_sites",
            target_id=site_id,
            success=False,
            details={
                "plan_id": plan_id,
                "error_class": marker["error_class"],
                "promotion_partial": True,
                "batch_id": str(batch_id or ""),
                "change_ids": list(change_ids),
            },
        )
        message = (
            f"{failed.message} Produktionen är delvis ändrad — planen är spärrad tills människa har "
            "granskat och löst den."
        )
        return WpOpsResult(False, message, data)

    def _store_partial(self, site_id: str, plan_id: str, plan: dict[str, Any], marker: dict[str, Any]) -> None:
        plan["promotion_partial"] = marker
        self.plans._replace(plan)
        write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

    def resolve_promotion_partial(
        self, site_id: str, plan_id: str, *, actor: str, note: str
    ) -> WpOpsResult:
        """Human-only (Oscar, ``WP_OPS_ADMIN``) release of a ``promotion_partial`` block."""
        human, denied = self._require_human_reviewer(
            actor,
            action="wp_promotion_partial_resolve",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=True,
        )
        if denied is not None or human is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)
        clean_note = str(note or "").strip()
        if not clean_note:
            return fail_result(
                "NoteRequired",
                "En notering om hur produktionen kontrollerats krävs för att lösa spärren.",
                executed=False,
            )
        with self.plans._locks(site_id, plan_id):
            plan = self.plans._row(site_id, plan_id)
            if plan is None:
                return fail_result("UnknownPlan", "Okänd plan.", executed=False)
            marker = plan.get("promotion_partial")
            if marker is None or (isinstance(marker, dict) and marker.get("state") == _PARTIAL_RESOLVED):
                return fail_result(
                    "NoPartialPromotion", "Planen har ingen aktiv promoteringsspärr.", executed=False
                )
            resolved = dict(marker) if isinstance(marker, dict) else {}
            resolved.update(
                state=_PARTIAL_RESOLVED,
                resolved_by=human,
                resolved_at=self._now().isoformat(),
                resolution_note=clean_note[:500],
            )
            self._store_partial(site_id, plan_id, plan, resolved)
        log_action(
            actor=human,
            action="wp_promotion_partial_resolve",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={"plan_id": plan_id},
        )
        return ok_result("Promoteringsspärren är löst av människa.", plan_id=plan_id, site_id=site_id)

    def _require(self, actor: str, *perms: Permission, action: str) -> WpOpsResult | None:
        try:
            resolved = resolve_actor(actor)
            for perm in perms:
                require_permission(resolved, perm)
        except AccessDenied as exc:
            log_action(
                actor=actor,
                action=action,
                target="wp_sites",
                target_id=None,
                success=False,
                details={"error_class": "AccessDenied"},
            )
            return fail_result("AccessDenied", str(exc) or "Saknar behörighet.", executed=False)
        return None

    def _require_human_reviewer(
        self,
        actor: str,
        *,
        action: str,
        site_id: str,
        plan_id: str,
        require_admin: bool = False,
    ) -> tuple[str | None, WpOpsResult | None]:
        """Enforce non-empty human reviewer (never blank, never ``agent``, never ``operator``)."""
        clean_actor = str(actor or "").strip()
        if not clean_actor:
            log_action(
                actor="agent",
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={
                    "plan_id": plan_id,
                    "error_class": "AgentCannotSelfApproveStaging",
                    "reason": "empty_actor",
                },
            )
            return None, fail_result(
                "AgentCannotSelfApproveStaging",
                "Tom eller saknad aktör kan aldrig godkänna eller avvisa staging-granskning — Jonatan eller Oscar måste granska manuellt.",
                executed=False,
                plan_id=plan_id,
                site_id=site_id,
            )
        try:
            resolved = resolve_actor(clean_actor)
        except AccessDenied as exc:
            log_action(
                actor=clean_actor,
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={"plan_id": plan_id, "error_class": "AccessDenied"},
            )
            return None, fail_result("AccessDenied", str(exc) or "Saknar behörighet.", executed=False)
        if resolved.name.strip().lower() == "agent" or resolved.role.strip().lower() == "operator":
            log_action(
                actor=resolved.name,
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={"plan_id": plan_id, "error_class": "AgentCannotSelfApproveStaging"},
            )
            return None, fail_result(
                "AgentCannotSelfApproveStaging",
                "Agenten kan aldrig godkänna eller avvisa mänsklig staging-granskning — Jonatan eller Oscar måste granska manuellt.",
                executed=False,
                plan_id=plan_id,
                site_id=site_id,
            )
        try:
            require_permission(resolved, Permission.WP_OPS_READ)
            if require_admin:
                require_permission(resolved, Permission.WP_OPS_ADMIN)
        except AccessDenied as exc:
            log_action(
                actor=resolved.name,
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={"plan_id": plan_id, "error_class": "AccessDenied"},
            )
            return None, fail_result("AccessDenied", str(exc) or "Saknar behörighet.", executed=False)
        return resolved.name, None

    def _resolve_pair(self, site_id: str) -> tuple[Site | None, Site | None, Site | None, WpOpsResult | None]:
        try:
            sites = load_sites(self.registry_path, data_dir=self.data_dir)
        except ValueError as exc:
            return None, None, None, fail_result("ConfigInvalid", str(exc), executed=False)
        site = site_by_id(sites, site_id)
        if site is None:
            return None, None, None, fail_result("UnknownSite", "Okänd webbplats.", executed=False, site_id=site_id)
        if site.environment == "production":
            return site, site, paired_staging_site(sites, site.id), None
        return site, paired_production_site(sites, site.id), site, None

    def _bridge_for(self, site: Site, override: Any = None) -> WpBridgeClient | None:
        if override is not None:
            return override
        if self.bridge_factory is not None:
            return self.bridge_factory(site)
        if is_mock_mode() or bridge_enabled():
            return bridge_client_for_site(site)
        return None

    def _deploy_transport_for(self, site: Site, override: Any = None) -> Any:
        if override is not None:
            return override
        if self.deploy_transport_factory is not None:
            return self.deploy_transport_factory(site)
        return None

    def _wp_for(self, site: Site, override: Any = None) -> Any:
        if override is not None:
            if _extract_client_base_url(override):
                verify_client_url_binding(override, site)
            return override
        if self.wp_client_factory is not None:
            client = self.wp_client_factory(site)
            if client is not None and _extract_client_base_url(client):
                verify_client_url_binding(client, site)
            return client
        ctx = build_verified_site_context(site)
        if is_mock_mode():
            from ecom_ops.integrations import wp_client_from_env
            from ecom_ops.integrations.wp import component_reads as comp_mod

            if _is_monkeypatched(
                comp_mod.wp_client_for_site,
                "ecom_ops.integrations.wp.component_reads",
                "wp_client_for_site",
            ):
                return ctx.wp_client(use_mock=True)
            return wp_client_from_env(base_url=str(site.canonical_url), use_mock=True)
        return ctx.wp_client(use_mock=False)

    def _woo_for(self, site: Site, override: Any = None) -> Any:
        if override is not None:
            if _extract_client_base_url(override):
                verify_client_url_binding(override, site)
            return override
        if self.woo_client_factory is not None:
            client = self.woo_client_factory(site)
            if client is not None and _extract_client_base_url(client):
                verify_client_url_binding(client, site)
            return client
        ctx = build_verified_site_context(site)
        return ctx.woo_client(use_mock=is_mock_mode())

    def _resolve_product_id(self, woo: Any, spec: dict[str, Any]) -> str:
        pid = spec.get("product_id")
        if pid is not None and str(pid).strip():
            return str(pid).strip()
        sku = str(spec.get("sku") or "").strip()
        if sku:
            candidates: list[dict[str, Any]] = []
            try:
                rows = woo.list_products(per_page=20, search=sku)
                if isinstance(rows, list):
                    candidates.extend(r for r in rows if isinstance(r, dict))
            except Exception as exc:
                _LOG.debug("Woo SKU search fallback (%s)", type(exc).__name__)
            for prod in candidates:
                if str(prod.get("sku") or "").strip().lower() == sku.lower():
                    return str(prod.get("id") or "")
            try:
                all_rows = woo.list_products(per_page=100, status="any")
            except TypeError:
                all_rows = woo.list_products(per_page=100)
            except Exception:
                all_rows = []
            for prod in all_rows or []:
                if isinstance(prod, dict) and str(prod.get("sku") or "").strip().lower() == sku.lower():
                    return str(prod.get("id") or "")
        path = str(spec.get("product_path") or "").strip().strip("/")
        slug = str(spec.get("expected_slug") or "").strip() or (path.rsplit("/", 1)[-1] if path else "")
        if slug:
            try:
                rows = woo.list_products(per_page=20, slug=slug)
            except TypeError:
                rows = woo.list_products(per_page=20, search=slug)
            for prod in rows:
                if isinstance(prod, dict) and str(prod.get("slug") or "").lower() == slug.lower():
                    return str(prod.get("id") or "")
        return ""

    def _preflight_page_draft(
        self,
        *,
        target_site: Site,
        plan_id: str,
        draft_data: dict[str, Any],
        status: str,
        existing_page_id: int | None,
        allow_prod_publish_flag: bool,
        allow_status_downgrade: bool,
        pinned_before_sha256: str,
        bridge_client: WpBridgeClient | None,
    ) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
        """Inspect target page via dry-run and enforce create/update/downgrade/drift locks."""
        target_mode = str(draft_data.get("target_mode") or "create_new").strip().lower()
        effective_slug = str(draft_data.get("slug") or "").strip()
        target_pid = existing_page_id or draft_data.get("target_page_id")
        effective_allow_downgrade = bool(
            allow_status_downgrade or draft_data.get("allow_status_downgrade", False)
        )
        explicit_before_sha = str(
            draft_data.get("expected_before_sha256") or pinned_before_sha256 or ""
        ).strip().lower()
        preserve_meta = bool(draft_data.get("preserve_existing_meta", True))
        clear_css = bool(draft_data.get("clear_page_css", False))
        clear_tpl = bool(draft_data.get("clear_page_template", False))

        if bridge_client is None or not isinstance(bridge_client, WpBridgeClient):
            send_css: str | None = (
                draft_data["page_css"] if (draft_data.get("page_css") or clear_css or not preserve_meta) else None
            )
            send_tpl: str | None = (
                draft_data["page_template"]
                if (draft_data.get("page_template") or clear_tpl or not preserve_meta)
                else None
            )
            return {
                "effective_slug": effective_slug,
                "target_page_id": target_pid,
                "action": "update" if target_pid else "create",
                "mode": "upsert",
                "expected_before_sha256": explicit_before_sha,
                "before_sha256": explicit_before_sha,
                "page_css": send_css,
                "page_template": send_tpl,
                "allow_status_downgrade": effective_allow_downgrade,
            }, None

        def _probe(probe_slug: str, probe_pid: int | None) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
            try:
                dry_res = bridge_client.pages_upsert(
                    slug=probe_slug,
                    title=draft_data["title"],
                    content=draft_data["gutenberg_body_only"],
                    status=status,
                    page_id=probe_pid,
                    allow_prod_publish=allow_prod_publish_flag,
                    dry_run=True,
                )
                return dry_res, None
            except BridgeHostMismatch as exc:
                return None, fail_result(
                    "BridgeHostMismatch",
                    str(exc)[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            except BridgeError as exc:
                err_cls = str(exc.error_code or "BridgePagePreflightFailed")
                return None, fail_result(
                    err_cls,
                    str(exc)[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            except Exception as exc:
                return None, fail_result(
                    "BridgePagePreflightFailed",
                    f"Kunde inte förkontrollera målsida '{probe_slug}': {type(exc).__name__}",
                    executed=False,
                    live_calls=bridge_client.is_live,
                )

        dry_res, probe_err = _probe(effective_slug, target_pid)
        if probe_err is not None or not isinstance(dry_res, dict):
            return None, probe_err or fail_result(
                "BridgePagePreflightFailed",
                "Förkontroll av målsida misslyckades.",
                executed=False,
                live_calls=bridge_client.is_live,
            )

        action = str(dry_res.get("action") or ("create" if dry_res.get("created") else "update")).lower()
        found_pid = int(dry_res.get("page_id") or target_pid or 0) or None
        before_obj = dry_res.get("before") if isinstance(dry_res.get("before"), dict) else {}
        before_status = str(before_obj.get("status") or before_obj.get("post_status") or "").strip().lower()
        current_before_sha = str(dry_res.get("before_sha256") or "").strip().lower()

        if target_mode == "review_copy" and existing_page_id is None and action == "update":
            plan_suffix = re.sub(r"[^a-z0-9]", "", plan_id.lower())[-6:] or "copy"
            base_slug = effective_slug[:60].strip("-") or "page"
            effective_slug = f"{base_slug}-review-{plan_suffix}"
            target_pid = None
            dry_copy, copy_err = _probe(effective_slug, None)
            if copy_err is not None or not isinstance(dry_copy, dict):
                return None, copy_err or fail_result(
                    "BridgePagePreflightFailed",
                    "Förkontroll av separat granskningskopia misslyckades.",
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            dry_res = dry_copy
            action = str(dry_res.get("action") or ("create" if dry_res.get("created") else "update")).lower()
            found_pid = int(dry_res.get("page_id") or 0) or None
            before_obj = dry_res.get("before") if isinstance(dry_res.get("before"), dict) else {}
            before_status = str(before_obj.get("status") or before_obj.get("post_status") or "").strip().lower()
            current_before_sha = str(dry_res.get("before_sha256") or "").strip().lower()

        if (
            target_mode == "create_new"
            or (target_mode == "auto" and before_status == "publish")
        ) and existing_page_id is None and action == "update":
            return None, fail_result(
                "PageSlugConflict",
                (
                    f"Sidan '/{effective_slug}/' finns redan på {target_site.id} "
                    f"(ID #{found_pid or '?'}, status={before_status or 'okänd'}). "
                    "Skapande av ny sida får inte skriva över en befintlig sida — använd "
                    "target_mode='update_existing' med expected_before_sha256 eller target_mode='review_copy'."
                ),
                executed=False,
                live_calls=bridge_client.is_live,
                existing_page_id=found_pid,
                existing_status=before_status,
                before_sha256=current_before_sha,
            )

        if target_mode == "update_existing" and existing_page_id is None and action == "create" and target_pid:
            return None, fail_result(
                "PageNotFound",
                f"Målsida #{target_pid} hittades inte på {target_site.id} för target_mode='update_existing'.",
                executed=False,
                live_calls=bridge_client.is_live,
            )

        if action == "update" and before_status == "publish" and status != "publish" and not effective_allow_downgrade:
            return None, fail_result(
                "PublishedPageDowngradeRefused",
                (
                    f"Publicerad sida '/{effective_slug}/' (ID #{found_pid or '?'}) på {target_site.id} "
                    f"kan inte nedgraderas till '{status}' utan uttrycklig allow_status_downgrade=True "
                    "(eller använd target_mode='review_copy' för ett separat utkast)."
                ),
                executed=False,
                live_calls=bridge_client.is_live,
                existing_page_id=found_pid,
                existing_status=before_status,
                requested_status=status,
                before_sha256=current_before_sha,
            )

        if explicit_before_sha and current_before_sha and explicit_before_sha != current_before_sha:
            return None, fail_result(
                "page_drift_detected",
                (
                    f"Målsidan '/{effective_slug}/' på {target_site.id} har ändrats sedan granskning "
                    "(expected_before_sha256 mismatch). Gör en ny granskning innan deploy."
                ),
                executed=False,
                live_calls=bridge_client.is_live,
                expected_before_sha256=explicit_before_sha,
                before_sha256=current_before_sha,
            )

        pinned_sha = explicit_before_sha or current_before_sha
        if action == "update" and preserve_meta:
            send_css = draft_data["page_css"] if (draft_data.get("page_css") or clear_css) else None
            send_tpl = (
                draft_data["page_template"]
                if (draft_data.get("page_template") or clear_tpl)
                else None
            )
        elif action == "update":
            send_css = draft_data.get("page_css", "")
            send_tpl = draft_data.get("page_template", "")
        else:
            send_css = draft_data["page_css"] if draft_data.get("page_css") else None
            send_tpl = draft_data["page_template"] if draft_data.get("page_template") else None

        bridge_mode = "update_only" if action == "update" else "create_only"
        return {
            "effective_slug": effective_slug,
            "target_page_id": found_pid if action == "update" else None,
            "action": action,
            "mode": bridge_mode,
            "expected_before_sha256": pinned_sha,
            "before_sha256": current_before_sha,
            "before_status": before_status,
            "page_css": send_css,
            "page_template": send_tpl,
            "allow_status_downgrade": effective_allow_downgrade,
        }, None

    def _apply_page_draft(
        self,
        *,
        target_site: Site,
        plan_id: str,
        plan_site_id: str,
        draft_data: dict[str, Any],
        status: str,
        actor: str,
        existing_page_id: int | None,
        allow_prod_publish_flag: bool,
        category: str,
        parent_change_id: str | None,
        bridge_client: WpBridgeClient | None,
        wp_client: Any,
        batch_id: str | None = None,
        allow_status_downgrade: bool = False,
        pinned_before_sha256: str = "",
        preflight_page: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
        page_ctx = preflight_page
        if page_ctx is None:
            page_ctx, pre_err = self._preflight_page_draft(
                target_site=target_site,
                plan_id=plan_id,
                draft_data=draft_data,
                status=status,
                existing_page_id=existing_page_id,
                allow_prod_publish_flag=allow_prod_publish_flag,
                allow_status_downgrade=allow_status_downgrade,
                pinned_before_sha256=pinned_before_sha256,
                bridge_client=bridge_client,
            )
            if pre_err is not None or page_ctx is None:
                return None, pre_err

        effective_slug = str(page_ctx.get("effective_slug") or draft_data["slug"])
        effective_page_id = page_ctx.get("target_page_id")
        if effective_page_id is None and existing_page_id and existing_page_id > 0:
            effective_page_id = int(existing_page_id)
        req_id = f"pg-{uuid.uuid4().hex[:10]}"
        intended_page_after = {
            "slug": effective_slug,
            "title": draft_data["title"],
            "status": status,
        }
        if bridge_client is not None:
            check_ref = (
                f"{category}:{effective_page_id}"
                if effective_page_id and int(effective_page_id) > 0
                else f"{category}:new:{effective_slug}"
            )
            unresolved = self.ledger.find_unresolved_writes(target_site.id, target_ref=check_ref)
            if unresolved:
                u_cid = str(unresolved[0].get("change_id") or "")
                return None, fail_result(
                    "UnresolvedWriteOutcome",
                    f"Tidigare skrivning ({u_cid}) mot {check_ref} har okänt utfall — automatisk omkörning spärrad.",
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            initial_before: dict[str, Any] = {
                "exists": bool(effective_page_id and int(effective_page_id) > 0),
                "id": int(effective_page_id or 0),
            }
            try:
                prep_row = self.ledger.prepare_change(
                    site_id=target_site.id,
                    environment=target_site.environment,
                    category=category,
                    transport="bridge",
                    actor=actor,
                    summary=f"Sida '{draft_data['title']}' ({status}) på {target_site.id}",
                    target_ref=check_ref,
                    before_data=initial_before,
                    parent_change_id=parent_change_id,
                    batch_id=batch_id,
                    metadata={
                        "plan_id": plan_id,
                        "plan_site_id": plan_site_id,
                        "item_id": str(effective_page_id or 0),
                        "slug": effective_slug,
                        "status": status,
                        "fields": ["title", "content", "status"],
                        "intended_after": intended_page_after,
                    },
                )
                prepared_change_id = str(prep_row.get("change_id") or "")
            except Exception as exc:
                return None, fail_result(
                    "SnapshotFailed",
                    f"Kunde inte spara WAL-post före Bridge-upsert: {type(exc).__name__}",
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            try:
                upsert_kwargs: dict[str, Any] = {
                    "slug": effective_slug,
                    "title": draft_data["title"],
                    "content": draft_data["gutenberg_body_only"],
                    "page_css": page_ctx.get("page_css"),
                    "status": status,
                    "page_id": effective_page_id,
                    "page_template": page_ctx.get("page_template"),
                    "allow_prod_publish": allow_prod_publish_flag,
                    "dry_run": False,
                    "change_id": req_id,
                }
                pinned_sha = str(page_ctx.get("expected_before_sha256") or "").strip()
                if pinned_sha and accepts_kwarg(bridge_client.pages_upsert, "expected_before_sha256"):
                    upsert_kwargs["expected_before_sha256"] = pinned_sha
                mode_val = str(page_ctx.get("mode") or "").strip()
                if mode_val and accepts_kwarg(bridge_client.pages_upsert, "mode"):
                    upsert_kwargs["mode"] = mode_val
                if accepts_kwarg(bridge_client.pages_upsert, "allow_status_downgrade"):
                    upsert_kwargs["allow_status_downgrade"] = bool(
                        page_ctx.get("allow_status_downgrade", False)
                    )
                res = bridge_client.pages_upsert(**upsert_kwargs)
            except BridgeHostMismatch as exc:
                self.ledger.finalize_change(
                    target_site.id,
                    prepared_change_id,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={"write_accepted": False, "error_class": "BridgeHostMismatch"},
                )
                return None, fail_result(
                    "BridgeHostMismatch",
                    str(exc)[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            except BridgeError as exc:
                err_cls = exc.error_code or "BridgePageUpsertFailed"
                if is_definitive_write_rejection(exc):
                    self.ledger.finalize_change(
                        target_site.id,
                        prepared_change_id,
                        status="write_failed",
                        verification_status="write_failed",
                        metadata_updates={"write_accepted": False, "error_class": err_cls},
                    )
                    return None, fail_result(
                        err_cls,
                        str(exc)[:180],
                        executed=False,
                        live_calls=bridge_client.is_live,
                    )
                self.ledger.finalize_change(
                    target_site.id,
                    prepared_change_id,
                    status="write_outcome_unknown",
                    after_data={"slug": draft_data["slug"], "write_error": err_cls},
                    verification_status="write_outcome_unknown",
                    metadata_updates={
                        "write_accepted": None,
                        "write_outcome_unknown": True,
                        "manual_review_required": True,
                        "rollback_required": True,
                        "error_class": err_cls,
                    },
                )
                return None, fail_result(
                    "WriteOutcomeUnknown",
                    f"Skrivresultat för sida '{draft_data['slug']}' är okänt efter {err_cls}. Change Vault-ID: {prepared_change_id}.",
                    executed=True,
                    change_id=prepared_change_id,
                    verification_status="write_outcome_unknown",
                    rollback_required=True,
                    live_calls=bridge_client.is_live,
                )
            except Exception as exc:
                err_name = type(exc).__name__
                if is_definitive_write_rejection(exc):
                    self.ledger.finalize_change(
                        target_site.id,
                        prepared_change_id,
                        status="write_failed",
                        verification_status="write_failed",
                        metadata_updates={"write_accepted": False, "error_class": err_name},
                    )
                    return None, fail_result(
                        "BridgePageUpsertFailed",
                        f"Kunde inte skapa/uppdatera sida via Bridge: {err_name}",
                        executed=False,
                        live_calls=bridge_client.is_live,
                    )
                self.ledger.finalize_change(
                    target_site.id,
                    prepared_change_id,
                    status="write_outcome_unknown",
                    after_data={"slug": draft_data["slug"], "write_error": err_name},
                    verification_status="write_outcome_unknown",
                    metadata_updates={
                        "write_accepted": None,
                        "write_outcome_unknown": True,
                        "manual_review_required": True,
                        "rollback_required": True,
                        "error_class": err_name,
                    },
                )
                return None, fail_result(
                    "WriteOutcomeUnknown",
                    f"Skrivresultat för sida '{draft_data['slug']}' är okänt efter {err_name}. Change Vault-ID: {prepared_change_id}.",
                    executed=True,
                    change_id=prepared_change_id,
                    verification_status="write_outcome_unknown",
                    rollback_required=True,
                    live_calls=bridge_client.is_live,
                )
            if not isinstance(res, dict) or not res.get("ok"):
                err_cls = str((res or {}).get("error_code") or "BridgePageUpsertFailed")
                self.ledger.finalize_change(
                    target_site.id,
                    prepared_change_id,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={"write_accepted": False, "error_class": err_cls},
                )
                return None, fail_result(
                    err_cls,
                    str((res or {}).get("error") or "Bridge page upsert misslyckades.")[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            page_id = int(res.get("page_id") or existing_page_id or 0)
            if "created" in res:
                created_flag = bool(res["created"])
            else:
                created_flag = str(res.get("action") or "").strip().lower() == "create"
            before_obj = res.get("before") if isinstance(res.get("before"), dict) else None
            page_url = str(res.get("url") or f"{target_site.canonical_url.rstrip('/')}/{res.get('slug') or draft_data['slug']}/")
            edit_url = str(
                res.get("edit_url")
                or (f"{target_site.canonical_url.rstrip('/')}/wp-admin/post.php?post={page_id}&action=edit" if page_id else "")
            )
            after_sha256 = str(res.get("after_sha256") or "")
            page_info = {
                "id": page_id,
                "slug": str(res.get("slug") or draft_data["slug"]),
                "title": str(res.get("title") or draft_data["title"]),
                "content": draft_data["gutenberg_body_only"],
                "page_css": str(
                    res.get("page_css")
                    if res.get("page_css") is not None
                    else draft_data["page_css"]
                ),
                "page_template": str(
                    res.get("page_template")
                    if res.get("page_template") is not None
                    else draft_data["page_template"]
                ),
                "status": str(res.get("status") or status),
                "url": page_url,
                "link": page_url,
                "edit_url": edit_url,
                "transport": "bridge",
                "canary_ok": bool(res.get("canary_ok", True)),
                "canary_results": list(res.get("canary_results") or []),
                "after_sha256": after_sha256,
                "live_calls": bool(bridge_client.is_live),
            }
            if created_flag:
                before_data: dict[str, Any] = {
                    "exists": False,
                    "id": page_id,
                    "before_sha256": str(res.get("before_sha256") or ""),
                }
            else:
                before_data = {
                    "exists": True,
                    "id": int(
                        (before_obj or {}).get("page_id")
                        or (before_obj or {}).get("id")
                        or existing_page_id
                        or page_id
                    ),
                    "before_sha256": str(res.get("before_sha256") or ""),
                }
                if before_obj is not None:
                    before_data.update(
                        {
                            "slug": str(before_obj.get("slug") or before_obj.get("post_name") or ""),
                            "title": str(before_obj.get("title") or before_obj.get("post_title") or ""),
                            "content": str(
                                before_obj.get("content")
                                if before_obj.get("content") is not None
                                else (before_obj.get("post_content") or "")
                            ),
                            "status": str(
                                before_obj.get("status") or before_obj.get("post_status") or "draft"
                            ),
                            "page_css": str(before_obj.get("page_css") or ""),
                            "page_template": str(before_obj.get("page_template") or ""),
                        }
                    )
            self.ledger.update_prepared_before(
                target_site.id,
                prepared_change_id,
                before_data=before_data,
                target_ref=f"{category}:{page_id}",
                metadata_updates={
                    "item_id": str(page_id),
                    "slug": page_info["slug"],
                    "status": page_info["status"],
                },
            )
            page_info["change_id"] = prepared_change_id
            self.ledger.finalize_change(
                target_site.id,
                prepared_change_id,
                status="applied",
                after_data=dict(page_info),
                verification_status="verified",
                metadata_updates={
                    "write_accepted": True,
                    "after_sha256": after_sha256,
                    "rollback_required": False,
                    "error_class": "",
                },
            )
            return page_info, None

        # Fallback: WordPress REST client
        try:
            wp = self._wp_for(target_site, override=wp_client)
        except DirectWritePolicyError as exc:
            return None, fail_result(
                "SiteClientMismatch",
                str(exc),
                executed=False,
                site_id=target_site.id,
            )
        if wp is None:
            return None, fail_result(
                "WpClientUnavailable",
                f"Ingen WordPress-klient (Bridge eller {target_site.secret_ref}) tillgänglig för {target_site.id}.",
                executed=False,
            )
        live_calls = not is_mock_mode()
        rest_intended = {
            "title": draft_data["title"],
            "content": draft_data["gutenberg_html"],
            "status": status,
        }
        prepared_change_id = ""
        if existing_page_id and existing_page_id > 0:
            try:
                guard_unresolved_target_writes(
                    self.ledger,
                    site_id=target_site.id,
                    target_ref=f"{category}:{existing_page_id}",
                    fetch_current=(lambda: wp.get_page(existing_page_id, context="edit"))
                    if hasattr(wp, "get_page")
                    else None,
                    kind="page",
                )
            except DirectWritePolicyError as exc:
                return None, fail_result(
                    "UnresolvedWriteOutcome",
                    str(exc),
                    executed=False,
                    live_calls=live_calls,
                )
            prev_page: Any = None
            if hasattr(wp, "get_page"):
                try:
                    prev_page = wp.get_page(existing_page_id, context="edit")
                except TypeError:
                    prev_page = wp.get_page(existing_page_id)
                except Exception:
                    prev_page = None
            try:
                snap_fields = validate_wp_item_snapshot(
                    prev_page, ("title", "content", "status"), kind="page"
                )
            except SnapshotRequiredError as exc:
                return None, fail_result(
                    "SnapshotFailed",
                    str(exc),
                    executed=False,
                    live_calls=live_calls,
                )

            def _pget(obj: Any, attr: str, default: str = "") -> str:
                val = obj.get(attr, default) if isinstance(obj, dict) else getattr(obj, attr, default)
                if isinstance(val, dict):
                    return str(val.get("raw") if val.get("raw") is not None else val.get("rendered", default))
                return str(val if val is not None else default)

            rest_before = {
                "exists": True,
                "id": existing_page_id,
                "slug": _pget(prev_page, "slug"),
                "title": snap_fields["title"],
                "content": snap_fields["content"],
                "status": snap_fields["status"],
                "page_template": _pget(prev_page, "template") or _pget(prev_page, "page_template"),
            }
            if (
                str(snap_fields["status"]).strip().lower() == "publish"
                and status != "publish"
                and not bool(page_ctx.get("allow_status_downgrade", False))
            ):
                return None, fail_result(
                    "PublishedPageDowngradeRefused",
                    f"Publicerad sida #{existing_page_id} får inte nedgraderas till '{status}' utan uttrycklig allow_status_downgrade=True.",
                    executed=False,
                    live_calls=live_calls,
                )
            prep_row = self.ledger.prepare_change(
                site_id=target_site.id,
                environment=target_site.environment,
                category=category,
                transport="wp_rest",
                actor=actor,
                summary=f"Sida '{draft_data['title']}' ({status}) på {target_site.id}",
                target_ref=f"{category}:{existing_page_id}",
                before_data=rest_before,
                parent_change_id=parent_change_id,
                batch_id=batch_id,
                metadata={
                    "plan_id": plan_id,
                    "plan_site_id": plan_site_id,
                    "item_id": str(existing_page_id),
                    "slug": draft_data["slug"] or f"page-{existing_page_id}",
                    "status": status,
                    "fields": ["title", "content", "status"],
                    "intended_after": rest_intended,
                },
            )
            prepared_change_id = str(prep_row.get("change_id") or "")
            reconciled_page: Any = None
            reconciled_after_exc = False
            updated: Any = None
            try:
                updated = wp.update_page(
                    existing_page_id,
                    title=draft_data["title"],
                    content=draft_data["gutenberg_html"],
                    slug=effective_slug or None,
                    status=status,
                    page_template=page_ctx.get("page_template") or None,
                    max_content_len=131_072,
                )
            except Exception as exc:
                if hasattr(wp, "get_page"):
                    outcome_kind, rec_res, rec_curr = reconcile_wp_write_exception(
                        exc=exc,
                        kind="page",
                        expected_fields=rest_intended,
                        before_snapshot=snap_fields,
                        fetch_current=lambda: wp.get_page(existing_page_id, context="edit"),
                    )
                else:
                    outcome_kind = (
                        "confirmed_not_applied"
                        if is_definitive_write_rejection(exc)
                        else "write_outcome_unknown"
                    )
                    rec_curr = None
                    rec_res = verify_independent_wp_readback(rest_intended, None, kind="page", readback_error=exc)
                if outcome_kind == "reconciled_applied" and rec_curr is not None:
                    reconciled_page = rec_curr
                    updated = rec_curr
                    reconciled_after_exc = True
                elif outcome_kind == "write_outcome_unknown":
                    if rec_curr is not None:
                        obs_u, _ = extract_wp_item_snapshot_fields(rec_curr)
                        unk_after: dict[str, Any] = {"id": existing_page_id, **obs_u}
                    else:
                        unk_after = {"id": existing_page_id, "write_error": type(exc).__name__}
                    self.ledger.finalize_change(
                        target_site.id,
                        prepared_change_id,
                        status="write_outcome_unknown",
                        after_data=unk_after,
                        verification_status="write_outcome_unknown",
                        metadata_updates={
                            "write_accepted": None,
                            "write_outcome_unknown": True,
                            "manual_review_required": True,
                            "rollback_required": True,
                            "error_class": "WriteOutcomeUnknown",
                        },
                    )
                    return None, fail_result(
                        "WriteOutcomeUnknown",
                        f"{rec_res.detail} Change Vault-ID: {prepared_change_id}.",
                        executed=True,
                        change_id=prepared_change_id,
                        verification_status="write_outcome_unknown",
                        rollback_required=True,
                        live_calls=live_calls,
                    )
                else:
                    self.ledger.finalize_change(
                        target_site.id,
                        prepared_change_id,
                        status="write_failed",
                        verification_status="write_failed",
                        metadata_updates={"write_accepted": False, "error_class": type(exc).__name__},
                    )
                    return None, fail_result(
                        "PageUpsertFailed",
                        f"Kunde inte skapa/uppdatera sida via WordPress REST: {type(exc).__name__}",
                        executed=False,
                        live_calls=live_calls,
                    )
            page_id = int(
                getattr(updated, "id", None)
                or (updated.get("id") if isinstance(updated, dict) else None)
                or existing_page_id
            )
            res_slug = draft_data["slug"] or f"page-{page_id}"
            raw_link = (
                getattr(updated, "link", "")
                if not isinstance(updated, dict)
                else updated.get("link", "")
            )
            page_url = str(raw_link or f"{target_site.canonical_url.rstrip('/')}/{res_slug}/")
            edit_url = f"{target_site.canonical_url.rstrip('/')}/wp-admin/post.php?post={page_id}&action=edit"
            if not reconciled_after_exc:
                rb_err: Exception | None = None
                rb_page: Any = None
                try:
                    try:
                        rb_page = wp.get_page(page_id, context="edit")
                    except TypeError:
                        rb_page = wp.get_page(page_id)
                except Exception as exc:
                    rb_err = exc
                    rb_page = None
                rb_res = verify_independent_wp_readback(
                    rest_intended,
                    rb_page,
                    kind="page",
                    readback_error=rb_err,
                )
            else:
                rb_page = reconciled_page
                rb_res = verify_independent_wp_readback(rest_intended, rb_page, kind="page")
            page_info = {
                "id": page_id,
                "slug": res_slug,
                "title": draft_data["title"],
                "content": draft_data["gutenberg_html"],
                "page_template": draft_data["page_template"],
                "status": status,
                "url": page_url,
                "link": page_url,
                "edit_url": edit_url,
                "transport": "wp_rest",
                "canary_ok": rb_res.verified,
                "canary_results": [],
                "change_id": prepared_change_id,
                "live_calls": live_calls,
            }
            if prepared_change_id:
                self.ledger.finalize_change(
                    target_site.id,
                    prepared_change_id,
                    status="applied" if rb_res.verified else rb_res.status,
                    after_data=dict(page_info),
                    verification_status=rb_res.status,
                    metadata_updates={
                        "write_accepted": True,
                        "mismatches": list(rb_res.mismatches),
                        "rollback_required": not rb_res.verified,
                        "error_class": rb_res.error_class or "",
                    },
                )
            if not rb_res.verified:
                return None, fail_result(
                    rb_res.error_class or "PageVerificationFailed",
                    f"{rb_res.detail} Status: {rb_res.status}. Change Vault-ID: {prepared_change_id}.",
                    executed=True,
                    change_id=prepared_change_id,
                    verification_status=rb_res.status,
                    rollback_required=True,
                    live_calls=live_calls,
                )
            return page_info, None

        # New page creation via WP REST (prepare WAL BEFORE create_page!)
        new_ref = f"{category}:new:{draft_data['slug']}"
        unresolved_new = self.ledger.find_unresolved_writes(target_site.id, target_ref=new_ref)
        if unresolved_new:
            u_cid = str(unresolved_new[0].get("change_id") or "")
            return None, fail_result(
                "UnresolvedWriteOutcome",
                f"Tidigare skapande av sida '{draft_data['slug']}' ({u_cid}) har okänt utfall — automatisk omkörning spärrad.",
                executed=False,
                live_calls=live_calls,
            )
        try:
            prep_row = self.ledger.prepare_change(
                site_id=target_site.id,
                environment=target_site.environment,
                category=category,
                transport="wp_rest",
                actor=actor,
                summary=f"Sida '{draft_data['title']}' ({status}) på {target_site.id}",
                target_ref=new_ref,
                before_data={"exists": False, "id": 0},
                parent_change_id=parent_change_id,
                batch_id=batch_id,
                metadata={
                    "plan_id": plan_id,
                    "plan_site_id": plan_site_id,
                    "item_id": "0",
                    "slug": draft_data["slug"],
                    "status": status,
                    "fields": ["title", "content", "status"],
                    "intended_after": rest_intended,
                },
            )
            prepared_change_id = str(prep_row.get("change_id") or "")
        except Exception as exc:
            return None, fail_result(
                "SnapshotFailed",
                f"Kunde inte spara WAL-post före WP REST create_page: {type(exc).__name__}",
                executed=False,
                live_calls=live_calls,
            )

        try:
            created = wp.create_page(
                title=draft_data["title"],
                content=draft_data["gutenberg_html"],
                slug=draft_data["slug"],
                status="draft",
            )
        except Exception as exc:
            err_name = type(exc).__name__
            if is_definitive_write_rejection(exc):
                self.ledger.finalize_change(
                    target_site.id,
                    prepared_change_id,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={"write_accepted": False, "error_class": err_name},
                )
                return None, fail_result(
                    "PageUpsertFailed",
                    f"Kunde inte skapa/uppdatera sida via WordPress REST: {err_name}",
                    executed=False,
                    live_calls=live_calls,
                )
            self.ledger.finalize_change(
                target_site.id,
                prepared_change_id,
                status="write_outcome_unknown",
                after_data={"slug": draft_data["slug"], "write_error": err_name},
                verification_status="write_outcome_unknown",
                metadata_updates={
                    "write_accepted": None,
                    "write_outcome_unknown": True,
                    "manual_review_required": True,
                    "rollback_required": True,
                    "error_class": err_name,
                },
            )
            return None, fail_result(
                "WriteOutcomeUnknown",
                f"Skrivresultat för ny sida '{draft_data['slug']}' är okänt efter {err_name}. Change Vault-ID: {prepared_change_id}.",
                executed=True,
                change_id=prepared_change_id,
                verification_status="write_outcome_unknown",
                rollback_required=True,
                live_calls=live_calls,
            )

        page_id = int(created.get("id") or 0)
        res_slug = str(created.get("slug") or draft_data["slug"])
        page_url = str(created.get("link") or f"{target_site.canonical_url.rstrip('/')}/{res_slug}/")
        edit_url = str(
            created.get("edit_url")
            or f"{target_site.canonical_url.rstrip('/')}/wp-admin/post.php?post={page_id}&action=edit"
        )
        self.ledger.update_prepared_before(
            target_site.id,
            prepared_change_id,
            before_data={"exists": False, "id": page_id},
            target_ref=f"{category}:{page_id}",
            metadata_updates={"item_id": str(page_id), "slug": res_slug},
        )
        if (status != "draft" or draft_data["page_template"]) and page_id > 0:
            try:
                updated = wp.update_page(
                    page_id,
                    status=status if status != "draft" else None,
                    page_template=draft_data["page_template"] or None,
                )
                if getattr(updated, "link", ""):
                    page_url = str(updated.link)
            except Exception as exc:
                err_name = type(exc).__name__
                if hasattr(wp, "get_page"):
                    outcome_kind, rec_res, rec_curr = reconcile_wp_write_exception(
                        exc=exc,
                        kind="page",
                        expected_fields=rest_intended,
                        before_snapshot={"title": draft_data["title"], "content": draft_data["gutenberg_html"], "status": "draft"},
                        fetch_current=lambda: wp.get_page(page_id, context="edit"),
                    )
                else:
                    outcome_kind = (
                        "confirmed_not_applied"
                        if is_definitive_write_rejection(exc)
                        else "write_outcome_unknown"
                    )
                    rec_curr = None
                    rec_res = verify_independent_wp_readback(rest_intended, None, kind="page", readback_error=exc)
                if outcome_kind != "reconciled_applied":
                    self.ledger.finalize_change(
                        target_site.id,
                        prepared_change_id,
                        status="write_outcome_unknown" if outcome_kind == "write_outcome_unknown" else "write_failed",
                        after_data={"id": page_id, "slug": res_slug, "write_error": err_name},
                        verification_status="write_outcome_unknown" if outcome_kind == "write_outcome_unknown" else "write_failed",
                        metadata_updates={
                            "write_accepted": None if outcome_kind == "write_outcome_unknown" else False,
                            "write_outcome_unknown": outcome_kind == "write_outcome_unknown",
                            "manual_review_required": outcome_kind == "write_outcome_unknown",
                            "rollback_required": outcome_kind == "write_outcome_unknown",
                            "error_class": err_name,
                        },
                    )
                    return None, fail_result(
                        "WriteOutcomeUnknown" if outcome_kind == "write_outcome_unknown" else "PageUpsertFailed",
                        f"Kunde inte slutställa nyskapad sida #{page_id}: {err_name}",
                        executed=True,
                        change_id=prepared_change_id,
                        verification_status="write_outcome_unknown" if outcome_kind == "write_outcome_unknown" else "write_failed",
                        rollback_required=outcome_kind == "write_outcome_unknown",
                        live_calls=live_calls,
                    )

        rb_ok = True
        rb_status = "verified"
        rb_detail = ""
        rb_err_cls = ""
        rb_mismatches: tuple[str, ...] = ()
        if hasattr(wp, "get_page") and page_id > 0:
            rb_err2: Exception | None = None
            rb_page2: Any = None
            try:
                try:
                    rb_page2 = wp.get_page(page_id, context="edit")
                except TypeError:
                    rb_page2 = wp.get_page(page_id)
            except Exception as exc:
                rb_err2 = exc
                rb_page2 = None
            rb_res2 = verify_independent_wp_readback(
                rest_intended,
                rb_page2,
                kind="page",
                readback_error=rb_err2,
            )
            rb_ok = rb_res2.verified
            rb_status = rb_res2.status
            rb_detail = rb_res2.detail
            rb_err_cls = rb_res2.error_class
            rb_mismatches = rb_res2.mismatches

        page_info = {
            "id": page_id,
            "slug": res_slug,
            "title": draft_data["title"],
            "content": draft_data["gutenberg_html"],
            "page_template": draft_data["page_template"],
            "status": status,
            "url": page_url,
            "link": page_url,
            "edit_url": edit_url,
            "transport": "wp_rest",
            "canary_ok": rb_ok,
            "canary_results": [],
            "change_id": prepared_change_id,
            "live_calls": live_calls,
        }
        self.ledger.finalize_change(
            target_site.id,
            prepared_change_id,
            status="applied" if rb_ok else rb_status,
            after_data=dict(page_info),
            verification_status=rb_status,
            metadata_updates={
                "write_accepted": True,
                "mismatches": list(rb_mismatches),
                "rollback_required": not rb_ok,
                "error_class": rb_err_cls,
            },
        )
        if not rb_ok:
            return None, fail_result(
                rb_err_cls or "PageVerificationFailed",
                f"{rb_detail} Status: {rb_status}. Change Vault-ID: {prepared_change_id}.",
                executed=True,
                change_id=prepared_change_id,
                verification_status=rb_status,
                rollback_required=True,
                live_calls=live_calls,
            )
        return page_info, None

    def _preflight_product_edits(
        self,
        *,
        target_site: Site,
        specs: list[dict[str, Any]],
        woo: Any,
        require_staging_identity: bool = False,
        staging_identities: list[dict[str, Any]] | None = None,
        prior_baselines: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]] | None, WpOpsResult | None]:
        """Validate all products in a batch (resolution, complete snapshots, identity, drift) before writing."""
        live_calls = not is_mock_mode()
        ident_list = [row for row in (staging_identities or []) if isinstance(row, dict)]
        prepared: list[dict[str, Any]] = []
        for spec in specs:
            pid = self._resolve_product_id(woo, spec)
            if not pid:
                return None, fail_result(
                    "ProductNotFound",
                    f"Kunde inte hitta produkt-ID för {spec.get('product_path') or spec.get('sku') or 'produktändring'}.",
                    executed=False,
                    live_calls=live_calls,
                )
            try:
                guard_unresolved_target_writes(
                    self.ledger,
                    site_id=target_site.id,
                    target_ref=f"product:{pid}",
                    fetch_current=lambda pid=pid: woo.get_product(pid),
                    kind="product",
                )
            except DirectWritePolicyError as exc:
                return None, fail_result(
                    "UnresolvedWriteOutcome",
                    str(exc),
                    executed=False,
                    live_calls=live_calls,
                )
            try:
                before_prod = woo.get_product(pid)
            except Exception as exc:
                return None, fail_result(
                    "SnapshotFailed",
                    f"Kunde inte läsa förhandssnapshot för produkt #{pid}: {type(exc).__name__}",
                    executed=False,
                    live_calls=live_calls,
                )
            field_keys = sorted(spec["fields"].keys())
            try:
                before_subset = validate_required_snapshot(before_prod, field_keys, kind="product")
            except SnapshotRequiredError as exc:
                return None, fail_result(
                    "SnapshotFailed",
                    str(exc),
                    executed=False,
                    live_calls=live_calls,
                )

            actual_slug = str(before_prod.get("slug") or "").strip().lower()
            actual_sku = str(before_prod.get("sku") or "").strip().lower()
            exp_sku = str(spec.get("sku") or "").strip().lower()
            path_slug = str(spec.get("product_path") or "").strip().strip("/").rsplit("/", 1)[-1].lower()
            exp_slug = str(spec.get("expected_slug") or "").strip().lower() or path_slug

            if require_staging_identity:
                matches: list[dict[str, Any]] = []
                for row in ident_list:
                    r_pid = str(row.get("product_id") or "").strip()
                    r_sku = str(row.get("sku") or "").strip().lower()
                    r_slug = str(row.get("slug") or "").strip().lower()
                    if (
                        r_pid == pid
                        or (actual_sku and r_sku and r_sku == actual_sku)
                        or (actual_slug and r_slug and r_slug == actual_slug)
                    ):
                        matches.append(row)
                if not matches:
                    return None, fail_result(
                        "ProductIdentityMissing",
                        f"Produkt #{pid} saknar kopplat godkänt staging-underlag — promotion nekas.",
                        executed=False,
                        live_calls=live_calls,
                    )
                if len(matches) > 1:
                    return None, fail_result(
                        "ProductIdentityAmbiguous",
                        f"Produkt #{pid} matchar flera godkända staging-poster — promotion nekas.",
                        executed=False,
                        live_calls=live_calls,
                    )
                stg_row = matches[0]
                stg_slug = str(stg_row.get("slug") or "").strip().lower()
                stg_sku = str(stg_row.get("sku") or "").strip().lower()
                if not (stg_slug or stg_sku) or not (actual_slug or actual_sku):
                    return None, fail_result(
                        "ProductIdentityMissing",
                        f"Produkt #{pid} saknar obligatorisk produktidentitet (slug/SKU) i staging eller produktion — promotion nekas.",
                        executed=False,
                        live_calls=live_calls,
                    )
                if stg_slug and actual_slug != stg_slug:
                    return None, fail_result(
                        "ProductIdentityMismatch",
                        f"Produkt #{pid} på {target_site.id} har slug '{actual_slug}' men staging hade '{stg_slug}'.",
                        executed=False,
                        live_calls=live_calls,
                    )
                if stg_sku and actual_sku != stg_sku:
                    return None, fail_result(
                        "ProductIdentityMismatch",
                        f"Produkt #{pid} på {target_site.id} har SKU '{actual_sku}' men staging hade '{stg_sku}'.",
                        executed=False,
                        live_calls=live_calls,
                    )

            if exp_slug and actual_slug and actual_slug != exp_slug and str(spec["fields"].get("slug") or "").lower() != actual_slug:
                return None, fail_result(
                    "ProductIdentityMismatch",
                    f"Produkt #{pid} ({actual_slug}) matchar inte förväntad produktsökväg ({exp_slug}).",
                    executed=False,
                    live_calls=live_calls,
                )
            if exp_sku and actual_sku != exp_sku:
                return None, fail_result(
                    "ProductIdentityMismatch",
                    f"Produkt #{pid} SKU '{actual_sku}' matchar inte förväntat SKU '{exp_sku}'.",
                    executed=False,
                    live_calls=live_calls,
                )

            before_core = {k: before_prod.get(k) for k in field_keys}
            before_fields_sha256 = hashlib.sha256(
                json.dumps(before_core, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()

            if require_staging_identity:
                stg_base_sha = str(
                    stg_row.get("baseline_before_fields_sha256")
                    or stg_row.get("before_fields_sha256")
                    or ""
                ).strip()
                if not stg_base_sha:
                    return None, fail_result(
                        "ProductIdentityMissing",
                        f"Produkt #{pid} saknar baseline-hash från staging — promotion nekas.",
                        executed=False,
                        live_calls=live_calls,
                    )
                if before_fields_sha256 != stg_base_sha:
                    return None, fail_result(
                        "ProductDriftDetected",
                        f"Produkt #{pid} på {target_site.id} har ändrats sedan staging-granskningen.",
                        executed=False,
                        live_calls=live_calls,
                    )
            exp_before_sha = str(spec.get("expected_before_sha256") or "").strip()
            if exp_before_sha and before_fields_sha256 != exp_before_sha:
                return None, fail_result(
                    "ProductDriftDetected",
                    f"Produkt #{pid} på {target_site.id} matchar inte förväntad förhandshash.",
                    executed=False,
                    live_calls=live_calls,
                )

            prepared.append(
                {
                    "spec": spec,
                    "pid": pid,
                    "before_prod": before_prod,
                    "before_subset": before_subset,
                    "field_keys": field_keys,
                    "actual_slug": actual_slug,
                    "actual_sku": actual_sku,
                    "before_fields_sha256": before_fields_sha256,
                    "baseline_sha": (prior_baselines or {}).get(pid) or before_fields_sha256,
                }
            )
        return prepared, None

    def _apply_product_edits(
        self,
        *,
        target_site: Site,
        plan_id: str,
        plan_site_id: str,
        raw_edits: dict[str, Any],
        actor: str,
        category: str,
        parent_change_id: str | None,
        woo_client: Any,
        specs: list[dict[str, Any]] | None = None,
        resolved_woo: Any = None,
        batch_id: str | None = None,
        staging_identities: list[dict[str, Any]] | None = None,
        prior_baselines: dict[str, str] | None = None,
        preflight_items: list[dict[str, Any]] | None = None,
        require_staging_identity: bool = False,
    ) -> tuple[list[dict[str, Any]], WpOpsResult | None]:
        if specs is None and preflight_items is None:
            specs, val_err = _validate_product_edits(raw_edits)
            if val_err is not None or specs is None:
                return [], val_err or fail_result(
                    "InvalidProductEdits",
                    "product_edits.json innehåller inga tillåtna WooCommerce-fält.",
                    executed=False,
                )
        try:
            woo = resolved_woo if resolved_woo is not None else self._woo_for(target_site, override=woo_client)
        except DirectWritePolicyError as exc:
            return [], fail_result(
                "SiteClientMismatch",
                str(exc),
                executed=False,
                site_id=target_site.id,
            )
        if woo is None:
            return [], fail_result(
                "StagingWooCredentialsMissing" if target_site.environment == "staging" else "WooCredentialsMissing",
                f"WooCommerce-klient saknar isolerade nycklar för {target_site.id} (WOO_SECRET_*).",
                executed=False,
                site_id=target_site.id,
            )
        items = preflight_items
        if items is None:
            items, pre_err = self._preflight_product_edits(
                target_site=target_site,
                specs=specs or [],
                woo=woo,
                require_staging_identity=require_staging_identity,
                staging_identities=staging_identities,
                prior_baselines=prior_baselines,
            )
            if pre_err is not None or items is None:
                return [], pre_err

        live_calls = not is_mock_mode()
        applied_rows: list[dict[str, Any]] = []
        for item in items:
            spec = item["spec"]
            pid = str(item["pid"])
            before_prod = item["before_prod"]
            before_subset = dict(item["before_subset"])
            field_keys = list(item["field_keys"])
            actual_slug = str(item["actual_slug"])
            actual_sku = str(item["actual_sku"])
            before_fields_sha256 = str(item["before_fields_sha256"])
            baseline_sha = str(item["baseline_sha"])

            try:
                prep_row = self.ledger.prepare_change(
                    site_id=target_site.id,
                    environment=target_site.environment,
                    category=category,
                    transport="woo_rest",
                    actor=actor,
                    summary=f"Produkt #{pid} uppdaterad på {target_site.id} ({', '.join(field_keys)})",
                    target_ref=f"product:{pid}",
                    before_data={"id": pid, **before_subset},
                    parent_change_id=parent_change_id,
                    batch_id=batch_id,
                    metadata={
                        "plan_id": plan_id,
                        "plan_site_id": plan_site_id,
                        "product_id": pid,
                        "slug": actual_slug,
                        "sku": actual_sku,
                        "before_fields_sha256": before_fields_sha256,
                        "fields": field_keys,
                        "intended_after": dict(spec["fields"]),
                    },
                )
                change_id = str(prep_row.get("change_id") or "")
            except Exception as exc:
                return applied_rows, fail_result(
                    "SnapshotFailed",
                    f"Kunde inte spara förhandssnapshot i Change Vault för produkt #{pid}: {type(exc).__name__}",
                    executed=bool(applied_rows),
                    failed_product_id=pid,
                    live_calls=live_calls,
                )

            reconciled_after_exc = False
            readback_prod: Any = None
            rb_res = None
            try:
                write_kwargs: dict[str, Any] = {}
                if "sale_price" in spec["fields"] and str(spec["fields"].get("sale_price") or "").strip():
                    # Choose the call signature BEFORE writing: retrying a mutating call after
                    # TypeError could double-write if the error was raised after the request was sent.
                    if not accepts_kwarg(woo.update_product, "allow_sale_price_write"):
                        return applied_rows, fail_result(
                            "SalePriceWriteUnsupported",
                            f"WooCommerce-klienten för {target_site.id} stöder inte uttrycklig kampanjprisskrivning "
                            "(allow_sale_price_write) — ingen ändring utfördes.",
                            executed=bool(applied_rows),
                            live_calls=live_calls,
                        )
                    write_kwargs["allow_sale_price_write"] = True
                woo.update_product(pid, spec["fields"], **write_kwargs)
            except Exception as exc:
                outcome_kind, rec_res, rec_curr = reconcile_product_write_exception(
                    exc=exc,
                    expected_fields=spec["fields"],
                    before_snapshot=before_subset,
                    fetch_current=lambda pid=pid: woo.get_product(pid),
                )
                if outcome_kind == "reconciled_applied" and isinstance(rec_curr, dict):
                    readback_prod = rec_curr
                    rb_res = rec_res
                    reconciled_after_exc = True
                    observed_rec = {k: rec_curr.get(k) for k in field_keys}
                    if change_id:
                        self.ledger.finalize_change(
                            target_site.id,
                            change_id,
                            status="applied",
                            after_data={"id": pid, **observed_rec},
                            verification_status=rec_res.status,
                            metadata_updates={
                                "write_accepted": True,
                                "reconciled_after_error": type(exc).__name__,
                                "rollback_required": False,
                                "error_class": "",
                            },
                        )
                elif outcome_kind == "write_outcome_unknown":
                    obs_u = (
                        {k: rec_curr.get(k) for k in field_keys}
                        if isinstance(rec_curr, dict) and rec_curr
                        else {"write_error": type(exc).__name__}
                    )
                    if change_id:
                        self.ledger.finalize_change(
                            target_site.id,
                            change_id,
                            status="write_outcome_unknown",
                            after_data={"id": pid, **obs_u},
                            verification_status="write_outcome_unknown",
                            metadata_updates={
                                "write_accepted": None,
                                "write_outcome_unknown": True,
                                "manual_review_required": True,
                                "rollback_required": True,
                                "error_class": rec_res.error_class or type(exc).__name__,
                            },
                        )
                    applied_rows.append(
                        {
                            "product_id": pid,
                            "change_id": change_id,
                            "batch_id": batch_id or "",
                            "slug": actual_slug,
                            "sku": actual_sku,
                            "name": str(before_prod.get("name") or pid),
                            "fields": field_keys,
                            "before_subset": before_subset,
                            "before_fields_sha256": before_fields_sha256,
                            "baseline_before_fields_sha256": baseline_sha,
                            "after_subset": {},
                            "verified": False,
                            "verification_status": "write_outcome_unknown",
                            "rollback_required": True,
                            "live_calls": live_calls,
                        }
                    )
                    return applied_rows, fail_result(
                        "WriteOutcomeUnknown",
                        f"{rec_res.detail} Status: write_outcome_unknown. Change Vault-ID: {change_id}.",
                        executed=True,
                        change_id=change_id,
                        failed_product_id=pid,
                        failed_change_id=change_id,
                        verification_status="write_outcome_unknown",
                        rollback_required=True,
                        live_calls=live_calls,
                    )
                else:
                    if change_id:
                        self.ledger.finalize_change(
                            target_site.id,
                            change_id,
                            status="write_failed",
                            verification_status="write_failed",
                            metadata_updates={"write_accepted": False, "error_class": type(exc).__name__},
                        )
                    return applied_rows, fail_result(
                        "ProductUpdateFailed",
                        f"WooCommerce-produktuppdatering misslyckades: {type(exc).__name__}",
                        executed=bool(applied_rows),
                        failed_product_id=pid,
                        failed_change_id=change_id,
                        live_calls=live_calls,
                    )

            if not reconciled_after_exc:
                rb_err: Exception | None = None
                try:
                    candidate_rb = woo.get_product(pid)
                    if isinstance(candidate_rb, dict) and candidate_rb:
                        readback_prod = candidate_rb
                except Exception as exc:
                    rb_err = exc
                    readback_prod = None
                rb_res = verify_independent_product_readback(
                    spec["fields"], readback_prod, readback_error=rb_err
                )
            verified_src = readback_prod if isinstance(readback_prod, dict) and readback_prod else {}
            observed_after = (
                {k: verified_src.get(k) for k in field_keys}
                if verified_src
                else {"readback_error": "EmptyReadback" if reconciled_after_exc else (type(rb_err).__name__ if rb_err else "EmptyReadback")}
            )
            if not reconciled_after_exc and change_id:
                self.ledger.finalize_change(
                    target_site.id,
                    change_id,
                    status="applied" if rb_res.verified else rb_res.status,
                    after_data={"id": pid, **observed_after},
                    verification_status=rb_res.status,
                    metadata_updates={
                        "write_accepted": True,
                        "mismatches": list(rb_res.mismatches),
                        "rollback_required": not rb_res.verified,
                        "error_class": rb_res.error_class or "",
                    },
                )
            assert rb_res is not None
            row_entry = {
                "product_id": pid,
                "change_id": change_id,
                "batch_id": batch_id or "",
                "slug": actual_slug,
                "sku": actual_sku,
                "name": str(verified_src.get("name") or before_prod.get("name") or pid),
                "fields": field_keys,
                "before_subset": before_subset,
                "before_fields_sha256": before_fields_sha256,
                "baseline_before_fields_sha256": baseline_sha,
                "after_subset": observed_after if verified_src else {},
                "verified": rb_res.verified,
                "verification_status": rb_res.status,
                "rollback_required": not rb_res.verified,
                "live_calls": live_calls,
            }
            applied_rows.append(row_entry)
            if not rb_res.verified:
                return applied_rows, fail_result(
                    rb_res.error_class or "ProductVerificationFailed",
                    f"{rb_res.detail} Status: {rb_res.status}. Change Vault-ID: {change_id}.",
                    executed=True,
                    change_id=change_id,
                    failed_product_id=pid,
                    failed_change_id=change_id,
                    verification_status=rb_res.status,
                    rollback_required=True,
                    live_calls=live_calls,
                )
        return applied_rows, None

    # ------------------------------------------------------------------ #
    # Public 4-Stage API
    # ------------------------------------------------------------------ #

    def plan_review_scope_summary(
        self,
        site_id: str,
        plan_id: str,
        plan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Inspect workspace artifacts and resolve global-scope components for Dashboard rendering."""
        staging_deploy = (
            dict(plan.get("staging_deploy") or {})
            if isinstance(plan, dict) and isinstance(plan.get("staging_deploy"), dict)
            else {}
        )
        effective_global_scope_components = [
            dict(g)
            for g in (staging_deploy.get("global_scope_components") or [])
            if isinstance(g, dict)
        ]
        has_non_code_artifacts = False
        try:
            ws_root_obj = workspace_root(self.data_dir, site_id, plan_id)
            work_dir_obj = ws_root_obj / "work"
            has_non_code_artifacts = (
                (work_dir_obj / "page_draft.json").is_file()
                or (work_dir_obj / "product_edits.json").is_file()
            )
            if not effective_global_scope_components:
                effective_global_scope_components = _resolve_plan_global_scope_components(
                    ws_root_obj, plan
                )
        except (ReviewError, OSError) as exc:
            _LOG.debug(
                "Global scope / artifact lookup skipped for %s (%s)",
                plan_id,
                type(exc).__name__,
            )
        return {
            "has_non_code_artifacts": has_non_code_artifacts,
            "global_scope_components": effective_global_scope_components,
        }

    def staging_preflight(
        self,
        site_id: str,
        *,
        bridge_client: WpBridgeClient | None = None,
    ) -> dict[str, Any]:
        """Zero-HTTP deterministic local readiness check for bot/dashboard staging push buttons."""
        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            err_cls = str((err.data or {}).get("error_class") or "UnknownSite") if err else "UnknownSite"
            return {
                "can_push": False,
                "site_id": str(site_id or ""),
                "paired": False,
                "production_site_id": "",
                "staging_site_id": "",
                "staging_url": "",
                "mock_mode": is_mock_mode(),
                "staging_deploy_enabled": staging_deploy_enabled(),
                "staging_bridge_configured": False,
                "staging_mirror_state": "unknown",
                "unprovisioned_reason": "",
                "missing_flags": [],
                "missing_env": [],
                "blocker_code": err_cls,
                "summary_sv": str(err.message if err else "Okänd webbplats."),
            }

        mock_mode = is_mock_mode()
        deploy_kill = env_flag("AZOM_WP_DEPLOY_KILL")
        stg_deploy_on = staging_deploy_enabled()
        safety_req = staging_safety_required()
        target_staging = site if site.environment == "staging" else staging_site
        paired = bool(prod_site is not None and staging_site is not None)
        stg_bc = (
            self._bridge_for(target_staging, override=bridge_client)
            if target_staging is not None
            else None
        )
        staging_bridge_configured = bool(stg_bc is not None and (mock_mode or stg_bc.is_live))

        missing_flags: list[str] = []
        missing_env: list[str] = []
        unprovisioned_reason = ""
        blocker_code = ""
        summary_sv = ""
        can_push = False

        if deploy_kill:
            staging_mirror_state = "kill_switch"
            blocker_code = "DeployKillSwitchActive"
            summary_sv = "Nödstopp (AZOM_WP_DEPLOY_KILL=1) är aktivt."
        elif target_staging is None:
            staging_mirror_state = "unpaired"
            blocker_code = "StagingMirrorNotConfigured"
            summary_sv = f"Webbplatsen {site.id} saknar kopplad staging-kopia (staging_site_id)."
        elif mock_mode:
            staging_mirror_state = "mock" if paired else ("mock" if site.environment == "staging" else "unpaired")
            can_push = True
        else:
            if not stg_deploy_on:
                missing_flags.append("AZOM_WP_STAGING_DEPLOY_ENABLED")
            u_msg = ""
            if stg_bc is None:
                unprovisioned_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(
                    target_staging
                )
                for flag_name in u_flags:
                    if flag_name not in missing_flags:
                        missing_flags.append(flag_name)
                for env_name in u_env:
                    if env_name not in missing_env:
                        missing_env.append(env_name)
                staging_mirror_state = "unprovisioned"
            else:
                staging_mirror_state = "configured"

            if not stg_deploy_on:
                blocker_code = "StagingDeployDisabled"
                if stg_bc is None:
                    summary_sv = (
                        "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1) "
                        f"och staging-kopian {target_staging.id} är ej provisionerad ({unprovisioned_reason})."
                    )
                else:
                    summary_sv = (
                        "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1 i processmiljön)."
                    )
            elif stg_bc is None and safety_req:
                blocker_code = "StagingUnprovisioned"
                summary_sv = u_msg
            elif stg_bc is None:
                blocker_code = "StagingUnprovisioned"
                summary_sv = u_msg
            else:
                can_push = True

        return {
            "can_push": can_push,
            "site_id": site.id,
            "paired": paired,
            "production_site_id": prod_site.id if prod_site is not None else "",
            "staging_site_id": target_staging.id if target_staging is not None else "",
            "staging_url": str(target_staging.canonical_url or "") if target_staging is not None else "",
            "mock_mode": mock_mode,
            "staging_deploy_enabled": stg_deploy_on,
            "staging_bridge_configured": staging_bridge_configured,
            "staging_mirror_state": staging_mirror_state,
            "unprovisioned_reason": unprovisioned_reason,
            "missing_flags": missing_flags,
            "missing_env": missing_env,
            "blocker_code": blocker_code,
            "summary_sv": summary_sv,
        }

    def staging_status(
        self,
        site_id: str,
        *,
        actor: str,
        component_kind: str = "",
        component_slug: str = "",
        bridge_client: WpBridgeClient | None = None,
        prod_bridge_client: WpBridgeClient | None = None,
    ) -> WpOpsResult:
        """Inspect paired staging mirror safety, optional component parity, and pending plans."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_staging_status")
        if denied is not None:
            return denied

        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)

        mock_mode = is_mock_mode()
        live_calls = False
        safety_payload: dict[str, Any] | None = None
        safety_error = ""
        prod_bc = (
            self._bridge_for(prod_site, override=prod_bridge_client)
            if prod_site is not None
            else None
        )
        stg_bc = (
            self._bridge_for(staging_site, override=bridge_client)
            if staging_site is not None
            else None
        )
        prod_bridge_configured = bool(prod_bc is not None and (mock_mode or prod_bc.is_live))
        staging_bridge_configured = bool(stg_bc is not None and (mock_mode or stg_bc.is_live))

        if staging_site is not None and stg_bc is not None:
            live_calls = live_calls or bool(stg_bc.is_live)
            try:
                safety_payload = stg_bc.staging_safety()
            except BridgeHostMismatch as exc:
                safety_error = "BridgeHostMismatch"
                safety_payload = {
                    "ok": False,
                    "safe_for_staging_deploy": False,
                    "blocking_reasons": ["bridge_host_mismatch"],
                    "error": str(exc)[:180],
                }
            except Exception as exc:
                safety_error = getattr(exc, "error_code", "") or type(exc).__name__
                safety_payload = {
                    "ok": False,
                    "safe_for_staging_deploy": False,
                    "blocking_reasons": ["bridge_safety_unavailable"],
                    "error": str(exc)[:180],
                }

        parity: dict[str, Any] | None = None
        clean_kind = str(component_kind or "").strip().lower()
        clean_slug = str(component_slug or "").strip()
        if clean_kind and clean_slug and prod_site is not None and staging_site is not None:
            if prod_bc is not None and stg_bc is not None:
                live_calls = live_calls or bool(prod_bc.is_live or stg_bc.is_live)
                try:
                    p_man = prod_bc.files_manifest(kind=clean_kind, slug=clean_slug)
                    s_man = stg_bc.files_manifest(kind=clean_kind, slug=clean_slug)
                    parity = {
                        "kind": clean_kind,
                        "slug": clean_slug,
                        **_compute_manifest_parity(p_man, s_man),
                    }
                except Exception as exc:
                    parity = {
                        "kind": clean_kind,
                        "slug": clean_slug,
                        "in_sync": None,
                        "error": str(exc)[:160],
                    }

        paired = bool(prod_site is not None and staging_site is not None)
        unprovisioned_reason = ""
        missing_env: list[str] = []
        missing_flags: list[str] = []
        if not mock_mode and not staging_deploy_enabled():
            missing_flags.append("AZOM_WP_STAGING_DEPLOY_ENABLED")
        if mock_mode:
            staging_mirror_state = "mock" if paired else "unpaired"
        elif not paired or staging_site is None:
            staging_mirror_state = "unpaired"
        elif stg_bc is None:
            staging_mirror_state = "unprovisioned"
            unprovisioned_reason, u_env, u_flags, _u_msg = _staging_unprovisioned_details(
                staging_site
            )
            missing_env.extend(u_env)
            for flag_name in u_flags:
                if flag_name not in missing_flags:
                    missing_flags.append(flag_name)
        elif isinstance(safety_payload, dict) and safety_payload.get("safe_for_staging_deploy") is True:
            staging_mirror_state = "live_ready"
        else:
            staging_mirror_state = "live_blocked"

        provenance = "mock" if mock_mode else ("live" if live_calls else "config")
        prod_isolated = True
        prod_iso_reason = ""
        if prod_site is not None:
            prod_isolated, _iso_err, prod_iso_reason = check_production_isolation(
                prod_site, staging_site
            )

        relevant_ids = {s.id for s in (site, prod_site, staging_site) if s is not None}
        all_plans = self.plans._load()
        pending_review: list[dict[str, Any]] = []
        ready_promote: list[dict[str, Any]] = []
        recent_deployed_raw: list[dict[str, Any]] = []
        for raw in all_plans:
            if str(raw.get("site_id") or "") not in relevant_ids:
                continue
            if raw.get("superseded_by"):
                continue
            st = str(raw.get("status") or "")
            if st == "staging_deployed":
                pending_review.append(public_plan(raw))
            elif st == "staging_approved":
                ready_promote.append(public_plan(raw))
            elif st == "deployed":
                recent_deployed_raw.append(public_plan(raw))

        recent_deployed_raw.sort(
            key=lambda row: str(
                (row.get("production_promotion") or {}).get("promoted_at")
                or row.get("created_at")
                or ""
            ),
            reverse=True,
        )
        recent_deployed = recent_deployed_raw[:5]

        return ok_result(
            "Staging-status hämtad.",
            site_id=site.id,
            environment=site.environment,
            paired=paired,
            production_site_id=prod_site.id if prod_site is not None else "",
            production_url=prod_site.canonical_url if prod_site is not None else "",
            production_ready=bool(prod_site.production_ready if prod_site is not None else True),
            production_isolated=prod_isolated,
            production_isolation_reason=prod_iso_reason,
            staging_site_id=staging_site.id if staging_site is not None else "",
            staging_url=staging_site.canonical_url if staging_site is not None else "",
            staging_bridge_configured=staging_bridge_configured,
            prod_bridge_configured=prod_bridge_configured,
            staging_mirror_state=staging_mirror_state,
            unprovisioned_reason=unprovisioned_reason,
            missing_env=missing_env,
            missing_flags=missing_flags,
            provenance=provenance,
            staging_safety=safety_payload,
            safety_error=safety_error,
            parity=parity,
            pending_staging_review=pending_review,
            ready_for_promotion=ready_promote,
            recent_deployed=recent_deployed,
            gates={
                "mock_mode": mock_mode,
                "staging_first_required": staging_first_required(),
                "staging_deploy_enabled": staging_deploy_enabled(),
                "staging_safety_required": staging_safety_required(),
                "live_deploy_enabled": live_deploy_enabled(),
                "allow_prod_page_publish": allow_prod_page_publish(),
                "deploy_kill_active": env_flag("AZOM_WP_DEPLOY_KILL"),
                "production_ready": bool(prod_site.production_ready if prod_site is not None else True),
                "production_isolated": prod_isolated,
            },
            live_calls=live_calls,
        )

    @_lock_timeout_guard
    def deploy_to_staging(
        self,
        site_id: str,
        plan_id: str,
        *,
        base_sha256: str,
        work_sha256: str,
        actor: str,
        transport_mode: str = "auto",
        page_status: str = "publish",
        allow_status_downgrade: bool = False,
        require_acceptance_criteria: bool = False,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
    ) -> WpOpsResult:
        """Deploy sandbox ``wr-*`` artifacts (code, page draft, product edits) to paired staging."""
        if env_flag("AZOM_WP_DEPLOY_KILL"):
            return fail_result(
                "DeployKillSwitchActive",
                "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                executed=False,
            )

        denied = self._require(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_staging_deploy"
        )
        if denied is not None:
            return denied

        clean_page_status = str(page_status or "publish").strip().lower()
        if clean_page_status not in _ALLOWED_PAGE_STATUSES:
            return fail_result(
                "InvalidPageStatus",
                f"Ogiltig sidstatus för staging: {page_status!r}",
                executed=False,
            )

        site, _prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
        target_staging = site if site.environment == "staging" else staging_site
        if target_staging is None:
            return fail_result(
                "StagingMirrorNotConfigured",
                f"Webbplatsen {site.id} saknar kopplad staging-kopia (staging_site_id).",
                executed=False,
                site_id=site.id,
                plan_id=plan_id,
            )

        if not is_mock_mode() and not staging_deploy_enabled():
            return fail_result(
                "StagingDeployDisabled",
                "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1 i processmiljön).",
                executed=False,
                live_calls=False,
                site_id=site.id,
                staging_site_id=target_staging.id,
                staging_url=str(target_staging.canonical_url or ""),
                missing_flags=["AZOM_WP_STAGING_DEPLOY_ENABLED"],
            )

        stg_bc = self._bridge_for(target_staging, override=bridge_client)
        if not is_mock_mode() and stg_bc is None and (staging_safety_required() or transport_mode == "bridge"):
            u_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(target_staging)
            return fail_result(
                "StagingUnprovisioned",
                u_msg,
                executed=False,
                live_calls=False,
                site_id=site.id,
                staging_site_id=target_staging.id,
                staging_url=str(target_staging.canonical_url or ""),
                staging_mirror_state="unprovisioned",
                unprovisioned_reason=u_reason,
                missing_env=u_env,
                missing_flags=u_flags,
                blocking_reasons=[u_reason],
            )

        with _hold_promotion_locks(
            f"plan:{site_id}:{plan_id}",
            f"site:{site_id}",
            f"site:{target_staging.id}",
        ):
            # Pre-validate plan state, hashes, evidence, risk, and detect sandbox artifacts under lock.
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                blocked = self.plans._gate(plan, base_sha256, work_sha256)
                if blocked is not None:
                    return blocked
                status_val = str(plan.get("status") or "")
                if status_val in _TERMINAL or plan.get("superseded_by"):
                    return fail_result(
                        "PlanNotDeployable",
                        "Planen är ersatt eller avslutad och kan inte skickas till staging.",
                        executed=False,
                        status=status_val,
                    )
                if status_val not in {"tests_passed", "staged", "staging_deployed"}:
                    return fail_result(
                        "TestsNotPassed",
                        "Kontrollerna måste passera (tests_passed) innan staging-deploy.",
                        executed=False,
                        plan_id=plan_id,
                        status=status_val,
                    )
                evidence = self.plans._require_current_evidence(plan)
                if evidence is not None:
                    return evidence
                is_high_risk = str(plan.get("risk") or "").lower() == "high"
                plan_kind = str(plan.get("kind") or "")
                plan_slug = str(plan.get("slug") or "")
                try:
                    root = workspace_root(self.data_dir, site_id, plan_id)
                except ReviewError as exc:
                    return fail_result(exc.error_class, exc.error_class, executed=False)

                code_ops = [e for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES]
                page_draft = _load_page_draft(root / "work")
                product_edits = _load_product_edits(root / "work")
                workspace_code_files = _collect_workspace_code_files(root / "work")
                if not code_ops and page_draft is None and product_edits is None:
                    return fail_result(
                        "NoChange",
                        "Arbetsytan saknar deployerbara kodfiler, sidutkast eller produktändringar.",
                        executed=False,
                        plan_id=plan_id,
                    )
                acc_gate = _check_acceptance_gate(
                    root,
                    work_sha256,
                    require_acceptance_criteria=require_acceptance_criteria,
                )
                if acc_gate is not None:
                    return acc_gate
                global_scope_components = _resolve_plan_global_scope_components(
                    root,
                    None,
                    changed_paths=[e[1] for e in code_ops],
                )

                existing_staging_page_id: int | None = None
                prior_stg_page_sha = ""
                prev_sd = plan.get("staging_deploy")
                if isinstance(prev_sd, dict) and prev_sd.get("staging_page_id"):
                    existing_staging_page_id = int(prev_sd["staging_page_id"])
                    prior_stg_page_sha = str(prev_sd.get("staging_page_after_sha256") or "").strip().lower()
                else:
                    for hist in reversed(list(plan.get("staging_history") or [])):
                        h_sd = hist.get("staging_deploy") if isinstance(hist, dict) else None
                        if isinstance(h_sd, dict) and h_sd.get("staging_page_id"):
                            existing_staging_page_id = int(h_sd["staging_page_id"])
                            break
                existing_prod_page_id_hint: int | None = None
                existing_dp_hint = plan.get("draft_page")
                if isinstance(existing_dp_hint, dict) and existing_dp_hint.get("id"):
                    existing_prod_page_id_hint = int(existing_dp_hint["id"])

                prior_stg_product_baselines: dict[str, str] = {}
                for src_sd in (
                    *[
                        h.get("staging_deploy")
                        for h in list(plan.get("staging_history") or [])
                        if isinstance(h, dict)
                    ],
                    prev_sd,
                ):
                    if not isinstance(src_sd, dict):
                        continue
                    for p_item in list(src_sd.get("product_results") or []):
                        if isinstance(p_item, dict) and p_item.get("product_id"):
                            p_key = str(p_item["product_id"])
                            base_hash = str(
                                p_item.get("baseline_before_fields_sha256")
                                or p_item.get("before_fields_sha256")
                                or ""
                            ).strip()
                            if base_hash and p_key not in prior_stg_product_baselines:
                                prior_stg_product_baselines[p_key] = base_hash

            # Pre-validate ALL artifacts BEFORE mutating any remote system!
            sanitized_page: dict[str, Any] | None = None
            if page_draft is not None:
                sanitized_page, draft_err = _prepare_sanitized_page_draft(page_draft, target_staging)
                if draft_err is not None:
                    return draft_err

            product_specs: list[dict[str, Any]] | None = None
            resolved_woo: Any = None
            commercial_price_changes: list[dict[str, Any]] = []
            if product_edits is not None:
                from ecom_ops.wp_ops.woo_dev_engine import analyze_product_edits_coverage

                product_specs, prod_val_err = _validate_product_edits(
                    product_edits, workspace_files=workspace_code_files
                )
                if prod_val_err is not None:
                    return prod_val_err
                prod_cov = analyze_product_edits_coverage(
                    product_edits, workspace_files=workspace_code_files
                )
                commercial_price_changes = list(prod_cov.get("commercial_price_entries") or [])
                if product_specs:
                    try:
                        resolved_woo = self._woo_for(target_staging, override=woo_client)
                    except DirectWritePolicyError as exc:
                        return fail_result(
                            "SiteClientMismatch",
                            str(exc),
                            executed=False,
                            site_id=target_staging.id,
                        )
                    if resolved_woo is None:
                        return fail_result(
                            "StagingWooCredentialsMissing",
                            f"WooCommerce-klient saknar isolerade nycklar för {target_staging.id} (WOO_SECRET_*).",
                            executed=False,
                            site_id=target_staging.id,
                        )

            # Validate staging safety gate BEFORE mutating staging!
            safety_verified = False
            safety_live_called = False
            if staging_safety_required():
                if stg_bc is None:
                    if not is_mock_mode():
                        u_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(
                            target_staging
                        )
                        return fail_result(
                            "StagingUnprovisioned",
                            u_msg,
                            executed=False,
                            live_calls=False,
                            site_id=site.id,
                            staging_site_id=target_staging.id,
                            staging_url=str(target_staging.canonical_url or ""),
                            staging_mirror_state="unprovisioned",
                            unprovisioned_reason=u_reason,
                            missing_env=u_env,
                            missing_flags=u_flags,
                            blocking_reasons=[u_reason],
                        )
                else:
                    safety_live_called = bool(stg_bc.is_live)
                    try:
                        safety = stg_bc.staging_safety()
                    except BridgeHostMismatch as exc:
                        return fail_result(
                            "BridgeHostMismatch",
                            str(exc)[:180],
                            executed=False,
                            staging_site_id=target_staging.id,
                            live_calls=stg_bc.is_live,
                        )
                    except BridgeError as exc:
                        err_code = str(exc.error_code or f"http_{exc.status}" or "bridge_error")[:60]
                        is_transport = exc.status == 0 or err_code == "transport_error"
                        reasons = (
                            ["bridge_safety_unavailable", err_code]
                            if is_transport
                            else ["bridge_safety_error", err_code]
                        )
                        detail_suffix = (
                            f" ({err_code}: {target_staging.canonical_url} ej nåbar via Bridge/DNS)"
                            if is_transport and target_staging.canonical_url
                            else f" ({err_code})"
                        )
                        return fail_result(
                            "StagingUnsafe",
                            f"Staging-säkerhetskontroll misslyckades{detail_suffix}.",
                            executed=False,
                            blocking_reasons=reasons,
                            staging_site_id=target_staging.id,
                            staging_url=str(target_staging.canonical_url or ""),
                            live_calls=stg_bc.is_live,
                        )
                    except Exception as exc:
                        return fail_result(
                            "StagingUnsafe",
                            f"Staging-säkerhetskontroll misslyckades ({type(exc).__name__}).",
                            executed=False,
                            blocking_reasons=["bridge_safety_error"],
                            staging_site_id=target_staging.id,
                            live_calls=stg_bc.is_live,
                        )
                    if not isinstance(safety, dict) or safety.get("safe_for_staging_deploy") is not True:
                        reasons = list((safety or {}).get("blocking_reasons") or ["staging_safety_failed"])
                        return fail_result(
                            "StagingUnsafe",
                            f"Staging-kopian {target_staging.id} saknar nödvändiga skydd: {', '.join(reasons)}",
                            executed=False,
                            blocking_reasons=reasons,
                            staging_safety=safety,
                            staging_site_id=target_staging.id,
                            live_calls=stg_bc.is_live,
                        )
                    safety_verified = True

            # Preflight entire product batch BEFORE any page/bridge dry-run or high-risk backup!
            preflight_products: list[dict[str, Any]] | None = None
            if product_edits is not None and product_specs:
                preflight_products, pf_err = self._preflight_product_edits(
                    target_site=target_staging,
                    specs=product_specs,
                    woo=resolved_woo,
                    require_staging_identity=False,
                    prior_baselines=prior_stg_product_baselines,
                )
                if pf_err is not None or preflight_products is None:
                    return pf_err

            # Preflight page draft BEFORE any high-risk backup or mutation!
            preflight_stg_page: dict[str, Any] | None = None
            prod_page_before_sha256 = ""
            prod_page_before_slug = ""
            if sanitized_page is not None:
                preflight_stg_page, pf_page_err = self._preflight_page_draft(
                    target_site=target_staging,
                    plan_id=plan_id,
                    draft_data=sanitized_page,
                    status=clean_page_status,
                    existing_page_id=existing_staging_page_id,
                    allow_prod_publish_flag=False,
                    allow_status_downgrade=allow_status_downgrade,
                    pinned_before_sha256=prior_stg_page_sha,
                    bridge_client=stg_bc if wp_client is None else None,
                )
                if pf_page_err is not None or preflight_stg_page is None:
                    return pf_page_err
                if bridge_client is None and _prod_site is not None and _prod_site.id != target_staging.id:
                    probe_prod_bc = self._bridge_for(_prod_site)
                    if (
                        probe_prod_bc is not None
                        and isinstance(probe_prod_bc, WpBridgeClient)
                        and probe_prod_bc is not stg_bc
                    ):
                        try:
                            probe_slug = str(sanitized_page.get("slug") or "")
                            probe_pid = existing_prod_page_id_hint or sanitized_page.get("target_page_id")
                            prod_dry = probe_prod_bc.pages_upsert(
                                slug=probe_slug,
                                title=sanitized_page["title"],
                                content=sanitized_page["gutenberg_body_only"],
                                status="draft",
                                page_id=probe_pid,
                                allow_prod_publish=False,
                                dry_run=True,
                            )
                            if (
                                sanitized_page.get("target_mode") == "review_copy"
                                and existing_prod_page_id_hint is None
                                and isinstance(prod_dry, dict)
                                and not bool(prod_dry.get("created", True))
                            ):
                                plan_suffix = re.sub(r"[^a-z0-9]", "", plan_id.lower())[-6:] or "copy"
                                probe_slug = f"{probe_slug[:60].strip('-') or 'page'}-review-{plan_suffix}"
                                prod_dry = probe_prod_bc.pages_upsert(
                                    slug=probe_slug,
                                    title=sanitized_page["title"],
                                    content=sanitized_page["gutenberg_body_only"],
                                    status="draft",
                                    page_id=None,
                                    allow_prod_publish=False,
                                    dry_run=True,
                                )
                            if isinstance(prod_dry, dict) and prod_dry.get("before_sha256"):
                                prod_page_before_sha256 = str(prod_dry["before_sha256"]).strip().lower()
                                prod_page_before_slug = str(prod_dry.get("slug") or probe_slug)
                        except Exception as exc:
                            _LOG.debug("Prod page baseline probe skipped (%s)", type(exc).__name__)

            hr_backup_id = ""
            if is_high_risk:
                hr_backup_id = self._record_high_risk_backup(
                    target_site=target_staging,
                    operation="deploy_to_staging",
                    plan_id=plan_id,
                    plan_kind=plan_kind,
                    plan_slug=plan_slug,
                    root=root,
                    code_ops=code_ops,
                    page_draft=sanitized_page,
                    product_edits=product_specs,
                    transport=transport_mode,
                    actor=actor,
                    metadata={
                        "source_site_id": site_id,
                        "base_sha256": base_sha256,
                        "work_sha256": work_sha256,
                    },
                )

            batch_id = f"dep-stg-{uuid.uuid4().hex[:12]}"
            artifact_kinds: list[str] = []
            change_ids: list[str] = []
            recorded_outcomes: list[dict[str, Any]] = []
            planned_items: list[dict[str, Any]] = []
            if code_ops:
                planned_items.append(
                    {"kind": "code", "target_ref": f"workspace:{plan_id}", "label": f"Kodfiler ({plan_id})"}
                )
            if sanitized_page is not None:
                p_ref = f"staging_page_deploy:{existing_staging_page_id or sanitized_page['slug']}"
                planned_items.append(
                    {
                        "kind": "page_draft",
                        "target_ref": p_ref,
                        "label": f"Sida {sanitized_page['title'] or sanitized_page['slug']}",
                    }
                )
            for pf_item in (preflight_products or []):
                p_pid = str(pf_item["pid"])
                planned_items.append(
                    {"kind": "product", "target_ref": f"product:{p_pid}", "label": f"Produkt #{p_pid}"}
                )
            primary_transport = ""
            canary_ok = True
            canary_results: list[dict[str, Any]] = []
            live_calls = safety_live_called
            staging_page_id: int | None = existing_staging_page_id
            staging_page_url = ""
            staging_page_status = ""
            staging_page_after_sha256 = ""

            # 1. Code files via DeployOrchestrator targeting target_staging
            if code_ops:
                dt_override = self._deploy_transport_for(target_staging, override=deploy_transport)
                code_res = self.orchestrator.deploy_workspace(
                    site_id,
                    plan_id,
                    actor=actor,
                    base_sha256=base_sha256,
                    work_sha256=work_sha256,
                    transport_mode=transport_mode,
                    bridge_client=stg_bc if transport_mode in {"auto", "bridge"} else None,
                    deploy_transport=dt_override,
                    health_check_fn=health_check_fn,
                    canary_paths=canary_paths,
                    target_site_override=target_staging,
                    category_override="staging_deploy",
                    batch_id=batch_id,
                    update_plan_status=False,
                    acquire_site_lock=False,
                    extra_metadata={
                        "source_site_id": site_id,
                        "staging_site_id": target_staging.id,
                        "stage": "staging_deploy",
                        "high_risk_warning": is_high_risk,
                        "high_risk_backup_change_id": hr_backup_id,
                    },
                )
                if not code_res.ok:
                    cdata = dict(code_res.data or {})
                    c_err_cls = str(cdata.get("error_class") or "CodeDeployFailed")
                    recorded_outcomes.append(
                        {
                            "kind": "code",
                            "target_ref": f"workspace:{plan_id}",
                            "label": f"Kodfiler ({plan_id})",
                            "status": "write_outcome_unknown"
                            if c_err_cls == "WriteOutcomeUnknown"
                            else "failed",
                            "change_id": str(cdata.get("change_id") or ""),
                            "error_class": c_err_cls,
                        }
                    )
                    return _attach_partial_state(
                        code_res,
                        change_ids,
                        live_calls=live_calls,
                        item_outcomes=_finalize_item_outcomes(planned_items, recorded_outcomes),
                        batch_id=batch_id,
                        target_site_id=target_staging.id,
                    )
                cdata = code_res.data or {}
                artifact_kinds.append("code")
                if cdata.get("change_id"):
                    change_ids.append(str(cdata["change_id"]))
                recorded_outcomes.append(
                    {
                        "kind": "code",
                        "target_ref": f"workspace:{plan_id}",
                        "label": f"Kodfiler ({plan_id})",
                        "status": "applied",
                        "change_id": str(cdata.get("change_id") or ""),
                        "error_class": "",
                    }
                )
                primary_transport = str(cdata.get("transport") or "bridge")
                canary_results = list(cdata.get("canary_results") or [])
                live_calls = live_calls or bool(cdata.get("live_calls"))

            # 2. work/page_draft.json -> upsert on staging (default status="publish" so humans can view live URL)
            if sanitized_page is not None:
                page_info, page_err = self._apply_page_draft(
                    target_site=target_staging,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    draft_data=sanitized_page,
                    status=clean_page_status,
                    actor=actor,
                    existing_page_id=existing_staging_page_id,
                    allow_prod_publish_flag=False,
                    category="staging_page_deploy",
                    parent_change_id=None,
                    bridge_client=stg_bc if wp_client is None else None,
                    wp_client=wp_client,
                    batch_id=batch_id,
                    allow_status_downgrade=allow_status_downgrade,
                    pinned_before_sha256=prior_stg_page_sha,
                    preflight_page=preflight_stg_page,
                )
                if page_err is not None or page_info is None:
                    pdata = dict((page_err.data or {}) if page_err is not None else {})
                    err_cid = str(pdata.get("change_id") or "").strip()
                    p_err_cls = str(pdata.get("error_class") or "PageUpsertFailed")
                    if err_cid and err_cid not in change_ids:
                        change_ids.append(err_cid)
                    recorded_outcomes.append(
                        {
                            "kind": "page_draft",
                            "target_ref": f"staging_page_deploy:{existing_staging_page_id or sanitized_page['slug']}",
                            "label": f"Sida {sanitized_page['title'] or sanitized_page['slug']}",
                            "status": "write_outcome_unknown"
                            if p_err_cls == "WriteOutcomeUnknown"
                            else "failed",
                            "change_id": err_cid,
                            "error_class": p_err_cls,
                        }
                    )
                    return _attach_partial_state(
                        page_err or fail_result("PageUpsertFailed", "Kunde inte skicka sida till staging."),
                        change_ids,
                        live_calls=live_calls,
                        item_outcomes=_finalize_item_outcomes(planned_items, recorded_outcomes),
                        batch_id=batch_id,
                        target_site_id=target_staging.id,
                    )
                artifact_kinds.append("page_draft")
                change_ids.append(str(page_info["change_id"]))
                recorded_outcomes.append(
                    {
                        "kind": "page_draft",
                        "target_ref": f"staging_page_deploy:{existing_staging_page_id or sanitized_page['slug']}",
                        "label": f"Sida {page_info['title'] or page_info['slug']}",
                        "status": "applied",
                        "change_id": str(page_info["change_id"]),
                        "error_class": "",
                    }
                )
                if not primary_transport:
                    primary_transport = str(page_info["transport"])
                staging_page_id = int(page_info["id"])
                staging_page_url = str(page_info["url"])
                staging_page_status = str(page_info["status"])
                staging_page_after_sha256 = str(page_info.get("after_sha256") or "")
                canary_ok = canary_ok and bool(page_info.get("canary_ok", True))
                if page_info.get("canary_results"):
                    canary_results.extend(list(page_info["canary_results"]))
                live_calls = live_calls or bool(page_info.get("live_calls"))

            # 3. work/product_edits.json -> apply on staging via strictly isolated woo_client_for_site
            product_results: list[dict[str, Any]] = []
            if product_edits is not None and product_specs:
                prod_rows, prod_err = self._apply_product_edits(
                    target_site=target_staging,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    raw_edits=product_edits,
                    actor=actor,
                    category="staging_product_deploy",
                    parent_change_id=None,
                    woo_client=woo_client,
                    specs=product_specs,
                    resolved_woo=resolved_woo,
                    batch_id=batch_id,
                    prior_baselines=prior_stg_product_baselines,
                    preflight_items=preflight_products,
                )
                seen_pids: set[str] = set()
                for row in prod_rows:
                    r_pid = str(row.get("product_id") or "")
                    seen_pids.add(r_pid)
                    live_calls = live_calls or bool(row.get("live_calls"))
                    r_vstat = str(row.get("verification_status") or "")
                    if r_vstat != "write_outcome_unknown":
                        change_ids.append(str(row["change_id"]))
                    recorded_outcomes.append(
                        {
                            "kind": "product",
                            "target_ref": f"product:{r_pid}",
                            "label": f"Produkt #{r_pid}",
                            "status": (
                                "applied"
                                if row.get("verified")
                                else ("write_outcome_unknown" if r_vstat == "write_outcome_unknown" else "failed")
                            ),
                            "change_id": str(row.get("change_id") or ""),
                            "error_class": ""
                            if row.get("verified")
                            else (r_vstat or "ProductVerificationFailed"),
                        }
                    )
                if prod_err is not None:
                    ed = dict(prod_err.data or {})
                    f_pid = str(ed.get("failed_product_id") or "").strip()
                    if f_pid and f_pid not in seen_pids:
                        recorded_outcomes.append(
                            {
                                "kind": "product",
                                "target_ref": f"product:{f_pid}",
                                "label": f"Produkt #{f_pid}",
                                "status": "write_outcome_unknown"
                                if ed.get("error_class") == "WriteOutcomeUnknown"
                                else "failed",
                                "change_id": str(ed.get("failed_change_id") or ""),
                                "error_class": str(ed.get("error_class") or "ProductUpdateFailed"),
                            }
                        )
                    return _attach_partial_state(
                        prod_err,
                        change_ids,
                        live_calls=live_calls,
                        item_outcomes=_finalize_item_outcomes(planned_items, recorded_outcomes),
                        batch_id=batch_id,
                        target_site_id=target_staging.id,
                    )
                artifact_kinds.append("product_edits")
                product_results = prod_rows
                if not primary_transport:
                    primary_transport = "woo_rest"

            primary_change_id = change_ids[0] if change_ids else ""
            preview_url = staging_page_url or target_staging.canonical_url
            stg_readback = _collect_bridge_readback_verification(
                target_staging,
                stg_bc,
                code_ops,
                component_kind=plan_kind,
                component_slug=plan_slug,
                page_after_sha256=staging_page_after_sha256,
                product_results=product_results,
            )
            now = self._now()
            staging_record = {
                "staging_site_id": target_staging.id,
                "work_sha256": work_sha256,
                "base_sha256": base_sha256,
                "batch_id": batch_id,
                "change_id": primary_change_id,
                "change_ids": change_ids,
                "product_results": product_results,
                "transport": primary_transport,
                "deployed_by": actor,
                "deployed_at": now.isoformat(),
                "preview_url": preview_url,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
                "artifact_kinds": artifact_kinds,
                "staging_page_id": staging_page_id,
                "staging_page_url": staging_page_url,
                "staging_page_status": staging_page_status,
                "staging_page_after_sha256": staging_page_after_sha256,
                "prod_page_before_sha256": prod_page_before_sha256,
                "prod_page_before_slug": prod_page_before_slug,
                "commercial_price_changes": commercial_price_changes,
                "global_scope_components": global_scope_components,
                "readback_verification": stg_readback,
                "safety_verified": safety_verified,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_backup_id,
            }

            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return _attach_partial_state(
                        fail_result("UnknownPlan", "Okänd plan.", executed=False),
                        change_ids,
                        live_calls=live_calls,
                    )
                if (
                    str(plan.get("work_sha256") or "") != work_sha256
                    or plan.get("superseded_by")
                    or str(plan.get("status") or "") in _TERMINAL
                ):
                    return _attach_partial_state(
                        fail_result(
                            "DigestMismatch",
                            "Arbetsytan ändrades under staging-deploy.",
                            executed=False,
                        ),
                        change_ids,
                        live_calls=live_calls,
                    )
                prev_sd_commit = plan.get("staging_deploy")
                if isinstance(prev_sd_commit, dict):
                    history = list(plan.get("staging_history") or [])
                    history.append(
                        {
                            "archived_at": now.isoformat(),
                            "reason": "redeployed_to_staging",
                            "staging_deploy": prev_sd_commit,
                            "staging_approval": plan.get("staging_approval"),
                        }
                    )
                    plan["staging_history"] = history[-20:]
                plan["staging_deploy"] = staging_record
                plan["staging_approval"] = None
                plan["status"] = "staging_deployed"
                plan["expires_at"] = (now + _STAGING_TTL).isoformat()
                self.plans._replace(plan)
                write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=actor,
            action="wp_staging_deploy",
            target="wp_sites",
            target_id=target_staging.id,
            success=True,
            details={
                "source_site_id": site_id,
                "staging_site_id": target_staging.id,
                "plan_id": plan_id,
                "batch_id": batch_id,
                "change_id": primary_change_id,
                "change_ids": change_ids,
                "work_sha256": work_sha256,
                "artifact_kinds": artifact_kinds,
                "transport": primary_transport,
                "canary_ok": canary_ok,
                "safety_verified": safety_verified,
                "live_calls": live_calls,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_backup_id,
            },
        )
        stg_msg = (
            f"Deployad till staging-kopian {target_staging.id} ({', '.join(artifact_kinds)}). "
            "Väntar på mänsklig granskning."
        )
        if is_high_risk and hr_backup_id:
            stg_msg += f" Varning (hög risk): extra förhandsbackup {hr_backup_id}."
        return ok_result(
            stg_msg,
            plan_id=plan_id,
            site_id=site_id,
            staging_site_id=target_staging.id,
            status="staging_deployed",
            staging_deploy=staging_record,
            batch_id=batch_id,
            change_id=primary_change_id,
            change_ids=change_ids,
            preview_url=preview_url,
            staging_page_url=staging_page_url,
            product_results=product_results,
            executed=True,
            live_calls=live_calls,
            high_risk_warning=is_high_risk,
            high_risk_backup_change_id=hr_backup_id,
        )

    @_lock_timeout_guard
    def approve_staging_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        work_sha256: str,
        actor: str,
        note: str = "",
        confirm_global_scope: bool = False,
    ) -> WpOpsResult:
        """Record human sign-off (Jonatan or Oscar) after inspecting staging mirror."""
        human_actor, denied = self._require_human_reviewer(
            actor,
            action="wp_staging_approve",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=False,
        )
        if denied is not None or human_actor is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)

        clean_note = " ".join(str(note or "").split())[:500]
        with _hold_promotion_locks(f"plan:{site_id}:{plan_id}"), self.plans._locks(site_id, plan_id):
            plan = self.plans._row(site_id, plan_id)
            if plan is None:
                return fail_result("UnknownPlan", "Okänd plan.", executed=False)
            blocked = self.plans._fresh(plan)
            if blocked is not None:
                return blocked
            if str(plan.get("status") or "") != "staging_deployed":
                return fail_result(
                    "StagingNotDeployed",
                    "Planen måste ha status 'staging_deployed' innan den kan godkännas.",
                    executed=False,
                    plan_id=plan_id,
                    status=plan.get("status"),
                )
            sd = plan.get("staging_deploy")
            if not isinstance(sd, dict):
                return fail_result(
                    "StagingNotDeployed",
                    "Planen saknar staging_deploy-post.",
                    executed=False,
                    plan_id=plan_id,
                )
            if (
                str(sd.get("work_sha256") or "") != work_sha256
                or str(plan.get("work_sha256") or "") != work_sha256
            ):
                return fail_result(
                    "DigestMismatch",
                    "Revisionens work_sha256 matchar inte det som deployats på staging.",
                    executed=False,
                    plan_id=plan_id,
                )
            if sd.get("canary_ok") is not True:
                return fail_result(
                    "StagingCanaryFailed",
                    "Kanarieproben på staging misslyckades — planen kan inte godkännas.",
                    executed=False,
                    plan_id=plan_id,
                )
            try:
                app_root = workspace_root(self.data_dir, site_id, plan_id)
                global_components = _resolve_plan_global_scope_components(app_root, plan)
            except ReviewError:
                global_components = list(sd.get("global_scope_components") or [])
            if global_components and not confirm_global_scope:
                return fail_result(
                    "GlobalScopeApprovalRequired",
                    (
                        "Arbetsytan innehåller globala butiksändringar som påverkar ALLA produkter ("
                        + ", ".join(str(g.get("path") or "") for g in global_components[:5])
                        + "). Godkänn uttryckligen med 'Godkänn globalt' i Telegram/chatten, i "
                        "Dashboard (kryssrutan 'Jag godkänner globala butiksändringar') eller med "
                        "CLI-flaggan --confirm-global-scope."
                    ),
                    executed=False,
                    plan_id=plan_id,
                    global_scope_components=global_components,
                )

            now = self._now()
            approval_record = {
                "staging_site_id": str(sd.get("staging_site_id") or ""),
                "staging_change_id": str(sd.get("change_id") or ""),
                "work_sha256": work_sha256,
                "approved_by": human_actor,
                "approved_at": now.isoformat(),
                "note": clean_note,
                "global_scope_confirmed": bool(confirm_global_scope),
            }
            plan["staging_approval"] = approval_record
            plan["status"] = "staging_approved"
            plan["expires_at"] = (now + _STAGING_TTL).isoformat()
            self.plans._replace(plan)
            write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=human_actor,
            action="wp_staging_approve",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={
                "plan_id": plan_id,
                "staging_site_id": approval_record["staging_site_id"],
                "staging_change_id": approval_record["staging_change_id"],
                "work_sha256": work_sha256,
                "approved_by": human_actor,
                "has_note": bool(clean_note),
                "global_scope_confirmed": bool(confirm_global_scope),
            },
        )
        return ok_result(
            f"Staging-granskning godkänd av {human_actor}. Redo för Oscars promovering till produktion.",
            plan_id=plan_id,
            site_id=site_id,
            status="staging_approved",
            staging_approval=approval_record,
            executed=False,
            live_calls=False,
        )

    @_lock_timeout_guard
    def reject_staging_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        work_sha256: str,
        actor: str,
        note: str = "",
        rollback: bool = False,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
    ) -> WpOpsResult:
        """Reject a staging deployment (Jonatan or Oscar) with optional Oscar staging rollback."""
        human_actor, denied = self._require_human_reviewer(
            actor,
            action="wp_staging_reject",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=bool(rollback),
        )
        if denied is not None or human_actor is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)

        clean_note = " ".join(str(note or "").split())[:500]
        staging_site_id = ""
        staging_change_id = ""
        staging_change_ids: list[str] = []

        with _hold_promotion_locks(f"plan:{site_id}:{plan_id}"):
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                blocked = self.plans._fresh(plan)
                if blocked is not None:
                    return blocked
                st = str(plan.get("status") or "")
                if st not in {"staging_deployed", "staging_approved"}:
                    return fail_result(
                        "StagingNotDeployed",
                        "Planen ligger inte i staging-granskning.",
                        executed=False,
                        plan_id=plan_id,
                        status=st,
                    )
                if str(plan.get("work_sha256") or "") != work_sha256:
                    return fail_result(
                        "DigestMismatch",
                        "Revisionens work_sha256 matchar inte planen.",
                        executed=False,
                        plan_id=plan_id,
                    )
                sd = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else None
                if sd is not None:
                    staging_site_id = str(sd.get("staging_site_id") or "")
                    staging_change_id = str(sd.get("change_id") or "")
                    raw_cids = sd.get("change_ids")
                    if isinstance(raw_cids, list):
                        staging_change_ids = [str(c) for c in raw_cids if str(c).strip()]
                    if not staging_change_ids and staging_change_id:
                        staging_change_ids = [staging_change_id]

            rollback_result: dict[str, Any] | None = None
            rollback_results: list[dict[str, Any]] = []
            if rollback and staging_site_id and staging_change_ids:
                from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

                rb_svc = ChangeRollbackService(data_dir=self.data_dir, registry_path=self.registry_path)
                stg_site_obj = site_by_id(
                    load_sites(self.registry_path, data_dir=self.data_dir), staging_site_id
                )
                resolved_bc = (
                    self._bridge_for(stg_site_obj, override=bridge_client)
                    if stg_site_obj is not None and (bridge_client is not None or self.bridge_factory is not None)
                    else bridge_client
                )
                resolved_wp = (
                    self._wp_for(stg_site_obj, override=wp_client)
                    if stg_site_obj is not None and (wp_client is not None or self.wp_client_factory is not None)
                    else wp_client
                )
                resolved_woo = (
                    self._woo_for(stg_site_obj, override=woo_client)
                    if stg_site_obj is not None and (woo_client is not None or self.woo_client_factory is not None)
                    else woo_client
                )
                for cid in reversed(staging_change_ids):
                    rec = self.ledger.get_change(staging_site_id, cid)
                    if rec is None:
                        return fail_result(
                            "UnknownChange",
                            f"Staging-ändring {cid} hittades inte i ChangeLedger.",
                            executed=bool(rollback_results),
                            partial_rollback_results=rollback_results,
                        )
                    if rec.get("status") == "rolled_back" or rec.get("rolled_back_by"):
                        rollback_results.append(
                            {
                                "change_id": cid,
                                "already_rolled_back": True,
                                "rollback_change_id": str(rec.get("rolled_back_by") or ""),
                                "live_calls": False,
                            }
                        )
                        continue
                    rb_res = rb_svc.execute_rollback(
                        staging_site_id,
                        cid,
                        actor=human_actor,
                        expected_before_sha256=str(rec["before_sha256"]),
                        bridge_client=resolved_bc,
                        deploy_transport=deploy_transport,
                        wp_client=resolved_wp,
                        woo_client=resolved_woo,
                    )
                    if not rb_res.ok:
                        if rollback_results:
                            err_data = dict(rb_res.data or {})
                            err_data["executed"] = True
                            err_data["partial_rollback_results"] = rollback_results
                            return WpOpsResult(False, rb_res.message, err_data)
                        return rb_res
                    rb_data = dict(rb_res.data or {})
                    rollback_results.append(rb_data)
                rollback_result = next(
                    (r for r in rollback_results if not r.get("already_rolled_back")),
                    rollback_results[0] if rollback_results else None,
                )
            rolled_back_executed = any(not r.get("already_rolled_back") for r in rollback_results)

            now = self._now()
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                prev_sd = plan.get("staging_deploy")
                prev_sa = plan.get("staging_approval")
                history = list(plan.get("staging_history") or [])
                history.append(
                    {
                        "rejected_at": now.isoformat(),
                        "rejected_by": human_actor,
                        "reason": "staging_rejected",
                        "note": clean_note,
                        "rolled_back": rolled_back_executed,
                        "rollback_change_id": (rollback_result or {}).get("rollback_change_id", ""),
                        "rollback_change_ids": [
                            str(r.get("rollback_change_id") or "")
                            for r in rollback_results
                            if r.get("rollback_change_id")
                        ],
                        "staging_deploy": prev_sd,
                        "staging_approval": prev_sa,
                    }
                )
                plan["staging_history"] = history[-20:]
                comments = list(plan.get("comments") or [])
                comment_text = f"[Staging avvisad] {clean_note}" if clean_note else "[Staging avvisad]"
                comments.append({"actor": human_actor, "at": now.isoformat(), "text": comment_text[:500]})
                plan["comments"] = comments
                plan["staging_deploy"] = None
                plan["staging_approval"] = None
                plan["status"] = "tests_passed"
                self.plans._replace(plan)
                write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=human_actor,
            action="wp_staging_reject",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={
                "plan_id": plan_id,
                "staging_site_id": staging_site_id,
                "staging_change_id": staging_change_id,
                "rolled_back": rolled_back_executed,
                "has_note": bool(clean_note),
            },
        )
        return ok_result(
            "Staging-ändring avvisad och återförd till 'tests_passed'.",
            plan_id=plan_id,
            site_id=site_id,
            status="tests_passed",
            rolled_back=rolled_back_executed,
            rollback=rollback_result,
            rollbacks=rollback_results,
            executed=rolled_back_executed,
            live_calls=any(bool(r.get("live_calls")) for r in rollback_results),
        )

    @_lock_timeout_guard
    def promote_to_production(
        self,
        site_id: str,
        plan_id: str,
        *,
        base_sha256: str,
        work_sha256: str,
        actor: str,
        transport_mode: str = "auto",
        publish_page: bool = False,
        allow_status_downgrade: bool = False,
        confirm_global_scope: bool = False,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
    ) -> WpOpsResult:
        """Promote a staging-deployed & human-approved ``wr-*`` to paired production (Oscar-only)."""
        if env_flag("AZOM_WP_DEPLOY_KILL"):
            return fail_result(
                "DeployKillSwitchActive",
                "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                executed=False,
            )

        denied = self._require(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_production_promote"
        )
        if denied is not None:
            return denied

        if not is_mock_mode() and not live_deploy_enabled():
            return fail_result(
                "LiveDeployDisabled",
                "Live-deploy är avstängd (kräver AZOM_WP_LIVE_DEPLOY_ENABLED=1 i processmiljön).",
                executed=False,
                live_calls=False,
            )

        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
        if site.environment != "production" or prod_site is None:
            return fail_result(
                "ProductionSiteRequired",
                f"Målet {site.id} är inte en produktionssajt.",
                executed=False,
                site_id=site.id,
            )
        if staging_site is None or not prod_site.staging_site_id:
            return fail_result(
                "StagingMirrorNotConfigured",
                f"Produktionssajten {prod_site.id} saknar kopplad staging-kopia (staging_site_id).",
                executed=False,
                site_id=prod_site.id,
            )
        isolated, iso_err, iso_msg = check_production_isolation(
            prod_site,
            staging_site,
            enforce_origin_separation=(not is_mock_mode()) or bool(publish_page),
        )
        if not isolated:
            return fail_result(
                iso_err,
                iso_msg,
                executed=False,
                site_id=prod_site.id,
                staging_site_id=staging_site.id,
                production_ready=prod_site.production_ready,
            )

        target_page_status = "draft"
        if publish_page:
            if not allow_prod_page_publish():
                return fail_result(
                    "ProdPagePublishDisabled",
                    "Direkt sidpublicering i produktion kräver AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1 i processmiljön.",
                    executed=False,
                    site_id=prod_site.id,
                    plan_id=plan_id,
                )
            target_page_status = "publish"

        with _hold_promotion_locks(
            f"plan:{site_id}:{plan_id}",
            f"site:{prod_site.id}",
            f"site:{staging_site.id}",
        ):
            # Strict staging-approval validation under lock before any production write.
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                partial_block = _promotion_partial_block(plan, plan_id=plan_id, site_id=prod_site.id)
                if partial_block is not None:
                    return partial_block
                blocked = self.plans._gate(plan, base_sha256, work_sha256)
                if blocked is not None:
                    return blocked
                evidence = self.plans._require_current_evidence(plan)
                if evidence is not None:
                    return evidence
                is_high_risk = str(plan.get("risk") or "").lower() == "high"
                plan_kind = str(plan.get("kind") or "")
                plan_slug = str(plan.get("slug") or "")
                gate_err = check_staging_approval(
                    plan,
                    expected_staging_site_id=staging_site.id,
                    work_sha256=work_sha256,
                )
                if gate_err is not None:
                    return fail_result(
                        gate_err[0],
                        gate_err[1],
                        executed=False,
                        plan_id=plan_id,
                        site_id=prod_site.id,
                        staging_site_id=staging_site.id,
                        status=plan.get("status"),
                    )
                sd = dict(plan["staging_deploy"])
                sa = dict(plan["staging_approval"])
                staging_product_identities = list(sd.get("product_results") or [])
                try:
                    root = workspace_root(self.data_dir, site_id, plan_id)
                except ReviewError as exc:
                    return fail_result(exc.error_class, exc.error_class, executed=False)
                code_ops = [e for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES]
                page_draft = _load_page_draft(root / "work")
                product_edits = _load_product_edits(root / "work")
                workspace_code_files = _collect_workspace_code_files(root / "work")
                if not code_ops and page_draft is None and product_edits is None:
                    return fail_result("NoChange", "Inga deployerbara ändringar i planen.", executed=False)
                global_scope_components = _resolve_plan_global_scope_components(
                    root,
                    plan,
                    changed_paths=[e[1] for e in code_ops],
                )
                if global_scope_components and not confirm_global_scope:
                    return fail_result(
                        "GlobalScopeApprovalRequired",
                        (
                            "Arbetsytan innehåller globala butiksändringar som påverkar ALLA produkter. "
                            "Promovera uttryckligen med 2-stegs knappen 'Bekräfta global prod' i "
                            "Telegram/chatten, i Dashboard (kryssrutan 'Jag godkänner globala "
                            "butiksändringar') eller med CLI-flaggan --confirm-global-scope."
                        ),
                        executed=False,
                        plan_id=plan_id,
                        site_id=prod_site.id,
                        global_scope_components=global_scope_components,
                    )
                existing_prod_page_id: int | None = None
                existing_dp = plan.get("draft_page")
                if isinstance(existing_dp, dict) and existing_dp.get("id"):
                    existing_prod_page_id = int(existing_dp["id"])

            # Pre-validate ALL artifacts BEFORE mutating production!
            sanitized_page: dict[str, Any] | None = None
            if page_draft is not None:
                sanitized_page, draft_err = _prepare_sanitized_page_draft(page_draft, prod_site)
                if draft_err is not None:
                    return draft_err

            product_specs: list[dict[str, Any]] | None = None
            resolved_woo: Any = None
            commercial_price_changes: list[dict[str, Any]] = []
            if product_edits is not None:
                from ecom_ops.wp_ops.woo_dev_engine import analyze_product_edits_coverage

                product_specs, prod_val_err = _validate_product_edits(
                    product_edits, workspace_files=workspace_code_files
                )
                if prod_val_err is not None:
                    return prod_val_err
                prod_cov = analyze_product_edits_coverage(
                    product_edits, workspace_files=workspace_code_files
                )
                commercial_price_changes = list(prod_cov.get("commercial_price_entries") or [])
                if product_specs:
                    try:
                        resolved_woo = self._woo_for(prod_site, override=woo_client)
                    except DirectWritePolicyError as exc:
                        return fail_result(
                            "SiteClientMismatch",
                            str(exc),
                            executed=False,
                            site_id=prod_site.id,
                        )
                    if resolved_woo is None:
                        return fail_result(
                            "WooCredentialsMissing",
                            f"WooCommerce-klient saknar nycklar för {prod_site.id} (WOO_SECRET_*).",
                            executed=False,
                            site_id=prod_site.id,
                        )

            staging_change_id = str(sd["change_id"])
            approved_by = str(sa["approved_by"])
            prod_bc = self._bridge_for(prod_site, override=bridge_client)

            # Live host pinning check before any production Bridge writes.
            health_live_called = False
            if not is_mock_mode() and prod_bc is not None and prod_bc.is_live:
                health_live_called = True
                try:
                    if accepts_kwarg(prod_bc.health, "require_host"):
                        prod_bc.health(require_host=True)
                    else:
                        raise BridgeHostMismatch(
                            "Bridge-klienten stöder inte värdpinning (require_host) — produktion skrivs inte."
                        )
                except BridgeHostMismatch as exc:
                    return fail_result(
                        "BridgeHostMismatch",
                        str(exc)[:180],
                        executed=False,
                        site_id=prod_site.id,
                        live_calls=True,
                    )
                except BridgeError as exc:
                    err_code = str(exc.error_code or "BridgeHealthCheckFailed")[:60]
                    return fail_result(
                        err_code,
                        f"Kunde inte verifiera produktionssajtens Bridge-värd ({err_code}).",
                        executed=False,
                        site_id=prod_site.id,
                        live_calls=True,
                    )
                except Exception as exc:
                    return fail_result(
                        "BridgeHealthCheckFailed",
                        f"Kunde inte verifiera produktionssajtens Bridge-värd ({type(exc).__name__}).",
                        executed=False,
                        site_id=prod_site.id,
                        live_calls=True,
                    )

            batch_id = f"dep-prod-{uuid.uuid4().hex[:12]}"
            artifact_kinds: list[str] = []
            prod_change_ids: list[str] = []
            recorded_prod_outcomes: list[dict[str, Any]] = []
            planned_prod_items: list[dict[str, Any]] = []
            primary_transport = ""
            canary_ok = True
            canary_results: list[dict[str, Any]] = []
            live_calls = health_live_called
            prod_page_id: int | None = existing_prod_page_id
            prod_page_url = ""
            prod_page_status = ""
            draft_page_record: dict[str, Any] | None = None

            hr_prod_backup_id = ""
            # Preflight entire product batch (identity, complete snapshots, drift) BEFORE any page/bridge call or production mutation!
            preflight_prod_items: list[dict[str, Any]] | None = None
            if product_edits is not None and product_specs:
                preflight_prod_items, pf_prod_err = self._preflight_product_edits(
                    target_site=prod_site,
                    specs=product_specs,
                    woo=resolved_woo,
                    require_staging_identity=True,
                    staging_identities=staging_product_identities,
                )
                if pf_prod_err is not None or preflight_prod_items is None:
                    return pf_prod_err

            # Preflight prod page draft (slug collision, status downgrade, expected_before_sha256 drift) BEFORE any production mutation!
            preflight_prod_page: dict[str, Any] | None = None
            if sanitized_page is not None:
                recorded_prod_sha = str(sd.get("prod_page_before_sha256") or "").strip().lower()
                recorded_prod_slug = str(sd.get("prod_page_before_slug") or "").strip()
                pinned_prod_sha = (
                    recorded_prod_sha
                    if (not recorded_prod_slug or recorded_prod_slug == sanitized_page["slug"] or sanitized_page.get("target_mode") == "review_copy")
                    else ""
                )
                preflight_prod_page, pf_prod_page_err = self._preflight_page_draft(
                    target_site=prod_site,
                    plan_id=plan_id,
                    draft_data=sanitized_page,
                    status=target_page_status,
                    existing_page_id=existing_prod_page_id,
                    allow_prod_publish_flag=(target_page_status == "publish"),
                    allow_status_downgrade=allow_status_downgrade,
                    pinned_before_sha256=pinned_prod_sha,
                    bridge_client=prod_bc if wp_client is None else None,
                )
                if pf_prod_page_err is not None or preflight_prod_page is None:
                    return pf_prod_page_err

            if code_ops:
                planned_prod_items.append(
                    {"kind": "code", "target_ref": f"workspace:{plan_id}", "label": f"Kodfiler ({plan_id})"}
                )
            if sanitized_page is not None:
                planned_prod_items.append(
                    {
                        "kind": "page_draft",
                        "target_ref": f"page_draft:{existing_prod_page_id or sanitized_page['slug']}",
                        "label": f"Sida {sanitized_page['title'] or sanitized_page['slug']}",
                    }
                )
            for pf_item in (preflight_prod_items or []):
                p_pid = str(pf_item["pid"])
                planned_prod_items.append(
                    {"kind": "product", "target_ref": f"product:{p_pid}", "label": f"Produkt #{p_pid}"}
                )

            if is_high_risk:
                hr_prod_backup_id = self._record_high_risk_backup(
                    target_site=prod_site,
                    operation="promote_to_prod",
                    plan_id=plan_id,
                    plan_kind=plan_kind,
                    plan_slug=plan_slug,
                    root=root,
                    code_ops=code_ops,
                    page_draft=sanitized_page,
                    product_edits=product_specs,
                    transport=transport_mode,
                    actor=actor,
                    metadata={
                        "staging_site_id": staging_site.id,
                        "staging_change_id": staging_change_id,
                        "base_sha256": base_sha256,
                        "work_sha256": work_sha256,
                    },
                )

            # 1. Code files via DeployOrchestrator targeting production (verifies prod drift vs base_sha256)
            if code_ops:
                dt_override = self._deploy_transport_for(prod_site, override=deploy_transport)
                code_res = self.orchestrator.deploy_workspace(
                    site_id,
                    plan_id,
                    actor=actor,
                    base_sha256=base_sha256,
                    work_sha256=work_sha256,
                    transport_mode=transport_mode,
                    bridge_client=prod_bc if transport_mode in {"auto", "bridge"} else None,
                    deploy_transport=dt_override,
                    health_check_fn=health_check_fn,
                    canary_paths=canary_paths,
                    parent_change_id=staging_change_id,
                    batch_id=batch_id,
                    update_plan_status=False,
                    confirm_global_scope=bool(confirm_global_scope),
                    allow_internal_promotion=True,
                    acquire_site_lock=False,
                    extra_metadata={
                        "promoted_from_staging_site_id": staging_site.id,
                        "staging_change_id": staging_change_id,
                        "staging_approved_by": approved_by,
                        "stage": "production_promote",
                        "high_risk_warning": is_high_risk,
                        "high_risk_backup_change_id": hr_prod_backup_id,
                    },
                )
                if not code_res.ok:
                    cdata = dict(code_res.data or {})
                    c_err_cls = str(cdata.get("error_class") or "CodeDeployFailed")
                    recorded_prod_outcomes.append(
                        {
                            "kind": "code",
                            "target_ref": f"workspace:{plan_id}",
                            "label": f"Kodfiler ({plan_id})",
                            "status": "write_outcome_unknown"
                            if c_err_cls == "WriteOutcomeUnknown"
                            else "failed",
                            "change_id": str(cdata.get("change_id") or ""),
                            "error_class": c_err_cls,
                        }
                    )
                    return self._fail_partial(
                        site_id,
                        plan_id,
                        code_res,
                        prod_change_ids,
                        live_calls=live_calls,
                        actor=actor,
                        item_outcomes=_finalize_item_outcomes(planned_prod_items, recorded_prod_outcomes),
                        batch_id=batch_id,
                        target_site_id=prod_site.id,
                    )
                cdata = code_res.data or {}
                artifact_kinds.append("code")
                if cdata.get("change_id"):
                    prod_change_ids.append(str(cdata["change_id"]))
                recorded_prod_outcomes.append(
                    {
                        "kind": "code",
                        "target_ref": f"workspace:{plan_id}",
                        "label": f"Kodfiler ({plan_id})",
                        "status": "applied",
                        "change_id": str(cdata.get("change_id") or ""),
                        "error_class": "",
                    }
                )
                primary_transport = str(cdata.get("transport") or "bridge")
                canary_results = list(cdata.get("canary_results") or [])
                live_calls = live_calls or bool(cdata.get("live_calls"))

            # 2. work/page_draft.json -> prod upsert (defaults strictly to draft!)
            if sanitized_page is not None:
                page_info, page_err = self._apply_page_draft(
                    target_site=prod_site,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    draft_data=sanitized_page,
                    status=target_page_status,
                    actor=actor,
                    existing_page_id=existing_prod_page_id,
                    allow_prod_publish_flag=(target_page_status == "publish"),
                    category="page_draft",
                    parent_change_id=staging_change_id,
                    bridge_client=prod_bc if wp_client is None else None,
                    wp_client=wp_client,
                    batch_id=batch_id,
                    allow_status_downgrade=allow_status_downgrade,
                    pinned_before_sha256=str((preflight_prod_page or {}).get("expected_before_sha256") or ""),
                    preflight_page=preflight_prod_page,
                )
                if page_err is not None or page_info is None:
                    pdata = dict((page_err.data or {}) if page_err is not None else {})
                    err_cid = str(pdata.get("change_id") or "").strip()
                    p_err_cls = str(pdata.get("error_class") or "PageUpsertFailed")
                    if err_cid and err_cid not in prod_change_ids:
                        prod_change_ids.append(err_cid)
                    recorded_prod_outcomes.append(
                        {
                            "kind": "page_draft",
                            "target_ref": f"page_draft:{existing_prod_page_id or sanitized_page['slug']}",
                            "label": f"Sida {sanitized_page['title'] or sanitized_page['slug']}",
                            "status": "write_outcome_unknown"
                            if p_err_cls == "WriteOutcomeUnknown"
                            else "failed",
                            "change_id": err_cid,
                            "error_class": p_err_cls,
                        }
                    )
                    return self._fail_partial(
                        site_id,
                        plan_id,
                        page_err or fail_result("PageUpsertFailed", "Kunde inte skicka sida till produktion."),
                        prod_change_ids,
                        live_calls=live_calls,
                        actor=actor,
                        item_outcomes=_finalize_item_outcomes(planned_prod_items, recorded_prod_outcomes),
                        batch_id=batch_id,
                        target_site_id=prod_site.id,
                    )
                artifact_kinds.append("page_draft")
                prod_change_ids.append(str(page_info["change_id"]))
                recorded_prod_outcomes.append(
                    {
                        "kind": "page_draft",
                        "target_ref": f"page_draft:{existing_prod_page_id or sanitized_page['slug']}",
                        "label": f"Sida {page_info['title'] or page_info['slug']}",
                        "status": "applied",
                        "change_id": str(page_info["change_id"]),
                        "error_class": "",
                    }
                )
                if not primary_transport:
                    primary_transport = str(page_info["transport"])
                prod_page_id = int(page_info["id"])
                prod_page_url = str(page_info["url"])
                prod_page_status = str(page_info["status"])
                canary_ok = canary_ok and bool(page_info.get("canary_ok", True))
                if page_info.get("canary_results"):
                    canary_results.extend(list(page_info["canary_results"]))
                live_calls = live_calls or bool(page_info.get("live_calls"))
                draft_page_record = {
                    "id": prod_page_id,
                    "slug": str(page_info["slug"]),
                    "title": str(page_info["title"]),
                    "status": prod_page_status,
                    "link": prod_page_url,
                    "edit_url": str(page_info["edit_url"]),
                    "pushed_at": self._now().isoformat(),
                    "pushed_by": actor,
                }

            # 3. work/product_edits.json -> prod WooCommerce update linked to staging_change_id
            product_results: list[dict[str, Any]] = []
            if product_edits is not None and product_specs:
                prod_rows, prod_err = self._apply_product_edits(
                    target_site=prod_site,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    raw_edits=product_edits,
                    actor=actor,
                    category="product",
                    parent_change_id=staging_change_id,
                    woo_client=woo_client,
                    specs=product_specs,
                    resolved_woo=resolved_woo,
                    batch_id=batch_id,
                    staging_identities=staging_product_identities,
                    preflight_items=preflight_prod_items,
                    require_staging_identity=True,
                )
                seen_prod_pids: set[str] = set()
                for row in prod_rows:
                    r_pid = str(row.get("product_id") or "")
                    seen_prod_pids.add(r_pid)
                    live_calls = live_calls or bool(row.get("live_calls"))
                    r_vstat = str(row.get("verification_status") or "")
                    if r_vstat != "write_outcome_unknown":
                        prod_change_ids.append(str(row["change_id"]))
                    recorded_prod_outcomes.append(
                        {
                            "kind": "product",
                            "target_ref": f"product:{r_pid}",
                            "label": f"Produkt #{r_pid}",
                            "status": (
                                "applied"
                                if row.get("verified")
                                else ("write_outcome_unknown" if r_vstat == "write_outcome_unknown" else "failed")
                            ),
                            "change_id": str(row.get("change_id") or ""),
                            "error_class": ""
                            if row.get("verified")
                            else (r_vstat or "ProductVerificationFailed"),
                        }
                    )
                if prod_err is not None:
                    ed = dict(prod_err.data or {})
                    f_pid = str(ed.get("failed_product_id") or "").strip()
                    if f_pid and f_pid not in seen_prod_pids:
                        recorded_prod_outcomes.append(
                            {
                                "kind": "product",
                                "target_ref": f"product:{f_pid}",
                                "label": f"Produkt #{f_pid}",
                                "status": "write_outcome_unknown"
                                if ed.get("error_class") == "WriteOutcomeUnknown"
                                else "failed",
                                "change_id": str(ed.get("failed_change_id") or ""),
                                "error_class": str(ed.get("error_class") or "ProductUpdateFailed"),
                            }
                        )
                    return self._fail_partial(
                        site_id,
                        plan_id,
                        prod_err,
                        prod_change_ids,
                        live_calls=live_calls,
                        actor=actor,
                        item_outcomes=_finalize_item_outcomes(planned_prod_items, recorded_prod_outcomes),
                        batch_id=batch_id,
                        target_site_id=prod_site.id,
                    )
                artifact_kinds.append("product_edits")
                product_results = prod_rows
                if not primary_transport:
                    primary_transport = "woo_rest"

            now = self._now()
            primary_prod_change_id = prod_change_ids[0] if prod_change_ids else ""
            prod_host = (urlparse(str(prod_site.canonical_url or "")).hostname or "").strip().lower()
            stg_host = (urlparse(str(staging_site.canonical_url or "")).hostname or "").strip().lower()
            shared_backup_host = bool(prod_host and stg_host and prod_host == stg_host)
            shared_backup_domain_warning = bool(
                sanitized_page is not None
                and shared_backup_host
                and target_page_status == "draft"
                and str(sd.get("staging_page_status") or "").strip().lower() == "publish"
            )
            prod_readback = _collect_bridge_readback_verification(
                prod_site,
                prod_bc,
                code_ops,
                component_kind=plan_kind,
                component_slug=plan_slug,
                page_after_sha256=str((draft_page_record or {}).get("after_sha256") or ""),
                product_results=product_results,
            )
            promotion_record = {
                "production_site_id": prod_site.id,
                "staging_site_id": staging_site.id,
                "staging_change_id": staging_change_id,
                "staging_approved_by": approved_by,
                "staging_approved_at": str(sa.get("approved_at") or ""),
                "batch_id": batch_id,
                "change_id": primary_prod_change_id,
                "change_ids": prod_change_ids,
                "product_results": product_results,
                "work_sha256": work_sha256,
                "base_sha256": base_sha256,
                "transport": primary_transport,
                "promoted_by": actor,
                "promoted_at": now.isoformat(),
                "artifact_kinds": artifact_kinds,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
                "prod_page_id": prod_page_id,
                "prod_page_url": prod_page_url,
                "prod_page_status": prod_page_status,
                "commercial_price_changes": commercial_price_changes,
                "global_scope_components": global_scope_components,
                "global_scope_confirmed": bool(confirm_global_scope),
                "readback_verification": prod_readback,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_prod_backup_id,
                "shared_backup_domain_warning": shared_backup_domain_warning,
            }

            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return _attach_partial_state(
                        fail_result("UnknownPlan", "Okänd plan.", executed=False),
                        prod_change_ids,
                        live_calls=live_calls,
                    )
                final_err: WpOpsResult | None = None
                if (
                    str(plan.get("status") or "") != "staging_approved"
                    or str(plan.get("work_sha256") or "") != work_sha256
                    or plan.get("superseded_by")
                ):
                    final_err = fail_result(
                        "StagingApprovalRequired",
                        "Planens status ändrades under produktionspromoveringen.",
                        executed=False,
                        plan_id=plan_id,
                        site_id=prod_site.id,
                        status=plan.get("status"),
                    )
                else:
                    final_gate = check_staging_approval(
                        plan,
                        expected_staging_site_id=staging_site.id,
                        work_sha256=work_sha256,
                    )
                    expires_at = effective_expires_at(plan)
                    if final_gate is not None:
                        final_err = fail_result(
                            final_gate[0],
                            final_gate[1],
                            executed=False,
                            plan_id=plan_id,
                            site_id=prod_site.id,
                            status=plan.get("status"),
                        )
                    elif expires_at is not None and self._now() >= expires_at:
                        final_err = fail_result(
                            "Expired",
                            "Staging-godkännandet löpte ut under produktionspromoveringen.",
                            executed=False,
                            plan_id=plan_id,
                            site_id=prod_site.id,
                            status=plan.get("status"),
                        )
                if final_err is not None:
                    return self._fail_partial(
                        site_id,
                        plan_id,
                        final_err,
                        prod_change_ids,
                        live_calls=live_calls,
                        actor=actor,
                        locked_plan=plan,
                    )
                plan["production_promotion"] = promotion_record
                if draft_page_record is not None:
                    plan["draft_page"] = draft_page_record
                plan["status"] = "deployed"
                self.plans._replace(plan)
                write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=actor,
            action="wp_production_promote",
            target="wp_sites",
            target_id=prod_site.id,
            success=True,
            details={
                "production_site_id": prod_site.id,
                "staging_site_id": staging_site.id,
                "plan_id": plan_id,
                "staging_change_id": staging_change_id,
                "batch_id": batch_id,
                "change_id": primary_prod_change_id,
                "change_ids": prod_change_ids,
                "staging_approved_by": approved_by,
                "work_sha256": work_sha256,
                "artifact_kinds": artifact_kinds,
                "transport": primary_transport,
                "prod_page_status": prod_page_status,
                "live_calls": live_calls,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_prod_backup_id,
                "shared_backup_domain_warning": shared_backup_domain_warning,
                "global_scope_confirmed": bool(confirm_global_scope),
            },
        )
        prod_msg = f"Promoverad till produktion {prod_site.id} ({', '.join(artifact_kinds)}, snapshot {primary_prod_change_id})."
        if is_high_risk and hr_prod_backup_id:
            prod_msg += f" Varning (hög risk): extra förhandsbackup {hr_prod_backup_id}."
        if shared_backup_domain_warning:
            prod_msg += (
                " OBS: produktion och staging delar backupdomän — sidan uppdaterades som "
                "status='draft' på samma instans (aktivera AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1 för att publicera vid promovering)."
            )
        return ok_result(
            prod_msg,
            plan_id=plan_id,
            site_id=prod_site.id,
            staging_site_id=staging_site.id,
            status="deployed",
            production_promotion=promotion_record,
            batch_id=batch_id,
            change_id=primary_prod_change_id,
            change_ids=prod_change_ids,
            prod_page_url=prod_page_url,
            prod_page_status=prod_page_status,
            product_results=product_results,
            executed=True,
            live_calls=live_calls,
            high_risk_warning=is_high_risk,
            high_risk_backup_change_id=hr_prod_backup_id,
            shared_backup_domain_warning=shared_backup_domain_warning,
        )

    def _record_high_risk_backup(
        self,
        *,
        target_site: Site,
        operation: str,
        plan_id: str,
        plan_kind: str,
        plan_slug: str,
        root: Path,
        code_ops: list[tuple[str, str, bytes | None, bool]],
        page_draft: dict[str, Any] | None,
        product_edits: list[dict[str, Any]] | None,
        transport: str,
        actor: str,
        metadata: dict[str, Any],
    ) -> str:
        """Record an immutable pre-execution backup snapshot before a high-risk deploy/promote."""
        file_entries: list[dict[str, Any]] | None = None
        before_files: dict[str, bytes] | None = None
        before_data: dict[str, Any] | None = None
        if code_ops:
            file_entries = []
            before_files = {}
            for op, rel, _new_bytes, _in_base in code_ops:
                mapped_op = "deleted" if op == "delete" else "updated"
                base_file = root / "base" / rel
                if base_file.is_file():
                    before_files[rel] = base_file.read_bytes()
                elif op != "delete":
                    mapped_op = "created"
                file_entries.append({"path": rel, "op": mapped_op})
        else:
            before_data = {
                "plan_id": plan_id,
                "target_site_id": target_site.id,
                "page_draft_slug": str((page_draft or {}).get("slug") or ""),
                "product_edits_count": len(product_edits or []),
            }
        row = record_high_risk_pre_backup(
            self.ledger,
            site_id=target_site.id,
            environment=target_site.environment,
            transport=str(transport or "auto"),
            actor=actor,
            operation=operation,
            plan_id=plan_id,
            target_ref=f"{plan_kind}/{plan_slug}" if plan_slug else "workspace",
            file_entries=file_entries,
            before_files=before_files,
            before_data=before_data,
            metadata=metadata,
        )
        return str(row["change_id"])

    def verify_deployment(
        self,
        site_id: str,
        plan_id: str,
        *,
        target: str = "auto",
        actor: str,
        bridge_client: Any = None,
        woo_client: Any = None,
        allow_cache_flush: bool = True,
    ) -> WpOpsResult:
        """Read-only post-deploy verification (Bridge health, canary funnel, HTTP page check, ledger)."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_verify_deployment")
        if denied is not None:
            return denied
        actor_obj = resolve_actor(actor)
        can_auto_flush = bool(
            allow_cache_flush
            and actor_obj.has(Permission.WP_OPS_ADMIN)
            and not env_flag("AZOM_WP_DEPLOY_KILL")
        )

        clean_pid = str(plan_id or "").strip()
        plan = self.plans.get(clean_pid, site_id=site_id) or self.plans.get(clean_pid)
        if not isinstance(plan, dict):
            return fail_result(
                "UnknownPlan",
                f"Okänd granskningsplan: {clean_pid}.",
                executed=False,
                plan_id=clean_pid,
                site_id=site_id,
            )
        owner_site_id = str(plan.get("site_id") or site_id or "").strip()
        site, prod_site, stg_site, pair_err = self._resolve_pair(owner_site_id)
        if pair_err is not None or site is None:
            return pair_err or fail_result("UnknownSite", "Okänd webbplats.", executed=False, site_id=owner_site_id)

        raw_target = str(target or "auto").strip().lower()
        plan_status = str(plan.get("status") or "").strip().lower()
        prod_prom = plan.get("production_promotion") if isinstance(plan.get("production_promotion"), dict) else {}
        stg_dep = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}
        if raw_target == "auto":
            if plan_status == "deployed" or bool(prod_prom):
                resolved_target = "production"
            elif bool(stg_dep) or plan_status in {"staging_deployed", "staging_approved"}:
                resolved_target = "staging"
            else:
                return fail_result(
                    "NotDeployedYet",
                    f"Planen {clean_pid} är ännu inte deployad till staging eller produktion (status={plan_status or '-'}).",
                    executed=False,
                    plan_id=clean_pid,
                    site_id=owner_site_id,
                    status=plan_status,
                )
        elif raw_target in {"production", "prod"}:
            if not prod_prom and plan_status != "deployed":
                return fail_result(
                    "NotDeployedYet",
                    f"Planen {clean_pid} är ännu inte promoverad till produktion (status={plan_status or '-'}).",
                    executed=False,
                    plan_id=clean_pid,
                    site_id=owner_site_id,
                    status=plan_status,
                )
            resolved_target = "production"
        elif raw_target in {"staging", "stg"}:
            if not stg_dep and plan_status not in {"staging_deployed", "staging_approved"}:
                return fail_result(
                    "NotDeployedYet",
                    f"Planen {clean_pid} är ännu inte deployad till staging (status={plan_status or '-'}).",
                    executed=False,
                    plan_id=clean_pid,
                    site_id=owner_site_id,
                    status=plan_status,
                )
            resolved_target = "staging"
        else:
            return fail_result(
                "InvalidToolArguments",
                f"Ogiltigt mål '{target}' för verify_deployment.",
                executed=False,
                plan_id=clean_pid,
                site_id=owner_site_id,
            )

        if resolved_target == "production":
            target_site = prod_site or site
            deploy_meta = prod_prom
            change_id = str(deploy_meta.get("change_id") or "")
            page_url = str(deploy_meta.get("prod_page_url") or "")
            page_status = str(deploy_meta.get("prod_page_status") or "")
            shared_warn = bool(deploy_meta.get("shared_backup_domain_warning"))
        else:
            target_site = stg_site or site
            deploy_meta = stg_dep
            change_id = str(deploy_meta.get("change_id") or "")
            page_url = str(deploy_meta.get("staging_page_url") or deploy_meta.get("preview_url") or "")
            page_status = str(deploy_meta.get("staging_page_status") or "")
            shared_warn = False
        batch_id = str(deploy_meta.get("batch_id") or "")
        all_change_ids = [
            str(cid).strip()
            for cid in (deploy_meta.get("change_ids") or ([change_id] if change_id else []))
            if str(cid).strip()
        ]
        if not change_id and all_change_ids:
            change_id = all_change_ids[0]
        artifact_kinds = [str(k) for k in (deploy_meta.get("artifact_kinds") or []) if str(k).strip()]

        issues: list[str] = []
        warnings: list[str] = []

        snapshot_recorded = False
        if all_change_ids:
            try:
                snapshot_recorded = all(
                    isinstance(
                        self.ledger.get_change(target_site.id, cid)
                        or self.ledger.get_change(owner_site_id, cid),
                        dict,
                    )
                    for cid in all_change_ids
                )
            except Exception as exc:
                _LOG.debug("Ledger lookup failed during verify_deployment: %s", type(exc).__name__)
        if not all_change_ids or not snapshot_recorded:
            warnings.append("Ingen verifierad rollback-snapshot hittades i Change Vault.")

        is_standalone = False
        try:
            ws = workspace_root(self.data_dir, owner_site_id, clean_pid)
            pd_data = _load_page_draft(ws)
            if isinstance(pd_data, dict):
                changed_paths = {
                    p.name
                    for p in (ws / "work").rglob("*")
                    if p.is_file()
                }
                is_standalone = changed_paths == {"page_draft.json"}
        except Exception as exc:
            _LOG.debug("Workspace page_draft inspection skipped: %s", type(exc).__name__)

        if shared_warn:
            warnings.append(
                "Produktion och staging delar backupdomän — kontrollera aktiv mall/sida separat."
            )

        bridge_ok: bool | None = None
        home_host = ""
        wp_version = str(target_site.wordpress_version or "")
        woo_version = str(target_site.woo_version or "")
        php_version = str(target_site.php_version or "")
        resolved_canaries = resolve_site_canary_paths(target_site)
        canary_paths_used: list[str] = list(resolved_canaries)
        canary_passed = 0
        canary_total = 0
        canary_failures: list[str] = []
        cache_flushed_and_retried = False
        cache_flush_recommended = False
        max_latency_ms = 0
        live_calls = not is_mock_mode()

        bc = self._bridge_for(target_site, bridge_client)
        if bc is not None:
            t0 = time.monotonic()
            try:
                h_res = bc.health()
                bridge_ok = bool(isinstance(h_res, dict) and h_res.get("ok") is True)
                if isinstance(h_res, dict):
                    home_host = str(h_res.get("home_host") or urlparse(target_site.canonical_url).hostname or "")
                    wp_version = str(
                        h_res.get("wordpress_version") or h_res.get("wp_version") or wp_version
                    )
                    woo_version = str(
                        h_res.get("woocommerce_version") or h_res.get("woo_version") or woo_version
                    )
                    php_version = str(h_res.get("php_version") or php_version)
                if bridge_ok is False:
                    issues.append("Bridge /health svarade inte OK.")
            except (BridgeError, BridgeHostMismatch, Exception) as exc:
                bridge_ok = False
                issues.append(f"Bridge /health fel: {type(exc).__name__}")
            max_latency_ms = max(max_latency_ms, int((time.monotonic() - t0) * 1000))

            def _run_canaries() -> tuple[int, int, list[str], list[str], list[str]]:
                c_res = bc.canary_probe(canary_paths=canary_paths_used)
                rows = list(c_res.get("canary_results") or []) if isinstance(c_res, dict) else []
                passed = 0
                failures: list[str] = []
                c_issues: list[str] = []
                c_warnings: list[str] = []
                seen_norm_paths: set[str] = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    c_path = str(row.get("path") or "/")
                    norm_path = c_path.strip().rstrip("/") or "/"
                    seen_norm_paths.add(norm_path)
                    c_status = int(row.get("status") or 0)
                    c_ok = bool(row.get("ok"))
                    c_fatal = bool(row.get("fatal_detected"))
                    if c_ok and not c_fatal and 200 <= c_status < 400:
                        passed += 1
                    else:
                        label = f"{c_path} ({c_status}{' fatal' if c_fatal else ''})"
                        failures.append(label)
                        if c_fatal or c_status >= 500 or c_status == 0:
                            c_issues.append(f"Kanarie fel på {label}.")
                        else:
                            c_warnings.append(f"Kanarie avvikelse på {label}.")
                for req_path in canary_paths_used:
                    req_norm = str(req_path or "/").strip().rstrip("/") or "/"
                    if req_norm not in seen_norm_paths:
                        failures.append(f"{req_path} (saknas)")
                        c_issues.append(f"Kanarie saknar svar för {req_path}.")
                total_expected = max(len(canary_paths_used), len(rows))
                return passed, total_expected, failures, c_issues, c_warnings

            t1 = time.monotonic()
            try:
                canary_passed, canary_total, canary_failures, c_issues, c_warnings = _run_canaries()
                if canary_total > 0 and canary_passed < canary_total:
                    if can_auto_flush and callable(getattr(bc, "flush_cache", None)):
                        try:
                            bc.flush_cache(scope="all")
                            cache_flushed_and_retried = True
                            r_pass, r_tot, r_fail, r_iss, r_warn = _run_canaries()
                            canary_passed = r_pass
                            canary_total = r_tot
                            canary_failures = r_fail
                            c_issues = r_iss
                            c_warnings = r_warn
                        except (BridgeError, BridgeHostMismatch, Exception) as flush_exc:
                            _LOG.debug(
                                "Post-deploy auto cache flush/reprobe skipped for %s: %s",
                                target_site.id,
                                type(flush_exc).__name__,
                            )
                    else:
                        cache_flush_recommended = True
                        warnings.append(
                            "Cachetömning rekommenderas vid kanarieavvikelse (kräver separat WP_OPS_ADMIN-åtgärd)."
                        )
                issues.extend(c_issues)
                warnings.extend(c_warnings)
            except (BridgeError, BridgeHostMismatch, Exception) as exc:
                warnings.append(f"Kanarie-probe ej körbar: {type(exc).__name__}")
            max_latency_ms = max(max_latency_ms, int((time.monotonic() - t1) * 1000))
        else:
            warnings.append("Bridge ej aktiverad/konfigurerad för målsajten.")

        page_http_status: int | None = None
        page_check_status = "none"
        marker_found: bool | None = None
        if page_url:
            if page_status == "draft":
                page_check_status = "draft_requires_login"
                warnings.append(
                    "Sidan ligger som utkast (status=draft) — kräver WP-inloggning för att visas publikt."
                )
            elif is_mock_mode():
                page_http_status = 200
                page_check_status = "ok"
            else:
                expected_host = (urlparse(target_site.canonical_url).hostname or "").strip().lower()
                target_parsed = urlparse(page_url)
                actual_host = (target_parsed.hostname or "").strip().lower()
                if target_parsed.scheme not in {"http", "https"} or not actual_host or (
                    expected_host and actual_host != expected_host
                ):
                    page_check_status = "host_mismatch"
                    warnings.append(
                        f"Sid-URL värd ({actual_host or '-'}) matchar inte {expected_host or target_site.id}."
                    )
                elif bc is None:
                    page_check_status = "bridge_unavailable"
                else:
                    raw_path = target_parsed.path or "/"
                    if not raw_path.startswith("/"):
                        raw_path = f"/{raw_path}"
                    page_path: str | None = raw_path
                    if target_parsed.query and raw_path == "/":
                        pd_meta = plan.get("page_draft") if isinstance(plan.get("page_draft"), dict) else {}
                        pd_slug = str(pd_meta.get("slug") or "").strip().strip("/")
                        if pd_slug and re.fullmatch(r"[A-Za-z0-9._-]{1,80}", pd_slug):
                            page_path = f"/{pd_slug}/"
                        else:
                            page_path = None
                            page_check_status = "query_url_skipped"
                    elif not re.fullmatch(
                        r"/(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?)?", raw_path
                    ):
                        page_path = None
                        page_check_status = "unprobeable_path"

                    if page_path is not None:
                        t2 = time.monotonic()
                        try:
                            p_res = bc.canary_probe(canary_paths=[page_path])
                            p_rows = (
                                list(p_res.get("canary_results") or [])
                                if isinstance(p_res, dict)
                                else []
                            )
                            p_row = p_rows[0] if p_rows and isinstance(p_rows[0], dict) else {}
                            p_status = int(p_row.get("status") or 0)
                            p_ok = bool(p_row.get("ok"))
                            p_fatal = bool(p_row.get("fatal_detected"))
                            page_http_status = p_status if p_status > 0 else None
                            if p_fatal:
                                page_check_status = "fatal_error"
                                issues.append("PHP fatal error upptäcktes på publicerad sida.")
                            elif p_ok and 200 <= p_status < 400:
                                page_check_status = "ok"
                            else:
                                page_check_status = f"http_{p_status}" if p_status else "fetch_error"
                                target_msg = (
                                    f"Publicerad sida svarade HTTP {p_status}."
                                    if p_status
                                    else "Kunde inte verifiera sid-URL via Bridge."
                                )
                                if p_status >= 400 or p_status == 0:
                                    issues.append(target_msg)
                                else:
                                    warnings.append(target_msg)
                        except (BridgeError, BridgeHostMismatch, Exception) as exc:
                            page_check_status = "fetch_error"
                            warnings.append(
                                f"Kunde inte verifiera sid-URL via Bridge: {type(exc).__name__}"
                            )
                        max_latency_ms = max(max_latency_ms, int((time.monotonic() - t2) * 1000))

        product_verification: dict[str, Any] | None = None
        expected_prod_rows = [
            r for r in (deploy_meta.get("product_results") or []) if isinstance(r, dict)
        ]
        if ("product_edits" in artifact_kinds or expected_prod_rows) and expected_prod_rows:
            prod_mismatches: list[str] = []
            checked_count = 0
            should_readback_woo = (
                woo_client is not None
                or self.woo_client_factory is not None
                or not is_mock_mode()
            )
            if should_readback_woo:
                try:
                    woo_ver = self._woo_for(target_site, override=woo_client)
                except DirectWritePolicyError as exc:
                    woo_ver = None
                    warnings.append(str(exc))
                if woo_ver is None:
                    warnings.append("WooCommerce-klient saknas för oberoende produktverifiering.")
                else:
                    for erow in expected_prod_rows:
                        pid = str(erow.get("product_id") or "").strip()
                        expected_after = erow.get("after_subset")
                        if not pid:
                            continue
                        if erow.get("verified") is False or not isinstance(expected_after, dict) or not expected_after:
                            m_msg = f"Produkt #{pid} saknar slutförd verifiering efter skrivning."
                            prod_mismatches.append(m_msg)
                            issues.append(m_msg)
                            checked_count += 1
                            continue
                        checked_count += 1
                        try:
                            actual_prod = woo_ver.get_product(pid)
                        except Exception as exc:
                            m_msg = f"Produkt #{pid} ej läsbar vid efterkontroll ({type(exc).__name__})."
                            prod_mismatches.append(m_msg)
                            issues.append(m_msg)
                            continue
                        bad_fields = verify_product_fields(expected_after, actual_prod)
                        if bad_fields:
                            m_msg = f"Produkt #{pid} avviker efter deploy ({', '.join(bad_fields)})."
                            prod_mismatches.append(m_msg)
                            issues.append(m_msg)
            else:
                for erow in expected_prod_rows:
                    checked_count += 1
                    if erow.get("verified") is False:
                        pid = str(erow.get("product_id") or "").strip()
                        m_msg = f"Produkt #{pid} saknar slutförd verifiering efter skrivning."
                        prod_mismatches.append(m_msg)
                        issues.append(m_msg)
            product_verification = {
                "checked_count": checked_count,
                "ok": len(prod_mismatches) == 0,
                "mismatches": prod_mismatches,
            }

        verdict = "failed" if issues else ("warn" if warnings else "passed")
        verified_at = self._now().isoformat()
        verification_stages = {
            "write_accepted": bool(all_change_ids),
            "change_persisted": bool(
                snapshot_recorded
                and (product_verification is None or product_verification.get("ok") is True)
            ),
            "result_verified": verdict == "passed",
        }
        ver_summary = {
            "verdict": verdict,
            "target": resolved_target,
            "target_site_id": target_site.id,
            "bridge_ok": bridge_ok,
            "canary_passed": canary_passed,
            "canary_total": canary_total,
            "cache_flushed_and_retried": cache_flushed_and_retried,
            "cache_flush_recommended": cache_flush_recommended,
            "page_status": page_status,
            "page_http_status": page_http_status,
            "page_check_status": page_check_status,
            "batch_id": batch_id,
            "change_id": change_id,
            "change_ids": all_change_ids,
            "snapshot_recorded": snapshot_recorded,
            "product_verification": product_verification,
            "verification_stages": verification_stages,
            "verified_at": verified_at,
            "verified_by": str(actor or ""),
        }
        try:
            fresh_plan = self.plans.get(clean_pid, site_id=owner_site_id)
            if isinstance(fresh_plan, dict):
                fresh_plan["last_post_deploy_verification"] = ver_summary
                self.plans._replace(fresh_plan)
                write_manifest(workspace_root(self.data_dir, owner_site_id, clean_pid), fresh_plan)
        except Exception as exc:
            _LOG.debug("Failed persisting last_post_deploy_verification: %s", type(exc).__name__)

        log_action(
            actor=actor,
            action="wp_verify_deployment",
            target="wp_sites",
            target_id=target_site.id,
            success=(verdict != "failed"),
            details={
                "plan_id": clean_pid,
                "target": resolved_target,
                "verdict": verdict,
                "canary_paths": canary_paths_used,
                "canary_passed": canary_passed,
                "canary_total": canary_total,
                "cache_flushed_and_retried": cache_flushed_and_retried,
                "page_http_status": page_http_status,
            },
        )
        msg = (
            f"Verifiering ({resolved_target} · {target_site.id}): {verdict}"
            + (f", kanarie {canary_passed}/{canary_total}" if canary_total else "")
            + (f", HTTP {page_http_status}" if page_http_status is not None else "")
            + "."
        )
        return WpOpsResult(
            ok=(verdict != "failed"),
            message=msg,
            data={
                "ok": verdict != "failed",
                "verdict": verdict,
                "target": resolved_target,
                "target_site_id": target_site.id,
                "plan_id": clean_pid,
                "site_id": owner_site_id,
                "plan_status": plan_status,
                "batch_id": batch_id,
                "change_id": change_id,
                "change_ids": all_change_ids,
                "snapshot_recorded": snapshot_recorded,
                "product_verification": product_verification,
                "verification_stages": verification_stages,
                "artifact_kinds": artifact_kinds,
                "bridge_ok": bridge_ok,
                "home_host": home_host,
                "wp_version": wp_version,
                "woo_version": woo_version,
                "php_version": php_version,
                "canary_paths": canary_paths_used,
                "canary_passed": canary_passed,
                "canary_total": canary_total,
                "canary_failures": canary_failures,
                "cache_flushed_and_retried": cache_flushed_and_retried,
                "cache_flush_recommended": cache_flush_recommended,
                "max_latency_ms": max_latency_ms,
                "page_url": page_url,
                "page_status": page_status,
                "page_http_status": page_http_status,
                "page_check_status": page_check_status,
                "marker_found": marker_found,
                "is_standalone_page_draft": is_standalone,
                "issues": issues,
                "warnings": warnings,
                "verified_at": verified_at,
                "verified_by": str(actor or ""),
                "live_calls": live_calls,
            },
        )


__all__ = ["StagingPromotionService"]
