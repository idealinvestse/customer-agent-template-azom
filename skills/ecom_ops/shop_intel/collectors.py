"""Read-only, zero-PII collectors for Shop Intelligence.

Delegates all HTTP/SFTP I/O to existing ``WooCommerceClient``, ``WordPressClient``,
``WpBridgeClient``, and ``wp_ops`` file transports. Never imports ``requests``,
``urllib``, ``http.client``, or ``subprocess``, and never reads customers, orders,
order notes, users, comments, or secrets.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ecom_ops.profile import load_profile
from ecom_ops.rbac import Actor, Permission
from ecom_ops.shop_intel.config import ShopIntelConfig, is_mock_mode
from ecom_ops.shop_intel.store import scrub_payload, scrub_text
from ecom_ops.wp_ops.config import ssh_files_enabled
from ecom_ops.wp_ops.file_paths import component_dir, sensitive_relative
from ecom_ops.wp_ops.models import Site

_log = logging.getLogger("ecom_ops.shop_intel.collectors")
_MAX_WEBHOOKS = 50
_MAX_THEME_FILES = 120
_MAX_BRIDGE_SNAPSHOT_FILES = 40
_SAFE_THEME_TEXT_EXTS: frozenset[str] = frozenset(
    {".php", ".css", ".scss", ".js", ".json", ".txt", ".md", ".html", ".htm"}
)


def _is_bridge_endpoint_unsupported(exc: Exception) -> bool:
    """Return True when a Bridge v2 endpoint is missing on a legacy v1.2 bridge."""
    if isinstance(exc, (NotImplementedError, AttributeError)):
        return True
    err_code = str(getattr(exc, "error_code", "") or "").lower()
    msg = str(exc).lower()
    return err_code == "rest_no_route" or "rest_no_route" in msg or "404" in msg


def extract_url_host(raw_url: str) -> str:
    """Extract lowercase hostname from a URL without importing ``urllib``."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    if "://" in text:
        text = text.split("://", 1)[1]
    host_port = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in host_port:
        host_port = host_port.rsplit("@", 1)[-1]
    host = host_port.split(":", 1)[0].strip().lower()
    return host


def _mock_supplementary_pages(base_url: str) -> list[dict[str, Any]]:
    """Deterministic policy/brand pages used only when default mock WP transport is unmodified."""
    root = base_url.rstrip("/") or "https://mock.local"
    prof = load_profile()
    if prof.customer.lower() == "azom":
        return [
            {
                "id": 9001,
                "type": "page",
                "slug": "frakt-leverans",
                "title": "Frakt & Leverans",
                "status": "publish",
                "link": f"{root}/frakt-leverans/",
                "content": (
                    "<p>Fri frakt över 999 kr i Sverige och Norge. Vi skickar din beställning med PostNord "
                    "och Bring inom 1-3 vardagar. Du får spårningslänk via e-post så snart paketet lämnar vårt lager.</p>"
                ),
            },
            {
                "id": 9002,
                "type": "page",
                "slug": "retur-angerratt",
                "title": "Retur & Ångerrätt",
                "status": "publish",
                "link": f"{root}/retur-angerratt/",
                "content": (
                    "<p>Du har alltid 30 dagars öppet köp och 14 dagars lagstadgad ångerrätt när du handlar hos Azom. "
                    "Vi lämnar 2 års nordisk garanti på alla CarPlay-adaptrar. Kontakta oss så hjälper vi dig!</p>"
                ),
            },
            {
                "id": 9003,
                "type": "page",
                "slug": "faq",
                "title": "Vanliga frågor (FAQ)",
                "status": "publish",
                "link": f"{root}/faq/",
                "content": (
                    "<p>Passar Azom CarPlay min bil? Våra adaptrar fungerar med trådlös Apple CarPlay och Android Auto "
                    "i Volvo, BMW, Audi och VW med fabriksmonterat CarPlay. Plug-and-play på 10 sekunder.</p>"
                ),
            },
        ]

    brand = prof.brand or prof.customer
    curr = prof.default_currency or "EUR"
    thr = int(prof.free_shipping_threshold) if float(prof.free_shipping_threshold).is_integer() else prof.free_shipping_threshold
    mkts_str = ", ".join(m.upper() for m in prof.markets) or "EU"
    topics_str = ", ".join(prof.domain_topics[:3]) if prof.domain_topics else brand
    is_dach = any(m in {"de", "at", "ch"} for m in prof.markets)
    if is_dach:
        return [
            {
                "id": 9001,
                "type": "page",
                "slug": "versand-lieferung",
                "title": "Versand & Lieferung",
                "status": "publish",
                "link": f"{root}/versand-lieferung/",
                "content": (
                    f"<p>Kostenloser Versand ab {thr} {curr} nach {mkts_str}. "
                    "Wir liefern mit DHL innerhalb von 1-3 Werktagen inklusive Sendungsverfolgung.</p>"
                ),
            },
            {
                "id": 9002,
                "type": "page",
                "slug": "rueckgabe-widerruf",
                "title": "Rückgabe & Widerruf",
                "status": "publish",
                "link": f"{root}/rueckgabe-widerruf/",
                "content": (
                    f"<p>Bei {brand} haben Sie 30 Tage Rückgaberecht und 14 Tage gesetzliches Widerrufsrecht. "
                    "Wir gewähren 2 Jahre Garantie auf alle Produkte. Kontaktieren Sie uns gerne!</p>"
                ),
            },
            {
                "id": 9003,
                "type": "page",
                "slug": "faq",
                "title": "Häufige Fragen (FAQ)",
                "status": "publish",
                "link": f"{root}/faq/",
                "content": (
                    f"<p>Fragen zu {brand} ({topics_str})? Entdecken Sie unsere Auswahl, "
                    "Größenberatung und Pflegehinweise für eine schnelle Lieferung.</p>"
                ),
            },
        ]
    return [
        {
            "id": 9001,
            "type": "page",
            "slug": "shipping-delivery",
            "title": "Shipping & Delivery",
            "status": "publish",
            "link": f"{root}/shipping-delivery/",
            "content": (
                f"<p>Free shipping over {thr} {curr} in {mkts_str}. "
                "Standard delivery within 1-3 business days with tracking link via email.</p>"
            ),
        },
        {
            "id": 9002,
            "type": "page",
            "slug": "returns-warranty",
            "title": "Returns & Warranty",
            "status": "publish",
            "link": f"{root}/returns-warranty/",
            "content": (
                f"<p>30 days return policy and 14 days statutory withdrawal when shopping at {brand}. "
                "2 years warranty on all products. Contact us for assistance!</p>"
            ),
        },
        {
            "id": 9003,
            "type": "page",
            "slug": "faq",
            "title": "Frequently Asked Questions (FAQ)",
            "status": "publish",
            "link": f"{root}/faq/",
            "content": (
                f"<p>Questions about {brand} ({topics_str})? Explore sizing, care, and delivery details.</p>"
            ),
        },
    ]


def _serialize_wp_post(post: Any) -> dict[str, Any]:
    raw = getattr(post, "raw", None)
    raw_dict = raw if isinstance(raw, dict) else {}
    content_obj = raw_dict.get("content")
    if isinstance(content_obj, dict):
        content = str(content_obj.get("rendered") or content_obj.get("raw") or "")
    else:
        content = str(content_obj or "")
    slug = str(raw_dict.get("slug") or "").strip().lower()
    if not slug and getattr(post, "link", None):
        slug = str(post.link).rstrip("/").rsplit("/", 1)[-1].lower()
    return {
        "id": int(getattr(post, "id", 0) or raw_dict.get("id") or 0),
        "type": str(getattr(post, "type", "page") or "page"),
        "slug": scrub_text(slug, max_chars=120),
        "title": scrub_text(getattr(post, "title", "") or "", max_chars=300),
        "status": str(getattr(post, "status", "publish") or "publish"),
        "link": scrub_text(getattr(post, "link", "") or "", max_chars=300),
        "content": scrub_text(content, max_chars=12_000),
    }


def _default_woo_client(site: Site, *, market: str) -> Any | None:
    try:
        if is_mock_mode():
            from ecom_ops.integrations.woocommerce import client_from_env

            return client_from_env(
                base_url=site.canonical_url,
                domain=market,
                use_mock=True,
            )
        from ecom_ops.integrations.woocommerce import woo_client_for_site

        return woo_client_for_site(
            site,
            use_mock=False,
            fallback_to_env=(str(getattr(site, "environment", "") or "").lower() != "staging"),
        )
    except Exception as exc:
        _log.debug("shop_intel_woo_client_unavailable", extra={"site_id": site.id, "error": scrub_text(exc, max_chars=120)})
        return None


def _default_wp_client(site: Site, *, market: str) -> Any | None:
    try:
        if is_mock_mode():
            from ecom_ops.integrations.wordpress import wp_client_from_env

            return wp_client_from_env(
                base_url=site.canonical_url,
                domain=market,
                use_mock=True,
            )
        from ecom_ops.integrations.wp.component_reads import wp_client_for_site

        return wp_client_for_site(
            site,
            fallback_to_env=(str(getattr(site, "environment", "") or "").lower() != "staging"),
        )
    except Exception as exc:
        _log.debug("shop_intel_wp_client_unavailable", extra={"site_id": site.id, "error": scrub_text(exc, max_chars=120)})
        return None


def _default_bridge_client(site: Site) -> Any | None:
    try:
        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

        return bridge_client_for_site(site, force_mock=is_mock_mode())
    except Exception as exc:
        _log.debug("shop_intel_bridge_client_unavailable", extra={"site_id": site.id, "error": scrub_text(exc, max_chars=120)})
        return None


def _default_file_transport(site: Site, data_dir: Path) -> Any | None:
    if is_mock_mode():
        from ecom_ops.wp_ops.file_transport import LocalTree

        root = site.files_root or "/var/www/mock"
        return LocalTree(root, data_dir / "wp_files_mock" / site.id)
    try:
        from ecom_ops.integrations.wp_files_ssh import build_file_transport

        return build_file_transport(site, data_dir)
    except Exception as exc:
        _log.debug("shop_intel_file_transport_unavailable", extra={"site_id": site.id, "error": scrub_text(exc, max_chars=120)})
        return None


def _market_for_site(site: Site) -> str:
    if hasattr(site, "resolved_market") and callable(site.resolved_market):
        explicit_mkt = str(site.resolved_market() or "").strip().lower()
        if explicit_mkt:
            return explicit_mkt
    host = extract_url_host(site.canonical_url)
    site_id_low = str(site.id or "").strip().lower()
    prof = load_profile()
    candidates = tuple(
        dict.fromkeys(
            (*prof.markets, "se", "no", "dk", "fi", "de", "at", "ch", "fr", "nl", "uk", "us")
        )
    )
    # Check explicit site_id tokens before host TLD so staging hosts like
    # azomdk.staging.intelliserve.se never misclassify azom-dk as "se".
    for suffix in candidates:
        if (
            site_id_low.endswith((f"-{suffix}", f"_{suffix}"))
            or f"-{suffix}-" in site_id_low
            or f"_{suffix}_" in site_id_low
            or site_id_low == suffix
            or host.startswith(f"azom{suffix}.")
        ):
            return suffix
    for suffix in candidates:
        if host.endswith(f".{suffix}"):
            return suffix
    if prof.markets:
        return prof.markets[0].lower()
    return "no" if "no" in site_id_low else "se"


def _woo_data_from_bridge_config(
    woo_cfg: dict[str, Any],
    health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize Bridge ``GET /woo/config`` into ``collect_shop_signals['woo']`` fields."""
    settings_summary = woo_cfg.get("settings_summary")
    summary = settings_summary if isinstance(settings_summary, dict) else {}

    def _yes_no(val: Any) -> str:
        if isinstance(val, bool):
            return "yes" if val else "no"
        low = str(val or "").strip().lower()
        return "yes" if low in {"yes", "1", "true"} else "no"

    settings_groups: dict[str, list[dict[str, Any]]] = {}
    if summary:
        settings_groups = {
            "general": [
                {"id": "woocommerce_currency", "value": summary.get("currency", "")},
                {"id": "woocommerce_default_country", "value": summary.get("default_country", "")},
                {"id": "woocommerce_allowed_countries", "value": summary.get("allowed_countries", "all")},
                {
                    "id": "woocommerce_specific_allowed_countries",
                    "value": list(summary.get("specific_allowed_countries") or []),
                },
                {"id": "woocommerce_calc_taxes", "value": _yes_no(summary.get("calc_taxes"))},
            ],
            "tax": [
                {
                    "id": "woocommerce_prices_include_tax",
                    "value": _yes_no(summary.get("prices_include_tax")),
                },
            ],
            "products": [
                {"id": "woocommerce_weight_unit", "value": summary.get("weight_unit", "")},
                {"id": "woocommerce_dimension_unit", "value": summary.get("dimension_unit", "")},
            ],
            "checkout": [
                {
                    "id": "woocommerce_enable_guest_checkout",
                    "value": _yes_no(summary.get("enable_guest_checkout")),
                },
                {
                    "id": "woocommerce_force_ssl_checkout",
                    "value": _yes_no(summary.get("force_ssl_checkout")),
                },
            ],
        }

    shipping_zones: list[dict[str, Any]] = []
    for raw_zone in woo_cfg.get("shipping_zones") or []:
        if not isinstance(raw_zone, dict):
            continue
        methods_norm: list[dict[str, Any]] = []
        for m in raw_zone.get("methods") or []:
            if not isinstance(m, dict):
                continue
            m_id = str(m.get("method_id") or m.get("id") or "")
            methods_norm.append(
                {
                    "id": m.get("instance_id") if m.get("instance_id") is not None else m.get("id"),
                    "method_id": m_id,
                    "title": str(m.get("title") or m.get("method_title") or ""),
                    "method_title": str(m.get("method_title") or m.get("title") or ""),
                    "enabled": bool(m.get("enabled", True)),
                    "settings": dict(m.get("settings") or {}) if isinstance(m.get("settings"), dict) else {},
                }
            )
        shipping_zones.append(
            {
                "id": raw_zone.get("zone_id") if raw_zone.get("zone_id") is not None else raw_zone.get("id"),
                "name": str(raw_zone.get("zone_name") or raw_zone.get("name") or ""),
                "locations": list(raw_zone.get("locations") or []),
                "methods": methods_norm,
            }
        )

    payment_gateways: list[dict[str, Any]] = []
    for gw in woo_cfg.get("payment_gateways") or []:
        if not isinstance(gw, dict):
            continue
        payment_gateways.append(
            {
                "id": str(gw.get("id") or ""),
                "title": str(gw.get("title") or gw.get("method_title") or gw.get("id") or ""),
                "method_title": str(gw.get("method_title") or gw.get("title") or ""),
                "enabled": bool(gw.get("enabled", False)),
                "supports": list(gw.get("supports") or []),
            }
        )

    tax_classes: list[dict[str, Any]] = []
    for tc in woo_cfg.get("tax_classes") or []:
        if not isinstance(tc, dict):
            continue
        slug = str(tc.get("slug") or "standard")
        row: dict[str, Any] = {
            "slug": slug,
            "name": str(tc.get("name") or slug),
        }
        if tc.get("rate_percent") is not None:
            row["rate_percent"] = tc.get("rate_percent")
        if tc.get("rate_count") is not None:
            row["rate_count"] = tc.get("rate_count")
        tax_classes.append(row)

    webhooks: list[dict[str, Any]] = []
    for hook in (woo_cfg.get("webhooks") or [])[:_MAX_WEBHOOKS]:
        if not isinstance(hook, dict):
            continue
        delivery_host = str(hook.get("delivery_host") or "")
        if not delivery_host and hook.get("delivery_url"):
            delivery_host = extract_url_host(str(hook.get("delivery_url") or ""))
        webhooks.append(
            {
                "id": hook.get("webhook_id") if hook.get("webhook_id") is not None else hook.get("id"),
                "name": scrub_text(hook.get("name") or "", max_chars=120),
                "topic": scrub_text(hook.get("topic") or "", max_chars=120),
                "status": scrub_text(hook.get("status") or "", max_chars=40),
                "delivery_host": delivery_host,
            }
        )

    h = health or {}
    system_status: dict[str, Any] = {
        "woocommerce_version": summary.get("wc_version") or h.get("woocommerce_version"),
        "wordpress_version": h.get("wordpress_version"),
        "php_version": h.get("php_version"),
        "active_plugins": [],
    }
    return scrub_payload(
        {
            "settings_groups": settings_groups,
            "shipping_zones": shipping_zones,
            "payment_gateways": payment_gateways,
            "tax_classes": tax_classes,
            "webhooks": webhooks,
            "system_status": system_status,
            "hpos": dict(woo_cfg.get("hpos") or {}) if isinstance(woo_cfg.get("hpos"), dict) else {},
            "action_scheduler": (
                dict(woo_cfg.get("action_scheduler") or {})
                if isinstance(woo_cfg.get("action_scheduler"), dict)
                else {}
            ),
        }
    )


def _collect_woo_signals(
    woo: Any,
    *,
    domains: set[str],
    max_products: int,
    bridge_data: dict[str, Any] | None = None,
    sources: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "settings_groups": {},
        "shipping_zones": [],
        "payment_gateways": [],
        "tax_classes": [],
        "system_status": {},
        "products": [],
        "categories": [],
        "attributes": [],
        "webhooks": [],
    }

    bridge_woo_cfg = (bridge_data or {}).get("woo_config") or {}
    has_bridge_woo_cfg = isinstance(bridge_woo_cfg, dict) and bool(bridge_woo_cfg.get("ok"))
    bridge_woo = (
        _woo_data_from_bridge_config(bridge_woo_cfg, (bridge_data or {}).get("health") or {})
        if has_bridge_woo_cfg
        else {}
    )
    if bridge_woo.get("hpos"):
        out["hpos"] = bridge_woo["hpos"]
    if bridge_woo.get("action_scheduler"):
        out["action_scheduler"] = bridge_woo["action_scheduler"]

    is_in_memory_woo = is_mock_mode() and hasattr(
        getattr(woo, "transport", None), "shipping_zone_methods"
    )
    prefer_bridge_platform = has_bridge_woo_cfg and (woo is None or not is_in_memory_woo)

    if woo is None and not has_bridge_woo_cfg:
        return out

    need_platform = bool(domains & {"platform_rules", "security_posture", "theme_architecture"})
    need_catalog = "catalog_pricing" in domains or "brand_voice_copy" in domains or "security_posture" in domains
    need_plugins = "plugins_ecosystem" in domains or "security_posture" in domains

    if need_platform:
        if prefer_bridge_platform and bridge_woo.get("settings_groups"):
            out["settings_groups"] = bridge_woo["settings_groups"]
        elif woo is not None:
            for group_id in ("general", "products", "shipping", "tax", "checkout", "account"):
                if hasattr(woo, "get_settings_group"):
                    try:
                        out["settings_groups"][group_id] = scrub_payload(woo.get_settings_group(group_id))
                    except Exception as exc:
                        warnings.append(f"woo_settings_{group_id}: {scrub_text(exc, max_chars=160)}")
            if not out["settings_groups"] and bridge_woo.get("settings_groups"):
                out["settings_groups"] = bridge_woo["settings_groups"]

        def _bridge_zones_have_settings(zones_val: Any) -> bool:
            if not isinstance(zones_val, list) or not zones_val:
                return False
            saw_method = False
            for z in zones_val:
                if not isinstance(z, dict):
                    continue
                for m in z.get("methods") or []:
                    if not isinstance(m, dict):
                        continue
                    saw_method = True
                    if isinstance(m.get("settings"), dict) and bool(m.get("settings")):
                        return True
            return not saw_method

        def _bridge_tax_has_rates(classes_val: Any) -> bool:
            if not isinstance(classes_val, list) or not classes_val:
                return False
            for tc in classes_val:
                if not isinstance(tc, dict):
                    continue
                if tc.get("rate_percent") is not None:
                    return True
                if int(tc.get("rate_count") or 0) > 0:
                    return False
            return True

        if prefer_bridge_platform and _bridge_zones_have_settings(bridge_woo.get("shipping_zones")):
            out["shipping_zones"] = bridge_woo["shipping_zones"]
        elif woo is not None and hasattr(woo, "list_shipping_zones"):
            try:
                zones = woo.list_shipping_zones()
                enriched_zones: list[dict[str, Any]] = []
                for z in zones:
                    if not isinstance(z, dict):
                        continue
                    zid = z.get("id")
                    methods: list[dict[str, Any]] = []
                    if zid is not None and hasattr(woo, "list_shipping_zone_methods"):
                        try:
                            methods = woo.list_shipping_zone_methods(zid)
                        except Exception as exc:
                            warnings.append(f"woo_shipping_methods_{zid}: {scrub_text(exc, max_chars=120)}")
                    enriched_zones.append({**scrub_payload(z), "methods": scrub_payload(methods)})
                out["shipping_zones"] = enriched_zones
                sources.append("woo_rest:shipping_zones")
            except Exception as exc:
                warnings.append(f"woo_shipping_zones: {scrub_text(exc, max_chars=160)}")
                if bridge_woo.get("shipping_zones"):
                    out["shipping_zones"] = bridge_woo["shipping_zones"]
        elif bridge_woo.get("shipping_zones"):
            out["shipping_zones"] = bridge_woo["shipping_zones"]

        if prefer_bridge_platform and bridge_woo.get("payment_gateways"):
            out["payment_gateways"] = bridge_woo["payment_gateways"]
        elif woo is not None and hasattr(woo, "list_payment_gateways"):
            try:
                out["payment_gateways"] = scrub_payload(woo.list_payment_gateways())
                sources.append("woo_rest:payment_gateways")
            except Exception as exc:
                warnings.append(f"woo_payment_gateways: {scrub_text(exc, max_chars=160)}")
                if bridge_woo.get("payment_gateways"):
                    out["payment_gateways"] = bridge_woo["payment_gateways"]
        elif bridge_woo.get("payment_gateways"):
            out["payment_gateways"] = bridge_woo["payment_gateways"]

        if prefer_bridge_platform and _bridge_tax_has_rates(bridge_woo.get("tax_classes")):
            out["tax_classes"] = bridge_woo["tax_classes"]
        elif woo is not None and hasattr(woo, "list_tax_classes"):
            try:
                out["tax_classes"] = scrub_payload(woo.list_tax_classes())
                sources.append("woo_rest:tax_classes")
            except Exception as exc:
                warnings.append(f"woo_tax_classes: {scrub_text(exc, max_chars=160)}")
                if bridge_woo.get("tax_classes"):
                    out["tax_classes"] = bridge_woo["tax_classes"]
        elif bridge_woo.get("tax_classes"):
            out["tax_classes"] = bridge_woo["tax_classes"]

        if prefer_bridge_platform and bridge_woo.get("system_status"):
            out["system_status"] = bridge_woo["system_status"]
        elif woo is not None and hasattr(woo, "get_system_status"):
            try:
                st = woo.get_system_status()
                raw_st = getattr(st, "raw", None)
                env_st = raw_st.get("environment") if isinstance(raw_st, dict) else {}
                out["system_status"] = scrub_payload(
                    {
                        "woocommerce_version": getattr(st, "version", None),
                        "wordpress_version": getattr(st, "wordpress_version", None),
                        "php_version": (
                            env_st.get("php_version") if isinstance(env_st, dict) else None
                        ),
                        "active_plugins": list(getattr(st, "active_plugins", []) or []),
                    }
                )
                sources.append("woo_rest:system_status")
            except Exception as exc:
                warnings.append(f"woo_system_status: {scrub_text(exc, max_chars=160)}")
                if bridge_woo.get("system_status"):
                    out["system_status"] = bridge_woo["system_status"]
        elif bridge_woo.get("system_status"):
            out["system_status"] = bridge_woo["system_status"]

    if need_catalog and woo is not None:
        try:
            products: list[dict[str, Any]] = []
            if hasattr(woo, "list_all_products"):
                per_page = min(100, max(1, max_products))
                max_pages = max(1, (max_products + per_page - 1) // per_page)
                for item in woo.list_all_products(per_page=per_page, max_pages=max_pages):
                    if isinstance(item, dict):
                        products.append(scrub_payload(item))
                    if len(products) >= max_products:
                        break
            elif hasattr(woo, "list_products"):
                for item in woo.list_products(per_page=min(100, max_products), page=1):
                    if isinstance(item, dict):
                        products.append(scrub_payload(item))
            out["products"] = products[:max_products]
            sources.append("woo_rest:products")
        except Exception as exc:
            warnings.append(f"woo_products: {scrub_text(exc, max_chars=160)}")
        if hasattr(woo, "list_product_categories"):
            try:
                out["categories"] = scrub_payload(woo.list_product_categories(per_page=100, page=1))
                sources.append("woo_rest:categories")
            except Exception as exc:
                warnings.append(f"woo_categories: {scrub_text(exc, max_chars=160)}")
        if hasattr(woo, "list_product_attributes"):
            try:
                out["attributes"] = scrub_payload(woo.list_product_attributes())
                sources.append("woo_rest:attributes")
            except Exception as exc:
                warnings.append(f"woo_attributes: {scrub_text(exc, max_chars=160)}")

    if need_plugins:
        if prefer_bridge_platform and has_bridge_woo_cfg:
            out["webhooks"] = list(bridge_woo.get("webhooks") or [])
        elif woo is not None and hasattr(woo, "list_webhooks"):
            try:
                raw_hooks = woo.list_webhooks(per_page=_MAX_WEBHOOKS, page=1)
                safe_hooks: list[dict[str, Any]] = []
                for hook in raw_hooks:
                    if not isinstance(hook, dict):
                        continue
                    delivery_host = extract_url_host(str(hook.get("delivery_url") or ""))
                    safe_hooks.append(
                        {
                            "id": hook.get("id"),
                            "name": scrub_text(hook.get("name") or "", max_chars=120),
                            "topic": scrub_text(hook.get("topic") or "", max_chars=120),
                            "status": scrub_text(hook.get("status") or "", max_chars=40),
                            "delivery_host": delivery_host,
                        }
                    )
                out["webhooks"] = safe_hooks
                sources.append("woo_rest:webhooks")
            except Exception as exc:
                warnings.append(f"woo_webhooks: {scrub_text(exc, max_chars=160)}")
                if has_bridge_woo_cfg:
                    out["webhooks"] = list(bridge_woo.get("webhooks") or [])
        elif has_bridge_woo_cfg:
            out["webhooks"] = list(bridge_woo.get("webhooks") or [])

    return out


def _collect_wp_signals(
    wp: Any,
    *,
    site: Site,
    domains: set[str],
    max_pages: int,
    bridge_data: dict[str, Any] | None = None,
    sources: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "settings": {},
        "themes": [],
        "templates": [],
        "plugins": [],
        "namespaces": [],
        "pages": [],
        "posts": [],
    }
    if wp is not None:
        if hasattr(wp, "get_settings"):
            try:
                out["settings"] = scrub_payload(wp.get_settings())
                sources.append("wp_rest:settings")
            except Exception as exc:
                warnings.append(f"wp_settings: {scrub_text(exc, max_chars=160)}")

        if domains & {"theme_architecture", "security_posture"}:
            if hasattr(wp, "list_themes"):
                try:
                    out["themes"] = scrub_payload(wp.list_themes())
                    sources.append("wp_rest:themes")
                except Exception as exc:
                    warnings.append(f"wp_themes: {scrub_text(exc, max_chars=160)}")
            if hasattr(wp, "list_templates"):
                try:
                    out["templates"] = scrub_payload(wp.list_templates())
                    sources.append("wp_rest:templates")
                except Exception as exc:
                    warnings.append(f"wp_templates: {scrub_text(exc, max_chars=160)}")

        if domains & {"plugins_ecosystem", "security_posture"}:
            if hasattr(wp, "list_plugins"):
                try:
                    out["plugins"] = scrub_payload(wp.list_plugins())
                    sources.append("wp_rest:plugins")
                except Exception as exc:
                    warnings.append(f"wp_plugins: {scrub_text(exc, max_chars=160)}")
            if hasattr(wp, "discover_namespaces"):
                try:
                    out["namespaces"] = scrub_payload(wp.discover_namespaces())
                    sources.append("wp_rest:namespaces")
                except Exception as exc:
                    warnings.append(f"wp_namespaces: {scrub_text(exc, max_chars=160)}")

        if domains & {"brand_voice_copy", "policies_legal", "security_posture"}:
            if hasattr(wp, "list_pages"):
                try:
                    pages_raw = wp.list_pages(per_page=min(100, max(1, max_pages)), page=1)
                    serialized = [_serialize_wp_post(p) for p in pages_raw][:max_pages]
                    # Enrich only when running against the unmodified default mock transport
                    if is_mock_mode():
                        transport = getattr(wp, "transport", None)
                        posts_map = getattr(transport, "posts", None)
                        if isinstance(posts_map, dict) and set(posts_map.keys()) == {1, 2}:
                            serialized.extend(_mock_supplementary_pages(site.canonical_url))
                            sources.append("mock_fixture:pages")
                    out["pages"] = serialized[:max_pages]
                    sources.append("wp_rest:pages")
                except Exception as exc:
                    warnings.append(f"wp_pages: {scrub_text(exc, max_chars=160)}")

        if "brand_voice_copy" in domains and hasattr(wp, "list_posts"):
            try:
                posts_raw = wp.list_posts(per_page=min(20, max_pages), page=1)
                out["posts"] = [_serialize_wp_post(p) for p in posts_raw][:20]
                sources.append("wp_rest:posts")
            except Exception as exc:
                warnings.append(f"wp_posts: {scrub_text(exc, max_chars=160)}")

    # Backfill themes/templates from Bridge when WP REST did not provide them
    if domains & {"theme_architecture", "security_posture"}:
        ta_bridge = (bridge_data or {}).get("theme_architecture") or {}
        health = (bridge_data or {}).get("health") or {}
        if not out["themes"]:
            theme_meta = (
                ta_bridge.get("theme")
                if isinstance(ta_bridge.get("theme"), dict)
                else (health.get("theme") if isinstance(health.get("theme"), dict) else None)
            )
            if isinstance(theme_meta, dict) and theme_meta.get("stylesheet"):
                stylesheet = str(theme_meta.get("stylesheet") or "").strip()
                parent_val = ""
                if isinstance(ta_bridge.get("parent_theme"), dict):
                    parent_val = str(ta_bridge["parent_theme"].get("stylesheet") or "").strip()
                if not parent_val:
                    parent_val = str(theme_meta.get("parent") or theme_meta.get("template") or "").strip()
                out["themes"] = [
                    scrub_payload(
                        {
                            "stylesheet": stylesheet,
                            "template": parent_val or stylesheet,
                            "name": str(theme_meta.get("name") or stylesheet),
                            "version": str(theme_meta.get("version") or ""),
                            "status": "active",
                        }
                    )
                ]
        if not out["templates"] and isinstance(ta_bridge.get("wp_templates"), list):
            out["templates"] = scrub_payload(ta_bridge["wp_templates"])

    return out


def _collect_bridge_signals(
    bridge: Any,
    *,
    domains: set[str],
    sources: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "health": {},
        "plugin_inventory": {},
        "seo_overview": {},
        "woo_config": {},
        "theme_architecture": {},
        "security_audit": {},
        "performance": {},
    }
    if bridge is None:
        return out

    # Prefer composite zero-PII bundle when Bridge v2.0.0+ is available
    if hasattr(bridge, "shop_intel_bundle"):
        try:
            bundle = bridge.shop_intel_bundle()
            if isinstance(bundle, dict) and bundle.get("ok"):
                sources.append("wp_bridge:shop_intel_bundle")
                for section in (
                    "health",
                    "woo_config",
                    "theme_architecture",
                    "security_audit",
                    "performance",
                    "seo_overview",
                ):
                    val = bundle.get(section)
                    if isinstance(val, dict) and val:
                        out[section] = scrub_payload(val)
                        sources.append(f"wp_bridge:{section}")
                plugs = bundle.get("plugins")
                if isinstance(plugs, dict) and plugs.get("plugins") is not None:
                    out["plugin_inventory"] = scrub_payload(plugs)
                    sources.append("wp_bridge:plugin_inventory")
        except Exception as exc:
            if not _is_bridge_endpoint_unsupported(exc):
                warnings.append(f"bridge_shop_intel_bundle: {scrub_text(exc, max_chars=160)}")

    if not out["health"] and hasattr(bridge, "health"):
        try:
            out["health"] = scrub_payload(bridge.health())
            sources.append("wp_bridge:health")
        except Exception as exc:
            warnings.append(f"bridge_health: {scrub_text(exc, max_chars=160)}")

    if (
        not out["plugin_inventory"]
        and (domains & {"plugins_ecosystem", "theme_architecture", "security_posture"})
        and hasattr(bridge, "plugin_inventory")
    ):
        try:
            out["plugin_inventory"] = scrub_payload(bridge.plugin_inventory(include_updates=False))
            sources.append("wp_bridge:plugin_inventory")
        except Exception as exc:
            warnings.append(f"bridge_plugin_inventory: {scrub_text(exc, max_chars=160)}")

    if (
        not out["seo_overview"]
        and (domains & {"security_posture", "brand_voice_copy", "platform_rules"})
        and hasattr(bridge, "seo_overview")
    ):
        try:
            out["seo_overview"] = scrub_payload(bridge.seo_overview())
            sources.append("wp_bridge:seo_overview")
        except Exception as exc:
            warnings.append(f"bridge_seo_overview: {scrub_text(exc, max_chars=160)}")

    if (
        not out["woo_config"]
        and (domains & {"platform_rules", "security_posture", "plugins_ecosystem", "theme_architecture"})
        and hasattr(bridge, "woo_config")
    ):
        try:
            wc = bridge.woo_config()
            if isinstance(wc, dict) and wc.get("ok"):
                out["woo_config"] = scrub_payload(wc)
                sources.append("wp_bridge:woo_config")
        except Exception as exc:
            if not _is_bridge_endpoint_unsupported(exc):
                warnings.append(f"bridge_woo_config: {scrub_text(exc, max_chars=160)}")

    if (
        not out["theme_architecture"]
        and (domains & {"theme_architecture", "security_posture"})
        and hasattr(bridge, "theme_architecture")
    ):
        try:
            ta = bridge.theme_architecture(include_theme_json=True)
            if isinstance(ta, dict) and ta.get("ok"):
                out["theme_architecture"] = scrub_payload(ta)
                sources.append("wp_bridge:theme_architecture")
        except Exception as exc:
            if not _is_bridge_endpoint_unsupported(exc):
                warnings.append(f"bridge_theme_architecture: {scrub_text(exc, max_chars=160)}")

    if not out["security_audit"] and "security_posture" in domains and hasattr(bridge, "security_audit"):
        try:
            sa = bridge.security_audit(include_checksums=False)
            if isinstance(sa, dict) and sa.get("ok"):
                out["security_audit"] = scrub_payload(sa)
                sources.append("wp_bridge:security_audit")
        except Exception as exc:
            if not _is_bridge_endpoint_unsupported(exc):
                warnings.append(f"bridge_security_audit: {scrub_text(exc, max_chars=160)}")

    return out


def _local_tree_has_files(transport: Any, files_root: str, slug: str) -> bool:
    if transport is None or not slug or bool(getattr(transport, "is_ssh", False)):
        return False
    try:
        cdir = component_dir(files_root, "theme", slug)
        return bool(transport.list_dir(cdir))
    except Exception as exc:
        _log.debug("shop_intel_local_tree_probe_failed", extra={"slug": slug, "error": scrub_text(exc, max_chars=120)})
        return False


def _bridge_theme_entry_priority(rel_path: str) -> tuple[int, str]:
    low = rel_path.lower()
    if low == "theme.json":
        return (0, low)
    if low in {"style.css", "functions.php"}:
        return (1, low)
    if low.startswith("woocommerce/"):
        return (2, low)
    if low.startswith("templates/"):
        return (3, low)
    return (4, low)


def _collect_theme_files_via_bridge(
    *,
    bridge: Any,
    slug: str,
    parent_slug: str,
    bridge_data: dict[str, Any],
    sources: list[str],
    warnings: list[str],
) -> dict[str, Any] | None:
    """Discover and read bounded theme files via Bridge ``files_tree`` + ``get_snapshot`` with strict ``sensitive_relative()`` filtering."""
    if bridge is None or not hasattr(bridge, "files_tree") or not slug:
        return None

    def _read_slug(target_slug: str, prefix: str) -> tuple[dict[str, str], bool]:
        try:
            tree = bridge.files_tree(
                kind="theme",
                slug=target_slug,
                depth=3,
                max_entries=_MAX_THEME_FILES,
            )
        except Exception as exc:
            if not _is_bridge_endpoint_unsupported(exc):
                warnings.append(f"bridge_files_tree: {scrub_text(exc, max_chars=160)}")
            return {}, False
        if not isinstance(tree, dict) or not tree.get("ok"):
            return {}, False

        safe_paths: list[str] = []
        for entry in tree.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            rel = str(entry.get("path") or "").replace("\\", "/").strip("/")
            if not rel or sensitive_relative(rel):
                continue
            ext = "." + rel.rsplit(".", 1)[-1].lower() if "." in rel else ""
            if ext not in _SAFE_THEME_TEXT_EXTS:
                continue
            safe_paths.append(rel)

        safe_paths.sort(key=_bridge_theme_entry_priority)
        collected: dict[str, str] = {}
        skipped_errors: list[str] = []
        if hasattr(bridge, "get_snapshot"):
            for rel in safe_paths[:_MAX_BRIDGE_SNAPSHOT_FILES]:
                try:
                    snap = bridge.get_snapshot(kind="theme_file", slug=target_slug, path=rel)
                    if not isinstance(snap, dict) or not snap.get("ok") or not snap.get("exists", True):
                        continue
                    raw_b64 = str(snap.get("content") or "")
                    text = base64.b64decode(raw_b64, validate=False).decode("utf-8", errors="replace") if raw_b64 else ""
                    collected[f"{prefix}{rel}"] = text
                except Exception as exc:
                    err_code = str(getattr(exc, "error_code", "") or type(exc).__name__)
                    skipped_errors.append(f"{rel} ({err_code})")
        if skipped_errors:
            warnings.append(
                f"bridge_theme_snapshot_skipped ({len(skipped_errors)}): "
                + ", ".join(skipped_errors[:5])
            )
        return collected, True

    text_files, root_ok = _read_slug(slug, "")
    if not root_ok:
        return None

    if parent_slug and parent_slug != slug:
        parent_files, _ = _read_slug(parent_slug, "_parent/")
        for k, v in parent_files.items():
            text_files.setdefault(k, v)

    # Ensure theme.json from Bridge theme_architecture is available even if snapshot read skipped it
    ta_bridge = bridge_data.get("theme_architecture") or {}
    tj = ta_bridge.get("theme_json") if isinstance(ta_bridge.get("theme_json"), dict) else {}
    if isinstance(tj.get("data"), dict):
        tj_key = "_parent/theme.json" if tj.get("source") == "parent" else "theme.json"
        if tj_key not in text_files and "theme.json" not in text_files:
            text_files[tj_key] = json.dumps(tj["data"], ensure_ascii=False)

    sources.append("wp_bridge:files_tree")
    return {"sftp_source": "wp_bridge", "files": text_files}


def _collect_theme_files(
    *,
    site: Site,
    actor: Actor,
    active_theme_slug: str,
    parent_theme_slug: str,
    data_dir: Path,
    bridge: Any,
    bridge_data: dict[str, Any],
    files_factory: Callable[[Site], Any] | None,
    sources: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    """Read theme source files preserving WP_OPS_OPERATE/ADMIN RBAC gate, preferring Bridge ``files_tree`` when appropriate."""
    can_read_files = actor.has(Permission.WP_OPS_OPERATE) or actor.has(Permission.WP_OPS_ADMIN)
    if not can_read_files:
        return {"sftp_source": "skipped_rbac", "files": {}}

    slug = str(active_theme_slug or "").strip().lower()
    parent_slug = str(parent_theme_slug or "").strip().lower()

    # In mock mode with explicit files_factory or local files on disk, honor LocalTree
    local_transport = None
    if files_factory is None and is_mock_mode():
        local_transport = _default_file_transport(site, data_dir)
        if not _local_tree_has_files(local_transport, site.files_root or "/var/www/mock", slug):
            local_transport = None

    if files_factory is None and local_transport is None and slug:
        bridge_res = _collect_theme_files_via_bridge(
            bridge=bridge,
            slug=slug,
            parent_slug=parent_slug,
            bridge_data=bridge_data,
            sources=sources,
            warnings=warnings,
        )
        if bridge_res is not None:
            return bridge_res

    transport = (
        files_factory(site)
        if files_factory is not None
        else (local_transport if local_transport is not None else _default_file_transport(site, data_dir))
    )
    if transport is None:
        return {"sftp_source": "unavailable", "files": {}}

    is_ssh = bool(getattr(transport, "is_ssh", False))
    if is_ssh and not ssh_files_enabled():
        return {"sftp_source": "disabled_ssh_gate", "files": {}}

    if not slug:
        return {"sftp_source": "sftp" if is_ssh else "local_tree", "files": {}}

    text_files: dict[str, str] = {}
    try:
        from ecom_ops.wp_ops.review.component_reader import read_site_component

        raw_pairs = read_site_component(transport, site.files_root, "theme", slug)
        for rel, data in raw_pairs[:_MAX_THEME_FILES]:
            if sensitive_relative(str(rel)):
                continue
            try:
                text_files[str(rel)] = data.decode("utf-8", errors="replace")
            except Exception as exc:
                _log.debug("shop_intel_theme_file_decode_failed", extra={"rel": str(rel), "error": type(exc).__name__})
                continue
        if parent_slug and parent_slug != slug:
            try:
                parent_pairs = read_site_component(transport, site.files_root, "theme", parent_slug)
                for rel, data in parent_pairs[:_MAX_THEME_FILES]:
                    if sensitive_relative(str(rel)):
                        continue
                    prefixed = f"_parent/{rel}"
                    if prefixed not in text_files:
                        text_files[prefixed] = data.decode("utf-8", errors="replace")
            except Exception as exc:
                warnings.append(f"parent_theme_files: {scrub_text(exc, max_chars=120)}")
        sftp_source = "sftp" if is_ssh else "local_tree"
        sources.append(f"wp_files:{sftp_source}")
        return {"sftp_source": sftp_source, "files": text_files}
    except Exception as exc:
        warnings.append(f"theme_files: {scrub_text(exc, max_chars=160)}")
        return {"sftp_source": "unavailable", "files": {}}


def collect_shop_signals(
    site: Site,
    *,
    actor: Actor,
    domains: Sequence[str],
    mode: str,
    cfg: ShopIntelConfig,
    data_dir: Path,
    woo_client_factory: Callable[..., Any] | None = None,
    wp_client_factory: Callable[..., Any] | None = None,
    bridge_client_factory: Callable[[Site], Any] | None = None,
    files_factory: Callable[[Site], Any] | None = None,
) -> dict[str, Any]:
    """Collect bounded, read-only, zero-PII store signals for the requested domains."""
    domain_set = set(domains)
    sources: list[str] = []
    warnings: list[str] = []
    market = _market_for_site(site)

    max_products = min(50, cfg.max_products_sample) if mode == "quick" else cfg.max_products_sample
    max_pages = min(20, cfg.max_pages_sample) if mode == "quick" else cfg.max_pages_sample

    woo = (
        woo_client_factory(base_url=site.canonical_url, domain=market)
        if woo_client_factory is not None
        else _default_woo_client(site, market=market)
    )
    wp = (
        wp_client_factory(base_url=site.canonical_url, domain=market)
        if wp_client_factory is not None
        else _default_wp_client(site, market=market)
    )
    bridge = (
        bridge_client_factory(site)
        if bridge_client_factory is not None
        else _default_bridge_client(site)
    )

    bridge_data = _collect_bridge_signals(
        bridge,
        domains=domain_set,
        sources=sources,
        warnings=warnings,
    )
    woo_data = _collect_woo_signals(
        woo,
        domains=domain_set,
        max_products=max_products,
        bridge_data=bridge_data,
        sources=sources,
        warnings=warnings,
    )
    wp_data = _collect_wp_signals(
        wp,
        site=site,
        domains=domain_set,
        max_pages=max_pages,
        bridge_data=bridge_data,
        sources=sources,
        warnings=warnings,
    )

    active_theme = ""
    parent_theme = ""
    for theme in wp_data.get("themes") or []:
        if isinstance(theme, dict) and str(theme.get("status") or "").lower() == "active":
            active_theme = str(theme.get("stylesheet") or "")
            parent_theme = str(theme.get("template") or "")
            if parent_theme == active_theme:
                parent_theme = ""
            break
    if not active_theme:
        health = bridge_data.get("health") or {}
        health_theme = health.get("theme") if health.get("theme") is not None else health.get("active_theme")
        if isinstance(health_theme, str):
            active_theme = health_theme.strip()
        elif isinstance(health_theme, dict):
            active_theme = str(health_theme.get("stylesheet") or health_theme.get("slug") or "").strip()
            if not parent_theme:
                parent_theme = str(health_theme.get("parent") or health_theme.get("template") or "").strip()
                if parent_theme == active_theme:
                    parent_theme = ""
    if not active_theme:
        ta_bridge = bridge_data.get("theme_architecture") or {}
        ta_theme = ta_bridge.get("theme") if isinstance(ta_bridge.get("theme"), dict) else {}
        if ta_theme:
            active_theme = str(ta_theme.get("stylesheet") or "").strip()
            if not parent_theme:
                p_meta = ta_bridge.get("parent_theme")
                parent_theme = str(
                    p_meta.get("stylesheet") if isinstance(p_meta, dict) else (ta_theme.get("template") or "")
                ).strip()
                if parent_theme == active_theme:
                    parent_theme = ""

    theme_files: dict[str, Any] = {"sftp_source": "skipped_mode", "files": {}}
    if domain_set & {"theme_architecture", "security_posture"}:
        if mode == "quick":
            theme_files = {"sftp_source": "skipped_quick", "files": {}}
        else:
            theme_files = _collect_theme_files(
                site=site,
                actor=actor,
                active_theme_slug=active_theme,
                parent_theme_slug=parent_theme,
                data_dir=data_dir,
                bridge=bridge,
                bridge_data=bridge_data,
                files_factory=files_factory,
                sources=sources,
                warnings=warnings,
            )

    return {
        "site": {
            "id": site.id,
            "display_name": scrub_text(site.display_name, max_chars=120),
            "canonical_url": scrub_text(site.canonical_url, max_chars=240),
            "environment": site.environment,
            "wordpress_version": site.wordpress_version,
            "php_version": site.php_version,
            "woocommerce": site.woocommerce,
            "market": market,
        },
        "woo": woo_data,
        "wp": wp_data,
        "bridge": bridge_data,
        "theme_files": theme_files,
        "sources": list(dict.fromkeys(sources)),
        "warnings": warnings,
    }


__all__ = [
    "collect_shop_signals",
    "extract_url_host",
]
