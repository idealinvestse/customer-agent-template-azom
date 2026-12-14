"""WooCommerce template override version auditing for WordPress themes.

Pure-Python inspection of ``woocommerce/...`` override files against WooCommerce
8.x/9.x core template version baselines or caller-supplied reference versions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from ecom_ops.wp_ops.source_scan import (
    iter_source_files,
    line_number,
    parse_version_tuple,
    read_call_args,
    summarize_callback,
    unquote_literal,
)

_VERSION_TAG_RE = re.compile(r"(?im)@version\s*[:=]?\s*v?(\d+\.\d+(?:\.\d+)*)")
_HOOK_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_])\b(do_action(?:_ref_array)?|apply_filters(?:_ref_array)?|"
    r"add_action|add_filter|remove_action|remove_filter)\s*\("
)
_HEREDOC_OPEN_RE = re.compile(
    r"<<<[ \t]*(?:'([A-Za-z_\x80-\xff][A-Za-z0-9_\x80-\xff]*)'|"
    r"\"([A-Za-z_\x80-\xff][A-Za-z0-9_\x80-\xff]*)\"|"
    r"([A-Za-z_\x80-\xff][A-Za-z0-9_\x80-\xff]*))[ \t]*\r?\n"
)
_CRITICAL_PREFIXES = ("cart/", "checkout/", "emails/", "order/")
_CRITICAL_KEYWORDS = ("cart", "checkout", "payment", "thankyou", "email")


def extract_php_code_segments(content: str) -> tuple[str, list[bool]]:
    """Mask HTML, comments, strings, heredocs, and nowdocs for real PHP call parsing.

    Returns ``(stripped, in_string)`` matching character offsets and 1-based newlines
    of ``content``. Raw HTML outside ``<?php ... ?>`` / ``<?= ... ?>`` tags, comments
    (``//``, ``#``, ``/* ... */``), and heredoc/nowdoc bodies are blanked with spaces
    while preserving ``\\n``.
    """
    if not isinstance(content, str) or not content:
        return "", []
    n = len(content)
    out = [" " if ch != "\n" else "\n" for ch in content]
    in_string = [False] * n
    i = 0
    mode = "html"

    while i < n:
        if mode == "html":
            if content[i : i + 5].lower() == "<?php" and (
                i + 5 == n or content[i + 5] in (" ", "\t", "\r", "\n")
            ):
                i += 5
                mode = "php"
                continue
            if content[i : i + 3] == "<?=":
                i += 3
                mode = "php"
                continue
            i += 1
            continue

        # mode == "php"
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""
        if ch == "?" and nxt == ">":
            i += 2
            mode = "html"
            continue
        if ch in ("'", '"'):
            quote = ch
            out[i] = ch
            in_string[i] = True
            i += 1
            while i < n:
                c = content[i]
                out[i] = c
                in_string[i] = True
                if c == "\\" and i + 1 < n:
                    i += 1
                    out[i] = content[i]
                    in_string[i] = True
                    i += 1
                    continue
                i += 1
                if c == quote:
                    break
            continue
        if (ch == "/" and nxt == "/") or ch == "#":
            i += 2 if ch == "/" else 1
            while i < n:
                if content[i] == "\n":
                    i += 1
                    break
                if content[i : i + 2] == "?>":
                    i += 2
                    mode = "html"
                    break
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n:
                if content[i] == "*" and i + 1 < n and content[i + 1] == "/":
                    i += 2
                    break
                i += 1
            continue
        if content[i : i + 3] == "<<<":
            m = _HEREDOC_OPEN_RE.match(content, i)
            if m is not None:
                end_tag = next(g for g in m.groups() if g is not None)
                start_body = m.end()
                for k in range(i, start_body):
                    in_string[k] = True
                i = start_body
                term_re = re.compile(rf"^[ \t]*{re.escape(end_tag)}\b")
                while i < n:
                    line_end = content.find("\n", i)
                    seg_end = n if line_end == -1 else line_end + 1
                    raw_line = content[i:seg_end].rstrip("\r\n")
                    for k in range(i, seg_end):
                        in_string[k] = True
                    i = seg_end
                    if term_re.match(raw_line):
                        break
                continue
        out[i] = ch
        i += 1

    return "".join(out), in_string


def _fold_hook_literal(expr: str) -> str:
    """Fold a concatenation of quoted string literals; return '' when dynamic."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    quote = ""
    i = 0
    text = str(expr or "")
    while i < len(text):
        ch = text[i]
        if quote:
            current.append(ch)
            if ch == "\\" and i + 1 < len(text):
                current.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch in "([{":
            depth += 1
            current.append(ch)
        elif ch in ")]}":
            depth -= 1
            current.append(ch)
        elif ch == "." and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    parts.append("".join(current).strip())
    folded = ""
    for part in parts:
        inner = part[1:-1] if len(part) >= 2 and part.startswith("(") and part.endswith(")") else part
        lit = unquote_literal(inner)
        if lit is None:
            return ""
        folded += lit
    return folded


def analyze_php_hooks(content: str) -> dict[str, Any]:
    """Extract executable WordPress/WooCommerce hook calls inside real PHP tags."""
    stripped, in_string = extract_php_code_segments(content)
    by_kind: dict[str, list[dict[str, Any]]] = {
        "do_action": [],
        "apply_filters": [],
        "add_action": [],
        "add_filter": [],
        "remove_action": [],
        "remove_filter": [],
    }
    all_calls: list[dict[str, Any]] = []

    for match in _HOOK_CALL_RE.finditer(stripped):
        pos = match.start()
        if pos < len(in_string) and in_string[pos]:
            continue
        prefix_tail = stripped[max(0, pos - 24) : pos].rstrip()
        if prefix_tail.endswith(("->", "::")) or re.search(
            r"\b(?:function|class|trait|interface)$", prefix_tail
        ):
            continue
        raw_fn = match.group(1)
        norm_kind = (
            raw_fn[:-10] if raw_fn.endswith("_ref_array") else raw_fn
        )
        open_paren = stripped.find("(", match.end() - 1)
        args = read_call_args(stripped, open_paren, limit=500)
        if not args:
            continue
        _folded = _fold_hook_literal(args[0])
        if _folded:
            hook_name = _folded
        else:
            _raw = str(args[0]).strip()
            _inner = unquote_literal(_raw) or ""
            # Reject pseudo-literals like `'woocommerce_' . $suffix` (unquote
            # would otherwise return the concatenation remnant as a name).
            hook_name = _inner if _inner and _raw[:1] not in _inner and "'" not in _inner and '"' not in _inner else ""
        hook_expr = args[0]
        entry: dict[str, Any] = {
            "kind": norm_kind,
            "fn": raw_fn,
            "hook": hook_name,
            "hook_dynamic": not hook_name,
            "hook_expr": hook_expr,
            "args": args,
            "arg_count": len(args),
            "line": line_number(stripped, pos),
        }
        if norm_kind in {"add_action", "add_filter", "remove_action", "remove_filter"} and len(args) >= 2:
            entry["callback"] = summarize_callback(args[1])
            if len(args) >= 3:
                entry["priority"] = args[2].strip()
        by_kind.setdefault(norm_kind, []).append(entry)
        all_calls.append(entry)

    return {
        **by_kind,
        "all_calls": all_calls,
    }


_ORDER_MUTATION_RE = re.compile(
    r"\$order\s*->\s*(?:save|update_meta_data|add_meta_data|delete_meta_data|set_status|update_status)\s*\("
)
_FUNC_OPEN_RE = re.compile(r"\bfunction\s*(?:[A-Za-z_][A-Za-z0-9_]*)?\s*\(")
_LEADING_EMPTY_RETURN_RE = re.compile(
    r"^\s*return(?:\s+(?:''|\"\"|null|false|array\s*\(\s*\)|\[\s*\]))?\s*;",
    re.I,
)


def detect_order_mutations(content: str) -> list[dict[str, Any]]:
    """Detect real executable WooCommerce order mutations inside PHP code."""
    stripped, in_string = extract_php_code_segments(content)
    hits: list[dict[str, Any]] = []
    seen: set[int] = set()
    for match in _ORDER_MUTATION_RE.finditer(stripped):
        pos = match.start()
        if pos < len(in_string) and in_string[pos]:
            continue
        ln = line_number(stripped, pos)
        if ln in seen:
            continue
        seen.add(ln)
        hits.append({"line": ln, "call": match.group(0).rstrip("(").strip()})
    return hits


def detect_early_empty_returns(content: str) -> list[dict[str, Any]]:
    """Detect PHP functions/closures whose first statement unconditionally returns empty/false/null before remaining code."""
    stripped, in_string = extract_php_code_segments(content)
    n = len(stripped)
    findings: list[dict[str, Any]] = []
    for match in _FUNC_OPEN_RE.finditer(stripped):
        pos = match.start()
        if pos < len(in_string) and in_string[pos]:
            continue
        open_paren = stripped.find("(", match.end() - 1)
        depth = 0
        i = open_paren
        while i < n:
            ch = stripped[i]
            if not (i < len(in_string) and in_string[i]):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
            i += 1
        while i < n and stripped[i] != "{":
            if stripped[i] == ";" and not (i < len(in_string) and in_string[i]):
                i = n
                break
            i += 1
        if i >= n or stripped[i] != "{":
            continue
        body_start = i + 1
        bdepth = 1
        j = body_start
        while j < n and bdepth > 0:
            ch = stripped[j]
            if not (j < len(in_string) and in_string[j]):
                if ch == "{":
                    bdepth += 1
                elif ch == "}":
                    bdepth -= 1
                    if bdepth == 0:
                        break
            j += 1
        body = stripped[body_start:j]
        ret_m = _LEADING_EMPTY_RETURN_RE.match(body)
        if ret_m is None:
            continue
        rest = body[ret_m.end() :].strip()
        if rest:
            findings.append(
                {
                    "line": line_number(stripped, pos),
                    "return_stmt": ret_m.group(0).strip(),
                }
            )
    return findings

# Baseline core @version tags for common WooCommerce 9.x templates.
CORE_TEMPLATE_VERSIONS: dict[str, str] = {
    "archive-product.php": "8.6.0",
    "single-product.php": "1.6.4",
    "content-product.php": "9.4.0",
    "content-single-product.php": "3.6.0",
    "taxonomy-product-cat.php": "4.7.0",
    "taxonomy-product-tag.php": "4.7.0",
    "global/wrapper-start.php": "3.3.0",
    "global/wrapper-end.php": "3.3.0",
    "global/breadcrumb.php": "2.3.0",
    "global/quantity-input.php": "9.4.0",
    "loop/loop-start.php": "3.3.0",
    "loop/loop-end.php": "2.0.0",
    "loop/add-to-cart.php": "9.2.0",
    "loop/orderby.php": "3.6.0",
    "loop/pagination.php": "9.3.0",
    "loop/price.php": "1.6.4",
    "single-product/add-to-cart/simple.php": "7.0.1",
    "single-product/add-to-cart/variable.php": "6.1.0",
    "single-product/add-to-cart/variation-add-to-cart-button.php": "7.0.1",
    "single-product/price.php": "3.0.0",
    "single-product/stock.php": "3.0.0",
    "single-product/product-image.php": "9.0.0",
    "single-product/tabs/tabs.php": "3.8.0",
    "cart/cart.php": "7.9.0",
    "cart/cart-empty.php": "7.0.1",
    "cart/cart-totals.php": "2.3.6",
    "cart/cart-shipping.php": "8.8.0",
    "cart/mini-cart.php": "9.4.0",
    "cart/proceed-to-checkout-button.php": "7.0.1",
    "checkout/form-checkout.php": "9.4.0",
    "checkout/form-billing.php": "3.6.0",
    "checkout/form-shipping.php": "3.6.0",
    "checkout/review-order.php": "5.2.0",
    "checkout/payment.php": "8.1.0",
    "checkout/payment-method.php": "3.5.0",
    "checkout/thankyou.php": "8.1.0",
    "emails/email-header.php": "7.4.0",
    "emails/email-footer.php": "7.4.0",
    "emails/email-order-details.php": "3.7.0",
    "emails/email-order-items.php": "3.7.0",
    "emails/customer-completed-order.php": "3.7.0",
    "emails/customer-processing-order.php": "3.7.0",
    "emails/customer-on-hold-order.php": "7.3.0",
    "emails/admin-new-order.php": "3.7.0",
    "myaccount/my-account.php": "3.5.0",
    "myaccount/dashboard.php": "4.4.0",
    "myaccount/orders.php": "9.2.0",
    "myaccount/form-login.php": "9.2.0",
    "myaccount/form-edit-account.php": "8.7.0",
    "notices/error.php": "8.6.0",
    "notices/notice.php": "8.6.0",
    "notices/success.php": "8.6.0",
}

# Delta baseline for sites explicitly pinned to WooCommerce 8.x.
WOO_8_TEMPLATE_OVERRIDES: dict[str, str] = {
    "content-product.php": "3.6.0",
    "global/quantity-input.php": "7.8.0",
    "loop/add-to-cart.php": "3.3.0",
    "loop/pagination.php": "3.3.1",
    "single-product/product-image.php": "7.8.0",
    "cart/mini-cart.php": "7.9.0",
    "checkout/form-checkout.php": "3.5.0",
    "myaccount/orders.php": "8.5.0",
    "myaccount/form-login.php": "7.0.1",
}


def parse_template_version(content: str) -> str | None:
    """Extract the ``@version`` header value from a WooCommerce PHP template."""
    if not isinstance(content, str) or not content.strip():
        return None
    head = content[:16384]
    match = _VERSION_TAG_RE.search(head)
    if not match:
        return None
    return match.group(1)


def compare_versions(override_ver: str | None, core_ver: str | None) -> str:
    """Compare override template version against core reference version."""
    left = parse_version_tuple(override_ver)
    right = parse_version_tuple(core_ver)
    if left is None or right is None:
        return "unknown"
    width = max(len(left), len(right))
    padded_left = left + (0,) * (width - len(left))
    padded_right = right + (0,) * (width - len(right))
    if padded_left == padded_right:
        return "current"
    if padded_left < padded_right:
        return "outdated"
    return "newer"


def _normalize_template_key(path: str) -> str:
    clean = path.strip().replace("\\", "/").lstrip("./")
    if clean.lower().startswith("woocommerce/"):
        return clean[len("woocommerce/") :]
    marker = "/woocommerce/"
    idx = clean.lower().find(marker)
    if idx != -1:
        return clean[idx + len(marker) :]
    return clean


def _is_woo_override(path: str) -> bool:
    lower = path.lower()
    if not lower.endswith(".php"):
        return False
    return lower.startswith("woocommerce/") or "/woocommerce/" in lower


def _is_critical_template(template: str) -> bool:
    lower = template.lower()
    if lower.startswith(_CRITICAL_PREFIXES):
        return True
    return any(keyword in lower for keyword in _CRITICAL_KEYWORDS)


def _baseline_versions(
    woo_version: str | None,
    reference_versions: dict[str, str] | None,
) -> dict[str, str]:
    versions = dict(CORE_TEMPLATE_VERSIONS)
    ver_text = str(woo_version or "").strip()
    if ver_text.startswith("8.") or ver_text.lower() == "8":
        versions.update(WOO_8_TEMPLATE_OVERRIDES)
    if reference_versions:
        for raw_key, raw_ver in reference_versions.items():
            if not isinstance(raw_key, str) or not isinstance(raw_ver, str):
                continue
            norm_key = _normalize_template_key(raw_key)
            if norm_key and raw_ver.strip():
                versions[norm_key] = raw_ver.strip()
    return versions


def audit_overrides(
    theme_files: dict[str, str] | Iterable[tuple[str, str]],
    woo_version: str | None = None,
    reference_versions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Audit all ``woocommerce/...`` template overrides inside a theme."""
    baseline = _baseline_versions(woo_version, reference_versions)
    normalized_files = iter_source_files(theme_files)

    items: list[dict[str, Any]] = []
    outdated = 0
    current = 0
    newer = 0
    unknown = 0
    critical_overrides: list[str] = []
    missing_thankyou_hooks: list[str] = []

    for path, content in normalized_files:
        if not _is_woo_override(path):
            continue
        template = _normalize_template_key(path)
        override_ver = parse_template_version(content)
        ref_ver = baseline.get(template)
        status = compare_versions(override_ver, ref_ver)
        critical = _is_critical_template(template)
        hook_warnings: list[str] = []
        missing_thankyou_hook = False
        thankyou_details: dict[str, Any] | None = None
        if template.lower() == "checkout/thankyou.php":
            hook_info = analyze_php_hooks(content or "")
            thankyou_calls = [
                call
                for call in hook_info["do_action"]
                if str(call.get("hook") or "").lower() == "woocommerce_thankyou"
            ]
            removed_calls = [
                call
                for call in hook_info["remove_action"]
                if str(call.get("hook") or "").lower() == "woocommerce_thankyou"
            ]
            has_order_id_arg = any(
                int(call.get("arg_count") or 0) >= 2 and str((call.get("args") or ["", ""])[1]).strip() != ""
                for call in thankyou_calls
            )
            if not thankyou_calls:
                missing_thankyou_hook = True
                hook_warnings.append("missing_woocommerce_thankyou_hook")
                missing_thankyou_hooks.append(path)
            elif not has_order_id_arg:
                hook_warnings.append("missing_thankyou_order_id_arg")
            if removed_calls:
                hook_warnings.append("removes_woocommerce_thankyou_callback")
            thankyou_details = {
                "executed_thankyou_hooks": [
                    {"line": c["line"], "arg_count": c["arg_count"], "args": c["args"]}
                    for c in thankyou_calls
                ],
                "has_order_id_arg": has_order_id_arg,
                "removed_thankyou_hooks": [
                    {"line": c["line"], "callback": c.get("callback", "")}
                    for c in removed_calls
                ],
            }

        if status == "outdated":
            outdated += 1
        elif status == "current":
            current += 1
        elif status == "newer":
            newer += 1
        else:
            unknown += 1

        if critical:
            critical_overrides.append(path)

        item_entry: dict[str, Any] = {
            "path": path,
            "template": template,
            "override_version": override_ver,
            "reference_version": ref_ver,
            "status": status,
            "critical": critical,
        }
        if template.lower() == "checkout/thankyou.php":
            item_entry["missing_thankyou_hook"] = missing_thankyou_hook
            if thankyou_details is not None:
                item_entry["thankyou_hook_details"] = thankyou_details
        if hook_warnings:
            item_entry["hook_warnings"] = hook_warnings
        items.append(item_entry)

    return {
        "woo_version": str(woo_version).strip() if woo_version and str(woo_version).strip() else "9.x",
        "total_overrides": len(items),
        "outdated": outdated,
        "current": current,
        "newer": newer,
        "unknown": unknown,
        "critical_overrides": critical_overrides,
        "missing_thankyou_hooks": missing_thankyou_hooks,
        "items": items,
    }
