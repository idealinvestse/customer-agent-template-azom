"""Durable, canonicalized, SHA-256-bound MissionContract for WP & WooCommerce tasks.

Separates requested user outcomes from editable theme files and volatile chat
transcripts. Every contracted requirement maps to a registered verifiable criterion,
a named human review, or ``unsupported_blocked``. Untrusted tool outputs, page
contents, and model retries can never delete or weaken a requirement.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ecom_ops.integrations.wp.process_env import utc_now_iso
from ecom_ops.wp_ops.change_impact import ChangeImpactReport
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.pii import contains_real_pii, detect_pii_kinds

MISSION_CONTRACT_SCHEMA_VERSION = 1
MISSION_POLICY_VERSION = "round13.v1"

_CONTROL_TAG_RE = re.compile(r"<\s*/?\s*(?:tool_calls?|clarify|quick_replies)\b[^>]*>", re.I)
_EMAIL_REDACT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")
_ORDER_KEY_RE = re.compile(r"\bwc_order_[A-Za-z0-9_]+\b", re.I)
_SKU_ID_RE = re.compile(r"\b(?:sku[-_:\s]*([A-Za-z0-9_-]{2,32})|produkt(?:_?id)?\s*#?\s*(\d{1,10})|#(\d{2,10}))\b", re.I)
_SUPPORTED_LOCALES = frozenset(
    {"sv", "sv_SE", "nb", "nb_NO", "nn", "da", "da_DK", "fi", "fi_FI", "en", "en_US"}
)
_SUPPORTED_CURRENCIES = frozenset({"SEK", "NOK", "DKK", "EUR", "USD"})
_CURRENCY_SOURCES = frozenset({"woo_observed", "site_inferred", "user_specified", "default"})
_DYNAMIC_WOO_TARGET_TYPES = frozenset({"thankyou_page", "checkout", "cart", "single_product"})
_DYNAMIC_WOO_HOOK_RE = re.compile(
    r"\bwoocommerce_(?:thankyou|checkout_|before_cart|after_cart|single_product_summary|order_details_)\w*\b|\bwc_get_order\s*\(",
    re.I,
)

# Every supported mission requirement maps to a registered verification criterion
# or named human review (never arbitrary unverified prose).
MISSION_REQUIREMENT_CATALOG: dict[str, dict[str, str]] = {
    "order_items_and_quantities": {
        "label_sv": "Visa köpta produkter och antal per orderrad",
        "profile": "thankyou_page",
        "criterion": "purchase_flow_runtime_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "order_prices_and_totals": {
        "label_sv": "Visa enhetspriser, radpriser, delsumma och totalsumma i butikens valuta",
        "profile": "thankyou_page",
        "criterion": "order_pricing_and_totals_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "order_discount_tax_shipping_breakdown": {
        "label_sv": "Visa moms, frakt och rabattuppdelning korrekt på orderbekräftelsen",
        "profile": "thankyou_page",
        "criterion": "order_pricing_and_totals_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "product_images_displayed": {
        "label_sv": "Visa produktbilder/tumnaglar med fallback när bild saknas",
        "profile": "thankyou_page",
        "criterion": "order_product_images_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "multi_order_product_isolation": {
        "label_sv": "Verifiera att två olika ordrar visar separata produkter och summor utan läcka",
        "profile": "thankyou_page",
        "criterion": "order_pricing_and_totals_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "delivery_estimate_displayed": {
        "label_sv": "Visa beräknad leveranstid för ordern",
        "profile": "thankyou_page",
        "criterion": "order_confirmation_sections",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "per_product_installation_guides": {
        "label_sv": "Visa rätt installations-/monteringsguide per köpt produkt",
        "profile": "thankyou_page",
        "criterion": "dynamic_guides_and_accessories",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "relevant_accessories_upsell": {
        "label_sv": "Visa relevanta tillbehör kopplade till orderns produkter",
        "profile": "thankyou_page",
        "criterion": "dynamic_guides_and_accessories",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "support_contact_cta": {
        "label_sv": "Visa kontakt-/supportknapp på sidan",
        "profile": "thankyou_page",
        "criterion": "order_confirmation_sections",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "order_status_error_isolation": {
        "label_sv": "Isolera obetalda, misslyckade och ogiltiga ordernycklar utan ordermutation",
        "profile": "thankyou_page",
        "criterion": "zero_order_mutations",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "preserve_site_header": {
        "label_sv": "Behåll butikens sidhuvud oförändrat",
        "profile": "thankyou_page",
        "criterion": "visual_regression_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "responsive_layout_verified": {
        "label_sv": "Responsiv layoutverifiering över mobil, surfplatta och dator",
        "profile": "global_theme",
        "criterion": "browser_responsive_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "theme_styling_customization": {
        "label_sv": "Statisk CSS-/temavalidering av stiljusteringar",
        "profile": "css_only",
        "criterion": "static_checks_clean",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "cart_item_quantity_and_totals": {
        "label_sv": "Varukorgens artiklar, antalsändring och summaberäkning fungerar",
        "profile": "cart",
        "criterion": "cart_flow_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "cart_coupon_shipping_tax_math": {
        "label_sv": "Kupongrabatt, frakt och moms beräknas korrekt i varukorgen",
        "profile": "cart",
        "criterion": "cart_flow_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "checkout_field_validation": {
        "label_sv": "Kassans obligatoriska fält och valideringskrokar fungerar",
        "profile": "checkout",
        "criterion": "checkout_flow_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "checkout_shipping_payment_totals": {
        "label_sv": "Frakt- och betalningsval samt felhantering i kassan fungerar",
        "profile": "checkout",
        "criterion": "checkout_flow_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "single_product_targeted_change": {
        "label_sv": "Produktsidans köp-/variantfunktioner fungerar för vald produkt",
        "profile": "single_product",
        "criterion": "product_runtime_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "control_product_unchanged": {
        "label_sv": "Orelaterad kontrollprodukt förblir opåverkad",
        "profile": "single_product",
        "criterion": "change_scope_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "content_page_draft_verified": {
        "label_sv": "Fristående sidutkast valideras utan skadlig skriptkod",
        "profile": "landing_page",
        "criterion": "page_draft_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "catalog_product_fields_verified": {
        "label_sv": "Kommersiella produktfält (pris/lager/Omnibus) valideras",
        "profile": "product_catalog",
        "criterion": "product_catalog_fields_verified",
        "verification_method": "verifiable_criterion",
        "earliest_phase": "sandbox",
    },
    "brand_copy_tone_signoff": {
        "label_sv": "Mänsklig granskning av ton och varumärkestext",
        "profile": "global_theme",
        "criterion": "brand_copy_tone_review",
        "verification_method": "human_review",
        "earliest_phase": "pre_staging",
    },
    "legal_compliance_signoff": {
        "label_sv": "Mänsklig granskning av juridisk text och villkor",
        "profile": "global_theme",
        "criterion": "legal_compliance_human_review",
        "verification_method": "human_review",
        "earliest_phase": "pre_staging",
    },
    "staging_visual_signoff": {
        "label_sv": "Mänskligt visuellt designgodkännande på staging",
        "profile": "global_theme",
        "criterion": "visual_design_human_signoff",
        "verification_method": "human_review",
        "earliest_phase": "staging",
    },
    "live_payment_gateway_check": {
        "label_sv": "Manuell kontroll av betalgateway efter driftsättning",
        "profile": "checkout",
        "criterion": "live_payment_gateway_manual_check",
        "verification_method": "human_review",
        "earliest_phase": "post_production",
    },
    "unsupported_live_payment_charge": {
        "label_sv": "Blockerad: skarp kort-/betalningsdebitering stöds inte av sandlådan",
        "profile": "checkout",
        "criterion": "",
        "verification_method": "unsupported_blocked",
        "earliest_phase": "blocked",
    },
    "unsupported_live_email_blast": {
        "label_sv": "Blockerad: automatiskt kundmejlutskick från tema/plugin stöds inte",
        "profile": "global_theme",
        "criterion": "",
        "verification_method": "unsupported_blocked",
        "earliest_phase": "blocked",
    },
    "unsupported_third_party_builder": {
        "label_sv": "Blockerad: direkt mutation i tredjeparts byggarformat utan säkert stöd",
        "profile": "global_theme",
        "criterion": "",
        "verification_method": "unsupported_blocked",
        "earliest_phase": "blocked",
    },
}

_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_:-]{1,64}$")
_RENDERER_VALUES = frozenset({"classic", "block", "builder", "unknown"})
_TARGET_TYPE_VALUES = frozenset(
    {
        "thankyou_page",
        "cart",
        "checkout",
        "single_product",
        "product_catalog",
        "content_page",
        "theme_style",
        "multi_surface",
    }
)


def sanitize_mission_text(raw: Any, *, max_len: int = 240) -> str:
    """Strip secrets, PII, order keys, and control markup from mission metadata."""
    text = str(raw or "").replace("\x00", "")
    text = _CONTROL_TAG_RE.sub(" ", text)
    text = redact_secret_text(text)
    text = _EMAIL_REDACT_RE.sub("[redacted-email]", text)
    text = _ORDER_KEY_RE.sub("[redacted-order-key]", text)
    if contains_real_pii(text):
        kinds = ",".join(sorted(detect_pii_kinds(text)))
        text = f"[redacted-pii:{kinds or 'pii'}]"
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def _canonical_requirement(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    req_id = str(entry.get("requirement_id") or "").strip().lower()
    if req_id not in MISSION_REQUIREMENT_CATALOG:
        return None
    meta = MISSION_REQUIREMENT_CATALOG[req_id]
    target_ref = sanitize_mission_text(entry.get("target_ref") or "", max_len=64)
    return {
        "requirement_id": req_id,
        "label_sv": meta["label_sv"],
        "profile": meta["profile"],
        "criterion": meta["criterion"],
        "verification_method": meta["verification_method"],
        "earliest_phase": meta["earliest_phase"],
        "target_ref": target_ref,
        "required": bool(entry.get("required", True)),
    }


def _canonical_target(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    from ecom_ops.wp_ops.commercial_validation import default_preserved_product_fields

    t_type = str(entry.get("type") or "").strip().lower()
    if t_type not in {"product", "page", "order_confirmation", "checkout", "cart", "theme_style", "plugin_hook", "global_css"}:
        return None
    t_id = sanitize_mission_text(entry.get("id") or "", max_len=64)
    changes = sorted(
        dict.fromkeys(
            sanitize_mission_text(c, max_len=64)
            for c in (entry.get("changes") or ())
            if str(c or "").strip()
        )
    )
    raw_preserve = entry.get("preserve")
    if raw_preserve is None and t_type == "product":
        preserve = sorted(default_preserved_product_fields(changes))
    else:
        preserve = sorted(
            dict.fromkeys(
                sanitize_mission_text(p, max_len=64)
                for p in (raw_preserve or ())
                if str(p or "").strip()
            )
        )
    req_checks = sorted(
        dict.fromkeys(
            sanitize_mission_text(c, max_len=64)
            for c in (entry.get("required_checks") or ())
            if str(c or "").strip()
        )
    )
    out_t: dict[str, Any] = {
        "type": t_type,
        "id": t_id,
        "expected_sku": sanitize_mission_text(entry.get("expected_sku") or "", max_len=64),
        "expected_name": sanitize_mission_text(entry.get("expected_name") or "", max_len=120),
        "expected_slug": sanitize_mission_text(entry.get("expected_slug") or "", max_len=80),
        "changes": changes,
        "preserve": preserve,
        "required_checks": req_checks,
    }
    return out_t


def compute_contract_sha256(contract: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over immutable mission contract semantics."""
    reqs = []
    for raw_r in contract.get("requirements") or ():
        if isinstance(raw_r, Mapping):
            c_r = _canonical_requirement(raw_r)
            if c_r is not None:
                reqs.append(c_r)
    reqs.sort(key=lambda r: (str(r["requirement_id"]), str(r["target_ref"])))
    canonical_targets: list[dict[str, Any]] = []
    for raw_t in contract.get("targets") or ():
        if isinstance(raw_t, Mapping):
            c_t = _canonical_target(raw_t)
            if c_t is not None:
                canonical_targets.append(c_t)
    canonical_targets.sort(key=lambda t: (str(t["type"]), str(t["id"])))
    canonical_obj = {
        "schema_version": int(contract.get("schema_version") or MISSION_CONTRACT_SCHEMA_VERSION),
        "policy_version": str(contract.get("policy_version") or MISSION_POLICY_VERSION),
        "mission_id": str(contract.get("mission_id") or ""),
        "contract_revision": int(contract.get("contract_revision") or 1),
        "site_id": str(contract.get("site_id") or ""),
        "plan_id": str(contract.get("plan_id") or ""),
        "target_type": str(contract.get("target_type") or "theme_style"),
        "target_ids": sorted(str(t).strip() for t in (contract.get("target_ids") or ()) if str(t).strip()),
        "control_target_ids": sorted(
            str(t).strip() for t in (contract.get("control_target_ids") or ()) if str(t).strip()
        ),
        "locale": str(contract.get("locale") or "sv"),
        "chat_locale": str(contract.get("chat_locale") or "sv"),
        "store_locale": str(contract.get("store_locale") or contract.get("locale") or "sv"),
        "store_currency": str(contract.get("store_currency") or "").upper(),
        "currency_verified": bool(contract.get("currency_verified")),
        "currency_source": str(contract.get("currency_source") or "default"),
        "renderer": str(contract.get("renderer") or "unknown"),
        "protected_regions": sorted(
            str(r).strip().lower() for r in (contract.get("protected_regions") or ()) if str(r).strip()
        ),
        "allowed_regions": sorted(
            str(r).strip().lower() for r in (contract.get("allowed_regions") or ()) if str(r).strip()
        ),
        "exclusions": sorted(
            str(e).strip().lower() for e in (contract.get("exclusions") or ()) if str(e).strip()
        ),
        "requirements": reqs,
        "legacy_reconstructed": bool(contract.get("legacy_reconstructed")),
        "requires_scope_confirmation": bool(contract.get("requires_scope_confirmation")),
    }
    if canonical_targets:
        canonical_obj["targets"] = canonical_targets
    encoded = json.dumps(canonical_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def canonicalize_mission_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Return a clean, canonicalized, SHA-256-sealed MissionContract dict."""
    site_id = str(contract.get("site_id") or "").strip().lower()
    plan_id = str(contract.get("plan_id") or "").strip().lower()
    rev = max(1, int(contract.get("contract_revision") or 1))
    locale = str(contract.get("locale") or contract.get("store_locale") or "sv").strip()
    if locale not in _SUPPORTED_LOCALES:
        locale = "sv"
    chat_locale = str(contract.get("chat_locale") or "sv").strip()
    if chat_locale not in _SUPPORTED_LOCALES:
        chat_locale = "sv"
    store_locale = str(contract.get("store_locale") or locale).strip()
    if store_locale not in _SUPPORTED_LOCALES:
        store_locale = locale
    store_currency = str(contract.get("store_currency") or "").strip().upper()
    if store_currency not in _SUPPORTED_CURRENCIES:
        store_currency = ""
    currency_verified = bool(contract.get("currency_verified"))
    currency_source = str(contract.get("currency_source") or "default").strip().lower()
    if currency_source not in _CURRENCY_SOURCES:
        currency_source = "default"
    renderer = str(contract.get("renderer") or "unknown").strip().lower()
    if renderer not in _RENDERER_VALUES:
        renderer = "unknown"
    target_type = str(contract.get("target_type") or "theme_style").strip().lower()
    if target_type not in _TARGET_TYPE_VALUES:
        target_type = "theme_style"

    reqs: list[dict[str, Any]] = []
    seen_req: set[tuple[str, str]] = set()
    for raw_r in contract.get("requirements") or ():
        if not isinstance(raw_r, Mapping):
            continue
        cr = _canonical_requirement(raw_r)
        if cr is None:
            continue
        key = (cr["requirement_id"], cr["target_ref"])
        if key not in seen_req:
            seen_req.add(key)
            reqs.append(cr)
    reqs.sort(key=lambda r: (r["requirement_id"], r["target_ref"]))

    mission_id = str(contract.get("mission_id") or "").strip().lower()
    if not re.fullmatch(r"^mc-[a-f0-9]{12}$", mission_id):
        seed = json.dumps(
            {"site_id": site_id, "target_type": target_type, "reqs": [r["requirement_id"] for r in reqs]},
            sort_keys=True,
        )
        mission_id = "mc-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

    protected_regions = sorted(
        dict.fromkeys(
            str(r).strip().lower()
            for r in (contract.get("protected_regions") or ())
            if isinstance(r, str) and re.fullmatch(r"[a-z0-9_.-]{1,40}", r.strip().lower())
        )
    )
    allowed_regions = sorted(
        dict.fromkeys(
            str(r).strip().lower()
            for r in (contract.get("allowed_regions") or ())
            if isinstance(r, str) and re.fullmatch(r"[a-z0-9_.# -]{1,64}", r.strip().lower())
        )
    )
    target_ids = sorted(
        dict.fromkeys(
            sanitize_mission_text(t, max_len=48)
            for t in (contract.get("target_ids") or ())
            if str(t or "").strip()
        )
    )
    control_ids = sorted(
        dict.fromkeys(
            sanitize_mission_text(t, max_len=48)
            for t in (contract.get("control_target_ids") or ())
            if str(t or "").strip()
        )
    )
    exclusions = sorted(
        dict.fromkeys(
            str(e).strip().lower()
            for e in (contract.get("exclusions") or ())
            if str(e or "").strip() and _SAFE_ID_RE.fullmatch(str(e).strip().lower())
        )
    )

    ambiguity_raw = contract.get("ambiguity") if isinstance(contract.get("ambiguity"), Mapping) else {}
    ambiguity = {
        "needs_clarification": bool(ambiguity_raw.get("needs_clarification")),
        "kind": sanitize_mission_text(ambiguity_raw.get("kind") or "", max_len=48),
        "question_sv": sanitize_mission_text(ambiguity_raw.get("question_sv") or "", max_len=200),
    }
    history_raw = contract.get("revision_history") if isinstance(contract.get("revision_history"), Sequence) else ()
    revision_history = []
    for item in list(history_raw)[-20:]:
        if not isinstance(item, Mapping):
            continue
        revision_history.append(
            {
                "revision": int(item.get("revision") or 1),
                "actor": sanitize_mission_text(item.get("actor") or "", max_len=32),
                "action": sanitize_mission_text(item.get("action") or "", max_len=32),
                "added": [str(x) for x in (item.get("added") or ()) if str(x) in MISSION_REQUIREMENT_CATALOG][:20],
                "removed": [str(x) for x in (item.get("removed") or ()) if str(x) in MISSION_REQUIREMENT_CATALOG][:20],
                "note": sanitize_mission_text(item.get("note") or "", max_len=120),
            }
        )

    out: dict[str, Any] = {
        "schema_version": MISSION_CONTRACT_SCHEMA_VERSION,
        "policy_version": MISSION_POLICY_VERSION,
        "mission_id": mission_id,
        "contract_revision": rev,
        "site_id": site_id,
        "plan_id": plan_id,
        "channel": sanitize_mission_text(contract.get("channel") or "system", max_len=24),
        "actor": sanitize_mission_text(contract.get("actor") or "", max_len=32),
        "target_type": target_type,
        "target_ids": target_ids,
        "control_target_ids": control_ids,
        "locale": locale,
        "chat_locale": chat_locale,
        "store_locale": store_locale,
        "store_currency": store_currency,
        "currency_verified": currency_verified,
        "currency_source": currency_source,
        "renderer": renderer,
        "protected_regions": protected_regions,
        "allowed_regions": allowed_regions,
        "exclusions": exclusions,
        "requirements": reqs,
        "extraction_source": str(contract.get("extraction_source") or "deterministic")[:32],
        "route_status": str(contract.get("route_status") or "ok")[:32],
        "legacy_reconstructed": bool(contract.get("legacy_reconstructed")),
        "requires_scope_confirmation": bool(contract.get("requires_scope_confirmation")),
        "scope_confirmed_by": sanitize_mission_text(contract.get("scope_confirmed_by") or "", max_len=32),
        "ambiguity": ambiguity,
        "revision_history": revision_history,
        "summary_sv": sanitize_mission_text(contract.get("summary_sv") or _default_summary_sv(site_id, target_type, reqs), max_len=240),
        "updated_at": str(contract.get("updated_at") or utc_now_iso())[:40],
    }
    canon_targets: list[dict[str, Any]] = []
    for raw_t in contract.get("targets") or ():
        if isinstance(raw_t, Mapping):
            ct = _canonical_target(raw_t)
            if ct is not None:
                canon_targets.append(ct)
    if canon_targets:
        canon_targets.sort(key=lambda t: (str(t["type"]), str(t["id"])))
        out["targets"] = canon_targets
    out["contract_sha256"] = compute_contract_sha256(out)
    return out


def sanitize_public_mission_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Return canonical safe public projection suitable for ``public_plan`` and ``manifest.json``."""
    return canonicalize_mission_contract(contract)


def _default_summary_sv(site_id: str, target_type: str, reqs: Sequence[Mapping[str, Any]]) -> str:
    labels = [str(r.get("label_sv") or r.get("requirement_id") or "") for r in reqs[:5]]
    target_lbl = {
        "thankyou_page": "Tacksida",
        "cart": "Varukorg",
        "checkout": "Kassa",
        "single_product": "Produktsida",
        "product_catalog": "Produktkatalog",
        "content_page": "Innehållssida",
        "theme_style": "Temastyling",
        "multi_surface": "Flerbutiksyta",
    }.get(target_type, target_type)
    if labels:
        return f"{target_lbl} ({site_id or '-'}): {'; '.join(labels)}"
    return f"{target_lbl} ({site_id or '-'})"


def _deterministic_extract_intents(text: str, *, existing_target_type: str = "") -> dict[str, Any]:
    low = " ".join(str(text or "").lower().split())
    clean_existing_tt = str(existing_target_type or "").strip().lower()
    req_ids: list[str] = []
    protected: list[str] = []
    allowed: list[str] = []
    surfaces: list[str] = []
    target_ids: list[str] = []

    def _add(rid: str) -> None:
        if rid in MISSION_REQUIREMENT_CATALOG and rid not in req_ids:
            req_ids.append(rid)

    for m in _SKU_ID_RE.finditer(text or ""):
        token = next((g for g in m.groups() if g), "")
        if not token:
            continue
        # CSS hex colours (#003366, #fff, #a1b2c3) are not product references:
        # skip bare ``#<digits>`` matches in colour context or with a leading
        # zero in a 6/8-digit hex-shaped token.
        if m.group(3):
            _ctx = str(text or "")[max(0, m.start() - 40):m.start()].lower()
            if any(w in _ctx for w in ("färg", "farg", "color", "colour", "hex", "bakgrund", "background", "bg")):
                continue
            if len(token) == 6 and token.startswith("0"):
                continue
        if token not in target_ids:
            target_ids.append(token)

    is_thankyou = any(
        k in low
        for k in (
            "tacksida",
            "tack-sida",
            "orderbekräftelse",
            "order received",
            "thankyou",
            "thank you",
            "ordrebekreftelse",
            "ordrebekræftelse",
            "takkeside",
        )
    )
    has_thankyou_context = is_thankyou or clean_existing_tt == "thankyou_page"
    is_cart = any(k in low for k in ("varukorg", "handlekurv", "kurv", "mini-cart", "minikorg", "cart"))
    is_checkout = any(k in low for k in ("kassa", "checkout", "kassen", "betalningssteg", "leveransfält"))
    is_product = any(k in low for k in ("produktsida", "produktkort", "produktvy", "sku", "variant", "köpknapp", "lägg i varukorg"))
    is_content_page = any(k in low for k in ("landningssida", "ny sida", "kampanjsida", "informationssida", "faq-sida"))

    has_price_cues = any(
        k in low
        for k in (
            "pris",
            "priser",
            "priset",
            "summa",
            "totalsumma",
            "totalbelopp",
            "totalbeløb",
            "belopp",
            "beløb",
            "delsumma",
            "subtotal",
            "dkk",
            "order_prices",
        )
    )
    has_tax_discount_shipping_cues = any(
        k in low
        for k in ("moms", "skatt", "vat", "frakt", "fragt", "leveransavgift", "rabatt", "rabat", "kupong")
    )
    has_image_cues = any(
        k in low
        for k in (
            "bild",
            "bilder",
            "produktbild",
            "produktbilder",
            "billede",
            "billeder",
            "produktbilleder",
            "tumnagel",
            "thumbnail",
        )
    )
    has_multi_order_cues = any(
        k in low for k in ("två ordrar", "flera ordrar", "to ordrer", "isolering mellan ordrar", "multi_order")
    )

    if is_thankyou:
        surfaces.append("thankyou_page")
        _add("order_items_and_quantities")
        _add("order_status_error_isolation")
        if any(k in low for k in ("leveranstid", "leveransdatum", "leverans", "delivery")):
            _add("delivery_estimate_displayed")
        if any(k in low for k in ("installationsguide", "monteringsguide", "guide", "manual")):
            _add("per_product_installation_guides")
        if any(k in low for k in ("tillbehör", "relevanta tillbehör", "merförsäljning", "upsell", "cross-sell")):
            _add("relevant_accessories_upsell")
        if any(k in low for k in ("kontaktknapp", "kontakta", "supportknapp", "kundservice", "kontakt")):
            _add("support_contact_cta")
        allowed.append(".azom-ty-dashboard")

    if has_thankyou_context:
        if has_price_cues or has_tax_discount_shipping_cues:
            _add("order_prices_and_totals")
            if "thankyou_page" not in surfaces and clean_existing_tt == "thankyou_page":
                surfaces.append("thankyou_page")
        if has_tax_discount_shipping_cues:
            _add("order_discount_tax_shipping_breakdown")
            if "thankyou_page" not in surfaces and clean_existing_tt == "thankyou_page":
                surfaces.append("thankyou_page")
        if has_image_cues:
            _add("product_images_displayed")
            if "thankyou_page" not in surfaces and clean_existing_tt == "thankyou_page":
                surfaces.append("thankyou_page")
        if has_multi_order_cues:
            _add("multi_order_product_isolation")
            if "thankyou_page" not in surfaces and clean_existing_tt == "thankyou_page":
                surfaces.append("thankyou_page")

    store_locale_hint = ""
    store_currency_hint = ""
    if any(k in low for k in ("azom.dk", "dansk", "danmark", "på danska", "dkk")):
        store_locale_hint = "da_DK"
        store_currency_hint = "DKK"
    elif any(k in low for k in ("azom.no", "norsk", "norge", "på norska", "nok")):
        store_locale_hint = "nb_NO"
        store_currency_hint = "NOK"
    elif any(k in low for k in ("azom.fi", "finsk", "finland")):
        store_locale_hint = "fi_FI"
        store_currency_hint = "EUR"
    elif any(k in low for k in ("azom.se", "sverige", "sek")):
        store_locale_hint = "sv_SE"
        store_currency_hint = "SEK"

    if is_cart:
        surfaces.append("cart")
        _add("cart_item_quantity_and_totals")
        if any(k in low for k in ("kupong", "rabatt", "frakt", "moms", "avgift", "totalt", "total", "omräkn")):
            _add("cart_coupon_shipping_tax_math")
        allowed.append(".woocommerce-cart-form")

    if is_checkout:
        surfaces.append("checkout")
        _add("checkout_field_validation")
        if any(k in low for k in ("frakt", "betal", "valider", "obligatorisk", "totalt", "fält")):
            _add("checkout_shipping_payment_totals")
        allowed.append(".woocommerce-checkout")

    if is_product and not is_thankyou:
        surfaces.append("single_product")
        _add("single_product_targeted_change")
        if target_ids or any(k in low for k in ("endast", "bara ", "specifik", "den här produkten", "sku")):
            _add("control_product_unchanged")
        allowed.append(".product")

    if is_content_page and not (is_thankyou or is_cart or is_checkout or is_product):
        surfaces.append("content_page")
        _add("content_page_draft_verified")
        _add("responsive_layout_verified")

    if any(k in low for k in ("behåll sidhuvud", "behåll butikens sidhuvud", "behåll header", "rör inte sidhuvud", "sidhuvud")):
        protected.extend(["header", "nav"])
        _add("preserve_site_header")
    if any(k in low for k in ("behåll sidfot", "behåll footer", "rör inte footer")):
        protected.append("footer")
        _add("preserve_site_header")

    if any(k in low for k in ("färg", "mörkblå", "blå", "röd", "grön", "knappfärg", "css", "styling", "typsnitt", "marginal", "padding", "utseende", "ny design", "hero")):
        _add("theme_styling_customization")
        if not surfaces:
            surfaces.append("theme_style")
        if is_thankyou or is_cart or is_checkout or is_product or is_content_page or len(low) > 25:
            _add("responsive_layout_verified")

    if surfaces and any(s in {"thankyou_page", "cart", "checkout", "single_product"} for s in surfaces):
        _add("responsive_layout_verified")

    # Explicit manual review triggers
    if any(k in low for k in ("varumärkesgranskning", "ton och språk", "brand review")):
        _add("brand_copy_tone_signoff")
    if any(k in low for k in ("juridisk granskning", "ångerrätt", "villkorstext")):
        _add("legal_compliance_signoff")
    if any(k in low for k in ("manuell designgranskning", "visuellt godkännande på staging", "staging-designgranskning")):
        _add("staging_visual_signoff")
    if any(k in low for k in ("manuell betalgateway", "live payment gateway")):
        _add("live_payment_gateway_check")

    # Unsupported actions
    if any(k in low for k in ("debitera riktigt kort", "riktig kortbetalning i sandlåda", "genomför skarpt köp")):
        _add("unsupported_live_payment_charge")
    if any(k in low for k in ("skicka riktiga mejl till alla kunder", "epostutskick till kunder")):
        _add("unsupported_live_email_blast")
    if any(k in low for k in ("elementor pro live-databas", "divi direkt i produktion")):
        _add("unsupported_third_party_builder")

    # Ambiguity detection: product styling/change without specifying one SKU vs all products
    ambiguity = {"needs_clarification": False, "kind": "", "question_sv": ""}
    if is_product and not is_thankyou and not target_ids and not any(
        k in low for k in ("alla produkter", "hela katalogen", "global", "samtliga produkter", "varje produkt")
    ):
        ambiguity = {
            "needs_clarification": True,
            "kind": "single_sku_vs_all_products",
            "question_sv": "Gäller ändringen en enskild produkt (ange produktnamn eller SKU) eller alla produkter i butiken?",
        }

    target_type = "theme_style"
    if len(set(surfaces)) > 1:
        target_type = "multi_surface"
    elif surfaces:
        target_type = surfaces[0]

    return {
        "requirement_ids": req_ids,
        "protected_regions": list(dict.fromkeys(protected)),
        "allowed_regions": list(dict.fromkeys(allowed)),
        "target_type": target_type,
        "target_ids": target_ids,
        "ambiguity": ambiguity,
        "store_locale_hint": store_locale_hint,
        "store_currency_hint": store_currency_hint,
    }


def propose_mission_contract(
    user_text: str,
    *,
    site_id: str,
    plan_id: str = "",
    actor: str = "jonatan",
    channel: str = "telegram",
    locale: str = "sv",
    chat_locale: str = "sv",
    store_locale: str = "",
    store_currency: str = "",
    currency_verified: bool = False,
    currency_source: str = "",
    renderer: str = "unknown",
    model_extract_fn: Callable[[str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Propose a canonical, privacy-scrubbed MissionContract from an authenticated user request."""
    clean_site = str(site_id or "").strip().lower()
    if not clean_site:
        raise ValueError("MissionContract requires trusted site_id")

    det = _deterministic_extract_intents(user_text)
    req_ids = list(det["requirement_ids"])

    eff_store_locale = str(store_locale or "").strip()
    eff_store_currency = str(store_currency or "").strip().upper()
    eff_cur_verified = bool(currency_verified)
    eff_cur_source = str(currency_source or "").strip().lower()

    if not eff_store_locale and det.get("store_locale_hint"):
        eff_store_locale = str(det["store_locale_hint"])
        eff_cur_source = eff_cur_source or "user_specified"
    if not eff_store_currency and det.get("store_currency_hint"):
        eff_store_currency = str(det["store_currency_hint"])
        eff_cur_source = eff_cur_source or "user_specified"

    if not eff_store_locale and any(
        f"-{t}" in clean_site or clean_site.endswith(t) for t in ("dk", "no", "se", "fi")
    ):
        from ecom_ops.wp_ops.woo_dev_engine import infer_site_locale_currency

        inf_loc, inf_cur, inf_ver = infer_site_locale_currency(site_id=clean_site)
        eff_store_locale = inf_loc
        if not eff_store_currency:
            eff_store_currency = inf_cur
        eff_cur_verified = eff_cur_verified or inf_ver
        eff_cur_source = eff_cur_source or "site_inferred"

    if not eff_store_locale:
        eff_store_locale = locale or "sv"
    if not eff_cur_source:
        eff_cur_source = "woo_observed" if eff_cur_verified else ("user_specified" if eff_store_currency else "default")
    eff_locale = eff_store_locale if (store_locale or det.get("store_locale_hint") or any(f"-{t}" in clean_site or clean_site.endswith(t) for t in ("dk", "no", "se", "fi"))) else locale

    extraction_source = "deterministic"
    route_status = "ok"

    if model_extract_fn is not None:
        try:
            proposed = model_extract_fn(sanitize_mission_text(user_text, max_len=240))
            if isinstance(proposed, Mapping):
                model_reqs = proposed.get("requirement_ids") or ()
                valid_from_model = [
                    str(r).strip().lower()
                    for r in model_reqs
                    if str(r).strip().lower() in MISSION_REQUIREMENT_CATALOG
                ]
                for mr in valid_from_model:
                    if mr not in req_ids:
                        req_ids.append(mr)
                extraction_source = "model_router" if valid_from_model else "template_fallback"
                route_status = str(proposed.get("route_status") or "ok")[:32]
            else:
                extraction_source = "template_fallback"
                route_status = "unavailable"
        except Exception as exc:
            # Never hide model route unavailability behind a silent fallback
            extraction_source = "template_fallback"
            route_status = f"unavailable:{type(exc).__name__}"[:32]

    reqs = [{"requirement_id": rid, "required": True, "target_ref": ""} for rid in req_ids]
    return canonicalize_mission_contract(
        {
            "schema_version": MISSION_CONTRACT_SCHEMA_VERSION,
            "policy_version": MISSION_POLICY_VERSION,
            "contract_revision": 1,
            "site_id": clean_site,
            "plan_id": str(plan_id or "").strip().lower(),
            "channel": channel,
            "actor": actor,
            "target_type": det["target_type"],
            "target_ids": det["target_ids"],
            "locale": eff_locale,
            "chat_locale": chat_locale,
            "store_locale": eff_store_locale,
            "store_currency": eff_store_currency,
            "currency_verified": eff_cur_verified,
            "currency_source": eff_cur_source,
            "renderer": renderer,
            "protected_regions": det["protected_regions"],
            "allowed_regions": det["allowed_regions"],
            "exclusions": [],
            "requirements": reqs,
            "extraction_source": extraction_source,
            "route_status": route_status,
            "ambiguity": det["ambiguity"],
            "revision_history": [
                {
                    "revision": 1,
                    "actor": actor,
                    "action": "created",
                    "added": req_ids,
                    "removed": [],
                    "note": "Initialt uppdragskontrakt",
                }
            ],
        }
    )


_EXPLICIT_REMOVE_HINTS: tuple[tuple[str, str], ...] = (
    ("tillbehör", "relevant_accessories_upsell"),
    ("installationsguide", "per_product_installation_guides"),
    ("monteringsguide", "per_product_installation_guides"),
    ("leveranstid", "delivery_estimate_displayed"),
    ("kontaktknapp", "support_contact_cta"),
    ("sidhuvud", "preserve_site_header"),
)
_REMOVE_VERB_RE = re.compile(r"\b(?:ta\s+bort|skippa|utelämna|behövs\s+inte|radera)\b", re.I)


def _remove_intent(low: str, keyword: str) -> bool:
    """True only when a removal verb is adjacent to the keyword.

    ``utan`` is deliberately not a removal verb: "utan att röra sidhuvud eller
    installationsguide" describes what must be preserved, not removed.
    """
    kw_pos = low.find(keyword)
    if kw_pos < 0:
        return False
    for m in _REMOVE_VERB_RE.finditer(low):
        if m.start() <= kw_pos and kw_pos - m.end() <= 48:
            return True
        if kw_pos <= m.start() and m.start() - (kw_pos + len(keyword)) <= 48:
            return True
    return False


def merge_mission_update(
    existing: Mapping[str, Any],
    user_text: str,
    *,
    actor: str,
    channel: str,
    site_id: str,
    from_user: bool = True,
    store_locale: str = "",
    store_currency: str = "",
    currency_verified: bool | None = None,
    currency_source: str = "",
    renderer: str = "",
) -> dict[str, Any]:
    """Refine or extend an existing MissionContract while blocking unauthorized drops."""
    clean_site = str(site_id or "").strip().lower()
    if str(existing.get("site_id") or "").strip().lower() != clean_site:
        raise ValueError("MissionSiteMismatch")

    # Untrusted sources (tool output, page content, model retries) can NEVER mutate or drop requirements!
    clean_actor = str(actor or "").strip().lower()
    if not from_user or clean_actor in {"", "tool", "model", "system", "untrusted"}:
        return canonicalize_mission_contract(existing)

    base_reqs = [dict(r) for r in (existing.get("requirements") or ()) if isinstance(r, Mapping)]
    current_ids = [str(r.get("requirement_id") or "") for r in base_reqs]
    existing_target_type = str(existing.get("target_type") or "")
    det = _deterministic_extract_intents(user_text, existing_target_type=existing_target_type)

    added: list[str] = []
    removed: list[str] = []
    exclusions = list(existing.get("exclusions") or ())

    # Explicit user-requested removals ONLY when negative verb targets an explicit requirement
    low = " ".join(str(user_text or "").lower().split())
    if _REMOVE_VERB_RE.search(low) and clean_actor in {"jonatan", "oscar"}:
        for keyword, rid in _EXPLICIT_REMOVE_HINTS:
            if _remove_intent(low, keyword) and rid in current_ids:
                current_ids = [x for x in current_ids if x != rid]
                base_reqs = [r for r in base_reqs if r.get("requirement_id") != rid]
                if rid not in removed:
                    removed.append(rid)
                if rid not in exclusions:
                    exclusions.append(rid)

    for rid in det["requirement_ids"]:
        if rid in exclusions and rid not in removed:
            # Explicit re-request removes prior exclusion only if positively mentioned without remove verb
            if not _REMOVE_VERB_RE.search(low):
                exclusions = [e for e in exclusions if e != rid]
            else:
                continue
        if rid not in current_ids:
            current_ids.append(rid)
            base_reqs.append({"requirement_id": rid, "required": True, "target_ref": ""})
            added.append(rid)

    protected = list(dict.fromkeys([*(existing.get("protected_regions") or ()), *det["protected_regions"]]))
    allowed = list(dict.fromkeys([*(existing.get("allowed_regions") or ()), *det["allowed_regions"]]))
    target_ids = list(dict.fromkeys([*(existing.get("target_ids") or ()), *det["target_ids"]]))

    next_locale = str(store_locale or det.get("store_locale_hint") or existing.get("store_locale") or existing.get("locale") or "sv").strip()
    next_currency = str(store_currency or det.get("store_currency_hint") or existing.get("store_currency") or "").strip().upper()
    next_renderer = str(renderer or existing.get("renderer") or "unknown").strip().lower()
    next_cur_verified = (
        bool(currency_verified) if currency_verified is not None else bool(existing.get("currency_verified"))
    )
    next_cur_source = str(currency_source or "").strip().lower() or str(existing.get("currency_source") or "default")
    if (store_currency or det.get("store_currency_hint")) and not currency_source and next_currency != str(existing.get("store_currency") or ""):
        next_cur_source = "user_specified"

    locale_changed = bool(next_locale and next_locale != str(existing.get("store_locale") or existing.get("locale") or ""))
    currency_changed = bool(next_currency and next_currency != str(existing.get("store_currency") or ""))
    renderer_changed = bool(next_renderer and next_renderer != str(existing.get("renderer") or "unknown"))
    protected_changed = any(r not in (existing.get("protected_regions") or ()) for r in protected)
    target_ids_changed = any(t not in (existing.get("target_ids") or ()) for t in target_ids)

    rev = int(existing.get("contract_revision") or 1)
    history = list(existing.get("revision_history") or ())
    if added or removed or protected_changed or target_ids_changed or locale_changed or currency_changed or renderer_changed:
        rev += 1
        history.append(
            {
                "revision": rev,
                "actor": actor,
                "action": "updated",
                "added": added,
                "removed": removed,
                "note": "Uppdaterad enligt användarbegäran",
            }
        )

    return canonicalize_mission_contract(
        {
            **dict(existing),
            "contract_revision": rev,
            "channel": channel or existing.get("channel") or "telegram",
            "actor": actor,
            "locale": next_locale if locale_changed else existing.get("locale", next_locale),
            "store_locale": next_locale,
            "store_currency": next_currency,
            "currency_verified": next_cur_verified,
            "currency_source": next_cur_source,
            "renderer": next_renderer,
            "protected_regions": protected,
            "allowed_regions": allowed,
            "target_ids": target_ids,
            "exclusions": exclusions,
            "requirements": base_reqs,
            "revision_history": history,
            "updated_at": utc_now_iso(),
        }
    )


def reconstruct_legacy_mission_contract(
    plan: Mapping[str, Any],
    impact: ChangeImpactReport,
) -> dict[str, Any]:
    """Reconstruct a fallback contract from ChangeImpactReport for legacy plans."""
    site_id = str(plan.get("site_id") or "").strip().lower()
    plan_id = str(plan.get("plan_id") or "").strip().lower()
    req_ids: list[str] = []
    if "thankyou_page" in impact.detected_profiles:
        req_ids.extend(["order_items_and_quantities", "order_status_error_isolation", "responsive_layout_verified"])
    if "cart" in impact.detected_profiles:
        req_ids.append("cart_item_quantity_and_totals")
    if "checkout" in impact.detected_profiles:
        req_ids.extend(["checkout_field_validation", "checkout_shipping_payment_totals"])
    if "single_product" in impact.detected_profiles:
        req_ids.extend(["single_product_targeted_change", "control_product_unchanged"])
    if "landing_page" in impact.detected_profiles:
        req_ids.append("content_page_draft_verified")
    if "product_catalog" in impact.detected_profiles:
        req_ids.append("catalog_product_fields_verified")
    if not req_ids:
        req_ids.append("theme_styling_customization")

    reqs = [{"requirement_id": rid, "required": True, "target_ref": ""} for rid in dict.fromkeys(req_ids)]
    target_type = impact.primary_profile_id if impact.primary_profile_id in _TARGET_TYPE_VALUES else "theme_style"
    if impact.primary_profile_id == "landing_page":
        target_type = "content_page"
    elif impact.primary_profile_id == "css_only" or impact.primary_profile_id == "global_theme":
        target_type = "theme_style"

    return canonicalize_mission_contract(
        {
            "schema_version": MISSION_CONTRACT_SCHEMA_VERSION,
            "policy_version": MISSION_POLICY_VERSION,
            "contract_revision": 1,
            "site_id": site_id,
            "plan_id": plan_id,
            "target_type": target_type,
            "renderer": "unknown",
            "requirements": reqs,
            "extraction_source": "legacy_reconstructed",
            "route_status": "legacy",
            "legacy_reconstructed": True,
            "requires_scope_confirmation": bool(impact.functional_woo),
            "summary_sv": f"Rekonstruerad från ändringspåverkan ({', '.join(impact.detected_profiles)})",
        }
    )


def implied_profiles_and_criteria(contract: Mapping[str, Any] | None) -> tuple[list[str], list[str], list[str]]:
    """Return ``(profiles, criteria, blocking_reasons)`` mandated by ``contract``."""
    if not isinstance(contract, Mapping):
        return [], [], []
    profiles: list[str] = []
    criteria: list[str] = []
    blocks: list[str] = []

    target_type = str(contract.get("target_type") or "").strip().lower()
    if target_type in {"thankyou_page", "cart", "checkout", "single_product", "product_catalog"}:
        profiles.append(target_type)
    elif target_type == "content_page":
        profiles.append("landing_page")

    for raw_r in contract.get("requirements") or ():
        if not isinstance(raw_r, Mapping) or not raw_r.get("required", True):
            continue
        rid = str(raw_r.get("requirement_id") or "").strip().lower()
        meta = MISSION_REQUIREMENT_CATALOG.get(rid)
        if meta is None:
            blocks.append(f"unknown_mission_requirement:{rid or 'empty'}")
            continue
        if meta["verification_method"] == "unsupported_blocked":
            blocks.append(f"unsupported_requirement:{rid}")
            continue
        prof = meta["profile"]
        if prof and prof not in profiles:
            profiles.append(prof)
        crit = meta["criterion"]
        if crit and crit not in criteria:
            criteria.append(crit)

    if (contract.get("protected_regions") or ()) and "visual_regression_verified" not in criteria:
        criteria.append("visual_regression_verified")
    if contract.get("legacy_reconstructed") and contract.get("requires_scope_confirmation") and not contract.get("scope_confirmed_by"):
        blocks.append("legacy_mission_scope_unconfirmed")

    return profiles, criteria, list(dict.fromkeys(blocks))


def is_dynamic_woo_code_file(rel_path: str, text: str = "") -> bool:
    """Return True when ``rel_path``/``text`` implements dynamic WooCommerce template or hook logic."""
    norm = str(rel_path or "").strip().replace("\\", "/").lower()
    if not norm or norm in {"page_draft.json", "product_edits.json", "preview_overlay.json"}:
        return False
    if norm.startswith("woocommerce/") or "/woocommerce/" in norm:
        return True
    if norm in {
        "templates/order-confirmation.html",
        "templates/checkout.html",
        "templates/cart.html",
        "templates/single-product.html",
    } or norm.endswith(
        (
            "/templates/order-confirmation.html",
            "/templates/checkout.html",
            "/templates/cart.html",
            "/templates/single-product.html",
        )
    ):
        return True
    if re.search(r"(?:^|/)inc/azom-[a-z0-9_-]*\.php$", norm):
        return True
    if norm.endswith(".php") and text and _DYNAMIC_WOO_HOOK_RE.search(text) is not None:
        return True
    return False


def has_dynamic_surface_page_draft_conflict(
    workspace_files: Mapping[str, str] | Sequence[str] | None = None,
    *,
    has_page_draft: bool = False,
    mission_contract: Mapping[str, Any] | None = None,
    is_explicit_contract: bool = True,
) -> bool:
    """Detect conflicting deliverable ``work/page_draft.json`` on a dynamic WooCommerce mission/code surface."""
    if not has_page_draft:
        return False
    if is_explicit_contract and isinstance(mission_contract, Mapping):
        ttype = str(mission_contract.get("target_type") or "").strip().lower()
        if ttype in _DYNAMIC_WOO_TARGET_TYPES:
            return True
    if isinstance(workspace_files, Mapping):
        for rel, txt in workspace_files.items():
            if is_dynamic_woo_code_file(str(rel), str(txt or "")):
                return True
    elif isinstance(workspace_files, Sequence) and not isinstance(workspace_files, (str, bytes)):
        for rel in workspace_files:
            if is_dynamic_woo_code_file(str(rel), ""):
                return True
    return False


def build_verification_manifest(
    *,
    mission_contract: Mapping[str, Any] | None,
    deploy: Mapping[str, Any],
    changed_paths: Sequence[str] | None = None,
    has_page_draft: bool = False,
    product_results: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build explicit per-target verification requirements across code, pages, products, CSS, and checkout/thankyou."""
    from ecom_ops.wp_ops.commercial_validation import default_preserved_product_fields

    mc = mission_contract if isinstance(mission_contract, Mapping) else {}
    kinds = {str(k).strip() for k in (deploy.get("artifact_kinds") or ()) if str(k).strip()}
    target_type = str(mc.get("target_type") or "").strip().lower()
    paths = [str(p).strip().replace("\\", "/").lower() for p in (changed_paths or ()) if str(p).strip()]
    targets_out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add(entry: dict[str, Any]) -> None:
        key = str(entry["target_key"])
        if key not in seen_keys:
            seen_keys.add(key)
            targets_out.append(entry)

    # 1. Explicit page target
    page_id = deploy.get("staging_page_id") or deploy.get("prod_page_id")
    if has_page_draft or "page_draft" in kinds or page_id:
        _add(
            {
                "target_key": f"page:{page_id or 'draft'}",
                "type": "page",
                "id": str(page_id or ""),
                "required_checks": ["page_readback", "page_render", "content_hash_match"],
                "preserve": [],
            }
        )

    # 2. Explicit product targets from deployed product rows + contracted product targets
    contract_prod_by_id: dict[str, Mapping[str, Any]] = {}
    for ct in mc.get("targets") or ():
        if isinstance(ct, Mapping) and str(ct.get("type") or "").lower() == "product":
            cid = str(ct.get("id") or "").strip()
            if cid:
                contract_prod_by_id[cid] = ct

    for row in product_results or ():
        if not isinstance(row, Mapping):
            continue
        pid = str(row.get("product_id") or "").strip()
        if not pid:
            continue
        fields = [str(f) for f in (row.get("fields") or ()) if str(f)]
        ct_match = contract_prod_by_id.get(pid)
        preserve = (
            list(ct_match.get("preserve") or ())
            if isinstance(ct_match, Mapping) and ct_match.get("preserve")
            else list(default_preserved_product_fields(fields))
        )
        checks = (
            list(ct_match.get("required_checks") or ())
            if isinstance(ct_match, Mapping) and ct_match.get("required_checks")
            else ["product_readback", "product_render", "preserve_fields"]
        )
        _add(
            {
                "target_key": f"product:{pid}",
                "type": "product",
                "id": pid,
                "changes": fields,
                "preserve": preserve,
                "required_checks": checks,
            }
        )

    for cid, ct in contract_prod_by_id.items():
        if f"product:{cid}" not in seen_keys:
            changes = list(ct.get("changes") or ())
            preserve = list(ct.get("preserve") or default_preserved_product_fields(changes))
            checks = list(ct.get("required_checks") or ["product_readback", "product_render", "preserve_fields"])
            _add(
                {
                    "target_key": f"product:{cid}",
                    "type": "product",
                    "id": cid,
                    "changes": changes,
                    "preserve": preserve,
                    "required_checks": checks,
                }
            )

    # 3. Order confirmation / thankyou / checkout / cart targets (NEVER skipped because products passed!)
    req_profiles = set()
    for raw_r in mc.get("requirements") or ():
        if isinstance(raw_r, Mapping):
            meta = MISSION_REQUIREMENT_CATALOG.get(str(raw_r.get("requirement_id") or "").strip().lower())
            if meta and meta.get("profile"):
                req_profiles.add(meta["profile"])

    contract_target_types = {
        str(ct.get("type") or "").strip().lower()
        for ct in (mc.get("targets") or ())
        if isinstance(ct, Mapping)
    }

    needs_thankyou = (
        any(tok in target_type for tok in ("thankyou", "thank_you", "order_confirmation", "order-received"))
        or "thankyou_page" in req_profiles
        or "order_confirmation" in contract_target_types
        or any("thankyou" in p or "order-confirmation" in p for p in paths)
    )
    if needs_thankyou:
        _add(
            {
                "target_key": "order_confirmation",
                "type": "order_confirmation",
                "id": "order_confirmation",
                "required_checks": [
                    "active_template",
                    "staging_order_confirmation_suite",
                    "paid_order",
                    "pending_payment",
                    "failed_payment",
                    "guest_order",
                    "logged_in_customer",
                    "invalid_order_key",
                    "missing_order",
                    "reload_idempotency",
                    "mobile_layout",
                ],
                "preserve": ["mail_blocked", "payments_blocked", "cleanup_verified"],
            }
        )

    if target_type == "checkout" or "checkout" in req_profiles or "checkout" in contract_target_types:
        _add(
            {
                "target_key": "checkout",
                "type": "checkout",
                "id": "checkout",
                "required_checks": ["checkout_render", "checkout_field_validation", "mobile_layout"],
                "preserve": ["payments_blocked"],
            }
        )

    if target_type == "cart" or "cart" in req_profiles or "cart" in contract_target_types:
        _add(
            {
                "target_key": "cart",
                "type": "cart",
                "id": "cart",
                "required_checks": ["cart_render", "cart_totals", "mobile_layout"],
                "preserve": [],
            }
        )

    # 4. Global CSS target affecting multiple store page types
    global_css_paths = [
        p for p in paths if p.endswith(".css") and any(name in p for name in ("style.css", "custom.css", "global", "theme"))
    ]
    if global_css_paths or "global_css" in contract_target_types:
        _add(
            {
                "target_key": "global_css",
                "type": "global_css",
                "id": "global_css",
                "paths": global_css_paths,
                "affected_page_types": ["/", "/shop/", "/product/"],
                "required_checks": ["affected_page_types_render", "mobile_layout"],
                "preserve": ["header", "nav"],
            }
        )

    conflicts: list[str] = []
    if has_dynamic_surface_page_draft_conflict(
        paths,
        has_page_draft=bool(has_page_draft or "page_draft" in kinds),
        mission_contract=mc,
        is_explicit_contract=bool(mc),
    ):
        conflicts.append("dynamic_surface_static_page_draft_conflict")

    return {
        "targets": targets_out,
        "requires_order_confirmation": any(t["type"] == "order_confirmation" for t in targets_out),
        "requires_global_css": any(t["type"] == "global_css" for t in targets_out),
        "requires_page": any(t["type"] == "page" for t in targets_out),
        "product_count": sum(1 for t in targets_out if t["type"] == "product"),
        "conflicts": conflicts,
        "blocked_by_conflict": bool(conflicts),
    }


__all__ = [
    "MISSION_CONTRACT_SCHEMA_VERSION",
    "MISSION_POLICY_VERSION",
    "MISSION_REQUIREMENT_CATALOG",
    "build_verification_manifest",
    "canonicalize_mission_contract",
    "compute_contract_sha256",
    "has_dynamic_surface_page_draft_conflict",
    "implied_profiles_and_criteria",
    "is_dynamic_woo_code_file",
    "merge_mission_update",
    "propose_mission_contract",
    "reconstruct_legacy_mission_contract",
    "sanitize_mission_text",
    "sanitize_public_mission_contract",
]
