"""Site records and check results for WordPress operations.

Capability values are only ``available``, ``unavailable``, or ``unknown``.
A missing capability is unknown. Unknown is not treated as available.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

SITE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_SITE_ID = SITE_ID_RE
_SECRET_REF = re.compile(r"^WP_SECRET_[A-Z0-9_]{1,40}$")
_ERROR_CLASS = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
_FORBIDDEN_REFS = frozenset({"WP_USERNAME", "WP_APP_PASSWORD", "WORDPRESS_USERNAME"})
_CAPABILITIES = (
    "hosting_api",
    "wp_cli",
    "staging",
    "backup",
    "restore",
    "uptime",
    "security_scanner",
)
_CAP_VALUES = frozenset({"available", "unavailable", "unknown"})
_ENVIRONMENTS = frozenset({"production", "staging"})
_MARKETS = frozenset({"no", "se", "dk", "fi"})
_SITE_MARKET_TOKEN_RE = re.compile(r"(?:^|[-_.])(no|se|dk|fi)(?:$|[-_.])", re.I)
_ALIAS_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_QUERY_SECRET = ("password", "token", "secret", "key")
_FILES_ROOT = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9_./-]{0,180}$")
_SSH_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
_BROAD_ROOTS = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/proc",
    "/sys",
    "/dev",
    "/root",
    "/boot",
    "/tmp",
    "/run",
    "/var/log",
    "/var/lib",
    "/var/run",
    "/var/spool",
)


@dataclass
class WpOpsResult:
    ok: bool
    message: str
    data: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "message": self.message, "data": self.data}


def ok_result(message: str, **data: Any) -> WpOpsResult:
    """Construct a successful ``WpOpsResult`` with optional payload keys."""
    return WpOpsResult(ok=True, message=message, data=data or None)


def fail_result(error_class: str, message: str, **data: Any) -> WpOpsResult:
    """Construct a failed ``WpOpsResult`` carrying ``error_class``."""
    return WpOpsResult(ok=False, message=message, data={"error_class": error_class, **data})


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a naive ``datetime`` to UTC, preserving tz-aware instances."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC ``datetime``."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return ensure_utc(parsed)


def clean_error_class(value: str | None) -> str | None:
    """Keep a short class token. Anything else becomes ``CheckFailed``."""
    if value is None:
        return None
    text = str(value).strip()
    if _ERROR_CLASS.fullmatch(text):
        return text
    return "CheckFailed"


def tone_for(result: str) -> str:
    """Only an explicit ``ok`` is a healthy tone. Fail and unknown are not."""
    if result == "ok":
        return "ok"
    return "attention"


def _probe_url(value: str) -> str:
    """Treat a bare host and the same host with a trailing slash as one target."""
    parsed = urlsplit(value)
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme, parsed.netloc.lower(), path, "", ""))


def https_url(value: str, *, field: str) -> str:
    raw = str(value or "").strip()
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{field} must be an https URL")
    if parsed.username or parsed.password:
        raise ValueError(f"{field} must not include credentials")
    for key in parse_qs(parsed.query):
        lowered = key.lower()
        if any(marker in lowered for marker in _QUERY_SECRET):
            raise ValueError(f"{field} must not carry secrets in the query")
    return raw


@dataclass(frozen=True)
class Site:
    id: str
    display_name: str
    canonical_url: str
    environment: str
    business_owner: str
    hosting_provider: str
    wordpress_version: str
    php_version: str
    woocommerce: bool
    critical_urls: tuple[str, ...]
    maintenance_window: str
    secret_ref: str
    capabilities: tuple[tuple[str, str], ...]
    alert_confirmations: int
    check_interval_seconds: int
    timeout_seconds: float
    dedupe_window_seconds: int
    retention_days: int
    alert_owner: str
    files_root: str
    ssh_host: str
    ssh_user: str = ""
    ssh_port: int = 0
    ssh_identity_file: str = ""
    host_public_key: str = ""
    woo_version: str = ""
    canary_paths: tuple[str, ...] = ()
    staging_site_id: str = ""
    production_site_id: str = ""
    market: str = ""
    aliases: tuple[str, ...] = ()
    production_ready: bool = True

    def resolved_market(self) -> str:
        """Return explicit or inferred market tag (``no``/``se``/``dk``/``fi``), or ``""``."""
        if self.market in _MARKETS:
            return self.market
        match = _SITE_MARKET_TOKEN_RE.search(str(self.id or "").lower())
        if match:
            return match.group(1).lower()
        for alias in self.aliases:
            if "." in alias:
                tail = alias.rsplit(".", 1)[-1].lower()
                if tail in _MARKETS:
                    return tail
        host = (urlsplit(str(self.canonical_url or "")).hostname or "").strip().lower().rstrip(".")
        if "." in host:
            tail = host.rsplit(".", 1)[-1]
            if tail in _MARKETS:
                return tail
        return ""

    def capability_map(self) -> dict[str, str]:
        return dict(self.capabilities)

    def probe_urls(self) -> tuple[str, ...]:
        seen: list[str] = []
        for url in (self.canonical_url, *self.critical_urls):
            key = _probe_url(url)
            if key not in seen:
                seen.append(key)
        return tuple(seen)

    def public_dict(self, *, credential_present: bool) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "canonical_url": self.canonical_url,
            "environment": self.environment,
            "business_owner": self.business_owner,
            "hosting_provider": self.hosting_provider,
            "wordpress_version": self.wordpress_version,
            "php_version": self.php_version,
            "woo_version": self.woo_version,
            "version_source": "registry",
            "woocommerce": self.woocommerce,
            "critical_urls": list(self.critical_urls),
            "canary_paths": list(self.canary_paths),
            "market": self.market,
            "aliases": list(self.aliases),
            "maintenance_window": self.maintenance_window,
            "secret_ref": self.secret_ref,
            "credential_present": credential_present,
            "capabilities": self.capability_map(),
            "alert_confirmations": self.alert_confirmations,
            "check_interval_seconds": self.check_interval_seconds,
            "timeout_seconds": self.timeout_seconds,
            "dedupe_window_seconds": self.dedupe_window_seconds,
            "retention_days": self.retention_days,
            "alert_owner": self.alert_owner,
            "files_root": self.files_root,
            "ssh_host": self.ssh_host,
            "ssh_user": self.ssh_user,
            "ssh_port": self.ssh_port,
            "staging_site_id": self.staging_site_id,
            "production_site_id": self.production_site_id,
            "production_ready": self.production_ready,
            "pending_updates": None,
        }


def parse_site(raw: Any) -> Site:
    if not isinstance(raw, dict):
        raise ValueError("site entry must be a mapping")
    site_id = str(raw.get("id") or "").strip()
    if not _SITE_ID.fullmatch(site_id):
        raise ValueError(f"invalid site id: {site_id!r}")
    environment = str(raw.get("environment") or "").strip()
    if environment not in _ENVIRONMENTS:
        raise ValueError(f"{site_id}: environment must be production or staging")
    secret_ref = str(raw.get("secret_ref") or "").strip()
    if secret_ref in _FORBIDDEN_REFS or not _SECRET_REF.fullmatch(secret_ref):
        raise ValueError(f"{site_id}: secret_ref must be a WP_SECRET_* environment name")
    urls_raw = raw.get("critical_urls")
    if not isinstance(urls_raw, list) or not urls_raw or len(urls_raw) > 10:
        raise ValueError(f"{site_id}: critical_urls must be 1 to 10 https URLs")
    critical = tuple(https_url(str(url), field=f"{site_id} critical_urls") for url in urls_raw)
    canonical = https_url(str(raw.get("canonical_url") or ""), field=f"{site_id} canonical_url")
    caps_raw = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
    caps: list[tuple[str, str]] = []
    for name in _CAPABILITIES:
        value = str(caps_raw.get(name) or "unknown").strip()
        if value not in _CAP_VALUES:
            raise ValueError(f"{site_id}: capability {name} must be available, unavailable, or unknown")
        caps.append((name, value))
    confirmations = int(raw.get("alert_confirmations") or 2)
    if confirmations < 2 or confirmations > 10:
        raise ValueError(f"{site_id}: alert_confirmations must be 2 to 10")
    interval = int(raw.get("check_interval_seconds") or 300)
    if interval < 60 or interval > 86400:
        raise ValueError(f"{site_id}: check_interval_seconds must be 60 to 86400")
    timeout = float(raw.get("timeout_seconds") or 10)
    if timeout <= 0 or timeout > 30:
        raise ValueError(f"{site_id}: timeout_seconds must be greater than 0 and at most 30")
    window = int(raw.get("dedupe_window_seconds") or 30)
    if window < 5 or window > 300:
        raise ValueError(f"{site_id}: dedupe_window_seconds must be 5 to 300")
    if raw.get("retention_days") is None:
        retention = 14
    else:
        retention = int(raw.get("retention_days"))
    if retention < 1 or retention > 90:
        raise ValueError(f"{site_id}: retention_days must be 1 to 90")
    woo = raw.get("woocommerce")
    if not isinstance(woo, bool):
        raise ValueError(f"{site_id}: woocommerce must be true or false")
    staging_site_id = str(raw.get("staging_site_id") or "").strip()
    if staging_site_id:
        if not _SITE_ID.fullmatch(staging_site_id):
            raise ValueError(f"{site_id}: invalid staging_site_id: {staging_site_id!r}")
        if environment != "production":
            raise ValueError(f"{site_id}: staging_site_id is only allowed on production sites")
        if staging_site_id == site_id:
            raise ValueError(f"{site_id}: staging_site_id cannot reference itself")
    production_site_id = str(raw.get("production_site_id") or "").strip()
    if production_site_id:
        if not _SITE_ID.fullmatch(production_site_id):
            raise ValueError(f"{site_id}: invalid production_site_id: {production_site_id!r}")
        if environment != "staging":
            raise ValueError(f"{site_id}: production_site_id is only allowed on staging sites")
        if production_site_id == site_id:
            raise ValueError(f"{site_id}: production_site_id cannot reference itself")
    market = str(raw.get("market") or "").strip().lower()
    if market and market not in _MARKETS:
        raise ValueError(f"{site_id}: market must be one of no, se, dk, fi")
    aliases = _validate_aliases(raw.get("aliases"), site_id=site_id)
    raw_prod_ready = raw.get("production_ready")
    if raw_prod_ready is None:
        production_ready = True
    elif isinstance(raw_prod_ready, bool):
        production_ready = raw_prod_ready
    else:
        raise ValueError(f"{site_id}: production_ready must be true or false")
    return Site(
        id=site_id,
        display_name=_short_text(raw.get("display_name"), field=f"{site_id} display_name", limit=80),
        canonical_url=canonical,
        environment=environment,
        business_owner=_short_text(raw.get("business_owner"), field=f"{site_id} business_owner", limit=80),
        hosting_provider=_short_text(
            raw.get("hosting_provider"), field=f"{site_id} hosting_provider", limit=80
        ),
        wordpress_version=_short_text(
            raw.get("wordpress_version") or "",
            field=f"{site_id} wordpress_version",
            limit=40,
            allow_empty=True,
        ),
        php_version=_short_text(
            raw.get("php_version") or "",
            field=f"{site_id} php_version",
            limit=40,
            allow_empty=True,
        ),
        woocommerce=woo,
        critical_urls=critical,
        maintenance_window=_short_text(
            raw.get("maintenance_window"), field=f"{site_id} maintenance_window", limit=120
        ),
        secret_ref=secret_ref,
        capabilities=tuple(caps),
        alert_confirmations=confirmations,
        check_interval_seconds=interval,
        timeout_seconds=timeout,
        dedupe_window_seconds=window,
        retention_days=retention,
        alert_owner=_short_text(raw.get("alert_owner") or "unassigned", field=f"{site_id} alert_owner", limit=80),
        files_root=_files_root(raw.get("files_root"), site_id=site_id),
        ssh_host=_ssh_host(raw.get("ssh_host"), site_id=site_id),
        woo_version=_short_text(
            raw.get("woo_version") or "",
            field=f"{site_id} woo_version",
            limit=40,
            allow_empty=True,
        ),
        canary_paths=_validate_canary_paths(raw.get("canary_paths"), site_id=site_id),
        staging_site_id=staging_site_id,
        production_site_id=production_site_id,
        market=market,
        aliases=aliases,
        production_ready=production_ready,
    )


def _validate_aliases(value: Any, *, site_id: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 10:
        raise ValueError(f"{site_id}: aliases must be a list of at most 10 entries")
    cleaned: list[str] = []
    for raw_item in value:
        item = str(raw_item or "").strip().lower()
        if not item or _ALIAS_CTRL_RE.search(item) or len(item) < 2 or len(item) > 64:
            raise ValueError(f"{site_id}: invalid alias {raw_item!r}")
        if item not in cleaned:
            cleaned.append(item)
    return tuple(cleaned)


def _validate_canary_paths(value: Any, *, site_id: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 10:
        raise ValueError(f"{site_id}: canary_paths must be a list of at most 10 relative paths")
    cleaned: list[str] = []
    for raw_item in value:
        item = _short_text(raw_item, field=f"{site_id} canary_paths", limit=120)
        if not item.startswith("/") or any(c.isspace() for c in item) or ".." in item.split("/"):
            raise ValueError(f"{site_id}: invalid canary path {item!r}")
        if item not in cleaned:
            cleaned.append(item)
    return tuple(cleaned)


def resolve_site_canary_paths(
    site: Site | None,
    *,
    explicit: Sequence[str] | None = None,
    woo_essential_pages: dict[str, Any] | None = None,
    is_woocommerce: bool | None = None,
    fallback_woo: Sequence[str] = ("/", "/shop/", "/cart/", "/checkout/"),
) -> list[str]:
    """Resolve safe relative canary probe paths, honoring localized Woo permalinks."""
    if explicit:
        out: list[str] = []
        for raw_item in explicit:
            p = str(raw_item or "").strip()
            if p.startswith("/") and len(p) <= 120 and not any(c.isspace() for c in p) and ".." not in p.split("/"):
                if p not in out:
                    out.append(p)
        if out:
            return out[:10]

    if site is not None and getattr(site, "canary_paths", ()):
        return list(site.canary_paths)

    is_woo = (
        bool(is_woocommerce)
        if is_woocommerce is not None
        else (bool(getattr(site, "woocommerce", False)) if site is not None else False)
    )
    if is_woo and isinstance(woo_essential_pages, dict) and woo_essential_pages:
        derived: list[str] = ["/"]
        for key in ("shop", "cart", "checkout"):
            row = woo_essential_pages.get(key)
            if not isinstance(row, dict):
                continue
            raw_url = str(row.get("url") or "").strip()
            if not raw_url:
                continue
            path = urlsplit(raw_url).path or "/"
            if not path.startswith("/"):
                path = "/" + path
            if len(path) <= 120 and ".." not in path.split("/") and path not in derived:
                derived.append(path)
        if len(derived) > 1:
            return derived[:10]

    if is_woo:
        return list(fallback_woo)
    return ["/"]


def validate_files_root(value: Any, *, site_id: str) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        return ""
    if not _FILES_ROOT.fullmatch(text) or ".." in text.split("/"):
        raise ValueError(f"{site_id}: files_root must be an absolute path without '..'")
    return text


_files_root = validate_files_root


def files_root_narrow(value: str) -> bool:
    """True when a remote root is deep enough to jail one site."""
    text = str(value or "").strip().rstrip("/")
    parts = [part for part in text.split("/") if part]
    if len(parts) < 3 or any(part in {".", ".."} for part in parts):
        return False
    for prefix in _BROAD_ROOTS:
        if text == prefix or text.startswith(prefix + "/"):
            return False
    return True


def validate_ssh_host(value: Any, *, site_id: str) -> str:
    text = str(value or "").strip().lower().rstrip(".")
    if not text:
        return ""
    if not _SSH_HOST.fullmatch(text):
        raise ValueError(f"{site_id}: ssh_host must be a hostname")
    return text


_ssh_host = validate_ssh_host


def _short_text(value: Any, *, field: str, limit: int, allow_empty: bool = False) -> str:
    text = str(value or "").replace("\x00", "").strip()
    if any(ch in text for ch in "\r\n"):
        raise ValueError(f"{field} must be a single line")
    if not text and not allow_empty:
        raise ValueError(f"{field} is required")
    if len(text) > limit:
        raise ValueError(f"{field} is too long")
    return text
