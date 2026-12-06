"""Multi-site registry, market resolution, and bot context sync tests for azom-dk."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ecom_ops.bot import chat_agent
from ecom_ops.bot.seo_handlers import _resolve_site_and_market
from ecom_ops.bot.shop_intel_handlers import _resolve_site_id
from ecom_ops.bot.wp_handlers import _active_wp_site_id, handle_wp_context_command
from ecom_ops.integrations.woocommerce import woo_client_for_site
from ecom_ops.integrations.wp.component_reads import wp_client_for_site
from ecom_ops.wp_ops.change_ledger import resolve_ledger_site_id
from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.registry import (
    load_sites,
    resolve_site_id_from_text,
    site_by_id,
    site_for_market,
)

ROOT = Path(__file__).resolve().parents[2]
LIVE_REGISTRY = ROOT / "config" / "wp_sites.yaml"


class _FakeStore:
    def __init__(self, session: dict | None = None) -> None:
        self._row = {"session": dict(session or {})}

    def get(self, _chat_id):
        return self._row


class _FakeHandler:
    channel = "telegram"

    def __init__(self, session: dict | None = None) -> None:
        self.store = _FakeStore(session)

    def _resolve_actor(self, _chat_id) -> str:
        return "oscar"

    def _update_session_atomic(
        self,
        _chat_id,
        *,
        session_updates: dict | None = None,
        pop_session_keys: tuple[str, ...] = (),
    ) -> None:
        sess = dict(self.store._row.get("session") or {})
        for key in pop_session_keys:
            sess.pop(key, None)
        if session_updates:
            sess.update(session_updates)
        self.store._row["session"] = sess


def _site_dict(
    site_id: str,
    url: str,
    *,
    environment: str = "production",
    secret_ref: str = "WP_SECRET_MOCK_SHOP",
    market: str | None = None,
    aliases: list[str] | None = None,
) -> dict:
    row = {
        "id": site_id,
        "display_name": site_id,
        "canonical_url": url,
        "environment": environment,
        "business_owner": "Azom",
        "hosting_provider": "hetzner",
        "woocommerce": True,
        "critical_urls": [f"{url.rstrip('/')}/"],
        "maintenance_window": "not agreed",
        "secret_ref": secret_ref,
    }
    if market is not None:
        row["market"] = market
    if aliases is not None:
        row["aliases"] = aliases
    return row


def test_parse_site_and_resolved_market_handles_intelliserve_se_and_validation() -> None:
    dk_site = parse_site(
        _site_dict(
            "azom-dk",
            "https://azomdk.staging.intelliserve.se",
            secret_ref="WP_SECRET_AZOM_DK",
            market="dk",
            aliases=["azom.dk", "danmark", "danska"],
        )
    )
    assert dk_site.resolved_market() == "dk"
    assert dk_site.aliases == ("azom.dk", "danmark", "danska")
    pub = dk_site.public_dict(credential_present=True)
    assert pub["market"] == "dk"
    assert pub["aliases"] == ["azom.dk", "danmark", "danska"]

    # Inferred from site id even when market is omitted and host ends in .se
    stg_site = parse_site(
        _site_dict(
            "azom-dk-staging",
            "https://azomdk.staging.intelliserve.se",
            environment="staging",
            secret_ref="WP_SECRET_AZOM_DK_STAGING",
        )
    )
    assert stg_site.resolved_market() == "dk"

    mock_site = parse_site(_site_dict("mock-shop", "https://mock.local"))
    assert mock_site.resolved_market() == ""

    with pytest.raises(ValueError, match="market must be one of"):
        parse_site(_site_dict("azom-uk", "https://azom.uk", market="uk"))

    with pytest.raises(ValueError, match="invalid alias"):
        parse_site(_site_dict("azom-dk", "https://azom.dk", aliases=["bad\nalias"]))


def test_resolve_site_id_from_text_uses_aliases_and_rejects_ambiguity() -> None:
    sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    assert site_for_market(sites, "dk") == site_by_id(sites, "azom-dk")
    assert site_for_market(sites, "no") == site_by_id(sites, "azom-no")

    assert resolve_site_id_from_text("kolla plugins på azom-dk", path=LIVE_REGISTRY) == "azom-dk"
    assert (
        resolve_site_id_from_text(
            "kolla https://azomdk.staging.intelliserve.se/ status",
            path=LIVE_REGISTRY,
        )
        == "azom-dk"
    )
    assert resolve_site_id_from_text("kolla plugins på azom.dk", path=LIVE_REGISTRY) == "azom-dk"
    assert resolve_site_id_from_text("uppdatera danska sajten", path=LIVE_REGISTRY) == "azom-dk"
    assert resolve_site_id_from_text("kolla ordrar på azom.no", path=LIVE_REGISTRY) == "azom-no"
    assert resolve_site_id_from_text("hur ser norge ut?", path=LIVE_REGISTRY) == "azom-no"
    # Ambiguous mention of two sites returns empty string
    assert (
        resolve_site_id_from_text("jämför azom.no och azom.dk", path=LIVE_REGISTRY) == ""
    )


def test_woo_and_wp_clients_use_resolved_market_not_intelliserve_se_tld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WOO_CONSUMER_KEY_DK", "ck_dk_test")
    monkeypatch.setenv("WOO_CONSUMER_SECRET_DK", "cs_dk_test")
    monkeypatch.setenv("WP_USERNAME_DK", "wp_dk_user")
    monkeypatch.setenv("WP_APP_PASSWORD_DK", "wp_dk_pass")
    monkeypatch.delenv("WOO_SECRET_AZOM_DK", raising=False)
    monkeypatch.delenv("WP_SECRET_AZOM_DK", raising=False)

    dk_site = parse_site(
        _site_dict(
            "azom-dk",
            "https://azomdk.staging.intelliserve.se",
            secret_ref="WP_SECRET_AZOM_DK",
            market="dk",
            aliases=["azom.dk"],
        )
    )

    woo = woo_client_for_site(dk_site, use_mock=False)
    assert woo is not None
    assert woo.base_url == "https://azomdk.staging.intelliserve.se"
    assert woo.consumer_key == "ck_dk_test"
    assert woo.consumer_secret == "cs_dk_test"

    # Dedicated WOO_SECRET_AZOM_DK takes precedence over WOO_CONSUMER_KEY_DK
    monkeypatch.setenv("WOO_SECRET_AZOM_DK", "ck_site:cs_site")
    woo_site = woo_client_for_site(dk_site, use_mock=False)
    assert woo_site is not None
    assert woo_site.consumer_key == "ck_site"

    wp = wp_client_for_site(dk_site)
    assert wp is not None
    assert wp.base_url == "https://azomdk.staging.intelliserve.se"
    assert wp.domain == "dk"


def test_change_ledger_resolves_dk_to_azom_dk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    assert resolve_ledger_site_id(domain="dk") == "azom-dk"


def test_wp_use_alias_syncs_wp_ops_context_and_last_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    handler = _FakeHandler()

    fake_tools = SimpleNamespace(
        execute=lambda *_a, **_kw: SimpleNamespace(
            data={"ok": True},
            site_id="azom-dk",
            operation_ids=["op-1"],
        )
    )
    with patch("ecom_ops.bot.wp_handlers.WpAgentTools", return_value=fake_tools):
        reply = handle_wp_context_command(handler, 123, "/wp use azom.dk")

    assert "Aktiv WordPress-sajt: azom-dk" in reply.text
    assert "DK" in reply.text
    sess = handler.store.get(123)["session"]
    assert sess["wp_ops_context"]["site_id"] == "azom-dk"
    assert sess["last_market"] == "dk"
    assert _active_wp_site_id(handler, 123, "azom.dk") == "azom-dk"
    assert _active_wp_site_id(handler, 123) == "azom-dk"


def test_seo_shop_intel_and_chat_agent_respect_last_market_and_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))

    handler_market_only = _FakeHandler({"last_market": "dk"})
    site_id, market = _resolve_site_and_market(handler_market_only, 123, None)
    assert site_id == "azom-dk"
    assert market == "dk"

    # Explicit domain alias works in /seo and /shop-intel
    handler_empty = _FakeHandler({})
    assert _resolve_site_and_market(handler_empty, 123, "azom.dk") == ("azom-dk", "dk")
    assert _resolve_site_id(handler_empty, 123, "azom.dk") == "azom-dk"
    assert _resolve_site_id(handler_market_only, 123, None) == "azom-dk"

    # Default shop intel site honors market="dk" even on azomdk.staging.intelliserve.se
    assert chat_agent._resolve_default_shop_intel_site(market="dk") == "azom-dk"
    assert chat_agent._resolve_default_shop_intel_site(site_id="azom-dk") == "azom-dk"
