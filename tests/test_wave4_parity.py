"""Wave 4 parity & shared SEO constants tests (V4-1 constants + V4-2 surface parity)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.messenger_adapter import (
    FALLBACK_NOTICE,
    reply_to_messenger_messages,
    send_bot_reply,
)
from ecom_ops.bot.openclaw_commands import (
    COMMANDS,
    CommandContext,
    cmd_commands,
    cmd_help,
    cmd_tools,
    dispatch_openclaw_command,
)
from ecom_ops.bot.reply import ActionButton, ActionMarkup, BotReply
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cli import main as cli_main
from ecom_ops.model_router.base import ModelResult
from ecom_ops.seo import constants as seo_constants
from ecom_ops.seo import models as seo_models
from ecom_ops.seo import service as seo_service
from ecom_ops.shop_intel import get_shop_intel_service, reset_shop_intel_service
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools import bridge as bridge_tools
from ecom_ops.wp_ops.tools import seo as seo_tools
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY


def test_openclaw_commands_table_unifies_all_slash_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    store = ConversationStore(path=tmp_path / "conv.json")
    ctx = CommandContext(chat_id=101, text="/help", args="", store=store)

    names = {spec.name for spec in COMMANDS}
    assert {"wp", "seo", "shop-intel", "search", "research"} <= names

    help_text = cmd_help(ctx)
    commands_text = cmd_commands(ctx)
    tools_text = cmd_tools(CommandContext(chat_id=101, text="/tools", args="verbose", store=store))

    for slash in ("/wp", "/seo", "/shop-intel", "/search", "/research"):
        assert slash in help_text
        assert slash in commands_text
        assert slash in tools_text

    # Alias /store-learn works directly via dispatch_openclaw_command too
    direct_si = dispatch_openclaw_command(101, "/store-learn", store)
    assert isinstance(direct_si, str)
    assert "/shop-intel" in direct_si

    # BotHandler.handle returns the exact same /help & /commands without post-hoc patching
    handler = BotHandler(store=store, channel="telegram")
    assert handler.handle(101, "/help").text == help_text
    assert handler.handle(101, "/commands").text == commands_text


def test_wp_change_history_filters_by_batch_id_and_has_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    spec = TOOL_REGISTRY["wp_change_history"]
    props = spec.schema["properties"]
    assert "batch_id" in props
    assert isinstance(props["batch_id"].get("description"), str)
    assert len(props["batch_id"]["description"].strip()) >= 10

    ledger = ChangeLedger(data_dir=tmp_path)
    row_a = ledger.record_change(
        site_id="mock-shop",
        environment="staging",
        category="seo_meta",
        transport="azom_bridge",
        actor="oscar",
        summary="Batch A item",
        target_ref="product:101",
        before_data={"meta_title": "Old A"},
        after_data={"meta_title": "New A"},
        batch_id="seob-aaaaaaaaaaaa",
    )
    ledger.record_change(
        site_id="mock-shop",
        environment="staging",
        category="seo_meta",
        transport="azom_bridge",
        actor="oscar",
        summary="Batch B item",
        target_ref="product:102",
        before_data={"meta_title": "Old B"},
        after_data={"meta_title": "New B"},
        batch_id="seob-bbbbbbbbbbbb",
    )

    svc = WpOpsService(data_dir=tmp_path)
    svc_res = svc.list_changes("mock-shop", actor="jonatan", batch_id="seob-aaaaaaaaaaaa")
    assert svc_res.ok is True
    assert len(svc_res.data["changes"]) == 1
    assert svc_res.data["changes"][0]["change_id"] == row_a["change_id"]

    tools = WpAgentTools(service=svc)
    out = tools.execute(
        "wp_change_history",
        {"site_id": "mock-shop", "batch_id": "seob-aaaaaaaaaaaa", "limit": 10},
        actor="jonatan",
    )
    assert out.data["ok"] is True
    assert len(out.data["changes"]) == 1
    assert out.data["changes"][0]["change_id"] == row_a["change_id"]
    assert out.data["changes"][0]["batch_id"] == "seob-aaaaaaaaaaaa"
    assert out.data["dashboard_path"] == "/wp/mock-shop/changes?batch_id=seob-aaaaaaaaaaaa"

    # Invalid batch_id fails closed
    bad = tools.execute(
        "wp_change_history",
        {"site_id": "mock-shop", "batch_id": "bad batch!"},
        actor="jonatan",
    )
    assert bad.data["ok"] is False
    assert bad.data["error_class"] == "InvalidToolArguments"
    assert bridge_tools.handle_change_history is not None


def test_cli_shop_intel_schedule_run_delegates_to_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reset_shop_intel_service()
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    svc = get_shop_intel_service(tmp_path)
    svc.configure_schedule("mock-shop", enabled=True, interval_hours=6, mode="quick", actor="oscar")
    with sqlite3.connect(svc.store.db_path) as conn:
        conn.execute(
            "UPDATE intel_schedules SET next_run_at = ? WHERE site_id = ?",
            ((datetime.now(UTC) - timedelta(hours=1)).isoformat(), "mock-shop"),
        )

    called: list[tuple[str | None, str]] = []
    orig = svc.run_due_schedules

    def _spy_run_due(*, site_id: str | None = None, actor: str = "agent"):
        called.append((site_id, actor))
        return orig(site_id=site_id, actor=actor)

    monkeypatch.setattr(svc, "run_due_schedules", _spy_run_due)

    rc = cli_main(["--mock", "--actor", "agent", "shop-intel", "schedule-run", "--site", "mock-shop"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["site_id"] == "mock-shop"
    assert out["executed_count"] == 1
    assert called == [("mock-shop", "agent")]
    reset_shop_intel_service()


def test_messenger_fallback_notice_honesty_and_chunk_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Explicit fallback_used=True adds subtle Swedish notice
    msgs = reply_to_messenger_messages(BotReply(text="Hej, här är svaret."), fallback_used=True)
    assert len(msgs) == 1
    assert FALLBACK_NOTICE in msgs[0]["text"]

    # 2. Normal response (fallback_used=False) has no notice
    normal_msgs = reply_to_messenger_messages(BotReply(text="Hej, här är svaret."))
    assert len(normal_msgs) == 1
    assert FALLBACK_NOTICE not in normal_msgs[0]["text"]

    # 3. Long response with actions preserves <= 1950 chunking and appends notice once
    long_text = ("Långt svar om orderstatus och returpolicy. " * 60).strip()
    actions = ActionMarkup(rows=[[ActionButton(label="Visa", payload="cases:show:12345678")]])
    long_msgs = reply_to_messenger_messages(BotReply(text=long_text, actions=actions), fallback_used=True)
    text_parts = [m["text"] for m in long_msgs if "text" in m]
    assert all(len(part) <= 1950 for part in text_parts)
    joined = "\n".join(text_parts)
    assert joined.count(FALLBACK_NOTICE) == 1
    assert "attachment" in long_msgs[-1]

    # 4. send_bot_reply dry_run preserves fallback_used attribute on BotReply
    br = BotReply(text="Kort svar")
    br.fallback_used = True  # type: ignore[attr-defined]
    sent = send_bot_reply("PSID1", br, dry_run=True)
    assert sent[0]["dry_run"] is True
    assert FALLBACK_NOTICE in sent[0]["body"]["message"]["text"]

    # 5. End-to-end BotHandler._run_llm_chat -> Messenger adapter propagates fallback_used
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MESSENGER_ALLOWED_PSIDS", "psid-j")
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", "psid-j:jonatan")
    handler = BotHandler(store=ConversationStore(path=tmp_path / "ms.json"), channel="messenger")

    from ecom_ops import llm as llm_mod
    from ecom_ops.bot.chat_agent import ChatResult

    def _fake_run_chat(_msg: str, **_kwargs):
        llm_mod._last_result.set(
            ModelResult(
                content="Svar via reservmodell",
                provider="openrouter",
                route_id="openrouter",
                model="openrouter/test-fallback",
                fallback_used=True,
            )
        )
        return ChatResult(text="Svar via reservmodell", messages=[])

    monkeypatch.setattr("ecom_ops.bot.handlers.run_chat", _fake_run_chat)
    bot_rep = handler.handle("psid-j", "Hej kan du hjälpa mig?")
    assert getattr(bot_rep, "fallback_used", False) is True
    rendered = reply_to_messenger_messages(bot_rep)
    assert FALLBACK_NOTICE in rendered[0]["text"]


def test_seo_constants_shared_without_duplication() -> None:
    import importlib.util
    import sys

    assert seo_models.VALID_AUDIT_SCOPES is seo_constants.VALID_AUDIT_SCOPES
    assert seo_models.VALID_FIX_TYPES is seo_constants.VALID_FIX_TYPES
    assert seo_models.VALID_TARGET_TYPES is seo_constants.VALID_TARGET_TYPES
    assert seo_models.VALID_MARKETS is seo_constants.VALID_MARKETS
    assert seo_models.VALID_CAMPAIGN_TYPES is seo_constants.VALID_CAMPAIGN_TYPES
    assert seo_models.LINK_PACKAGE_STATUSES is seo_constants.LINK_PACKAGE_STATUSES

    assert seo_service.VALID_AUDIT_SCOPES is seo_constants.VALID_AUDIT_SCOPES
    assert seo_service._ALLOWED_LINK_TRANSITIONS is seo_constants.ALLOWED_LINK_TRANSITIONS
    assert seo_service._OSCAR_ONLY_LINK_STATUSES is seo_constants.OSCAR_ONLY_LINK_STATUSES

    assert seo_tools._SEO_SCOPES is seo_constants.VALID_AUDIT_SCOPES
    assert seo_tools._SEO_FIX_TYPES is seo_constants.VALID_FIX_TYPES
    assert seo_tools._SEO_TARGET_TYPES is seo_constants.VALID_META_TARGET_TYPES
    assert seo_tools._SEO_MARKETS is seo_constants.VALID_MARKETS
    assert seo_tools._SEO_BATCH_SCOPES is seo_constants.VALID_BATCH_SCOPES
    assert seo_tools._SEO_LINK_MODES is seo_constants.VALID_LINK_PACKAGE_MODES

    root = Path(__file__).resolve().parents[1]
    dash_dir = root / "infrastructure" / "dashboard"
    if str(dash_dir) not in sys.path:
        sys.path.insert(0, str(dash_dir))
    spec = importlib.util.spec_from_file_location("seo_routes_shared_test", dash_dir / "seo_routes.py")
    assert spec and spec.loader
    seo_routes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seo_routes)

    assert seo_routes._VALID_SCOPES is seo_constants.VALID_AUDIT_SCOPES
    assert seo_routes._VALID_BATCH_SCOPES is seo_constants.VALID_BATCH_SCOPES
    assert seo_routes._VALID_MARKETS is seo_constants.VALID_MARKETS
    assert seo_routes._VALID_FIX_TYPES is seo_constants.VALID_FIX_TYPES
    assert seo_routes._VALID_TARGET_TYPES is seo_constants.VALID_TARGET_TYPES
    assert seo_routes._VALID_VENDOR_GOALS is seo_constants.VALID_VENDOR_GOALS
    assert seo_routes._VALID_EXPORT_FMTS is seo_constants.VALID_EXPORT_FORMATS
    assert seo_routes._OSCAR_ONLY_LINK_STATUSES is seo_constants.OSCAR_ONLY_LINK_STATUSES
    assert seo_routes._VALID_CAMPAIGN_TYPES == frozenset(seo_constants.VALID_CAMPAIGN_TYPES)
    assert seo_routes._VALID_LINK_STATUSES == frozenset(seo_constants.LINK_PACKAGE_STATUSES)
