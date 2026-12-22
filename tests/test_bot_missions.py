"""Chat entry points for the durable mission service, with isolated offline stores."""

from __future__ import annotations

import json
import re
from unittest.mock import Mock

import pytest

from ecom_ops.bot.callback_registry import parse_callback
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.messenger_adapter import (
    InboundEvent,
    process_inbound,
    reply_to_messenger_messages,
)
from ecom_ops.bot.mission_handlers import handle_mission_command
from ecom_ops.bot.openclaw_commands import TELEGRAM_MENU_COMMANDS
from ecom_ops.bot.store import ConversationStore
from ecom_ops.orchestration import MissionService, specialists


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    return BotHandler(store=ConversationStore(tmp_path / "chat.json"))


def _mid(reply):
    hit = re.search(r"\bmis-[0-9a-f]{12}\b", reply.text)
    assert hit, reply.text
    return hit[0]


def _snapshot(mid):
    return MissionService().get(mid, actor="jonatan", channel="telegram", peer_id="101")


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_help_plan_and_register_without_starting_work(bot, channel, monkeypatch):
    bot.channel = channel
    spy = Mock(side_effect=AssertionError())
    monkeypatch.setattr(specialists, "execute", spy)
    for cmd in ("/help", "/commands", "/tools verbose", "/mission", "/uppdrag hjälp"):
        assert "/uppdrag" in bot.handle(101, cmd).text
    assert any(item["command"] == "uppdrag" for item in TELEGRAM_MENU_COMMANDS)
    plan = bot.handle(101, "/mission@AzomBot planera mock-shop plugins, säkerhet")
    assert "Inget arbete har startats" in plan.text
    assert "Säkerhet efter Driftstatus" in plan.text
    assert "Tillägg efter Driftstatus" in plan.text
    assert "/uppdrag start mock-shop security plugins" in plan.text
    assert "inga uppdrag" in bot.handle(101, "/uppdrag list").text
    spy.assert_not_called()


def test_pause_steer_and_resume_survive_telegram_restart(bot, tmp_path):
    jobs = TelegramJobStore(tmp_path / "jobs.sqlite3")
    result = jobs.accept_update(
        {
            "update_id": 121,
            "message": {
                "chat": {"id": 101},
                "message_id": 12,
                "text": "/uppdrag start mock-shop security",
            },
        }
    )
    assert result["disposition"] == "queued"
    job = jobs.claim_next()
    key = job["task_id"]
    assert key
    first = bot.handle(101, "/uppdrag start mock-shop security", task_id=key)
    mid = _mid(first)
    assert "Köat" in first.text and "mock" in first.text
    assert f"/uppdrag pause {mid}" in first.text
    assert "Pausat" in bot.handle(101, f"/uppdrag pausa {mid}", task_id="pause-1").text

    restarted = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    assert _mid(restarted.handle(101, "/uppdrag start mock-shop security", task_id=key)) == mid
    assert len(MissionService().list(actor="jonatan", channel="telegram", peer_id="101")) == 1
    assert (
        "Pausat" in restarted.handle(101, f"/mission lägg-till {mid} tillägg", task_id="extra").text
    )
    assert _snapshot(mid)["groups"] == ["security", "plugins"]
    assert "Köat" in restarted.handle(101, f"/mission fortsätt {mid}").text
    # Redelivery of an older control cannot pause the resumed run.
    restarted.handle(101, f"/uppdrag pause {mid}", task_id="pause-1")
    assert _snapshot(mid)["status"] == "queued"
    history = restarted.handle(101, f"/uppdrag historik {mid}")
    assert "UTC" in history.text and "Pausat" in history.text
    assert "Avbrutet" in restarted.handle(101, f"/uppdrag avbryt {mid}").text
    status = restarted.handle_callback(101, first.actions.rows[0][0].payload)
    assert "Avbrutet" in status.text and "/uppdrag resume" not in status.text
    assert "/uppdrag retry" not in status.text


def test_partial_results_retry_and_child_progress_are_truthful(bot, monkeypatch):
    calls = []

    def check(task, **kwargs):
        calls.append(task["id"])
        if task["id"] == "health" and calls.count("health") == 1:
            raise OSError("raw upstream secret")
        alert = task["id"] == "security"
        return {
            "status": "succeeded",
            "level": "critical" if alert else "ok",
            "summary": "Granska avvikelsen." if alert else "Underlag finns.",
            "code": "",
        }

    monkeypatch.setattr(specialists, "execute", check)
    mid = _mid(bot.handle(101, "/uppdrag start mock-shop security backup"))
    scope = dict(actor="jonatan", channel="telegram", peer_id="101", timeout=5)
    assert MissionService().wait(mid, **scope)["status"] == "partial"
    partial = bot.handle(101, f"/uppdrag status {mid}").text
    assert "Delvis klart" in partial and "Blockerad" in partial and "Kräver Driftstatus" in partial
    assert "raw upstream" not in partial and f"/uppdrag retry {mid}" in partial
    assert "Köat" in bot.handle(101, f"/uppdrag retry {mid}").text
    assert MissionService().wait(mid, **scope)["status"] == "completed"
    done = bot.handle(101, f"/uppdrag status {mid}").text
    assert "Kritiskt" in done and "Granska avvikelsen" in done and "försök 2" in done
    assert "/uppdrag retry" not in done and "raw upstream" not in done
    assert calls.count("recovery") == 1 and calls.count("security") == 1


def test_messenger_refresh_is_read_only_and_bound_to_the_original_chat(bot, monkeypatch):
    bot.channel = "messenger"
    first = process_inbound(InboundEvent("101", text="/mission start mock-shop plugins"), bot)
    mid = _mid(first)
    listed = process_inbound(InboundEvent("101", text="/uppdrag lista"), bot)
    callback = listed.actions.rows[0][0].payload
    spec = parse_callback(callback).spec
    assert spec.idempotent and not spec.mutating and spec.queue_kind == "callback"
    messages = json.dumps(reply_to_messenger_messages(first))
    assert callback in messages and len(callback.encode()) <= 64
    status = process_inbound(InboundEvent("101", postback=callback), bot)
    assert mid in status.text and "Tillägg" in status.text
    history_payload = status.actions.rows[0][1].payload
    assert parse_callback(history_payload).action == "history"
    assert (
        "Senaste händelser"
        in process_inbound(InboundEvent("101", postback=history_payload), bot).text
    )
    assert "mock-shop" not in bot.handle_callback("102", history_payload).text
    assert "mock-shop" not in bot.handle_callback("102", callback).text
    assert "mock-shop" not in bot.handle("102", f"/uppdrag cancel {mid}").text
    assert "mock-shop" not in bot.handle("102", f"/uppdrag history {mid}").text
    assert "mock-shop" not in bot.handle_callback("101", callback + ":cancel").text
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", "101:oscar")
    assert "mock-shop" not in bot.handle_callback("101", callback).text
    bot.channel = "telegram"
    assert "mock-shop" not in bot.handle_callback(101, callback).text
    assert MissionService().list(actor="jonatan", channel="telegram", peer_id="101") == []
    monkeypatch.delenv("MESSENGER_ACTOR_MAP")
    assert (
        MissionService().get(mid, actor="jonatan", channel="messenger", peer_id="101")["status"]
        == "queued"
    )


@pytest.mark.parametrize(
    "text",
    [
        "Granska butiken mock-shop parallellt",
        "Kör en parallell granskning av sajten mock-shop.",
        "Kan du starta en parallell granskning av butiken mock-shop?",
    ],
)
def test_explicit_store_review_routes_without_a_model(bot, text):
    mid = _mid(bot.handle(101, text))
    assert _snapshot(mid)["site_id"] == "mock-shop"


@pytest.mark.parametrize(
    "text",
    [
        "Granska butiken mock-shop",
        "Avbryt inte uppdraget",
        "Granska butiken mock-shop parallellt och skicka kundmail",
        "Vad gör /uppdrag start mock-shop?",
        "Kan du granska butiken?",
        "/wp plan wr-abc123",
    ],
)
def test_unrelated_or_ambiguous_requests_are_left_to_the_existing_router(bot, text):
    assert handle_mission_command(bot, 101, text, actor="jonatan") is None


def test_free_text_inside_active_flow_is_not_a_command(bot):
    bot.store.set(101, {"flow": "approval", "messages": []})
    assert (
        handle_mission_command(bot, 101, "Granska butiken mock-shop parallellt", actor="jonatan")
        is None
    )
    assert "inga uppdrag" in bot.handle(101, "/uppdrag list").text


@pytest.mark.parametrize(
    "text",
    [
        "/uppdrag start",
        "/uppdrag start https://example.invalid",
        "/uppdrag start mock-shop health,invalid",
        "/uppdrag start mock-shop health,",
        "/uppdrag start misspelled-shop",
        "/mission add mis-abcdef012345",
        "/uppdrag cancel mis-a",
        "/uppdrag pause mis-abcdef012345 extra",
    ],
)
def test_invalid_arguments_never_choose_a_default_or_broader_scope(bot, text):
    assert "Köat" not in bot.handle(101, text).text
    assert "inga uppdrag" in bot.handle(101, "/uppdrag list").text


def test_messenger_allowlist_and_token_gates_precede_start(bot, monkeypatch):
    bot.channel = "messenger"
    spy = Mock(side_effect=AssertionError())
    monkeypatch.setattr(MissionService, "start", spy)
    monkeypatch.setenv("MESSENGER_ALLOWED_PSIDS", "other")
    bot.handle("101", "/uppdrag start mock-shop")
    monkeypatch.setenv("MESSENGER_ALLOWED_PSIDS", "101")
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", "101:jonatan")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert "MESSENGER_PAGE_ACCESS_TOKEN" in bot.handle("101", "/uppdrag start mock-shop").text
    spy.assert_not_called()


def test_messenger_mock_end_to_end_returns_every_check_with_refresh_and_history(bot):
    bot.channel = "messenger"
    first = process_inbound(InboundEvent("101", text="Granska butiken mock-shop parallellt"), bot)
    mid = _mid(first)
    done = MissionService().wait(
        mid, actor="jonatan", channel="messenger", peer_id="101", timeout=15
    )
    assert done["status"] == "completed" and done["mode"] == "mock"
    assert set(done["groups"]) == set(specialists.GROUPS)
    status, history = (
        process_inbound(InboundEvent("101", postback=button.payload), bot)
        for button in first.actions.rows[0]
    )
    assert all(t["label"] in status.text for t in done["tasks"])
    assert done["summary"] in status.text and done["next_step"] in status.text
    assert "mock" in status.text and "/uppdrag retry" not in status.text
    assert done["events"][-1]["message"] in history.text
    assert "mission:history:" in json.dumps(reply_to_messenger_messages(status))
