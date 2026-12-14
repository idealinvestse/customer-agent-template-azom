"""Strict commercial price, stock, currency, and conflict validation for WooCommerce edits."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

_COMMERCIAL_PRESERVE_DEFAULTS: tuple[str, ...] = (
    "regular_price",
    "sale_price",
    "stock_quantity",
    "stock_status",
    "sku",
    "status",
)

_CURRENCY_SYMBOL_TO_ISO: dict[str, str] = {
    "€": "EUR",
    "eur": "EUR",
    "$": "USD",
    "usd": "USD",
    "£": "GBP",
    "gbp": "GBP",
    "nok": "NOK",
    "sek": "SEK",
    "dkk": "DKK",
}

_NORDIC_KR_CURRENCIES = frozenset({"NOK", "SEK", "DKK"})

_PLAIN_INT_RE = re.compile(r"^\d+$")
_DOT_DEC_RE = re.compile(r"^\d+\.\d{1,2}$")
_COMMA_DEC_RE = re.compile(r"^\d+,\d{1,2}$")
_SPACE_GROUP_RE = re.compile(r"^\d{1,3}(?: \d{3})+(?:,\d{1,2})?$")
_EU_GROUP_DEC_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+,\d{1,2}$")
_US_GROUP_DEC_RE = re.compile(r"^\d{1,3}(?:,\d{3})+\.\d{1,2}$")
_AMBIGUOUS_THREE_DEC_RE = re.compile(r"^\d+[.,]\d{3}$")

_CURRENCY_EDGE_RE = re.compile(
    r"^(?:(?P<lead_cur>NOK|SEK|DKK|EUR|USD|GBP|kr|€|\$|£)\s*)?"
    r"(?P<body>.+?)"
    r"(?:\s*(?P<trail_cur>NOK|SEK|DKK|EUR|USD|GBP|kr|:-|€|\$|£))?$",
    re.IGNORECASE,
)


class CommercialValidationError(ValueError):
    """Structured fail-closed error for invalid WooCommerce prices, stock, or conflicts."""

    def __init__(
        self,
        error_class: str,
        message: str,
        *,
        field: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.field = field
        self.details = dict(details or {})


def _decimal_to_woo_str(value: Decimal, *, force_two_decimals: bool) -> str:
    if force_two_decimals:
        return f"{value.quantize(Decimal('0.01'))}"
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value.quantize(Decimal('0.01'))}"


def format_nordic_amount(value: Decimal, currency: str = "") -> str:
    """Format Decimal amount with Nordic thousands spaces and comma decimals for human previews."""
    quant = value.quantize(Decimal("0.01"))
    sign = "-" if quant < 0 else ""
    abs_val = abs(quant)
    whole, frac = f"{abs_val:.2f}".split(".", 1)
    groups: list[str] = []
    while whole:
        groups.append(whole[-3:])
        whole = whole[:-3]
    whole_fmt = " ".join(reversed(groups)) or "0"
    cur = str(currency or "").strip().upper()
    suffix = f" {cur}" if cur else ""
    return f"{sign}{whole_fmt},{frac}{suffix}"


def _extract_currency_and_number(raw: str, *, site_currency: str, field_name: str) -> str:
    cleaned = str(raw).replace("\u00a0", " ").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    # Strip trailing ",-" (common Nordic price notation e.g. "1290,-" or "1 290,- kr")
    cleaned = re.sub(r",-\s*(?=(?:NOK|SEK|DKK|EUR|USD|GBP|kr)?$)", "", cleaned, flags=re.IGNORECASE).strip()

    expected_cur = str(site_currency or "").strip().upper()
    body = cleaned
    seen_tokens: list[str] = []
    # Peel up to one leading and one trailing currency marker cleanly.
    m = _CURRENCY_EDGE_RE.fullmatch(cleaned)
    if m:
        body = (m.group("body") or "").strip()
        for tok in (m.group("lead_cur"), m.group("trail_cur")):
            if tok:
                seen_tokens.append(tok.strip())
    if len(seen_tokens) > 1:
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Fältet '{field_name}' har dubbla valutasymboler ({raw!r}).",
            field=field_name,
        )

    if seen_tokens:
        tok_low = seen_tokens[0].lower()
        if tok_low in {"kr", ":-"}:
            if expected_cur and expected_cur not in _NORDIC_KR_CURRENCIES:
                raise CommercialValidationError(
                    "CurrencyMismatch",
                    f"Valutan '{seen_tokens[0]}' i '{field_name}' matchar inte butikens valuta ({expected_cur}).",
                    field=field_name,
                )
        else:
            iso = _CURRENCY_SYMBOL_TO_ISO.get(tok_low, tok_low.upper())
            if expected_cur and iso != expected_cur:
                raise CommercialValidationError(
                    "CurrencyMismatch",
                    f"Valutan '{iso}' i '{field_name}' matchar inte butikens valuta ({expected_cur}).",
                    field=field_name,
                )
            if not expected_cur and iso not in _NORDIC_KR_CURRENCIES:
                raise CommercialValidationError(
                    "CurrencyMismatch",
                    f"Främmande valuta '{iso}' i '{field_name}' kräver uttrycklig sajtvaluta.",
                    field=field_name,
                )
    return body


def parse_commercial_price(
    raw: Any,
    *,
    field_name: str = "regular_price",
    currency: str = "",
    allow_empty: bool = False,
    allow_zero: bool = False,
) -> tuple[Decimal | None, str]:
    """Parse and strictly validate a WooCommerce commercial price value."""
    if isinstance(raw, bool):
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Fältet '{field_name}' får inte vara boolean.",
            field=field_name,
        )
    if isinstance(raw, float) and (math.isnan(raw) or math.isinf(raw)):
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Fältet '{field_name}' innehåller NaN/oändligt värde.",
            field=field_name,
        )
    if raw is None:
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Fältet '{field_name}' saknar värde.",
            field=field_name,
        )

    raw_text = str(raw).replace("\u00a0", " ").strip()
    if raw_text == "":
        if allow_empty:
            return None, ""
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Fältet '{field_name}' får inte vara tomt.",
            field=field_name,
        )

    body = _extract_currency_and_number(raw_text, site_currency=currency, field_name=field_name)
    if not body:
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Fältet '{field_name}' saknar numeriskt belopp ({raw!r}).",
            field=field_name,
        )

    if body.startswith("-") or body.startswith("−") or body.startswith("+"):
        if body.startswith("-") or body.startswith("−"):
            raise CommercialValidationError(
                "NegativePriceRefused",
                f"Negativt pris i '{field_name}' ({raw!r}) är inte tillåtet.",
                field=field_name,
            )
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Ogiltigt tecken i pris '{field_name}' ({raw!r}).",
            field=field_name,
        )

    force_two = False
    num_str = ""
    if _PLAIN_INT_RE.fullmatch(body):
        num_str = body
    elif _DOT_DEC_RE.fullmatch(body):
        num_str = body
        force_two = True
    elif _COMMA_DEC_RE.fullmatch(body):
        num_str = body.replace(",", ".")
        force_two = True
    elif _SPACE_GROUP_RE.fullmatch(body):
        compact = body.replace(" ", "")
        if "," in compact:
            num_str = compact.replace(",", ".")
            force_two = True
        else:
            num_str = compact
    elif _EU_GROUP_DEC_RE.fullmatch(body):
        num_str = body.replace(".", "").replace(",", ".")
        force_two = True
    elif _US_GROUP_DEC_RE.fullmatch(body):
        num_str = body.replace(",", "")
        force_two = True
    elif _AMBIGUOUS_THREE_DEC_RE.fullmatch(body):
        raise CommercialValidationError(
            "AmbiguousPriceFormat",
            (
                f"Tvetydigt prisformat i '{field_name}' ({raw!r}): använd punkt/komma med två "
                "decimaler (t.ex. '1299.00' eller '1.299,00') eller rent heltal ('1299')."
            ),
            field=field_name,
        )
    else:
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Ogiltigt prisformat i '{field_name}': {raw!r}.",
            field=field_name,
        )

    try:
        dec = Decimal(num_str)
    except InvalidOperation as exc:
        raise CommercialValidationError(
            "InvalidPriceFormat",
            f"Kunde inte tolka pris '{field_name}': {raw!r}.",
            field=field_name,
        ) from exc

    if dec < Decimal("0"):
        raise CommercialValidationError(
            "NegativePriceRefused",
            f"Negativt pris i '{field_name}' ({raw!r}) är inte tillåtet.",
            field=field_name,
        )
    if dec == Decimal("0") and not allow_zero:
        raise CommercialValidationError(
            "ZeroPriceRefused",
            f"Nollpris (0) i '{field_name}' kräver uttrycklig flagga allow_zero_price=true.",
            field=field_name,
        )
    if dec > Decimal("9999999.99"):
        raise CommercialValidationError(
            "PriceOutOfRange",
            f"Pris i '{field_name}' överskrider tillåtet maxbelopp (9 999 999,99).",
            field=field_name,
        )

    return dec, _decimal_to_woo_str(dec, force_two_decimals=force_two)


def parse_stock_quantity(raw: Any, *, field_name: str = "stock_quantity") -> int:
    """Strictly parse non-negative integer stock_quantity (never truncate floats or bools)."""
    if isinstance(raw, bool):
        raise CommercialValidationError(
            "InvalidStockQuantity",
            "stock_quantity får inte vara boolean.",
            field=field_name,
        )
    if isinstance(raw, int):
        qty = raw
    elif isinstance(raw, float):
        raise CommercialValidationError(
            "InvalidStockQuantity",
            f"stock_quantity måste vara ett heltal utan decimaler (fick {raw!r}).",
            field=field_name,
        )
    elif isinstance(raw, str):
        text = raw.strip()
        if not _PLAIN_INT_RE.fullmatch(text):
            raise CommercialValidationError(
                "InvalidStockQuantity",
                f"stock_quantity måste vara ett icke-negativt heltal (fick {raw!r}).",
                field=field_name,
            )
        qty = int(text)
    else:
        raise CommercialValidationError(
            "InvalidStockQuantity",
            f"stock_quantity måste vara ett heltal (fick {type(raw).__name__}).",
            field=field_name,
        )
    if qty < 0 or qty > 999999:
        raise CommercialValidationError(
            "InvalidStockQuantity",
            f"stock_quantity ({qty}) ligger utanför tillåtet intervall 0–999999.",
            field=field_name,
        )
    return qty


def validate_price_pair(regular_price: Decimal | None, sale_price: Decimal | None) -> None:
    """Ensure sale_price is strictly lower than regular_price whenever both are active."""
    if regular_price is None or sale_price is None:
        return
    if sale_price >= regular_price:
        raise CommercialValidationError(
            "SalePriceExceedsRegularPrice",
            (
                f"Kampanjpriset ({sale_price}) måste vara lägre än ordinarie pris ({regular_price})."
            ),
            field="sale_price",
        )


def _safe_existing_decimal(raw: Any) -> Decimal | None:
    text = str(raw or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        val = Decimal(text)
        return val if val >= 0 else None
    except InvalidOperation:
        return None


def validate_commercial_change(
    *,
    before_product: Mapping[str, Any],
    proposed_fields: Mapping[str, Any],
    currency: str = "",
    allow_zero_price: bool = False,
    confirm_large_price_change: bool = False,
    drop_confirm_pct: Decimal = Decimal("40"),
    hike_confirm_pct: Decimal = Decimal("100"),
    warn_pct: Decimal = Decimal("20"),
) -> dict[str, Any]:
    """Validate commercial price/stock updates together against current product state and compute diff."""
    reg_dec: Decimal | None = None
    reg_str: str | None = None
    sale_dec: Decimal | None = None
    sale_str: str | None = None
    sale_cleared = False

    if "regular_price" in proposed_fields:
        reg_dec, reg_str = parse_commercial_price(
            proposed_fields["regular_price"],
            field_name="regular_price",
            currency=currency,
            allow_empty=False,
            allow_zero=allow_zero_price,
        )
    if "sale_price" in proposed_fields:
        raw_sale = proposed_fields["sale_price"]
        if isinstance(raw_sale, str) and raw_sale.strip() == "":
            sale_dec, sale_str, sale_cleared = None, "", True
        else:
            sale_dec, sale_str = parse_commercial_price(
                raw_sale,
                field_name="sale_price",
                currency=currency,
                allow_empty=False,
                allow_zero=allow_zero_price,
            )

    prev_reg = _safe_existing_decimal(before_product.get("regular_price"))
    prev_sale = _safe_existing_decimal(before_product.get("sale_price"))

    effective_reg = reg_dec if reg_dec is not None else prev_reg
    effective_sale = None if sale_cleared else (sale_dec if sale_dec is not None else prev_sale)
    validate_price_pair(effective_reg, effective_sale)

    if "stock_quantity" in proposed_fields:
        parse_stock_quantity(proposed_fields["stock_quantity"])

    cur = str(currency or "").strip().upper()
    deltas: dict[str, dict[str, Any]] = {}
    large_warning = False
    requires_confirm = False

    for fname, before_d, after_d, after_s in (
        ("regular_price", prev_reg, reg_dec, reg_str),
        ("sale_price", prev_sale, sale_dec, sale_str),
    ):
        if fname not in proposed_fields:
            continue
        if fname == "sale_price" and sale_cleared:
            deltas[fname] = {
                "before": str(before_d) if before_d is not None else "",
                "after": "",
                "cleared": True,
                "delta": None,
                "delta_pct": None,
                "currency": cur,
            }
            continue
        if after_d is None:
            continue
        delta_val: Decimal | None = (after_d - before_d) if before_d is not None else None
        pct_val: Decimal | None = None
        if before_d is not None and before_d > Decimal("0") and delta_val is not None:
            pct_val = ((delta_val / before_d) * Decimal("100")).quantize(Decimal("0.01"))
            if abs(pct_val) >= warn_pct:
                large_warning = True
            if pct_val <= -drop_confirm_pct or pct_val >= hike_confirm_pct:
                requires_confirm = True
        deltas[fname] = {
            "before": str(before_d) if before_d is not None else "",
            "before_formatted": format_nordic_amount(before_d) if before_d is not None else "-",
            "after": after_s or str(after_d),
            "after_formatted": format_nordic_amount(after_d),
            "delta": str(delta_val) if delta_val is not None else None,
            "delta_formatted": (
                f"{'+' if delta_val > 0 else '−'}{format_nordic_amount(abs(delta_val), cur)}"
                if delta_val is not None and delta_val != 0
                else ("0,00" + (f" {cur}" if cur else ""))
            )
            if delta_val is not None
            else None,
            "delta_pct": float(pct_val) if pct_val is not None else None,
            "delta_pct_formatted": (
                f"{'+' if pct_val > 0 else '−'}{str(abs(pct_val)).replace('.', ',')} %"
                if pct_val is not None and pct_val != 0
                else ("0,00 %" if pct_val is not None else "")
            ),
            "currency": cur,
        }

    return {
        "currency": cur,
        "regular_price": reg_str,
        "sale_price": sale_str,
        "deltas": deltas,
        "large_price_change_warning": large_warning,
        "requires_large_price_confirmation": bool(requires_confirm and not confirm_large_price_change),
    }


def _target_group_key(spec: Mapping[str, Any], index: int) -> str:
    pid = spec.get("product_id")
    if pid is not None and not isinstance(pid, bool) and str(pid).strip():
        return f"id:{str(pid).strip()}"
    sku = str(spec.get("sku") or "").strip().lower()
    if sku:
        return f"sku:{sku}"
    ppath = str(spec.get("product_path") or "").strip().rstrip("/").lower()
    if ppath:
        return f"path:{ppath}"
    return f"idx:{index}"


def deduplicate_and_check_product_specs(specs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reject conflicting edits for the same product and merge compatible field-disjoint edits (P2-3)."""
    by_target: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, spec in enumerate(specs):
        key = _target_group_key(spec, idx)
        if key not in by_target:
            copied = {
                **dict(spec),
                "fields": dict(spec.get("fields") or {}),
            }
            by_target[key] = copied
            order.append(key)
            continue

        existing = by_target[key]
        # Verify compatible identity hints on duplicate blocks for the same target.
        for id_key in ("sku", "expected_slug", "expected_name", "expected_before_sha256", "product_path"):
            cur_val = str(existing.get(id_key) or "").strip()
            new_val = str(spec.get(id_key) or "").strip()
            if cur_val and new_val and cur_val.lower() != new_val.lower():
                raise CommercialValidationError(
                    "ConflictingProductEdits",
                    (
                        f"Motstridiga identitetskrav i product_edits.json för {key}: "
                        f"'{id_key}' har både {cur_val!r} och {new_val!r}."
                    ),
                    field=id_key,
                )
            if not cur_val and new_val:
                existing[id_key] = new_val

        existing["allow_zero_price"] = bool(existing.get("allow_zero_price") or spec.get("allow_zero_price"))
        existing["confirm_large_price_change"] = bool(
            existing.get("confirm_large_price_change") or spec.get("confirm_large_price_change")
        )

        cur_fields = existing["fields"]
        for fname, fval in (spec.get("fields") or {}).items():
            if fname in cur_fields and cur_fields[fname] != fval:
                raise CommercialValidationError(
                    "ConflictingProductEdits",
                    (
                        f"Duplicerad och motstridig ändring i product_edits.json för {key}: "
                        f"fältet '{fname}' har både {cur_fields[fname]!r} och {fval!r}."
                    ),
                    field=fname,
                )
            cur_fields[fname] = fval
    return [by_target[k] for k in order]


def canonical_product_fields_subset(
    product: Mapping[str, Any],
    field_keys: Sequence[str],
) -> dict[str, Any]:
    """Build deterministic value-normalized subset matching Bridge PHP canonical hash serialization."""
    out: dict[str, Any] = {}
    for key in sorted({str(k) for k in field_keys}):
        val = product.get(key)
        if key == "stock_quantity":
            if val is None or val == "":
                out[key] = None
            elif isinstance(val, bool):
                out[key] = int(val)
            else:
                try:
                    out[key] = int(val)
                except (TypeError, ValueError):
                    out[key] = str(val)
        else:
            out[key] = "" if val is None else str(val)
    return out


def canonical_product_fields_sha256(
    product_or_subset: Mapping[str, Any],
    field_keys: Sequence[str] | None = None,
) -> str:
    """Compute SHA-256 over canonicalized WooCommerce fields (identical to PHP Bridge CAS hash)."""
    keys = list(field_keys) if field_keys is not None else sorted(str(k) for k in product_or_subset.keys())
    subset = canonical_product_fields_subset(product_or_subset, keys)
    encoded = json.dumps(subset, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def default_preserved_product_fields(changed_fields: Sequence[str]) -> tuple[str, ...]:
    """Return WooCommerce product fields that must stay untouched when not in ``changed_fields``."""
    changed = {str(f).strip() for f in changed_fields}
    return tuple(f for f in _COMMERCIAL_PRESERVE_DEFAULTS if f not in changed)


def build_product_diff_preview_lines(
    *,
    product_id: str,
    product_name: str,
    before_product: Mapping[str, Any],
    price_diff: Mapping[str, Any] | None,
    fields: Sequence[str],
) -> list[str]:
    """Build explicit before/after approval lines for Telegram and review UI (Codex P0.1 UX)."""
    deltas = (price_diff or {}).get("deltas") if isinstance(price_diff, Mapping) else {}
    cur = str((price_diff or {}).get("currency") or "").strip().upper()
    reg_d = deltas.get("regular_price") if isinstance(deltas, Mapping) else None
    sale_d = deltas.get("sale_price") if isinstance(deltas, Mapping) else None

    header = f"Prisändring – {product_name}" if (reg_d or sale_d) else f"Produktändring – {product_name}"
    lines = [
        f"{header} (Produkt #{product_id}" + (f" · {cur}" if cur else "") + ")",
    ]
    if isinstance(reg_d, Mapping):
        lines.append(f"Nuvarande ordinarie pris: {reg_d.get('before_formatted') or '-'}")
        lines.append(f"Nytt ordinarie pris: {reg_d.get('after_formatted') or '-'}")
        if reg_d.get("delta_formatted") is not None:
            pct = reg_d.get("delta_pct_formatted")
            pct_part = f" ({pct})" if pct else ""
            lines.append(f"Förändring: {reg_d['delta_formatted']}{pct_part}")
    if isinstance(sale_d, Mapping):
        if sale_d.get("cleared"):
            lines.append(f"Kampanjpris: {sale_d.get('before') or '-'} → rensat")
        else:
            lines.append(
                f"Kampanjpris: {sale_d.get('before_formatted') or '-'} → {sale_d.get('after_formatted') or '-'}"
            )
    elif "regular_price" in (deltas or {}):
        lines.append("Kampanjpris: oförändrat")

    preserved = default_preserved_product_fields(fields)
    if preserved and "regular_price" not in fields and "stock_quantity" not in fields:
        cur_p = str(before_product.get("regular_price") or "-")
        cur_q = before_product.get("stock_quantity")
        q_txt = str(cur_q) if cur_q is not None else "-"
        lines.append(f"Bevaras oförändrat: pris={cur_p}, lager={q_txt}")
    return lines


__all__ = [
    "CommercialValidationError",
    "build_product_diff_preview_lines",
    "canonical_product_fields_sha256",
    "canonical_product_fields_subset",
    "deduplicate_and_check_product_specs",
    "default_preserved_product_fields",
    "format_nordic_amount",
    "parse_commercial_price",
    "parse_stock_quantity",
    "validate_commercial_change",
    "validate_price_pair",
]
