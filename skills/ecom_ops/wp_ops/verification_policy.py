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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.process_env import utc_now_iso
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.change_impact import analyze_workspace_change_impact
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.locks import hold_mutation_locks
from ecom_ops.wp_ops.mission_contract import (
    MISSION_REQUIREMENT_CATALOG,
    canonicalize_mission_contract,
    has_dynamic_surface_page_draft_conflict,
    implied_profiles_and_criteria,
    reconstruct_legacy_mission_contract,
)
from ecom_ops.wp_ops.review.preview_coordinator import _load_page_draft, _load_product_edits
from ecom_ops.wp_ops.review.workspace_io import read_manifest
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
REQUIRED_PRICING_SCENARIOS: tuple[str, ...] = (
    "paid_order",
    "multi_item_order",
    "coupon_and_shipping",
)
REQUIRED_VIEWPORT_CLASSES: tuple[str, ...] = ("mobile", "tablet", "desktop")

EVIDENCE_ARTIFACT_FILES: tuple[str, ...] = (
    "runtime_purchase_flow.json",
    "runtime_order_confirmation.json",
    "stage_evidence_preview.json",
    "runtime_cart_flow.json",
    "runtime_checkout_flow.json",
    "runtime_product_test.json",
    "runtime_product_interactions.json",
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
    "product_catalog_fields_verified": {
        "title": "Kommersiella WooCommerce-produktfält & begränsning validerade",
        "kind": "catalog",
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
    "order_pricing_and_totals_verified": {
        "title": "Enhetspriser, radsummor, moms/frakt/rabatt och totalsumma verifierade i PHP-körning",
        "kind": "runtime_php",
    },
    "order_product_images_verified": {
        "title": "Produktbilder/tumnaglar renderas giltigt med fallback när bild saknas",
        "kind": "runtime_php",
    },
    "product_runtime_verified": {
        "title": "Enskild produktsida & kontrollprodukt verifierad i isolerad PHP-körning",
        "kind": "runtime_php",
    },
    "product_interactions_verified": {
        "title": "Produktvariationer, SKU, köpknapp & varukorgstillägg verifierade i PHP-sandlåda",
        "kind": "runtime_php",
    },
    "checkout_flow_verified": {
        "title": "Kassaflöde (validering, frakt, betalningsfel & totalsumma) verifierat i PHP-sandlåda",
        "kind": "runtime_php",
    },
    "cart_flow_verified": {
        "title": "Varukorgsflöde (antal, borttagning, kupong, moms & frakt) verifierat i PHP-sandlåda",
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

CRITERION_EARLIEST_PHASE: dict[str, str] = {
    "brand_copy_tone_review": "pre_staging",
    "legal_compliance_human_review": "pre_staging",
    "visual_design_human_signoff": "staging",
    "live_payment_gateway_manual_check": "post_production",
}

CRITERION_SHORT_CODES: dict[str, str] = {
    "brand_copy_tone_review": "bct",
    "legal_compliance_human_review": "leg",
    "visual_design_human_signoff": "vis",
    "live_payment_gateway_manual_check": "pay",
}

SHORT_CODE_TO_CRITERION: dict[str, str] = {v: k for k, v in CRITERION_SHORT_CODES.items()}


def criterion_short_code(criterion: str) -> str:
    """Return compact <=12-char callback token for a criterion ID (fits Telegram 64-byte limit)."""
    clean = str(criterion or "").strip()
    if clean in CRITERION_SHORT_CODES:
        return CRITERION_SHORT_CODES[clean]
    return "c_" + hashlib.sha256(clean.encode("utf-8")).hexdigest()[:8]


def resolve_criterion_from_token(token: str) -> str:
    """Resolve compact callback token or full criterion name to a registered criterion."""
    clean = str(token or "").strip()
    if clean in SHORT_CODE_TO_CRITERION:
        return SHORT_CODE_TO_CRITERION[clean]
    if clean in MANUAL_ACCEPTANCE_CRITERIA or clean in VERIFIABLE_ACCEPTANCE_CRITERIA:
        return clean
    for crit in (*MANUAL_ACCEPTANCE_CRITERIA, *VERIFIABLE_ACCEPTANCE_CRITERIA):
        if criterion_short_code(crit) == clean:
            return crit
    return ""


def criterion_earliest_phase(
    criterion: str,
    *,
    mission_contract: Mapping[str, Any] | None = None,
) -> str:
    """Return earliest verifiable phase: 'sandbox', 'pre_staging', 'staging', or 'post_production'."""
    clean = str(criterion or "").strip()
    if isinstance(mission_contract, Mapping):
        for raw_req in mission_contract.get("requirements") or ():
            if not isinstance(raw_req, Mapping):
                continue
            rid = str(raw_req.get("requirement_id") or "")
            meta = MISSION_REQUIREMENT_CATALOG.get(rid) or {}
            req_crit = str(raw_req.get("criterion") or meta.get("criterion") or "").strip()
            if req_crit == clean:
                ph = str(raw_req.get("earliest_phase") or meta.get("earliest_phase") or "").strip().lower()
                if ph in {"sandbox", "pre_staging", "staging", "post_production"}:
                    return ph
    if clean in CRITERION_EARLIEST_PHASE:
        return CRITERION_EARLIEST_PHASE[clean]
    return "sandbox"


def _parse_iso_dt(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _disk_staging_observation_sha(ws_root: Path | None) -> str:
    """Return the on-disk staging observation sha, or a sentinel when missing/corrupt.

    The sentinel never equals a recorded review sha, so a deleted or tampered
    ``staging_observation.json`` invalidates staging-phase criterion reviews
    instead of silently keeping them approved.
    """
    if ws_root is None:
        return ""
    try:
        from ecom_ops.wp_ops.staging_promotion import _load_staging_observation

        doc, err = _load_staging_observation(Path(ws_root))
        if err or not isinstance(doc, dict):
            return "__missing_staging_observation__"
        return str(doc.get("observation_sha256") or "").strip() or "__missing_staging_observation__"
    except Exception:
        return "__missing_staging_observation__"


def load_trusted_criterion_reviews(
    ws_root: Path | None,
    *,
    work_sha256: str,
    contract_sha256: str = "",
    contract_revision: int = 0,
    evidence_bundle_sha256: str = "",
    staging_change_id: str = "",
    staging_observation_sha256: str = "",
    plan_row: Mapping[str, Any] | None = None,
    mission_contract: Mapping[str, Any] | None = None,
    now_iso: str = "",
) -> dict[str, dict[str, Any]]:
    """Load & validate persisted criterion reviews against revision, contract, evidence, staging snapshot & TTL."""
    raw_reviews: Any = None
    if isinstance(plan_row, Mapping) and isinstance(plan_row.get("criterion_reviews"), Mapping):
        raw_reviews = plan_row.get("criterion_reviews")
    elif ws_root is not None:
        try:
            manifest = read_manifest(ws_root)
            if isinstance(manifest.get("criterion_reviews"), Mapping):
                raw_reviews = manifest.get("criterion_reviews")
        except (OSError, ValueError, RuntimeError):
            raw_reviews = None
    if not isinstance(raw_reviews, Mapping):
        return {}

    norm_work = normalize_sha256(work_sha256)
    norm_contract = normalize_sha256(contract_sha256)
    now_dt = _parse_iso_dt(now_iso or utc_now_iso())
    valid_map: dict[str, dict[str, Any]] = {}

    for raw_crit, raw_rec in raw_reviews.items():
        crit = str(raw_crit or "").strip()
        if not crit or not isinstance(raw_rec, Mapping):
            continue
        rec = dict(raw_rec)
        decision = str(rec.get("decision") or "").strip().lower()
        reviewer = str(rec.get("reviewed_by") or "").strip().lower()
        phase = criterion_earliest_phase(crit, mission_contract=mission_contract)
        status = "stale"
        reason = ""
        exp_dt = _parse_iso_dt(rec.get("expires_at"))

        if decision not in {"approved", "rejected"}:
            reason = "invalid_decision"
        elif reviewer not in _HUMAN_REVIEW_ACTORS:
            reason = "non_human_reviewer"
        elif not norm_work or normalize_sha256(rec.get("work_sha256")) != norm_work:
            reason = "work_sha256_mismatch"
        elif norm_contract and normalize_sha256(rec.get("contract_sha256")) != norm_contract:
            reason = "contract_sha256_mismatch"
        elif contract_revision > 0 and int(rec.get("contract_revision") or 0) not in (0, contract_revision):
            reason = "contract_revision_mismatch"
        elif (
            evidence_bundle_sha256
            and str(rec.get("evidence_bundle_sha256") or "").strip()
            and str(rec.get("evidence_bundle_sha256") or "").strip() != evidence_bundle_sha256
        ):
            reason = "evidence_bundle_changed"
        elif (
            phase == "staging"
            and staging_change_id
            and str(rec.get("staging_change_id") or "").strip() != staging_change_id
        ):
            reason = "staging_change_mismatch"
        elif (
            phase == "staging"
            and staging_observation_sha256
            and str(rec.get("staging_observation_sha256") or "").strip() != staging_observation_sha256
        ):
            reason = "staging_observation_changed"
        elif (
            phase == "staging"
            and staging_change_id
            and not str(rec.get("staging_observation_sha256") or "").strip()
        ):
            reason = "staging_observation_missing"
        elif exp_dt is not None and now_dt is not None and now_dt >= exp_dt:
            status = "expired"
            reason = "expired"
        else:
            status = decision

        valid_map[crit] = {
            **rec,
            "criterion": crit,
            "phase": phase,
            "trusted_status": status,
            "invalidation_reason": reason,
        }
    return valid_map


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
    "product_catalog": VerificationProfile(
        profile_id="product_catalog",
        title="WooCommerce produktkatalog (REST-fält & läsbarhet)",
        functional_woo=False,
        mandatory_criteria=(
            "deploy_coverage_100",
            "product_catalog_fields_verified",
            "zero_order_mutations",
            "change_scope_verified",
        ),
    ),
    "global_theme": VerificationProfile(
        profile_id="global_theme",
        title="Tema- & butiksövergripande ändring",
        functional_woo=False,
        mandatory_criteria=("static_checks_clean",),
    ),
    "css_only": VerificationProfile(
        profile_id="css_only",
        title="Ren CSS-styling & visuell avgränsning",
        functional_woo=False,
        mandatory_criteria=("static_checks_clean",),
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
    header_overlap_vps: list[str] = []
    covered_set: set[str] = set()
    for vp_name, vp_data in raw_vps.items():
        name_str = str(vp_name or "").strip()
        if not name_str or not isinstance(vp_data, Mapping):
            continue
        tested.append(name_str)
        raw_w = vp_data.get("width")
        w_int = int(raw_w) if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) else None
        has_hdr_ov = isinstance(vp_data.get("header_overlap"), Mapping) and bool(vp_data["header_overlap"].get("detected"))
        if has_hdr_ov:
            header_overlap_vps.append(name_str)
        vp_ok = (
            vp_data.get("ok") is True
            and not bool(vp_data.get("horizontal_overflow"))
            and not bool(vp_data.get("overlapping_elements"))
            and not has_hdr_ov
        )
        if vp_ok:
            passing.append(name_str)
            d_cls = viewport_device_class(name_str, width=w_int)
            if d_cls in REQUIRED_VIEWPORT_CLASSES:
                covered_set.add(d_cls)
        else:
            failed.append(name_str)

    for hov in browser_audit.get("header_overlap_viewports") or ():
        s_hov = str(hov or "").strip()
        if s_hov and s_hov not in header_overlap_vps:
            header_overlap_vps.append(s_hov)
            if s_hov not in failed:
                failed.append(s_hov)

    covered = [cls for cls in REQUIRED_VIEWPORT_CLASSES if cls in covered_set]
    missing = [cls for cls in REQUIRED_VIEWPORT_CLASSES if cls not in covered_set]
    return {
        "tested_viewports": tested,
        "passing_viewports": passing,
        "failed_viewports": failed,
        "header_overlap_viewports": header_overlap_vps,
        "covered_classes": covered,
        "missing_classes": missing,
        "full_responsive_coverage": len(missing) == 0 and len(failed) == 0 and bool(passing),
    }


def _changed_files_from_root(root: Path) -> dict[str, str]:
    """Read modified/added text files from ``work/`` compared against ``base/``."""
    impact = analyze_workspace_change_impact(ws_root=root)
    return dict(impact.changed_text_files)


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
            raw = fp.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw:
            continue
        try:
            out[rel] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return out


_PROFILE_PRIORITY: tuple[str, ...] = (
    "thankyou_page",
    "checkout",
    "cart",
    "single_product",
    "global_theme",
    "landing_page",
    "product_catalog",
    "css_only",
)


def _explicit_mission_contract(
    ws_root: Path | None,
    explicit_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    if isinstance(explicit_contract, Mapping) and explicit_contract:
        return None if explicit_contract.get("legacy_reconstructed") else canonicalize_mission_contract(explicit_contract)
    if ws_root is not None:
        manifest = read_manifest(Path(ws_root))
        mc = manifest.get("mission_contract")
        if isinstance(mc, Mapping) and mc and not mc.get("legacy_reconstructed"):
            return canonicalize_mission_contract(mc)
    return None


def _load_mission_contract(
    ws_root: Path | None,
    explicit_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    if isinstance(explicit_contract, Mapping) and explicit_contract:
        return canonicalize_mission_contract(explicit_contract)
    if ws_root is not None:
        manifest = read_manifest(Path(ws_root))
        mc = manifest.get("mission_contract")
        if isinstance(mc, Mapping) and mc:
            return canonicalize_mission_contract(mc)
        # Legacy plans predate MissionContract: reconstruct (and gate on) the
        # fallback contract instead of silently treating requirements as none.
        if isinstance(manifest, Mapping) and str(manifest.get("plan_id") or "").strip():
            try:
                impact = analyze_workspace_change_impact(ws_root=Path(ws_root))
                reconstructed = reconstruct_legacy_mission_contract(dict(manifest), impact)
                # Gates enforce the reconstructed criteria immediately; the
                # human scope-confirmation block remains a status/confirm flow,
                # not a silent bypass back to "no contract".
                return canonicalize_mission_contract(
                    {**reconstructed, "requires_scope_confirmation": False}
                )
            except Exception:
                return None
    return None


_NEXT_ACTION_BY_CRITERION: dict[str, str] = {
    "purchase_flow_runtime_verified": "wc_test_purchase_flow",
    "order_confirmation_sections": "wc_runtime_render_confirmation",
    "dynamic_guides_and_accessories": "wc_test_purchase_flow",
    "order_pricing_and_totals_verified": "wc_test_purchase_flow",
    "order_product_images_verified": "wc_runtime_render_confirmation",
    "cart_flow_verified": "wc_test_cart_flow",
    "checkout_flow_verified": "wc_test_checkout_flow",
    "product_runtime_verified": "wc_test_product_interactions",
    "product_interactions_verified": "wc_test_product_interactions",
    "browser_responsive_verified": "wp_browser_interact",
    "visual_regression_verified": "wp_visual_regression",
    "static_checks_clean": "wp_workspace_static_checks",
    "deploy_coverage_100": "wp_verify_deploy_coverage",
    "change_scope_verified": "wp_verify_change_scope",
    "page_draft_verified": "wp_preview_page",
    "zero_order_mutations": "wp_workspace_static_checks",
    "product_catalog_fields_verified": "wp_verify_deploy_coverage",
    "brand_copy_tone_review": "human_criterion_review:brand_copy_tone_review",
    "legal_compliance_human_review": "human_criterion_review:legal_compliance_human_review",
    "visual_design_human_signoff": "human_criterion_review:visual_design_human_signoff",
    "live_payment_gateway_manual_check": "human_criterion_review:live_payment_gateway_manual_check",
}

_EVIDENCE_REF_BY_CRITERION: dict[str, str] = {
    "purchase_flow_runtime_verified": "artifacts/runtime_purchase_flow.json",
    "order_confirmation_sections": "artifacts/runtime_order_confirmation.json",
    "dynamic_guides_and_accessories": "artifacts/runtime_purchase_flow.json",
    "order_pricing_and_totals_verified": "artifacts/runtime_purchase_flow.json",
    "order_product_images_verified": "artifacts/runtime_order_confirmation.json",
    "cart_flow_verified": "artifacts/runtime_cart_flow.json",
    "checkout_flow_verified": "artifacts/runtime_checkout_flow.json",
    "product_runtime_verified": "artifacts/runtime_product_test.json",
    "product_interactions_verified": "artifacts/runtime_product_interactions.json",
    "browser_responsive_verified": "artifacts/runtime_browser_audit.json",
    "visual_regression_verified": "artifacts/runtime_visual_regression.json",
    "change_scope_verified": "artifacts/runtime_scope_check.json",
    "static_checks_clean": "artifacts/acceptance_verification.json",
    "deploy_coverage_100": "artifacts/acceptance_verification.json",
    "zero_order_mutations": "artifacts/acceptance_verification.json",
    "page_draft_verified": "work/page_draft.json",
    "product_catalog_fields_verified": "work/product_edits.json",
}


def resolve_verification_profile(
    *,
    ws_root: Path | None = None,
    workspace_files: Mapping[str, str] | None = None,
    page_draft: Mapping[str, Any] | None = None,
    product_edits: Mapping[str, Any] | None = None,
    explicit_profile: str | None = None,
    mission_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically detect the union of active verification profile(s) from workspace diffs + MissionContract."""
    impact = analyze_workspace_change_impact(
        ws_root=ws_root,
        workspace_files=workspace_files,
        page_draft=page_draft,
        product_edits=product_edits,
    )
    loaded_mc = _load_mission_contract(ws_root, mission_contract)
    explicit_mc = _explicit_mission_contract(ws_root, mission_contract)
    mc_profiles, mc_criteria, mc_blocks = implied_profiles_and_criteria(loaded_mc)

    detected = [p for p in impact.detected_profiles if p in VERIFICATION_PROFILES]
    for mcp in mc_profiles:
        if mcp in VERIFICATION_PROFILES and mcp not in detected:
            detected.append(mcp)

    # An explicit profile may ONLY add requirements — never downgrade detected impact.
    if explicit_profile is not None:
        clean_p = str(explicit_profile or "").strip().lower()
        if clean_p in VERIFICATION_PROFILES and clean_p not in detected:
            detected.append(clean_p)

    if not detected:
        detected = ["global_theme"]

    ordered = [p for p in _PROFILE_PRIORITY if p in detected]
    for p in detected:
        if p not in ordered:
            ordered.append(p)
    detected = ordered

    primary_id = detected[0]
    primary_prof = VERIFICATION_PROFILES[primary_id]

    merged_criteria: list[str] = []
    merged_scenarios: list[str] = []
    functional_woo = bool(impact.functional_woo)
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

    for mcc in mc_criteria:
        if mcc in (VERIFIABLE_ACCEPTANCE_CRITERIA | MANUAL_ACCEPTANCE_CRITERIA) and mcc not in merged_criteria:
            merged_criteria.append(mcc)

    if impact.has_page_draft and "page_draft_verified" not in merged_criteria:
        merged_criteria.append("page_draft_verified")
    if impact.has_commercial_product_edits and "product_catalog_fields_verified" not in merged_criteria:
        merged_criteria.append("product_catalog_fields_verified")
    if impact.has_visual_change and "browser_responsive_verified" not in merged_criteria:
        merged_criteria.append("browser_responsive_verified")
    if impact.catalog_wide_impact and "change_scope_verified" not in merged_criteria:
        merged_criteria.append("change_scope_verified")

    all_blocks = list(dict.fromkeys([*impact.blocking_reasons, *mc_blocks]))
    has_pd_conflict = has_dynamic_surface_page_draft_conflict(
        impact.changed_text_files or workspace_files,
        has_page_draft=impact.has_page_draft or isinstance(page_draft, Mapping),
        mission_contract=explicit_mc,
        is_explicit_contract=explicit_mc is not None,
    )
    if has_pd_conflict and "dynamic_surface_static_page_draft_conflict" not in all_blocks:
        all_blocks.append("dynamic_surface_static_page_draft_conflict")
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
        "catalog_wide_impact": impact.catalog_wide_impact,
        "unknown_woo_signals": list(impact.unknown_woo_signals),
        "uninspectable_files": list(impact.uninspectable_files),
        "requires_investigation": impact.requires_investigation,
        "blocking_reasons": all_blocks,
        "contract_sha256": str((loaded_mc or {}).get("contract_sha256") or ""),
        "contract_revision": int((loaded_mc or {}).get("contract_revision") or 0),
        "mission_id": str((loaded_mc or {}).get("mission_id") or ""),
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


def _read_evidence_generation_doc(ws_root: Path) -> dict[str, Any]:
    gen_path = (Path(ws_root) / "artifacts" / ".evidence_generation.json").resolve()
    base = Path(ws_root).resolve()
    if base not in gen_path.parents or gen_path.is_symlink() or not gen_path.is_file():
        return {"generation": 0, "per_artifact": {}}
    try:
        raw = json.loads(gen_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"generation": 0, "per_artifact": {}}
        per_art = {
            str(k): max(0, int(v or 0))
            for k, v in (raw.get("per_artifact") or {}).items()
            if str(k).strip()
        } if isinstance(raw.get("per_artifact"), Mapping) else {}
        return {"generation": max(0, int(raw.get("generation") or 0)), "per_artifact": per_art}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return {"generation": 0, "per_artifact": {}}


def read_evidence_generation(ws_root: Path, *, artifact: str = "") -> int:
    """Return current workspace (or per-artifact) evidence generation integer."""
    doc = _read_evidence_generation_doc(ws_root)
    clean_art = Path(str(artifact or "")).name if str(artifact or "").strip() else ""
    if clean_art:
        return int(doc["per_artifact"].get(clean_art) or 0)
    return int(doc["generation"] or 0)


def bump_evidence_generation(ws_root: Path, *, artifact: str = "") -> int:
    """Atomically increment and persist workspace and optional per-artifact generation counter."""
    gen_path = (Path(ws_root) / "artifacts" / ".evidence_generation.json").resolve()
    base = Path(ws_root).resolve()
    if base not in gen_path.parents or gen_path.is_symlink():
        raise ValueError("Invalid workspace artifacts path")
    doc = _read_evidence_generation_doc(ws_root)
    next_global = int(doc["generation"] or 0) + 1
    per_art = dict(doc["per_artifact"])
    clean_art = Path(str(artifact or "")).name if str(artifact or "").strip() else ""
    next_art = int(per_art.get(clean_art) or 0) + 1 if clean_art else next_global
    if clean_art:
        per_art[clean_art] = next_art
    gen_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        gen_path,
        json.dumps(
            {
                "generation": next_global,
                "per_artifact": per_art,
                "updated_at": utc_now_iso(),
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    return next_art if clean_art else next_global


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
    expected_contract_sha: str = "",
    label: str,
    blocking_reasons: list[str],
) -> tuple[bool, bool]:
    """Return ``(present, valid_for_revision)`` enforcing strict 64-hex revision + contract binding."""
    if not isinstance(ev, Mapping):
        return False, False
    ev_sha = normalize_sha256(ev.get("work_sha256"))
    if not ev_sha:
        blocking_reasons.append(f"missing_evidence_sha256:{label}")
        return True, False
    if not expected_work_sha or ev_sha != expected_work_sha:
        blocking_reasons.append(f"stale_evidence:{label}")
        return True, False
    ev_contract_sha = normalize_sha256(ev.get("contract_sha256"))
    if expected_contract_sha and ev_contract_sha and ev_contract_sha != expected_contract_sha:
        blocking_reasons.append(f"stale_contract:{label}")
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


def _validate_product_catalog_data(
    product_edits: Mapping[str, Any] | None,
    *,
    workspace_files: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    if not isinstance(product_edits, Mapping):
        return True, "Inga katalogändringar i product_edits.json"
    from ecom_ops.wp_ops.staging_promotion import _validate_product_edits

    specs, err = _validate_product_edits(
        dict(product_edits),
        workspace_files=dict(workspace_files) if isinstance(workspace_files, Mapping) else None,
    )
    if err is not None:
        return False, str(err.message or err.error_class or "Ogiltiga produktfält")
    return True, f"Kommersiella produktfält validerade ({len(specs)} produkt(er))"


def _read_raw_artifact_if_exists(ws_root: Path | None, fname: str) -> dict[str, Any] | None:
    if ws_root is None:
        return None
    target = (Path(ws_root) / "artifacts" / fname).resolve()
    base = Path(ws_root).resolve()
    if base not in target.parents or target.is_symlink() or not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return dict(raw) if isinstance(raw, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _evaluate_surface_runtime_criterion(
    crit: str,
    *,
    res: Mapping[str, Any] | None,
    present: bool,
    sha_ok: bool,
    missing_tool: str,
    surface_label: str,
) -> tuple[str, bool, str]:
    if not present or not isinstance(res, Mapping):
        return "unverified", False, f"{missing_tool} har inte körts"
    if not sha_ok:
        detail = (
            f"{surface_label} saknar giltig revisionshash (work_sha256)"
            if not normalize_sha256(res.get("work_sha256"))
            else f"{surface_label} gäller en äldre eller ändrad arbetsyterevision"
        )
        return "stale", False, detail
    exec_st = str(res.get("execution_status") or "").strip().lower()
    if exec_st == "stale":
        return "stale", False, f"{surface_label} avvisades som inaktuell"
    if exec_st == "unavailable":
        return "unavailable", False, f"{surface_label} kunde inte köras i PHP-sandlåda ({res.get('failure_class') or 'unavailable'})"
    rt_ok = bool(res.get("runtime_executed") or res.get("runtime_verified"))
    if not rt_ok:
        return "unavailable", False, f"{surface_label} saknar verklig PHP-sandlådeexekvering"
    if res.get("order_mutated_during_render"):
        return "failed", False, f"{surface_label} muterade orderdata under rendering"
    asserts = res.get("assertions_executed")
    asserts_count = int(asserts) if isinstance(asserts, (int, float)) and not isinstance(asserts, bool) else len(list(res.get("assertions") or ()))
    if asserts_count <= 0:
        return "failed", False, f"{surface_label} saknar körda runtime-påståenden (assertions_executed=0)"
    passed = bool(res.get("passed")) and (not exec_st or exec_st == "passed")
    if passed:
        return "passed", True, f"{surface_label} verifierad i PHP-sandlåda ({asserts_count} kontroller)"
    issues = [str(x) for x in (res.get("issues") or ()) if str(x).strip()]
    fail_cls = str(res.get("failure_class") or "").strip()
    detail = f"{surface_label} misslyckades ({', '.join(issues[:3]) or fail_cls or 'failed'})"
    return "failed", False, detail


def _evaluate_purchase_flow_criterion(
    crit: str,
    *,
    pf: Mapping[str, Any] | None,
    pf_present: bool,
    pf_sha_ok: bool,
    conf: Mapping[str, Any] | None = None,
    conf_present: bool = False,
    conf_sha_ok: bool = False,
) -> tuple[str, bool, str]:
    if crit in {"order_confirmation_sections", "dynamic_guides_and_accessories"}:
        # Prefer confirmation_render_result when current and executed, or combine with paid_order in purchase_flow.
        if (
            crit == "order_confirmation_sections"
            and conf_present
            and conf_sha_ok
            and isinstance(conf, Mapping)
            and conf.get("runtime_executed") is True
            and conf.get("simulated") is not True
        ):
            conf_sec = dict(conf.get("sections_present") or {})
            req_keys = (
                "purchased_items",
                "estimated_delivery",
                "installation_guides",
                "accessories_upsells",
                "support_cta",
            )
            if bool(conf.get("passed")) and all(bool(conf_sec.get(k)) for k in req_keys):
                return "passed", True, "Alla dynamiska tacksidesektioner verifierade via PHP-orderrendering"
            if conf.get("passed") is False:
                return (
                    "failed",
                    False,
                    f"Orderbekräftelserendering misslyckades ({conf.get('issues') or conf.get('php_errors') or 'sections_missing'})",
                )

    if not pf_present or not isinstance(pf, Mapping):
        if crit == "order_confirmation_sections" and conf_present and isinstance(conf, Mapping) and not conf_sha_ok:
            return "stale", False, "Orderbekräftelserendering gäller en äldre arbetsyterevision"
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


def _evaluate_pricing_or_images_criterion(
    crit: str,
    *,
    pf: Mapping[str, Any] | None,
    pf_present: bool,
    pf_sha_ok: bool,
    conf: Mapping[str, Any] | None,
    conf_present: bool,
    conf_sha_ok: bool,
    expected_currency: str = "",
) -> tuple[str, bool, str]:
    candidates: list[Mapping[str, Any]] = []
    if conf_present and conf_sha_ok and isinstance(conf, Mapping):
        candidates.append(conf)
    if pf_present and pf_sha_ok and isinstance(pf, Mapping):
        candidates.append(pf)

    if not candidates:
        if (conf_present and not conf_sha_ok) or (pf_present and not pf_sha_ok):
            return "stale", False, "Pris-/bildverifiering gäller en äldre eller ändrad arbetsyterevision"
        return "unverified", False, "wc_test_purchase_flow eller wc_runtime_render_confirmation har inte körts"

    rt_cands = [
        c
        for c in candidates
        if (c.get("runtime_verified") is True or c.get("runtime_executed") is True)
        and c.get("simulated") is not True
    ]
    if not rt_cands:
        return "unavailable", False, "Kräver verklig PHP-exekvering för att verifiera priser och bilder"

    if crit == "order_pricing_and_totals_verified":
        _pricing_fail_markers = (
            "totals_mismatch",
            "totals_not_in_scoped",
            "conflicting_total",
            "totals_block_missing",
            "line_item_total_missing",
            "line_item_name_missing",
            "discount_total_not_rendered",
            "shipping_total_not_rendered",
            "tax_total_not_rendered",
            "currency_mismatch",
            "order_totals_mismatch",
        )
        exp_cur = str(expected_currency or "").strip().upper()
        pf_exec_cands = [
            c
            for c in rt_cands
            if isinstance(c.get("scenario_results"), list)
        ]
        if crit == "order_pricing_and_totals_verified":
            for src in rt_cands:
                issues = [str(x) for x in (src.get("issues") or ()) if str(x).strip()]
                if any(any(m in i for m in _pricing_fail_markers) for i in issues):
                    return "failed", False, f"Pris-/summamatchning misslyckades ({', '.join(issues[:3])})"
                src_cur = str(src.get("currency") or "").strip().upper()
                if exp_cur and src_cur and src_cur != exp_cur:
                    return "failed", False, f"Valutaavvikelse ({src_cur} != {exp_cur}) i prisbevis"
                if src.get("pricing_verified") is False:
                    return "failed", False, "Priskontroll misslyckades i enskild rendering"

            if not pf_exec_cands:
                return (
                    "unverified",
                    False,
                    "Kräver komplett prisverifiering via wc_test_purchase_flow (paid_order, multi_item_order, coupon_and_shipping)",
                )

            all_verified_matrices = False
            for src in pf_exec_cands:
                scen_rows = list(src.get("scenario_results") or ())
                if not scen_rows:
                    return "unverified", False, "Köpflödesmatrisen saknar scenariorader"
                seen_names: list[str] = []
                by_name: dict[str, Mapping[str, Any]] = {}
                for row in scen_rows:
                    if not isinstance(row, Mapping):
                        continue
                    sname = str(row.get("scenario") or "").strip()
                    if not sname:
                        continue
                    if sname in by_name:
                        return "failed", False, f"Dubblett av prisscenario i matrisen: {sname}"
                    by_name[sname] = row
                    seen_names.append(sname)

                missing = [req for req in REQUIRED_PRICING_SCENARIOS if req not in by_name]
                paid_rows = [by_name[req] for req in REQUIRED_PRICING_SCENARIOS if req in by_name]
                # If all paid rows present are hook_only_no_pricing_rendered, return explicit non-passing status.
                if paid_rows and all(
                    isinstance(r.get("pricing_evidence"), Mapping)
                    and r["pricing_evidence"].get("reason") == "hook_only_no_pricing_rendered"
                    for r in paid_rows
                ):
                    return (
                        "pending_staging_pricing",
                        False,
                        "Hook-tillägg utan egen prismall måste verifieras mot installerad WooCommerce på staging",
                    )
                if missing:
                    # Check any present row for hard failures first before reporting missing coverage.
                    for row in by_name.values():
                        r_issues = [str(x) for x in (row.get("issues") or ()) if str(x).strip()]
                        if any(any(m in i for m in _pricing_fail_markers) for i in r_issues):
                            return (
                                "failed",
                                False,
                                f"Pris-/summamatchning misslyckades i {row.get('scenario')} ({', '.join(r_issues[:3])})",
                            )
                    return (
                        "unverified",
                        False,
                        f"Saknar obligatoriska prisscenarier: {', '.join(missing)}",
                    )
                src_runtime_ok = (
                    (src.get("runtime_verified") is True or src.get("runtime_executed") is True)
                    and src.get("simulated") is not True
                )
                for req in REQUIRED_PRICING_SCENARIOS:
                    row = by_name[req]
                    row_cur = str(row.get("currency") or "").strip().upper()
                    if exp_cur and row_cur and row_cur != exp_cur:
                        return "failed", False, f"Valutaavvikelse i {req} ({row_cur} != {exp_cur})"
                    row_issues = [str(x) for x in (row.get("issues") or ()) if str(x).strip()]
                    if any(any(m in i for m in _pricing_fail_markers) for i in row_issues):
                        return (
                            "failed",
                            False,
                            f"Pris-/summamatchning misslyckades i {req} ({', '.join(row_issues[:3])})",
                        )
                    evidence = row.get("pricing_evidence") if isinstance(row.get("pricing_evidence"), Mapping) else {}
                    if evidence and evidence.get("scoped") is False:
                        return "failed", False, f"Prisverifiering saknar scoped totalblock-bevis i {req}"
                    if row.get("pricing_verified") is False or row.get("passed") is False:
                        return (
                            "failed",
                            False,
                            f"Prisverifiering misslyckades i {req}",
                        )
                    has_explicit_row_rt = ("runtime_executed" in row) or ("runtime_verified" in row)
                    row_runtime_ok = (
                        (row.get("runtime_executed") is True or row.get("runtime_verified") is True)
                        if has_explicit_row_rt
                        else src_runtime_ok
                    ) and row.get("simulated") is not True
                    if not row_runtime_ok:
                        return "unverified", False, f"Prisscenario {req} saknar verklig PHP-exekvering"
                    if row.get("pricing_verified") is not True or row.get("passed") is not True:
                        return (
                            "failed",
                            False,
                            f"Prisverifiering saknas eller misslyckades i {req}",
                        )
                all_verified_matrices = True
            if all_verified_matrices:
                return (
                    "passed",
                    True,
                    "Priser, radsummor, moms/frakt/rabatt och totalsumma verifierade i synligt totalblock över samtliga betalscenarier",
                )
            return "unverified", False, "Renderutdata saknar bevisad pris-, valuta- och totalbeloppsverifiering"

    # order_product_images_verified
    for src in rt_cands:
        img_issues = [str(x) for x in (src.get("image_issues") or ()) if str(x).strip()]
        issues = [str(x) for x in (src.get("issues") or ()) if str(x).strip()]
        if "missing_product_image_data" in img_issues or "missing_product_image_data" in issues:
            return "unverified", False, "Produktbildsdata saknas i orderfixturen (missing_product_image_data)"
        if img_issues:
            return "failed", False, f"Produktbildskontroll misslyckades ({', '.join(img_issues[:3])})"
        if src.get("images_verified") is True:
            return "passed", True, "Produktbilder/tumnaglar med fallback för saknad bild verifierade i PHP-körning"
    return "unverified", False, "Produktbilder har ännu inte verifierats i renderad PHP-output"


def format_upfront_policy_summary_sv(
    contract: Mapping[str, Any] | None,
    profile_info: Mapping[str, Any] | None = None,
) -> str:
    """Build a concise Swedish upfront policy summary before authoring starts."""
    if not isinstance(contract, Mapping) or not contract:
        return ""
    store_loc = str(contract.get("store_locale") or contract.get("locale") or "sv")
    store_cur = str(contract.get("store_currency") or "")
    cur_ver = bool(contract.get("currency_verified"))
    cur_note = ""
    if store_cur:
        cur_note = f"{store_cur} ({'verifierad' if cur_ver else 'härledd'})"
    else:
        cur_note = "ej observerad ännu"
    reqs = [
        str(r.get("label_sv") or r.get("requirement_id") or "")
        for r in (contract.get("requirements") or ())
        if isinstance(r, Mapping) and r.get("requirement_id")
    ]
    crits: list[str] = []
    if isinstance(profile_info, Mapping):
        crits = [str(c) for c in (profile_info.get("mandatory_criteria") or ()) if str(c)]
    parts = [
        f"Butiksspråk: {store_loc}",
        f"Butiksvaluta: {cur_note}",
        f"Dialogspråk: {contract.get('chat_locale') or 'sv'}",
    ]
    if reqs:
        parts.append("Krav: " + "; ".join(reqs[:6]))
    if crits:
        parts.append("Obligatoriska kontroller före staging: " + ", ".join(crits[:8]))
    return " | ".join(parts)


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
        mission_contract: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return resolve_verification_profile(
            ws_root=ws_root,
            workspace_files=workspace_files,
            page_draft=page_draft,
            product_edits=product_edits,
            explicit_profile=explicit_profile,
            mission_contract=mission_contract,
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
        cart_flow_result: Mapping[str, Any] | None = None,
        checkout_flow_result: Mapping[str, Any] | None = None,
        product_test_result: Mapping[str, Any] | None = None,
        product_interactions_result: Mapping[str, Any] | None = None,
        browser_audit_result: Mapping[str, Any] | None = None,
        visual_regression_result: Mapping[str, Any] | None = None,
        scope_result: Mapping[str, Any] | None = None,
        explicit_profile: str | None = None,
        enforce_profile_floor: bool = False,
        human_approved_criteria: Mapping[str, str] | None = None,
        mission_contract: Mapping[str, Any] | None = None,
        phase: str = "all",
        plan_row: Mapping[str, Any] | None = None,
        staging_observation: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate acceptance criteria with fail-closed P0/P1 invariants + MissionContract union."""
        norm_work_sha = normalize_sha256(work_sha256)
        blocking_reasons: list[str] = []
        if not norm_work_sha:
            blocking_reasons.append("invalid_or_missing_work_sha256")

        loaded_mc = _load_mission_contract(ws_root, mission_contract)
        expected_contract_sha = normalize_sha256((loaded_mc or {}).get("contract_sha256"))
        profile_info = resolve_verification_profile(
            ws_root=ws_root,
            workspace_files=workspace_files,
            page_draft=page_draft,
            product_edits=product_edits,
            explicit_profile=explicit_profile,
            mission_contract=loaded_mc,
        )
        for impact_reason in profile_info.get("blocking_reasons") or ():
            if impact_reason not in blocking_reasons:
                blocking_reasons.append(str(impact_reason))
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

        if ws_root is not None:
            if purchase_flow_result is None:
                purchase_flow_result = _read_raw_artifact_if_exists(ws_root, "runtime_purchase_flow.json")
            if confirmation_render_result is None:
                confirmation_render_result = _read_raw_artifact_if_exists(ws_root, "runtime_order_confirmation.json")
            if cart_flow_result is None:
                cart_flow_result = _read_raw_artifact_if_exists(ws_root, "runtime_cart_flow.json")
            if checkout_flow_result is None:
                checkout_flow_result = _read_raw_artifact_if_exists(ws_root, "runtime_checkout_flow.json")
            if product_test_result is None:
                product_test_result = _read_raw_artifact_if_exists(ws_root, "runtime_product_test.json")
            if product_interactions_result is None:
                product_interactions_result = _read_raw_artifact_if_exists(ws_root, "runtime_product_interactions.json")
            if browser_audit_result is None:
                browser_audit_result = _read_raw_artifact_if_exists(ws_root, "runtime_browser_audit.json")
            if visual_regression_result is None:
                visual_regression_result = _read_raw_artifact_if_exists(ws_root, "runtime_visual_regression.json")
            if scope_result is None:
                scope_result = _read_raw_artifact_if_exists(ws_root, "runtime_scope_check.json")

        norm_files = {
            rel.strip().replace("\\", "/"): txt
            for rel, txt in iter_source_files(workspace_files or {})
            if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_LOWER
        }
        baseline_files: dict[str, str] = {}
        if ws_root is not None:
            for folder_name in ("base", "origin"):
                folder = ws_root / folder_name
                if folder.is_dir():
                    for fp in sorted(folder.rglob("*")):
                        if not fp.is_file() or fp.is_symlink():
                            continue
                        rel_b = fp.relative_to(folder).as_posix()
                        if rel_b.lower() in _SANDBOX_META_LOWER or rel_b.startswith("."):
                            continue
                        try:
                            raw_b = fp.read_bytes()
                        except OSError:
                            continue
                        if b"\x00" not in raw_b and len(raw_b) <= 65536:
                            baseline_files[rel_b] = raw_b.decode("utf-8", errors="replace")
        static_res = run_static_checks(
            norm_files,
            component_kind="theme",
            baseline_files=baseline_files or None,
            fail_on_medium=False,
        )
        if isinstance(deploy_coverage, Mapping):
            cov = dict(deploy_coverage)
        else:
            from ecom_ops.wp_ops.woo_dev_engine import analyze_deploy_coverage

            cov = analyze_deploy_coverage(
                norm_files,
                page_draft=page_draft,
                product_edits=product_edits,
                work_sha256=norm_work_sha,
                runtime_product_results=product_interactions_result or product_test_result,
            )

        pf_present, pf_sha_ok = _check_evidence_sha(
            purchase_flow_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="purchase_flow",
            blocking_reasons=blocking_reasons,
        )
        pr_present, pr_sha_ok = _check_evidence_sha(
            product_test_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="product_test",
            blocking_reasons=blocking_reasons,
        )
        br_present, br_sha_ok = _check_evidence_sha(
            browser_audit_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="browser_audit",
            blocking_reasons=blocking_reasons,
        )
        vr_present, vr_sha_ok = _check_evidence_sha(
            visual_regression_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="visual_regression",
            blocking_reasons=blocking_reasons,
        )
        sc_present, sc_sha_ok = _check_evidence_sha(
            scope_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="scope_result",
            blocking_reasons=blocking_reasons,
        )
        cf_present, cf_sha_ok = _check_evidence_sha(
            cart_flow_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="cart_flow",
            blocking_reasons=blocking_reasons,
        )
        chk_present, chk_sha_ok = _check_evidence_sha(
            checkout_flow_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="checkout_flow",
            blocking_reasons=blocking_reasons,
        )
        pi_present, pi_sha_ok = _check_evidence_sha(
            product_interactions_result,
            expected_work_sha=norm_work_sha,
            expected_contract_sha=expected_contract_sha,
            label="product_interactions",
            blocking_reasons=blocking_reasons,
        )
        conf_present = False
        conf_sha_ok = False
        if isinstance(confirmation_render_result, Mapping):
            conf_present, conf_sha_ok = _check_evidence_sha(
                confirmation_render_result,
                expected_work_sha=norm_work_sha,
                expected_contract_sha=expected_contract_sha,
                label="confirmation_render",
                blocking_reasons=blocking_reasons,
            )

        vp_cov = classify_viewport_coverage(browser_audit_result if br_sha_ok else None)
        human_map = {
            str(k).strip(): str(v).strip().lower()
            for k, v in (human_approved_criteria or {}).items()
            if str(k).strip()
        }
        cur_bundle_sha = ""
        if ws_root is not None:
            _cur_d, cur_bundle_sha = compute_evidence_digests(ws_root)
        stg_dep = (
            plan_row.get("staging_deploy")
            if isinstance(plan_row, Mapping) and isinstance(plan_row.get("staging_deploy"), Mapping)
            else {}
        )
        stg_obs_sha = ""
        if isinstance(staging_observation, Mapping):
            stg_obs_sha = str(staging_observation.get("observation_sha256") or "").strip()
        elif stg_dep:
            # Trust only the on-disk observation: a deleted/corrupt file must
            # invalidate staging-phase reviews, not fall back to plan metadata.
            stg_obs_sha = _disk_staging_observation_sha(ws_root)
        elif isinstance(plan_row, Mapping) and isinstance(plan_row.get("staging_render_verification"), Mapping):
            stg_obs_sha = str(plan_row["staging_render_verification"].get("observation_sha256") or "").strip()

        trusted_reviews = load_trusted_criterion_reviews(
            ws_root,
            work_sha256=norm_work_sha,
            contract_sha256=expected_contract_sha,
            contract_revision=int((loaded_mc or {}).get("contract_revision") or 0),
            evidence_bundle_sha256=cur_bundle_sha,
            staging_change_id=str(stg_dep.get("change_id") or "").strip(),
            staging_observation_sha256=stg_obs_sha,
            plan_row=plan_row,
            mission_contract=loaded_mc,
        )
        eff_phase = str(phase or "all").strip().lower()
        mc_req_crits = {
            str(r.get("criterion") or (MISSION_REQUIREMENT_CATALOG.get(str(r.get("requirement_id") or "")) or {}).get("criterion") or "").strip()
            for r in ((loaded_mc or {}).get("requirements") or ())
            if isinstance(r, Mapping)
        }

        results: list[dict[str, Any]] = []
        pending_human_review: list[str] = []
        pending_staging_reviews: list[str] = []
        pending_post_production_reviews: list[str] = []
        unknown_criteria: list[str] = []

        for crit in chosen:
            if crit in MANUAL_ACCEPTANCE_CRITERIA:
                crit_phase = criterion_earliest_phase(crit, mission_contract=loaded_mc)
                approver = human_map.get(crit, "")
                trec = trusted_reviews.get(crit) or {}
                t_status = str(trec.get("trusted_status") or "")
                t_actor = str(trec.get("reviewed_by") or "").strip().lower()
                if approver in _HUMAN_REVIEW_ACTORS:
                    st, ok, msg = "passed", True, f"Manuellt granskad och godkänd av {approver}"
                elif t_status == "rejected":
                    st, ok = "rejected", False
                    msg = f"Avvisad av {t_actor or 'granskare'} — kräver ny åtgärd och godkännande"
                    pending_human_review.append(crit)
                elif not approver and t_status == "approved" and t_actor in _HUMAN_REVIEW_ACTORS:
                    st, ok, msg = "passed", True, f"Manuellt granskad och godkänd av {t_actor}"
                elif crit_phase == "post_production" and (eff_phase in {"pre_staging", "staging"} or (not approver and crit in mc_req_crits)):
                    st, ok = "pending_post_production", True
                    msg = f"Väntar efter produktionssättning: {MANUAL_ACCEPTANCE_CRITERIA[crit]}"
                    pending_post_production_reviews.append(crit)
                elif crit_phase == "staging" and eff_phase == "pre_staging":
                    st, ok = "pending_staging", True
                    msg = f"Verifieras först på staging: {MANUAL_ACCEPTANCE_CRITERIA[crit]}"
                    pending_staging_reviews.append(crit)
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
                "order_pricing_and_totals_verified",
                "order_product_images_verified",
            }:
                exp_mc_currency = str(
                    (loaded_mc.get("store_currency") if isinstance(loaded_mc, Mapping) else "") or ""
                ).strip().upper()
                st, ok, msg = _evaluate_pricing_or_images_criterion(
                    crit,
                    pf=purchase_flow_result,
                    pf_present=pf_present,
                    pf_sha_ok=pf_sha_ok,
                    conf=confirmation_render_result,
                    conf_present=conf_present,
                    conf_sha_ok=conf_sha_ok,
                    expected_currency=exp_mc_currency,
                )
            elif crit in {
                "purchase_flow_runtime_verified",
                "order_confirmation_sections",
                "dynamic_guides_and_accessories",
            }:
                st, ok, msg = _evaluate_purchase_flow_criterion(
                    crit,
                    pf=purchase_flow_result,
                    pf_present=pf_present,
                    pf_sha_ok=pf_sha_ok,
                    conf=confirmation_render_result,
                    conf_present=conf_present,
                    conf_sha_ok=conf_sha_ok,
                )
                if ok and crit == "dynamic_guides_and_accessories" and any(
                    req.get("requirement_id") == "per_product_installation_guides"
                    for req in (loaded_mc or {}).get("requirements", ())
                ) and (purchase_flow_result or {}).get("guide_isolation_verified") is not True:
                    st, ok, msg = "unverified", False, "Separata produktguider har inte verifierats."
            elif crit == "cart_flow_verified":
                st, ok, msg = _evaluate_surface_runtime_criterion(
                    crit,
                    res=cart_flow_result,
                    present=cf_present,
                    sha_ok=cf_sha_ok,
                    missing_tool="wc_test_cart_flow",
                    surface_label="Varukorgstestet",
                )
            elif crit == "checkout_flow_verified":
                st, ok, msg = _evaluate_surface_runtime_criterion(
                    crit,
                    res=checkout_flow_result,
                    present=chk_present,
                    sha_ok=chk_sha_ok,
                    missing_tool="wc_test_checkout_flow",
                    surface_label="Kassaflödestestet",
                )
            elif crit == "product_interactions_verified":
                st, ok, msg = _evaluate_surface_runtime_criterion(
                    crit,
                    res=product_interactions_result,
                    present=pi_present,
                    sha_ok=pi_sha_ok,
                    missing_tool="wc_test_product_interactions",
                    surface_label="Produktvariationstestet",
                )
            elif crit == "product_runtime_verified":
                if pi_present:
                    st, ok, msg = _evaluate_surface_runtime_criterion(
                        crit,
                        res=product_interactions_result,
                        present=pi_present,
                        sha_ok=pi_sha_ok,
                        missing_tool="wc_test_product_interactions",
                        surface_label="Produktvariationstestet",
                    )
                elif not pr_present or not isinstance(product_test_result, Mapping):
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
                elif browser_audit_result.get("header_overlap_viewports") or vp_cov.get("header_overlap_viewports"):
                    ov_list = list(dict.fromkeys([*(browser_audit_result.get("header_overlap_viewports") or ()), *(vp_cov.get("header_overlap_viewports") or ())]))
                    st, ok, msg = "failed", False, f"Sticky/fixed sidhuvud överlappar innehåll i viewport: {', '.join(ov_list)}"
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
                    _vr_threshold = visual_regression_result.get("max_diff_ratio")
                    _vr_within_cap = not isinstance(_vr_threshold, (int, float)) or isinstance(
                        _vr_threshold, bool
                    ) or float(_vr_threshold) <= 0.05
                    ok = (
                        bool(visual_regression_result.get("ok"))
                        and bool(visual_regression_result.get("passed", visual_regression_result.get("ok")))
                        and bool(_vr_within_cap)
                        and not visual_regression_result.get("hidden_required_controls")
                        and not visual_regression_result.get("mobile_overflow_detected")
                        and not visual_regression_result.get("protected_drift_detected")
                    )
                    st = "passed" if ok else "failed"
                    msg = "Visuell regression godkänd" if ok else f"Visuell avvikelse upptäckt ({visual_regression_result.get('status')})"
            elif crit == "deploy_coverage_100":
                ok = bool(cov.get("all_changes_deployable")) and float(cov.get("coverage_pct") or 0) >= 100.0
                st = "passed" if ok else "failed"
                msg = "100 % deploy-täckning verifierad" if ok else f"Blockerad: {cov.get('blocking_reasons')}"
            elif crit == "page_draft_verified":
                if "dynamic_surface_static_page_draft_conflict" in blocking_reasons:
                    ok = False
                    msg = (
                        "Konflikt: work/page_draft.json kan inte användas som levererbar fil för en dynamisk "
                        "WooCommerce-sida; flytta designen till artifacts/design_reference.json."
                    )
                else:
                    ok, msg = _validate_page_draft_data(page_draft)
                st = "passed" if ok else "failed"
            elif crit == "product_catalog_fields_verified":
                ok, msg = _validate_product_catalog_data(product_edits, workspace_files=norm_files)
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

        if isinstance(plan_row, Mapping):
            p_run = plan_row.get("check_run") if isinstance(plan_row.get("check_run"), Mapping) else {}
            run_matches_sha = bool(p_run) and normalize_sha256(p_run.get("work_sha256")) == norm_work_sha
            p_status = str(plan_row.get("status") or "").strip().lower()
            if run_matches_sha and p_status in {"checks_incomplete", "tests_failed"}:
                if p_status not in blocking_reasons:
                    blocking_reasons.append(p_status)
                for crow in plan_row.get("checks") or ():
                    if (
                        isinstance(crow, Mapping)
                        and crow.get("policy") == "required"
                        and crow.get("status") in {"unavailable", "failed"}
                    ):
                        c_reason = f"check_{crow['status']}:{crow.get('job')}"
                        if c_reason not in blocking_reasons:
                            blocking_reasons.append(c_reason)

        if not norm_work_sha or explicit_empty or not results:
            all_met = False
        else:
            all_met = len(blocking_reasons) == 0 and all(r["ok"] for r in results)

        passed_count = sum(1 for r in results if r["ok"])
        crit_by_name = {r["criterion"]: r for r in results}
        requirement_results: list[dict[str, Any]] = []
        if isinstance(loaded_mc, Mapping):
            for raw_req in loaded_mc.get("requirements") or ():
                if not isinstance(raw_req, Mapping):
                    continue
                rid = str(raw_req.get("requirement_id") or "")
                meta = MISSION_REQUIREMENT_CATALOG.get(rid) or {}
                crit = str(raw_req.get("criterion") or meta.get("criterion") or "")
                method = str(raw_req.get("verification_method") or meta.get("verification_method") or "")
                phase = str(raw_req.get("earliest_phase") or meta.get("earliest_phase") or "sandbox")
                if method == "unsupported_blocked":
                    requirement_results.append(
                        {
                            "requirement_id": rid,
                            "label_sv": str(raw_req.get("label_sv") or meta.get("label_sv") or rid),
                            "criterion": "",
                            "earliest_phase": "blocked",
                            "status": "unsupported_blocked",
                            "ok": False,
                            "evidence_ref": "",
                            "next_action": "stop_unsupported_request",
                        }
                    )
                    continue
                crow = crit_by_name.get(crit)
                r_ok = bool(crow.get("ok")) if isinstance(crow, Mapping) else False
                r_status = str(crow.get("status") or "unverified") if isinstance(crow, Mapping) else "unverified"
                requirement_results.append(
                    {
                        "requirement_id": rid,
                        "label_sv": str(raw_req.get("label_sv") or meta.get("label_sv") or rid),
                        "criterion": crit,
                        "earliest_phase": phase,
                        "status": r_status,
                        "ok": r_ok,
                        "evidence_ref": _EVIDENCE_REF_BY_CRITERION.get(crit, "artifacts/acceptance_verification.json"),
                        "next_action": "" if r_ok else _NEXT_ACTION_BY_CRITERION.get(crit, "wp_verify_acceptance_criteria"),
                    }
                )
        return {
            "ok": True,
            "all_met": all_met,
            "ready_for_staging": all_met,
            "work_sha256": norm_work_sha,
            "contract_sha256": expected_contract_sha,
            "contract_revision": int((loaded_mc or {}).get("contract_revision") or 0),
            "mission_id": str((loaded_mc or {}).get("mission_id") or ""),
            "profile": profile_info["profile_id"],
            "detected_profiles": list(profile_info["detected_profiles"]),
            "mandatory_criteria": list(mandatory),
            "enforced_floor_criteria": enforced_floor,
            "criteria_passed": passed_count,
            "criteria_total": len(results),
            "criteria_results": results,
            "requirement_results": requirement_results,
            "pending_human_review": pending_human_review,
            "pending_staging_reviews": pending_staging_reviews,
            "pending_post_production_reviews": pending_post_production_reviews,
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
        environment: str = "staging",
        plan_row: Mapping[str, Any] | None = None,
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
        impact_blocks = list(profile_info.get("blocking_reasons") or ())
        if impact_blocks:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Ändringsanalysen upptäckte oläsbara filer eller okända WooCommerce-hooks som måste utredas.",
                "blocking_reasons": impact_blocks,
                "profile": profile_info["profile_id"],
                "mandatory_criteria": list(profile_info["mandatory_criteria"]),
                "unknown_woo_signals": list(profile_info.get("unknown_woo_signals") or ()),
                "uninspectable_files": list(profile_info.get("uninspectable_files") or ()),
            }
        acc_path = root / "artifacts" / "acceptance_verification.json"
        acc_exists = acc_path.is_file() or acc_path.is_symlink()

        sandbox_explicitly_off = os.environ.get("AZOM_WP_SANDBOX", "").strip() == "0"
        # Offline mock-only fixture exception (AZOM_USE_MOCK=1 + AZOM_WP_SANDBOX=0) applies identically
        # across staging and prod in mock mode, never in live mode; require_acceptance_criteria=False
        # never weakens server-side mandatory verification.
        offline_mock_fixture_exception = is_mock_mode() and sandbox_explicitly_off
        _ = environment
        # Live production enforcement applies to mission-track plans (explicit
        # MissionContract bound): those must always produce acceptance evidence.
        # Artifact-failure and impact checks above run for every profile anyway.
        _explicit_mc = False
        if isinstance(plan_row, Mapping) and isinstance(plan_row.get("mission_contract"), Mapping):
            _explicit_mc = bool(plan_row.get("mission_contract"))
        if not _explicit_mc:
            try:
                _man_mc = read_manifest(Path(root)).get("mission_contract")
                _explicit_mc = isinstance(_man_mc, Mapping) and bool(_man_mc)
            except Exception:
                _explicit_mc = False
        enforce_full = bool(
            require_acceptance_criteria is True
            or env_flag("AZOM_WP_REQUIRE_ACCEPTANCE")
            or (profile_info["functional_woo"] and not offline_mock_fixture_exception)
            or (
                not is_mock_mode()
                and str(environment or "").strip().lower() == "production"
                and _explicit_mc
                and not offline_mock_fixture_exception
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
                elif fname == "runtime_cart_flow.json" and (
                    art_doc.get("passed") is False
                    or str(art_doc.get("execution_status") or "").lower() in {"failed", "stale"}
                ):
                    return {
                        "error_class": "AcceptanceCriteriaUnmet",
                        "message": "Varukorgstestet (runtime_cart_flow.json) misslyckades eller var inaktuellt.",
                        "blocking_reasons": ["cart_flow_failed"],
                        "profile": profile_info["profile_id"],
                    }
                elif fname == "runtime_checkout_flow.json" and (
                    art_doc.get("passed") is False
                    or str(art_doc.get("execution_status") or "").lower() in {"failed", "stale"}
                ):
                    return {
                        "error_class": "AcceptanceCriteriaUnmet",
                        "message": "Kassaflödestestet (runtime_checkout_flow.json) misslyckades eller var inaktuellt.",
                        "blocking_reasons": ["checkout_flow_failed"],
                        "profile": profile_info["profile_id"],
                    }
                elif fname == "runtime_product_interactions.json" and (
                    art_doc.get("passed") is False
                    or str(art_doc.get("execution_status") or "").lower() in {"failed", "stale"}
                ):
                    return {
                        "error_class": "AcceptanceCriteriaUnmet",
                        "message": "Produktvariationstestet (runtime_product_interactions.json) misslyckades.",
                        "blocking_reasons": ["product_interactions_failed"],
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

        _gate_stg_dep = (
            plan_row.get("staging_deploy")
            if isinstance(plan_row, Mapping) and isinstance(plan_row.get("staging_deploy"), Mapping)
            else {}
        )
        trusted_crit_reviews = load_trusted_criterion_reviews(
            root,
            work_sha256=norm_work_sha,
            plan_row=plan_row,
            staging_change_id=str(_gate_stg_dep.get("change_id") or ""),
            staging_observation_sha256=(
                _disk_staging_observation_sha(Path(root)) if _gate_stg_dep else ""
            ),
        )
        rejected_crits = sorted(
            crit
            for crit, rec in trusted_crit_reviews.items()
            if str(rec.get("trusted_status") or "") == "rejected"
        )
        if rejected_crits:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": f"Mänsklig granskning har avvisat acceptanskriterier: {', '.join(rejected_crits)}.",
                "blocking_reasons": [f"{c}:rejected" for c in rejected_crits],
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
        expected_contract_sha = normalize_sha256(profile_info.get("contract_sha256"))
        if expected_contract_sha and normalize_sha256(doc.get("contract_sha256")) != expected_contract_sha:
            return {
                "error_class": "AcceptanceCriteriaUnmet",
                "message": "Acceptansverifieringen gäller en äldre eller ändrad uppdragsrevision (contract_sha256) — kör om wp_verify_acceptance_criteria.",
                "blocking_reasons": ["acceptance_contract_mismatch"],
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
        gate_phase = (
            "staging"
            if str(environment or "staging").strip().lower() == "production"
            else "pre_staging"
        )
        re_eval = cls.evaluate(
            criteria=list(recorded_rows.keys()),
            work_sha256=norm_work_sha,
            workspace_files=code_files,
            ws_root=root,
            page_draft=page_draft,
            product_edits=product_edits,
            purchase_flow_result=loaded.get("runtime_purchase_flow.json"),
            confirmation_render_result=loaded.get("runtime_order_confirmation.json"),
            cart_flow_result=loaded.get("runtime_cart_flow.json"),
            checkout_flow_result=loaded.get("runtime_checkout_flow.json"),
            product_test_result=loaded.get("runtime_product_test.json"),
            product_interactions_result=loaded.get("runtime_product_interactions.json"),
            browser_audit_result=loaded.get("runtime_browser_audit.json"),
            visual_regression_result=loaded.get("runtime_visual_regression.json"),
            scope_result=loaded.get("runtime_scope_check.json"),
            enforce_profile_floor=True,
            phase=gate_phase,
            plan_row=plan_row,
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

        def _read_current(fname: str) -> dict[str, Any] | None:
            p = art_dir / fname
            if not p.is_file() or p.is_symlink():
                return None
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(d, dict):
                    return None
                doc_sha = normalize_sha256(d.get("work_sha256"))
                if norm_sha and doc_sha and doc_sha != norm_sha:
                    return None
                return d
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return None

        pf = _read_current("runtime_purchase_flow.json")
        cf = _read_current("runtime_cart_flow.json")
        chk = _read_current("runtime_checkout_flow.json")
        pi = _read_current("runtime_product_interactions.json")
        br = _read_current("runtime_browser_audit.json")
        vr = _read_current("runtime_visual_regression.json")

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
            "cart_flow": {
                "present": cf is not None,
                "passed": bool((cf or {}).get("passed")),
                "execution_status": str((cf or {}).get("execution_status") or ""),
            },
            "checkout_flow": {
                "present": chk is not None,
                "passed": bool((chk or {}).get("passed")),
                "execution_status": str((chk or {}).get("execution_status") or ""),
            },
            "product_interactions": {
                "present": pi is not None,
                "passed": bool((pi or {}).get("passed")),
                "execution_status": str((pi or {}).get("execution_status") or ""),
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
    "CRITERION_EARLIEST_PHASE",
    "CRITERION_SHORT_CODES",
    "EVIDENCE_ARTIFACT_FILES",
    "MANUAL_ACCEPTANCE_CRITERIA",
    "REQUIRED_PURCHASE_FLOW_SCENARIOS",
    "REQUIRED_VIEWPORT_CLASSES",
    "VERIFIABLE_ACCEPTANCE_CRITERIA",
    "VERIFICATION_PROFILES",
    "VerificationPolicyService",
    "VerificationProfile",
    "active_verification_count",
    "bump_evidence_generation",
    "classify_viewport_coverage",
    "compute_evidence_digests",
    "criterion_earliest_phase",
    "criterion_short_code",
    "format_upfront_policy_summary_sv",
    "hold_workspace_verification_lock",
    "invalidate_acceptance_verification",
    "is_valid_sha256_hex",
    "load_trusted_criterion_reviews",
    "normalize_sha256",
    "read_evidence_generation",
    "resolve_criterion_from_token",
    "resolve_verification_profile",
    "viewport_device_class",
]
