"""Compatibility shim: prefer ecom_ops package.

Legacy import path kept for Moss skill layout (skills/ecom-ops/).
"""

from __future__ import annotations

import os

from ecom_ops.integrations.mail import (
    InMemoryMailTransport,
    MailClient,
    MailConfig,
    MailMessage,
    MailProvider,
)
from ecom_ops.integrations.mail import (
    client_from_env as mail_client_from_env,
)
from ecom_ops.integrations.ssh import SSHClient, SSHResult
from ecom_ops.integrations.woocommerce import (
    InMemoryWooTransport,
    WooCommerceClient,
    WooOrder,
    client_from_env,
)

__all__ = [
    "EcomIntegrations",
    "InMemoryMailTransport",
    "InMemoryWooTransport",
    "MailClient",
    "MailConfig",
    "MailMessage",
    "MailProvider",
    "SSHClient",
    "SSHResult",
    "WooCommerceClient",
    "WooOrder",
    "client_from_env",
    "mail_client_from_env",
]


def _resolve_ssh_host(explicit_host: str | None = None) -> str:
    """Resolve SSH host from explicit arg, env (`SSH_HOST`/`AZOM_SSH_HOST`), or config."""
    if explicit_host and explicit_host.strip():
        return explicit_host.strip()
    for env_key in ("SSH_HOST", "AZOM_SSH_HOST"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    try:
        from ecom_ops.config import load_yaml

        cfg = load_yaml("integrations.yaml")
        cfg_host = str(cfg.get("ssh_host") or "").strip()
        if cfg_host:
            return cfg_host
    except Exception:
        pass
    return "localhost"


class EcomIntegrations:
    """Facade used by automation scripts."""

    def __init__(self, *, use_mock: bool = False, ssh_host: str | None = None) -> None:
        self.woo = client_from_env(use_mock=use_mock)
        self.ssh = SSHClient(host=_resolve_ssh_host(ssh_host))
        self.mail = mail_client_from_env(use_mock=use_mock)

    def order_status(self, order_id: str, status: str, site: str = "azom"):
        from ecom_ops.actions.order_status import OrderStatusService

        return OrderStatusService(woo=self.woo).update(
            order_id=order_id, status=status, site=site
        )

    def product_desc(self, **kwargs):
        from ecom_ops.actions.product_desc import ProductDescService

        return ProductDescService(woo=self.woo).generate(**kwargs)

    def support(self, message: str, **kwargs):
        from ecom_ops.actions.support import SupportService

        return SupportService().handle(message, **kwargs)

    def ssh_run(self, command: str, **kwargs):
        from ecom_ops.actions.ssh_ops import SSHOpsService

        return SSHOpsService(client=self.ssh).run(command, **kwargs)

    def mail_send(self, **kwargs):
        from ecom_ops.actions.mail import MailService

        return MailService(client=self.mail).send(**kwargs)

    def mail_fetch(self, **kwargs):
        from ecom_ops.actions.mail import MailService

        return MailService(client=self.mail).fetch(**kwargs)
