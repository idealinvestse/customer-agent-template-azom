"""Single-tenant customer profile. Missing file → Azom defaults (fail-closed unchanged)."""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from ecom_ops.config import _config_dir

DEFAULT_VIEWER = "jonatan"
DEFAULT_ADMIN = "oscar"
DEFAULT_CUSTOMER = "azom"

DEFAULT_MARKETS: tuple[str, ...] = ("se", "no", "dk")
DEFAULT_LANGUAGES: tuple[str, ...] = ("sv", "nb", "da")
DEFAULT_PRODUCT_PATH_PREFIXES: tuple[str, ...] = (
    "produkt",
    "product",
    "produkter",
    "products",
    "vare",
    "shop",
    "p",
    "artikel",
)
DEFAULT_NEUTRAL_SEARCH_STOP_TOKENS: tuple[str, ...] = (
    "pro",
    "plus",
    "max",
    "universal",
    "till",
    "til",
    "for",
    "för",
    "med",
    "och",
    "og",
    "mit",
    "und",
    "der",
    "die",
    "das",
    "and",
    "the",
)
DEFAULT_GENERIC_SEARCH_STOP_TOKENS: tuple[str, ...] = (
    "azom",
    "multimedia",
    "spiller",
    "spelare",
    "bilstereo",
    "bilradio",
    "radio",
    "stereo",
    "enhet",
    "skärm",
    "skarm",
    "skjerm",
    "dab",
    "dab+",
    "gps",
    "ips",
    "hd",
    "qled",
    "2din",
    "1din",
    "carplay",
    "android",
    "auto",
    "pro",
    "plus",
    "max",
    "universal",
    "till",
    "til",
    "for",
    "för",
    "med",
    "och",
    "og",
)
DEFAULT_DOMAIN_TOPICS: tuple[str, ...] = (
    "bilstereo",
    "carplay",
    "android auto",
    "bilmultimedia",
)
DEFAULT_NICHE_TERMS: tuple[str, ...] = (
    "trådlös carplay",
    "carplay adapter",
    "android auto",
    "dab+",
)
DEFAULT_DOMAINS: tuple[str, ...] = ("azom.se", "azom.no", "azom.dk")
DEFAULT_SAMPLE_CITIES: tuple[str, ...] = ("Oslo", "Stockholm")

_MARKET_CURRENCY_MAP: dict[str, str] = {
    "se": "SEK",
    "no": "NOK",
    "dk": "DKK",
    "de": "EUR",
    "at": "EUR",
    "fr": "EUR",
    "nl": "EUR",
    "fi": "EUR",
    "be": "EUR",
    "es": "EUR",
    "it": "EUR",
    "pt": "EUR",
    "ie": "EUR",
    "lu": "EUR",
    "ch": "CHF",
    "uk": "GBP",
    "gb": "GBP",
    "us": "USD",
}

_MARKET_CITY_MAP: dict[str, str] = {
    "no": "Oslo",
    "se": "Stockholm",
    "dk": "København",
    "de": "Berlin",
    "at": "Wien",
    "ch": "Zürich",
    "fi": "Helsinki",
    "fr": "Paris",
    "nl": "Amsterdam",
    "uk": "London",
    "gb": "London",
    "us": "New York",
}

_MARKET_LANGUAGE_MAP: dict[str, str] = {
    "se": "sv",
    "no": "nb",
    "dk": "da",
    "de": "de",
    "at": "de",
    "ch": "de",
    "fi": "fi",
    "fr": "fr",
    "nl": "nl",
    "uk": "en",
    "gb": "en",
    "us": "en",
}

_log = logging.getLogger(__name__)
_PROFILE_CACHE_LOCK = threading.RLock()
_PROFILE_CACHE: dict[tuple[str, int | None], CustomerProfile] = {}


def _clean_str_tuple(raw: Any, *, lower: bool = False) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, Sequence):
        items = [str(x or "").strip() for x in raw]
    else:
        return ()
    out: list[str] = []
    for item in items:
        val = item.lower() if lower else item
        if val and val not in out:
            out.append(val)
    return tuple(out)


def _clean_markets_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw_items: Sequence[Any] = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, Sequence):
        raw_items = raw
    else:
        return ()
    out: list[str] = []
    for item in raw_items:
        # PyYAML (YAML 1.1) parses unquoted `no`/`NO` as boolean False.
        if item is False:
            val = "no"
        else:
            val = str(item or "").strip().lower()
        if val and val not in out:
            out.append(val)
    return tuple(out)


def _infer_currency_for_markets(markets: tuple[str, ...]) -> str:
    for m in markets:
        curr = _MARKET_CURRENCY_MAP.get(m.lower())
        if curr:
            return curr
    return "SEK"


def _infer_languages_for_markets(markets: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for m in markets:
        lang = _MARKET_LANGUAGE_MAP.get(m.lower(), m.lower())
        if lang and lang not in out:
            out.append(lang)
    return tuple(out) or DEFAULT_LANGUAGES


def _infer_sample_cities_for_markets(markets: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for m in markets:
        city = _MARKET_CITY_MAP.get(m.lower())
        if city and city not in out:
            out.append(city)
    return tuple(out) or ("Stockholm",)


def _default_sample_order_prefix(customer: str) -> str:
    if customer.strip().lower() == DEFAULT_CUSTOMER:
        return "AZ-TEST"
    code = re.sub(r"[^A-Z0-9]", "", customer.strip().upper())[:4] or "STORE"
    return f"{code}-TEST"


@dataclass(frozen=True)
class CustomerProfile:
    customer: str = DEFAULT_CUSTOMER
    brand: str = "Azom"
    markets: tuple[str, ...] = DEFAULT_MARKETS
    languages: tuple[str, ...] = DEFAULT_LANGUAGES
    viewer_actor: str = DEFAULT_VIEWER
    admin_actor: str = DEFAULT_ADMIN
    operator_actor: str = "agent"
    order_status_url_template: str = "https://azom.se/order-status/?order_id={order_id}"
    default_currency: str = "SEK"
    domains: tuple[str, ...] = DEFAULT_DOMAINS
    default_site_id: str = DEFAULT_CUSTOMER
    product_path_prefixes: tuple[str, ...] = DEFAULT_PRODUCT_PATH_PREFIXES
    generic_search_stop_tokens: tuple[str, ...] = DEFAULT_GENERIC_SEARCH_STOP_TOKENS
    domain_topics: tuple[str, ...] = DEFAULT_DOMAIN_TOPICS
    niche_terms: tuple[str, ...] = DEFAULT_NICHE_TERMS
    sample_order_prefix: str = "AZ-TEST"
    sample_cities: tuple[str, ...] = DEFAULT_SAMPLE_CITIES
    free_shipping_threshold: float = 1000.0

    def actor_usernames(self) -> tuple[str, str]:
        return (self.viewer_actor, self.admin_actor)

    def order_status_url(self, order_id: str) -> str:
        tmpl = self.order_status_url_template or (
            f"https://{self.domain_for_market(self.markets[0] if self.markets else 'se')}/order-status/?order_id={{order_id}}"
        )
        return tmpl.format(order_id=order_id)

    def domain_for_market(self, market: str | None = None) -> str:
        mkt = str(market or (self.markets[0] if self.markets else "se")).strip().lower()
        for dom in self.domains:
            clean = dom.strip().lower().lstrip(".")
            if clean.endswith(f".{mkt}"):
                return clean
        if self.order_status_url_template:
            host = (urlparse(self.order_status_url_template).hostname or "").strip().lower()
            if host and host.endswith(f".{mkt}"):
                return host
        if self.domains and mkt not in _MARKET_CURRENCY_MAP:
            return self.domains[0]
        slug = re.sub(r"[^a-z0-9-]", "", self.customer.strip().lower()) or DEFAULT_CUSTOMER
        return f"{slug}.{mkt}"

    def resolve_default_site_id(self, sites: Sequence[Any] | None = None) -> str:
        if self.default_site_id:
            return self.default_site_id
        if sites:
            first_id = str(getattr(sites[0], "id", "") or "").strip()
            if first_id:
                return first_id
        return self.customer or DEFAULT_CUSTOMER


def _default_profile() -> CustomerProfile:
    return CustomerProfile()


def clear_profile_cache() -> None:
    """Clear the cached ``CustomerProfile`` entries (used in tests)."""
    with _PROFILE_CACHE_LOCK:
        _PROFILE_CACHE.clear()


def load_profile(path: Path | None = None) -> CustomerProfile:
    cfg = Path(path) if path is not None else (_config_dir() / "profile.yaml")
    if cfg.is_symlink():
        _log.warning("Refusing symlinked profile.yaml at %s", cfg)
        return _default_profile()
    try:
        resolved_key = str(cfg.resolve())
    except OSError:
        resolved_key = str(cfg)
    try:
        mtime_ns = int(cfg.stat().st_mtime_ns) if cfg.is_file() else None
    except OSError:
        mtime_ns = None

    cache_key = (resolved_key, mtime_ns)
    with _PROFILE_CACHE_LOCK:
        cached = _PROFILE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    if not cfg.is_file():
        prof = _default_profile()
        with _PROFILE_CACHE_LOCK:
            _PROFILE_CACHE[cache_key] = prof
        return prof
    try:
        raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        _log.warning("Failed loading profile.yaml from %s: %s", cfg, type(exc).__name__)
        return _default_profile()
    if not isinstance(raw, dict):
        return _default_profile()

    actors = raw.get("actors") if isinstance(raw.get("actors"), dict) else {}
    customer = str(raw.get("customer") or DEFAULT_CUSTOMER).strip() or DEFAULT_CUSTOMER
    is_azom = customer.lower() == DEFAULT_CUSTOMER
    brand = str(raw.get("brand") or ("Azom" if is_azom else customer.title())).strip()

    raw_markets = _clean_markets_tuple(raw.get("markets"))
    markets = raw_markets or DEFAULT_MARKETS

    raw_languages = _clean_str_tuple(raw.get("languages"), lower=True)
    if raw_languages:
        languages = raw_languages
    elif is_azom and markets == DEFAULT_MARKETS:
        languages = DEFAULT_LANGUAGES
    else:
        languages = _infer_languages_for_markets(markets)

    raw_currency = str(raw.get("default_currency") or "").strip().upper()
    if raw_currency:
        default_currency = raw_currency
    elif is_azom:
        default_currency = "SEK"
    else:
        default_currency = _infer_currency_for_markets(markets)

    raw_domains = _clean_str_tuple(raw.get("domains"), lower=True)
    if raw_domains:
        domains = raw_domains
    elif is_azom and markets == DEFAULT_MARKETS:
        domains = DEFAULT_DOMAINS
    else:
        cust_slug = re.sub(r"[^a-z0-9-]", "", customer.lower()) or DEFAULT_CUSTOMER
        domains = tuple(f"{cust_slug}.{m}" for m in markets)

    raw_prefixes = _clean_str_tuple(raw.get("product_path_prefixes"), lower=True)
    product_path_prefixes = raw_prefixes or DEFAULT_PRODUCT_PATH_PREFIXES

    raw_topics = _clean_str_tuple(raw.get("domain_topics"), lower=False)
    if raw_topics:
        domain_topics = raw_topics
    elif is_azom:
        domain_topics = DEFAULT_DOMAIN_TOPICS
    else:
        domain_topics = ()

    raw_niche = _clean_str_tuple(raw.get("niche_terms"), lower=False)
    if raw_niche:
        niche_terms = raw_niche
    elif is_azom and not raw_topics:
        niche_terms = DEFAULT_NICHE_TERMS
    else:
        niche_terms = domain_topics

    brand_tokens = tuple(
        tok
        for tok in re.findall(r"[a-z0-9åäöøæüöß+-]+", f"{customer} {brand}".lower())
        if len(tok) >= 2
    )
    if "generic_search_stop_tokens" in raw and raw.get("generic_search_stop_tokens") is not None:
        custom_stops = _clean_str_tuple(raw.get("generic_search_stop_tokens"), lower=True)
        stop_list: list[str] = []
        for tok in (*brand_tokens, *custom_stops, *DEFAULT_NEUTRAL_SEARCH_STOP_TOKENS):
            if tok and tok not in stop_list:
                stop_list.append(tok)
        generic_search_stop_tokens = tuple(stop_list)
    else:
        # Backwards-compatible fallback (includes azom, carplay, dab+ when omitted in profile)
        stop_list = []
        for tok in (*brand_tokens, *DEFAULT_GENERIC_SEARCH_STOP_TOKENS):
            if tok and tok not in stop_list:
                stop_list.append(tok)
        generic_search_stop_tokens = tuple(stop_list)

    raw_order_prefix = str(raw.get("sample_order_prefix") or "").strip()
    sample_order_prefix = raw_order_prefix or _default_sample_order_prefix(customer)

    raw_cities = _clean_str_tuple(raw.get("sample_cities"), lower=False)
    if raw_cities:
        sample_cities = raw_cities
    elif is_azom:
        sample_cities = DEFAULT_SAMPLE_CITIES
    else:
        sample_cities = _infer_sample_cities_for_markets(markets)

    raw_threshold = raw.get("free_shipping_threshold")
    free_shipping_threshold = 1000.0
    if raw_threshold is not None and not isinstance(raw_threshold, bool):
        try:
            parsed_thr = float(raw_threshold)
            if math.isfinite(parsed_thr) and parsed_thr >= 0:
                free_shipping_threshold = parsed_thr
        except (TypeError, ValueError):
            pass

    raw_default_site = str(raw.get("default_site_id") or "").strip().lower()
    default_site_id = raw_default_site or customer.lower()

    raw_tmpl = str(raw.get("order_status_url_template") or "").strip()
    if raw_tmpl:
        order_status_url_template = raw_tmpl
    elif is_azom:
        order_status_url_template = "https://azom.se/order-status/?order_id={order_id}"
    else:
        primary_dom = domains[0] if domains else f"{customer.lower()}.com"
        order_status_url_template = f"https://{primary_dom}/order-status/?order_id={{order_id}}"

    prof = CustomerProfile(
        customer=customer,
        brand=brand,
        markets=markets,
        languages=languages,
        viewer_actor=str(actors.get("viewer") or DEFAULT_VIEWER),
        admin_actor=str(actors.get("admin") or DEFAULT_ADMIN),
        operator_actor=str(actors.get("operator") or "agent"),
        order_status_url_template=order_status_url_template,
        default_currency=default_currency,
        domains=domains,
        default_site_id=default_site_id,
        product_path_prefixes=product_path_prefixes,
        generic_search_stop_tokens=generic_search_stop_tokens,
        domain_topics=domain_topics,
        niche_terms=niche_terms,
        sample_order_prefix=sample_order_prefix,
        sample_cities=sample_cities,
        free_shipping_threshold=free_shipping_threshold,
    )
    with _PROFILE_CACHE_LOCK:
        _PROFILE_CACHE[cache_key] = prof
    return prof


def reload_profile() -> None:
    """Clear profile cache so subsequent ``load_profile()`` reads fresh YAML."""
    clear_profile_cache()


__all__ = [
    "CustomerProfile",
    "DEFAULT_ADMIN",
    "DEFAULT_CUSTOMER",
    "DEFAULT_DOMAINS",
    "DEFAULT_DOMAIN_TOPICS",
    "DEFAULT_GENERIC_SEARCH_STOP_TOKENS",
    "DEFAULT_LANGUAGES",
    "DEFAULT_MARKETS",
    "DEFAULT_NEUTRAL_SEARCH_STOP_TOKENS",
    "DEFAULT_NICHE_TERMS",
    "DEFAULT_PRODUCT_PATH_PREFIXES",
    "DEFAULT_SAMPLE_CITIES",
    "DEFAULT_VIEWER",
    "clear_profile_cache",
    "load_profile",
    "reload_profile",
]
