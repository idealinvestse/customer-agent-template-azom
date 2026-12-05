"""Oscar-controlled runtime feature flags stored in ``AZOM_DATA_DIR/feature_flags.json``.

Security posture:
- ``PROTECTED_OVERLAY_KEYS`` in :mod:`ecom_ops.runtime_env` remains unchanged so
  ``runtime.env`` / ``secrets.env`` overlays can never flip protected keys.
- Only explicitly allowlisted boolean capability flags in
  :data:`TOGGLEABLE_FEATURE_FLAGS` can be toggled here.
- ``AZOM_USE_MOCK``, ``AZOM_NULL_SEND``, all ``*_KILL`` switches, allowlists,
  and secrets are NEVER toggleable from this module; process-env kill-switches
  and ``AZOM_USE_MOCK=1`` always take precedence.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MOCK_FALSE = frozenset({"0", "false", "no", "off"})

_CACHE_LOCK = threading.RLock()
_CACHE_KEY: tuple[str, int, int] | None = None
_CACHE_OVERRIDES: dict[str, bool] = {}


def _env_is_truthy(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in _TRUTHY


def _process_mock_mode() -> bool:
    raw = os.environ.get("AZOM_USE_MOCK")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in _MOCK_FALSE


FEATURE_FLAG_CATALOG: tuple[dict[str, Any], ...] = (
    # --- Webshop Intelligence ---
    {
        "key": "AZOM_SHOP_INTEL_LIVE_ENABLED",
        "group": "Webshop Intelligence",
        "label": "Shop Intel live-insamling",
        "description": "Tillåter skrivskyddad live-insamling mot WooCommerce och WordPress för /shop-intel.",
        "default": False,
        "risk": "read",
        "kill_switch": "AZOM_SHOP_INTEL_KILL",
    },
    {
        "key": "AZOM_SHOP_INTEL_INJECT",
        "group": "Webshop Intelligence",
        "label": "Injicera butikskontext i AI-prompter",
        "description": "Lägger till lagrad noll-PII Shop Intel-kontext i chatt-, WP- och ärendeutkast.",
        "default": True,
        "risk": "read",
        "kill_switch": "AZOM_SHOP_INTEL_KILL",
    },
    # --- WordPress & Bridge ---
    {
        "key": "AZOM_WP_BRIDGE_ENABLED",
        "group": "WordPress & Bridge",
        "label": "Azom Ops Bridge (live HMAC)",
        "description": "Aktiverar autentiserade HMAC-anrop mot azom-ops-bridge på WordPress-sajter.",
        "default": False,
        "risk": "read",
        "kill_switch": "AZOM_WP_DEPLOY_KILL",
    },
    {
        "key": "AZOM_WP_FILES_SSH",
        "group": "WordPress & Bridge",
        "label": "Läs-SFTP (*-wp-reader)",
        "description": "Tillåter skrivskyddad källkodsläsning via härdat *-wp-reader SFTP-konto.",
        "default": False,
        "risk": "read",
        "kill_switch": "",
    },
    {
        "key": "AZOM_WP_DEPLOY_SSH",
        "group": "WordPress & Bridge",
        "label": "Deploy-SFTP (*-wp-deployer)",
        "description": "Aktiverar out-of-band deploy/WSOD-karantän via separat *-wp-deployer SFTP-konto.",
        "default": False,
        "risk": "high",
        "kill_switch": "AZOM_WP_DEPLOY_KILL",
    },
    {
        "key": "AZOM_WP_LIVE_DEPLOY_ENABLED",
        "group": "WordPress & Bridge",
        "label": "Live-deploy av granskade filer",
        "description": "Tillåter Oscar-godkänd live-push av verifierade wr-*/fe-* planer med Change Vault.",
        "default": False,
        "risk": "high",
        "kill_switch": "AZOM_WP_DEPLOY_KILL",
    },
    {
        "key": "AZOM_WP_RESTORE_ENABLED",
        "group": "WordPress & Bridge",
        "label": "Change Vault-återställning (rollback)",
        "description": "Tillåter Oscar-godkänd återställning av sparade snapshots och plugin-recovery.",
        "default": False,
        "risk": "high",
        "kill_switch": "AZOM_WP_DEPLOY_KILL",
    },
    {
        "key": "AZOM_WP_PLUGIN_UPDATES_ENABLED",
        "group": "WordPress & Bridge",
        "label": "Plugin-uppdateringar (HITL-planer)",
        "description": "Tillåter exekvering av Oscar-godkända plu-* pluginuppdateringsplaner via Bridge.",
        "default": False,
        "risk": "write",
        "kill_switch": "AZOM_WP_PLUGIN_MUTATE_KILL",
    },
    {
        "key": "AZOM_WP_AUTOUPDATE_WRITE_ENABLED",
        "group": "WordPress & Bridge",
        "label": "Auto-uppdateringspolicy (pau-*)",
        "description": "Tillåter skrivning av godkända auto-uppdateringspolicyer via azom-ops-bridge.",
        "default": False,
        "risk": "write",
        "kill_switch": "AZOM_WP_PLUGIN_MUTATE_KILL",
    },
    {
        "key": "AZOM_WP_LIVE_PREVIEW",
        "group": "WordPress & Bridge",
        "label": "Live UI-förhandsvisning (read-only)",
        "description": "Tillåter cookie-fri HTTPS-hämtning och headless-renderad förhandsvisning mot live-sajt.",
        "default": False,
        "risk": "read",
        "kill_switch": "",
    },
    {
        "key": "AZOM_WP_SANDBOX",
        "group": "WordPress & Bridge",
        "label": "Lokal WordPress-sandlåda",
        "description": "Aktiverar loopback-isolerad lokal PHP/SQLite WordPress-sandlåda för kontroller.",
        "default": False,
        "risk": "read",
        "kill_switch": "",
    },
    {
        "key": "AZOM_WPORG_INTEL",
        "group": "WordPress & Bridge",
        "label": "WordPress.org API-intel",
        "description": "Tillåter live-uppslag mot api.wordpress.org för plugin-/temastatus och säkerhet.",
        "default": False,
        "risk": "read",
        "kill_switch": "",
    },
    {
        "key": "AZOM_SSH_READ_ENABLED",
        "group": "WordPress & Bridge",
        "label": "System SSH-hälsokontroll (read-only)",
        "description": "Aktiverar skrivskyddade SSH-hälsokontroller mot konfigurerad SSH-värd.",
        "default": False,
        "risk": "read",
        "kill_switch": "",
    },
    # --- SEO & Google ---
    {
        "key": "AZOM_SEO_WRITE_ENABLED",
        "group": "SEO & Google",
        "label": "SEO Studio live-skrivning",
        "description": "Tillåter Oscar-godkända SEO- och media alt-ändringar (seom-*/seob-*) med Change Vault.",
        "default": False,
        "risk": "write",
        "kill_switch": "AZOM_SEO_KILL",
    },
    {
        "key": "AZOM_GSC_ENABLED",
        "group": "SEO & Google",
        "label": "Google Search Console (read-only)",
        "description": "Aktiverar skrivskyddad hämtning av sökdata från Google Search Console.",
        "default": False,
        "risk": "read",
        "kill_switch": "AZOM_GSC_KILL",
    },
    # --- Webbsök & Research ---
    {
        "key": "AZOM_WEB_SEARCH_ENABLED",
        "group": "Webbsök & Research",
        "label": "Live webbsökning",
        "description": "Tillåter extern sökning via konfigurerade sökmotorer (Parallel, Exa, Brave, Tavily).",
        "default": False,
        "risk": "read",
        "kill_switch": "AZOM_WEB_SEARCH_KILL",
    },
    {
        "key": "AZOM_WEB_FETCH_ENABLED",
        "group": "Webbsök & Research",
        "label": "Live webbsidohämtning (fetch)",
        "description": "Tillåter SSRF-skyddad läsning av externa URL:er vid research och konkurrentanalys.",
        "default": False,
        "risk": "read",
        "kill_switch": "AZOM_WEB_SEARCH_KILL",
    },
    {
        "key": "AZOM_RESEARCH_ENABLED",
        "group": "Webbsök & Research",
        "label": "Asynkron Deep Research-motor",
        "description": "Tillåter bakgrundskörning av djupresearch-jobb (/research).",
        "default": False,
        "risk": "read",
        "kill_switch": "AZOM_RESEARCH_KILL",
    },
    # --- AI & Verktyg ---
    {
        "key": "AZOM_NATIVE_TOOLS",
        "group": "AI & Verktyg",
        "label": "Nativa strukturerade verktygsanrop",
        "description": "Aktiverar OpenAI/OpenRouter/xAI native function-calling när modellen stöder det.",
        "default": False,
        "risk": "read",
        "kill_switch": "",
    },
)

TOGGLEABLE_FEATURE_FLAGS: frozenset[str] = frozenset(row["key"] for row in FEATURE_FLAG_CATALOG)
_CATALOG_BY_KEY: dict[str, dict[str, Any]] = {row["key"]: row for row in FEATURE_FLAG_CATALOG}

KILL_SWITCH_CATALOG: tuple[dict[str, str], ...] = (
    {
        "key": "AZOM_USE_MOCK",
        "label": "Global Mock Mode",
        "description": "När på (1/tom) spärras ALL live-trafik globalt. Ändras endast i .env/systemd.",
    },
    {
        "key": "AZOM_NULL_SEND",
        "label": "Null-send (soft-soak)",
        "description": "Simulerar kundmailsutskick utan att skicka riktiga mail.",
    },
    {
        "key": "AZOM_AUTO_SEND_KILL",
        "label": "Nödstopp: Auto-send ärenden",
        "description": "Stoppar all automatisk ärendeutskickning (FU9).",
    },
    {
        "key": "AZOM_WP_DEPLOY_KILL",
        "label": "Nödstopp: WP Bridge / Deploy / Rollback",
        "description": "Stoppar live Bridge-anrop, live-deploy, deploy-SFTP och rollback.",
    },
    {
        "key": "AZOM_WP_PLUGIN_MUTATE_KILL",
        "label": "Nödstopp: WP Plugin-mutationer",
        "description": "Stoppar plugin-uppdateringar, auto-update-policyer och karantän.",
    },
    {
        "key": "AZOM_SEO_KILL",
        "label": "Nödstopp: SEO Studio-skrivning",
        "description": "Stoppar live SEO- och media-skrivningar.",
    },
    {
        "key": "AZOM_GSC_KILL",
        "label": "Nödstopp: Google Search Console",
        "description": "Stoppar alla live-anrop till Search Console.",
    },
    {
        "key": "AZOM_SHOP_INTEL_KILL",
        "label": "Nödstopp: Webshop Intelligence",
        "description": "Stoppar alla live Shop Intel-insamlingar och schemalagda körningar.",
    },
    {
        "key": "AZOM_WEB_SEARCH_KILL",
        "label": "Nödstopp: Webbsök & Fetch",
        "description": "Stoppar extern webbsökning och URL-hämtning.",
    },
    {
        "key": "AZOM_RESEARCH_KILL",
        "label": "Nödstopp: Deep Research",
        "description": "Stoppar asynkrona deep research-jobb.",
    },
    {
        "key": "AZOM_ADS_MUTATE_KILL",
        "label": "Nödstopp: Google Ads-mutationer",
        "description": "Stoppar alla skrivningar mot Google Ads.",
    },
    {
        "key": "AZOM_GA_MUTATE_KILL",
        "label": "Nödstopp: GA4-mutationer",
        "description": "Stoppar alla skrivningar mot Google Analytics 4.",
    },
    {
        "key": "AZOM_MP_KILL",
        "label": "Nödstopp: Measurement Protocol",
        "description": "Stoppar alla Measurement Protocol-utskick.",
    },
)


def feature_flags_path(data_dir: Path | None = None) -> Path:
    """Return path to ``AZOM_DATA_DIR/feature_flags.json``."""
    base = Path(data_dir) if data_dir is not None else Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    return base / "feature_flags.json"


def clear_feature_flags_cache() -> None:
    """Clear the in-process mtime cache (primarily for tests)."""
    global _CACHE_KEY, _CACHE_OVERRIDES
    with _CACHE_LOCK:
        _CACHE_KEY = None
        _CACHE_OVERRIDES = {}


def _load_overrides_map(data_dir: Path | None = None) -> dict[str, bool]:
    global _CACHE_KEY, _CACHE_OVERRIDES
    path = feature_flags_path(data_dir)
    if path.is_symlink():
        _log.warning("Refusing symlinked feature_flags.json at %s", path)
        return {}
    try:
        st = path.stat()
    except FileNotFoundError:
        with _CACHE_LOCK:
            if data_dir is None:
                _CACHE_KEY = None
                _CACHE_OVERRIDES = {}
        return {}
    except OSError as exc:
        _log.warning(
            "Cannot stat feature_flags.json (%s); all toggleable flags disabled",
            type(exc).__name__,
        )
        return {name: False for name in TOGGLEABLE_FEATURE_FLAGS}

    key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    with _CACHE_LOCK:
        if _CACHE_KEY == key:
            return dict(_CACHE_OVERRIDES)

    parsed: dict[str, bool] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("flags"), dict):
            raise ValueError("feature_flags.json malformed")
        flags_raw = raw["flags"]
        if isinstance(flags_raw, dict):
            for k, v in flags_raw.items():
                if k in TOGGLEABLE_FEATURE_FLAGS and isinstance(v, bool):
                    parsed[k] = v
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        # Fail-closed: an unreadable flag file switches every toggleable flag off.
        _log.warning(
            "Failed to parse feature_flags.json (%s); all toggleable flags disabled",
            type(exc).__name__,
        )
        parsed = {name: False for name in TOGGLEABLE_FEATURE_FLAGS}

    with _CACHE_LOCK:
        _CACHE_KEY = key
        _CACHE_OVERRIDES = dict(parsed)
    return parsed


def _write_overrides_doc(
    flags: dict[str, bool],
    *,
    actor: str = "oscar",
    data_dir: Path | None = None,
) -> dict[str, Any]:
    path = feature_flags_path(data_dir)
    if path.is_symlink():
        raise OSError(f"Refusing symlinked feature_flags.json target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    clean_flags = {
        k: bool(v)
        for k, v in sorted(flags.items())
        if k in TOGGLEABLE_FEATURE_FLAGS and isinstance(v, bool)
    }
    doc: dict[str, Any] = {
        "version": 1,
        "updated_at": datetime.now(UTC).isoformat(),
        "updated_by": str(actor or "oscar").strip() or "oscar",
        "flags": clean_flags,
    }
    encoded = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".feature_flags_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    clear_feature_flags_cache()
    return doc


def read_feature_flag_override(name: str, *, data_dir: Path | None = None) -> bool | None:
    """Return explicit dashboard override for ``name``, or ``None`` when inherited."""
    if name not in TOGGLEABLE_FEATURE_FLAGS:
        return None
    return _load_overrides_map(data_dir).get(name)


def save_feature_flag(
    key: str,
    value: bool | None,
    *,
    actor: str = "oscar",
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Set (``True``/``False``) or clear (``None``) a toggleable capability flag."""
    clean_key = str(key or "").strip()
    if clean_key not in TOGGLEABLE_FEATURE_FLAGS:
        raise ValueError(f"Flag '{clean_key}' is protected or unknown and cannot be toggled.")
    with _CACHE_LOCK:
        current = _load_overrides_map(data_dir)
        if value is None:
            current.pop(clean_key, None)
        else:
            current[clean_key] = bool(value)
        return _write_overrides_doc(current, actor=actor, data_dir=data_dir)


def reset_all_feature_flags(*, actor: str = "oscar", data_dir: Path | None = None) -> int:
    """Clear all dashboard overrides so every flag inherits from process env/default."""
    with _CACHE_LOCK:
        current = _load_overrides_map(data_dir)
        count = len(current)
        _write_overrides_doc({}, actor=actor, data_dir=data_dir)
        return count


def effective_flag_rows(*, data_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return structured UI rows for all toggleable capability flags."""
    overrides = _load_overrides_map(data_dir)
    mock_active = _process_mock_mode()
    rows: list[dict[str, Any]] = []
    for item in FEATURE_FLAG_CATALOG:
        key = item["key"]
        default_val = bool(item["default"])
        raw_env = os.environ.get(key)
        env_set = raw_env is not None and str(raw_env).strip() != ""
        env_val = _env_is_truthy(key, default=default_val)
        override_val = overrides.get(key)
        effective_val = override_val if override_val is not None else env_val
        if override_val is not None:
            source = "dashboard"
        elif env_set:
            source = "env"
        else:
            source = "default"
        kill_key = str(item.get("kill_switch") or "")
        blocked_by_kill = bool(kill_key and _env_is_truthy(kill_key, default=False))
        blocked_by_mock = bool(mock_active and key not in {"AZOM_SHOP_INTEL_INJECT", "AZOM_NATIVE_TOOLS"})
        rows.append(
            {
                **item,
                "env_set": env_set,
                "env_value": env_val,
                "override_value": override_val,
                "effective_value": effective_val,
                "source": source,
                "blocked_by_kill": blocked_by_kill,
                "blocked_by_mock": blocked_by_mock,
            }
        )
    return rows


def flag_groups_for_ui(*, data_dir: Path | None = None) -> list[dict[str, Any]]:
    """Group :func:`effective_flag_rows` preserving catalog order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in effective_flag_rows(data_dir=data_dir):
        grouped.setdefault(str(row["group"]), []).append(row)
    return [{"name": name, "flags": items} for name, items in grouped.items()]


def kill_switch_rows() -> list[dict[str, Any]]:
    """Return read-only status rows for global mock mode and kill-switches."""
    rows: list[dict[str, Any]] = []
    for item in KILL_SWITCH_CATALOG:
        key = item["key"]
        if key == "AZOM_USE_MOCK":
            active = _process_mock_mode()
        else:
            active = _env_is_truthy(key, default=False)
        raw_env = os.environ.get(key)
        rows.append(
            {
                **item,
                "env_set": raw_env is not None and str(raw_env).strip() != "",
                "active": active,
            }
        )
    return rows


__all__ = [
    "FEATURE_FLAG_CATALOG",
    "KILL_SWITCH_CATALOG",
    "TOGGLEABLE_FEATURE_FLAGS",
    "clear_feature_flags_cache",
    "effective_flag_rows",
    "feature_flags_path",
    "flag_groups_for_ui",
    "kill_switch_rows",
    "read_feature_flag_override",
    "reset_all_feature_flags",
    "save_feature_flag",
]
