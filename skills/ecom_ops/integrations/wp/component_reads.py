"""Read-only WordPress component metadata adapter.

Callers must first bind the registered site, verify its configured host, and
confirm that live reads are explicitly enabled. This module has no write API.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ecom_ops.integrations.woocommerce import WooCommerceClient
    from ecom_ops.integrations.wordpress import WordPressClient
    from ecom_ops.wp_ops.models import Site

_FACADE_MODULE = "ecom_ops.integrations.wp_component_reads"
_ORIG_ATTRS: dict[str, Any] = {}


def _facade_attr(name: str, default: Any) -> Any:
    facade = sys.modules.get(_FACADE_MODULE)
    if facade is not None and hasattr(facade, name):
        facade_val = getattr(facade, name)
        orig = _ORIG_ATTRS.get(name)
        if orig is None or facade_val is not orig:
            return facade_val
    return default


def wp_client_for_site(
    site: Site | None,
    *,
    use_mock: bool | None = None,
    fallback_to_env: bool = True,
) -> WordPressClient | None:
    """Bind a per-site WordPressClient using ``site.secret_ref`` (``user:app_password``).

    When ``use_mock`` is True, returns a mock ``WordPressClient`` bound to
    ``site.canonical_url`` (if available) without reading live secrets.
    When ``site`` has no valid ``user:app_password`` secret ref, falls back to
    ``wp_client_from_env(use_mock=False)`` if ``fallback_to_env`` is True;
    otherwise returns ``None``.
    """
    from ecom_ops.integrations.wordpress import (
        InMemoryWpTransport,
        WordPressClient,
        wp_client_from_env,
    )

    if use_mock is True:
        is_staging = (
            site is not None
            and str(getattr(site, "environment", "") or "").strip().lower() == "staging"
        )
        if (not fallback_to_env) or is_staging:
            return WordPressClient(
                base_url=str(site.canonical_url) if site and site.canonical_url else "https://mock.local",
                transport=InMemoryWpTransport(),
            )
        return wp_client_from_env(
            base_url=str(site.canonical_url) if site and site.canonical_url else None,
            use_mock=True,
        )

    if site is not None:
        from ecom_ops.wp_ops.credentials import bind_credential

        bound = bind_credential(site)
        if bound.present and ":" in bound.value:
            username, app_password = bound.value.split(":", 1)
            user_clean = username.strip()
            pass_clean = app_password.strip()
            if user_clean and pass_clean:
                return WordPressClient(
                    base_url=site.canonical_url,
                    username=user_clean,
                    app_password=pass_clean,
                )
    if not fallback_to_env:
        return None
    # Staging sites must never inherit production WP_USERNAME_* / WP_APP_PASSWORD_* creds.
    if site is not None and str(getattr(site, "environment", "") or "").lower() == "staging":
        return None
    if site is not None:
        resolved_mkt = (
            site.resolved_market()
            if hasattr(site, "resolved_market") and callable(site.resolved_market)
            else ""
        )
        if resolved_mkt in {"no", "se", "dk", "fi"}:
            return wp_client_from_env(
                base_url=str(site.canonical_url) if site.canonical_url else None,
                use_mock=False,
                domain=resolved_mkt,
            )
    if site is not None and site.canonical_url:
        from urllib.parse import urlparse

        host = (urlparse(str(site.canonical_url)).hostname or "").lower()
        tail = host.rsplit(".", 1)[-1] if "." in host else ""
        if tail in {"no", "se", "dk", "fi"}:
            return wp_client_from_env(base_url=str(site.canonical_url), use_mock=False, domain=tail)
    return wp_client_from_env(use_mock=False)


def woo_client_for_site(
    site: Site | None,
    *,
    use_mock: bool | None = None,
    fallback_to_env: bool = True,
) -> WooCommerceClient | None:
    """Bind a per-site ``WooCommerceClient`` via ``WOO_SECRET_<SITE_ID_UPPER>``.

    Staging sites never fall back to production ``WOO_CONSUMER_KEY_*`` variables.
    """
    from ecom_ops.integrations.woocommerce import woo_client_for_site as _woo_for_site

    return _woo_for_site(site, use_mock=use_mock, fallback_to_env=fallback_to_env)


_client_for_site = wp_client_for_site
_ORIG_ATTRS["wp_client_for_site"] = wp_client_for_site


def load_theme_rows(*, site: Site | None = None) -> list[dict[str, str]]:
    client = _facade_attr("wp_client_for_site", wp_client_for_site)(site)
    if client is None:
        raise RuntimeError("WordPress credentials unavailable for site")
    return [_public_row(row) for row in client.list_themes() if isinstance(row, dict)]


def load_plugin_rows(*, site: Site | None = None) -> list[dict[str, str]]:
    client = _facade_attr("wp_client_for_site", wp_client_for_site)(site)
    if client is None:
        raise RuntimeError("WordPress credentials unavailable for site")
    return [_public_row(row) for row in client.list_plugins() if isinstance(row, dict)]


def _public_row(row: dict[str, Any]) -> dict[str, str]:
    name = row.get("name")
    if isinstance(name, dict):
        name = name.get("rendered") or ""
    values = {
        "stylesheet": row.get("stylesheet"),
        "plugin": row.get("plugin"),
        "template": row.get("template"),
        "status": row.get("status"),
        "name": name,
        "version": row.get("version"),
        "requires_wp": row.get("requires_wp"),
        "requires_php": row.get("requires_php"),
    }
    return {key: value if isinstance(value, str) else "" for key, value in values.items()}


__all__ = [
    "_client_for_site",
    "_public_row",
    "load_plugin_rows",
    "load_theme_rows",
    "woo_client_for_site",
    "wp_client_for_site",
]
