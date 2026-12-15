"""Sandbox & headless-browser self-healing helpers for WooCommerce runtime audits.

Classifies transient headless browser/CDP failures (allowing at most ONE bounded
session restart) and repairs structurally malformed caller-supplied order
fixtures without altering intentional negative-test security/pricing flags.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from ecom_ops.wp_ops.woo_dev_engine import build_synthetic_order_fixture

_TRANSIENT_BROWSER_MARKERS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "cdp",
    "websocket",
    "brokenpipe",
    "broken pipe",
    "connectionreset",
    "connection reset",
    "connectionrefused",
    "session closed",
    "target closed",
    "chrome exited",
    "browser exited",
    "page.load",
)

_FIXTURE_NEGATIVE_MARKERS = ("invalid", "missing", "wrong", "failed", "mismatch")


def is_transient_browser_fault(exc_or_msg: Any) -> bool:
    """Return True when a headless browser failure looks transient and restartable."""
    if isinstance(exc_or_msg, BaseException):
        text = f"{type(exc_or_msg).__name__}: {exc_or_msg}".lower()
    else:
        text = str(exc_or_msg or "").lower()
    if any(tok in text for tok in ("realpiirefused", "browser_binary_missing", "unsupported", "invalidloopback")):
        return False
    return any(marker in text for marker in _TRANSIENT_BROWSER_MARKERS)


def classify_sandbox_runtime_fault(
    *,
    php_errors: list[Any] | None = None,
    browser_error: Any = None,
    fixture: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify sandbox infrastructure vs theme code vs corrupt fixture faults."""
    if browser_error is not None:
        transient = is_transient_browser_fault(browser_error)
        return {
            "fault_kind": "transient_browser" if transient else "browser_failure",
            "self_heal_action": "restart_headless_browser_once" if transient else "report_browser_unavailable",
            "retryable": transient,
            "detail": str(browser_error)[:180],
        }
    if isinstance(fixture, Mapping) and (
        not isinstance(fixture.get("line_items"), list)
        or (not fixture.get("currency") and not fixture.get("missing_order"))
    ):
        return {
            "fault_kind": "corrupt_order_fixture",
            "self_heal_action": "heal_synthetic_fixture_defaults",
            "retryable": True,
            "detail": "Syntetisk orderfixtur saknade strukturella fält.",
        }
    if php_errors:
        return {
            "fault_kind": "workspace_php_error",
            "self_heal_action": "diagnose_and_patch_php",
            "retryable": False,
            "detail": str(php_errors[0])[:180],
        }
    return {
        "fault_kind": "none",
        "self_heal_action": "none",
        "retryable": False,
        "detail": "",
    }


def heal_corrupt_order_fixture(
    fixture: Any,
    *,
    scenario: str = "paid_order",
    currency: str = "SEK",
    locale: str = "sv_SE",
) -> tuple[dict[str, Any], bool, list[str]]:
    """Repair missing structural fixture fields while preserving intentional negative flags.

    Never alters ``valid_order_key``, ``missing_order``, ``wrong_customer``,
    ``missing_image``, explicit numeric ``total`` mismatches, or denied scenarios.
    """
    repairs: list[str] = []
    if not isinstance(fixture, Mapping):
        base = build_synthetic_order_fixture(scenario or "paid_order", currency=currency, locale=locale)
        return base, True, ["rebuilt_non_mapping_fixture"]

    healed = copy.deepcopy(dict(fixture))
    base_defaults = build_synthetic_order_fixture(
        str(healed.get("scenario") or scenario or "paid_order"),
        currency=str(healed.get("currency") or currency or "SEK"),
        locale=str(healed.get("locale") or locale or "sv_SE"),
    )

    # Preserve intentional negative flags verbatim.
    is_intentional_negative = bool(
        healed.get("valid_order_key") is False
        or healed.get("missing_order")
        or healed.get("wrong_customer")
        or healed.get("missing_image")
        or any(m in str(healed.get("scenario") or "").lower() for m in _FIXTURE_NEGATIVE_MARKERS)
    )

    for key in ("order_id", "status", "currency", "locale", "order_key", "shipping_method"):
        val = healed.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            if key == "order_key" and is_intentional_negative:
                continue
            healed[key] = base_defaults[key]
            repairs.append(f"filled_{key}")

    if "is_paid" not in healed or not isinstance(healed.get("is_paid"), bool):
        healed["is_paid"] = str(healed.get("status") or "").lower() in {"processing", "completed"}
        repairs.append("normalized_is_paid")

    if not healed.get("missing_order"):
        raw_items = healed.get("line_items")
        if not isinstance(raw_items, list) or not raw_items:
            healed["line_items"] = list(base_defaults.get("line_items") or [])
            repairs.append("filled_line_items")
        else:
            fixed_items: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_items):
                if not isinstance(item, Mapping):
                    fixed_items.append(dict(base_defaults["line_items"][0]))
                    repairs.append(f"repaired_item_{idx}")
                    continue
                it_copy = dict(item)
                if not str(it_copy.get("name") or "").strip():
                    it_copy["name"] = str(base_defaults["line_items"][0].get("name") or "Product")
                    repairs.append(f"filled_item_name_{idx}")
                qty = it_copy.get("quantity")
                try:
                    qty_int = max(1, int(qty or 1))
                except (TypeError, ValueError):
                    qty_int = 1
                if qty != qty_int:
                    it_copy["quantity"] = qty_int
                    repairs.append(f"normalized_item_qty_{idx}")
                if not healed.get("missing_image") and not str(it_copy.get("image_url") or "").strip() and not it_copy.get("image_id"):
                    default_img = str(base_defaults["line_items"][0].get("image_url") or "")
                    if default_img:
                        it_copy["image_url"] = default_img
                        repairs.append(f"filled_item_image_{idx}")
                fixed_items.append(it_copy)
            healed["line_items"] = fixed_items

        # Only fill missing numeric totals; NEVER overwrite an existing total (preserves mismatch tests!).
        if "total" not in healed or healed["total"] is None:
            items_sum = sum(
                float(it.get("line_total") or it.get("unit_price") or 0.0)
                for it in (healed.get("line_items") or [])
                if isinstance(it, Mapping)
            )
            healed["total"] = round(
                items_sum - float(healed.get("discount_total") or 0.0) + float(healed.get("shipping_total") or 0.0),
                2,
            )
            repairs.append("filled_missing_total")

    return healed, bool(repairs), repairs
