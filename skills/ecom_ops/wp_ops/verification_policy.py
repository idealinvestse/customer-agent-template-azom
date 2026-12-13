"""Deterministic server-side VerificationPolicyService for WP & WooCommerce changes.

Unifies mission profile detection, central verifiable/manual acceptance criterion
registries, strict 64-hex revision binding, SHA-256 evidence-digest coherence,
scenario & responsive viewport coverage gates, and per-workspace verification
locking across Telegram, Messenger, Dashboard, CLI, StagingPromotionService,
and DeployOrchestrator.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.process_env import utc_now_iso
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.locks import hold_mutation_locks
from ecom_ops.wp_ops.review.preview_coordinator import _load_page_draft, _load_product_edits
from ecom_ops.wp_ops.review.store import _diff_ops
from ecom_ops.wp_ops.source_scan import iter_source_files
from ecom_ops.wp_ops.static_checks import run_static_checks
from ecom_ops.wp_ops.store import atomic_write_text
from ecom_ops.wp_ops.woo_templates import detect_order_mutations

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SANDBOX_META_LOWER: frozenset[str] = frozenset(
    {"page_draft.json", "product_edits.json", "preview_overlay.json"}
)
_HUMAN_REVIEW_ACTORS: frozenset[str] = frozenset({"jonatan", "oscar"})
_OVERLAY_PRODUCT_FIELDS: frozenset[str] = frozenset(
    {"button_text", "badge_text", "display_price_text", "price", "replacements"}
)

REQUIRED_PURCHASE_FLOW_SCENARIOS: tuple[str, ...] = (
    "paid_order",
    "pending_order",
    "failed_order",
    "guest_checkout",
    "logged_in_customer",
    "invalid_order_key",
    "multi_item_order",
    "coupon_and_shipping",
    "reload_idempotency",
    "responsive_mobile_desktop",
)
REQUIRED_VIEWPORT_CLASSES: tuple[str, ...] = ("mobile", "tablet", "desktop")

EVIDENCE_ARTIFACT_FILES: tuple[str, ...] = (
    "runtime_purchase_flow.json",
    "runtime_order_confirmation.json",
    "runtime_product_test.json",
    "runtime_browser_audit.json",
    "runtime_visual_regression.json",
    "runtime_scope_check.json",
)

VERIFIABLE_ACCEPTANCE_CRITERIA: dict[str, dict[str, str]] = {
    "static_checks_clean": {
        "title": "Statisk PHP-, CSS- och HTML-kontroll utan fel",
        "kind": "static",
    },
    "zero_order_mutations": {
        "title": "Inga osäkra order-, betalnings- eller lagerskrivningar vid rendering",
        "kind": "safety",
    },
    "deploy_coverage_100": {
        "title": "100 % av arbetsytans ändringar är kopplade till deployerbara artifakter",
        "kind": "coverage",
    },
    "page_draft_verified": {
        "title": "Sidutkast (page_draft.json) är giltigt och sanerat utan osäkra skript",
        "kind": "static",
    },
    "change_scope_verified": {
        "title": "Ändringsomfång verifierat utan oavsiktlig läcka till kontrollprodukter",
        "kind": "scope",
    },
    "purchase_flow_runtime_verified": {
        "title": "Fullständig 10-scenariers WooCommerce-köpflödestest i isolerad PHP-körning",
        "kind": "runtime_php",
    },
    "order_confirmation_sections": {
        "title": "Orderbekräftelse renderar produkter, leverans, guider, tillbehör & support i PHP",
        "kind": "runtime_php",
    },
    "dynamic_guides_and_accessories": {
        "title": "Dynamiska monteringsguider & kompatibla tillbehör verifierade utan falsk spårning",
        "kind": "runtime_php",
    },
    "product_runtime_verified": {
        "title": "Enskild produktsida & kontrollprodukt verifierad i isolerad PHP-körning",
        "kind": "runtime_php",
    },
    "checkout_flow_verified": {
        "title": "Kassaflöde (betald, misslyckad & ogiltig ordernyckel) verifierat i PHP-sandlåda",
        "kind": "runtime_php",
    },
    "cart_flow_verified": {
        "title": "Varukorgsflöde (flerprodukt, rabatt & frakt / variant) verifierat i sandlåda",
        "kind": "runtime_php",
    },
    "browser_responsive_verified": {
        "title": "Chrome CDP responsivitet verifierad för mobil, surfplatta & desktop utan fel",
        "kind": "browser",
    },
    "visual_regression_verified": {
        "title": "Visuell PNG-regressionsjämförelse godkänd inom tröskelvärde",
        "kind": "visual",
    },
}

MANUAL_ACCEPTANCE_CRITERIA: dict[str, str] = {
    "brand_copy_tone_review": "Mänsklig granskning av ton, språk och varumärkestext.",
    "legal_compliance_human_review": "Mänsklig granskning av juridisk text, ångerrätt och villkor.",
    "visual_design_human_signoff": "Mänskligt visuellt designgodkännande före produktion.",
    "live_payment_gateway_manual_check": "Manuell kontroll av betalgateway efter staging/prod.",
}


@dataclass(frozen=True)
class VerificationProfile:
    """Deterministic mission/page-type verification profile resolved on the server."""

    profile_id: str
    title: str
    functional_woo: bool
    mandatory_criteria: tuple[str, ...]
    required_scenarios: tuple[str, ...] = ()
    required_viewport_classes: tuple[str, ...] = REQUIRED_VIEWPORT_CLASSES


VERIFICATION_PROFILES: dict[str, VerificationProfile] = {
    "thankyou_page": VerificationProfile(
        profile_id="thankyou_page",
        title="WooCommerce tacksida / orderbekräftelse",
        functional_woo=True,
        mandatory_criteria=(
            "static_checks_clean",
            "zero_order_mutations",
            "deploy_coverage_100",
            "purchase_flow_runtime_verified",
            "order_confirmation_sections",
            "dynamic_guides_and_accessories",
            "change_scope_verified",
            "browser_responsive_verified",
        ),
        required_scenarios=REQUIRED_PURCHASE_FLOW_SCENARIOS,
    ),
    "single_product": VerificationProfile(
        profile_id="single_product",
        title="WooCommerce produktsida & scope",
        functional_woo=True,
        mandatory_criteria=(
            "static_checks_clean",
            "zero_order_mutations",
            "deploy_coverage_100",
            "product_runtime_verified",
            "change_scope_verified",
            "browser_responsive_verified",
        ),
    ),
    "checkout": VerificationProfile(
        profile_id="checkout",
        title="WooCommerce kassaflöde",
        functional_woo=True,
        mandatory_criteria=(
            "static_checks_clean",
            "zero_order_mutations",
            "deploy_coverage_100",
            "checkout_flow_verified",
            "purchase_flow_runtime_verified",
            "change_scope_verified",
            "browser_responsive_verified",
        ),
        required_scenarios=REQUIRED_PURCHASE_FLOW_SCENARIOS,
    ),
    "cart": VerificationProfile(
        profile_id="cart",
        title="WooCommerce varukorg",
        functional_woo=True,
        mandatory_criteria=(
            "static_checks_clean",
            "zero_order_mutations",
            "deploy_coverage_100",
            "cart_flow_verified",
            "change_scope_verified",
            "browser_responsive_verified",
        ),
    ),
    "landing_page": VerificationProfile(
        profile_id="landing_page",
        title="Fristående landningssida (page_draft)",
        functional_woo=False,
        mandatory_criteria=(
            "static_checks_clean",
            "zero_order_mutations",
            "deploy_coverage_100",
            "page_draft_verified",
            "browser_responsive_verified",
        ),
    ),
    "global_theme": VerificationProfile(
        profile_id="global_theme",
        title="Tema- & butiksövergripande ändring",
        functional_woo=False,
        mandatory_criteria=(
            "static_checks_clean",
            "zero_order_mutations",
            "deploy_coverage_100",
            "change_scope_verified",
            "browser_responsive_verified",
        ),
    ),
    "css_only": VerificationProfile(
        profile_id="css_only",
        title="Ren CSS-styling & visuell avgränsning",
        functional_woo=False,
        mandatory_criteria=(
            "static_checks_clean",
            "deploy_coverage_100",
            "change_scope_verified",
            "browser_responsive_verified",
        ),
    ),
}


def is_valid_sha256_hex(value: Any) -> bool:
    """Return True iff ``value`` is a strict 64-hex SHA-256 digest."""
    if not isinstance(value, str):
        return False
    return _SHA256_HEX_RE.fullmatch(value.strip().lower()) is not None


def normalize_sha256(value: Any) -> str:
    """Return canonical lowercase 64-hex SHA-256 string or empty string when invalid."""
    if not isinstance(value, str):
        return ""
    clean = value.strip().lower()
    return clean if _SHA256_HEX_RE.fullmatch(clean) is not None else ""


_VIEWPORT_DEFAULT_WIDTHS: dict[str, int] = {
    "mobile_small": 360,
    "mobile_normal": 390,
    "mobile_large": 430,
    "mobile": 390,
    "tablet": 768,
    "laptop": 1366,
    "desktop": 1920,
}


def viewport_device_class(vp_name: str, *, width: int | None = None) -> str:
    """Map a Chrome CDP viewport name or width into 'mobile', 'tablet', or 'desktop'."""
    low = str(vp_name or "").strip().lower()
    if low in {"mobile_small", "mobile_normal", "mobile_large", "mobile"}:
        return "mobile"
    if low == "tablet":
        return "tablet"
    if low in {"laptop", "desktop"}:
        return "desktop"
    eff_w = width if isinstance(width, int) and width > 0 else _VIEWPORT_DEFAULT_WIDTHS.get(low, 0)
    if 0 < eff_w <= 480:
        return "mobile"
    if 481 <= eff_w <= 1024:
        return "tablet"
    if eff_w >= 1025:
        return "desktop"
    return "unknown"


def classify_viewport_coverage(browser_audit: Mapping[str, Any] | None) -> dict[str, Any]:
    """Inspect ``browser_audit['viewports']`` and determine responsive class coverage."""
    if not isinstance(browser_audit, Mapping):
        return {
            "tested_viewports": [],
            "passing_viewports": [],
            "failed_viewports": [],
            "covered_classes": [],
            "missing_classes": list(REQUIRED_VIEWPORT_CLASSES),
            "full_responsive_coverage": False,
        }
    raw_vps = browser_audit.get("viewports")
    if not isinstance(raw_vps, Mapping) or not raw_vps:
        return {
            "tested_viewports": [],
            "passing_viewports": [],
            "failed_viewports": [],
            "covered_classes": [],
            "missing_classes": list(REQUIRED_VIEWPORT_CLASSES),
            "full_responsive_coverage": False,
        }
    tested: list[str] = []
    passing: list[str] = []
    failed: list[str] = []
    covered_set: set[str] = set()
    for vp_name, vp_data in raw_vps.items():
        name_str = str(vp_name or "").strip()
        if not name_str or not isinstance(vp_data, Mapping):
            continue
        tested.append(name_str)
        raw_w = vp_data.get("width")
        w_int = int(raw_w) if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) else None
        vp_ok = (
            vp_data.get("ok") is True
            and not bool(vp_data.get("horizontal_overflow"))
            and not bool(vp_data.get("overlapping_elements"))
        )
        if vp_ok:
            passing.append(name_str)
            d_cls = viewport_device_class(name_str, width=w_int)
            if d_cls in REQUIRED_VIEWPORT_CLASSES:
                covered_set.add(d_cls)
        else:
            failed.append(name_str)

    covered = [cls for cls in REQUIRED_VIEWPORT_CLASSES if cls in covered_set]
    missing = [cls for cls in REQUIRED_VIEWPORT_CLASSES if cls not in covered_set]
    return {
        "tested_viewports": tested,
        "passing_viewports": passing,
        "failed_viewports": failed,
        "covered_classes": covered,
        "missing_classes": missing,
        "full_responsive_coverage": len(missing) == 0 and len(failed) == 0 and bool(passing),
    }


def _changed_files_from_root(root: Path) -> dict[str, str]:
    """Read modified/added text files from ``work/`` compared against ``base/``."""
    work_dir = root / "work"
    diff_ops = [entry for entry in _diff_ops(root) if entry[1] not in _SANDBOX_META_LOWER]
    out: dict[str, str] = {}
    for op, rel_path, _old_bytes, is_bin in diff_ops:
        if op == "delete" or is_bin:
            continue
        fp = (work_dir / rel_path).resolve()
        if fp.is_symlink() or not fp.is_file():
            continue
        try:
            out[rel_path.replace("\\", "/")] = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return out


def _all_work_code_files(root: Path) -> dict[str, str]:
    work_dir = root / "work"
    if not work_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for fp in sorted(work_dir.rglob("*")):
        if not fp.is_file() or fp.is_symlink():
            continue
        rel = fp.relative_to(work_dir).as_posix()
        if rel.lower() in _SANDBOX_META_LOWER or rel.startswith("."):
            continue
        try:
            out[rel] = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return out


def resolve_verification_profile(
    *,
    ws_root: Path | None = None,
    workspace_files: Mapping[str, str] | None = None,
    page_draft: Mapping[str, Any] | None = None,
    product_edits: Mapping[str, Any] | None = None,
    explicit_profile: str | None = None,
) -> dict[str, Any]:
    """Deterministically detect the active verification profile(s) from workspace diffs."""
    if explicit_profile is not None:
        clean_p = str(explicit_profile or "").strip().lower()
        if clean_p in VERIFICATION_PROFILES:
            prof = VERIFICATION_PROFILES[clean_p]
            return {
                "profile_id": prof.profile_id,
                "detected_profiles": [prof.profile_id],
                "title": prof.title,
                "functional_woo": prof.functional_woo,
                "mandatory_criteria": list(prof.mandatory_criteria),
                "required_scenarios": list(prof.required_scenarios),
                "required_viewport_classes": list(prof.required_viewport_classes),
            }

    pd = page_draft
    pe = product_edits
    norm_files: dict[str, str] = {}
    if ws_root is not None:
        work_dir = ws_root / "work"
        if pd is None:
            pd = _load_page_draft(work_dir)
        if pe is None:
            pe = _load_product_edits(work_dir)
        changed = _changed_files_from_root(ws_root)
        norm_files = changed if changed else _all_work_code_files(ws_root)
    if workspace_files is not None and not norm_files:
        norm_files = {
            rel.strip().replace("\\", "/"): txt
            for rel, txt in iter_source_files(workspace_files)
            if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_LOWER
        }

    detected: list[str] = []
    lower_paths = [rel.lower() for rel in norm_files]
    php_blobs = "\n".join(txt for rel, txt in norm_files.items() if rel.lower().endswith((".php", ".inc", ".phtml")))
    all_blobs = "\n".join(norm_files.values())

    is_thankyou = any(
        hint in p
        for p in lower_paths
        for hint in ("thankyou", "order-received", "order-confirmation", "azom-thankyou")
    ) or bool(re.search(r"\bwoocommerce_thankyou\b|\bazom_ty_", php_blobs))
    if is_thankyou:
        detected.append("thankyou_page")

    is_checkout = any(
        hint in p
        for p in lower_paths
        for hint in ("form-checkout", "review-order", "woocommerce/checkout/payment")
    ) or bool(re.search(r"\bwoocommerce_(?:before|after)?_?checkout", php_blobs))
    if is_checkout:
        detected.append("checkout")

    is_cart = any(
        hint in p
        for p in lower_paths
        for hint in ("woocommerce/cart/", "mini-cart.php", "azom-cart")
    ) or bool(re.search(r"\bwoocommerce_(?:before|after)_cart\b|\bwoocommerce_cart_", php_blobs))
    if is_cart:
        detected.append("cart")

    has_product_overlay = isinstance(pe, Mapping) and any(
        k in pe for k in _OVERLAY_PRODUCT_FIELDS
    )
    has_single_product_php = any(
        "single-product" in p or "azom-product" in p for p in lower_paths
    ) or bool(
        re.search(
            r"@azom-scope\s*:\s*(?:single_product|product_variation|selected_products|product_category)|"
            r"\bwoocommerce_product_single_add_to_cart_text\b|"
            r"\bwoocommerce_(?:before|after)_single_product(?:_summary)?\b|"
            r"\bwoocommerce_single_product_summary\b",
            php_blobs,
        )
    )
    if has_product_overlay or has_single_product_php:
        detected.append("single_product")

    if not detected:
        has_code = any(p.endswith((".php", ".js", ".inc", ".phtml")) for p in lower_paths)
        all_css = bool(lower_paths) and all(p.endswith(".css") for p in lower_paths)
        if pd is not None and not has_code:
            detected.append("landing_page")
        elif all_css and pe is None and pd is None:
            detected.append("css_only")
        elif pe is not None and not has_code:
            # Pure Woo REST catalog product_edits.json without visual overlay or PHP hooks.
            detected.append("landing_page")
        else:
            # Check CSS/all_blobs for thankyou/product hints if no filenames matched
            if re.search(r"\.azom-ty-", all_blobs) and not lower_paths:
                detected.append("thankyou_page")
            else:
                detected.append("global_theme")

    # Deduplicate preserving order
    detected = list(dict.fromkeys(detected))
    primary_id = detected[0]
    primary_prof = VERIFICATION_PROFILES[primary_id]

    merged_criteria: list[str] = []
    merged_scenarios: list[str] = []
    functional_woo = False
    for pid in detected:
        prof = VERIFICATION_PROFILES[pid]
        if prof.functional_woo:
            functional_woo = True
        for c in prof.mandatory_criteria:
            if c not in merged_criteria:
                merged_criteria.append(c)
        for s in prof.required_scenarios:
            if s not in merged_scenarios:
                merged_scenarios.append(s)

    if pd is not None and "page_draft_verified" not in merged_criteria:
        merged_criteria.append("page_draft_verified")

    title = (
        primary_prof.title
        if len(detected) == 1
        else " + ".join(VERIFICATION_PROFILES[d].title for d in detected)
    )
    return {
        "profile_id": primary_id,
        "detected_profiles": detected,
        "title": title,
        "functional_woo": functional_woo,
        "mandatory_criteria": merged_criteria,
        "required_scenarios": merged_scenarios,
        "required_viewport_classes": list(REQUIRED_VIEWPORT_CLASSES),
    }


def compute_evidence_digests(ws_root: Path) -> tuple[dict[str, str | None], str]:
    """Return ``(per_artifact_sha256_map, aggregate_bundle_sha256)`` for a workspace."""
    art_dir = Path(ws_root) / "artifacts"
    digests: dict[str, str | None] = {}
    for fname in EVIDENCE_ARTIFACT_FILES:
        path = art_dir / fname
        if path.is_symlink() or not path.is_file():
            digests[fname] = None
            continue
        try:
            digests[fname] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digests[fname] = None
    canonical = json.dumps(digests, sort_keys=True, separators=(",", ":"))
    bundle_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return digests, bundle_sha


def invalidate_acceptance_verification(ws_root: Path, *, trigger_artifact: str) -> bool:
    """Invalidate ``artifacts/acceptance_verification.json`` when an underlying artifact changes."""
    acc_path = (Path(ws_root) / "artifacts" / "acceptance_verification.json").resolve()
    base = Path(ws_root).resolve()
    if base not in acc_path.parents or acc_path.is_symlink() or not acc_path.is_file():
        return False
    try:
        raw = json.loads(acc_path.read_text(encoding="utf-8"))
        doc = dict(raw) if isinstance(raw, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        doc = {}
    reasons = [str(r) for r in (doc.get("blocking_reasons") or []) if str(r).strip()]
    if "acceptance_evidence_invalidated" not in reasons:
        reasons.insert(0, "acceptance_evidence_invalidated")
    doc["all_met"] = False
    doc["ready_for_staging"] = False
    doc["invalidated"] = True
    doc["invalidated_by"] = str(trigger_artifact or "unknown")[:120]
    doc["invalidated_at"] = utc_now_iso()
    doc["blocking_reasons"] = reasons
    atomic_write_text(acc_path, json.dumps(doc, ensure_ascii=False, indent=2))
    return True


_ACTIVE_TESTS_LOCK = threading.Lock()
_ACTIVE_TESTS: dict[tuple[str, str], int] = {}


@contextlib.contextmanager
def hold_workspace_verification_lock(
    data_dir: Path,
    site_id: str,
    plan_id: str,
    *,
    timeout: float = 30.0,
) -> Iterator[None]:
    """Serialize artifact reads/writes & acceptance verification per workspace."""
    key_tuple = (str(site_id or ""), str(plan_id or ""))
    with _ACTIVE_TESTS_LOCK:
        _ACTIVE_TESTS[key_tuple] = _ACTIVE_TESTS.get(key_tuple, 0) + 1
    try:
        lock_dir = Path(data_dir) / "locks"
        with hold_mutation_locks(f"plan_verify:{site_id}:{plan_id}", timeout=timeout, lock_dir=lock_dir):
            yield
    finally:
        with _ACTIVE_TESTS_LOCK:
            rem = _ACTIVE_TESTS.get(key_tuple, 1) - 1
            if rem <= 0:
                _ACTIVE_TESTS.pop(key_tuple, None)
            else:
                _ACTIVE_TESTS[key_tuple] = rem


def active_verification_count(site_id: str, plan_id: str) -> int:
    """Return count of in-flight verification operations for ``(site_id, plan_id)``."""
    with _ACTIVE_TESTS_LOCK:
        return int(_ACTIVE_TESTS.get((str(site_id or ""), str(plan_id or "")), 0))


def _check_evidence_sha(
    ev: Mapping[str, Any] | None,
    *,
    expected_work_sha: str,
    label: str,
    blocking_reasons: list[str],
) -> tuple[bool, bool]:
    """Return ``(present, valid_for_revision)`` enforcing strict 64-hex revision binding."""
    if not isinstance(ev, Mapping):
        return False, False
    ev_sha = normalize_sha256(ev.get("work_sha256"))
    if not ev_sha:
        blocking_reasons.append(f"missing_evidence_sha256:{label}")
        return True, False
    if not expected_work_sha or ev_sha != expected_work_sha:
        blocking_reasons.append(f"stale_evidence:{label}")
        return True, False
    return True, True


def _validate_page_draft_data(page_draft: Mapping[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(page_draft, Mapping):
        return True, "Inget fristående sidutkast att validera"
    title = str(page_draft.get("title") or "").strip()
    slug = str(page_draft.get("slug") or "").strip()
    body = str(page_draft.get("body_html") or "").strip()
    if not title or not slug or not body:
        return False, "Sidutkast saknar title, slug eller body_html"
    if re.search(r"<\s*script\b|javascript\s*:", body, re.I):
        return False, "Sidutkast innehåller förbjuden skriptkod"
    return True, f"Sidutkast '{slug}' validerat"


def _evaluate_purchase_flow_criterion(
    crit: str,
    *,
    pf: Mapping[str, Any] | None,
    pf_present: bool,
    pf_sha_ok: bool,
) -> tuple[str, bool, str]:
    if not pf_present or not isinstance(pf, Mapping):
        return "unverified", False, "wc_test_purchase_flow har inte körts"
    if not pf_sha_ok:
        detail = (
            "Köpflödestestet saknar giltig revisionshash (work_sha256)"
            if not normalize_sha256(pf.get("work_sha256"))
            else "Köpflödestestet gäller en äldre arbetsyterevision"
        )
        return "failed", False, detail
    if not pf.get("runtime_verified"):
        return "unverified", False, "PHP-exekvering saknas eller misslyckades i köpflödet"

    scenario_rows = {
        str(r.get("scenario") or "").strip(): r
        for r in (pf.get("scenario_results") or ())
        if isinstance(r, Mapping) and str(r.get("scenario") or "").strip()
    }
    if crit in {"order_confirmation_sections", "dynamic_guides_and_accessories"}:
        paid_row = scenario_rows.get("paid_order") or {}
        sec_map = dict(paid_row.get("sections_present") or {})
        required_keys = (
            ("purchased_items", "estimated_delivery", "installation_guides", "accessories_upsells", "support_cta")
            if crit == "order_confirmation_sections"
            else ("installation_guides", "accessories_upsells")
        )
        ok = bool(paid_row.get("passed")) and all(bool(sec_map.get(k)) for k in required_keys)
        return (
            "passed" if ok else "failed",
            ok,
            "Alla dynamiska tacksidesektioner verifierade" if ok else "Saknade dynamiska tacksidesektioner i PHP-utdata",
        )

    if crit == "cart_flow_verified":
        needed = ("multi_item_order", "coupon_and_shipping")
        missing = [sc for sc in needed if sc not in scenario_rows]
        failed = [sc for sc in needed if sc in scenario_rows and not scenario_rows[sc].get("passed")]
        ok = bool(pf.get("passed")) and not missing and not failed
        return (
            "passed" if ok else "failed",
            ok,
            "Varukorgsflöde verifierat i PHP-sandlåda"
            if ok
            else f"Ofullständigt/misslyckat varukorgstest (saknas={missing}, fel={failed})",
        )

    # purchase_flow_runtime_verified & checkout_flow_verified both require ALL 10 mandatory scenarios.
    missing_req = [
        sc
        for sc in REQUIRED_PURCHASE_FLOW_SCENARIOS
        if sc not in scenario_rows or not scenario_rows[sc].get("passed")
    ]
    is_subset = bool(pf.get("is_diagnostic_subset")) or len(scenario_rows) < len(REQUIRED_PURCHASE_FLOW_SCENARIOS)
    if not pf.get("passed"):
        return "failed", False, f"Misslyckade scenarier: {pf.get('failed_scenarios')}"
    if is_subset or missing_req or pf.get("full_matrix_verified") is False:
        return (
            "failed",
            False,
            f"Diagnostiskt deltest räcker inte — kräver samtliga {len(REQUIRED_PURCHASE_FLOW_SCENARIOS)} köpscenarier (saknas/fel: {missing_req})",
        )
    return "passed", True, f"Samtliga {len(REQUIRED_PURCHASE_FLOW_SCENARIOS)}/{len(REQUIRED_PURCHASE_FLOW_SCENARIOS)} köpscenarier godkända i isolerad PHP-körning"


class VerificationPolicyService:
    """Shared server-side verification & acceptance gate for WP/Woo workspaces."""

    @staticmethod
    def resolve_profile(
        *,
        ws_root: Path | None = None,
        workspace_files: Mapping[str, str] | None = None,
        page_draft: Mapping[str, Any] | None = None,
        product_edits: Mapping[str, Any] | None = None,
        explicit_profile: str | None = None,
    ) -> dict[str, Any]:
        return resolve_verification_profile(
            ws_root=ws_root,
            workspace_files=workspace_files,
            page_draft=page_draft,
            product_edits=product_edits,
            explicit_profile=explicit_profile,
        )

    @classmethod
    def evaluate(
        cls,
        *,
        criteria: Iterable[str] | None = None,
        work_sha256: str,
        workspace_files: Mapping[str, str],
        ws_root: Path | None = None,
        page_draft: Mapping[str, Any] | None = None,
        product_edits: Mapping[str, Any] | None = None,
        deploy_coverage: Mapping[str, Any] | None = None,
        purchase_flow_result: Mapping[str, Any] | None = None,
        confirmation_render_result: Mapping[str, Any] | None = None,
        product_test_result: Mapping[str, Any] | None = None,
        browser_audit_result: Mapping[str, Any] | None = None,
        visual_regression_result: Mapping[str, Any] | None = None,
        scope_result: Mapping[str, Any] | None = None,
        explicit_profile: str | None = None,
        enforce_profile_floor: bool = False,
        human_approved_criteria: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Evaluate acceptance criteria with fail-closed P0/P1 invariants."""
        norm_work_sha = normalize_sha256(work_sha256)
        blocking_reasons: list[str] = []
        if not norm_work_sha:
            blocking_reasons.append("invalid_or_missing_work_sha256")

        profile_info = resolve_verification_profile(
            ws_root=ws_root,
            workspace_files=workspace_files,
            page_draft=page_draft,
            product_edits=product_edits,
            explicit_profile=explicit_profile,
        )
        mandatory = list(profile_info["mandatory_criteria"])

        explicit_empty = False
        chosen: list[str] = []
        enforced_floor: list[str] = []
        if criteria is None:
            chosen = list(mandatory)
        else:
            raw_list = [str(c).strip() for c in criteria if str(c or "").strip()]
            if not raw_list:
                explicit_empty = True
                blocking_reasons.append("empty_criteria_list")
                chosen = []
            else:
                deduped = list(dict.fromkeys(raw_list))
                if enforce_profile_floor:
                    enforced_floor = [m for m in mandatory if m not in deduped]
                    chosen = list(dict.fromkeys([*mandatory, *deduped]))
                else:
                    chosen = deduped

        norm_files = {
            rel.strip().replace("\\", "/"): txt
            for rel, txt in iter_source_files(workspace_files or {})
            if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_LOWER
        }
        static_res = run_static_checks(norm_files, component_kind="theme")
        if isinstance(deploy_coverage, Mapping):
            cov = dict(deploy_coverage)
        else:
            from ecom_ops.wp_ops.woo_dev_engine import analyze_deploy_coverage

            cov = analyze_deploy_coverage(
                norm_files,
                page_draft=page_draft,
                product_edits=product_edits,
                work_sha256=norm_work_sha,
                runtime_product_results=product_test_result,
            )

        pf_present, pf_sha_ok = _check_evidence_sha(
            purchase_flow_result,
            expected_work_sha=norm_work_sha,
            label="purchase_flow",
            blocking_reasons=blocking_reasons,
        )
        pr_present, pr_sha_ok = _check_evidence_sha(
            product_test_result,
            expected_work_sha=norm_work_sha,
            label="product_test",
            blocking_reasons=blocking_reasons,
        )
        br_present, br_sha_ok = _check_evidence_sha(
            browser_audit_result,
            expected_work_sha=norm_work_sha,
            label="browser_audit",
            blocking_reasons=blocking_reasons,
        )
        vr_present, vr_sha_ok = _check_evidence_sha(
            visual_regression_result,
            expected_work_sha=norm_work_sha,
            label="visual_regression",
            blocking_reasons=blocking_reasons,
        )
        sc_present, sc_sha_ok = _check_evidence_sha(
            scope_result,
            expected_work_sha=norm_work_sha,
            label="scope_result",
            blocking_reasons=blocking_reasons,
        )
        if isinstance(confirmation_render_result, Mapping):
            _check_evidence_sha(
                confirmation_render_result,
                expected_work_sha=norm_work_sha,
                label="confirmation_render",
                blocking_reasons=blocking_reasons,
            )

        vp_cov = classify_viewport_coverage(browser_audit_result if br_sha_ok else None)
        human_map = {
            str(k).strip(): str(v).strip().lower()
            for k, v in (human_approved_criteria or {}).items()
            if str(k).strip()
        }

        results: list[dict[str, Any]] = []
        pending_human_review: list[str] = []
        unknown_criteria: list[str] = []

        for crit in chosen:
            if crit in MANUAL_ACCEPTANCE_CRITERIA:
                approver = human_map.get(crit, "")
                if approver in _HUMAN_REVIEW_ACTORS:
                    st, ok, msg = "passed", True, f"Manuellt granskad och godkänd av {approver}"
                else:
                    st, ok = "requires_human_review", False
                    msg = f"Kräver mänsklig granskning (Jonatan eller Oscar): {MANUAL_ACCEPTANCE_CRITERIA[crit]}"
                    pending_human_review.append(crit)
            elif crit not in VERIFIABLE_ACCEPTANCE_CRITERIA:
                st, ok = "unknown_criterion", False
                msg = f"Okänt acceptanskriterium '{crit}' saknas i verifieringsregistret och nekas"
                unknown_criteria.append(crit)
                blocking_reasons.append(f"unknown_criterion:{crit}")
            elif crit == "static_checks_clean":
                ok = bool(static_res.get("ok"))
                st = "passed" if ok else "failed"
                msg = "OK" if ok else f"Statisk kontroll misslyckades ({static_res.get('counts')})"
            elif crit == "zero_order_mutations":
                php_all = "\n".join(txt for rel, txt in norm_files.items() if rel.lower().endswith(".php"))
                muts = detect_order_mutations(php_all)
                rt_muts = bool(
                    isinstance(purchase_flow_result, Mapping)
                    and any(
                        (r or {}).get("order_mutated_during_render")
                        for r in (purchase_flow_result.get("scenario_results") or ())
                    )
                )
                ok = not muts and not rt_muts
                st = "passed" if ok else "failed"
                msg = "Ingen ordermutation vid rendering" if ok else "Ordermutation upptäckt vid rendering"
            elif crit in {
                "purchase_flow_runtime_verified",
                "order_confirmation_sections",
                "dynamic_guides_and_accessories",
                "checkout_flow_verified",
                "cart_flow_verified",
            }:
                st, ok, msg = _evaluate_purchase_flow_criterion(
                    crit,
                    pf=purchase_flow_result,
                    pf_present=pf_present,
                    pf_sha_ok=pf_sha_ok,
                )
            elif crit == "product_runtime_verified":
                if not pr_present or not isinstance(product_test_result, Mapping):
                    st, ok, msg = "unverified", False, "wc_runtime_test_product har inte körts"
                elif not pr_sha_ok:
                    st, ok, msg = "failed", False, "Produkttestet saknar giltig/aktuell work_sha256"
                elif not (
                    product_test_result.get("runtime_executed")
                    or product_test_result.get("evidence_class") == "runtime_execution"
                ):
                    st, ok, msg = "unverified", False, "Isolerad PHP-exekvering saknades i produkttestet"
                else:
                    ok = bool(product_test_result.get("passed")) and not bool(
                        product_test_result.get("control_leaked")
                    )
                    st = "passed" if ok else "failed"
                    msg = (
                        "Målprodukt & kontrollprodukt verifierade i PHP-sandlåda"
                        if ok
                        else f"Produkttest misslyckades: {product_test_result.get('mismatches') or 'control_leaked'}"
                    )
            elif crit == "browser_responsive_verified":
                if not br_present or not isinstance(browser_audit_result, Mapping):
                    st, ok, msg = "unverified", False, "Webbläsarkontroll (wp_browser_interact) har inte körts"
                elif not br_sha_ok:
                    detail = (
                        "Webbläsarkontroll saknar giltig revisionshash (work_sha256)"
                        if not normalize_sha256(browser_audit_result.get("work_sha256"))
                        else "Webbläsarkontroll gäller äldre revision"
                    )
                    st, ok, msg = "failed", False, detail
                elif not browser_audit_result.get("browser_verified"):
                    st, ok, msg = "unverified", False, "Riktig webbläsare saknades"
                elif not browser_audit_result.get("ok"):
                    st, ok, msg = "failed", False, "Responsiv layout- eller konsolavvikelse upptäckt"
                elif browser_audit_result.get("console_errors") or browser_audit_result.get("js_exceptions") or browser_audit_result.get("network_errors"):
                    st, ok, msg = "failed", False, "JavaScript- eller nätverksfel upptäcktes i webbläsaren"
                elif not vp_cov["full_responsive_coverage"]:
                    st = "failed"
                    ok = False
                    msg = (
                        "Ofullständig skärmtäckning — kräver mobil, surfplatta och desktop "
                        f"(saknas: {', '.join(vp_cov['missing_classes'])})"
                    )
                else:
                    st, ok = "passed", True
                    msg = (
                        "Chrome CDP verifierad över samtliga skärmklasser: "
                        + ", ".join(vp_cov["covered_classes"])
                    )
            elif crit == "visual_regression_verified":
                if not vr_present or not isinstance(visual_regression_result, Mapping):
                    st, ok, msg = "unverified", False, "Visuell regression (wp_visual_regression) har inte körts"
                elif not vr_sha_ok:
                    st, ok, msg = "failed", False, "Visuell regression saknar giltig/aktuell work_sha256"
                elif not visual_regression_result.get("verified"):
                    st, ok, msg = "unverified", False, "Visuell regression saknar verifierade PNG-par"
                else:
                    ok = bool(visual_regression_result.get("ok")) and bool(
                        visual_regression_result.get("passed", visual_regression_result.get("ok"))
                    )
                    st = "passed" if ok else "failed"
                    msg = "Visuell regression godkänd" if ok else f"Visuell avvikelse upptäckt ({visual_regression_result.get('status')})"
            elif crit == "deploy_coverage_100":
                ok = bool(cov.get("all_changes_deployable")) and float(cov.get("coverage_pct") or 0) >= 100.0
                st = "passed" if ok else "failed"
                msg = "100 % deploy-täckning verifierad" if ok else f"Blockerad: {cov.get('blocking_reasons')}"
            elif crit == "page_draft_verified":
                ok, msg = _validate_page_draft_data(page_draft)
                st = "passed" if ok else "failed"
            else:  # change_scope_verified
                if sc_present and isinstance(scope_result, Mapping):
                    ok = sc_sha_ok and bool(scope_result.get("scope_verified", scope_result.get("ok")))
                    st = "passed" if ok else "failed"
                    msg = (
                        "Ändringsomfång verifierat"
                        if ok
                        else (
                            "Scope-rapport saknar giltig/aktuell work_sha256"
                            if not sc_sha_ok
                            else f"Scope-avvikelse: {scope_result.get('findings')}"
                        )
                    )
                else:
                    from ecom_ops.wp_ops.woo_dev_engine import verify_change_scope

                    sc_auto = verify_change_scope(
                        norm_files,
                        runtime_product_result=product_test_result if pr_sha_ok else None,
                    )
                    ok = bool(sc_auto.get("ok"))
                    st = "passed" if ok else "failed"
                    msg = "Ändringsomfång kontrollerat" if ok else f"Scope-avvikelse: {sc_auto.get('findings')}"

            if not ok and crit in VERIFIABLE_ACCEPTANCE_CRITERIA | MANUAL_ACCEPTANCE_CRITERIA:
                blocking_reasons.append(f"{crit}:{st}")
            results.append({"criterion": crit, "status": st, "ok": ok, "detail": msg})

        if not norm_work_sha or explicit_empty or not results:
            all_met = False
        else:
            all_met = len(blocking_reasons) == 0 and all(r["ok"] for r in results)

        passed_count = sum(1 for r in results if r["ok"])
        return {
            "ok": True,
            "all_met": all_met,
            "ready_for_staging": all_met,
            "work_sha256": norm_work_sha,
            "profile": profile_info["profile_id"],
            "detected_profiles": list(profile_info["detected_profiles"]),
            "mandatory_criteria": list(mandatory),
            "enforced_floor_criteria": enforced_floor,
            "criteria_passed": passed_count,
            "criteria_total": len(results),
            "criteria_results": results,
            "pending_human_review": pending_human_review,
            "unknown_criteria": unknown_criteria,
            "viewport_coverage": vp_cov,
            "blocking_reasons": list(dict.fromkeys(blocking_reasons)),
            "evaluated_at": utc_now_iso(),
        }

    @classmethod
    def check_promotion_gate(
        cls,
        root: Path,
        work_sha256: str,
        *,
        require_acceptance_criteria: bool | None = None,
    ) -> dict[str, Any] | None:
        """Validate server-side acceptance criteria and evidence digests before staging/prod.

        Returns ``None`` if permitted, or an error dict ``{error_class, message, blocking_reasons, ...}``.
        """
        norm_work_sha = normalize_sha256(work_sha256)
        if not norm_work_sha:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Arbetsytan saknar giltig 64-teckens revisionshash (work_sha256).",
                "blocking_reasons": ["invalid_or_missing_work_sha256"],
            }

        profile_info = resolve_verification_profile(ws_root=root)
        acc_path = root / "artifacts" / "acceptance_verification.json"
        acc_exists = acc_path.is_file() or acc_path.is_symlink()

        sandbox_explicitly_off = os.environ.get("AZOM_WP_SANDBOX", "").strip() == "0"
        enforce_full = bool(
            require_acceptance_criteria is True
            or env_flag("AZOM_WP_REQUIRE_ACCEPTANCE")
            or (
                profile_info["functional_woo"]
                and require_acceptance_criteria is not False
                and (not is_mock_mode() or not sandbox_explicitly_off)
            )
        )

        work_dir = root / "work"
        code_files = _all_work_code_files(root)
        page_draft = _load_page_draft(work_dir)
        product_edits = _load_product_edits(work_dir)

        # Even in AZOM_WP_SANDBOX=0 offline mock mode, if a runtime artifact for this revision
        # was already executed and FAILED (or is partial/non-responsive), fail closed immediately.
        art_dir = root / "artifacts"
        for fname in EVIDENCE_ARTIFACT_FILES:
            fpath = art_dir / fname
            if fpath.is_symlink():
                return {
                    "error_class": "AcceptanceCriteriaUnmet",
                    "message": f"Ogiltig symbolisk länk för testartefakt: {fname}.",
                    "blocking_reasons": [f"symlink_artifact:{fname}"],
                }
            if not fpath.is_file():
                continue
            try:
                art_doc = json.loads(fpath.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return {
                    "error_class": "AcceptanceCriteriaUnmet",
                    "message": f"Testartefakten {fname} är korrupt eller oläsbar.",
                    "blocking_reasons": [f"corrupt_artifact:{fname}"],
                }
            if isinstance(art_doc, Mapping) and normalize_sha256(art_doc.get("work_sha256")) == norm_work_sha:
                if fname == "runtime_purchase_flow.json":
                    if art_doc.get("passed") is False or (
                        art_doc.get("runtime_verified") and art_doc.get("full_matrix_verified") is False
                    ):
                        return {
                            "error_class": "AcceptanceCriteriaUnmet",
                            "message": "Köpflödestestet (runtime_purchase_flow.json) är misslyckat eller bara ett deltest.",
                            "blocking_reasons": ["purchase_flow_failed_or_incomplete"],
                            "profile": profile_info["profile_id"],
                        }
                elif fname == "runtime_product_test.json" and art_doc.get("passed") is False:
                    return {
                        "error_class": "AcceptanceCriteriaUnmet",
                        "message": "Produkttestet (runtime_product_test.json) misslyckades.",
                        "blocking_reasons": ["product_runtime_failed"],
                        "profile": profile_info["profile_id"],
                    }
                elif fname == "runtime_browser_audit.json":
                    if art_doc.get("ok") is False or (
                        art_doc.get("browser_verified") and not classify_viewport_coverage(art_doc)["full_responsive_coverage"]
                    ):
                        return {
                            "error_class": "AcceptanceCriteriaUnmet",
                            "message": "Webbläsartestet (runtime_browser_audit.json) misslyckades eller saknar full skärmtäckning.",
                            "blocking_reasons": ["browser_responsive_failed_or_incomplete"],
                            "profile": profile_info["profile_id"],
                        }
                elif fname == "runtime_visual_regression.json" and art_doc.get("ok") is False:
                    return {
                        "error_class": "AcceptanceCriteriaUnmet",
                        "message": "Visuell regression (runtime_visual_regression.json) upptäckte en avvikelse.",
                        "blocking_reasons": ["visual_regression_failed"],
                        "profile": profile_info["profile_id"],
                    }
                elif fname == "runtime_scope_check.json" and art_doc.get("ok") is False:
                    scope_findings = [
                        str(f).strip()
                        for f in (art_doc.get("findings") or ())
                        if str(f).strip()
                    ]
                    only_global_probe = bool(scope_findings) and all(
                        f.startswith("unintended_global_scope:") for f in scope_findings
                    )
                    if enforce_full or acc_exists or not only_global_probe:
                        return {
                            "error_class": "AcceptanceCriteriaUnmet",
                            "message": "Ändringsomfånget (runtime_scope_check.json) blockerade oavsiktlig påverkan.",
                            "blocking_reasons": ["change_scope_failed"],
                            "profile": profile_info["profile_id"],
                        }

        if not acc_exists and not enforce_full:
            return None

        if acc_path.is_symlink() or not acc_path.is_file():
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": (
                    f"Acceptanskriterier för profil '{profile_info['profile_id']}' har inte verifierats "
                    "(kör wp_verify_acceptance_criteria före staging/produktion)."
                ),
                "blocking_reasons": ["acceptance_not_verified"],
                "profile": profile_info["profile_id"],
                "mandatory_criteria": list(profile_info["mandatory_criteria"]),
            }

        try:
            doc = json.loads(acc_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Acceptansverifiering i arbetsytan är korrupt eller oläsbar.",
                "blocking_reasons": ["acceptance_unreadable"],
            }
        if not isinstance(doc, dict):
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Acceptansverifiering saknar giltigt format.",
                "blocking_reasons": ["acceptance_invalid"],
            }
        if doc.get("invalidated") is True:
            trig = str(doc.get("invalidated_by") or "underliggande testartefakt")
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": f"Acceptansrapporten ogiltigförklarades eftersom {trig} uppdaterades — kör om wp_verify_acceptance_criteria.",
                "blocking_reasons": ["acceptance_invalidated", f"invalidated_by:{trig}"],
                "profile": profile_info["profile_id"],
            }
        if normalize_sha256(doc.get("work_sha256")) != norm_work_sha:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Acceptansverifieringen gäller en äldre eller ogiltig arbetsyterevision — kör om wp_verify_acceptance_criteria.",
                "blocking_reasons": ["acceptance_stale_revision"],
                "profile": profile_info["profile_id"],
            }

        current_digests, current_bundle = compute_evidence_digests(root)
        stored_digests = doc.get("evidence_digests")
        stored_bundle = str(doc.get("evidence_bundle_sha256") or "")
        if not isinstance(stored_digests, dict) or stored_digests != current_digests or stored_bundle != current_bundle:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Underliggande testresultat har ändrats sedan acceptansrapporten skapades — kör om wp_verify_acceptance_criteria.",
                "blocking_reasons": ["acceptance_evidence_changed"],
                "profile": profile_info["profile_id"],
            }

        if doc.get("ready_for_staging") is not True:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Alla acceptanskriterier är inte uppfyllda ännu.",
                "blocking_reasons": list(doc.get("blocking_reasons") or ["acceptance_criteria_failed"]),
                "profile": profile_info["profile_id"],
            }

        # Re-verify criterion rows and live server profile floor (guards against forged JSON files)
        recorded_rows = {
            str(r.get("criterion") or ""): r
            for r in (doc.get("criteria_results") or ())
            if isinstance(r, Mapping) and str(r.get("criterion") or "")
        }
        missing_mandatory = [
            c
            for c in profile_info["mandatory_criteria"]
            if c not in recorded_rows or recorded_rows[c].get("ok") is not True
        ]
        if missing_mandatory:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": f"Obligatoriska kriterier för profil '{profile_info['profile_id']}' saknas eller ej godkända.",
                "blocking_reasons": [f"{c}:unmet" for c in missing_mandatory],
                "profile": profile_info["profile_id"],
            }
        # Live server re-check of underlying artifacts against current revision & profile
        loaded = cls.load_evidence_artifacts(root, expected_work_sha=norm_work_sha)
        re_eval = cls.evaluate(
            criteria=list(recorded_rows.keys()),
            work_sha256=norm_work_sha,
            workspace_files=code_files,
            ws_root=root,
            page_draft=page_draft,
            product_edits=product_edits,
            purchase_flow_result=loaded.get("runtime_purchase_flow.json"),
            confirmation_render_result=loaded.get("runtime_order_confirmation.json"),
            product_test_result=loaded.get("runtime_product_test.json"),
            browser_audit_result=loaded.get("runtime_browser_audit.json"),
            visual_regression_result=loaded.get("runtime_visual_regression.json"),
            scope_result=loaded.get("runtime_scope_check.json"),
            enforce_profile_floor=True,
        )
        if re_eval.get("ready_for_staging") is not True:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Serververifiering visade att underliggande acceptansbevis inte uppfyller profilens krav.",
                "blocking_reasons": list(re_eval.get("blocking_reasons") or ["acceptance_criteria_failed"]),
                "profile": profile_info["profile_id"],
            }
        return None

    @staticmethod
    def load_evidence_artifacts(ws_root: Path, *, expected_work_sha: str) -> dict[str, dict[str, Any]]:
        """Read all valid revision-bound ``runtime_*.json`` artifacts cleanly."""
        norm_sha = normalize_sha256(expected_work_sha)
        if not norm_sha:
            return {}
        out: dict[str, dict[str, Any]] = {}
        art_dir = (Path(ws_root) / "artifacts").resolve()
        base = Path(ws_root).resolve()
        for fname in EVIDENCE_ARTIFACT_FILES:
            fpath = (art_dir / fname).resolve()
            if base not in fpath.parents or fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                parsed = json.loads(fpath.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(parsed, dict):
                continue
            if normalize_sha256(parsed.get("work_sha256")) == norm_sha:
                out[fname] = parsed
        return out

    @classmethod
    def inspect_workspace_summary(
        cls,
        ws_root: Path,
        *,
        work_sha256: str = "",
    ) -> dict[str, Any]:
        """Pure read-only summary for Telegram / Messenger / Dashboard reports (never writes disk)."""
        root = Path(ws_root)
        profile_info = resolve_verification_profile(ws_root=root)
        art_dir = root / "artifacts"
        acc_path = art_dir / "acceptance_verification.json"

        acc_doc: dict[str, Any] | None = None
        if acc_path.is_file() and not acc_path.is_symlink():
            try:
                raw_acc = json.loads(acc_path.read_text(encoding="utf-8"))
                if isinstance(raw_acc, dict):
                    acc_doc = raw_acc
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                acc_doc = None

        norm_sha = normalize_sha256(work_sha256)
        if not norm_sha and isinstance(acc_doc, dict):
            norm_sha = normalize_sha256(acc_doc.get("work_sha256"))

        def _read_unfiltered(fname: str) -> dict[str, Any] | None:
            p = art_dir / fname
            if not p.is_file() or p.is_symlink():
                return None
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                return d if isinstance(d, dict) else None
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return None

        pf = _read_unfiltered("runtime_purchase_flow.json")
        br = _read_unfiltered("runtime_browser_audit.json")
        vr = _read_unfiltered("runtime_visual_regression.json")

        acc_stale = bool(
            isinstance(acc_doc, dict)
            and norm_sha
            and normalize_sha256(acc_doc.get("work_sha256")) != norm_sha
        )
        acc_invalidated = bool(isinstance(acc_doc, dict) and acc_doc.get("invalidated") is True)
        digest_mismatch = False
        if isinstance(acc_doc, dict) and not acc_invalidated and not acc_stale and norm_sha:
            cur_d, cur_b = compute_evidence_digests(root)
            if acc_doc.get("evidence_digests") != cur_d or acc_doc.get("evidence_bundle_sha256") != cur_b:
                digest_mismatch = True

        criteria_rows = (
            list(acc_doc.get("criteria_results") or ())
            if isinstance(acc_doc, dict) and not acc_stale and not acc_invalidated and not digest_mismatch
            else []
        )
        criteria_total = len(criteria_rows) if criteria_rows else len(profile_info["mandatory_criteria"])
        criteria_passed = sum(1 for r in criteria_rows if isinstance(r, Mapping) and r.get("ok") is True)
        pending_human = (
            [str(r.get("criterion")) for r in criteria_rows if isinstance(r, Mapping) and r.get("status") == "requires_human_review"]
            if criteria_rows
            else []
        )

        vp_cov = classify_viewport_coverage(br)
        return {
            "profile_id": profile_info["profile_id"],
            "detected_profiles": list(profile_info["detected_profiles"]),
            "functional_woo": profile_info["functional_woo"],
            "mandatory_criteria": list(profile_info["mandatory_criteria"]),
            "acceptance_present": acc_doc is not None,
            "acceptance_ready": bool(
                isinstance(acc_doc, dict)
                and acc_doc.get("ready_for_staging") is True
                and not acc_invalidated
                and not acc_stale
                and not digest_mismatch
            ),
            "acceptance_invalidated": acc_invalidated,
            "acceptance_invalidated_by": str((acc_doc or {}).get("invalidated_by") or ""),
            "acceptance_stale": acc_stale,
            "acceptance_evidence_changed": digest_mismatch,
            "criteria_passed": criteria_passed,
            "criteria_total": criteria_total,
            "pending_human_review": pending_human,
            "blocking_reasons": list((acc_doc or {}).get("blocking_reasons") or []),
            "purchase_flow": {
                "present": pf is not None,
                "passed": bool((pf or {}).get("passed")),
                "runtime_verified": bool((pf or {}).get("runtime_verified")),
                "passed_count": int((pf or {}).get("passed_count") or 0),
                "total_count": int((pf or {}).get("total_count") or 0),
                "is_diagnostic_subset": bool((pf or {}).get("is_diagnostic_subset")),
                "full_matrix_verified": bool((pf or {}).get("full_matrix_verified")),
            },
            "browser_audit": {
                "present": br is not None,
                "ok": bool((br or {}).get("ok")),
                "browser_verified": bool((br or {}).get("browser_verified")),
                "covered_classes": vp_cov["covered_classes"],
                "missing_classes": vp_cov["missing_classes"],
                "full_responsive_coverage": vp_cov["full_responsive_coverage"],
            },
            "visual_regression": {
                "present": vr is not None,
                "ok": bool((vr or {}).get("ok")),
                "status": str((vr or {}).get("status") or ""),
                "worst_diff_ratio": vr.get("worst_diff_ratio", vr.get("diff_ratio")) if isinstance(vr, dict) else None,
            },
        }


__all__ = [
    "EVIDENCE_ARTIFACT_FILES",
    "MANUAL_ACCEPTANCE_CRITERIA",
    "REQUIRED_PURCHASE_FLOW_SCENARIOS",
    "REQUIRED_VIEWPORT_CLASSES",
    "VERIFIABLE_ACCEPTANCE_CRITERIA",
    "VERIFICATION_PROFILES",
    "VerificationPolicyService",
    "VerificationProfile",
    "active_verification_count",
    "classify_viewport_coverage",
    "compute_evidence_digests",
    "hold_workspace_verification_lock",
    "invalidate_acceptance_verification",
    "is_valid_sha256_hex",
    "normalize_sha256",
    "resolve_verification_profile",
    "viewport_device_class",
]
