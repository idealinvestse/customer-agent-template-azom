"""Authenticated HMAC-SHA256 client for the ``azom-ops-bridge`` WordPress plugin.

Default posture is mock-first and fail-closed:
- In ``AZOM_USE_MOCK=1``, uses deterministic ``InMemoryWpBridgeTransport``.
- Live egress requires ``AZOM_USE_MOCK=0``, ``AZOM_WP_BRIDGE_ENABLED=1``,
  ``AZOM_WP_DEPLOY_KILL`` unset, and a per-site ``WP_BRIDGE_SECRET_<SITE_ID>``
  of at least 32 characters.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from ecom_ops.integrations._http_guard import pinned_https_request
from ecom_ops.runtime_env import env_flag
from ecom_ops.security import SecurityError
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.models import Site

_MIN_SECRET_LEN = 32
_BLOCKED_DROPIN_FILES = frozenset(
    {
        "advanced-cache.php",
        "db.php",
        "db-error.php",
        "install.php",
        "maintenance.php",
        "object-cache.php",
        "php-error.php",
        "fatal-error-handler.php",
        "sunrise.php",
        "blog-deleted.php",
        "blog-inactive.php",
        "blog-suspended.php",
    }
)
_BRIDGE_PLUGIN_FILE = "azom-ops-bridge/azom-ops-bridge.php"
_BRIDGE_SLUG = "azom-ops-bridge"
_SEO_ALLOWED_OBJECT_TYPES = frozenset({"product", "page", "post", "term"})
_SEO_ALLOWED_META_FIELDS = frozenset(
    {
        "meta_title",
        "meta_description",
        "focus_keyphrase",
        "canonical",
        "robots",
        "og_title",
        "og_description",
        "schema_type",
        "slug",
        "title",
        "excerpt",
    }
)
_SEO_ALLOWED_MEDIA_FIELDS = frozenset({"alt_text", "title", "caption", "description"})
_BRIDGE_VERSION = "2.3.0"
_BRIDGE_SCHEMA_VERSION = 2
_BRIDGE_CAPABILITIES: tuple[str, ...] = (
    "async_jobs",
    "cache_flush_scoped",
    "canary_probe",
    "cron_status",
    "custom_styles",
    "dual_secret_rotation",
    "etag_conditional",
    "files_manifest",
    "files_search",
    "files_tree",
    "i18n_catalog",
    "i18n_elementor",
    "i18n_elementor_list",
    "i18n_packs",
    "i18n_site_strings",
    "log_summary",
    "maintenance_woo_block",
    "options_allowlist",
    "pages_read",
    "pages_upsert",
    "performance_diagnostics",
    "plugin_lifecycle",
    "products_conditional_update",
    "security_audit",
    "seo_batch",
    "seo_diagnostics",
    "seo_redirects",
    "shop_intel_bundle",
    "snapshots",
    "staging_order_confirmation_test",
    "staging_safety",
    "theme_architecture",
    "translations",
    "vault_gc",
    "woo_config",
    "woo_diagnostics",
)
_BRIDGE_LIMITS: dict[str, int] = {
    "max_apply_files": 50,
    "max_apply_total_bytes": 1048576,
    "max_file_bytes": 65536,
    "max_snapshot_read_bytes": 1048576,
    "max_tree_entries": 500,
    "max_manifest_files": 500,
    "max_tree_depth": 4,
    "max_search_matches": 100,
    "max_canary_paths": 6,
    "max_cache_flush_items": 20,
    "max_seo_batch_items": 50,
    "max_i18n_catalog_bytes": 524288,
    "max_i18n_elementor_patches": 200,
    "max_autoupdate_changes": 100,
    "max_jobs": 30,
    "max_audit_log_entries": 100,
    "rate_limit_failures": 30,
    "rate_limit_window_sec": 300,
}
_ALLOWED_OPTIONS: dict[str, str] = {
    "blog_public": "bool_int",
    "blogname": "text_255",
    "blogdescription": "text_500",
    "posts_per_page": "int_1_100",
    "woocommerce_calc_taxes": "yes_no",
    "woocommerce_enable_guest_checkout": "yes_no",
    "woocommerce_manage_stock": "yes_no",
    "woocommerce_notify_low_stock_amount": "int_0_10000",
    "woocommerce_default_country": "woo_country",
    "woocommerce_currency": "currency_3",
    "woocommerce_price_num_decimals": "int_0_4",
    "woocommerce_enable_reviews": "yes_no",
}
_FORBIDDEN_OPTIONS = frozenset(
    {
        "siteurl",
        "home",
        "admin_email",
        "users_can_register",
        "default_role",
        "active_plugins",
        "active_sitewide_plugins",
        "template",
        "stylesheet",
        "db_version",
        "cron",
        "rewrite_rules",
        "auth_key",
        "secure_auth_key",
        "logged_in_key",
        "nonce_key",
    }
)
_BLOCKED_CANARY_PREFIXES = ("/wp-admin", "/wp-login", "/wp-json", "/xmlrpc", "/wp-cron.php")
_I18N_ALLOWED_LOCALES = frozenset({"da_DK", "nb_NO", "sv_SE"})
_I18N_ALLOWED_PACK_TYPES = frozenset({"core", "plugin", "theme"})
_I18N_ALLOWED_ELEMENTOR_POST_TYPES = frozenset({"page", "post", "product", "elementor_library"})
_I18N_ALLOWED_SITE_SCOPES = frozenset(
    {
        "menus",
        "widgets",
        "theme_mods",
        "fse_templates",
        "woo_emails",
        "seo_globals",
        "woo_store_strings",
        "all",
    }
)
_I18N_ALLOWED_CATALOG_SCOPES = frozenset(
    {"loco_plugin", "loco_theme", "wp_plugin", "wp_theme", "theme", "plugin"}
)
_I18N_ELEMENTOR_HTML_KEYS = frozenset(
    {
        "editor",
        "html",
        "tab_content",
        "alert_description",
        "description",
        "testimonial_content",
        "slide_description",
    }
)
_I18N_ELEMENTOR_TEXT_KEYS = frozenset(
    {
        "title",
        "title_text",
        "description_text",
        "text",
        "caption",
        "heading",
        "button_text",
        "prefix",
        "suffix",
        "placeholder",
        "label",
        "tab_title",
        "alert_title",
        "sub_title",
        "subtitle",
        "before_text",
        "highlighted_text",
        "after_text",
        "ribbon_title",
        "testimonial_name",
        "testimonial_job",
        "field_label",
        "accordion_title",
        "slide_heading",
    }
)
_I18N_ALLOWED_WIDGET_OPTIONS = frozenset(
    {"widget_text", "widget_block", "widget_custom_html", "widget_nav_menu"}
)
_I18N_ALLOWED_WOO_EMAIL_KEYS = frozenset(
    {
        "subject",
        "heading",
        "additional_content",
        "subject_paid",
        "subject_downloadable",
        "heading_downloadable",
    }
)
_I18N_ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS = frozenset(
    {"woocommerce_email_footer_text", "woocommerce_email_from_name"}
)
_I18N_ALLOWED_WOO_STORE_OPTIONS = frozenset(
    {
        "woocommerce_demo_store_notice",
        "woocommerce_checkout_privacy_policy_text",
        "woocommerce_registration_privacy_policy_text",
        "wapf_add_to_cart_text",
    }
)
_I18N_ALLOWED_WC_FIELDS_OPTIONS = frozenset(
    {"wc_fields_billing", "wc_fields_shipping", "wc_fields_additional"}
)
_I18N_ALLOWED_FKCART_KEYS = frozenset(
    {
        "cart_heading",
        "coupon_placeholder_text",
        "coupon_heading",
        "coupon_button_text",
        "saving_text",
        "shipping_tax_calculation_text",
        "reset_to_variations",
        "continue_shopping_text",
        "checkout_button_text",
        "empty_cart_heading",
        "empty_cart_description",
        "empty_cart_button_text",
        "upsell_heading",
        "reward_title",
        "reward_free_shipping_text",
        "reward_discount_text",
        "reward_free_gift_text",
        "reward_completed_text",
        "order_summary_heading",
        "subtotal_text",
        "shipping_text",
        "discount_text",
        "tax_text",
        "total_text",
    }
)
_I18N_ALLOWED_SEO_GLOBAL_OPTIONS = frozenset({"wpseo_titles", "rank-math-options-titles"})
_I18N_ALLOWED_AIOSEO_OPTIONS = frozenset({"aioseo_options", "aioseo_options_dynamic"})
_I18N_ALLOWED_AIOSEO_BREADCRUMB_KEYS = frozenset(
    {"homepageLabel", "breadcrumbPrefix", "archiveFormat", "searchResultFormat", "errorFormat404"}
)
_I18N_ALLOWED_AIOSEO_SEARCH_KEYS = frozenset(
    {"title", "metaDescription", "titleFormat", "descriptionFormat", "siteTitle"}
)
_I18N_DENIED_THEME_MOD_FIRST_SEGMENTS = frozenset(
    {
        "sidebars_widgets",
        "nav_menu_locations",
        "custom_css_post_id",
        "custom_logo",
        "background_image",
        "background_color",
        "header_textcolor",
        "background_preset",
        "background_position_x",
        "background_position_y",
        "background_size",
        "background_repeat",
        "background_attachment",
    }
)
_I18N_KT_WOOMAIL_KEY_RE = re.compile(
    r"^(?:[a-z0-9_]+_(?:subtitle|body|heading|additional_content|subject)|footer_credit|placeholder_[a-z0-9_]+)$",
    re.IGNORECASE,
)
_I18N_WC_FIELDS_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}\.(?:label|placeholder)$")
_I18N_WAPF_FIELD_RE = re.compile(
    r"^fields\.\d+\.(?:label|description|placeholder|options\.default|options\.choices\.\d+\.label)$"
)
_I18N_DENIED_SEO_GLOBAL_KEY_RE = re.compile(
    r"(?:noindex|disable|strip|hide|remove|schema|image|img|logo|icon|id|twitter|facebook|social|redirect|sitemap)",
    re.IGNORECASE,
)
_I18N_BAD_BLOCK_COMMENT_RE = re.compile(
    r'<\s*script\b|javascript\s*:|vbscript\s*:|\bon[a-z]+\s*=|"on(?:click|error|load|mouseover|mouseenter|mouseleave|focus|blur|submit|change|input|keydown|keyup|keypress|mousedown|mouseup|pointer[a-z]+|touch[a-z]+|animation[a-z]+|transition[a-z]+)"\s*:|<\?',
    re.IGNORECASE,
)
_I18N_BLOCK_COMMENT_RE = re.compile(r"<!--\s*/?wp:[a-z0-9_/-]+(?:\s+[\s\S]*?)?-->", re.IGNORECASE)
_I18N_DENIED_SECRET_KEY_RE = re.compile(
    r"(?:secret|token|key|pass|passwd|api|pixel|ga4|gtm|fbq|analytics|webhook|dsn|oauth|auth|private|license|licence|recipient|password|client_id|merchant)",
    re.IGNORECASE,
)
_I18N_WOO_EMAIL_OPT_RE = re.compile(
    r"^woocommerce_(?:new_order|cancelled_order|failed_order|customer_[a-z0-9_]+)_settings$"
)


def _is_safe_i18n_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u or "\x00" in u:
        return False
    low = u.lower()
    if low.startswith(("javascript:", "vbscript:", "data:")):
        return False
    return u.startswith(("/", "#")) or low.startswith(("https://", "mailto:", "tel:"))


def _is_forbidden_theme_mod_key(key: str) -> bool:
    if not key:
        return True
    segs = key.split(".")
    if len(segs) > 6:
        return True
    if segs[0] in _I18N_DENIED_THEME_MOD_FIRST_SEGMENTS:
        return True
    for seg in segs:
        if not seg or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", seg) or _I18N_DENIED_SECRET_KEY_RE.search(seg):
            return True
    return False


def _is_allowed_aioseo_key(key: str) -> bool:
    if not key or ".." in key:
        return False
    segs = key.split(".")
    if len(segs) < 2 or len(segs) > 8:
        return False
    for seg in segs:
        if not seg or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", seg) or _I18N_DENIED_SECRET_KEY_RE.search(seg):
            return False
    if segs[0] == "breadcrumbs":
        return len(segs) == 2 and segs[1] in _I18N_ALLOWED_AIOSEO_BREADCRUMB_KEYS
    if segs[0] == "searchAppearance":
        return segs[-1] in _I18N_ALLOWED_AIOSEO_SEARCH_KEYS
    return False


def _set_nested_dict_key(target: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = dotted_key.split(".")
    cur: Any = target
    for idx, seg in enumerate(parts[:-1]):
        next_is_idx = parts[idx + 1].isdigit()
        if isinstance(cur, list):
            if not seg.isdigit():
                return
            i = int(seg)
            while len(cur) <= i:
                cur.append([] if next_is_idx else {})
            if not isinstance(cur[i], (dict, list)):
                cur[i] = [] if next_is_idx else {}
            cur = cur[i]
        elif isinstance(cur, dict):
            nxt = cur.get(seg)
            if not isinstance(nxt, (dict, list)):
                nxt = [] if next_is_idx else {}
                cur[seg] = nxt
            cur = nxt
    last = parts[-1]
    if isinstance(cur, list) and last.isdigit():
        i = int(last)
        while len(cur) <= i:
            cur.append(None)
        cur[i] = value
    elif isinstance(cur, dict):
        cur[last] = value


def _validate_mock_block_html(raw: str) -> str:
    for m in _I18N_BLOCK_COMMENT_RE.finditer(raw):
        if _I18N_BAD_BLOCK_COMMENT_RE.search(m.group(0)):
            raise _bridge_error(
                400,
                "Gutenberg block comment contains forbidden script or event-handler payload.",
                error_code="invalid_block_comment",
            )
    return raw


class BridgeError(SecurityError):
    """Structured error raised by ``azom-ops-bridge`` transports."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        error_code: str = "",
        retryable: bool = False,
        bridge_response: dict[str, Any] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.http_status = int(status)
        self.error_code = str(error_code or "")
        self.retryable = bool(retryable)
        self.bridge_response = bridge_response
        self.details = (
            dict(details)
            if details is not None
            else (dict(bridge_response) if isinstance(bridge_response, dict) else {})
        )
        uncertain_codes = {"transport_error", "invalid_json_response", "unexpected_response_shape"}
        definitive_codes = {"invalid_timeout", "invalid_job_id", "invalid_change_id"}
        if self.error_code in definitive_codes:
            self.definitive_rejection = True
        elif self.status in {400, 401, 403, 404, 405, 409, 410, 412, 413, 415, 422} and (
            self.error_code not in uncertain_codes
        ):
            self.definitive_rejection = True
        else:
            self.definitive_rejection = False
        self.outcome = "rejected" if self.definitive_rejection else "unknown"


class BridgeHostMismatch(BridgeError):
    """Raised when live Bridge ``home_host`` does not match the registered site host."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.definitive_rejection = True
        self.outcome = "rejected"


class BridgeEnvironmentMismatch(BridgeError):
    """Raised when a live staging Bridge unexpectedly reports a production WP environment."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.definitive_rejection = True
        self.outcome = "rejected"


def _canonical_seo_sha256(snapshot: dict[str, Any]) -> str:
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _plugin_slug_from_file(plugin_file: str) -> str:
    clean = str(plugin_file or "").replace("\\", "/").strip("/")
    if "/" in clean:
        return clean.split("/", 1)[0]
    return clean[:-4] if clean.lower().endswith(".php") else clean


def _is_bridge_plugin(plugin_file: str) -> bool:
    slug = _plugin_slug_from_file(plugin_file).lower()
    return slug == _BRIDGE_SLUG or str(plugin_file or "").strip().lower() == _BRIDGE_PLUGIN_FILE


def _bridge_error(
    status: int,
    message: str,
    response: dict[str, Any] | None = None,
    *,
    error_code: str = "",
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> BridgeError:
    payload = (
        dict(response)
        if response is not None
        else {
            **dict(details or {}),
            "ok": False,
            "error_code": error_code,
            "error": message,
            "retryable": bool(retryable),
        }
    )
    code = str(error_code or payload.get("error_code") or "")
    is_retryable = bool(retryable or payload.get("retryable", False))
    extra = " (auto_reverted=true)" if payload.get("auto_reverted") is True else ""
    return BridgeError(
        f"Bridge error ({status}){extra}: {message}",
        status=status,
        error_code=code,
        retryable=is_retryable,
        bridge_response=payload,
        details=payload,
    )


def bridge_enabled() -> bool:
    """True only when live mode is active, ``AZOM_WP_BRIDGE_ENABLED=1``, and kill-switch is off."""
    if is_mock_mode():
        return False
    if env_flag("AZOM_WP_DEPLOY_KILL"):
        return False
    return env_flag("AZOM_WP_BRIDGE_ENABLED")


def i18n_write_enabled() -> bool:
    """True only when live mode is active, ``AZOM_WP_I18N_WRITE_ENABLED=1``, and kill-switches are off."""
    if is_mock_mode():
        return False
    if env_flag("AZOM_WP_DEPLOY_KILL") or env_flag("AZOM_WP_I18N_KILL"):
        return False
    return env_flag("AZOM_WP_I18N_WRITE_ENABLED")


def bridge_secret_env_name(site_id: str) -> str:
    clean = "".join(ch if ch.isalnum() else "_" for ch in str(site_id or "").upper()).strip("_")
    return f"WP_BRIDGE_SECRET_{clean}"


def resolve_bridge_secret(site: Site) -> tuple[str, str]:
    """Return ``(env_name, secret_value)`` for ``site`` without falling back to global WP creds."""
    name = bridge_secret_env_name(site.id)
    val = os.environ.get(name, "").strip()
    return name, val


def canonical_query(params: dict[str, Any] | None = None) -> str:
    """Return sorted query string matching PHP ``http_build_query(..., PHP_QUERY_RFC3986)``."""
    if not params:
        return ""
    items = sorted(
        (str(k), "" if v is None else str(v))
        for k, v in params.items()
        if str(k) not in {"rest_route", "_method", "_envelope"}
    )
    if not items:
        return ""
    return "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in items)


def canonical_signed_target(route: str, params: dict[str, Any] | None = None) -> str:
    """Return canonical ``route`` or ``route?sorted_query`` matching PHP ``PHP_QUERY_RFC3986``."""
    clean_route = str(route or "")
    qs = canonical_query(params)
    return f"{clean_route}?{qs}" if qs else clean_route


def sign_bridge_request(
    *,
    secret: str,
    method: str,
    route: str,
    params: dict[str, Any] | None = None,
    body: bytes = b"",
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Compute canonical HMAC-SHA256 headers matching ``Azom_Ops_Bridge_Auth``."""
    clean_secret = str(secret or "").strip()
    if len(clean_secret) < _MIN_SECRET_LEN:
        raise SecurityError("Bridge secret missing or shorter than 32 characters")
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    req_nonce = nonce or secrets.token_hex(16)
    verb = method.upper()
    signed_target = canonical_signed_target(route, params)
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{ts}\n{req_nonce}\n{verb}\n{signed_target}\n{body_hash}"
    sig = hmac.new(
        clean_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "X-Azom-Timestamp": ts,
        "X-Azom-Nonce": req_nonce,
        "X-Azom-Signature": sig,
        "Accept": "application/json",
    }
    if verb in {"POST", "PUT", "PATCH"} or body:
        headers["Content-Type"] = "application/json"
    return headers


class BridgeTransport(Protocol):
    is_mock: bool

    def call(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]: ...


class InMemoryWpBridgeTransport:
    """Deterministic offline mock transport for ``azom-ops-bridge``."""

    is_mock: bool = True

    def __init__(self, site_id: str = "mock-shop", base_url: str = "https://mock.local") -> None:
        self.site_id = site_id
        self.base_url = base_url.rstrip("/")
        self.is_staging = (
            "staging" in str(site_id or "").lower() or "staging" in str(base_url or "").lower()
        )
        self.staging_safety_override: dict[str, Any] | None = None
        self.staging_order_test_enabled: bool = self.is_staging
        self.staging_order_test_faults: dict[str, str] = {}
        self.pages_store: dict[int, dict[str, Any]] = {}
        self.products_store: dict[int, dict[str, Any]] = {}
        self._applied_product_ops: dict[str, dict[str, Any]] = {}
        self._next_page_id = 500
        self.maintenance_active = False
        self.maintenance_until = 0
        self.cache_flushes = 0
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.files: dict[str, bytes] = {
            "theme/twentytwentyfive/style.css": b"/* mock theme */\n",
            "mu_plugin/azom-mu-loader/azom-mu-loader.php": b"<?php\n// Mock MU loader\n",
        }
        self.snapshots: list[str] = []
        self.snapshot_data: dict[str, dict[str, Any]] = {}
        self.fail_canary_paths: dict[str, dict[str, Any]] = {}
        self.options_store: dict[str, Any] = {
            "blog_public": 1,
            "blogname": "Azom Mock",
            "blogdescription": "Nordisk e-handel",
            "posts_per_page": 10,
            "woocommerce_calc_taxes": "yes",
            "woocommerce_enable_guest_checkout": "yes",
            "woocommerce_manage_stock": "yes",
            "woocommerce_notify_low_stock_amount": 2,
            "woocommerce_default_country": "NO",
            "woocommerce_currency": "NOK",
            "woocommerce_price_num_decimals": 2,
            "woocommerce_enable_reviews": "yes",
        }
        self.custom_styles_store: dict[str, dict[str, Any]] = {
            "custom_css": {"post_id": 901, "exists": True, "content": "/* mock custom css */\n"},
            "wp_global_styles": {
                "post_id": 902,
                "exists": True,
                "content": '{"version":3,"isGlobalStylesUserThemeJSON":true}',
            },
        }
        self.seo_redirects_provider = "azom_ops"
        self.seo_redirects_store: list[dict[str, Any]] = [
            {
                "source": "/gammal-produkt/",
                "target": "/produkt/carplay-adapter-pro/",
                "status_code": 301,
                "enabled": True,
            }
        ]
        self.robots_txt = (
            "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n\n"
            f"Sitemap: {self.base_url}/sitemap_index.xml\n"
        )
        self.jobs_store: dict[str, dict[str, Any]] = {}
        self._job_counter = 0
        self.plugins: dict[str, dict[str, Any]] = {
            "woocommerce/woocommerce.php": {
                "slug": "woocommerce",
                "plugin_file": "woocommerce/woocommerce.php",
                "name": "WooCommerce",
                "version": "9.4.2",
                "active": True,
                "network_active": False,
                "update_available": True,
                "new_version": "9.5.1",
                "auto_update": False,
                "requires_wp": "6.5",
                "requires_php": "7.4",
                "tested_wp": "6.7.1",
                "wc_tested_up_to": "9.5",
                "hpos_compatible": True,
                "is_paused": False,
                "is_critical": True,
                "is_bridge": False,
                "requires_plugins": [],
            },
            "klarna-checkout-for-woocommerce/klarna-checkout-for-woocommerce.php": {
                "slug": "klarna-checkout-for-woocommerce",
                "plugin_file": "klarna-checkout-for-woocommerce/klarna-checkout-for-woocommerce.php",
                "name": "Klarna Checkout for WooCommerce",
                "version": "2.12.0",
                "active": True,
                "network_active": False,
                "update_available": True,
                "new_version": "2.12.2",
                "auto_update": False,
                "requires_wp": "6.2",
                "requires_php": "7.4",
                "tested_wp": "6.7.1",
                "wc_tested_up_to": "9.4",
                "hpos_compatible": True,
                "is_paused": False,
                "is_critical": True,
                "is_bridge": False,
                "requires_plugins": ["woocommerce"],
            },
            "azom-ops-bridge/azom-ops-bridge.php": {
                "slug": "azom-ops-bridge",
                "plugin_file": "azom-ops-bridge/azom-ops-bridge.php",
                "name": "Azom Ops Bridge",
                "version": _BRIDGE_VERSION,
                "active": True,
                "network_active": False,
                "update_available": False,
                "new_version": None,
                "auto_update": False,
                "requires_wp": "6.4",
                "requires_php": "8.1",
                "tested_wp": "6.7.1",
                "wc_tested_up_to": "9.6",
                "hpos_compatible": True,
                "is_paused": False,
                "is_critical": True,
                "is_bridge": True,
                "requires_plugins": [],
            },
            "litespeed-cache/litespeed-cache.php": {
                "slug": "litespeed-cache",
                "plugin_file": "litespeed-cache/litespeed-cache.php",
                "name": "LiteSpeed Cache",
                "version": "6.5.0",
                "active": True,
                "network_active": False,
                "update_available": True,
                "new_version": "6.5.2",
                "auto_update": True,
                "requires_wp": "5.3",
                "requires_php": "7.2",
                "tested_wp": "6.7.1",
                "wc_tested_up_to": "",
                "hpos_compatible": True,
                "is_paused": False,
                "is_critical": False,
                "is_bridge": False,
                "requires_plugins": [],
            },
            "wordpress-seo/wp-seo.php": {
                "slug": "wordpress-seo",
                "plugin_file": "wordpress-seo/wp-seo.php",
                "name": "Yoast SEO",
                "version": "23.4",
                "active": True,
                "network_active": False,
                "update_available": True,
                "new_version": "24.0",
                "auto_update": False,
                "requires_wp": "6.5",
                "requires_php": "7.4",
                "tested_wp": "6.7.1",
                "wc_tested_up_to": "",
                "hpos_compatible": None,
                "is_paused": False,
                "is_critical": False,
                "is_bridge": False,
                "requires_plugins": [],
            },
            "contact-form-7/wp-contact-form-7.php": {
                "slug": "contact-form-7",
                "plugin_file": "contact-form-7/wp-contact-form-7.php",
                "name": "Contact Form 7",
                "version": "5.9.8",
                "active": False,
                "network_active": False,
                "update_available": True,
                "new_version": "5.9.9",
                "auto_update": False,
                "requires_wp": "6.4",
                "requires_php": "7.4",
                "tested_wp": "6.7.1",
                "wc_tested_up_to": "",
                "hpos_compatible": None,
                "is_paused": False,
                "is_critical": False,
                "is_bridge": False,
                "requires_plugins": [],
            },
        }
        self.mu_plugins: list[dict[str, Any]] = [
            {
                "slug": "azom-mu-loader",
                "file": "azom-mu-loader.php",
                "name": "Azom MU Loader",
                "version": "1.0.0",
                "is_loader": True,
                "sha256": hashlib.sha256(b"<?php\n// Mock MU loader\n").hexdigest(),
                "load_order": 1,
            },
            {
                "slug": "azom-hardening",
                "file": "azom-hardening.php",
                "name": "Azom Hardening",
                "version": "1.0.0",
                "is_loader": False,
                "sha256": hashlib.sha256(b"<?php\n// Mock MU hardening\n").hexdigest(),
                "load_order": 2,
            },
        ]
        self.dropins: list[dict[str, Any]] = [
            {
                "file": "object-cache.php",
                "name": "Redis Object Cache Drop-In",
                "description": "External object cache drop-in.",
                "read_only": True,
            },
            {
                "file": "advanced-cache.php",
                "name": "LiteSpeed Advanced Cache",
                "description": "Page cache drop-in.",
                "read_only": True,
            },
        ]
        self.constants: dict[str, Any] = {
            "disallow_file_mods": False,
            "automatic_updater_disabled": False,
            "wp_auto_update_core": "minor",
        }
        self.autoupdate_filters: list[dict[str, Any]] = []
        self.paused_plugins: list[dict[str, Any]] = []
        self.debug_log_lines: list[str] = [
            "[27-Nov-2026 08:00:01 UTC] PHP Notice:  Mock notice in <WP_CONTENT>/plugins/wordpress-seo/wp-seo.php on line 42",
        ]
        self.hook_map: dict[str, list[dict[str, Any]]] = {
            "auto_update_plugin": [],
            "woocommerce_before_calculate_totals": [
                {"priority": 10, "callback": "WC_Cart::calculate_totals", "accepted_args": 1},
            ],
            "woocommerce_checkout_process": [
                {"priority": 10, "callback": "Klarna_Checkout::validate_checkout", "accepted_args": 1},
            ],
        }
        self.plugin_backups: dict[str, dict[str, Any]] = {}
        self.fail_probe_for_plugins: set[str] = set()
        self.fail_canary_paths_for_plugins: dict[str, dict[str, dict[str, Any]]] = {}
        self.seo_plugin = "yoast"
        self.seo_plugin_version = "23.4"
        self.blog_public = True
        self.permalink_structure = "/%postname%/"
        self.seo_entities_store: dict[tuple[str, int], dict[str, Any]] = {
            ("product", 501): {
                "object_type": "product",
                "object_id": 501,
                "title": "Azom CarPlay Trådlös Adapter Pro",
                "slug": "carplay-adapter-pro",
                "url": f"{self.base_url}/produkt/carplay-adapter-pro/",
                "status": "publish",
                "word_count": 320,
                "excerpt": "Trådlös Apple CarPlay adapter med snabb 5 GHz anslutning för nordiska bilmodeller.",
                "meta_title": "Azom CarPlay Trådlös Adapter Pro — Bästa Trådlösa Apple CarPlay Adaptern för Bil i Norden 2026",
                "meta_description": "Uppgradera bilen med Azom CarPlay Trådlös Adapter Pro. Plug-and-play på 10 sekunder, 5 GHz WiFi och fri frakt i Sverige och Norge.",
                "focus_keyphrase": "trådlös carplay adapter",
                "canonical": f"{self.base_url}/produkt/carplay-adapter-pro/",
                "robots": "index,follow",
                "og_title": "Azom CarPlay Trådlös Adapter Pro",
                "og_description": "Trådlös Apple CarPlay adapter med snabb 5 GHz anslutning.",
                "schema_type": "Product",
                "internal_links": [
                    "/carplay-kompatibilitet/",
                    "/blogg/basta-tradlos-carplay-adapter/",
                ],
                "images_total": 3,
                "images_missing_alt": 1,
            },
            ("product", 502): {
                "object_type": "product",
                "object_id": 502,
                "title": "Azom CarPlay Mini Dongle",
                "slug": "carplay-mini-dongle",
                "url": f"{self.base_url}/produkt/carplay-mini-dongle/",
                "status": "publish",
                "word_count": 48,
                "excerpt": "Kompakt CarPlay dongle.",
                "meta_title": "Azom CarPlay Trådlös Adapter Pro — Bästa Trådlösa Apple CarPlay Adaptern för Bil i Norden 2026",
                "meta_description": "",
                "focus_keyphrase": "trådlös carplay adapter",
                "canonical": f"{self.base_url}/produkt/carplay-mini-dongle/",
                "robots": "index,follow",
                "og_title": "",
                "og_description": "",
                "schema_type": "Product",
                "internal_links": [],
                "images_total": 2,
                "images_missing_alt": 2,
            },
            ("product", 503): {
                "object_type": "product",
                "object_id": 503,
                "title": "Azom Android Auto & CarPlay AI Box",
                "slug": "android-auto-carplay-ai-box",
                "url": f"{self.base_url}/produkt/android-auto-carplay-ai-box/",
                "status": "publish",
                "word_count": 265,
                "excerpt": "Kombinerad trådlös Android Auto och Apple CarPlay AI Box med streamingstöd.",
                "meta_title": "Azom Android Auto & CarPlay AI Box | Trådlös Bilunderhållning",
                "meta_description": "Få både trådlös Android Auto och Apple CarPlay i samma bilbox. Snabb installation via USB och 2 års nordisk garanti.",
                "focus_keyphrase": "android auto carplay box",
                "canonical": f"{self.base_url}/produkt/android-auto-carplay-ai-box/",
                "robots": "index,follow",
                "og_title": "Azom Android Auto & CarPlay AI Box",
                "og_description": "Trådlös Android Auto och Apple CarPlay AI Box.",
                "schema_type": "Product",
                "internal_links": ["/produkt/carplay-adapter-pro/"],
                "images_total": 4,
                "images_missing_alt": 1,
            },
            ("page", 2): {
                "object_type": "page",
                "object_id": 2,
                "title": "Om Azom — Nordisk Bilstereo & CarPlay",
                "slug": "om-oss",
                "url": f"{self.base_url}/om-oss/",
                "status": "publish",
                "word_count": 185,
                "excerpt": "Läs mer om Azom och vår passion för smart bilteknik i Norden.",
                "meta_title": "Om Azom",
                "meta_description": "",
                "focus_keyphrase": "azom carplay sverige",
                "canonical": f"{self.base_url}/om-oss/",
                "robots": "index,follow",
                "og_title": "Om Azom",
                "og_description": "",
                "schema_type": "AboutPage",
                "internal_links": ["/produkt/carplay-adapter-pro/", "/carplay-kompatibilitet/"],
                "images_total": 1,
                "images_missing_alt": 1,
            },
            ("page", 12): {
                "object_type": "page",
                "object_id": 12,
                "title": "Kompatibilitetsguide för Apple CarPlay",
                "slug": "carplay-kompatibilitet",
                "url": f"{self.base_url}/carplay-kompatibilitet/",
                "status": "publish",
                "word_count": 620,
                "excerpt": "Kontrollera om din bilmodell stöder trådlös Apple CarPlay och Android Auto.",
                "meta_title": "Kompatibilitetsguide för Apple CarPlay — Vilka bilar passar? | Azom",
                "meta_description": "Se vilka bilmärken som fungerar med Azom CarPlay.",
                "focus_keyphrase": "apple carplay kompatibilitet",
                "canonical": f"{self.base_url}/carplay-kompatibilitet/",
                "robots": "index,follow",
                "og_title": "Kompatibilitetsguide för Apple CarPlay",
                "og_description": "Se vilka bilar som fungerar med trådlös CarPlay.",
                "schema_type": "FAQPage",
                "internal_links": [
                    "/produkt/carplay-adapter-pro/",
                    "/produkt/carplay-mini-dongle/",
                    "/produkt/android-auto-carplay-ai-box/",
                ],
                "images_total": 2,
                "images_missing_alt": 0,
            },
            ("post", 1): {
                "object_type": "post",
                "object_id": 1,
                "title": "Bästa trådlös CarPlay adapter 2026 — Test & Guide",
                "slug": "basta-tradlos-carplay-adapter",
                "url": f"{self.base_url}/blogg/basta-tradlos-carplay-adapter/",
                "status": "publish",
                "word_count": 940,
                "excerpt": "Vi jämför årets bästa trådlösa CarPlay-adaptrar för Volvo, VW, Audi och Tesla.",
                "meta_title": "Bästa Trådlös CarPlay Adapter 2026 — Stort Test & Köpguide",
                "meta_description": "Jämför uppstartstid, stabilitet och kompatibilitet för trådlösa CarPlay-adaptrar 2026. Hitta rätt modell för din bil hos Azom.",
                "focus_keyphrase": "trådlös carplay adapter",
                "canonical": f"{self.base_url}/blogg/basta-tradlos-carplay-adapter/",
                "robots": "index,follow",
                "og_title": "Bästa Trådlös CarPlay Adapter 2026",
                "og_description": "Stort test av trådlösa Apple CarPlay-adaptrar.",
                "schema_type": "Article",
                "internal_links": [
                    "/produkt/carplay-adapter-pro/",
                    "/produkt/carplay-mini-dongle/",
                    "/carplay-kompatibilitet/",
                ],
                "images_total": 3,
                "images_missing_alt": 2,
            },
            ("post", 14): {
                "object_type": "post",
                "object_id": 14,
                "title": "Monteringsguide Volvo XC60 CarPlay",
                "slug": "monteringsguide-volvo-xc60-carplay",
                "url": f"{self.base_url}/blogg/monteringsguide-volvo-xc60-carplay/",
                "status": "publish",
                "word_count": 135,
                "excerpt": "",
                "meta_title": "Volvo XC60 CarPlay",
                "meta_description": "",
                "focus_keyphrase": "volvo xc60 carplay",
                "canonical": f"{self.base_url}/blogg/monteringsguide-volvo-xc60-carplay/",
                "robots": "index,follow",
                "og_title": "",
                "og_description": "",
                "schema_type": "Article",
                "internal_links": ["/produkt/carplay-adapter-pro/"],
                "images_total": 2,
                "images_missing_alt": 2,
            },
        }
        self.seo_media_store: dict[int, dict[str, Any]] = {
            10: {
                "media_id": 10,
                "filename": "azom-logo.png",
                "url": f"{self.base_url}/wp-content/uploads/2026/01/azom-logo.png",
                "mime_type": "image/png",
                "alt_text": "Azom logotyp",
                "title": "Azom logotyp",
                "caption": "",
                "description": "Officiell Azom varumärkeslogotyp",
                "width": 512,
                "height": 128,
                "filesize": 24576,
                "attached_post_id": 2,
            },
            101: {
                "media_id": 101,
                "filename": "IMG_4821.jpg",
                "url": f"{self.base_url}/wp-content/uploads/2026/05/IMG_4821.jpg",
                "mime_type": "image/jpeg",
                "alt_text": "",
                "title": "IMG_4821",
                "caption": "",
                "description": "",
                "width": 2400,
                "height": 1600,
                "filesize": 1850000,
                "attached_post_id": 501,
            },
            102: {
                "media_id": 102,
                "filename": "DSC00412.jpg",
                "url": f"{self.base_url}/wp-content/uploads/2026/05/DSC00412.jpg",
                "mime_type": "image/jpeg",
                "alt_text": "image",
                "title": "DSC00412",
                "caption": "",
                "description": "",
                "width": 1920,
                "height": 1080,
                "filesize": 920000,
                "attached_post_id": 502,
            },
            103: {
                "media_id": 103,
                "filename": "azom-carplay-adapter-pro-dashboard.webp",
                "url": f"{self.base_url}/wp-content/uploads/2026/06/azom-carplay-adapter-pro-dashboard.webp",
                "mime_type": "image/webp",
                "alt_text": "Azom CarPlay Pro trådlös adapter monterad i bilens instrumentpanel",
                "title": "Azom CarPlay Adapter Pro i bil",
                "caption": "Trådlös anslutning utan kabeltrassel",
                "description": "Produktbild av Azom CarPlay Trådlös Adapter Pro",
                "width": 1200,
                "height": 800,
                "filesize": 115000,
                "attached_post_id": 501,
            },
            104: {
                "media_id": 104,
                "filename": "Screenshot_2026_volvo.png",
                "url": f"{self.base_url}/wp-content/uploads/2026/07/Screenshot_2026_volvo.png",
                "mime_type": "image/png",
                "alt_text": "",
                "title": "Screenshot_2026_volvo",
                "caption": "",
                "description": "",
                "width": 1600,
                "height": 900,
                "filesize": 1240000,
                "attached_post_id": 14,
            },
        }
        self.elementor_posts_meta: dict[int, dict[str, Any]] = {
            2: {
                "post_id": 2,
                "post_type": "page",
                "title": "CarPlay Landing",
                "slug": "carplay-landing",
                "status": "publish",
            },
            301: {
                "post_id": 301,
                "post_type": "elementor_library",
                "title": "Global Header",
                "slug": "global-header",
                "status": "publish",
            },
        }
        self.elementor_store: dict[int, list[dict[str, Any]]] = {
            2: [
                {
                    "id": "sec001",
                    "elType": "section",
                    "settings": {},
                    "elements": [
                        {
                            "id": "hd001",
                            "elType": "widget",
                            "widgetType": "heading",
                            "settings": {
                                "title": "Trådløs CarPlay for din bil",
                                "header_size": "h1",
                                "link": {"url": "/butikk/", "is_external": False},
                            },
                            "elements": [],
                        },
                        {
                            "id": "txt001",
                            "elType": "widget",
                            "widgetType": "text-editor",
                            "settings": {
                                "editor": "<p>Rask levering i hele Norge.</p>",
                                "tabs": [
                                    {
                                        "_id": "tab1",
                                        "tab_title": "Garanti",
                                        "tab_content": "<p>2 års garanti</p>",
                                    }
                                ],
                            },
                            "elements": [],
                        },
                    ],
                }
            ],
            301: [
                {
                    "id": "hdr_sec_1",
                    "elType": "section",
                    "settings": {},
                    "elements": [
                        {
                            "id": "hdr_promo_1",
                            "elType": "widget",
                            "widgetType": "animated-headline",
                            "settings": {
                                "before_text": "Gratis frakt over",
                                "highlighted_text": "999 kr",
                                "after_text": "i hele Norge",
                                "ribbon_title": "Populær",
                                "link": {"url": "/frakt/", "is_external": False},
                            },
                            "elements": [],
                        }
                    ],
                }
            ],
        }
        self.site_strings_store: dict[str, Any] = {
            "menus": [
                {
                    "scope": "menus",
                    "post_type": "nav_menu_item",
                    "id": 701,
                    "title": "Handlekurv",
                    "attr_title": "Se handlekurv",
                    "url": "/handlekurv/",
                },
                {
                    "scope": "menus",
                    "post_type": "wp_navigation",
                    "id": 702,
                    "title": "Hovedmeny",
                    "content": "<!-- wp:navigation-link {\"label\":\"Butikk\",\"url\":\"/butikk/\"} /-->",
                },
            ],
            "widgets": {
                "widget_text": {
                    2: {"title": "Kundeservice", "text": "<p>Kontakt oss på hverdager.</p>"},
                },
                "widget_block": {
                    3: {"content": "<!-- wp:paragraph --><p>Fri frakt over 999 kr</p><!-- /wp:paragraph -->"},
                },
            },
            "theme_mods": {
                "hero_cta_label": "Kjøp nå",
                "footer_copyright": "© Azom Norge",
                "header": {"topbar_notice": "Rask levering 1-3 virkedager"},
            },
            "fse_templates": [
                {
                    "scope": "fse_templates",
                    "post_type": "wp_template_part",
                    "id": 801,
                    "slug": "footer",
                    "title": "Bunntekst",
                    "content": "<!-- wp:paragraph --><p>Fri frakt i Norge</p><!-- /wp:paragraph -->",
                }
            ],
            "woo_emails": {
                "woocommerce_email_footer_text": "Takk for at du handlet hos Azom!",
                "woocommerce_email_from_name": "Azom Norge",
                "woocommerce_customer_processing_order_settings": {
                    "subject": "Din bestilling hos Azom er mottatt!",
                    "heading": "Takk for bestillingen",
                    "additional_content": "Vi pakker ordren din nå.",
                },
            },
            "seo_globals": {
                "wpseo_titles": {
                    "title-home-wpseo": "Azom Norge — Trådløs CarPlay",
                    "metadesc-home-wpseo": "Kjøp trådløs CarPlay med rask levering i Norge.",
                },
            },
            "woo_store_strings": {
                "woocommerce_demo_store_notice": "Fri frakt på alle ordrer over 999 kr.",
                "woocommerce_checkout_privacy_policy_text": "Dine personopplysninger brukes for å behandle bestillingen din.",
                "woocommerce_registration_privacy_policy_text": "Dine opplysninger brukes til å opprette kontoen din.",
            },
        }
        self.i18n_active_locale: str = "nb_NO"
        self.i18n_packs_installed: list[dict[str, Any]] = []
        self.i18n_catalogs: dict[tuple[str, str, str], dict[str, Any]] = {
            ("loco_theme", "twentytwentyfive", "da_DK"): {
                "po": (
                    'msgid ""\nmsgstr ""\n"Language: da_DK\\n"\n'
                    '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
                    'msgid "Add to cart"\nmsgstr "Læg i kurv"\n\n'
                    'msgid "%d item"\nmsgid_plural "%d items"\n'
                    'msgstr[0] "%d vare"\nmsgstr[1] "%d varer"\n\n'
                ),
                "entries": [
                    {"context": "", "msgid": "Add to cart", "msgstr": "Læg i kurv"},
                    {
                        "context": "",
                        "msgid": "%d item",
                        "msgid_plural": "%d items",
                        "msgstr": "%d vare",
                        "msgstr_plural": ["%d vare", "%d varer"],
                    },
                ],
                "files": [
                    "twentytwentyfive-da_DK.po",
                    "twentytwentyfive-da_DK.mo",
                    "twentytwentyfive-da_DK.l10n.php",
                ],
                "jed": {},
            }
        }

    @staticmethod
    def _seo_entity_snapshot(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "title": str(row.get("title") or ""),
            "slug": str(row.get("slug") or ""),
            "excerpt": str(row.get("excerpt") or ""),
            "meta_title": str(row.get("meta_title") or ""),
            "meta_description": str(row.get("meta_description") or ""),
            "focus_keyphrase": str(row.get("focus_keyphrase") or ""),
            "canonical": str(row.get("canonical") or ""),
            "robots": str(row.get("robots") or "index,follow"),
            "og_title": str(row.get("og_title") or ""),
            "og_description": str(row.get("og_description") or ""),
            "schema_type": str(row.get("schema_type") or ""),
        }

    @staticmethod
    def _seo_media_snapshot(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "alt_text": str(row.get("alt_text") or ""),
            "title": str(row.get("title") or ""),
            "caption": str(row.get("caption") or ""),
            "description": str(row.get("description") or ""),
        }

    @staticmethod
    def _etag_for_payload(payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return f'"{hashlib.sha256(raw).hexdigest()}"'

    @staticmethod
    def _etag_matches(etag: str | None, expected: str) -> bool:
        raw = str(etag or "").strip()
        if not raw:
            return False
        for candidate in (part.strip() for part in raw.split(",")):
            if candidate.lower().startswith("w/"):
                candidate = candidate[2:].strip()
            if candidate == "*" or hmac.compare_digest(expected, candidate):
                return True
        return False

    def _mock_capabilities_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "bridge_version": _BRIDGE_VERSION,
            "schema_version": _BRIDGE_SCHEMA_VERSION,
            "capabilities": list(_BRIDGE_CAPABILITIES),
            "limits": dict(_BRIDGE_LIMITS),
        }

    def _mock_health_payload(self) -> dict[str, Any]:
        active = [
            {"plugin": row["plugin_file"], "name": row["name"], "version": row["version"]}
            for row in self.plugins.values()
            if row.get("active")
        ]
        return {
            "ok": True,
            "bridge_version": _BRIDGE_VERSION,
            "schema_version": _BRIDGE_SCHEMA_VERSION,
            "capabilities": list(_BRIDGE_CAPABILITIES),
            "limits": dict(_BRIDGE_LIMITS),
            "wordpress_version": "6.7.1",
            "php_version": "8.3.12",
            "woocommerce_version": "9.4.2",
            "hpos_enabled": True,
            "theme": {
                "stylesheet": "twentytwentyfive",
                "template": "twentytwentyfive",
                "name": "Twenty Twenty-Five",
                "version": "1.0",
                "is_child": False,
                "parent": "",
                "is_block": True,
            },
            "active_plugins": active,
            "mu_plugins_count": len(self.mu_plugins),
            "dropins_count": len(self.dropins),
            "paused_plugins_count": len(self.paused_plugins),
            "cache_plugins": ["litespeed"],
            "multilingual": "wpml",
            "maintenance_active": self.maintenance_active,
            "vault_in_uploads": False,
            "vault_outside_webroot": True,
            "opcache_enabled": True,
            "opcache_restricted": False,
            "memory_limit": "512M",
            "site_url": self.base_url,
            "home_url": self.base_url,
            "home_host": (urlsplit(self.base_url).hostname or "").lower(),
            "wp_environment_type": "staging" if self.is_staging else "production",
            "bridge_env": "staging" if self.is_staging else "production",
        }

    def _mock_staging_safety_payload(self) -> dict[str, Any]:
        host = (urlsplit(self.base_url).hostname or "").lower()
        if self.staging_safety_override is not None:
            base = dict(self.staging_safety_override)
            base.setdefault("ok", True)
            base.setdefault("home_host", host)
            return base
        if self.is_staging:
            return {
                "ok": True,
                "wp_environment_type": "staging",
                "bridge_env": "staging",
                "is_staging": True,
                "blog_public": 0,
                "noindex_ok": True,
                "mail_sink_active": True,
                "payment_gateways_safe": {"safe": True, "unsafe_gateways": []},
                "webhooks_paused": True,
                "active_webhooks_count": 0,
                "staging_guard_active": True,
                "sync_metadata": {
                    "synced_at": "2026-12-03T08:00:00Z",
                    "source_host": "mock-shop.example.test",
                    "sync_version": "1",
                },
                "home_host": host,
                "safe_for_staging_deploy": True,
                "blocking_reasons": [],
            }
        return {
            "ok": True,
            "wp_environment_type": "production",
            "bridge_env": "production",
            "is_staging": False,
            "blog_public": 1,
            "noindex_ok": False,
            "mail_sink_active": False,
            "payment_gateways_safe": {"safe": False, "unsafe_gateways": ["kco", "vipps"]},
            "webhooks_paused": False,
            "active_webhooks_count": 2,
            "staging_guard_active": False,
            "sync_metadata": {"synced_at": "", "source_host": "", "sync_version": ""},
            "home_host": host,
            "safe_for_staging_deploy": False,
            "blocking_reasons": [
                "not_staging_environment",
                "search_engines_not_blocked",
                "outbound_mail_not_sunk",
                "live_payment_gateways_active",
                "active_woo_webhooks",
            ],
        }

    def _validate_mu_or_component_path(self, comp_kind: str, slug: str, rel: str) -> str:
        clean_rel = str(rel or "").replace("\\", "/").lstrip("/")
        if not clean_rel or ".." in clean_rel or "\x00" in clean_rel:
            raise _bridge_error(400, "Invalid relative path", error_code="invalid_path")
        ext = clean_rel.rsplit(".", 1)[-1].lower() if "." in clean_rel else ""
        if ext not in {"php", "css", "scss", "js", "json", "txt", "md", "html", "pot", "po"}:
            raise _bridge_error(400, "File extension not allowed", error_code="invalid_ext")
        if comp_kind == "mu_plugin":
            leaf = clean_rel.rsplit("/", 1)[-1].lower()
            if leaf in _BLOCKED_DROPIN_FILES:
                raise _bridge_error(
                    400,
                    "WordPress drop-ins are read-only and cannot be modified.",
                    error_code="dropin_blocked",
                )
            if leaf in {_BRIDGE_SLUG, f"{_BRIDGE_SLUG}.php"} or clean_rel.lower().startswith(f"{_BRIDGE_SLUG}/"):
                raise _bridge_error(400, "Component is protected.", error_code="blocked_slug")
            if slug and slug not in {"_root", "mu-plugins"}:
                if slug.lower() in {"woocommerce", _BRIDGE_SLUG} or ".." in slug:
                    raise _bridge_error(400, "Blocked or invalid slug", error_code="blocked_slug")
                return f"mu_plugin/{slug}/{clean_rel}"
            return f"mu_plugin/{clean_rel}"
        if not slug or slug.lower() in {"woocommerce", _BRIDGE_SLUG} or ".." in slug:
            raise _bridge_error(400, "Blocked or invalid slug", error_code="blocked_slug")
        return f"{comp_kind}/{slug}/{clean_rel}"

    @staticmethod
    def _sanitize_canary_paths(raw_canary: Any) -> list[str]:
        if raw_canary is None:
            return ["/"]
        if not isinstance(raw_canary, list):
            raise _bridge_error(400, "canary_paths must be an array of relative paths.", error_code="invalid_canary_paths")
        canary_paths: list[str] = []
        for entry in raw_canary:
            if not isinstance(entry, str):
                raise _bridge_error(400, "canary_paths entries must be strings.", error_code="invalid_canary_path")
            clean_p = entry.strip()
            if (
                not clean_p
                or not clean_p.startswith("/")
                or ".." in clean_p
                or "//" in clean_p
                or "://" in clean_p
                or "?" in clean_p
                or "#" in clean_p
                or "\x00" in clean_p
                or len(clean_p) > 120
                or not re.fullmatch(r"/(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?)?", clean_p)
            ):
                raise _bridge_error(400, f"Invalid canary_paths entry: {clean_p}", error_code="invalid_canary_path")
            low_p = clean_p.lower()
            if any(
                low_p == blk or low_p.startswith((f"{blk}/", f"{blk}."))
                for blk in _BLOCKED_CANARY_PREFIXES
            ):
                raise _bridge_error(
                    400,
                    f"Blocked administrative path in canary_paths: {clean_p}",
                    error_code="blocked_canary_path",
                )
            if clean_p not in canary_paths:
                canary_paths.append(clean_p)
                if len(canary_paths) >= 6:
                    break
        return canary_paths or ["/"]

    def _probe_canary_paths(
        self, canary_paths: list[str], *, plugin_file: str = ""
    ) -> tuple[list[dict[str, Any]], bool, int]:
        per_path_failures = (
            self.fail_canary_paths_for_plugins.get(plugin_file, {})
            if plugin_file
            else self.fail_canary_paths
        )
        canary_results: list[dict[str, Any]] = []
        any_failed = False
        failed_status = 200
        for idx_c, cpath in enumerate(canary_paths):
            if cpath in per_path_failures:
                spec = per_path_failures[cpath]
                st = int(spec.get("status", 500))
                fatal = bool(spec.get("fatal_detected", False))
                path_ok = (200 <= st < 400) and (not fatal)
            elif plugin_file and plugin_file in self.fail_probe_for_plugins and idx_c == 0:
                st = 500
                fatal = False
                path_ok = False
            else:
                st = 200
                fatal = False
                path_ok = True
            canary_results.append(
                {
                    "path": cpath,
                    "status": st,
                    "ok": path_ok,
                    "fatal_detected": fatal,
                }
            )
            if not path_ok:
                any_failed = True
                failed_status = st if st >= 400 else 500
        return canary_results, (not any_failed), (failed_status if any_failed else 200)

    @staticmethod
    def _validate_option_key(key: str) -> None:
        lower = key.lower()
        if lower in _FORBIDDEN_OPTIONS or re.search(
            r"(?:secret|token|password|passwd|api_key|auth_key|salt)", lower
        ):
            raise _bridge_error(403, f"Option key is forbidden: {key}", error_code="forbidden_option")
        if key not in _ALLOWED_OPTIONS:
            raise _bridge_error(400, f"Option key is not in the bridge allowlist: {key}", error_code="disallowed_option")

    @staticmethod
    def _sanitize_option_value(key: str, raw_val: Any) -> Any:
        rule = _ALLOWED_OPTIONS.get(key, "")
        if rule == "bool_int":
            if isinstance(raw_val, bool):
                return 1 if raw_val else 0
            if isinstance(raw_val, int) and raw_val in (0, 1):
                return raw_val
            if isinstance(raw_val, str) and raw_val in {"0", "1"}:
                return int(raw_val)
            raise _bridge_error(400, "Option requires 0 or 1.", error_code="invalid_option_value")
        if rule in {"text_255", "text_500"}:
            if not isinstance(raw_val, str):
                raise _bridge_error(400, "Option requires a string.", error_code="invalid_option_value")
            max_len = 255 if rule == "text_255" else 500
            clean = raw_val.strip()
            if len(clean) > max_len:
                raise _bridge_error(400, "Option text exceeds max length.", error_code="invalid_option_value")
            return clean
        if rule in {"int_1_100", "int_0_10000", "int_0_4"}:
            if isinstance(raw_val, bool) or (
                not isinstance(raw_val, int)
                and not (isinstance(raw_val, str) and re.fullmatch(r"\d+", raw_val.strip()))
            ):
                raise _bridge_error(400, "Option requires a non-negative integer.", error_code="invalid_option_value")
            int_val = int(raw_val)
            bounds = {"int_1_100": (1, 100), "int_0_10000": (0, 10000), "int_0_4": (0, 4)}[rule]
            if int_val < bounds[0] or int_val > bounds[1]:
                raise _bridge_error(
                    400,
                    f"Option integer must be between {bounds[0]} and {bounds[1]}.",
                    error_code="invalid_option_value",
                )
            return int_val
        if rule == "yes_no":
            if isinstance(raw_val, bool):
                return "yes" if raw_val else "no"
            if isinstance(raw_val, str) and raw_val.strip().lower() in {"yes", "no"}:
                return raw_val.strip().lower()
            raise _bridge_error(400, "Option requires 'yes' or 'no'.", error_code="invalid_option_value")
        if rule == "woo_country":
            if not isinstance(raw_val, str):
                raise _bridge_error(400, "Country code must be a string.", error_code="invalid_option_value")
            clean = raw_val.strip().upper()
            if not re.fullmatch(r"[A-Z]{2}(?::[A-Z0-9_-]{1,20})?", clean):
                raise _bridge_error(400, "Invalid WooCommerce default country format.", error_code="invalid_option_value")
            return clean
        if rule == "currency_3":
            if not isinstance(raw_val, str):
                raise _bridge_error(400, "Currency code must be a string.", error_code="invalid_option_value")
            clean = raw_val.strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", clean):
                raise _bridge_error(400, "Invalid 3-letter currency code.", error_code="invalid_option_value")
            return clean
        raise _bridge_error(400, "Unsupported option rule.", error_code="invalid_option_value")

    def _prepare_seo_meta_item(self, item: dict[str, Any]) -> tuple[str, int, dict[str, str], dict[str, Any], dict[str, Any], str]:
        obj_type = str(item.get("object_type") or "").strip().lower()
        if obj_type not in _SEO_ALLOWED_OBJECT_TYPES:
            raise _bridge_error(400, "Unsupported object_type", error_code="unsupported_object_type")
        try:
            obj_id = int(item.get("object_id") or 0)
        except (TypeError, ValueError):
            obj_id = 0
        if obj_id <= 0:
            raise _bridge_error(400, "Invalid object_id", error_code="invalid_object_id")
        fields = item.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise _bridge_error(400, "Missing fields object", error_code="missing_fields")
        disallowed = [k for k in fields if str(k) not in _SEO_ALLOWED_META_FIELDS]
        if disallowed:
            raise _bridge_error(400, f"Disallowed SEO meta field: {disallowed[0]}", error_code="disallowed_meta_field")
        sanitized_fields: dict[str, str] = {}
        for k, v in fields.items():
            key_s = str(k)
            if isinstance(v, (dict, list)):
                raise _bridge_error(400, f"Field value must be scalar: {key_s}", error_code="invalid_field_type")
            val_s = "" if v is None else str(v)
            if key_s == "slug":
                clean_slug = re.sub(r"[^a-z0-9-]+", "-", val_s.strip().lower()).strip("-")
                if not clean_slug:
                    raise _bridge_error(400, "Invalid slug", error_code="invalid_slug")
                sanitized_fields[key_s] = clean_slug
            elif key_s == "canonical" and val_s.strip():
                parsed_c = urlsplit(val_s.strip())
                if parsed_c.scheme not in {"http", "https"} or not parsed_c.netloc:
                    raise _bridge_error(400, "Invalid canonical URL", error_code="invalid_canonical_url")
                sanitized_fields[key_s] = val_s.strip()
            else:
                sanitized_fields[key_s] = val_s
        row = self.seo_entities_store.get((obj_type, obj_id))
        if row is None:
            raise _bridge_error(404, f"Target entity not found: {obj_type}:{obj_id}", error_code="not_found")
        taxonomy = str(item.get("taxonomy") or "").strip()
        if obj_type == "term" and taxonomy and str(row.get("taxonomy") or "") and str(row.get("taxonomy")) != taxonomy:
            raise _bridge_error(404, f"Term taxonomy mismatch: {taxonomy}", error_code="not_found")
        before = self._seo_entity_snapshot(row)
        before_sha = _canonical_seo_sha256(before)
        expected_sha = str(item.get("expected_before_sha256") or "").strip()
        if expected_sha and expected_sha != before_sha:
            raise _bridge_error(
                409,
                "Stale SEO meta digest mismatch",
                {"ok": False, "error_code": "stale_digest", "error": "Stale SEO meta digest mismatch", "before_sha256": before_sha, "retryable": False},
            )
        return obj_type, obj_id, sanitized_fields, row, before, before_sha

    def _prepare_seo_media_item(self, item: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any], dict[str, Any], str]:
        try:
            media_id = int(item.get("media_id") or 0)
        except (TypeError, ValueError):
            media_id = 0
        if media_id <= 0:
            raise _bridge_error(400, "Invalid media_id", error_code="invalid_media_id")
        fields = item.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise _bridge_error(400, "Missing fields object", error_code="missing_fields")
        disallowed = [k for k in fields if str(k) not in _SEO_ALLOWED_MEDIA_FIELDS]
        if disallowed:
            raise _bridge_error(400, f"Disallowed media field: {disallowed[0]}", error_code="disallowed_media_field")
        sanitized_fields: dict[str, str] = {}
        for k, v in fields.items():
            if isinstance(v, (dict, list)):
                raise _bridge_error(400, f"Field value must be scalar: {k}", error_code="invalid_field_type")
            sanitized_fields[str(k)] = "" if v is None else str(v)
        row = self.seo_media_store.get(media_id)
        if row is None:
            raise _bridge_error(404, f"Media attachment not found: {media_id}", error_code="not_found")
        before = self._seo_media_snapshot(row)
        before_sha = _canonical_seo_sha256(before)
        expected_sha = str(item.get("expected_before_sha256") or "").strip()
        if expected_sha and expected_sha != before_sha:
            raise _bridge_error(
                409,
                "Stale media digest mismatch",
                {"ok": False, "error_code": "stale_digest", "error": "Stale media digest mismatch", "before_sha256": before_sha, "retryable": False},
            )
        return media_id, sanitized_fields, row, before, before_sha

    def _mock_theme_architecture_payload(self, *, include_theme_json: bool = True) -> dict[str, Any]:
        tj_bytes = b'{"version":3,"settings":{"layout":{"contentSize":"800px"}}}'
        return {
            "ok": True,
            "theme": {
                "stylesheet": "twentytwentyfive",
                "template": "twentytwentyfive",
                "name": "Twenty Twenty-Five",
                "version": "1.0",
                "text_domain": "twentytwentyfive",
                "is_child": False,
            },
            "parent_theme": None,
            "is_block": True,
            "theme_json": {
                "exists": True,
                "source": "active",
                "truncated": False,
                "bytes": len(tj_bytes),
                "sha256": hashlib.sha256(tj_bytes).hexdigest(),
                "data": json.loads(tj_bytes.decode("utf-8")) if include_theme_json else None,
            },
            "wp_templates": [
                {
                    "slug": "index",
                    "id": "twentytwentyfive//index",
                    "title": "Index",
                    "source": "theme",
                    "origin": "theme",
                    "has_theme_file": True,
                    "is_custom": False,
                },
                {
                    "slug": "single-product",
                    "id": "twentytwentyfive//single-product",
                    "title": "Single Product",
                    "source": "plugin",
                    "origin": "woocommerce",
                    "has_theme_file": False,
                    "is_custom": False,
                },
            ],
            "wp_template_parts": [
                {
                    "slug": "header",
                    "id": "twentytwentyfive//header",
                    "title": "Header",
                    "source": "theme",
                    "origin": "theme",
                    "area": "header",
                    "has_theme_file": True,
                    "is_custom": False,
                }
            ],
            "woocommerce_overrides": [],
        }

    def _mock_woo_config_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "woocommerce_active": True,
            "settings_summary": {
                "wc_version": "9.4.2",
                "currency": str(self.options_store.get("woocommerce_currency", "NOK")),
                "currency_pos": "right_space",
                "price_num_decimals": int(self.options_store.get("woocommerce_price_num_decimals", 2)),
                "default_country": str(self.options_store.get("woocommerce_default_country", "NO")),
                "calc_taxes": self.options_store.get("woocommerce_calc_taxes", "yes") == "yes",
                "prices_include_tax": True,
                "tax_based_on": "shipping",
                "enable_guest_checkout": self.options_store.get("woocommerce_enable_guest_checkout", "yes") == "yes",
                "manage_stock": self.options_store.get("woocommerce_manage_stock", "yes") == "yes",
                "notify_low_stock_amount": int(self.options_store.get("woocommerce_notify_low_stock_amount", 2)),
                "force_ssl_checkout": True,
                "weight_unit": "kg",
                "dimension_unit": "cm",
                "permalinks": {
                    "product_base": "/produkt",
                    "category_base": "produktkategori",
                    "tag_base": "produkttagg",
                    "attribute_base": "",
                },
            },
            "shipping_zones": [
                {
                    "zone_id": 1,
                    "zone_name": "Norden",
                    "locations": [{"type": "country", "code": "NO"}, {"type": "country", "code": "SE"}],
                    "methods": [
                        {"instance_id": 1, "id": "free_shipping", "method_title": "Free shipping", "title": "Fri frakt", "enabled": True},
                    ],
                }
            ],
            "payment_gateways": [
                {
                    "id": "kco",
                    "title": "Klarna Checkout",
                    "method_title": "Klarna Checkout",
                    "enabled": True,
                    "has_fields": False,
                    "supports": ["products", "refunds"],
                }
            ],
            "checkout_flow": {
                "checkout_page_id": 12,
                "checkout_page_slug": "kasse",
                "checkout_page_template": "page-checkout.php",
                "checkout_has_blocks": False,
                "order_received_endpoint": "order-received",
                "klarna_checkout_active": True,
                "funnel_builder_active": False,
                "funnel_builder_thankyou_pages": [],
                "thankyou_hooks": [
                    {"hook": "woocommerce_thankyou", "priority": 10, "callback": "KCO_Templates::add_thankyou_page"},
                ],
                "tracking_plugins": [
                    {"slug": "gtm4wp", "plugin_file": "duracelltomi-google-tag-manager/duracelltomi-google-tag-manager-for-wordpress.php", "active": True},
                ],
            },
            "tax_classes": [{"name": "Standard", "slug": "", "rate_count": 1}],
            "webhooks": [],
            "hpos": {
                "enabled": True,
                "data_sync_enabled": False,
                "wc_orders_count": 120,
                "legacy_orders_count": 120,
                "pending_sync_count": 0,
            },
            "action_scheduler": {
                "available": True,
                "counts": {"pending": 2, "in-progress": 0, "failed": 0, "complete": 420, "canceled": 1},
                "top_failing_hooks": [],
            },
        }

    def _mock_performance_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "autoload_total_bytes": 184320,
            "autoload_count": 142,
            "top_autoload_options": [
                {"option_name": "rewrite_rules", "bytes": 48120},
                {"option_name": "wpseo_titles", "bytes": 12400},
            ],
            "transients": {"total": 45, "expired": 6},
            "db_bloat_counts": {
                "revisions": 18,
                "auto_drafts": 2,
                "trashed_posts": 1,
                "orphan_postmeta": 0,
                "orphan_termmeta": 0,
                "action_scheduler_logs": 250,
                "action_scheduler_completed_actions": 420,
            },
            "opcache": {
                "enabled": True,
                "cache_full": False,
                "used_memory": 41943040,
                "free_memory": 92274688,
                "wasted_memory": 0,
                "hit_rate": 99.4,
                "num_cached_scripts": 412,
            },
            "object_cache": {"external_object_cache": True, "ping_ok": True, "latency_ms": 0.42},
        }

    def _mock_security_audit_payload(self, *, include_checksums: bool = False) -> dict[str, Any]:
        checksums: dict[str, Any] = {"checked": False, "status": "skipped"}
        if include_checksums:
            checksums = {
                "checked": True,
                "cached": False,
                "wp_version": "6.7.1",
                "status": "ok",
                "verified": 1820,
                "mismatched_count": 0,
                "missing_count": 0,
                "mismatched": [],
                "missing": [],
            }
        return {
            "ok": True,
            "constants": {
                "disallow_file_edit": True,
                "disallow_file_mods": bool(self.constants.get("disallow_file_mods", False)),
                "wp_debug": False,
                "wp_debug_display": False,
                "wp_debug_log": True,
                "force_ssl_admin": True,
                "table_prefix": "azm_",
                "table_prefix_is_default": False,
                "xmlrpc_enabled": False,
                "rest_user_enumeration_exposed": False,
            },
            "public_probes": [
                {"target": "wp-content/debug.log", "status": 403, "publicly_readable": False, "ok": True},
                {"target": "wp-content/azom-ops-vault/", "status": 403, "publicly_readable": False, "ok": True},
                {"target": "uploads/azom-ops-snapshots/", "status": 403, "publicly_readable": False, "ok": True},
            ],
            "admin_and_auth": {
                "admin_role_count": 2,
                "mfa_plugins_detected": [],
                "mfa_plugin_active": False,
                "users_with_app_passwords": 0,
                "application_passwords_total": 0,
            },
            "core_checksums": checksums,
        }

    def _execute_mock_job(self, job: dict[str, Any]) -> dict[str, Any]:
        kind = str(job.get("kind") or "")
        params = dict(job.get("params") or {})
        now = int(time.time())
        job["status"] = "running"
        job["started_at"] = now
        job["updated_at"] = now
        try:
            if kind == "plugin_update":
                res = self.call("POST", "/azom-ops/v1/plugins/update", payload=params)
            elif kind == "security_audit":
                res = self.call(
                    "GET",
                    "/azom-ops/v1/security/audit",
                    params={"include_checksums": "1" if params.get("include_checksums") else "0"},
                )
            elif kind == "seo_batch_meta":
                res = self.call("POST", "/azom-ops/v1/seo/meta/batch", payload=params)
            elif kind == "seo_batch_media":
                res = self.call("POST", "/azom-ops/v1/seo/media/batch", payload=params)
            else:
                raise _bridge_error(400, f"Unsupported job kind: {kind}", error_code="invalid_job_kind")
            done_at = int(time.time())
            ok = bool(res.get("ok", True))
            job["status"] = "completed" if ok else "failed"
            job["updated_at"] = done_at
            job["finished_at"] = done_at
            job["http_status"] = int(res.get("http_status") or (200 if ok else 500))
            job["result"] = res
            job["error"] = None if ok else str(res.get("error") or "Job failed")
        except SecurityError as exc:
            done_at = int(time.time())
            resp = getattr(exc, "bridge_response", None)
            job["status"] = "failed"
            job["updated_at"] = done_at
            job["finished_at"] = done_at
            job["http_status"] = int(getattr(exc, "status", 500) or 500)
            job["result"] = resp if isinstance(resp, dict) else {"ok": False, "error": str(exc)}
            job["error"] = str(exc)
        return dict(job)

    def call(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        del timeout  # Unused by offline in-memory transport; kept for protocol parity.
        verb = method.upper()
        self.calls.append((verb, route, payload or params))

        if verb == "GET" and route == "/azom-ops/v1/health":
            res = self._mock_health_payload()
            expected_etag = self._etag_for_payload(res)
            if self._etag_matches(etag, expected_etag):
                return {"ok": True, "not_modified": True, "http_status": 304, "etag": expected_etag}
            res["etag"] = expected_etag
            return res

        if verb == "GET" and route == "/azom-ops/v1/capabilities":
            res = self._mock_capabilities_payload()
            expected_etag = self._etag_for_payload(res)
            if self._etag_matches(etag, expected_etag):
                return {"ok": True, "not_modified": True, "http_status": 304, "etag": expected_etag}
            res["etag"] = expected_etag
            return res

        if verb == "POST" and route == "/azom-ops/v1/health/canary":
            body = payload or {}
            canary_paths = self._sanitize_canary_paths(body.get("canary_paths"))
            canary_results, all_ok, http_status = self._probe_canary_paths(canary_paths)
            return {
                "ok": all_ok,
                "http_status": http_status,
                "canary_results": canary_results,
            }

        if verb == "GET" and route == "/azom-ops/v1/revisions":
            post_id = int((params or {}).get("post_id") or 0)
            revs = (
                [
                    {
                        "id": post_id * 10 + 1,
                        "parent": post_id,
                        "author": 1,
                        "modified_gmt": "2026-11-27T01:00:00",
                        "title": f"Revision for {post_id}",
                    }
                ]
                if post_id > 0
                else []
            )
            return {
                "ok": True,
                "post_id": post_id,
                "revisions": revs,
                "snapshots": list(self.snapshots),
            }

        if verb == "GET" and route == "/azom-ops/v1/translations":
            post_id = (params or {}).get("post_id")
            tr_map: dict[str, Any] = {}
            if post_id:
                pid = int(post_id)
                tr_map = {
                    "nb": {"id": pid, "status": "publish", "title": "Produkt NO"},
                    "sv": {"id": pid + 1000, "status": "publish", "title": "Produkt SV"},
                    "da": {"id": pid + 2000, "status": "draft", "title": "Produkt DK"},
                }
            return {
                "ok": True,
                "provider": "wpml",
                "default_lang": "nb",
                "languages": [
                    {"code": "nb", "name": "Norsk bokmål", "locale": "nb_NO", "active": True},
                    {"code": "sv", "name": "Svenska", "locale": "sv_SE", "active": False},
                    {"code": "da", "name": "Dansk", "locale": "da_DK", "active": False},
                ],
                "post_id": int(post_id) if post_id else None,
                "translations": tr_map,
            }

        if verb == "GET" and route == "/azom-ops/v1/snapshot":
            q = params or {}
            kind = str(q.get("kind") or "settings")
            if kind in {"theme_file", "plugin_file", "mu_plugin_file", "mu_plugin"}:
                if kind == "theme_file":
                    comp_kind = "theme"
                elif kind == "plugin_file":
                    comp_kind = "plugin"
                else:
                    comp_kind = "mu_plugin"
                key = self._validate_mu_or_component_path(
                    comp_kind,
                    str(q.get("slug") or ""),
                    str(q.get("path") or ""),
                )
                raw = self.files.get(key, b"")
                return {
                    "ok": True,
                    "kind": kind,
                    "exists": key in self.files,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                    "content": base64.b64encode(raw).decode("ascii"),
                }
            if kind in {"page", "post"}:
                pid = int(q.get("id") or 0)
                if pid <= 0:
                    raise _bridge_error(404, "Not found", error_code="not_found")
                pdata = {
                    "id": pid,
                    "title": f"Mock {kind} {pid}",
                    "content": "",
                    "status": "publish",
                    "modified_gmt": "2026-11-27 00:00:00",
                }
                return {
                    "ok": True,
                    "kind": kind,
                    "data": pdata,
                    "sha256": _canonical_seo_sha256(pdata),
                }
            sdata = {
                "title": str(self.options_store.get("blogname", "Azom Mock")),
                "description": str(self.options_store.get("blogdescription", "Nordisk e-handel")),
            }
            return {
                "ok": True,
                "kind": kind,
                "data": sdata,
                "sha256": _canonical_seo_sha256(sdata),
            }

        if verb == "POST" and route == "/azom-ops/v1/apply":
            body = payload or {}
            comp_kind = str(body.get("kind") or "theme")
            if comp_kind not in {"theme", "plugin", "mu_plugin"}:
                raise _bridge_error(400, "Unsupported component kind", error_code="invalid_payload")
            slug = str(body.get("slug") or "")
            cid = str(body.get("change_id") or "")
            entries = list(body.get("files") or [])
            dry_run = bool(body.get("dry_run", False))
            canary_paths = self._sanitize_canary_paths(body.get("canary_paths"))
            if cid and f"snap-{cid}.json" in self.snapshots:
                raise _bridge_error(409, "Snapshot already exists for change_id.", error_code="duplicate_change_id")
            staged: dict[str, bytes | None] = {}
            pre_snapshot_files: dict[str, dict[str, Any]] = {}
            total_bytes = 0
            for item in entries:
                rel = str(item.get("path") or "").lstrip("/")
                key = self._validate_mu_or_component_path(comp_kind, slug, rel)
                op = str(item.get("op") or "updated")
                expected_sha = str(item.get("expected_before_sha256") or "")
                prev = self.files.get(key)
                if op == "created" and prev is not None:
                    raise _bridge_error(409, "Target file already exists", error_code="target_exists")
                if expected_sha:
                    actual_sha = hashlib.sha256(prev if prev is not None else b"").hexdigest()
                    if actual_sha != expected_sha:
                        raise _bridge_error(409, "Stale target digest mismatch", error_code="stale_digest")
                pre_snapshot_files[rel] = {
                    "existed": prev is not None,
                    "bytes": prev,
                }
                if op == "deleted":
                    staged[key] = None
                else:
                    raw_bytes = base64.b64decode(str(item.get("content_b64") or ""))
                    if len(raw_bytes) > 65536:
                        raise _bridge_error(400, "File exceeds max limit", error_code="invalid_file_bytes")
                    total_bytes += len(raw_bytes)
                    if total_bytes > 1048576:
                        raise _bridge_error(413, "Total apply payload exceeds 1 MiB limit.", error_code="payload_too_large")
                    if key.lower().endswith(".json"):
                        try:
                            json.loads(raw_bytes.decode("utf-8"))
                        except Exception as exc:
                            raise _bridge_error(
                                422, f"JSON syntax check failed: {exc}", error_code="invalid_json_file"
                            ) from exc
                    staged[key] = raw_bytes
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "change_id": cid,
                    "files_validated": len(entries),
                    "total_bytes": total_bytes,
                    "canary_paths": canary_paths,
                }
            for key, raw_bytes in staged.items():
                if raw_bytes is None:
                    self.files.pop(key, None)
                else:
                    self.files[key] = raw_bytes
            self.snapshots.insert(0, f"snap-{cid}.json")
            self.snapshot_data[cid] = {"kind": comp_kind, "slug": slug, "files": pre_snapshot_files}
            self.cache_flushes += 1
            canary_results, all_ok, http_status = self._probe_canary_paths(canary_paths)
            if not all_ok:
                # Auto-revert pre-state on canary failure
                for rel, st in pre_snapshot_files.items():
                    key = self._validate_mu_or_component_path(comp_kind, slug, rel)
                    if not st["existed"] or st["bytes"] is None:
                        self.files.pop(key, None)
                    else:
                        self.files[key] = st["bytes"]
                self.cache_flushes += 1
                raise _bridge_error(
                    500,
                    "Post-apply loopback health probe failed; reverted automatically.",
                    {
                        "ok": False,
                        "error_code": "canary_probe_failed",
                        "error": "Post-apply loopback health probe failed; reverted automatically.",
                        "retryable": True,
                        "http_status": http_status,
                        "auto_reverted": True,
                        "canary_results": canary_results,
                    },
                )
            return {
                "ok": True,
                "change_id": cid,
                "files_written": len(entries),
                "http_status": http_status,
                "canary_results": canary_results,
            }

        if verb == "POST" and route == "/azom-ops/v1/rollback":
            body = payload or {}
            cid = str(body.get("change_id") or "").strip()
            comp_kind = str(body.get("kind") or "")
            slug = str(body.get("slug") or "")
            entries = list(body.get("files") or [])
            if not entries and cid:
                snap = self.snapshot_data.get(cid)
                if snap is None:
                    raise _bridge_error(404, "Local snapshot not found for change_id.", error_code="snapshot_not_found")
                snap_kind = str(snap.get("kind") or "")
                if snap_kind in {"elementor", "site_strings", "i18n_catalog"}:
                    if snap_kind == "elementor":
                        pid = int(snap["post_id"])
                        self.elementor_store[pid] = copy.deepcopy(snap["before_tree"])
                    elif snap_kind == "site_strings":
                        self.site_strings_store = copy.deepcopy(snap["before_store"])
                    elif snap_kind == "i18n_catalog":
                        cat_key = tuple(snap["catalog_key"])
                        if snap.get("before_catalog") is None:
                            self.i18n_catalogs.pop(cat_key, None)
                        else:
                            self.i18n_catalogs[cat_key] = copy.deepcopy(snap["before_catalog"])
                    self.cache_flushes += 1
                    return {
                        "ok": True,
                        "change_id": cid,
                        "kind": snap_kind,
                        "restored": True,
                        "http_status": 200,
                    }
                if not comp_kind:
                    comp_kind = snap_kind or "theme"
                if not slug:
                    slug = str(snap.get("slug") or "")
                entries = [
                    {
                        "path": rel,
                        "op": "updated" if st["existed"] else "deleted",
                        "content_b64": base64.b64encode(st["bytes"] or b"").decode("ascii") if st["existed"] else "",
                    }
                    for rel, st in dict(snap.get("files") or {}).items()
                ]
            comp_kind = comp_kind or "theme"
            if comp_kind not in {"theme", "plugin", "mu_plugin"} or not entries:
                raise _bridge_error(400, "Invalid rollback payload", error_code="invalid_payload")
            probe_health = bool(body.get("probe_health", False))
            canary_paths = self._sanitize_canary_paths(body.get("canary_paths"))
            for item in entries:
                rel = str(item.get("path") or "").lstrip("/")
                key = self._validate_mu_or_component_path(comp_kind, slug, rel)
                if item.get("op") == "deleted":
                    self.files.pop(key, None)
                else:
                    self.files[key] = base64.b64decode(str(item.get("content_b64") or ""))
            self.cache_flushes += 1
            http_status = 200
            canary_results: list[dict[str, Any]] = []
            if probe_health:
                canary_results, all_ok, http_status = self._probe_canary_paths(canary_paths)
                if not all_ok:
                    raise _bridge_error(
                        500,
                        "Post-rollback health probe failed.",
                        {
                            "ok": False,
                            "error_code": "canary_probe_failed",
                            "error": "Post-rollback health probe failed.",
                            "retryable": True,
                            "change_id": cid,
                            "restored_files": len(entries),
                            "http_status": http_status,
                            "canary_results": canary_results,
                        },
                    )
            resp: dict[str, Any] = {
                "ok": True,
                "restored_files": len(entries),
                "http_status": http_status,
            }
            if cid:
                resp["change_id"] = cid
            if probe_health:
                resp["canary_results"] = canary_results
            return resp

        if verb == "GET" and route == "/azom-ops/v1/files/tree":
            q = params or {}
            comp_kind = str(q.get("kind") or "").strip()
            slug = str(q.get("slug") or "").strip()
            if comp_kind not in {"theme", "plugin", "mu_plugin"}:
                raise _bridge_error(400, "Unsupported component kind.", error_code="invalid_kind")
            depth = max(1, min(4, int(q.get("depth") or 3)))
            max_entries = max(1, min(500, int(q.get("max_entries") or 250)))
            if comp_kind == "mu_plugin" and slug in {"", "_root", "mu-plugins"}:
                prefix = "mu_plugin/"
            else:
                if not slug or ".." in slug:
                    raise _bridge_error(400, "Invalid component slug.", error_code="invalid_slug")
                prefix = f"{comp_kind}/{slug}/"
            matched: list[dict[str, Any]] = []
            for key, raw in sorted(self.files.items()):
                if not key.startswith(prefix):
                    continue
                rel = key[len(prefix) :]
                if rel.count("/") + 1 > depth:
                    continue
                matched.append(
                    {
                        "path": rel,
                        "size": len(raw),
                        "mtime": 1764201600,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                )
            truncated = len(matched) > max_entries
            return {
                "ok": True,
                "kind": comp_kind,
                "slug": slug,
                "root_exists": len(matched) > 0,
                "truncated": truncated,
                "entries": matched[:max_entries],
            }

        if verb == "POST" and route == "/azom-ops/v1/files/search":
            body = payload or {}
            comp_kind = str(body.get("kind") or "").strip()
            slug = str(body.get("slug") or "").strip()
            query = str(body.get("query") or "")
            mode = str(body.get("mode") or "literal").strip().lower()
            if comp_kind not in {"theme", "plugin", "mu_plugin"}:
                raise _bridge_error(400, "Unsupported component kind.", error_code="invalid_kind")
            if not query or len(query) > 256:
                raise _bridge_error(400, "Query must be 1..256 bytes.", error_code="invalid_query")
            if mode not in {"literal", "regex"}:
                raise _bridge_error(400, "Mode must be literal or regex.", error_code="invalid_mode")
            compiled: re.Pattern[str] | None = None
            if mode == "regex":
                try:
                    compiled = re.compile(query)
                except re.error as exc:
                    raise _bridge_error(400, f"Invalid regular expression: {exc}", error_code="invalid_regex") from exc
            max_matches = max(1, min(100, int(body.get("max_matches") or 50)))
            context_lines = max(0, min(3, int(body.get("context_lines") if body.get("context_lines") is not None else 1)))
            if comp_kind == "mu_plugin" and slug in {"", "_root", "mu-plugins"}:
                prefix = "mu_plugin/"
            else:
                if not slug or ".." in slug:
                    raise _bridge_error(400, "Invalid component slug.", error_code="invalid_slug")
                prefix = f"{comp_kind}/{slug}/"
            matches: list[dict[str, Any]] = []
            truncated = False
            for key, raw in sorted(self.files.items()):
                if not key.startswith(prefix):
                    continue
                rel = key[len(prefix) :]
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                lines = text.splitlines()
                for idx_l, line_txt in enumerate(lines):
                    hit = (
                        query.lower() in line_txt.lower()
                        if mode == "literal"
                        else bool(compiled and compiled.search(line_txt))
                    )
                    if not hit:
                        continue
                    if len(matches) >= max_matches:
                        truncated = True
                        break
                    before_ctx = lines[max(0, idx_l - context_lines) : idx_l] if context_lines > 0 else []
                    after_ctx = lines[idx_l + 1 : idx_l + 1 + context_lines] if context_lines > 0 else []
                    matches.append(
                        {
                            "path": rel,
                            "line": idx_l + 1,
                            "text": line_txt[:500],
                            "before": [b[:500] for b in before_ctx],
                            "after": [a[:500] for a in after_ctx],
                        }
                    )
                if truncated:
                    break
            return {
                "ok": True,
                "kind": comp_kind,
                "slug": slug,
                "query": query,
                "mode": mode,
                "truncated": truncated,
                "matches": matches,
            }

        if verb == "GET" and route == "/azom-ops/v1/theme/architecture":
            q = params or {}
            include_tj = str(q.get("include_theme_json", "1")) not in {"0", "false", "False", "no"}
            return self._mock_theme_architecture_payload(include_theme_json=include_tj)

        if verb == "GET" and route == "/azom-ops/v1/theme/custom-styles":
            q = params or {}
            kind = str(q.get("kind") or "custom_css").strip()
            if kind not in {"custom_css", "wp_global_styles"}:
                raise _bridge_error(400, "kind must be custom_css or wp_global_styles.", error_code="invalid_style_kind")
            st = self.custom_styles_store[kind]
            content = str(st["content"])
            return {
                "ok": True,
                "kind": kind,
                "stylesheet": "twentytwentyfive",
                "exists": bool(st["exists"]),
                "post_id": int(st["post_id"]),
                "bytes": len(content.encode("utf-8")),
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "content": content,
            }

        if verb == "POST" and route == "/azom-ops/v1/theme/custom-styles":
            body = payload or {}
            kind = str(body.get("kind") or "custom_css").strip()
            if kind not in {"custom_css", "wp_global_styles"}:
                raise _bridge_error(400, "kind must be custom_css or wp_global_styles.", error_code="invalid_style_kind")
            if "content" not in body or not isinstance(body["content"], str):
                raise _bridge_error(400, "content must be a string.", error_code="invalid_content")
            content = body["content"]
            if len(content.encode("utf-8")) > 65536 or "\x00" in content:
                raise _bridge_error(400, "Invalid or oversized style content.", error_code="invalid_content")
            if kind == "wp_global_styles":
                try:
                    parsed_gs = json.loads(content)
                except Exception as exc:
                    raise _bridge_error(
                        422, "wp_global_styles content must be a valid JSON object.", error_code="invalid_global_styles_json"
                    ) from exc
                if not isinstance(parsed_gs, dict):
                    raise _bridge_error(
                        422, "wp_global_styles content must be a valid JSON object.", error_code="invalid_global_styles_json"
                    )
            st = self.custom_styles_store[kind]
            before_content = str(st["content"])
            before_sha = hashlib.sha256(before_content.encode("utf-8")).hexdigest()
            expected_sha = str(body.get("expected_before_sha256") or "").strip()
            if expected_sha and expected_sha != before_sha:
                raise _bridge_error(409, "Stale target digest mismatch", error_code="stale_digest")
            canary_paths = self._sanitize_canary_paths(body.get("canary_paths"))
            probe_health = bool(body.get("probe_health", True))
            st["content"] = content
            st["exists"] = True
            self.cache_flushes += 1
            canary_results: list[dict[str, Any]] = []
            http_status = 200
            if probe_health:
                canary_results, all_ok, http_status = self._probe_canary_paths(canary_paths)
                if not all_ok:
                    st["content"] = before_content
                    self.cache_flushes += 1
                    raise _bridge_error(
                        500,
                        "Post-style-apply canary health probe failed; reverted automatically.",
                        {
                            "ok": False,
                            "error_code": "canary_probe_failed",
                            "error": "Post-style-apply canary health probe failed; reverted automatically.",
                            "retryable": True,
                            "http_status": http_status,
                            "auto_reverted": True,
                            "canary_results": canary_results,
                        },
                    )
            return {
                "ok": True,
                "kind": kind,
                "stylesheet": "twentytwentyfive",
                "post_id": int(st["post_id"]),
                "before_sha256": before_sha,
                "after_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "before": before_content,
                "after": content,
                "bytes": len(content.encode("utf-8")),
                "http_status": http_status,
                "canary_results": canary_results,
            }

        if verb == "POST" and route == "/azom-ops/v1/cache/flush":
            body = payload or {}
            scope = str(body.get("scope") or "all").strip().lower()
            if scope not in {"all", "urls", "post_ids"}:
                raise _bridge_error(
                    400,
                    "Unsupported cache flush scope. Expected all, urls, or post_ids.",
                    error_code="invalid_cache_scope",
                )
            if scope == "post_ids":
                raw_ids = body.get("post_ids")
                if not isinstance(raw_ids, list) or not raw_ids:
                    raise _bridge_error(400, "post_ids must be a non-empty array when scope is post_ids.", error_code="missing_post_ids")
                if len(raw_ids) > 20:
                    raise _bridge_error(400, "post_ids exceeds max limit of 20 items.", error_code="too_many_items")
                self.cache_flushes += 1
                return {
                    "ok": True,
                    "scope": "post_ids",
                    "count": len(raw_ids),
                    "flushed": ["clean_post_cache", "litespeed_post"],
                    "fallback": False,
                }
            if scope == "urls":
                raw_urls = body.get("urls")
                if not isinstance(raw_urls, list) or not raw_urls:
                    raise _bridge_error(400, "urls must be a non-empty array when scope is urls.", error_code="missing_urls")
                if len(raw_urls) > 20:
                    raise _bridge_error(400, "urls exceeds max limit of 20 items.", error_code="too_many_items")
                self.cache_flushes += 1
                return {
                    "ok": True,
                    "scope": "urls",
                    "count": len(raw_urls),
                    "flushed": ["litespeed_urls"],
                    "fallback": False,
                }
            self.cache_flushes += 1
            return {
                "ok": True,
                "scope": "all",
                "flushed": ["wp_object_cache", "wc_product_transients", "litespeed"],
                "fallback": False,
            }

        if verb == "POST" and route == "/azom-ops/v1/maintenance":
            enabled = bool((payload or {}).get("enabled"))
            self.maintenance_active = enabled
            duration = min(900, max(30, int((payload or {}).get("duration_seconds") or 300)))
            if enabled:
                until = int(time.time()) + duration
                self.maintenance_until = until
                return {"ok": True, "enabled": True, "duration_seconds": duration, "until": until}
            self.maintenance_until = 0
            return {"ok": True, "enabled": False}

        if verb == "POST" and route == "/azom-ops/v1/maintenance/gc":
            body = payload or {}
            max_snaps = max(1, min(200, int(body.get("max_snapshot_count") or 50)))
            max_bak_bytes = max(1048576, min(1073741824, int(body.get("max_backup_bytes") or 262144000)))
            snaps_freed = 0
            snaps_freed_bytes = 0
            while len(self.snapshots) > max_snaps:
                removed = self.snapshots.pop()
                cid_key = removed.removeprefix("snap-").removesuffix(".json")
                self.snapshot_data.pop(cid_key, None)
                snaps_freed += 1
                snaps_freed_bytes += 512
            baks_freed = 0
            baks_freed_bytes = 0
            total_bak_bytes = sum(int(b.get("bytes") or 0) for b in self.plugin_backups.values())
            for bid in list(self.plugin_backups.keys()):
                if total_bak_bytes <= max_bak_bytes:
                    break
                removed_bak = self.plugin_backups.pop(bid)
                sz = int(removed_bak.get("bytes") or 0)
                total_bak_bytes -= sz
                baks_freed += 1
                baks_freed_bytes += sz
            return {
                "ok": True,
                "snapshots_freed_count": snaps_freed,
                "snapshots_freed_bytes": snaps_freed_bytes,
                "backups_freed_count": baks_freed,
                "backups_freed_bytes": baks_freed_bytes,
                "nonces_freed_count": 0,
                "total_freed_bytes": snaps_freed_bytes + baks_freed_bytes,
            }

        if verb == "GET" and route == "/azom-ops/v1/options":
            q = params or {}
            raw_keys = q.get("keys")
            if raw_keys is None or str(raw_keys).strip() == "":
                keys = sorted(_ALLOWED_OPTIONS.keys())
            else:
                keys = [k.strip() for k in str(raw_keys).split(",") if k.strip()]
            for k in keys:
                self._validate_option_key(k)
            values = {k: self.options_store[k] for k in sorted(set(keys))}
            return {
                "ok": True,
                "options": values,
                "sha256": _canonical_seo_sha256(values),
            }

        if verb == "POST" and route == "/azom-ops/v1/options/apply":
            body = payload or {}
            cid = str(body.get("change_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,48}", cid):
                raise _bridge_error(400, "Invalid change_id.", error_code="invalid_change_id")
            raw_opts = body.get("options")
            if not isinstance(raw_opts, dict) or not raw_opts:
                raise _bridge_error(400, "options must be a non-empty key/value object.", error_code="invalid_options")
            expected_sha = str(body.get("expected_before_sha256") or "").strip().lower()
            if not re.fullmatch(r"[a-f0-9]{64}", expected_sha):
                raise _bridge_error(
                    400,
                    "expected_before_sha256 must be a 64-character hex digest.",
                    error_code="missing_before_sha256",
                )
            sanitized: dict[str, Any] = {}
            for k, v in raw_opts.items():
                self._validate_option_key(str(k))
                sanitized[str(k)] = self._sanitize_option_value(str(k), v)
            keys_sorted = sorted(sanitized.keys())
            before = {k: self.options_store[k] for k in keys_sorted}
            before_sha = _canonical_seo_sha256(before)
            if not hmac.compare_digest(before_sha, expected_sha):
                raise _bridge_error(
                    409,
                    "Options changed before apply; expected_before_sha256 mismatch.",
                    {
                        "ok": False,
                        "error_code": "stale_before_sha256",
                        "error": "Options changed before apply; expected_before_sha256 mismatch.",
                        "before_sha256": before_sha,
                        "before": before,
                        "retryable": False,
                    },
                )
            changed = False
            for k, v in sanitized.items():
                if self.options_store.get(k) != v:
                    self.options_store[k] = v
                    changed = True
            if changed:
                self.cache_flushes += 1
            after = {k: self.options_store[k] for k in keys_sorted}
            after_sha = _canonical_seo_sha256(after)
            return {
                "ok": True,
                "change_id": cid,
                "before": before,
                "after": after,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }

        if verb == "GET" and route == "/azom-ops/v1/plugins/inventory":
            q = params or {}
            include_updates = str(q.get("include_updates", "1")) not in {"0", "false", "False", "no"}
            paused_files = {str(p.get("plugin_file") or "") for p in self.paused_plugins}
            plugins_out: list[dict[str, Any]] = []
            for row in self.plugins.values():
                item = dict(row)
                item["is_paused"] = item["plugin_file"] in paused_files or bool(item.get("is_paused"))
                if not include_updates:
                    item["update_available"] = False
                    item["new_version"] = None
                plugins_out.append(item)
            return {
                "ok": True,
                "plugins": plugins_out,
                "mu_plugins": [dict(m) for m in self.mu_plugins],
                "dropins": [dict(d) for d in self.dropins],
                "constants": dict(self.constants),
                "autoupdate_filters": [dict(f) for f in self.autoupdate_filters],
                "wp_version": "6.7.1",
                "php_version": "8.3.12",
            }

        if verb == "POST" and route == "/azom-ops/v1/plugins/update":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            plugin_file = str(body.get("plugin_file") or "").strip()
            if not change_id or len(change_id) < 4:
                raise _bridge_error(400, "Invalid change_id")
            if not plugin_file or ".." in plugin_file:
                raise _bridge_error(400, "Invalid plugin_file")
            if _is_bridge_plugin(plugin_file):
                raise _bridge_error(403, "Self-update of azom-ops-bridge is refused.")
            if self.constants.get("disallow_file_mods"):
                raise _bridge_error(403, "DISALLOW_FILE_MODS is enabled on this site.")
            row = self.plugins.get(plugin_file)
            if row is None:
                raise _bridge_error(404, f"Plugin not installed: {plugin_file}")
            slug = str(row["slug"])
            from_version = str(row["version"])
            target_version = body.get("target_version")
            next_version = str(target_version or row.get("new_version") or from_version)
            if target_version and row.get("new_version") and str(target_version) != str(row["new_version"]):
                raise _bridge_error(409, "Requested target_version does not match available update version.")

            backup_before = bool(body.get("backup_before", True))
            probe_health = bool(body.get("probe_health", True))
            canary_paths = self._sanitize_canary_paths(body.get("canary_paths"))

            backup_id = ""
            backup_sha256 = ""
            if backup_before:
                backup_id = f"pbackup-{change_id}-{slug}.zip"
                raw_payload = f"{plugin_file}:{from_version}".encode()
                backup_sha256 = hashlib.sha256(raw_payload).hexdigest()
                self.plugin_backups[backup_id] = {
                    "backup_id": backup_id,
                    "plugin_file": plugin_file,
                    "slug": slug,
                    "version": from_version,
                    "sha256": backup_sha256,
                    "bytes": len(raw_payload),
                    "modified_gmt": "2026-11-27T08:00:00Z",
                }
            self.cache_flushes += 1
            canary_results: list[dict[str, Any]] = []
            if probe_health:
                canary_results, all_ok, failed_status = self._probe_canary_paths(
                    canary_paths, plugin_file=plugin_file
                )
                if not all_ok:
                    return {
                        "ok": False,
                        "plugin_file": plugin_file,
                        "slug": slug,
                        "from_version": from_version,
                        "to_version": from_version,
                        "backup_id": backup_id,
                        "backup_sha256": backup_sha256,
                        "http_status": failed_status,
                        "auto_reverted": backup_before,
                        "canary_results": canary_results,
                        "error": "Post-update canary health probe failed; reverted automatically.",
                    }
            row["version"] = next_version
            if row.get("new_version") == next_version:
                row["update_available"] = False
                row["new_version"] = None
            return {
                "ok": True,
                "plugin_file": plugin_file,
                "slug": slug,
                "from_version": from_version,
                "to_version": next_version,
                "backup_id": backup_id,
                "backup_sha256": backup_sha256,
                "http_status": 200,
                "auto_reverted": False,
                "canary_results": canary_results,
                "error": None,
            }

        if verb == "POST" and route == "/azom-ops/v1/plugins/rollback":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            plugin_file = str(body.get("plugin_file") or "").strip()
            backup_id = str(body.get("backup_id") or "").strip()
            if not change_id or len(change_id) < 4:
                raise _bridge_error(400, "Invalid change_id", error_code="invalid_change_id")
            if not plugin_file or ".." in plugin_file:
                raise _bridge_error(400, "Invalid plugin_file", error_code="invalid_plugin_file")
            if _is_bridge_plugin(plugin_file):
                raise _bridge_error(403, "Rollback of azom-ops-bridge is refused.", error_code="bridge_protected")
            slug = _plugin_slug_from_file(plugin_file)
            if not backup_id:
                backup_id = f"pbackup-{change_id}-{slug}.zip"
            if not backup_id.startswith("pbackup-") or not backup_id.endswith(".zip") or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
                raise _bridge_error(400, "Invalid backup_id format.", error_code="invalid_backup_id")
            backup = self.plugin_backups.get(backup_id)
            if backup is None:
                raise _bridge_error(404, f"Plugin backup not found: {backup_id}", error_code="backup_not_found")
            if backup["slug"] != slug:
                raise _bridge_error(400, "Backup archive does not belong to target plugin.", error_code="backup_slug_mismatch")
            canary_paths = self._sanitize_canary_paths(body.get("canary_paths"))
            probe_health = bool(body.get("probe_health", True))
            row = self.plugins.get(plugin_file)
            restored_version = str(backup["version"])
            if row is not None:
                prev_ver = str(row["version"])
                row["version"] = restored_version
                if prev_ver != restored_version:
                    row["update_available"] = True
                    row["new_version"] = prev_ver
                if "was_active" in body and body["was_active"] is not None:
                    row["active"] = bool(body["was_active"])
                row["is_paused"] = False
            self.cache_flushes += 1
            canary_results: list[dict[str, Any]] = []
            http_status = 200
            if probe_health:
                canary_results, all_ok, http_status = self._probe_canary_paths(
                    canary_paths, plugin_file=plugin_file
                )
                if not all_ok:
                    raise _bridge_error(
                        500,
                        "Post-rollback health probe failed.",
                        {
                            "ok": False,
                            "error_code": "canary_probe_failed",
                            "error": "Post-rollback health probe failed.",
                            "retryable": True,
                            "change_id": change_id,
                            "plugin_file": plugin_file,
                            "slug": slug,
                            "restored_version": restored_version,
                            "backup_id": backup_id,
                            "http_status": http_status,
                            "canary_results": canary_results,
                        },
                    )
            resp_rb: dict[str, Any] = {
                "ok": True,
                "change_id": change_id,
                "plugin_file": plugin_file,
                "slug": slug,
                "restored_version": restored_version,
                "backup_id": backup_id,
                "http_status": http_status,
            }
            if canary_results:
                resp_rb["canary_results"] = canary_results
            return resp_rb

        if verb == "POST" and route == "/azom-ops/v1/plugins/autoupdate":
            body = payload or {}
            changes = body.get("changes")
            if not isinstance(changes, list) or not changes:
                raise _bridge_error(400, "Missing changes array")
            for item in changes:
                if not isinstance(item, dict):
                    raise _bridge_error(400, "Invalid change entry")
                pf = str(item.get("plugin_file") or "").strip()
                if not pf or ".." in pf:
                    raise _bridge_error(400, "Invalid plugin_file")
                if _is_bridge_plugin(pf):
                    raise _bridge_error(403, "Auto-update mutation of azom-ops-bridge is refused.")
                if not isinstance(item.get("enabled"), bool):
                    raise _bridge_error(400, "enabled must be a boolean")
            before = sorted(pf for pf, row in self.plugins.items() if row.get("auto_update"))
            current_set = set(before)
            applied: list[dict[str, Any]] = []
            for item in changes:
                pf = str(item["plugin_file"]).strip()
                enabled = bool(item["enabled"])
                had = pf in current_set
                if enabled:
                    current_set.add(pf)
                else:
                    current_set.discard(pf)
                if pf in self.plugins:
                    self.plugins[pf]["auto_update"] = enabled
                applied.append({"plugin_file": pf, "enabled": enabled, "changed": had != enabled})
            after = sorted(current_set)
            warnings: list[str] = []
            if self.constants.get("automatic_updater_disabled"):
                warnings.append("AUTOMATIC_UPDATER_DISABLED is enabled; WordPress background auto-updates will not run.")
            if self.constants.get("disallow_file_mods"):
                warnings.append("DISALLOW_FILE_MODS is enabled; WordPress cannot apply auto-updates.")
            if self.autoupdate_filters:
                warnings.append("Active auto_update_plugin filter callbacks may override auto_update_plugins option.")
            return {
                "ok": True,
                "before": before,
                "after": after,
                "applied": applied,
                "filter_warnings": warnings,
            }

        if verb == "POST" and route == "/azom-ops/v1/plugins/toggle":
            body = payload or {}
            plugin_file = str(body.get("plugin_file") or "").strip()
            if not plugin_file or ".." in plugin_file:
                raise _bridge_error(400, "Invalid plugin_file")
            if _is_bridge_plugin(plugin_file):
                raise _bridge_error(403, "Toggling azom-ops-bridge is refused.")
            if not isinstance(body.get("active"), bool):
                raise _bridge_error(400, "active must be a boolean")
            row = self.plugins.get(plugin_file)
            if row is None:
                raise _bridge_error(404, f"Plugin not installed: {plugin_file}")
            want_active = bool(body["active"])
            probe_health = bool(body.get("probe_health", True))
            was_active = bool(row["active"])
            self.cache_flushes += 1
            if probe_health and plugin_file in self.fail_probe_for_plugins:
                return {
                    "ok": False,
                    "plugin_file": plugin_file,
                    "active": was_active,
                    "auto_reverted": True,
                    "http_status": 500,
                }
            row["active"] = want_active
            return {
                "ok": True,
                "plugin_file": plugin_file,
                "active": want_active,
                "auto_reverted": False,
                "http_status": 200,
            }

        if verb == "GET" and route == "/azom-ops/v1/plugins/diagnostics":
            q = params or {}
            log_lines = max(0, min(300, int(q.get("log_lines") if q.get("log_lines") is not None else 80)))
            hooks_raw = str(q.get("hooks") or "").strip()
            requested_hooks = (
                [h.strip() for h in hooks_raw.split(",") if h.strip()]
                if hooks_raw
                else list(self.hook_map.keys())
            )
            hook_out: dict[str, list[dict[str, Any]]] = {}
            for hook_name in requested_hooks:
                if hook_name == "auto_update_plugin" and self.autoupdate_filters:
                    hook_out[hook_name] = [dict(f) for f in self.autoupdate_filters]
                else:
                    hook_out[hook_name] = [dict(entry) for entry in self.hook_map.get(hook_name, [])]
            backups_out = [
                {
                    "backup_id": b["backup_id"],
                    "slug": b["slug"],
                    "bytes": b["bytes"],
                    "modified_gmt": b["modified_gmt"],
                }
                for b in self.plugin_backups.values()
            ]
            return {
                "ok": True,
                "paused_plugins": [dict(p) for p in self.paused_plugins],
                "debug_log_tail": list(self.debug_log_lines[-log_lines:]) if log_lines > 0 else [],
                "hook_map": hook_out,
                "available_backups": backups_out,
                "bridge_health": self._mock_health_payload(),
            }

        if verb == "GET" and route == "/azom-ops/v1/seo/overview":
            home = self.base_url.rstrip("/")
            sitemaps: list[str] = []
            if self.seo_plugin in {"yoast", "rankmath"}:
                sitemaps.append(f"{home}/sitemap_index.xml")
            elif self.seo_plugin in {"aioseo", "seopress"}:
                sitemaps.append(f"{home}/sitemap.xml")
            sitemaps.append(f"{home}/wp-sitemap.xml")
            counts = {
                "products": sum(1 for (otype, _) in self.seo_entities_store if otype == "product"),
                "pages": sum(1 for (otype, _) in self.seo_entities_store if otype == "page"),
                "posts": sum(1 for (otype, _) in self.seo_entities_store if otype == "post"),
                "media": len(self.seo_media_store),
            }
            return {
                "ok": True,
                "seo_plugin": self.seo_plugin,
                "seo_plugin_version": self.seo_plugin_version,
                "blog_public": bool(self.blog_public),
                "permalink_structure": self.permalink_structure,
                "home_url": home,
                "sitemap_urls": sitemaps,
                "robots_url": f"{home}/robots.txt",
                "multilingual": "wpml",
                "counts": counts,
            }

        if verb == "GET" and route == "/azom-ops/v1/seo/entities":
            q = params or {}
            obj_type = str(q.get("object_type") or "all").strip().lower()
            if obj_type != "all" and obj_type not in _SEO_ALLOWED_OBJECT_TYPES:
                raise _bridge_error(400, f"Unsupported object_type: {obj_type}")
            taxonomy = str(q.get("taxonomy") or "").strip()
            raw_oid = q.get("object_id")
            if raw_oid is not None and str(raw_oid).strip() != "":
                try:
                    target_oid = int(raw_oid)
                except (TypeError, ValueError):
                    target_oid = 0
                if target_oid <= 0:
                    raise _bridge_error(400, "Invalid object_id")
                rows = [
                    {
                        **dict(row),
                        "internal_links": list(row.get("internal_links") or []),
                        "before_sha256": _canonical_seo_sha256(self._seo_entity_snapshot(row)),
                    }
                    for (otype, oid), row in sorted(
                        self.seo_entities_store.items(), key=lambda kv: (kv[0][0], kv[0][1])
                    )
                    if oid == target_oid
                    and (obj_type == "all" or otype == obj_type)
                    and (not taxonomy or str(row.get("taxonomy") or "") == taxonomy)
                ]
                return {
                    "ok": True,
                    "seo_plugin": self.seo_plugin,
                    "entities": rows,
                    "total": len(rows),
                }
            limit = max(1, min(100, int(q.get("limit") or 50)))
            page = max(1, int(q.get("page") or 1))
            rows = [
                {
                    **dict(row),
                    "internal_links": list(row.get("internal_links") or []),
                    "before_sha256": _canonical_seo_sha256(self._seo_entity_snapshot(row)),
                }
                for (otype, _oid), row in sorted(self.seo_entities_store.items(), key=lambda kv: (kv[0][0], kv[0][1]))
                if (obj_type == "all" or otype == obj_type)
                and (not taxonomy or str(row.get("taxonomy") or "") == taxonomy)
            ]
            total = len(rows)
            start = (page - 1) * limit
            return {
                "ok": True,
                "seo_plugin": self.seo_plugin,
                "entities": rows[start : start + limit],
                "total": total,
            }

        if verb == "POST" and route == "/azom-ops/v1/seo/meta":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            if not change_id:
                raise _bridge_error(400, "Invalid change_id", error_code="invalid_change_id")
            obj_type, obj_id, sanitized_fields, row, before, before_sha = self._prepare_seo_meta_item(body)
            for k, v in sanitized_fields.items():
                row[k] = v
            self.cache_flushes += 1
            after = self._seo_entity_snapshot(row)
            after_sha = _canonical_seo_sha256(after)
            return {
                "ok": True,
                "change_id": change_id,
                "seo_plugin": self.seo_plugin,
                "object_type": obj_type,
                "object_id": obj_id,
                "before": before,
                "after": after,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }

        if verb == "POST" and route == "/azom-ops/v1/seo/meta/batch":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            if not change_id:
                raise _bridge_error(400, "Invalid change_id", error_code="invalid_change_id")
            items = body.get("items")
            if not isinstance(items, list) or not items:
                raise _bridge_error(400, "Missing items array", error_code="missing_items")
            if len(items) > 50:
                raise _bridge_error(400, "Batch size exceeds maximum of 50 items.", error_code="batch_limit_exceeded")
            prepared = [self._prepare_seo_meta_item(dict(item)) for item in items]
            results: list[dict[str, Any]] = []
            for obj_type, obj_id, sanitized_fields, row, before, before_sha in prepared:
                for k, v in sanitized_fields.items():
                    row[k] = v
                after = self._seo_entity_snapshot(row)
                results.append(
                    {
                        "object_type": obj_type,
                        "object_id": obj_id,
                        "ok": True,
                        "before": before,
                        "after": after,
                        "before_sha256": before_sha,
                        "after_sha256": _canonical_seo_sha256(after),
                        "error": None,
                    }
                )
            self.cache_flushes += 1
            return {
                "ok": True,
                "change_id": change_id,
                "seo_plugin": self.seo_plugin,
                "processed": len(results),
                "succeeded": len(results),
                "failed": 0,
                "results": results,
            }

        if verb == "GET" and route == "/azom-ops/v1/seo/media":
            q = params or {}
            raw_mid = q.get("media_id")
            if raw_mid is not None and str(raw_mid).strip() != "":
                try:
                    target_mid = int(raw_mid)
                except (TypeError, ValueError):
                    target_mid = 0
                if target_mid <= 0:
                    raise _bridge_error(400, "Invalid media_id")
                row = self.seo_media_store.get(target_mid)
                rows = (
                    [{**dict(row), "before_sha256": _canonical_seo_sha256(self._seo_media_snapshot(row))}]
                    if row is not None
                    else []
                )
                return {
                    "ok": True,
                    "media": rows,
                    "total": len(rows),
                }
            limit = max(1, min(100, int(q.get("limit") or 100)))
            page = max(1, int(q.get("page") or 1))
            rows = [
                {
                    **dict(row),
                    "before_sha256": _canonical_seo_sha256(self._seo_media_snapshot(row)),
                }
                for _mid, row in sorted(self.seo_media_store.items())
            ]
            total = len(rows)
            start = (page - 1) * limit
            return {
                "ok": True,
                "media": rows[start : start + limit],
                "total": total,
            }

        if verb == "POST" and route == "/azom-ops/v1/seo/media":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            if not change_id:
                raise _bridge_error(400, "Invalid change_id", error_code="invalid_change_id")
            media_id, sanitized_fields, row, before, before_sha = self._prepare_seo_media_item(body)
            for k, v in sanitized_fields.items():
                row[k] = v
            self.cache_flushes += 1
            after = self._seo_media_snapshot(row)
            after_sha = _canonical_seo_sha256(after)
            return {
                "ok": True,
                "change_id": change_id,
                "media_id": media_id,
                "before": before,
                "after": after,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }

        if verb == "POST" and route == "/azom-ops/v1/seo/media/batch":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            if not change_id:
                raise _bridge_error(400, "Invalid change_id", error_code="invalid_change_id")
            items = body.get("items")
            if not isinstance(items, list) or not items:
                raise _bridge_error(400, "Missing items array", error_code="missing_items")
            if len(items) > 50:
                raise _bridge_error(400, "Batch size exceeds maximum of 50 items.", error_code="batch_limit_exceeded")
            prepared = [self._prepare_seo_media_item(dict(item)) for item in items]
            results: list[dict[str, Any]] = []
            for media_id, sanitized_fields, row, before, before_sha in prepared:
                for k, v in sanitized_fields.items():
                    row[k] = v
                after = self._seo_media_snapshot(row)
                results.append(
                    {
                        "media_id": media_id,
                        "ok": True,
                        "before": before,
                        "after": after,
                        "before_sha256": before_sha,
                        "after_sha256": _canonical_seo_sha256(after),
                        "error": None,
                    }
                )
            self.cache_flushes += 1
            return {
                "ok": True,
                "change_id": change_id,
                "processed": len(results),
                "succeeded": len(results),
                "failed": 0,
                "results": results,
            }

        if verb == "GET" and route == "/azom-ops/v1/seo/redirects":
            snap = {"provider": self.seo_redirects_provider, "redirects": [dict(r) for r in self.seo_redirects_store]}
            return {
                "ok": True,
                "provider": self.seo_redirects_provider,
                "redirects": snap["redirects"],
                "total": len(snap["redirects"]),
                "before_sha256": _canonical_seo_sha256(snap),
                "robots_txt": self.robots_txt,
                "robots_txt_physical": False,
            }

        if verb == "POST" and route == "/azom-ops/v1/seo/redirects":
            body = payload or {}
            change_id = str(body.get("change_id") or "").strip()
            if not change_id:
                raise _bridge_error(400, "Invalid change_id", error_code="invalid_change_id")
            rules_in = body.get("redirects")
            if not isinstance(rules_in, list):
                raise _bridge_error(400, "Missing redirects array", error_code="missing_redirects")
            validated: list[dict[str, Any]] = []
            for entry in rules_in:
                if not isinstance(entry, dict):
                    raise _bridge_error(400, "Invalid redirect entry", error_code="invalid_redirect_entry")
                op = str(entry.get("op") or "upsert").strip().lower()
                if op not in {"upsert", "delete"}:
                    raise _bridge_error(400, "Unsupported redirect op", error_code="invalid_redirect_op")
                src = str(entry.get("source") or "").strip()
                if not src.startswith("/"):
                    raise _bridge_error(400, "Invalid redirect source path", error_code="invalid_redirect_source")
                code = int(entry.get("status_code") or 301)
                if code not in {301, 302, 307, 308, 410, 451}:
                    raise _bridge_error(400, "Unsupported redirect status code", error_code="invalid_redirect_status")
                tgt = "" if code in {410, 451} else str(entry.get("target") or "").strip()
                if op != "delete" and code not in {410, 451}:
                    if not tgt or (tgt.startswith("/") and tgt.rstrip("/") == src.rstrip("/")):
                        raise _bridge_error(400, "Invalid or self-looping redirect target", error_code="invalid_redirect_target")
                validated.append(
                    {
                        "op": op,
                        "source": src,
                        "target": tgt,
                        "status_code": code,
                        "enabled": bool(entry.get("enabled", True)),
                    }
                )
            before = {"provider": self.seo_redirects_provider, "redirects": [dict(r) for r in self.seo_redirects_store]}
            before_sha = _canonical_seo_sha256(before)
            expected_sha = str(body.get("expected_before_sha256") or "").strip()
            if expected_sha and expected_sha != before_sha:
                raise _bridge_error(
                    409,
                    "Stale redirects digest mismatch",
                    {"ok": False, "error_code": "stale_digest", "error": "Stale redirects digest mismatch", "before_sha256": before_sha, "retryable": False},
                )
            mode = str(body.get("mode") or "merge").strip().lower()
            by_source: dict[str, dict[str, Any]] = (
                {} if mode == "replace" else {r["source"]: dict(r) for r in self.seo_redirects_store}
            )
            for item in validated:
                if item["op"] == "delete":
                    by_source.pop(item["source"], None)
                else:
                    by_source[item["source"]] = {
                        "source": item["source"],
                        "target": item["target"],
                        "status_code": item["status_code"],
                        "enabled": item["enabled"],
                    }
            self.seo_redirects_store = list(by_source.values())
            self.cache_flushes += 1
            after = {"provider": self.seo_redirects_provider, "redirects": [dict(r) for r in self.seo_redirects_store]}
            after_sha = _canonical_seo_sha256(after)
            return {
                "ok": True,
                "change_id": change_id,
                "provider": self.seo_redirects_provider,
                "mode": mode,
                "before": before,
                "after": after,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "robots_txt": self.robots_txt,
            }

        if verb == "GET" and route == "/azom-ops/v1/seo/diagnostics":
            home = self.base_url.rstrip("/")
            return {
                "ok": True,
                "seo_plugin": self.seo_plugin,
                "seo_plugin_version": self.seo_plugin_version,
                "blog_public": bool(self.blog_public),
                "permalink_structure": self.permalink_structure,
                "woo_permalinks": {
                    "product_base": "/produkt",
                    "category_base": "produktkategori",
                    "tag_base": "produkttagg",
                    "attribute_base": "",
                    "use_verbose_page_rules": False,
                },
                "schema_emitters": {
                    "active_emitters": ["woocommerce_core", self.seo_plugin],
                    "duplicate_risk": True,
                    "woocommerce_structured_data": True,
                    "yoast_schema": self.seo_plugin == "yoast",
                    "rankmath_schema": self.seo_plugin == "rankmath",
                    "aioseo_schema": self.seo_plugin == "aioseo",
                    "seopress_schema": self.seo_plugin == "seopress",
                },
                "sitemap_settings": {
                    "wp_core_enabled": True,
                    "plugin_enabled": True,
                    "home_url": home,
                },
                "canonical_settings": {
                    "home_url": home,
                    "site_url": home,
                    "home_scheme": "https",
                    "site_scheme": "https",
                    "redirect_canonical_hook": True,
                },
                "canonical_mismatches": {
                    "checked_count": len(self.seo_entities_store),
                    "mismatch_count": 0,
                    "items": [],
                },
                "robots_txt_physical": False,
                "issues": [],
            }

        if verb == "GET" and route == "/azom-ops/v1/woo/config":
            return self._mock_woo_config_payload()

        if verb == "GET" and route == "/azom-ops/v1/woo/diagnostics":
            q = params or {}
            log_lines = max(0, min(300, int(q.get("log_lines") if q.get("log_lines") is not None else 80)))
            home = self.base_url.rstrip("/")
            return {
                "ok": True,
                "woocommerce_active": True,
                "fatal_error_log": {
                    "found": False,
                    "file_name": "",
                    "bytes_total": 0,
                    "modified_gmt": "",
                    "tail_lines": self.debug_log_lines[-log_lines:] if log_lines > 0 else [],
                },
                "essential_pages": {
                    "shop": {"page_id": 6, "exists": True, "status": "publish", "url": f"{home}/shop/", "has_expected_content": True, "ok": True},
                    "cart": {"page_id": 7, "exists": True, "status": "publish", "url": f"{home}/cart/", "has_expected_content": True, "ok": True},
                    "checkout": {"page_id": 8, "exists": True, "status": "publish", "url": f"{home}/checkout/", "has_expected_content": True, "ok": True},
                    "myaccount": {"page_id": 9, "exists": True, "status": "publish", "url": f"{home}/my-account/", "has_expected_content": True, "ok": True},
                },
                "ssl_and_currency": {
                    "is_ssl": True,
                    "home_is_https": True,
                    "site_is_https": True,
                    "force_ssl_checkout": True,
                    "currency": str(self.options_store.get("woocommerce_currency", "NOK")),
                    "currency_configured": True,
                    "ok": True,
                },
            }

        if verb == "GET" and route == "/azom-ops/v1/diagnostics/performance":
            return self._mock_performance_payload()

        if verb == "GET" and route == "/azom-ops/v1/diagnostics/log-summary":
            q = params or {}
            log_lines = max(0, min(500, int(q.get("log_lines") if q.get("log_lines") is not None else 150)))
            scanned = self.debug_log_lines[-log_lines:] if log_lines > 0 else []
            return {
                "ok": True,
                "sources": [{"file_name": "debug.log", "bytes_total": 128, "lines_scanned": len(scanned)}],
                "total_entries": len(scanned),
                "by_severity": {
                    "fatal": 0,
                    "parse": 0,
                    "error": 0,
                    "warning": 0,
                    "notice": len(scanned),
                    "deprecated": 0,
                    "other": 0,
                },
                "by_component": [
                    {
                        "component": "plugin:wordpress-seo",
                        "total": len(scanned),
                        "severities": {"notice": len(scanned)},
                        "sample": scanned[-1][:220] if scanned else "",
                    }
                ]
                if scanned
                else [],
            }

        if verb == "GET" and route == "/azom-ops/v1/cron/status":
            return {
                "ok": True,
                "disable_wp_cron": False,
                "alternate_wp_cron": False,
                "cron_lock_timeout": 60,
                "total_events": 2,
                "overdue_count": 0,
                "events": [
                    {
                        "hook": "action_scheduler_run_queue",
                        "next_run_gmt": "2026-12-02T16:10:00Z",
                        "recurrence": "every_minute",
                        "overdue_seconds": 0,
                        "callbacks": [{"priority": 10, "callback": "ActionScheduler_QueueRunner::run"}],
                    },
                    {
                        "hook": "wp_scheduled_delete",
                        "next_run_gmt": "2026-12-03T00:00:00Z",
                        "recurrence": "daily",
                        "overdue_seconds": 0,
                        "callbacks": [{"priority": 10, "callback": "wp_scheduled_delete"}],
                    },
                ],
            }

        if verb == "GET" and route == "/azom-ops/v1/security/audit":
            q = params or {}
            include_cs = str(q.get("include_checksums") or "").strip().lower() in {"1", "true", "yes"}
            return self._mock_security_audit_payload(include_checksums=include_cs)

        if verb == "GET" and route == "/azom-ops/v1/shop-intel/bundle":
            inv = self.call("GET", "/azom-ops/v1/plugins/inventory", params={"include_updates": "0"})
            plist = list(inv.get("plugins") or [])
            return {
                "ok": True,
                "generated_gmt": "2026-12-02T16:00:00Z",
                "health": self._mock_health_payload(),
                "woo_config": self._mock_woo_config_payload(),
                "theme_architecture": self._mock_theme_architecture_payload(),
                "plugins": {
                    "ok": True,
                    "total": len(plist),
                    "active": sum(1 for p in plist if p.get("active")),
                    "mu_plugins_count": len(self.mu_plugins),
                    "dropins_count": len(self.dropins),
                    "plugins": plist,
                    "mu_plugins": [dict(m) for m in self.mu_plugins],
                    "dropins": [dict(d) for d in self.dropins],
                    "constants": dict(self.constants),
                },
                "security_audit": self._mock_security_audit_payload(include_checksums=False),
                "performance": self._mock_performance_payload(),
                "seo_overview": self.call("GET", "/azom-ops/v1/seo/overview"),
            }

        if verb == "POST" and route == "/azom-ops/v1/jobs":
            body = payload or {}
            kind = str(body.get("kind") or "").strip().lower()
            if kind not in {"plugin_update", "security_audit", "seo_batch_meta", "seo_batch_media"}:
                raise _bridge_error(400, f"Unsupported job kind: {kind}", error_code="invalid_job_kind")
            job_params = body.get("params") if "params" in body else body.get("payload", {})
            if not isinstance(job_params, dict):
                raise _bridge_error(400, "Job params must be an object/array", error_code="invalid_job_params")
            if kind == "plugin_update" and (
                not str(job_params.get("change_id") or "").strip()
                or not str(job_params.get("plugin_file") or job_params.get("plugin") or "").strip()
            ):
                raise _bridge_error(400, "plugin_update requires change_id and plugin_file.", error_code="invalid_job_params")
            if kind in {"seo_batch_meta", "seo_batch_media"}:
                items = job_params.get("items")
                if not str(job_params.get("change_id") or "").strip() or not isinstance(items, list) or not items:
                    raise _bridge_error(400, f"{kind} requires change_id and non-empty items array.", error_code="invalid_job_params")
                if len(items) > 50:
                    raise _bridge_error(400, f"{kind} supports at most 50 items.", error_code="batch_limit_exceeded")
            sync_fallback = bool(body.get("sync_fallback", False))
            self._job_counter += 1
            now = int(time.time())
            job_id = f"job-mock{self._job_counter:04d}"
            job: dict[str, Any] = {
                "job_id": job_id,
                "kind": kind,
                "status": "queued",
                "params": dict(job_params),
                "created_at": now,
                "updated_at": now,
                "started_at": None,
                "finished_at": None,
                "created_gmt": "2026-12-02T16:00:00Z",
                "finished_gmt": None,
                "http_status": None,
                "result": None,
                "error": None,
            }
            self.jobs_store[job_id] = job
            if sync_fallback:
                final_job = self._execute_mock_job(job)
                return {
                    "ok": final_job["status"] == "completed",
                    "sync_fallback": True,
                    "job": {k: v for k, v in final_job.items() if k != "params"},
                }
            return {
                "ok": True,
                "sync_fallback": False,
                "cron_scheduled": True,
                "disable_wp_cron": False,
                "job": {k: v for k, v in job.items() if k != "params"},
            }

        if verb == "GET" and route == "/azom-ops/v1/jobs":
            q = params or {}
            st_filter = str(q.get("status") or "").strip().lower()
            kind_filter = str(q.get("kind") or "").strip().lower()
            out_jobs = [
                {k: v for k, v in j.items() if k != "params"}
                for j in sorted(self.jobs_store.values(), key=lambda x: int(x.get("created_at") or 0), reverse=True)
                if (not st_filter or str(j.get("status") or "").lower() == st_filter)
                and (not kind_filter or str(j.get("kind") or "").lower() == kind_filter)
            ]
            return {"ok": True, "jobs": out_jobs, "total": len(out_jobs)}

        if verb == "GET" and route.startswith("/azom-ops/v1/jobs/"):
            job_id = route[len("/azom-ops/v1/jobs/") :].strip("/")
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", job_id):
                raise _bridge_error(400, "Invalid job_id", error_code="invalid_job_id")
            job = self.jobs_store.get(job_id)
            if job is None:
                raise _bridge_error(404, "Job not found or expired", error_code="job_not_found")
            return {"ok": True, "job": {k: v for k, v in job.items() if k != "params"}}

        if verb == "GET" and route == "/azom-ops/v1/staging/safety":
            return self._mock_staging_safety_payload()

        if verb == "GET" and route == "/azom-ops/v1/files/manifest":
            q = params or {}
            comp_kind = str(q.get("kind") or "").strip().lower()
            slug = str(q.get("slug") or "").strip()
            if comp_kind not in {"theme", "plugin", "mu_plugin"}:
                raise _bridge_error(400, "Invalid component kind", error_code="invalid_kind")
            if comp_kind != "mu_plugin" and (not slug or ".." in slug or slug.lower() in {"woocommerce", _BRIDGE_SLUG}):
                raise _bridge_error(400, "Blocked or invalid slug", error_code="blocked_slug")
            prefix = (
                f"{comp_kind}/{slug}/"
                if (slug and slug not in {"_root", "mu-plugins"})
                else f"{comp_kind}/"
            )
            manifest_files: dict[str, str] = {}
            for full_key, raw_bytes in sorted(self.files.items()):
                if full_key.startswith(prefix):
                    rel = full_key[len(prefix) :]
                    if rel and len(manifest_files) < 500:
                        manifest_files[rel] = hashlib.sha256(raw_bytes).hexdigest()
            return {
                "ok": True,
                "kind": comp_kind,
                "slug": slug,
                "root_exists": True,
                "count": len(manifest_files),
                "truncated": False,
                "files": manifest_files,
            }

        if verb == "POST" and route == "/azom-ops/v1/pages/upsert":
            body = payload or {}
            title = str(body.get("title") or "").strip()[:200]
            content = str(body.get("content") or "")
            raw_slug = str(body.get("slug") or "").strip().lower()
            slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug).strip("-")[:80]
            has_page_css = "page_css" in body and body.get("page_css") is not None
            has_page_template = "page_template" in body and body.get("page_template") is not None
            status = str(body.get("status") or "draft").strip().lower()
            if status not in {"draft", "publish", "private"}:
                raise _bridge_error(400, f"Invalid page status: {status}", error_code="invalid_status")
            mode = str(body.get("mode") or "upsert").strip().lower()
            if mode not in {"upsert", "create_only", "update_only"}:
                raise _bridge_error(400, f"Invalid page mode: {mode}", error_code="invalid_mode")
            preserve_existing_status = bool(body.get("preserve_existing_status", False))
            if "allow_status_downgrade" in body and body.get("allow_status_downgrade") is not None:
                allow_status_downgrade = bool(body.get("allow_status_downgrade"))
            else:
                allow_status_downgrade = bool(self.is_staging)
            if not title or not content.strip():
                raise _bridge_error(400, "Page title and content are required.", error_code="invalid_page_payload")
            allow_prod_publish = bool(body.get("allow_prod_publish", False))
            if status == "publish" and (not self.is_staging) and (not allow_prod_publish):
                raise _bridge_error(
                    403,
                    "Publishing pages directly on production requires allow_prod_publish=true.",
                    error_code="prod_publish_requires_explicit_flag",
                )
            req_page_id = body.get("page_id")
            existing: dict[str, Any] | None = None
            if req_page_id is not None and int(req_page_id) > 0:
                existing = self.pages_store.get(int(req_page_id))
                if existing is None:
                    raise _bridge_error(404, "Page not found for page_id.", error_code="page_not_found")
            if existing is None and slug:
                for row in self.pages_store.values():
                    if row.get("slug") == slug:
                        existing = row
                        break
            if has_page_css:
                raw_css = body.get("page_css")
                if not isinstance(raw_css, str):
                    raise _bridge_error(400, "page_css must be a string.", error_code="invalid_page_css")
                if len(raw_css.encode("utf-8")) > 65536:
                    raise _bridge_error(413, "page_css exceeds 64 KiB limit.", error_code="payload_too_large")
                stripped_css = re.sub(r"/\*.*?\*/", "", raw_css, flags=re.DOTALL)
                decoded_css = re.sub(
                    r"\\([0-9a-fA-F]{1,6})\s?",
                    lambda m: chr(int(m.group(1), 16)) if 1 <= int(m.group(1), 16) <= 0x10FFFF else "",
                    stripped_css,
                )
                decoded_css = re.sub(r"\\([^0-9a-fA-F\r\n])", r"\1", decoded_css)
                css_bad_re = re.compile(
                    r"@import\b|javascript\s*:|expression\s*\(|url\s*\(\s*['\"]?\s*data\s*:|<\s*/\s*style\b|<\s*/?\s*script\b|<\?(?:php|=)?",
                    re.IGNORECASE,
                )
                if "\x00" in raw_css or css_bad_re.search(raw_css) or css_bad_re.search(decoded_css):
                    raise _bridge_error(400, "Unsafe CSS construct refused in page_css.", error_code="invalid_page_css")
            if existing is not None:
                before_snapshot: dict[str, Any] | None = {
                    "page_id": int(existing["page_id"]),
                    "slug": str(existing.get("slug") or ""),
                    "title": str(existing.get("title") or ""),
                    "content": str(existing.get("content") or ""),
                    "status": str(existing.get("status") or "draft"),
                    "page_css": str(existing.get("page_css") or ""),
                    "page_template": str(existing.get("page_template") or ""),
                }
                before_str = (
                    f"{before_snapshot['title']}\n{before_snapshot['content']}\n"
                    f"{before_snapshot['status']}\n{before_snapshot['page_css']}\n"
                    f"{before_snapshot['page_template']}"
                )
                before_sha = hashlib.sha256(before_str.encode("utf-8")).hexdigest()
            else:
                before_snapshot = None
                before_sha = hashlib.sha256(b"").hexdigest()
            expected_before = str(body.get("expected_before_sha256") or "").strip()
            if expected_before and expected_before != before_sha:
                raise _bridge_error(
                    409,
                    "Page drift detected before upsert.",
                    error_code="page_drift_detected",
                )
            if has_page_css:
                new_css = str(body.get("page_css") or "").strip()
            elif existing is not None:
                new_css = str(existing.get("page_css") or "")
            else:
                new_css = ""
            if has_page_template:
                raw_tpl = str(body.get("page_template") or "").strip()
                new_tpl = "" if raw_tpl == "default" else raw_tpl
            elif existing is not None:
                new_tpl = str(existing.get("page_template") or "")
            else:
                new_tpl = ""
            after_str = f"{title}\n{content}\n{status}\n{new_css}\n{new_tpl}"
            after_sha = hashlib.sha256(after_str.encode("utf-8")).hexdigest()
            dry_run = bool(body.get("dry_run", False))
            created = existing is None
            action = "create" if created else "update"
            if mode == "create_only" and existing is not None:
                raise _bridge_error(
                    409,
                    "A page with this slug already exists; create_only refuses overwriting existing pages.",
                    error_code="page_slug_exists",
                )
            if mode == "update_only" and existing is None:
                raise _bridge_error(
                    404,
                    "Target page not found for update_only mode.",
                    error_code="page_not_found",
                )
            if existing is not None:
                existing_status = str(existing.get("status") or "draft").strip().lower()
                if preserve_existing_status and existing_status:
                    status = existing_status
                    after_str = f"{title}\n{content}\n{status}\n{new_css}\n{new_tpl}"
                    after_sha = hashlib.sha256(after_str.encode("utf-8")).hexdigest()
                elif existing_status == "publish" and status != "publish" and not allow_status_downgrade:
                    raise _bridge_error(
                        409,
                        "Refusing to downgrade an existing published page to non-publish status without explicit allow_status_downgrade=true.",
                        error_code="page_status_downgrade_refused",
                    )
            if status == "publish" and (not self.is_staging) and (not allow_prod_publish):
                raise _bridge_error(
                    403,
                    "Publishing pages directly on production requires allow_prod_publish=true.",
                    error_code="prod_publish_requires_explicit_flag",
                )
            change_id_val = str(body.get("change_id") or "")
            pid = int(existing["page_id"]) if existing is not None else self._next_page_id
            if not slug and created:
                slug = re.sub(r"[^a-z0-9-]+", "-", title.lower()).strip("-")[:80]
            final_slug = slug or (existing["slug"] if existing is not None else f"page-{pid}")
            page_url = f"{self.base_url}/{final_slug}/"
            preview_url = f"{self.base_url}/?page_id={pid}&preview=true"
            edit_url = f"{self.base_url}/wp-admin/post.php?post={pid}&action=edit"
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "change_id": change_id_val,
                    "action": action,
                    "created": created,
                    "before": before_snapshot,
                    "page_id": pid,
                    "slug": final_slug,
                    "status": status,
                    "before_sha256": before_sha,
                    "would_write": True,
                }
            if created:
                self._next_page_id += 1
            self.pages_store[pid] = {
                "page_id": pid,
                "slug": final_slug,
                "title": title,
                "content": content,
                "status": status,
                "page_css": new_css,
                "page_template": new_tpl,
                "url": page_url,
                "edit_url": edit_url,
            }
            canary_results, canary_ok, _http_st = self._probe_canary_paths(["/"])
            return {
                "ok": True,
                "dry_run": False,
                "change_id": change_id_val,
                "action": action,
                "created": created,
                "before": before_snapshot,
                "page_id": pid,
                "slug": final_slug,
                "title": title,
                "status": status,
                "page_css": new_css,
                "page_template": new_tpl,
                "url": page_url,
                "preview_url": preview_url,
                "edit_url": edit_url,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
            }

        if verb == "GET" and route == "/azom-ops/v1/pages/read":
            q = params or {}
            req_pid = q.get("page_id")
            raw_slug = str(q.get("slug") or "").strip().lower().strip("/")
            found_row: dict[str, Any] | None = None
            if req_pid is not None and str(req_pid).strip() not in {"", "0"}:
                found_row = self.pages_store.get(int(req_pid))
            elif raw_slug:
                for row in self.pages_store.values():
                    if str(row.get("slug") or "").strip().lower().strip("/") == raw_slug:
                        found_row = row
                        break
            else:
                raise _bridge_error(400, "page_id or slug is required.", error_code="invalid_page_query")
            if found_row is None:
                raise _bridge_error(404, "Target page not found.", error_code="page_not_found")
            r_pid = int(found_row["page_id"])
            r_slug = str(found_row.get("slug") or f"page-{r_pid}")
            r_title = str(found_row.get("title") or "")
            r_content = str(found_row.get("content") or "")
            r_status = str(found_row.get("status") or "draft")
            r_css = str(found_row.get("page_css") or "")
            r_tpl = str(found_row.get("page_template") or "")
            canon = f"{r_title}\n{r_content}\n{r_status}\n{r_css}\n{r_tpl}"
            return {
                "ok": True,
                "page_id": r_pid,
                "slug": r_slug,
                "title": r_title,
                "content": r_content,
                "status": r_status,
                "page_css": r_css,
                "page_template": r_tpl,
                "url": str(found_row.get("url") or f"{self.base_url}/{r_slug}/"),
                "sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
            }

        if verb == "POST" and route == "/azom-ops/v1/products/conditional-update":
            from ecom_ops.wp_ops.commercial_validation import (
                CommercialValidationError,
                canonical_product_fields_sha256,
                parse_commercial_price,
                parse_stock_quantity,
            )

            body = payload or {}
            try:
                product_id = int(body.get("product_id") or 0)
            except (TypeError, ValueError):
                product_id = 0
            if product_id <= 0:
                raise _bridge_error(400, "Valid product_id is required.", error_code="invalid_product_id")
            operation_id = str(body.get("operation_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", operation_id):
                raise _bridge_error(400, "Invalid operation_id.", error_code="invalid_operation_id")
            expected_before = str(body.get("expected_before_fields_sha256") or "").strip().lower()
            if not re.fullmatch(r"[a-f0-9]{64}", expected_before):
                raise _bridge_error(400, "expected_before_fields_sha256 must be 64 hex chars.", error_code="invalid_expected_hash")
            raw_fields = body.get("fields")
            if not isinstance(raw_fields, dict) or not raw_fields:
                raise _bridge_error(400, "Non-empty fields map is required.", error_code="invalid_fields")

            allowed_prod_fields = {"name", "slug", "description", "short_description", "regular_price", "sale_price", "stock_quantity", "stock_status", "status"}
            clean_fields: dict[str, Any] = {}
            for fk, fv in raw_fields.items():
                key = str(fk)
                if key not in allowed_prod_fields:
                    raise _bridge_error(400, f"Disallowed product field: {key}", error_code="disallowed_field")
                try:
                    if key == "stock_quantity":
                        clean_fields[key] = parse_stock_quantity(fv)
                    elif key in {"regular_price", "sale_price"}:
                        _, clean_fields[key] = parse_commercial_price(
                            fv, field_name=key, allow_empty=(key == "sale_price"), allow_zero=True
                        )
                    else:
                        clean_fields[key] = str(fv)
                except CommercialValidationError as exc:
                    raise _bridge_error(400, exc.message, error_code=exc.error_class.lower()) from exc

            if str(clean_fields.get("sale_price") or "").strip() and not bool(body.get("allow_sale_price_write", False)):
                raise _bridge_error(403, "Non-empty sale_price requires allow_sale_price_write=true.", error_code="sale_price_write_requires_flag")

            req_digest = hashlib.sha256(
                json.dumps(
                    {"product_id": product_id, "expected": expected_before, "fields": clean_fields},
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            prev_op = self._applied_product_ops.get(operation_id)
            if prev_op is not None:
                if prev_op["req_digest"] == req_digest:
                    return {**dict(prev_op["response"]), "idempotent_replay": True}
                raise _bridge_error(409, "operation_id already used with a different payload.", error_code="operation_id_conflict")

            existing_prod = self.products_store.get(product_id)
            if existing_prod is None:
                raise _bridge_error(404, f"Product #{product_id} not found.", error_code="product_not_found")
            before_snap = dict(existing_prod)
            exp_sku = str(body.get("expected_sku") or "").strip().lower()
            exp_slug = str(body.get("expected_slug") or "").strip().strip("/").lower()
            exp_name = " ".join(str(body.get("expected_name") or "").split()).strip().lower()
            act_sku = str(before_snap.get("sku") or "").strip().lower()
            act_slug = str(before_snap.get("slug") or "").strip().strip("/").lower()
            act_name = " ".join(str(before_snap.get("name") or "").split()).strip().lower()
            if exp_sku and act_sku != exp_sku:
                raise _bridge_error(409, "expected_sku mismatch.", error_code="product_identity_mismatch")
            if exp_slug and act_slug != exp_slug and str(clean_fields.get("slug") or "").strip("/").lower() != act_slug:
                raise _bridge_error(409, "expected_slug mismatch.", error_code="product_identity_mismatch")
            if exp_name and act_name != exp_name:
                raise _bridge_error(409, "expected_name mismatch.", error_code="product_identity_mismatch")

            field_keys = sorted(clean_fields.keys())
            actual_before_sha = canonical_product_fields_sha256(before_snap, field_keys)
            if actual_before_sha != expected_before:
                raise _bridge_error(
                    409,
                    "Product fields changed concurrently before conditional write.",
                    error_code="product_concurrent_conflict",
                    details={"actual_before_fields_sha256": actual_before_sha},
                )

            updated_prod = {**before_snap, **clean_fields}
            if "slug" in clean_fields and "permalink" not in clean_fields:
                old_perm = str(before_snap.get("permalink") or "").strip()
                new_slug = str(clean_fields["slug"]).strip().strip("/")
                if old_perm and new_slug:
                    parsed_p = urlsplit(old_perm)
                    p_parts = [p for p in parsed_p.path.split("/") if p]
                    if p_parts:
                        p_parts[-1] = new_slug
                        updated_prod["permalink"] = f"{parsed_p.scheme}://{parsed_p.netloc}/" + "/".join(p_parts) + "/"
                elif new_slug:
                    updated_prod["permalink"] = f"{self.base_url}/produkt/{new_slug}/"
            self.products_store[product_id] = updated_prod
            after_sha = canonical_product_fields_sha256(updated_prod, field_keys)
            preserve_keys = list(body.get("preserve_fields") or [])
            preserved_out = {str(k): updated_prod.get(str(k)) for k in preserve_keys if str(k) in updated_prod}
            resp_obj = {
                "ok": True,
                "operation_id": operation_id,
                "product_id": product_id,
                "before_fields_sha256": actual_before_sha,
                "after_fields_sha256": after_sha,
                "before": before_snap,
                "product": dict(updated_prod),
                "preserved_fields": preserved_out,
                "idempotent_replay": False,
            }
            self._applied_product_ops[operation_id] = {"req_digest": req_digest, "response": resp_obj}
            return resp_obj

        if verb == "POST" and route == "/azom-ops/v1/staging/order-confirmation-test":
            safety = self._mock_staging_safety_payload()
            if not safety.get("safe_for_staging_deploy"):
                reasons = list(safety.get("blocking_reasons") or ["not_staging_environment"])
                err_code = "not_staging_environment" if "not_staging_environment" in reasons else "staging_unsafe"
                raise _bridge_error(
                    403,
                    "Synthetic WooCommerce order-confirmation tests are strictly refused outside a safe staging mirror.",
                    error_code=err_code,
                    details={"blocking_reasons": reasons},
                )
            if not self.staging_order_test_enabled:
                raise _bridge_error(
                    503,
                    "Synthetic staging order fixture capability is disabled on this mirror.",
                    error_code="unavailable_fixture",
                )
            body = payload or {}
            mandatory = (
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
            req_scenarios = [str(s) for s in (body.get("scenarios") or mandatory)]
            requested_work_sha256 = str(body.get("work_sha256") or "").strip().lower()
            if requested_work_sha256 and (
                len(requested_work_sha256) != 64
                or not all(c in "0123456789abcdef" for c in requested_work_sha256)
            ):
                requested_work_sha256 = ""
            run_id = "stgoc-" + hashlib.sha256(str(len(self.calls)).encode("utf-8")).hexdigest()[:12]
            has_block_tpl = any(k.endswith("templates/order-confirmation.html") for k in self.files)
            has_classic_tpl = any(k.endswith("woocommerce/checkout/thankyou.php") for k in self.files)
            active_tpl = (
                "woocommerce/checkout/thankyou.php"
                if has_classic_tpl
                else ("templates/order-confirmation.html" if has_block_tpl else "default_woocommerce")
            )
            tpl_kind = "classic" if active_tpl.endswith(".php") else ("block" if active_tpl.endswith(".html") else "builtin_fallback")

            # Compute component-relative disk hashes mimicking active theme resolution in PHP.
            installed_files: dict[str, str] = {}
            theme_slugs: list[str] = []
            for full_key in sorted(self.files):
                norm_k = str(full_key).strip().lstrip("/").replace("\\", "/")
                if norm_k.startswith("theme/"):
                    parts = norm_k.split("/", 2)
                    if len(parts) == 3 and parts[1] not in theme_slugs:
                        theme_slugs.append(parts[1])
                elif norm_k.startswith("themes/"):
                    parts = norm_k.split("/", 2)
                    if len(parts) == 3 and parts[1] not in theme_slugs:
                        theme_slugs.append(parts[1])
            chosen_theme = next((s for s in theme_slugs if s != "twentytwentyfive"), theme_slugs[0] if theme_slugs else "")
            for full_key, raw_bytes in sorted(self.files.items()):
                norm_k = str(full_key).strip().lstrip("/").replace("\\", "/")
                fsha = hashlib.sha256(raw_bytes).hexdigest()
                if chosen_theme and norm_k.startswith((f"theme/{chosen_theme}/", f"themes/{chosen_theme}/")):
                    rel_k = norm_k.split("/", 2)[2]
                    installed_files[rel_k] = fsha
                elif not chosen_theme or not norm_k.startswith(("theme/", "themes/", "mu_plugin/")):
                    installed_files[norm_k] = fsha
            installed_template_sha256 = installed_files.get(active_tpl, "")
            installed_tree_sha256 = (
                hashlib.sha256(
                    "\n".join(f"{k}:{v}" for k, v in sorted(installed_files.items())).encode("utf-8")
                ).hexdigest()
                if installed_files
                else ""
            )
            raw_expected = body.get("expected_files")
            manifest_mismatches: list[str] = []
            installed_manifest_matched = True
            if isinstance(raw_expected, Mapping) and raw_expected:
                for ek, ev in raw_expected.items():
                    norm_ek = str(ek or "").strip().lstrip("/").replace("\\", "/")
                    norm_ev = str(ev or "").strip().lower()
                    if not norm_ek or len(norm_ev) != 64:
                        continue
                    got = installed_files.get(norm_ek)
                    if got != norm_ev:
                        manifest_mismatches.append(norm_ek)
                installed_manifest_matched = not manifest_mismatches
            scenarios_out: dict[str, dict[str, Any]] = {}
            failed_sc: list[str] = []
            deleted_ids: list[int] = []
            for idx, sc in enumerate(req_scenarios, start=910001):
                if sc not in mandatory:
                    failed_sc.append(sc)
                    scenarios_out[sc] = {"ok": False, "observed": True, "reason": "unknown_scenario"}
                    continue
                deleted_ids.append(idx)
                fault = str((self.staging_order_test_faults or {}).get(sc) or "").strip()
                if fault:
                    failed_sc.append(sc)
                    scenarios_out[sc] = {
                        "ok": False,
                        "observed": True,
                        "reason": fault,
                        "rendered_bytes": 0 if fault == "empty_rendered_output" else 128,
                        "php_errors": ["RuntimeException: injected test fault"] if fault == "php_runtime_error" else [],
                        "leaks_protected_order": fault == "invalid_order_key_leaked_order",
                        "template_used": active_tpl,
                        "template_kind": tpl_kind,
                    }
                    continue
                entry: dict[str, Any] = {
                    "ok": True,
                    "observed": True,
                    "rendered_bytes": 384,
                    "php_errors": [],
                    "template_used": active_tpl,
                    "template_kind": tpl_kind,
                }
                if sc == "failed_payment":
                    entry["retry_payment_available"] = True
                elif sc == "guest_order":
                    entry["guest_mode"] = True
                elif sc == "logged_in_customer":
                    entry["customer_bound"] = True
                elif sc == "invalid_order_key":
                    entry["key_verified"] = False
                    entry["leaks_protected_order"] = False
                elif sc == "missing_order":
                    entry["user_safe_message"] = True
                elif sc == "reload_idempotency":
                    entry["duplicate_business_event"] = False
                elif sc == "mobile_layout":
                    entry["viewport"] = "390x844"
                    entry["layout_usable"] = True
                scenarios_out[sc] = entry
            all_ok = (not failed_sc) and installed_manifest_matched
            resp_out: dict[str, Any] = {
                "ok": all_ok,
                "run_id": run_id,
                "observed_verification": True,
                "environment": "staging",
                "verdict": "passed" if all_ok else "failed",
                "staging_verified": all_ok,
                "work_sha256": requested_work_sha256,
                "requested_work_sha256": requested_work_sha256,
                "installed_template_sha256": installed_template_sha256,
                "installed_tree_sha256": installed_tree_sha256,
                "installed_files": installed_files,
                "installed_manifest_matched": installed_manifest_matched,
                "manifest_mismatches": manifest_mismatches,
                "mail_blocked": True,
                "payments_blocked": True,
                "blocked_mail_attempts": 0,
                "blocked_webhook_attempts": 0,
                "active_template": active_tpl,
                "template_kind": tpl_kind,
                "template_resolution": {
                    "relative_path": active_tpl,
                    "template_kind": tpl_kind,
                    "source_theme": "child" if active_tpl != "default_woocommerce" else "builtin",
                },
                "scenarios": scenarios_out,
                "failed_scenarios": failed_sc,
                "cleanup_verified": True,
                "orphans_remaining": 0,
                "synthetic_ids_deleted": deleted_ids,
            }
            if not installed_manifest_matched:
                resp_out["reason"] = "installed_manifest_mismatch"
            return resp_out

        if verb == "GET" and route == "/azom-ops/v1/i18n/elementor/list":
            q = params or {}
            raw_types = q.get("post_types")
            if isinstance(raw_types, list):
                post_types = [str(t).strip().lower() for t in raw_types if str(t).strip()]
            elif isinstance(raw_types, str) and raw_types.strip():
                post_types = [t.strip().lower() for t in raw_types.split(",") if t.strip()]
            else:
                post_types = sorted(_I18N_ALLOWED_ELEMENTOR_POST_TYPES)
            for pt in post_types:
                if pt not in _I18N_ALLOWED_ELEMENTOR_POST_TYPES:
                    raise _bridge_error(400, "Unsupported post_type for Elementor discovery.", error_code="invalid_post_type")
            limit = max(1, min(200, int(q.get("limit") or 50)))
            page = max(1, int(q.get("page") or 1))
            matched: list[dict[str, Any]] = []
            for pid, tree in sorted(self.elementor_store.items()):
                if not tree:
                    continue
                pmeta = self.elementor_posts_meta.get(
                    pid,
                    {"post_id": pid, "post_type": "page", "title": f"Post {pid}", "slug": f"post-{pid}", "status": "publish"},
                )
                if str(pmeta.get("post_type") or "page") not in post_types:
                    continue
                node_count = self._count_mock_elementor_nodes(tree)
                matched.append(
                    {
                        "post_id": pid,
                        "post_type": str(pmeta.get("post_type") or "page"),
                        "title": str(pmeta.get("title") or ""),
                        "slug": str(pmeta.get("slug") or ""),
                        "status": str(pmeta.get("status") or "publish"),
                        "node_count": node_count,
                        "entry_count": len(self._extract_mock_elementor_entries(tree)),
                    }
                )
            total = len(matched)
            offset = (page - 1) * limit
            sliced = matched[offset : offset + limit]
            return {
                "ok": True,
                "posts": sliced,
                "total": total,
                "page": page,
                "limit": limit,
                "truncated": (offset + len(sliced)) < total,
            }

        if verb == "GET" and route == "/azom-ops/v1/i18n/elementor":
            q = params or {}
            post_id = int(q.get("post_id") or 0)
            if post_id <= 0:
                raise _bridge_error(400, "post_id must be a positive integer.", error_code="invalid_post_id")
            if post_id not in self.elementor_store and ("page", post_id) not in self.seo_entities_store and post_id not in self.pages_store:
                raise _bridge_error(404, "Requested post_id does not exist.", error_code="post_not_found")
            tree = self.elementor_store.get(post_id)
            has_el = tree is not None and len(tree) > 0
            entries = self._extract_mock_elementor_entries(tree) if has_el and tree is not None else []
            canon_raw = json.dumps(tree, separators=(",", ":"), ensure_ascii=False) if has_el else ""
            pmeta = self.elementor_posts_meta.get(post_id) or {}
            return {
                "ok": True,
                "post_id": post_id,
                "post_type": str(pmeta.get("post_type") or "page"),
                "has_elementor": has_el,
                "before_sha256": hashlib.sha256(canon_raw.encode("utf-8")).hexdigest(),
                "count": len(entries),
                "entries": entries,
            }

        if verb == "POST" and route == "/azom-ops/v1/i18n/elementor/apply":
            body = payload or {}
            cid = str(body.get("change_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,48}", cid):
                raise _bridge_error(400, "Invalid change_id.", error_code="invalid_change_id")
            post_id = int(body.get("post_id") or 0)
            if post_id <= 0:
                raise _bridge_error(400, "post_id must be a positive integer.", error_code="invalid_post_id")
            if post_id not in self.elementor_store:
                raise _bridge_error(404, "Post has no valid _elementor_data.", error_code="elementor_data_missing")
            patches = body.get("patches")
            if not isinstance(patches, list) or not patches:
                raise _bridge_error(400, "patches must be a non-empty array.", error_code="invalid_patches")
            if len(patches) > 200:
                raise _bridge_error(400, "Maximum 200 Elementor patches per request.", error_code="too_many_patches")
            cur_tree = self.elementor_store[post_id]
            canon_before = json.dumps(cur_tree, separators=(",", ":"), ensure_ascii=False)
            before_sha = hashlib.sha256(canon_before.encode("utf-8")).hexdigest()
            expected_sha = str(body.get("expected_before_sha256") or "").strip().lower()
            if expected_sha and expected_sha != before_sha:
                raise _bridge_error(
                    409,
                    "Elementor data changed before apply; expected_before_sha256 mismatch.",
                    {"ok": False, "error_code": "stale_digest", "before_sha256": before_sha},
                    error_code="stale_digest",
                )
            new_tree = copy.deepcopy(cur_tree)
            total_bytes = 0
            for patch in patches:
                if not isinstance(patch, dict):
                    raise _bridge_error(400, "Each patch must be an object.", error_code="invalid_patch")
                node_id = str(patch.get("node_id") or "").strip()
                field = str(patch.get("field") or "").strip()
                path = str(patch.get("path") or "").strip()
                rep_id = str(patch.get("repeater_id") or "").strip()
                val = patch.get("value")
                if not node_id or not field or not isinstance(val, str) or "\x00" in val:
                    raise _bridge_error(400, "Patch requires node_id, field, and string value.", error_code="invalid_patch")
                if field != "link.url" and field not in _I18N_ELEMENTOR_HTML_KEYS and field not in _I18N_ELEMENTOR_TEXT_KEYS:
                    raise _bridge_error(403, "Elementor field is not allowlisted.", error_code="forbidden_elementor_field")
                if field == "link.url" and not _is_safe_i18n_url(val):
                    raise _bridge_error(400, "Elementor link.url must be relative, https, #anchor, mailto:, or tel:.", error_code="invalid_url")
                total_bytes += len(val.encode("utf-8"))
                if total_bytes > 524288:
                    raise _bridge_error(413, "Elementor patch payload exceeds 512 KiB limit.", error_code="payload_too_large")
                if not self._apply_mock_elementor_patch(new_tree, node_id, field, val, path=path, repeater_id=rep_id):
                    raise _bridge_error(404, "Target Elementor node/field was not found.", error_code="patch_target_not_found")
            after_json = json.dumps(new_tree, separators=(",", ":"), ensure_ascii=False)
            after_sha = hashlib.sha256(after_json.encode("utf-8")).hexdigest()
            dry_run = bool(body.get("dry_run", False))
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "change_id": cid,
                    "post_id": post_id,
                    "patches_applied": len(patches),
                    "before_sha256": before_sha,
                    "after_sha256": after_sha,
                    "would_write": True,
                }
            if cid in self.snapshot_data:
                raise _bridge_error(409, "Snapshot already exists for change_id.", error_code="duplicate_change_id")
            self.snapshot_data[cid] = {
                "kind": "elementor",
                "post_id": post_id,
                "before_tree": copy.deepcopy(cur_tree),
                "before_sha256": before_sha,
            }
            self.snapshots.append(f"snap-{cid}.json")
            self.elementor_store[post_id] = new_tree
            self.cache_flushes += 1
            canary_results, canary_ok, _st = self._probe_canary_paths(["/"])
            return {
                "ok": True,
                "dry_run": False,
                "change_id": cid,
                "post_id": post_id,
                "patches_applied": len(patches),
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
            }

        if verb == "GET" and route == "/azom-ops/v1/i18n/site-strings":
            q = params or {}
            scope = str(q.get("scope") or "all").strip().lower() or "all"
            if scope not in _I18N_ALLOWED_SITE_SCOPES:
                raise _bridge_error(400, "Unsupported site-strings scope.", error_code="invalid_scope")
            items = self._collect_mock_site_strings(scope)
            return {
                "ok": True,
                "scope": scope,
                "before_sha256": _canonical_seo_sha256({"items": items}),
                "count": len(items),
                "total": len(items),
                "truncated": False,
                "items": items,
            }

        if verb == "POST" and route == "/azom-ops/v1/i18n/site-strings/apply":
            body = payload or {}
            cid = str(body.get("change_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,48}", cid):
                raise _bridge_error(400, "Invalid change_id.", error_code="invalid_change_id")
            scope = str(body.get("scope") or "all").strip().lower() or "all"
            if scope not in _I18N_ALLOWED_SITE_SCOPES:
                raise _bridge_error(400, "Unsupported site-strings scope.", error_code="invalid_scope")
            updates = body.get("updates")
            if not isinstance(updates, list) or not updates:
                raise _bridge_error(400, "updates must be a non-empty array.", error_code="invalid_updates")
            if len(updates) > 200:
                raise _bridge_error(400, "Maximum 200 site-string updates per request.", error_code="too_many_updates")
            before_items = self._collect_mock_site_strings(scope)
            before_sha = _canonical_seo_sha256({"items": before_items})
            expected_sha = str(body.get("expected_before_sha256") or "").strip().lower()
            if expected_sha and expected_sha != before_sha:
                raise _bridge_error(
                    409,
                    "Site strings changed before apply; expected_before_sha256 mismatch.",
                    {"ok": False, "error_code": "stale_digest", "before_sha256": before_sha},
                    error_code="stale_digest",
                )
            new_store = copy.deepcopy(self.site_strings_store)
            for upd in updates:
                if not isinstance(upd, dict):
                    raise _bridge_error(400, "Each update must be an object.", error_code="invalid_update")
                u_scope = str(upd.get("scope") or ("" if scope == "all" else scope)).strip().lower()
                if u_scope not in {"menus", "widgets", "theme_mods", "fse_templates", "woo_emails", "seo_globals", "woo_store_strings"}:
                    raise _bridge_error(400, "Update specifies unsupported scope.", error_code="invalid_scope")
                if scope != "all" and u_scope != scope:
                    raise _bridge_error(400, "Update scope does not match request scope.", error_code="scope_mismatch")
                val = upd.get("value")
                if not isinstance(val, str) or "\x00" in val:
                    raise _bridge_error(400, "Update value must be a valid string.", error_code="invalid_value")
                if u_scope == "theme_mods":
                    key = str(upd.get("key") or "").strip()
                    if _is_forbidden_theme_mod_key(key):
                        raise _bridge_error(403, "Theme mod key is forbidden or secret-bearing.", error_code="forbidden_theme_mod")
                    _set_nested_dict_key(new_store["theme_mods"], key, val)
                elif u_scope == "seo_globals":
                    opt = str(upd.get("option") or "").strip()
                    key = str(upd.get("key") or "").strip()
                    if opt in _I18N_ALLOWED_AIOSEO_OPTIONS:
                        if not _is_allowed_aioseo_key(key):
                            raise _bridge_error(403, "AIOSEO global key is forbidden or secret-bearing.", error_code="forbidden_seo_global_key")
                        root = new_store.setdefault("seo_globals", {}).setdefault(opt, {})
                        if isinstance(root, str):
                            root = json.loads(root)
                            new_store["seo_globals"][opt] = root
                        _set_nested_dict_key(root, key, val)
                    else:
                        if opt not in _I18N_ALLOWED_SEO_GLOBAL_OPTIONS:
                            raise _bridge_error(403, "SEO global option is not allowlisted.", error_code="forbidden_seo_global_option")
                        if (
                            not key
                            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", key)
                            or _I18N_DENIED_SECRET_KEY_RE.search(key)
                            or _I18N_DENIED_SEO_GLOBAL_KEY_RE.search(key)
                        ):
                            raise _bridge_error(403, "SEO global key is forbidden or secret-bearing.", error_code="forbidden_seo_global_key")
                        new_store.setdefault("seo_globals", {}).setdefault(opt, {})[key] = val
                elif u_scope == "woo_store_strings":
                    opt = str(upd.get("option") or "").strip()
                    field = str(upd.get("field") or "value").strip()
                    if opt == "_wapf_fieldgroup":
                        pid_val = int(upd.get("post_id") or 0)
                        if pid_val <= 0 or not _I18N_WAPF_FIELD_RE.fullmatch(field):
                            raise _bridge_error(403, "WAPF update requires positive post_id and allowlisted field path.", error_code="forbidden_woo_store_option")
                        grp = new_store.setdefault("woo_store_strings", {}).setdefault("_wapf_fieldgroup", {}).setdefault(pid_val, {})
                        _set_nested_dict_key(grp, field, val)
                    elif opt in _I18N_ALLOWED_WC_FIELDS_OPTIONS:
                        if not _I18N_WC_FIELDS_KEY_RE.fullmatch(field):
                            raise _bridge_error(403, "Checkout field update key is not allowlisted.", error_code="forbidden_woo_store_option")
                        cf = new_store.setdefault("woo_store_strings", {}).setdefault(opt, {})
                        _set_nested_dict_key(cf, field, val)
                    elif opt == "fkcart_settings":
                        if field not in _I18N_ALLOWED_FKCART_KEYS:
                            raise _bridge_error(403, "FunnelKit Cart field key is not allowlisted.", error_code="forbidden_woo_store_option")
                        new_store.setdefault("woo_store_strings", {}).setdefault("fkcart_settings", {})[field] = val
                    else:
                        if opt not in _I18N_ALLOWED_WOO_STORE_OPTIONS:
                            raise _bridge_error(403, "WooCommerce store string option is not allowlisted.", error_code="forbidden_woo_store_option")
                        new_store.setdefault("woo_store_strings", {})[opt] = val
                elif u_scope == "woo_emails":
                    opt = str(upd.get("option") or "").strip()
                    field = str(upd.get("field") or "").strip()
                    if opt != "kt_woomail" and opt not in _I18N_ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS and not _I18N_WOO_EMAIL_OPT_RE.fullmatch(opt):
                        raise _bridge_error(403, "WooCommerce email option is not allowlisted.", error_code="forbidden_woo_email_option")
                    if opt == "kt_woomail":
                        if not _I18N_KT_WOOMAIL_KEY_RE.fullmatch(field) or _I18N_DENIED_SECRET_KEY_RE.search(field):
                            raise _bridge_error(403, "Kadence Woo email field is not allowlisted.", error_code="forbidden_woo_email_field")
                        new_store["woo_emails"].setdefault("kt_woomail", {})[field] = val
                    elif opt in _I18N_ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS:
                        new_store["woo_emails"][opt] = val
                    else:
                        if field not in _I18N_ALLOWED_WOO_EMAIL_KEYS:
                            raise _bridge_error(403, "WooCommerce email field is not allowlisted.", error_code="forbidden_woo_email_field")
                        new_store["woo_emails"].setdefault(opt, {})[field] = val
                elif u_scope == "widgets":
                    opt = str(upd.get("option") or "").strip()
                    inst_id = int(upd.get("instance_id") if upd.get("instance_id") is not None else -1)
                    field = str(upd.get("field") or "").strip()
                    if opt not in _I18N_ALLOWED_WIDGET_OPTIONS:
                        raise _bridge_error(403, "Widget option is not allowlisted.", error_code="forbidden_widget_option")
                    if inst_id < 0 or field not in {"title", "text", "content"}:
                        raise _bridge_error(400, "Widget update requires valid instance_id and allowlisted field.", error_code="invalid_widget_update")
                    if opt == "widget_block" and field != "title":
                        val = _validate_mock_block_html(val)
                    new_store["widgets"].setdefault(opt, {}).setdefault(inst_id, {})[field] = val
                elif u_scope in {"menus", "fse_templates"}:
                    pid = int(upd.get("id") or 0)
                    field = str(upd.get("field") or "").strip()
                    allowed_f = {"title", "attr_title", "url", "content"} if u_scope == "menus" else {"title", "content"}
                    if field not in allowed_f:
                        raise _bridge_error(400, "Field is not allowlisted for this scope.", error_code="invalid_field")
                    if field == "url" and not _is_safe_i18n_url(val):
                        raise _bridge_error(400, "Menu URL must be relative, https, #anchor, mailto:, or tel:.", error_code="invalid_url")
                    if field == "content":
                        val = _validate_mock_block_html(val)
                    matched = False
                    for row in new_store[u_scope]:
                        if int(row.get("id") or 0) == pid:
                            row[field] = val
                            matched = True
                            break
                    if not matched:
                        raise _bridge_error(404, "Target post not found.", error_code="post_not_found")
            dry_run = bool(body.get("dry_run", False))
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "change_id": cid,
                    "scope": scope,
                    "updates_count": len(updates),
                    "before_sha256": before_sha,
                    "would_write": True,
                }
            if cid in self.snapshot_data:
                raise _bridge_error(409, "Snapshot already exists for change_id.", error_code="duplicate_change_id")
            self.snapshot_data[cid] = {
                "kind": "site_strings",
                "scope": scope,
                "before_store": copy.deepcopy(self.site_strings_store),
                "before_sha256": before_sha,
            }
            self.snapshots.append(f"snap-{cid}.json")
            self.site_strings_store = new_store
            self.cache_flushes += 1
            after_items = self._collect_mock_site_strings(scope)
            after_sha = _canonical_seo_sha256({"items": after_items})
            canary_results, canary_ok, _st = self._probe_canary_paths(["/"])
            return {
                "ok": True,
                "dry_run": False,
                "change_id": cid,
                "scope": scope,
                "updates_count": len(updates),
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
            }

        if verb == "GET" and route == "/azom-ops/v1/i18n/packs":
            files_out: list[dict[str, Any]] = []
            for (sc, dom, loc), cdata in sorted(self.i18n_catalogs.items()):
                po_bytes = str(cdata.get("po") or "").encode("utf-8")
                fpath = f"theme/{dom}/languages/{loc}.po" if sc == "theme" else f"{sc}/{dom}-{loc}.po"
                files_out.append(
                    {
                        "path": fpath,
                        "bytes": len(po_bytes),
                        "sha256": hashlib.sha256(po_bytes).hexdigest(),
                    }
                )
            return {
                "ok": True,
                "active_locale": self.i18n_active_locale,
                "active_theme_slug": getattr(self, "active_theme_slug", "twentytwentyfive"),
                "active_theme_text_domain": getattr(self, "active_theme_text_domain", "twentytwentyfive"),
                "allowed_locales": sorted(_I18N_ALLOWED_LOCALES),
                "lang_dir_exists": True,
                "files_count": len(files_out),
                "files": files_out,
                "available_updates": [
                    {"type": "core", "slug": "default", "language": "da_DK", "version": "6.7.1"},
                    {"type": "plugin", "slug": "woocommerce", "language": "da_DK", "version": "9.4.2"},
                ],
            }

        if verb == "POST" and route == "/azom-ops/v1/i18n/packs/install":
            body = payload or {}
            locale = str(body.get("locale") or "").strip()
            if locale not in _I18N_ALLOWED_LOCALES:
                raise _bridge_error(400, "Locale not allowlisted.", error_code="invalid_locale")
            pack_type = str(body.get("type") or "core").strip().lower()
            if pack_type not in _I18N_ALLOWED_PACK_TYPES:
                raise _bridge_error(400, "Pack type must be core, plugin, or theme.", error_code="invalid_pack_type")
            slug = str(body.get("slug") or "").strip()
            if slug and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,60}", slug):
                raise _bridge_error(400, "Invalid component slug.", error_code="invalid_slug")
            if pack_type != "core" and not slug:
                raise _bridge_error(400, "Plugin and theme language packs require a component slug.", error_code="invalid_slug")
            switch_locale = bool(body.get("switch_locale", False))
            dry_run = bool(body.get("dry_run", False))
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "locale": locale,
                    "type": pack_type,
                    "slug": slug,
                    "switch_locale": switch_locale,
                    "would_install": True,
                }
            if pack_type != "core" and slug.startswith("missing-"):
                raise _bridge_error(
                    404,
                    "No downloadable translation pack ZIP URL found for requested type/slug/locale.",
                    error_code="pack_unavailable",
                )
            prev_locale = self.i18n_active_locale
            self.i18n_packs_installed.append({"locale": locale, "type": pack_type, "slug": slug})
            if switch_locale:
                self.i18n_active_locale = locale
            self.cache_flushes += 1
            return {
                "ok": True,
                "dry_run": False,
                "locale": locale,
                "type": pack_type,
                "slug": slug,
                "installed": True,
                "upgrader_used": True,
                "package_resolved": pack_type != "core",
                "switch_locale": switch_locale,
                "previous_wplang": prev_locale,
                "active_locale": self.i18n_active_locale,
            }

        if verb == "GET" and route == "/azom-ops/v1/i18n/catalog":
            q = params or {}
            scope = str(q.get("scope") or "loco_plugin").strip().lower()
            domain = str(q.get("domain") or "").strip()
            locale = str(q.get("locale") or "da_DK").strip()
            fmt = str(q.get("format") or "po").strip().lower()
            if scope not in _I18N_ALLOWED_CATALOG_SCOPES:
                raise _bridge_error(400, "Unsupported catalog scope.", error_code="invalid_scope")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", domain):
                raise _bridge_error(400, "Invalid text domain.", error_code="invalid_domain")
            if fmt not in {"po", "pot"}:
                raise _bridge_error(400, "Format must be po or pot.", error_code="invalid_format")
            if fmt == "po" and not re.fullmatch(r"[a-z]{2,3}_[A-Z]{2}", locale):
                raise _bridge_error(400, "Invalid locale format.", error_code="invalid_locale")
            key = (scope, domain, "" if fmt == "pot" else locale)
            cat = self.i18n_catalogs.get(key)
            raw_po = str(cat.get("po") or "") if cat else ""
            entries = list(cat.get("entries") or []) if cat else []
            td_m = re.search(r'"X-Domain:\s*([a-z0-9][a-z0-9_-]{0,63})', raw_po, re.I)
            filename = f"{domain}.pot" if fmt == "pot" else (f"{locale}.po" if scope == "theme" else f"{domain}-{locale}.po")
            return {
                "ok": True,
                "scope": scope,
                "domain": domain,
                "text_domain": td_m.group(1) if td_m else "",
                "locale": "" if fmt == "pot" else locale,
                "format": fmt,
                "filename": filename,
                "exists": cat is not None,
                "bytes": len(raw_po.encode("utf-8")),
                "before_sha256": hashlib.sha256(raw_po.encode("utf-8")).hexdigest(),
                "entry_count": len(entries),
                "entries": entries,
                "raw_po": raw_po,
            }

        if verb == "POST" and route == "/azom-ops/v1/i18n/catalog/apply":
            body = payload or {}
            cid = str(body.get("change_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,48}", cid):
                raise _bridge_error(400, "Invalid change_id.", error_code="invalid_change_id")
            scope = str(body.get("scope") or "loco_plugin").strip().lower()
            domain = str(body.get("domain") or "").strip()
            locale = str(body.get("locale") or "").strip()
            if scope not in _I18N_ALLOWED_CATALOG_SCOPES:
                raise _bridge_error(400, "Unsupported catalog scope.", error_code="invalid_scope")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", domain):
                raise _bridge_error(400, "Invalid text domain.", error_code="invalid_domain")
            if locale not in _I18N_ALLOWED_LOCALES:
                raise _bridge_error(400, "Locale not allowlisted.", error_code="invalid_locale")
            po_content = body.get("po_content")
            entries_in = body.get("entries")
            entries_norm: list[dict[str, Any]] = []
            if isinstance(po_content, str):
                if "\x00" in po_content:
                    raise _bridge_error(400, "Null byte refused in po_content.", error_code="invalid_po")
                if len(po_content.encode("utf-8")) > 524288:
                    raise _bridge_error(413, "PO catalog exceeds 512 KiB limit.", error_code="payload_too_large")
                for m in re.finditer(r'msgid\s+"([^"]+)"\s*\nmsgstr\s+"([^"]*)"', po_content):
                    entries_norm.append({"context": "", "msgid": m.group(1), "msgstr": m.group(2)})
            elif isinstance(entries_in, list):
                lines = [
                    'msgid ""',
                    'msgstr ""',
                    f'"Language: {locale}\\n"',
                    '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"',
                    "",
                ]
                for row in entries_in:
                    if not isinstance(row, dict) or not isinstance(row.get("msgid"), str):
                        raise _bridge_error(400, "Each entry requires string msgid.", error_code="invalid_entries")
                    ctx = str(row.get("context") or "")
                    mid = row["msgid"]
                    mid_plural = str(row.get("msgid_plural") or "")
                    mstr = str(row.get("msgstr") or "")
                    norm_row: dict[str, Any] = {"context": ctx, "msgid": mid, "msgstr": mstr}
                    if ctx:
                        lines.append(f'msgctxt "{ctx}"')
                    lines.append(f'msgid "{mid}"')
                    if mid_plural:
                        plurals = [str(p) for p in list(row.get("msgstr_plural") or [mstr, mstr])]
                        norm_row["msgid_plural"] = mid_plural
                        norm_row["msgstr_plural"] = plurals
                        if not norm_row["msgstr"] and plurals:
                            norm_row["msgstr"] = plurals[0]
                        lines.append(f'msgid_plural "{mid_plural}"')
                        for pidx, pval in enumerate(plurals):
                            lines.append(f'msgstr[{pidx}] "{pval}"')
                    else:
                        lines.append(f'msgstr "{mstr}"')
                    entries_norm.append(norm_row)
                    lines.append("")
                po_content = "\n".join(lines)
                if len(po_content.encode("utf-8")) > 524288:
                    raise _bridge_error(413, "Compiled PO catalog exceeds 512 KiB limit.", error_code="payload_too_large")
            else:
                raise _bridge_error(400, "Provide po_content or entries.", error_code="missing_catalog")

            jed_json = body.get("jed_json")
            jed_hash = ""
            if jed_json is not None:
                if isinstance(jed_json, str):
                    try:
                        parsed_jed = json.loads(jed_json)
                    except json.JSONDecodeError as exc:
                        raise _bridge_error(422, "jed_json must be valid JSON.", error_code="invalid_jed_json") from exc
                    if not isinstance(parsed_jed, dict):
                        raise _bridge_error(422, "jed_json must be a JSON object.", error_code="invalid_jed_json")
                    jed_raw = jed_json
                elif isinstance(jed_json, dict):
                    jed_raw = json.dumps(jed_json, ensure_ascii=False)
                else:
                    raise _bridge_error(400, "jed_json must be string or dict.", error_code="invalid_jed_json")
                if len(jed_raw.encode("utf-8")) > 524288:
                    raise _bridge_error(413, "jed_json exceeds 512 KiB limit.", error_code="payload_too_large")
                jed_hash = str(body.get("jed_hash") or "").strip().lower()
                if not re.fullmatch(r"[a-f0-9]{32}", jed_hash):
                    raise _bridge_error(400, "jed_hash must be a 32-char lowercase hex hash.", error_code="invalid_jed_hash")
            else:
                jed_raw = None

            cat_key = (scope, domain, locale)
            prev_cat = self.i18n_catalogs.get(cat_key)
            prev_po = str(prev_cat.get("po") or "") if prev_cat else ""
            before_sha = hashlib.sha256(prev_po.encode("utf-8")).hexdigest()
            expected_sha = str(body.get("expected_before_sha256") or "").strip().lower()
            if expected_sha and expected_sha != before_sha:
                raise _bridge_error(
                    409,
                    "PO catalog changed before apply; expected_before_sha256 mismatch.",
                    {"ok": False, "error_code": "stale_digest", "before_sha256": before_sha},
                    error_code="stale_digest",
                )
            after_sha = hashlib.sha256(po_content.encode("utf-8")).hexdigest()
            dry_run = bool(body.get("dry_run", False))
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "change_id": cid,
                    "scope": scope,
                    "domain": domain,
                    "locale": locale,
                    "entry_count": len(entries_norm),
                    "before_sha256": before_sha,
                    "after_sha256": after_sha,
                    "would_write": True,
                }
            if cid in self.snapshot_data:
                raise _bridge_error(409, "Snapshot already exists for change_id.", error_code="duplicate_change_id")
            self.snapshot_data[cid] = {
                "kind": "i18n_catalog",
                "catalog_key": list(cat_key),
                "before_catalog": copy.deepcopy(prev_cat) if prev_cat is not None else None,
                "before_sha256": before_sha,
            }
            self.snapshots.append(f"snap-{cid}.json")
            files_written = [f"{domain}-{locale}.po", f"{domain}-{locale}.mo", f"{domain}-{locale}.l10n.php"]
            jed_map = dict(prev_cat.get("jed") or {}) if prev_cat else {}
            if jed_raw is not None:
                files_written.append(f"{domain}-{locale}-{jed_hash}.json")
                jed_map[jed_hash] = jed_raw
            self.i18n_catalogs[cat_key] = {
                "po": po_content,
                "entries": entries_norm,
                "files": files_written,
                "jed": jed_map,
            }
            self.cache_flushes += 1
            return {
                "ok": True,
                "dry_run": False,
                "change_id": cid,
                "scope": scope,
                "domain": domain,
                "locale": locale,
                "entry_count": len(entries_norm),
                "files_written": files_written,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }

        raise SecurityError(f"Unhandled mock bridge route: {verb} {route}")

    @staticmethod
    def _count_mock_elementor_nodes(tree: list[dict[str, Any]]) -> int:
        count = 0

        def _walk(nodes: Any) -> None:
            nonlocal count
            if not isinstance(nodes, list):
                return
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if str(node.get("id") or "").strip():
                    count += 1
                if isinstance(node.get("elements"), list):
                    _walk(node["elements"])

        _walk(tree)
        return count

    @staticmethod
    def _extract_mock_elementor_entries(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []

        def _walk(nodes: Any, prefix: str) -> None:
            if not isinstance(nodes, list):
                return
            for idx, node in enumerate(nodes):
                if not isinstance(node, dict):
                    continue
                npath = f"{prefix}.{idx}" if prefix else str(idx)
                nid = str(node.get("id") or "").strip()
                settings = node.get("settings")
                if nid and isinstance(settings, dict):
                    for k, v in settings.items():
                        if k == "link" and isinstance(v, dict) and isinstance(v.get("url"), str) and v["url"].strip():
                            uval = v["url"]
                            entries.append(
                                {
                                    "node_id": nid,
                                    "path": f"{npath}.settings.link.url",
                                    "field": "link.url",
                                    "kind": "url",
                                    "value": uval,
                                    "sha256": hashlib.sha256(uval.encode("utf-8")).hexdigest(),
                                }
                            )
                        elif isinstance(v, str) and v.strip():
                            if k in _I18N_ELEMENTOR_HTML_KEYS:
                                entries.append(
                                    {
                                        "node_id": nid,
                                        "path": f"{npath}.settings.{k}",
                                        "field": k,
                                        "kind": "html",
                                        "value": v,
                                        "sha256": hashlib.sha256(v.encode("utf-8")).hexdigest(),
                                    }
                                )
                            elif k in _I18N_ELEMENTOR_TEXT_KEYS:
                                entries.append(
                                    {
                                        "node_id": nid,
                                        "path": f"{npath}.settings.{k}",
                                        "field": k,
                                        "kind": "text",
                                        "value": v,
                                        "sha256": hashlib.sha256(v.encode("utf-8")).hexdigest(),
                                    }
                                )
                        elif isinstance(v, list):
                            for r_idx, r_item in enumerate(v):
                                if not isinstance(r_item, dict) or "_id" not in r_item:
                                    continue
                                rep_id = str(r_item["_id"])
                                for rk, rv in r_item.items():
                                    if rk == "link" and isinstance(rv, dict) and isinstance(rv.get("url"), str) and rv["url"].strip():
                                        uval = rv["url"]
                                        entries.append(
                                            {
                                                "node_id": nid,
                                                "repeater_id": rep_id,
                                                "path": f"{npath}.settings.{k}.{r_idx}.link.url",
                                                "field": "link.url",
                                                "kind": "url",
                                                "value": uval,
                                                "sha256": hashlib.sha256(uval.encode("utf-8")).hexdigest(),
                                            }
                                        )
                                        continue
                                    if not isinstance(rv, str) or not rv.strip():
                                        continue
                                    if rk in _I18N_ELEMENTOR_HTML_KEYS or rk in _I18N_ELEMENTOR_TEXT_KEYS:
                                        entries.append(
                                            {
                                                "node_id": nid,
                                                "repeater_id": rep_id,
                                                "path": f"{npath}.settings.{k}.{r_idx}.{rk}",
                                                "field": rk,
                                                "kind": "html" if rk in _I18N_ELEMENTOR_HTML_KEYS else "text",
                                                "value": rv,
                                                "sha256": hashlib.sha256(rv.encode("utf-8")).hexdigest(),
                                            }
                                        )
                if isinstance(node.get("elements"), list):
                    _walk(node["elements"], f"{npath}.elements")

        _walk(tree, "")
        return entries

    @staticmethod
    def _apply_mock_elementor_patch(
        tree: list[dict[str, Any]],
        node_id: str,
        field: str,
        value: str,
        *,
        path: str = "",
        repeater_id: str = "",
    ) -> bool:
        def _walk(nodes: Any, prefix: str) -> bool:
            if not isinstance(nodes, list):
                return False
            for idx, node in enumerate(nodes):
                if not isinstance(node, dict):
                    continue
                npath = f"{prefix}.{idx}" if prefix else str(idx)
                if str(node.get("id") or "").strip() == node_id and isinstance(node.get("settings"), dict):
                    settings = node["settings"]
                    direct = f"{npath}.settings.{field}"
                    if (
                        field == "link.url"
                        and not repeater_id
                        and (not path or path == direct)
                        and isinstance(settings.get("link"), dict)
                        and isinstance(settings["link"].get("url"), str)
                    ):
                        settings["link"]["url"] = value.strip()
                        return True
                    if not repeater_id and (not path or path == direct) and isinstance(settings.get(field), str):
                        settings[field] = value
                        return True
                    for sk, sv in settings.items():
                        if not isinstance(sv, list):
                            continue
                        for r_idx, r_item in enumerate(sv):
                            if not isinstance(r_item, dict) or "_id" not in r_item:
                                continue
                            rpath = f"{npath}.settings.{sk}.{r_idx}.{field}"
                            if (
                                field == "link.url"
                                and ((repeater_id and str(r_item["_id"]) == repeater_id) or (path and path == rpath))
                                and isinstance(r_item.get("link"), dict)
                                and isinstance(r_item["link"].get("url"), str)
                            ):
                                r_item["link"]["url"] = value.strip()
                                return True
                            if ((repeater_id and str(r_item["_id"]) == repeater_id) or (path and path == rpath)) and isinstance(r_item.get(field), str):
                                r_item[field] = value
                                return True
                if isinstance(node.get("elements"), list) and _walk(node["elements"], f"{npath}.elements"):
                    return True
            return False

        return _walk(tree, "")

    def _collect_mock_site_strings(self, scope: str) -> list[dict[str, Any]]:
        scopes = (
            ["menus", "widgets", "theme_mods", "fse_templates", "woo_emails", "seo_globals", "woo_store_strings"]
            if scope == "all"
            else [scope]
        )
        items: list[dict[str, Any]] = []
        if "menus" in scopes:
            items.extend(copy.deepcopy(self.site_strings_store["menus"]))
        if "widgets" in scopes:
            for opt, insts in sorted(self.site_strings_store["widgets"].items()):
                for iid, fields in sorted(insts.items()):
                    for fk, fv in sorted(fields.items()):
                        items.append(
                            {
                                "scope": "widgets",
                                "option": opt,
                                "instance_id": int(iid),
                                "field": fk,
                                "value": fv,
                            }
                        )
        if "theme_mods" in scopes:
            def _walk_mods(d: dict[str, Any], prefix: str, depth: int) -> None:
                if depth > 6:
                    return
                for mk, mv in sorted(d.items()):
                    fkey = f"{prefix}.{mk}" if prefix else str(mk)
                    if _is_forbidden_theme_mod_key(fkey):
                        continue
                    if isinstance(mv, str) and mv.strip():
                        items.append(
                            {"scope": "theme_mods", "stylesheet": "twentytwentyfive", "key": fkey, "value": mv}
                        )
                    elif isinstance(mv, dict) and depth < 6:
                        _walk_mods(mv, fkey, depth + 1)

            _walk_mods(self.site_strings_store.get("theme_mods") or {}, "", 0)
        if "fse_templates" in scopes:
            items.extend(copy.deepcopy(self.site_strings_store["fse_templates"]))
        if "woo_emails" in scopes:
            for opt, val in sorted(self.site_strings_store["woo_emails"].items()):
                if isinstance(val, str):
                    items.append({"scope": "woo_emails", "option": opt, "field": "value", "value": val})
                elif isinstance(val, dict):
                    for ek, ev in sorted(val.items()):
                        if not isinstance(ev, str):
                            continue
                        if opt == "kt_woomail":
                            if ev.strip() and _I18N_KT_WOOMAIL_KEY_RE.fullmatch(ek) and not _I18N_DENIED_SECRET_KEY_RE.search(ek):
                                items.append({"scope": "woo_emails", "option": opt, "field": ek, "value": ev})
                        elif ek in _I18N_ALLOWED_WOO_EMAIL_KEYS:
                            items.append({"scope": "woo_emails", "option": opt, "field": ek, "value": ev})
        if "seo_globals" in scopes:
            for opt, val in sorted((self.site_strings_store.get("seo_globals") or {}).items()):
                if opt in _I18N_ALLOWED_AIOSEO_OPTIONS:
                    data = json.loads(val) if isinstance(val, str) and val.strip() else val
                    if isinstance(data, dict):
                        def _walk_aio(node: dict[str, Any], prefix: str, depth: int, opt_name: str = opt) -> None:
                            if depth > 7:
                                return
                            for ak, av in sorted(node.items()):
                                full = f"{prefix}.{ak}" if prefix else str(ak)
                                if isinstance(av, str) and av.strip() and _is_allowed_aioseo_key(full):
                                    items.append({"scope": "seo_globals", "option": opt_name, "key": full, "value": av})
                                elif isinstance(av, dict) and depth < 7:
                                    _walk_aio(av, full, depth + 1, opt_name)

                        for branch in ("breadcrumbs", "searchAppearance"):
                            if isinstance(data.get(branch), dict):
                                _walk_aio(data[branch], branch, 1)
                    continue
                if opt not in _I18N_ALLOWED_SEO_GLOBAL_OPTIONS or not isinstance(val, dict):
                    continue
                for sk, sv in sorted(val.items()):
                    if isinstance(sv, str) and sv.strip() and not _I18N_DENIED_SECRET_KEY_RE.search(sk) and not _I18N_DENIED_SEO_GLOBAL_KEY_RE.search(sk):
                        items.append({"scope": "seo_globals", "option": opt, "key": sk, "value": sv})
        if "woo_store_strings" in scopes:
            for opt, val in sorted((self.site_strings_store.get("woo_store_strings") or {}).items()):
                if opt in _I18N_ALLOWED_WOO_STORE_OPTIONS and isinstance(val, str):
                    items.append({"scope": "woo_store_strings", "option": opt, "field": "value", "value": val})
                elif opt in _I18N_ALLOWED_WC_FIELDS_OPTIONS and isinstance(val, dict):
                    for fkey, fcfg in sorted(val.items()):
                        if isinstance(fcfg, dict):
                            for subk in ("label", "placeholder"):
                                subval = fcfg.get(subk)
                                if isinstance(subval, str) and subval.strip():
                                    items.append({"scope": "woo_store_strings", "option": opt, "field": f"{fkey}.{subk}", "value": subval})
                elif opt == "fkcart_settings" and isinstance(val, dict):
                    for fkk in sorted(_I18N_ALLOWED_FKCART_KEYS):
                        fkv = val.get(fkk)
                        if isinstance(fkv, str) and fkv.strip():
                            items.append({"scope": "woo_store_strings", "option": "fkcart_settings", "field": fkk, "value": fkv})
                elif opt == "_wapf_fieldgroup" and isinstance(val, dict):
                    for pid_k, grp in sorted(val.items()):
                        if not isinstance(grp, dict):
                            continue
                        fmap_raw = grp.get("fields")
                        rows = list(enumerate(fmap_raw)) if isinstance(fmap_raw, list) else (sorted(fmap_raw.items()) if isinstance(fmap_raw, dict) else [])
                        for fidx, fld in rows:
                            if not isinstance(fld, dict):
                                continue
                            base = f"fields.{fidx}"
                            for fk in ("label", "description", "placeholder"):
                                fv = fld.get(fk)
                                if isinstance(fv, str) and fv.strip():
                                    items.append({"scope": "woo_store_strings", "option": "_wapf_fieldgroup", "post_id": int(pid_k), "field": f"{base}.{fk}", "value": fv})
                            opts = fld.get("options")
                            if isinstance(opts, dict):
                                dval = opts.get("default")
                                if isinstance(dval, str) and dval.strip():
                                    items.append({"scope": "woo_store_strings", "option": "_wapf_fieldgroup", "post_id": int(pid_k), "field": f"{base}.options.default", "value": dval})
                                choices = opts.get("choices")
                                crows = list(enumerate(choices)) if isinstance(choices, list) else (sorted(choices.items()) if isinstance(choices, dict) else [])
                                for cidx, ch in crows:
                                    if isinstance(ch, dict) and isinstance(ch.get("label"), str) and ch["label"].strip():
                                        items.append({"scope": "woo_store_strings", "option": "_wapf_fieldgroup", "post_id": int(pid_k), "field": f"{base}.options.choices.{cidx}.label", "value": ch["label"]})
        return items


class PinnedBridgeHttpTransport:
    """DNS-pinned, HMAC-signed HTTPS transport to live ``azom-ops-bridge``."""

    is_mock: bool = False

    def __init__(self, *, base_url: str, secret: str, timeout: float = 15.0) -> None:
        parsed = urlsplit(str(base_url or "").strip())
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
            raise SecurityError("Bridge base_url must be a clean https:// origin")
        self.base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        self.secret = str(secret or "").strip()
        if len(self.secret) < _MIN_SECRET_LEN:
            raise SecurityError("Bridge secret missing or shorter than 32 characters")
        timeout_val = float(timeout)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise BridgeError("Bridge timeout must be a positive finite number", status=0, error_code="invalid_timeout")
        self.timeout = timeout_val

    def call(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        verb = method.upper()
        body_bytes = (
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if payload is not None
            else b""
        )
        headers = sign_bridge_request(
            secret=self.secret,
            method=verb,
            route=route,
            params=params,
            body=body_bytes,
        )
        headers["Accept-Encoding"] = "gzip"
        clean_etag = str(etag or "").strip()
        if clean_etag:
            headers["If-None-Match"] = clean_etag
        signed_target = canonical_signed_target(route, params)
        url = f"{self.base_url}/wp-json{signed_target}"
        read_timeout = float(self.timeout if timeout is None else timeout)
        if not math.isfinite(read_timeout) or read_timeout <= 0:
            raise BridgeError("Bridge timeout must be a positive finite number", status=0, error_code="invalid_timeout")
        try:
            status, resp_headers, raw, _final_url = pinned_https_request(
                url,
                method=verb,
                headers=headers,
                body=body_bytes if (verb in {"POST", "PUT", "PATCH"} or body_bytes) else None,
                connect_timeout=5.0,
                read_timeout=read_timeout,
                max_redirects=0,
                allowed_auth_origins=(self.base_url,),
            )
        except Exception as exc:
            from ecom_ops.wp_ops.credentials import redact_secret_text

            raise BridgeError(
                redact_secret_text(f"Bridge transport error ({type(exc).__name__})"),
                status=0,
                error_code="transport_error",
                retryable=True,
            ) from exc
        if status == 304:
            resp_etag = str((resp_headers or {}).get("etag") or clean_etag or "").strip()
            return {
                "ok": True,
                "not_modified": True,
                "http_status": 304,
                "etag": resp_etag,
            }
        try:
            decoded = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            raise BridgeError(
                "Bridge returned non-JSON response",
                status=status,
                error_code="invalid_json_response",
                retryable=(status == 429 or status >= 500),
            ) from exc
        if status >= 400:
            from ecom_ops.wp_ops.credentials import redact_secret_text

            err_dict = decoded if isinstance(decoded, dict) else {}
            err_msg = err_dict.get("error") or err_dict.get("message") or f"HTTP {status}"
            err_code = str(err_dict.get("error_code") or err_dict.get("code") or "")
            is_retryable = bool(err_dict.get("retryable", status in {429, 502, 503, 504}))
            extra = " (auto_reverted=true)" if err_dict.get("auto_reverted") is True else ""
            raise BridgeError(
                redact_secret_text(f"Bridge error ({status}){extra}: {err_msg}"),
                status=status,
                error_code=err_code,
                retryable=is_retryable,
                bridge_response=err_dict or {"ok": False, "error": str(err_msg)},
                details=err_dict,
            )
        if not isinstance(decoded, dict):
            raise BridgeError(
                "Bridge returned unexpected response shape",
                status=status,
                error_code="unexpected_response_shape",
                retryable=False,
            )
        resp_etag = str((resp_headers or {}).get("etag") or "").strip()
        if resp_etag and "etag" not in decoded:
            decoded["etag"] = resp_etag
        return decoded


class WpBridgeClient:
    """High-level client for ``azom-ops-bridge`` WordPress plugin endpoints."""

    def __init__(
        self,
        *,
        site_id: str,
        transport: BridgeTransport,
        expected_host: str = "",
        expected_environment: str = "",
    ) -> None:
        self.site_id = site_id
        self.transport = transport
        explicit_host = str(expected_host or "").strip()
        self._strict_host_pin = bool(explicit_host)
        derived_host = explicit_host
        if not derived_host:
            base_url = str(getattr(transport, "base_url", "") or "").strip()
            if base_url:
                derived_host = (urlsplit(base_url).hostname or "").strip()
        self.expected_host = derived_host.lower().rstrip(".")
        self.expected_environment = str(expected_environment or "").strip().lower()

    @property
    def is_live(self) -> bool:
        return not getattr(self.transport, "is_mock", True)

    def _verify_live_host(
        self, response: dict[str, Any], *, require_host: bool = False
    ) -> None:
        """Fail closed if a live Bridge omits (when required/pinned) or mismatches ``home_host``."""
        if not self.is_live or not self.expected_host or not isinstance(response, dict):
            return
        reported = str(response.get("home_host") or "").strip().lower().rstrip(".")
        if not reported:
            if require_host or self._strict_host_pin:
                raise BridgeHostMismatch(
                    f"Bridge response missing home_host for {self.site_id}: expected {self.expected_host!r}",
                    status=409,
                    error_code="BridgeHostMismatch",
                    bridge_response=response,
                    details={
                        "expected_host": self.expected_host,
                        "reported_home_host": "",
                        "site_id": self.site_id,
                    },
                )
            return
        if reported != self.expected_host:
            raise BridgeHostMismatch(
                f"Bridge home_host mismatch for {self.site_id}: expected {self.expected_host!r}, got {reported!r}",
                status=409,
                error_code="BridgeHostMismatch",
                bridge_response=response,
                details={
                    "expected_host": self.expected_host,
                    "reported_home_host": reported,
                    "site_id": self.site_id,
                },
            )

    def _call(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        if timeout is None and etag is None:
            return self.transport.call(method, route, params=params, payload=payload)
        kwargs: dict[str, Any] = {"params": params, "payload": payload}
        from ecom_ops.wp_ops.direct_write_policy import accepts_kwarg

        if timeout is not None and accepts_kwarg(self.transport.call, "timeout"):
            kwargs["timeout"] = timeout
        if etag is not None and accepts_kwarg(self.transport.call, "etag"):
            kwargs["etag"] = etag
        return self.transport.call(method, route, **kwargs)

    def _call_read_retry(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        etag: str | None = None,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        """Execute an idempotent read-only Bridge request with bounded retries on transient errors."""
        attempts = max(1, min(int(max_attempts), 4))
        last_exc: BridgeError | None = None
        for attempt in range(attempts):
            try:
                return self._call(
                    method,
                    route,
                    params=params,
                    payload=payload,
                    timeout=timeout,
                    etag=etag,
                )
            except BridgeError as exc:
                if not getattr(exc, "retryable", False) or attempt + 1 >= attempts:
                    raise
                last_exc = exc
                if self.is_live:
                    time.sleep(0.35 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def _annotate_environment_mismatch(
        self,
        response: dict[str, Any],
        *,
        fail_closed_on_staging_to_prod: bool = False,
    ) -> None:
        """Surface environment mismatch metadata; fail closed if staging hits live production."""
        if not self.expected_environment or not isinstance(response, dict):
            return
        wp_env = str(response.get("wp_environment_type") or "").strip().lower()
        bridge_env = str(response.get("bridge_env") or "").strip().lower()
        remote_env = wp_env or bridge_env
        if not remote_env:
            return
        mismatch = (
            (bool(wp_env) and wp_env != self.expected_environment)
            or (bool(bridge_env) and bridge_env != self.expected_environment)
        )
        if not mismatch:
            return
        response["environment_mismatch"] = True
        response["expected_environment"] = self.expected_environment
        response["remote_environment"] = remote_env
        if (
            fail_closed_on_staging_to_prod
            and self.is_live
            and self.expected_environment == "staging"
            and (wp_env == "production" or (not wp_env and bridge_env == "production"))
        ):
            raise BridgeEnvironmentMismatch(
                f"Bridge environment mismatch for staging site {self.site_id}: remote reports {remote_env!r}",
                status=409,
                error_code="BridgeEnvironmentMismatch",
                bridge_response=response,
                details={
                    "site_id": self.site_id,
                    "expected_environment": self.expected_environment,
                    "remote_environment": remote_env,
                    "wp_environment_type": wp_env,
                    "bridge_env": bridge_env,
                },
            )

    def health(self, *, require_host: bool = False) -> dict[str, Any]:
        res = self._call_read_retry("GET", "/azom-ops/v1/health")
        self._verify_live_host(res, require_host=require_host)
        self._annotate_environment_mismatch(res, fail_closed_on_staging_to_prod=False)
        return res

    def staging_safety(self) -> dict[str, Any]:
        """Return staging mirror safety checks (noindex, mail sink, gateways, webhooks, guard)."""
        res = self._call_read_retry("GET", "/azom-ops/v1/staging/safety")
        self._verify_live_host(res, require_host=True)
        self._annotate_environment_mismatch(res, fail_closed_on_staging_to_prod=True)
        return res

    def files_manifest(self, *, kind: str, slug: str) -> dict[str, Any]:
        """Return relative file SHA-256 manifest for a theme, plugin, or mu-plugin."""
        return self._call_read_retry(
            "GET",
            "/azom-ops/v1/files/manifest",
            params={"kind": str(kind), "slug": str(slug)},
            timeout=30.0,
        )

    def pages_upsert(
        self,
        *,
        slug: str,
        title: str,
        content: str,
        page_css: str | None = None,
        status: str = "draft",
        page_id: int | None = None,
        page_template: str | None = None,
        expected_before_sha256: str = "",
        mode: str = "",
        preserve_existing_status: bool = False,
        allow_status_downgrade: bool | None = None,
        allow_prod_publish: bool = False,
        dry_run: bool = False,
        change_id: str = "",
    ) -> dict[str, Any]:
        """Create or update a WordPress page via Bridge with optimistic drift checks."""
        payload: dict[str, Any] = {
            "slug": str(slug or ""),
            "title": str(title or ""),
            "content": str(content or ""),
            "status": str(status or "draft"),
        }
        if page_css is not None:
            payload["page_css"] = str(page_css)
        if page_id is not None:
            payload["page_id"] = int(page_id)
        if page_template is not None:
            payload["page_template"] = str(page_template)
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        if mode:
            payload["mode"] = str(mode).strip()
        if preserve_existing_status:
            payload["preserve_existing_status"] = True
        if allow_status_downgrade is not None:
            payload["allow_status_downgrade"] = bool(allow_status_downgrade)
        if allow_prod_publish:
            payload["allow_prod_publish"] = True
        if dry_run:
            payload["dry_run"] = True
        if change_id:
            payload["change_id"] = str(change_id)
        return self._call("POST", "/azom-ops/v1/pages/upsert", payload=payload, timeout=30.0)

    def pages_read(self, *, page_id: int | None = None, slug: str = "") -> dict[str, Any]:
        """Read back an existing WordPress page (content, title, status, CSS, template, sha256)."""
        params: dict[str, Any] = {}
        if page_id is not None and int(page_id) > 0:
            params["page_id"] = int(page_id)
        if slug:
            params["slug"] = str(slug).strip()
        return self._call_read_retry("GET", "/azom-ops/v1/pages/read", params=params)

    def conditional_update_product(
        self,
        *,
        product_id: int | str,
        fields: dict[str, Any],
        expected_before_fields_sha256: str,
        operation_id: str,
        expected_sku: str = "",
        expected_name: str = "",
        expected_slug: str = "",
        allow_sale_price_write: bool = False,
        preserve_fields: list[str] | None = None,
    ) -> dict[str, Any]:
        """Atomically update WooCommerce product fields via Bridge only when CAS hash matches."""
        payload: dict[str, Any] = {
            "product_id": int(product_id),
            "fields": dict(fields),
            "expected_before_fields_sha256": str(expected_before_fields_sha256).strip(),
            "operation_id": str(operation_id).strip(),
        }
        if expected_sku:
            payload["expected_sku"] = str(expected_sku).strip()
        if expected_name:
            payload["expected_name"] = str(expected_name).strip()
        if expected_slug:
            payload["expected_slug"] = str(expected_slug).strip()
        if allow_sale_price_write:
            payload["allow_sale_price_write"] = True
        if preserve_fields:
            payload["preserve_fields"] = [str(k) for k in preserve_fields]
        return self._call(
            "POST",
            "/azom-ops/v1/products/conditional-update",
            payload=payload,
            timeout=30.0,
        )

    def staging_order_confirmation_test(
        self,
        *,
        scenarios: list[str] | None = None,
        cleanup: bool = True,
        work_sha256: str = "",
        expected_files: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute synthetic order-confirmation scenario suite on paired staging mirror."""
        payload: dict[str, Any] = {"cleanup": bool(cleanup)}
        if scenarios is not None:
            payload["scenarios"] = [str(s) for s in scenarios]
        if work_sha256:
            payload["work_sha256"] = str(work_sha256).strip()
        if isinstance(expected_files, Mapping) and expected_files:
            payload["expected_files"] = {
                str(k).strip(): str(v).strip().lower()
                for k, v in expected_files.items()
                if str(k).strip() and str(v).strip()
            }
        return self._call(
            "POST",
            "/azom-ops/v1/staging/order-confirmation-test",
            payload=payload,
            timeout=45.0,
        )

    def capabilities(self) -> dict[str, Any]:
        return self._call("GET", "/azom-ops/v1/capabilities")

    def canary_probe(self, *, canary_paths: list[str] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if canary_paths is not None:
            payload["canary_paths"] = [str(p) for p in canary_paths]
        return self._call_read_retry("POST", "/azom-ops/v1/health/canary", payload=payload)

    def revisions(self, *, post_id: int | None = None) -> dict[str, Any]:
        params = {"post_id": int(post_id)} if post_id else None
        return self._call("GET", "/azom-ops/v1/revisions", params=params)

    def translations(self, *, post_id: int | None = None) -> dict[str, Any]:
        params = {"post_id": int(post_id)} if post_id else None
        return self._call("GET", "/azom-ops/v1/translations", params=params)

    def get_snapshot(
        self,
        *,
        kind: str,
        slug: str = "",
        path: str = "",
        item_id: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"kind": kind}
        if slug:
            params["slug"] = slug
        if path:
            params["path"] = path
        if item_id:
            params["id"] = int(item_id)
        return self._call("GET", "/azom-ops/v1/snapshot", params=params)

    def apply_files(
        self,
        *,
        change_id: str,
        kind: str,
        slug: str,
        entries: list[dict[str, Any]],
        files: dict[str, bytes],
        expected_before_hashes: dict[str, str] | None = None,
        dry_run: bool = False,
        canary_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        payload_files: list[dict[str, Any]] = []
        hashes = expected_before_hashes or {}
        for item in entries:
            rel = str(item.get("path") or "")
            op = str(item.get("op") or "updated")
            row: dict[str, Any] = {"path": rel, "op": op}
            if rel in hashes:
                row["expected_before_sha256"] = hashes[rel]
            if op != "deleted":
                raw = files.get(rel, b"")
                row["content_b64"] = base64.b64encode(raw).decode("ascii")
            payload_files.append(row)
        payload: dict[str, Any] = {
            "change_id": change_id,
            "kind": kind,
            "slug": slug,
            "files": payload_files,
        }
        if dry_run:
            payload["dry_run"] = True
        if canary_paths is not None:
            payload["canary_paths"] = [str(p) for p in canary_paths]
        return self._call("POST", "/azom-ops/v1/apply", payload=payload, timeout=30.0)

    def rollback(
        self,
        *,
        change_id: str,
        kind: str = "",
        slug: str = "",
        entries: list[dict[str, Any]] | None = None,
        files: dict[str, bytes] | None = None,
        probe_health: bool = False,
        canary_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        payload_files: list[dict[str, Any]] = []
        file_map = files or {}
        for item in entries or []:
            rel = str(item.get("path") or "")
            op = str(item.get("op") or "updated")
            row: dict[str, Any] = {"path": rel, "op": op}
            if op != "deleted":
                raw = file_map.get(rel, b"")
                row["content_b64"] = base64.b64encode(raw).decode("ascii")
            payload_files.append(row)
        payload: dict[str, Any] = {"change_id": change_id}
        if kind:
            payload["kind"] = kind
        if slug:
            payload["slug"] = slug
        if payload_files:
            payload["files"] = payload_files
        if probe_health:
            payload["probe_health"] = True
        if canary_paths is not None:
            payload["canary_paths"] = [str(p) for p in canary_paths]
        return self._call("POST", "/azom-ops/v1/rollback", payload=payload)

    def files_tree(
        self,
        *,
        kind: str,
        slug: str,
        depth: int = 3,
        max_entries: int = 250,
    ) -> dict[str, Any]:
        return self._call(
            "GET",
            "/azom-ops/v1/files/tree",
            params={
                "kind": str(kind),
                "slug": str(slug),
                "depth": max(1, min(4, int(depth))),
                "max_entries": max(1, min(500, int(max_entries))),
            },
        )

    def files_search(
        self,
        *,
        kind: str,
        slug: str,
        query: str,
        mode: str = "literal",
        max_matches: int = 50,
        context_lines: int = 1,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/azom-ops/v1/files/search",
            payload={
                "kind": str(kind),
                "slug": str(slug),
                "query": str(query),
                "mode": str(mode),
                "max_matches": max(1, min(100, int(max_matches))),
                "context_lines": max(0, min(3, int(context_lines))),
            },
            timeout=30.0,
        )

    def theme_architecture(self, *, include_theme_json: bool = True) -> dict[str, Any]:
        return self._call(
            "GET",
            "/azom-ops/v1/theme/architecture",
            params={"include_theme_json": "1" if include_theme_json else "0"},
        )

    def get_custom_styles(self, *, kind: str = "custom_css") -> dict[str, Any]:
        return self._call(
            "GET",
            "/azom-ops/v1/theme/custom-styles",
            params={"kind": str(kind or "custom_css")},
        )

    def apply_custom_styles(
        self,
        *,
        change_id: str,
        kind: str = "custom_css",
        content: str = "",
        expected_before_sha256: str = "",
        probe_health: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "kind": str(kind or "custom_css"),
            "content": str(content),
            "probe_health": bool(probe_health),
        }
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        return self._call("POST", "/azom-ops/v1/theme/custom-styles", payload=payload)

    def flush_cache(self, *, scope: str = "all", targets: list[Any] | None = None) -> dict[str, Any]:
        clean_scope = str(scope or "all").strip().lower()
        if clean_scope == "all" and targets is None:
            payload: dict[str, Any] = {}
        elif clean_scope == "urls":
            payload = {"scope": "urls", "urls": [str(u) for u in (targets or [])]}
        elif clean_scope == "post_ids":
            payload = {"scope": "post_ids", "post_ids": [int(p) for p in (targets or [])]}
        else:
            payload = {"scope": clean_scope}
            if targets is not None:
                payload["targets"] = list(targets)
        return self._call("POST", "/azom-ops/v1/cache/flush", payload=payload)

    def set_maintenance(self, *, enabled: bool, duration_seconds: int = 300) -> dict[str, Any]:
        return self._call(
            "POST",
            "/azom-ops/v1/maintenance",
            payload={"enabled": bool(enabled), "duration_seconds": int(duration_seconds)},
        )

    def vault_gc(self, *, max_snapshots: int = 50, max_backup_bytes: int = 262144000) -> dict[str, Any]:
        return self._call(
            "POST",
            "/azom-ops/v1/maintenance/gc",
            payload={
                "max_snapshot_count": int(max_snapshots),
                "max_backup_bytes": int(max_backup_bytes),
            },
        )

    def get_options(self, *, keys: list[str] | None = None) -> dict[str, Any]:
        params = {"keys": ",".join(str(k).strip() for k in keys if str(k).strip())} if keys else None
        return self._call("GET", "/azom-ops/v1/options", params=params)

    def apply_options(
        self,
        *,
        change_id: str,
        options: dict[str, Any],
        expected_before_sha256: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "options": dict(options),
            "expected_before_sha256": str(expected_before_sha256).strip(),
        }
        return self._call("POST", "/azom-ops/v1/options/apply", payload=payload)

    def plugin_inventory(self, *, include_updates: bool = True) -> dict[str, Any]:
        return self._call(
            "GET",
            "/azom-ops/v1/plugins/inventory",
            params={"include_updates": "1" if include_updates else "0"},
        )

    def update_plugin(
        self,
        *,
        change_id: str,
        plugin_file: str,
        target_version: str | None = None,
        backup_before: bool = True,
        probe_health: bool = True,
        canary_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "change_id": change_id,
            "plugin_file": plugin_file,
            "backup_before": bool(backup_before),
            "probe_health": bool(probe_health),
        }
        if target_version is not None:
            payload["target_version"] = str(target_version)
        if canary_paths is not None:
            payload["canary_paths"] = [str(p) for p in canary_paths]
        try:
            return self._call("POST", "/azom-ops/v1/plugins/update", payload=payload, timeout=45.0)
        except SecurityError as exc:
            resp = getattr(exc, "bridge_response", None)
            if isinstance(resp, dict) and "auto_reverted" in resp:
                return resp
            raise

    def rollback_plugin(
        self,
        *,
        change_id: str,
        plugin_file: str,
        backup_id: str,
        probe_health: bool = True,
        canary_paths: list[str] | None = None,
        was_active: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "change_id": change_id,
            "plugin_file": plugin_file,
            "backup_id": backup_id,
            "probe_health": bool(probe_health),
        }
        if canary_paths is not None:
            payload["canary_paths"] = [str(p) for p in canary_paths]
        if was_active is not None:
            payload["was_active"] = bool(was_active)
        try:
            return self._call("POST", "/azom-ops/v1/plugins/rollback", payload=payload, timeout=45.0)
        except SecurityError as exc:
            resp = getattr(exc, "bridge_response", None)
            if isinstance(resp, dict) and (
                "auto_reverted" in resp
                or "restored_version" in resp
                or (resp.get("ok") is False and resp.get("error_code") == "canary_probe_failed")
            ):
                return resp
            raise

    def set_plugin_autoupdates(self, *, changes: list[dict[str, Any]]) -> dict[str, Any]:
        return self._call(
            "POST",
            "/azom-ops/v1/plugins/autoupdate",
            payload={"changes": list(changes)},
        )

    def toggle_plugin(
        self,
        *,
        plugin_file: str,
        active: bool,
        probe_health: bool = True,
    ) -> dict[str, Any]:
        try:
            return self._call(
                "POST",
                "/azom-ops/v1/plugins/toggle",
                payload={
                    "plugin_file": plugin_file,
                    "active": bool(active),
                    "probe_health": bool(probe_health),
                },
            )
        except SecurityError as exc:
            resp = getattr(exc, "bridge_response", None)
            if isinstance(resp, dict) and "auto_reverted" in resp:
                return resp
            raise

    def plugin_diagnostics(
        self,
        *,
        hooks: list[str] | None = None,
        log_lines: int = 80,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"log_lines": int(log_lines)}
        if hooks:
            params["hooks"] = ",".join(str(h).strip() for h in hooks if str(h).strip())
        return self._call("GET", "/azom-ops/v1/plugins/diagnostics", params=params)

    def seo_overview(self) -> dict[str, Any]:
        """Return detected SEO plugin, indexing flags, sitemaps, and entity counts."""
        return self._call("GET", "/azom-ops/v1/seo/overview")

    def seo_entities(
        self,
        *,
        object_type: str = "all",
        limit: int = 50,
        page: int = 1,
        object_id: int | None = None,
        taxonomy: str | None = None,
    ) -> dict[str, Any]:
        """List normalized SEO metadata, links, and image counts for site entities."""
        params: dict[str, Any] = {
            "object_type": str(object_type or "all").strip().lower(),
            "limit": max(1, min(100, int(limit))),
            "page": max(1, int(page)),
        }
        if object_id is not None:
            params["object_id"] = int(object_id)
        if taxonomy:
            params["taxonomy"] = str(taxonomy).strip()
        return self._call("GET", "/azom-ops/v1/seo/entities", params=params)

    def seo_update_meta(
        self,
        *,
        change_id: str,
        object_type: str,
        object_id: int,
        fields: dict[str, Any],
        expected_before_sha256: str = "",
        taxonomy: str | None = None,
    ) -> dict[str, Any]:
        """Update allowlisted SEO meta fields with optimistic SHA-256 locking."""
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "object_type": str(object_type).strip().lower(),
            "object_id": int(object_id),
            "fields": dict(fields),
        }
        if taxonomy:
            payload["taxonomy"] = str(taxonomy).strip()
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        return self._call("POST", "/azom-ops/v1/seo/meta", payload=payload)

    def seo_batch_update_meta(self, *, change_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Batch-update allowlisted SEO meta fields across up to 50 entities."""
        return self._call(
            "POST",
            "/azom-ops/v1/seo/meta/batch",
            payload={"change_id": str(change_id), "items": [dict(i) for i in items]},
            timeout=30.0,
        )

    def seo_media_inventory(
        self,
        *,
        limit: int = 100,
        page: int = 1,
        media_id: int | None = None,
    ) -> dict[str, Any]:
        """List media attachment SEO inventory (alt_text, filename, dimensions, filesize)."""
        params: dict[str, Any] = {
            "limit": max(1, min(100, int(limit))),
            "page": max(1, int(page)),
        }
        if media_id is not None:
            params["media_id"] = int(media_id)
        return self._call("GET", "/azom-ops/v1/seo/media", params=params)

    def seo_update_media(
        self,
        *,
        change_id: str,
        media_id: int,
        fields: dict[str, Any],
        expected_before_sha256: str = "",
    ) -> dict[str, Any]:
        """Update media alt_text/title/caption/description with optimistic SHA-256 locking."""
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "media_id": int(media_id),
            "fields": dict(fields),
        }
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        return self._call("POST", "/azom-ops/v1/seo/media", payload=payload)

    def seo_batch_update_media(self, *, change_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Batch-update media SEO metadata across up to 50 attachments."""
        return self._call(
            "POST",
            "/azom-ops/v1/seo/media/batch",
            payload={"change_id": str(change_id), "items": [dict(i) for i in items]},
            timeout=30.0,
        )

    def seo_redirects(self) -> dict[str, Any]:
        """Return configured redirect rules and virtual robots.txt state."""
        return self._call("GET", "/azom-ops/v1/seo/redirects")

    def seo_apply_redirects(
        self,
        *,
        change_id: str,
        rules: list[dict[str, Any]],
        expected_before_sha256: str = "",
    ) -> dict[str, Any]:
        """Apply redirect rules with optimistic SHA-256 locking."""
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "redirects": [dict(r) for r in rules],
        }
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        return self._call("POST", "/azom-ops/v1/seo/redirects", payload=payload)

    def seo_diagnostics(self) -> dict[str, Any]:
        """Return schema emitter, sitemap, canonical mismatch, and SEO issue diagnostics."""
        return self._call("GET", "/azom-ops/v1/seo/diagnostics")

    def woo_config(self) -> dict[str, Any]:
        """Return zero-PII WooCommerce settings, zones, gateways, taxes, HPOS, and Action Scheduler counts."""
        return self._call("GET", "/azom-ops/v1/woo/config")

    def woo_diagnostics(self, *, log_lines: int = 80) -> dict[str, Any]:
        """Return WooCommerce fatal log tail, essential pages, and SSL/currency diagnostics."""
        return self._call(
            "GET",
            "/azom-ops/v1/woo/diagnostics",
            params={"log_lines": max(0, min(300, int(log_lines)))},
        )

    def performance_diagnostics(self) -> dict[str, Any]:
        """Return autoload size, transient/DB bloat counts, OPcache, and object cache metrics."""
        return self._call("GET", "/azom-ops/v1/diagnostics/performance")

    def log_summary(self, *, log_lines: int = 150) -> dict[str, Any]:
        """Return scrubbed debug and WooCommerce fatal log counts grouped by severity and component."""
        return self._call(
            "GET",
            "/azom-ops/v1/diagnostics/log-summary",
            params={"log_lines": max(0, min(500, int(log_lines)))},
        )

    def cron_status(self) -> dict[str, Any]:
        """Return WP-Cron configuration, overdue event count, and upcoming scheduled hooks."""
        return self._call("GET", "/azom-ops/v1/cron/status")

    def security_audit(self, *, include_checksums: bool = False) -> dict[str, Any]:
        """Return hardening constants, public exposure probes, auth posture, and optional core checksums."""
        return self._call(
            "GET",
            "/azom-ops/v1/security/audit",
            params={"include_checksums": "1" if include_checksums else "0"},
            timeout=30.0,
        )

    def shop_intel_bundle(self) -> dict[str, Any]:
        """Return composite zero-PII store intelligence bundle across health, Woo, theme, plugins, security, perf, SEO."""
        return self._call("GET", "/azom-ops/v1/shop-intel/bundle", timeout=30.0)

    def create_job(
        self,
        *,
        kind: str,
        params: dict[str, Any],
        sync_fallback: bool = False,
    ) -> dict[str, Any]:
        """Enqueue an async WP-Cron bridge job (or execute inline with ``sync_fallback=True``)."""
        return self._call(
            "POST",
            "/azom-ops/v1/jobs",
            payload={
                "kind": str(kind),
                "params": dict(params),
                "sync_fallback": bool(sync_fallback),
            },
        )

    def get_job(self, job_id: str) -> dict[str, Any]:
        """Fetch status and result for a previously created bridge job."""
        clean_id = str(job_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", clean_id):
            raise BridgeError("Invalid job_id", status=400, error_code="invalid_job_id")
        return self._call("GET", f"/azom-ops/v1/jobs/{clean_id}")

    def list_jobs(self) -> dict[str, Any]:
        """List recent bridge jobs."""
        return self._call("GET", "/azom-ops/v1/jobs")

    def _require_i18n_write_gate(self, *, dry_run: bool = False) -> None:
        if env_flag("AZOM_WP_DEPLOY_KILL") or env_flag("AZOM_WP_I18N_KILL"):
            raise BridgeError(
                "i18n kill switch is active (AZOM_WP_I18N_KILL / AZOM_WP_DEPLOY_KILL).",
                status=403,
                error_code="i18n_kill_switch_active",
            )
        if self.is_live and not dry_run and not env_flag("AZOM_WP_I18N_WRITE_ENABLED"):
            raise BridgeError(
                "Live i18n bridge writes require AZOM_WP_I18N_WRITE_ENABLED=1.",
                status=403,
                error_code="i18n_write_disabled",
            )

    def i18n_elementor_list(
        self,
        *,
        post_types: list[str] | tuple[str, ...] | str | None = None,
        limit: int = 50,
        page: int = 1,
    ) -> dict[str, Any]:
        """Discover posts/pages/products/elementor_library items containing _elementor_data."""
        params: dict[str, Any] = {
            "limit": max(1, min(200, int(limit))),
            "page": max(1, int(page)),
        }
        if post_types is not None:
            if isinstance(post_types, str):
                clean_types = post_types.strip()
            else:
                clean_types = ",".join(str(t).strip() for t in post_types if str(t).strip())
            if clean_types:
                params["post_types"] = clean_types
        return self._call("GET", "/azom-ops/v1/i18n/elementor/list", params=params)

    def rollback_snapshot(self, change_id: str, *, probe_health: bool = True) -> dict[str, Any]:
        """Roll back a Bridge vault snapshot (e.g. elementor, site_strings, i18n_catalog) by change_id."""
        cid = str(change_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,48}", cid):
            raise BridgeError("Invalid change_id", status=400, error_code="invalid_change_id")
        return self._call(
            "POST",
            "/azom-ops/v1/rollback",
            payload={"change_id": cid, "probe_health": bool(probe_health)},
            timeout=30.0,
        )

    def i18n_elementor_get(self, *, post_id: int) -> dict[str, Any]:
        """Extract allowlisted Elementor _elementor_data text/HTML entries for a post/page."""
        return self._call("GET", "/azom-ops/v1/i18n/elementor", params={"post_id": int(post_id)})

    def i18n_elementor_apply(
        self,
        *,
        change_id: str,
        post_id: int,
        patches: list[dict[str, Any]],
        expected_before_sha256: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Patch allowlisted Elementor text/HTML fields with vault snapshot and CSS cache clear."""
        self._require_i18n_write_gate(dry_run=dry_run)
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "post_id": int(post_id),
            "patches": [dict(p) for p in patches],
        }
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        if dry_run:
            payload["dry_run"] = True
        return self._call("POST", "/azom-ops/v1/i18n/elementor/apply", payload=payload, timeout=30.0)

    def i18n_site_strings_get(self, *, scope: str = "all") -> dict[str, Any]:
        """Extract allowlisted site strings (menus, widgets, theme_mods, fse_templates, woo_emails)."""
        return self._call(
            "GET",
            "/azom-ops/v1/i18n/site-strings",
            params={"scope": str(scope or "all").strip().lower()},
        )

    def i18n_site_strings_apply(
        self,
        *,
        change_id: str,
        scope: str,
        updates: list[dict[str, Any]],
        expected_before_sha256: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Apply allowlisted site-string updates with SHA-256 drift guard and vault snapshot."""
        self._require_i18n_write_gate(dry_run=dry_run)
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "scope": str(scope or "all").strip().lower(),
            "updates": [dict(u) for u in updates],
        }
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        if dry_run:
            payload["dry_run"] = True
        return self._call("POST", "/azom-ops/v1/i18n/site-strings/apply", payload=payload, timeout=30.0)

    def i18n_packs_list(self) -> dict[str, Any]:
        """List active locale, installed language files under WP_LANG_DIR, and available pack updates."""
        return self._call("GET", "/azom-ops/v1/i18n/packs")

    def i18n_packs_install(
        self,
        *,
        locale: str,
        pack_type: str = "core",
        slug: str = "",
        switch_locale: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Install an allowlisted WordPress language pack via pure-PHP Language_Pack_Upgrader."""
        self._require_i18n_write_gate(dry_run=dry_run)
        payload: dict[str, Any] = {
            "locale": str(locale or "").strip(),
            "type": str(pack_type or "core").strip().lower(),
            "switch_locale": bool(switch_locale),
        }
        if slug:
            payload["slug"] = str(slug).strip()
        if dry_run:
            payload["dry_run"] = True
        return self._call("POST", "/azom-ops/v1/i18n/packs/install", payload=payload, timeout=60.0)

    def i18n_catalog_get(
        self,
        *,
        scope: str,
        domain: str,
        locale: str = "da_DK",
        fmt: str = "po",
    ) -> dict[str, Any]:
        """Read and parse a .po or .pot gettext catalog (<= 512 KiB)."""
        return self._call(
            "GET",
            "/azom-ops/v1/i18n/catalog",
            params={
                "scope": str(scope).strip().lower(),
                "domain": str(domain).strip(),
                "locale": str(locale).strip(),
                "format": str(fmt or "po").strip().lower(),
            },
        )

    def i18n_catalog_apply(
        self,
        *,
        change_id: str,
        scope: str,
        domain: str,
        locale: str,
        po_content: str | None = None,
        entries: list[dict[str, Any]] | None = None,
        jed_json: dict[str, Any] | str | None = None,
        jed_hash: str = "",
        expected_before_sha256: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Write .po and compile .mo + WP 6.5+ .l10n.php (+ optional Jed .json) atomically."""
        self._require_i18n_write_gate(dry_run=dry_run)
        payload: dict[str, Any] = {
            "change_id": str(change_id),
            "scope": str(scope).strip().lower(),
            "domain": str(domain).strip(),
            "locale": str(locale).strip(),
        }
        if po_content is not None:
            payload["po_content"] = str(po_content)
        if entries is not None:
            payload["entries"] = [dict(e) for e in entries]
        if jed_json is not None:
            payload["jed_json"] = jed_json
            if jed_hash:
                payload["jed_hash"] = str(jed_hash).strip().lower()
        if expected_before_sha256:
            payload["expected_before_sha256"] = str(expected_before_sha256).strip()
        if dry_run:
            payload["dry_run"] = True
        return self._call("POST", "/azom-ops/v1/i18n/catalog/apply", payload=payload, timeout=30.0)


def bridge_client_for_site(site: Site, *, force_mock: bool | None = None) -> WpBridgeClient | None:
    """Return a ``WpBridgeClient`` for ``site`` (mock when mock mode, else only if enabled+secret valid)."""
    use_mock = is_mock_mode() if force_mock is None else bool(force_mock)
    expected_host = (urlsplit(str(site.canonical_url or "")).hostname or "").strip().lower()
    expected_env = str(getattr(site, "environment", "") or "").strip().lower()
    if use_mock:
        return WpBridgeClient(
            site_id=site.id,
            transport=InMemoryWpBridgeTransport(site_id=site.id, base_url=site.canonical_url),
            expected_host=expected_host,
            expected_environment=expected_env,
        )
    if not bridge_enabled():
        return None
    _name, secret = resolve_bridge_secret(site)
    if len(secret) < _MIN_SECRET_LEN:
        return None
    return WpBridgeClient(
        site_id=site.id,
        transport=PinnedBridgeHttpTransport(base_url=site.canonical_url, secret=secret),
        expected_host=expected_host,
        expected_environment=expected_env,
    )


__all__ = [
    "BridgeEnvironmentMismatch",
    "BridgeError",
    "BridgeHostMismatch",
    "BridgeTransport",
    "InMemoryWpBridgeTransport",
    "PinnedBridgeHttpTransport",
    "WpBridgeClient",
    "bridge_client_for_site",
    "bridge_enabled",
    "bridge_secret_env_name",
    "canonical_query",
    "canonical_signed_target",
    "i18n_write_enabled",
    "resolve_bridge_secret",
    "sign_bridge_request",
]
