"""Configuration loader and fail-closed runtime gates for ``ecom_ops.i18n``."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ecom_ops.runtime_env import env_flag

_log = logging.getLogger("ecom_ops.i18n.config")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def i18n_config_dir() -> Path:
    env_dir = (os.environ.get("AZOM_CONFIG_DIR") or "").strip()
    if env_dir:
        candidate = Path(env_dir) / "i18n"
        if candidate.is_dir():
            return candidate
    return _repo_root() / "config" / "i18n"


def is_mock_mode() -> bool:
    """Return True unless ``AZOM_USE_MOCK`` is explicitly disabled."""
    raw = (os.environ.get("AZOM_USE_MOCK") or "").strip().lower()
    if not raw:
        return True
    return raw in {"1", "true", "yes", "on"}


def i18n_kill_active() -> bool:
    return env_flag("AZOM_I18N_KILL", default=False)


def i18n_live_enabled() -> bool:
    """Fail-closed live gate: requires mock off, kill unset, and ``AZOM_I18N_LIVE_ENABLED=1``."""
    if i18n_kill_active():
        return False
    if is_mock_mode():
        return False
    return env_flag("AZOM_I18N_LIVE_ENABLED", default=False)


def _read_yaml(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, yaml.YAMLError) as exc:
        _log.warning("Failed loading i18n YAML %s: %s", path.name, type(exc).__name__)
        return {}


@dataclass(frozen=True)
class I18nBudgetsConfig:
    per_job_usd_cap: float = 50.0
    monthly_usd_cap: float = 75.0
    warn_ratio: float = 0.8
    max_calls_per_job: int = 2500
    max_retries_per_item: int = 2


@dataclass(frozen=True)
class I18nPacerConfig:
    rpm_limit: int = 20
    tpm_limit: int = 80000
    max_concurrent_workers: int = 2
    base_backoff_s: float = 2.0
    max_backoff_s: float = 60.0


@dataclass(frozen=True)
class I18nQaConfig:
    critic_min_score: float = 4.0
    sample_rate: float = 0.15
    max_sample_defect_rate: float = 0.05
    max_auto_revisions: int = 2
    mandatory_review_scopes: tuple[str, ...] = (
        "legal_page",
        "homepage",
        "navigation",
        "footer",
        "checkout_email",
        "top_products_20",
        "seo_templates",
    )


@dataclass(frozen=True)
class LocalizationConfig:
    schema_version: int = 1
    source_market: str = "no"
    source_lang: str = "nb"
    target_market: str = "dk"
    target_lang: str = "da"
    budgets: I18nBudgetsConfig = field(default_factory=I18nBudgetsConfig)
    pacer: I18nPacerConfig = field(default_factory=I18nPacerConfig)
    qa: I18nQaConfig = field(default_factory=I18nQaConfig)
    po_strings_per_call: int = 30
    seo_meta_per_call: int = 15
    ui_strings_per_call: int = 30
    default_fx_nok_to_dkk: float = 0.65
    rounding_strategy: str = "nearest_10_minus_1"
    clear_sale_on_launch: bool = True


@dataclass(frozen=True)
class GlossaryPack:
    version: str
    source_lang: str
    target_lang: str
    locale: str
    style_rules: tuple[str, ...]
    do_not_translate: tuple[str, ...]
    preferred_terms: dict[str, str]
    false_friends: dict[str, dict[str, str]]
    proper_noun_allowlist: tuple[str, ...]


@dataclass(frozen=True)
class MarketPack:
    version: str
    market: str
    locale: str
    hreflang: str
    domain: str
    support_email: str
    currency: str
    currency_symbol: str
    vat_percent: int
    eu_internal_market: bool
    forbidden_tax_claims: tuple[str, ...]
    withdrawal_days: int
    withdrawal_term: str
    statutory_claim_years: int
    statutory_claim_term: str
    forbidden_source_law_terms: tuple[str, ...]
    allowed_payments: tuple[str, ...]
    forbidden_payments: tuple[str, ...]
    allowed_carriers: tuple[str, ...]
    forbidden_carriers: tuple[str, ...]
    forbidden_source_domains: tuple[str, ...]
    fx_nok_to_dkk: float
    rounding: str
    strip_cloned_sale_price: bool
    raw: dict[str, Any] = field(default_factory=dict)


def load_localization_config(path: Path | None = None) -> LocalizationConfig:
    cfg_path = path or (i18n_config_dir() / "localization.yaml")
    raw = _read_yaml(cfg_path)
    b = raw.get("budgets") if isinstance(raw.get("budgets"), dict) else {}
    p = raw.get("pacer") if isinstance(raw.get("pacer"), dict) else {}
    q = raw.get("qa") if isinstance(raw.get("qa"), dict) else {}
    bat = raw.get("batching") if isinstance(raw.get("batching"), dict) else {}
    pr = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}

    src_mkt = raw.get("source_market", "no")
    if src_mkt is False:
        src_mkt = "no"
    scopes_raw = q.get("mandatory_review_scopes")
    scopes = (
        tuple(str(x).strip() for x in scopes_raw if str(x or "").strip())
        if isinstance(scopes_raw, list)
        else I18nQaConfig().mandatory_review_scopes
    )
    return LocalizationConfig(
        schema_version=int(raw.get("schema_version") or 1),
        source_market=str(src_mkt or "no").strip().lower(),
        source_lang=str(raw.get("source_lang") or "nb").strip().lower(),
        target_market=str(raw.get("target_market") or "dk").strip().lower(),
        target_lang=str(raw.get("target_lang") or "da").strip().lower(),
        budgets=I18nBudgetsConfig(
            per_job_usd_cap=float(b.get("per_job_usd_cap", 50.0)),
            monthly_usd_cap=float(b.get("monthly_usd_cap", 75.0)),
            warn_ratio=float(b.get("warn_ratio", 0.8)),
            max_calls_per_job=int(b.get("max_calls_per_job", 2500)),
            max_retries_per_item=int(b.get("max_retries_per_item", 2)),
        ),
        pacer=I18nPacerConfig(
            rpm_limit=int(p.get("rpm_limit", 20)),
            tpm_limit=int(p.get("tpm_limit", 80000)),
            max_concurrent_workers=int(p.get("max_concurrent_workers", 2)),
            base_backoff_s=float(p.get("base_backoff_s", 2.0)),
            max_backoff_s=float(p.get("max_backoff_s", 60.0)),
        ),
        qa=I18nQaConfig(
            critic_min_score=float(q.get("critic_min_score", 4.0)),
            sample_rate=float(q.get("sample_rate", 0.15)),
            max_sample_defect_rate=float(q.get("max_sample_defect_rate", 0.05)),
            max_auto_revisions=int(q.get("max_auto_revisions", 2)),
            mandatory_review_scopes=scopes,
        ),
        po_strings_per_call=int(bat.get("po_strings_per_call", 30)),
        seo_meta_per_call=int(bat.get("seo_meta_per_call", 15)),
        ui_strings_per_call=int(bat.get("ui_strings_per_call", 30)),
        default_fx_nok_to_dkk=float(pr.get("default_fx_nok_to_dkk", 0.65)),
        rounding_strategy=str(pr.get("rounding_strategy") or "nearest_10_minus_1"),
        clear_sale_on_launch=bool(pr.get("clear_sale_on_launch", True)),
    )


def load_glossary(path: Path | None = None) -> GlossaryPack:
    cfg_path = path or (i18n_config_dir() / "da_dk_glossary.yaml")
    raw = _read_yaml(cfg_path)
    pref_raw = raw.get("preferred_terms") if isinstance(raw.get("preferred_terms"), dict) else {}
    ff_raw = raw.get("false_friends") if isinstance(raw.get("false_friends"), dict) else {}
    false_friends: dict[str, dict[str, str]] = {}
    for word, meta in ff_raw.items():
        if isinstance(meta, dict):
            false_friends[str(word).strip().lower()] = {
                str(k): str(v) for k, v in meta.items()
            }
    return GlossaryPack(
        version=str(raw.get("version") or "1.0"),
        source_lang=str(raw.get("source_lang") or "nb").strip().lower(),
        target_lang=str(raw.get("target_lang") or "da").strip().lower(),
        locale=str(raw.get("locale") or "da_DK"),
        style_rules=tuple(str(x) for x in (raw.get("style_rules") or []) if str(x or "").strip()),
        do_not_translate=tuple(
            str(x) for x in (raw.get("do_not_translate") or []) if str(x or "").strip()
        ),
        preferred_terms={str(k).strip().lower(): str(v).strip() for k, v in pref_raw.items()},
        false_friends=false_friends,
        proper_noun_allowlist=tuple(
            str(x) for x in (raw.get("proper_noun_allowlist") or []) if str(x or "").strip()
        ),
    )


def load_market_pack(market: str = "dk", path: Path | None = None) -> MarketPack:
    mkt = str(market or "dk").strip().lower()
    cfg_path = path or (i18n_config_dir() / f"market_{mkt}.yaml")
    raw = _read_yaml(cfg_path)
    site = raw.get("site") if isinstance(raw.get("site"), dict) else {}
    tax = raw.get("tax_customs") if isinstance(raw.get("tax_customs"), dict) else {}
    legal = raw.get("legal") if isinstance(raw.get("legal"), dict) else {}
    pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
    omnibus = pricing.get("omnibus_guard") if isinstance(pricing.get("omnibus_guard"), dict) else {}
    payments = raw.get("payments") if isinstance(raw.get("payments"), dict) else {}
    shipping = raw.get("shipping") if isinstance(raw.get("shipping"), dict) else {}
    return MarketPack(
        version=str(raw.get("version") or "1.0"),
        market=str(raw.get("market") or mkt).strip().lower(),
        locale=str(raw.get("locale") or "da_DK"),
        hreflang=str(raw.get("hreflang") or "da-DK"),
        domain=str(site.get("domain") or f"azom.{mkt}"),
        support_email=str(site.get("support_email") or f"support@azom.{mkt}"),
        currency=str(site.get("currency") or "DKK"),
        currency_symbol=str(site.get("currency_symbol") or "kr."),
        vat_percent=int(tax.get("vat_percent") or 25),
        eu_internal_market=bool(tax.get("eu_internal_market", True)),
        forbidden_tax_claims=tuple(str(x) for x in (tax.get("forbidden_claims") or [])),
        withdrawal_days=int(legal.get("withdrawal_days") or 14),
        withdrawal_term=str(legal.get("withdrawal_term") or "14 dages fortrydelsesret"),
        statutory_claim_years=int(legal.get("statutory_claim_years") or 2),
        statutory_claim_term=str(legal.get("statutory_claim_term") or "2 års reklamationsret"),
        forbidden_source_law_terms=tuple(
            str(x) for x in (legal.get("forbidden_source_law_terms") or [])
        ),
        allowed_payments=tuple(str(x) for x in (payments.get("allowed") or [])),
        forbidden_payments=tuple(str(x) for x in (payments.get("forbidden") or [])),
        allowed_carriers=tuple(str(x) for x in (shipping.get("allowed_carriers") or [])),
        forbidden_carriers=tuple(str(x) for x in (shipping.get("forbidden_carriers") or [])),
        forbidden_source_domains=tuple(
            str(x) for x in (raw.get("forbidden_source_domains") or [])
        ),
        fx_nok_to_dkk=float(pricing.get("fx_nok_to_dkk") or 0.65),
        rounding=str(pricing.get("rounding") or "nearest_10_minus_1"),
        strip_cloned_sale_price=bool(omnibus.get("strip_cloned_sale_price", True)),
        raw=raw,
    )


def select_glossary_for_text(
    source_text: str,
    glossary: GlossaryPack | None = None,
    *,
    max_terms: int = 25,
) -> dict[str, Any]:
    """Return a compact, matched glossary slice to keep prompts under 8000 chars."""
    gl = glossary or load_glossary()
    low = (source_text or "").lower()
    matched_terms: dict[str, str] = {}
    for src_term, tgt_term in gl.preferred_terms.items():
        if src_term in low:
            matched_terms[src_term] = tgt_term
            if len(matched_terms) >= max_terms:
                break
    matched_dnt = [t for t in gl.do_not_translate if t.lower() in low]
    return {
        "version": gl.version,
        "do_not_translate": matched_dnt or list(gl.do_not_translate[:10]),
        "preferred_terms": matched_terms,
        "false_friends": {
            w: meta.get("use_instead", "")
            for w, meta in gl.false_friends.items()
            if w in low
        },
        "style_rules": list(gl.style_rules),
    }


def load_legal_template(name: str, *, locale: str = "da_dk") -> str:
    """Load a human-approved Danish legal HTML template from ``config/i18n/templates``."""
    clean = str(name or "").strip().lower().removesuffix(".html")
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise ValueError(f"Invalid legal template name: {name!r}")
    path = i18n_config_dir() / "templates" / locale.lower() / f"{clean}.html"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"Legal template not found: {path}")
    return path.read_text(encoding="utf-8")
