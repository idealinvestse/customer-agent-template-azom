"""Stage 1 deterministic Danish localization & structural validators (zero LLM cost)."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field

from ecom_ops.i18n.config import GlossaryPack, MarketPack, load_glossary, load_market_pack
from ecom_ops.i18n.extractors import (
    check_html_tag_parity,
    parse_po_file,
    verify_placeholders,
)
from ecom_ops.seo.policy import (
    ALT_TEXT_MAX,
    ALT_TEXT_MIN,
    META_DESC_MAX,
    META_DESC_MIN,
    SEO_TITLE_MAX,
    SEO_TITLE_MIN,
)


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    hard_errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "hard_errors": list(self.hard_errors),
            "warnings": list(self.warnings),
        }


# Norwegian Bokmål tokens that indicate literal/unlocalized copy.
_BOKMAL_LEAK_RE = re.compile(
    r"\b(?:"
    r"kj[øo]p\w*|skjerm\w*|sjekk\w*|velg\w*|sp[øo]rsm[åa]l\w*|"
    r"[åa]rsmodell\w*|handlekurv\w*|nettbutikk\w*|virkedag\w*|"
    r"angrerett\w*|reklamasjon\w*|leveranse\w*|frakt\w*|enhet\w*|"
    r"[åa]pne\w*|bruker\w*|funksjon\w*|tilkobling\w*|butikk\w*|"
    r"artikkel\w*|ryggekamera\w*|rattkontroll\w*|utsolgt|utvalg\w*|"
    r"tilbakebetaling|hva|slik|dersom|vennligst|takk|hei|"
    r"deg|meg|seg|ditt|v[åa]rt|gj[øo]r|gj[øo]re|kj[øo]r|kj[øo]re|veldig|mye"
    r")\b",
    re.I,
)

# Norwegian postposed possessives ("bilen din", "ordren din") — Danish strictly preposes ("din bil").
_POSTPOSED_POSSESSIVE_RE = re.compile(
    r"\b(?:bilen|ordren|mobilen|telefonen|skjermen|skærmen|pakken|bestillingen|bilstereoen|kameraet)"
    r"\s+(?:din|ditt|v[åa]r|v[åa]rt|mitt)\b",
    re.I,
)

# Swedish-taint words (azom ops prompts/docs are Swedish, so SV bleed is a high risk).
_SWEDISH_WORD_RE = re.compile(
    r"\b(?:"
    r"och|för|inte|är|från|skärm\w*|trådlös\w*|snabb\w*|köp\w*|"
    r"varukorg\w*|ångerrätt\w*|vardagar|tillbehör\w*|bästa|här|där|"
    r"leverans\w*|kassan|kundtjänst|återbetalning|tillbaka"
    r")\b",
    re.I,
)
_SWEDISH_CHAR_RE = re.compile(r"[äöÄÖ]")

# High-impact false friends (checked contextually or unconditionally).
_FALSE_FRIEND_UNCONDITIONAL_RE: dict[str, re.Pattern[str]] = {
    "rask": re.compile(r"\brask(?:e|t)?\b", re.I),
    "rar": re.compile(r"\brar(?:e|t)?\b", re.I),
    "anledning": re.compile(r"\banledning(?:en|er)?\b", re.I),
}
_ENKEL_RE = re.compile(r"\benkel(?:t|e)?\b", re.I)
_STOTTE_RE = re.compile(r"\bstøtte(?:r|t)?\b", re.I)

# Unresolved market placeholders like {{AZOM_DK_CVR}}.
_UNRESOLVED_DK_TOKEN_RE = re.compile(r"\{\{AZOM_DK_[A-Z0-9_]+\}\}")

# Source-market / Norwegian law / payment / carrier leakage patterns.
_MARKET_LEAK_RE = re.compile(
    r"(?:"
    r"\bazom\.no\b|\bazom\.se\b|\bstaging\.azom\.no\b|"
    r"\bVipps\b|\bSwish\b|"
    r"\bingen\s+toll\b|\btollfritt\b|\bfortolling\b|\bnorsk\s+lager\b|"
    r"\borg\.?\s*nr\.?\b|"
    r"\b5\s*[åa]rs?\s+reklama\w*|\bfem\s*[åa]rs?\s+reklama\w*|"
    r"\bForbrukerkj[øo]psloven\b|\bAngrerettloven\b|"
    r"\bForbrukerr[åa]det\b|\bForbrukertilsynet\b|\bLovdata\b|"
    r"\bdatatilsynet\.no\b|\bKonsumentverket\b|\bKonsumentk[öo]plagen\b|"
    r"\bPosten\b|\bBring\b|\bHelthjem\b|"
    r"(?<!\d)\+47\b|(?<!\d)\+46\b|"
    r"\bOslo\b|\bBergen\b|\bTrondheim\b|\bStockholm\b"
    r")",
    re.I,
)
# Case-sensitive currency/tax acronyms so lowercase Danish "nok" ("enough") never false-positives.
_MARKET_LEAK_CASE_SENSITIVE_RE = re.compile(r"\b(?:NOK|SEK|VOEC|MVA)\b")
_CASE_SENSITIVE_FORBIDDEN = frozenset({"NOK", "SEK", "VOEC", "MVA"})

# Technical specifications, car model years, chassis codes, and SKUs that must remain invariant.
_SPEC_TOKEN_RE = re.compile(
    r"(?:"
    r"\b(?:199\d|20[0-3]\d)\b"  # model years (e.g. 2012, 2019, 2024)
    r"|\b\d{3,4}\s*[x×]\s*\d{3,4}\b"  # screen resolutions (e.g. 1920x720)
    r"|\bbluetooth\s+\d+(?:[.,]\d+)?\b"
    r"|\bandroid\s+\d+(?:[.,]\d+)?\b"
    r"|\bwi-?fi\s+\d+[a-z]?\b"
    r"|\b\d+(?:[.,]\d+)?\s*(?:gb|tb|mb|ghz|mhz|v|w|a|mm|cm|hz|fps)\b"
    r"|\b\d+(?:[.,]\d+)?(?:\"|''|\s*tommer)\b"
    r"|\b[12]-?din\b"
    r"|\bAZ-[A-Z0-9-]{2,}\b"
    r"|\b(?:E[3-9]\d|F[1-9]\d|G[0-3]\d|W20[3-6]|W21[1-4]|B[6-9]|Mk[4-8])\b"
    r")",
    re.I,
)


def _normalize_spec_token(raw: str) -> str:
    low = re.sub(r"\s+", "", raw.strip().lower()).replace(",", ".").replace("×", "x")
    low = low.replace("''", '"').replace("tommer", '"').replace("wi-fi", "wifi")
    return low


def extract_spec_tokens(text: str) -> Counter[str]:
    return Counter(_normalize_spec_token(m.group(0)) for m in _SPEC_TOKEN_RE.finditer(str(text or "")))


def _strip_proper_nouns(text: str, allowlist: tuple[str, ...]) -> str:
    cleaned = str(text or "")
    for noun in allowlist:
        if noun:
            cleaned = re.sub(re.escape(noun), " ", cleaned, flags=re.I)
    return cleaned


def _strip_html_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", str(text or ""))


def validate_translation(
    source: str,
    translated: str,
    *,
    content_kind: str = "product_desc",
    glossary: GlossaryPack | None = None,
    market_pack: MarketPack | None = None,
    allow_unresolved_placeholders: bool = False,
    check_spec_invariance: bool = True,
    coherence_context: dict[str, object] | None = None,
) -> ValidationResult:
    """Run all Stage 1 deterministic hard checks on a candidate Danish translation."""
    gl = glossary or load_glossary()
    mp = market_pack or load_market_pack("dk")
    src = str(source or "")
    dst = str(translated or "")
    kind = str(content_kind or "product_desc").strip().lower()

    hard_errors: list[str] = []
    warnings: list[str] = []

    if src.strip() and not dst.strip():
        return ValidationResult(ok=False, hard_errors=("empty_translation",))

    # 1. Exact placeholder parity (%s, %1$s, {var}, [shortcode])
    dst_for_ph = _UNRESOLVED_DK_TOKEN_RE.sub("", dst) if allow_unresolved_placeholders else dst
    ph_ok, ph_errs = verify_placeholders(src, dst_for_ph)
    if not ph_ok:
        hard_errors.extend(ph_errs)

    # 2. Structural integrity (HTML / JSON / PO)
    if kind in {"product_desc", "page_html", "elementor_html", "woo_email"} and "<" in src:
        html_ok, html_errs = check_html_tag_parity(src, dst)
        if not html_ok:
            hard_errors.extend(html_errs)
    elif kind == "elementor_json":
        try:
            parsed = json.loads(dst)
            if not isinstance(parsed, list):
                hard_errors.append("elementor_json_not_list")
        except json.JSONDecodeError as exc:
            hard_errors.append(f"elementor_json_invalid:{exc.msg}")
    elif kind == "gettext_po":
        parsed_po = parse_po_file(dst)
        if not parsed_po:
            hard_errors.append("po_parse_empty")

    # 3. SEO length bounds (aligned with seo/policy.py)
    plain_dst = _strip_html_tags(dst).strip()
    plain_src = _strip_html_tags(src).strip()
    if kind == "seo_title":
        if len(plain_dst) > SEO_TITLE_MAX:
            hard_errors.append(f"seo_title_too_long:{len(plain_dst)}>{SEO_TITLE_MAX}")
        elif len(plain_dst) < SEO_TITLE_MIN:
            warnings.append(f"seo_title_short:{len(plain_dst)}<{SEO_TITLE_MIN}")
    elif kind == "seo_meta_desc":
        if len(plain_dst) > META_DESC_MAX:
            hard_errors.append(f"seo_meta_desc_too_long:{len(plain_dst)}>{META_DESC_MAX}")
        elif len(plain_dst) < META_DESC_MIN:
            warnings.append(f"seo_meta_desc_short:{len(plain_dst)}<{META_DESC_MIN}")
    elif kind == "media_alt":
        if len(plain_dst) > ALT_TEXT_MAX:
            hard_errors.append(f"media_alt_too_long:{len(plain_dst)}>{ALT_TEXT_MAX}")
        elif len(plain_dst) < ALT_TEXT_MIN:
            hard_errors.append(f"media_alt_too_short:{len(plain_dst)}<{ALT_TEXT_MIN}")

    # 4. Technical spec, model-year, chassis code & SKU invariance (zero hallucination)
    if check_spec_invariance and kind not in {"legal_page"}:
        src_specs = extract_spec_tokens(plain_src)
        dst_specs = extract_spec_tokens(plain_dst)
        for tok, cnt in sorted(src_specs.items()):
            if dst_specs.get(tok, 0) < cnt:
                hard_errors.append(f"spec_missing_or_altered:{tok}")
        for tok, cnt in sorted(dst_specs.items()):
            if src_specs.get(tok, 0) < cnt:
                hard_errors.append(f"spec_fabricated:{tok}")

    # 5. Bokmål leakage & Norwegian postposed possessive guard
    for m in _BOKMAL_LEAK_RE.finditer(plain_dst):
        hard_errors.append(f"bokmal_leak:{m.group(0).lower()}")
    for m in _POSTPOSED_POSSESSIVE_RE.finditer(plain_dst):
        hard_errors.append(f"bokmal_postposed_possessive:{m.group(0).lower()}")

    # 6. False-friend guard
    for ff_key, pat in _FALSE_FRIEND_UNCONDITIONAL_RE.items():
        if pat.search(plain_dst):
            rec = gl.false_friends.get(ff_key, {}).get("use_instead", "")
            hard_errors.append(f"false_friend:{ff_key}->use:{rec}")
    if _ENKEL_RE.search(plain_src) and _ENKEL_RE.search(plain_dst):
        hard_errors.append("false_friend:enkel->use:nem")
    if _STOTTE_RE.search(plain_src) and _STOTTE_RE.search(plain_dst):
        warnings.append("false_friend_review:støtte->prefer:understøtter")

    # 7. Swedish-taint guard
    dst_no_nouns = _strip_proper_nouns(plain_dst, gl.proper_noun_allowlist)
    if _SWEDISH_CHAR_RE.search(dst_no_nouns):
        hard_errors.append("swedish_taint:chars_ae_oe")
    for m in _SWEDISH_WORD_RE.finditer(dst_no_nouns):
        hard_errors.append(f"swedish_taint:{m.group(0).lower()}")

    # 8. Source-market, Norwegian law (incl. 5-year reklamasjonsrett), payment & carrier leakage
    for m in _MARKET_LEAK_RE.finditer(dst):
        hard_errors.append(f"market_leak:{m.group(0)}")
    for m in _MARKET_LEAK_CASE_SENSITIVE_RE.finditer(dst):
        hard_errors.append(f"market_leak:{m.group(0)}")
    for forbidden in (
        *mp.forbidden_tax_claims,
        *mp.forbidden_source_law_terms,
        *mp.forbidden_payments,
        *mp.forbidden_carriers,
        *mp.forbidden_source_domains,
    ):
        if not forbidden:
            continue
        flags = 0 if forbidden in _CASE_SENSITIVE_FORBIDDEN else re.I
        if re.search(rf"(?<!\w){re.escape(forbidden)}(?!\w)", dst, flags):
            tag = f"market_pack_forbidden:{forbidden}"
            if tag not in hard_errors:
                hard_errors.append(tag)

    # 9. Unresolved {{AZOM_DK_*}} placeholders
    if not allow_unresolved_placeholders:
        for m in _UNRESOLVED_DK_TOKEN_RE.finditer(dst):
            hard_errors.append(f"unresolved_market_placeholder:{m.group(0)}")

    # 10. Glossary do-not-translate lock preservation
    for locked in gl.do_not_translate:
        if locked.lower() in plain_src.lower() and locked.lower() not in plain_dst.lower():
            hard_errors.append(f"glossary_dnt_lost:{locked}")

    # 11. Cross-entity coherence check for SEO titles / media alt text
    if coherence_context and kind in {"seo_title", "media_alt"}:
        canon_title = str(coherence_context.get("canonical_da_title") or "").strip().lower()
        focus_kw = str(coherence_context.get("focus_keyword") or "").strip().lower()
        ref_tokens = {
            tok
            for tok in re.findall(r"[a-z0-9æøå]{3,}", f"{canon_title} {focus_kw}")
            if tok not in {"med", "til", "for", "den", "det", "og", "som", "fra"}
        }
        dst_tokens = set(re.findall(r"[a-z0-9æøå]{3,}", plain_dst.lower()))
        if ref_tokens and not (ref_tokens & dst_tokens):
            warnings.append("coherence_drift:missing_canonical_title_or_keyword")

    # Deduplicate preserving order
    dedup_errors = tuple(dict.fromkeys(hard_errors))
    dedup_warnings = tuple(dict.fromkeys(warnings))
    return ValidationResult(ok=len(dedup_errors) == 0, hard_errors=dedup_errors, warnings=dedup_warnings)
