"""Deterministic NOK -> DKK pricing conversion with psychological rounding & Omnibus guard."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

_VALID_ROUNDING = frozenset({"nearest_10_minus_1", "end_in_9", "end_in_99", "whole_kr", "none"})


@dataclass(frozen=True)
class LocalizedPriceResult:
    regular_price: str | None
    sale_price: str | None
    currency: str
    skipped_locked: tuple[str, ...]
    sale_stripped_by_omnibus: bool
    source_regular_nok: str | None
    source_sale_nok: str | None

    def to_woo_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.regular_price is not None and "regular_price" not in self.skipped_locked:
            out["regular_price"] = self.regular_price
        if "sale_price" not in self.skipped_locked:
            if self.sale_price is not None:
                out["sale_price"] = self.sale_price
            elif self.sale_stripped_by_omnibus:
                out["sale_price"] = ""
        return out


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    if not val.is_finite() or val < 0:
        return None
    return val


def apply_psychological_rounding(
    amount: Decimal,
    strategy: str = "nearest_10_minus_1",
) -> Decimal:
    """Apply deterministic Danish retail psychological rounding (*9 / *99 / whole kr)."""
    strat = str(strategy or "nearest_10_minus_1").strip().lower()
    if strat not in _VALID_ROUNDING:
        raise ValueError(f"Unsupported rounding strategy: {strategy!r}")
    if amount <= 0:
        return Decimal("0")
    if strat == "none":
        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole = amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if strat == "whole_kr":
        return whole
    if strat in {"nearest_10_minus_1", "end_in_9"}:
        if whole < 10:
            return whole
        # Round to nearest 10 then subtract 1 (e.g. 975 -> 979, 972 -> 969)
        tens = (whole / Decimal("10")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("10")
        rounded = tens - Decimal("1")
        return rounded if rounded > 0 else whole
    if strat == "end_in_99":
        if whole < 100:
            return apply_psychological_rounding(amount, "end_in_9")
        hundreds = (whole / Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("100")
        rounded = hundreds - Decimal("1")
        return rounded if rounded > 0 else whole
    return whole


def convert_nok_to_dkk(
    nok_amount: Any,
    *,
    fx_rate: float | Decimal = Decimal("0.65"),
    rounding: str = "nearest_10_minus_1",
) -> str | None:
    """Deterministically convert a NOK price to DKK (never LLM-computed)."""
    src = _parse_decimal(nok_amount)
    if src is None:
        return None
    rate = _parse_decimal(fx_rate)
    if rate is None or rate <= 0:
        raise ValueError(f"fx_rate must be a positive number, got {fx_rate!r}")
    if src == 0:
        return "0"
    raw_dkk = src * rate
    rounded = apply_psychological_rounding(raw_dkk, strategy=rounding)
    if rounded == rounded.to_integral_value():
        return str(int(rounded))
    return format(rounded.normalize(), "f")


def format_dkk_display(amount: Any) -> str:
    """Format DKK for Danish storefront copy using dot thousands separator (e.g. ``1.499 kr.``)."""
    val = _parse_decimal(amount)
    if val is None:
        return ""
    if val == val.to_integral_value():
        int_part = f"{int(val):,}".replace(",", ".")
        return f"{int_part} kr."
    quant = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, frac = format(quant, "f").split(".")
    whole_fmt = f"{int(whole):,}".replace(",", ".")
    return f"{whole_fmt},{frac} kr."


def localize_product_pricing(
    product: Mapping[str, Any],
    *,
    fx_rate: float | Decimal = Decimal("0.65"),
    rounding: str = "nearest_10_minus_1",
    clear_sale_on_launch: bool = True,
    price_table: Mapping[str, Mapping[str, Any]] | None = None,
    locked_fields: Set[str] | None = None,
) -> LocalizedPriceResult:
    """Compute DKK regular/sale prices with Omnibus launch guard and Day-2 lock respect.

    - ``locked_fields`` (e.g. ``{"regular_price", "sale_price"}`` from ``entity_map``)
      prevents automated runs from overwriting DK-owned prices.
    - ``clear_sale_on_launch=True`` strips cloned Norwegian ``sale_price`` values so
      ``azom.dk`` does not breach Danish Markedsføringsloven / EU Omnibus 30-day prior-price rules.
    - ``price_table`` (keyed by SKU or product id) takes precedence over FX conversion.
    """
    locks = {str(f).strip().lower() for f in (locked_fields or ())}
    skipped: list[str] = []

    sku = str(product.get("sku") or "").strip()
    pid = str(product.get("id") or "").strip()
    table_override = None
    if price_table:
        if sku and sku in price_table:
            table_override = price_table[sku]
        elif pid and pid in price_table:
            table_override = price_table[pid]

    src_reg_raw = product.get("regular_price")
    if src_reg_raw in (None, ""):
        src_reg_raw = product.get("price")
    src_sale_raw = product.get("sale_price")

    src_reg_str = str(src_reg_raw).strip() if src_reg_raw not in (None, "") else None
    src_sale_str = str(src_sale_raw).strip() if src_sale_raw not in (None, "") else None

    reg_dkk: str | None = None
    if "regular_price" in locks or "price" in locks:
        skipped.append("regular_price")
    elif table_override and table_override.get("regular_price") not in (None, ""):
        ov = _parse_decimal(table_override["regular_price"])
        if ov is not None:
            reg_dkk = str(int(ov)) if ov == ov.to_integral_value() else format(ov, "f")
    else:
        reg_dkk = convert_nok_to_dkk(src_reg_str, fx_rate=fx_rate, rounding=rounding)

    sale_dkk: str | None = None
    sale_stripped = False
    if "sale_price" in locks or "price" in locks:
        skipped.append("sale_price")
    elif table_override and table_override.get("sale_price") not in (None, ""):
        ov_sale = _parse_decimal(table_override["sale_price"])
        if ov_sale is not None:
            sale_dkk = (
                str(int(ov_sale)) if ov_sale == ov_sale.to_integral_value() else format(ov_sale, "f")
            )
    elif src_sale_str:
        if clear_sale_on_launch:
            sale_dkk = None
            sale_stripped = True
        else:
            sale_dkk = convert_nok_to_dkk(src_sale_str, fx_rate=fx_rate, rounding=rounding)
            # Enforce sale_price < regular_price invariant
            reg_d = _parse_decimal(reg_dkk)
            sale_d = _parse_decimal(sale_dkk)
            if reg_d is not None and sale_d is not None and sale_d >= reg_d:
                sale_dkk = None
                sale_stripped = True

    return LocalizedPriceResult(
        regular_price=reg_dkk,
        sale_price=sale_dkk,
        currency="DKK",
        skipped_locked=tuple(skipped),
        sale_stripped_by_omnibus=sale_stripped,
        source_regular_nok=src_reg_str,
        source_sale_nok=src_sale_str,
    )
