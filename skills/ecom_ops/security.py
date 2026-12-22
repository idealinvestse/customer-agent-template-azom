"""Security helpers: input validation, secret hygiene, safe paths."""

from __future__ import annotations

import ntpath
import os
import re
import unicodedata
from typing import Any

# WooCommerce order statuses (subset used in V1 pilot)
ALLOWED_ORDER_STATUSES = frozenset(
    {
        "pending",
        "processing",
        "on-hold",
        "completed",
        "cancelled",
        "refunded",
        "failed",
        "trash",
    }
)

# SSH: only non-destructive read/health commands in auto mode
SSH_ALLOWLIST = frozenset(
    {
        "uptime",
        "df -h",
        "free -m",
        "whoami",
        "hostname",
        "uname -a",
        "systemctl is-active nginx",
        "systemctl is-active apache2",
        "systemctl is-active php-fpm",
        "systemctl is-active php8.2-fpm",
        "systemctl is-active php8.3-fpm",
        "systemctl is-active php8.4-fpm",
        "systemctl is-active mysql",
        "systemctl is-active mariadb",
        "systemctl is-active redis-server",
    }
)

# Patterns that always escalate (critical / code edit)
CRITICAL_SSH_PATTERNS = (
    re.compile(r"\brm\s+(-[a-zA-Z]*f|-[a-zA-Z]*r)", re.I),
    re.compile(r"\bmkfs\b", re.I),
    re.compile(r"\bdd\s+if=", re.I),
    re.compile(r">\s*/dev/", re.I),
    re.compile(r"\bshutdown\b|\breboot\b|\bhalt\b|\bpoweroff\b", re.I),
    re.compile(r"\buserdel\b|\bpasswd\b|\bchmod\s+777\b", re.I),
    re.compile(r"\bDROP\s+TABLE\b|\bDROP\s+DATABASE\b", re.I),
    re.compile(r"\bgit\s+push\b|\bgit\s+reset\s+--hard\b", re.I),
    re.compile(r"\bsed\s+-i\b|\btee\b.*>|\bnano\b|\bvim\b|\bvi\s+", re.I),
)

SECRET_ENV_KEYS = (
    "WOO_CONSUMER_KEY",
    "WOO_CONSUMER_SECRET",
    "WP_APP_PASSWORD",
    "WORDPRESS_APP_PASSWORD",
    "WOO_WEBHOOK_SECRET",
    "SSH_PRIVATE_KEY",
    "SSH_PASSWORD",
    "OPENROUTER_API_KEY",
    "MAILCOW_API_KEY",
    "SMTP_PASSWORD",
    "MAIL_PASSWORD",
    "MAIL_OAUTH_ACCESS_TOKEN",
    "MAIL_OAUTH_REFRESH_TOKEN",
    "MAIL_OAUTH_CLIENT_SECRET",
    "GRAPH_CLIENT_SECRET",
    "TELEGRAM_BOT_TOKEN",
    "MESSENGER_PAGE_ACCESS_TOKEN",
    "MESSENGER_APP_SECRET",
    "MESSENGER_VERIFY_TOKEN",
    "DASHBOARD_PASSWORD",
    "DASHBOARD_PASSWORD_HASH",
    "DASHBOARD_OSCAR_PASSWORD",
    "DASHBOARD_OSCAR_PASSWORD_HASH",
    "DASHBOARD_SECRET_KEY",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "GOOGLE_OAUTH_ACCESS_TOKEN",
    "GOOGLE_OAUTH_REFRESH_TOKEN",
    "GOOGLE_ADS_DEVELOPER_TOKEN",
    "GA4_MEASUREMENT_API_SECRET",
    "GSC_OAUTH_CLIENT_SECRET",
    "GSC_OAUTH_ACCESS_TOKEN",
    "GSC_OAUTH_REFRESH_TOKEN",
    "METRICS_SCRAPE_TOKEN",
    "PARALLEL_API_KEY",
    "EXA_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "TAVILY_API_KEY",
    "SEARXNG_API_KEY",
    "XAI_API_KEY",
)

_SECRET_ENV_KEYS_UPPER = frozenset(k.upper() for k in SECRET_ENV_KEYS)
SECRET_ENV_PREFIXES = (
    "WP_SECRET_",
    "WP_BRIDGE_SECRET_",
    "WOO_SECRET_",
    "WOO_CONSUMER_",
    "WP_APP_PASSWORD_",
)

_ORDER_ID_RE = re.compile(r"^\d{1,12}$")
_SITE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", re.I)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SecurityError(ValueError):
    """Raised when a security validation fails."""


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SecurityError(f"Missing required secret/env: {name}")
    return value


def get_env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def validate_order_id(order_id: str | int) -> str:
    oid = str(order_id).strip()
    if not _ORDER_ID_RE.match(oid):
        raise SecurityError(f"Invalid order id: {order_id!r}")
    return oid


def validate_order_status(status: str) -> str:
    if not isinstance(status, str):
        raise SecurityError(f"Invalid order status: {status!r}")
    normalized = status.strip().lower()
    if normalized not in ALLOWED_ORDER_STATUSES:
        raise SecurityError(
            f"Invalid order status {status!r}. Allowed: {sorted(ALLOWED_ORDER_STATUSES)}"
        )
    return normalized


def validate_site(site: str) -> str:
    if not isinstance(site, str):
        raise SecurityError(f"Invalid site id: {site!r}")
    s = site.strip().lower()
    if not _SITE_RE.match(s):
        raise SecurityError(f"Invalid site id: {site!r}")
    return s


def validate_email(email: str) -> str:
    if not isinstance(email, str):
        raise SecurityError(f"Invalid email: {email!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in email):
        raise SecurityError(f"Invalid email: {email!r}")
    e = email.strip()
    if not _EMAIL_RE.match(e) or len(e) > 254:
        raise SecurityError(f"Invalid email: {email!r}")
    return e


def mask_email(addr: str) -> str:
    """Mask a local-part for chat/audit (j***@domain)."""
    raw = (addr or "").strip()
    if "@" not in raw:
        return raw
    local, domain = raw.rsplit("@", 1)
    if not local:
        return f"***@{domain}"
    return f"{local[0]}***@{domain}"


_NORDIC_SLUG_MAP = str.maketrans(
    {
        "æ": "ae",
        "ø": "oe",
        "å": "aa",
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "ß": "ss",
    }
)


def transliterate_nordic_slug(
    raw: str,
    *,
    max_len: int = 120,
    allow_slash: bool = False,
    allow_underscore: bool = False,
) -> str:
    """Transliterate Nordic/Latin characters to a lowercase ASCII URL slug."""
    text = str(raw or "").strip().lower().translate(_NORDIC_SLUG_MAP)
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    pattern = r"[^a-z0-9_-]+" if allow_underscore else r"[^a-z0-9-]+"
    if allow_slash:
        parts = [re.sub(pattern, "-", seg).strip("-") for seg in ascii_only.split("/")]
        joined = "/".join(p for p in parts if p)
        return joined[:max_len].rstrip("-/")
    return re.sub(pattern, "-", ascii_only).strip("-")[:max_len].rstrip("-")


def sanitize_text(text: str, *, max_len: int = 8000, allow_empty: bool = False) -> str:
    if text is None:
        raise SecurityError("Text must not be None")
    cleaned = text.replace("\x00", "").strip()
    if not cleaned and not allow_empty:
        raise SecurityError("Text must not be empty")
    if len(cleaned) > max_len:
        raise SecurityError(f"Text exceeds max length ({max_len})")
    return cleaned


_SAFE_TOKEN_COUNTER_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "input_tokens",
        "output_tokens",
    }
)


def is_secret_env_key(name: str) -> bool:
    """Return True when ``name`` is an explicit or prefix-matched secret env var."""
    upper = str(name or "").strip().upper()
    if not upper:
        return False
    if upper in _SECRET_ENV_KEYS_UPPER or upper.startswith(SECRET_ENV_PREFIXES):
        return True
    if upper.startswith(("GSC_OAUTH_", "GOOGLE_OAUTH_")):
        return "SECRET" in upper or "TOKEN" in upper
    return False


def collect_env_secret_values() -> list[str]:
    """Collect active secret values (>= 8 chars) from process env for text scrubbing."""
    values: list[str] = []
    seen: set[str] = set()
    for env_key, env_val in os.environ.items():
        if not is_secret_env_key(env_key):
            continue
        raw = str(env_val or "").strip()
        if not raw:
            continue
        if len(raw) >= 8 and raw not in seen:
            seen.add(raw)
            values.append(raw)
        if ":" in raw:
            for part in raw.split(":"):
                p = part.strip()
                if len(p) >= 8 and p not in seen:
                    seen.add(p)
                    values.append(p)
    return values


def redact_secrets(payload: Any) -> Any:
    """Recursively redact known secret keys from logs/telemetry.

    Matches both substring patterns (SECRET/PASSWORD/TOKEN/API_KEY/PRIVATE_KEY),
    the explicit ``SECRET_ENV_KEYS`` allowlist (covers keys like
    ``WOO_CONSUMER_KEY`` that lack the substring markers), and dynamic prefixes
    (``WP_SECRET_*``, ``WP_BRIDGE_SECRET_*``, ``WOO_SECRET_*``). Exact numeric
    LLM usage counters (e.g. ``prompt_tokens``) are preserved so token telemetry
    is observable without exposing credential tokens.
    """
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            key_str = str(k)
            if (
                key_str in _SAFE_TOKEN_COUNTER_KEYS
                and isinstance(v, (int, float))
                and not isinstance(v, bool)
            ):
                out[k] = v
                continue
            key_upper = key_str.upper()
            if any(
                s in key_upper
                for s in (
                    "SECRET",
                    "PASSWORD",
                    "TOKEN",
                    "API_KEY",
                    "CONSUMER_KEY",
                    "PRIVATE_KEY",
                    "CODE_VERIFIER",
                    "AUTHORIZATION_CODE",
                    "OAUTH_STATE",
                )
            ):
                out[k] = "***REDACTED***"
            elif is_secret_env_key(key_upper):
                out[k] = "***REDACTED***"
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(payload, list):
        return [redact_secrets(x) for x in payload]
    if isinstance(payload, tuple):
        return tuple(redact_secrets(x) for x in payload)
    if isinstance(payload, str):
        from ecom_ops.wp_ops.credentials import redact_secret_text

        env_secrets = collect_env_secret_values()
        return redact_secret_text(payload, extra_secrets=env_secrets or None)
    return payload


def is_ssh_allowlisted(command: str) -> bool:
    if not isinstance(command, str):
        return False
    cmd = " ".join(command.strip().split())
    return cmd in SSH_ALLOWLIST


def is_critical_ssh_command(command: str) -> bool:
    if not isinstance(command, str):
        return True
    if is_ssh_allowlisted(command):
        return False
    for pattern in CRITICAL_SSH_PATTERNS:
        if pattern.search(command):
            return True
    # Non-allowlisted write-ish commands are treated as critical in V1
    return not is_ssh_allowlisted(command)


def assert_no_path_traversal(path: str) -> str:
    if not isinstance(path, str):
        raise SecurityError(f"Path traversal blocked: {path!r}")
    if "\x00" in path:
        raise SecurityError(f"Path traversal blocked: {path!r}")
    if ".." in path.replace("\\", "/").split("/"):
        raise SecurityError(f"Path traversal blocked: {path!r}")
    if path.startswith("~"):
        raise SecurityError(f"Absolute path not allowed: {path!r}")
    # A name validated on Linux may be consumed on Windows later. In
    # particular, "C:foo" is relative to that drive's working directory.
    drive, tail = ntpath.splitdrive(path)
    if (drive and (os.name != "nt" or not tail.startswith(("/", "\\")))) or (
        os.name != "nt" and path.startswith("\\")
    ):
        raise SecurityError(f"Drive-qualified path not allowed: {path!r}")
    if os.path.isabs(path) or drive:
        # Absolute paths allowed only under a controlled workspace.
        workspace = os.environ.get("AZOM_WORKSPACE", "")
        if workspace:
            real_ws = os.path.realpath(workspace)
            try:
                common = os.path.commonpath([os.path.realpath(path), real_ws])
            except ValueError as exc:
                raise SecurityError(f"Absolute path not allowed: {path!r}") from exc
            if common == real_ws:
                return path
        raise SecurityError(f"Absolute path not allowed: {path!r}")
    return path
