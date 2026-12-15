"""Pure-Python WordPress & WooCommerce development, verification, and coverage engine.

Supports render-context discovery, builder/checkout/product/hook inspection, safe FSE
block-template & PHP hook generation, 10-scenario synthetic order-confirmation testing,
cross-stage visual parity comparison, and 100% deploy-coverage verification.

No live network calls or shell processes run in this module.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any

from ecom_ops.wp_ops.html_sanitize import UNSAFE_PRODUCT_HTML_RE
from ecom_ops.wp_ops.pii import contains_real_pii, detect_pii_kinds
from ecom_ops.wp_ops.review.knowledge import template_candidates
from ecom_ops.wp_ops.source_scan import iter_source_files, line_at
from ecom_ops.wp_ops.static_checks import run_static_checks
from ecom_ops.wp_ops.woo_templates import (
    analyze_php_hooks,
    audit_overrides,
    detect_order_mutations,
    extract_php_code_segments,
)

COMMERCIAL_PRICE_FIELDS: frozenset[str] = frozenset({"regular_price", "sale_price"})
DISPLAY_PRICE_FIELDS: frozenset[str] = frozenset({"price", "display_price_text"})
WOO_DATA_EDIT_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "name",
        "short_description",
        "description",
        "regular_price",
        "sale_price",
        "stock_quantity",
        "stock_status",
        "status",
        "slug",
    }
)
DESIGN_OVERLAY_FIELDS: frozenset[str] = frozenset({"button_text", "badge_text", "replacements"})
_SANDBOX_META_FILES: frozenset[str] = frozenset(
    {"page_draft.json", "product_edits.json", "preview_overlay.json"}
)

_BUTTON_HOOKS = frozenset(
    {"woocommerce_product_single_add_to_cart_text", "woocommerce_product_add_to_cart_text"}
)
_BADGE_HOOKS = frozenset(
    {
        "woocommerce_sale_flash",
        "woocommerce_before_single_product_summary",
        "woocommerce_single_product_summary",
    }
)
_PRICE_HOOKS = frozenset(
    {
        "woocommerce_get_price_html",
        "woocommerce_get_price",
        "woocommerce_variable_price_html",
        "woocommerce_product_get_price",
        "woocommerce_product_get_regular_price",
        "woocommerce_product_get_sale_price",
    }
)
_TEXT_HOOKS = frozenset(
    {"the_content", "woocommerce_short_description", "gettext", "ngettext", "woocommerce_product_tabs"}
)
_GLOBAL_STORE_HOOKS = frozenset(
    {
        "woocommerce_before_add_to_cart_button",
        "woocommerce_before_shop_loop_item",
        "woocommerce_after_shop_loop_item",
        "woocommerce_before_checkout_form",
        "woocommerce_package_rates",
        "wp_head",
        "wp_footer",
        "template_redirect",
    }
)
_STOREWIDE_TEMPLATE_EXACT = frozenset(
    {
        "woocommerce/content-product.php",
        "woocommerce/archive-product.php",
        "header.php",
        "footer.php",
        "templates/single-product.html",
        "templates/archive-product.html",
    }
)
_STOREWIDE_TEMPLATE_PREFIXES = ("woocommerce/single-product/",)

_TRACKING_PLUGIN_SLUGS: dict[str, str] = {
    "duracelltomi-google-tag-manager": "GTM4WP",
    "gtm4wp": "GTM4WP",
    "google-site-kit": "Google Site Kit",
    "pixelyoursite": "PixelYourSite",
    "pixelyoursite-pro": "PixelYourSite Pro",
    "facebook-for-woocommerce": "Facebook for WooCommerce",
    "funnel-builder": "FunnelKit",
    "funnel-builder-pro": "FunnelKit Pro",
    "woocommerce-google-analytics-integration": "WooCommerce Google Analytics",
}
_CONSENT_PLUGIN_HINTS = ("complianz", "cookieyes", "cookiebot", "consent", "gdpr")
_THANKYOU_PATH_HINTS = (
    "order-received",
    "thankyou",
    "thank-you",
    "tacksida",
    "takkeside",
    "ordrebekreftelse",
    "ordrebekraeftelse",
    "order-confirmation",
)

ALL_PURCHASE_FLOW_SCENARIOS: tuple[str, ...] = (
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
EXTENDED_PURCHASE_FLOW_SCENARIOS: tuple[str, ...] = (
    "wrong_customer",
    "missing_image",
    "missing_order",
)
_SCENARIO_ALIASES: dict[str, str] = {
    "paid": "paid_order",
    "pending": "pending_order",
    "failed": "failed_order",
    "guest": "guest_checkout",
    "logged_in": "logged_in_customer",
    "loggedin": "logged_in_customer",
    "invalid_key": "invalid_order_key",
    "invalid": "invalid_order_key",
    "multi_item": "multi_item_order",
    "multi": "multi_item_order",
    "coupon": "coupon_and_shipping",
    "coupon_shipping": "coupon_and_shipping",
    "reload": "reload_idempotency",
    "idempotency": "reload_idempotency",
    "mobile": "responsive_mobile_desktop",
    "responsive": "responsive_mobile_desktop",
    "wrong_user": "wrong_customer",
    "unauthorized_customer": "wrong_customer",
    "missing_img": "missing_image",
    "no_image": "missing_image",
}

_MARKET_LOCALE_CURRENCY: dict[str, tuple[str, str]] = {
    "dk": ("da_DK", "DKK"),
    "no": ("nb_NO", "NOK"),
    "se": ("sv_SE", "SEK"),
    "fi": ("fi_FI", "EUR"),
}


def infer_site_locale_currency(
    site_obj: Any = None,
    *,
    site_id: str = "",
) -> tuple[str, str, bool]:
    """Infer ``(store_locale, store_currency, verified)`` from site metadata without guessing prod verification."""
    market = ""
    if site_obj is not None:
        rm = getattr(site_obj, "resolved_market", None)
        if callable(rm):
            try:
                market = str(rm() or "").strip().lower()
            except Exception:
                market = ""
        if not market:
            market = str(getattr(site_obj, "market", "") or "").strip().lower()
        if not market:
            url_txt = str(getattr(site_obj, "canonical_url", "") or "").strip().lower()
            for tok in ("dk", "no", "se", "fi"):
                if f".{tok}" in url_txt or f"azom-{tok}" in url_txt or f"azom{tok}" in url_txt:
                    market = tok
                    break
    if not market and site_id:
        low_id = str(site_id).strip().lower()
        for tok in ("dk", "no", "se", "fi"):
            if f"-{tok}" in low_id or low_id.endswith(tok):
                market = tok
                break
    loc, cur = _MARKET_LOCALE_CURRENCY.get(market, ("nb_NO", "NOK"))
    return loc, cur, False

HOOK_EXTENSION_PRESETS: frozenset[str] = frozenset(
    {
        "thankyou_sections",
        "product_button_text",
        "product_badge",
        "product_display_price",
        "product_compatibility_box",
        "conditional_upsells",
        "custom",
    }
)
COMPONENT_SCOPES: tuple[str, ...] = (
    "single_product",
    "product_variation",
    "selected_products",
    "product_category",
    "global",
)
PRODUCT_SCOPED_PRESETS: frozenset[str] = frozenset(
    {
        "product_button_text",
        "product_badge",
        "product_display_price",
        "product_compatibility_box",
        "conditional_upsells",
    }
)
_ALL_PRODUCT_HOOKS = (
    _BUTTON_HOOKS
    | _BADGE_HOOKS
    | _PRICE_HOOKS
    | _TEXT_HOOKS
    | _GLOBAL_STORE_HOOKS
    | frozenset({"woocommerce_after_single_product_summary"})
)
_SCOPE_COMMENT_RE = re.compile(r"@azom-scope\s*:\s*([a-z0-9_]+)", re.I)
_SCOPE_PID_GUARD_RE = re.compile(r"(?:->\s*get_id\s*\(\s*\)|\$product_id|\$pid)\s*===?\s*(\d+)\b")
_SCOPE_VID_GUARD_RE = re.compile(r"(?:->\s*get_parent_id\s*\(\s*\)|\$variation_id)\s*===?\s*(\d+)\b")
_SCOPE_PID_ARRAY_RE = re.compile(r"\$target_pids\s*=\s*array\s*\(([^)]+)\)", re.I)
_SCOPE_CAT_ARRAY_RE = re.compile(r"\$target_cats\s*=\s*array\s*\(([^)]+)\)", re.I)
_DYNAMIC_INC_GLOB_RE = re.compile(r"\bglob\s*\([^;\n]*inc/\*\.php", re.I)
_REQUIRE_STMT_RE = re.compile(
    r"\b(?:require_once|require|include_once|include)\b([^;\n]*);",
    re.I,
)
_VAR_PHP_ASSIGN_RE = re.compile(
    r"(\$[A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;\n]*);",
)
_PHP_PATH_LITERAL_RE = re.compile(r"['\"]([^'\"\n]+\.php)['\"]", re.I)
_PHP_VAR_REF_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")

_TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_/-]{0,120}(?:\.html)?$")
_FIXED_WIDTH_PX_RE = re.compile(r"\bwidth\s*:\s*(\d{3,4})\s*px\b", re.I)


def classify_product_edit_layers(raw_edits: Mapping[str, Any] | None) -> dict[str, Any]:
    """Classify ``product_edits.json`` keys into Woo data, commercial pricing, and design layers."""
    if not isinstance(raw_edits, Mapping):
        return {
            "product_data": [],
            "commercial_price": [],
            "display_price_only": [],
            "design_preview_only": [],
            "commercial_price_change": False,
        }
    items = (
        [x for x in raw_edits["products"] if isinstance(x, Mapping)]
        if isinstance(raw_edits.get("products"), list)
        else [raw_edits]
    )
    data_fields: set[str] = set()
    comm_fields: set[str] = set()
    disp_fields: set[str] = set()
    design_fields: set[str] = set()
    for item in items:
        for key, val in item.items():
            if val is None:
                continue
            if key in COMMERCIAL_PRICE_FIELDS:
                comm_fields.add(str(key))
            elif key in WOO_DATA_EDIT_FIELDS:
                data_fields.add(str(key))
            elif key in DISPLAY_PRICE_FIELDS and str(val).strip():
                disp_fields.add(str(key))
            elif key in DESIGN_OVERLAY_FIELDS:
                if key == "replacements":
                    if isinstance(val, list) and val:
                        design_fields.add("replacements")
                elif str(val).strip():
                    design_fields.add(str(key))
    return {
        "product_data": sorted(data_fields),
        "commercial_price": sorted(comm_fields),
        "display_price_only": sorted(disp_fields),
        "design_preview_only": sorted(design_fields),
        "commercial_price_change": bool(comm_fields),
    }


def _extract_noncomment_text(content: str, *, is_php: bool) -> str:
    if not is_php:
        return content
    stripped, _in_str = extract_php_code_segments(content)
    return stripped


def _extract_require_targets(content: str) -> set[str]:
    stripped, _in_str = extract_php_code_segments(content)
    refs: set[str] = set()
    var_paths: dict[str, str] = {}
    events: list[tuple[int, str, Any]] = []
    for am in _VAR_PHP_ASSIGN_RE.finditer(stripped):
        pm = _PHP_PATH_LITERAL_RE.search(am.group(2))
        if pm is not None:
            raw_p = pm.group(1).strip().replace("\\", "/").lstrip("./").lower()
            if raw_p:
                events.append((am.start(), "assign", (am.group(1), raw_p)))
    for rm in _REQUIRE_STMT_RE.finditer(stripped):
        events.append((rm.start(), "require", rm.group(1)))
    events.sort(key=lambda item: item[0])
    for _pos, kind, payload in events:
        if kind == "assign":
            vname, rpath = payload
            var_paths[vname] = rpath
            continue
        stmt = str(payload)
        for lm in _PHP_PATH_LITERAL_RE.finditer(stmt):
            raw = lm.group(1).strip().replace("\\", "/").lstrip("./").lower()
            if raw:
                refs.add(raw)
                refs.add(raw.rsplit("/", 1)[-1])
        for vm in _PHP_VAR_REF_RE.finditer(stmt):
            bound = var_paths.get(vm.group(0))
            if bound:
                refs.add(bound)
                refs.add(bound.rsplit("/", 1)[-1])
    return refs


def _resolve_wired_files(norm_files: Mapping[str, str]) -> tuple[set[str], list[str]]:
    """Determine which code/template files are actually loaded at runtime via entrypoints."""
    wired: set[str] = set()
    entrypoints: list[str] = []
    for rel in norm_files:
        low = rel.lower()
        if low.endswith(".html") or low.startswith(("woocommerce/", "templates/", "assets/")):
            wired.add(low)
        elif "/" not in low and low.endswith(".php"):
            wired.add(low)
            entrypoints.append(low)
    changed = True
    while changed:
        changed = False
        for act in list(wired):
            if not act.endswith(".php"):
                continue
            act_src = norm_files.get(act, "")
            refs = _extract_require_targets(act_src)
            stripped_act, act_in_str = extract_php_code_segments(act_src)
            glob_m = _DYNAMIC_INC_GLOB_RE.search(stripped_act)
            has_dynamic_inc_glob = bool(
                glob_m is not None
                and not (glob_m.start() < len(act_in_str) and act_in_str[glob_m.start()])
            )
            if not refs and not has_dynamic_inc_glob:
                continue
            for rel in norm_files:
                low = rel.lower()
                if low in wired or not low.endswith(".php"):
                    continue
                base = low.rsplit("/", 1)[-1]
                if low in refs or base in refs or (has_dynamic_inc_glob and low.startswith("inc/")):
                    wired.add(low)
                    changed = True
    unwired_inc: list[str] = []
    # Any PHP under plain code directories that no entrypoint ever loads is
    # dead code — it must not silently count as covered/deployable.
    has_inc_php = [
        r
        for r in norm_files
        if r.lower().endswith(".php")
        and r.lower().startswith(("inc/", "includes/", "lib/", "src/"))
    ]
    if has_inc_php and not entrypoints:
        # Fallback if workspace only contains partial files unless functions.php exists without require
        pass
    for rel in sorted(has_inc_php):
        low = rel.lower()
        if low not in wired:
            unwired_inc.append(rel)
    return wired, unwired_inc


def _extract_brace_block(text: str, in_str: Sequence[bool], open_brace_idx: int) -> str:
    n = len(text)
    if open_brace_idx < 0 or open_brace_idx >= n or text[open_brace_idx] != "{":
        return ""
    depth = 0
    i = open_brace_idx
    while i < n:
        if not (i < len(in_str) and in_str[i]):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    return text[open_brace_idx : i + 1]
        i += 1
    return text[open_brace_idx:]


def _collect_scope_guards(
    text: str,
    *,
    is_php: bool,
    in_str: Sequence[bool] | None = None,
) -> tuple[set[int], set[int], set[str]]:
    if in_str is None:
        text, in_str = extract_php_code_segments(text) if is_php else (text, [])

    def _outside_str(pos: int) -> bool:
        return not (is_php and 0 <= pos < len(in_str) and in_str[pos])

    pids: set[int] = {
        int(m.group(1))
        for m in _SCOPE_PID_GUARD_RE.finditer(text)
        if _outside_str(m.start()) and int(m.group(1)) > 0
    }
    for am in _SCOPE_PID_ARRAY_RE.finditer(text):
        if not _outside_str(am.start()):
            continue
        for n in re.findall(r"\b(\d+)\b", am.group(1)):
            if int(n) > 0:
                pids.add(int(n))
    vids: set[int] = {
        int(m.group(1))
        for m in _SCOPE_VID_GUARD_RE.finditer(text)
        if _outside_str(m.start()) and int(m.group(1)) > 0
    }
    cats: set[str] = set()
    for cm in _SCOPE_CAT_ARRAY_RE.finditer(text):
        if not _outside_str(cm.start()):
            continue
        for s in re.findall(r"['\"]([a-z0-9_-]+)['\"]", cm.group(1), re.I):
            cats.add(s.lower())
    for ht in re.finditer(r"\bhas_term\s*\(\s*['\"]([a-z0-9_-]+)['\"]", text, re.I):
        if _outside_str(ht.start()):
            cats.add(ht.group(1).lower())
    return pids, vids, cats


def _has_unscoped_hook_callback(
    stripped: str,
    in_str: Sequence[bool],
    parsed_hooks: Mapping[str, Any],
) -> bool:
    """Inspect every registered product/global hook callback individually (no whole-file guard bleed)."""
    fn_defs: dict[str, tuple[str, int]] = {}
    for fm in re.finditer(r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", stripped):
        if fm.start() < len(in_str) and in_str[fm.start()]:
            continue
        b_idx = stripped.find("{", fm.end())
        if b_idx != -1:
            fn_defs[fm.group(1)] = (_extract_brace_block(stripped, in_str, b_idx), fm.start())

    line_offsets = [0]
    for idx, ch in enumerate(stripped):
        if ch == "\n":
            line_offsets.append(idx + 1)

    for call in (*parsed_hooks.get("add_action", ()), *parsed_hooks.get("add_filter", ())):
        h_name = str(call.get("hook") or "").strip().lower()
        if h_name not in _ALL_PRODUCT_HOOKS:
            continue
        line_no = int(call.get("line") or 1)
        start_off = line_offsets[line_no - 1] if 1 <= line_no <= len(line_offsets) else 0
        fn_name = re.escape(str(call.get("fn") or "add_action"))
        call_m = re.search(rf"\b{fn_name}\s*\(", stripped[start_off:])
        if call_m is None:
            continue
        call_start = start_off + call_m.start()
        comma_idx = -1
        p_depth = 0
        pos = start_off + call_m.end() - 1
        while pos < len(stripped):
            if not (pos < len(in_str) and in_str[pos]):
                ch = stripped[pos]
                if ch == "(":
                    p_depth += 1
                elif ch == ")":
                    p_depth -= 1
                    if p_depth <= 0:
                        break
                elif ch == "," and p_depth == 1:
                    comma_idx = pos
                    break
            pos += 1
        if comma_idx == -1:
            continue
        cb_expr = stripped[comma_idx + 1 :].lstrip()
        cb_body = ""
        if re.match(r"^(?:static\s+)?function\b", cb_expr, re.I):
            offset_rel = len(stripped[comma_idx + 1 :]) - len(cb_expr)
            brace_idx = stripped.find("{", comma_idx + 1 + offset_rel)
            if brace_idx != -1:
                cb_body = _extract_brace_block(stripped, in_str, brace_idx)
        elif re.match(r"^(?:static\s+)?fn\s*\(", cb_expr, re.I):
            cb_body = str((call.get("args") or ["", ""])[1] if len(call.get("args") or ()) >= 2 else cb_expr[:600])
        else:
            cb_name = str(call.get("callback") or "").strip().split("::", 1)[-1]
            if cb_name in fn_defs:
                cb_body = fn_defs[cb_name][0]
        # Expand one hop into local helper functions called inside the callback (e.g. azom_*_matches_scope)
        expanded_body = cb_body
        if cb_body:
            for helper_m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", cb_body):
                h_fn = helper_m.group(1)
                if h_fn in fn_defs:
                    expanded_body += "\n" + fn_defs[h_fn][0]
        # Also allow enclosing if-guards wrapping the add_action/add_filter line directly
        enclosing_prefix = stripped[max(0, call_start - 320) : call_start]
        if enclosing_prefix:
            expanded_body = enclosing_prefix + "\n" + expanded_body
        c_pids, c_vids, c_cats = _collect_scope_guards(expanded_body, is_php=False)
        if not (c_pids or c_vids or c_cats):
            return True
    return False


def _parse_module_scope_and_hooks(rel: str, content: str) -> dict[str, Any]:
    low = rel.lower()
    is_php = low.endswith((".php", ".phtml", ".inc"))
    hooks_reg: set[str] = set()
    parsed: dict[str, Any] = {"add_action": [], "add_filter": []}
    if is_php:
        parsed = analyze_php_hooks(content)
        for call in (*parsed["add_action"], *parsed["add_filter"]):
            h_name = str(call.get("hook") or "").strip().lower()
            if h_name:
                hooks_reg.add(h_name)
    stripped, in_str = extract_php_code_segments(content) if is_php else (content, [False] * len(content))
    exec_text = stripped
    scope_m = _SCOPE_COMMENT_RE.search(content[:2048])
    declared_scope = scope_m.group(1).lower() if scope_m else ""
    pids, vids, cats = _collect_scope_guards(stripped, is_php=is_php, in_str=in_str)
    prod_hooks = sorted(hooks_reg & _ALL_PRODUCT_HOOKS)
    inferred_scoped = bool(pids or vids or cats)
    unscoped_hook = bool(is_php and prod_hooks and _has_unscoped_hook_callback(stripped, in_str, parsed))
    if declared_scope == "global" or unscoped_hook:
        eff_scope = "global"
    elif declared_scope:
        eff_scope = declared_scope
    elif vids:
        eff_scope = "product_variation"
    elif len(pids) == 1:
        eff_scope = "single_product"
    elif len(pids) > 1:
        eff_scope = "selected_products"
    elif cats:
        eff_scope = "product_category"
    elif prod_hooks:
        eff_scope = "global"
    else:
        eff_scope = ""
    return {
        "path": rel,
        "hooks": hooks_reg,
        "product_hooks": prod_hooks,
        "exec_text": exec_text,
        "normalized_exec_text": " ".join(exec_text.split()),
        "scope": eff_scope,
        "product_ids": sorted(pids),
        "variation_ids": sorted(vids),
        "category_slugs": sorted(cats),
        "inferred_scoped": inferred_scoped,
        "unscoped_global_hook": unscoped_hook,
        "is_global": eff_scope == "global",
    }


def _collect_hook_names_and_raw(
    workspace_files: Mapping[str, str] | None,
) -> tuple[dict[str, str], set[str], str]:
    if not workspace_files:
        return {}, set(), ""
    norm_files = {
        rel.strip().replace("\\", "/").lower(): txt
        for rel, txt in iter_source_files(workspace_files)
        if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_FILES
    }
    wired_set, _unwired = _resolve_wired_files(norm_files)
    registered_hooks: set[str] = set()
    raw_chunks: list[str] = []
    for rel, content in norm_files.items():
        if rel.startswith("inc/") and rel not in wired_set:
            continue
        is_php = rel.endswith((".php", ".phtml", ".inc"))
        raw_chunks.append(_extract_noncomment_text(content, is_php=is_php))
        if is_php:
            parsed = analyze_php_hooks(content)
            for call in (*parsed["add_action"], *parsed["add_filter"]):
                h_name = str(call.get("hook") or "").strip().lower()
                if h_name:
                    registered_hooks.add(h_name)
    return norm_files, registered_hooks, "\n".join(raw_chunks)


def detect_global_scope_components(
    workspace_files: Mapping[str, str] | None,
    *,
    changed_paths: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return workspace files whose hooks or storewide template overrides apply storewide / globally."""
    if not workspace_files:
        return []
    norm_files = {
        rel.strip().replace("\\", "/").lower(): txt
        for rel, txt in iter_source_files(workspace_files)
        if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_FILES
    }
    changed_set: set[str] | None = None
    if changed_paths is not None:
        changed_set = {
            str(p or "").strip().replace("\\", "/").lstrip("./").lower()
            for p in changed_paths
            if str(p or "").strip()
        }
        if not changed_set:
            return []
    wired_set, _unwired = _resolve_wired_files(norm_files)
    globals_out: list[dict[str, Any]] = []
    for rel, content in sorted(norm_files.items()):
        if changed_set is not None and rel not in changed_set:
            continue
        is_storewide_tpl = rel in _STOREWIDE_TEMPLATE_EXACT or rel.startswith(_STOREWIDE_TEMPLATE_PREFIXES)
        if not rel.endswith((".php", ".phtml", ".inc")) and not is_storewide_tpl:
            continue
        if rel.startswith("inc/") and rel not in wired_set:
            continue
        meta = _parse_module_scope_and_hooks(rel, content)
        has_explicit_global = bool(
            _SCOPE_COMMENT_RE.search(content[:2048] or "") and meta["is_global"]
        )
        if has_explicit_global:
            globals_out.append(
                {
                    "path": rel,
                    "scope": "global",
                    "hooks": meta["product_hooks"],
                    "reason": "explicit_global_scope",
                }
            )
        elif meta["product_hooks"] and (
            meta["is_global"] or meta.get("unscoped_global_hook") or not meta["inferred_scoped"]
        ):
            reason = (
                "unscoped_hook_callback"
                if meta.get("unscoped_global_hook") and meta["inferred_scoped"]
                else "missing_product_scope_guard"
            )
            globals_out.append(
                {
                    "path": rel,
                    "scope": meta["scope"] or "global",
                    "hooks": meta["product_hooks"],
                    "reason": reason,
                }
            )
        elif is_storewide_tpl and (not meta["inferred_scoped"] or meta["scope"] in {"", "global"}):
            globals_out.append(
                {
                    "path": rel,
                    "scope": "global",
                    "hooks": meta["product_hooks"],
                    "reason": "storewide_template_override",
                }
            )
    return globals_out


def _safe_pos_int(raw: Any) -> int:
    try:
        v = int(str(raw).strip())
        return v if v > 0 else 0
    except (TypeError, ValueError):
        return 0


def _module_matches_target_product(
    meta: Mapping[str, Any],
    *,
    target_pid: int,
    target_vid: int,
    intended_scope: str,
) -> tuple[bool, str]:
    mod_scope = str(meta.get("scope") or "")
    mod_pids = set(meta.get("product_ids") or ())
    mod_vids = set(meta.get("variation_ids") or ())
    mod_cats = set(meta.get("category_slugs") or ())
    if intended_scope == "global":
        return True, ""
    if mod_scope == "global" or (meta.get("product_hooks") and not mod_pids and not mod_vids and not mod_cats):
        if target_pid > 0:
            return False, "unscoped_hook_for_product"
    if target_pid > 0 and mod_pids and target_pid not in mod_pids:
        return False, "product_id_mismatch"
    if target_vid > 0 and mod_vids and target_vid not in mod_vids:
        return False, "variation_id_mismatch"
    if target_vid > 0 and mod_pids and target_pid in mod_pids and not mod_vids and mod_scope == "product_variation":
        return False, "variation_id_mismatch"
    return True, ""


def analyze_product_edits_coverage(
    raw_edits: Mapping[str, Any] | None,
    *,
    workspace_files: Mapping[str, str] | None = None,
    work_sha256: str = "",
    runtime_product_results: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify product edits map cleanly to wired, target-scoped, value-verified workspace artifacts."""
    if not isinstance(raw_edits, Mapping):
        return {
            "woo_rest_fields": [],
            "commercial_price_fields": [],
            "commercial_price_entries": [],
            "ambiguous_price_fields": [],
            "unmapped_preview_fields": [],
            "mismatched_bindings": [],
            "unwired_modules": [],
            "binding_provenance": [],
            "global_scope_components": [],
            "covered_visual_fields": [],
            "all_visual_covered": True,
            "has_any_deployable": False,
        }

    items = (
        [x for x in raw_edits["products"] if isinstance(x, Mapping)]
        if isinstance(raw_edits.get("products"), list)
        else [raw_edits]
    )
    woo_rest_fields: set[str] = set()
    comm_price_fields: set[str] = set()
    comm_entries: list[dict[str, Any]] = []
    ambiguous_prices: list[str] = []
    unmapped_preview: list[str] = []
    mismatched_bindings: list[dict[str, Any]] = []
    binding_provenance: list[dict[str, Any]] = []
    covered_visual: list[str] = []

    norm_files = {
        rel.strip().replace("\\", "/").lower(): txt
        for rel, txt in iter_source_files(workspace_files or {})
        if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_FILES
    }
    wired_set, unwired_modules = _resolve_wired_files(norm_files)
    wired_metas: list[dict[str, Any]] = [
        _parse_module_scope_and_hooks(rel, txt)
        for rel, txt in sorted(norm_files.items())
        if rel in wired_set
    ]
    global_components = detect_global_scope_components(workspace_files)

    tpl_has_price = "woocommerce/single-product/price.php" in wired_set or "templates/single-product.html" in wired_set
    tpl_button_files = [m for m in wired_metas if m["path"].startswith("woocommerce/single-product/add-to-cart/")]
    tpl_badge_files = [m for m in wired_metas if m["path"] == "woocommerce/single-product/sale-flash.php"]

    rt_target = (runtime_product_results or {}).get("target_render") if isinstance(runtime_product_results, Mapping) else None

    def _find_bound_module(
        *,
        field: str,
        hook_set: frozenset[str],
        template_candidates_list: list[dict[str, Any]],
        expected_text: str,
        target_pid: int,
        target_vid: int,
        intended_scope: str,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        candidates = [m for m in wired_metas if (set(m["hooks"]) & hook_set)] + list(template_candidates_list)
        if not candidates:
            return False, None, f"missing_hook_or_template:{field}"
        saw_scope_or_pid_mismatch = ""
        for cand in candidates:
            ok_scope, scope_err = _module_matches_target_product(
                cand, target_pid=target_pid, target_vid=target_vid, intended_scope=intended_scope
            )
            if not ok_scope:
                saw_scope_or_pid_mismatch = scope_err
                continue
            rt_matches = False
            if isinstance(rt_target, Mapping) and (target_pid <= 0 or int(rt_target.get("product_id") or 0) == target_pid):
                if field == "button_text" and expected_text in " ".join(str(rt_target.get("single_button_text") or "").split()):
                    rt_matches = True
                elif field in {"badge_text", "display_price_text", "price", "replacements"} and expected_text in " ".join(str(rt_target.get("rendered_html") or "").split()):
                    rt_matches = True
            text_matches = not expected_text or (expected_text in cand["normalized_exec_text"]) or rt_matches
            if not text_matches:
                saw_scope_or_pid_mismatch = f"expected_value_mismatch:{field}"
                continue
            return True, {
                "field": field,
                "product_id": target_pid or None,
                "variation_id": target_vid or None,
                "file": cand["path"],
                "hooks": sorted(set(cand["hooks"]) & hook_set),
                "scope": cand["scope"] or "template",
                "expected_value": expected_text[:80],
                "work_sha256": work_sha256,
                "verified_by": "runtime+source" if rt_matches else "source_binding",
            }, ""
        return False, None, saw_scope_or_pid_mismatch or f"unmatched:{field}"

    for item in items:
        pid_raw = item.get("product_id") or item.get("product_path") or ""
        target_pid = _safe_pos_int(item.get("product_id"))
        target_vid = _safe_pos_int(item.get("variation_id"))
        intended_scope = str(item.get("scope") or "").strip().lower()

        comm_item: dict[str, Any] = {}
        for k in WOO_DATA_EDIT_FIELDS:
            if item.get(k) is not None:
                woo_rest_fields.add(k)
                if k in COMMERCIAL_PRICE_FIELDS:
                    comm_price_fields.add(k)
                    comm_item[k] = str(item[k])
        if comm_item:
            comm_entries.append({"target": str(pid_raw), **comm_item})

        for disp_key in ("display_price_text", "price"):
            disp_val = item.get(disp_key)
            if disp_val is not None and str(disp_val).strip():
                disp_str = " ".join(str(disp_val).split()).strip()
                price_tpls = [m for m in wired_metas if m["path"] in {"woocommerce/single-product/price.php", "templates/single-product.html"}] if tpl_has_price else []
                ok_b, prov, err_code = _find_bound_module(
                    field=disp_key,
                    hook_set=_PRICE_HOOKS,
                    template_candidates_list=price_tpls,
                    expected_text=disp_str,
                    target_pid=target_pid,
                    target_vid=target_vid,
                    intended_scope=intended_scope,
                )
                if ok_b and prov is not None:
                    if disp_key not in covered_visual:
                        covered_visual.append(disp_key)
                    binding_provenance.append(prov)
                else:
                    if disp_key not in ambiguous_prices:
                        ambiguous_prices.append(disp_key)
                    if err_code and err_code not in {"missing_hook_or_template:" + disp_key}:
                        mismatched_bindings.append({"field": disp_key, "product_id": target_pid, "reason": err_code})

        btn_val = item.get("button_text")
        if btn_val is not None and str(btn_val).strip():
            btn_str = " ".join(str(btn_val).split()).strip()
            ok_b, prov, err_code = _find_bound_module(
                field="button_text",
                hook_set=_BUTTON_HOOKS,
                template_candidates_list=tpl_button_files,
                expected_text=btn_str,
                target_pid=target_pid,
                target_vid=target_vid,
                intended_scope=intended_scope,
            )
            if ok_b and prov is not None:
                if "button_text" not in covered_visual:
                    covered_visual.append("button_text")
                binding_provenance.append(prov)
            else:
                if "button_text" not in unmapped_preview:
                    unmapped_preview.append("button_text")
                mismatched_bindings.append({"field": "button_text", "product_id": target_pid, "reason": err_code})

        badge_val = item.get("badge_text")
        if badge_val is not None and str(badge_val).strip():
            badge_str = " ".join(str(badge_val).split()).strip()
            ok_b, prov, err_code = _find_bound_module(
                field="badge_text",
                hook_set=_BADGE_HOOKS,
                template_candidates_list=tpl_badge_files,
                expected_text=badge_str,
                target_pid=target_pid,
                target_vid=target_vid,
                intended_scope=intended_scope,
            )
            if ok_b and prov is not None:
                if "badge_text" not in covered_visual:
                    covered_visual.append("badge_text")
                binding_provenance.append(prov)
            else:
                if "badge_text" not in unmapped_preview:
                    unmapped_preview.append("badge_text")
                mismatched_bindings.append({"field": "badge_text", "product_id": target_pid, "reason": err_code})

        reps = item.get("replacements")
        if isinstance(reps, list) and reps:
            all_reps_ok = True
            rep_err = ""
            rep_provs: list[dict[str, Any]] = []
            for rep in reps:
                if not isinstance(rep, Mapping):
                    all_reps_ok = False
                    rep_err = "invalid_replacement_entry"
                    break
                new_t = " ".join(str(rep.get("new_text") or "").split()).strip()
                if not new_t:
                    continue
                ok_b, prov, err_code = _find_bound_module(
                    field="replacements",
                    hook_set=_TEXT_HOOKS,
                    template_candidates_list=wired_metas,
                    expected_text=new_t,
                    target_pid=target_pid,
                    target_vid=target_vid,
                    intended_scope=intended_scope,
                )
                if not ok_b or prov is None:
                    all_reps_ok = False
                    rep_err = err_code
                    break
                rep_provs.append(prov)
            if all_reps_ok:
                if "replacements" not in covered_visual:
                    covered_visual.append("replacements")
                binding_provenance.extend(rep_provs)
            else:
                if "replacements" not in unmapped_preview:
                    unmapped_preview.append("replacements")
                mismatched_bindings.append({"field": "replacements", "product_id": target_pid, "reason": rep_err})

    has_deployable_data = bool(woo_rest_fields or covered_visual)
    return {
        "woo_rest_fields": sorted(woo_rest_fields),
        "commercial_price_fields": sorted(comm_price_fields),
        "commercial_price_entries": comm_entries,
        "ambiguous_price_fields": ambiguous_prices,
        "unmapped_preview_fields": unmapped_preview,
        "mismatched_bindings": mismatched_bindings,
        "unwired_modules": unwired_modules,
        "binding_provenance": binding_provenance,
        "global_scope_components": global_components,
        "covered_visual_fields": covered_visual,
        "all_visual_covered": not ambiguous_prices and not unmapped_preview and not unwired_modules,
        "has_any_deployable": has_deployable_data and not unwired_modules,
    }


def verify_change_scope(
    workspace_files: Mapping[str, str],
    *,
    intended_scope: str | None = None,
    intended_product_ids: Iterable[int] | None = None,
    intended_variation_ids: Iterable[int] | None = None,
    intended_category_slugs: Iterable[str] | None = None,
    runtime_product_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify workspace hooks only affect intended products/variations/categories or explicit global scope."""
    norm_files = {
        rel.strip().replace("\\", "/").lower(): txt
        for rel, txt in iter_source_files(workspace_files or {})
        if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_FILES
    }
    wired_set, unwired = _resolve_wired_files(norm_files)
    want_scope = str(intended_scope or "").strip().lower()
    want_pids = {int(x) for x in (intended_product_ids or ()) if int(x) > 0}
    want_vids = {int(x) for x in (intended_variation_ids or ()) if int(x) > 0}
    want_cats = {str(x).strip().lower() for x in (intended_category_slugs or ()) if str(x).strip()}

    findings: list[str] = []
    if unwired:
        findings.extend(f"unwired_module:{p}" for p in unwired)

    modules: list[dict[str, Any]] = []
    for rel, txt in sorted(norm_files.items()):
        if not rel.endswith((".php", ".phtml", ".inc")) or rel not in wired_set:
            continue
        meta = _parse_module_scope_and_hooks(rel, txt)
        if not meta["product_hooks"]:
            continue
        modules.append(
            {
                "path": rel,
                "scope": meta["scope"],
                "product_ids": meta["product_ids"],
                "variation_ids": meta["variation_ids"],
                "category_slugs": meta["category_slugs"],
                "hooks": meta["product_hooks"],
                "is_global": meta["is_global"],
            }
        )
        if meta["is_global"] and want_scope and want_scope != "global":
            findings.append(f"unintended_global_scope:{rel}")
        if want_pids and meta["product_ids"] and not want_pids.issubset(set(meta["product_ids"])):
            findings.append(f"product_id_scope_mismatch:{rel}")
        if want_vids and meta["variation_ids"] and not want_vids.issubset(set(meta["variation_ids"])):
            findings.append(f"variation_id_scope_mismatch:{rel}")
        if want_cats and meta["category_slugs"] and not want_cats.issubset(set(meta["category_slugs"])):
            findings.append(f"category_scope_mismatch:{rel}")

    globals_detected = detect_global_scope_components(workspace_files)
    runtime_isolation_ok: bool | None = None
    if isinstance(runtime_product_result, Mapping) and runtime_product_result.get("runtime_executed"):
        tgt = runtime_product_result.get("target_render") or {}
        ctrl = runtime_product_result.get("control_render") or {}
        if isinstance(tgt, Mapping) and isinstance(ctrl, Mapping):
            ctrl_custom = (
                bool(str(ctrl.get("before_summary_html") or "").strip())
                or bool(str(ctrl.get("summary_html") or "").strip())
                or bool(str(ctrl.get("after_summary_html") or "").strip())
                or str(ctrl.get("single_button_text") or "Legg i handlekurv") != "Legg i handlekurv"
            )
            if want_scope != "global" and ctrl_custom:
                findings.append("control_product_leaked_global_modification")
                runtime_isolation_ok = False
            else:
                runtime_isolation_ok = True

    return {
        "ok": len(findings) == 0,
        "scope_verified": len(findings) == 0,
        "intended_scope": want_scope or ("global" if globals_detected else "scoped"),
        "product_modules": modules,
        "global_scope_components": globals_detected,
        "requires_explicit_global_approval": bool(globals_detected),
        "runtime_isolation_ok": runtime_isolation_ok,
        "findings": findings,
    }


def _infer_context_from_inputs(
    *,
    path: str | None = None,
    page_type: str | None = None,
    slug: str | None = None,
    post_type: str | None = None,
) -> str:
    clean_pt = str(page_type or "").strip().lower()
    if clean_pt:
        try:
            return template_candidates(clean_pt)["context"]
        except ValueError:
            pass
    raw_path = str(path or slug or "").strip().lower()
    if any(tok in raw_path for tok in _THANKYOU_PATH_HINTS):
        return "woo_order_confirmation"
    if any(tok in raw_path for tok in ("/kasse", "/checkout", "checkout", "kasse")):
        return "woo_checkout"
    if any(tok in raw_path for tok in ("/handlekurv", "/varukorg", "/cart", "varukorg", "handlekurv")):
        return "woo_cart"
    if post_type == "product" or any(tok in raw_path for tok in ("/produkt/", "/product/")):
        return "woo_product"
    if any(tok in raw_path for tok in ("/butik", "/butikk", "/shop", "/webshop")):
        return "woo_shop"
    if any(tok in raw_path for tok in ("/mitt-konto", "/min-konto", "/my-account")):
        return "woo_account"
    if raw_path in {"", "/"}:
        return "front_page"
    return "page"


def _detect_theme_architecture(
    theme_files: Mapping[str, str] | None,
    active_plugins: Iterable[str] | None = None,
) -> dict[str, Any]:
    norm_files = {
        rel.strip().replace("\\", "/"): txt
        for rel, txt in iter_source_files(theme_files or {})
    }
    lower_paths = {p.lower(): p for p in norm_files}
    plugin_set = {str(p or "").strip().lower() for p in (active_plugins or ()) if str(p or "").strip()}
    has_theme_json = "theme.json" in lower_paths
    block_templates = sorted(
        p for p in norm_files if p.lower().startswith("templates/") and p.lower().endswith(".html")
    )
    woo_overrides = sorted(
        p for p in norm_files if (p.lower().startswith("woocommerce/") or "/woocommerce/" in p.lower()) and p.lower().endswith(".php")
    )
    classic_php = sorted(
        p for p in norm_files if p.lower().endswith(".php") and not p.lower().startswith("woocommerce/")
    )
    if has_theme_json and block_templates and not woo_overrides:
        theme_arch = "block_theme"
    elif has_theme_json or block_templates:
        theme_arch = "hybrid"
    else:
        theme_arch = "classic"

    builders: list[str] = []
    if has_theme_json or block_templates:
        builders.append("gutenberg_fse")
    if "templates/order-confirmation.html" in lower_paths or "woocommerce" in plugin_set:
        builders.append("woocommerce_blocks" if theme_arch != "classic" else "woocommerce_classic")
    if "elementor" in plugin_set or "elementor-pro" in plugin_set:
        builders.append("elementor")
    if "funnel-builder" in plugin_set or "funnel-builder-pro" in plugin_set:
        builders.append("funnelkit")
    if "klarna-checkout-for-woocommerce" in plugin_set:
        builders.append("klarna_checkout")
    return {
        "norm_files": norm_files,
        "lower_paths": lower_paths,
        "plugin_set": plugin_set,
        "has_theme_json": has_theme_json,
        "block_templates": block_templates,
        "woo_overrides": woo_overrides,
        "classic_php": classic_php,
        "theme_architecture": theme_arch,
        "builders": builders,
    }


def canonicalize_render_engine(
    render_engine: str = "",
    *,
    checkout_mode: str = "",
    active_builders: Iterable[str] = (),
    source: str = "installed_theme",
) -> dict[str, Any]:
    """Normalize diverse render engine / checkout mode strings into canonical renderer categories."""
    low_eng = str(render_engine or "").strip().lower()
    low_mode = str(checkout_mode or "").strip().lower()
    src = str(source or "installed_theme").strip().lower()
    builders = [str(b or "").strip().lower() for b in (active_builders or ()) if str(b or "").strip()]

    builder_name = ""
    for prefix in ("funnelkit", "klarna", "elementor", "bricks", "divi", "beaver"):
        if any(prefix in tok for tok in (low_eng, low_mode, *builders)):
            builder_name = prefix
            break

    if low_eng == "unknown" or low_mode == "unknown" or (src == "none" and not low_eng and not low_mode):
        return {
            "renderer": "unknown",
            "render_engine": "unknown",
            "resolved": False,
            "builder_name": "",
        }
    if builder_name or low_mode == "builder" or low_eng == "builder":
        return {
            "renderer": "builder",
            "render_engine": str(render_engine or checkout_mode or builder_name or "builder"),
            "resolved": True,
            "builder_name": builder_name or "third_party_builder",
        }
    if low_eng in {"woo_block_template", "gutenberg_block_template", "block", "blocks", "block_checkout"} or low_mode in {
        "block",
        "blocks",
        "block_checkout",
        "gutenberg",
        "fse",
    }:
        return {
            "renderer": "block",
            "render_engine": str(render_engine or checkout_mode or "woo_block_template"),
            "resolved": True,
            "builder_name": "",
        }
    if low_eng in {
        "woo_classic_php_override",
        "woo_core_classic_or_hook",
        "woo_core_hook_extensible",
        "classic_php_template",
        "classic_php_override",
        "classic",
        "hybrid",
    } or low_mode in {"classic", "classic_checkout", "hybrid", "php"}:
        return {
            "renderer": "classic",
            "render_engine": str(render_engine or checkout_mode or "classic_php_template"),
            "resolved": True,
            "builder_name": "",
        }
    return {
        "renderer": "unknown",
        "render_engine": str(render_engine or checkout_mode or "unknown"),
        "resolved": False,
        "builder_name": "",
    }


def resolve_render_context(
    *,
    path: str | None = None,
    page_type: str | None = None,
    slug: str | None = None,
    post_type: str | None = None,
    taxonomy: str | None = None,
    theme_slug: str | None = None,
    theme_files: Mapping[str, str] | None = None,
    active_plugins: Iterable[str] | None = None,
    source: str = "installed_theme",
) -> dict[str, Any]:
    """Identify the exact render engine, template chain, and edit strategy for a URL/page."""
    context = _infer_context_from_inputs(
        path=path,
        page_type=page_type,
        slug=slug,
        post_type=post_type,
    )
    safe_slug = None
    if slug:
        cand_slug = re.sub(r"[^a-z0-9_-]+", "-", str(slug).strip().lower()).strip("-")
        if cand_slug:
            safe_slug = cand_slug[:80]
    hierarchy = template_candidates(
        context,
        slug=safe_slug,
        post_type=post_type,
        taxonomy=taxonomy,
        theme_slug=theme_slug,
    )
    arch = _detect_theme_architecture(theme_files, active_plugins)
    lower_paths = arch["lower_paths"]
    plugin_set = arch["plugin_set"]
    builders = arch["builders"]
    theme_arch = arch["theme_architecture"]

    all_cands = [
        *hierarchy.get("woo_candidates", ()),
        *hierarchy.get("block_candidates", ()),
        *hierarchy.get("candidates", ()),
    ]
    matched = [lower_paths[c.lower()] for c in all_cands if c.lower() in lower_paths]
    matched = list(dict.fromkeys(matched))

    warnings: list[str] = []
    clean_src = str(source or "installed_theme").strip().lower()
    unresolved_no_source = clean_src == "none" and not arch["norm_files"] and not plugin_set
    needs_theme_inspection = unresolved_no_source
    if unresolved_no_source:
        theme_arch = "unknown"
        render_engine = "unknown"
        warnings.append(
            "Kunde inte läsa aktiva tema- eller pluginfiler (source='none') — renderare är okänd."
        )
    elif context == "woo_order_confirmation":
        if "funnel-builder" in plugin_set or "funnel-builder-pro" in plugin_set:
            render_engine = "funnelkit_wffn_ty"
            if "woocommerce/checkout/thankyou.php" in lower_paths:
                warnings.append("FunnelKit kan åsidosätta temats woocommerce/checkout/thankyou.php.")
        elif "templates/order-confirmation.html" in lower_paths or theme_arch == "block_theme":
            render_engine = "woo_block_template"
        elif "woocommerce/checkout/thankyou.php" in lower_paths:
            render_engine = "woo_classic_php_override"
        else:
            render_engine = "woo_core_classic_or_hook"
    elif context == "woo_checkout" and "klarna-checkout-for-woocommerce" in plugin_set:
        render_engine = "klarna_checkout_and_woo"
    elif "elementor" in plugin_set and context in {"front_page", "page", "landing", "woo_product"}:
        render_engine = f"elementor_{theme_arch}"
    elif theme_arch == "block_theme":
        render_engine = "gutenberg_block_template"
    else:
        render_engine = "classic_php_template"

    canon = canonicalize_render_engine(
        render_engine,
        active_builders=builders,
        source=source,
    )
    dynamic_woo_contexts = {
        "woo_order_confirmation",
        "woo_checkout",
        "woo_cart",
        "woo_product",
        "woo_shop",
        "woo_category",
        "woo_tag",
        "woo_account",
    }
    do_not_use_page_draft = context in dynamic_woo_contexts
    if unresolved_no_source:
        strategy = (
            "Renderaren kunde inte avgöras eftersom tema- och pluginfiler saknades (source='none'). "
            "Kör wp_list_themes / wp_search_component / wp_inspect_page_builder innan du redigerar mallar."
        )
    elif context == "woo_order_confirmation":
        if render_engine == "woo_block_template":
            strategy = (
                "Använd wp_workspace_block_template på templates/order-confirmation.html samt "
                "wp_workspace_hook_extension(preset='thankyou_sections') för dynamiska sektioner och verifiera med wc_test_purchase_flow."
            )
        else:
            strategy = (
                "Kopiera eller patcha woocommerce/checkout/thankyou.php (med bevarad do_action('woocommerce_thankyou', $order->get_id())) "
                "eller använd wp_workspace_hook_extension(preset='thankyou_sections') i barntema/sajtplugin och verifiera med wc_test_purchase_flow."
            )
    elif context == "woo_product":
        strategy = (
            "Separera lager: produktdata/pris i wp_workspace_product_edit, design i tema/mall eller "
            "wp_workspace_hook_extension, och verifiera med wp_verify_deploy_coverage."
        )
    elif do_not_use_page_draft:
        strategy = "Använd barntema/Woo-mall eller hook-tillägg (ej statisk page_draft.json)."
    else:
        strategy = (
            "För fristående landnings-/kampanjsida går wp_workspace_page_draft utmärkt; för FSE-sidmall använd wp_workspace_block_template."
        )

    return {
        "context": context,
        "path": str(path or ""),
        "theme_slug": str(theme_slug or ""),
        "theme_architecture": theme_arch,
        "render_engine": render_engine,
        "renderer": canon["renderer"],
        "renderer_resolved": canon["resolved"],
        "builder_name": canon["builder_name"],
        "needs_theme_inspection": needs_theme_inspection,
        "active_builders": builders,
        "matched_theme_files": matched,
        "woo_core_fallback": not matched and context.startswith("woo_"),
        "do_not_use_page_draft": do_not_use_page_draft,
        "recommended_edit_strategy": strategy,
        "warnings": warnings,
        "hierarchy": hierarchy,
    }


def inspect_page_builder(
    *,
    theme_slug: str | None = None,
    theme_files: Mapping[str, str] | None = None,
    active_plugins: Iterable[str] | None = None,
    pages: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect Gutenberg/FSE block themes, custom PHP page templates, Elementor, and FunnelKit."""
    arch = _detect_theme_architecture(theme_files, active_plugins)
    norm_files = arch["norm_files"]
    theme_json_info: dict[str, Any] = {}
    if arch["has_theme_json"]:
        raw_tj = norm_files.get(arch["lower_paths"]["theme.json"], "")
        try:
            tj = json.loads(raw_tj)
            if isinstance(tj, dict):
                theme_json_info = {
                    "version": tj.get("version"),
                    "has_custom_templates": bool(tj.get("customTemplates")),
                    "has_template_parts": bool(tj.get("templateParts")),
                }
        except json.JSONDecodeError:
            theme_json_info = {"invalid_json": True}

    custom_php_templates: list[dict[str, str]] = []
    tpl_name_re = re.compile(r"(?im)^\s*(?:\*\s*)?Template\s+Name:\s*(.+)$")
    for rel, txt in norm_files.items():
        if not rel.lower().endswith(".php"):
            continue
        m = tpl_name_re.search(txt[:4096])
        if m:
            custom_php_templates.append({"file": rel, "template_name": m.group(1).strip()[:120]})

    elementor_pages = 0
    block_pages = 0
    for pg in pages or ():
        if not isinstance(pg, Mapping):
            continue
        content = str(pg.get("content") or pg.get("post_content") or "")
        if "<!-- wp:" in content:
            block_pages += 1
        meta_tpl = str(pg.get("template") or pg.get("page_template") or "").lower()
        if "elementor" in meta_tpl or "elementor-" in content.lower():
            elementor_pages += 1

    parts = sorted(p for p in norm_files if p.lower().startswith("parts/") and p.lower().endswith(".html"))
    return {
        "theme_slug": str(theme_slug or ""),
        "theme_mode": arch["theme_architecture"],
        "builders_detected": arch["builders"],
        "theme_json": theme_json_info,
        "block_templates": arch["block_templates"][:40],
        "template_parts": parts[:40],
        "woo_overrides": arch["woo_overrides"][:40],
        "custom_page_templates": custom_php_templates[:30],
        "page_counts": {"block_markup_pages": block_pages, "elementor_pages": elementor_pages},
        "safe_editing_paths": {
            "theme_root": str(theme_slug or "<active-child-theme>"),
            "block_templates_dir": "templates/",
            "hook_extensions_dir": "inc/",
            "woo_overrides_dir": "woocommerce/",
        },
        "unsafe_targets": ["parent_theme_direct", "woocommerce_plugin_core", "azom-ops-bridge"],
    }


def _scan_components_for_hooks(
    files_by_component: Mapping[str, Mapping[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Scan all component PHP files for executable hooks and tracking/emitter signatures."""
    hook_rows: list[dict[str, Any]] = []
    emitters: list[dict[str, Any]] = []
    emitter_re = re.compile(r"(gtag\s*\(|fbq\s*\(|dataLayer\.push|purchase_event|woocommerce_thankyou)", re.I)

    for comp_name, files in files_by_component.items():
        for rel, content in iter_source_files(files):
            lower = rel.lower()
            if lower.endswith(".php"):
                parsed = analyze_php_hooks(content)
                lines = content.splitlines()
                for call in parsed["all_calls"]:
                    row = {
                        "component": comp_name,
                        "path": rel,
                        "kind": call["kind"],
                        "hook": call["hook"] or call["hook_expr"],
                        "line": call["line"],
                        "arg_count": call["arg_count"],
                        "callback": call.get("callback", ""),
                        "priority": call.get("priority", ""),
                        "excerpt": line_at(lines, int(call["line"]))[:120],
                    }
                    hook_rows.append(row)
            if lower.endswith((".php", ".js", ".html")) and emitter_re.search(content):
                for m in emitter_re.finditer(content):
                    ln = content.count("\n", 0, m.start()) + 1
                    emitters.append(
                        {
                            "component": comp_name,
                            "path": rel,
                            "signal": m.group(1).strip(),
                            "line": ln,
                        }
                    )
                    if len(emitters) >= 40:
                        break
    return hook_rows, emitters


def inspect_checkout_flow(
    *,
    theme_files: Mapping[str, str] | None = None,
    plugin_files: Mapping[str, Mapping[str, str]] | None = None,
    active_plugins: Iterable[str] | None = None,
    woo_version: str | None = None,
) -> dict[str, Any]:
    """Map WooCommerce checkout & order-confirmation implementation, hooks, and tracking."""
    arch = _detect_theme_architecture(theme_files, active_plugins)
    lower_paths = arch["lower_paths"]
    plugin_set = arch["plugin_set"]

    components: dict[str, Mapping[str, str]] = {}
    if theme_files:
        components["theme"] = theme_files
    for p_slug, p_files in (plugin_files or {}).items():
        components[f"plugin:{p_slug}"] = p_files
    hook_rows, raw_emitters = _scan_components_for_hooks(components)

    thankyou_hooks = [r for r in hook_rows if "thankyou" in str(r["hook"]).lower()]
    checkout_hooks = [r for r in hook_rows if "checkout" in str(r["hook"]).lower()]
    ov_audit = audit_overrides(theme_files or {}, woo_version=woo_version)

    has_funnelkit = "funnel-builder" in plugin_set or "funnel-builder-pro" in plugin_set
    has_klarna = "klarna-checkout-for-woocommerce" in plugin_set
    has_block_conf = "templates/order-confirmation.html" in lower_paths or arch["theme_architecture"] == "block_theme"
    has_classic_ty = "woocommerce/checkout/thankyou.php" in lower_paths

    if has_funnelkit:
        checkout_mode = "funnelkit"
        order_conf_mode = "funnelkit_ty"
        target_tpl = "FunnelKit wffn_ty (+ hook extension)"
    elif has_klarna:
        checkout_mode = "klarna_checkout"
        order_conf_mode = "woo_block_template" if has_block_conf and not has_classic_ty else "classic_php_override"
        target_tpl = (
            "templates/order-confirmation.html" if order_conf_mode == "woo_block_template" else "woocommerce/checkout/thankyou.php"
        )
    elif has_block_conf and not has_classic_ty:
        checkout_mode = "blocks"
        order_conf_mode = "woo_block_template"
        target_tpl = "templates/order-confirmation.html"
    elif has_classic_ty:
        checkout_mode = "classic"
        order_conf_mode = "classic_php_override"
        target_tpl = "woocommerce/checkout/thankyou.php"
    else:
        checkout_mode = "hybrid" if arch["theme_architecture"] == "hybrid" else "classic"
        order_conf_mode = "woo_core_hook_extensible"
        target_tpl = "inc/azom-thankyou-sections.php"

    tracking_plugins = [
        {"slug": slug, "label": _TRACKING_PLUGIN_SLUGS[slug]}
        for slug in sorted(plugin_set)
        if slug in _TRACKING_PLUGIN_SLUGS
    ]
    consent_plugins = [
        slug for slug in sorted(plugin_set) if any(h in slug for h in _CONSENT_PLUGIN_HINTS)
    ]

    risk_warnings: list[str] = []
    if ov_audit.get("missing_thankyou_hooks"):
        risk_warnings.append("checkout/thankyou.php saknar do_action('woocommerce_thankyou', $order->get_id()).")
    if has_funnelkit and has_classic_ty:
        risk_warnings.append("Både FunnelKit och tema-override checkout/thankyou.php finns — risk för dubbel spårning eller överskridning.")
    if len(tracking_plugins) > 1:
        risk_warnings.append("Flera spårningsplugins aktiva samtidigt — säkerställ transaction_id/event_id-deduplicering.")
    if any(r["kind"] == "remove_action" and "thankyou" in str(r["hook"]).lower() for r in hook_rows):
        risk_warnings.append("remove_action på thankyou-hook upptäckt — kontrollera att konverteringsspårning inte blockeras.")

    return {
        "checkout_mode": checkout_mode,
        "order_confirmation_mode": order_conf_mode,
        "target_template_path": target_tpl,
        "override_audit": ov_audit,
        "thankyou_hooks": thankyou_hooks[:40],
        "checkout_hooks": checkout_hooks[:40],
        "tracking_plugins": tracking_plugins,
        "consent_plugins": consent_plugins,
        "tracking_emitters": raw_emitters[:25],
        "risk_warnings": risk_warnings,
        "do_not_use_page_draft": True,
        "recommended_workflow": (
            "Använd wp_workspace_block_template" if order_conf_mode == "woo_block_template" else "Använd wp_workspace_copy_woo_template / wp_workspace_hook_extension"
        )
        + " -> wp_workspace_static_checks -> wc_test_purchase_flow -> wp_verify_deploy_coverage -> staging-pipeline.",
    }


def inspect_product_layout(
    *,
    theme_files: Mapping[str, str] | None = None,
    plugin_files: Mapping[str, Mapping[str, str]] | None = None,
    active_plugins: Iterable[str] | None = None,
    product: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inventory single-product templates, active hooks, and the 3-layer separation model."""
    arch = _detect_theme_architecture(theme_files, active_plugins)
    lower_paths = arch["lower_paths"]
    prod_templates = sorted(
        p
        for p in arch["norm_files"]
        if any(tok in p.lower() for tok in ("single-product", "content-product", "content-single-product"))
    )
    components: dict[str, Mapping[str, str]] = {}
    if theme_files:
        components["theme"] = theme_files
    for p_slug, p_files in (plugin_files or {}).items():
        components[f"plugin:{p_slug}"] = p_files
    hook_rows, _emitters = _scan_components_for_hooks(components)
    prod_hooks = [
        r
        for r in hook_rows
        if any(
            tok in str(r["hook"]).lower()
            for tok in ("product", "sale_flash", "price", "add_to_cart", "before_single", "after_single")
        )
    ]

    render_kind = (
        "woo_block_template"
        if "templates/single-product.html" in lower_paths or arch["theme_architecture"] == "block_theme"
        else ("classic_woo_override" if prod_templates else "woo_core_hooks")
    )

    product_summary = None
    if isinstance(product, Mapping) and product:
        product_summary = {
            "id": product.get("id"),
            "name": str(product.get("name") or "")[:120],
            "slug": str(product.get("slug") or "")[:80],
            "regular_price": str(product.get("regular_price") or ""),
            "sale_price": str(product.get("sale_price") or ""),
            "type": str(product.get("type") or "simple"),
            "stock_status": str(product.get("stock_status") or ""),
        }

    return {
        "render_kind": render_kind,
        "theme_architecture": arch["theme_architecture"],
        "product_templates": prod_templates[:30],
        "product_hooks": prod_hooks[:40],
        "product": product_summary,
        "three_layer_architecture": {
            "data_layer": {
                "scope": "Produktnamn, beskrivning, lager, kommersiella priser (regular_price / sale_price)",
                "tools": ["wp_workspace_product_edit"],
                "channel": "woo_rest_product_update",
            },
            "design_layer": {
                "scope": "Layout, köpknappstext, badges, visuell prisformatering, CSS, FSE block-mallar",
                "tools": [
                    "wp_workspace_block_template",
                    "wp_workspace_hook_extension",
                    "wp_workspace_patch_file",
                    "wp_workspace_copy_woo_template",
                ],
                "channel": "bridge_apply_files",
            },
            "logic_layer": {
                "scope": "Kompatibilitetsrutor, villkorliga merförsäljningar, variations-/lagerregler",
                "tools": ["wp_workspace_hook_extension", "wp_workspace_scaffold"],
                "channel": "bridge_apply_files",
            },
        },
        "verify_tool": "wp_verify_deploy_coverage",
    }


def inspect_active_hooks(
    files_by_component: Mapping[str, Mapping[str, str]],
    *,
    hook_filter: str = "",
) -> dict[str, Any]:
    """Inspect real executable WordPress/WooCommerce hooks and detect tracking or strip conflicts."""
    clean_filter = str(hook_filter or "").strip().lower()
    hook_rows, emitters = _scan_components_for_hooks(files_by_component)
    if clean_filter:
        filtered = [r for r in hook_rows if clean_filter in str(r["hook"]).lower()]
    else:
        filtered = hook_rows

    thankyou_hooks = [r for r in filtered if "thankyou" in str(r["hook"]).lower()]
    product_hooks = [r for r in filtered if "product" in str(r["hook"]).lower() or "sale_flash" in str(r["hook"]).lower()]
    checkout_hooks = [r for r in filtered if "checkout" in str(r["hook"]).lower()]
    removed_hooks = [r for r in filtered if str(r["kind"]).startswith("remove_")]

    warnings: list[str] = []
    if any(str(r["hook"]).lower() == "woocommerce_thankyou" and r["kind"] == "remove_action" for r in hook_rows):
        warnings.append("remove_action('woocommerce_thankyou', ...) hittades.")
    purchase_emitters = [e for e in emitters if any(tok in e["signal"].lower() for tok in ("gtag", "fbq", "datalayer", "purchase"))]
    if len(purchase_emitters) > 1:
        warnings.append(f"Flera spårningsanrop hittades ({len(purchase_emitters)}) — verifiera deduplicering.")

    return {
        "total_hooks": len(filtered),
        "hook_filter": clean_filter,
        "hooks": filtered[:100],
        "thankyou_hooks": thankyou_hooks[:40],
        "product_hooks": product_hooks[:40],
        "checkout_hooks": checkout_hooks[:40],
        "removed_hooks": removed_hooks[:20],
        "tracking_emitters": emitters[:30],
        "warnings": warnings,
    }


def validate_block_template(template_name: str, content: str) -> dict[str, Any]:
    """Validate WordPress/WooCommerce FSE block-template HTML for safety, balance, and PII."""
    clean_name = str(template_name or "").strip().replace("\\", "/").lstrip("./")
    findings: list[str] = []
    if not clean_name or _TEMPLATE_NAME_RE.fullmatch(clean_name) is None or ".." in clean_name:
        findings.append("invalid_template_name")
    if not isinstance(content, str) or not content.strip() or "\x00" in content:
        findings.append("empty_or_invalid_content")
        return {"ok": False, "findings": findings, "warnings": [], "pii_kinds": []}
    if re.search(r"<\?(?:php|=)?", content, re.I) or UNSAFE_PRODUCT_HTML_RE.search(content):
        findings.append("unsafe_block_template_markup")
    pii_kinds = detect_pii_kinds(content)
    if pii_kinds:
        findings.extend(f"pii_detected:{k}" for k in pii_kinds)

    comment_re = re.compile(r"<!--\s*(/?)wp:([a-z0-9_/-]+)\b([\s\S]*?)-->")
    block_opens = 0
    self_closing = 0
    block_closes = 0
    stack: list[str] = []
    unbalanced = False
    parsed_block_names: set[str] = set()
    for m in comment_re.finditer(content):
        parsed_block_names.add(m.group(2))
        is_close, bname, body = m.group(1) == "/", m.group(2), m.group(3)
        if "<!--" in body:
            unbalanced = True
            continue
        if is_close:
            block_closes += 1
            if stack and stack[-1] == bname:
                stack.pop()
            else:
                unbalanced = True
        elif body.rstrip().endswith("/"):
            self_closing += 1
        else:
            block_opens += 1
            stack.append(bname)
    if unbalanced or stack or block_opens != block_closes:
        findings.append("unbalanced_block_comments")

    warnings: list[str] = []
    if not block_opens and not self_closing:
        findings.append("missing_gutenberg_block_markup")

    if "order-confirmation" in clean_name.lower():
        required_blocks = (
            "woocommerce/order-confirmation-status",
            "woocommerce/order-confirmation-summary",
            "woocommerce/order-confirmation-totals",
        )
        # Only real Gutenberg block comments count — a plain HTML comment that
        # merely mentions a block name must not satisfy the requirement.
        missing_wc = [b for b in required_blocks if b not in parsed_block_names]
        if missing_wc:
            warnings.append(f"Rekommenderade Woo-block saknas: {', '.join(missing_wc)}")

    return {
        "ok": len(findings) == 0,
        "findings": findings,
        "warnings": warnings,
        "pii_kinds": pii_kinds,
        "block_count": block_opens + self_closing,
    }


def build_block_template_starter(
    template_name: str,
    *,
    title: str = "",
    include_sections: bool = True,
) -> str:
    """Build a safe WooCommerce FSE block-template starter HTML string."""
    low = str(template_name or "").lower()
    if "order-confirmation" in low:
        heading = html_lib.escape(title.strip() or "Tak for din bestilling — Orderbekreftelse", quote=True)
        sections_block = ""
        if include_sections:
            sections_block = (
                '<!-- wp:group {"className":"azom-ty-enhanced-sections","layout":{"type":"constrained"}} -->\n'
                '<div class="wp-block-group azom-ty-enhanced-sections">\n'
                '<!-- wp:shortcode -->[azom_order_confirmation_sections]<!-- /wp:shortcode -->\n'
                "</div>\n"
                "<!-- /wp:group -->\n"
            )
        return (
            "<!-- wp:template-part {\"slug\":\"header\",\"tagName\":\"header\"} /-->\n"
            '<!-- wp:group {"tagName":"main","className":"azom-order-confirmation-main","layout":{"type":"constrained"}} -->\n'
            '<main class="wp-block-group azom-order-confirmation-main">\n'
            f"<!-- wp:heading {{\"level\":1}} --><h1>{heading}</h1><!-- /wp:heading -->\n"
            "<!-- wp:woocommerce/order-confirmation-status {\"fontSize\":\"large\"} /-->\n"
            "<!-- wp:woocommerce/order-confirmation-summary /-->\n"
            "<!-- wp:woocommerce/order-confirmation-totals-wrapper -->\n"
            '<div class="wp-block-woocommerce-order-confirmation-totals-wrapper">'
            "<!-- wp:woocommerce/order-confirmation-totals /--></div>\n"
            "<!-- /wp:woocommerce/order-confirmation-totals-wrapper -->\n"
            "<!-- wp:woocommerce/order-confirmation-shipping-wrapper -->\n"
            '<div class="wp-block-woocommerce-order-confirmation-shipping-wrapper">'
            "<!-- wp:woocommerce/order-confirmation-shipping-address /--></div>\n"
            "<!-- /wp:woocommerce/order-confirmation-shipping-wrapper -->\n"
            f"{sections_block}"
            "</main>\n"
            "<!-- /wp:group -->\n"
            '<!-- wp:template-part {"slug":"footer","tagName":"footer"} /-->\n'
        )
    if "single-product" in low:
        return (
            '<!-- wp:template-part {"slug":"header","tagName":"header"} /-->\n'
            '<!-- wp:group {"tagName":"main","className":"azom-single-product-main","layout":{"type":"constrained"}} -->\n'
            '<main class="wp-block-group azom-single-product-main">\n'
            "<!-- wp:woocommerce/breadcrumbs /-->\n"
            "<!-- wp:woocommerce/legacy-template {\"template\":\"single-product\"} /-->\n"
            "</main>\n"
            "<!-- /wp:group -->\n"
            '<!-- wp:template-part {"slug":"footer","tagName":"footer"} /-->\n'
        )
    heading = html_lib.escape(title.strip() or "Azom Mall", quote=True)
    return (
        '<!-- wp:template-part {"slug":"header","tagName":"header"} /-->\n'
        '<!-- wp:group {"tagName":"main","layout":{"type":"constrained"}} -->\n'
        '<main class="wp-block-group">\n'
        f"<!-- wp:heading {{\"level\":1}} --><h1>{heading}</h1><!-- /wp:heading -->\n"
        "<!-- wp:post-content /-->\n"
        "</main>\n"
        "<!-- /wp:group -->\n"
        '<!-- wp:template-part {"slug":"footer","tagName":"footer"} /-->\n'
    )


def _esc_php_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _validate_scope_and_targets(
    preset: str,
    scope: str,
    cfg: Mapping[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    clean_scope = str(scope or cfg.get("scope") or "").strip().lower()
    if preset not in PRODUCT_SCOPED_PRESETS:
        return "order_confirmation", {}, None
    if not clean_scope:
        return "", {}, {
            "ok": False,
            "error_class": "ScopeRequired",
            "allowed_scopes": list(COMPONENT_SCOPES),
            "hint": (
                "Produktkomponenter kräver explicit scope "
                "(single_product, product_variation, selected_products, product_category eller global)."
            ),
        }
    if clean_scope not in COMPONENT_SCOPES:
        return "", {}, {
            "ok": False,
            "error_class": "InvalidToolArguments",
            "allowed_scopes": list(COMPONENT_SCOPES),
            "hint": f"Ogiltig scope '{clean_scope}'. Tillåtna: {', '.join(COMPONENT_SCOPES)}.",
        }
    pid = _safe_pos_int(cfg.get("product_id"))
    vid = _safe_pos_int(cfg.get("variation_id"))
    raw_pids = cfg.get("product_ids") or ()
    pids = sorted({int(x) for x in raw_pids if _safe_pos_int(x) > 0}) if isinstance(raw_pids, (list, tuple)) else []
    raw_cats = cfg.get("category_slugs") or ()
    cats = (
        sorted(
            {
                re.sub(r"[^a-z0-9_-]+", "-", str(c).strip().lower()).strip("-")
                for c in raw_cats
                if str(c).strip()
            }
        )
        if isinstance(raw_cats, (list, tuple))
        else []
    )
    cats = [c for c in cats if c]

    if clean_scope == "single_product" and pid <= 0:
        return "", {}, {
            "ok": False,
            "error_class": "InvalidToolArguments",
            "hint": "scope='single_product' kräver config.product_id (> 0).",
        }
    if clean_scope == "product_variation" and (pid <= 0 or vid <= 0):
        return "", {}, {
            "ok": False,
            "error_class": "InvalidToolArguments",
            "hint": "scope='product_variation' kräver både config.product_id och config.variation_id (> 0).",
        }
    if clean_scope == "selected_products" and not pids:
        return "", {}, {
            "ok": False,
            "error_class": "InvalidToolArguments",
            "hint": "scope='selected_products' kräver icke-tom config.product_ids.",
        }
    if clean_scope == "product_category" and not cats:
        return "", {}, {
            "ok": False,
            "error_class": "InvalidToolArguments",
            "hint": "scope='product_category' kräver icke-tom config.category_slugs.",
        }
    return clean_scope, {
        "product_id": pid,
        "variation_id": vid,
        "product_ids": pids,
        "category_slugs": cats,
    }, None


def _build_php_scope_guard_fn(fn_prefix: str, scope: str, targets: Mapping[str, Any]) -> str:
    guard_name = f"{fn_prefix}_matches_scope"
    if scope == "global":
        return (
            f"function {guard_name}( $product = null ) {{\n"
            "    return true;\n"
            "}\n"
        )
    if scope == "single_product":
        pid = int(targets.get("product_id") or 0)
        return (
            f"function {guard_name}( $product = null ) {{\n"
            "    if ( ! $product ) {\n"
            "        global $product;\n"
            "    }\n"
            f"    if ( is_object( $product ) && method_exists( $product, 'get_id' ) ) {{\n"
            f"        return (int) $product->get_id() === {pid};\n"
            "    }\n"
            "    return false;\n"
            "}\n"
        )
    if scope == "product_variation":
        pid = int(targets.get("product_id") or 0)
        vid = int(targets.get("variation_id") or 0)
        return (
            f"function {guard_name}( $product = null ) {{\n"
            "    if ( ! $product ) {\n"
            "        global $product;\n"
            "    }\n"
            "    if ( is_object( $product ) && method_exists( $product, 'get_id' ) ) {\n"
            f"        $product_id = (int) $product->get_id();\n"
            f"        $variation_id = method_exists( $product, 'get_parent_id' ) ? (int) $product->get_parent_id() : 0;\n"
            f"        if ( $product_id === {pid} ) {{ return true; }}\n"
            f"        if ( $product_id === {vid} && $variation_id === {pid} ) {{ return true; }}\n"
            "    }\n"
            "    return false;\n"
            "}\n"
        )
    if scope == "selected_products":
        pids_lit = ", ".join(str(int(p)) for p in (targets.get("product_ids") or ()))
        return (
            f"function {guard_name}( $product = null ) {{\n"
            "    if ( ! $product ) {\n"
            "        global $product;\n"
            "    }\n"
            f"    $target_pids = array( {pids_lit} );\n"
            "    if ( is_object( $product ) && method_exists( $product, 'get_id' ) ) {\n"
            "        return in_array( (int) $product->get_id(), $target_pids, true );\n"
            "    }\n"
            "    return false;\n"
            "}\n"
        )
    # product_category
    cats_lit = ", ".join(f"'{_esc_php_str(c)}'" for c in (targets.get("category_slugs") or ()))
    return (
        f"function {guard_name}( $product = null ) {{\n"
        "    if ( ! $product ) {\n"
        "        global $product;\n"
        "    }\n"
        f"    $target_cats = array( {cats_lit} );\n"
        "    if ( is_object( $product ) && method_exists( $product, 'get_id' ) ) {\n"
        "        return function_exists( 'has_term' ) && has_term( $target_cats, 'product_cat', $product->get_id() );\n"
        "    }\n"
        "    return false;\n"
        "}\n"
    )


def build_hook_extension_php(
    preset: str,
    *,
    module_slug: str = "",
    hook_priority: int = 20,
    config: Mapping[str, Any] | None = None,
    custom_php: str = "",
    scope: str = "",
) -> dict[str, Any]:
    """Generate or validate an ABSPATH-guarded, HPOS-compatible, scope-enforced PHP hook module."""
    clean_preset = str(preset or "").strip().lower()
    if clean_preset not in HOOK_EXTENSION_PRESETS:
        return {"ok": False, "error_class": "InvalidToolArguments", "hint": f"Okänd preset: {preset!r}."}
    cfg = dict(config or {})
    if contains_real_pii(cfg) or contains_real_pii(custom_php):
        return {
            "ok": False,
            "error_class": "RealPiiRefused",
            "hint": "Hook-tillägg får aldrig innehålla riktig kund-PII.",
        }

    eff_scope, scope_targets, scope_err = _validate_scope_and_targets(clean_preset, scope, cfg)
    if scope_err is not None:
        return scope_err

    prio = max(1, min(int(hook_priority or 20), 999))
    safe_mod = re.sub(r"[^a-z0-9_-]+", "-", str(module_slug or clean_preset).lower()).strip("-") or "custom"
    fn_prefix = "azom_" + re.sub(r"[^a-z0-9_]", "_", safe_mod)
    scope_header = f"// @azom-scope: {eff_scope}\n"

    if clean_preset == "custom":
        if not isinstance(custom_php, str) or not custom_php.strip():
            return {
                "ok": False,
                "error_class": "InvalidToolArguments",
                "hint": "custom_php krävs när preset='custom'.",
            }
        php_code = custom_php
    elif clean_preset == "thankyou_sections":
        delivery_text = _esc_php_str(str(cfg.get("delivery_text") or "Estimert levering: 2–4 virkedager."))
        backorder_text = _esc_php_str(str(cfg.get("backorder_delivery_text") or "Bestillingsvare: estimert levering 5–8 virkedager."))
        support_url = _esc_php_str(str(cfg.get("support_url") or "/kontakt/"))
        support_label = _esc_php_str(str(cfg.get("support_label") or "Kontakt support"))
        guide_url = _esc_php_str(str(cfg.get("guide_url") or "/monteringsguide/"))
        preserve_tracking = bool(cfg.get("preserve_existing_tracking", True))
        raw_guides_map = cfg.get("guides_map")
        guides_entries = dict(raw_guides_map) if isinstance(raw_guides_map, Mapping) else {
            "volvo": {"label": "Volvo CarPlay monteringsguide", "url": "/monteringsguide/volvo/", "kind": "guide"},
            "bmw": {"label": "BMW installasjonsvideo", "url": "/monteringsguide/bmw-video/", "kind": "video"},
            "backkamera": {"label": "Ryggekamera kabelguide", "url": "/monteringsguide/ryggekamera/", "kind": "guide"},
            "carplay": {"label": "CarPlay monteringsguide", "url": guide_url, "kind": "guide"},
        }
        guides_php_pairs = ", ".join(
            f"'{_esc_php_str(str(k).lower())}' => array( 'label' => '{_esc_php_str(str((v or {}).get('label') or k))}', "
            f"'url' => '{_esc_php_str(str((v or {}).get('url') or guide_url))}', "
            f"'kind' => '{_esc_php_str(str((v or {}).get('kind') or 'guide'))}' )"
            for k, v in guides_entries.items()
        )
        raw_acc_map = cfg.get("accessory_map")
        acc_list = list(raw_acc_map) if isinstance(raw_acc_map, (list, tuple)) else []
        acc_ids_lit = ", ".join(str(int(x)) for x in acc_list if _safe_pos_int(x) > 0)
        php_code = (
            "<?php\n"
            "defined( 'ABSPATH' ) || exit;\n"
            f"{scope_header}\n"
            "if ( ! function_exists( 'azom_ty_resolve_item_guides' ) ) {\n"
            "    function azom_ty_resolve_item_guides( $item ) {\n"
            "        $prod = method_exists( $item, 'get_product' ) ? $item->get_product() : null;\n"
            f"        $map = array( {guides_php_pairs} );\n"
            "        $found = array();\n"
            "        if ( $prod ) {\n"
            "            $meta_guide = method_exists( $prod, 'get_meta' ) ? (string) $prod->get_meta( '_azom_install_guide_url', true ) : '';\n"
            "            $meta_video = method_exists( $prod, 'get_meta' ) ? (string) $prod->get_meta( '_azom_install_video_url', true ) : '';\n"
            "            if ( $meta_video !== '' ) { $found[] = array( 'label' => 'Installasjonsvideo', 'url' => $meta_video, 'kind' => 'video' ); }\n"
            "            if ( $meta_guide !== '' ) { $found[] = array( 'label' => 'Monteringsguide', 'url' => $meta_guide, 'kind' => 'guide' ); }\n"
            "            $haystack = strtolower( $item->get_name() . ' ' . ( method_exists( $prod, 'get_sku' ) ? (string) $prod->get_sku() : '' ) . ' ' . implode( ' ', method_exists( $prod, 'get_category_slugs' ) ? $prod->get_category_slugs() : array() ) );\n"
            "            foreach ( $map as $kw => $g_row ) {\n"
            "                if ( str_contains( $haystack, $kw ) ) {\n"
            "                    $found[] = $g_row;\n"
            "                }\n"
            "            }\n"
            "        }\n"
            "        return $found;\n"
            "    }\n"
            "}\n"
            "if ( ! function_exists( 'azom_ty_render_dynamic_sections' ) ) {\n"
            "    function azom_ty_render_dynamic_sections( $order_id ) {\n"
            "        if ( ! function_exists( 'wc_get_order' ) ) {\n"
            "            return '';\n"
            "        }\n"
            "        $order = wc_get_order( absint( $order_id ) );\n"
            "        if ( ! $order ) {\n"
            "            return '';\n"
            "        }\n"
            "        $provided_key = isset( $_GET['key'] ) ? sanitize_text_field( wp_unslash( $_GET['key'] ) ) : '';\n"
            "        if ( method_exists( $order, 'key_is_valid' ) && ! $order->key_is_valid( $provided_key ) ) {\n"
            "            return '<section class=\"azom-ty-notice\"><p>' . esc_html__( 'Logg inn eller bruk gyldig ordrelenke for ordredetaljer.', 'azom' ) . '</p></section>';\n"
            "        }\n"
            "        $status = (string) $order->get_status();\n"
            "        $is_paid = method_exists( $order, 'is_paid' ) ? (bool) $order->is_paid() : in_array( $status, array( 'processing', 'completed' ), true );\n"
            "        $is_pending = in_array( $status, array( 'pending', 'on-hold' ), true );\n"
            "        $is_failed = in_array( $status, array( 'failed', 'cancelled', 'refunded' ), true );\n"
            "        if ( $is_failed ) {\n"
            "            return '<section class=\"azom-ty-failed\" data-order-state=\"failed\"><p>' . esc_html__( 'Betalingen ble ikke fullført. Prøv igjen eller kontakt support.', 'azom' ) . '</p>'\n"
            f"                . '<a class=\"button azom-ty-support-btn\" href=\"' . esc_url( '{support_url}' ) . '\">' . esc_html( '{support_label}' ) . '</a></section>';\n"
            "        }\n"
            "        $purchased_ids = array();\n"
            "        $acc_candidate_ids = array( " + acc_ids_lit + " );\n"
            "        $has_backorder = false;\n"
            "        $guide_rows = array();\n"
            "        $items_html = '';\n"
            "        foreach ( $order->get_items() as $item ) {\n"
            "            $pid = method_exists( $item, 'get_product_id' ) ? (int) $item->get_product_id() : 0;\n"
            "            if ( $pid > 0 ) { $purchased_ids[] = $pid; }\n"
            "            $prod = method_exists( $item, 'get_product' ) ? $item->get_product() : null;\n"
            "            if ( $prod && method_exists( $prod, 'is_on_backorder' ) && $prod->is_on_backorder() ) { $has_backorder = true; }\n"
            "            if ( $prod && method_exists( $prod, 'get_cross_sell_ids' ) ) {\n"
            "                $acc_candidate_ids = array_merge( $acc_candidate_ids, $prod->get_cross_sell_ids() );\n"
            "            }\n"
            "            if ( $prod && method_exists( $prod, 'get_upsell_ids' ) ) {\n"
            "                $acc_candidate_ids = array_merge( $acc_candidate_ids, $prod->get_upsell_ids() );\n"
            "            }\n"
            "            foreach ( azom_ty_resolve_item_guides( $item ) as $g ) { $guide_rows[] = $g; }\n"
            "            $items_html .= '<li>' . esc_html( $item->get_name() ) . ' &times; ' . absint( $item->get_quantity() ) . '</li>';\n"
            "        }\n"
            "        $shipping_method = method_exists( $order, 'get_shipping_method' ) ? (string) $order->get_shipping_method() : '';\n"
            f"        $delivery_msg = $has_backorder ? '{backorder_text}' : '{delivery_text}';\n"
            "        $delivery_note = $shipping_method !== '' ? $shipping_method . ' — ' . $delivery_msg : $delivery_msg;\n"
            "        $guides_html = '';\n"
            "        if ( ! empty( $guide_rows ) ) {\n"
            "            foreach ( $guide_rows as $g ) {\n"
            "                $guides_html .= '<li><a href=\"' . esc_url( $g['url'] ) . '\">' . esc_html( $g['label'] ) . '</a></li>';\n"
            "            }\n"
            "        } else {\n"
            f"            $guides_html .= '<li><a href=\"' . esc_url( '{support_url}' ) . '\">' . esc_html__( 'Trenger du veiledning? Kontakt support', 'azom' ) . '</a></li>';\n"
            "        }\n"
            "        $acc_html = '';\n"
            "        $shown_acc = array();\n"
            "        foreach ( array_unique( array_map( 'intval', $acc_candidate_ids ) ) as $cid ) {\n"
            "            if ( $cid <= 0 || in_array( $cid, $purchased_ids, true ) || in_array( $cid, $shown_acc, true ) ) { continue; }\n"
            "            $cand = function_exists( 'wc_get_product' ) ? wc_get_product( $cid ) : false;\n"
            "            if ( ! $cand || ! $cand->is_purchasable() || ! $cand->is_in_stock() ) { continue; }\n"
            "            $shown_acc[] = $cid;\n"
            "            $acc_html .= '<li><a href=\"' . esc_url( $cand->get_permalink() ) . '\">' . esc_html( $cand->get_name() ) . '</a> — ' . wp_kses_post( $cand->get_price_html() ) . ' <a class=\"button\" href=\"' . esc_url( $cand->add_to_cart_url() ) . '\">' . esc_html__( 'Legg til', 'azom' ) . '</a></li>';\n"
            "        }\n"
            "        if ( $acc_html === '' ) {\n"
            "            $acc_html = '<li>' . esc_html__( 'Ingen ekstra tilbehør tilgjengelig for denne ordren.', 'azom' ) . '</li>';\n"
            "        }\n"
            "        $pending_banner = $is_pending ? '<p class=\"azom-ty-pending\">' . esc_html__( 'Betaling avventer bekreftelse.', 'azom' ) . '</p>' : '';\n"
            f"        $tracking_attr = ( $is_paid && {'true' if preserve_tracking else 'false'} ) ? ' data-conversion-state=\"paid\"' : ' data-conversion-state=\"suppressed\"';\n"
            "        $html  = '<div class=\"azom-ty-dashboard\" data-order-status=\"' . esc_attr( $status ) . '\"' . $tracking_attr . '>';\n"
            "        $html .= $pending_banner;\n"
            "        $html .= '<section class=\"azom-ty-section azom-ty-items\"><h3>' . esc_html__( 'Dine kjøpte produkter', 'azom' ) . '</h3><ul>' . $items_html . '</ul></section>';\n"
            "        $html .= '<section class=\"azom-ty-section azom-ty-delivery\"><h3>' . esc_html__( 'Estimert levering', 'azom' ) . '</h3><p>' . esc_html( $delivery_note ) . '</p></section>';\n"
            "        $html .= '<section class=\"azom-ty-section azom-ty-guides\"><h3>' . esc_html__( 'Monteringsguider', 'azom' ) . '</h3><ul>' . $guides_html . '</ul></section>';\n"
            "        $html .= '<section class=\"azom-ty-section azom-ty-accessories\"><h3>' . esc_html__( 'Kompatibelt tilbehør', 'azom' ) . '</h3><ul>' . $acc_html . '</ul></section>';\n"
            f"        $html .= '<section class=\"azom-ty-section azom-ty-support\"><a class=\"button azom-ty-support-btn\" href=\"' . esc_url( '{support_url}' ) . '\">' . esc_html( '{support_label}' ) . '</a></section>';\n"
            "        $html .= '</div>';\n"
            "        return $html;\n"
            "    }\n"
            f"    add_action( 'woocommerce_thankyou', function ( $order_id ) {{ echo wp_kses_post( azom_ty_render_dynamic_sections( $order_id ) ); }}, {prio} );\n"
            "    add_shortcode( 'azom_order_confirmation_sections', function () {\n"
            "        $oid = get_query_var( 'order-received' );\n"
            "        return $oid ? wp_kses_post( azom_ty_render_dynamic_sections( absint( $oid ) ) ) : '';\n"
            "    } );\n"
            "}\n"
        )
    else:
        guard_fn_def = _build_php_scope_guard_fn(fn_prefix, eff_scope, scope_targets)
        guard_call = f"{fn_prefix}_matches_scope"
        if clean_preset == "product_button_text":
            btn_text = _esc_php_str(str(cfg.get("button_text") or "Kjøp nå"))
            php_code = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                f"{scope_header}"
                f"{guard_fn_def}"
                "if ( class_exists( 'WooCommerce' ) ) {\n"
                f"    add_filter( 'woocommerce_product_single_add_to_cart_text', function ( $text, $product = null ) {{ if ( {guard_call}( $product ) ) {{ return '{btn_text}'; }} return $text; }}, {prio}, 2 );\n"
                f"    add_filter( 'woocommerce_product_add_to_cart_text', function ( $text, $product = null ) {{ if ( {guard_call}( $product ) ) {{ return '{btn_text}'; }} return $text; }}, {prio}, 2 );\n"
                "}\n"
            )
        elif clean_preset == "product_badge":
            badge_text = _esc_php_str(str(cfg.get("badge_text") or "Nyhet"))
            php_code = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                f"{scope_header}"
                f"{guard_fn_def}"
                "if ( class_exists( 'WooCommerce' ) ) {\n"
                f"    add_action( 'woocommerce_before_single_product_summary', function ( $product = null ) {{ if ( {guard_call}( $product ) ) {{ echo '<span class=\"onsale azom-product-badge\">' . esc_html( '{badge_text}' ) . '</span>'; }} }}, {prio}, 1 );\n"
                "}\n"
            )
        elif clean_preset == "product_display_price":
            disp_fmt = _esc_php_str(str(cfg.get("display_note") or cfg.get("display_price_text") or "Inkl. mva"))
            php_code = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                f"{scope_header}"
                f"{guard_fn_def}"
                "if ( class_exists( 'WooCommerce' ) ) {\n"
                f"    add_filter( 'woocommerce_get_price_html', function ( $price_html, $product = null ) {{ if ( {guard_call}( $product ) ) {{ return $price_html . ' <small class=\"azom-price-note\">' . esc_html( '{disp_fmt}' ) . '</small>'; }} return $price_html; }}, {prio}, 2 );\n"
                "}\n"
            )
        elif clean_preset == "product_compatibility_box":
            box_title = _esc_php_str(str(cfg.get("title") or "Modellkompatibilitet"))
            box_body = _esc_php_str(str(cfg.get("body") or "Passer utvalgte bilmodeller med original skjerm."))
            php_code = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                f"{scope_header}"
                f"{guard_fn_def}"
                "if ( class_exists( 'WooCommerce' ) ) {\n"
                f"    add_action( 'woocommerce_single_product_summary', function ( $product = null ) {{ if ( {guard_call}( $product ) ) {{ echo '<div class=\"azom-compat-box\"><strong>' . esc_html( '{box_title}' ) . '</strong><p>' . esc_html( '{box_body}' ) . '</p></div>'; }} }}, {prio}, 1 );\n"
                "}\n"
            )
        else:  # conditional_upsells
            heading = _esc_php_str(str(cfg.get("title") or "Anbefalt tilbehør"))
            raw_up_ids = cfg.get("upsell_product_ids") or ()
            up_ids_lit = ", ".join(str(int(x)) for x in raw_up_ids if _safe_pos_int(x) > 0) if isinstance(raw_up_ids, (list, tuple)) else ""
            max_items = max(1, min(8, int(cfg.get("max_items") or 3)))
            market = _esc_php_str(str(cfg.get("market") or "").strip().upper())
            php_code = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                f"{scope_header}"
                f"{guard_fn_def}"
                "if ( class_exists( 'WooCommerce' ) ) {\n"
                f"    add_action( 'woocommerce_after_single_product_summary', function ( $product = null ) {{\n"
                "        if ( ! $product ) { global $product; }\n"
                f"        if ( ! {guard_call}( $product ) ) {{ return; }}\n"
                f"        $req_market = '{market}';\n"
                "        if ( $req_market !== '' && function_exists( 'get_option' ) ) {\n"
                "            $store_country = strtoupper( (string) get_option( 'woocommerce_default_country', '' ) );\n"
                "            if ( $store_country !== '' && ! str_starts_with( $store_country, $req_market ) ) { return; }\n"
                "        }\n"
                "        $cart_ids = array();\n"
                "        if ( function_exists( 'WC' ) && WC()->cart ) {\n"
                "            foreach ( WC()->cart->get_cart() as $c_item ) {\n"
                "                if ( isset( $c_item['product_id'] ) ) { $cart_ids[] = (int) $c_item['product_id']; }\n"
                "            }\n"
                "        }\n"
                "        $cur_id = ( is_object( $product ) && method_exists( $product, 'get_id' ) ) ? (int) $product->get_id() : 0;\n"
                f"        $candidates = array( {up_ids_lit} );\n"
                "        if ( is_object( $product ) && method_exists( $product, 'get_upsell_ids' ) ) {\n"
                "            $candidates = array_merge( $candidates, $product->get_upsell_ids() );\n"
                "        }\n"
                "        if ( is_object( $product ) && method_exists( $product, 'get_cross_sell_ids' ) ) {\n"
                "            $candidates = array_merge( $candidates, $product->get_cross_sell_ids() );\n"
                "        }\n"
                "        $cards = '';\n"
                "        $count = 0;\n"
                "        foreach ( array_unique( array_map( 'intval', $candidates ) ) as $cid ) {\n"
                f"            if ( $cid <= 0 || $cid === $cur_id || in_array( $cid, $cart_ids, true ) || $count >= {max_items} ) {{ continue; }}\n"
                "            $cand = function_exists( 'wc_get_product' ) ? wc_get_product( $cid ) : false;\n"
                "            if ( ! $cand || ! $cand->is_purchasable() || ! $cand->is_in_stock() ) { continue; }\n"
                "            $cards .= '<article class=\"azom-upsell-card\"><h4><a href=\"' . esc_url( $cand->get_permalink() ) . '\">' . esc_html( $cand->get_name() ) . '</a></h4><p>' . wp_kses_post( $cand->get_price_html() ) . '</p><a class=\"button\" href=\"' . esc_url( $cand->add_to_cart_url() ) . '\">' . esc_html__( 'Legg i handlekurv', 'azom' ) . '</a></article>';\n"
                "            $count++;\n"
                "        }\n"
                "        if ( $cards !== '' ) {\n"
                f"            echo '<section class=\"azom-conditional-upsells\"><h3>' . esc_html( '{heading}' ) . '</h3>' . $cards . '</section>';\n"
                "        }\n"
                f"    }}, {prio}, 1 );\n"
                "}\n"
            )

    rel_path = f"inc/azom-{safe_mod}.php"
    static_res = run_static_checks({rel_path: php_code}, component_kind="theme")
    if not static_res.get("ok"):
        return {
            "ok": False,
            "error_class": "StaticCheckFailed",
            "findings": static_res.get("findings") or [],
            "hint": "Genererad PHP måste passera statiska säkerhetskontroller (ABSPATH, escaping, Woo guard, ingen ordermutation).",
        }
    return {
        "ok": True,
        "preset": clean_preset,
        "scope": eff_scope,
        "scope_targets": scope_targets,
        "is_global_scope": eff_scope == "global",
        "requires_explicit_global_approval": eff_scope == "global",
        "default_path": rel_path,
        "function_prefix": fn_prefix,
        "php_content": php_code,
        "hooks_registered": analyze_php_hooks(php_code),
    }


def wire_entrypoint_require(existing_content: str, rel_module_path: str) -> tuple[str, bool]:
    """Idempotently add a ``require_once`` loader line into ``functions.php`` or plugin entrypoint."""
    clean_rel = rel_module_path.strip().replace("\\", "/").lstrip("./")
    if clean_rel in existing_content:
        return existing_content, False
    guard_line = (
        f"\n$azom_inc = __DIR__ . '/{clean_rel}';\n"
        "if ( file_exists( $azom_inc ) ) {\n"
        "    require_once $azom_inc;\n"
        "}\n"
    )
    if existing_content.rstrip().endswith("?>"):
        idx = existing_content.rfind("?>")
        return existing_content[:idx] + guard_line + "\n" + existing_content[idx:], True
    base = existing_content if existing_content.strip() else "<?php\ndefined( 'ABSPATH' ) || exit;\n"
    sep = "" if base.endswith("\n") else "\n"
    return f"{base}{sep}{guard_line.lstrip()}", True


def _parse_fixture_price(raw: Any) -> float:
    """Parse synthetic or catalog product prices safely without raising on formatted strings."""
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else 0.0
    txt = re.sub(r"[^\d.,-]", "", str(raw).strip())
    if not txt:
        return 0.0
    if "," in txt and "." in txt:
        if txt.rfind(",") > txt.rfind("."):
            txt = txt.replace(".", "").replace(",", ".")
        else:
            txt = txt.replace(",", "")
    elif "," in txt:
        parts = txt.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            txt = f"{parts[0]}.{parts[1]}"
        else:
            txt = txt.replace(",", "")
    try:
        val = float(txt)
        return val if math.isfinite(val) else 0.0
    except ValueError:
        return 0.0


def build_synthetic_order_fixture(
    scenario: str = "paid_order",
    *,
    currency: str = "NOK",
    locale: str = "nb_NO",
    catalog_items: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate a deterministic, zero-PII synthetic WooCommerce order fixture."""
    raw = str(scenario or "paid_order").strip().lower().replace("-", "_")
    norm_scenario = _SCENARIO_ALIASES.get(raw, raw)
    if norm_scenario not in (*ALL_PURCHASE_FLOW_SCENARIOS, *EXTENDED_PURCHASE_FLOW_SCENARIOS):
        raise ValueError(f"Unsupported purchase-flow scenario: {scenario!r}")

    cur = str(currency or "NOK").strip().upper()[:6] or "NOK"
    loc = str(locale or "nb_NO").strip()[:16] or "nb_NO"
    missing_image_mode = norm_scenario == "missing_image"

    items = [
        dict(row)
        for row in (catalog_items or ())
        if isinstance(row, Mapping) and str(row.get("name") or "").strip()
    ]
    if not items:
        items = [
            {
                "product_id": 501,
                "name": "Trådløs CarPlay-skjerm Volvo XC60",
                "sku": "AZ-VOLVO-XC60",
                "slug": "carplay-skjerm-volvo-xc60",
                "permalink": "/produkt/carplay-skjerm-volvo-xc60/",
                "image_id": 0 if missing_image_mode else 5010,
                "image_url": "" if missing_image_mode else "https://azom.example.test/wp-content/uploads/carplay-volvo-xc60.jpg",
                "categories": ["carplay", "volvo"],
                "cross_sell_ids": [503],
                "upsell_ids": [504],
                "quantity": 1,
                "unit_price": 3490.0,
                "line_subtotal": 3490.0,
                "line_total": 3490.0,
                "line_tax": round(3490.0 * 0.20, 2),
                "subtotal_tax": round(3490.0 * 0.20, 2),
                "in_stock": True,
                "backorder": False,
                "guide_slug": "monteringsguide-volvo",
                "accessories": ["OBD-adapter", "Antennesplitter"],
            },
            {
                "product_id": 502,
                "name": "BMW CarPlay Modul & Kabelsett Pro",
                "sku": "AZ-BMW-PRO",
                "slug": "bmw-carplay-modul",
                "permalink": "/produkt/bmw-carplay-modul/",
                "image_id": 0 if missing_image_mode else 5020,
                "image_url": "" if missing_image_mode else "https://azom.example.test/wp-content/uploads/bmw-carplay-pro.jpg",
                "categories": ["carplay", "bmw"],
                "cross_sell_ids": [503],
                "upsell_ids": [],
                "quantity": 1,
                "unit_price": 490.0,
                "line_subtotal": 490.0,
                "line_total": 490.0,
                "line_tax": round(490.0 * 0.20, 2),
                "subtotal_tax": round(490.0 * 0.20, 2),
                "in_stock": True,
                "backorder": False,
                "guide_slug": "bmw-video",
                "accessories": ["USB-C hurtiglader"],
            },
        ]
    else:
        for idx, row in enumerate(items):
            if not row.get("product_id"):
                raw_id = row.get("id")
                try:
                    pid = int(raw_id) if raw_id is not None and int(raw_id) > 0 else 0
                except (TypeError, ValueError):
                    pid = 0
                if pid > 0:
                    row["product_id"] = pid
            try:
                qty = max(1, int(row.get("quantity") or 1))
            except (TypeError, ValueError):
                qty = 1
            row["quantity"] = qty
            unit_p = (
                _parse_fixture_price(row.get("unit_price"))
                or _parse_fixture_price(row.get("price"))
                or _parse_fixture_price(row.get("regular_price"))
            )
            lt = _parse_fixture_price(row.get("line_total")) or round(unit_p * qty, 2)
            row.setdefault("unit_price", unit_p)
            row.setdefault("line_total", lt)
            row.setdefault("line_subtotal", lt)
            row.setdefault("line_tax", round(lt * 0.20, 2))
            row.setdefault("subtotal_tax", round(lt * 0.20, 2))
            if missing_image_mode:
                row["image_id"] = 0
                row["image_url"] = ""
            else:
                if "image_id" not in row:
                    row["image_id"] = 5010 + idx
                if "image_url" not in row:
                    row["image_url"] = f"https://azom.example.test/wp-content/uploads/synth-{row.get('product_id') or (501 + idx)}.jpg"

    selected_items = items[:1] if norm_scenario not in {"multi_item_order", "coupon_and_shipping"} else items[:3]
    subtotal = round(sum(float(it.get("line_total") or it.get("unit_price") or 0.0) for it in selected_items), 2)
    shipping_total = 99.0 if norm_scenario == "coupon_and_shipping" else 0.0
    discount_total = 250.0 if norm_scenario == "coupon_and_shipping" else 0.0
    tax_total = round((subtotal - discount_total + shipping_total) * 0.20, 2)
    total = round(subtotal - discount_total + shipping_total, 2)

    status_map = {
        "pending_order": "pending",
        "failed_order": "failed",
    }
    order_status = status_map.get(norm_scenario, "processing")
    is_paid = order_status in {"processing", "completed"}
    valid_key = norm_scenario not in {"invalid_order_key", "missing_order"}
    is_guest = norm_scenario == "guest_checkout"
    is_wrong_customer = norm_scenario == "wrong_customer"
    reload_count = 2 if norm_scenario == "reload_idempotency" else 1
    viewport = "mobile" if norm_scenario == "responsive_mobile_desktop" else "both"
    customer_id = 0 if is_guest else 42
    current_user_id = 0 if (is_guest or not valid_key) else (99 if is_wrong_customer else 42)

    return {
        "scenario": norm_scenario,
        "synthetic_data": True,
        "contains_real_pii": False,
        "side_effects_disarmed": {"payments": True, "emails": True, "live_tracking": True},
        "missing_order": norm_scenario == "missing_order",
        "wrong_customer": is_wrong_customer,
        "missing_image": missing_image_mode,
        "order_id": 0 if norm_scenario == "missing_order" else 900101,
        "order_number": "AZ-TEST-900101",
        "order_key": "wc_order_synth_valid_900101",
        "request_order_key": "wc_order_synth_invalid_request_999" if not valid_key else "wc_order_synth_valid_900101",
        "valid_order_key": valid_key,
        "status": order_status,
        "is_paid": is_paid,
        "is_guest": is_guest,
        "customer_id": customer_id,
        "current_user_id": current_user_id,
        "customer_name": "Test Kunde" if (valid_key and not is_wrong_customer) else "Redacted Customer",
        "customer_email": "test@example.invalid" if (valid_key and not is_wrong_customer) else "private-customer@example.invalid",
        "customer_phone": "+1 555 0100",
        "shipping_city": "Testbyen",
        "currency": cur,
        "locale": loc,
        "line_items": selected_items,
        "subtotal": subtotal,
        "discount_total": discount_total,
        "coupon_code": "VELKOMMEN250" if norm_scenario == "coupon_and_shipping" else "",
        "shipping_total": shipping_total,
        "shipping_method": "PostNord Pakke (2–4 virkedager)",
        "tax_total": tax_total,
        "total": total,
        "estimated_delivery": "2–4 virkedager (spores via PostNord)",
        "reload_count": reload_count,
        "viewport": viewport,
        "support_email": "support@azom.no",
    }


_INLINE_STYLE_TAG_RE = re.compile(r"<style\b[^>]*>([\s\S]*?)</style>", re.I)


def _extract_inline_style_blocks(texts: Iterable[str]) -> str:
    blocks: list[str] = []
    for txt in texts:
        for m in _INLINE_STYLE_TAG_RE.finditer(str(txt or "")):
            body = m.group(1).strip()
            if body:
                blocks.append(body)
    return "\n".join(blocks)


def confirmation_render_is_verified(rendered: Mapping[str, Any]) -> bool:
    """Return True only when real PHP executed, non-empty inner confirmation HTML rendered, and checks passed."""
    if not isinstance(rendered, Mapping) or not rendered.get("runtime_executed"):
        return False
    if rendered.get("passed") is False or rendered.get("php_errors"):
        return False
    html = str(rendered.get("rendered_html") or "").strip()
    if not html:
        return False
    inner = re.sub(
        r"^\s*<(?:main|div)\b[^>]*>\s*</(?:main|div)>\s*$",
        "",
        html,
        flags=re.I | re.S,
    ).strip()
    return bool(inner)


def _has_responsive_css(css_text: str) -> tuple[bool, list[str]]:
    issues: list[str] = []
    if not css_text.strip():
        return False, issues
    for m in _FIXED_WIDTH_PX_RE.finditer(css_text):
        px = int(m.group(1))
        if px > 420 and "max-width" not in css_text:
            issues.append(f"fixed_width_{px}px_without_max_width")
    has_media = bool(re.search(r"@media\s*\([^)]*(?:max-width|min-width)", css_text, re.I))
    has_fluid = bool(re.search(r"(?:grid-template-columns\s*:|flex-wrap\s*:\s*wrap|max-width\s*:\s*100%)", css_text, re.I))
    return bool(has_media or has_fluid), issues


ENGINE_VERSION = "azom-woo-runtime-2.0"


def build_shared_evidence_record(
    *,
    site_id: str = "",
    plan_id: str = "",
    contract_sha256: str = "",
    contract_revision: int = 0,
    work_sha256: str = "",
    evidence_generation: int = 0,
    target: Mapping[str, Any] | str | None = None,
    surface: str,
    renderer: str = "classic",
    fixture_ids: Iterable[Any] | None = None,
    engine_version: str = ENGINE_VERSION,
    execution_status: str = "failed",
    evidence_source: str = "php_sandbox_runtime",
    hook_trace: Iterable[Any] | None = None,
    block_trace: Iterable[Any] | None = None,
    assertions: Iterable[Mapping[str, Any]] | None = None,
    assertions_executed: int | None = None,
    coverage: Mapping[str, Any] | None = None,
    failure_class: str = "",
    recorded_at: str = "",
) -> dict[str, Any]:
    """Build canonical shared evidence metadata for WP/Woo surface runtimes."""
    from ecom_ops.integrations.wp.process_env import utc_now_iso as _utc_now

    norm_assertions = [dict(a) for a in (assertions or ()) if isinstance(a, Mapping)]
    count = int(assertions_executed if assertions_executed is not None else len(norm_assertions))
    eff_status = str(execution_status or "failed").strip().lower()
    if eff_status not in {"passed", "failed", "unavailable", "partial", "stale"}:
        eff_status = "failed"
    eff_failure = str(failure_class or "").strip()
    if eff_status == "passed" and count <= 0:
        eff_status = "failed"
        eff_failure = eff_failure or "zero_assertions_executed"
    if eff_status == "passed" and any(a.get("passed") is False for a in norm_assertions):
        eff_status = "failed"
        eff_failure = eff_failure or "assertion_failed"
    return {
        "site_id": str(site_id or "").strip(),
        "plan_id": str(plan_id or "").strip(),
        "contract_sha256": str(contract_sha256 or "").strip(),
        "contract_revision": int(contract_revision or 0),
        "work_sha256": str(work_sha256 or "").strip(),
        "evidence_generation": max(0, int(evidence_generation or 0)),
        "target": dict(target) if isinstance(target, Mapping) else str(target or ""),
        "surface": str(surface or "").strip(),
        "renderer": str(renderer or "classic").strip(),
        "fixture_ids": [str(f) for f in (fixture_ids or ()) if str(f).strip()],
        "engine_version": str(engine_version or ENGINE_VERSION),
        "execution_status": eff_status,
        "evidence_source": str(evidence_source or "php_sandbox_runtime").strip(),
        "hook_trace": list(hook_trace or ()),
        "block_trace": list(block_trace or ()),
        "assertions": norm_assertions,
        "assertions_executed": count,
        "coverage": dict(coverage) if isinstance(coverage, Mapping) else {},
        "recorded_at": str(recorded_at or _utc_now()),
        "failure_class": eff_failure,
    }


class _GuideLinks(HTMLParser):
    """Match actual link destinations, excluding comments and plain text."""

    def __init__(self) -> None:
        super().__init__()
        self.destinations: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.destinations.add((dict(attrs).get("href") or "").strip())


def render_order_confirmation_sandbox(
    workspace_files: Mapping[str, str],
    fixture: Mapping[str, Any],
    *,
    viewport: str = "both",
    require_all_sections: bool = False,
    runtime_result: Mapping[str, Any] | None = None,
    runtime_executor: Any = None,
    catalog_products: Iterable[Mapping[str, Any]] | None = None,
    allow_static_only: bool = False,
    file_sources: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Verify and (when runtime is available) execute order-confirmation code against a synthetic fixture.

    Never fabricates a functional pass from Python strings when PHP execution did not run.
    """
    norm_files = {
        rel.strip().replace("\\", "/"): txt
        for rel, txt in iter_source_files(workspace_files)
    }
    lower_map = {k.lower(): k for k in norm_files}
    wired_lower, unwired_inc = _resolve_wired_files({k.lower(): v for k, v in norm_files.items()})
    wired_files = {
        rel: txt
        for rel, txt in norm_files.items()
        if rel.lower() in wired_lower or not rel.lower().endswith(".php")
    }
    wired_lower_map = {k.lower(): k for k in wired_files}
    scenario = str(fixture.get("scenario") or "paid_order")
    issues: list[str] = []
    remediation_hints: list[str] = []

    if unwired_inc:
        issues.append(f"unwired_module:{','.join(unwired_inc[:3])}")
        remediation_hints.append(
            f"PHP-filerna {', '.join(unwired_inc[:3])} laddas aldrig via functions.php — koppla in dem eller ta bort död kod."
        )

    ov_audit = audit_overrides(wired_files)
    static_res = run_static_checks(wired_files, component_kind="theme")
    source_lookup = {str(k).strip().replace("\\", "/"): str(v) for k, v in (file_sources or {}).items()}
    static_findings: list[dict[str, Any]] = []
    inherited_static_findings: list[dict[str, Any]] = []
    for f in static_res.get("findings") or []:
        if not isinstance(f, dict):
            continue
        f_path = str(f.get("path") or "").strip().replace("\\", "/")
        f_source = source_lookup.get(f_path, "workspace")
        enriched = {
            "rule": str(f.get("rule") or ""),
            "severity": str(f.get("severity") or ""),
            "path": f_path,
            "line": int(f.get("line") or 0),
            "source": f_source,
            "message": str(f.get("message") or ""),
        }
        if f_source == "workspace":
            static_findings.append(enriched)
            if enriched["severity"] in {"high", "medium"}:
                issues.append(f"static:{enriched['rule']}")
                if enriched["rule"] == "early_empty_return":
                    remediation_hints.append(
                        f"Ta bort tidig tom return i {f_path}:{enriched['line']} som gör renderingskoden onåbar."
                    )
                elif enriched["rule"] == "order_mutation_during_render":
                    remediation_hints.append(
                        f"Ta bort $order->save() / update_meta_data() i {f_path}:{enriched['line']} — tacksidan ska vara skrivskyddad."
                    )
                elif enriched["rule"] == "unguarded_woo_call":
                    remediation_hints.append(
                        f"Skydda WooCommerce-anrop i {f_path}:{enriched['line']} med function_exists()/class_exists('WooCommerce')."
                    )
        else:
            inherited_static_findings.append(enriched)

    has_classic_ty = "woocommerce/checkout/thankyou.php" in wired_lower_map
    has_block_ty = "templates/order-confirmation.html" in wired_lower_map
    php_blobs = [txt for rel, txt in wired_files.items() if rel.lower().endswith(".php")]
    joined_php = "\n".join(php_blobs)
    css_text = "\n".join(txt for rel, txt in wired_files.items() if rel.lower().endswith(".css"))
    all_markup = "\n".join(wired_files.values())

    thankyou_hook_executed = True
    thankyou_order_id_ok = True
    block_valid = True

    if has_classic_ty:
        ty_key = lower_map["woocommerce/checkout/thankyou.php"]
        ty_item = next(
            (it for it in (ov_audit.get("items") or []) if it.get("path") == ty_key),
            None,
        )
        if ty_item and ty_item.get("missing_thankyou_hook") is True:
            thankyou_hook_executed = False
            issues.append("missing_woocommerce_thankyou_hook")
            remediation_hints.append("Lägg till körbart do_action( 'woocommerce_thankyou', $order->get_id() ); i woocommerce/checkout/thankyou.php.")
        if ty_item and "missing_thankyou_order_id_arg" in (ty_item.get("hook_warnings") or []):
            thankyou_order_id_ok = False
            issues.append("missing_thankyou_order_id_arg")
            remediation_hints.append("Skicka $order->get_id() som andra argument till do_action( 'woocommerce_thankyou', $order->get_id() ).")

    if has_block_ty:
        b_key = lower_map["templates/order-confirmation.html"]
        b_res = validate_block_template(b_key, norm_files[b_key])
        block_valid = bool(b_res.get("ok"))
        if not block_valid:
            issues.extend(f"block:{c}" for c in b_res.get("findings") or [])
            remediation_hints.append("Åtgärda WooCommerce FSE-blockmallen templates/order-confirmation.html.")

    if not has_classic_ty and not has_block_ty and not php_blobs:
        issues.append("no_dynamic_thankyou_artifact")
        remediation_hints.append("Skapa woocommerce/checkout/thankyou.php, templates/order-confirmation.html eller hook-tillägg med wp_workspace_hook_extension.")
    # Static check when unwired dead file was the only file defining thankyou output
    if unwired_inc and not has_classic_ty and not has_block_ty:
        wired_joined = "\n".join(php_blobs)
        if "woocommerce_thankyou" not in wired_joined:
            issues.append("no_active_thankyou_callback_wired")
            remediation_hints.append("Inga aktiva woocommerce_thankyou-callbacks laddas från functions.php.")

    order_st = str(fixture.get("status") or "processing").lower()
    is_paid = bool(fixture.get("is_paid", True))

    # Totals consistency check on synthetic fixture
    items_sum = round(
        sum(float(it.get("line_total") or it.get("unit_price") or 0.0) for it in (fixture.get("line_items") or [])),
        2,
    )
    expected_total = round(
        items_sum - float(fixture.get("discount_total") or 0.0) + float(fixture.get("shipping_total") or 0.0),
        2,
    )
    totals_consistent = abs(expected_total - float(fixture.get("total") or 0.0)) < 0.01
    if not totals_consistent:
        issues.append("order_totals_mismatch")

    # Resolve real PHP runtime result (explicitly supplied, callable executor, or none)
    rt_res: dict[str, Any] = dict(runtime_result) if isinstance(runtime_result, Mapping) else {}
    if not rt_res and callable(runtime_executor):
        rt_payload = {
            "fixture": dict(fixture),
            "catalog_products": list(catalog_products or ()),
        }
        rt_out = runtime_executor(norm_files, mode="render_confirmation", payload=rt_payload)
        if isinstance(rt_out, Mapping):
            rt_res = dict(rt_out)

    # Mobile & desktop responsive CSS check (inspect .css files + inline <style> in PHP/rendered HTML)
    inline_php_css = _extract_inline_style_blocks(php_blobs)
    rt_inline_css = str(rt_res.get("inline_css_text") or "")
    rt_html_style_css = _extract_inline_style_blocks([str(rt_res.get("rendered_html") or "")])
    effective_css = "\n".join(
        chunk for chunk in (css_text, inline_php_css, rt_inline_css, rt_html_style_css) if chunk.strip()
    )
    has_resp_css, css_issues = _has_responsive_css(effective_css)
    if css_issues:
        issues.extend(css_issues)
        remediation_hints.append("Byt fasta bredder (>420px) mot max-width: 100% och flex/grid med @media-brytpunkt.")
    if viewport in {"mobile", "both"} and effective_css.strip() and not has_resp_css:
        issues.append("missing_mobile_responsive_css")
        remediation_hints.append("Lägg till @media (max-width: 768px) eller responsiva grid/flex-regler i CSS.")

    runtime_executed = bool(rt_res.get("runtime_executed"))
    body_html = ""
    php_errors: list[dict[str, Any]] = [
        dict(e) for e in (rt_res.get("php_errors") or ()) if isinstance(e, Mapping)
    ]
    order_mutated = False
    order_mutations: list[dict[str, Any]] = []
    purchase_tracking_events = 0
    duplicate_purchase_events = 0
    pricing_verified: bool | None = None
    pricing_evidence: dict[str, Any] = {}
    images_verified: bool | None = None
    image_issues: list[str] = []
    sections_present = {
        "purchased_items": False,
        "estimated_delivery": False,
        "installation_guides": False,
        "accessories_upsells": False,
        "support_cta": False,
    }

    if runtime_executed:
        evidence_class = "runtime_execution"
        body_html = str(rt_res.get("rendered_html") or "")
        order_mutations = [m for m in (rt_res.get("order_mutations") or []) if isinstance(m, Mapping)]
        order_mutated = bool(rt_res.get("order_mutated_during_render") or order_mutations)
        if order_mutated:
            issues.append("order_mutation_during_render")
            remediation_hints.append("Ta bort $order->save() / update_meta_data() från renderingen — tacksidan ska vara skrivskyddad.")

        if php_errors:
            issues.append("php_runtime_error")
            remediation_hints.append(f"Åtgärda PHP-fel vid körning: {php_errors[0].get('message', '')[:120]}")

        exec_hooks = [h for h in (rt_res.get("executed_hooks") or []) if isinstance(h, Mapping)]
        ty_runs = [h for h in exec_hooks if str(h.get("hook") or "").lower() == "woocommerce_thankyou"]
        if ty_runs:
            thankyou_hook_executed = any(int(h.get("callbacks_run") or 0) > 0 for h in ty_runs) or not has_classic_ty
            thankyou_order_id_ok = any(bool(h.get("has_order_id")) for h in ty_runs)
            if not thankyou_order_id_ok and not fixture.get("missing_order"):
                issues.append("missing_thankyou_order_id_arg")
        elif has_classic_ty:
            thankyou_hook_executed = False
            issues.append("missing_woocommerce_thankyou_hook")

        is_denied_scenario = bool(
            fixture.get("valid_order_key") is False
            or fixture.get("missing_order")
            or fixture.get("wrong_customer")
        )

        # Validate ACTUAL PHP output!
        inner_stripped = re.sub(
            r"^\s*<(?:main|div)\b[^>]*>\s*</(?:main|div)>\s*$",
            "",
            body_html.strip(),
            flags=re.I | re.S,
        ).strip()
        if (not body_html.strip() or not inner_stripped) and not (
            fixture.get("missing_order") or fixture.get("wrong_customer")
        ):
            issues.append("empty_rendered_confirmation_output")
            remediation_hints.append("PHP-renderingen returnerade tomt innehåll — kontrollera tidig return, oladdad fil eller misslyckad hook-utskrift.")

        _read_ops = {
            str(r.get("op") or "")
            for r in (rt_res.get("order_reads") or ())
            if isinstance(r, Mapping)
        }
        _strict_order_truth = "order_reads" in rt_res

        def _money_variants(value: float) -> set[str]:
            us_fmt = f"{value:,.2f}"
            eu_dot_comma = us_fmt.replace(",", "_").replace(".", ",").replace("_", ".")
            eu_space_comma = us_fmt.replace(",", " ").replace(".", ",")
            cands = {
                f"{value:.2f}",
                f"{value:.2f}".replace(".", ","),
                us_fmt,
                us_fmt.replace(",", " "),
                eu_dot_comma,
                eu_space_comma,
                f"{value:g}",
                str(int(value)) if float(value).is_integer() else "",
            }
            return {c for c in cands if c}

        def _money_present(value: float) -> bool:
            return any(c in body_html for c in _money_variants(value))

        def _value_in_text(value: float, text: str) -> bool:
            return any(c in text for c in _money_variants(value))

        _TOTAL_LABEL_RE = re.compile(
            r"(totalt|total|order\s*total|grand\s*total|att\s*betala|belopp\s*att\s*betala|"
            r"summa|slutsumma|totalsumma|inkl\.?\s*moms|including\s*tax|"
            r"subtotal|delsumma|rabat|discount|frakt|shipping|moms|\btax\b|\bvat\b)",
            re.I,
        )
        _GRAND_LABEL_RE = re.compile(
            r"(?<!sub)(?<!del)totalt\b|(?<!sub)total\b(?!.*subtotal)|order\s*total|"
            r"grand\s*total|att\s*betala|belopp\s*att\s*betala|slutsumma|totalsumma|"
            r"\bi\s*alt\b|\bialt\b",
            re.I,
        )
        _TOTAL_CLASS_RE = re.compile(
            r"(order-total|order_total|cart-total|cart_total|wc-order-total|"
            r"woocommerce-order-total|azom-ty-total|order-confirmation-total|azom-ty-totals)",
            re.I,
        )
        _GRAND_CLASS_RE = re.compile(
            r"(order-total|order_total|wc-order-total|woocommerce-order-total|"
            r"azom-ty-total|order-confirmation-total|woocommerce-order-overview__total)",
            re.I,
        )

        _VOID_HTML_TAGS: frozenset[str] = frozenset(
            {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
        )
        _IGNORE_TEXT_TAGS: frozenset[str] = frozenset({"script", "style", "template", "noscript", "head"})
        _HIDDEN_CLASS_TOKENS: frozenset[str] = frozenset(
            {"hidden", "sr-only", "screen-reader-text", "d-none", "visually-hidden", "is-hidden"}
        )
        _INLINE_HIDE_RE = re.compile(
            r"(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)|"
            r"font-size\s*:\s*0(?:px|em|rem)?\s*(?:;|$)|clip\s*:\s*rect\(\s*0)",
            re.I,
        )

        def _extract_css_hidden_selectors(styles_text: str) -> tuple[set[str], set[str]]:
            hidden_classes: set[str] = set()
            hidden_ids: set[str] = set()
            for sel, body in re.findall(r"([^{}]+)\{([^{}]+)\}", styles_text or "", flags=re.S):
                if not _INLINE_HIDE_RE.search(body):
                    continue
                for cls_m in re.findall(r"\.([a-zA-Z0-9_-]+)", sel):
                    hidden_classes.add(cls_m.lower())
                for id_m in re.findall(r"#([a-zA-Z0-9_-]+)", sel):
                    hidden_ids.add(id_m.lower())
            return hidden_classes, hidden_ids

        class _DomNode:
            __slots__ = ("tag", "classes", "el_id", "data_currency", "is_hidden", "parts", "children", "has_img")

            def __init__(
                self,
                tag: str,
                *,
                classes: set[str],
                el_id: str,
                data_currency: str,
                is_hidden: bool,
            ) -> None:
                self.tag = tag
                self.classes = classes
                self.el_id = el_id
                self.data_currency = data_currency
                self.is_hidden = is_hidden
                self.parts: list[str] = []
                self.children: list[_DomNode] = []
                self.has_img = False

            def visible_text(self) -> str:
                if self.is_hidden:
                    return ""
                chunks: list[str] = []
                for p in self.parts:
                    if p:
                        chunks.append(p)
                for ch in self.children:
                    sub = ch.visible_text()
                    if sub:
                        chunks.append(sub)
                return " ".join(" ".join(chunks).split()).strip()

            def visible_segmented_text(self) -> str:
                if self.is_hidden:
                    return ""
                chunks: list[str] = []
                for p in self.parts:
                    cleaned = " ".join(p.split()).strip()
                    if cleaned:
                        chunks.append(cleaned)
                for ch in self.children:
                    sub = ch.visible_segmented_text()
                    if sub:
                        chunks.append(sub)
                if not chunks:
                    return ""
                _cur_cont = re.compile(r"^(?:[.,€$£]|(?:kr\.?|dkk|nok|sek|eur|usd|gbp)\b)", re.I)
                _cur_prefix = re.compile(r"(?:[€$£]|(?:kr\.?|dkk|nok|sek|eur|usd|gbp))$", re.I)
                out = chunks[0]
                for part in chunks[1:]:
                    sep = " " if (_cur_cont.match(part) or _cur_prefix.search(out)) else " | "
                    out = f"{out}{sep}{part}"
                return out.strip()

            def hidden_text(self) -> str:
                chunks: list[str] = []
                if self.is_hidden:
                    chunks.extend(p for p in self.parts if p)
                for ch in self.children:
                    if self.is_hidden:
                        raw = ch.raw_text()
                        if raw:
                            chunks.append(raw)
                    else:
                        sub = ch.hidden_text()
                        if sub:
                            chunks.append(sub)
                return " ".join(" ".join(chunks).split()).strip()

            def raw_text(self) -> str:
                chunks = [p for p in self.parts if p]
                for ch in self.children:
                    sub = ch.raw_text()
                    if sub:
                        chunks.append(sub)
                return " ".join(" ".join(chunks).split()).strip()

            def visible_currencies(self) -> list[str]:
                if self.is_hidden:
                    return []
                out = [self.data_currency.upper()] if self.data_currency else []
                for ch in self.children:
                    out.extend(ch.visible_currencies())
                return [c for c in out if c]

        class _VisibleDomExtractor(HTMLParser):
            def __init__(self, html_src: str) -> None:
                super().__init__(convert_charrefs=True)
                pre_styles = _extract_inline_style_blocks([html_src])
                self.css_hidden_classes, self.css_hidden_ids = _extract_css_hidden_selectors(pre_styles)
                self.root = _DomNode("root", classes=set(), el_id="", data_currency="", is_hidden=False)
                self.stack: list[_DomNode] = [self.root]
                self.all_nodes: list[_DomNode] = []
                self.hidden_blocks: list[_DomNode] = []
                self._ignore_depth = 0

            def _make_node(self, tag: str, attrs: list[tuple[str, str | None]]) -> _DomNode:
                attr_map = {str(k or "").lower(): str(v or "") for k, v in attrs}
                classes = {c.strip().lower() for c in attr_map.get("class", "").split() if c.strip()}
                el_id = attr_map.get("id", "").strip().lower()
                style_val = attr_map.get("style", "")
                parent_hidden = self.stack[-1].is_hidden
                aria_hidden = attr_map.get("aria-hidden", "").strip().lower() == "true"
                has_hidden_attr = "hidden" in attr_map
                hidden_by_cls = bool(classes & (_HIDDEN_CLASS_TOKENS | self.css_hidden_classes))
                hidden_by_id = bool(el_id and el_id in self.css_hidden_ids)
                hidden_by_style = bool(style_val and _INLINE_HIDE_RE.search(style_val))
                node_hidden = bool(
                    parent_hidden
                    or self._ignore_depth > 0
                    or tag in _IGNORE_TEXT_TAGS
                    or aria_hidden
                    or has_hidden_attr
                    or hidden_by_cls
                    or hidden_by_id
                    or hidden_by_style
                )
                return _DomNode(
                    tag,
                    classes=classes,
                    el_id=el_id,
                    data_currency=attr_map.get("data-currency", "").strip(),
                    is_hidden=node_hidden,
                )

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                low_tag = str(tag or "").lower()
                if low_tag in _IGNORE_TEXT_TAGS:
                    self._ignore_depth += 1
                node = self._make_node(low_tag, attrs)
                if low_tag == "img" and not node.is_hidden:
                    for anc in self.stack:
                        anc.has_img = True
                if low_tag in _VOID_HTML_TAGS:
                    return
                self.stack[-1].children.append(node)
                self.stack.append(node)
                self.all_nodes.append(node)
                if node.is_hidden and node.tag not in _IGNORE_TEXT_TAGS:
                    self.hidden_blocks.append(node)

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                low_tag = str(tag or "").lower()
                node = self._make_node(low_tag, attrs)
                if low_tag == "img" and not node.is_hidden:
                    for anc in self.stack:
                        anc.has_img = True

            def handle_endtag(self, tag: str) -> None:
                low_tag = str(tag or "").lower()
                if low_tag in _IGNORE_TEXT_TAGS and self._ignore_depth > 0:
                    self._ignore_depth -= 1
                if low_tag in _VOID_HTML_TAGS:
                    return
                for idx in range(len(self.stack) - 1, 0, -1):
                    if self.stack[idx].tag == low_tag:
                        del self.stack[idx:]
                        break

            def handle_data(self, data: str) -> None:
                if self._ignore_depth > 0 or not data:
                    return
                self.stack[-1].parts.append(data)

        _NON_MONEY_CLEANUP_RE = re.compile(
            r"(?:"
            r"\B#\d{2,}"
            r"|\b\d{4}-\d{2}-\d{2}\b"
            r"|\+\d[\d\s-]{6,}\d"
            r"|\b\d{1,2}\.?\s*(?:jan|feb|mar|apr|maj|may|jun|jul|aug|sep|okt|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december|januar|februar|mars|april|juni|juli|august|oktober|desember)\s+\d{4}\b"
            r")",
            re.I,
        )
        _BARE_YEAR_RE = re.compile(
            r"(?<![.,\d])(?:19|20)\d{2}(?![.,\d]|\s*(?:kr\.?|dkk|nok|sek|eur|usd|gbp|€|\$|£))",
            re.I,
        )
        _MONEY_DECIMAL_OR_CUR_RE = re.compile(
            r"(?:"
            r"(?<!\d)\d{1,3}(?:[.\s\u00a0]\d{3})+[,.]\d{2}(?!\d)"
            r"|(?<!\d)\d+[,.]\d{2}(?!\d)"
            r"|(?:\b(?:dkk|nok|sek|eur|usd|gbp|kr\.?)|[€$£])\s*(?:\d{1,3}(?:[.\s\u00a0]\d{3})+(?:[,.]\d{2})?(?!\d)|\d+(?:[,.]\d{2})?(?!\d))"
            r"|(?<!\d)(?:\d{1,3}(?:[.\s\u00a0]\d{3})+(?:[,.]\d{2})?|\d+(?:[,.]\d{2})?)(?!\d)\s*(?:kr\.?\b|(?:dkk|nok|sek|eur|usd|gbp)\b|[€$£])"
            r"|(?<!\d)\d{1,3}(?:[.\s\u00a0]\d{3})+(?![\d.,])"
            r")",
            re.I,
        )
        _MONEY_WITH_INT_RE = re.compile(
            r"(?:"
            r"(?<!\d)\d{1,3}(?:[.\s\u00a0]\d{3})+[,.]\d{2}(?!\d)"
            r"|(?<!\d)\d+[,.]\d{2}(?!\d)"
            r"|(?<!\d)\d{1,3}(?:[.\s\u00a0]\d{3})+(?![\d.,])"
            r"|(?<!\d)\d+(?!\d)"
            r")",
        )

        def _parse_money_to_cents(raw_num: str) -> int | None:
            s = re.sub(r"[^\d.,]", "", str(raw_num or "").replace("\u00a0", " "))
            if not s:
                return None
            try:
                if "," in s and "." in s:
                    if s.rfind(",") > s.rfind("."):
                        s = s.replace(".", "").replace(",", ".")
                    else:
                        s = s.replace(",", "")
                elif "," in s:
                    parts = s.split(",")
                    if len(parts) == 2 and len(parts[1]) == 2:
                        s = f"{parts[0]}.{parts[1]}"
                    else:
                        s = s.replace(",", "")
                elif "." in s:
                    parts = s.split(".")
                    if not (len(parts) == 2 and len(parts[1]) <= 2):
                        s = s.replace(".", "")
                dec = Decimal(s)
                if not dec.is_finite():
                    return None
                return int((dec * Decimal("100")).to_integral_value())
            except (InvalidOperation, ValueError):
                return None

        def _extract_money_cents(text: str, *, allow_bare_integers: bool = False) -> list[int]:
            cleaned = _NON_MONEY_CLEANUP_RE.sub(" ", str(text or "").replace("\u00a0", " "))
            cleaned = _BARE_YEAR_RE.sub(" ", cleaned)
            pat = _MONEY_WITH_INT_RE if allow_bare_integers else _MONEY_DECIMAL_OR_CUR_RE
            out: list[int] = []
            for m in pat.finditer(cleaned):
                cents = _parse_money_to_cents(m.group(0))
                if cents is not None and cents > 0:
                    out.append(cents)
            return out

        def _currency_family(code_or_sym: str) -> str:
            tok = str(code_or_sym or "").strip().lower().rstrip(".")
            if tok in {"nok", "sek", "dkk", "kr"}:
                return "nordic_kr" if tok == "kr" else tok
            if tok in {"eur", "€"}:
                return "eur"
            if tok in {"usd", "$"}:
                return "usd"
            if tok in {"gbp", "£"}:
                return "gbp"
            return tok

        def _text_explicit_currencies(text: str, data_currencies: Sequence[str] = ()) -> set[str]:
            found: set[str] = {_currency_family(dc) for dc in data_currencies if dc}
            for m in re.finditer(r"(?:\b(DKK|NOK|SEK|EUR|USD|GBP|kr\.?)|([€$£]))", text or "", flags=re.I):
                tok = m.group(1) or m.group(2) or ""
                if tok:
                    found.add(_currency_family(tok))
            return found

        def _currency_matches(expected_cur: str, found_tokens: set[str]) -> bool:
            if not expected_cur or not found_tokens:
                return True
            exp = _currency_family(expected_cur)
            for tok in found_tokens:
                if tok == "nordic_kr" and exp in {"dkk", "nok", "sek"}:
                    continue
                if tok != exp:
                    return False
            return True

        def _build_dom(html: str) -> _VisibleDomExtractor:
            parser = _VisibleDomExtractor(html)
            parser.feed(html or "")
            parser.close()
            return parser

        def _split_row_chunks(html: str) -> list[str]:
            return [
                chunk[:2000]
                for chunk in re.split(
                    r"(?i)(?=<(tr|li|div|p|tfoot|span|strong|td|th|dd|dt)[^>]*>)", html
                )
                if chunk and len(chunk) >= 8
            ]

        def _total_scoped_blocks(html: str) -> list[str]:
            dom = _build_dom(html)
            blocks: list[str] = []
            for node in dom.all_nodes:
                if node.is_hidden:
                    continue
                vtxt = node.visible_text()
                if vtxt and (_TOTAL_LABEL_RE.search(vtxt) or _TOTAL_CLASS_RE.search(" ".join(node.classes))):
                    blocks.append(vtxt[:2000])
            return blocks

        def _grand_total_nodes(dom: _VisibleDomExtractor) -> tuple[list[_DomNode], int]:
            candidates: list[_DomNode] = []
            hidden_count = 0
            for hb in dom.hidden_blocks:
                htxt = hb.hidden_text()
                if htxt and (
                    (_GRAND_LABEL_RE.search(htxt) or any(_GRAND_CLASS_RE.search(c) for c in hb.classes))
                    and _extract_money_cents(htxt, allow_bare_integers=True)
                ):
                    hidden_count += 1
            row_tags = {"tr", "li", "p", "div", "section", "dd", "strong", "span", "td"}
            matched_with_money: list[_DomNode] = []
            for node in dom.all_nodes:
                if node.is_hidden or node.tag not in row_tags:
                    continue
                vtxt = node.visible_text()
                if not vtxt:
                    continue
                has_cls = any(_GRAND_CLASS_RE.search(c) for c in node.classes)
                has_lbl = bool(_GRAND_LABEL_RE.search(vtxt))
                if not (has_cls or has_lbl):
                    continue
                if _extract_money_cents(node.visible_segmented_text(), allow_bare_integers=True):
                    matched_with_money.append(node)
            matched_ids = {id(n) for n in matched_with_money}

            def _has_matching_descendant(parent: _DomNode) -> bool:
                for ch in parent.children:
                    if id(ch) in matched_ids or _has_matching_descendant(ch):
                        return True
                return False

            for node in matched_with_money:
                if not _has_matching_descendant(node):
                    candidates.append(node)
            return candidates, hidden_count

        def _scoped_total_check(
            expected: float, html: str, *, currency: str = ""
        ) -> tuple[bool, str, dict[str, Any]]:
            exp_cents = int((Decimal(str(round(expected, 2))) * Decimal("100")).to_integral_value())
            dom = _build_dom(html)
            grand_nodes, hidden_ignored = _grand_total_nodes(dom)
            meta: dict[str, Any] = {
                "expected_total_cents": exp_cents,
                "observed_visible_totals_cents": [],
                "hidden_total_ignored_count": hidden_ignored,
                "currency_ok": True,
                "dom_visibility_checked": True,
            }
            if not grand_nodes:
                return False, "totals_block_missing", meta

            observed_cents: list[int] = []
            currency_ok = True
            for node in grand_nodes:
                vtxt = node.visible_text()
                seg_txt = node.visible_segmented_text()
                # Check strict amounts first (with decimals/currency/thousands) then fallback bare integers inside row.
                row_cents = _extract_money_cents(seg_txt, allow_bare_integers=False)
                if not row_cents:
                    row_cents = _extract_money_cents(seg_txt, allow_bare_integers=True)
                observed_cents.extend(row_cents)
                cur_tokens = _text_explicit_currencies(vtxt, node.visible_currencies())
                if not _currency_matches(currency, cur_tokens):
                    currency_ok = False
            meta["observed_visible_totals_cents"] = observed_cents
            meta["currency_ok"] = currency_ok

            if not observed_cents:
                return False, "totals_not_in_scoped_total_block", meta
            if not currency_ok:
                return False, "currency_mismatch", meta

            matching = [c for c in observed_cents if abs(c - exp_cents) <= 1]
            conflicting = [c for c in observed_cents if abs(c - exp_cents) > 1]
            if not matching:
                return False, "totals_not_in_scoped_total_block", meta
            if conflicting:
                return False, "conflicting_total_in_total_block", meta
            return True, "", meta

        _BREAKDOWN_LABELS: dict[str, re.Pattern[str]] = {
            "discount": re.compile(r"(rabat|discount|coupon|kupong)", re.I),
            "shipping": re.compile(r"(frakt|fragt|shipping|porto)", re.I),
            "tax": re.compile(r"(moms|\btax\b|\bvat\b|mva)", re.I),
        }

        def _breakdown_amount_ok(kind: str, expected: float, html: str, *, currency: str = "") -> bool:
            if expected <= 0:
                return True
            exp_cents = int((Decimal(str(round(expected, 2))) * Decimal("100")).to_integral_value())
            dom = _build_dom(html)
            pattern = _BREAKDOWN_LABELS.get(kind)
            row_tags = {"tr", "li", "p", "div", "span", "dd"}
            for node in dom.all_nodes:
                if node.is_hidden or node.tag not in row_tags:
                    continue
                vtxt = node.visible_text()
                if not vtxt:
                    continue
                if pattern is not None and not pattern.search(vtxt):
                    continue
                row_cents = _extract_money_cents(node.visible_segmented_text(), allow_bare_integers=True)
                if any(abs(c - exp_cents) <= 1 for c in row_cents):
                    cur_tokens = _text_explicit_currencies(vtxt, node.visible_currencies())
                    if _currency_matches(currency, cur_tokens):
                        return True
            # Fallback to visible totals container when label wording differs (e.g. "Delivery")
            for node in dom.all_nodes:
                if node.is_hidden or not any(_TOTAL_CLASS_RE.search(c) for c in node.classes):
                    continue
                seg_txt = node.visible_segmented_text()
                if any(abs(c - exp_cents) <= 1 for c in _extract_money_cents(seg_txt, allow_bare_integers=True)):
                    return True
            return False

        def _line_item_scoped_ok(
            item: Mapping[str, Any], html: str, *, currency: str = ""
        ) -> tuple[bool, str]:
            name = str(item.get("name") or "").strip()
            amount = float(item.get("line_total") or item.get("unit_price") or 0.0)
            if not name or amount <= 0:
                return True, ""
            exp_cents = int((Decimal(str(round(amount, 2))) * Decimal("100")).to_integral_value())
            qty = max(1, int(item.get("quantity") or 1))
            dom = _build_dom(html)
            full_vis = dom.root.visible_text()
            if name not in full_vis:
                return False, f"line_item_name_missing:{item.get('sku') or item.get('product_id') or 'item'}"
            row_tags = {"tr", "li", "div", "p", "section"}
            matching_rows = [
                n
                for n in dom.all_nodes
                if not n.is_hidden and n.tag in row_tags and name in n.visible_text()
            ]
            # Prefer innermost row containing the line item name + amount
            matching_ids = {id(n) for n in matching_rows}
            minimal_rows = [
                n
                for n in matching_rows
                if not any(
                    id(ch) in matching_ids
                    or any(id(desc) in matching_ids for desc in ch.children)
                    for ch in n.children
                )
            ]
            for row in (minimal_rows or matching_rows):
                rtxt = row.visible_text()
                seg_txt = row.visible_segmented_text()
                qty_cleaned = re.sub(r"(?:×|\bx)\s*\d+\b", " | ", seg_txt, flags=re.I)
                cents = _extract_money_cents(qty_cleaned, allow_bare_integers=False)
                if not cents:
                    cents = _extract_money_cents(qty_cleaned, allow_bare_integers=True)
                if any(abs(c - exp_cents) <= 1 for c in cents):
                    if qty > 1 and not re.search(rf"\b{qty}\b|×\s*{qty}|x\s*{qty}", rtxt, re.I):
                        continue
                    cur_tokens = _text_explicit_currencies(rtxt, row.visible_currencies())
                    if _currency_matches(currency, cur_tokens):
                        return True, ""
            return False, f"line_item_total_missing:{item.get('sku') or item.get('product_id') or 'item'}"

        def _norm_text(s: str) -> str:
            return " ".join(
                str(s or "").lower().replace("–", "-").replace("—", "-").split()
            )

        if "included_files" in rt_res and php_blobs:
            _inc_files = [str(x).lower() for x in (rt_res.get("included_files") or ())]
            if not any(x.endswith(".php") for x in _inc_files):
                issues.append("no_workspace_code_executed")
                remediation_hints.append("Ingen arbetsyte-PHP kördes i sandlådan — koppla in koden via functions.php eller ta bort död kod.")

        if int(fixture.get("reload_count") or 1) > 1 and "reload_identical" in rt_res:
            if rt_res.get("reload_identical") is not True:
                issues.append("reload_not_idempotent")
                remediation_hints.append("Tacksidan renderade olika HTML vid omladdning — gör renderingen idempotent.")

        # On invalid order key / missing order / wrong logged-in customer, ensure no order data is leaked
        if is_denied_scenario:
            leaked_item = any(
                str(it.get("name") or "") in body_html
                for it in (fixture.get("line_items") or [])
                if str(it.get("name") or "").strip()
            )
            _leak_tokens = [
                str(fixture.get("customer_email") or ""),
                str(fixture.get("order_number") or ""),
                str(fixture.get("customer_phone") or ""),
            ]
            if _money_present(float(fixture.get("total") or 0.0)) and float(fixture.get("total") or 0.0) > 0:
                _leak_tokens.append("__total__")
            leaked = leaked_item or any(
                (tok == "__total__" and _money_present(float(fixture.get("total") or 0.0)))
                or (tok and tok in body_html)
                for tok in _leak_tokens
            )
            if leaked:
                if fixture.get("wrong_customer"):
                    issues.append("wrong_customer_order_exposed")
                    remediation_hints.append("Kontrollera $order->get_customer_id() === get_current_user_id() innan orderdetaljer visas för inloggad kund.")
                else:
                    issues.append("invalid_order_key_pii_exposed")
                    remediation_hints.append("Skydda tacksidan med $order->key_is_valid() så inga order-/kunddetaljer visas vid ogiltig nyckel.")
            if fixture.get("valid_order_key") is False and not fixture.get("missing_order"):
                if _strict_order_truth and php_blobs and not (_read_ops & {"key_is_valid", "get_order_key"}):
                    issues.append("invalid_order_key_guard_not_executed")
                    remediation_hints.append("Renderingen anropade aldrig $order->key_is_valid() / get_order_key() — statisk HTML utan nyckelkontroll nekas.")
            if fixture.get("wrong_customer"):
                if _strict_order_truth and php_blobs and not (_read_ops & {"get_customer_id", "get_user_id"}):
                    issues.append("customer_ownership_guard_not_executed")
                    remediation_hints.append("Renderingen kontrollerade aldrig orderägaren ($order->get_customer_id()).")
            if 'data-conversion-state="paid"' in body_html:
                issues.append("paid_conversion_emitted_for_unpaid_order")
        elif order_st in {"failed", "cancelled", "refunded"}:
            if not re.search(
                r"failed|misslyck|mislykk|feilet|feilende|fejlet|avbrutt|annulleret|betalning.*miss|betaling.*mislykk|payment.*fail|fullf[øo]rt|gennemf[øo]rt|pr[øo]v ig(?:j)?en|kunde inte|kunne ikke|inte bekr|ikke bekreft|betalningen|betalingen",
                body_html,
                re.I,
            ):
                issues.append(f"unhandled_{order_st}_order_status")
            if _strict_order_truth and php_blobs and not (_read_ops & {"is_paid", "has_status", "get_status"}):
                issues.append("order_status_guard_not_executed")
                remediation_hints.append("Renderingen kontrollerade aldrig orderstatus ($order->is_paid()/has_status()).")
            if 'data-conversion-state="paid"' in body_html:
                issues.append("paid_conversion_emitted_for_unpaid_order")
        else:
            if _strict_order_truth:
                _links_tmp = _GuideLinks()
                _links_tmp.feed(body_html)
                _links_tmp.close()
                _hrefs = "\n".join(_links_tmp.destinations).lower()
                _fitems = [it for it in (fixture.get("line_items") or ()) if isinstance(it, Mapping)]
                _body_unescaped = html_lib.unescape(body_html)
                _all_names = bool(_fitems) and all(
                    str(it.get("name") or "") in _body_unescaped
                    for it in _fitems
                    if str(it.get("name") or "")
                )
                _total_ok = _money_present(float(fixture.get("total") or 0.0))
                _norm_html = _norm_text(body_html)
                _delivery_frag = _norm_text(
                    str(fixture.get("estimated_delivery") or "").split("(")[0]
                )
                _ship_frag = _norm_text(str(fixture.get("shipping_method") or "").split("(")[0])
                _guides_ok = True
                _guide_items = [
                    it
                    for it in _fitems
                    if str(it.get("guide_url") or it.get("guide_slug") or "").strip()
                ]
                def _guide_matches(it: Mapping[str, Any]) -> bool:
                    g_url = str(it.get("guide_url") or "").strip().lower()
                    if g_url:
                        return g_url in _hrefs
                    slug = str(it.get("guide_slug") or "").strip().lower()
                    if not slug:
                        return False
                    tokens = [tok for tok in slug.split("-") if tok]
                    candidates = {slug, slug.replace("-", "/")}
                    for ti in range(len(tokens)):
                        candidates.add("/".join(tokens[ti:]))
                    return any(c and c in _hrefs for c in candidates)

                if _guide_items:
                    _guides_ok = all(_guide_matches(it) for it in _guide_items)
                else:
                    _guides_ok = bool(re.search(r"guide|montering|install|video", body_html, re.I)) and "<a" in body_html.lower()
                _catalog_names = {
                    int(prod.get("id") or prod.get("product_id") or 0): str(prod.get("name") or "")
                    for prod in (catalog_products or ())
                    if isinstance(prod, Mapping)
                }
                _acc_ok = True
                for it in _fitems:
                    _accs = [str(a) for a in (it.get("accessories") or ()) if str(a).strip()]
                    _related_names = [
                        _catalog_names.get(int(rid) or 0, "")
                        for rid in list(it.get("cross_sell_ids") or ()) + list(it.get("upsell_ids") or ())
                    ]
                    _related_names = [n for n in _related_names if n]
                    if _accs:
                        if not all(a in _body_unescaped for a in _accs) and not any(
                            n in _body_unescaped for n in _related_names
                        ) and not (
                            "get_items" in _read_ops
                            and re.search(r"tilbeh[øo]r|tillbeh[öo]r|accessor|upsell", body_html, re.I)
                        ):
                            _acc_ok = False
                    elif _related_names:
                        if not any(n in body_html for n in _related_names):
                            _acc_ok = False
                    else:
                        _acc_ok = bool(
                            re.search(r"tilbeh[øo]r|tillbeh[öo]r|accessor|upsell", body_html, re.I)
                        )
                        if not _acc_ok:
                            break
                sections_present = {
                    "purchased_items": bool(_all_names and (_total_ok or "get_items" in _read_ops)),
                    "estimated_delivery": bool(
                        (_delivery_frag and _delivery_frag in _norm_html)
                        or (_ship_frag and _ship_frag in _norm_html)
                        or (
                            re.search(r"delivery|levering|leverans|frakt|virkedag|hverdag|vardag", body_html, re.I)
                            and (
                                any(
                                    tok in _norm_html
                                    for tok in (_delivery_frag + " " + _ship_frag).split()
                                    if len(tok) >= 5
                                )
                                or bool(
                                    re.search(
                                        r"\b\d+\s*[–-]\s*\d+\s*(?:hverdage?|virkedage?r?|vardagar?|dage?r?|business\s+days?)\b",
                                        body_html,
                                        re.I,
                                    )
                                )
                            )
                        )
                    ),
                    "installation_guides": bool(_guides_ok),
                    "accessories_upsells": bool(_acc_ok),
                    "support_cta": bool(
                        re.search(r"support|kontakt|azom-ty-support", body_html, re.I)
                        and "<a" in body_html.lower()
                    ),
                }
            else:
                sections_present = {
                    "purchased_items": bool(re.search(r"azom-ty-items|order-confirmation-totals|CarPlay|<ul>", body_html, re.I)),
                    "estimated_delivery": bool(re.search(r"delivery|levering|leverans|frakt|PostNord|virkedag", body_html, re.I)),
                    "installation_guides": bool(re.search(r"guide|montering|install|video|azom-ty-guides", body_html, re.I)),
                    "accessories_upsells": bool(re.search(r"tilbeh[øo]r|tillbeh[öo]r|accessor|upsell|azom-ty-accessories", body_html, re.I)),
                    "support_cta": bool(re.search(r"support|kontakt|azom-ty-support", body_html, re.I)),
                }
            if _strict_order_truth and php_blobs and "get_items" not in _read_ops:
                issues.append("order_items_not_read")
                remediation_hints.append("Renderingen läste aldrig $order->get_items() — hårdkodad HTML utan orderdata nekas.")
            paid_marker_count = len(re.findall(r'data-conversion-state\s*=\s*["\']paid["\']', body_html, re.I))
            if paid_marker_count > 1:
                duplicate_purchase_events = paid_marker_count - 1
                issues.append("duplicate_paid_conversion_markers")
                remediation_hints.append("Tacksidan renderade flera betalda konverteringsmarkörer — ta bort dubbletter.")
            if order_st in {"pending", "on-hold"} and paid_marker_count > 0:
                issues.append("paid_conversion_emitted_for_pending_order")
                purchase_tracking_events = paid_marker_count
            elif is_paid and paid_marker_count == 1:
                purchase_tracking_events = 1

            # Verify per-item guide URLs & ensure disallowed unrelated guides never leak into B-only order
            links = _GuideLinks()
            links.feed(body_html)
            links.close()
            for dis_url in (fixture.get("disallowed_guide_urls") or ()):
                du = str(dis_url or "").strip()
                if du and (du in body_html or du in links.destinations):
                    issues.append("leaked_unrelated_product_guide")
                    remediation_hints.append(f"Guidelänk från orelaterad produkt ({du}) läckte in i fel order.")
            if require_all_sections:
                for it in (fixture.get("line_items") or ()):
                    if not isinstance(it, Mapping):
                        continue
                    g_url = str(
                        it.get("guide_url")
                        or (it.get("meta") or {}).get("guide_url")
                        or ""
                    ).strip()
                    if g_url and g_url not in links.destinations:
                        issues.append(f"missing_item_specific_guide:{it.get('sku') or it.get('product_id') or 'item'}")
                        remediation_hints.append(f"Orderradens installationsguide saknas i HTML-utdatan ({g_url}).")

        if order_st == "pending" and 'data-conversion-state="paid"' not in body_html and not is_paid:
            purchase_tracking_events = 0
        elif is_paid and fixture.get("valid_order_key", True) and not issues:
            purchase_tracking_events = 1

        # Also validate missing sections & pricing/image fidelity against ACTUAL rendered output for paid/normal orders
        if not is_denied_scenario and order_st not in {"failed", "cancelled", "refunded"}:
            missing_sections = [k for k, present in sections_present.items() if not present]
            if require_all_sections and missing_sections:
                issues.append(f"missing_sections:{','.join(missing_sections)}")
                remediation_hints.append(f"Faktisk PHP-utdata saknar sektioner: {', '.join(missing_sections)}.")
            _fitems_chk = [it for it in (fixture.get("line_items") or ()) if isinstance(it, Mapping)]
            _cur_str = str(fixture.get("currency") or "")
            _pricing_evidence: dict[str, Any] = {
                "totals_consistent": bool(totals_consistent),
                "scoped": True,
                "line_items": [],
                "totals_block_found": False,
            }
            _core_or_block_rendered = bool(
                rt_res.get("woo_core_order_details_rendered") or rt_res.get("executed_blocks")
            )
            _has_template = bool(has_classic_ty or has_block_ty or _core_or_block_rendered)
            _vis_dom = _build_dom(body_html)
            _grand_nodes_pre, _ = _grand_total_nodes(_vis_dom)
            _grand_present = bool(_grand_nodes_pre)
            _skip_pricing = not _has_template and not _grand_present
            if _skip_pricing:
                # Hook-only workspace without pricing rendering: Woo core/theme
                # owns totals in production, so sandbox cannot verify pricing.
                # Defer to staging instead of failing the workspace for prices
                # outside its control. Template workspaces are always strict,
                # as is any workspace whose output contains a grand-total block.
                pricing_verified = None
                pricing_evidence = {
                    "reason": "hook_only_no_pricing_rendered",
                    "scoped": True,
                    "totals_consistent": bool(totals_consistent),
                    "has_template": False,
                }
            else:
                _item_prices_ok = True
                for _it in _fitems_chk:
                    _ok, _code = _line_item_scoped_ok(_it, body_html, currency=_cur_str)
                    _pricing_evidence["line_items"].append(
                        {
                            "sku": str(_it.get("sku") or _it.get("product_id") or ""),
                            "name_present": _code.startswith("line_item_total_missing") or _ok,
                            "amount_scoped_ok": bool(_ok),
                            "issue": "" if _ok else _code,
                        }
                    )
                    if not _ok:
                        _item_prices_ok = False
                        issues.append(_code)
                        remediation_hints.append(
                            "Rendera varje orderrad med produktnamn, antal och radsumma i samma synliga block."
                        )
                _expected_total = float(fixture.get("total") or 0.0)
                _grand_total_ok, _grand_code, _grand_meta = _scoped_total_check(
                    _expected_total, body_html, currency=_cur_str
                )
                _pricing_evidence["totals_block_found"] = _grand_code != "totals_block_missing"
                _pricing_evidence["grand_total_scoped_ok"] = bool(_grand_total_ok)
                _pricing_evidence["grand_total_issue"] = "" if _grand_total_ok else _grand_code
                _pricing_evidence["expected_total"] = _expected_total
                _pricing_evidence.update(_grand_meta)
                if not _grand_total_ok:
                    issues.append(_grand_code or "totals_mismatch")
                    remediation_hints.append(
                        "Rendera totalsumman synligt i ett märkt totalblock (t.ex. Totalt/order-total) utan dolda eller motstridiga belopp."
                    )
                _disc_val = float(fixture.get("discount_total") or 0.0)
                _ship_val = float(fixture.get("shipping_total") or 0.0)
                _tax_val = float(fixture.get("tax_total") or 0.0)
                _disc_ok = _breakdown_amount_ok("discount", _disc_val, body_html, currency=_cur_str)
                _ship_ok = _breakdown_amount_ok("shipping", _ship_val, body_html, currency=_cur_str)
                _tax_ok = _breakdown_amount_ok("tax", _tax_val, body_html, currency=_cur_str)
                _pricing_evidence.update(
                    {
                        "discount_scoped_ok": bool(_disc_ok),
                        "shipping_scoped_ok": bool(_ship_ok),
                        "tax_scoped_ok": bool(_tax_ok),
                    }
                )
                if not _disc_ok:
                    issues.append("discount_total_not_rendered")
                if not _ship_ok:
                    issues.append("shipping_total_not_rendered")
                if not _tax_ok:
                    issues.append("tax_total_not_rendered")
                pricing_verified = bool(
                    totals_consistent and _item_prices_ok and _grand_total_ok and _disc_ok and _ship_ok and _tax_ok
                )
                if not totals_consistent:
                    _pricing_evidence["issue"] = "order_totals_mismatch"
                pricing_evidence = dict(_pricing_evidence)
            if _fitems_chk:
                if fixture.get("missing_image") or any(
                    not str(it.get("image_url") or "").strip() and int(it.get("image_id") or 0) <= 0
                    for it in _fitems_chk
                ):
                    images_verified = False
                    image_issues.append("missing_product_image_data")
                else:
                    expected_urls = [str(it.get("image_url") or "").strip() for it in _fitems_chk if str(it.get("image_url") or "").strip()]
                    images_verified = bool("<img" in body_html.lower() and (not expected_urls or all(u in body_html for u in expected_urls)))
                    if not images_verified:
                        image_issues.append("product_images_not_rendered")
        else:
            missing_sections = []
    else:
        # Static precheck ONLY — NEVER pretend PHP rendered HTML!
        evidence_class = "static_precheck"
        if rt_res.get("availability") == "error":
            err_msg = str(rt_res.get("stderr_excerpt") or rt_res.get("reason") or "php_runtime_error")[:200]
            issues.append("php_runtime_error")
            php_errors.append({"severity": "E_ERROR", "message": err_msg, "file": "", "line": 0})
            remediation_hints.append(f"PHP-körning avbröts med fel: {err_msg}")
        else:
            remediation_hints.append("PHP-sandlåda (AZOM_WP_SANDBOX=1) kördes inte — endast statisk förkontroll utförd.")
        if rt_res.get("reason") == "sandbox_policy_violation":
            issues.append("sandbox_policy_violation")
            remediation_hints.append(
                "Ta bort förbjudna funktionsanrop (shell, nätverk, filskrivning, eval) ur arbetsytans PHP."
            )
        # Still inspect static guards cleanly for remediation hints
        has_key_guard = bool(
            re.search(r"key_is_valid|woocommerce_order_received_verify_known_shoppers|woocommerce_order_confirmation", joined_php, re.I)
        ) or (has_block_ty and not has_classic_ty and "woocommerce/order-confirmation-status" in all_markup and not joined_php.strip())
        if fixture.get("valid_order_key") is False and not has_key_guard:
            issues.append("invalid_order_key_pii_exposed")
        has_status_guard = bool(
            re.search(r"is_paid\s*\(|has_status\s*\(|get_status\s*\(\)", joined_php, re.I)
        ) or (has_block_ty and "woocommerce/order-confirmation-status" in all_markup and not joined_php.strip())
        if order_st in {"failed", "pending"} and not has_status_guard and joined_php.strip():
            issues.append(f"unhandled_{order_st}_order_status")
        if detect_order_mutations(joined_php):
            order_mutated = True
            issues.append("order_mutation_during_render")
        missing_sections = [
            k
            for k, pat in (
                ("purchased_items", r"get_items\s*\(|order-details|azom-ty-items|order-confirmation-totals"),
                ("estimated_delivery", r"delivery|levering|leverans|frakt|azom-ty-delivery|order-confirmation-shipping"),
                ("installation_guides", r"guide|montering|install|azom-ty-guides"),
                ("accessories_upsells", r"tilbeh[øo]r|tillbeh[öo]r|accessor|upsell|cross.?sell|azom-ty-accessories"),
                ("support_cta", r"support|kontakt|hj[äa]lp|azom-ty-support"),
            )
            if not re.search(pat, all_markup, re.I)
        ]
        if require_all_sections and missing_sections:
            issues.append(f"missing_sections:{','.join(missing_sections)}")
        if rt_res.get("availability") != "error":
            issues.append("runtime_unavailable")

    pii_leaks = detect_pii_kinds(body_html) if body_html else []
    if pii_leaks:
        issues.extend(f"rendered_pii_leak:{k}" for k in pii_leaks)

    issues = list(dict.fromkeys(issues))
    remediation_hints = list(dict.fromkeys(remediation_hints))

    assertions: list[dict[str, Any]] = []
    if runtime_executed:
        assertions.extend(
            [
                {
                    "id": "confirmation_rendered_non_empty",
                    "label": "Orderbekräftelse renderar icke-tom HTML",
                    "expected": True,
                    "actual": "empty_rendered_confirmation_output" not in issues and bool(body_html.strip()),
                    "passed": "empty_rendered_confirmation_output" not in issues and bool(body_html.strip()),
                },
                {
                    "id": "confirmation_zero_order_mutations",
                    "label": "Inga ordermutationer under rendering",
                    "expected": False,
                    "actual": order_mutated,
                    "passed": not order_mutated,
                },
                {
                    "id": "confirmation_single_paid_marker",
                    "label": "Högst en betald konverteringsmarkör",
                    "expected": 0,
                    "actual": duplicate_purchase_events,
                    "passed": duplicate_purchase_events == 0 and "duplicate_paid_conversion_markers" not in issues,
                },
                {
                    "id": "confirmation_scenario_checks",
                    "label": f"Scenario {scenario} utan avvikelser",
                    "expected": [],
                    "actual": issues,
                    "passed": len(issues) == 0,
                },
            ]
        )
        for ra in (rt_res.get("assertions") or ()):
            if isinstance(ra, Mapping):
                assertions.append(dict(ra))
    assertions_executed = len(assertions)

    static_precheck_passed = not any(
        i for i in issues if i != "runtime_unavailable"
    )
    if runtime_executed:
        passed = len(issues) == 0 and assertions_executed > 0 and all(bool(a.get("passed")) for a in assertions)
        status = "passed" if passed else "failed"
        functional_approval = "approved" if passed else "failed"
        runtime_verified = True
        exec_status = "passed" if passed else "failed"
        ev_source = "php_sandbox_runtime"
    else:
        runtime_verified = False
        functional_approval = "blocked_runtime_unavailable" if static_precheck_passed else "failed"
        status = "unverified_runtime_unavailable" if static_precheck_passed else "failed"
        passed = bool(allow_static_only and static_precheck_passed)
        exec_status = "unavailable"
        ev_source = "static_fallback"

    renderer_kind = "block" if has_block_ty and not has_classic_ty else ("classic" if has_classic_ty else "classic_hooks")
    shared = build_shared_evidence_record(
        surface="order_confirmation",
        renderer=renderer_kind,
        fixture_ids=[scenario, str(fixture.get("order_id") or "")],
        execution_status=exec_status,
        evidence_source=ev_source,
        hook_trace=rt_res.get("executed_hooks") or (),
        block_trace=["templates/order-confirmation.html"] if has_block_ty else (),
        assertions=assertions,
        assertions_executed=assertions_executed,
        coverage={"sections_present": dict(sections_present), "totals_consistent": totals_consistent},
        failure_class=issues[0] if issues else ("" if exec_status == "passed" else exec_status),
    )

    out = {
        "ok": True,
        "status": status,
        "scenario": scenario,
        "passed": passed,
        "runtime_executed": runtime_executed,
        "runtime_verified": runtime_verified,
        "static_precheck_passed": static_precheck_passed,
        "evidence_class": evidence_class,
        "functional_approval": functional_approval,
        "viewport": viewport,
        "order_status": order_st,
        "is_guest": bool(fixture.get("is_guest")),
        "valid_order_key": bool(fixture.get("valid_order_key", True)),
        "thankyou_hook_executed": thankyou_hook_executed,
        "thankyou_order_id_arg_ok": thankyou_order_id_ok,
        "block_template_valid": block_valid,
        "order_mutated_during_render": order_mutated,
        "order_mutations": order_mutations,
        "purchase_tracking_events": purchase_tracking_events,
        "duplicate_purchase_events": duplicate_purchase_events,
        "totals_consistent": totals_consistent,
        "sections_present": sections_present,
        "missing_sections": missing_sections,
        "mobile_responsive_ok": not any("mobile" in i or "fixed_width" in i for i in issues),
        "pricing_verified": pricing_verified,
        "pricing_evidence": pricing_evidence,
        "images_verified": images_verified,
        "image_issues": image_issues,
        "currency": str(fixture.get("currency") or "NOK"),
        "locale": str(fixture.get("locale") or "nb_NO"),
        "php_errors": php_errors[:10],
        "static_findings": static_findings[:20],
        "inherited_static_findings": inherited_static_findings[:20],
        "pii_leaks": pii_leaks,
        "issues": issues,
        "remediation_hints": remediation_hints,
        "disarmed_side_effects": {"payments": True, "emails": True, "live_tracking": True},
        "rendered_html": body_html,
        "rendered_sha256": hashlib.sha256(body_html.encode("utf-8")).hexdigest() if body_html else "",
    }
    out.update(shared)
    return out


def run_purchase_flow_matrix(
    workspace_files: Mapping[str, str],
    *,
    scenarios: Iterable[str] | None = None,
    currency: str = "NOK",
    locale: str = "nb_NO",
    catalog_items: Iterable[Mapping[str, Any]] | None = None,
    require_all_sections: bool = False,
    runtime_executor: Any = None,
    allow_static_only: bool = False,
    file_sources: Mapping[str, str] | None = None,
    include_extended: bool = False,
) -> dict[str, Any]:
    """Execute the isolated 10-scenario synthetic WooCommerce purchase-flow suite."""
    if scenarios is None:
        chosen = list(ALL_PURCHASE_FLOW_SCENARIOS)
        if include_extended:
            chosen.extend(sc for sc in EXTENDED_PURCHASE_FLOW_SCENARIOS if sc not in chosen)
    else:
        chosen = []
        for raw_sc in scenarios:
            low = str(raw_sc or "").strip().lower().replace("-", "_")
            if low == "all":
                chosen = list(ALL_PURCHASE_FLOW_SCENARIOS)
                if include_extended:
                    chosen.extend(sc for sc in EXTENDED_PURCHASE_FLOW_SCENARIOS if sc not in chosen)
                break
            mapped = _SCENARIO_ALIASES.get(low, low)
            if mapped not in (*ALL_PURCHASE_FLOW_SCENARIOS, *EXTENDED_PURCHASE_FLOW_SCENARIOS):
                raise ValueError(f"Unsupported scenario: {raw_sc!r}")
            if mapped not in chosen:
                chosen.append(mapped)
        if not chosen:
            chosen = list(ALL_PURCHASE_FLOW_SCENARIOS)

    scenario_results: list[dict[str, Any]] = []
    failed_scenarios: list[str] = []
    hints: list[str] = []
    php_errors_all: list[dict[str, Any]] = []
    seen_php_err_keys: set[tuple[str, str, int]] = set()
    any_runtime = False
    all_runtime = True
    all_static_ok = True

    for sc in chosen:
        fixture = build_synthetic_order_fixture(
            sc,
            currency=currency,
            locale=locale,
            catalog_items=catalog_items,
        )
        res = render_order_confirmation_sandbox(
            workspace_files,
            fixture,
            viewport="both",
            require_all_sections=require_all_sections,
            runtime_executor=runtime_executor,
            catalog_products=catalog_items,
            allow_static_only=allow_static_only,
            file_sources=file_sources,
        )
        if res.get("runtime_executed"):
            any_runtime = True
        else:
            all_runtime = False
        if not res.get("static_precheck_passed"):
            all_static_ok = False
        for err in res.get("php_errors") or ():
            if isinstance(err, Mapping):
                ek = (str(err.get("message") or ""), str(err.get("file") or ""), int(err.get("line") or 0))
                if ek not in seen_php_err_keys:
                    seen_php_err_keys.add(ek)
                    php_errors_all.append(dict(err))
        row = {k: v for k, v in res.items() if k != "rendered_html"}
        scenario_results.append(row)
        if not res["passed"]:
            failed_scenarios.append(sc)
        for h in res.get("remediation_hints") or ():
            if h not in hints:
                hints.append(h)

    passed_count = len(chosen) - len(failed_scenarios)
    all_passed = len(failed_scenarios) == 0
    runtime_verified = any_runtime and all_runtime
    missing_required_scenarios = [sc for sc in ALL_PURCHASE_FLOW_SCENARIOS if sc not in chosen]
    is_diagnostic_subset = len(missing_required_scenarios) > 0
    full_matrix_verified = bool(all_passed and runtime_verified and not is_diagnostic_subset)
    if not runtime_verified:
        functional_approval = "blocked_runtime_unavailable" if all_static_ok else "failed"
        status = "unverified_runtime_unavailable" if all_static_ok else "failed"
        evidence_class = "static_precheck"
    elif is_diagnostic_subset:
        functional_approval = "diagnostic_subset_only" if all_passed else "failed"
        status = "diagnostic_subset" if all_passed else "failed"
        evidence_class = "runtime_execution"
    else:
        functional_approval = "approved" if all_passed else "failed"
        status = "passed" if all_passed else "failed"
        evidence_class = "runtime_execution"

    passed_required = sum(
        1
        for r in scenario_results
        if r.get("scenario") in ALL_PURCHASE_FLOW_SCENARIOS and r.get("passed")
    )
    all_assertions: list[dict[str, Any]] = []
    for row in scenario_results:
        for a in (row.get("assertions") or ()):
            if isinstance(a, Mapping):
                all_assertions.append({**dict(a), "scenario": row.get("scenario")})

    # Optional A+B vs B-only per-item guide URL isolation check when catalog has >=2 distinct guide URLs
    cat_list = [dict(c) for c in (catalog_items or ()) if isinstance(c, Mapping)]
    guided_items = [
        c
        for c in cat_list
        if str(c.get("guide_url") or (c.get("meta") or {}).get("guide_url") or "").strip()
    ]
    guide_isolation_verified: bool | None = None
    if len(guided_items) >= 2 and runtime_verified:
        item_a, item_b = guided_items[0], guided_items[1]
        guide_a = str(item_a.get("guide_url") or (item_a.get("meta") or {}).get("guide_url") or "").strip()
        guide_b = str(item_b.get("guide_url") or (item_b.get("meta") or {}).get("guide_url") or "").strip()
        b_only_fix = build_synthetic_order_fixture(
            "paid_order",
            currency=currency,
            locale=locale,
            catalog_items=[item_b],
        )
        b_only_fix["disallowed_guide_urls"] = [guide_a] if guide_a and guide_a != guide_b else []
        b_res = render_order_confirmation_sandbox(
            workspace_files,
            b_only_fix,
            viewport="both",
            require_all_sections=require_all_sections,
            runtime_executor=runtime_executor,
            catalog_products=cat_list,
            allow_static_only=allow_static_only,
        )
        b_ok = bool(
            guide_a != guide_b and require_all_sections
            and b_res.get("runtime_verified") and b_res.get("passed")
        )
        guide_isolation_verified = b_ok
        all_assertions.append(
            {
                "id": "b_only_order_guide_isolation",
                "label": "B-only order shows only B guide and never leaks guide A",
                "expected": True,
                "actual": b_ok,
                "passed": b_ok,
                "scenario": "b_only_guide_isolation",
            }
        )
        if not b_ok:
            all_passed = False
            full_matrix_verified = False
            functional_approval = "failed"
            status = "failed"
            if "guide_isolation_b_only" not in failed_scenarios:
                failed_scenarios.append("guide_isolation_b_only")
            for bi in b_res.get("issues") or ():
                if bi not in hints:
                    hints.append(str(bi))

    assertions_executed = len(all_assertions)
    exec_status = (
        "unavailable"
        if not runtime_verified
        else ("passed" if (all_passed and assertions_executed > 0) else ("partial" if is_diagnostic_subset and all_passed else "failed"))
    )
    root_cause_token = ""
    if php_errors_all:
        first_msg = str(php_errors_all[0].get("message") or "php_runtime_error")
        root_cause_token = f"php_runtime_error:{first_msg[:96]}"
    elif failed_scenarios:
        first_fail_row = next((r for r in scenario_results if not r.get("passed")), {})
        first_issues = [str(i) for i in (first_fail_row.get("issues") or ()) if str(i).strip()]
        root_cause_token = first_issues[0] if first_issues else failed_scenarios[0]
    elif exec_status != "passed":
        root_cause_token = exec_status
    shared = build_shared_evidence_record(
        surface="purchase_flow",
        renderer=str(scenario_results[0].get("renderer") or "classic") if scenario_results else "classic",
        fixture_ids=chosen,
        execution_status=exec_status,
        evidence_source="php_sandbox_runtime" if runtime_verified else "static_fallback",
        hook_trace=scenario_results[0].get("hook_trace") or () if scenario_results else (),
        block_trace=scenario_results[0].get("block_trace") or () if scenario_results else (),
        assertions=all_assertions,
        assertions_executed=assertions_executed,
        coverage={"scenario_coverage_ratio": f"{passed_required}/{len(ALL_PURCHASE_FLOW_SCENARIOS)}", "guide_isolation_verified": guide_isolation_verified},
        failure_class="" if exec_status == "passed" else root_cause_token,
    )
    out = {
        "ok": True,
        "status": status,
        "passed": all_passed and (runtime_verified or allow_static_only) and assertions_executed > 0 if runtime_verified else (all_passed and allow_static_only),
        "runtime_verified": runtime_verified,
        "runtime_executed": runtime_verified,
        "static_precheck_passed": all_static_ok,
        "evidence_class": evidence_class,
        "functional_approval": functional_approval,
        "functional_approval_eligible": full_matrix_verified,
        "is_diagnostic_subset": is_diagnostic_subset,
        "full_matrix_verified": full_matrix_verified,
        "required_scenarios": list(ALL_PURCHASE_FLOW_SCENARIOS),
        "missing_required_scenarios": missing_required_scenarios,
        "scenario_coverage_ratio": f"{passed_required}/{len(ALL_PURCHASE_FLOW_SCENARIOS)}",
        "guide_isolation_verified": guide_isolation_verified,
        "passed_count": passed_count,
        "total_count": len(chosen),
        "failed_scenarios": failed_scenarios,
        "scenario_results": scenario_results,
        "php_errors": php_errors_all[:10],
        "root_cause": root_cause_token,
        "reason": root_cause_token,
        "currency": str(currency or "NOK").strip().upper()[:6],
        "locale": str(locale or "nb_NO").strip()[:16],
        "remediation_hints": hints,
        "disarmed_side_effects": {"payments": True, "emails": True, "live_tracking": True},
    }
    out.update(shared)
    return out


_UNSUPPORTED_GATEWAY_OR_BUILDER_RE = re.compile(
    r"(?:wc_blocks_register_checkout_extension|elementor/widgets/register|et_builder_ready|"
    r"woocommerce_stripe_payment_request|klarna_payments_api|"
    r"klarna|vipps|funnelkit|elementor|et_pb_|divi_builder|wc_blocks|"
    r"woocommerce/blocks|register_block_type|__experimental_woocommerce|"
    r"wp-blocks|blocks\.register)",
    re.I,
)


def _run_surface_php(
    workspace_files: Mapping[str, str],
    *,
    mode: str,
    payload: Mapping[str, Any],
    component_kind: str = "theme",
    component_slug: str = "azom-child",
    runtime_executor: Any = None,
) -> tuple[dict[str, str], list[str], dict[str, Any], list[str]]:
    norm_files = {rel.strip().replace("\\", "/"): txt for rel, txt in iter_source_files(workspace_files)}
    wired_lower, unwired_inc = _resolve_wired_files({k.lower(): v for k, v in norm_files.items()})
    wired_files = {
        rel: txt for rel, txt in norm_files.items() if rel.lower() in wired_lower or not rel.lower().endswith(".php")
    }
    joined_wired = "\n".join(wired_files.values())
    unsupported: list[str] = [m.group(0) for m in _UNSUPPORTED_GATEWAY_OR_BUILDER_RE.finditer(joined_wired)]

    rt_res: dict[str, Any] = {}
    if callable(runtime_executor):
        out = runtime_executor(norm_files, mode=mode, payload=dict(payload))
        if isinstance(out, Mapping):
            rt_res = dict(out)
    else:
        from ecom_ops.integrations.wp import woo_runtime as _woo_rt

        rt_res = _woo_rt.execute_woo_php_runtime(
            norm_files,
            mode=mode,
            component_kind=component_kind,
            component_slug=component_slug,
            payload=dict(payload),
        )
    if isinstance(rt_res, Mapping) and rt_res.get("runtime_executed") and "included_files" in rt_res:
        _inc = [str(x).lower() for x in (rt_res.get("included_files") or ())]
        _has_php = any(k.lower().endswith(".php") for k in norm_files)
        if _has_php and not any(x.endswith(".php") for x in _inc):
            unsupported.append("no_workspace_code_executed")
    return norm_files, unwired_inc, rt_res, list(dict.fromkeys(unsupported))


def run_cart_flow_sandbox(
    workspace_files: Mapping[str, str],
    *,
    cart_items: Iterable[Mapping[str, Any]] | None = None,
    coupon_code: str = "AZOM10",
    coupon_percent: float = 10.0,
    shipping_method: str = "flat_rate",
    shipping_cost: float = 100.0,
    tax_rate: float = 0.25,
    break_quantity_recalc: bool = False,
    component_kind: str = "theme",
    component_slug: str = "azom-child",
    runtime_executor: Any = None,
) -> dict[str, Any]:
    """Execute isolated WooCommerce cart flow verification in PHP sandbox."""
    items_list = [dict(it) for it in (cart_items or ()) if isinstance(it, Mapping)] or [
        {"id": 501, "name": "CarPlay Volvo", "sku": "AZ-V1", "price": "1000", "in_stock": True},
        {"id": 502, "name": "CarPlay Kabel", "sku": "AZ-K2", "price": "250", "in_stock": True},
    ]
    payload: dict[str, Any] = {
        "cart_items": items_list,
        "coupon_code": str(coupon_code or "AZOM10"),
        "coupon_percent": float(coupon_percent),
        "shipping_method": str(shipping_method or "flat_rate"),
        "shipping_cost": float(shipping_cost),
        "tax_rate": float(tax_rate),
    }
    if break_quantity_recalc:
        payload["break_quantity_recalc"] = True

    _norm_files, unwired_inc, rt_res, unsupported = _run_surface_php(
        workspace_files,
        mode="cart_flow",
        payload=payload,
        component_kind=component_kind,
        component_slug=component_slug,
        runtime_executor=runtime_executor,
    )
    issues: list[str] = []
    hints: list[str] = []
    if unwired_inc:
        issues.append(f"unwired_module:{','.join(unwired_inc[:3])}")
        hints.append(f"Laddas ej via functions.php: {', '.join(unwired_inc[:3])}")
    if unsupported:
        issues.append(f"unsupported_runtime_model:{','.join(unsupported[:2])}")
        hints.append("Tredjepartsblock/betalmodell kan inte emuleras i PHP-sandlåda — kräver staging-kontroll.")

    rt_exec = bool(rt_res.get("runtime_executed"))
    assertions = [dict(a) for a in (rt_res.get("assertions") or ()) if isinstance(a, Mapping)]
    rendered_html = str(rt_res.get("rendered_html") or "")
    cart_math = dict(rt_res.get("cart_math") or {}) if isinstance(rt_res.get("cart_math"), Mapping) else {}

    if not rt_exec:
        issues.append(str(rt_res.get("reason") or "runtime_unavailable"))
        exec_status = "unavailable"
    elif unsupported:
        exec_status = "unavailable"
    else:
        if rt_res.get("php_errors"):
            issues.append("php_runtime_error")
        if rt_res.get("order_mutated_during_render"):
            issues.append("order_mutation_during_render")
        if not rendered_html.strip():
            issues.append("empty_cart_render")
        for a in assertions:
            if a.get("passed") is False:
                issues.append(f"assertion_failed:{a.get('id') or 'cart'}")
        if not assertions:
            issues.append("zero_assertions_executed")
        # Independent Python math verification against fixed fixture expectations
        p1 = float(items_list[0].get("price") or 0.0)
        exp_sub = round(p1 * 2.0, 2)
        exp_disc = round(exp_sub * (float(coupon_percent) / 100.0), 2)
        exp_ship = round(float(shipping_cost), 2)
        exp_tax = round((exp_sub - exp_disc + exp_ship) * float(tax_rate), 2)
        exp_tot = round(exp_sub - exp_disc + exp_ship + exp_tax, 2)
        if abs(float(cart_math.get("subtotal") or 0.0) - exp_sub) >= 0.01 or abs(float(cart_math.get("total") or 0.0) - exp_tot) >= 0.01:
            issues.append("cart_totals_mismatch")
        exec_status = "passed" if not issues else "failed"

    passed = exec_status == "passed"
    shared = build_shared_evidence_record(
        surface="cart",
        renderer="classic",
        fixture_ids=["cart_add_qty_remove_coupon_shipping_tax"],
        execution_status=exec_status,
        evidence_source="php_sandbox_runtime" if rt_exec else "static_fallback",
        hook_trace=rt_res.get("executed_hooks") or (),
        assertions=assertions,
        assertions_executed=len(assertions),
        coverage={"cart_math_verified": passed, "assertions_count": len(assertions)},
        failure_class=issues[0] if issues else "",
    )
    out = {
        "ok": True,
        "status": exec_status,
        "passed": passed,
        "runtime_executed": rt_exec,
        "runtime_verified": rt_exec and not unsupported,
        "evidence_class": str(rt_res.get("evidence_class") or ("runtime_execution" if rt_exec else "static_precheck")),
        "cart_math": cart_math,
        "rendered_html": rendered_html,
        "rendered_sha256": hashlib.sha256(rendered_html.encode("utf-8")).hexdigest() if rendered_html else "",
        "issues": list(dict.fromkeys(issues)),
        "remediation_hints": list(dict.fromkeys(hints)),
    }
    out.update(shared)
    return out


def run_checkout_flow_sandbox(
    workspace_files: Mapping[str, str],
    *,
    required_validation_callback: str = "",
    require_custom_field: str = "",
    shipping_method: str = "flat_rate",
    component_kind: str = "theme",
    component_slug: str = "azom-child",
    runtime_executor: Any = None,
) -> dict[str, Any]:
    """Execute isolated WooCommerce checkout validation, shipping & failure-isolation flow."""
    payload: dict[str, Any] = {
        "shipping_method": str(shipping_method or "flat_rate"),
    }
    if required_validation_callback.strip():
        payload["required_validation_callback"] = required_validation_callback.strip()
    if require_custom_field.strip():
        payload["require_custom_field"] = require_custom_field.strip()

    _norm_files, unwired_inc, rt_res, unsupported = _run_surface_php(
        workspace_files,
        mode="checkout_flow",
        payload=payload,
        component_kind=component_kind,
        component_slug=component_slug,
        runtime_executor=runtime_executor,
    )
    issues: list[str] = []
    hints: list[str] = []
    if unwired_inc:
        issues.append(f"unwired_module:{','.join(unwired_inc[:3])}")
        hints.append(f"Laddas ej via functions.php: {', '.join(unwired_inc[:3])}")
    if unsupported:
        issues.append(f"unsupported_runtime_model:{','.join(unsupported[:2])}")
        hints.append("Tredjepartsblock/betalgateway kan inte emuleras fullt i PHP-sandlåda — kräver staging-kontroll.")

    rt_exec = bool(rt_res.get("runtime_executed"))
    assertions = [dict(a) for a in (rt_res.get("assertions") or ()) if isinstance(a, Mapping)]
    rendered_html = str(rt_res.get("rendered_html") or "")

    if not rt_exec:
        issues.append(str(rt_res.get("reason") or "runtime_unavailable"))
        exec_status = "unavailable"
    elif unsupported:
        exec_status = "unavailable"
    else:
        if rt_res.get("php_errors"):
            issues.append("php_runtime_error")
        if rt_res.get("order_mutated_during_render"):
            issues.append("order_mutation_during_render")
        if not rendered_html.strip():
            issues.append("empty_checkout_render")
        for a in assertions:
            if a.get("passed") is False:
                issues.append(f"assertion_failed:{a.get('id') or 'checkout'}")
        if not assertions:
            issues.append("zero_assertions_executed")
        exec_status = "passed" if not issues else "failed"

    passed = exec_status == "passed"
    shared = build_shared_evidence_record(
        surface="checkout",
        renderer="classic",
        fixture_ids=["checkout_validation_shipping_payment_fail_idempotency"],
        execution_status=exec_status,
        evidence_source="php_sandbox_runtime" if rt_exec else "static_fallback",
        hook_trace=rt_res.get("executed_hooks") or (),
        assertions=assertions,
        assertions_executed=len(assertions),
        coverage={"validation_errors": list(rt_res.get("validation_errors") or ())},
        failure_class=issues[0] if issues else "",
    )
    out = {
        "ok": True,
        "status": exec_status,
        "passed": passed,
        "runtime_executed": rt_exec,
        "runtime_verified": rt_exec and not unsupported,
        "evidence_class": str(rt_res.get("evidence_class") or ("runtime_execution" if rt_exec else "static_precheck")),
        "validation_errors": list(rt_res.get("validation_errors") or ()),
        "shipping_options": dict(rt_res.get("shipping_options") or {}) if isinstance(rt_res.get("shipping_options"), Mapping) else {},
        "rendered_html": rendered_html,
        "rendered_sha256": hashlib.sha256(rendered_html.encode("utf-8")).hexdigest() if rendered_html else "",
        "issues": list(dict.fromkeys(issues)),
        "remediation_hints": list(dict.fromkeys(hints)),
    }
    out.update(shared)
    return out


def run_product_interactions_sandbox(
    workspace_files: Mapping[str, str],
    *,
    target_product: Mapping[str, Any],
    control_product: Mapping[str, Any] | None = None,
    expected_sku: str = "",
    expected_button_text: str = "",
    expected_price: str = "",
    quantity: int = 2,
    component_kind: str = "theme",
    component_slug: str = "azom-child",
    runtime_executor: Any = None,
) -> dict[str, Any]:
    """Execute variation selection, SKU/stock/price, simulated cart & control-product isolation checks."""
    ctrl_spec = dict(control_product) if isinstance(control_product, Mapping) else {
        "id": 999991 if int(target_product.get("id") or 501) != 999991 else 999992,
        "name": "Unrelated Control Product",
        "sku": "AZ-CTRL",
        "price": "990",
        "categories": ["unrelated-control"],
    }
    payload: dict[str, Any] = {
        "target_product": dict(target_product),
        "control_product": ctrl_spec,
        "quantity": max(1, int(quantity or 2)),
    }
    if expected_sku.strip():
        payload["expected_sku"] = expected_sku.strip()

    _norm_files, unwired_inc, rt_res, unsupported = _run_surface_php(
        workspace_files,
        mode="product_interactions",
        payload=payload,
        component_kind=component_kind,
        component_slug=component_slug,
        runtime_executor=runtime_executor,
    )
    issues: list[str] = []
    hints: list[str] = []
    if unwired_inc:
        issues.append(f"unwired_module:{','.join(unwired_inc[:3])}")
        hints.append(f"Laddas ej via functions.php: {', '.join(unwired_inc[:3])}")
    if unsupported:
        issues.append(f"unsupported_runtime_model:{','.join(unsupported[:2])}")

    rt_exec = bool(rt_res.get("runtime_executed"))
    assertions = [dict(a) for a in (rt_res.get("assertions") or ()) if isinstance(a, Mapping)]
    rendered_html = str(rt_res.get("rendered_html") or "")
    target_var = dict(rt_res.get("target_variation") or {}) if isinstance(rt_res.get("target_variation"), Mapping) else {}
    ctrl_render = dict(rt_res.get("control_render") or {}) if isinstance(rt_res.get("control_render"), Mapping) else {}

    if not rt_exec:
        issues.append(str(rt_res.get("reason") or "runtime_unavailable"))
        exec_status = "unavailable"
    elif unsupported:
        exec_status = "unavailable"
    else:
        if rt_res.get("php_errors"):
            issues.append("php_runtime_error")
        if rt_res.get("order_mutated_during_render"):
            issues.append("order_mutation_during_render")
        if not rendered_html.strip():
            issues.append("empty_product_interactions_render")
        for a in assertions:
            if a.get("passed") is False:
                issues.append(f"assertion_failed:{a.get('id') or 'product_interactions'}")
        if not assertions:
            issues.append("zero_assertions_executed")
        if expected_button_text.strip() and expected_button_text.strip() not in rendered_html:
            issues.append("expected_button_text_mismatch")
        if expected_price.strip():
            disp_p = str(target_var.get("display_price") or "")
            if expected_price.strip() not in rendered_html and expected_price.strip() != disp_p:
                issues.append("expected_price_mismatch")
        exec_status = "passed" if not issues else "failed"

    passed = exec_status == "passed"
    shared = build_shared_evidence_record(
        target={"product_id": target_product.get("id"), "control_product_id": ctrl_spec.get("id")},
        surface="single_product",
        renderer="classic",
        fixture_ids=[f"product:{target_product.get('id')}", f"control:{ctrl_spec.get('id')}"],
        execution_status=exec_status,
        evidence_source="php_sandbox_runtime" if rt_exec else "static_fallback",
        hook_trace=rt_res.get("executed_hooks") or (),
        assertions=assertions,
        assertions_executed=len(assertions),
        coverage={"control_untouched": "assertion_failed:control_product_unchanged" not in issues},
        failure_class=issues[0] if issues else "",
    )
    out = {
        "ok": True,
        "status": exec_status,
        "passed": passed,
        "runtime_executed": rt_exec,
        "runtime_verified": rt_exec and not unsupported,
        "evidence_class": str(rt_res.get("evidence_class") or ("runtime_execution" if rt_exec else "static_precheck")),
        "target_variation": target_var,
        "control_render": ctrl_render,
        "rendered_html": rendered_html,
        "rendered_sha256": hashlib.sha256(rendered_html.encode("utf-8")).hexdigest() if rendered_html else "",
        "issues": list(dict.fromkeys(issues)),
        "remediation_hints": list(dict.fromkeys(hints)),
    }
    out.update(shared)
    return out


def _extract_stage_digest(stage_data: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(stage_data, Mapping) or stage_data.get("available") is False:
        return {
            "available": False,
            "render_verified": False,
            "evidence_source": str((stage_data or {}).get("evidence_source") or "unavailable"),
            "artifact_parity": (stage_data or {}).get("artifact_parity"),
            "reason": str((stage_data or {}).get("reason") or "unavailable"),
            "html_sha256": "",
            "css_sha256": "",
            "template_sha256": "",
            "screenshot_sha256": "",
            "title": "",
            "headings": [],
            "cta_labels": [],
            "url": "",
            "status": str((stage_data or {}).get("status") or "unavailable"),
        }
    ev_src = str(stage_data.get("evidence_source") or "independent_render")
    if ev_src == "copied_preview":
        return {
            "available": False,
            "render_verified": False,
            "evidence_source": ev_src,
            "artifact_parity": stage_data.get("artifact_parity"),
            "reason": "copied_evidence_refused",
            "html_sha256": "",
            "css_sha256": "",
            "template_sha256": "",
            "screenshot_sha256": "",
            "title": "",
            "headings": [],
            "cta_labels": [],
            "url": str(stage_data.get("url") or ""),
            "status": "unverified",
        }
    raw_html = str(stage_data.get("html") or "")
    raw_css = str(stage_data.get("css") or "")
    raw_tpl = str(stage_data.get("template_text") or "")
    clean_html = " ".join(re.sub(r"<[^>]+>", " ", raw_html).split())
    html_sha = str(stage_data.get("html_sha256") or "") or (
        hashlib.sha256(clean_html.encode("utf-8")).hexdigest() if clean_html else ""
    )
    shot_sha = str(stage_data.get("screenshot_sha256") or "")
    tpl_sha = str(stage_data.get("template_sha256") or "") or (
        hashlib.sha256(raw_tpl.encode("utf-8")).hexdigest() if raw_tpl else ""
    )
    render_verified = bool(
        stage_data.get("render_verified")
        if "render_verified" in stage_data
        else (bool(html_sha) or bool(shot_sha))
    )
    status = str(stage_data.get("status") or ("ok" if render_verified else "unverified"))
    headings = [
        " ".join(re.sub(r"<[^>]+>", " ", h).split())[:100]
        for h in re.findall(r"<h[12][^>]*>(.*?)</h[12]>", raw_html, re.I | re.S)[:5]
    ]
    ctas = [
        " ".join(re.sub(r"<[^>]+>", " ", b).split())[:60]
        for b in re.findall(r"<(?:button|a\b[^>]*class=[\"'][^\"']*button[^\"']*[\"'])[^>]*>(.*?)</(?:button|a)>", raw_html, re.I | re.S)[:8]
    ]
    title_m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.I | re.S)
    title = str(stage_data.get("title") or (html_lib.unescape(" ".join(title_m.group(1).split())) if title_m else ""))[:140]
    return {
        "available": True,
        "render_verified": render_verified,
        "evidence_source": ev_src,
        "artifact_parity": stage_data.get("artifact_parity"),
        "reason": str(stage_data.get("reason") or ""),
        "html_sha256": html_sha,
        "css_sha256": hashlib.sha256(raw_css.strip().encode("utf-8")).hexdigest() if raw_css.strip() else str(stage_data.get("css_sha256") or ""),
        "template_sha256": tpl_sha,
        "screenshot_sha256": shot_sha,
        "text_length": len(clean_html),
        "title": title,
        "headings": headings,
        "cta_labels": ctas,
        "url": str(stage_data.get("url") or ""),
        "status": status,
    }


def compare_rendered_stages(stages: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """Compare before, preview, staging, and production strictly from independent evidence."""
    stage_order = ("before", "preview", "staging", "production")
    summaries: dict[str, dict[str, Any]] = {}
    unavailable: list[str] = []
    unverified: list[str] = []
    copied_rejected: list[str] = []

    for name in stage_order:
        if name not in stages:
            continue
        info = _extract_stage_digest(stages.get(name))
        summaries[name] = info
        if info.get("reason") == "copied_evidence_refused":
            copied_rejected.append(name)
        if not info.get("available"):
            unavailable.append(name)
        elif not info.get("render_verified"):
            unverified.append(name)

    def _pair(a: str, b: str) -> dict[str, Any] | None:
        sa = summaries.get(a)
        sb = summaries.get(b)
        if not sa or not sb or not sa.get("available") or not sb.get("available"):
            return None
        art_parity: bool | None = None
        if sa.get("template_sha256") and sb.get("template_sha256"):
            art_parity = sa["template_sha256"] == sb["template_sha256"]
            if sb.get("artifact_parity") is False:
                art_parity = False
        both_render_ok = bool(sa.get("render_verified") and sb.get("render_verified"))
        if not both_render_ok:
            return {
                "pair": f"{a}_vs_{b}",
                "render_verified": False,
                "artifact_parity": art_parity,
                "html_changed": None,
                "css_changed": None,
                "template_changed": False if art_parity is True else (True if art_parity is False else None),
                "identical_render": None,
                "status": "unverified",
                "reason": sb.get("reason") or sb.get("status") or "render_unverified",
            }
        html_changed = bool(sa["html_sha256"] and sb["html_sha256"] and sa["html_sha256"] != sb["html_sha256"])
        css_changed = bool(sa["css_sha256"] and sb["css_sha256"] and sa["css_sha256"] != sb["css_sha256"])
        shot_changed = bool(sa["screenshot_sha256"] and sb["screenshot_sha256"] and sa["screenshot_sha256"] != sb["screenshot_sha256"])
        tpl_changed = bool(sa["template_sha256"] and sb["template_sha256"] and sa["template_sha256"] != sb["template_sha256"])
        added_headings = [h for h in sb.get("headings", []) if h not in sa.get("headings", [])]
        removed_headings = [h for h in sa.get("headings", []) if h not in sb.get("headings", [])]
        identical = not html_changed and not css_changed and not shot_changed
        return {
            "pair": f"{a}_vs_{b}",
            "render_verified": True,
            "artifact_parity": art_parity,
            "html_changed": html_changed,
            "css_changed": css_changed,
            "screenshot_changed": shot_changed,
            "template_changed": tpl_changed,
            "identical_render": identical,
            "status": "identical" if identical else "drifted",
            "added_headings": added_headings,
            "removed_headings": removed_headings,
        }

    comparisons: dict[str, Any] = {}
    for a, b in (("before", "preview"), ("preview", "staging"), ("staging", "production"), ("before", "production")):
        p = _pair(a, b)
        if p is not None:
            comparisons[p["pair"]] = p

    drifts: list[str] = []
    if copied_rejected:
        drifts.extend(f"copied_evidence_refused:{s}" for s in copied_rejected)
    stg_vs_prod = comparisons.get("staging_vs_production")
    if stg_vs_prod and stg_vs_prod.get("identical_render") is False:
        drifts.append("staging_vs_production_render_differs")
    if stg_vs_prod and stg_vs_prod.get("artifact_parity") is False:
        drifts.append("staging_vs_production_artifact_differs")
    prev_vs_stg = comparisons.get("preview_vs_staging")
    if prev_vs_stg and prev_vs_stg.get("identical_render") is False:
        drifts.append("preview_vs_staging_differs")
    if prev_vs_stg and prev_vs_stg.get("artifact_parity") is False:
        drifts.append("preview_vs_staging_artifact_differs")

    overall_status = "drift_detected" if drifts else ("unverified" if (unverified or unavailable) else "verified_match")
    return {
        "ok": len(copied_rejected) == 0,
        "copied_evidence_forbidden": True,
        "overall_status": overall_status,
        "stages": summaries,
        "unavailable_stages": unavailable,
        "unverified_stages": unverified,
        "comparisons": comparisons,
        "unexpected_drifts": drifts,
    }


def analyze_deploy_coverage(
    workspace_files: Mapping[str, str],
    *,
    page_draft: Mapping[str, Any] | None = None,
    product_edits: Mapping[str, Any] | None = None,
    work_sha256: str = "",
    runtime_product_results: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify that 100% of workspace & preview edits map to concrete, wired, scoped deployable artifacts."""
    norm_files = {
        rel.strip().replace("\\", "/"): txt
        for rel, txt in iter_source_files(workspace_files)
    }
    code_files = [rel for rel in norm_files if rel.lower() not in _SANDBOX_META_FILES]
    _wired_set, unwired_modules = _resolve_wired_files({k.lower(): v for k, v in norm_files.items() if k.lower() not in _SANDBOX_META_FILES})
    unwired_lower = {u.lower() for u in unwired_modules}
    mapped_artifacts: list[dict[str, str]] = [
        {"artifact": rel, "channel": "bridge_apply_files", "deployable": "true"}
        for rel in code_files
        if rel.lower() not in unwired_lower
    ]
    blocking_reasons: list[str] = [f"unwired_module:{u}" for u in unwired_modules]
    warnings: list[str] = []

    prod_cov = analyze_product_edits_coverage(
        product_edits,
        workspace_files=norm_files,
        work_sha256=work_sha256,
        runtime_product_results=runtime_product_results,
    )
    if product_edits is not None:
        for f in prod_cov["woo_rest_fields"]:
            mapped_artifacts.append(
                {"artifact": f"product_edits.json#{f}", "channel": "woo_rest_product_update", "deployable": "true"}
            )
        for f in prod_cov["covered_visual_fields"]:
            mapped_artifacts.append(
                {"artifact": f"product_edits.json#{f}", "channel": "bridge_apply_files", "deployable": "true"}
            )
        for f in prod_cov["ambiguous_price_fields"]:
            blocking_reasons.append(f"ambiguous_display_price:{f}")
        for f in prod_cov["unmapped_preview_fields"]:
            blocking_reasons.append(f"unmapped_preview_field:{f}")
        for mm in prod_cov["mismatched_bindings"]:
            blocking_reasons.append(f"{mm.get('reason')}:{mm.get('field')}:{mm.get('product_id')}")

    page_safety_issues: list[str] = []
    if page_draft is not None:
        slug = str(page_draft.get("slug") or "")
        pt = str(page_draft.get("page_type") or "custom").lower()
        tm = str(page_draft.get("target_mode") or "create_new").lower()
        mapped_artifacts.append(
            {"artifact": f"page_draft.json ({slug})", "channel": "bridge_pages_upsert", "deployable": "true"}
        )
        if pt == "thankyou" and not any(
            rel.lower().endswith(("woocommerce/checkout/thankyou.php", "templates/order-confirmation.html"))
            or "inc/" in rel.lower()
            for rel in code_files
        ):
            warnings.append("thankyou page_draft är fristående och ändrar inte WooCommerce live checkout/order-received.")
        if tm == "update_existing" and not str(page_draft.get("expected_before_sha256") or "").strip():
            warnings.append("update_existing bör ange expected_before_sha256 (sätts även via dry-run preflight vid staging/prod).")

    blocking_reasons = list(dict.fromkeys(blocking_reasons))
    unmapped_total = (
        len(prod_cov["ambiguous_price_fields"])
        + len(prod_cov["unmapped_preview_fields"])
        + len(unwired_modules)
    )
    total_items = len(mapped_artifacts) + unmapped_total
    coverage_pct = round((len(mapped_artifacts) / total_items) * 100.0, 1) if total_items else 100.0
    all_deployable = bool(mapped_artifacts) and len(blocking_reasons) == 0

    return {
        "ok": True,
        "all_changes_deployable": all_deployable,
        "coverage_pct": coverage_pct,
        "mapped_artifacts": mapped_artifacts,
        "unwired_modules": unwired_modules,
        "mismatched_bindings": prod_cov["mismatched_bindings"],
        "binding_provenance": prod_cov["binding_provenance"],
        "global_scope_components": prod_cov["global_scope_components"],
        "unmapped_preview_fields": prod_cov["unmapped_preview_fields"],
        "ambiguous_price_fields": prod_cov["ambiguous_price_fields"],
        "commercial_price_changes": prod_cov["commercial_price_entries"],
        "page_safety_issues": page_safety_issues,
        "warnings": warnings,
        "blocking_reasons": blocking_reasons,
    }


DEFAULT_ACCEPTANCE_CRITERIA: tuple[str, ...] = (
    "static_checks_clean",
    "zero_order_mutations",
    "purchase_flow_runtime_verified",
    "order_confirmation_sections",
    "dynamic_guides_and_accessories",
    "browser_responsive_verified",
    "deploy_coverage_100",
    "change_scope_verified",
)


def evaluate_acceptance_criteria(
    *,
    criteria: Iterable[str] | None = None,
    work_sha256: str,
    workspace_files: Mapping[str, str],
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
    page_draft: Mapping[str, Any] | None = None,
    product_edits: Mapping[str, Any] | None = None,
    profile: str | None = None,
    enforce_profile_floor: bool = False,
    human_approved_criteria: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Verify explicit mission acceptance criteria against fresh 64-hex ``work_sha256``-bound evidence."""
    from ecom_ops.wp_ops.verification_policy import VerificationPolicyService

    return VerificationPolicyService.evaluate(
        criteria=criteria,
        work_sha256=work_sha256,
        workspace_files=workspace_files,
        page_draft=page_draft,
        product_edits=product_edits,
        deploy_coverage=deploy_coverage,
        purchase_flow_result=purchase_flow_result,
        confirmation_render_result=confirmation_render_result,
        cart_flow_result=cart_flow_result,
        checkout_flow_result=checkout_flow_result,
        product_test_result=product_test_result,
        product_interactions_result=product_interactions_result,
        browser_audit_result=browser_audit_result,
        visual_regression_result=visual_regression_result,
        scope_result=scope_result,
        explicit_profile=profile,
        enforce_profile_floor=enforce_profile_floor,
        human_approved_criteria=human_approved_criteria,
    )


__all__ = [
    "ALL_PURCHASE_FLOW_SCENARIOS",
    "COMMERCIAL_PRICE_FIELDS",
    "COMPONENT_SCOPES",
    "DEFAULT_ACCEPTANCE_CRITERIA",
    "DESIGN_OVERLAY_FIELDS",
    "DISPLAY_PRICE_FIELDS",
    "ENGINE_VERSION",
    "HOOK_EXTENSION_PRESETS",
    "PRODUCT_SCOPED_PRESETS",
    "WOO_DATA_EDIT_FIELDS",
    "analyze_deploy_coverage",
    "analyze_product_edits_coverage",
    "build_block_template_starter",
    "build_hook_extension_php",
    "build_shared_evidence_record",
    "build_synthetic_order_fixture",
    "canonicalize_render_engine",
    "classify_product_edit_layers",
    "compare_rendered_stages",
    "detect_global_scope_components",
    "evaluate_acceptance_criteria",
    "inspect_active_hooks",
    "inspect_checkout_flow",
    "inspect_page_builder",
    "inspect_product_layout",
    "render_order_confirmation_sandbox",
    "resolve_render_context",
    "run_cart_flow_sandbox",
    "run_checkout_flow_sandbox",
    "run_product_interactions_sandbox",
    "run_purchase_flow_matrix",
    "validate_block_template",
    "verify_change_scope",
    "wire_entrypoint_require",
]
