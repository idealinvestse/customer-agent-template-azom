"""Unified direct-write policy, verified target binding, snapshot validation, and HTML readback checks."""

from __future__ import annotations

import html
import inspect
import json
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission, resolve_actor
from ecom_ops.runtime_env import (
    env_flag,
    staging_deploy_enabled,
    staging_first_required,
    staging_safety_required,
)
from ecom_ops.security import SecurityError
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.models import Site

COMMERCIAL_PRODUCT_FIELDS: frozenset[str] = frozenset(
    {"regular_price", "sale_price", "price", "stock_quantity", "stock_status"}
)
STOCK_ONLY_PRODUCT_FIELDS: frozenset[str] = frozenset({"stock_quantity", "stock_status"})

VERIFICATION_WRITE_ACCEPTED = "write_accepted"
VERIFICATION_WRITE_UNKNOWN = "write_outcome_unknown"
VERIFICATION_PENDING = "verification_pending"
VERIFICATION_FAILED = "verification_failed"
VERIFICATION_VERIFIED = "verified"
VERIFICATION_ROLLBACK_REQUIRED = "rollback_required"

_DEFINITIVE_HTTP_REJECT_CODES: frozenset[int] = frozenset(
    {400, 401, 403, 404, 405, 409, 410, 412, 413, 415, 422}
)
_UNCERTAIN_HTTP_CODES: frozenset[int] = frozenset({408, 429})
_TRANSPORT_EXC_NAMES: frozenset[str] = frozenset(
    {
        "RequestException",
        "ReadTimeout",
        "ConnectTimeout",
        "ChunkedEncodingError",
        "RetryError",
        "SSLError",
        "ProxyError",
        "HTTPError",
        "TimeoutException",
        "NetworkError",
        "ProtocolError",
        "MaxRetryError",
        "NewConnectionError",
        "RemoteDisconnected",
    }
)

_SAFE_SITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MARKETS = frozenset({"no", "se", "dk", "fi"})
_HTML_TAG_RE = re.compile(r"<[a-zA-Z!/][^>]*>")
_HTML_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_FUNCTIONAL_HTML_ATTRS = frozenset(
    {
        "href",
        "src",
        "alt",
        "title",
        "id",
        "name",
        "type",
        "action",
        "method",
        "target",
        "rel",
        "role",
        "aria-label",
        "value",
        "placeholder",
        "colspan",
        "rowspan",
        "width",
        "height",
    }
)


class DirectWritePolicyError(SecurityError):
    """Raised when a direct WordPress/WooCommerce write violates policy or target binding."""


class SnapshotRequiredError(SecurityError):
    """Raised when a mandatory pre-write snapshot could not be captured or validated."""


@dataclass(frozen=True)
class VerifiedWriteTarget:
    actor_obj: Actor
    site: Site | None
    site_id: str
    environment: str
    domain: str | None
    site_explicit: bool


@dataclass(frozen=True)
class ReadbackVerificationResult:
    status: str
    verified: bool
    mismatches: tuple[str, ...] = ()
    error_class: str | None = None
    detail: str = ""


class _HtmlStructureParser(HTMLParser):
    """Parse HTML into a canonical structural + attribute + text token sequence."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tokens: list[tuple[str, ...]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._push_start(tag, attrs, self_closing=tag.lower() in _HTML_VOID_TAGS)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._push_start(tag, attrs, self_closing=True)

    def _push_start(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> None:
        clean_tag = str(tag or "").strip().lower()
        norm_attrs: list[tuple[str, str]] = []
        for raw_k, raw_v in attrs:
            k = str(raw_k or "").strip().lower()
            if not k:
                continue
            v = html.unescape(str(raw_v or ""))
            if k == "class":
                norm_v = " ".join(sorted({c for c in v.split() if c}))
                if norm_v:
                    norm_attrs.append(("class", norm_v))
            elif k in _FUNCTIONAL_HTML_ATTRS or k.startswith("data-"):
                norm_attrs.append((k, " ".join(v.split())))
        norm_attrs.sort()
        self.tokens.append(("start", clean_tag, str(norm_attrs)))
        if self_closing and clean_tag in _HTML_VOID_TAGS:
            return

    def handle_endtag(self, tag: str) -> None:
        clean_tag = str(tag or "").strip().lower()
        if clean_tag in _HTML_VOID_TAGS:
            return
        self.tokens.append(("end", clean_tag, ""))

    def handle_data(self, data: str) -> None:
        text = " ".join(html.unescape(str(data or "")).split())
        if text:
            self.tokens.append(("text", text, ""))

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        raw = str(data or "").strip()
        if raw.startswith(("wp:", "/wp:")):
            norm = " ".join(raw.split())
            self.tokens.append(("comment", norm, ""))


def _parse_html_tokens(raw: str) -> list[tuple[str, ...]]:
    parser = _HtmlStructureParser()
    parser.feed(str(raw or ""))
    parser.close()
    return parser.tokens


def html_content_matches(expected: Any, actual: Any) -> bool:
    """Compare HTML bodies preserving tags, links, media sources, classes, and headings."""
    exp_s = str(expected if expected is not None else "").strip()
    act_s = str(actual if actual is not None else "").strip()
    if exp_s == act_s:
        return True
    if not exp_s and not act_s:
        return True
    if not act_s:
        return False

    exp_tokens = _parse_html_tokens(exp_s)
    act_tokens = _parse_html_tokens(act_s)
    if exp_tokens == act_tokens:
        return True

    # Allow benign single <p>...</p> wpautop wrapper ONLY when expected is pure plain text (no tags).
    if not _HTML_TAG_RE.search(exp_s):
        exp_text = " ".join(html.unescape(exp_s).split())
        if act_tokens == [
            ("start", "p", "[]"),
            ("text", exp_text, ""),
            ("end", "p", ""),
        ]:
            return True
    return False


def _is_monkeypatched(fn: Any, expected_module: str, expected_qualname: str) -> bool:
    if fn is None:
        return False
    mod = str(getattr(fn, "__module__", "") or "")
    qual = str(getattr(fn, "__qualname__", "") or "")
    return mod != expected_module or qual != expected_qualname


def accepts_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True if ``fn`` accepts ``kwarg`` explicitly or via ``**kwargs``.

    Used to choose a write call signature BEFORE calling it, instead of retrying a
    mutating call after ``TypeError`` (which can double-write if the error was raised
    after the remote request was sent).
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg in sig.parameters:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values())


def _env_int(name: str, default: int, *, lo: int, hi: int) -> int:
    try:
        val = int(str(os.environ.get(name, "") or default).strip())
    except ValueError:
        val = default
    return max(lo, min(hi, val))


def _env_float(name: str, default: float, *, lo: float, hi: float) -> float:
    try:
        val = float(str(os.environ.get(name, "") or default).strip())
    except ValueError:
        val = default
    return max(lo, min(hi, val))


def reconcile_read_attempts() -> int:
    """Bounded number of independent readbacks after an ambiguous write failure."""
    return _env_int("AZOM_WRITE_RECONCILE_READS", 3, lo=1, hi=10)


def reconcile_read_delay_seconds() -> float:
    """Delay between readbacks (0 in mock mode unless explicitly configured)."""
    default = 0.0 if is_mock_mode() else 1.5
    return _env_float("AZOM_WRITE_RECONCILE_DELAY_S", default, lo=0.0, hi=15.0)


_SLEEP: Callable[[float], None] = time.sleep


def poll_readback(
    read_once: Callable[[], Any],
    *,
    accept: Callable[[Any], bool],
    attempts: int | None = None,
    delay_s: float | None = None,
) -> tuple[Any, bool, int]:
    """Read up to ``attempts`` times until ``accept(value)``; returns ``(last, accepted, reads)``.

    ``read_once`` returning/raising is never retried as a write; only reads are repeated.
    """
    n = reconcile_read_attempts() if attempts is None else max(1, int(attempts))
    wait = reconcile_read_delay_seconds() if delay_s is None else max(0.0, float(delay_s))
    last: Any = None
    for idx in range(n):
        if idx and wait:
            _SLEEP(wait)
        try:
            last = read_once()
        except Exception:
            last = None
        if accept(last):
            return last, True, idx + 1
    return last, False, n


def should_auto_bind_entity_drift_client(kind: str) -> bool:
    """Return True if live mode or the mock client factory was monkeypatched."""
    if not is_mock_mode():
        return True
    if kind == "woo":
        from ecom_ops.integrations import woocommerce as woo_mod

        return _is_monkeypatched(
            woo_mod.woo_client_for_site,
            "ecom_ops.integrations.woocommerce",
            "woo_client_for_site",
        ) or _is_monkeypatched(
            woo_mod.client_from_env,
            "ecom_ops.integrations.woocommerce",
            "client_from_env",
        )
    if kind == "wp":
        from ecom_ops.integrations import wordpress as wp_mod
        from ecom_ops.integrations.wp import component_reads as comp_mod

        return _is_monkeypatched(
            comp_mod.wp_client_for_site,
            "ecom_ops.integrations.wp.component_reads",
            "wp_client_for_site",
        ) or _is_monkeypatched(
            wp_mod.wp_client_from_env,
            wp_mod.__name__,
            "wp_client_from_env",
        )
    return False


def _parse_domain_hint(domain: str | None) -> tuple[str, str]:
    raw = str(domain or "").strip().lower().lstrip(".")
    if not raw:
        return "", ""
    host = ""
    if "://" in raw:
        host = (urlparse(raw).hostname or "").strip().lower()
    elif "." in raw:
        host = raw.split("/", 1)[0].strip().lower()
    mkt = ""
    if host:
        tail = host.rsplit(".", 1)[-1] if "." in host else ""
        if tail in _MARKETS:
            mkt = tail
    elif raw in _MARKETS:
        mkt = raw
    elif raw.startswith(("azom-", "azom_")):
        cand = raw[5:]
        if cand in _MARKETS:
            mkt = cand
    return host, mkt


def resolve_verified_write_target(
    *,
    site_id: str | None = None,
    domain: str | None = None,
) -> tuple[Site | None, str, str, bool]:
    """Resolve and validate ``(site_obj, canonical_site_id, environment, site_explicit)``."""
    from ecom_ops.wp_ops.registry import load_sites, site_by_id, site_for_market

    clean_sid = str(site_id or "").strip().lower()
    dom_host, dom_mkt = _parse_domain_hint(domain)
    sites = load_sites()

    if clean_sid:
        if not _SAFE_SITE_RE.fullmatch(clean_sid):
            raise DirectWritePolicyError(
                f"Ogiltigt sajt-ID '{site_id}' (SiteNotVerified) — ingen ändring utfördes."
            )
        matched = site_by_id(sites, clean_sid)
        if matched is None:
            raise DirectWritePolicyError(
                f"Okänd eller ej registrerad webbplats '{clean_sid}' (SiteNotVerified) — ingen ändring utfördes."
            )
        site_env = str(matched.environment or "production").strip().lower() or "production"
        site_mkt = (
            matched.resolved_market()
            if hasattr(matched, "resolved_market") and callable(matched.resolved_market)
            else ""
        )
        if dom_mkt and site_mkt and dom_mkt != site_mkt:
            raise DirectWritePolicyError(
                f"Marknad/domän '{domain}' matchar inte sajt '{matched.id}' ({site_mkt}) "
                "(SiteDomainMismatch) — ingen ändring utfördes."
            )
        if dom_host:
            canon_host = (urlparse(str(matched.canonical_url or "")).hostname or "").strip().lower()
            allowed_hosts = {canon_host} if canon_host else set()
            for alias in getattr(matched, "aliases", ()) or ():
                a_clean = str(alias or "").strip().lower()
                if "." in a_clean:
                    allowed_hosts.add(a_clean)
            if allowed_hosts and dom_host not in allowed_hosts:
                raise DirectWritePolicyError(
                    f"Domän '{domain}' matchar inte sajt '{matched.id}' ({canon_host}) "
                    "(SiteDomainMismatch) — ingen ändring utfördes."
                )
            is_stg_host = dom_host.startswith("staging.") or "-staging" in dom_host
            if is_stg_host and site_env != "staging":
                raise DirectWritePolicyError(
                    f"Staging-domän '{domain}' får inte skrivas mot produktionssajt '{matched.id}' "
                    "(SiteDomainMismatch) — ingen ändring utfördes."
                )
        return matched, matched.id, site_env, True

    if domain is not None and str(domain).strip():
        if dom_host:
            exact = [
                s
                for s in sites
                if (urlparse(str(s.canonical_url or "")).hostname or "").strip().lower() == dom_host
            ]
            if len(exact) == 1:
                chosen = exact[0]
                return chosen, chosen.id, str(chosen.environment or "production").lower(), False
            if exact:
                prefer_stg = dom_host.startswith("staging.")
                for s in exact:
                    if (s.environment == "staging") == prefer_stg:
                        return s, s.id, str(s.environment or "production").lower(), False
                chosen = exact[0]
                return chosen, chosen.id, str(chosen.environment or "production").lower(), False

        if dom_mkt:
            matched_mkt = site_for_market(sites, dom_mkt, prefer_production=True)
            if matched_mkt is not None:
                return (
                    matched_mkt,
                    matched_mkt.id,
                    str(matched_mkt.environment or "production").lower(),
                    False,
                )
            suffix_matches = [
                s
                for s in sites
                if (urlparse(str(s.canonical_url or "")).hostname or "").strip().lower().endswith(f".{dom_mkt}")
                or s.id == f"azom-{dom_mkt}"
            ]
            for s in suffix_matches:
                if s.environment == "production":
                    return s, s.id, "production", False
            if suffix_matches:
                chosen = suffix_matches[0]
                return chosen, chosen.id, str(chosen.environment or "production").lower(), False

        if not is_mock_mode():
            raise DirectWritePolicyError(
                f"Kunde inte verifiera målsajt för '{domain}' i sajtregistret (SiteNotVerified) — ingen ändring utfördes."
            )
        # Mock registry uses environment-neutral mock-shop/mock-staging; match cleanly without inventing ids.
        if dom_host.startswith("staging.") or "staging" in str(domain).lower():
            mock_stg = site_by_id(sites, "mock-staging") or next(
                (s for s in sites if s.environment == "staging"), None
            )
            if mock_stg is not None:
                return mock_stg, mock_stg.id, "staging", False
        mock_prod = site_by_id(sites, "mock-shop") or next(
            (s for s in sites if s.environment == "production"), None
        )
        if mock_prod is not None:
            return mock_prod, mock_prod.id, "production", False
        raise DirectWritePolicyError(
            f"Ingen mock-sajt registrerad för '{domain}' (SiteNotVerified) — ingen ändring utfördes."
        )

    prod_sites = [s for s in sites if s.environment == "production"]
    if not is_mock_mode() and len(prod_sites) != 1:
        raise DirectWritePolicyError(
            "Otydlig målsajt (AmbiguousSiteTarget) — ange explicit site_id eller marknad."
        )
    if prod_sites:
        chosen = prod_sites[0]
        return chosen, chosen.id, str(chosen.environment or "production").lower(), False
    if sites:
        chosen = sites[0]
        return chosen, chosen.id, str(chosen.environment or "production").lower(), False
    raise DirectWritePolicyError("Ingen registrerad webbplats hittades (SiteNotVerified).")


def verify_staging_write_allowed(
    site_obj: Site | None,
    *,
    resolved_site_id: str,
    bridge_client: Any = None,
) -> None:
    """Enforce fail-closed live staging deploy gate and Bridge /staging/safety guards."""
    if not staging_deploy_enabled():
        raise DirectWritePolicyError(
            "Direkt staging-skrivning är avstängd (StagingDeployDisabled) — "
            "kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1 i processmiljön."
        )
    if site_obj is None:
        raise DirectWritePolicyError(
            f"Staging-sajten '{resolved_site_id}' kunde inte verifieras i registret (SiteNotVerified) — "
            "ingen ändring utfördes."
        )
    if not staging_safety_required():
        return

    bc = bridge_client
    if bc is None:
        from ecom_ops.integrations.wp.bridge_client import (
            bridge_client_for_site,
            bridge_enabled,
        )

        if bridge_enabled():
            bc = bridge_client_for_site(site_obj)
    if bc is None:
        raise DirectWritePolicyError(
            "Staging-säkerhetskontroll kräver aktiv Bridge (StagingUnsafe: AZOM_WP_BRIDGE_ENABLED=1 + "
            f"WP_BRIDGE_SECRET_*) för {resolved_site_id}."
        )
    try:
        safety = bc.staging_safety()
    except Exception as exc:
        raise DirectWritePolicyError(
            f"Staging-säkerhetskontroll misslyckades (StagingUnsafe: {type(exc).__name__}) för {resolved_site_id}."
        ) from exc
    if not isinstance(safety, dict):
        raise DirectWritePolicyError(
            f"Staging-sajten {resolved_site_id} returnerade ogiltig säkerhetsrapport (StagingUnsafe) — "
            "ingen ändring utfördes."
        )
    checks_map = safety.get("checks") if isinstance(safety.get("checks"), dict) else {}
    gw_safe_obj = safety.get("payment_gateways_safe")
    failed_guards = [
        guard
        for guard in (
            "payment_gateways_disarmed",
            "mail_blocked",
            "mail_sink_active",
            "webhooks_paused",
            "webhooks_blocked",
            "noindex",
            "noindex_ok",
            "staging_guard_active",
        )
        if safety.get(guard) is False or checks_map.get(guard) is False
    ]
    if isinstance(gw_safe_obj, dict) and gw_safe_obj.get("safe") is False:
        if "live_payment_gateways_active" not in failed_guards:
            failed_guards.append("live_payment_gateways_active")
    if safety.get("safe_for_staging_deploy") is not True or failed_guards:
        reasons = [str(r) for r in (safety.get("blocking_reasons") or []) if str(r).strip()]
        for g in failed_guards:
            if g not in reasons:
                reasons.append(g)
        if not reasons:
            reasons = ["staging_safety_failed"]
        raise DirectWritePolicyError(
            f"Staging-sajten {resolved_site_id} saknar nödvändiga skydd (StagingUnsafe: {', '.join(reasons)}) — "
            "ingen ändring utfördes."
        )


def authorize_direct_write(
    *,
    kind: str,
    actor: str,
    site_id: str | None = None,
    domain: str | None = None,
    fields: dict[str, Any] | None = None,
    bridge_client: Any = None,
) -> VerifiedWriteTarget:
    """Enforce unified RBAC, kill-switch, staging-first, staging-safety, and production isolation."""
    from ecom_ops.wp_ops.registry import (
        check_production_isolation,
        load_sites,
        paired_staging_site,
    )

    actor_obj = resolve_actor(actor)
    clean_kind = str(kind or "").strip().lower()
    field_keys = {str(k) for k in (fields or {})}

    if clean_kind == "product_update":
        require_permission(actor_obj, Permission.PRODUCT_DESC_WRITE)
        if field_keys & COMMERCIAL_PRODUCT_FIELDS:
            require_permission(actor_obj, Permission.ORDER_STATUS_UPDATE)
    elif clean_kind == "product_desc":
        require_permission(actor_obj, Permission.PRODUCT_DESC_WRITE)
    elif clean_kind in {"page_update", "post_update", "site_update"}:
        require_permission(actor_obj, Permission.WP_OPS_OPERATE)
    elif clean_kind == "plugin_status":
        require_permission(actor_obj, Permission.WP_OPS_ADMIN)
    else:
        raise DirectWritePolicyError(f"Okänd direktändringstyp: {kind!r}.")

    if env_flag("AZOM_WP_DEPLOY_KILL"):
        raise DirectWritePolicyError(
            "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt — ändringen nekas."
        )
    if clean_kind == "plugin_status" and env_flag("AZOM_WP_PLUGIN_MUTATE_KILL"):
        raise DirectWritePolicyError(
            "Nödstopp (AZOM_WP_PLUGIN_MUTATE_KILL) är aktivt — pluginändring nekas."
        )

    site_obj, resolved_site_id, resolved_env, site_explicit = resolve_verified_write_target(
        site_id=site_id,
        domain=domain,
    )
    if resolved_env == "staging" and (
        not is_mock_mode() or env_flag("AZOM_WP_ENFORCE_STAGING_SAFETY_DIRECT")
    ):
        verify_staging_write_allowed(
            site_obj,
            resolved_site_id=resolved_site_id,
            bridge_client=bridge_client,
        )
    if resolved_env == "production" and site_obj is not None:
        paired_stg = paired_staging_site(load_sites(), site_obj.id)
        isolated, iso_err, iso_msg = check_production_isolation(site_obj, paired_stg)
        if not isolated:
            raise DirectWritePolicyError(f"{iso_msg} ({iso_err})")
    enforce_staging_first = (not is_mock_mode()) or env_flag(
        "AZOM_WP_ENFORCE_STAGING_FIRST_DIRECT"
    )
    if resolved_env == "production" and enforce_staging_first and staging_first_required():
        is_allowed_stock_sync = (
            clean_kind == "product_update"
            and bool(field_keys)
            and field_keys.issubset(STOCK_ONLY_PRODUCT_FIELDS)
            and env_flag("AZOM_WP_ALLOW_DIRECT_STOCK_SYNC")
        )
        if not is_allowed_stock_sync and not env_flag("AZOM_WP_ALLOW_DIRECT_PROD_WRITES"):
            raise DirectWritePolicyError(
                "Direktskrivning till produktion nekas (StagingFirstRequired) — "
                "använd 4-stegs staging-pipelinen (wr-* -> staging -> granskning -> promote)."
            )

    return VerifiedWriteTarget(
        actor_obj=actor_obj,
        site=site_obj,
        site_id=resolved_site_id,
        environment=resolved_env,
        domain=str(domain).strip() if domain else None,
        site_explicit=site_explicit,
    )


def check_direct_write_policy(
    *,
    kind: str,
    actor: str,
    site_id: str | None = None,
    domain: str | None = None,
    fields: dict[str, Any] | None = None,
    bridge_client: Any = None,
) -> tuple[Actor, str, str]:
    """Compatibility wrapper returning ``(actor_obj, resolved_site_id, resolved_environment)``."""
    target = authorize_direct_write(
        kind=kind,
        actor=actor,
        site_id=site_id,
        domain=domain,
        fields=fields,
        bridge_client=bridge_client,
    )
    return target.actor_obj, target.site_id, target.environment


def is_definitive_write_rejection(exc: BaseException) -> bool:
    """Return True ONLY when an exception proves remote mutation was rejected pre-apply."""
    def_attr = getattr(exc, "definitive_rejection", None)
    if isinstance(def_attr, bool):
        return def_attr
    if type(exc).__name__ in {"BridgeHostMismatch", "BridgeEnvironmentMismatch"}:
        return True
    for attr in ("status_code", "http_status", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and val > 0:
            if val in _DEFINITIVE_HTTP_REJECT_CODES:
                return True
            if val in _UNCERTAIN_HTTP_CODES or 300 <= val < 400 or val >= 500:
                return False
    resp = getattr(exc, "response", None)
    if resp is not None:
        for attr in ("status_code", "status", "code"):
            val = getattr(resp, attr, None)
            if isinstance(val, int) and val > 0:
                if val in _DEFINITIVE_HTTP_REJECT_CODES:
                    return True
                if val in _UNCERTAIN_HTTP_CODES or 300 <= val < 400 or val >= 500:
                    return False

    cur: BaseException | None = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    seen: set[int] = {id(exc)}
    for _ in range(4):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        c_def = getattr(cur, "definitive_rejection", None)
        if isinstance(c_def, bool):
            return c_def
        for attr in ("status_code", "http_status", "status"):
            val = getattr(cur, attr, None)
            if isinstance(val, int) and val > 0:
                if val in _DEFINITIVE_HTTP_REJECT_CODES:
                    return True
                if val in _UNCERTAIN_HTTP_CODES or 300 <= val < 400 or val >= 500:
                    return False
        c_resp = getattr(cur, "response", None)
        if c_resp is not None:
            for attr in ("status_code", "status", "code"):
                val = getattr(c_resp, attr, None)
                if isinstance(val, int) and val > 0:
                    if val in _DEFINITIVE_HTTP_REJECT_CODES:
                        return True
                    if val in _UNCERTAIN_HTTP_CODES or 300 <= val < 400 or val >= 500:
                        return False
        if (
            isinstance(cur, (TimeoutError, ConnectionError, OSError))
            or type(cur).__name__ in _TRANSPORT_EXC_NAMES
            or getattr(cur, "request", None) is not None
        ):
            return False
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)

    if isinstance(exc, SecurityError) and not isinstance(
        exc, (DirectWritePolicyError, SnapshotRequiredError)
    ):
        low = str(exc).lower()
        if any(
            marker in low
            for marker in (
                "transport error",
                "timed out",
                "timeout",
                "non-json",
                "connection",
                "api error 5",
                "api error 408",
                "api error 429",
                "api error 3",
            )
        ):
            return False
    if isinstance(exc, json.JSONDecodeError):
        return False
    if isinstance(exc, (DirectWritePolicyError, SnapshotRequiredError, AccessDenied, ValueError, TypeError)):
        return True
    return False


def _norm_url_path(raw_path: str, *, strip_api: bool = False) -> str:
    clean = "/" + "/".join(seg for seg in str(raw_path or "").split("/") if seg)
    if clean == "/":
        clean = ""
    if strip_api:
        for suffix in ("/wp-json/wc/v3", "/wp-json/wp/v2", "/wp-json"):
            if clean.endswith(suffix):
                clean = clean[: -len(suffix)]
                break
    return clean


def _extract_client_base_url(client: Any) -> str:
    raw = str(getattr(client, "base_url", None) or "").strip()
    if raw:
        return raw
    transport = getattr(client, "transport", None)
    if transport is not None:
        return str(getattr(transport, "base_url", None) or "").strip()
    return ""


def verify_client_url_binding(
    client: Any,
    site: Site,
    *,
    allow_mock_local: bool = False,
) -> None:
    """Strictly verify client scheme, host, port, and normalized base path against ``site.canonical_url``."""
    expected_raw = str(getattr(site, "canonical_url", "") or "").strip()
    actual_raw = _extract_client_base_url(client)
    if not expected_raw or not actual_raw:
        raise DirectWritePolicyError(
            "Klient eller sajt saknar giltig bas-URL (SiteClientMismatch) — ingen ändring utfördes."
        )
    try:
        exp_p = urlparse(expected_raw)
        act_p = urlparse(actual_raw)
        exp_port = exp_p.port or (443 if (exp_p.scheme or "").lower() == "https" else 80)
        act_port = act_p.port or (443 if (act_p.scheme or "").lower() == "https" else 80)
    except ValueError as exc:
        raise DirectWritePolicyError(
            "Klient eller sajt har ogiltig bas-URL (SiteClientMismatch) — ingen ändring utfördes."
        ) from exc

    exp_scheme = (exp_p.scheme or "").strip().lower()
    act_scheme = (act_p.scheme or "").strip().lower()
    exp_host = (exp_p.hostname or "").strip().lower()
    act_host = (act_p.hostname or "").strip().lower()
    if (
        exp_scheme not in {"http", "https"}
        or act_scheme not in {"http", "https"}
        or not exp_host
        or not act_host
    ):
        raise DirectWritePolicyError(
            "Klient eller sajt saknar giltig bas-URL (SiteClientMismatch) — ingen ändring utfördes."
        )

    exp_path = _norm_url_path(exp_p.path, strip_api=False)
    act_path = _norm_url_path(act_p.path, strip_api=True)
    if (
        allow_mock_local
        and is_mock_mode()
        and act_scheme == "https"
        and act_host == "mock.local"
        and act_port == 443
        and act_path == ""
    ):
        return

    if (act_scheme, act_host, act_port, act_path) != (exp_scheme, exp_host, exp_port, exp_path):
        raise DirectWritePolicyError(
            f"Klientens URL '{actual_raw}' matchar inte verifierad sajt '{site.id}' "
            f"('{expected_raw}') (SiteClientMismatch) — ingen ändring utfördes."
        )


_verify_client_host_binding = verify_client_url_binding


@dataclass(frozen=True)
class VerifiedSiteContext:
    """Lifecycle-wide verified site identity and strict isolated client factory."""

    site: Site
    site_id: str
    environment: str
    canonical_url: str
    market: str
    secret_ref: str
    woo_secret_ref: str
    site_explicit: bool = True
    domain: str | None = None

    def woo_client(
        self,
        *,
        use_mock: bool | None = None,
        override: Any = None,
        factory: Callable[[Site], Any] | None = None,
    ) -> Any:
        if override is not None:
            return override
        if factory is not None:
            return factory(self.site)
        from ecom_ops.integrations import woocommerce as woo_mod

        mock_flag = is_mock_mode() if use_mock is None else bool(use_mock)
        client = woo_mod.woo_client_for_site(
            self.site, use_mock=mock_flag, fallback_to_env=False
        )
        if client is not None:
            verify_client_url_binding(client, self.site)
        return client

    def wp_client(
        self,
        *,
        use_mock: bool | None = None,
        override: Any = None,
        factory: Callable[[Site], Any] | None = None,
    ) -> Any:
        if override is not None:
            return override
        if factory is not None:
            return factory(self.site)
        from ecom_ops.integrations.wp import component_reads as comp_mod

        mock_flag = is_mock_mode() if use_mock is None else bool(use_mock)
        client = comp_mod.wp_client_for_site(
            self.site, use_mock=mock_flag, fallback_to_env=False
        )
        if client is not None:
            verify_client_url_binding(client, self.site)
        return client

    def bridge_client(
        self,
        *,
        override: Any = None,
        factory: Callable[[Site], Any] | None = None,
    ) -> Any:
        if override is not None:
            return override
        if factory is not None:
            return factory(self.site)
        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

        bc = bridge_client_for_site(self.site)
        if bc is not None:
            t_base = _extract_client_base_url(bc)
            if t_base and getattr(self.site, "canonical_url", ""):
                verify_client_url_binding(bc, self.site)
        return bc


def build_verified_site_context(
    site: Site,
    *,
    site_explicit: bool = True,
    domain: str | None = None,
) -> VerifiedSiteContext:
    """Construct a :class:`VerifiedSiteContext` from a validated registry :class:`Site`."""
    from ecom_ops.integrations.woocommerce import woo_secret_env_name

    market = (
        site.resolved_market()
        if hasattr(site, "resolved_market") and callable(site.resolved_market)
        else str(getattr(site, "market", "") or "")
    )
    return VerifiedSiteContext(
        site=site,
        site_id=site.id,
        environment=str(site.environment or "production").strip().lower() or "production",
        canonical_url=str(site.canonical_url or "").strip(),
        market=market,
        secret_ref=str(getattr(site, "secret_ref", "") or ""),
        woo_secret_ref=woo_secret_env_name(site.id),
        site_explicit=site_explicit,
        domain=domain,
    )


def bind_woo_client_for_target(target: VerifiedWriteTarget) -> Any:
    """Bind a WooCommerce client strictly to ``target.site`` with fail-closed isolation."""
    if target.site is None:
        raise DirectWritePolicyError(
            f"Målsajten '{target.site_id}' saknar verifierat registerobjekt (SiteNotVerified)."
        )
    from ecom_ops.integrations import woocommerce as woo_mod

    site_factory = woo_mod.woo_client_for_site
    env_factory = woo_mod.client_from_env
    site_patched = _is_monkeypatched(
        site_factory, "ecom_ops.integrations.woocommerce", "woo_client_for_site"
    )
    env_patched = _is_monkeypatched(
        env_factory, "ecom_ops.integrations.woocommerce", "client_from_env"
    )

    if (
        is_mock_mode()
        and not target.site_explicit
        and target.environment != "staging"
        and env_patched
        and not site_patched
    ):
        client = env_factory(use_mock=True, domain=target.domain)
    else:
        client = site_factory(target.site, use_mock=None, fallback_to_env=False)

    if client is None:
        raise DirectWritePolicyError(
            f"WooCommerce-klient saknar isolerade nycklar för {target.site_id} "
            "(SiteCredentialsMissing) — ingen ändring utfördes."
        )
    verify_client_url_binding(
        client,
        target.site,
        allow_mock_local=(is_mock_mode() and not target.site_explicit and target.environment != "staging"),
    )
    return client


def bind_wp_client_for_target(target: VerifiedWriteTarget) -> Any:
    """Bind a WordPress client strictly to ``target.site`` with fail-closed isolation."""
    if target.site is None:
        raise DirectWritePolicyError(
            f"Målsajten '{target.site_id}' saknar verifierat registerobjekt (SiteNotVerified)."
        )
    from ecom_ops.integrations import wordpress as wp_mod
    from ecom_ops.integrations.wp import component_reads as comp_mod

    site_factory = comp_mod.wp_client_for_site
    env_factory = wp_mod.wp_client_from_env
    site_patched = _is_monkeypatched(
        site_factory, "ecom_ops.integrations.wp.component_reads", "wp_client_for_site"
    )
    env_patched = _is_monkeypatched(
        env_factory, wp_mod.__name__, "wp_client_from_env"
    )

    if (
        is_mock_mode()
        and not target.site_explicit
        and target.environment != "staging"
        and env_patched
        and not site_patched
    ):
        client = env_factory(use_mock=True, domain=target.domain)
    else:
        client = site_factory(target.site, use_mock=None, fallback_to_env=False)
        if client is None and is_mock_mode():
            client = site_factory(target.site, use_mock=True, fallback_to_env=False)

    if client is None:
        raise DirectWritePolicyError(
            f"WordPress-klient saknar isolerade nycklar för {target.site_id} "
            "(SiteCredentialsMissing) — ingen ändring utfördes."
        )
    verify_client_url_binding(
        client,
        target.site,
        allow_mock_local=(is_mock_mode() and not target.site_explicit and target.environment != "staging"),
    )
    return client


def validate_required_snapshot(
    before_obj: Any,
    required_fields: Iterable[str],
    *,
    kind: str = "product",
) -> dict[str, Any]:
    """Validate that every touched original field is present and well-typed before writing."""
    if not isinstance(before_obj, dict) or not before_obj:
        raise SnapshotRequiredError(
            f"Kunde inte läsa förhandssnapshot för {kind} (SnapshotFailed) — ingen ändring utfördes."
        )
    fields = sorted({str(f) for f in required_fields if str(f)})
    missing_or_invalid: list[str] = []
    subset: dict[str, Any] = {}
    for field in fields:
        if field not in before_obj:
            missing_or_invalid.append(field)
            continue
        val = before_obj.get(field)
        if field == "stock_quantity":
            if "manage_stock" not in before_obj:
                missing_or_invalid.append("manage_stock")
                continue
            manage = before_obj.get("manage_stock")
            if manage is True and val is None:
                missing_or_invalid.append(field)
                continue
            if val is not None:
                try:
                    int(val)
                except (TypeError, ValueError):
                    missing_or_invalid.append(field)
                    continue
            subset["manage_stock"] = manage
            subset[field] = val
        elif field in {"regular_price", "price"}:
            if not isinstance(val, (str, int, float)):
                missing_or_invalid.append(field)
                continue
            subset[field] = val
        else:
            if val is None:
                missing_or_invalid.append(field)
                continue
            subset[field] = val
    if missing_or_invalid:
        raise SnapshotRequiredError(
            f"Ofullständig förhandssnapshot för {kind} (SnapshotFailed: {', '.join(missing_or_invalid)}) — ingen ändring utfördes."
        )
    return subset


def extract_wp_item_snapshot_fields(item: Any) -> tuple[dict[str, Any], set[str]]:
    """Extract normalized fields and explicitly present field keys from a WP page/post object."""
    if item is None:
        return {}, set()
    raw = item if isinstance(item, dict) else getattr(item, "raw", None)
    raw_dict = raw if isinstance(raw, dict) else {}
    present: set[str] = set()

    title_val: Any = None
    if "title" in raw_dict:
        t_raw = raw_dict.get("title")
        if isinstance(t_raw, dict):
            title_val = t_raw.get("raw") if t_raw.get("raw") is not None else t_raw.get("rendered")
        else:
            title_val = t_raw
        if title_val is not None:
            present.add("title")
    else:
        obj_title = getattr(item, "title", None)
        if obj_title is not None and not isinstance(item, dict):
            title_val = str(obj_title)
            if title_val.strip() or not raw_dict:
                present.add("title")

    content_val: Any = None
    if "content" in raw_dict:
        c_raw = raw_dict.get("content")
        if isinstance(c_raw, dict):
            content_val = c_raw.get("raw") if c_raw.get("raw") is not None else c_raw.get("rendered")
        else:
            content_val = c_raw
        if content_val is not None:
            present.add("content")
    elif not isinstance(item, dict) and hasattr(item, "content"):
        c_attr = getattr(item, "content", None)
        if c_attr is not None:
            content_val = c_attr
            present.add("content")

    status_val: Any = raw_dict.get("status") if "status" in raw_dict else getattr(item, "status", None)
    if status_val is not None and str(status_val).strip():
        present.add("status")

    snap = {
        "title": str(title_val or ""),
        "content": str(content_val or ""),
        "status": str(status_val or ""),
    }
    return snap, present


def validate_wp_item_snapshot(
    item: Any,
    required_fields: Iterable[str],
    *,
    kind: str = "page",
) -> dict[str, Any]:
    """Validate that touched WordPress page/post fields exist in pre-write snapshot."""
    if item is None:
        raise SnapshotRequiredError(
            f"Kunde inte läsa förhandssnapshot för {kind} (SnapshotFailed) — ingen ändring utfördes."
        )
    snap, present = extract_wp_item_snapshot_fields(item)
    missing = [str(f) for f in sorted({str(k) for k in required_fields if str(k)}) if f not in present]
    if missing:
        raise SnapshotRequiredError(
            f"Ofullständig förhandssnapshot för {kind} (SnapshotFailed: {', '.join(missing)}) — ingen ändring utfördes."
        )
    return snap


def product_field_matches(field_name: str, expected: Any, actual: Any) -> bool:
    """Compare a requested WooCommerce product field against an independent read-back value."""
    if actual is None:
        return False
    if field_name in {"regular_price", "sale_price", "price"}:
        exp_s = str(expected or "").strip()
        act_s = str(actual or "").strip()
        if exp_s == act_s:
            return True
        try:
            return Decimal(exp_s) == Decimal(act_s)
        except (InvalidOperation, ValueError):
            return False
    if field_name == "stock_quantity":
        try:
            return int(expected) == int(actual)
        except (TypeError, ValueError):
            return str(expected).strip() == str(actual).strip()
    if field_name in {"description", "short_description"}:
        return html_content_matches(expected, actual)
    return str(expected).strip() == str(actual).strip()


def verify_product_fields(
    expected_fields: dict[str, Any],
    *snapshots: Any,
) -> list[str]:
    """Return list of field names whose final read-back value does not match ``expected_fields``.

    Strictly inspects ONLY the final read-back snapshot argument and never falls back to an
    earlier write-response snapshot when independent readback is missing or failed.
    """
    target = snapshots[-1] if snapshots else None
    if not isinstance(target, dict) or not target:
        return sorted(str(k) for k in expected_fields)
    mismatches: list[str] = []
    for key, exp_val in expected_fields.items():
        if key not in target or not product_field_matches(key, exp_val, target.get(key)):
            mismatches.append(str(key))
    return mismatches


def verify_independent_product_readback(
    expected_fields: dict[str, Any],
    readback: Any,
    *,
    readback_error: Exception | None = None,
) -> ReadbackVerificationResult:
    """Classify independent product read-back strictly without trusting write responses."""
    if readback_error is not None or not isinstance(readback, dict) or not readback:
        err_note = type(readback_error).__name__ if readback_error is not None else "EmptyReadback"
        return ReadbackVerificationResult(
            status=VERIFICATION_PENDING,
            verified=False,
            mismatches=tuple(sorted(str(k) for k in expected_fields)),
            error_class="ProductReadbackFailed",
            detail=(
                f"Skrivningen accepterades men oberoende återläsning misslyckades ({err_note}) — "
                "kan inte markeras som verifierad."
            ),
        )
    mismatches = verify_product_fields(expected_fields, readback)
    if mismatches:
        return ReadbackVerificationResult(
            status=VERIFICATION_FAILED,
            verified=False,
            mismatches=tuple(mismatches),
            error_class="ProductVerificationFailed",
            detail=f"Efterkontroll av produkt misslyckades för fält: {', '.join(mismatches)}.",
        )
    return ReadbackVerificationResult(status=VERIFICATION_VERIFIED, verified=True)


def verify_independent_wp_readback(
    expected_fields: dict[str, Any],
    readback: Any,
    *,
    kind: str,
    plugin_id: str | None = None,
    readback_error: Exception | None = None,
) -> ReadbackVerificationResult:
    """Classify independent WordPress read-back strictly (never falls back to write response)."""
    if readback_error is not None or readback is None:
        err_note = type(readback_error).__name__ if readback_error is not None else "EmptyReadback"
        return ReadbackVerificationResult(
            status=VERIFICATION_PENDING,
            verified=False,
            mismatches=tuple(sorted(str(k) for k in expected_fields)),
            error_class="WpReadbackFailed",
            detail=(
                f"Skrivningen ({kind}) accepterades men oberoende återläsning misslyckades ({err_note}) — "
                "kan inte markeras som verifierad."
            ),
        )

    mismatches: list[str] = []
    if kind in {"page", "post"}:
        snap, present = extract_wp_item_snapshot_fields(readback)
        for key, exp_val in expected_fields.items():
            if key not in present:
                mismatches.append(str(key))
                continue
            if key == "content":
                if not html_content_matches(exp_val, snap.get("content")):
                    mismatches.append("content")
            elif str(snap.get(key) or "").strip() != str(exp_val or "").strip():
                mismatches.append(str(key))
    elif kind == "settings":
        if not isinstance(readback, dict) or not readback:
            return ReadbackVerificationResult(
                status=VERIFICATION_PENDING,
                verified=False,
                mismatches=tuple(sorted(str(k) for k in expected_fields)),
                error_class="WpReadbackFailed",
                detail="Sajtinställningar saknar giltigt återläsningssvar.",
            )
        for key, exp_val in expected_fields.items():
            if key not in readback or str(readback.get(key) or "").strip() != str(exp_val or "").strip():
                mismatches.append(str(key))
    elif kind == "plugin_status":
        if not isinstance(readback, list):
            return ReadbackVerificationResult(
                status=VERIFICATION_PENDING,
                verified=False,
                mismatches=("status",),
                error_class="WpReadbackFailed",
                detail="Pluginlistan kunde inte läsas tillbaka för efterkontroll.",
            )
        clean_pid = str(plugin_id or "").strip().lower()
        found_status: str | None = None
        for row in readback:
            if isinstance(row, dict) and str(row.get("plugin") or "").strip().lower() == clean_pid:
                found_status = str(row.get("status") or "").strip().lower()
                break
        exp_status = str(expected_fields.get("status") or "").strip().lower()
        if found_status is None or found_status != exp_status:
            mismatches.append("status")

    if mismatches:
        return ReadbackVerificationResult(
            status=VERIFICATION_FAILED,
            verified=False,
            mismatches=tuple(mismatches),
            error_class="WpVerificationFailed",
            detail=f"Efterkontroll ({kind}) misslyckades för fält: {', '.join(mismatches)}.",
        )
    return ReadbackVerificationResult(status=VERIFICATION_VERIFIED, verified=True)


def reconcile_product_write_exception(
    *,
    exc: Exception,
    expected_fields: dict[str, Any],
    before_snapshot: dict[str, Any],
    fetch_current: Callable[[], Any],
    attempts: int | None = None,
    delay_s: float | None = None,
) -> tuple[str, ReadbackVerificationResult, dict[str, Any] | None]:
    """Reconcile an uncertain WooCommerce write exception against live/remote current state.

    Definitive rejections (HTTP 4xx, policy/validation errors) are read back once. Ambiguous
    failures (timeouts, connection resets, 5xx) are read back a bounded number of times with a
    delay so a delayed/cached apply is detected. An ambiguous failure whose target still shows the
    original value is NOT reported as "not applied": it stays ``write_outcome_unknown`` so the next
    write first reconciles against fresh state (``guard_unresolved_target_writes``).
    """
    definitive = is_definitive_write_rejection(exc)
    exc_name = type(exc).__name__

    def _read() -> dict[str, Any] | None:
        candidate = fetch_current()
        return candidate if isinstance(candidate, dict) and candidate else None

    def _applied(value: Any) -> bool:
        return isinstance(value, dict) and bool(value) and not verify_product_fields(expected_fields, value)

    curr, applied, reads = poll_readback(
        _read,
        accept=_applied,
        attempts=1 if definitive else attempts,
        delay_s=delay_s,
    )
    if applied and isinstance(curr, dict):
        return (
            "reconciled_applied",
            ReadbackVerificationResult(
                status=VERIFICATION_VERIFIED,
                verified=True,
                detail=f"Skrivningen bekräftades via automatisk avstämning efter {exc_name}.",
            ),
            curr,
        )

    if isinstance(curr, dict) and curr:
        after_mm = verify_product_fields(expected_fields, curr)
        before_only = {k: before_snapshot[k] for k in expected_fields if k in before_snapshot}
        unchanged = len(before_only) == len(expected_fields) and not verify_product_fields(before_only, curr)
        if unchanged and definitive:
            return (
                "confirmed_not_applied",
                ReadbackVerificationResult(
                    status="write_failed",
                    verified=False,
                    error_class="ProductUpdateFailed",
                    detail=f"Skrivningen avvisades ({exc_name}); ursprungligt värde bekräftat.",
                ),
                curr,
            )
        detail = (
            f"Skrivresultat okänt efter {exc_name}: ursprungligt värde kvar efter {reads} återläsning(ar), "
            "men skrivningen kan fortfarande slutföras — nästa skrivning stäms av först."
            if unchanged
            else f"Skrivresultat okänt efter {exc_name} — aktuellt tillstånd avviker och kräver granskning."
        )
        return (
            "write_outcome_unknown",
            ReadbackVerificationResult(
                status=VERIFICATION_WRITE_UNKNOWN,
                verified=False,
                mismatches=tuple(after_mm),
                error_class="WriteOutcomeUnknown",
                detail=detail,
            ),
            curr,
        )

    if definitive:
        return (
            "confirmed_not_applied",
            ReadbackVerificationResult(
                status="write_failed",
                verified=False,
                error_class="ProductUpdateFailed",
                detail=f"WooCommerce-skrivningen avvisades ({exc_name}).",
            ),
            None,
        )
    return (
        "write_outcome_unknown",
        ReadbackVerificationResult(
            status=VERIFICATION_WRITE_UNKNOWN,
            verified=False,
            mismatches=tuple(sorted(str(k) for k in expected_fields)),
            error_class="WriteOutcomeUnknown",
            detail=(
                f"Skrivresultat okänt efter {exc_name} och återläsning misslyckades — "
                "automatisk omkörning spärrad."
            ),
        ),
        None,
    )


def reconcile_wp_write_exception(
    *,
    exc: Exception,
    kind: str,
    expected_fields: dict[str, Any],
    before_snapshot: dict[str, Any],
    fetch_current: Callable[[], Any],
    plugin_id: str | None = None,
    attempts: int | None = None,
    delay_s: float | None = None,
) -> tuple[str, ReadbackVerificationResult, Any]:
    """Reconcile an uncertain WordPress write exception against live/remote current state.

    Same policy as :func:`reconcile_product_write_exception`: bounded delayed readbacks for
    ambiguous failures, and "not applied" only when the failure was a definitive rejection.
    """
    definitive = is_definitive_write_rejection(exc)
    exc_name = type(exc).__name__

    def _applied(value: Any) -> bool:
        if value is None:
            return False
        return verify_independent_wp_readback(expected_fields, value, kind=kind, plugin_id=plugin_id).verified

    curr, applied, reads = poll_readback(
        fetch_current,
        accept=_applied,
        attempts=1 if definitive else attempts,
        delay_s=delay_s,
    )
    if applied:
        return (
            "reconciled_applied",
            ReadbackVerificationResult(
                status=VERIFICATION_VERIFIED,
                verified=True,
                detail=f"Skrivningen ({kind}) bekräftades via automatisk avstämning efter {exc_name}.",
            ),
            curr,
        )

    if curr is not None:
        after_res = verify_independent_wp_readback(expected_fields, curr, kind=kind, plugin_id=plugin_id)
        before_only = {k: before_snapshot[k] for k in expected_fields if k in before_snapshot}
        unchanged = len(before_only) == len(expected_fields) and verify_independent_wp_readback(
            before_only, curr, kind=kind, plugin_id=plugin_id
        ).verified
        if unchanged and definitive:
            return (
                "confirmed_not_applied",
                ReadbackVerificationResult(
                    status="write_failed",
                    verified=False,
                    error_class="WpUpdateFailed",
                    detail=f"Skrivningen ({kind}) avvisades ({exc_name}); ursprungligt värde bekräftat.",
                ),
                curr,
            )
        detail = (
            f"Skrivresultat ({kind}) okänt efter {exc_name}: ursprungligt värde kvar efter {reads} "
            "återläsning(ar), men skrivningen kan fortfarande slutföras — nästa skrivning stäms av först."
            if unchanged
            else f"Skrivresultat ({kind}) okänt efter {exc_name} — aktuellt tillstånd avviker och kräver granskning."
        )
        return (
            "write_outcome_unknown",
            ReadbackVerificationResult(
                status=VERIFICATION_WRITE_UNKNOWN,
                verified=False,
                mismatches=after_res.mismatches,
                error_class="WriteOutcomeUnknown",
                detail=detail,
            ),
            curr,
        )

    if definitive:
        return (
            "confirmed_not_applied",
            ReadbackVerificationResult(
                status="write_failed",
                verified=False,
                error_class="WpUpdateFailed",
                detail=f"WordPress-skrivningen ({kind}) avvisades ({exc_name}).",
            ),
            None,
        )
    return (
        "write_outcome_unknown",
        ReadbackVerificationResult(
            status=VERIFICATION_WRITE_UNKNOWN,
            verified=False,
            mismatches=tuple(sorted(str(k) for k in expected_fields)),
            error_class="WriteOutcomeUnknown",
            detail=(
                f"Skrivresultat ({kind}) okänt efter {exc_name} och återläsning misslyckades — "
                "automatisk omkörning spärrad."
            ),
        ),
        None,
    )


def guard_unresolved_target_writes(
    ledger: Any,
    *,
    site_id: str,
    target_ref: str,
    fetch_current: Callable[[], Any] | None = None,
    kind: str = "product",
    plugin_id: str | None = None,
) -> None:
    """Prevent blind retry of an already-uncertain write (``write_outcome_unknown`` / ``prepared``)."""
    rows = ledger.find_unresolved_writes(site_id, target_ref=target_ref)
    if not rows:
        return
    curr: Any = None
    fetched = False
    if fetch_current is not None:
        try:
            curr = fetch_current()
            fetched = True
        except Exception:
            curr = None
    for row in rows:
        cid = str(row.get("change_id") or "")
        meta = dict(row.get("metadata") or {})
        row_status = str(row.get("status") or "").strip().lower()
        if (
            row_status in {"rollback_outcome_unknown", "rollback_unverified", "rollback_verification_failed"}
            or bool(meta.get("reconciliation_pending"))
        ):
            raise DirectWritePolicyError(
                f"Tidigare återställning ({cid}) mot {target_ref} har okänt eller overifierat utfall "
                "(UnresolvedRollbackOutcome) — stäm av eller slutför återställningen innan ny skrivning körs."
            )
        try:
            snap = ledger.snapshots.read_snapshot(site_id, cid)
        except Exception:
            snap = None
        before = dict((snap or {}).get("before") or {}) if isinstance(snap, dict) else {}
        field_keys = [
            str(k)
            for k in (meta.get("fields") or [k for k in before if k not in {"id", "exists", "before_sha256"}])
            if str(k)
        ]
        before_subset = {k: before[k] for k in field_keys if k in before}
        unchanged = False
        already_applied = False
        observed_after: dict[str, Any] = {}
        if fetched and curr is not None and before_subset:
            if kind == "product" and isinstance(curr, dict):
                unchanged = not verify_product_fields(before_subset, curr)
                if not unchanged:
                    intended = meta.get("intended_after")
                    if isinstance(intended, dict) and intended and not verify_product_fields(intended, curr):
                        already_applied = True
                        observed_after = {"id": before.get("id"), **{k: curr.get(k) for k in intended if k in curr}}
            elif kind in {"page", "post", "settings", "plugin_status"}:
                unchanged = verify_independent_wp_readback(
                    before_subset, curr, kind=kind, plugin_id=plugin_id
                ).verified
                if not unchanged:
                    intended = meta.get("intended_after")
                    if isinstance(intended, dict) and intended:
                        if verify_independent_wp_readback(
                            intended, curr, kind=kind, plugin_id=plugin_id
                        ).verified:
                            already_applied = True
                            observed_after = dict(intended)
        if unchanged:
            ledger.finalize_change(
                site_id,
                cid,
                status="write_failed",
                verification_status="write_failed",
                metadata_updates={"write_accepted": False, "reconciled_unchanged": True},
            )
            continue
        if already_applied:
            ledger.finalize_change(
                site_id,
                cid,
                status="applied",
                after_data=observed_after or dict(meta.get("intended_after") or {}),
                verification_status=VERIFICATION_VERIFIED,
                metadata_updates={"write_accepted": True, "reconciled_applied": True},
            )
            raise DirectWritePolicyError(
                f"Tidigare osäker skrivning ({cid}) mot {target_ref} visade sig redan vara genomförd "
                "(UnresolvedWriteOutcome) — kontrollera läget innan ny ändring skickas."
            )
        raise DirectWritePolicyError(
            f"Tidigare skrivning ({cid}) mot {target_ref} har okänt utfall (UnresolvedWriteOutcome) — "
            "stäm av eller återställ innan ny skrivning körs."
        )


__all__ = [
    "COMMERCIAL_PRODUCT_FIELDS",
    "accepts_kwarg",
    "poll_readback",
    "reconcile_read_attempts",
    "reconcile_read_delay_seconds",
    "DirectWritePolicyError",
    "ReadbackVerificationResult",
    "STOCK_ONLY_PRODUCT_FIELDS",
    "SnapshotRequiredError",
    "VERIFICATION_FAILED",
    "VERIFICATION_PENDING",
    "VERIFICATION_ROLLBACK_REQUIRED",
    "VERIFICATION_VERIFIED",
    "VERIFICATION_WRITE_ACCEPTED",
    "VERIFICATION_WRITE_UNKNOWN",
    "VerifiedSiteContext",
    "VerifiedWriteTarget",
    "authorize_direct_write",
    "bind_woo_client_for_target",
    "bind_wp_client_for_target",
    "build_verified_site_context",
    "check_direct_write_policy",
    "extract_wp_item_snapshot_fields",
    "guard_unresolved_target_writes",
    "html_content_matches",
    "is_definitive_write_rejection",
    "product_field_matches",
    "reconcile_product_write_exception",
    "reconcile_wp_write_exception",
    "resolve_verified_write_target",
    "should_auto_bind_entity_drift_client",
    "validate_required_snapshot",
    "validate_wp_item_snapshot",
    "verify_client_url_binding",
    "verify_independent_product_readback",
    "verify_independent_wp_readback",
    "verify_product_fields",
    "verify_staging_write_allowed",
]
