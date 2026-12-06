"""Oscar-only connection probes for secrets / integrations (never return secret values)."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.request import Request, urlopen

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProbeResult:
    id: str
    label: str
    status: str  # ok | missing | error | skipped | warn
    message: str
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_mock() -> bool:
    from ecom_ops.runtime_env import env_flag

    return env_flag("AZOM_USE_MOCK", default=False)


def _scrub_error(exc: Exception | str) -> str:
    """Scrub URLs, bot tokens, bearer/basic auth, app passwords, and secret env values."""
    text = str(exc or "")
    text = re.sub(r"(https?://)([^/\s:@]+):([^/\s@]+)@", r"\1***@", text)
    text = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot***", text)
    text = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}", r"\1 ***", text)
    text = re.sub(
        r"\b(?:BSA[A-Za-z0-9_-]{12,}|tvly-[A-Za-z0-9_-]{8,}|pplx-[A-Za-z0-9_-]{8,})\b",
        "***",
        text,
    )
    text = re.sub(r"\b[A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){5}\b", "***", text)
    text = re.sub(r"https?://[^\s\"'>]+", "[url]", text)
    try:
        from ecom_ops.security import SECRET_ENV_KEYS, redact_secrets

        text = str(redact_secrets(text))
    except Exception:
        SECRET_ENV_KEYS = ()
    explicit_keys = {
        "TELEGRAM_BOT_TOKEN",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "MESSENGER_PAGE_ACCESS_TOKEN",
        "MESSENGER_APP_SECRET",
        "WOO_CONSUMER_KEY",
        "WOO_CONSUMER_SECRET",
        "WOO_WEBHOOK_SECRET",
        "WP_APP_PASSWORD",
        "WORDPRESS_APP_PASSWORD",
        "MAIL_PASSWORD",
        "SMTP_PASSWORD",
        "SSH_PASSWORD",
        "GOOGLE_ADS_DEVELOPER_TOKEN",
        "GSC_OAUTH_CLIENT_SECRET",
        "GSC_OAUTH_ACCESS_TOKEN",
        "GSC_OAUTH_REFRESH_TOKEN",
        "PARALLEL_API_KEY",
        "EXA_API_KEY",
        "BRAVE_SEARCH_API_KEY",
        "TAVILY_API_KEY",
        "SEARXNG_API_KEY",
        *{str(k) for k in SECRET_ENV_KEYS},
    }
    try:
        from ecom_ops.security import collect_env_secret_values

        for sec in collect_env_secret_values():
            if sec in text:
                text = text.replace(sec, "***")
    except Exception as exc:
        _log.debug("secret_probes collect_env_secret_values skipped (%s)", type(exc).__name__)
    for env_key, env_val in os.environ.items():
        if env_key in explicit_keys or env_key.startswith(
            ("WP_SECRET_", "WP_BRIDGE_SECRET_", "WOO_SECRET_", "WOO_CONSUMER_", "WP_APP_PASSWORD_")
        ):
            val = str(env_val or "").strip()
            if val and len(val) >= 4 and val in text:
                text = text.replace(val, "***")
    text = re.sub(
        r"\b((?:WOO_WEBHOOK_SECRET|WOO_CONSUMER_KEY(?:_[A-Z0-9_]+)?|WOO_CONSUMER_SECRET(?:_[A-Z0-9_]+)?|WOO_SECRET_[A-Z0-9_]+|WP_APP_PASSWORD(?:_[A-Z0-9_]+)?|WORDPRESS_APP_PASSWORD|WP_SECRET_[A-Z0-9_]+|WP_BRIDGE_SECRET_[A-Z0-9_]+))\s*=\s*[^\s,;\"']+",
        r"\1=***",
        text,
    )
    return text[:200]


def _result(pid: str, label: str, status: str, message: str) -> ProbeResult:
    return ProbeResult(
        id=pid,
        label=label,
        status=status,
        message=_scrub_error(message),
        checked_at=_now(),
    )


def _env(*keys: str) -> bool:
    return all(bool(os.environ.get(k, "").strip()) for k in keys)


def probe_woocommerce() -> ProbeResult:
    label = "WooCommerce"
    needed = ("WOO_BASE_URL", "WOO_CONSUMER_KEY", "WOO_CONSUMER_SECRET")
    if not _env(*needed):
        missing = [k for k in needed if not os.environ.get(k, "").strip()]
        return _result("woocommerce", label, "missing", f"Saknas: {', '.join(missing)}")
    try:
        from ecom_ops.integrations.woocommerce import client_from_env

        use_mock = _is_mock()
        client = client_from_env(use_mock=use_mock)
        # List one order — validates credentials without requiring a fixed order id
        orders = client.list_orders(per_page=1)
        if orders:
            order = orders[0]
            return _result(
                "woocommerce",
                label,
                "ok",
                f"API ok · sample order {order.id} (status={order.status})",
            )
        return _result("woocommerce", label, "ok", "API ok · orders endpoint reachable")
    except Exception as exc:
        return _result("woocommerce", label, "error", _scrub_error(exc))


def probe_mail() -> ProbeResult:
    label = "Mail"
    if not (
        os.environ.get("MAIL_USERNAME", "").strip()
        or os.environ.get("MAIL_FROM", "").strip()
    ):
        return _result("mail", label, "missing", "MAIL_USERNAME/MAIL_FROM saknas")
    try:
        from ecom_ops.integrations.mail import client_from_env

        use_mock = _is_mock()
        # Explicit bool: prod (False) must use real IMAP/Graph transport — never
        # re-interpret None as "maybe mock". Mock mode stays network-free.
        client = client_from_env(use_mock=use_mock)
        msgs = client.fetch(folder="INBOX", unread_only=True, limit=1)
        mode = "mock" if use_mock else "live"
        from ecom_ops.cases.mailbox_probe import probe_mailbox_matrix

        matrix = probe_mailbox_matrix()
        disabled = sum(1 for r in matrix["mailboxes"] if not r["enabled"])
        return _result(
            "mail",
            label,
            "ok",
            f"Client ok ({mode}) · fetch returned {len(msgs)} message(s) · "
            f"{disabled} mailbox(es) disabled (not auto-enabled)",
        )
    except Exception as exc:
        return _result("mail", label, "error", _scrub_error(exc))


def probe_telegram() -> ProbeResult:
    label = "Telegram"
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return _result("telegram", label, "missing", "TELEGRAM_BOT_TOKEN saknas")
    mock = _is_mock()
    if not mock:
        from ecom_ops.bot.actors import (
            effective_telegram_actor_map,
            effective_telegram_allowlist,
        )

        allow = effective_telegram_allowlist()
        actor_map = effective_telegram_actor_map()
        if not allow or not actor_map:
            missing = []
            if not allow:
                missing.append("TELEGRAM_ALLOWED_CHAT_IDS")
            if not actor_map:
                missing.append("TELEGRAM_ACTOR_MAP")
            return _result(
                "telegram",
                label,
                "error",
                "Prod fail-closed: sätt " + " + ".join(missing) + " (eller /oscar/telegram)",
            )
    if mock:
        return _result("telegram", label, "ok", "Token present (mock — skip getMe)")
    try:
        import ssl

        url = f"https://api.telegram.org/bot{token}/getMe"
        req = Request(url, method="GET")
        ctx = ssl.create_default_context()
        with urlopen(req, timeout=8, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        if '"ok":true' in raw.replace(" ", "") or '"ok": true' in raw:
            return _result("telegram", label, "ok", "getMe OK")
        return _result("telegram", label, "error", "getMe failed")
    except Exception as exc:
        return _result("telegram", label, "error", _scrub_error(exc))


def probe_messenger() -> ProbeResult:
    label = "Messenger"
    token = os.environ.get("MESSENGER_PAGE_ACCESS_TOKEN", "").strip()
    secret = os.environ.get("MESSENGER_APP_SECRET", "").strip()
    verify = os.environ.get("MESSENGER_VERIFY_TOKEN", "").strip()
    if not token and not secret:
        return _result(
            "messenger",
            label,
            "missing",
            "MESSENGER_PAGE_ACCESS_TOKEN / APP_SECRET saknas",
        )
    if not verify:
        return _result(
            "messenger",
            label,
            "missing",
            "MESSENGER_VERIFY_TOKEN saknas (webhook verify)",
        )
    mock = _is_mock()
    if not mock:
        allow = (os.environ.get("MESSENGER_ALLOWED_PSIDS") or "").strip()
        actor_map = (os.environ.get("MESSENGER_ACTOR_MAP") or "").strip()
        if not allow or not actor_map:
            missing = []
            if not allow:
                missing.append("MESSENGER_ALLOWED_PSIDS")
            if not actor_map:
                missing.append("MESSENGER_ACTOR_MAP")
            return _result(
                "messenger",
                label,
                "error",
                "Prod fail-closed: sätt " + " + ".join(missing),
            )
    if mock:
        return _result(
            "messenger",
            label,
            "ok",
            "Tokens present (mock — skip Graph)",
        )
    if not token:
        return _result(
            "messenger",
            label,
            "warn",
            "Verify+secret present men PAGE_ACCESS_TOKEN saknas — "
            "inga utgående svar; muterande actions blockerade",
        )
    try:
        import ssl

        url = "https://graph.facebook.com/v21.0/me"
        req = Request(url, method="GET", headers={"Authorization": f"Bearer {token}"})
        ctx = ssl.create_default_context()
        with urlopen(req, timeout=8, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        if '"id"' in raw:
            return _result("messenger", label, "ok", "Graph /me OK")
        return _result("messenger", label, "error", "Graph /me unexpected")
    except Exception as exc:
        return _result("messenger", label, "error", _scrub_error(exc))


def probe_openrouter() -> ProbeResult:
    label = "OpenRouter"
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        return _result("openrouter", label, "missing", "OPENROUTER_API_KEY saknas")
    if _is_mock():
        return _result("openrouter", label, "ok", "Key present (mock — skip HTTP)")
    try:
        req = Request(
            "https://openrouter.ai/api/v1/models",
            headers={"Authorization": f"Bearer {key}"},
            method="GET",
        )
        with urlopen(req, timeout=10) as resp:
            code = resp.status
        if 200 <= code < 300:
            return _result("openrouter", label, "ok", f"models endpoint HTTP {code}")
        return _result("openrouter", label, "error", f"HTTP {code}")
    except Exception as exc:
        return _result("openrouter", label, "error", _scrub_error(exc))


def probe_ssh() -> ProbeResult:
    label = "SSH"
    if not os.environ.get("SSH_HOST", "").strip() and not _is_mock():
        return _result("ssh", label, "missing", "SSH_HOST saknas")
    try:
        from ecom_ops.actions.ssh_ops import SSHOpsService

        results = SSHOpsService().health(actor="jonatan")
        ok_n = sum(1 for r in results if r.ok)
        total = len(results)
        if total == 0:
            return _result("ssh", label, "skipped", "Inga health-kommandon")
        if ok_n == total:
            return _result("ssh", label, "ok", f"{ok_n}/{total} commands ok")
        return _result("ssh", label, "error", f"{ok_n}/{total} commands ok")
    except Exception as exc:
        return _result("ssh", label, "error", _scrub_error(exc))


def probe_gmail_oauth() -> ProbeResult:
    label = "Gmail OAuth"
    try:
        import time

        from ecom_ops.oauth.gmail import GmailOAuthStore, gmail_oauth_configured

        configured = gmail_oauth_configured()
        store = GmailOAuthStore()
        bundle = store.load_tokens()
        has = bool(bundle and (bundle.refresh_token or bundle.access_token))
        if has and bundle:
            mock = _is_mock()
            if (
                not mock
                and bundle.expires_at is not None
                and time.time() >= float(bundle.expires_at) - 60
            ):
                if bundle.refresh_token:
                    return _result(
                        "gmail_oauth",
                        label,
                        "warn",
                        "Access token expired/expiring — refresh on next mail use",
                    )
                return _result(
                    "gmail_oauth",
                    label,
                    "error",
                    "Access token expired and no refresh_token",
                )
            return _result("gmail_oauth", label, "ok", "Tokens stored")
        if configured:
            return _result(
                "gmail_oauth",
                label,
                "missing",
                "Client configured but no tokens — run /oauth/gmail/start",
            )
        return _result(
            "gmail_oauth",
            label,
            "missing",
            "MAIL_OAUTH_CLIENT_ID/SECRET saknas",
        )
    except Exception as exc:
        return _result("gmail_oauth", label, "error", _scrub_error(exc))


def probe_wordpress() -> ProbeResult:
    """WordPress REST connection probe (V2.1).

    Checks WP_USERNAME/WORDPRESS_USERNAME + WP_APP_PASSWORD/WORDPRESS_APP_PASSWORD
    and attempts a lightweight /wp-json/wp/v2/ discovery call.
    """
    label = "WordPress"
    use_mock = _is_mock()
    wp_user = (
        os.environ.get("WP_USERNAME", "").strip()
        or os.environ.get("WORDPRESS_USERNAME", "").strip()
    )
    wp_pass = (
        os.environ.get("WP_APP_PASSWORD", "").strip()
        or os.environ.get("WORDPRESS_APP_PASSWORD", "").strip()
    )
    if not use_mock and (not wp_user or not wp_pass):
        missing = []
        if not wp_user:
            missing.append("WP_USERNAME")
        if not wp_pass:
            missing.append("WP_APP_PASSWORD")
        return _result("wordpress", label, "missing", f"Saknas: {', '.join(missing)}")
    try:
        from ecom_ops.integrations.wordpress import wp_client_from_env

        client = wp_client_from_env(use_mock=use_mock)
        if not use_mock:
            # Verify authenticated access rather than public published posts.
            try:
                settings = client.get_settings()
                title = str((settings or {}).get("title") or "").strip()
                return _result(
                    "wordpress",
                    label,
                    "ok",
                    f"API auth ok · site={title or 'WordPress'} (admin)",
                )
            except Exception as auth_exc:
                # Non-admin WP users may get 403 on /settings; check draft posts.
                if "401" in str(auth_exc):
                    raise
                drafts = client.list_posts(per_page=1, status="draft")
                return _result(
                    "wordpress",
                    label,
                    "ok",
                    f"API auth ok (begränsad roll) · {len(drafts)} draft(s) visible",
                )
        posts = client.list_posts(per_page=1)
        if posts:
            post = posts[0]
            return _result(
                "wordpress",
                label,
                "ok",
                f"API ok · sample post {post.id} (status={post.status})",
            )
        return _result("wordpress", label, "ok", "API ok · posts endpoint reachable")
    except Exception as exc:
        return _result("wordpress", label, "error", _scrub_error(exc))


def probe_ga4() -> ProbeResult:
    label = "GA4"
    mock = _is_mock()
    try:
        from ecom_ops.integrations.ga4 import client_from_env
        from ecom_ops.marketing.config import load_marketing_config

        cfg = load_marketing_config()
        if not mock and not cfg.ga4_property_ids:
            return _result(
                "ga4",
                label,
                "missing",
                "AZOM_GA4_PROPERTY_IDS tom — fail-closed",
            )
        client = client_from_env(use_mock=mock)
        dig = client.digest(days=1)
        mode = "mock" if mock else "live"
        return _result(
            "ga4",
            label,
            "ok",
            f"Report ok ({mode}) · purchases={dig.get('ecommerce_purchases')}",
        )
    except Exception as exc:
        return _result("ga4", label, "error", _scrub_error(exc))


def probe_google_ads() -> ProbeResult:
    label = "Google Ads"
    mock = _is_mock()
    try:
        from ecom_ops.integrations.google_ads import client_from_env
        from ecom_ops.marketing.config import load_marketing_config

        cfg = load_marketing_config()
        if not mock and not cfg.google_ads_customer_ids:
            return _result(
                "google_ads",
                label,
                "missing",
                "AZOM_GADS_CUSTOMER_IDS tom — fail-closed",
            )
        if not mock and not os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN", "").strip():
            return _result(
                "google_ads",
                label,
                "missing",
                "GOOGLE_ADS_DEVELOPER_TOKEN saknas",
            )
        client = client_from_env(use_mock=mock)
        dig = client.digest(days=1)
        mode = "mock" if mock else "live"
        return _result(
            "google_ads",
            label,
            "ok",
            f"Digest ok ({mode}) · cost={dig.get('cost')}",
        )
    except Exception as exc:
        return _result("google_ads", label, "error", _scrub_error(exc))


def probe_gsc() -> ProbeResult:
    """Isolated Google Search Console probe (mock-first, fail-closed)."""
    label = "Google Search Console"
    mock = _is_mock()
    try:
        from ecom_ops.integrations.gsc import (
            _has_gsc_credentials,
            _isolated_gsc_credentials,
            gsc_client_from_env,
            gsc_kill_active,
            gsc_status,
        )
        from ecom_ops.oauth.gsc import gsc_oauth_configured
        from ecom_ops.runtime_env import env_flag

        if gsc_kill_active():
            return _result("gsc", label, "skipped", "GSC avstängd via AZOM_GSC_KILL=1")
        st = gsc_status()
        prop_url = str(st.get("property_url") or "https://azom.no/")
        if mock:
            client = gsc_client_from_env(use_mock=True, site_url=prop_url)
            res = client.query_search_analytics(
                site_url=prop_url,
                market="no",
                days=7,
                row_limit=5,
            )
            rows = list(res.get("rows") or [])
            return _result("gsc", label, "ok", f"Mock ok · {len(rows)} rad(er)")
        if not env_flag("AZOM_GSC_ENABLED"):
            return _result(
                "gsc",
                label,
                "skipped",
                "Live GSC kräver AZOM_GSC_ENABLED=1 i processmiljön",
            )
        creds = _isolated_gsc_credentials()
        if not _has_gsc_credentials(creds):
            if gsc_oauth_configured():
                return _result(
                    "gsc",
                    label,
                    "missing",
                    "GSC OAuth-klient konfigurerad men ej ansluten — gå till /oscar/google",
                )
            return _result(
                "gsc",
                label,
                "missing",
                "GSC_OAUTH_CLIENT_ID/SECRET saknas",
            )
        client = gsc_client_from_env(use_mock=False, site_url=prop_url)
        res = client.query_search_analytics(
            site_url=prop_url,
            market="no",
            days=7,
            row_limit=1,
        )
        rows = list(res.get("rows") or [])
        return _result(
            "gsc",
            label,
            "ok",
            f"Live GSC ok · property={prop_url} · {len(rows)} rad(er)",
        )
    except Exception as exc:
        return _result("gsc", label, "error", _scrub_error(exc))


def probe_merchant() -> ProbeResult:
    label = "Merchant"
    mock = _is_mock()
    try:
        from ecom_ops.integrations.merchant import client_from_env

        client = client_from_env(use_mock=mock)
        products = client.list_products()
        mode = "mock" if mock else "live"
        return _result(
            "merchant",
            label,
            "ok",
            f"List ok ({mode}) · {len(products)} product(s)",
        )
    except Exception as exc:
        return _result("merchant", label, "error", _scrub_error(exc))


_WEB_SEARCH_ROUTE_ENV_KEYS: tuple[tuple[str, str], ...] = (
    ("parallel", "PARALLEL_API_KEY"),
    ("exa", "EXA_API_KEY"),
    ("brave", "BRAVE_SEARCH_API_KEY"),
    ("tavily", "TAVILY_API_KEY"),
    ("searxng", "SEARXNG_BASE_URL"),
)


def probe_web_search() -> ProbeResult:
    """Probe configured web-search routes without leaking secrets or raw bodies."""
    label = "Web Search"
    if _is_mock():
        return _result("web_search", label, "ok", "mock mode (offline fixtures)")
    try:
        from ecom_ops.research.config import kill_switch_active, web_search_enabled

        if kill_switch_active("search"):
            return _result("web_search", label, "skipped", "disabled (kill switch active)")
        if not web_search_enabled():
            return _result(
                "web_search",
                label,
                "skipped",
                "disabled (AZOM_WEB_SEARCH_ENABLED not enabled)",
            )

        configured = [
            route_id
            for route_id, env_key in _WEB_SEARCH_ROUTE_ENV_KEYS
            if os.environ.get(env_key, "").strip()
        ]
        if not configured:
            return _result(
                "web_search",
                label,
                "missing",
                "not_configured (inga search API-nycklar eller SEARXNG_BASE_URL satta)",
            )

        from ecom_ops.integrations.search.router import get_search_router

        router = get_search_router()
        ok_count = 0
        failed_count = 0
        parts: list[str] = []
        for route_id in configured:
            try:
                res = router.test_route(route_id)
            except Exception as exc:
                failed_count += 1
                parts.append(f"{route_id}:{type(exc).__name__}")
                continue
            route_ok = bool(res.get("ok")) if isinstance(res, dict) else bool(getattr(res, "ok", False))
            if route_ok:
                ok_count += 1
                parts.append(f"{route_id}:ok")
            else:
                failed_count += 1
                err_code = (
                    res.get("error_code") or res.get("error_class") or res.get("status")
                    if isinstance(res, dict)
                    else getattr(res, "error_code", None)
                    or getattr(res, "error_class", None)
                    or getattr(res, "status", None)
                )
                safe_reason = _scrub_error(str(err_code or "error")) or "error"
                parts.append(f"{route_id}:{safe_reason}")

        summary = f"{ok_count}/{len(configured)} routes ok ({', '.join(parts)})"
        if failed_count == 0:
            return _result("web_search", label, "ok", summary)
        if ok_count > 0:
            return _result("web_search", label, "warn", _scrub_error(summary))
        return _result("web_search", label, "error", summary)
    except Exception as exc:
        return _result("web_search", label, "error", _scrub_error(exc))


PROBES: dict[str, Callable[[], ProbeResult]] = {
    "woocommerce": probe_woocommerce,
    "wordpress": probe_wordpress,
    "mail": probe_mail,
    "telegram": probe_telegram,
    "messenger": probe_messenger,
    "openrouter": probe_openrouter,
    "ssh": probe_ssh,
    "gmail_oauth": probe_gmail_oauth,
    "ga4": probe_ga4,
    "google_ads": probe_google_ads,
    "gsc": probe_gsc,
    "merchant": probe_merchant,
    "web_search": probe_web_search,
}


def run_probe(probe_id: str) -> ProbeResult:
    fn = PROBES.get(probe_id)
    if not fn:
        return _result(probe_id, probe_id, "error", f"Okänd probe: {probe_id}")
    return fn()


def run_all_probes() -> list[ProbeResult]:
    results = [fn() for fn in PROBES.values()]
    # P7.5: persist probe history alongside probe_last.json
    _persist_probe_history(results)
    return results


def _persist_probe_history(results: list[ProbeResult]) -> None:
    """Append probe results to probe_history.jsonl (P7.5)."""
    import json
    from pathlib import Path

    base = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    base.mkdir(parents=True, exist_ok=True)
    hist_path = base / "probe_history.jsonl"
    ts = _now()
    with hist_path.open("a", encoding="utf-8") as fh:
        for r in results:
            entry = {"checked_at": ts, **r.to_dict()}
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    # Cap history at 1000 lines (atomic rotate)
    if hist_path.is_file() and hist_path.stat().st_size > 200_000:
        import tempfile

        lines = hist_path.read_text(encoding="utf-8").strip().split("\n")
        rotated_text = "\n".join(lines[-1000:]) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".probe_history.", suffix=".tmp", dir=str(base)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(rotated_text)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, hist_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


def read_probe_history(*, limit: int = 100) -> list[dict[str, Any]]:
    """Read recent probe history entries (P7.5). Newest first."""
    import json
    from pathlib import Path

    base = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    hist_path = base / "probe_history.jsonl"
    if not hist_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with hist_path.open(encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                out.append(json.loads(s))
            except json.JSONDecodeError:
                continue
    out.reverse()
    return out[:limit]


def probe_summary(results: list[ProbeResult] | None = None) -> dict[str, Any]:
    rows = results if results is not None else run_all_probes()
    counts = {"ok": 0, "missing": 0, "error": 0, "skipped": 0, "warn": 0}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    return {
        "ok": (
            counts.get("error", 0) == 0
            and counts.get("missing", 0) == 0
            and counts.get("warn", 0) == 0
        ),
        "counts": counts,
        "results": [r.to_dict() for r in rows],
    }
