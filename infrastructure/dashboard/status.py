"""Dashboard status helpers: onboarding checklist + health probes."""

from __future__ import annotations

import os
from typing import Any

from ecom_ops.config import load_app_config
from ecom_ops.oauth.gmail import GmailOAuthStore, gmail_oauth_configured
from ecom_ops.security import get_env


def _secret_present(name: str) -> bool:
    val = os.environ.get(name, "").strip()
    return bool(val)


def secrets_checklist() -> list[dict[str, Any]]:
    """Return env secret names with present/missing (never values)."""
    groups = [
        ("WooCommerce", ["WOO_BASE_URL", "WOO_CONSUMER_KEY", "WOO_CONSUMER_SECRET"]),
        ("Mail", ["MAIL_USERNAME", "MAIL_PASSWORD", "MAIL_FROM"]),
        ("Mail OAuth", ["MAIL_OAUTH_CLIENT_ID", "MAIL_OAUTH_CLIENT_SECRET"]),
        ("SSH", ["SSH_HOST"]),
        ("LLM", ["OPENROUTER_API_KEY"]),
        ("Telegram", ["TELEGRAM_BOT_TOKEN"]),
        ("Dashboard", ["DASHBOARD_PASSWORD", "DASHBOARD_PASSWORD_HASH"]),
    ]
    out: list[dict[str, Any]] = []
    for group, keys in groups:
        for key in keys:
            out.append(
                {
                    "group": group,
                    "name": key,
                    "present": _secret_present(key),
                }
            )
    return out


def _safe_error(exc: Exception) -> str:
    """Return a short exception label without leaking paths, URLs, or credentials."""
    return f"{type(exc).__name__}: kontroll misslyckades"


def runtime_status() -> dict[str, Any]:
    from ecom_ops.runtime_env import env_flag

    mock = env_flag("AZOM_USE_MOCK", default=False)
    store = GmailOAuthStore()
    try:
        cfg = load_app_config()
        customer = cfg.customer.customer
        domains = list(cfg.customer.domains)
        budget_cap = cfg.customer.budget_cap_llm
        openrouter_cap = cfg.limits.openrouter_cap
    except Exception as exc:
        return {
            "ok": False,
            "error": _safe_error(exc),
            "mock_mode": mock,
        }

    return {
        "ok": True,
        "mock_mode": mock,
        "customer": customer,
        "domains": domains,
        "budget_cap_llm": budget_cap,
        "openrouter_cap": openrouter_cap,
        "mail_provider": get_env("MAIL_PROVIDER", "generic_imap") or "generic_imap",
        "gmail_oauth_configured": gmail_oauth_configured(),
        "gmail_tokens_stored": store.has_tokens(),
        "telegram_configured": _secret_present("TELEGRAM_BOT_TOKEN"),
        "dashboard_password_set": _secret_present("DASHBOARD_PASSWORD")
        or _secret_present("DASHBOARD_PASSWORD_HASH"),
    }


def health_probe() -> dict[str, Any]:
    """Lightweight health checks for onboarding wizard."""
    from ecom_ops.runtime_env import env_flag

    checks: list[dict[str, Any]] = []
    runtime = runtime_status()

    checks.append(
        {
            "name": "config",
            "ok": runtime.get("ok", False),
            "detail": "sites.yaml + rbac inlästa" if runtime.get("ok") else runtime.get("error", "misslyckades"),
        }
    )

    if not runtime.get("mock_mode") and (
        not _secret_present("SSH_HOST")
        or not env_flag("AZOM_SSH_READ_ENABLED", default=False)
    ):
        checks.append(
            {
                "name": "ssh_health",
                "ok": False,
                "detail": "SSH read ej aktiverad / SSH_HOST saknas",
            }
        )
    else:
        try:
            from ecom_ops.actions.ssh_ops import SSHOpsService

            results = SSHOpsService().health(actor="jonatan")
            ssh_ok = all(r.ok for r in results)
            checks.append(
                {
                    "name": "ssh_health",
                    "ok": ssh_ok,
                    "detail": f"{sum(1 for r in results if r.ok)}/{len(results)} kommandon OK",
                }
            )
        except Exception as exc:
            checks.append({"name": "ssh_health", "ok": False, "detail": _safe_error(exc)})

    try:
        from ecom_ops.integrations.mail import client_from_env

        client_from_env(use_mock=True)
        checks.append({"name": "mail_mock", "ok": True, "detail": "Mock-klient OK"})
    except Exception as exc:
        checks.append({"name": "mail_mock", "ok": False, "detail": _safe_error(exc)})

    all_ok = all(c["ok"] for c in checks)
    return {"ok": all_ok, "checks": checks, "runtime": runtime}
