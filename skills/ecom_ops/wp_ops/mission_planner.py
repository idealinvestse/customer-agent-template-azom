"""Dependency-ordered, disk-persisted MissionStepPlanner for bounded WP/Woo loops.

Stores compact step plans in ``artifacts/mission_steps.json`` (intentionally
excluded from ``EVIDENCE_ARTIFACT_FILES``), validates step graphs for DAG
acyclicity and tool capabilities, filters runnable candidates by actor RBAC,
site, loop phase, PHP/browser runtime availability, and remaining budget, and
reconciles completed writes + invalidated verifications across ``"Fortsätt"``
resumes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ecom_ops.integrations.wp.process_env import utc_now_iso
from ecom_ops.integrations.wp.woo_runtime import find_browser_binary, resolve_php_binary
from ecom_ops.rbac import Permission, resolve_actor
from ecom_ops.wp_ops.change_impact import ChangeImpactReport, analyze_workspace_change_impact
from ecom_ops.wp_ops.mission_contract import (
    MISSION_REQUIREMENT_CATALOG,
    canonicalize_mission_contract,
    implied_profiles_and_criteria,
    sanitize_mission_text,
)
from ecom_ops.wp_ops.store import atomic_write_text

if TYPE_CHECKING:
    from ecom_ops.wp_ops.tools.registry import ToolSpec


def _tool_registry() -> dict[str, ToolSpec]:
    """Lazy registry import: ``tools/__init__`` imports this module via loops."""
    from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY

    return TOOL_REGISTRY

PLAN_FILENAME = "mission_steps.json"
PLAN_SCHEMA_VERSION = 1
MAX_REPAIRS_PER_SIGNATURE = 2

SITUATIONS = frozenset(
    {
        "unknown_renderer",
        "classic_confirmation",
        "block_confirmation",
        "single_product",
        "general_content_page",
        "incomplete_evidence",
    }
)

_FORBIDDEN_PLANNER_TOOLS = frozenset(
    {
        "wp_prepare_update_plan",
        "wp_prepare_restore_plan",
    }
)

_PHP_RUNTIME_TOOLS = frozenset(
    {
        "wc_test_purchase_flow",
        "wc_runtime_create_order",
        "wc_runtime_render_confirmation",
        "wc_runtime_test_product",
        "wc_test_cart_flow",
        "wc_test_checkout_flow",
        "wc_test_product_interactions",
        "wc_render_order_confirmation",
    }
)

_BROWSER_RUNTIME_TOOLS = frozenset(
    {
        "wp_browser_interact",
        "wp_browser_console",
        "wp_visual_regression",
        "wp_preview_page",
        "wp_compare_rendered_changes",
    }
)

_PHASE_INDEX = {
    "discovery": 0,
    "workspace_open": 1,
    "authoring": 2,
    "verification": 3,
}

# Maps semantic capability -> preferred registered alternatives (never prod deploy).
CAPABILITY_TOOL_MAP: dict[str, tuple[str, ...]] = {
    "discover_renderer": (
        "wp_resolve_render_context",
        "wc_inspect_checkout_flow",
        "wp_inspect_page_builder",
        "wc_inspect_active_hooks",
        "wc_template_overrides_audit",
    ),
    "discover_product": (
        "wc_inspect_product_layout",
        "wp_search_component",
        "wp_read_theme_plugin_file",
    ),
    "analyze_impact": (
        "wp_analyze_change_impact",
    ),
    "author_theme_or_plugin": (
        "wp_workspace_patch_file",
        "wp_workspace_apply_changes",
        "wp_workspace_hook_extension",
        "wp_workspace_copy_woo_template",
        "wp_workspace_create_file",
        "wp_workspace_bulk_replace",
    ),
    "author_block_template": (
        "wp_workspace_block_template",
        "wp_workspace_theme_json",
        "wp_workspace_patch_file",
        "wp_workspace_hook_extension",
    ),
    "author_page_draft": (
        "wp_workspace_page_draft",
        "wp_workspace_patch_file",
    ),
    "author_product": (
        "wp_workspace_product_edit",
    ),
    "static_checks": (
        "wp_workspace_static_checks",
        "wp_workspace_run_checks",
    ),
    "deploy_coverage": (
        "wp_verify_deploy_coverage",
    ),
    "change_scope": (
        "wp_verify_change_scope",
    ),
    "purchase_flow": (
        "wc_test_purchase_flow",
        "wc_runtime_render_confirmation",
    ),
    "order_confirmation": (
        "wc_render_order_confirmation",
        "wc_runtime_render_confirmation",
    ),
    "cart_flow": (
        "wc_test_cart_flow",
        "wp_browser_interact",
    ),
    "checkout_flow": (
        "wc_test_checkout_flow",
        "wc_test_purchase_flow",
    ),
    "product_runtime": (
        "wc_test_product_interactions",
        "wc_runtime_test_product",
    ),
    "browser_audit": (
        "wp_browser_interact",
        "wp_preview_page",
    ),
    "visual_regression": (
        "wp_visual_regression",
        "wp_compare_rendered_changes",
    ),
    "diagnose_failure": (
        "wp_runtime_diagnose",
        "wp_analyze_change_impact",
    ),
    "mission_verdict": (
        "wp_verify_acceptance_criteria",
        "wp_verify_mission_completion",
    ),
}

_CAPABILITY_PERMISSION: dict[str, Permission] = {
    "discover_renderer": Permission.WP_OPS_READ,
    "discover_product": Permission.WP_OPS_READ,
    "analyze_impact": Permission.WP_OPS_READ,
    "author_theme_or_plugin": Permission.WP_OPS_OPERATE,
    "author_block_template": Permission.WP_OPS_OPERATE,
    "author_page_draft": Permission.WP_OPS_OPERATE,
    "author_product": Permission.WP_OPS_OPERATE,
    "static_checks": Permission.WP_OPS_OPERATE,
    "deploy_coverage": Permission.WP_OPS_READ,
    "change_scope": Permission.WP_OPS_READ,
    "purchase_flow": Permission.WP_OPS_READ,
    "order_confirmation": Permission.WP_OPS_READ,
    "cart_flow": Permission.WP_OPS_READ,
    "checkout_flow": Permission.WP_OPS_READ,
    "product_runtime": Permission.WP_OPS_READ,
    "browser_audit": Permission.WP_OPS_OPERATE,
    "visual_regression": Permission.WP_OPS_OPERATE,
    "diagnose_failure": Permission.WP_OPS_READ,
    "mission_verdict": Permission.WP_OPS_READ,
}

_CRITERION_TO_STEP_ID: dict[str, str] = {
    "static_checks_clean": "static_checks",
    "zero_order_mutations": "purchase_flow",
    "deploy_coverage_100": "deploy_coverage",
    "page_draft_verified": "static_checks",
    "change_scope_verified": "change_scope",
    "product_catalog_fields_verified": "change_scope",
    "purchase_flow_runtime_verified": "purchase_flow",
    "order_confirmation_sections": "order_confirmation",
    "dynamic_guides_and_accessories": "purchase_flow",
    "product_runtime_verified": "product_runtime",
    "product_interactions_verified": "product_runtime",
    "checkout_flow_verified": "checkout_flow",
    "cart_flow_verified": "cart_flow",
    "browser_responsive_verified": "browser_audit",
    "visual_regression_verified": "visual_regression",
}

_VERIFICATION_STEP_IDS = frozenset(
    {
        "static_checks",
        "deploy_coverage",
        "change_scope",
        "purchase_flow",
        "order_confirmation",
        "cart_flow",
        "checkout_flow",
        "product_runtime",
        "browser_audit",
        "visual_regression",
        "mission_verdict",
    }
)

_SAFE_STEP_ID_RE = re.compile(r"^[a-z0-9_]{2,48}$")
_SITE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_REVIEW_PLAN_RE = re.compile(r"^wr-[a-f0-9]{12}$")
_HEX64_RE = re.compile(r"^[a-f0-9]{64}$")


def validate_downstream_identifiers(
    *,
    site_id: str = "",
    plan_id: str = "",
    work_sha256: str = "",
    contract_sha256: str = "",
) -> bool:
    """Validate typed site/plan IDs and SHA-256 digests before passing downstream."""
    if site_id and not _SITE_ID_RE.fullmatch(site_id.strip().lower()):
        return False
    if plan_id and not _REVIEW_PLAN_RE.fullmatch(plan_id.strip().lower()):
        return False
    if work_sha256 and not _HEX64_RE.fullmatch(work_sha256.strip().lower()):
        return False
    if contract_sha256 and not _HEX64_RE.fullmatch(contract_sha256.strip().lower()):
        return False
    return True


def _registered_alternatives(capability: str) -> list[str]:
    candidates = CAPABILITY_TOOL_MAP.get(capability) or ()
    out: list[str] = []
    for name in candidates:
        spec = _tool_registry().get(name)
        if spec is None or not spec.expose_to_llm:
            continue
        if name in _FORBIDDEN_PLANNER_TOOLS or "deploy" in name and name != "wp_verify_deploy_coverage":
            continue
        if "promote" in name:
            continue
        out.append(name)
    return out


def _is_authoring_capability(cap: str) -> bool:
    return cap.startswith("author_")


def _actor_has_permission(actor: str, perm: Permission) -> bool:
    clean = str(actor or "").strip().lower()
    if not clean:
        return False
    try:
        actor_obj = resolve_actor(clean)
    except Exception:
        return False
    return bool(actor_obj.has(perm))


def _check_tool_runtime_ok(
    tool_name: str,
    *,
    php_available: bool | None = None,
    browser_available: bool | None = None,
) -> tuple[bool, str]:
    if tool_name in _PHP_RUNTIME_TOOLS:
        php_ok = (resolve_php_binary() is not None) if php_available is None else bool(php_available)
        if not php_ok:
            return False, "php_runtime_unavailable"
    if tool_name in _BROWSER_RUNTIME_TOOLS:
        # Static/mock page preview does not strictly require Chrome unless browser smoke runs.
        if tool_name == "wp_preview_page" and os.environ.get("AZOM_WP_SANDBOX", "0") != "1":
            return True, ""
        br_ok = (find_browser_binary() is not None) if browser_available is None else bool(browser_available)
        if not br_ok:
            return False, "browser_runtime_unavailable"
    return True, ""


def _tool_allowed_in_phase(spec: ToolSpec, phase: str) -> bool:
    idx = _PHASE_INDEX.get(str(phase or "discovery").strip().lower(), 0)
    if spec.mutates_workspace:
        # Must not skip straight to mutating workspace from outside, but once workspace_open or
        # authoring phase is reached mutations are valid; in planning/discovery recommend open first.
        return idx >= 1
    return True


def failure_signature_for_result(tool_name: str, data: Mapping[str, Any]) -> str:
    """Build a bounded, deterministic failure signature for repair budget accounting."""
    clean_tool = str(tool_name or "").strip().lower() or "tool"
    if data.get("ok") is not True:
        err = str(data.get("error") or data.get("reason") or "failed").strip()
        return sanitize_mission_text(f"{clean_tool}:err:{err}", max_len=96)
    failed_parts: list[str] = []
    if data.get("ready_for_staging") is False:
        blocks = [str(b) for b in (data.get("blocking_reasons") or ()) if str(b).strip()][:3]
        failed_parts.append("not_ready:" + ",".join(blocks or ["blocking"]))
    if data.get("passed") is False:
        failed_parts.append(str(data.get("reason") or "passed=False"))
    if data.get("visual_ok") is False or data.get("browser_verified") is False:
        failed_parts.append("visual_or_browser_failed")
    if int(data.get("console_error_count") or 0) > 0 or bool(data.get("console_errors")):
        failed_parts.append("console_errors")
    if data.get("scope_ok") is False:
        failed_parts.append("scope_violation")
    if data.get("all_deployed") is False:
        failed_parts.append("deploy_coverage_incomplete")
    if not failed_parts:
        return ""
    return sanitize_mission_text(f"{clean_tool}:verdict:{'|'.join(failed_parts)}", max_len=96)


def result_is_effective_pass(tool_name: str, data: Mapping[str, Any]) -> bool:
    """Return True only when both ``ok=True`` and embedded verification verdicts hold."""
    if data.get("ok") is not True:
        return False
    if data.get("passed") is False:
        return False
    if tool_name in {"wp_verify_acceptance_criteria", "wp_verify_mission_completion"}:
        if data.get("ready_for_staging") is not True:
            return False
    if data.get("visual_ok") is False:
        return False
    if data.get("scope_ok") is False:
        return False
    if data.get("all_deployed") is False:
        return False
    if tool_name in {"wp_browser_interact", "wp_browser_console"}:
        if data.get("browser_verified") is False:
            return False
        if int(data.get("console_error_count") or 0) > 0 or bool(data.get("console_errors")):
            return False
    return True


def validate_step_graph(steps: Sequence[Mapping[str, Any]]) -> None:
    """Validate step IDs, acyclic DAG dependencies, and tool capabilities."""
    by_id: dict[str, Mapping[str, Any]] = {}
    for step in steps:
        if not isinstance(step, Mapping):
            raise ValueError("invalid_step_entry")
        sid = str(step.get("step_id") or "").strip().lower()
        if not _SAFE_STEP_ID_RE.fullmatch(sid):
            raise ValueError(f"invalid_step_id:{sid}")
        if sid in by_id:
            raise ValueError(f"duplicate_step_id:{sid}")
        cap = str(step.get("capability") or "").strip()
        if cap not in CAPABILITY_TOOL_MAP:
            raise ValueError(f"unknown_step_capability:{cap}")
        alts = step.get("allowed_alternatives")
        if not isinstance(alts, list) or not alts:
            raise ValueError(f"invalid_allowed_alternatives:{sid}")
        for tool_name in alts:
            t = str(tool_name or "").strip()
            spec = _tool_registry().get(t)
            if spec is None:
                raise ValueError(f"unregistered_step_tool:{sid}:{t}")
            if t in _FORBIDDEN_PLANNER_TOOLS or "promote" in t or (
                "deploy" in t and t != "wp_verify_deploy_coverage"
            ):
                raise ValueError(f"forbidden_prod_tool_in_plan:{sid}:{t}")
        by_id[sid] = step

    # Cycle detection (3-color DFS).
    color: dict[str, int] = {}

    def _visit(node: str) -> None:
        st = color.get(node, 0)
        if st == 1:
            raise ValueError(f"cyclic_step_dependency:{node}")
        if st == 2:
            return
        color[node] = 1
        deps = by_id[node].get("depends_on")
        if deps is None:
            deps = []
        elif not isinstance(deps, list):
            raise ValueError(f"invalid_depends_on:{node}")
        for dep in deps:
            d = str(dep or "").strip().lower()
            if d not in by_id:
                raise ValueError(f"unknown_step_dependency:{node}->{d}")
            _visit(d)
        color[node] = 2

    for sid in by_id:
        _visit(sid)


def _classify_situation(
    *,
    contract: Mapping[str, Any] | None,
    impact: ChangeImpactReport | None,
    policy_eval: Mapping[str, Any] | None,
    renderer_hint: str = "",
) -> str:
    target_type = str((contract or {}).get("target_type") or "").strip().lower()
    renderer = str(renderer_hint or (contract or {}).get("renderer") or "unknown").strip().lower()
    profiles = set(impact.detected_profiles if impact is not None else ())
    if isinstance(policy_eval, Mapping):
        for p in policy_eval.get("profiles") or ():
            if isinstance(p, str):
                profiles.add(p.strip().lower())
    has_missing = False
    if isinstance(policy_eval, Mapping):
        crits = policy_eval.get("criteria_results")
        if isinstance(crits, Mapping):
            has_missing = any(
                isinstance(v, Mapping) and str(v.get("status") or "") in {"missing", "failed", "stale"}
                for v in crits.values()
            )

    if target_type in {"thankyou_page", "checkout", "cart"} or "thankyou_page" in profiles:
        if renderer == "block":
            return "block_confirmation"
        if renderer == "classic":
            return "classic_confirmation"
        if renderer == "unknown":
            return "unknown_renderer"
    if target_type == "single_product" or "single_product" in profiles:
        return "single_product"
    if target_type in {"content_page", "theme_style"} or profiles & {"landing_page", "css_only"}:
        if has_missing and impact is not None and impact.changes:
            return "incomplete_evidence"
        return "general_content_page"
    if has_missing and impact is not None and impact.changes:
        return "incomplete_evidence"
    return "general_content_page"


def _make_step(
    *,
    step_id: str,
    requirement_ids: Iterable[str],
    depends_on: Iterable[str],
    input_revision: str,
    capability: str,
    expected_output: str,
    state: str = "pending",
    evidence_ref: str = "",
) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "requirement_ids": sorted(dict.fromkeys(str(r) for r in requirement_ids if str(r))),
        "depends_on": [str(d) for d in dict.fromkeys(depends_on) if str(d)],
        "input_revision": input_revision,
        "capability": capability,
        "allowed_alternatives": _registered_alternatives(capability),
        "expected_output": sanitize_mission_text(expected_output, max_len=140),
        "retry_count": 0,
        "state": state,
        "evidence_ref": str(evidence_ref or ""),
        "last_failure_signature": "",
    }


def _contract_req_ids(contract: Mapping[str, Any] | None, filter_fn: Any = None) -> list[str]:
    if not isinstance(contract, Mapping):
        return []
    out: list[str] = []
    for raw in contract.get("requirements") or ():
        if not isinstance(raw, Mapping) or not raw.get("required", True):
            continue
        rid = str(raw.get("requirement_id") or "").strip().lower()
        meta = MISSION_REQUIREMENT_CATALOG.get(rid)
        if meta is None or meta["verification_method"] != "verifiable_criterion":
            continue
        if filter_fn is None or filter_fn(rid, meta):
            out.append(rid)
    return sorted(dict.fromkeys(out))


def build_situation_steps(
    *,
    situation: str,
    contract: Mapping[str, Any] | None,
    impact: ChangeImpactReport | None,
    input_revision: str,
    has_existing_mutations: bool = False,
) -> list[dict[str, Any]]:
    """Build dependency-ordered steps for the detected mission situation."""
    profiles, criteria, _ = implied_profiles_and_criteria(contract)
    prof_set = set(profiles)
    crit_set = set(criteria)
    if impact is not None:
        prof_set.update(impact.detected_profiles)
    for prof_id in list(prof_set):
        if prof_id in {"thankyou_page", "checkout"}:
            crit_set.add("purchase_flow_runtime_verified")
        if prof_id == "thankyou_page":
            crit_set.update({"order_confirmation_sections", "dynamic_guides_and_accessories"})
        if prof_id == "cart":
            crit_set.add("cart_flow_verified")
        if prof_id == "checkout":
            crit_set.add("checkout_flow_verified")
        if prof_id == "single_product":
            crit_set.update({"product_runtime_verified", "change_scope_verified"})

    all_reqs = _contract_req_ids(contract)
    author_state = "passed" if has_existing_mutations else "pending"
    steps: list[dict[str, Any]] = []

    if situation == "unknown_renderer":
        steps.append(
            _make_step(
                step_id="render_probe",
                requirement_ids=all_reqs[:4] or ["render_context"],
                depends_on=(),
                input_revision=input_revision,
                capability="discover_renderer",
                expected_output="Avgör om sidan renderas med classic-template eller WooCommerce blocks.",
            )
        )
        author_deps = ["render_probe"]
    elif situation == "block_confirmation":
        steps.append(
            _make_step(
                step_id="render_probe",
                requirement_ids=all_reqs[:3] or ["render_context"],
                depends_on=(),
                input_revision=input_revision,
                capability="discover_renderer",
                expected_output="Bekräfta aktivt blocktema / checkout-block innan ändring.",
                state="passed" if (contract or {}).get("renderer") == "block" else "pending",
            )
        )
        author_deps = ["render_probe"]
    elif situation == "single_product":
        steps.append(
            _make_step(
                step_id="inspect_product",
                requirement_ids=["single_product_targeted_change"],
                depends_on=(),
                input_revision=input_revision,
                capability="discover_product",
                expected_output="Hämta produkt-ID, varianttyp och kontrollprodukt.",
            )
        )
        author_deps = ["inspect_product"]
    else:
        author_deps = []

    # Authoring step (auto-satisfied on resume if mutations already live in work/)
    if situation == "block_confirmation":
        author_cap = "author_block_template"
    elif (contract or {}).get("target_type") == "content_page":
        author_cap = "author_page_draft"
    elif (contract or {}).get("target_type") == "product_catalog":
        author_cap = "author_product"
    else:
        author_cap = "author_theme_or_plugin"

    steps.append(
        _make_step(
            step_id="apply_changes",
            requirement_ids=all_reqs or [situation],
            depends_on=author_deps,
            input_revision=input_revision,
            capability=author_cap,
            expected_output="Arbetsyta muterad med riktade ändringar i sandbox.",
            state=author_state,
        )
    )

    verify_deps: list[str] = ["apply_changes"]
    steps.append(
        _make_step(
            step_id="static_checks",
            requirement_ids=all_reqs[:2] or ["static_checks_clean"],
            depends_on=["apply_changes"],
            input_revision=input_revision,
            capability="static_checks",
            expected_output="PHP/CSS/JS statisk kontroll och sandbox-säkerhet godkända.",
        )
    )
    verify_deps.append("static_checks")

    steps.append(
        _make_step(
            step_id="deploy_coverage",
            requirement_ids=["deploy_coverage_100"],
            depends_on=["apply_changes"],
            input_revision=input_revision,
            capability="deploy_coverage",
            expected_output="Alla ändrade filer har aktiva tema/plugin-ingångar (100% täckning).",
        )
    )
    verify_deps.append("deploy_coverage")

    if "change_scope_verified" in crit_set or prof_set - {"landing_page"}:
        steps.append(
            _make_step(
                step_id="change_scope",
                requirement_ids=["control_product_unchanged"] if "single_product" in prof_set else ["change_scope_verified"],
                depends_on=["apply_changes"],
                input_revision=input_revision,
                capability="change_scope",
                expected_output="Orelaterade sidor och kontrollprodukt är opåverkade.",
            )
        )
        verify_deps.append("change_scope")

    # Functional surface runtime steps depend on static_checks + apply_changes
    if "thankyou_page" in prof_set or "purchase_flow_runtime_verified" in crit_set:
        steps.append(
            _make_step(
                step_id="purchase_flow",
                requirement_ids=_contract_req_ids(
                    contract,
                    lambda r, m: m["criterion"] in {"purchase_flow_runtime_verified", "zero_order_mutations", "dynamic_guides_and_accessories"},
                )
                or ["order_items_and_quantities", "order_status_error_isolation"],
                depends_on=["static_checks", "deploy_coverage"],
                input_revision=input_revision,
                capability="purchase_flow",
                expected_output="Köpeflöde och tacksidescenarier körda i PHP utan ordermutation.",
            )
        )
        verify_deps.append("purchase_flow")

    if "thankyou_page" in prof_set or "order_confirmation_sections" in crit_set:
        steps.append(
            _make_step(
                step_id="order_confirmation",
                requirement_ids=_contract_req_ids(
                    contract,
                    lambda r, m: m["criterion"] in {"order_confirmation_sections", "dynamic_guides_and_accessories"},
                )
                or ["delivery_estimate_displayed", "support_contact_cta"],
                depends_on=["static_checks", "deploy_coverage"],
                input_revision=input_revision,
                capability="order_confirmation",
                expected_output="Orderbekräftelsens sektioner, guider och CTA renderas i aktiv sökväg.",
            )
        )
        verify_deps.append("order_confirmation")

    if "cart" in prof_set or "cart_flow_verified" in crit_set:
        steps.append(
            _make_step(
                step_id="cart_flow",
                requirement_ids=_contract_req_ids(
                    contract, lambda r, m: m["criterion"] == "cart_flow_verified"
                )
                or ["cart_item_quantity_and_totals"],
                depends_on=["static_checks", "deploy_coverage"],
                input_revision=input_revision,
                capability="cart_flow",
                expected_output="Varukorgens matematik, antal, kupong, frakt och moms verifierade.",
            )
        )
        verify_deps.append("cart_flow")

    if "checkout" in prof_set or "checkout_flow_verified" in crit_set:
        steps.append(
            _make_step(
                step_id="checkout_flow",
                requirement_ids=_contract_req_ids(
                    contract, lambda r, m: m["criterion"] == "checkout_flow_verified"
                )
                or ["checkout_field_validation"],
                depends_on=["static_checks", "deploy_coverage"],
                input_revision=input_revision,
                capability="checkout_flow",
                expected_output="Kassafält, frakt/betalningsval och valideringskrokar verifierade.",
            )
        )
        verify_deps.append("checkout_flow")

    if "single_product" in prof_set or "product_runtime_verified" in crit_set or "product_interactions_verified" in crit_set:
        steps.append(
            _make_step(
                step_id="product_runtime",
                requirement_ids=["single_product_targeted_change"],
                depends_on=["static_checks", "deploy_coverage"],
                input_revision=input_revision,
                capability="product_runtime",
                expected_output="Vald produktsida testad funktionellt utan sidoeffekter.",
            )
        )
        verify_deps.append("product_runtime")

    if "browser_responsive_verified" in crit_set or prof_set & {"thankyou_page", "single_product", "cart", "checkout", "global_theme", "landing_page", "css_only"}:
        browser_deps = ["static_checks"]
        if any(s["step_id"] == "purchase_flow" for s in steps):
            browser_deps.append("purchase_flow")
        steps.append(
            _make_step(
                step_id="browser_audit",
                requirement_ids=["responsive_layout_verified"],
                depends_on=browser_deps,
                input_revision=input_revision,
                capability="browser_audit",
                expected_output="Responsiv rendering (mobil/surfplatta/dator) utan konsol- eller layoutfel.",
            )
        )
        verify_deps.append("browser_audit")

    if "visual_regression_verified" in crit_set or (contract or {}).get("protected_regions"):
        steps.append(
            _make_step(
                step_id="visual_regression",
                requirement_ids=["preserve_site_header"],
                depends_on=["browser_audit"] if any(s["step_id"] == "browser_audit" for s in steps) else ["static_checks"],
                input_revision=input_revision,
                capability="visual_regression",
                expected_output="Skyddade regioner oförändrade och kontroller synliga över alla vyer.",
            )
        )
        verify_deps.append("visual_regression")

    steps.append(
        _make_step(
            step_id="mission_verdict",
            requirement_ids=all_reqs or [situation],
            depends_on=verify_deps,
            input_revision=input_revision,
            capability="mission_verdict",
            expected_output="Sammanställd acceptansbedömning ready_for_staging=True.",
        )
    )
    validate_step_graph(steps)
    return steps


class MissionStepPlanner:
    """Tracks dependency-ordered mission steps, failure repair budgets, and candidate filtering."""

    def __init__(
        self,
        *,
        ws_root: Path,
        plan_id: str,
        site_id: str,
        contract: Mapping[str, Any] | None = None,
        steps: list[dict[str, Any]] | None = None,
        situation: str = "general_content_page",
        work_sha256: str = "",
        failure_repairs: dict[str, int] | None = None,
        completed_tool_sigs: list[str] | None = None,
    ) -> None:
        self.ws_root = Path(ws_root)
        self.plan_id = str(plan_id or "").strip().lower()
        self.site_id = str(site_id or "").strip().lower()
        self.contract = canonicalize_mission_contract(contract) if isinstance(contract, Mapping) else {}
        self.work_sha256 = str(work_sha256 or "").strip().lower()
        self.situation = situation if situation in SITUATIONS else "general_content_page"
        self.steps: list[dict[str, Any]] = list(steps or [])
        if self.steps:
            validate_step_graph(self.steps)
        self.failure_repairs: dict[str, int] = dict(failure_repairs or {})
        self.completed_tool_sigs: list[str] = list(completed_tool_sigs or [])
        self.last_diagnosis: dict[str, Any] | None = None

    @property
    def contract_sha256(self) -> str:
        return str(self.contract.get("contract_sha256") or "").strip().lower()

    @property
    def input_revision(self) -> str:
        c_part = self.contract_sha256[:12] or "none"
        w_part = self.work_sha256[:12] or "base"
        return f"{c_part}:{w_part}"

    @property
    def artifact_path(self) -> Path:
        return self.ws_root / "artifacts" / PLAN_FILENAME

    @classmethod
    def load_or_build(
        cls,
        ws_root: Path,
        *,
        plan_id: str,
        site_id: str,
        mission_contract: Mapping[str, Any] | None = None,
        impact_report: ChangeImpactReport | None = None,
        policy_eval: Mapping[str, Any] | None = None,
        work_sha256: str = "",
    ) -> MissionStepPlanner:
        root = Path(ws_root)
        contract_obj = (
            canonicalize_mission_contract(mission_contract)
            if isinstance(mission_contract, Mapping) and mission_contract
            else _read_contract_from_manifest(root)
        )
        w_sha = str(work_sha256 or _read_work_sha_from_manifest(root) or "").strip().lower()
        impact = impact_report
        if impact is None and root.is_dir():
            try:
                impact = analyze_workspace_change_impact(ws_root=root)
            except Exception:
                impact = None

        has_muts = _workspace_has_disk_mutations(root, impact)
        plan_file = root / "artifacts" / PLAN_FILENAME
        if plan_file.is_file():
            try:
                raw = json.loads(plan_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if (
                isinstance(raw, dict)
                and int(raw.get("schema_version") or 0) == PLAN_SCHEMA_VERSION
                and str(raw.get("contract_sha256") or "") == str(contract_obj.get("contract_sha256") or "")
                and isinstance(raw.get("steps"), list)
                and raw["steps"]
            ):
                try:
                    planner = cls(
                        ws_root=root,
                        plan_id=plan_id,
                        site_id=site_id,
                        contract=contract_obj,
                        steps=raw["steps"],
                        situation=str(raw.get("situation") or "general_content_page"),
                        work_sha256=str(raw.get("work_sha256") or w_sha),
                        failure_repairs=raw.get("failure_repairs") if isinstance(raw.get("failure_repairs"), dict) else {},
                        completed_tool_sigs=raw.get("completed_tool_sigs") if isinstance(raw.get("completed_tool_sigs"), list) else [],
                    )
                    planner.reconcile(
                        work_sha256=w_sha,
                        policy_eval=policy_eval,
                        impact_report=impact,
                        has_existing_mutations=has_muts,
                    )
                    return planner
                except ValueError:
                    pass

        sit = _classify_situation(contract=contract_obj, impact=impact, policy_eval=policy_eval)
        rev = f"{str(contract_obj.get('contract_sha256') or '')[:12] or 'none'}:{w_sha[:12] or 'base'}"
        steps = build_situation_steps(
            situation=sit,
            contract=contract_obj,
            impact=impact,
            input_revision=rev,
            has_existing_mutations=has_muts,
        )
        planner = cls(
            ws_root=root,
            plan_id=plan_id,
            site_id=site_id,
            contract=contract_obj,
            steps=steps,
            situation=sit,
            work_sha256=w_sha,
        )
        planner.reconcile(
            work_sha256=w_sha,
            policy_eval=policy_eval,
            impact_report=impact,
            has_existing_mutations=has_muts,
        )
        return planner

    def save(self) -> Path:
        self.artifact_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": PLAN_SCHEMA_VERSION,
            "plan_id": self.plan_id,
            "site_id": self.site_id,
            "contract_sha256": self.contract_sha256,
            "contract_revision": int(self.contract.get("contract_revision") or 1),
            "work_sha256": self.work_sha256,
            "situation": self.situation,
            "updated_at": utc_now_iso(),
            "failure_repairs": dict(self.failure_repairs),
            "completed_tool_sigs": list(self.completed_tool_sigs[-40:]),
            "steps": list(self.steps),
        }
        atomic_write_text(
            self.artifact_path,
            json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            mode=0o600,
        )
        return self.artifact_path

    def reconcile(
        self,
        *,
        work_sha256: str = "",
        policy_eval: Mapping[str, Any] | None = None,
        impact_report: ChangeImpactReport | None = None,
        has_existing_mutations: bool | None = None,
    ) -> None:
        """Invalidate stale steps after workspace mutations and sync disk artifacts."""
        clean_sha = str(work_sha256 or "").strip().lower()
        mutated = bool(clean_sha and self.work_sha256 and clean_sha != self.work_sha256)
        if clean_sha:
            self.work_sha256 = clean_sha
        new_rev = self.input_revision
        if mutated:
            # Repair budget persists across patch/retest cycles: the same failure
            # signature must still count after the workspace sha changes.
            for step in self.steps:
                if step["state"] in {"blocked", "failed"} and step.get("last_failure_signature"):
                    step.update(state="stale", retry_count=0, last_failure_signature="")

        mut_on_disk = (
            _workspace_has_disk_mutations(self.ws_root, impact_report)
            if has_existing_mutations is None
            else bool(has_existing_mutations)
        )
        for step in self.steps:
            sid = step["step_id"]
            if sid in {"render_probe", "inspect_product"} and mut_on_disk and step["state"] == "pending":
                # Discovery may have happened before the workspace was opened;
                # once authored changes exist on disk the prerequisite is met.
                step["state"] = "passed"
                step["input_revision"] = new_rev
                if not step["evidence_ref"]:
                    step["evidence_ref"] = "work/"
                continue
            if _is_authoring_capability(step["capability"]):
                if mut_on_disk:
                    step["state"] = "passed"
                    step["input_revision"] = new_rev
                    if not step["evidence_ref"]:
                        step["evidence_ref"] = "work/"
                continue
            if sid in _VERIFICATION_STEP_IDS and step["state"] == "passed":
                if mutated or (step.get("input_revision") and step["input_revision"] != new_rev):
                    step["state"] = "stale"

        # Reconcile directly from policy_eval / acceptance_verification artifacts when current.
        ev = dict(policy_eval) if isinstance(policy_eval, Mapping) else self._load_disk_acceptance_eval()
        if isinstance(ev, Mapping) and ev:
            crits = ev.get("criteria_results")
            if isinstance(crits, Mapping):
                self._apply_criteria_results(crits, new_rev=new_rev)
            verdict_step = self._step("mission_verdict")
            if verdict_step is not None and not mutated:
                if ev.get("ready_for_staging") is True and str(ev.get("work_sha256") or self.work_sha256) in {
                    "",
                    self.work_sha256,
                }:
                    verdict_step["state"] = "passed"
                    verdict_step["input_revision"] = new_rev
                    verdict_step["evidence_ref"] = "artifacts/acceptance_verification.json"
                elif verdict_step["state"] == "passed" and ev.get("ready_for_staging") is not True:
                    verdict_step["state"] = "stale"

    def _load_disk_acceptance_eval(self) -> dict[str, Any] | None:
        acc_path = self.ws_root / "artifacts" / "acceptance_verification.json"
        if not acc_path.is_file():
            return None
        try:
            data = json.loads(acc_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _apply_criteria_results(self, crits: Mapping[str, Any], *, new_rev: str) -> None:
        step_statuses: dict[str, list[str]] = {}
        for crit_id, entry in crits.items():
            if not isinstance(entry, Mapping):
                continue
            sid = _CRITERION_TO_STEP_ID.get(str(crit_id))
            if not sid:
                continue
            st = str(entry.get("status") or "missing").strip().lower()
            step_statuses.setdefault(sid, []).append(st)

        for sid, statuses in step_statuses.items():
            step = self._step(sid)
            if step is None:
                continue
            if all(s == "passed" for s in statuses):
                step["state"] = "passed"
                step["input_revision"] = new_rev
                if not step["evidence_ref"]:
                    step["evidence_ref"] = f"criteria:{sid}"
            elif any(s == "failed" for s in statuses):
                if step["state"] != "blocked":
                    step["state"] = "failed"
            elif any(s == "stale" for s in statuses) and step["state"] == "passed":
                step["state"] = "stale"

    def _step(self, step_id: str) -> dict[str, Any] | None:
        for step in self.steps:
            if step["step_id"] == step_id:
                return step
        return None

    def can_retry_signature(self, sig: str) -> tuple[bool, int]:
        clean = str(sig or "").strip()
        if not clean:
            return True, 0
        used = int(self.failure_repairs.get(clean, 0))
        return used < MAX_REPAIRS_PER_SIGNATURE, used

    def tool_call_signature(self, tool_name: str, args: Mapping[str, Any]) -> str:
        safe_args = {
            str(k): v
            for k, v in sorted((args or {}).items(), key=lambda kv: str(kv[0]))
            if str(k) not in {"site_id"}
        }
        payload = json.dumps(
            {"tool": tool_name, "args": safe_args, "contract_sha256": self.contract_sha256},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def should_skip_completed_write(self, tool_name: str, args: Mapping[str, Any]) -> bool:
        """Return True on resume when every write in the call still matches disk."""
        spec = _tool_registry().get(tool_name)
        if spec is None or not spec.mutates_workspace:
            return False
        sig = self.tool_call_signature(tool_name, args)
        if sig not in self.completed_tool_sigs:
            return False

        work_root = (self.ws_root / "work").resolve()

        def _disk_text(rel: str) -> str | None:
            clean = str(rel or "").strip().lstrip("/").replace("\\", "/")
            if not clean or clean.startswith("../") or "/../" in clean or "\x00" in clean:
                return None
            target = (work_root / clean).resolve()
            if work_root not in target.parents and target != work_root:
                return None
            if not target.is_file():
                return ""
            try:
                return target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None

        def _change_still_applied(item: Mapping[str, Any]) -> bool:
            rel = str(item.get("path") or "")
            op = str(item.get("op") or "").strip().lower()
            if not rel or op == "revert":
                return False
            disk = _disk_text(rel)
            if disk is None:
                return False
            if op == "delete":
                return disk == ""
            content = item.get("content")
            if isinstance(content, str):
                return bool(disk) and (disk.strip() == content.strip() or content in disk)
            edits = item.get("edits")
            if isinstance(edits, list) and edits:
                if not disk:
                    return False
                for patch in edits:
                    if not isinstance(patch, Mapping):
                        return False
                    new_text = patch.get("new_text")
                    old_text = patch.get("old_text")
                    if not isinstance(new_text, str) or new_text not in disk:
                        return False
                    if isinstance(old_text, str) and old_text and old_text != new_text and old_text in disk:
                        return False
                return True
            return False

        changes = args.get("changes")
        if isinstance(changes, list) and changes:
            # A multi-file call may only be skipped when EVERY change is verified.
            return all(
                isinstance(item, Mapping) and _change_still_applied(item) for item in changes
            )
        # Reconcile via disk readback when a target path + expected text/content is supplied.
        rel = str(args.get("path") or "").strip().lstrip("/").replace("\\", "/")
        if rel:
            disk = _disk_text(rel)
            if disk is None:
                return False
            if str(args.get("op") or "").strip().lower() == "delete":
                return disk == ""
            if not disk:
                return False
            expected = args.get("new_text") if args.get("new_text") is not None else args.get("content")
            if isinstance(expected, str) and expected and expected not in disk:
                return False
            old_text = args.get("old_text")
            if isinstance(old_text, str) and old_text and old_text != expected and old_text in disk:
                return False
        return True

    def record_tool_outcome(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        data: Mapping[str, Any],
        *,
        work_sha256: str = "",
        policy_eval: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update step graph and repair budgets after any WP/Woo tool call."""
        if work_sha256:
            mutated = bool(self.work_sha256 and work_sha256 != self.work_sha256)
            if mutated:
                self.reconcile(work_sha256=work_sha256, policy_eval=policy_eval)
            else:
                self.work_sha256 = work_sha256

        effective_pass = result_is_effective_pass(tool_name, data)
        sig = "" if effective_pass else failure_signature_for_result(tool_name, data)

        # Renderer probe upgrade: rebuild from unknown_renderer once renderer is known.
        if tool_name == "wp_resolve_render_context" and effective_pass:
            renderer = str(data.get("renderer") or data.get("checkout_mode") or "").strip().lower()
            probe = self._step("render_probe")
            if probe is not None:
                probe["state"] = "passed"
                probe["input_revision"] = self.input_revision
                probe["evidence_ref"] = f"renderer:{renderer or 'resolved'}"
            if renderer in {"classic", "block"} and self.situation == "unknown_renderer":
                new_sit = "block_confirmation" if renderer == "block" else "classic_confirmation"
                self.situation = new_sit
                new_steps = build_situation_steps(
                    situation=new_sit,
                    contract=self.contract,
                    impact=None,
                    input_revision=self.input_revision,
                    has_existing_mutations=_workspace_has_disk_mutations(self.ws_root, None),
                )
                old_states = {s["step_id"]: s for s in self.steps}
                for ns in new_steps:
                    old = old_states.get(ns["step_id"])
                    if old and old["state"] == "passed" and old["input_revision"] == self.input_revision:
                        ns["state"] = "passed"
                        ns["evidence_ref"] = old["evidence_ref"]
                render_s = next((s for s in new_steps if s["step_id"] == "render_probe"), None)
                if render_s is not None:
                    render_s["state"] = "passed"
                    render_s["evidence_ref"] = f"renderer:{renderer}"
                self.steps = new_steps

        spec = _tool_registry().get(tool_name)
        if spec is not None and spec.mutates_workspace and effective_pass:
            call_sig = self.tool_call_signature(tool_name, args)
            if call_sig not in self.completed_tool_sigs:
                self.completed_tool_sigs.append(call_sig)
                self.completed_tool_sigs = self.completed_tool_sigs[-40:]

        matched = self._matching_steps(tool_name)
        # One invocation may cover several requirements. Charge it once per revision.
        if matched and sig:
            self.failure_repairs[sig] = int(self.failure_repairs.get(sig, 0)) + 1
        for step in matched:
            if effective_pass:
                step["state"] = "passed"
                step["input_revision"] = self.input_revision
                step["last_failure_signature"] = ""
                art = str(data.get("artifact_path") or data.get("artifact") or "")
                step["evidence_ref"] = sanitize_mission_text(art or tool_name, max_len=100)
            else:
                step["retry_count"] = int(step.get("retry_count") or 0) + 1
                step["last_failure_signature"] = sig
                allowed, used = self.can_retry_signature(sig)
                step["state"] = "blocked" if (sig and not allowed) else "failed"

        if policy_eval is not None:
            self.reconcile(work_sha256=self.work_sha256, policy_eval=policy_eval)

        if tool_name == "wp_runtime_diagnose" and data.get("ok") is True:
            self.last_diagnosis = {
                "summary": sanitize_mission_text(data.get("summary") or "", max_len=180),
                "at": utc_now_iso(),
            }

        allowed_retry, used_repairs = self.can_retry_signature(sig) if sig else (True, 0)
        return {
            "effective_pass": effective_pass,
            "failure_signature": sig,
            "repair_attempts": used_repairs,
            "repair_cap_reached": bool(sig and not allowed_retry),
            "situation": self.situation,
        }

    def _matching_steps(self, tool_name: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for step in self.steps:
            if tool_name in (step.get("allowed_alternatives") or ()):
                out.append(step)
            elif tool_name == "wp_verify_acceptance_criteria" and step["step_id"] == "mission_verdict":
                out.append(step)
            elif tool_name == "wp_verify_mission_completion" and step["step_id"] == "mission_verdict":
                out.append(step)
        return out

    def next_actionable_steps(self) -> list[dict[str, Any]]:
        """Return ready steps whose dependencies are all ``passed`` in plan order."""
        passed_ids = {s["step_id"] for s in self.steps if s["state"] == "passed"}
        ready: list[dict[str, Any]] = []
        for step in self.steps:
            if step["state"] == "passed":
                continue
            if step["state"] == "blocked":
                continue
            deps = step.get("depends_on") or ()
            if all(d in passed_ids for d in deps):
                ready.append(step)
        return ready

    def candidate_tools_for_step(
        self,
        step: Mapping[str, Any],
        *,
        actor: str,
        site_id: str | None,
        phase: str,
        remaining_calls: int,
        php_available: bool | None = None,
        browser_available: bool | None = None,
    ) -> tuple[list[str], list[str]]:
        """Filter ``allowed_alternatives`` by RBAC, site, phase, runtime binaries, and budget."""
        if remaining_calls <= 0:
            return [], ["budget_exhausted"]
        cap = str(step.get("capability") or "")
        req_perm = _CAPABILITY_PERMISSION.get(cap, Permission.WP_OPS_READ)
        if not _actor_has_permission(actor, req_perm):
            return [], [f"rbac_denied:{req_perm.value}"]

        available: list[str] = []
        block_reasons: list[str] = []
        for tool_name in step.get("allowed_alternatives") or ():
            spec = _tool_registry().get(tool_name)
            if spec is None or not spec.expose_to_llm:
                continue
            if spec.requires_site and not str(site_id or "").strip():
                block_reasons.append("site_required")
                continue
            if not _tool_allowed_in_phase(spec, phase):
                block_reasons.append(f"phase_gate:{phase}")
                continue
            rt_ok, rt_reason = _check_tool_runtime_ok(
                tool_name,
                php_available=php_available,
                browser_available=browser_available,
            )
            if not rt_ok:
                block_reasons.append(rt_reason)
                continue
            available.append(tool_name)
        return available, list(dict.fromkeys(block_reasons))

    def is_mission_complete(self) -> bool:
        if not self.steps:
            return False
        verdict = self._step("mission_verdict")
        if verdict is not None and verdict["state"] != "passed":
            return False
        return all(step["state"] == "passed" for step in self.steps)

    def unmet_requirements(self) -> list[str]:
        reqs: list[str] = []
        for step in self.steps:
            if step["state"] != "passed":
                for rid in step.get("requirement_ids") or ():
                    if rid not in reqs:
                        reqs.append(rid)
        return reqs

    def next_guidance(
        self,
        *,
        actor: str,
        site_id: str | None,
        phase: str,
        remaining_calls: int,
        php_available: bool | None = None,
        browser_available: bool | None = None,
    ) -> dict[str, Any]:
        """Compute structured Swedish operator/loop guidance for the next unmet step."""
        blocked_steps = [s for s in self.steps if s["state"] == "blocked"]
        if blocked_steps:
            b = blocked_steps[0]
            return {
                "complete": False,
                "blocked": True,
                "situation": self.situation,
                "step_id": b["step_id"],
                "unmet_requirements": self.unmet_requirements(),
                "candidate_tools": ["wp_runtime_diagnose"],
                "blocked_reasons": [b.get("last_failure_signature") or "repair_cap_reached"],
                "guidance_sv": (
                    f"Steg '{b['step_id']}' nådde max {MAX_REPAIRS_PER_SIGNATURE} reparationsförsök "
                    f"utan ändring ({b.get('last_failure_signature') or 'okänd'})."
                ),
            }

        if self.is_mission_complete():
            return {
                "complete": True,
                "blocked": False,
                "situation": self.situation,
                "step_id": "mission_verdict",
                "unmet_requirements": [],
                "candidate_tools": [],
                "blocked_reasons": [],
                "guidance_sv": "Alla beroendesteg och uppdragskrav är verifierade.",
            }

        actionable = self.next_actionable_steps()
        if not actionable:
            return {
                "complete": False,
                "blocked": False,
                "situation": self.situation,
                "step_id": "mission_verdict",
                "unmet_requirements": self.unmet_requirements(),
                "candidate_tools": ["wp_verify_acceptance_criteria"],
                "blocked_reasons": [],
                "guidance_sv": "Slutför samlad acceptansverifiering via wp_verify_acceptance_criteria.",
            }

        # Prioritize failed steps via diagnose -> fix -> rerun before starting fresh siblings.
        failed = [s for s in actionable if s["state"] == "failed"]
        chosen = failed[0] if failed else actionable[0]
        candidates, block_reasons = self.candidate_tools_for_step(
            chosen,
            actor=actor,
            site_id=site_id,
            phase=phase,
            remaining_calls=remaining_calls,
            php_available=php_available,
            browser_available=browser_available,
        )
        if chosen["state"] == "failed" and "wp_runtime_diagnose" not in candidates:
            diag_spec = _tool_registry().get("wp_runtime_diagnose")
            if diag_spec is not None and diag_spec.expose_to_llm:
                candidates = ["wp_runtime_diagnose", *candidates]

        unmet = self.unmet_requirements()
        cand_txt = ", ".join(candidates[:3]) if candidates else "inga körbara verktyg"
        next_req = (chosen.get("requirement_ids") or [chosen["step_id"]])[0]
        if not candidates and block_reasons:
            guidance_sv = (
                f"Nästa steg '{chosen['step_id']}' ({next_req}) kan inte köras: "
                f"{', '.join(block_reasons)}."
            )
        elif chosen["state"] == "failed":
            guidance_sv = (
                f"Steg '{chosen['step_id']}' misslyckades ({chosen.get('last_failure_signature') or 'verdict'}). "
                f"Diagnostisera och reparera via: {cand_txt}."
            )
        else:
            guidance_sv = f"Kvarvarande krav '{next_req}' ({chosen['step_id']}) -> prova: {cand_txt}."

        return {
            "complete": False,
            "blocked": bool(not candidates and block_reasons),
            "situation": self.situation,
            "step_id": chosen["step_id"],
            "unmet_requirements": unmet,
            "candidate_tools": candidates,
            "blocked_reasons": block_reasons,
            "guidance_sv": guidance_sv,
        }


def _read_contract_from_manifest(ws_root: Path) -> dict[str, Any]:
    mpath = ws_root / "manifest.json"
    if not mpath.is_file():
        return {}
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    mc = data.get("mission_contract") if isinstance(data, dict) else None
    return canonicalize_mission_contract(mc) if isinstance(mc, dict) else {}


def _read_work_sha_from_manifest(ws_root: Path) -> str:
    mpath = ws_root / "manifest.json"
    if not mpath.is_file():
        return ""
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("work_sha256") or "").strip().lower()


def _workspace_has_disk_mutations(ws_root: Path, impact: ChangeImpactReport | None) -> bool:
    if impact is not None and bool(impact.changes):
        return True
    if (ws_root / "page_draft.json").is_file() or (ws_root / "product_edits.json").is_file():
        return True
    work_dir = ws_root / "work"
    base_dir = ws_root / "base"
    if work_dir.is_dir():
        for p in work_dir.rglob("*"):
            if p.is_file():
                rel = p.relative_to(work_dir)
                base_p = base_dir / rel
                if not base_p.is_file():
                    return True
                try:
                    if p.read_bytes() != base_p.read_bytes():
                        return True
                except OSError:
                    return True
    return False


__all__ = [
    "CAPABILITY_TOOL_MAP",
    "MAX_REPAIRS_PER_SIGNATURE",
    "MissionStepPlanner",
    "PLAN_FILENAME",
    "PLAN_SCHEMA_VERSION",
    "SITUATIONS",
    "build_situation_steps",
    "failure_signature_for_result",
    "result_is_effective_pass",
    "validate_downstream_identifiers",
    "validate_step_graph",
]
