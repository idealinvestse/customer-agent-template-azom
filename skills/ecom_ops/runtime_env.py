"""Shared runtime env overlay bootstrap.

Loads ``AZOM_DATA_DIR/runtime.env`` + ``secrets.env`` into ``os.environ``
once per process so CLI, poll, bot, and dashboard share the same secrets.

Security-critical posture keys are never taken from overlay files — systemd
/ process env wins. That keeps live fail-closed allowlists, mock mode, and
kill-switches from flipping via a dashboard-written file.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

# Never applied from overlay (live fail-closed / HITL posture).
PROTECTED_OVERLAY_KEYS = frozenset(
    {
        "AZOM_USE_MOCK",
        "AZOM_NULL_SEND",
        "AZOM_AUTO_SEND_KILL",
        "AZOM_ADS_MUTATE_KILL",
        "AZOM_GA_MUTATE_KILL",
        "AZOM_MP_KILL",
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_ACTOR_MAP",
        "MESSENGER_ALLOWED_PSIDS",
        "MESSENGER_ACTOR_MAP",
        "DASHBOARD_SECRET_KEY",
        "AZOM_WP_FILES_SSH",
        "AZOM_WP_DEPLOY_SSH",
        "AZOM_WP_BRIDGE_ENABLED",
        "AZOM_WP_LIVE_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_FIRST_REQUIRED",
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
        "AZOM_WP_RESTORE_ENABLED",
        "AZOM_WP_DEPLOY_KILL",
        "AZOM_WP_PLUGIN_UPDATES_ENABLED",
        "AZOM_WP_AUTOUPDATE_WRITE_ENABLED",
        "AZOM_WP_PLUGIN_MUTATE_KILL",
        "AZOM_WP_SANDBOX",
        "AZOM_WP_RUNTIME_DIR",
        "AZOM_WP_LIVE_PREVIEW",
        "AZOM_SSH_READ_ENABLED",
        "AZOM_WEB_SEARCH_ENABLED",
        "AZOM_WEB_FETCH_ENABLED",
        "AZOM_RESEARCH_ENABLED",
        "AZOM_WEB_SEARCH_KILL",
        "AZOM_RESEARCH_KILL",
        "AZOM_SEARCH_ALLOWED_DOMAINS",
        "SEARXNG_BASE_URL",
        "AZOM_SEO_WRITE_ENABLED",
        "AZOM_SEO_KILL",
        "AZOM_GSC_ENABLED",
        "AZOM_GSC_KILL",
        "AZOM_SHOP_INTEL_LIVE_ENABLED",
        "AZOM_SHOP_INTEL_KILL",
        "AZOM_WP_I18N_WRITE_ENABLED",
        "AZOM_WP_I18N_KILL",
        "AZOM_I18N_LIVE_ENABLED",
        "AZOM_I18N_KILL",
        "AZOM_TELEGRAM_BOT_DISABLED",
    }
)

# Integration secrets / non-posture runtime that Oscar may store in secrets.env.
_ALLOW_PREFIXES = (
    "MAIL_",
    "WOO_",
    "WP_",
    "WP_BRIDGE_SECRET_",
    "GRAPH_",
    "SSH_",
    "OPENROUTER_",
    "GMAIL_",
    "GOOGLE_",
    "GA4_",
    "AZOM_GA4_",
    "AZOM_GADS_",
    "AZOM_GSC_",
    "GSC_",
    "SMTP_",
    "IMAP_",
)

_ALLOW_KEYS = frozenset(
    {
        "MAIL_PROVIDER",
        "AZOM_DASHBOARD_PUBLIC_URL",
        "DASHBOARD_PASSWORD",
        "DASHBOARD_OSCAR_PASSWORD",
        "DASHBOARD_PASSWORD_HASH",
        "DASHBOARD_OSCAR_PASSWORD_HASH",
        "TELEGRAM_BOT_TOKEN",
        "OPENAI_MODEL",
        "XAI_MODEL",
        "XAI_API_KEY",
        "AZOM_XAI_GROK_BUILD",
        "AZOM_TELEGRAM_MODEL_ROUTE",
        "MESSENGER_PAGE_ACCESS_TOKEN",
        "MESSENGER_APP_SECRET",
        "MESSENGER_VERIFY_TOKEN",
        "WOO_WEBHOOK_SECRET",
        "METRICS_SCRAPE_TOKEN",
        "AZOM_SEARCH_ROUTE_ORDER",
        "AZOM_RESEARCH_DEFAULT_COUNTRY",
        "AZOM_RESEARCH_DEFAULT_LANG",
        "PARALLEL_API_KEY",
        "EXA_API_KEY",
        "BRAVE_SEARCH_API_KEY",
        "TAVILY_API_KEY",
        "SEARXNG_API_KEY",
    }
)

_BOOTSTRAP_LOCK = threading.RLock()
_bootstrapped = False


def env_flag(name: str, default: bool = False) -> bool:
    """Parse a truthy env flag, honoring Oscar-controlled ``feature_flags.json`` overrides."""
    from ecom_ops.feature_flags import read_feature_flag_override

    override = read_feature_flag_override(name)
    if override is not None:
        return override
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def staging_deploy_enabled() -> bool:
    """True when live staging mirror writes are enabled in process env (default False)."""
    return env_flag("AZOM_WP_STAGING_DEPLOY_ENABLED", default=False)


def staging_first_required() -> bool:
    """True when production writes must pass staging deploy + human approval first (default False; opt-in via AZOM_WP_STAGING_FIRST_REQUIRED=1)."""
    return env_flag("AZOM_WP_STAGING_FIRST_REQUIRED", default=False)


def staging_safety_required() -> bool:
    """True when live staging deploys require Bridge /staging/safety safe_for_staging_deploy==True (default True)."""
    return env_flag("AZOM_WP_STAGING_SAFETY_REQUIRED", default=True)


def allow_prod_page_publish() -> bool:
    """True only when explicit production page publish is enabled in process env (default False)."""
    return env_flag("AZOM_WP_ALLOW_PROD_PAGE_PUBLISH", default=False)


def overlay_key_allowed(key: str) -> bool:
    """Return True if ``key`` may be applied from an overlay file."""
    if not key or key in PROTECTED_OVERLAY_KEYS:
        return False
    if key in _ALLOW_KEYS:
        return True
    return any(key.startswith(prefix) for prefix in _ALLOW_PREFIXES)


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_symlink() or not path.is_file():
        return out
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def apply_overlays(*, data_dir: Path | None = None) -> list[str]:
    """Apply allowlisted overlay keys. Returns keys that were set."""
    base = data_dir or Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    applied: list[str] = []
    merged: dict[str, str] = {}
    for name in ("runtime.env", "secrets.env"):
        merged.update(_parse_env_file(base / name))
    for key, val in merged.items():
        if not overlay_key_allowed(key):
            continue
        os.environ[key] = val
        applied.append(key)
    return applied


def bootstrap_runtime(*, data_dir: Path | None = None, force: bool = False) -> list[str]:
    """Apply overlays once per process. ``force`` is for tests."""
    global _bootstrapped
    with _BOOTSTRAP_LOCK:
        if _bootstrapped and not force:
            return []
        applied = apply_overlays(data_dir=data_dir)
        _bootstrapped = True
        return applied


def reset_bootstrap_for_tests() -> None:
    """Reset the once-per-process guard (tests only)."""
    global _bootstrapped
    with _BOOTSTRAP_LOCK:
        _bootstrapped = False
