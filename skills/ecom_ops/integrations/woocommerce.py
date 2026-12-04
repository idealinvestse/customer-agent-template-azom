"""WooCommerce REST API client (order + product + tracking + reports + webhooks).

V2.1 additions (see docs/WOO_WORDPRESS.md):
- Multi-site per-call domain resolution via ``client_from_env(domain=...)``.
- Dedicated ``/wc/v3/orders/{id}/shipment-trackings`` endpoint (replaces
  fragile meta_data heuristics in ``order_context._extract_tracking``).
- ``requests.Session`` reuse + configurable timeout + retry/backoff with
  ``RateLimit-*`` / ``Retry-After`` header awareness (429/5xx).
- Pagination helper ``list_all_orders`` / ``list_all_products``.
- Extended endpoint surface: order notes, refunds, customers, coupons,
  reports, stock, product variations, system_status (version detection).
- Webhook management: list/create/delete (delivery receiver lives in
  ``ecom_ops.integrations.webhooks``).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

from ecom_ops.integrations._http_transport import HttpTransport, RequestsTransport
from ecom_ops.security import (
    SecurityError,
    get_env,
    sanitize_text,
    validate_order_id,
    validate_order_status,
)

_PRODUCT_WRITE_FIELDS = frozenset(
    {
        "name",
        "slug",
        "description",
        "short_description",
        "regular_price",
        "stock_quantity",
        "stock_status",
        "manage_stock",
        "status",
    }
)
_STOCK_STATUSES = frozenset({"instock", "outofstock", "onbackorder"})
_PRODUCT_STATUSES = frozenset({"draft", "pending", "private", "publish"})
_TRACKING_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SETTINGS_GROUPS = frozenset({"general", "products", "shipping", "tax", "checkout", "account"})
_ZONE_ID_RE = re.compile(r"^\d{1,12}$")

# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class WooOrder:
    id: str
    status: str
    currency: str
    total: str
    billing_email: str | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class ShipmentTracking:
    tracking_id: str
    tracking_number: str | None
    carrier: str | None
    link: str | None
    date_shipped: str | None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class WooSystemStatus:
    """Subset of /wc/v3/system_status used for version + health checks."""

    version: str | None
    wordpress_version: str | None
    active_plugins: list[str] = field(default_factory=list)
    raw: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# Transport protocol (shared via _http_transport; re-exported here)
# --------------------------------------------------------------------------- #


class InMemoryWooTransport:
    """Test double for WooCommerce without network.

    V2.1: extended to mock shipment-trackings, order notes, refunds,
    customers, coupons, reports, stock, products list, system_status,
    and webhook management endpoints.
    """

    requires_auth: bool = False

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {
            "1001": {
                "id": 1001,
                "status": "processing",
                "currency": "SEK",
                "total": "499.00",
                "date_created": "2026-07-10T12:00:00",
                "payment_method_title": "Klarna",
                "customer_note": "Ring på dörren",
                "billing": {
                    "email": "customer@example.com",
                    "city": "Stockholm",
                    "country": "SE",
                },
                "shipping_lines": [
                    {"method_title": "PostNord", "method_id": "flat_rate"},
                ],
                "line_items": [
                    {"name": "Azom Pro Headset", "quantity": 1},
                ],
                "meta_data": [
                    {"key": "tracking_number", "value": "JJFI123456789SE"},
                ],
            },
            "1002": {
                "id": 1002,
                "status": "pending",
                "currency": "NOK",
                "total": "299.00",
                "date_created": "2026-07-11T09:30:00",
                "payment_method_title": "Vipps",
                "billing": {
                    "email": "no@example.com",
                    "city": "Oslo",
                    "country": "NO",
                },
                "shipping_lines": [
                    {"method_title": "Bring", "method_id": "bring"},
                ],
            },
        }
        self.products: dict[str, dict[str, Any]] = {
            "501": {
                "id": 501,
                "name": "Azom Pro Headset",
                "slug": "azom-pro-headset",
                "description": "",
                "short_description": "",
                "type": "simple",
                "status": "publish",
                "price": "1490",
                "regular_price": "1490",
                "sale_price": "",
                "on_sale": False,
                "stock_status": "instock",
                "stock_quantity": 12,
                "manage_stock": True,
                "categories": [
                    {"id": 15, "name": "Trådlös CarPlay", "slug": "tradlos-carplay"},
                ],
                "attributes": [
                    {"id": 1, "name": "CarPlay", "options": ["Trådlös Apple CarPlay"]},
                    {"id": 2, "name": "Bilmodell", "options": ["Volvo", "BMW", "Audi", "VW"]},
                ],
                "upsell_ids": [502],
                "cross_sell_ids": [503],
                "permalink": "https://mock.local/produkt/azom-pro-headset/",
            }
        }
        self.categories: dict[str, dict[str, Any]] = {
            "15": {
                "id": 15,
                "name": "Trådlös CarPlay",
                "slug": "tradlos-carplay",
                "parent": 0,
                "description": "Adaptrar och boxar för trådlös Apple CarPlay i bilen.",
                "count": 8,
            },
            "16": {
                "id": 16,
                "name": "Android Auto",
                "slug": "android-auto",
                "parent": 0,
                "description": "",
                "count": 5,
            },
            "17": {
                "id": 17,
                "name": "Biltillbehör & Fästen",
                "slug": "biltillbehor",
                "parent": 0,
                "description": "Nordiska bilfästen, kablar och USB-tillbehör.",
                "count": 4,
            },
        }
        self.settings_groups: dict[str, list[dict[str, Any]]] = {
            "general": [
                {"id": "woocommerce_default_country", "label": "Land/region", "value": "SE"},
                {"id": "woocommerce_currency", "label": "Valuta", "value": "SEK"},
                {
                    "id": "woocommerce_allowed_countries",
                    "label": "Säljländers läge",
                    "value": "specific",
                },
                {
                    "id": "woocommerce_specific_allowed_countries",
                    "label": "Tillåtna länder",
                    "value": ["SE", "NO", "DK"],
                },
                {"id": "woocommerce_calc_taxes", "label": "Aktivera momskalkyler", "value": "yes"},
            ],
            "products": [
                {"id": "woocommerce_weight_unit", "label": "Viktenhet", "value": "kg"},
                {"id": "woocommerce_dimension_unit", "label": "Måttenhet", "value": "cm"},
                {"id": "woocommerce_manage_stock", "label": "Lagerhantering", "value": "yes"},
                {"id": "woocommerce_notify_low_stock_amount", "label": "Låg lagernivå", "value": "3"},
            ],
            "shipping": [
                {"id": "woocommerce_ship_to_countries", "label": "Fraktländer", "value": "specific"},
                {
                    "id": "woocommerce_shipping_cost_requires_address",
                    "label": "Dölj frakt tills adress anges",
                    "value": "no",
                },
            ],
            "tax": [
                {"id": "woocommerce_prices_include_tax", "label": "Priser inkluderar moms", "value": "yes"},
                {"id": "woocommerce_tax_based_on", "label": "Beräkna moms baserat på", "value": "shipping"},
                {"id": "woocommerce_default_tax_rate_percent", "label": "Standardmoms", "value": "25"},
            ],
            "checkout": [
                {"id": "woocommerce_enable_guest_checkout", "label": "Gästkassa", "value": "yes"},
                {"id": "woocommerce_force_ssl_checkout", "label": "Tvinga HTTPS", "value": "yes"},
            ],
            "account": [
                {"id": "woocommerce_enable_signup_and_login_from_checkout", "label": "Skapa konto i kassan", "value": "yes"},
                {"id": "woocommerce_enable_myaccount_registration", "label": "Registrering på Mitt konto", "value": "no"},
            ],
        }
        self.shipping_zones: list[dict[str, Any]] = [
            {"id": 1, "name": "Sverige", "order": 0},
            {"id": 2, "name": "Norge", "order": 1},
            {"id": 0, "name": "Övriga Norden", "order": 99},
        ]
        self.shipping_zone_methods: dict[str, list[dict[str, Any]]] = {
            "1": [
                {
                    "id": 101,
                    "instance_id": 101,
                    "title": "PostNord Varubrev / Ombud",
                    "order": 1,
                    "enabled": True,
                    "method_id": "flat_rate",
                    "method_title": "Fast frakt",
                    "settings": {
                        "title": {"value": "PostNord Varubrev / Ombud"},
                        "cost": {"value": "59"},
                    },
                },
                {
                    "id": 102,
                    "instance_id": 102,
                    "title": "Fri frakt över 999 kr",
                    "order": 2,
                    "enabled": True,
                    "method_id": "free_shipping",
                    "method_title": "Fri frakt",
                    "settings": {
                        "title": {"value": "Fri frakt över 999 kr"},
                        "requires": {"value": "min_amount"},
                        "min_amount": {"value": "999"},
                    },
                },
            ],
            "2": [
                {
                    "id": 201,
                    "instance_id": 201,
                    "title": "Bring Pakke til hentested",
                    "order": 1,
                    "enabled": True,
                    "method_id": "flat_rate",
                    "method_title": "Fast frakt",
                    "settings": {
                        "title": {"value": "Bring Pakke til hentested"},
                        "cost": {"value": "79"},
                    },
                },
                {
                    "id": 202,
                    "instance_id": 202,
                    "title": "Fri frakt over 999 NOK",
                    "order": 2,
                    "enabled": True,
                    "method_id": "free_shipping",
                    "method_title": "Fri frakt",
                    "settings": {
                        "title": {"value": "Fri frakt over 999 NOK"},
                        "requires": {"value": "min_amount"},
                        "min_amount": {"value": "999"},
                    },
                },
            ],
            "0": [
                {
                    "id": 301,
                    "instance_id": 301,
                    "title": "PostNord Norden",
                    "order": 1,
                    "enabled": True,
                    "method_id": "flat_rate",
                    "method_title": "Fast frakt",
                    "settings": {
                        "title": {"value": "PostNord Norden"},
                        "cost": {"value": "99"},
                    },
                },
            ],
        }
        self.payment_gateways: list[dict[str, Any]] = [
            {
                "id": "kco",
                "title": "Klarna Checkout",
                "description": "Betala med kort, faktura, delbetalning eller Swish via Klarna.",
                "enabled": True,
                "method_title": "Klarna Checkout",
                "supports": ["products", "refunds"],
            },
            {
                "id": "vipps",
                "title": "Vipps",
                "description": "Rask betaling med Vipps i Norge.",
                "enabled": True,
                "method_title": "Vipps",
                "supports": ["products", "refunds"],
            },
            {
                "id": "stripe",
                "title": "Stripe Kortbetalning",
                "description": "Visa, Mastercard och Apple Pay.",
                "enabled": True,
                "method_title": "Stripe",
                "supports": ["products", "refunds"],
            },
            {
                "id": "bacs",
                "title": "Banköverföring",
                "description": "Direkt banköverföring.",
                "enabled": False,
                "method_title": "BACS",
                "supports": ["products"],
            },
        ]
        self.tax_classes: list[dict[str, Any]] = [
            {"slug": "standard", "name": "Standardmoms 25%", "rate_percent": 25.0},
            {"slug": "reduced-rate", "name": "Reducerad moms 12%", "rate_percent": 12.0},
            {"slug": "zero-rate", "name": "Momsfri 0%", "rate_percent": 0.0},
        ]
        self.product_attributes: list[dict[str, Any]] = [
            {
                "id": 1,
                "name": "CarPlay",
                "slug": "pa_carplay",
                "type": "select",
                "order_by": "menu_order",
                "has_archives": True,
            },
            {
                "id": 2,
                "name": "Bilmodell",
                "slug": "pa_bilmodell",
                "type": "select",
                "order_by": "menu_order",
                "has_archives": True,
            },
            {
                "id": 3,
                "name": "Årsmodell",
                "slug": "pa_arsmodell",
                "type": "select",
                "order_by": "menu_order",
                "has_archives": False,
            },
        ]
        # V2.1 mock stores
        self.trackings: dict[str, list[dict[str, Any]]] = {
            "1001": [
                {
                    "id": "trk_1",
                    "tracking_number": "JJFI123456789SE",
                    "carrier": "PostNord",
                    "tracking_link": "https://postnord.no/track/JJFI123456789SE",
                    "date_shipped": "2026-07-12",
                }
            ],
            "1002": [
                {
                    "id": "trk_2",
                    "tracking_number": "BRING999NO",
                    "carrier": "Bring",
                    "tracking_link": "https://bring.no/track/BRING999NO",
                    "date_shipped": "2026-07-13",
                }
            ],
        }
        self.order_notes: dict[str, list[dict[str, Any]]] = {
            "1001": [
                {"id": 9001, "note": "Order mottagen", "customer_note": False},
            ],
        }
        self.refunds: dict[str, list[dict[str, Any]]] = {}
        self.customers: dict[str, dict[str, Any]] = {
            "1": {"id": 1, "email": "customer@example.com", "first_name": "Test"},
        }
        self.coupons: dict[str, dict[str, Any]] = {}
        self.webhooks: dict[str, dict[str, Any]] = {}
        self.system_status_payload: dict[str, Any] = {
            "version": "9.4.2",
            "environment": {
                "version": "6.5",
            },
            "active_plugins": [
                {"name": "WooCommerce Shipment Tracking"},
                {"name": "Google Listings & Ads"},
            ],
        }
        self.calls: list[tuple[str, str, dict | None]] = []
        self._tracking_counter = 0
        self._note_counter = 9000
        self._refund_counter = 7000
        self._webhook_counter = 5000

    def request(
        self,
        method: str,
        url: str,
        *,
        auth: tuple[str, str] | None = None,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30,
    ) -> Any:
        self.calls.append((method, url, json))
        # /wp-json/wc/v3/orders or /wp-json/wc/v3/orders/1001
        if "/orders" in url and "/products" not in url:
            path_tail = url.split("/orders", 1)[-1]
            oid = path_tail.lstrip("/").split("?")[0].strip("/")
            # Shipment trackings: /orders/{id}/shipment-trackings[/{trk_id}]
            if "/shipment-trackings" in oid or "shipment-trackings" in path_tail:
                return self._handle_shipment_trackings(method, url, path_tail, json)
            if not oid:
                if method.upper() == "GET":
                    rows = list(self.orders.values())
                    rows = self._apply_list_params(rows, params)
                    return rows
                raise SecurityError(f"Unhandled mock URL: {method} {url}")
            # Order notes: /orders/{id}/notes
            if "/notes" in path_tail:
                return self._handle_order_notes(method, oid.split("/")[0], path_tail, json)
            # Refunds: /orders/{id}/refunds
            if "/refunds" in path_tail:
                return self._handle_refunds(method, oid.split("/")[0], path_tail, json)
            if method.upper() == "GET":
                if oid not in self.orders:
                    raise SecurityError(f"WooCommerce API error 404: order {oid}")
                return self.orders[oid]
            if method.upper() == "PUT":
                if oid not in self.orders:
                    raise SecurityError(f"WooCommerce API error 404: order {oid}")
                self.orders[oid] = {**self.orders[oid], **(json or {})}
                return self.orders[oid]
        if "/products/" in url or url.rstrip("/").endswith("/products"):
            return self._handle_products(method, url, json, params)
        if "/customers" in url:
            return self._handle_simple_collection(method, url, self.customers, json, params)
        if "/coupons" in url:
            return self._handle_simple_collection(method, url, self.coupons, json, params)
        if "/reports" in url:
            return [{"slug": "sales", "total": 12}]
        if "/system_status" in url:
            return self.system_status_payload
        if "/webhooks" in url:
            return self._handle_webhooks(method, url, json, params)
        if "/settings/" in url:
            return self._handle_settings_group(method, url)
        if "/shipping/zones" in url:
            return self._handle_shipping_zones(method, url)
        if "/payment_gateways" in url:
            if method.upper() == "GET":
                return [dict(row) for row in self.payment_gateways]
            raise SecurityError(f"Unhandled mock payment_gateways URL: {method} {url}")
        if "/taxes/classes" in url:
            if method.upper() == "GET":
                return [dict(row) for row in self.tax_classes]
            raise SecurityError(f"Unhandled mock tax_classes URL: {method} {url}")
        raise SecurityError(f"Unhandled mock URL: {method} {url}")

    # --- helpers --------------------------------------------------------- #

    def _apply_list_params(
        self, rows: list[dict[str, Any]], params: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        params = params or {}
        search = str(params.get("search") or "").strip().lower()
        if search:
            rows = [
                r
                for r in rows
                if search
                in str((r.get("billing") or {}).get("email") or "").lower()
                or search in str(r.get("id", ""))
            ]
        per_page = int(params.get("per_page") or 10)
        page = int(params.get("page") or 1)
        start = (page - 1) * per_page
        return rows[start : start + per_page]

    def _handle_shipment_trackings(
        self,
        method: str,
        url: str,
        path_tail: str,
        json: dict[str, Any] | None,
    ) -> Any:
        # path_tail like "/1001/shipment-trackings" or "/1001/shipment-trackings/trk_1"
        parts = [p for p in path_tail.split("?")[0].split("/") if p]
        # parts[0] is after /orders, so it is the order id
        oid = parts[0]
        if len(parts) == 2:  # /orders/{id}/shipment-trackings
            if method.upper() == "GET":
                return list(self.trackings.get(oid, []))
            if method.upper() == "POST":
                self._tracking_counter += 1
                row = dict(json or {})
                row["id"] = f"trk_{self._tracking_counter}"
                self.trackings.setdefault(oid, []).append(row)
                return row
        if len(parts) == 3:  # /orders/{id}/shipment-trackings/{trk_id}
            trk_id = parts[2]
            rows = self.trackings.get(oid, [])
            if method.upper() == "GET":
                for r in rows:
                    if str(r.get("id")) == str(trk_id):
                        return r
                raise SecurityError(f"WooCommerce API error 404: tracking {trk_id}")
            if method.upper() == "DELETE":
                self.trackings[oid] = [r for r in rows if str(r.get("id")) != str(trk_id)]
                return {"deleted": True, "id": trk_id}
        raise SecurityError(f"Unhandled mock tracking URL: {method} {url}")

    def _handle_order_notes(
        self,
        method: str,
        oid: str,
        path_tail: str,
        json: dict[str, Any] | None,
    ) -> Any:
        parts = [p for p in path_tail.split("?")[0].split("/") if p]
        if len(parts) == 2:  # /orders/{id}/notes
            if method.upper() == "GET":
                return list(self.order_notes.get(oid, []))
            if method.upper() == "POST":
                self._note_counter += 1
                row = dict(json or {})
                row["id"] = self._note_counter
                row.setdefault("customer_note", False)
                self.order_notes.setdefault(oid, []).append(row)
                return row
        if len(parts) == 3 and method.upper() == "DELETE":
            note_id = parts[2]
            self.order_notes[oid] = [
                n for n in self.order_notes.get(oid, []) if str(n.get("id")) != str(note_id)
            ]
            return {"deleted": True, "id": note_id}
        raise SecurityError(f"Unhandled mock order-notes URL: {method} notes")

    def _handle_refunds(
        self,
        method: str,
        oid: str,
        path_tail: str,
        json: dict[str, Any] | None,
    ) -> Any:
        parts = [p for p in path_tail.split("?")[0].split("/") if p]
        if len(parts) == 2 and method.upper() == "GET":
            return list(self.refunds.get(oid, []))
        if len(parts) == 2 and method.upper() == "POST":
            self._refund_counter += 1
            row = dict(json or {})
            row["id"] = self._refund_counter
            self.refunds.setdefault(oid, []).append(row)
            return row
        raise SecurityError(f"Unhandled mock refunds URL: {method}")

    def _handle_products(
        self,
        method: str,
        url: str,
        json: dict[str, Any] | None,
        params: dict[str, Any] | None,
    ) -> Any:
        clean_url = url.split("?")[0].rstrip("/")
        if clean_url.endswith("/products/attributes"):
            if method.upper() == "GET":
                return [dict(row) for row in self.product_attributes]
            raise SecurityError(f"Unhandled mock product attributes URL: {method} {url}")
        if clean_url.endswith("/products/categories"):
            if method.upper() == "GET":
                rows = list(self.categories.values())
                query = params or {}
                search = str(query.get("search") or "").strip().lower()
                if search:
                    rows = [
                        r
                        for r in rows
                        if search in str(r.get("name") or "").lower()
                        or search in str(r.get("slug") or "").lower()
                    ]
                per_page = int(query.get("per_page") or 50)
                page = int(query.get("page") or 1)
                start = (page - 1) * per_page
                return rows[start : start + per_page]
            raise SecurityError(f"Unhandled mock product categories URL: {method} {url}")
        if clean_url.endswith("/products"):
            if method.upper() == "GET":
                rows = list(self.products.values())
                params = params or {}
                slug_q = str(params.get("slug") or "").strip().lower()
                if slug_q:
                    rows = [
                        r
                        for r in rows
                        if str(r.get("slug") or "").strip().lower() == slug_q
                    ]
                cat_q = str(params.get("category") or "").strip()
                if cat_q:
                    rows = [
                        r
                        for r in rows
                        if any(
                            str(c.get("id")) == cat_q
                            for c in (r.get("categories") or [])
                            if isinstance(c, dict)
                        )
                    ]
                search = str(params.get("search") or "").lower()
                if search:
                    rows = [
                        r
                        for r in rows
                        if search in str(r.get("name", "")).lower()
                        or search in str(r.get("id", ""))
                    ]
                per_page = int(params.get("per_page") or 10)
                page = int(params.get("page") or 1)
                start = (page - 1) * per_page
                return rows[start : start + per_page]
            raise SecurityError(f"Unhandled mock products URL: {method} {url}")
        # /products/{id}[/variations|/...]
        pid = url.rstrip("/").split("/products/", 1)[-1].split("/")[0].split("?")[0]
        if "/variations" in url:
            if method.upper() == "GET":
                return []  # No variations in mock by default
            raise SecurityError(f"Unhandled mock variations URL: {method} {url}")
        if method.upper() == "GET":
            if pid not in self.products:
                raise SecurityError(f"WooCommerce API error 404: product {pid}")
            return self.products[pid]
        if method.upper() == "PUT":
            if pid not in self.products:
                raise SecurityError(f"WooCommerce API error 404: product {pid}")
            self.products[pid] = {**self.products[pid], **(json or {})}
            return self.products[pid]
        raise SecurityError(f"Unhandled mock products URL: {method} {url}")

    def _handle_simple_collection(
        self,
        method: str,
        url: str,
        store: dict[str, dict[str, Any]],
        json: dict[str, Any] | None,
        params: dict[str, Any] | None,
    ) -> Any:
        if url.rstrip("/").endswith("/customers") or url.rstrip("/").endswith("/coupons"):
            if method.upper() == "GET":
                return self._apply_list_params(list(store.values()), params)
            if method.upper() == "POST":
                row = dict(json or {})
                row.setdefault("id", 1000 + len(store) + 1)
                store[str(row["id"])] = row
                return row
        # /customers/{id} or /coupons/{id}
        cid = url.rstrip("/").split("/")[-1].split("?")[0]
        if method.upper() == "GET":
            if cid not in store:
                raise SecurityError(f"WooCommerce API error 404: {cid}")
            return store[cid]
        if method.upper() == "DELETE":
            if store.pop(cid, None):
                return {"deleted": True, "id": cid}
            raise SecurityError(f"WooCommerce API error 404: {cid}")
        raise SecurityError(f"Unhandled mock URL: {method} {url}")

    def _handle_webhooks(
        self,
        method: str,
        url: str,
        json: dict[str, Any] | None,
        params: dict[str, Any] | None,
    ) -> Any:
        if url.rstrip("/").endswith("/webhooks"):
            if method.upper() == "GET":
                return self._apply_list_params(list(self.webhooks.values()), params)
            if method.upper() == "POST":
                self._webhook_counter += 1
                row = dict(json or {})
                row["id"] = self._webhook_counter
                row.setdefault("status", "active")
                row.setdefault("delivery_url", "")
                self.webhooks[str(row["id"])] = row
                return row
        wid = url.rstrip("/").split("/webhooks/", 1)[-1].split("/")[0].split("?")[0]
        if method.upper() == "GET":
            if wid not in self.webhooks:
                raise SecurityError(f"WooCommerce API error 404: webhook {wid}")
            return self.webhooks[wid]
        if method.upper() == "DELETE":
            self.webhooks.pop(wid, None)
            return {"deleted": True, "id": wid}
        raise SecurityError(f"Unhandled mock webhooks URL: {method} {url}")

    def _handle_settings_group(self, method: str, url: str) -> list[dict[str, Any]]:
        if method.upper() != "GET":
            raise SecurityError(f"Unhandled mock settings URL: {method} {url}")
        clean_url = url.split("?")[0].rstrip("/")
        group_id = clean_url.rsplit("/settings/", 1)[-1].strip().lower()
        if group_id not in _SETTINGS_GROUPS:
            raise SecurityError(f"WooCommerce API error 404: settings group {group_id}")
        return [dict(row) for row in self.settings_groups.get(group_id, [])]

    def _handle_shipping_zones(self, method: str, url: str) -> list[dict[str, Any]]:
        if method.upper() != "GET":
            raise SecurityError(f"Unhandled mock shipping URL: {method} {url}")
        clean_url = url.split("?")[0].rstrip("/")
        if clean_url.endswith("/shipping/zones"):
            return [dict(row) for row in self.shipping_zones]
        tail = clean_url.split("/shipping/zones/", 1)[-1]
        parts = [p for p in tail.split("/") if p]
        if len(parts) == 2 and parts[1] == "methods":
            zid = parts[0]
            if not _ZONE_ID_RE.fullmatch(zid):
                raise SecurityError(f"Invalid shipping zone id: {zid!r}")
            return [dict(row) for row in self.shipping_zone_methods.get(zid, [])]
        raise SecurityError(f"Unhandled mock shipping URL: {method} {url}")


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


class WooCommerceClient:
    def __init__(
        self,
        *,
        base_url: str,
        consumer_key: str | None = None,
        consumer_secret: str | None = None,
        transport: HttpTransport | None = None,
        timeout: float = 30.0,
        domain: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.domain = domain
        dom_tag = str(domain or "").strip().lower().lstrip(".").rsplit(".", 1)[-1].upper()
        dom_key = get_env(f"WOO_CONSUMER_KEY_{dom_tag}", "") if dom_tag else ""
        dom_sec = get_env(f"WOO_CONSUMER_SECRET_{dom_tag}", "") if dom_tag else ""
        self.consumer_key = consumer_key or dom_key or get_env("WOO_CONSUMER_KEY", "")
        self.consumer_secret = consumer_secret or dom_sec or get_env("WOO_CONSUMER_SECRET", "")
        self.transport = transport or RequestsTransport(
            default_timeout=timeout, service_name="WooCommerce"
        )
        self.timeout = float(timeout)
        if getattr(self.transport, "requires_auth", True):
            if not self.consumer_key or not self.consumer_secret:
                raise SecurityError(
                    "WOO_CONSUMER_KEY and WOO_CONSUMER_SECRET are required"
                )

    def _auth(self) -> tuple[str, str] | None:
        if not getattr(self.transport, "requires_auth", True):
            return None
        return (self.consumer_key or "", self.consumer_secret or "")

    def _url(self, path: str) -> str:
        return urljoin(self.base_url + "/", path.lstrip("/"))

    # --- orders ---------------------------------------------------------- #

    def get_order(self, order_id: str | int) -> WooOrder:
        oid = validate_order_id(order_id)
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/orders/{oid}"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        if not isinstance(data, dict):
            raise SecurityError("WooCommerce API returned unexpected order payload")
        return self._to_order(data)

    def list_orders(
        self,
        *,
        per_page: int = 1,
        page: int = 1,
        status: str | None = None,
        search: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[WooOrder]:
        """List orders (single page). Use ``list_all_orders`` for full pagination."""
        params: dict[str, Any] = {
            "per_page": max(1, min(int(per_page), 100)),
            "page": max(1, int(page)),
        }
        if status:
            params["status"] = status
        if search:
            params["search"] = search
        if after:
            params["after"] = after
        if before:
            params["before"] = before
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/orders"),
            auth=self._auth(),
            params=params,
            timeout=self.timeout,
        )
        if not isinstance(data, list):
            return []
        return [self._to_order(row) for row in data if isinstance(row, dict)]

    def list_all_orders(
        self,
        *,
        per_page: int = 100,
        max_pages: int = 50,
        status: str | None = None,
        after: str | None = None,
        before: str | None = None,
        search: str | None = None,
    ) -> Iterator[WooOrder]:
        """Paginate through all orders (bounded by ``max_pages``)."""
        clamped_per_page = max(1, min(int(per_page), 100))
        pages = max(1, int(max_pages))
        for page in range(1, pages + 1):
            batch = self.list_orders(
                per_page=clamped_per_page,
                page=page,
                status=status,
                after=after,
                before=before,
                search=search,
            )
            if not batch:
                return
            for order in batch:
                yield order
            if len(batch) < clamped_per_page:
                return

    def find_orders_by_email(
        self,
        email: str,
        *,
        per_page: int = 5,
    ) -> list[WooOrder]:
        """Search recent orders by billing email (read-only).

        Woo REST: GET /orders?search=<email>&per_page=N. Live returns only
        orders whose billing.email matches exactly. No exact match returns [].
        """
        email_l = (email or "").strip().lower()
        if not email_l or "@" not in email_l:
            return []
        limit = max(1, min(int(per_page), 20))
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/orders"),
            auth=self._auth(),
            params={
                "search": email_l,
                "per_page": limit,
                "orderby": "date",
                "order": "desc",
            },
            timeout=self.timeout,
        )
        if not isinstance(data, list):
            data = []
        orders = [self._to_order(row) for row in data if isinstance(row, dict)]
        matched = [
            o
            for o in orders
            if (o.billing_email or "").strip().lower() == email_l
        ]
        if matched:
            return matched[:limit]
        if isinstance(self.transport, InMemoryWooTransport):
            all_orders = [
                self._to_order(row) for row in self.transport.orders.values()
            ]
            return [
                o
                for o in all_orders
                if (o.billing_email or "").strip().lower() == email_l
            ][:limit]
        return []

    def update_order_status(self, order_id: str | int, status: str) -> WooOrder:
        oid = validate_order_id(order_id)
        st = validate_order_status(status)
        data = self.transport.request(
            "PUT",
            self._url(f"/wp-json/wc/v3/orders/{oid}"),
            auth=self._auth(),
            json={"status": st},
            timeout=self.timeout,
        )
        return self._to_order(data)

    # --- shipment trackings (P0.1) --------------------------------------- #

    def list_shipment_trackings(self, order_id: str | int) -> list[ShipmentTracking]:
        """List shipment trackings via the dedicated Woo REST endpoint.

        Replaces the fragile meta_data heuristics in ``order_context``.
        Endpoint: GET /wp-json/wc/v3/orders/{id}/shipment-trackings
        """
        oid = validate_order_id(order_id)
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/orders/{oid}/shipment-trackings"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        if not isinstance(data, list):
            return []
        return [self._to_tracking(row) for row in data if isinstance(row, dict)]

    def add_shipment_tracking(
        self,
        order_id: str | int,
        *,
        tracking_number: str,
        carrier: str | None = None,
        tracking_link: str | None = None,
        date_shipped: str | None = None,
    ) -> ShipmentTracking:
        """Add a shipment tracking entry (POST /orders/{id}/shipment-trackings)."""
        oid = validate_order_id(order_id)
        payload: dict[str, Any] = {"tracking_number": tracking_number}
        if carrier:
            payload["tracking_provider"] = carrier
            payload["custom_tracking_provider"] = carrier
            payload["carrier"] = carrier
        if tracking_link:
            payload["tracking_link"] = tracking_link
        if date_shipped:
            payload["date_shipped"] = date_shipped
        data = self.transport.request(
            "POST",
            self._url(f"/wp-json/wc/v3/orders/{oid}/shipment-trackings"),
            auth=self._auth(),
            json=payload,
            timeout=self.timeout,
        )
        return self._to_tracking(data)

    def delete_shipment_tracking(
        self, order_id: str | int, tracking_id: str
    ) -> dict[str, Any]:
        oid = validate_order_id(order_id)
        tid = str(tracking_id or "").strip()
        if not _TRACKING_ID_RE.match(tid):
            raise SecurityError(f"Invalid tracking id: {tracking_id!r}")
        return self.transport.request(
            "DELETE",
            self._url(
                f"/wp-json/wc/v3/orders/{oid}/shipment-trackings/{tid}"
            ),
            auth=self._auth(),
            timeout=self.timeout,
        )

    # --- order notes / refunds ------------------------------------------- #

    def list_order_notes(
        self, order_id: str | int, *, per_page: int = 100, page: int = 1
    ) -> list[dict[str, Any]]:
        oid = validate_order_id(order_id)
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/orders/{oid}/notes"),
            auth=self._auth(),
            params={"per_page": max(1, min(int(per_page), 100)), "page": max(1, int(page))},
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    def add_order_note(
        self,
        order_id: str | int,
        note: str,
        *,
        customer_note: bool = False,
    ) -> dict[str, Any]:
        oid = validate_order_id(order_id)
        data = self.transport.request(
            "POST",
            self._url(f"/wp-json/wc/v3/orders/{oid}/notes"),
            auth=self._auth(),
            json={"note": note, "customer_note": bool(customer_note)},
            timeout=self.timeout,
        )
        return data if isinstance(data, dict) else {}

    def list_refunds(
        self, order_id: str | int, *, per_page: int = 100, page: int = 1
    ) -> list[dict[str, Any]]:
        oid = validate_order_id(order_id)
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/orders/{oid}/refunds"),
            auth=self._auth(),
            params={"per_page": max(1, min(int(per_page), 100)), "page": max(1, int(page))},
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    # --- products -------------------------------------------------------- #

    def get_product(self, product_id: str | int) -> dict[str, Any]:
        pid = validate_order_id(product_id)  # same digit rules
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/products/{pid}"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        if not isinstance(data, dict):
            raise SecurityError("WooCommerce API returned unexpected product payload")
        return data

    def list_products(
        self,
        *,
        per_page: int = 10,
        page: int = 1,
        search: str | None = None,
        status: str = "publish",
        slug: str | None = None,
        category: int | str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "per_page": max(1, min(int(per_page), 100)),
            "page": max(1, int(page)),
            "status": status,
        }
        if search:
            params["search"] = search
        if slug:
            params["slug"] = slug
        if category not in (None, ""):
            params["category"] = str(category)
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/products"),
            auth=self._auth(),
            params=params,
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    def find_category_id(self, slug_or_name: str) -> int | None:
        """Resolve a product category slug/name to its WooCommerce id (read-only)."""
        needle = str(slug_or_name or "").strip().strip("/").lower()
        if not needle:
            return None
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/products/categories"),
            auth=self._auth(),
            params={"search": needle, "per_page": 100},
            timeout=self.timeout,
        )
        rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        for row in rows:
            if str(row.get("slug") or "").lower() == needle:
                return int(row["id"]) if str(row.get("id") or "").isdigit() else None
        for row in rows:
            if str(row.get("name") or "").strip().lower() == needle:
                return int(row["id"]) if str(row.get("id") or "").isdigit() else None
        return None

    def list_all_products(
        self,
        *,
        per_page: int = 100,
        max_pages: int = 50,
        search: str | None = None,
        status: str = "publish",
    ) -> Iterator[dict[str, Any]]:
        """Paginate through all products (bounded by ``max_pages``)."""
        clamped_per_page = max(1, min(int(per_page), 100))
        pages = max(1, int(max_pages))
        for page in range(1, pages + 1):
            batch = self.list_products(
                per_page=clamped_per_page, page=page, search=search, status=status
            )
            if not batch:
                return
            for product in batch:
                yield product
            if len(batch) < clamped_per_page:
                return

    def update_product_description(
        self,
        product_id: str | int,
        *,
        description: str,
        short_description: str | None = None,
    ) -> dict[str, Any]:
        pid = validate_order_id(product_id)
        payload: dict[str, Any] = {
            "description": sanitize_text(str(description), max_len=8000),
        }
        if short_description is not None:
            payload["short_description"] = sanitize_text(str(short_description), max_len=1000)
        return self.transport.request(
            "PUT",
            self._url(f"/wp-json/wc/v3/products/{pid}"),
            auth=self._auth(),
            json=payload,
            timeout=self.timeout,
        )

    def update_product(
        self,
        product_id: str | int,
        fields: dict[str, Any],
        *,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """PUT an allowlisted set of product fields. Unknown keys are dropped."""
        pid = validate_order_id(product_id)
        payload: dict[str, Any] = {}
        for key, value in (fields or {}).items():
            if key not in _PRODUCT_WRITE_FIELDS:
                continue
            payload[key] = value
        explicit_manage_stock = payload.get("manage_stock") if "manage_stock" in payload else None
        if "name" in payload:
            payload["name"] = sanitize_text(str(payload["name"]), max_len=200)
        if "slug" in payload:
            clean_slug = re.sub(r"[^a-z0-9-]+", "-", str(payload["slug"]).strip().lower()).strip("-")[:120]
            if not clean_slug and not allow_empty:
                raise SecurityError("Invalid product slug")
            payload["slug"] = clean_slug
        if "description" in payload:
            max_desc = 32768 if allow_empty else 8000
            payload["description"] = sanitize_text(
                str(payload["description"]), max_len=max_desc, allow_empty=allow_empty
            )
        if "short_description" in payload:
            max_short = 4000 if allow_empty else 1000
            payload["short_description"] = sanitize_text(
                str(payload["short_description"]), max_len=max_short, allow_empty=allow_empty
            )
        if "regular_price" in payload:
            price = str(payload["regular_price"]).strip()
            if not (allow_empty and price == "") and not re.fullmatch(r"\d{1,8}(\.\d{1,2})?", price):
                raise SecurityError("Invalid product price")
            payload["regular_price"] = price
        if "stock_quantity" in payload:
            raw_qty = payload["stock_quantity"]
            if isinstance(raw_qty, bool):
                raise SecurityError("Invalid stock quantity")
            try:
                qty = int(raw_qty)
            except (TypeError, ValueError) as exc:
                raise SecurityError("Invalid stock quantity") from exc
            if qty < 0 or qty > 999999:
                raise SecurityError("Invalid stock quantity")
            payload["stock_quantity"] = qty
            payload["manage_stock"] = True
        if explicit_manage_stock is not None:
            payload["manage_stock"] = bool(explicit_manage_stock)
        if "stock_status" in payload:
            stock = str(payload["stock_status"]).strip().lower()
            if stock not in _STOCK_STATUSES:
                raise SecurityError("Invalid stock status")
            payload["stock_status"] = stock
        if "status" in payload:
            status = str(payload["status"]).strip().lower()
            if status not in _PRODUCT_STATUSES:
                raise SecurityError("Invalid product status")
            payload["status"] = status
        if not any(key in _PRODUCT_WRITE_FIELDS for key in payload):
            raise SecurityError("No allowed product fields")
        return self.transport.request(
            "PUT",
            self._url(f"/wp-json/wc/v3/products/{pid}"),
            auth=self._auth(),
            json=payload,
            timeout=self.timeout,
        )

    def list_product_variations(
        self, product_id: str | int, *, per_page: int = 100, page: int = 1
    ) -> list[dict[str, Any]]:
        pid = validate_order_id(product_id)
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/products/{pid}/variations"),
            auth=self._auth(),
            params={"per_page": max(1, min(int(per_page), 100)), "page": max(1, int(page))},
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    def list_product_categories(
        self,
        *,
        per_page: int = 50,
        page: int = 1,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """List WooCommerce product categories (/wc/v3/products/categories)."""
        params: dict[str, Any] = {
            "per_page": max(1, min(int(per_page), 100)),
            "page": max(1, int(page)),
        }
        if search:
            params["search"] = str(search).strip()
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/products/categories"),
            auth=self._auth(),
            params=params,
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def list_product_attributes(self) -> list[dict[str, Any]]:
        """List global WooCommerce product attributes (/wc/v3/products/attributes)."""
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/products/attributes"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    # --- settings / shipping / gateways / taxes (read-only) -------------- #

    def get_settings_group(self, group_id: str) -> list[dict[str, Any]]:
        """Fetch read-only WooCommerce settings for an allowlisted group."""
        clean = str(group_id or "").strip().lower()
        if clean not in _SETTINGS_GROUPS:
            raise SecurityError(
                f"Invalid WooCommerce settings group {group_id!r}. Allowed: {sorted(_SETTINGS_GROUPS)}"
            )
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/settings/{clean}"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def list_shipping_zones(self) -> list[dict[str, Any]]:
        """List WooCommerce shipping zones (/wc/v3/shipping/zones)."""
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/shipping/zones"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def list_shipping_zone_methods(self, zone_id: int | str) -> list[dict[str, Any]]:
        """List shipping methods configured for a shipping zone."""
        zid = str(zone_id if zone_id is not None else "").strip()
        if not _ZONE_ID_RE.fullmatch(zid):
            raise SecurityError(f"Invalid shipping zone id: {zone_id!r}")
        data = self.transport.request(
            "GET",
            self._url(f"/wp-json/wc/v3/shipping/zones/{zid}/methods"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def list_payment_gateways(self) -> list[dict[str, Any]]:
        """List WooCommerce payment gateways (/wc/v3/payment_gateways)."""
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/payment_gateways"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def list_tax_classes(self) -> list[dict[str, Any]]:
        """List WooCommerce tax classes (/wc/v3/taxes/classes)."""
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/taxes/classes"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    # --- customers / coupons / reports ----------------------------------- #

    def list_customers(
        self, *, per_page: int = 10, page: int = 1, search: str | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "per_page": max(1, min(int(per_page), 100)),
            "page": max(1, int(page)),
        }
        if search:
            params["search"] = search
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/customers"),
            auth=self._auth(),
            params=params,
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    def list_coupons(
        self, *, per_page: int = 10, page: int = 1
    ) -> list[dict[str, Any]]:
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/coupons"),
            auth=self._auth(),
            params={
                "per_page": max(1, min(int(per_page), 100)),
                "page": max(1, int(page)),
            },
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    def list_reports(self) -> list[dict[str, Any]]:
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/reports"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    # --- system status (P3.9 version detection) ------------------------- #

    def get_system_status(self) -> WooSystemStatus:
        """Fetch /wc/v3/system_status (requires auth). Used for version
        detection and plugin inventory."""
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/system_status"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        if not isinstance(data, dict):
            return WooSystemStatus(version=None, wordpress_version=None, raw=data)
        env = data.get("environment") or {}
        plugins = data.get("active_plugins") or []
        plugin_names: list[str] = []
        if isinstance(plugins, list):
            for p in plugins:
                if isinstance(p, dict):
                    name = p.get("name") or p.get("plugin")
                    if name:
                        plugin_names.append(str(name))
                elif isinstance(p, str):
                    plugin_names.append(p)
        wp_ver = str(env.get("wp_version") or "").strip()
        if wp_ver:
            woo_version = str(env.get("version") or data.get("version") or "").strip() or None
            wordpress_version = wp_ver
        else:
            woo_version = str(data.get("version") or "").strip() or None
            wordpress_version = str(env.get("version") or "").strip() or None
        return WooSystemStatus(
            version=woo_version,
            wordpress_version=wordpress_version,
            active_plugins=plugin_names,
            raw=data,
        )

    # --- webhooks management --------------------------------------------- #

    def list_webhooks(self, *, per_page: int = 100, page: int = 1) -> list[dict[str, Any]]:
        data = self.transport.request(
            "GET",
            self._url("/wp-json/wc/v3/webhooks"),
            auth=self._auth(),
            params={"per_page": max(1, min(int(per_page), 100)), "page": max(1, int(page))},
            timeout=self.timeout,
        )
        return data if isinstance(data, list) else []

    def create_webhook(
        self,
        *,
        topic: str,
        delivery_url: str,
        secret: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "topic": topic,
            "delivery_url": delivery_url,
            "status": "active",
        }
        if secret:
            payload["secret"] = secret
        if name:
            payload["name"] = name
        data = self.transport.request(
            "POST",
            self._url("/wp-json/wc/v3/webhooks"),
            auth=self._auth(),
            json=payload,
            timeout=self.timeout,
        )
        return data if isinstance(data, dict) else {}

    def delete_webhook(self, webhook_id: str | int) -> dict[str, Any]:
        wid = validate_order_id(webhook_id)
        data = self.transport.request(
            "DELETE",
            self._url(f"/wp-json/wc/v3/webhooks/{wid}"),
            auth=self._auth(),
            timeout=self.timeout,
        )
        return data if isinstance(data, dict) else {}

    # --- converters ------------------------------------------------------ #

    @staticmethod
    def _to_order(data: dict[str, Any]) -> WooOrder:
        billing = data.get("billing") or {}
        return WooOrder(
            id=str(data.get("id", "")),
            status=str(data.get("status", "")),
            currency=str(data.get("currency", "")),
            total=str(data.get("total", "")),
            billing_email=billing.get("email"),
            raw=data,
        )

    @staticmethod
    def _to_tracking(data: dict[str, Any]) -> ShipmentTracking:
        return ShipmentTracking(
            tracking_id=str(data.get("id") or data.get("tracking_id") or ""),
            tracking_number=str(data.get("tracking_number") or "") or None,
            carrier=(
                str(
                    data.get("tracking_provider")
                    or data.get("carrier")
                    or data.get("custom_tracking_provider")
                    or ""
                )
                or None
            ),
            link=str(data.get("tracking_link") or data.get("custom_tracking_link") or "") or None,
            date_shipped=str(data.get("date_shipped") or "") or None,
            raw=data,
        )


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #


def client_from_env(
    *,
    base_url: str | None = None,
    use_mock: bool | None = None,
    domain: str | None = None,
    timeout: float = 30.0,
) -> WooCommerceClient:
    """Build a WooCommerceClient from env.

    Multi-site (P0.2): when ``domain`` is given (e.g. ``"no"``, ``"se"``,
    ``"dk"``), the base URL is resolved via ``woo_base_url_for_domain`` —
    honoring ``WOO_BASE_URL_{DOMAIN}`` overrides then ``WOO_BASE_URL`` then
    the ``https://azom.{domain}`` convention.
    """
    mock = use_mock
    if mock is None:
        mock = os.environ.get("AZOM_USE_MOCK", "").lower() in {"1", "true", "yes"}
    if mock:
        return WooCommerceClient(
            base_url=base_url or "https://mock.local",
            transport=InMemoryWooTransport(),
            timeout=timeout,
            domain=domain,
        )
    # Live: resolve base_url with multi-site support
    if base_url is None:
        if domain:
            from ecom_ops.config import woo_base_url_for_domain

            base_url = woo_base_url_for_domain(domain)
        else:
            base_url = get_env("WOO_BASE_URL", "https://localhost") or "https://localhost"
    return WooCommerceClient(
        base_url=base_url,
        timeout=timeout,
        domain=domain,
    )


def woo_secret_env_name(site_id: str) -> str:
    """Return the per-site WooCommerce secret env var name (``WOO_SECRET_<SITE_ID_UPPER>``)."""
    clean = "".join(ch if ch.isalnum() else "_" for ch in str(site_id or "").upper()).strip("_")
    return f"WOO_SECRET_{clean}"


def woo_client_for_site(
    site: Any,
    *,
    use_mock: bool | None = None,
    fallback_to_env: bool = True,
    timeout: float = 30.0,
) -> WooCommerceClient | None:
    """Bind a per-site ``WooCommerceClient`` strictly to ``site.canonical_url``.

    Reads ``WOO_SECRET_<SITE_ID_UPPER>`` (``ck_...:cs_...``).
    CRITICAL: When ``site.environment == "staging"``, NEVER falls back to production
    ``WOO_CONSUMER_KEY_*`` or ``WOO_CONSUMER_KEY`` environment variables.
    """
    mock = use_mock
    if mock is None:
        mock = os.environ.get("AZOM_USE_MOCK", "1").strip().lower() not in {"0", "false", "no", "off"}
    if mock:
        return WooCommerceClient(
            base_url=str(getattr(site, "canonical_url", None) or "https://mock.local"),
            transport=InMemoryWooTransport(),
            timeout=timeout,
        )
    if site is None:
        return client_from_env(use_mock=False, timeout=timeout) if fallback_to_env else None
    site_id = str(getattr(site, "id", "") or "").strip()
    site_url = str(getattr(site, "canonical_url", "") or "").strip()
    site_env = str(getattr(site, "environment", "") or "").strip().lower()
    if not site_url:
        return None
    env_name = woo_secret_env_name(site_id)
    raw_secret = os.environ.get(env_name, "").strip()
    if raw_secret and ":" in raw_secret:
        ck, cs = raw_secret.split(":", 1)
        ck_clean = ck.strip()
        cs_clean = cs.strip()
        if ck_clean and cs_clean:
            return WooCommerceClient(
                base_url=site_url,
                consumer_key=ck_clean,
                consumer_secret=cs_clean,
                timeout=timeout,
            )
    # Fail-closed isolation: staging MUST NEVER fall back to production WOO_CONSUMER_KEY_* envs.
    if site_env == "staging" or not fallback_to_env:
        return None
    from urllib.parse import urlparse

    host = (urlparse(site_url).hostname or "").lower()
    tail = host.rsplit(".", 1)[-1] if "." in host else ""
    domain = tail if tail in {"no", "se", "dk", "fi"} else None
    return client_from_env(base_url=site_url, use_mock=False, domain=domain, timeout=timeout)
