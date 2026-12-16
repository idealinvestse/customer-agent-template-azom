"""Load configurable functional mailboxes from config/mailboxes.yaml."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ecom_ops.config import _config_dir
from ecom_ops.profile import DEFAULT_CUSTOMER, load_profile


@dataclass(frozen=True)
class MailboxConfig:
    id: str
    label: str
    address: str
    site: str = DEFAULT_CUSTOMER
    market: str | None = None
    language: str = "sv"
    enabled: bool = True
    provider: str | None = None
    env_prefix: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "address": self.address,
            "site": self.site,
            "market": self.market,
            "language": self.language,
            "enabled": self.enabled,
            "provider": self.provider,
            "env_prefix": self.env_prefix,
        }


def load_mailboxes(path: Path | None = None) -> list[MailboxConfig]:
    cfg_path = path or (_config_dir() / "mailboxes.yaml")
    if not cfg_path.is_file():
        return []
    with cfg_path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    items = raw.get("mailboxes") or []
    out: list[MailboxConfig] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        out.append(
            MailboxConfig(
                id=mid,
                label=str(item.get("label") or mid),
                address=str(item.get("address") or ""),
                site=str(item.get("site") or load_profile().customer),
                market=str(item["market"]) if item.get("market") else None,
                language=str(item.get("language") or "sv"),
                enabled=bool(item.get("enabled", True)),
                provider=str(item["provider"]) if item.get("provider") else None,
                env_prefix=str(item["env_prefix"]) if item.get("env_prefix") else None,
            )
        )
    return out


def enabled_mailboxes(path: Path | None = None) -> list[MailboxConfig]:
    return [m for m in load_mailboxes(path) if m.enabled]


def get_mailbox(mailbox_id: str, path: Path | None = None) -> MailboxConfig | None:
    """Return configured mailbox matching ``mailbox_id`` (enabled or disabled)."""
    target = str(mailbox_id or "").strip()
    if not target:
        return None
    for mb in load_mailboxes(path):
        if mb.id == target:
            return mb
    return None


def _env_present(name: str) -> bool:
    return bool((os.environ.get(name) or "").strip())


def mailbox_credentials_configured(mb: MailboxConfig) -> bool:
    """Return True if non-empty mail env/OAuth credentials exist for ``mb``.

    Never reads, logs, or returns secret values.
    """
    provider = (mb.provider or os.environ.get("MAIL_PROVIDER") or "generic_imap").strip().lower()
    prefix = (mb.env_prefix or "").strip()

    def _has_prefixed(suffix: str, *fallbacks: str) -> bool:
        keys = ([f"{prefix}{suffix}"] if prefix else []) + list(fallbacks)
        return any(_env_present(k) for k in keys)

    if provider in {"generic_imap", "outlook"}:
        return _has_prefixed("IMAP_HOST", "MAIL_IMAP_HOST", "IMAP_HOST")
    if provider == "gmail":
        from ecom_ops.oauth.gmail import GmailOAuthStore

        if GmailOAuthStore().has_tokens():
            return True
        return _has_prefixed("PASSWORD", "MAIL_PASSWORD")
    if provider == "exchange_graph":
        return (
            _has_prefixed("GRAPH_CLIENT_ID", "GRAPH_CLIENT_ID")
            and _has_prefixed("GRAPH_TENANT_ID", "GRAPH_TENANT_ID")
        )
    if provider == "generic_pop3":
        return _has_prefixed("POP3_HOST", "MAIL_POP3_HOST", "POP3_HOST")
    return False
