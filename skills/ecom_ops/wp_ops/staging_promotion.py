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
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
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
from ecom_ops.wp_ops.commercial_validation import (
    CommercialValidationError,
    canonical_product_fields_sha256,
    deduplicate_and_check_product_specs,
    default_preserved_product_fields,
    parse_commercial_price,
    parse_stock_quantity,
    validate_commercial_change,
)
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
from ecom_ops.wp_ops.store import atomic_write_text
from ecom_ops.wp_ops.target_resolver import (
    resolve_page_target_mode,
    resolve_product_permalink,
    resolve_product_target,
    verify_target_content,
)
from ecom_ops.wp_ops.verification_policy import (
    MANUAL_ACCEPTANCE_CRITERIA,
    VERIFIABLE_ACCEPTANCE_CRITERIA,
    VerificationPolicyService,
    compute_evidence_digests,
    criterion_earliest_phase,
    load_trusted_criterion_reviews,
    normalize_sha256,
)


def _norm_url_path(raw: str) -> str:
    path = str(raw or "/").strip() or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    return path.rstrip("/") or "/"


def _html_has_login_markers(html: str) -> bool:
    low = html.lower()
    return (
        "wp-login.php" in low
        or 'id="loginform"' in low
        or "name=\"pwd\"" in low
        or 'type="password"' in low
    )


def _html_contains_snippet(html: str, snippet: str) -> bool:
    import html as html_lib

    def _norm(text: str) -> str:
        return " ".join(html_lib.unescape(str(text or "")).split()).lower()

    needle = _norm(snippet)
    return bool(needle) and needle in _norm(html)


def _site_currency_code(site: Site) -> str:
    return {"no": "NOK", "se": "SEK", "dk": "DKK", "fi": "EUR"}.get(
        str(site.resolved_market() or "").strip().lower(),
        "",
    )


REQUIRED_STAGING_ORDER_SCENARIOS: tuple[str, ...] = (
    "paid_order",
    "pending_payment",
    "failed_payment",
    "guest_order",
    "logged_in_customer",
    "invalid_order_key",
    "missing_order",
    "reload_idempotency",
    "mobile_layout",
)


def _validate_staging_order_confirmation(
    oc_res: Any,
    *,
    expected_work_sha256: str = "",
    expected_files: Mapping[str, str] | None = None,
    allow_builtin_fallback: bool = False,
) -> tuple[bool, str, list[str]]:
    """Fail-closed validation of the Bridge order-confirmation verdict.

    Every mandatory scenario, explicit observed verification, resolved template,
    current code/disk hash and verified cleanup is required. Missing fields block.
    """
    if not isinstance(oc_res, dict):
        return False, "order_confirmation_scenarios_failed", []
    if oc_res.get("installed_manifest_matched") is False or oc_res.get("manifest_mismatches"):
        raw_mm = oc_res.get("manifest_mismatches")
        mm_list = [str(x) for x in raw_mm] if isinstance(raw_mm, list) else []
        return False, "installed_manifest_mismatch", mm_list
    if oc_res.get("ok") is not True:
        if str(oc_res.get("reason") or "").strip() == "installed_manifest_mismatch":
            raw_mm = oc_res.get("manifest_mismatches")
            return False, "installed_manifest_mismatch", ([str(x) for x in raw_mm] if isinstance(raw_mm, list) else [])
        failed = oc_res.get("failed_scenarios")
        failed_list = list(failed) if isinstance(failed, list) else []
        return False, "order_confirmation_scenarios_failed", [str(x) for x in failed_list]
    if oc_res.get("observed_verification") is not True:
        return False, "order_confirmation_not_observed", []
    if oc_res.get("staging_verified") is not True:
        return False, "order_confirmation_not_observed", []
    if str(oc_res.get("environment") or "").strip().lower() == "production":
        return False, "staging_target_mismatch", []
    active_template = str(oc_res.get("active_template") or "").strip()
    template_kind = str(oc_res.get("template_kind") or "").strip()
    allowed_kinds = {"classic", "block", "builtin_fallback"} if allow_builtin_fallback else {"classic", "block"}
    if not active_template or template_kind not in allowed_kinds:
        return False, "order_confirmation_template_unresolved", []
    expected_sha = str(expected_work_sha256 or "").strip().lower()
    if expected_sha:
        got_sha = str(oc_res.get("work_sha256") or "").strip().lower()
        if not got_sha:
            return False, "order_confirmation_work_sha_missing", []
        if got_sha != expected_sha:
            return False, "order_confirmation_work_sha_mismatch", []
    if expected_files:
        installed_files = oc_res.get("installed_files")
        tree_sha = str(oc_res.get("installed_tree_sha256") or "").strip().lower()
        tpl_sha = str(oc_res.get("installed_template_sha256") or "").strip().lower()
        has_valid_hash = (len(tree_sha) == 64 and all(c in "0123456789abcdef" for c in tree_sha)) or (
            len(tpl_sha) == 64 and all(c in "0123456789abcdef" for c in tpl_sha)
        )
        if isinstance(installed_files, Mapping):
            norm_installed = {
                str(k).strip().lstrip("/").replace("\\", "/"): str(v).strip().lower()
                for k, v in installed_files.items()
            }
            mismatched: list[str] = []
            for rel, exp_sha in expected_files.items():
                norm_rel = str(rel).strip().lstrip("/").replace("\\", "/")
                clean_exp = str(exp_sha or "").strip().lower()
                if not norm_rel or not clean_exp:
                    continue
                got_file_sha = norm_installed.get(norm_rel)
                if got_file_sha is None:
                    suffix_hits = [v for k, v in norm_installed.items() if k.endswith("/" + norm_rel)]
                    if len(suffix_hits) == 1:
                        got_file_sha = suffix_hits[0]
                if got_file_sha != clean_exp:
                    mismatched.append(norm_rel)
            if mismatched:
                return False, "installed_manifest_mismatch", mismatched
        elif not (oc_res.get("installed_manifest_matched") is True and has_valid_hash):
            return False, "order_confirmation_installed_hash_missing", []
    scenarios_map = oc_res.get("scenarios")
    if not isinstance(scenarios_map, dict):
        return False, "order_confirmation_scenarios_failed", list(REQUIRED_STAGING_ORDER_SCENARIOS)
    missing = [sc for sc in REQUIRED_STAGING_ORDER_SCENARIOS if sc not in scenarios_map]
    if missing:
        return False, "order_confirmation_scenarios_failed", missing
    failed_observed: list[str] = []
    for sc_name in REQUIRED_STAGING_ORDER_SCENARIOS:
        sc_val = scenarios_map.get(sc_name)
        if not isinstance(sc_val, dict):
            failed_observed.append(sc_name)
            continue
        try:
            rendered_bytes = int(sc_val.get("rendered_bytes") or 0)
        except (TypeError, ValueError):
            rendered_bytes = 0
        if sc_val.get("ok") is not True or sc_val.get("observed") is not True or rendered_bytes <= 0:
            failed_observed.append(sc_name)
    if failed_observed:
        return False, "order_confirmation_scenarios_failed", failed_observed
    if "cleanup_verified" not in oc_res or "orphans_remaining" not in oc_res:
        return False, "synthetic_order_cleanup_incomplete", []
    try:
        orphans = int(oc_res.get("orphans_remaining") or 0)
    except (TypeError, ValueError):
        return False, "synthetic_order_cleanup_incomplete", []
    if oc_res.get("cleanup_verified") is not True or orphans != 0:
        return False, "synthetic_order_cleanup_incomplete", []
    if oc_res.get("mail_blocked") is not True or oc_res.get("payments_blocked") is not True:
        return False, "staging_isolation_not_enforced", []
    failed_tail = oc_res.get("failed_scenarios")
    if isinstance(failed_tail, list) and failed_tail:
        return False, "order_confirmation_scenarios_failed", [str(x) for x in failed_tail]
    return True, "", []


def _read_staging_render(
    site: Site,
    deploy: dict[str, Any],
    root: Path,
    *,
    mission_contract: dict[str, Any] | None = None,
    bridge_client: WpBridgeClient | None = None,
) -> dict[str, Any]:
    """Verify EVERY contracted target on the paired staging mirror (P0-3, P1-3, P1-5).

    Enforces independent verification per target via ``build_verification_manifest`` so a
    passing product check NEVER masks a missing order-confirmation or global CSS verification.
    """
    from ecom_ops.integrations.wp_live_preview import fetch_live_html, live_preview_enabled
    from ecom_ops.wp_ops.mission_contract import build_verification_manifest

    unavailable = {"ok": False, "unavailable_fixture": True}
    if deploy.get("staging_site_id") != site.id:
        return unavailable

    kinds = [str(k) for k in (deploy.get("artifact_kinds") or []) if str(k).strip()]
    product_rows = [
        item for item in list(deploy.get("product_results") or []) if isinstance(item, dict)
    ]
    mc = mission_contract if isinstance(mission_contract, dict) else {}
    code_ops = [e for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES] if (root / "work").is_dir() else []
    changed_paths = [e[1] for e in code_ops]
    draft = _load_page_draft(root / "work")
    manifest = build_verification_manifest(
        mission_contract=mc,
        deploy=deploy,
        changed_paths=changed_paths,
        has_page_draft=draft is not None,
        product_results=product_rows,
    )

    if is_mock_mode() or not live_preview_enabled():
        # In offline/test mode, if the mission requires order_confirmation AND a staging
        # bridge with staging_order_confirmation_test is NOT supplied, keep fail-closed unavailable
        # (preserving tests asserting unavailable_fixture without a live preview/fixture engine).
        return unavailable

    try:
        origin = urlparse(site.canonical_url)
    except ValueError:
        return unavailable
    if origin.scheme != "https" or not origin.netloc:
        return unavailable

    is_page_only = kinds == ["page_draft"] and not product_rows
    page_id = deploy.get("staging_page_id")
    try:
        target = urlparse(str(deploy.get("staging_page_url") or ""))
    except ValueError:
        target = urlparse("")
    page_path: str | None = None
    if (
        target.scheme == "https"
        and target.netloc == origin.netloc
        and target.path
        and not target.query
        and not target.fragment
    ):
        page_path = target.path

    # 1. Build target-specific HTTP render checks for pages, products, global CSS, checkout/cart.
    checks: list[dict[str, Any]] = []
    if "page_draft" in kinds or page_id:
        if page_path is None or not page_id:
            return unavailable
        expected_body = str((draft or {}).get("body_html") or "").strip()
        if is_page_only and not expected_body:
            return unavailable
        checks.append(
            {
                "path": page_path,
                "snippets": [expected_body] if expected_body else [],
                "fixture": f"staging_page_{page_id}",
                "target_id": str(page_id),
            }
        )

    for row in product_rows:
        pid = str(row.get("product_id") or "").strip()
        if not pid:
            continue
        after = row.get("after_subset") if isinstance(row.get("after_subset"), dict) else {}
        perm_info = resolve_product_permalink(
            {
                "slug": after.get("slug") or row.get("slug") or "",
                "permalink": row.get("permalink") or "",
                "url": row.get("url") or "",
                "product_url": row.get("product_url") or "",
            },
            site_canonical_url=site.canonical_url,
            fallback_slug=str(after.get("slug") or row.get("slug") or ""),
        )
        if perm_info.get("host_mismatch"):
            return {"ok": False, "reason": "staging_product_host_mismatch"}
        prod_path = str(row.get("permalink_path") or perm_info.get("path") or "").strip() or None
        if prod_path is None:
            return unavailable
        name = str(row.get("name") or after.get("name") or "").strip()
        checks.append(
            {
                "path": prod_path,
                "snippets": [name] if name else [],
                "fixture": f"staging_product_{pid}",
                "target_id": pid,
            }
        )

    # Contract product IDs when deploy product_rows were omitted (e.g. direct/template tests)
    if not product_rows:
        contract_ids = [str(t).strip() for t in (mc.get("target_ids") or []) if str(t).strip()]
        if contract_ids:
            edits = _load_product_edits(root / "work")
            specs = _extract_woo_product_updates(edits) if isinstance(edits, dict) else []
            by_id = {str(s.get("product_id") or ""): s for s in specs}
            for tid in contract_ids:
                spec = by_id.get(tid) or {}
                fields = spec.get("fields") if isinstance(spec.get("fields"), dict) else {}
                slug = str(fields.get("slug") or spec.get("expected_slug") or "").strip().strip("/")
                if not slug:
                    return unavailable
                name = str(fields.get("name") or spec.get("expected_name") or "").strip()
                checks.append(
                    {
                        "path": f"/product/{slug}/",
                        "snippets": [name] if name else [],
                        "fixture": f"staging_product_{tid}",
                        "target_id": tid,
                    }
                )

    # Global CSS requires checking affected store page types independently (Codex P0-3/Sec 12).
    if manifest.get("requires_global_css"):
        for g_path in ("/", "/shop/"):
            if not any(_norm_url_path(str(c["path"])) == _norm_url_path(g_path) for c in checks):
                checks.append(
                    {
                        "path": g_path,
                        "snippets": [],
                        "fixture": f"staging_global_css_{_norm_url_path(g_path).strip('/') or 'home'}",
                        "target_id": "",
                    }
                )

    # Fallback origin check only if no product/page/order_confirmation/global_css target exists.
    if not checks and not manifest.get("requires_order_confirmation"):
        if "product_edits" in kinds:
            return unavailable
        checks.append(
            {
                "path": "/",
                "snippets": [],
                "fixture": f"staging_origin_{origin.netloc}",
                "target_id": "",
            }
        )

    # 2. Order confirmation target MUST ALWAYS be verified independently (NEVER skipped by product checks!)
    fixture_ids: list[str] = []
    order_conf_result: dict[str, Any] | None = None
    expected_code_files: dict[str, str] = {
        rel: hashlib.sha256(new_bytes).hexdigest()
        for op, rel, new_bytes, _in_base in code_ops
        if op != "delete" and new_bytes is not None
    }
    if manifest.get("requires_order_confirmation"):
        if bridge_client is None or not callable(getattr(bridge_client, "staging_order_confirmation_test", None)):
            return unavailable
        try:
            oc_fn = bridge_client.staging_order_confirmation_test
            oc_kwargs: dict[str, Any] = {"work_sha256": str(deploy.get("work_sha256") or "")}
            try:
                sig_params = inspect.signature(oc_fn).parameters
                if expected_code_files and (
                    "expected_files" in sig_params
                    or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
                ):
                    oc_kwargs["expected_files"] = expected_code_files
            except (TypeError, ValueError):
                pass
            oc_res = oc_fn(**oc_kwargs)
        except BridgeError as exc:
            if exc.error_code in {"unavailable_fixture", "not_staging_environment"} or exc.status in {404, 503}:
                return unavailable
            return {
                "ok": False,
                "reason": exc.error_code or "staging_order_confirmation_failed",
                "target_results": {"order_confirmation": {"ok": False, "error": str(exc)[:180]}},
            }
        valid_oc, valid_reason, valid_failed = _validate_staging_order_confirmation(
            oc_res,
            expected_work_sha256=str(deploy.get("work_sha256") or ""),
            expected_files=expected_code_files or None,
        )
        if not valid_oc:
            return {
                "ok": False,
                "reason": valid_reason or "order_confirmation_scenarios_failed",
                "failed_scenarios": valid_failed,
                "target_results": {"order_confirmation": oc_res},
            }
        fixture_ids.append("staging_synthetic_order_confirmation")
        order_conf_result = oc_res

    html_parts: list[str] = []
    checked_targets: list[dict[str, str]] = []
    target_results: dict[str, Any] = {}
    if order_conf_result is not None:
        _mobile_entry = {}
        _sc_map = order_conf_result.get("scenarios")
        if isinstance(_sc_map, dict) and isinstance(_sc_map.get("mobile_layout"), dict):
            _mobile_entry = _sc_map.get("mobile_layout") or {}
        target_results["order_confirmation"] = {
            "ok": True,
            "active_template": order_conf_result.get("active_template"),
            "template_kind": order_conf_result.get("template_kind"),
            "scenarios_passed": len(REQUIRED_STAGING_ORDER_SCENARIOS),
            "scenarios_required": list(REQUIRED_STAGING_ORDER_SCENARIOS),
            "cleanup_verified": True,
            "work_sha256": str(order_conf_result.get("work_sha256") or ""),
            "mobile_visual_verified": bool(_mobile_entry.get("visual_verified") is True),
            "mobile_verification_method": str(
                _mobile_entry.get("verification_method") or "html_heuristic"
            ),
        }
    try:
        for check in checks:
            fetched = fetch_live_html(site, str(check["path"]), use_cache=False)
            final = urlparse(str(fetched.get("final_url") or ""))
            html = str(fetched.get("html") or "")
            if final.scheme != "https" or final.netloc != origin.netloc:
                return {"ok": False, "reason": "staging_target_mismatch"}
            if _norm_url_path(final.path) != _norm_url_path(str(check["path"])):
                return {"ok": False, "reason": "staging_target_redirect"}
            if fetched.get("status") != 200 or not html.strip():
                return {"ok": False, "reason": "staging_target_mismatch"}
            if "data-azom-sandbox-preview" in html or "azom-sandbox-preview" in html:
                return {"ok": False, "reason": "staging_body_mismatch"}
            if _html_has_login_markers(html):
                return {"ok": False, "reason": "staging_login_page"}
            for snippet in check["snippets"]:
                if snippet and not _html_contains_snippet(html, snippet):
                    return {"ok": False, "reason": "staging_body_mismatch"}
            html_parts.append(html)
            fixture_ids.append(str(check["fixture"]))
            checked_targets.append(
                {"path": str(check["path"]), "target_id": str(check["target_id"])}
            )
            t_key = str(check["fixture"])
            target_results[t_key] = {"ok": True, "path": str(check["path"])}
    except (ReviewError, OSError, ValueError, RuntimeError):
        return unavailable
    target_ids = [t["target_id"] for t in checked_targets if t["target_id"]]
    return {
        "ok": True,
        "fixture_ids": fixture_ids,
        "target_ids": target_ids,
        "checked_targets": checked_targets,
        "verification_manifest": manifest,
        "target_results": target_results,
        "order_confirmation": order_conf_result,
        "render_sha256": hashlib.sha256("\n".join(html_parts).encode("utf-8")).hexdigest(),
    }


def _staging_observation_path(ws_root: Path) -> Path:
    return Path(ws_root).resolve() / "staging_observation.json"


def _canonical_observation_sha(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "observation_sha256"}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _write_staging_observation(ws_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    target = _staging_observation_path(ws_root)
    base = Path(ws_root).resolve()
    if base not in target.parents or target.is_symlink():
        raise ReviewError("PathRejected")
    doc = {k: v for k, v in payload.items() if k != "observation_sha256"}
    doc["observation_sha256"] = _canonical_observation_sha(doc)
    atomic_write_text(target, json.dumps(doc, ensure_ascii=False, indent=2))
    return doc


def _load_staging_observation(
    ws_root: Path,
    *,
    work_sha256: str = "",
    staging_change_id: str = "",
    staging_site_id: str = "",
) -> tuple[dict[str, Any] | None, str]:
    target = _staging_observation_path(ws_root)
    base = Path(ws_root).resolve()
    if base not in target.parents or target.is_symlink() or not target.is_file():
        return None, "missing_staging_observation"
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "corrupt_staging_observation"
    if not isinstance(raw, dict):
        return None, "invalid_staging_observation"
    exp_sha = str(raw.get("observation_sha256") or "").strip()
    if not exp_sha or _canonical_observation_sha(raw) != exp_sha:
        return None, "tampered_staging_observation"
    if not is_mock_mode() and raw.get("source_mode") != "live":
        return None, "staging_observation_wrong_environment"
    if work_sha256 and normalize_sha256(raw.get("work_sha256")) != normalize_sha256(work_sha256):
        return None, "staging_observation_stale_work_sha"
    if staging_change_id and str(raw.get("staging_change_id") or "").strip() != staging_change_id:
        return None, "staging_observation_change_mismatch"
    if staging_site_id and str(raw.get("staging_site_id") or "").strip() != staging_site_id:
        return None, "staging_observation_site_mismatch"
    return raw, ""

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


def _extract_woo_product_updates(
    raw_edits: dict[str, Any],
    *,
    currency: str = "",
) -> list[dict[str, Any]]:
    """Normalize and strictly validate ``work/product_edits.json`` into WooCommerce REST specs."""
    rows: list[dict[str, Any]] = []
    if isinstance(raw_edits.get("products"), list):
        candidates = [item for item in raw_edits["products"] if isinstance(item, dict)]
    else:
        candidates = [raw_edits]
    root_allow_zero = bool(raw_edits.get("allow_zero_price", False))
    root_confirm_large = bool(raw_edits.get("confirm_large_price_change", False))
    for item in candidates:
        item_allow_zero = bool(item.get("allow_zero_price", root_allow_zero))
        item_confirm_large = bool(item.get("confirm_large_price_change", root_confirm_large))
        fields: dict[str, Any] = {}
        if item.get("name") is not None:
            fields["name"] = str(item["name"])
        elif item.get("title") is not None:
            fields["name"] = str(item["title"])
        if item.get("description") is not None:
            fields["description"] = str(item["description"])
        if item.get("short_description") is not None:
            fields["short_description"] = str(item["short_description"])
        if "regular_price" in item and item.get("regular_price") is not None:
            _, norm_reg = parse_commercial_price(
                item["regular_price"],
                field_name="regular_price",
                currency=currency,
                allow_empty=False,
                allow_zero=item_allow_zero,
            )
            fields["regular_price"] = norm_reg
        if "sale_price" in item and item.get("sale_price") is not None:
            _, norm_sale = parse_commercial_price(
                item["sale_price"],
                field_name="sale_price",
                currency=currency,
                allow_empty=True,
                allow_zero=item_allow_zero,
            )
            fields["sale_price"] = norm_sale
        if "stock_quantity" in item and item.get("stock_quantity") is not None:
            fields["stock_quantity"] = parse_stock_quantity(item["stock_quantity"])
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
                "allow_zero_price": item_allow_zero,
                "confirm_large_price_change": item_confirm_large,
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
    currency: str = "",
) -> tuple[list[dict[str, Any]] | None, WpOpsResult | None]:
    """Validate PII, deploy-coverage, commercial price clarity, and duplicate conflicts before mutation."""
    from ecom_ops.wp_ops.woo_dev_engine import analyze_product_edits_coverage

    if contains_real_pii(raw_edits):
        return None, fail_result(
            "RealPiiRefused",
            "Produktändringarna innehåller riktig kunddata/PII och nekas.",
            executed=False,
        )
    try:
        specs = _extract_woo_product_updates(raw_edits, currency=currency)
        if specs:
            specs = deduplicate_and_check_product_specs(specs)
    except CommercialValidationError as exc:
        err_cls = "InvalidProductEdits" if exc.error_class == "InvalidStockQuantity" else exc.error_class
        return None, fail_result(
            err_cls,
            exc.message,
            executed=False,
            field=exc.field,
            validation_error_class=exc.error_class,
        )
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


def _normalize_page_for_verify(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        return {}
    out = dict(obj)
    for k in ("title", "content"):
        v = obj.get(k)
        if isinstance(v, dict):
            out[k] = str(v.get("raw") if v.get("raw") is not None else v.get("rendered", ""))
    if "page_template" not in out and "template" in out:
        out["page_template"] = str(out.get("template") or "")
    if "page_id" not in out and "id" in out:
        out["page_id"] = out.get("id")
    return out


def _compare_preserved_fields(
    preserved_snapshot: dict[str, Any] | None,
    expected_after: dict[str, Any] | None,
    actual_prod: dict[str, Any],
) -> list[str]:
    if not isinstance(preserved_snapshot, dict) or not preserved_snapshot:
        return []
    edited_keys = set(expected_after.keys()) if isinstance(expected_after, dict) else set()
    drifts: list[str] = []
    for key, exp_val in preserved_snapshot.items():
        if key in edited_keys:
            continue
        act_val = actual_prod.get(key)
        if key in {"regular_price", "sale_price"}:
            exp_s = str(exp_val if exp_val is not None else "").strip()
            act_s = str(act_val if act_val is not None else "").strip()
            if exp_s == act_s:
                continue
            try:
                if exp_s and act_s and (
                    parse_commercial_price(exp_s, allow_empty=True, allow_zero=True)[0]
                    == parse_commercial_price(act_s, allow_empty=True, allow_zero=True)[0]
                ):
                    continue
            except CommercialValidationError:
                pass
            drifts.append(f"{key} ({exp_s!r} -> {act_s!r})")
        elif key == "stock_quantity":
            if exp_val == act_val or (exp_val is None and act_val in (None, "")):
                continue
            if str(exp_val).strip() == str(act_val if act_val is not None else "").strip():
                continue
            drifts.append(f"{key} ({exp_val!r} -> {act_val!r})")
        else:
            exp_s = str(exp_val if exp_val is not None else "").strip()
            act_s = str(act_val if act_val is not None else "").strip()
            if exp_s != act_s:
                drifts.append(f"{key} ({exp_s!r} -> {act_s!r})")
    return drifts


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
    require_acceptance_criteria: bool | None = None,
    environment: str = "staging",
    plan_row: dict[str, Any] | None = None,
) -> WpOpsResult | None:
    """Enforce server-side acceptance criteria, profile floor, and evidence-digest coherence."""
    gate = VerificationPolicyService.check_promotion_gate(
        root,
        work_sha256,
        require_acceptance_criteria=require_acceptance_criteria,
        environment=environment,
        plan_row=plan_row,
    )
    if gate is None:
        return None
    err_cls = str(gate.get("error_class") or "AcceptanceCriteriaUnmet")
    msg = str(gate.get("message") or "Alla acceptanskriterier är inte uppfyllda ännu.")
    extra = {k: v for k, v in gate.items() if k not in {"error_class", "message"}}
    return fail_result(err_cls, msg, executed=False, **extra)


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


_MOCK_BRIDGE_CLIENTS: dict[tuple[str, str], WpBridgeClient] = {}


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
        if is_mock_mode():
            if _is_monkeypatched(
                bridge_client_for_site,
                "ecom_ops.integrations.wp.bridge_client",
                "bridge_client_for_site",
            ):
                return bridge_client_for_site(site)
            key = (str(self.data_dir.resolve()), str(site.id or ""))
            cached = _MOCK_BRIDGE_CLIENTS.get(key)
            if cached is None:
                cached = bridge_client_for_site(site)
                if cached is not None:
                    _MOCK_BRIDGE_CLIENTS[key] = cached
            return cached
        if bridge_enabled():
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
        wp_client: Any = None,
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
            resolved_pid = target_pid
            if target_mode == "update_existing" and not resolved_pid:
                if wp_client is not None and callable(getattr(wp_client, "list_pages", None)):
                    try:
                        matched_pages = wp_client.list_pages(slug=effective_slug, per_page=5) or []
                        for mp in matched_pages:
                            mp_id = int(getattr(mp, "id", None) or (mp.get("id") if isinstance(mp, dict) else 0) or 0)
                            if mp_id > 0:
                                resolved_pid = mp_id
                                break
                    except Exception as exc:
                        _LOG.debug("WP REST update_existing slug lookup failed: %s", type(exc).__name__)
                if not resolved_pid:
                    return None, fail_result(
                        "PageNotFound",
                        f"Målsida '/{effective_slug}/' hittades inte på {target_site.id} för target_mode='update_existing'.",
                        executed=False,
                        live_calls=not is_mock_mode(),
                    )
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
                "target_page_id": resolved_pid,
                "action": "update" if resolved_pid else "create",
                "mode": "update_only" if resolved_pid else "upsert",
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

        mode_err = resolve_page_target_mode(
            target_mode=target_mode,
            action=action,
            existing_page_id=existing_page_id,
            found_pid=found_pid,
            before_status=before_status,
            effective_slug=effective_slug,
            site_id=target_site.id,
            requested_page_id=int(target_pid) if target_pid else None,
            current_before_sha=current_before_sha,
        )
        if mode_err is not None:
            err_cls, err_msg = mode_err
            extra_kw: dict[str, Any] = {}
            if err_cls == "PageSlugConflict":
                extra_kw = {
                    "existing_page_id": found_pid,
                    "existing_status": before_status,
                    "before_sha256": current_before_sha,
                }
            return None, fail_result(
                err_cls,
                err_msg,
                executed=False,
                live_calls=bridge_client.is_live,
                **extra_kw,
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
                wp_client=wp_client,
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
        """Validate all products in a batch (resolution, complete snapshots, identity, commercial diff, drift) before writing."""
        live_calls = not is_mock_mode()
        ident_list = [row for row in (staging_identities or []) if isinstance(row, dict)]
        site_currency = _site_currency_code(target_site)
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

            resolved_identity, id_err = resolve_product_target(
                spec=spec,
                current_product=before_prod,
                site_id=target_site.id,
                pid=pid,
                staging_identities=ident_list,
                require_staging_identity=require_staging_identity,
            )
            if id_err is not None or resolved_identity is None:
                err_cls, err_msg = id_err or ("ProductIdentityMismatch", f"Produkt #{pid} identitetskontroll misslyckades.")
                return None, fail_result(
                    err_cls,
                    err_msg,
                    executed=False,
                    live_calls=live_calls,
                )

            actual_slug = str(resolved_identity["actual_slug"])
            actual_sku = str(resolved_identity["actual_sku"])
            stg_row = resolved_identity.get("staging_row")

            try:
                price_diff = validate_commercial_change(
                    before_product=before_prod,
                    proposed_fields=spec["fields"],
                    currency=site_currency,
                    allow_zero_price=bool(spec.get("allow_zero_price", False)),
                    confirm_large_price_change=bool(spec.get("confirm_large_price_change", False)),
                )
            except CommercialValidationError as exc:
                return None, fail_result(
                    exc.error_class,
                    exc.message,
                    executed=False,
                    field=exc.field,
                    live_calls=live_calls,
                )

            before_fields_sha256 = canonical_product_fields_sha256(before_prod, field_keys)
            preserve_keys = default_preserved_product_fields(field_keys)
            preserved_snapshot = {
                pk: before_prod.get(pk)
                for pk in preserve_keys
                if pk in before_prod and before_prod.get(pk) is not None
            }

            if require_staging_identity and isinstance(stg_row, dict):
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
                    "price_diff": price_diff,
                    "preserve_fields": list(preserve_keys),
                    "preserved_snapshot": preserved_snapshot,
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
        bridge_client: WpBridgeClient | None = None,
        batch_id: str | None = None,
        staging_identities: list[dict[str, Any]] | None = None,
        prior_baselines: dict[str, str] | None = None,
        preflight_items: list[dict[str, Any]] | None = None,
        require_staging_identity: bool = False,
    ) -> tuple[list[dict[str, Any]], WpOpsResult | None]:
        if specs is None and preflight_items is None:
            specs, val_err = _validate_product_edits(raw_edits, currency=_site_currency_code(target_site))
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
        bridge_caps: set[str] = set()
        if bridge_client is not None and not is_mock_mode() and callable(getattr(bridge_client, "health", None)):
            try:
                bh = bridge_client.health()
                if isinstance(bh, dict):
                    bridge_caps = {str(c) for c in (bh.get("capabilities") or []) if str(c)}
            except Exception:
                bridge_caps = set()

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
            price_diff = dict(item.get("price_diff") or {})
            preserve_fields = list(item.get("preserve_fields") or [])
            preserved_snapshot = dict(item.get("preserved_snapshot") or {})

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
                        "preserve_fields": preserve_fields,
                        "preserved_snapshot": preserved_snapshot,
                        "price_diff": price_diff,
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
            op_id = f"op-{change_id or uuid.uuid4().hex[:12]}"
            use_bridge_cas = bool(
                bridge_client is not None
                and callable(getattr(bridge_client, "conditional_update_product", None))
                and (
                    ("products_conditional_update" in bridge_caps)
                    or (
                        is_mock_mode()
                        and pid.isdigit()
                        and int(pid) in getattr(getattr(bridge_client, "transport", None), "products_store", {})
                    )
                )
            )
            try:
                has_sale_write = "sale_price" in spec["fields"] and str(spec["fields"].get("sale_price") or "").strip()
                if has_sale_write and not use_bridge_cas:
                    if not accepts_kwarg(woo.update_product, "allow_sale_price_write"):
                        return applied_rows, fail_result(
                            "SalePriceWriteUnsupported",
                            f"WooCommerce-klienten för {target_site.id} stöder inte uttrycklig kampanjprisskrivning "
                            "(allow_sale_price_write) — ingen ändring utfördes.",
                            executed=bool(applied_rows),
                            live_calls=live_calls,
                        )
                if use_bridge_cas and bridge_client is not None:
                    cas_res = bridge_client.conditional_update_product(
                        product_id=int(pid),
                        fields=spec["fields"],
                        expected_before_fields_sha256=before_fields_sha256,
                        operation_id=op_id,
                        expected_sku=actual_sku,
                        expected_name=str(spec.get("expected_name") or ""),
                        expected_slug=actual_slug,
                        allow_sale_price_write=bool(has_sale_write),
                        preserve_fields=preserve_fields,
                    )
                    if isinstance(cas_res, dict) and isinstance(cas_res.get("product"), dict):
                        readback_prod = dict(cas_res["product"])
                else:
                    # Immediate pre-write CAS check before WooCommerce write (P0-2)
                    try:
                        live_pre = woo.get_product(pid)
                    except Exception as pre_exc:
                        if change_id:
                            self.ledger.finalize_change(
                                target_site.id,
                                change_id,
                                status="write_failed",
                                verification_status="write_failed",
                                metadata_updates={"write_accepted": False, "error_class": type(pre_exc).__name__},
                            )
                        return applied_rows, fail_result(
                            "SnapshotFailed",
                            f"Kunde inte bekräfta produktens tillstånd före skrivning (#{pid}): {type(pre_exc).__name__}",
                            executed=bool(applied_rows),
                            failed_product_id=pid,
                            live_calls=live_calls,
                        )
                    live_pre_sha = canonical_product_fields_sha256(live_pre, field_keys)
                    if live_pre_sha != before_fields_sha256:
                        if change_id:
                            self.ledger.finalize_change(
                                target_site.id,
                                change_id,
                                status="write_failed",
                                verification_status="write_failed",
                                metadata_updates={
                                    "write_accepted": False,
                                    "error_class": "ProductConcurrentConflict",
                                    "actual_before_fields_sha256": live_pre_sha,
                                },
                            )
                        return applied_rows, fail_result(
                            "ProductConcurrentConflict",
                            (
                                f"Samtidig ändring upptäcktes på produkt #{pid} ({target_site.id}) mellan "
                                "förkontroll och skrivning — uppdateringen stoppades utan att skriva över data."
                            ),
                            executed=bool(applied_rows),
                            failed_product_id=pid,
                            expected_before_fields_sha256=before_fields_sha256,
                            actual_before_fields_sha256=live_pre_sha,
                            live_calls=live_calls,
                        )
                    write_kwargs: dict[str, Any] = {}
                    if has_sale_write:
                        write_kwargs["allow_sale_price_write"] = True
                    if accepts_kwarg(woo.update_product, "expected_before_fields_sha256"):
                        write_kwargs["expected_before_fields_sha256"] = before_fields_sha256
                    if accepts_kwarg(woo.update_product, "operation_id"):
                        write_kwargs["operation_id"] = op_id
                    woo.update_product(pid, spec["fields"], **write_kwargs)
            except BridgeError as bexc:
                err_c = str(bexc.error_code or "BridgeProductUpdateFailed")
                is_conflict = err_c in {"product_concurrent_conflict", "product_identity_mismatch", "operation_id_conflict"} or bexc.status == 409
                if is_conflict or is_definitive_write_rejection(bexc):
                    mapped_cls = "ProductConcurrentConflict" if err_c == "product_concurrent_conflict" else ("ProductIdentityMismatch" if err_c == "product_identity_mismatch" else err_c)
                    if change_id:
                        self.ledger.finalize_change(
                            target_site.id,
                            change_id,
                            status="write_failed",
                            verification_status="write_failed",
                            metadata_updates={"write_accepted": False, "error_class": mapped_cls},
                        )
                    return applied_rows, fail_result(
                        mapped_cls,
                        str(bexc)[:180],
                        executed=bool(applied_rows),
                        failed_product_id=pid,
                        failed_change_id=change_id,
                        live_calls=live_calls,
                    )
                if change_id:
                    self.ledger.finalize_change(
                        target_site.id,
                        change_id,
                        status="write_outcome_unknown",
                        after_data={"id": pid, "write_error": err_c},
                        verification_status="write_outcome_unknown",
                        metadata_updates={
                            "write_accepted": None,
                            "write_outcome_unknown": True,
                            "manual_review_required": True,
                            "rollback_required": True,
                            "error_class": err_c,
                        },
                    )
                return applied_rows, fail_result(
                    "WriteOutcomeUnknown",
                    f"Utfallet av villkorad Bridge-skrivning för produkt #{pid} är okänt ({err_c}). Change Vault-ID: {change_id}.",
                    executed=True,
                    change_id=change_id,
                    failed_product_id=pid,
                    failed_change_id=change_id,
                    verification_status="write_outcome_unknown",
                    rollback_required=True,
                    live_calls=live_calls,
                )
            except Exception as exc:
                if "Concurrent product conflict" in str(exc):
                    if change_id:
                        self.ledger.finalize_change(
                            target_site.id,
                            change_id,
                            status="write_failed",
                            verification_status="write_failed",
                            metadata_updates={"write_accepted": False, "error_class": "ProductConcurrentConflict"},
                        )
                    return applied_rows, fail_result(
                        "ProductConcurrentConflict",
                        str(exc)[:180],
                        executed=bool(applied_rows),
                        failed_product_id=pid,
                        failed_change_id=change_id,
                        live_calls=live_calls,
                    )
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

            if not reconciled_after_exc and readback_prod is None:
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
            elif not reconciled_after_exc and readback_prod is not None:
                rb_err = None
                rb_res = verify_independent_product_readback(
                    spec["fields"], readback_prod, readback_error=None
                )
            verified_src = readback_prod if isinstance(readback_prod, dict) and readback_prod else {}
            observed_after = (
                {k: verified_src.get(k) for k in field_keys}
                if verified_src
                else {"readback_error": "EmptyReadback" if reconciled_after_exc else (type(rb_err).__name__ if rb_err else "EmptyReadback")}
            )
            verified_slug = str(
                verified_src.get("slug") or spec["fields"].get("slug") or actual_slug
            ).strip().lower()
            perm_info = resolve_product_permalink(
                verified_src,
                site_canonical_url=target_site.canonical_url,
                fallback_slug=verified_slug,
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
                        "slug": verified_slug,
                        "previous_slug": actual_slug,
                        "permalink": perm_info.get("permalink") or "",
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
                "slug": verified_slug,
                "previous_slug": actual_slug,
                "permalink": str(perm_info.get("permalink") or ""),
                "permalink_path": str(perm_info.get("path") or ""),
                "permalink_host_mismatch": bool(perm_info.get("host_mismatch")),
                "sku": actual_sku,
                "name": str(verified_src.get("name") or before_prod.get("name") or pid),
                "fields": field_keys,
                "preserve_fields": preserve_fields,
                "preserved_snapshot": preserved_snapshot,
                "price_diff": price_diff,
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
        compare_parity: bool = False,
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

        from ecom_ops.wp_ops.status_report_sv import build_mission_status_report_sv

        active_plan_statuses_sv: list[dict[str, Any]] = []
        status_candidates = [
            row
            for row in [*pending_review, *ready_promote, *recent_deployed]
            if isinstance(row, dict)
        ]
        seen_status_pids: set[str] = set()
        for row in status_candidates:
            pid_s = str(row.get("plan_id") or "")
            if not pid_s or pid_s in seen_status_pids:
                continue
            seen_status_pids.add(pid_s)
            owner_s = str(row.get("site_id") or site.id)
            try:
                ws_s = workspace_root(self.data_dir, owner_s, pid_s)
            except ReviewError:
                ws_s = None
            pr_s = self.get_pending_reviews(owner_s, pid_s, actor=actor)
            active_plan_statuses_sv.append(
                build_mission_status_report_sv(
                    site_id=owner_s,
                    plan_id=pid_s,
                    plan_row=row,
                    ws_root=ws_s,
                    actor=actor,
                    pending_reviews_data=pr_s.data if pr_s.ok and isinstance(pr_s.data, dict) else None,
                    site_env=site.environment,
                    mock_mode=mock_mode,
                )
            )
            if len(active_plan_statuses_sv) >= 5:
                break

        environment_parity: dict[str, Any] | None = None
        if compare_parity and prod_site is not None and staging_site is not None:
            environment_parity = self._build_environment_parity(
                prod_site=prod_site,
                staging_site=staging_site,
                prod_bc=prod_bc,
                stg_bc=stg_bc,
                component_kind=clean_kind,
                component_slug=clean_slug,
            )
            if environment_parity.get("live_calls"):
                live_calls = True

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
            environment_parity=environment_parity,
            pending_staging_review=pending_review,
            ready_for_promotion=ready_promote,
            recent_deployed=recent_deployed,
            active_plan_statuses_sv=active_plan_statuses_sv,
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
        require_acceptance_criteria: bool | None = None,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
        post_deploy_probe: dict[str, Any] | None = None,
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
                from ecom_ops.wp_ops.mission_contract import has_dynamic_surface_page_draft_conflict

                plan_mc = plan.get("mission_contract") if isinstance(plan.get("mission_contract"), dict) else None
                explicit_mc = bool(plan_mc and not plan_mc.get("legacy_reconstructed"))
                changed_code_map = {
                    rel: data.decode("utf-8", errors="ignore")
                    for op, rel, data, _ex in code_ops
                    if op != "delete" and data is not None
                }
                if has_dynamic_surface_page_draft_conflict(
                    changed_code_map,
                    has_page_draft=True,
                    mission_contract=plan_mc,
                    is_explicit_contract=explicit_mc,
                ):
                    return fail_result(
                        "dynamic_surface_static_page_draft_conflict",
                        "Konflikt: work/page_draft.json kan inte skickas till staging för en dynamisk WooCommerce-yta; "
                        "spara den som artifacts/design_reference.json och leverera riktiga tema-/hookfiler.",
                        executed=False,
                        plan_id=plan_id,
                    )
                sanitized_page, draft_err = _prepare_sanitized_page_draft(page_draft, target_staging)
                if draft_err is not None:
                    return draft_err

            product_specs: list[dict[str, Any]] | None = None
            resolved_woo: Any = None
            commercial_price_changes: list[dict[str, Any]] = []
            if product_edits is not None:
                from ecom_ops.wp_ops.woo_dev_engine import analyze_product_edits_coverage

                product_specs, prod_val_err = _validate_product_edits(
                    product_edits,
                    workspace_files=workspace_code_files,
                    currency=_site_currency_code(target_staging),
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

            # Enforce server-side acceptance gate after mirror safety & preflight checks
            from ecom_ops.wp_ops.verification_policy import hold_workspace_verification_lock

            with hold_workspace_verification_lock(self.data_dir, site_id, plan_id):
                acc_gate = _check_acceptance_gate(
                    root,
                    work_sha256,
                    require_acceptance_criteria=require_acceptance_criteria,
                    environment="staging",
                    plan_row=plan,
                )
            if acc_gate is not None:
                return acc_gate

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
                    bridge_client=stg_bc,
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

            stg_origin = str(target_staging.canonical_url or "").strip()
            prod_origin = str((_prod_site.canonical_url if _prod_site else site.canonical_url) or "").strip()
            stg_host = (urlparse(stg_origin).hostname or "").strip().lower()
            prod_host = (urlparse(prod_origin).hostname or "").strip().lower()
            origin_distinct = bool(stg_host and prod_host and (stg_host != prod_host or (is_mock_mode() and target_staging.id != site.id)))
            # Canary/readback is a synthetic render substitute only in offline tests.
            mock_render = bool(is_mock_mode() and canary_ok and safety_verified and stg_readback.get("files_matched") is not False)
            init_obs = _write_staging_observation(
                root,
                {
                    "site_id": site_id,
                    "staging_site_id": target_staging.id,
                    "production_site_id": _prod_site.id if _prod_site else site.id,
                    "plan_id": plan_id,
                    "work_sha256": work_sha256,
                    "contract_sha256": str(((plan.get("mission_contract") or {}) if isinstance(plan.get("mission_contract"), dict) else {}).get("contract_sha256") or ""),
                    "contract_revision": int(((plan.get("mission_contract") or {}) if isinstance(plan.get("mission_contract") or {}, dict) else {}).get("contract_revision") or 0),
                    "staging_change_id": primary_change_id,
                    "batch_id": batch_id,
                    "staging_origin": stg_origin,
                    "production_origin": prod_origin,
                    "origin_distinct": origin_distinct,
                    "no_prod_redirect": True,
                    "active_theme": plan_slug if plan_kind == "theme" else "",
                    "renderer": str(((plan.get("mission_contract") or {}) if isinstance(plan.get("mission_contract"), dict) else {}).get("renderer") or "classic"),
                    "target_ids": [str(r.get("product_id")) for r in product_results if isinstance(r, dict) and r.get("product_id")],
                    "fixture_ids": ["deploy_canary_and_readback"],
                    "readback_matched": stg_readback.get("files_matched") is not False,
                    "stale_cache_detected": False,
                    "missing_assets": [],
                    "unchanged_default_template": False,
                    "copied_sandbox_preview_rejected": True,
                    "source_mode": "mock" if is_mock_mode() else "live",
                    "render_verified": mock_render,
                    "verdict": "passed" if mock_render else "unverified",
                    "blocking_reasons": [] if mock_render else ["staging_render_required"],
                    "warnings": [],
                    "verified_at": now.isoformat(),
                    "verified_by": actor,
                    "evidence_source": "mock_canary" if is_mock_mode() else "deploy_readback",
                },
            )
            staging_record["staging_observation_sha256"] = init_obs["observation_sha256"]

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
                plan["staging_render_verification"] = {
                    "verdict": init_obs["verdict"],
                    "render_verified": init_obs["render_verified"],
                    "observation_sha256": init_obs["observation_sha256"],
                    "staging_change_id": primary_change_id,
                    "verified_at": init_obs["verified_at"],
                }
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
                app_root = None
                global_components = list(sd.get("global_scope_components") or [])

            obs_sha_for_approval = ""
            if app_root is None and not is_mock_mode():
                return fail_result("WorkspaceMissing", "Arbetsytan saknas.", executed=False)
            if app_root is not None:
                enforce_obs = bool(
                    not is_mock_mode()
                    or sd.get("staging_observation_sha256")
                    or isinstance(plan.get("staging_render_verification"), dict)
                    or isinstance(plan.get("mission_contract"), dict)
                    or _staging_observation_path(app_root).is_file()
                    or _staging_observation_path(app_root).is_symlink()
                )
                if enforce_obs:
                    obs_doc, obs_err = _load_staging_observation(
                        app_root,
                        work_sha256=work_sha256,
                        staging_change_id=str(sd.get("change_id") or ""),
                        staging_site_id=str(sd.get("staging_site_id") or ""),
                    )
                    if obs_err or not isinstance(obs_doc, dict) or obs_doc.get("render_verified") is not True or obs_doc.get("verdict") != "passed" or obs_doc.get("origin_distinct") is not True or obs_doc.get("no_prod_redirect") is not True or obs_doc.get("copied_sandbox_preview_rejected") is False:
                        return fail_result(
                            "StagingRenderVerificationRequired",
                            f"Oberoende staging-renderverifiering saknas eller misslyckades ({obs_err or obs_doc.get('verdict') if isinstance(obs_doc, dict) else 'missing'}).",
                            executed=False,
                            plan_id=plan_id,
                            blocking_reasons=[obs_err or "staging_render_verification_failed"],
                        )
                    obs_sha_for_approval = str(obs_doc.get("observation_sha256") or "")

                mc_raw = plan.get("mission_contract") if isinstance(plan.get("mission_contract"), dict) else None
                trusted_cr = load_trusted_criterion_reviews(
                    app_root,
                    work_sha256=work_sha256,
                    contract_sha256=str((mc_raw or {}).get("contract_sha256") or ""),
                    contract_revision=int((mc_raw or {}).get("contract_revision") or 0),
                    staging_change_id=str(sd.get("change_id") or ""),
                    staging_observation_sha256=obs_sha_for_approval,
                    plan_row=plan,
                    mission_contract=mc_raw,
                    now_iso=self._now().isoformat(),
                )
                rejected_crits = [c for c, rec in trusted_cr.items() if rec.get("trusted_status") == "rejected"]
                if rejected_crits:
                    return fail_result(
                        "CriterionReviewRejected",
                        f"Kriteriegranskning avvisad ({', '.join(rejected_crits)}) — åtgärda innan godkännande.",
                        executed=False,
                        plan_id=plan_id,
                        rejected_criteria=rejected_crits,
                    )
                if isinstance(mc_raw, dict):
                    req_staging_manual: list[str] = []
                    for rrow in mc_raw.get("requirements") or ():
                        if not isinstance(rrow, dict):
                            continue
                        crit_name = str(rrow.get("criterion") or "").strip()
                        if crit_name in MANUAL_ACCEPTANCE_CRITERIA and criterion_earliest_phase(crit_name, mission_contract=mc_raw) in {"pre_staging", "staging"}:
                            rec_st = str((trusted_cr.get(crit_name) or {}).get("trusted_status") or "")
                            if rec_st != "approved":
                                req_staging_manual.append(crit_name)
                    if req_staging_manual:
                        return fail_result(
                            "CriterionReviewRequired",
                            f"Kräver mänsklig kriteriegranskning på staging först: {', '.join(req_staging_manual)}.",
                            executed=False,
                            plan_id=plan_id,
                            pending_criteria=req_staging_manual,
                        )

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
                "staging_observation_sha256": obs_sha_for_approval,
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
        confirm_large_price_change: bool = False,
        require_acceptance_criteria: bool | None = None,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
        post_deploy_probe: dict[str, Any] | None = None,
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
                    now=self._now(),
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
                from ecom_ops.wp_ops.verification_policy import hold_workspace_verification_lock

                with hold_workspace_verification_lock(self.data_dir, site_id, plan_id):
                    acc_gate = _check_acceptance_gate(
                        root,
                        work_sha256,
                        require_acceptance_criteria=require_acceptance_criteria,
                        environment="production",
                        plan_row=plan,
                    )
                if acc_gate is not None:
                    return acc_gate
                if not is_mock_mode() or sa.get("staging_observation_sha256") or isinstance(plan.get("mission_contract"), dict):
                    obs_doc_p, obs_err_p = _load_staging_observation(
                        root,
                        work_sha256=work_sha256,
                        staging_change_id=str(sd.get("change_id") or ""),
                        staging_site_id=str(sd.get("staging_site_id") or ""),
                    )
                    if (
                        obs_err_p
                        or (not is_mock_mode() and not sa.get("staging_observation_sha256"))
                        or not isinstance(obs_doc_p, dict)
                        or obs_doc_p.get("render_verified") is not True
                        or obs_doc_p.get("verdict") != "passed"
                        or (
                            sa.get("staging_observation_sha256")
                            and str(obs_doc_p.get("observation_sha256") or "") != str(sa["staging_observation_sha256"])
                        )
                    ):
                        return fail_result(
                            "StagingRenderVerificationRequired",
                            f"Staging-observationen matchar inte godkännandet ({obs_err_p or 'drift'}) — kräver ny staging-kontroll.",
                            executed=False,
                            plan_id=plan_id,
                            site_id=prod_site.id,
                        )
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
                    product_edits,
                    workspace_files=workspace_code_files,
                    currency=_site_currency_code(prod_site),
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
                large_price_deltas = [
                    {
                        "product_id": pf["pid"],
                        **dict(pf.get("price_diff") or {}),
                    }
                    for pf in preflight_prod_items
                    if isinstance(pf.get("price_diff"), dict)
                    and pf["price_diff"].get("requires_large_price_confirmation")
                ]
                if large_price_deltas and not confirm_large_price_change:
                    first_lp = large_price_deltas[0]
                    return fail_result(
                        "LargePriceChangeConfirmationRequired",
                        (
                            f"Prisändring på produkt #{first_lp['product_id']} överstiger säkerhetströskeln "
                            "och kräver uttrycklig bekräftelse (confirm_large_price_change=True)."
                        ),
                        executed=False,
                        site_id=prod_site.id,
                        plan_id=plan_id,
                        large_price_changes=large_price_deltas,
                        live_calls=live_calls,
                    )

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
                    "after_sha256": str(page_info.get("after_sha256") or ""),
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
                    bridge_client=prod_bc,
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
            post_prod_issues: list[str] = []
            if prod_readback.get("files_matched") is False:
                post_prod_issues.append("post_prod_readback_drift")
            if any(
                isinstance(cr, dict) and (cr.get("ok") is False or cr.get("fatal_detected"))
                for cr in canary_results
            ):
                post_prod_issues.append("post_prod_canary_failed")
            if isinstance(post_deploy_probe, dict):
                if post_deploy_probe.get("timed_out"):
                    post_prod_issues.append("post_prod_verification_timeout")
                if post_deploy_probe.get("drift_detected") or post_deploy_probe.get("ok") is False:
                    post_prod_issues.append("post_prod_render_drift")
                probe_url = str(post_deploy_probe.get("redirect_url") or "")
                if probe_url:
                    probe_host = (urlparse(probe_url).hostname or "").strip().lower()
                    prod_host_chk = (urlparse(prod_site.canonical_url).hostname or "").strip().lower()
                    stg_host_chk = (urlparse(staging_site.canonical_url).hostname or "").strip().lower()
                    if stg_host_chk and probe_host == stg_host_chk and stg_host_chk != prod_host_chk:
                        post_prod_issues.append("post_prod_redirect_to_staging")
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
                "prod_page_slug": str((draft_page_record or {}).get("slug") or ""),
                "prod_page_url": prod_page_url,
                "prod_page_status": prod_page_status,
                "prod_page_after_sha256": str((draft_page_record or {}).get("after_sha256") or ""),
                "commercial_price_changes": commercial_price_changes,
                "global_scope_components": global_scope_components,
                "global_scope_confirmed": bool(confirm_global_scope),
                "readback_verification": prod_readback,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_prod_backup_id,
                "shared_backup_domain_warning": shared_backup_domain_warning,
            }
            if post_prod_issues:
                post_verdict = (
                    "uncertain"
                    if "post_prod_verification_timeout" in post_prod_issues
                    else "failed"
                )
                promotion_record["post_deploy_verification"] = {
                    "verdict": post_verdict,
                    "issues": post_prod_issues,
                    "auto_restored": False,
                    "escalation_target": "oscar",
                    "verified_at": now.isoformat(),
                }
                with self.plans._locks(site_id, plan_id):
                    plan_post = self.plans._row(site_id, plan_id)
                    if plan_post is not None:
                        plan_post["production_promotion"] = promotion_record
                        if draft_page_record is not None:
                            plan_post["draft_page"] = draft_page_record
                        plan_post["status"] = "deploy_verification_failed"
                        self.plans._replace(plan_post)
                        write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan_post)
                log_action(
                    actor=actor,
                    action="wp_production_promote_verification_drift",
                    target="wp_sites",
                    target_id=prod_site.id,
                    success=False,
                    details={
                        "plan_id": plan_id,
                        "batch_id": batch_id,
                        "change_ids": prod_change_ids,
                        "issues": post_prod_issues,
                        "auto_restored": False,
                        "escalation_target": "oscar",
                    },
                )
                return fail_result(
                    "PostPromotionVerificationFailed",
                    (
                        f"Efterkontroll i produktion {prod_site.id} upptäckte avvikelse eller timeout "
                        f"({', '.join(post_prod_issues)}). Ytterligare skrivningar stoppades och "
                        "produktionen återställdes INTE automatiskt — eskalera till Oscar med Change Vault-ID."
                    ),
                    executed=True,
                    plan_id=plan_id,
                    site_id=prod_site.id,
                    status="deploy_verification_failed",
                    batch_id=batch_id,
                    change_id=primary_prod_change_id,
                    change_ids=prod_change_ids,
                    auto_restored=False,
                    rollback_available=True,
                    escalation_target="oscar",
                    issues=post_prod_issues,
                    production_promotion=promotion_record,
                    live_calls=live_calls,
                )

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
                        now=self._now(),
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

    def get_pending_reviews(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
    ) -> WpOpsResult:
        """Inspect phase-split pending & recorded criterion reviews (read-only)."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_get_pending_reviews")
        if denied is not None:
            return denied

        clean_pid = str(plan_id or "").strip()
        plan = self.plans.get(clean_pid, site_id=site_id)
        if not isinstance(plan, dict):
            return fail_result("UnknownPlan", f"Okänd plan: {clean_pid}.", executed=False, plan_id=clean_pid)

        owner_site = str(plan.get("site_id") or site_id or "").strip()
        work_sha = normalize_sha256(plan.get("work_sha256"))
        plan_status = str(plan.get("status") or "").strip().lower()
        try:
            root = workspace_root(self.data_dir, owner_site, clean_pid)
        except ReviewError as exc:
            return fail_result(exc.error_class, exc.error_class, executed=False, plan_id=clean_pid)

        code_files = _collect_workspace_code_files(root / "work")
        page_draft = _load_page_draft(root / "work")
        product_edits = _load_product_edits(root / "work")
        sd = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}
        obs_doc, _obs_err = _load_staging_observation(
            root,
            work_sha256=work_sha,
            staging_change_id=str(sd.get("change_id") or ""),
            staging_site_id=str(sd.get("staging_site_id") or ""),
        )
        eval_phase = (
            "post_production"
            if plan_status == "deployed" or isinstance(plan.get("production_promotion"), dict)
            else ("staging" if sd or plan_status in {"staging_deployed", "staging_approved"} else "pre_staging")
        )
        mc = plan.get("mission_contract") if isinstance(plan.get("mission_contract"), dict) else None
        eval_res = VerificationPolicyService.evaluate(
            work_sha256=work_sha,
            workspace_files=code_files,
            ws_root=root,
            page_draft=page_draft,
            product_edits=product_edits,
            enforce_profile_floor=True,
            mission_contract=mc,
            phase=eval_phase,
            plan_row=plan,
            staging_observation=obs_doc,
        )
        _d, bundle_sha = compute_evidence_digests(root)
        trusted = load_trusted_criterion_reviews(
            root,
            work_sha256=work_sha,
            contract_sha256=str((mc or {}).get("contract_sha256") or ""),
            contract_revision=int((mc or {}).get("contract_revision") or 0),
            evidence_bundle_sha256=bundle_sha,
            staging_change_id=str(sd.get("change_id") or ""),
            staging_observation_sha256=str((obs_doc or {}).get("observation_sha256") or ""),
            plan_row=plan,
            mission_contract=mc,
            now_iso=self._now().isoformat(),
        )

        pending_rows: list[dict[str, Any]] = []
        for crow in eval_res.get("criteria_results") or ():
            if not isinstance(crow, dict):
                continue
            cname = str(crow.get("criterion") or "")
            if cname not in MANUAL_ACCEPTANCE_CRITERIA and crow.get("status") not in {
                "requires_human_review",
                "rejected",
                "pending_staging",
                "pending_post_production",
            }:
                continue
            cphase = criterion_earliest_phase(cname, mission_contract=mc)
            rec = trusted.get(cname) or {}
            pending_rows.append(
                {
                    "criterion": cname,
                    "title": MANUAL_ACCEPTANCE_CRITERIA.get(cname, cname),
                    "earliest_phase": cphase,
                    "status": str(crow.get("status") or ""),
                    "ok": bool(crow.get("ok")),
                    "trusted_decision": str(rec.get("trusted_status") or ""),
                    "reviewed_by": str(rec.get("reviewed_by") or ""),
                    "reviewed_at": str(rec.get("reviewed_at") or ""),
                    "expires_at": str(rec.get("expires_at") or ""),
                    "invalidation_reason": str(rec.get("invalidation_reason") or ""),
                    "note": str(rec.get("note") or ""),
                    "actionable_now": (
                        (cphase in {"sandbox", "pre_staging"})
                        or (cphase == "staging" and eval_phase in {"staging", "post_production"})
                        or (cphase == "post_production" and eval_phase == "post_production")
                    ),
                }
            )
        return ok_result(
            f"Granskningskö för {clean_pid} ({len(pending_rows)} kriterier).",
            plan_id=clean_pid,
            site_id=owner_site,
            plan_status=plan_status,
            evaluation_phase=eval_phase,
            work_sha256=work_sha,
            contract_sha256=str((mc or {}).get("contract_sha256") or ""),
            contract_revision=int((mc or {}).get("contract_revision") or 0),
            evidence_bundle_sha256=bundle_sha,
            staging_change_id=str(sd.get("change_id") or ""),
            staging_observation=obs_doc,
            pending_reviews=pending_rows,
            pending_human_review=list(eval_res.get("pending_human_review") or ()),
            pending_staging_reviews=list(eval_res.get("pending_staging_reviews") or ()),
            pending_post_production_reviews=list(eval_res.get("pending_post_production_reviews") or ()),
            criterion_reviews=trusted,
            allowed_reviewers=["jonatan", "oscar"],
        )

    @_lock_timeout_guard
    def record_criterion_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        criterion: str,
        decision: str,
        work_sha256: str,
        actor: str,
        note: str = "",
        callback_token: str = "",
    ) -> WpOpsResult:
        """Record authenticated human approve/reject decision for a specific acceptance criterion."""
        human_actor, denied = self._require_human_reviewer(
            actor,
            action="wp_criterion_review",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=False,
        )
        if denied is not None or human_actor is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)

        clean_crit = str(criterion or "").strip()
        clean_dec = str(decision or "").strip().lower()
        clean_note = " ".join(str(note or "").split())[:300]
        if clean_crit not in (MANUAL_ACCEPTANCE_CRITERIA | VERIFIABLE_ACCEPTANCE_CRITERIA):
            return fail_result("UnknownCriterion", f"Okänt kriterium: {clean_crit}.", executed=False)
        if clean_dec not in {"approved", "rejected"}:
            return fail_result("InvalidToolArguments", f"Ogiltigt beslut '{decision}'.", executed=False)
        if contains_real_pii({"note": clean_note}):
            return fail_result("RealPiiRefused", "Notering får inte innehålla personuppgifter.", executed=False)

        with _hold_promotion_locks(f"plan:{site_id}:{plan_id}"), self.plans._locks(site_id, plan_id):
            plan = self.plans._row(site_id, plan_id)
            if plan is None:
                return fail_result("UnknownPlan", "Okänd plan.", executed=False)
            blocked = self.plans._fresh(plan, allow_superseded_read=False)
            if blocked is not None:
                return blocked
            plan_work_sha = normalize_sha256(plan.get("work_sha256"))
            if not plan_work_sha or normalize_sha256(work_sha256) != plan_work_sha:
                return fail_result("DigestMismatch", "work_sha256 matchar inte arbetsytans aktuella revision.", executed=False)

            try:
                root = workspace_root(self.data_dir, site_id, plan_id)
            except ReviewError as exc:
                return fail_result(exc.error_class, exc.error_class, executed=False)

            mc = plan.get("mission_contract") if isinstance(plan.get("mission_contract"), dict) else None
            cphase = criterion_earliest_phase(clean_crit, mission_contract=mc)
            sd = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}
            stg_change_id = str(sd.get("change_id") or "").strip()
            obs_sha = ""
            if cphase == "post_production":
                if str(plan.get("status") or "") not in {"deployed", "verified"}:
                    return fail_result(
                        "PostProductionNotReached",
                        f"Kriteriet '{clean_crit}' kan granskas först efter produktionsdeploy.",
                        executed=False,
                        criterion=clean_crit,
                    )
            if cphase == "staging":
                if not stg_change_id or str(plan.get("status") or "") not in {"staging_deployed", "staging_approved"}:
                    return fail_result(
                        "StagingNotDeployed",
                        f"Kriteriet '{clean_crit}' kan inte granskas förrän bygget deployats till staging.",
                        executed=False,
                        criterion=clean_crit,
                    )
                obs_doc, obs_err = _load_staging_observation(
                    root,
                    work_sha256=plan_work_sha,
                    staging_change_id=stg_change_id,
                    staging_site_id=str(sd.get("staging_site_id") or ""),
                )
                if obs_err or not isinstance(obs_doc, dict) or obs_doc.get("render_verified") is not True or obs_doc.get("verdict") != "passed":
                    return fail_result(
                        "StagingRenderVerificationRequired",
                        f"Kör oberoende staging-verifiering först innan '{clean_crit}' granskas ({obs_err or 'failed'}).",
                        executed=False,
                        criterion=clean_crit,
                    )
                obs_sha = str(obs_doc.get("observation_sha256") or "")

            _d, bundle_sha = compute_evidence_digests(root)
            contract_sha = str((mc or {}).get("contract_sha256") or "")
            contract_rev = int((mc or {}).get("contract_revision") or 0)

            existing = dict(plan.get("criterion_reviews") or {}) if isinstance(plan.get("criterion_reviews"), dict) else {}
            prev_rec = existing.get(clean_crit) if isinstance(existing.get(clean_crit), dict) else None
            now = self._now()
            if callback_token:
                # Replay protection is scoped to the same revision/decision: a
                # re-rendered button for a NEW work revision must not stay locked
                # out forever by the static callback token of the old revision.
                for h in plan.get("criterion_review_history") or ():
                    if not isinstance(h, dict) or not h.get("callback_token"):
                        continue
                    if (
                        str(h.get("callback_token") or "") == callback_token
                        and normalize_sha256(h.get("work_sha256")) == plan_work_sha
                        and str(h.get("criterion") or "") == clean_crit
                        and str(h.get("decision") or "") == clean_dec
                    ):
                        return fail_result(
                            "ReplayRejected",
                            "Knapptryckningen har redan förbrukats (anti-replay).",
                            executed=False,
                            criterion=clean_crit,
                        )
            if isinstance(prev_rec, dict) and (
                str(prev_rec.get("decision") or "") == clean_dec
                and normalize_sha256(prev_rec.get("work_sha256")) == plan_work_sha
                and str(prev_rec.get("contract_sha256") or "") == contract_sha
                and str(prev_rec.get("evidence_bundle_sha256") or "") == bundle_sha
                and (cphase != "staging" or (str(prev_rec.get("staging_change_id") or "") == stg_change_id and str(prev_rec.get("staging_observation_sha256") or "") == obs_sha))
            ):
                exp_prev = prev_rec.get("expires_at")
                if exp_prev and now.isoformat() < str(exp_prev):
                    return fail_result(
                        "DuplicateCriterionDecision",
                        f"Samma beslut ({clean_dec}) för '{clean_crit}' är redan registrerat för aktuell revision.",
                        executed=False,
                        criterion=clean_crit,
                    )

            rec = {
                "criterion": clean_crit,
                "phase": cphase,
                "site_id": site_id,
                "plan_id": plan_id,
                "contract_sha256": contract_sha,
                "contract_revision": contract_rev,
                "work_sha256": plan_work_sha,
                "evidence_bundle_sha256": bundle_sha,
                "staging_change_id": stg_change_id,
                "staging_observation_sha256": obs_sha,
                "decision": clean_dec,
                "reviewed_by": human_actor,
                "reviewed_at": now.isoformat(),
                "expires_at": (now + timedelta(days=7)).isoformat(),
                "note": clean_note,
            }
            existing[clean_crit] = rec
            plan["criterion_reviews"] = existing
            hist = list(plan.get("criterion_review_history") or [])
            hist.append({**rec, "callback_token": str(callback_token or "")[:80]})
            plan["criterion_review_history"] = hist[-30:]

            # Rejected criterion invalidates prior overall staging sign-off, whereas criterion approval NEVER grants deploy rights!
            if clean_dec == "rejected" and str(plan.get("status") or "") == "staging_approved":
                plan["staging_approval"] = None
                plan["status"] = "staging_deployed" if sd else "tests_failed"

            self.plans._replace(plan)
            write_manifest(root, plan)

        log_action(
            actor=human_actor,
            action="wp_criterion_review",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={
                "plan_id": plan_id,
                "criterion": clean_crit,
                "decision": clean_dec,
                "phase": cphase,
                "work_sha256": plan_work_sha,
                "contract_sha256": contract_sha,
                "staging_observation_sha256": obs_sha,
                "reviewed_by": human_actor,
            },
        )
        return ok_result(
            f"Kriterium '{clean_crit}' {('godkänt' if clean_dec == 'approved' else 'avvisat')} av {human_actor} (ger ej egen deploy-rätt).",
            plan_id=plan_id,
            site_id=site_id,
            criterion=clean_crit,
            decision=clean_dec,
            phase=cphase,
            criterion_review=rec,
            status=str(plan.get("status") or ""),
            executed=False,
        )

    def _build_environment_parity(
        self,
        *,
        prod_site: Site,
        staging_site: Site,
        prod_bc: WpBridgeClient | None,
        stg_bc: WpBridgeClient | None,
        prod_woo: Any = None,
        stg_woo: Any = None,
        component_kind: str = "",
        component_slug: str = "",
        product_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Compare software versions, theme, component files, and optional products across staging & prod."""
        mismatches: list[str] = []
        live_calls = False
        prod_health: dict[str, Any] = {}
        stg_health: dict[str, Any] = {}
        if prod_bc is not None:
            live_calls = live_calls or bool(getattr(prod_bc, "is_live", False))
            try:
                prod_health = dict(prod_bc.health() or {})
            except Exception as exc:
                mismatches.append(f"prod_bridge_health_error:{type(exc).__name__}")
        else:
            mismatches.append("prod_bridge_unconfigured")
        if stg_bc is not None:
            live_calls = live_calls or bool(getattr(stg_bc, "is_live", False))
            try:
                stg_health = dict(stg_bc.health() or {})
            except Exception as exc:
                mismatches.append(f"staging_bridge_health_error:{type(exc).__name__}")
        else:
            mismatches.append("staging_bridge_unconfigured")

        def _extract_summary(site_obj: Site, h: dict[str, Any]) -> dict[str, str]:
            return {
                "site_id": site_obj.id,
                "wp_version": str(h.get("wordpress_version") or h.get("wp_version") or site_obj.wordpress_version or ""),
                "woo_version": str(h.get("woocommerce_version") or h.get("woo_version") or site_obj.woo_version or ""),
                "php_version": str(h.get("php_version") or site_obj.php_version or ""),
                "active_theme": str(h.get("active_theme") or ""),
                "bridge_version": str(h.get("version") or ""),
            }

        p_sum = _extract_summary(prod_site, prod_health)
        s_sum = _extract_summary(staging_site, stg_health)
        if prod_health and stg_health:
            for field in ("wp_version", "woo_version", "php_version", "active_theme"):
                pv = p_sum[field]
                sv = s_sum[field]
                if pv and sv and pv != sv:
                    mismatches.append(f"{field}_mismatch:{sv}!={pv}")

        comp_parity: dict[str, Any] | None = None
        if component_kind and component_slug and prod_bc is not None and stg_bc is not None:
            try:
                p_man = prod_bc.files_manifest(kind=component_kind, slug=component_slug)
                s_man = stg_bc.files_manifest(kind=component_kind, slug=component_slug)
                comp_parity = {
                    "kind": component_kind,
                    "slug": component_slug,
                    **_compute_manifest_parity(p_man, s_man),
                }
                if not comp_parity.get("in_sync"):
                    mismatches.append(f"component_drift:{component_kind}/{component_slug}")
            except Exception as exc:
                comp_parity = {"kind": component_kind, "slug": component_slug, "in_sync": None, "error": str(exc)[:160]}
                mismatches.append(f"component_manifest_error:{type(exc).__name__}")

        product_parity: list[dict[str, Any]] = []
        clean_pids = [str(x).strip() for x in (product_ids or []) if str(x).strip()]
        if clean_pids and prod_woo is not None and stg_woo is not None:
            for pid in clean_pids:
                try:
                    p_obj = prod_woo.get_product(pid)
                    s_obj = stg_woo.get_product(pid)
                    diff_fields: list[str] = []
                    for fk in ("name", "sku", "slug", "regular_price", "sale_price", "stock_status", "status"):
                        if str(p_obj.get(fk) or "") != str(s_obj.get(fk) or ""):
                            diff_fields.append(fk)
                    if diff_fields:
                        mismatches.append(f"product_parity:{pid}:{','.join(diff_fields)}")
                    product_parity.append({"product_id": pid, "in_sync": not diff_fields, "diff_fields": diff_fields})
                except Exception as exc:
                    mismatches.append(f"product_parity_error:{pid}:{type(exc).__name__}")
                    product_parity.append({"product_id": pid, "in_sync": False, "error": str(exc)[:120]})

        return {
            "in_sync": len(mismatches) == 0,
            "mismatches": list(dict.fromkeys(mismatches)),
            "production": p_sum,
            "staging": s_sum,
            "component_parity": comp_parity,
            "product_parity": product_parity,
            "live_calls": live_calls,
        }

    def compare_staging_production(
        self,
        site_id: str,
        *,
        actor: str,
        component_kind: str = "",
        component_slug: str = "",
        bridge_client: WpBridgeClient | None = None,
        prod_bridge_client: WpBridgeClient | None = None,
        woo_client: Any = None,
        prod_woo_client: Any = None,
        product_ids: list[str] | None = None,
    ) -> WpOpsResult:
        """Compare environment parity between paired staging and production stores (read-only)."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_staging_prod_parity")
        if denied is not None:
            return denied

        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
        if prod_site is None or staging_site is None:
            return fail_result(
                "StagingPairNotConfigured",
                f"Webbplats '{site.id}' saknar konfigurerat staging/produktionspar.",
                executed=False,
                site_id=site.id,
            )

        prod_bc = self._bridge_for(prod_site, override=prod_bridge_client)
        stg_bc = self._bridge_for(staging_site, override=bridge_client)
        p_woo = self._woo_for(prod_site, override=prod_woo_client) if product_ids else None
        s_woo = self._woo_for(staging_site, override=woo_client) if product_ids else None
        report = self._build_environment_parity(
            prod_site=prod_site,
            staging_site=staging_site,
            prod_bc=prod_bc,
            stg_bc=stg_bc,
            prod_woo=p_woo,
            stg_woo=s_woo,
            component_kind=str(component_kind or "").strip().lower(),
            component_slug=str(component_slug or "").strip(),
            product_ids=product_ids,
        )
        msg = (
            f"Miljöparitet ({staging_site.id} <-> {prod_site.id}): i synk."
            if report["in_sync"]
            else f"Miljöparitet ({staging_site.id} <-> {prod_site.id}): avvikelse ({', '.join(report['mismatches'][:5])})."
        )
        return ok_result(
            msg,
            site_id=site.id,
            staging_site_id=staging_site.id,
            production_site_id=prod_site.id,
            in_sync=report["in_sync"],
            mismatches=report["mismatches"],
            parity_report=report,
            live_calls=bool(report.get("live_calls")),
        )

    def run_staging_order_confirmation_check(
        self,
        site_id: str,
        *,
        actor: str,
        bridge_client: WpBridgeClient | None = None,
        cleanup: bool = True,
        work_sha256: str = "",
    ) -> WpOpsResult:
        """Run the staging-only synthetic 9-scenario order-confirmation test with fail-closed cleanup."""
        denied = self._require(
            actor, Permission.WP_OPS_OPERATE, action="wp_staging_order_confirmation_test"
        )
        if denied is not None:
            return denied

        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
        if staging_site is None:
            return fail_result(
                "ProductionOrderTestRefused",
                f"Syntetiskt ordertest vägras: '{site.id}' saknar isolerat staging-par.",
                executed=False,
                site_id=site.id,
            )

        stg_host = (urlparse(str(staging_site.canonical_url or "")).hostname or "").strip().lower()
        prod_host = (
            (urlparse(str(prod_site.canonical_url or "")).hostname or "").strip().lower()
            if prod_site is not None
            else ""
        )
        if staging_site.environment == "production" or (
            prod_host and stg_host == prod_host and staging_site.id == (prod_site.id if prod_site else "")
        ):
            return fail_result(
                "ProductionOrderTestRefused",
                "Syntetiskt ordertest får ALDRIG köras mot produktionsmiljön.",
                executed=False,
                site_id=site.id,
            )

        bc = self._bridge_for(staging_site, override=bridge_client)
        if bc is None:
            u_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(staging_site)
            return fail_result(
                "StagingUnprovisioned",
                u_msg,
                executed=False,
                site_id=staging_site.id,
                unprovisioned_reason=u_reason,
                missing_env=u_env,
                missing_flags=u_flags,
            )

        live_called = bool(getattr(bc, "is_live", False))
        try:
            res = bc.staging_order_confirmation_test(
                cleanup=cleanup,
                work_sha256=work_sha256,
            )
        except BridgeError as exc:
            err_code = str(exc.error_code or "StagingOrderTestFailed")
            return fail_result(
                err_code,
                str(exc)[:220],
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
            )

        if not isinstance(res, dict):
            return fail_result(
                "StagingOrderTestFailed",
                "Ogiltigt svar från staging order-confirmation-test.",
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
            )
        if str(res.get("environment") or "").strip().lower() != "staging":
            return fail_result(
                "ProductionOrderTestRefused",
                "Bridge-svaret bekräftade inte staging-miljö.",
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
                **res,
            )
        if int(res.get("orphans_remaining") or 0) != 0 or (cleanup and not res.get("cleanup_verified")):
            return fail_result(
                "StagingOrderTestOrphansRemaining",
                "Syntetisk testorder städades inte upp fullständigt på staging.",
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
                **res,
            )
        if not res.get("mail_blocked") or not res.get("payments_blocked"):
            return fail_result(
                "StagingUnsafe",
                "Staging-isolering (mail/betalning) ej bekräftad vid syntetiskt ordertest.",
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
                **res,
            )
        if res.get("observed_verification") is False:
            return fail_result(
                "StagingOrderTestNotObserved",
                "Staging order-confirmation testet saknar verklig observerad rendering.",
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
                **res,
            )
        valid_oc, valid_reason, valid_failed = _validate_staging_order_confirmation(
            res,
            expected_work_sha256=work_sha256,
            allow_builtin_fallback=not bool(work_sha256),
        )
        if not valid_oc:
            err_cls = "StagingOrderTestNotObserved" if valid_reason == "order_confirmation_not_observed" else "StagingOrderTestFailed"
            detail_items = valid_failed or list(res.get("failed_scenarios") or [])
            return fail_result(
                err_cls,
                f"Order-confirmation-verifiering misslyckades ({valid_reason}{': ' + ', '.join(detail_items) if detail_items else ''}).",
                executed=False,
                site_id=staging_site.id,
                live_calls=live_called,
                validation_reason=valid_reason,
                **res,
            )
        return ok_result(
            f"Syntetiskt order-confirmation test (9/9 scenarier) godkänt på {staging_site.id} utan kvarvarande testordrar.",
            site_id=staging_site.id,
            live_calls=live_called,
            **res,
        )

    def verify_staging_render(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        bridge_client: Any = None,
        woo_client: Any = None,
        fixture_ids: list[str] | None = None,
        render_probe: dict[str, Any] | None = None,
        rendered_samples: dict[str, str] | None = None,
    ) -> WpOpsResult:
        """Independently verify deployed staging target (origin, active theme, readback, render, assets & cache) without modifying sandbox artifacts/."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_verify_staging_render")
        if denied is not None:
            return denied

        clean_pid = str(plan_id or "").strip()
        plan = self.plans.get(clean_pid, site_id=site_id)
        if not isinstance(plan, dict):
            return fail_result("UnknownPlan", f"Okänd granskningsplan: {clean_pid}.", executed=False, plan_id=clean_pid)

        owner_site_id = str(plan.get("site_id") or site_id or "").strip()
        site, prod_site, stg_site, pair_err = self._resolve_pair(owner_site_id)
        if pair_err is not None or site is None:
            return pair_err or fail_result("UnknownSite", "Okänd webbplats.", executed=False, site_id=owner_site_id)

        target_staging = stg_site or site
        sd = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}
        if not sd:
            return fail_result(
                "StagingNotDeployed",
                f"Planen {clean_pid} är ännu inte deployad till staging.",
                executed=False,
                plan_id=clean_pid,
                site_id=owner_site_id,
            )

        work_sha = normalize_sha256(plan.get("work_sha256"))
        if str(sd.get("work_sha256") or "") != work_sha:
            return fail_result(
                "DigestMismatch",
                "Staging-deployment matchar inte arbetsytans aktuella revision.",
                executed=False,
                plan_id=clean_pid,
                site_id=owner_site_id,
            )

        if contains_real_pii({"fixtures": fixture_ids, "probe": render_probe, "samples": rendered_samples}):
            return fail_result("RealPiiRefused", "Staging-renderverifiering nekas med riktiga personuppgifter.", executed=False, plan_id=clean_pid)

        try:
            root = workspace_root(self.data_dir, owner_site_id, clean_pid)
        except ReviewError as exc:
            return fail_result(exc.error_class, exc.error_class, executed=False, plan_id=clean_pid)

        plan_kind = str(plan.get("kind") or plan.get("component_kind") or "theme")
        plan_slug = str(plan.get("slug") or plan.get("component_slug") or "")
        code_ops = [e for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES]
        staging_change_id = str(sd.get("change_id") or "")
        batch_id = str(sd.get("batch_id") or "")

        blocking: list[str] = []
        warnings: list[str] = []

        stg_origin = str(target_staging.canonical_url or "").strip()
        prod_origin = str((prod_site.canonical_url if prod_site else "") or "").strip()
        stg_host = (urlparse(stg_origin).hostname or "").strip().lower()
        prod_host = (urlparse(prod_origin).hostname or "").strip().lower()
        origin_distinct = bool(stg_host and prod_host and (stg_host != prod_host or (is_mock_mode() and target_staging.id != site.id)))
        if not origin_distinct:
            blocking.append("origin_matches_production")

        bc = self._bridge_for(target_staging, bridge_client)
        _mc_probe = plan.get("mission_contract") if isinstance(plan.get("mission_contract"), dict) else None
        if not is_mock_mode():
            # Only the paired staging origin may supply live evidence.
            render_probe = _read_staging_render(
                target_staging,
                sd,
                root,
                mission_contract=_mc_probe,
                bridge_client=bc,
            )
            rendered_samples = None
            fixture_ids = None
        probe = dict(render_probe) if isinstance(render_probe, dict) else {}
        samples = dict(rendered_samples) if isinstance(rendered_samples, dict) else {}
        fixtures = [str(f).strip() for f in (fixture_ids or probe.get("fixture_ids") or ["staging_synthetic_paid_order"]) if str(f).strip()]

        from ecom_ops.wp_ops.mission_contract import build_verification_manifest

        _v_manifest = build_verification_manifest(
            mission_contract=_mc_probe,
            deploy=sd,
            changed_paths=[e[1] for e in code_ops],
            has_page_draft=(_load_page_draft(root / "work") is not None),
            product_results=list(sd.get("product_results") or []),
        )

        no_prod_redirect = True
        redirect_url = str(probe.get("redirect_url") or "").strip()
        if redirect_url:
            red_host = (urlparse(redirect_url).hostname or "").strip().lower()
            if prod_host and red_host == prod_host and red_host != stg_host:
                no_prod_redirect = False
                blocking.append("redirect_to_production")

        # Bridge health & safety check
        reported_theme = str(probe.get("active_theme") or "").strip()
        if bc is not None:
            try:
                h_res = bc.health()
                if isinstance(h_res, dict):
                    hh = str(h_res.get("home_host") or "").strip().lower()
                    if prod_host and hh == prod_host and hh != stg_host:
                        no_prod_redirect = False
                        blocking.append("bridge_home_host_is_production")
                    if not reported_theme and h_res.get("active_theme"):
                        reported_theme = str(h_res.get("active_theme") or "").strip()
                    if not is_mock_mode() and plan_kind == "theme" and not reported_theme:
                        architecture = bc.theme_architecture(include_theme_json=False)
                        reported_theme = str((architecture.get("theme") or {}).get("stylesheet") or "")
            except (BridgeError, BridgeHostMismatch, Exception) as exc:
                blocking.append(f"bridge_health_error:{type(exc).__name__}")

        if not is_mock_mode() and (bc is None or (plan_kind == "theme" and not reported_theme)):
            blocking.append("staging_identity_unverified")
        if plan_kind == "theme" and plan_slug and reported_theme and reported_theme != plan_slug:
            blocking.append(f"wrong_active_theme:{reported_theme}")

        # Unavailable synthetic staging fixture blocks check cleanly
        verdict_unavailable = bool(probe.get("unavailable_fixture")) or ("unavailable" in [f.lower() for f in fixtures])
        if verdict_unavailable:
            blocking.append("unavailable_synthetic_fixture")

        # Reject copied sandbox preview HTML
        copied_rejected = True
        all_html = "\n".join(
            [str(probe.get("html") or ""), *[str(v or "") for v in samples.values()]]
        )
        if (
            probe.get("evidence_source") in {"sandbox_runtime", "sandbox_preview"}
            or "data-azom-sandbox-preview" in all_html
            or "azom-sandbox-preview" in all_html
            or "127.0.0.1:" in all_html
        ):
            copied_rejected = False
            blocking.append("copied_sandbox_preview_rejected")

        # Fresh product re-read: stored deploy-time rows alone never attest
        # that the staging products still carry the approved fields.
        fresh_product_rows = list(sd.get("product_results") or [])
        product_readback: dict[str, Any] | None = None
        if fresh_product_rows:
            prod_blocking: list[str] = []
            checked_products = 0
            should_read_woo = (
                woo_client is not None or self.woo_client_factory is not None or not is_mock_mode()
            )
            woo_ver: Any = None
            if should_read_woo:
                try:
                    woo_ver = self._woo_for(target_staging, override=woo_client)
                except Exception as exc:
                    _LOG.debug("Staging product re-read client failed: %s", type(exc).__name__)
                    woo_ver = None
            if woo_ver is None and should_read_woo:
                prod_blocking.append("staging_product_readback_unavailable")
            elif woo_ver is not None:
                fresh_rows: list[dict[str, Any]] = []
                for erow in fresh_product_rows:
                    if not isinstance(erow, dict):
                        continue
                    pid = str(erow.get("product_id") or "").strip()
                    expected_after = erow.get("after_subset")
                    if not pid:
                        continue
                    checked_products += 1
                    if erow.get("verified") is False or not isinstance(expected_after, dict) or not expected_after:
                        prod_blocking.append(f"staging_product_unverified:{pid}")
                        fresh_rows.append(erow)
                        continue
                    try:
                        actual_prod = woo_ver.get_product(pid)
                    except Exception:
                        prod_blocking.append(f"staging_product_unreadable:{pid}")
                        fresh_rows.append(erow)
                        continue
                    bad_fields = verify_product_fields(expected_after, actual_prod)
                    if bad_fields:
                        prod_blocking.append(
                            f"staging_product_mismatch:{pid}:{','.join(bad_fields)}"
                        )
                    preserved_drifts = _compare_preserved_fields(
                        erow.get("preserved_snapshot"), expected_after, actual_prod
                    )
                    if preserved_drifts:
                        prod_blocking.append(
                            f"staging_product_preserve_drift:{pid}:{','.join(preserved_drifts)}"
                        )
                    fresh_rows.append(erow)
                fresh_product_rows = fresh_rows
            product_readback = {
                "checked_count": checked_products,
                "ok": not prod_blocking,
                "blocking_reasons": prod_blocking,
            }
            blocking.extend(prod_blocking)

        # Readback check against staging mirror
        readback = _collect_bridge_readback_verification(
            target_staging,
            bc,
            code_ops,
            component_kind=plan_kind,
            component_slug=plan_slug,
            page_after_sha256=str(sd.get("staging_page_after_sha256") or ""),
            product_results=fresh_product_rows,
        )
        readback_matched = readback.get("files_matched") is not False
        if not is_mock_mode() and code_ops:
            readback_matched = readback.get("files_matched") is True and readback.get("files_checked") == len(code_ops)
        if not readback_matched:
            blocking.append("staging_readback_mismatch")
        probe_work_sha = str(probe.get("deployed_work_sha256") or "").strip()
        if probe_work_sha and normalize_sha256(probe_work_sha) != work_sha:
            readback_matched = False
            blocking.append("deployed_revision_mismatch")

        # Stale cache, missing assets, unchanged default template checks
        stale_cache = bool(probe.get("stale_cache"))
        if stale_cache:
            blocking.append("stale_staging_cache")
        missing_assets = [str(a).strip() for a in (probe.get("missing_assets") or ()) if str(a).strip()]
        if missing_assets:
            blocking.append("missing_staging_assets")
        unchanged_default = bool(probe.get("unchanged_default_template"))
        if not unchanged_default and probe.get("html") and code_ops:
            for _op, rel, _new_b, _in_b in code_ops:
                base_f = root / "base" / rel
                work_f = root / "work" / rel
                if base_f.is_file() and work_f.is_file():
                    base_txt = base_f.read_text(encoding="utf-8", errors="replace").strip()
                    work_txt = work_f.read_text(encoding="utf-8", errors="replace").strip()
                    if base_txt and work_txt != base_txt and base_txt == str(probe["html"]).strip():
                        unchanged_default = True
                        break
        if unchanged_default:
            blocking.append("unchanged_default_template")
        if probe.get("ok") is False and not blocking:
            blocking.append(str(probe.get("reason") or "staging_render_probe_failed"))
        if _v_manifest.get("requires_order_confirmation"):
            _tr_map = probe.get("target_results") if isinstance(probe.get("target_results"), dict) else None
            if probe.get("only_product_verified") is True or (
                _tr_map is not None and (_tr_map.get("order_confirmation") or {}).get("ok") is not True
            ):
                if "order_confirmation_unverified" not in blocking:
                    blocking.append("order_confirmation_unverified")

        verdict = "unavailable" if verdict_unavailable else ("passed" if not blocking else "failed")
        mc = plan.get("mission_contract") if isinstance(plan.get("mission_contract"), dict) else {}
        now_iso = self._now().isoformat()
        with self.plans._locks(owner_site_id, clean_pid):
            fresh_p = self.plans._row(owner_site_id, clean_pid)
            if not isinstance(fresh_p, dict) or (
                fresh_p.get("work_sha256") != work_sha
                or (fresh_p.get("staging_deploy") or {}).get("change_id") != staging_change_id
                or fresh_p.get("mission_contract") != plan.get("mission_contract")
            ):
                return fail_result("DigestMismatch", "Planen ändrades under kontrollen.", executed=False)
            obs_doc = _write_staging_observation(
                root,
                {
                    "site_id": owner_site_id,
                    "staging_site_id": target_staging.id,
                    "production_site_id": prod_site.id if prod_site else owner_site_id,
                    "plan_id": clean_pid,
                    "work_sha256": work_sha,
                    "contract_sha256": str(mc.get("contract_sha256") or ""),
                    "contract_revision": int(mc.get("contract_revision") or 0),
                    "staging_change_id": staging_change_id,
                    "batch_id": batch_id,
                    "staging_origin": stg_origin,
                    "production_origin": prod_origin,
                    "origin_distinct": origin_distinct,
                    "no_prod_redirect": no_prod_redirect,
                    "active_theme": reported_theme or plan_slug,
                    "renderer": str(mc.get("renderer") or "classic"),
                    "target_ids": list(probe.get("target_ids") or [str(r.get("product_id")) for r in (sd.get("product_results") or []) if isinstance(r, dict) and r.get("product_id")]),
                    "fixture_ids": fixtures,
                    "readback_matched": readback_matched,
                    "product_readback": product_readback,
                    "stale_cache_detected": stale_cache,
                    "missing_assets": missing_assets,
                    "unchanged_default_template": unchanged_default,
                    "copied_sandbox_preview_rejected": copied_rejected,
                    "source_mode": "mock" if is_mock_mode() else "live",
                    "render_sha256": normalize_sha256(probe.get("render_sha256")),
                    "render_verified": verdict == "passed",
                    "verdict": verdict,
                    "blocking_reasons": list(dict.fromkeys(blocking)),
                    "warnings": warnings,
                    "verification_manifest": _v_manifest,
                    "target_results": probe.get("target_results") if isinstance(probe.get("target_results"), dict) else None,
                    "verified_at": now_iso,
                    "verified_by": actor,
                    "evidence_source": "independent_staging_observation",
                },
            )

            fresh_p["staging_render_verification"] = {
                "verdict": obs_doc["verdict"],
                "render_verified": obs_doc["render_verified"],
                "observation_sha256": obs_doc["observation_sha256"],
                "staging_change_id": staging_change_id,
                "blocking_reasons": obs_doc["blocking_reasons"],
                "verified_at": now_iso,
            }
            approved_observation = (fresh_p.get("staging_approval") or {}).get("staging_observation_sha256")
            # Only a human reviewer's re-verification may invalidate a human
            # staging approval; an agent-triggered failed probe is recorded but
            # promotion re-checks the observation sha before any prod write.
            _verify_actor_obj = resolve_actor(actor)
            _verify_is_human = (
                str(getattr(_verify_actor_obj, "name", "") or "").strip().lower() not in {"", "agent"}
                and str(getattr(_verify_actor_obj, "role", "") or "").strip().lower() != "operator"
            )
            if (
                _verify_is_human
                and fresh_p.get("status") == "staging_approved"
                and (verdict != "passed" or approved_observation != obs_doc["observation_sha256"])
            ):
                hist = list(fresh_p.get("staging_history") or [])
                hist.append(
                    {
                        "invalidated_at": now_iso,
                        "reason": "staging_render_verification_failed" if verdict != "passed" else "staging_observation_replaced",
                        "staging_approval": fresh_p.get("staging_approval"),
                    }
                )
                fresh_p["staging_history"] = hist[-20:]
                fresh_p["staging_approval"] = None
                fresh_p["status"] = "staging_deployed"
            self.plans._replace(fresh_p)
            write_manifest(root, fresh_p)

        log_action(
            actor=actor,
            action="wp_verify_staging_render",
            target="wp_sites",
            target_id=target_staging.id,
            success=(verdict == "passed"),
            details={
                "plan_id": clean_pid,
                "staging_site_id": target_staging.id,
                "verdict": verdict,
                "observation_sha256": obs_doc["observation_sha256"],
                "blocking_reasons": blocking,
            },
        )
        msg = (
            f"Oberoende staging-verifiering ({target_staging.id}): godkänd."
            if verdict == "passed"
            else f"Oberoende staging-verifiering ({target_staging.id}): {verdict} ({', '.join(blocking)})."
        )
        return WpOpsResult(
            ok=(verdict == "passed"),
            message=msg,
            data={
                "ok": verdict == "passed",
                "passed": verdict == "passed",
                "error_class": blocking[0] if blocking else "",
                **obs_doc,
            },
        )

    def verify_deployment(
        self,
        site_id: str,
        plan_id: str,
        *,
        target: str = "auto",
        actor: str,
        bridge_client: Any = None,
        woo_client: Any = None,
        wp_client: Any = None,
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
            deploy_page_id = deploy_meta.get("prod_page_id")
            deploy_page_slug = str(deploy_meta.get("prod_page_slug") or "")
            deploy_page_after_sha = str(deploy_meta.get("prod_page_after_sha256") or "")
            shared_warn = bool(deploy_meta.get("shared_backup_domain_warning"))
        else:
            target_site = stg_site or site
            deploy_meta = stg_dep
            change_id = str(deploy_meta.get("change_id") or "")
            page_url = str(deploy_meta.get("staging_page_url") or deploy_meta.get("preview_url") or "")
            page_status = str(deploy_meta.get("staging_page_status") or "")
            deploy_page_id = deploy_meta.get("staging_page_id")
            deploy_page_slug = ""
            deploy_page_after_sha = str(deploy_meta.get("staging_page_after_sha256") or "")
            shared_warn = False
        primary_transport = str(deploy_meta.get("transport") or "")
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
        sanitized_pd: dict[str, Any] | None = None
        try:
            ws = workspace_root(self.data_dir, owner_site_id, clean_pid)
            pd_data = _load_page_draft(ws / "work")
            if isinstance(pd_data, dict):
                sanitized_pd, _pd_err = _prepare_sanitized_page_draft(pd_data, target_site)
                if not deploy_page_slug and isinstance(sanitized_pd, dict):
                    deploy_page_slug = str(sanitized_pd.get("slug") or "")
                changed_paths = {
                    rel
                    for _op, rel, _nb, _ib in _diff_ops(ws)
                    if rel not in _SANDBOX_ONLY_FILES
                }
                is_standalone = (
                    not changed_paths
                    and not (ws / "work" / "product_edits.json").is_file()
                )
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

        # Independent page content readback (P1-2): check title/slug/content/status/CSS via Bridge or wp_client.
        page_verification: dict[str, Any] | None = None
        if sanitized_pd is not None and (deploy_page_id or deploy_page_slug or "page_draft" in artifact_kinds):
            actual_page_row: dict[str, Any] | None = None
            page_read_error = ""
            if wp_client is not None and callable(getattr(wp_client, "get_page", None)) and deploy_page_id:
                try:
                    actual_page_row = _normalize_page_for_verify(wp_client.get_page(int(deploy_page_id)))
                except Exception as exc:
                    page_read_error = f"WP REST sidläsning misslyckades ({type(exc).__name__})."
            elif (
                primary_transport == "bridge"
                and bc is not None
                and callable(getattr(bc, "pages_read", None))
                and (deploy_page_id or deploy_page_slug)
            ):
                try:
                    raw_p_read = bc.pages_read(
                        page_id=int(deploy_page_id) if deploy_page_id else None,
                        slug=deploy_page_slug,
                    )
                    if isinstance(raw_p_read, dict):
                        actual_page_row = _normalize_page_for_verify(raw_p_read)
                except BridgeError as exc:
                    if exc.status == 404 or exc.error_code == "page_not_found":
                        page_read_error = f"Sida #{deploy_page_id or deploy_page_slug} hittades inte på {target_site.id}."
                        page_check_status = "page_not_found"
                    else:
                        page_read_error = f"Bridge sidåterläsning misslyckades ({exc.error_code or type(exc).__name__})."
                except Exception as exc:
                    page_read_error = f"Bridge sidåterläsning misslyckades ({type(exc).__name__})."

            if page_read_error:
                page_verification = {"ok": False, "checked": True, "mismatches": ["page_unreadable"]}
                if page_check_status in {"ok", "none", "draft_requires_login"}:
                    page_check_status = "content_mismatch"
                issues.append(page_read_error)
            elif actual_page_row is not None:
                page_verification = verify_target_content(
                    expected_page=sanitized_pd,
                    actual_page=actual_page_row,
                    expected_page_id=int(deploy_page_id) if deploy_page_id else None,
                    expected_slug=deploy_page_slug,
                    expected_status=page_status,
                    expected_after_sha256=deploy_page_after_sha,
                    target_site_url=target_site.canonical_url,
                )
                if not page_verification.get("ok"):
                    page_check_status = "content_mismatch"
                    mismatches_txt = ", ".join(page_verification.get("mismatches") or ["innehållsavvikelse"])
                    issues.append(
                        f"Sidinnehåll på {target_site.id} avviker från förväntat utkast ({mismatches_txt})."
                    )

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
                        preserved_drifts = _compare_preserved_fields(
                            erow.get("preserved_snapshot"), expected_after, actual_prod
                        )
                        if preserved_drifts:
                            p_msg = f"Produkt #{pid} bevarade fält ändrades oväntat ({', '.join(preserved_drifts)})."
                            prod_mismatches.append(p_msg)
                            issues.append(p_msg)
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

        # Fresh file readback: the Change Vault record alone never attests
        # that deployed code is still on the target. Re-read every changed
        # file through the bridge and compare SHA-256 against the workspace.
        file_verification: dict[str, Any] | None = None
        try:
            _vroot = workspace_root(self.data_dir, owner_site_id, clean_pid)
            _vcode_ops = [e for e in _diff_ops(_vroot) if e[1] not in _SANDBOX_ONLY_FILES]
        except Exception as exc:
            _LOG.debug("verify_deployment file readback setup failed: %s", type(exc).__name__)
            _vcode_ops = []
        _expected_file_checks = sum(1 for _op, _rel, _nb, _ib in _vcode_ops if _op != "delete" and _nb is not None)
        if _vcode_ops and resolved_target == "production":
            if bc is None:
                file_verification = {
                    "checked_count": 0,
                    "expected_count": _expected_file_checks,
                    "ok": False,
                    "mismatched_paths": [],
                    "reason": "bridge_unavailable",
                }
                issues.append("Filåterläsning saknas (Bridge ej tillgänglig) — kan inte bekräfta att koden finns kvar.")
            else:
                _vreadback = _collect_bridge_readback_verification(
                    target_site,
                    bc,
                    _vcode_ops,
                    component_kind=str(plan.get("component_kind") or plan.get("kind") or ""),
                    component_slug=str(plan.get("component_slug") or plan.get("slug") or ""),
                    page_after_sha256=str(deploy_meta.get("staging_page_after_sha256") or ""),
                    product_results=list(deploy_meta.get("product_results") or []),
                )
                _mismatched_paths = [
                    str(item.get("path") or "")
                    for item in (_vreadback.get("checked_files") or [])
                    if isinstance(item, dict) and item.get("matched") is not True
                ]
                _files_ok = bool(
                    _vreadback.get("files_matched") is True
                    and int(_vreadback.get("files_checked") or 0) == _expected_file_checks
                    and not _mismatched_paths
                )
                file_verification = {
                    "checked_count": int(_vreadback.get("files_checked") or 0),
                    "expected_count": _expected_file_checks,
                    "ok": _files_ok,
                    "mismatched_paths": _mismatched_paths,
                    "bundle_sha256": str(_vreadback.get("bundle_sha256") or ""),
                }
                if not _files_ok:
                    _drift_label = ", ".join(_mismatched_paths) or "ofullständig återläsning"
                    issues.append(
                        f"Kodavvikelse efter deploy ({_drift_label}) — filerna på {target_site.id} matchar inte godkänd revision."
                    )

        verdict = "failed" if issues else ("warn" if warnings else "passed")
        if verdict == "failed":
            delivery_state = "rollback_required" if snapshot_recorded else "verification_failed"
        elif verdict == "warn" and (
            page_check_status in {"bridge_unavailable", "fetch_error", "host_mismatch"}
            or bridge_ok is None
            or (bool(all_change_ids) and not snapshot_recorded)
        ):
            delivery_state = "deployed_unverified"
        else:
            delivery_state = "deployed_verified"
        rb_target = batch_id if len(all_change_ids) > 1 and batch_id else change_id
        recovery_plan: dict[str, Any] | None = None
        if delivery_state in {"rollback_required", "verification_failed", "deployed_unverified"}:
            recovery_plan = {
                "delivery_state": delivery_state,
                "rollback_available": bool(snapshot_recorded and rb_target),
                "rollback_target": rb_target,
                "cli_command": (
                    f"python -m ecom_ops --actor oscar wp rollback --id {target_site.id} --change {rb_target} --confirm"
                    if rb_target
                    else ""
                ),
                "bot_command": f"/wp rollback {rb_target}" if rb_target else "",
                "issues": list(issues),
                "warnings": list(warnings),
            }
        verified_at = self._now().isoformat()
        verification_stages = {
            "write_accepted": bool(all_change_ids),
            "change_persisted": bool(
                snapshot_recorded
                and (product_verification is None or product_verification.get("ok") is True)
                and (file_verification is None or file_verification.get("ok") is True)
                and (page_verification is None or page_verification.get("ok") is True)
            ),
            "result_verified": verdict == "passed",
        }
        ver_summary = {
            "verdict": verdict,
            "delivery_state": delivery_state,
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
            "page_verification": page_verification,
            "batch_id": batch_id,
            "change_id": change_id,
            "change_ids": all_change_ids,
            "snapshot_recorded": snapshot_recorded,
            "product_verification": product_verification,
            "file_verification": file_verification,
            "recovery_plan": recovery_plan,
            "verification_stages": verification_stages,
            "verified_at": verified_at,
            "verified_by": str(actor or ""),
        }
        staging_render_info: dict[str, Any] | None = None
        if resolved_target == "staging":
            try:
                _obs, _obs_err = _load_staging_observation(
                    workspace_root(self.data_dir, owner_site_id, clean_pid),
                    work_sha256=normalize_sha256(plan.get("work_sha256")),
                    staging_change_id=change_id,
                    staging_site_id=target_site.id,
                )
                if isinstance(_obs, dict):
                    staging_render_info = {
                        "verdict": _obs.get("verdict"),
                        "render_verified": bool(_obs.get("render_verified")),
                        "observation_sha256": _obs.get("observation_sha256"),
                        "evidence_source": _obs.get("evidence_source"),
                        "blocking_reasons": list(_obs.get("blocking_reasons") or ()),
                    }
                elif _obs_err:
                    staging_render_info = {"verdict": "missing_or_stale", "render_verified": False, "error": _obs_err}
            except Exception:
                staging_render_info = None
        try:
            with self.plans._locks(owner_site_id, clean_pid):
                fresh_plan = self.plans._row(owner_site_id, clean_pid)
                key = "production_promotion" if resolved_target == "production" else "staging_deploy"
                if (
                    not isinstance(fresh_plan, dict)
                    or fresh_plan.get("work_sha256") != plan.get("work_sha256")
                    or (fresh_plan.get(key) or {}) != deploy_meta
                ):
                    return fail_result(
                        "DeploymentChanged", "Deployen ändrades under kontrollen. Verifiera aktuell version igen.",
                        executed=False, plan_id=clean_pid, site_id=owner_site_id,
                    )
                if resolved_target == "production":
                    fresh_plan["production_verification"] = ver_summary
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
                "delivery_state": delivery_state,
                "page_verification": page_verification,
                "product_verification": product_verification,
                "file_verification": file_verification,
                "recovery_plan": recovery_plan,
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
                "staging_render_verification": staging_render_info or plan.get("staging_render_verification"),
                "live_calls": live_calls,
            },
        )


__all__ = ["StagingPromotionService"]
