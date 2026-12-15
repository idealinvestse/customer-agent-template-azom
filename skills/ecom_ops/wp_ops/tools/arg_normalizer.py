"""Central forgiving argument normalizer and self-healing InvalidToolArguments enricher.

Security invariants:
- Never relaxes path traversal, sensitive file, or RBAC/HITL gates.
- Same-site full URL -> relative path normalization is strictly gated by
  ``allowed_site_hosts(site_host)`` (foreign hosts and query strings stay refused).
- Preserves raw code/content argument keys untouched by backtick stripping.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Sequence
from typing import Any

from ecom_ops.wp_ops.tools.types import ToolOutput

RAW_CONTENT_ARG_KEYS = frozenset(
    {
        "badge_text",
        "body",
        "body_html",
        "button_text",
        "changes",
        "content",
        "css",
        "custom_php",
        "description",
        "diff",
        "edits",
        "find",
        "html",
        "new_content",
        "new_text",
        "note",
        "old_text",
        "operations",
        "page_css",
        "patch",
        "preview_shim",
        "query",
        "replace",
        "replacement",
        "search",
        "short_description",
        "summary",
        "text",
        "title",
    }
)

_INT_STR_RE = re.compile(r"^[+-]?\d+$")

_URL_PATH_TOOLS = frozenset(
    {
        "wp_fetch_page_html",
        "wp_inspect_element",
        "wp_preview_page",
        "wp_get_product",
        "wp_get_page",
        "wp_resolve_render_context",
        "wp_runtime_inspect",
    }
)

_COMPONENT_SHORTHAND_TOOLS = frozenset(
    {
        "wp_search_component",
        "wp_read_theme_plugin_file",
        "wp_open_review_workspace",
        "wp_list_component_tree",
        "wp_code_index",
    }
)

_GLOBAL_ALIASES: dict[str, str] = {
    "workspace_id": "plan_id",
    "review_id": "plan_id",
    "file": "path",
    "file_path": "path",
    "filepath": "path",
    "rel_path": "path",
}

_TOOL_ALIASES: dict[str, dict[str, str]] = {
    "wp_fetch_page_html": {"url": "path", "page_url": "path"},
    "wp_inspect_element": {
        "url": "path",
        "page_url": "path",
        "css_selector": "selector",
        "focus_selector": "selector",
        "element": "selector",
        "target": "selector",
        "focus_text": "text",
        "label": "text",
    },
    "wp_preview_page": {
        "url": "path",
        "page_url": "path",
        "selector": "focus_selector",
        "css_selector": "focus_selector",
        "text": "focus_text",
        "section": "focus_section",
    },
    "wp_list_component_tree": {
        "dir": "path",
        "subdir": "path",
        "folder": "path",
        "component_kind": "kind",
        "type": "kind",
        "theme": "slug",
        "theme_slug": "slug",
        "component_slug": "slug",
    },
    "wp_search_component": {
        "pattern": "query",
        "search": "query",
        "term": "query",
        "needle": "query",
        "q": "query",
        "text": "query",
        "keyword": "query",
        "regex": "query",
        "dir": "path",
        "subdir": "path",
        "folder": "path",
        "file": "path",
        "file_path": "path",
        "filename": "path",
        "component_kind": "kind",
        "type": "kind",
        "component_slug": "slug",
        "ext": "extensions",
        "extension": "extensions",
    },
    "wp_staging_status": {
        "plan_id": "verify_plan_id",
        "target": "verify_target",
    },
    "wp_open_review_workspace": {
        "component_kind": "kind",
        "type": "kind",
        "description": "summary",
        "title": "summary",
    },
    "wp_list_products": {
        "per_page": "limit",
        "query": "search",
        "q": "search",
        "category_slug": "category",
        "category_id": "category",
        "product_category": "category",
        "page_number": "page",
    },
    "wp_list_pages": {
        "limit": "per_page",
        "query": "search",
        "q": "search",
    },
    "wp_get_product": {
        "url": "path",
        "page_url": "path",
        "id": "product_id",
    },
    "wp_get_page": {
        "url": "path",
        "page_url": "path",
        "id": "page_id",
    },
    "wp_workspace_patch_file": {
        "old": "old_text",
        "search": "old_text",
        "find": "old_text",
        "old_content": "old_text",
        "new": "new_text",
        "replace": "new_text",
        "replacement": "new_text",
        "new_content": "new_text",
        "sha256": "base_sha256",
    },
    "wp_workspace_create_file": {
        "new_text": "content",
        "text": "content",
        "body": "content",
        "new_content": "content",
    },
    "wp_workspace_fork": {
        "base_plan_id": "plan_id",
        "source_plan_id": "plan_id",
        "from_plan_id": "plan_id",
        "description": "summary",
        "title": "summary",
    },
    "wp_build_sample_data": {
        "page_type": "scenario",
        "type": "scenario",
        "limit": "product_count",
        "count": "product_count",
        "products": "product_ids",
        "search": "guide_search",
        "query": "guide_search",
    },
    "wp_workspace_page_draft": {
        "html": "body_html",
        "content": "body_html",
        "body": "body_html",
        "css": "page_css",
        "styles": "page_css",
        "type": "page_type",
        "scenario": "page_type",
        "page_slug": "slug",
        "path": "slug",
        "shell_url": "shell_path",
        "selector": "focus_selector",
        "css_selector": "focus_selector",
        "sample_data": "synthetic_context",
        "context": "synthetic_context",
    },
    "wp_code_index": {
        "pattern": "query",
        "search": "query",
        "dir": "path",
        "subdir": "path",
        "folder": "path",
        "file": "path",
        "file_path": "path",
        "filename": "path",
        "component_kind": "kind",
        "type": "kind",
        "theme": "slug",
        "theme_slug": "slug",
        "component_slug": "slug",
        "symbol": "symbols",
        "symbol_types": "symbols",
    },
    "wp_template_hierarchy": {
        "type": "context",
        "page_type": "context",
        "template_type": "context",
        "page": "slug",
        "endpoint": "slug",
        "path": "slug",
        "url": "slug",
        "theme": "theme_slug",
        "component_slug": "theme_slug",
        "theme_name": "theme_slug",
    },
    "wp_resolve_render_context": {
        "url": "path",
        "page_url": "path",
        "endpoint": "path",
        "context": "page_type",
        "type": "page_type",
        "template_type": "page_type",
        "theme": "theme_slug",
        "component_slug": "theme_slug",
        "theme_name": "theme_slug",
    },
    "wp_runtime_inspect": {
        "url": "path",
        "page_url": "path",
        "endpoint": "path",
    },
    "wc_inspect_checkout_flow": {
        "theme": "theme_slug",
        "component_slug": "theme_slug",
        "slug": "theme_slug",
        "plugins": "include_plugins",
    },
    "wc_runtime_render_confirmation": {
        "scenarios": "scenario",
        "order": "order_id",
        "require_sections": "require_all_sections",
    },
    "wc_render_order_confirmation": {
        "scenarios": "scenario",
        "require_sections": "require_all_sections",
    },
    "wc_test_purchase_flow": {
        "scenario": "scenarios",
        "require_sections": "require_all_sections",
    },
    "wp_verify_acceptance_criteria": {
        "criterion": "criteria",
        "criterion_id": "criteria",
        "criteria_id": "criteria",
    },
    "wp_verify_staging_render": {
        "fixture": "fixture_ids",
        "fixture_id": "fixture_ids",
        "probe": "render_probe",
        "samples": "rendered_samples",
    },
    "wp_browser_interact": {
        "viewport": "viewports",
        "styles": "css",
        "page_css": "css",
        "body_html": "html",
    },
    "wp_runtime_trace_hooks": {
        "hook": "hooks",
        "hook_name": "hooks",
    },
    "wp_workspace_hook_extension": {
        "php": "custom_php",
        "code": "custom_php",
        "content": "custom_php",
        "body": "custom_php",
        "priority": "hook_priority",
        "slug": "module_slug",
    },
    "wp_workspace_block_template": {
        "html": "content",
        "code": "content",
        "body": "content",
        "new_text": "content",
        "template": "template_name",
        "slug": "template_name",
        "name": "template_name",
        "sections": "include_sections",
    },
    "wp_workspace_copy_woo_template": {
        "template_name": "template",
        "path": "template",
        "slug": "template",
    },
}

_ENUM_SYNONYMS: dict[tuple[str, str], dict[str, str]] = {
    ("wp_build_sample_data", "scenario"): {
        "thank_you": "thankyou",
        "order_received": "thankyou",
        "order_confirmation": "thankyou",
        "tack": "thankyou",
        "tacksida": "thankyou",
        "takkeside": "thankyou",
        "checkout": "thankyou",
        "landing_page": "landing",
        "landningssida": "landing",
        "kampanj": "campaign",
        "compare": "comparison",
        "jamforelse": "comparison",
        "cross_sell": "upsell",
        "merforsaljning": "upsell",
    },
    ("wp_workspace_page_draft", "page_type"): {
        "thank_you": "thankyou",
        "order_received": "thankyou",
        "order_confirmation": "thankyou",
        "tack": "thankyou",
        "tacksida": "thankyou",
        "takkeside": "thankyou",
        "checkout": "thankyou",
        "landing_page": "landing",
        "landningssida": "landing",
        "kampanj": "campaign",
        "compare": "comparison",
        "jamforelse": "comparison",
        "cross_sell": "upsell",
        "merforsaljning": "upsell",
    },
    ("wp_template_hierarchy", "context"): {
        "thankyou": "woo_order_confirmation",
        "thank_you": "woo_order_confirmation",
        "order_received": "woo_order_confirmation",
        "order_confirmation": "woo_order_confirmation",
        "tacksida": "woo_order_confirmation",
        "takkeside": "woo_order_confirmation",
        "ordrebekraeftelse": "woo_order_confirmation",
        "ordrebekreftelse": "woo_order_confirmation",
        "checkout": "woo_checkout",
        "kassa": "woo_checkout",
        "kasse": "woo_checkout",
        "cart": "woo_cart",
        "varukorg": "woo_cart",
        "kurv": "woo_cart",
        "handlekurv": "woo_cart",
        "shop": "woo_shop",
        "butik": "woo_shop",
        "butikk": "woo_shop",
        "store": "woo_shop",
        "product": "woo_product",
        "single_product": "woo_product",
        "product_cat": "woo_category",
        "product_category": "woo_category",
        "woo_cat": "woo_category",
        "product_tag": "woo_tag",
        "my_account": "woo_account",
        "myaccount": "woo_account",
        "account": "woo_account",
        "mitt_konto": "woo_account",
        "frontpage": "front_page",
        "blog": "home",
        "posts": "home",
        "post": "single",
        "not_found": "404",
        "notfound": "404",
    },
}

_APPLY_OP_ALIASES: dict[str, str] = {
    "patch": "edit",
    "modify": "edit",
    "update": "edit",
    "add": "create",
    "new": "create",
    "write": "create",
    "remove": "delete",
    "create_or_edit": "upsert",
    "replace_or_create": "upsert",
}

_CURATED_EXAMPLES: dict[str, dict[str, Any]] = {
    "wp_list_component_tree": {
        "kind": "theme",
        "slug": "child-theme",
        "path": "woocommerce",
    },
    "wp_search_component": {"kind": "theme", "slug": "child-theme", "query": "woocommerce_before_shop_loop"},
    "wp_inspect_element": {"path": "/product-category/volvo/", "selector": ".products"},
    "wp_preview_page": {"path": "/", "plan_id": "wr-abcdef012345", "focus_selector": ".hero"},
    "wp_fetch_page_html": {"path": "/", "selector": "main"},
    "wp_read_theme_plugin_file": {"kind": "theme", "slug": "child-theme", "path": "style.css", "start_line": 1, "end_line": 80},
    "wp_workspace_read_file": {"plan_id": "wr-abcdef012345", "path": "style.css", "start_line": 1, "end_line": 80},
    "wp_workspace_patch_file": {"plan_id": "wr-abcdef012345", "path": "style.css", "old_text": "color: #000;", "new_text": "color: #111;"},
    "wp_workspace_create_file": {"plan_id": "wr-abcdef012345", "path": "assets/custom.css", "content": ".hero { gap: 16px; }\n"},
    "wp_workspace_apply_changes": {
        "plan_id": "wr-abcdef012345",
        "changes": [{"path": "style.css", "op": "edit", "edits": [{"old_text": "a", "new_text": "b"}]}],
    },
    "wp_open_review_workspace": {"kind": "theme", "slug": "", "summary": "Kort beskrivning (max 200 tecken)"},
    "wp_list_products": {"search": "volvo", "limit": 10, "category": "volvo", "page": 1},
    "wp_list_pages": {"search": "kontakt", "per_page": 10},
    "wp_get_product": {"product_id": 123},
    "wp_get_page": {"page_id": 42},
    "wp_workspace_status": {"plan_id": "wr-abcdef012345"},
    "wp_workspace_fork": {"plan_id": "wr-abcdef012345", "summary": "Variant B (låst plan eller A/B)"},
    "wp_build_sample_data": {"scenario": "thankyou", "product_count": 2, "currency": "DKK"},
    "wp_workspace_page_draft": {
        "plan_id": "wr-abcdef012345",
        "slug": "azom-thankyou-sandbox",
        "title": "Tak for din ordre",
        "page_type": "thankyou",
        "shell_path": "/",
        "body_html": "<section class='az-ty'><h1>Tak for din ordre</h1></section>",
    },
    "wp_code_index": {"kind": "theme", "slug": "child-theme", "query": "woocommerce_thankyou"},
    "wp_template_hierarchy": {"context": "woo_checkout", "slug": "checkout"},
    "wp_resolve_render_context": {"path": "/checkout/order-received/"},
    "wp_inspect_page_builder": {},
    "wc_inspect_checkout_flow": {},
    "wc_inspect_product_layout": {"product_id": 501},
    "wc_inspect_active_hooks": {"hook_filter": "thankyou"},
    "wc_build_order_fixture": {"scenario": "paid_order", "currency": "NOK"},
    "wp_workspace_block_template": {
        "plan_id": "wr-0123456789ab",
        "template_name": "order-confirmation",
        "use_starter": True,
    },
    "wp_workspace_hook_extension": {
        "plan_id": "wr-0123456789ab",
        "preset": "thankyou_sections",
        "scope": "single_product",
    },
    "wc_render_order_confirmation": {"plan_id": "wr-0123456789ab", "scenario": "paid_order"},
    "wc_test_purchase_flow": {"plan_id": "wr-0123456789ab"},
    "wp_compare_rendered_changes": {"plan_id": "wr-0123456789ab"},
    "wp_verify_deploy_coverage": {"plan_id": "wr-0123456789ab"},
    "wp_runtime_inspect": {"plan_id": "wr-0123456789ab"},
    "wp_runtime_trace_hooks": {"plan_id": "wr-0123456789ab"},
    "wc_runtime_create_order": {"plan_id": "wr-0123456789ab", "scenario": "paid_order"},
    "wc_runtime_render_confirmation": {"plan_id": "wr-0123456789ab", "scenario": "paid_order"},
    "wc_runtime_test_product": {"plan_id": "wr-0123456789ab", "product_id": 501},
    "wp_browser_interact": {"plan_id": "wr-0123456789ab", "viewports": ["mobile_small", "desktop"]},
    "wp_browser_console": {"plan_id": "wr-0123456789ab"},
    "wp_visual_regression": {
        "plan_id": "wr-0123456789ab",
        "baseline_screenshot": "base-desktop.png",
        "candidate_screenshot": "sandbox-desktop.png",
    },
    "wp_verify_change_scope": {"plan_id": "wr-0123456789ab", "intended_scope": "single_product", "intended_product_ids": [501]},
    "wp_verify_acceptance_criteria": {"plan_id": "wr-0123456789ab"},
    "wp_runtime_diagnose": {"plan_id": "wr-0123456789ab"},
    "wp_runtime_reset": {"plan_id": "wr-0123456789ab"},
}


def strip_outer_backticks(value: str) -> str:
    trimmed = value.strip()
    if len(trimmed) >= 2 and trimmed.startswith("`") and trimmed.endswith("`"):
        return trimmed.strip("`").strip()
    return value


def normalize_same_site_url_path(
    raw_path: str,
    site_canonical_url: str | None,
    *,
    site_aliases: Sequence[str] | None = None,
) -> str:
    """Convert a same-site ``http(s)://...`` URL to a relative path (stripping ``#fragment``).

    Supports both ``site_canonical_url`` and configured hostname ``site_aliases``.
    Foreign hosts and query strings (``?``) are returned unchanged so downstream
    ``validate_preview_path`` fails closed with ``PreviewPathRefused``.
    """
    text = str(raw_path or "").strip()
    if not text or not text.lower().startswith(("http://", "https://")):
        return raw_path
    if "?" in text or not site_canonical_url:
        return raw_path
    try:
        parsed_url = urllib.parse.urlparse(text)
        parsed_site = urllib.parse.urlparse(str(site_canonical_url).strip())
    except ValueError:
        return raw_path
    url_host = (parsed_url.hostname or "").strip().lower().rstrip(".")
    site_host = (parsed_site.hostname or "").strip().lower().rstrip(".")
    if not url_host or not site_host or parsed_url.query:
        return raw_path
    from ecom_ops.integrations.wp.http_guard import allowed_site_hosts

    valid_hosts = set(allowed_site_hosts(site_host))
    for raw_alias in site_aliases or ():
        alias = str(raw_alias or "").strip().lower().rstrip(".")
        if alias.startswith(("http://", "https://")):
            alias = (urllib.parse.urlparse(alias).hostname or "").strip().lower().rstrip(".")
        if "." in alias and "/" not in alias and " " not in alias and re.fullmatch(r"[a-z0-9.-]{3,120}", alias):
            valid_hosts.update(allowed_site_hosts(alias))

    if url_host not in valid_hosts:
        return raw_path
    rel_path = parsed_url.path or "/"
    if not rel_path.startswith("/"):
        rel_path = "/" + rel_path
    return rel_path


def _normalize_apply_changes_list(raw_changes: Any) -> Any:
    if not isinstance(raw_changes, list):
        return raw_changes
    normalized_items: list[Any] = []
    for raw_item in raw_changes:
        if not isinstance(raw_item, dict):
            normalized_items.append(raw_item)
            continue
        item = {k: v for k, v in raw_item.items() if v is not None}
        for alias in ("file", "file_path", "filepath", "rel_path"):
            if alias in item and "path" not in item:
                item["path"] = item.pop(alias)
        if isinstance(item.get("path"), str):
            item["path"] = strip_outer_backticks(item["path"])
        raw_op = item.get("op")
        if isinstance(raw_op, str):
            low_op = strip_outer_backticks(raw_op).strip().lower()
            item["op"] = _APPLY_OP_ALIASES.get(low_op, low_op)
        op = item.get("op")

        # Normalize nested edits items if present
        if isinstance(item.get("edits"), list):
            norm_edits: list[Any] = []
            for raw_edit in item["edits"]:
                if not isinstance(raw_edit, dict):
                    norm_edits.append(raw_edit)
                    continue
                ed = {k: v for k, v in raw_edit.items() if v is not None}
                for alias in ("old", "search", "find"):
                    if alias in ed and "old_text" not in ed:
                        ed["old_text"] = ed.pop(alias)
                for alias in ("new", "replace", "replacement"):
                    if alias in ed and "new_text" not in ed:
                        ed["new_text"] = ed.pop(alias)
                norm_edits.append(ed)
            item["edits"] = norm_edits

        # Lift flat edit shorthand {path, op: "edit"|"upsert", old_text, new_text} -> edits: [...]
        if op in {"edit", "upsert"} and "edits" not in item:
            old_val = None
            old_key = None
            for k in ("old_text", "old", "search", "find"):
                if k in item:
                    old_key = k
                    old_val = item[k]
                    break
            new_val = None
            new_key = None
            for k in ("new_text", "new", "replace", "replacement"):
                if k in item:
                    new_key = k
                    new_val = item[k]
                    break
            if old_key is not None and new_key is not None:
                item.pop(old_key, None)
                item.pop(new_key, None)
                item["edits"] = [{"old_text": old_val, "new_text": new_val}]

        if op in {"create", "upsert"} and "content" not in item:
            for alias in ("new_content", "text", "body", "new_text"):
                if alias in item:
                    item["content"] = item.pop(alias)
                    break

        normalized_items.append(item)
    return normalized_items


def _coerce_by_schema(cleaned: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    props = schema.get("properties")
    if not isinstance(props, dict):
        return cleaned
    for key, val in list(cleaned.items()):
        prop = props.get(key)
        if not isinstance(prop, dict):
            continue
        prop_type = prop.get("type")
        if prop_type == "integer":
            if type(val) is str:
                stripped = val.strip()
                if _INT_STR_RE.fullmatch(stripped):
                    cleaned[key] = int(stripped)
        elif prop_type == "boolean":
            if type(val) is str:
                low = val.strip().lower()
                if low == "true":
                    cleaned[key] = True
                elif low == "false":
                    cleaned[key] = False
        elif prop_type == "array":
            items_schema = prop.get("items")
            item_type = items_schema.get("type") if isinstance(items_schema, dict) else None
            if isinstance(val, str) and (item_type in {None, "string"}):
                stripped = val.strip()
                if stripped:
                    cleaned[key] = [stripped]
            elif isinstance(val, dict) and (item_type in {None, "object"}):
                cleaned[key] = [val]
            elif type(val) is int and item_type == "integer":
                cleaned[key] = [val]
    return cleaned


def normalize_tool_arguments(
    name: str,
    arguments: dict[str, Any],
    schema: dict[str, Any] | None = None,
    *,
    site_canonical_url: str | None = None,
    site_aliases: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Normalize tool arguments: strip None/backticks, map safe aliases, normalize same-site URLs, coerce types."""
    cleaned: dict[str, Any] = {}
    for raw_key, raw_val in arguments.items():
        if isinstance(raw_key, str):
            norm_key = raw_key.strip().strip("`").strip() or raw_key
        else:
            norm_key = raw_key
        if raw_val is None:
            continue
        val: Any = raw_val
        if isinstance(norm_key, str) and norm_key not in RAW_CONTENT_ARG_KEYS:
            if isinstance(val, str):
                val = strip_outer_backticks(val)
            elif isinstance(val, list):
                val = [strip_outer_backticks(item) if isinstance(item, str) else item for item in val]
        if norm_key not in cleaned:
            cleaned[norm_key] = val

    props = schema.get("properties") if isinstance(schema, dict) else None
    allowed_keys = set(props) if isinstance(props, dict) else set()

    # 1. Global safe aliases (only when target is allowed and absent)
    for alias, target in _GLOBAL_ALIASES.items():
        if alias in cleaned and target in allowed_keys and target not in cleaned:
            cleaned[target] = cleaned.pop(alias)

    # 2. Component shorthand aliases (theme/theme_slug/plugin/plugin_slug)
    if name in _COMPONENT_SHORTHAND_TOOLS and {"kind", "slug"}.issubset(allowed_keys):
        for alias, comp_kind in (
            ("theme", "theme"),
            ("theme_slug", "theme"),
            ("plugin", "plugin"),
            ("plugin_slug", "plugin"),
        ):
            if alias in cleaned and "slug" not in cleaned:
                raw_slug = cleaned.pop(alias)
                if "kind" not in cleaned:
                    cleaned["kind"] = comp_kind
                cleaned["slug"] = raw_slug

    # 3. Per-tool canonical aliases (only when target is allowed and absent)
    tool_alias_map = _TOOL_ALIASES.get(name)
    if tool_alias_map:
        for alias, target in tool_alias_map.items():
            if alias in cleaned and target in allowed_keys:
                if target not in cleaned:
                    cleaned[target] = cleaned.pop(alias)
                elif cleaned[target] == cleaned[alias]:
                    cleaned.pop(alias)

    # 4. Special structural conveniences
    if name == "wp_inspect_element" and isinstance(cleaned.get("selector"), list):
        if "selectors" in allowed_keys and "selectors" not in cleaned:
            cleaned["selectors"] = cleaned.pop("selector")

    if name == "wp_open_review_workspace":
        base_pid = cleaned.get("base_plan_id")
        if isinstance(base_pid, str) and base_pid.strip() and "kind" not in cleaned:
            cleaned["kind"] = "theme"

    if name == "wp_workspace_apply_changes" and "changes" in cleaned:
        cleaned["changes"] = _normalize_apply_changes_list(cleaned["changes"])

    if name == "wp_code_index":
        if isinstance(cleaned.get("symbols"), list) and not cleaned["symbols"]:
            cleaned.pop("symbols", None)
        if isinstance(cleaned.get("query"), str) and not cleaned["query"].strip():
            cleaned.pop("query", None)

    if name == "wp_search_component":
        raw_slug = cleaned.get("slug")
        if isinstance(raw_slug, str) and ("." in raw_slug or "/" in raw_slug):
            if not cleaned.get("path"):
                cleaned["path"] = raw_slug.strip().lstrip("/")
            cleaned.pop("slug", None)
        if isinstance(cleaned.get("extensions"), list) and not cleaned["extensions"]:
            cleaned.pop("extensions", None)
        if cleaned.get("plan_id") is not None and ("kind" in cleaned or "slug" in cleaned):
            if cleaned.get("kind") == "plugin" and cleaned.get("slug"):
                cleaned.pop("plan_id", None)
            else:
                cleaned.pop("kind", None)
                cleaned.pop("slug", None)

    if name == "wp_template_hierarchy":
        raw_slug = cleaned.get("slug")
        if isinstance(raw_slug, str) and "/" in raw_slug:
            parts = [p for p in raw_slug.strip().split("/") if p]
            if parts:
                cleaned["slug"] = parts[-1]
            else:
                cleaned.pop("slug", None)
                if not cleaned.get("context"):
                    cleaned["context"] = "front_page"
        raw_ctx = cleaned.get("context")
        if isinstance(raw_ctx, str) and "/" in raw_ctx:
            ctx_parts = [p for p in raw_ctx.strip().split("/") if p]
            if ctx_parts:
                cleaned["context"] = ctx_parts[-1]
            else:
                cleaned["context"] = "front_page"
        if not cleaned.get("context") and isinstance(cleaned.get("slug"), str) and cleaned["slug"].strip():
            norm_slug = cleaned["slug"].strip().lower().replace("-", "_").replace(" ", "_")
            hier_syns = _ENUM_SYNONYMS.get(("wp_template_hierarchy", "context"), {})
            cleaned["context"] = hier_syns.get(norm_slug, "page")

    # 4b. Safe enum synonym normalization
    for (tool_name, field_name), syn_map in _ENUM_SYNONYMS.items():
        if name == tool_name and isinstance(cleaned.get(field_name), str):
            norm_val = cleaned[field_name].strip().lower().replace("-", "_").replace(" ", "_")
            if norm_val in syn_map:
                cleaned[field_name] = syn_map[norm_val]

    # 5. Same-site full URL -> relative path normalization (strictly host-allowlisted)
    if name in _URL_PATH_TOOLS and isinstance(cleaned.get("path"), str) and site_canonical_url:
        cleaned["path"] = normalize_same_site_url_path(
            cleaned["path"], site_canonical_url, site_aliases=site_aliases
        )

    # 6. Schema-driven safe scalar/array coercion
    if isinstance(schema, dict):
        cleaned = _coerce_by_schema(cleaned, schema)

    return cleaned


def _sample_value_for_prop(prop_name: str, prop: dict[str, Any]) -> Any:
    enum_vals = prop.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]
    prop_type = prop.get("type")
    if prop_type == "integer":
        minimum = prop.get("minimum")
        return int(minimum) if isinstance(minimum, int) else 1
    if prop_type == "boolean":
        return True
    if prop_type == "array":
        items = prop.get("items")
        if isinstance(items, dict):
            return [_sample_value_for_prop(prop_name, items)]
        return []
    if prop_type == "object":
        return {}
    if prop_name == "plan_id":
        return "wr-abcdef012345"
    if prop_name == "site_id":
        return "azom-no"
    if prop_name == "path":
        return "/"
    return f"<{prop_name}>"


def synthesize_tool_example(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Return a concise valid minimal example call dict for ``name``."""
    curated = _CURATED_EXAMPLES.get(name)
    if curated is not None:
        return dict(curated)
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        return {}
    required = [k for k in (schema.get("required") or []) if isinstance(k, str) and k in props]
    example: dict[str, Any] = {}
    for key in required:
        example[key] = _sample_value_for_prop(key, props[key])
    if not example:
        for key in sorted(props):
            if key == "site_id":
                continue
            example[key] = _sample_value_for_prop(key, props[key])
            if len(example) >= 2:
                break
    return example


def compact_argument_types(schema: dict[str, Any]) -> dict[str, str]:
    """Build compact ``{arg_name: type/enum}`` summary from a JSON schema."""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return {}
    out: dict[str, str] = {}
    for key in sorted(props):
        prop = props[key]
        if not isinstance(prop, dict):
            continue
        p_type = str(prop.get("type") or "any")
        enum_vals = prop.get("enum")
        if isinstance(enum_vals, list) and enum_vals:
            joined = "|".join(str(v) for v in enum_vals[:8])
            out[key] = f"{p_type}[{joined}]"
        elif p_type == "array" and isinstance(prop.get("items"), dict):
            item_t = str(prop["items"].get("type") or "any")
            out[key] = f"array<{item_t}>"
        else:
            out[key] = p_type
    return out


def enrich_invalid_tool_arguments(
    name: str,
    schema: dict[str, Any] | None,
    output: ToolOutput,
) -> ToolOutput:
    """Ensure every ``InvalidToolArguments`` error carries actionable recovery fields."""
    data = output.data
    if not isinstance(data, dict):
        return output
    if data.get("ok") is not False or data.get("error_class") != "InvalidToolArguments":
        return output
    if not isinstance(schema, dict):
        return output

    enriched = dict(data)
    props = schema.get("properties")
    sorted_allowed = sorted(props) if isinstance(props, dict) else []
    required_list = [k for k in (schema.get("required") or []) if isinstance(k, str)]

    if "allowed_arguments" not in enriched:
        enriched["allowed_arguments"] = sorted_allowed
    if required_list and "required_arguments" not in enriched:
        enriched["required_arguments"] = required_list
    if "argument_types" not in enriched:
        arg_types = compact_argument_types(schema)
        if arg_types:
            enriched["argument_types"] = arg_types
    if "example" not in enriched:
        enriched["example"] = synthesize_tool_example(name, schema)
    if not enriched.get("hint"):
        req_note = f" Obligatoriska: {', '.join(required_list)}." if required_list else ""
        enriched["hint"] = (
            f"Ogiltiga argument för {name}.{req_note} "
            f"Tillåtna argument: {', '.join(sorted_allowed) or 'inga'}. "
            "Se 'example' för giltigt anropsformat."
        )
    return ToolOutput(
        enriched,
        site_id=output.site_id,
        operation_ids=output.operation_ids,
        attachments=output.attachments,
        review_stage_plan_id=output.review_stage_plan_id,
    )


__all__ = [
    "RAW_CONTENT_ARG_KEYS",
    "compact_argument_types",
    "enrich_invalid_tool_arguments",
    "normalize_same_site_url_path",
    "normalize_tool_arguments",
    "strip_outer_backticks",
    "synthesize_tool_example",
]
