"""Load the local WordPress site registry without storing secret values."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse

import yaml

from ecom_ops.wp_ops.config import config_dir_path, data_dir_path, is_mock_mode
from ecom_ops.wp_ops.models import Site, parse_site


def config_dir() -> Path:
    return config_dir_path()


def load_sites(
    path: Path | None = None,
    *,
    data_dir: Path | None = None,
    apply_overlay: bool = True,
) -> tuple[Site, ...]:
    if path is not None:
        file_path = Path(path)
    else:
        config_root = config_dir()
        if is_mock_mode():
            mock_registry = config_root / "wp_sites.mock.yaml"
            file_path = mock_registry if mock_registry.is_file() else config_root / "wp_sites.yaml"
        else:
            data_root = data_dir_path(data_dir)
            runtime_registry = data_root / "wp_sites.yaml"
            file_path = runtime_registry if runtime_registry.is_file() else config_root / "wp_sites.yaml"
    if not file_path.is_file():
        return ()
    loaded = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError("wp_sites.yaml must be a mapping")
    rows = loaded.get("sites")
    if rows is None:
        return ()
    if not isinstance(rows, list):
        raise ValueError("wp_sites.yaml sites must be a list")
    sites = tuple(parse_site(row) for row in rows)
    seen: set[str] = set()
    refs: set[str] = set()
    for site in sites:
        if site.id in seen:
            raise ValueError(f"duplicate site id: {site.id}")
        if site.secret_ref in refs:
            raise ValueError(f"duplicate secret_ref: {site.secret_ref}")
        seen.add(site.id)
        refs.add(site.secret_ref)
    _validate_site_pairings(sites)
    if not apply_overlay:
        return sites
    from ecom_ops.wp_ops.ssh_settings import apply_ssh_overlay

    return apply_ssh_overlay(sites, data_dir)


def _validate_site_pairings(sites: Sequence[Site]) -> None:
    """Validate 1:1 symmetric production <-> staging mirror pairings."""
    by_id = {site.id: site for site in sites}
    claimed_staging: dict[str, str] = {}
    claimed_prod: dict[str, str] = {}
    for site in sites:
        if site.staging_site_id:
            if site.environment != "production":
                raise ValueError(f"{site.id}: staging_site_id is only allowed on production sites")
            target = by_id.get(site.staging_site_id)
            if target is None:
                raise ValueError(
                    f"{site.id}: staging_site_id references unknown site {site.staging_site_id!r}"
                )
            if target.environment != "staging":
                raise ValueError(
                    f"{site.id}: staging_site_id {site.staging_site_id!r} must have environment 'staging'"
                )
            prev = claimed_staging.get(target.id)
            if prev is not None and prev != site.id:
                raise ValueError(
                    f"staging site {target.id!r} is paired with multiple production sites ({prev!r}, {site.id!r})"
                )
            claimed_staging[target.id] = site.id
            if target.production_site_id and target.production_site_id != site.id:
                raise ValueError(
                    f"{site.id}: asymmetric pairing with {target.id!r} "
                    f"(staging points to {target.production_site_id!r})"
                )
        if site.production_site_id:
            if site.environment != "staging":
                raise ValueError(f"{site.id}: production_site_id is only allowed on staging sites")
            target = by_id.get(site.production_site_id)
            if target is None:
                raise ValueError(
                    f"{site.id}: production_site_id references unknown site {site.production_site_id!r}"
                )
            if target.environment != "production":
                raise ValueError(
                    f"{site.id}: production_site_id {site.production_site_id!r} must have environment 'production'"
                )
            prev_prod = claimed_prod.get(target.id)
            if prev_prod is not None and prev_prod != site.id:
                raise ValueError(
                    f"production site {target.id!r} is paired with multiple staging sites ({prev_prod!r}, {site.id!r})"
                )
            claimed_prod[target.id] = site.id
            if target.staging_site_id and target.staging_site_id != site.id:
                raise ValueError(
                    f"{site.id}: asymmetric pairing with {target.id!r} "
                    f"(production points to {target.staging_site_id!r})"
                )


def site_by_id(sites: Sequence[Site], site_id: str) -> Site | None:
    for site in sites:
        if site.id == site_id:
            return site
    return None


def paired_staging_site(sites: Sequence[Site], prod_site_id: str) -> Site | None:
    """Return the paired staging mirror ``Site`` for a production site id, or ``None``."""
    prod = site_by_id(sites, prod_site_id)
    if prod is None or prod.environment != "production":
        return None
    if prod.staging_site_id:
        stg = site_by_id(sites, prod.staging_site_id)
        if stg is not None and stg.environment == "staging":
            return stg
    for candidate in sites:
        if candidate.environment == "staging" and candidate.production_site_id == prod.id:
            return candidate
    return None


def paired_production_site(sites: Sequence[Site], staging_site_id: str) -> Site | None:
    """Return the paired production ``Site`` for a staging mirror site id, or ``None``."""
    stg = site_by_id(sites, staging_site_id)
    if stg is None or stg.environment != "staging":
        return None
    if stg.production_site_id:
        prod = site_by_id(sites, stg.production_site_id)
        if prod is not None and prod.environment == "production":
            return prod
    for candidate in sites:
        if candidate.environment == "production" and candidate.staging_site_id == stg.id:
            return candidate
    return None


def _normalized_origin_tuple(raw_url: str) -> tuple[str, str, int, str]:
    parsed = urlparse(str(raw_url or "").strip())
    scheme = (parsed.scheme or "").strip().lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    path = (parsed.path or "").strip().rstrip("/")
    return scheme, host, port, path


def check_production_isolation(
    prod_site: Site,
    staging_site: Site | None,
    *,
    enforce_origin_separation: bool = True,
) -> tuple[bool, str, str]:
    """Verify ``prod_site`` is marked ready and physically isolated from its paired staging mirror."""
    if getattr(prod_site, "production_ready", True) is False:
        return (
            False,
            "ProductionNotIsolated",
            f"Produktionssajten {prod_site.id} är markerad production_ready=false tills en separat produktionsmiljö är verifierad.",
        )
    if staging_site is not None:
        prod_origin = _normalized_origin_tuple(prod_site.canonical_url)
        stg_origin = _normalized_origin_tuple(staging_site.canonical_url)
        if enforce_origin_separation and prod_origin[1] and prod_origin == stg_origin:
            return (
                False,
                "ProductionNotIsolated",
                f"Produktionssajten {prod_site.id} och staging {staging_site.id} delar samma adress ({prod_origin[1]}) — produktionsändring blockeras tills miljöerna är separerade.",
            )
        prod_ref = str(getattr(prod_site, "secret_ref", "") or "").strip()
        stg_ref = str(getattr(staging_site, "secret_ref", "") or "").strip()
        if prod_ref and prod_ref == stg_ref:
            return (
                False,
                "ProductionNotIsolated",
                f"Produktionssajten {prod_site.id} och staging {staging_site.id} delar samma secret_ref ({prod_ref}) — produktionsändring blockeras.",
            )
    return True, "", ""


def site_for_market(
    sites: Sequence[Site],
    market: str,
    *,
    prefer_production: bool = True,
) -> Site | None:
    """Return the matching ``Site`` for a market (``no``/``se``/``dk``/``fi``)."""
    mkt = str(market or "").strip().lower().lstrip(".")
    if not mkt:
        return None
    matches = [s for s in sites if s.resolved_market() == mkt]
    if not matches:
        return None
    if prefer_production:
        for s in matches:
            if s.environment == "production":
                return s
    return matches[0]


def resolve_site_id_from_text(
    text: str,
    *,
    path: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    """Resolve a single unambiguous registered site id from message text."""
    raw = (text or "").strip()
    if not raw:
        return ""
    sites = load_sites(path=path, data_dir=data_dir, apply_overlay=False)
    id_matches: list[Site] = []
    exact_matches: list[Site] = []
    alias_matches: list[Site] = []
    for site in sites:
        id_hit = bool(
            site.id
            and re.search(
                rf"(?<![A-Za-z0-9_-]){re.escape(site.id)}(?![A-Za-z0-9_-])",
                raw,
                re.I,
            )
        )
        host = (urlparse(site.canonical_url).hostname or "").strip()
        host_hit = bool(
            host
            and re.search(
                rf"(?<![A-Za-z0-9.-]){re.escape(host)}(?![A-Za-z0-9.-])",
                raw,
                re.I,
            )
        )
        dot_alias_hit = False
        word_alias_hit = False
        for alias in getattr(site, "aliases", ()) or ():
            clean_alias = str(alias or "").strip()
            if not clean_alias:
                continue
            if "." in clean_alias:
                if re.search(
                    rf"(?<![A-Za-z0-9.-]){re.escape(clean_alias)}(?![A-Za-z0-9.-])",
                    raw,
                    re.I,
                ):
                    dot_alias_hit = True
            elif re.search(
                rf"(?<![\w-]){re.escape(clean_alias)}(?![\w-])",
                raw,
                re.I,
            ):
                word_alias_hit = True
        if id_hit:
            id_matches.append(site)
        if host_hit or dot_alias_hit:
            exact_matches.append(site)
        elif not id_hit and word_alias_hit:
            alias_matches.append(site)
    if id_matches:
        if len(id_matches) > 1:
            return ""
        chosen = id_matches[0]
        partner_id = chosen.staging_site_id or chosen.production_site_id
        for other in exact_matches:
            if other.id == chosen.id:
                continue
            same_host = (
                other.id == partner_id
                and (urlparse(other.canonical_url).hostname or "").lower()
                == (urlparse(chosen.canonical_url).hostname or "").lower()
            )
            if not same_host:
                return ""
        return chosen.id
    if exact_matches:
        if len(exact_matches) == 1:
            return exact_matches[0].id
        if len(exact_matches) == 2:
            a, b = exact_matches
            prod = a if a.environment == "production" else (b if b.environment == "production" else None)
            stg = b if prod is a else (a if prod is b else None)
            if (
                prod is not None
                and stg is not None
                and stg.environment == "staging"
                and prod.staging_site_id == stg.id
                and (urlparse(prod.canonical_url).hostname or "").lower()
                == (urlparse(stg.canonical_url).hostname or "").lower()
            ):
                return prod.id
        return ""
    if len(alias_matches) == 1:
        return alias_matches[0].id
    if len(alias_matches) > 1:
        prod = [s for s in alias_matches if s.environment == "production"]
        if len(prod) == 1:
            return prod[0].id
    return ""
