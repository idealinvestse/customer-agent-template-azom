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
from ecom_ops.integrations.wp.bridge_client import (
    BridgeEnvironmentMismatch,
    WpBridgeClient,
)
from ecom_ops.integrations.wp.component_reads import wp_client_for_site
from ecom_ops.wp_ops.change_ledger import resolve_ledger_site_id
from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.registry import (
    load_sites,
    paired_production_site,
    paired_staging_site,
    resolve_site_id_from_text,
    site_by_id,
    site_for_market,
)
from ecom_ops.wp_ops.review.preview_coordinator import _shared_baseline_cache_dir
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService
from ecom_ops.wp_ops.tools.catalog import infer_site_currency
from ecom_ops.wp_ops.tools.pages import handle_build_sample_data
from ecom_ops.wp_ops.tools.types import ToolContext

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
    assert (
        resolve_site_id_from_text(
            "kolla azom-dk-staging",
            path=LIVE_REGISTRY,
        )
        == "azom-dk-staging"
    )
    assert (
        resolve_site_id_from_text(
            "kolla staging.azom.dk",
            path=LIVE_REGISTRY,
        )
        == "azom-dk-staging"
    )
    assert (
        resolve_site_id_from_text(
            "jämför azom-dk och azom-dk-staging",
            path=LIVE_REGISTRY,
        )
        == ""
    )
    assert (
        resolve_site_id_from_text(
            "kolla https://azom.dk/ status",
            path=LIVE_REGISTRY,
        )
        == "azom-dk"
    )
    assert resolve_site_id_from_text("kolla plugins på azom.dk", path=LIVE_REGISTRY) == "azom-dk"
    assert resolve_site_id_from_text("hur går det i danmark?", path=LIVE_REGISTRY) == "azom-dk"
    assert resolve_site_id_from_text("kolla ordrar på azom.no", path=LIVE_REGISTRY) == "azom-no"
    assert resolve_site_id_from_text("hur ser norge ut?", path=LIVE_REGISTRY) == "azom-no"
    # Bare language adjectives must NOT trigger a session/site hijack
    assert (
        resolve_site_id_from_text(
            "Byt ut den norska texten på köpknappen", path=LIVE_REGISTRY
        )
        == ""
    )
    assert (
        resolve_site_id_from_text(
            "Översätt produkttiteln till danska", path=LIVE_REGISTRY
        )
        == ""
    )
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


def test_azom_dk_staging_mirror_pairing_and_alias_hygiene() -> None:
    sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    dk_prod = site_by_id(sites, "azom-dk")
    dk_stg = site_by_id(sites, "azom-dk-staging")
    no_prod = site_by_id(sites, "azom-no")
    assert dk_prod is not None and dk_stg is not None and no_prod is not None
    assert dk_prod.staging_site_id == "azom-dk-staging"
    assert dk_stg.production_site_id == "azom-dk"
    assert dk_stg.environment == "staging"
    assert dk_stg.resolved_market() == "dk"
    assert dk_stg.secret_ref == "WP_SECRET_AZOM_DK_STAGING"
    assert paired_staging_site(sites, "azom-dk") == dk_stg
    assert paired_production_site(sites, "azom-dk-staging") == dk_prod
    assert dk_prod.aliases == ("azom.dk", "danmark")
    assert no_prod.aliases == ("azom.no", "norge")


def test_infer_site_currency_uses_resolved_market_before_se_tld() -> None:
    sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    azom_dk = site_by_id(sites, "azom-dk")
    azom_dk_stg = site_by_id(sites, "azom-dk-staging")
    azom_no = site_by_id(sites, "azom-no")
    assert azom_dk is not None and azom_dk_stg is not None and azom_no is not None
    # azom-dk-staging has canonical_url https://azomdk.staging.intelliserve.se (.se TLD)
    assert infer_site_currency(azom_dk) == "DKK"
    assert infer_site_currency(azom_dk_stg) == "DKK"
    assert infer_site_currency(azom_dk_stg, "1 490 kr") == "DKK"
    assert infer_site_currency(azom_no) == "NOK"
    # Explicit currency in price_text still wins
    assert infer_site_currency(azom_dk, "99 EUR") == "EUR"


def test_wp_build_sample_data_localizes_danish_strings_for_azom_dk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    azom_dk = site_by_id(sites, "azom-dk")
    assert azom_dk is not None

    class _FakeTools:
        def _site_for_preview(self, _site_id: str, _actor: str):
            return azom_dk, None

        def _parse_numeric_price(self, raw):
            try:
                return float(str(raw).split()[0])
            except (TypeError, ValueError):
                return None

        def _list_products(self, _site_id: str, _args: dict, *, actor: str):
            return SimpleNamespace(
                data={
                    "ok": True,
                    "products": [
                        {
                            "id": 101,
                            "name": "Trådløs CarPlay Skærm",
                            "price": "1490",
                            "currency": "",
                            "image_url": "https://azomdk.staging.intelliserve.se/img.jpg",
                        }
                    ],
                    "live_calls": False,
                }
            )

        def _list_pages(self, _site_id: str, _args: dict, *, actor: str):
            return SimpleNamespace(data={"ok": True, "pages": [], "live_calls": False})

    out = handle_build_sample_data(
        _FakeTools(),
        ToolContext(site_id="azom-dk", actor="jonatan"),
        {"scenario": "thankyou", "product_count": 1},
    )
    assert out.data["ok"] is True
    assert out.data["currency"] == "DKK"
    cust = out.data["sample_customer"]
    order = out.data["sample_order"]
    assert cust["shipping_address"] == "Eksempelgade 1, 2100 København Ø"
    assert order["shipping"] == "0 DKK (Fri fragt)"
    assert order["shipping_method"] == "Standardlevering 1–3 hverdage (eksempel)"
    assert order["payment_method"] == "MobilePay / Kort"


def test_rollback_service_wp_client_matches_resolved_market_not_se_tld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WP_SECRET_AZOM_DK_STAGING", "dk_stg_user:dk_stg_pass")
    monkeypatch.setenv("WP_SECRET_AZOM_DK", "dk_prod_user:dk_prod_pass")
    monkeypatch.setenv("WP_USERNAME_DK", "dk_env_user")
    monkeypatch.setenv("WP_APP_PASSWORD_DK", "dk_env_pass")
    monkeypatch.setenv("WP_USERNAME_SE", "se_env_user")
    monkeypatch.setenv("WP_APP_PASSWORD_SE", "se_env_pass")

    sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    azom_dk = site_by_id(sites, "azom-dk")
    azom_dk_stg = site_by_id(sites, "azom-dk-staging")
    assert azom_dk is not None and azom_dk_stg is not None

    # 1. Per-site WP_SECRET_AZOM_DK_STAGING is chosen for domain="dk" despite .intelliserve.se host
    client_per_site = ChangeRollbackService._wp_client(azom_dk_stg, domain="dk", use_mock=False)
    assert client_per_site.base_url == "https://azomdk.staging.intelliserve.se"
    assert client_per_site.username == "dk_stg_user"

    # 2. Staging fails closed when WP_SECRET_AZOM_DK_STAGING is absent
    monkeypatch.delenv("WP_SECRET_AZOM_DK_STAGING", raising=False)
    with pytest.raises(ValueError, match="WP_SECRET_AZOM_DK_STAGING"):
        ChangeRollbackService._wp_client(azom_dk_stg, domain="dk", use_mock=False)

    # 3. Production azom-dk uses https://azomdk.staging.intelliserve.se (pre-launch backup domain)
    #    with isolated WP_SECRET_AZOM_DK or DK env fallback, and domain="se" never picks DK hosts
    assert azom_dk.canonical_url == "https://azomdk.staging.intelliserve.se"
    client_prod = ChangeRollbackService._wp_client(azom_dk, domain="dk", use_mock=False)
    assert client_prod.base_url == "https://azomdk.staging.intelliserve.se"
    assert client_prod.username == "dk_prod_user"

    monkeypatch.delenv("WP_SECRET_AZOM_DK", raising=False)
    client_prod_fallback = ChangeRollbackService._wp_client(azom_dk, domain="dk", use_mock=False)
    assert client_prod_fallback.base_url == "https://azomdk.staging.intelliserve.se"
    assert client_prod_fallback.username == "dk_env_user"
    assert client_prod_fallback.domain == "dk"

    from ecom_ops.wp_ops.direct_write_policy import DirectWritePolicyError

    with pytest.raises(DirectWritePolicyError, match="SiteDomainMismatch"):
        ChangeRollbackService._wp_client(azom_dk, domain="se", use_mock=False)


def test_bridge_client_surfaces_env_mismatch_and_blocks_staging_hitting_prod() -> None:
    class _FakeLiveTransport:
        is_mock = False

        def __init__(self, base_url: str, response: dict) -> None:
            self.base_url = base_url
            self._response = response

        def call(self, _method: str, _route: str, **_kwargs):
            return dict(self._response)

    # Prod site hitting remote staging pre-launch: health() succeeds with mismatch metadata
    prod_client = WpBridgeClient(
        site_id="azom-dk",
        transport=_FakeLiveTransport(
            "https://azomdk.staging.intelliserve.se",
            {
                "ok": True,
                "home_host": "azomdk.staging.intelliserve.se",
                "wp_environment_type": "staging",
                "bridge_env": "staging",
            },
        ),
        expected_host="azomdk.staging.intelliserve.se",
        expected_environment="production",
    )
    health_res = prod_client.health(require_host=True)
    assert health_res["ok"] is True
    assert health_res["environment_mismatch"] is True
    assert health_res["expected_environment"] == "production"
    assert health_res["remote_environment"] == "staging"

    # Staging site accidentally hitting live production: staging_safety() fails closed!
    stg_client = WpBridgeClient(
        site_id="azom-dk-staging",
        transport=_FakeLiveTransport(
            "https://staging.azom.dk",
            {
                "ok": True,
                "home_host": "staging.azom.dk",
                "wp_environment_type": "production",
                "bridge_env": "production",
                "safe_for_staging_deploy": False,
            },
        ),
        expected_host="staging.azom.dk",
        expected_environment="staging",
    )
    with pytest.raises(BridgeEnvironmentMismatch):
        stg_client.staging_safety()


def test_shared_baseline_cache_dir_isolates_site_host_across_cutover(tmp_path: Path) -> None:
    pre = _shared_baseline_cache_dir(
        tmp_path,
        "azom-dk",
        clean_path="/",
        full_page=False,
        site_host="azomdk.staging.intelliserve.se",
    )
    post = _shared_baseline_cache_dir(
        tmp_path,
        "azom-dk",
        clean_path="/",
        full_page=False,
        site_host="azom.dk",
    )
    assert pre is not None and post is not None
    assert pre != post
