"""Authoritative dual-sided ChangeImpactAnalyzer for WP & WooCommerce workspaces.

Inspects locked ``base/`` and ``work/`` snapshots symmetrically across additions,
modifications, deletions, renames, classic overrides, FSE block templates/parts,
hooks/filters/removed callbacks, JS registrations, CSS, ``page_draft.json``,
and ``product_edits.json``. Never trusts caller-supplied classifications to weaken
verification requirements and never silently drops edits, deletions, or
uninspectable files.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ecom_ops.wp_ops.review.workspace_io import _MAX_FILE, _MAX_FILES
from ecom_ops.wp_ops.source_scan import iter_source_files
from ecom_ops.wp_ops.woo_templates import analyze_php_hooks

_MAX_INSPECT_BYTES: int = max(_MAX_FILE, 256 * 1024)
_SANDBOX_META_LOWER: frozenset[str] = frozenset(
    {"page_draft.json", "product_edits.json", "preview_overlay.json"}
)
_OVERLAY_PRODUCT_FIELDS: frozenset[str] = frozenset(
    {"button_text", "badge_text", "display_price_text", "price", "replacements"}
)
_COMMERCIAL_PRODUCT_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "name",
        "short_description",
        "description",
        "regular_price",
        "sale_price",
        "stock_quantity",
        "stock_status",
        "manage_stock",
        "sku",
        "status",
        "slug",
        "categories",
        "tags",
        "attributes",
        "weight",
        "dimensions",
    }
)
_SCOPED_PRODUCT_MARKER_RE = re.compile(
    r"@azom-scope\s*:\s*(?:single_product|product_variation|selected_products)|"
    r"\bis_product\s*\(\s*\d|\$product_id\s*==|\bin_array\s*\(\s*\$(?:product_id|pid)",
    re.I,
)

# ---------------------------------------------------------------------------
# Central WooCommerce hook / template / block / shortcode mapping registry
# ---------------------------------------------------------------------------

_THANKYOU_HOOK_RE = re.compile(
    r"^(?:"
    r"woocommerce_thankyou(?:_[a-z0-9_-]+)?|"
    r"woocommerce_before_thankyou|"
    r"woocommerce_order_details_(?:before|after)_(?:order_table|customer_details)|"
    r"woocommerce_order_item_.*"
    r")$",
    re.I,
)
_CART_HOOK_RE = re.compile(
    r"^(?:"
    r"woocommerce_(?:before|after)_cart(?:_[a-z0-9_]+)?|"
    r"woocommerce_cart_[a-z0-9_]+|"
    r"woocommerce_(?:before|after)_calculate_totals|"
    r"woocommerce_(?:after_cart_item_name|get_item_data|add_to_cart(?:_validation)?)|"
    r"woocommerce_(?:before|after)_mini_cart(?:_[a-z0-9_]+)?|"
    r"woocommerce_widget_shopping_cart_[a-z0-9_]+"
    r")$",
    re.I,
)
_CHECKOUT_HOOK_RE = re.compile(
    r"^(?:"
    r"woocommerce_(?:before|after)_checkout(?:_[a-z0-9_]+)?|"
    r"woocommerce_checkout_[a-z0-9_]+|"
    r"woocommerce_review_order_[a-z0-9_]+|"
    r"woocommerce_available_payment_gateways|"
    r"woocommerce_package_rates|"
    r"woocommerce_after_checkout_validation"
    r")$",
    re.I,
)
_SINGLE_PRODUCT_HOOK_RE = re.compile(
    r"^(?:"
    r"woocommerce_(?:before|after)_single_product(?:_summary)?|"
    r"woocommerce_single_product_summary|"
    r"woocommerce_(?:before|after)_add_to_cart_(?:form|button|quantity)|"
    r"woocommerce_product_single_add_to_cart_text|"
    r"woocommerce_available_variation|"
    r"woocommerce_get_price_html|"
    r"woocommerce_variable_price_html|"
    r"woocommerce_sale_flash|"
    r"woocommerce_product_tabs|"
    r"woocommerce_short_description"
    r")$",
    re.I,
)
_GLOBAL_CATALOG_OR_STORE_HOOK_RE = re.compile(
    r"^(?:"
    r"woocommerce_(?:before|after)_shop_loop(?:_item(?:_title)?)?|"
    r"woocommerce_shop_loop_[a-z0-9_]+|"
    r"woocommerce_product_add_to_cart_text|"
    r"woocommerce_get_price|"
    r"woocommerce_product_get_(?:price|regular_price|sale_price)|"
    r"woocommerce_archive_description"
    r")$",
    re.I,
)
_CATALOG_WIDE_PRICE_HOOKS: frozenset[str] = frozenset(
    {
        "woocommerce_get_price_html",
        "woocommerce_variable_price_html",
        "woocommerce_get_price",
        "woocommerce_product_get_price",
        "woocommerce_product_get_regular_price",
        "woocommerce_product_get_sale_price",
    }
)

_BLOCK_NAME_RE = re.compile(r"<!--\s*wp:([a-z0-9_-]+/[a-z0-9_-]+)(?:\s+(\{.*?\}))?\s*/?-->", re.I | re.S)
_SHORTCODE_RE = re.compile(r"\[([a-z0-9_-]+)(?:\s+[^\]]*)?\]", re.I)
_WOO_SHORTCODE_PROFILE_MAP: dict[str, str] = {
    "woocommerce_cart": "cart",
    "woocommerce_checkout": "checkout",
    "woocommerce_order_tracking": "thankyou_page",
    "product_page": "single_product",
    "add_to_cart": "single_product",
    "products": "global_theme",
}
_JS_REGISTER_RE = re.compile(
    r"\b(?:wp_(?:enqueue|register)_script|wc_enqueue_js|register_block_type(?:_from_metadata)?)\s*\(",
    re.I,
)
_JS_WOO_HINT_RE = re.compile(
    r"\b(?:wc[-_]blocks|blocksCheckout|wc_checkout_params|wc[-_]cart|order-received|add_to_cart)\b",
    re.I,
)


def _sha256_hex(raw: bytes | None) -> str:
    if raw is None:
        return ""
    return hashlib.sha256(raw).hexdigest()


def _content_kind(rel_path: str) -> str:
    low = rel_path.lower().replace("\\", "/")
    if re.search(r"(?:^|/)woocommerce/.+\.php$", low):
        return "woo_template"
    if re.search(r"(?:^|/)templates/.+\.html$", low):
        return "block_template"
    if re.search(r"(?:^|/)parts/.+\.html$", low):
        return "block_part"
    if low.endswith((".php", ".inc", ".phtml")):
        return "php"
    if low.endswith((".css", ".scss")):
        return "css"
    if low.endswith((".js", ".mjs")):
        return "js"
    if low.endswith(".json"):
        return "json"
    if low.endswith((".html", ".htm")):
        return "html"
    return "other"


def _scan_dir_entries(folder: Path) -> tuple[dict[str, Path | None], list[tuple[str, str]]]:
    """Return ``(rel_to_path_or_none_if_unreadable, [(rel_path, reason)])`` inside ``folder``."""
    out: dict[str, Path | None] = {}
    errors: list[tuple[str, str]] = []
    if not folder.exists():
        return out, errors
    if folder.is_symlink() or not folder.is_dir():
        errors.append((".", "unreadable"))
        return out, errors
    root = folder.resolve()

    def _walk(cur: Path) -> None:
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError:
            rel = cur.relative_to(folder).as_posix() if cur != folder else "."
            errors.append((rel, "unreadable"))
            out[rel] = None
            return
        for entry in entries:
            rel = entry.relative_to(folder).as_posix()
            if entry.is_symlink():
                errors.append((rel, "unreadable"))
                out[rel] = None
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                errors.append((rel, "unreadable"))
                out[rel] = None
                continue
            if resolved != root and root not in resolved.parents:
                errors.append((rel, "unreadable"))
                out[rel] = None
                continue
            if entry.is_dir():
                _walk(entry)
                continue
            if entry.is_file():
                out[rel] = entry
                if len(out) > _MAX_FILES * 2:
                    errors.append((rel, "too_large"))
                    return

    _walk(folder)
    return out, errors


def _read_inspected_file(path: Path | None) -> tuple[bytes | None, str, str]:
    """Read raw bytes and decode UTF-8 text safely, distinguishing missing/empty/binary/too_large/unreadable."""
    if path is None:
        return None, "", "unreadable"
    try:
        st = path.stat()
    except OSError:
        return None, "", "unreadable"
    if st.st_size > _MAX_INSPECT_BYTES:
        return None, "", "too_large"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, "", "unreadable"
    if len(raw) > _MAX_INSPECT_BYTES:
        return None, "", "too_large"
    if not raw:
        return b"", "", "empty"
    if b"\x00" in raw:
        return raw, "", "binary"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw, "", "binary"
    return raw, text, "ok"


def _classify_woo_hook(hook_name: str, *, full_text: str) -> tuple[str | None, bool, bool]:
    """Return ``(profile_or_none, catalog_wide, is_unknown_woo)`` for a hook name."""
    low = str(hook_name or "").strip().lower()
    if not low:
        return None, False, False
    if _THANKYOU_HOOK_RE.fullmatch(low):
        return "thankyou_page", False, False
    if _CHECKOUT_HOOK_RE.fullmatch(low):
        return "checkout", False, False
    if _CART_HOOK_RE.fullmatch(low):
        return "cart", False, False
    if _SINGLE_PRODUCT_HOOK_RE.fullmatch(low):
        is_wide = low in _CATALOG_WIDE_PRICE_HOOKS and not bool(_SCOPED_PRODUCT_MARKER_RE.search(full_text))
        return "single_product", is_wide, False
    if _GLOBAL_CATALOG_OR_STORE_HOOK_RE.fullmatch(low):
        is_wide = low in _CATALOG_WIDE_PRICE_HOOKS and not bool(_SCOPED_PRODUCT_MARKER_RE.search(full_text))
        return "global_theme", is_wide, False
    if low.startswith(("woocommerce_", "wc_")):
        return None, False, True
    return None, False, False


def _classify_block_name(block_name: str, attrs_json: str) -> tuple[str | None, bool]:
    """Return ``(profile_or_none, is_unknown_woo)`` for a Gutenberg/FSE block."""
    low = str(block_name or "").strip().lower()
    if not low.startswith("woocommerce/"):
        return None, False
    slug = low.split("/", 1)[1]
    if slug.startswith("order-confirmation"):
        return "thankyou_page", False
    if slug == "legacy-template" and "order-confirmation" in attrs_json.lower():
        return "thankyou_page", False
    if slug.startswith(("cart", "mini-cart", "filled-cart", "empty-cart")):
        return "cart", False
    if slug.startswith(("checkout",)):
        return "checkout", False
    if slug.startswith(("single-product", "add-to-cart", "product-price", "product-image-gallery", "product-rating")):
        return "single_product", False
    if slug.startswith(("product-collection", "all-products", "catalog-sorting")):
        return "global_theme", False
    return None, True


def _extract_file_signals(rel_path: str, text: str) -> dict[str, Any]:
    """Extract normalized signals and impacted profiles from one side of a file."""
    low_path = rel_path.lower().replace("\\", "/")
    kind = _content_kind(rel_path)

    hooks_added: list[str] = []
    hooks_removed: list[str] = []
    blocks: list[str] = []
    shortcodes: list[str] = []
    woo_templates: list[str] = []
    js_signals: list[str] = []
    unknown_woo: list[str] = []
    profiles: list[str] = []
    catalog_wide = False

    def _add_profile(p: str | None) -> None:
        if p and p not in profiles:
            profiles.append(p)

    # 1. Path-based Woo template & asset overrides
    if (
        "woocommerce/checkout/thankyou" in low_path
        or "woocommerce/order/order-details" in low_path
        or "templates/order-confirmation" in low_path
        or "azom-thankyou" in low_path
    ):
        woo_templates.append(rel_path)
        _add_profile("thankyou_page")
    elif "woocommerce/cart/" in low_path or "mini-cart" in low_path or "templates/cart" in low_path or "azom-cart" in low_path:
        woo_templates.append(rel_path)
        _add_profile("cart")
    elif (
        "woocommerce/checkout/" in low_path
        or "form-checkout" in low_path
        or "review-order" in low_path
        or "templates/checkout" in low_path
    ):
        woo_templates.append(rel_path)
        _add_profile("checkout")
    elif (
        "woocommerce/single-product" in low_path
        or "templates/single-product" in low_path
        or "azom-product" in low_path
    ):
        woo_templates.append(rel_path)
        _add_profile("single_product")
    elif "woocommerce/" in low_path:
        woo_templates.append(rel_path)
        if any(tok in low_path for tok in ("archive-product", "content-product", "loop/")):
            _add_profile("global_theme")
            catalog_wide = True
        else:
            unknown_woo.append(f"template:{rel_path}")

    # 2. PHP hooks & JS registrations inside PHP
    if kind in {"php", "woo_template"} and text:
        parsed = analyze_php_hooks(text)
        for call in parsed.get("all_calls") or ():
            c_kind = str(call.get("kind") or "")
            hook = str(call.get("hook") or "").strip()
            if not hook:
                # Dynamic hook names (variables, interpolation, building blocks
                # the analyzer cannot fold) must fail closed as unknown Woo
                # signals instead of being silently skipped.
                unknown_woo.append(
                    f"dynamic_hook:{rel_path}:{int(call.get('line') or 0)}"
                )
                continue
            if c_kind in {"remove_action", "remove_filter"}:
                if hook not in hooks_removed:
                    hooks_removed.append(hook)
            elif c_kind in {"add_action", "add_filter"}:
                if hook not in hooks_added:
                    hooks_added.append(hook)
            mapped_prof, is_wide, is_unknown = _classify_woo_hook(hook, full_text=text)
            _add_profile(mapped_prof)
            if is_wide:
                catalog_wide = True
                _add_profile("global_theme")
            if is_unknown:
                unknown_woo.append(f"hook:{hook}")

        if re.search(r"\bis_order_received_page\s*\(|\bazom_ty_", text):
            _add_profile("thankyou_page")
        if _SCOPED_PRODUCT_MARKER_RE.search(text):
            _add_profile("single_product")
        if _JS_REGISTER_RE.search(text):
            js_signals.append("php_js_registration")

    # 3. FSE / Gutenberg block markup (in HTML templates, parts, or PHP templates)
    if text and kind in {"block_template", "block_part", "html", "php", "woo_template"}:
        for bm in _BLOCK_NAME_RE.finditer(text):
            bname = bm.group(1)
            attrs = bm.group(2) or ""
            if bname not in blocks:
                blocks.append(bname)
            mapped_prof, is_unknown = _classify_block_name(bname, attrs)
            _add_profile(mapped_prof)
            if is_unknown:
                unknown_woo.append(f"block:{bname}")

    # 4. Shortcodes
    if text and kind in {"php", "woo_template", "html", "block_template", "block_part"}:
        for sm in _SHORTCODE_RE.finditer(text):
            sc = sm.group(1).lower()
            if sc in _WOO_SHORTCODE_PROFILE_MAP:
                if sc not in shortcodes:
                    shortcodes.append(sc)
                _add_profile(_WOO_SHORTCODE_PROFILE_MAP[sc])

    # 5. JS files
    if kind == "js" and text:
        js_signals.append(f"js_file:{rel_path}")
        if _JS_WOO_HINT_RE.search(text):
            low_txt = text.lower()
            if "order-received" in low_txt or "thankyou" in low_txt:
                _add_profile("thankyou_page")
            if "checkout" in low_txt or "wc_checkout_params" in low_txt:
                _add_profile("checkout")
            if "cart" in low_txt:
                _add_profile("cart")

    # 6. General non-Woo code / markup / CSS
    if not profiles and not unknown_woo:
        if kind in {"php", "js", "woo_template", "block_template", "block_part", "html"} and text.strip():
            _add_profile("global_theme")
        elif kind == "css" and (text.strip() or rel_path):
            _add_profile("css_only")

    return {
        "hooks": sorted(dict.fromkeys(hooks_added)),
        "removed_hooks": sorted(dict.fromkeys(hooks_removed)),
        "blocks": sorted(dict.fromkeys(blocks)),
        "woo_templates": sorted(dict.fromkeys(woo_templates)),
        "shortcodes": sorted(dict.fromkeys(shortcodes)),
        "js_signals": sorted(dict.fromkeys(js_signals)),
        "unknown_woo_signals": sorted(dict.fromkeys(unknown_woo)),
        "impacted_profiles": list(dict.fromkeys(profiles)),
        "catalog_wide_impact": catalog_wide,
    }


def _flatten_signal_tokens(sig: Mapping[str, Any]) -> list[str]:
    tokens: list[str] = []
    for key, prefix in (
        ("hooks", "hook"),
        ("removed_hooks", "removed_hook"),
        ("blocks", "block"),
        ("woo_templates", "woo_template"),
        ("shortcodes", "shortcode"),
        ("js_signals", "js"),
        ("unknown_woo_signals", "unknown_woo"),
    ):
        for val in sig.get(key) or ():
            tok = f"{prefix}:{val}" if not str(val).startswith(f"{prefix}:") else str(val)
            if tok not in tokens:
                tokens.append(tok)
    return tokens


@dataclass(frozen=True)
class ChangeRecord:
    """Typed diff record capturing both sides and extracted semantic signals."""

    op: str
    rel_path: str
    previous_rel_path: str | None
    before_sha256: str
    after_sha256: str
    existed_in_base: bool
    content_kind: str
    parse_status: str
    before_signals: dict[str, Any] = field(default_factory=dict)
    after_signals: dict[str, Any] = field(default_factory=dict)
    removed_signals: list[str] = field(default_factory=list)
    added_signals: list[str] = field(default_factory=list)
    impacted_profiles: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChangeImpactReport:
    """Authoritative workspace change-impact classification across all modified targets."""

    changes: list[ChangeRecord]
    detected_profiles: list[str]
    primary_profile_id: str
    functional_woo: bool
    catalog_wide_impact: bool
    has_visual_change: bool
    has_code_change: bool
    has_page_draft: bool
    has_commercial_product_edits: bool
    has_display_product_overlay: bool
    unknown_woo_signals: list[str]
    uninspectable_files: list[str]
    requires_investigation: bool
    blocking_reasons: list[str]
    changed_text_files: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "changes": [c.to_dict() for c in self.changes],
            "detected_profiles": list(self.detected_profiles),
            "primary_profile_id": self.primary_profile_id,
            "functional_woo": self.functional_woo,
            "catalog_wide_impact": self.catalog_wide_impact,
            "has_visual_change": self.has_visual_change,
            "has_code_change": self.has_code_change,
            "has_page_draft": self.has_page_draft,
            "has_commercial_product_edits": self.has_commercial_product_edits,
            "has_display_product_overlay": self.has_display_product_overlay,
            "unknown_woo_signals": list(self.unknown_woo_signals),
            "uninspectable_files": list(self.uninspectable_files),
            "requires_investigation": self.requires_investigation,
            "blocking_reasons": list(self.blocking_reasons),
            "changed_paths": sorted(self.changed_text_files.keys()),
        }


def analyze_workspace_change_impact(
    *,
    ws_root: Path | None = None,
    workspace_files: Mapping[str, str] | None = None,
    page_draft: Mapping[str, Any] | None = None,
    product_edits: Mapping[str, Any] | None = None,
) -> ChangeImpactReport:
    """Compute typed change impact from ``base/`` + ``work/`` or raw workspace files."""
    from ecom_ops.wp_ops.review.preview_coordinator import _load_page_draft, _load_product_edits

    pd = page_draft
    pe = product_edits
    records: list[ChangeRecord] = []
    changed_text_files: dict[str, str] = {}
    uninspectable: list[str] = []
    blocking_reasons: list[str] = []
    unknown_woo: list[str] = []
    profiles: list[str] = []
    catalog_wide = False
    has_visual = False
    has_code = False

    def _add_profile(p: str) -> None:
        if p and p not in profiles:
            profiles.append(p)

    if ws_root is not None:
        root = Path(ws_root)
        base_dir = root / "base"
        work_dir = root / "work"
        if pd is None and work_dir.is_dir():
            pd = _load_page_draft(work_dir)
        if pe is None and work_dir.is_dir():
            pe = _load_product_edits(work_dir)

        base_entries, base_errs = _scan_dir_entries(base_dir)
        work_entries, work_errs = _scan_dir_entries(work_dir)
        if base_errs:
            for rel, status in base_errs:
                if rel != "." and rel.lower() in _SANDBOX_META_LOWER:
                    continue
                if rel not in uninspectable:
                    uninspectable.append(rel)
                blocking_reasons.append(f"uninspectable_change:{rel}:{status}")
        if work_errs:
            for rel, status in work_errs:
                if rel != "." and rel.lower() in _SANDBOX_META_LOWER:
                    continue
                if rel not in uninspectable:
                    uninspectable.append(rel)
                blocking_reasons.append(f"uninspectable_change:{rel}:{status}")

        all_rels = sorted(
            rel
            for rel in (set(base_entries) | set(work_entries))
            if rel != "." and rel.lower() not in _SANDBOX_META_LOWER and not rel.startswith(".")
        )

        # Read both sides and detect diffs + candidate renames
        raw_items: list[tuple[str, bytes | None, str, str, bytes | None, str, str]] = []
        created_by_sha: dict[str, list[int]] = {}
        deleted_by_sha: dict[str, list[int]] = {}

        for rel in all_rels:
            in_base = rel in base_entries
            in_work = rel in work_entries
            if in_base:
                b_raw, b_txt, b_st = _read_inspected_file(base_entries[rel])
            else:
                b_raw, b_txt, b_st = None, "", "missing"
            if in_work:
                w_raw, w_txt, w_st = _read_inspected_file(work_entries[rel])
            else:
                w_raw, w_txt, w_st = None, "", "missing"

            # Check unreadable/binary/too_large on changed or unreadable entries
            bad_status = next((s for s in (w_st, b_st) if s in {"binary", "too_large", "unreadable"}), None)
            if in_base and in_work and b_raw is not None and w_raw is not None and b_raw == w_raw and bad_status is None:
                continue

            if bad_status is not None:
                # Only treat as unchanged if both sides succeeded and matched; otherwise fail closed
                if in_base and in_work and b_raw is not None and w_raw is not None and b_raw == w_raw:
                    pass
                else:
                    if rel not in uninspectable:
                        uninspectable.append(rel)
                    reason = f"uninspectable_change:{rel}:{bad_status}"
                    if reason not in blocking_reasons:
                        blocking_reasons.append(reason)

            op = "modify" if (in_base and in_work) else ("delete" if in_base else "create")
            idx = len(raw_items)
            raw_items.append((rel, b_raw, b_txt, b_st, w_raw, w_txt, w_st))
            b_sha = _sha256_hex(b_raw)
            w_sha = _sha256_hex(w_raw)
            if op == "create" and w_sha:
                created_by_sha.setdefault(w_sha, []).append(idx)
            elif op == "delete" and b_sha:
                deleted_by_sha.setdefault(b_sha, []).append(idx)

        # Match unambiguous 1:1 renames by SHA-256
        rename_created_to_deleted: dict[int, int] = {}
        consumed_deleted: set[int] = set()
        for sha_val, c_idxs in created_by_sha.items():
            d_idxs = deleted_by_sha.get(sha_val, [])
            if len(c_idxs) == 1 and len(d_idxs) == 1:
                rename_created_to_deleted[c_idxs[0]] = d_idxs[0]
                consumed_deleted.add(d_idxs[0])

        for idx, (rel, b_raw, b_txt, b_st, w_raw, w_txt, w_st) in enumerate(raw_items):
            if idx in consumed_deleted:
                continue
            in_base = b_st != "missing"
            in_work = w_st != "missing"
            prev_rel: str | None = None
            if idx in rename_created_to_deleted:
                d_idx = rename_created_to_deleted[idx]
                prev_rel, b_raw, b_txt, b_st, _wr, _wt, _ws = raw_items[d_idx]
                op = "rename"
                in_base = True
            elif in_base and in_work:
                op = "modify"
            elif in_base:
                op = "delete"
            else:
                op = "create"

            kind = _content_kind(rel)
            if in_work and w_st in {"ok", "empty"}:
                changed_text_files[rel] = w_txt
            parse_status = w_st if op != "delete" else b_st
            if w_st in {"binary", "too_large", "unreadable"}:
                parse_status = w_st
            elif b_st in {"binary", "too_large", "unreadable"}:
                parse_status = b_st

            before_sig = _extract_file_signals(prev_rel or rel, b_txt) if (in_base and b_st in {"ok", "empty"}) else {}
            after_sig = _extract_file_signals(rel, w_txt) if (in_work and w_st in {"ok", "empty"}) else {}

            before_tokens = _flatten_signal_tokens(before_sig) if before_sig else []
            after_tokens = _flatten_signal_tokens(after_sig) if after_sig else []
            removed = [t for t in before_tokens if t not in after_tokens]
            added = [t for t in after_tokens if t not in before_tokens]

            rec_profiles = list(
                dict.fromkeys(
                    [*(before_sig.get("impacted_profiles") or ()), *(after_sig.get("impacted_profiles") or ())]
                )
            )
            if any(tok.startswith("unknown_woo:") for tok in (*before_tokens, *after_tokens)):
                for tok in (*before_tokens, *after_tokens):
                    if tok.startswith("unknown_woo:"):
                        sig_name = tok.split(":", 1)[1]
                        if sig_name not in unknown_woo:
                            unknown_woo.append(sig_name)
                        br_u = f"unknown_woo_behavior:{sig_name}"
                        if br_u not in blocking_reasons:
                            blocking_reasons.append(br_u)

            if before_sig.get("catalog_wide_impact") or after_sig.get("catalog_wide_impact"):
                catalog_wide = True
            if kind in {"css", "woo_template", "block_template", "block_part", "html", "js"}:
                has_visual = True
            if kind in {"php", "woo_template", "block_template", "block_part", "js", "html"}:
                has_code = True
            if kind == "php" and any(p in rec_profiles for p in ("thankyou_page", "checkout", "cart", "single_product", "global_theme")):
                has_visual = True

            for p in rec_profiles:
                _add_profile(p)

            records.append(
                ChangeRecord(
                    op=op,
                    rel_path=rel,
                    previous_rel_path=prev_rel,
                    before_sha256=_sha256_hex(b_raw),
                    after_sha256=_sha256_hex(w_raw),
                    existed_in_base=in_base,
                    content_kind=kind,
                    parse_status=parse_status,
                    before_signals=before_sig,
                    after_signals=after_sig,
                    removed_signals=removed,
                    added_signals=added,
                    impacted_profiles=rec_profiles,
                )
            )

    if workspace_files is not None and not records and ws_root is None:
        raw_norm = {
            rel.strip().replace("\\", "/"): txt
            for rel, txt in iter_source_files(workspace_files)
            if rel.strip().replace("\\", "/").lower() not in _SANDBOX_META_LOWER
        }
        changed_text_files = dict(raw_norm)
        for rel, txt in sorted(raw_norm.items()):
            kind = _content_kind(rel)
            if not isinstance(txt, str):
                uninspectable.append(rel)
                blocking_reasons.append(f"uninspectable_change:{rel}:unreadable")
                continue
            raw_b = txt.encode("utf-8", errors="replace")
            if b"\x00" in raw_b:
                uninspectable.append(rel)
                blocking_reasons.append(f"uninspectable_change:{rel}:binary")
                records.append(
                    ChangeRecord(
                        op="create",
                        rel_path=rel,
                        previous_rel_path=None,
                        before_sha256="",
                        after_sha256=_sha256_hex(raw_b),
                        existed_in_base=False,
                        content_kind=kind,
                        parse_status="binary",
                    )
                )
                continue
            after_sig = _extract_file_signals(rel, txt)
            after_tokens = _flatten_signal_tokens(after_sig)
            rec_profiles = list(after_sig.get("impacted_profiles") or ())
            if any(tok.startswith("unknown_woo:") for tok in after_tokens):
                for tok in after_tokens:
                    if tok.startswith("unknown_woo:"):
                        sig_name = tok.split(":", 1)[1]
                        if sig_name not in unknown_woo:
                            unknown_woo.append(sig_name)
                        br_u = f"unknown_woo_behavior:{sig_name}"
                        if br_u not in blocking_reasons:
                            blocking_reasons.append(br_u)
            if after_sig.get("catalog_wide_impact"):
                catalog_wide = True
            if kind in {"css", "woo_template", "block_template", "block_part", "html", "js", "php"}:
                has_visual = True
            if kind in {"php", "woo_template", "block_template", "block_part", "js", "html"}:
                has_code = True
            for p in rec_profiles:
                _add_profile(p)
            records.append(
                ChangeRecord(
                    op="create",
                    rel_path=rel,
                    previous_rel_path=None,
                    before_sha256="",
                    after_sha256=_sha256_hex(raw_b),
                    existed_in_base=False,
                    content_kind=kind,
                    parse_status="ok" if txt else "empty",
                    before_signals={},
                    after_signals=after_sig,
                    removed_signals=[],
                    added_signals=after_tokens,
                    impacted_profiles=rec_profiles,
                )
            )

    # Fallback when synthetic caller provided a workspace root with zero changes vs base (e.g. direct evaluate calls)
    if ws_root is not None and not records and workspace_files:
        for rel, txt in sorted(iter_source_files(workspace_files)):
            norm_r = rel.strip().replace("\\", "/")
            if norm_r.lower() in _SANDBOX_META_LOWER:
                continue
            after_sig = _extract_file_signals(norm_r, txt)
            for p in after_sig.get("impacted_profiles") or ():
                _add_profile(p)
            for sig_name in after_sig.get("unknown_woo_signals") or ():
                if sig_name not in unknown_woo:
                    unknown_woo.append(sig_name)
                    blocking_reasons.append(f"unknown_woo_behavior:{sig_name}")
            changed_text_files[norm_r] = txt

    # Inspect page_draft.json separately
    has_page_draft = isinstance(pd, Mapping)
    if has_page_draft:
        body_html = str(pd.get("body_html") or "")
        for bm in _BLOCK_NAME_RE.finditer(body_html):
            prof_b, is_unk_b = _classify_block_name(bm.group(1), bm.group(2) or "")
            if prof_b:
                _add_profile(prof_b)
            elif is_unk_b:
                sig_n = f"block:{bm.group(1)}"
                unknown_woo.append(sig_n)
                blocking_reasons.append(f"unknown_woo_behavior:{sig_n}")
        for sm in _SHORTCODE_RE.finditer(body_html):
            mapped = _WOO_SHORTCODE_PROFILE_MAP.get(sm.group(1).lower())
            if mapped:
                _add_profile(mapped)
        _add_profile("landing_page")
        has_visual = True

    # Inspect product_edits.json separating pure commercial catalog fields from display overlays
    has_display_overlay = False
    has_commercial_edits = False
    if isinstance(pe, Mapping):
        if isinstance(pe.get("items"), list):
            items_to_scan = [it for it in pe["items"] if isinstance(it, Mapping)]
        else:
            items_to_scan = [pe]
        for item in items_to_scan:
            if any(k in item for k in _OVERLAY_PRODUCT_FIELDS):
                has_display_overlay = True
            if any(k in item for k in _COMMERCIAL_PRODUCT_FIELDS):
                has_commercial_edits = True
        if has_display_overlay:
            _add_profile("single_product")
            has_visual = True
        elif has_commercial_edits and not has_code:
            _add_profile("product_catalog")
        elif not profiles:
            _add_profile("product_catalog")

    # CSS-only vs mixed code: never let css_only remain primary when functional profiles exist
    functional_profiles = {"thankyou_page", "checkout", "cart", "single_product"}
    if any(p in functional_profiles or p == "global_theme" for p in profiles) and "css_only" in profiles:
        # Preserve signal record, keep specific profiles ahead of css_only
        ordered = [p for p in profiles if p != "css_only"] + ["css_only"]
        profiles = ordered

    if not profiles:
        if blocking_reasons:
            profiles = ["global_theme"]
        elif changed_text_files and all(p.lower().endswith((".css", ".scss")) for p in changed_text_files):
            profiles = ["css_only"]
        else:
            profiles = ["global_theme"]

    # Deterministic priority order for primary_profile_id while preserving full union
    priority = (
        "thankyou_page",
        "checkout",
        "cart",
        "single_product",
        "global_theme",
        "landing_page",
        "product_catalog",
        "css_only",
    )
    ordered_profiles = [p for p in priority if p in profiles]
    for p in profiles:
        if p not in ordered_profiles:
            ordered_profiles.append(p)
    primary_id = ordered_profiles[0]

    requires_investigation = bool(uninspectable or unknown_woo)
    functional_woo = bool(any(p in functional_profiles for p in ordered_profiles) or requires_investigation)

    # Detect mixed PHP/template + css_only without spurious css_only noise only if not needed; keep union crisp
    return ChangeImpactReport(
        changes=records,
        detected_profiles=ordered_profiles,
        primary_profile_id=primary_id,
        functional_woo=functional_woo,
        catalog_wide_impact=catalog_wide,
        has_visual_change=has_visual,
        has_code_change=has_code,
        has_page_draft=has_page_draft,
        has_commercial_product_edits=has_commercial_edits,
        has_display_product_overlay=has_display_overlay,
        unknown_woo_signals=sorted(dict.fromkeys(unknown_woo)),
        uninspectable_files=sorted(dict.fromkeys(uninspectable)),
        requires_investigation=requires_investigation,
        blocking_reasons=list(dict.fromkeys(blocking_reasons)),
        changed_text_files=changed_text_files,
    )


__all__ = [
    "ChangeImpactReport",
    "ChangeRecord",
    "analyze_workspace_change_impact",
]
