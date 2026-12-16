"""Diagnostic minimum discriminator & self-healing strategy selection for WP/Woo loops.

Produces one concrete root-cause hypothesis, one minimum discriminating read/check,
one bounded repair hypothesis, and ranked alternative strategies while rotating past
previously exhausted or failing approaches.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.wp_ops.mission_contract import sanitize_mission_text
from ecom_ops.wp_ops.verdict_contract import (
    _normalize_failure_class,
    normalize_php_error_root_cause,
)

_STRATEGY_CATALOG: dict[str, tuple[str, ...]] = {
    "php_runtime_error": (
        "fix_missing_symbol_or_guard",
        "switch_hook_to_template_override",
        "minimal_safe_fallback_render",
    ),
    "syntax_error": (
        "repair_php_syntax_at_reported_line",
        "restore_last_known_good_and_patch_narrowly",
    ),
    "static_policy": (
        "add_hpos_and_escaping_guards",
        "isolate_logic_under_inc_module",
    ),
    "ownership_leak": (
        "enforce_key_is_valid_and_customer_guard",
        "delegate_sensitive_block_to_woo_core",
    ),
    "totals_mismatch": (
        "render_single_visible_scoped_total_block",
        "align_line_items_and_currency_formatting",
        "defer_pricing_to_woo_core_order_details",
    ),
    "image_missing": (
        "render_thumbnail_with_placeholder_fallback",
        "verify_product_image_id_lookup",
    ),
    "renderer_unresolved": (
        "probe_render_context_before_authoring",
        "switch_classic_vs_block_target",
    ),
    "responsive_layout": (
        "wrap_layout_css_max_width_and_media_stack",
        "offset_sticky_header_and_scroll_safe_grid",
    ),
    "change_scope": (
        "scope_thankyou_guard_by_product_category",
        "bind_product_edits_in_php_callback",
    ),
    "deploy_coverage": (
        "wire_inc_module_via_functions_php",
        "sync_product_edits_or_remove_dead_code",
    ),
    "environment_missing": ("recheck_host_environment",),
    "unknown": (
        "inspect_minimum_failing_artifact",
        "narrow_patch_with_runtime_retest",
    ),
}

_SENSITIVE_FIELDS_DISCRIMINATOR: dict[str, tuple[str, str]] = {
    "php_runtime_error": ("wp_workspace_read_file", "Läs exakt felrad/symbol i rapporten före patch"),
    "syntax_error": ("wp_workspace_static_checks", "Bekräfta radnummer och syntax i arbetsytefiler"),
    "static_policy": ("wp_workspace_static_checks", "Verifiera escapade utdata och Woo-guards"),
    "ownership_leak": ("wc_runtime_render_confirmation", "Kör invalid_order_key och wrong_customer i PHP"),
    "totals_mismatch": ("wc_test_purchase_flow", "Verifiera paid_order, multi_item_order och coupon_and_shipping i PHP"),
    "image_missing": ("wc_runtime_render_confirmation", "Kontrollera <img> och placeholder-fallback i renderad HTML"),
    "renderer_unresolved": ("wp_resolve_render_context", "Avgör classic vs FSE block vs page-builder på ordermottagen sida"),
    "responsive_layout": ("wp_browser_interact", "Mät 6 viewports inkl. overflow, isVisible och sticky header overlap"),
    "change_scope": ("wp_verify_change_scope", "Kontrollera produkt-/kategoriisolering mot kontroll-SKU"),
    "deploy_coverage": ("wp_verify_deploy_coverage", "Bekräfta att ändrade filer och product_edits är kopplade via functions.php"),
    "environment_missing": ("wp_runtime_diagnose", "Kontrollera saknade binärer/hostverktyg (ej kodändring)"),
    "unknown": ("wp_runtime_diagnose", "Isolera första ouppfyllda acceptanskriteriet"),
}


@dataclass(frozen=True)
class DiagnosisResult:
    """Structured minimum-discriminator diagnosis for autonomous self-healing."""

    failure_family: str
    root_cause_hypothesis: str
    minimum_discriminator: dict[str, str]
    repair_hypothesis: str
    recommended_strategy: str
    alternative_strategies: tuple[str, ...]
    auto_repair_eligible: bool
    diagnosed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_family": self.failure_family,
            "root_cause_hypothesis": self.root_cause_hypothesis,
            "minimum_discriminator": dict(self.minimum_discriminator),
            "repair_hypothesis": self.repair_hypothesis,
            "recommended_strategy": self.recommended_strategy,
            "alternative_strategies": list(self.alternative_strategies),
            "auto_repair_eligible": self.auto_repair_eligible,
            "diagnosed_at": self.diagnosed_at,
        }


_FAILURE_CLASS_TO_FAMILY: dict[str, str] = {
    "php_runtime_error": "php_runtime_error",
    "syntax_error": "syntax_error",
    "static_check_failed": "static_policy",
    "policy_conflict": "static_policy",
    "ownership_leak": "ownership_leak",
    "totals_mismatch": "totals_mismatch",
    "image_missing": "image_missing",
    "image_corrupt": "image_missing",
    "renderer_unresolved": "renderer_unresolved",
    "render_mismatch": "responsive_layout",
    "stale_revision": "change_scope",
    "environment_missing": "environment_missing",
}


def canonical_failure_family(raw: Any) -> str:
    """Normalize any verdict/signature/family token onto canonical ``_STRATEGY_CATALOG`` keys."""
    low = str(raw or "").strip().lower()
    if not low:
        return "unknown"
    if low in _STRATEGY_CATALOG:
        return low
    if "change_scope" in low:
        return "change_scope"
    if "deploy_coverage" in low or "no_workspace_code_executed" in low:
        return "deploy_coverage"
    if "responsive" in low:
        return "responsive_layout"
    if "static_policy" in low:
        return "static_policy"
    cls = _normalize_failure_class(low)
    return _FAILURE_CLASS_TO_FAMILY.get(cls, "unknown")


def default_strategies_for_family(family: str) -> tuple[str, ...]:
    """Return ordered repair strategies for a failure family."""
    return _STRATEGY_CATALOG.get(canonical_failure_family(family), _STRATEGY_CATALOG["unknown"])


def _classify_family(
    *,
    root_causes: Sequence[Mapping[str, Any]],
    php_errors: Sequence[Any],
    static_findings: Sequence[Mapping[str, Any]],
    failed_scenarios: Sequence[str],
    missing_capabilities: Sequence[Any],
    browser_audit: Mapping[str, Any] | None,
) -> tuple[str, str, str]:
    joined_rules = " ".join(
        str(rc.get("rule") or "") + " " + str(rc.get("layer") or "") + " " + str(rc.get("detail") or "")
        for rc in root_causes
        if isinstance(rc, Mapping)
    ).lower()

    if missing_capabilities or any(
        isinstance(rc, Mapping) and str(rc.get("layer") or "") == "host_environment" for rc in root_causes
    ):
        detail = str(missing_capabilities[0]) if missing_capabilities else "host_capability_missing"
        return "environment_missing", f"Hostmiljön saknar nödvändigt verktyg ({detail}).", "Invänta eller verifiera serververktyg via 'Kolla miljön igen' innan ny kodpatch."

    for f in static_findings:
        rule = str(f.get("rule") or f.get("source") or "").lower()
        msg = str(f.get("message") or "")
        fpath = str(f.get("file") or "functions.php")
        if "syntax" in rule or "parse" in rule or "syntax error" in msg.lower():
            return "syntax_error", f"PHP-syntaxfel i {fpath}: {msg[:100]}", f"Rätta syntaxfelet i {fpath} och verifiera med php_lint innan nytt körtest."

    if php_errors:
        norm = normalize_php_error_root_cause(php_errors[0])
        return "php_runtime_error", f"PHP-körtidsfel ({norm}): {str(php_errors[0])[:110]}", f"Åtgärda exakt symbol/anrop för '{norm}' eller skydda med method_exists/function_exists."

    if "wrong_customer" in joined_rules or "invalid_order_key" in joined_rules or "leak" in joined_rules or "ownership" in joined_rules:
        return "ownership_leak", "Orderägarskap eller ordernyckel läcker skyddad orderdata.", "Kontrollera alltid $order->key_is_valid($_GET['key']) och $order->get_customer_id() === get_current_user_id() före rendering."

    if any(k in joined_rules for k in ("total", "price", "currency", "discount", "shipping", "tax", "line_item")):
        return "totals_mismatch", "Pris-, radsumma- eller totalblock matchar inte orderdatan synligt i DOM.", "Rendera exakt ett synligt totalblock med korrekt valuta och tydliga rader för radsumma, frakt, moms och rabatt."

    if "image" in joined_rules:
        return "image_missing", "Produktbild eller säker fallback saknas i renderad HTML.", "Rendera $product->get_image() med tydlig alt-text och wc_placeholder_img()-fallback när image_id saknas."

    if "renderer" in joined_rules or "unknown_renderer" in joined_rules:
        return "renderer_unresolved", "Temats orderconfirmation-renderare (classic/block/hook) är okänd.", "Kör wp_resolve_render_context för att välja rätt mallspår före ny redigering."

    if (
        isinstance(browser_audit, Mapping)
        and (
            browser_audit.get("header_overlap_viewports")
            or any(
                isinstance(vp, Mapping) and (vp.get("horizontal_overflow") or vp.get("overlapping_elements"))
                for vp in (browser_audit.get("viewports") or {}).values()
            )
        )
    ) or "horizontal_overflow" in joined_rules or "header_overlap" in joined_rules or "browser_dom" in joined_rules:
        return "responsive_layout", "Mobil-/desktop-viewport har horisontell overflow eller sticky header-kollision.", "Lägg till box-sizing: border-box, max-width: 100%, @media-stapling och scroll-margin-top / padding-top under fast header."

    if "change_scope" in joined_rules:
        return "change_scope", "Ändringen påverkar även kontrollprodukter utanför målgruppen.", "Avgränsa hooken med wp_workspace_hook_extension(scope=...) mot rätt produkt/kategori."

    if "deploy_coverage" in joined_rules or "no_workspace_code_executed" in joined_rules:
        return "deploy_coverage", "Ändrad PHP-kod eller product_edits är inte kopplad i functions.php.", "Inkludera modulfilen via require_once från functions.php eller binda obundna fält."

    if static_findings:
        f0 = static_findings[0]
        return "static_policy", f"Statisk Woo/WP-regel bruten: {f0.get('rule') or f0.get('source') or 'woo_static'}", "Korrigera den statiska regeln (escaping, HPOS eller Woo-guard) i rapporterad fil."

    scen_note = f" i scenario {failed_scenarios[0]}" if failed_scenarios else ""
    first_detail = str(root_causes[0].get("detail") or "")[:110] if root_causes else "okänd avvikelse"
    return "unknown", f"Verifieringen stoppades{scen_note}: {first_detail}.", "Läs exakt misslyckad artefakt/rad och applicera en avgränsad rättning."


def diagnose_minimum_discriminator(
    *,
    root_causes: Sequence[Mapping[str, Any]] = (),
    php_errors: Sequence[Any] = (),
    static_findings: Sequence[Mapping[str, Any]] = (),
    failed_scenarios: Sequence[str] = (),
    missing_capabilities: Sequence[Any] = (),
    browser_audit: Mapping[str, Any] | None = None,
    tried_strategies: Sequence[str] = (),
    memory_ranked_strategies: Sequence[str] = (),
) -> DiagnosisResult:
    """Select root-cause hypothesis, minimum discriminating read/check, and next strategy."""
    family, root_hyp, repair_hyp = _classify_family(
        root_causes=root_causes,
        php_errors=php_errors,
        static_findings=static_findings,
        failed_scenarios=failed_scenarios,
        missing_capabilities=missing_capabilities,
        browser_audit=browser_audit,
    )
    disc_tool, disc_purpose = _SENSITIVE_FIELDS_DISCRIMINATOR.get(family, _SENSITIVE_FIELDS_DISCRIMINATOR["unknown"])
    target_path = ""
    if static_findings:
        target_path = str(static_findings[0].get("file") or "")
    elif root_causes:
        target_path = str(root_causes[0].get("path") or "")

    base_strats = list(memory_ranked_strategies or ()) + [
        s for s in default_strategies_for_family(family) if s not in set(memory_ranked_strategies or ())
    ]
    tried_set = {str(s).strip() for s in tried_strategies if str(s).strip()}
    untried = [s for s in base_strats if s not in tried_set]
    recommended = untried[0] if untried else (base_strats[0] if base_strats else "inspect_minimum_failing_artifact")
    alts = tuple(s for s in base_strats if s != recommended)
    return DiagnosisResult(
        failure_family=family,
        root_cause_hypothesis=sanitize_mission_text(root_hyp, max_len=200),
        minimum_discriminator={
            "tool": disc_tool,
            "target": sanitize_mission_text(target_path, max_len=100),
            "purpose_sv": sanitize_mission_text(disc_purpose, max_len=160),
        },
        repair_hypothesis=sanitize_mission_text(repair_hyp, max_len=200),
        recommended_strategy=sanitize_mission_text(recommended, max_len=80),
        alternative_strategies=tuple(sanitize_mission_text(s, max_len=80) for s in alts[:5]),
        auto_repair_eligible=(family != "environment_missing"),
        diagnosed_at=wall_clock.now_iso(),
    )
