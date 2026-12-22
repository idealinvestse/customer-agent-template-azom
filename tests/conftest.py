"""Shared pytest fixtures for ecom-ops V2."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ecom_ops.escalation import EscalationService
from ecom_ops.integrations.mail import InMemoryMailTransport, MailClient, MailConfig, MailProvider
from ecom_ops.integrations.ssh import LocalMockSSHRunner, SSHClient
from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
from ecom_ops.model_router import reset_model_router
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.runtime_env import reset_bootstrap_for_tests
from ecom_ops.telemetry import Telemetry

_ISOLATED_ENV_PREFIXES = (
    "AZOM_",
    "DASHBOARD_",
    "OPENROUTER_",
    "OPENAI_",
    "XAI_",
    "TELEGRAM_",
    "MESSENGER_",
    "WOO_",
    "WP_",
    "WORDPRESS_",
    "MAIL_",
    "MAILCOW_",
    "SMTP_",
    "IMAP_",
    "GRAPH_",
    "GMAIL_",
    "GOOGLE_",
    "GA4_",
    "GSC_",
    "SSH_",
    "METRICS_",
    "TRUSTED_PROXY_",
    "PARALLEL_",
    "EXA_",
    "BRAVE_",
    "TAVILY_",
    "SEARXNG_",
)

_PRESERVED_ENV_KEYS = frozenset(
    {
        "AZOM_WP_RUNTIME_E2E",
    }
)


def _reset_research_state() -> None:
    """Best-effort reset of research caches, search router, and workers when installed."""
    import importlib

    targets = (
        ("ecom_ops.orchestration.worker", "shutdown_workers"),
        ("ecom_ops.bot.messenger_queue", "shutdown_messenger_workers"),
        ("ecom_ops.research.worker", "shutdown_research_workers"),
        ("ecom_ops.research", "reset_research_service"),
        ("ecom_ops.research.config", "clear_research_config_cache"),
        ("ecom_ops.research.config", "reset_research_config_cache"),
        ("ecom_ops.research.config", "reset_config_cache_for_tests"),
        ("ecom_ops.integrations.search", "reset_search_router"),
        ("ecom_ops.integrations.search.router", "reset_search_router"),
        ("ecom_ops.integrations.search.circuit_breaker", "reset_breaker_cache_for_tests"),
    )
    for mod_name, fn_name in targets:
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        fn = getattr(mod, fn_name, None)
        if callable(fn):
            fn()


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    # Clear any host or local overlay (.azom-data/*.env) secrets and feature flags
    # before setting clean per-test mock defaults.
    for name in tuple(
        k
        for k in list(os.environ)
        if k.startswith(_ISOLATED_ENV_PREFIXES) and k not in _PRESERVED_ENV_KEYS
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_NULL_SEND", "0")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(Path(__file__).resolve().parents[1] / "config"))
    reset_bootstrap_for_tests()
    _reset_research_state()
    reset_model_router()
    clear_rbac_cache()
    yield
    reset_bootstrap_for_tests()
    _reset_research_state()
    reset_model_router()
    clear_rbac_cache()


@pytest.fixture
def woo() -> WooCommerceClient:
    return WooCommerceClient(
        base_url="https://mock.local",
        transport=InMemoryWooTransport(),
    )


@pytest.fixture
def ssh_client() -> SSHClient:
    return SSHClient(host="test-host", runner=LocalMockSSHRunner())


@pytest.fixture
def mail_client() -> MailClient:
    return MailClient(
        config=MailConfig(
            provider=MailProvider.GENERIC_IMAP,
            username="mock@azom.se",
            from_addr="support@azom.se",
        ),
        transport=InMemoryMailTransport(),
    )


@pytest.fixture
def telemetry(tmp_path) -> Telemetry:
    return Telemetry(path=tmp_path / "telemetry.jsonl")


@pytest.fixture
def escalation(tmp_path) -> EscalationService:
    return EscalationService(store_path=tmp_path / "escalations.jsonl", notifiers=[])
