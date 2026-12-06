"""Regression tests for multi-site bot session hygiene, secret scrubbing, and prod ops."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot import chat_agent
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.openclaw_commands import dispatch_openclaw_command
from ecom_ops.bot.store import ConversationStore
from ecom_ops.research.firewall import OutboundQueryFirewall
from ecom_ops.research.models import SearchPolicyError
from ecom_ops.research.sanitizer import sanitize_untrusted_text
from ecom_ops.wp_ops.models import Site
from ecom_ops.wp_ops.tools.scrub import scrub_bounded, site_bound_secrets

REPO_ROOT = Path(__file__).resolve().parents[1]
LIVE_REGISTRY = REPO_ROOT / "config" / "wp_sites.yaml"


def _copy_live_registry_as_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg_dir = tmp_path / "cfg"
    shutil.copytree(REPO_ROOT / "config", cfg_dir)
    (cfg_dir / "wp_sites.mock.yaml").write_text(
        LIVE_REGISTRY.read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(cfg_dir))
    return cfg_dir


def _make_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    actor: str = "oscar",
    use_live_registry: bool = False,
) -> BotHandler:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    if use_live_registry:
        _copy_live_registry_as_mock(tmp_path, monkeypatch)
    store = ConversationStore(path=tmp_path / "bot_state.json")
    handler = BotHandler(store=store)
    monkeypatch.setattr(handler, "_peer_allowed", lambda _cid: True)
    monkeypatch.setattr(handler, "_resolve_actor", lambda _cid: actor)
    return handler


def _load_live_sites(*, apply_overlay: bool = False) -> tuple[Site, ...]:
    from ecom_ops.wp_ops.registry import load_sites as _real_load_sites

    return _real_load_sites(path=LIVE_REGISTRY, apply_overlay=apply_overlay)


def test_wp_clear_and_wp_use_purge_cross_site_session_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _make_handler(tmp_path, monkeypatch, actor="oscar", use_live_registry=True)

    from ecom_ops.wp_ops.agent_tools import context_for_storage

    no_ctx = context_for_storage(
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:42",
        site_id="azom-no",
        operation_ids=(),
    )
    assert no_ctx is not None

    # Seed an active azom-no session with sticky IDs, scratchpad, staging review hashes, and pending_action
    handler._update_session_atomic(
        42,
        session_updates={
            "wp_ops_context": no_ctx,
            "last_market": "no",
            "wp_review_hashes": {"wr-aaaaaaaaaaaa": {"site_id": "azom-no"}},
            "wp_staging_review_hashes": {"wr-aaaaaaaaaaaa": {"site_id": "azom-no"}},
            "active_wp_review": {"site_id": "azom-no", "latest_plan_id": "wr-aaaaaaaaaaaa"},
            "task_scratchpad": {"site_id": "azom-no", "attempts_log": []},
            "last_order_id": "1001",
            "last_product_id": "501",
            "last_page_id": "22",
            "last_post_id": "33",
            "order_list_shown": 10,
            "pending_action": {"kind": "product_update", "product_id": "501"},
        },
    )

    # Switching to azom-dk via alias must purge cross-site state and set last_market="dk"
    res = handler.handle(42, "/wp use azom.dk")
    assert "azom-dk" in res.text
    assert "(marknad: DK)" in res.text

    sess = (handler.store.get(42) or {}).get("session") or {}
    assert sess["wp_ops_context"]["site_id"] == "azom-dk"
    assert sess["last_market"] == "dk"
    for stale_key in (
        "wp_review_hashes",
        "wp_staging_review_hashes",
        "active_wp_review",
        "task_scratchpad",
        "last_order_id",
        "last_product_id",
        "last_page_id",
        "last_post_id",
        "order_list_shown",
        "pending_action",
    ):
        assert stale_key not in sess, f"{stale_key} leaked across /wp use site switch"

    # /context surfaces active wp_site and last_market
    ctx_reply = dispatch_openclaw_command(42, "/context", handler.store)
    assert isinstance(ctx_reply, str)
    assert "wp_site: azom-dk" in ctx_reply
    assert "last_market: dk" in ctx_reply

    # /wp clear must clear wp_ops_context AND last_market + sticky IDs
    handler._update_session_atomic(
        42,
        session_updates={"last_order_id": "2002", "last_product_id": "777", "task_scratchpad": {"site_id": "azom-dk"}},
    )
    cleared = handler.handle(42, "/wp clear")
    assert "rensad" in cleared.text.lower()
    sess_after = (handler.store.get(42) or {}).get("session") or {}
    for key in (
        "wp_ops_context",
        "last_market",
        "task_scratchpad",
        "last_order_id",
        "last_product_id",
        "last_page_id",
        "last_post_id",
        "order_list_shown",
    ):
        assert key not in sess_after, f"{key} survived /wp clear"


def test_wp_changes_alias_does_not_report_unknown_site_when_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _make_handler(tmp_path, monkeypatch, actor="jonatan", use_live_registry=True)

    reply = handler.handle(77, "/wp changes azom.dk")
    assert "Okänd WordPress-sajt" not in reply.text
    assert "azom-dk" in reply.text


def test_market_from_text_and_shop_intel_site_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Matches hyphenated site IDs and country/domain names, NOT bare language adjectives
    assert chat_agent.market_from_text("visa status på azom-dk") == "dk"
    assert chat_agent.market_from_text("visa status på azom-no") == "no"
    assert chat_agent.market_from_text("kolla azom-se") == "se"
    assert chat_agent.market_from_text("Byt ut den norska texten på köpknappen") is None
    assert chat_agent.market_from_text("Skriv om texten till danska") is None

    # Explicit market="se" with no SE site registered must return None (NOT leak azom-no!)
    from ecom_ops.wp_ops.registry import load_sites as real_load_sites

    monkeypatch.setattr(
        "ecom_ops.wp_ops.registry.load_sites",
        lambda path=None, *, data_dir=None, apply_overlay=True: real_load_sites(
            path=LIVE_REGISTRY, data_dir=data_dir, apply_overlay=False
        ),
    )
    assert chat_agent._resolve_default_shop_intel_site(market="dk") == "azom-dk"
    assert chat_agent._resolve_default_shop_intel_site(market="no") == "azom-no"
    assert chat_agent._resolve_default_shop_intel_site(market="se") is None
    assert chat_agent._resolve_default_shop_intel_site(market=None) == "azom-no"


def test_tool_lookup_order_passes_domain_to_order_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeWoo:
        def get_order(self, oid: str) -> dict[str, Any]:
            return {"id": oid, "status": "processing"}

    def _fake_format(order: Any, *, domain: str | None = None) -> str:
        captured["domain"] = domain
        return f"Order #{order['id']} (domain={domain})"

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", lambda **_kw: _FakeWoo())
    monkeypatch.setattr(chat_agent, "format_order_context_block", _fake_format)

    out = chat_agent.tool_lookup_order("4321", domain="dk")
    assert captured["domain"] == "dk"
    assert "domain=dk" in out
    assert "azom.se" not in out


def test_handlers_syncs_last_market_on_wp_site_switch_overriding_stale_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.bot.chat_agent import ChatResult
    from ecom_ops.wp_ops.registry import load_sites as real_load_sites

    monkeypatch.setattr(
        "ecom_ops.wp_ops.registry.load_sites",
        lambda path=None, *, data_dir=None, apply_overlay=True: real_load_sites(
            path=LIVE_REGISTRY, data_dir=data_dir, apply_overlay=False
        ),
    )
    handler = _make_handler(tmp_path, monkeypatch, actor="jonatan")
    handler._update_session_atomic(
        55,
        session_updates={
            "last_market": "no",
            "wp_ops_context": {
                "actor": "jonatan",
                "channel": "telegram",
                "conversation_id": "telegram:55",
                "site_id": "azom-no",
                "expires_at": "2099-01-01T00:00:00+00:00",
            },
        },
    )

    def _fake_run_chat(_msg: str, **_kw: Any) -> ChatResult:
        return ChatResult(
            text="Status för azom-dk",
            messages=[],
            new_messages=[],
            sticky_market="no",  # stale market echoed from prior session
            wp_ops_context={
                "actor": "jonatan",
                "channel": "telegram",
                "conversation_id": "telegram:55",
                "site_id": "azom-dk",
                "expires_at": "2099-01-01T00:00:00+00:00",
            },
        )

    monkeypatch.setattr("ecom_ops.bot.handlers.run_chat", _fake_run_chat)
    handler.handle(55, "visa status på azom-dk")
    sess = (handler.store.get(55) or {}).get("session") or {}
    assert sess["wp_ops_context"]["site_id"] == "azom-dk"
    assert sess["last_market"] == "dk"


def test_multisite_secret_scrubbing_unified_across_all_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dash_dir = str(REPO_ROOT / "infrastructure" / "dashboard")
    if dash_dir not in sys.path:
        sys.path.insert(0, dash_dir)
    from secret_probes import _scrub_error

    woo_ck_dk = "ck_dktestkey1234567890"
    woo_cs_dk = "cs_dktestsec1234567890"
    wp_app_dk = "dkAppPass9876543210"
    wp_sec_pass = "dkSiteSecretHalf998877"
    woo_sec_half = "cs_isolatedDkHalf445566"
    bridge_sec = "dkBridgeSecretHex0123456789abcdef0123"

    monkeypatch.setenv("WOO_CONSUMER_KEY_DK", woo_ck_dk)
    monkeypatch.setenv("WOO_CONSUMER_SECRET_DK", woo_cs_dk)
    monkeypatch.setenv("WP_APP_PASSWORD_DK", wp_app_dk)
    monkeypatch.setenv("WP_SECRET_AZOM_DK", f"azomdkuser:{wp_sec_pass}")
    monkeypatch.setenv("WOO_SECRET_AZOM_DK", f"ck_isolatedDkKey112233:{woo_sec_half}")
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_DK", bridge_sec)

    all_tokens = [woo_ck_dk, woo_cs_dk, wp_app_dk, wp_sec_pass, woo_sec_half, bridge_sec]

    # 1. OutboundQueryFirewall blocks every DK secret & split half
    fw = OutboundQueryFirewall()
    for tok in all_tokens:
        with pytest.raises(SearchPolicyError):
            fw.check_query(f"debug {tok} test")

    # 2. research/sanitizer.py scrubs every DK secret & split half
    raw_blob = " ".join(all_tokens)
    sanitized = sanitize_untrusted_text(raw_blob)
    for tok in all_tokens:
        assert tok not in sanitized, f"sanitizer leaked {tok}"

    # 3. wp_ops/tools/scrub.py (site_bound_secrets & scrub_bounded) scrubs all of them
    dk_site = _load_live_sites(apply_overlay=False)[2]
    bound_list = site_bound_secrets(dk_site)
    for tok in all_tokens:
        assert tok in bound_list
    scrubbed = scrub_bounded(dk_site, raw_blob, max_len=500)
    for tok in all_tokens:
        assert tok not in scrubbed, f"scrub_bounded leaked {tok}"

    # 4. dashboard/secret_probes.py scrubs all of them
    for tok in all_tokens:
        probed = _scrub_error(f"HTTP error with {tok}")
        assert tok not in probed, f"secret_probes._scrub_error leaked {tok}"


def test_systemd_units_use_bash_and_backup_covers_i18n_and_market_sync() -> None:
    for unit_name in (
        "azom-bot.service",
        "azom-cases-poll.service",
        "azom-shop-intel.service",
    ):
        text = (REPO_ROOT / "infrastructure" / "systemd" / unit_name).read_text(encoding="utf-8")
        assert "ExecStart=/bin/bash /opt/azom-agent/bin/" in text, f"{unit_name} missing /bin/bash"

    backup_sh = (REPO_ROOT / "bin" / "backup-azom-data.sh").read_text(encoding="utf-8")
    assert "market_sync.sqlite3" in backup_sh
    assert "i18n.sqlite3" in backup_sh
    assert '--exclude="*/market_sync.sqlite3"' in backup_sh
    assert '--exclude="*/i18n.sqlite3"' in backup_sh
