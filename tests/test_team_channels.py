"""Cross-channel checks for explicit, role-bound store review teams."""

from __future__ import annotations

import json
import re
from unittest.mock import Mock

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.messenger_adapter import InboundEvent, process_inbound
from ecom_ops.bot.messenger_queue import MessengerJobQueue
from ecom_ops.bot.mission_handlers import handle_mission_command
from ecom_ops.bot.progress_events import utf16_length
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cli import main
from ecom_ops.orchestration import MissionService

GOAL = "Kontrollera WooCommerce och risker inför lansering"
REVISED = "Granska tillägg och säkerhetskopior för WooCommerce"
SITE = "mock-shop"
OWNER = {"actor": "jonatan"}


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    return BotHandler(store=ConversationStore(tmp_path / "chat.json"))


def _mid(reply):
    hit = re.search(r"mis-[a-f0-9]{12}", reply.text)
    assert hit, reply.text
    return hit[0]


def _cli(capsys, *args, exit_code=0):
    assert main(["--mock", "--actor", "jonatan", "ops", "missions", *args]) == exit_code
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_preview_preserves_goal_without_enqueue(bot, channel, monkeypatch):
    bot.channel = channel
    spy = Mock(side_effect=AssertionError())
    monkeypatch.setattr(MissionService, "start", spy)
    help_text = bot.handle(101, "/uppdrag").text
    for cmd in ("teamplan", "team", "steer", "agenter"):
        assert f"/uppdrag {cmd} " in help_text
    preview = bot.handle(101, f"/mission@AzomBot TEAMPLAN {SITE.upper()} {GOAL}")
    assert "Simulerat modellteam" in preview.text and GOAL in preview.text
    assert "Inget arbete har startats." in preview.text
    assert f"/uppdrag team {SITE} {GOAL}" in preview.text
    assert not MissionService().list(**OWNER)
    spy.assert_not_called()


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_chat_team_preserves_scope_and_status_buttons(bot, channel):
    bot.channel = channel
    initial = bot.handle(101, f"/uppdrag team {SITE} {GOAL}", task_id="source-a")
    mid = _mid(initial)
    assert "Simulerat modellteam" in initial.text and "Planerare" in initial.text
    assert GOAL in initial.text and "/uppdrag add" not in initial.text
    assert "Simulerat modellteam" in bot.handle(101, "/uppdrag list").text
    assert (
        "Simulerat modellteam" in bot.handle_callback(101, initial.actions.rows[0][0].payload).text
    )
    assert (
        "Simulerat modellteam" in bot.handle_callback(101, initial.actions.rows[0][1].payload).text
    )
    fresh = bot.handle("101", f"/uppdrag agenter {mid}")
    assert "Planerare" in fresh.text
    assert "Inga externa modellanrop" in fresh.text
    assert GOAL not in bot.handle(102, f"/uppdrag agenter {mid}").text
    assert "Simulerat" not in bot.handle(102, f"/uppdrag steer {mid} {REVISED}").text
    bot.channel = "messenger" if channel == "telegram" else "telegram"
    assert GOAL not in bot.handle(101, f"/uppdrag agenter {mid}").text
    assert MissionService().get(mid, **OWNER)["goal"] == GOAL


def test_replayed_telegram_start_and_steer_are_idempotent(bot, tmp_path):
    cmd = f"/uppdrag team {SITE} {GOAL}"
    mid = _mid(bot.handle(101, cmd, task_id="telegram-start"))
    restarted = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    assert _mid(restarted.handle(101, cmd, task_id="telegram-start")) == mid
    assert len(MissionService().list(**OWNER)) == 1
    steer = f"/mission styr {mid} {REVISED}"
    first = restarted.handle(101, steer, task_id="telegram-steer")
    assert REVISED in first.text and mid in first.text
    snapshot = MissionService().get(mid, **OWNER)
    assert REVISED in restarted.handle(101, steer, task_id="telegram-steer").text
    assert MissionService().get(mid, **OWNER) == snapshot


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_simulated_team_returns_reviewed_evidence_through_status_callback(bot, channel):
    bot.channel = channel
    command = f"/uppdrag team {SITE} Granska tillägg och säkerhet"
    if channel == "messenger":
        initial = process_inbound(InboundEvent("101", text=command), bot)
    else:
        initial = bot.handle(101, command, task_id="source-b")
    mid = _mid(initial)
    result = MissionService().wait(mid, **OWNER, channel=channel, peer_id="101", timeout=10)
    assert result["status"] == "completed" and result["analysis"]
    assert result["collaboration"]["simulation"] and not result["collaboration"]["diverse"]
    button = initial.actions.rows[0][0].payload
    if channel == "messenger":
        status = process_inbound(InboundEvent("101", postback=button), bot)
    else:
        status = bot.handle_callback(101, button)
    assert result["analysis"] in status.text and result["advice"] in status.text
    assert "Inga externa modellanrop" in status.text
    details = bot.handle(101, f"/uppdrag agenter {mid}")
    for role in ("Planerare", "Specialist", "Granskare", "Sammanställare"):
        assert role in details.text
    assert "Underlag" in details.text and "→" in details.text
    assert all(t["id"] in details.text for t in result["tasks"] if t.get("role"))


def test_messenger_model_operations_still_require_the_mutation_token(bot, monkeypatch):
    bot.channel = "messenger"
    monkeypatch.setenv("MESSENGER_ALLOWED_PSIDS", "101")
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", "101:jonatan")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("MESSENGER_PAGE_ACCESS_TOKEN", raising=False)
    start, control = Mock(), Mock()
    monkeypatch.setattr(MissionService, "start", start)
    monkeypatch.setattr(MissionService, "control", control)
    for cmd in (f"team {SITE} {GOAL}", f"steer mis-111111111111 {REVISED}"):
        reply = process_inbound(InboundEvent("101", text="/uppdrag " + cmd), bot)
        assert "MESSENGER_PAGE_ACCESS_TOKEN" in reply.text
    start.assert_not_called()
    control.assert_not_called()


@pytest.mark.parametrize(
    "cmd",
    [
        "team",
        "team mock-shop",
        "team mock-shop ab",
        "team mock-shop " + "x" * 241,
        "team https://example.invalid kontrollera",
        "teamplan mock-shop",
        "steer mis-111111111111",
        "steer invalid granska butiken",
        "agenter mis-111111111111 extra",
        "team mock-shop Granska kund@example.org",
        "team mock-shop Kontrollera api_key=SECRET_VALUE",
    ],
)
def test_invalid_goals_and_malformed_team_commands_do_not_echo_or_start(bot, cmd):
    reply = bot.handle(101, "/uppdrag " + cmd)
    assert "SECRET_VALUE" not in reply.text and "kund@example" not in reply.text
    assert not MissionService().list(**OWNER)


@pytest.mark.parametrize(
    ("command", "safe"),
    [
        ("/uppdrag team mock-shop Kontrollera api_key=SECRET_VALUE", "/uppdrag team"),
        ("  /MISSION@AzomBot TEAMPLAN mock-shop Kontrollera kund@example.org", "/uppdrag teamplan"),
        ("/uppdrag@AzomBot styr mis-111111111111 Kontrollera order 873426", "/uppdrag steer"),
        ("/mission steer mis-111111111111 Granska\nBearer SECRET_VALUE", "/uppdrag steer"),
        ("/uppdrag team api_key=SECRET_VALUE Granska säkerhet", "/uppdrag team"),
        ("/uppdrag team Bearer SECRET_VALUE", "/uppdrag team"),
        ("/uppdrag teamplan sk-abcdefgH12345 Granska säkerhet", "/uppdrag teamplan"),
        ("/mission teamplan kund@example.org", "/uppdrag teamplan"),
    ],
)
def test_invalid_team_command_never_reaches_either_queue(bot, tmp_path, command, safe):
    telegram = TelegramJobStore(tmp_path / "telegram.sqlite3")
    # The inbox clears its payload after handoff. Inspect the first write too.
    with telegram._connection() as db:
        db.execute("CREATE TABLE first_write (payload_json TEXT)")
        db.execute(
            "CREATE TRIGGER inspect_inbox AFTER INSERT ON telegram_inbox "
            "BEGIN INSERT INTO first_write VALUES (NEW.payload_json); END"
        )
    update = {"update_id": 41, "message": {"chat": {"id": 101}, "text": command}}
    assert telegram.accept_update(update)["disposition"] == "queued"
    assert telegram.accept_update(update)["duplicate"]
    with telegram._connection() as db:
        rows = list(
            db.execute(
                "SELECT payload_json FROM first_write UNION ALL SELECT payload_json FROM bot_jobs"
            )
        )
        assert [json.loads(row[0])["text"] for row in rows] == [safe, safe]
        telegram_dump = "\n".join(db.iterdump())

    messenger = MessengerJobQueue(tmp_path / "messenger.sqlite3")
    event = InboundEvent("101", text=command, mid="delivery-1")
    assert messenger.enqueue(event)[0]
    assert messenger.enqueue(event) == (False, None)
    with messenger._connect() as db:
        assert db.execute("SELECT text FROM messenger_jobs").fetchone()[0] == safe
        messenger_dump = "\n".join(db.iterdump())
    for rejected in ("SECRET_VALUE", "kund@example.org", "order 873426", "sk-abcdefgH12345"):
        assert rejected not in telegram_dump and rejected not in messenger_dump
    for channel, stored in (
        ("telegram", telegram.claim_next()["payload"]["text"]),
        ("messenger", messenger._claim_next()["text"]),
    ):
        bot.channel = channel
        assert "utan kunduppgifter" in bot.handle(101, stored).text
    assert not MissionService().list(**OWNER)


@pytest.mark.parametrize("wrapper", ["/task@AzomBot ", "/steer ", "/steer@AzomBot aaae "])
def test_telegram_screens_wrapped_goals_captions_and_quoted_replies(tmp_path, wrapper):
    jobs = TelegramJobStore(tmp_path / "telegram.sqlite3")
    secret = "/mission team mock-shop Granska kund@example.org"
    msg = {"chat": {"id": 101}, "text": wrapper + secret}
    jobs.accept_update({"update_id": 1, "message": msg})
    quoted = {"message_id": 2, "text": secret}
    image = {"chat": {"id": 101}, "caption": secret, "reply_to_message": quoted}
    jobs.accept_update({"update_id": 2, "message": image}, image_paths=["mock.jpg"])
    with jobs._connection() as db:
        assert "kund@example.org" not in "\n".join(db.iterdump())
    assert jobs.claim_next()["payload"]["text"] == "/uppdrag team"
    payload = jobs.claim_next()["payload"]
    assert payload["text"] == payload["reply_to_text"] == "/uppdrag team"
    assert payload["image_paths"] == ["mock.jpg"]


def test_queues_screen_private_goals_in_callback_fields(tmp_path):
    command = "/mission@AzomBot steer mis-111111111111 api_key=SECRET_VALUE"
    jobs = TelegramJobStore(tmp_path / "telegram.sqlite3")
    callback = {"id": "test", "message": {"chat": {"id": 101}}, "data": command}
    jobs.accept_update({"update_id": 1, "callback_query": callback})
    assert jobs.claim_next()["payload"]["data"] == "/uppdrag steer"
    messenger = MessengerJobQueue(tmp_path / "messenger.sqlite3")
    assert messenger.enqueue(InboundEvent("101", postback=command))[0]
    assert messenger._claim_next()["postback"] == "/uppdrag steer"


@pytest.mark.parametrize(
    "text",
    [
        f"/mission@AzomBot TEAMPLAN {SITE.upper()} {GOAL}",
        f"/uppdrag team {SITE} {GOAL}",
        f"/uppdrag styr mis-111111111111 {REVISED}",
        "/uppdrag plan mock-shop plugins",
        "/help",
        "Hur skriver jag /uppdrag team?",
    ],
)
def test_queues_keep_public_team_goals_and_unrelated_text_unchanged(tmp_path, text):
    jobs = TelegramJobStore(tmp_path / "telegram.sqlite3")
    jobs.accept_update({"update_id": 1, "message": {"chat": {"id": 101}, "text": text}})
    assert jobs.claim_next()["payload"]["text"] == text
    messenger = MessengerJobQueue(tmp_path / "messenger.sqlite3")
    assert messenger.enqueue(InboundEvent("101", text=text))[0]
    assert messenger._claim_next()["text"] == text


def test_free_text_does_not_opt_in_and_standard_preview_stays_standard(bot):
    free_text = f"Kör ett modellteam för {SITE} och granska tilläggen"
    assert handle_mission_command(bot, 101, free_text, **OWNER) is None
    ordinary = bot.handle(101, f"Granska butiken {SITE} parallellt")
    assert "modellteam" not in ordinary.text.lower()
    mid = _mid(ordinary)
    assert "fasta kontroller" in bot.handle(101, f"/uppdrag agenter {mid}").text
    assert not MissionService().get(mid, **OWNER).get("team")


@pytest.mark.parametrize(
    "args",
    [
        ("start", "--site", SITE, "--team"),
        ("plan", "--site", SITE, "--team", "--goal", "   "),
        ("plan", "--site", SITE, "--goal", GOAL),
        ("start", "--site", SITE, "--team", "--goal", "x" * 241),
        ("steer", "mis-111111111111"),
        ("start", "--site", SITE, "--team", "--goal", "Uppgift för kund@example.org"),
    ],
)
def test_cli_rejects_ambiguous_or_private_goal_before_any_work(capsys, args):
    error = _cli(capsys, *args, exit_code=1)
    assert error["ok"] is False
    assert "kund@example" not in json.dumps(error)
    assert not MissionService().list(**OWNER)


def test_cli_scope_replay_steer_wait_and_machine_readable_outcome(capsys, monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    flags = ("--team", "--site", SITE, "--goal", GOAL, "--groups", "security", "plugins")
    preview = _cli(capsys, "plan", *flags)
    assert preview["team"] and preview["goal"] == GOAL
    assert [t["id"] for t in preview["scope"]] == ["health", "security", "plugins"]
    assert _cli(capsys, "list")["missions"] == []
    start = ("start", *flags, "--key", "stage-a", "--enqueue")
    initial = _cli(capsys, *start)
    mid = initial["id"]
    assert _cli(capsys, *start)["id"] == mid
    assert initial["collaboration"]["simulation"] and initial["collaboration"]["calls"] == 0
    steer = (
        "steer",
        mid,
        "--goal",
        "Granska säkerhet och tillägg",
        "--key",
        "stage-b",
        "--enqueue",
    )
    updated = _cli(capsys, *steer)
    assert updated["scope"] == initial["scope"]
    assert _cli(capsys, *steer) == updated
    done = _cli(capsys, "wait", mid)
    assert done["goal"] == "Granska säkerhet och tillägg"
    assert done["analysis"] and done["status"] == "completed"
    assert done["collaboration"]["cost_usd"] == 0
    assert done["collaboration"]["simulation"]
    assert _cli(capsys, "status", mid)["tasks"] == done["tasks"]


def test_team_reply_shows_roles_assignments_and_failed_routes_despite_later_success(
    bot, monkeypatch
):
    fake = {
        "team": True,
        "goal": GOAL,
        "id": "mis-111111111111",
        "site_id": SITE,
        "mode": "live",
        "status": "completed",
        "summary": "Underlaget är klart.",
        "analysis": "Kontrollera versionsskillnaden.",
        "advice": "Testa i staging.",
        "collaboration": {
            "simulation": False,
            "calls": 5,
            "limit": 16,
            "cost_usd": 0.125,
            "models": ["balanced", "reasoner"],
            "diverse": True,
            "revisions": 1,
        },
        "tasks": [
            {"id": "plan", "role": "planner", "model": "balanced", "status": "succeeded"},
            {
                "id": "expert",
                "role": "specialist",
                "model": "balanced",
                "route": "mock-route",
                "objective": GOAL,
                "parent_id": "plan",
                "evidence": ["plugins"],
                "failed_routes": ["rate_limit"],
                "status": "succeeded",
            },
            {"id": "review", "role": "reviewer", "model": "reasoner", "status": "succeeded"},
            {"id": "summary", "role": "synthesizer", "model": "balanced", "status": "succeeded"},
        ],
        "available_actions": [],
    }
    monkeypatch.setattr(MissionService, "get", lambda *args, **kwargs: fake)
    status = bot.handle(101, "/uppdrag status " + fake["id"])
    assert "Modellteam (live)" in status.text and "2 modeller" in status.text
    assert "Misslyckade modellförsök · rate_limit" in status.text
    assert "En separat modell har granskat" in status.text
    assert fake["analysis"] in status.text and fake["advice"] in status.text
    detail = bot.handle(101, "/uppdrag agenter " + fake["id"])
    for value in (
        "Planerare",
        "Specialist",
        "Granskare",
        "Sammanställare",
        "plan → expert",
        "rate_limit",
        "plugins",
    ):
        assert value in detail.text
    assert "rate_limit" not in detail.actions.rows[0][0].payload
    assert "mock-route" in detail.text


def test_missing_model_review_shows_reason_and_evidence_warning(bot, monkeypatch):
    initial = bot.handle(101, f"/uppdrag team {SITE} {GOAL}")
    mid = _mid(initial)
    partial = MissionService().get(mid, **OWNER)
    partial.update(status="partial", available_actions=["retry"])
    partial["tasks"].append(
        {
            "id": "plugins",
            "label": "Tillägg",
            "status": "succeeded",
            "level": "warning",
            "summary": "Två tillägg behöver granskas.",
        }
    )
    partial["tasks"].append(
        {
            "id": "review",
            "role": "reviewer",
            "status": "failed",
            "summary": "Ingen separat modell kunde granska.",
        }
    )
    monkeypatch.setattr(MissionService, "get", lambda *args, **kwargs: partial)
    status = bot.handle(101, "/uppdrag status " + mid)
    assert "Granskningen är ofullständig" in status.text
    assert "Ingen separat modell kunde granska." in status.text
    assert "Kontrollera särskilt · Tillägg" in status.text
    assert "/uppdrag retry" in status.text and "/uppdrag add" not in status.text
    details = bot.handle(101, "/uppdrag agenter " + mid)
    assert "plugins · Varning · Två tillägg behöver granskas." in details.text


def test_agent_detail_redacts_raw_identifiers_and_clips_long_output(bot, monkeypatch):
    fake = {
        "team": True,
        "goal": GOAL,
        "id": "mis-111111111111",
        "site_id": SITE,
        "mode": "mock",
        "status": "running",
        "summary": "🌐" * 600,
        "analysis": "📦" * 600,
        "advice": "📦" * 600,
        "collaboration": {"simulation": True, "calls": 5, "limit": 16, "revisions": 1},
        "tasks": [
            {
                "id": f"agent-{i}",
                "role": "specialist",
                "status": "succeeded",
                "summary": "kund@example.org token=SECRET_VALUE " + "📦" * 600,
            }
            for i in range(20)
        ],
        "available_actions": ["steer", "cancel"],
    }
    monkeypatch.setattr(MissionService, "get", lambda *args, **kwargs: fake)
    for action in ("agenter", "status"):
        reply = bot.handle(101, f"/uppdrag {action} " + fake["id"])
        assert "SECRET_VALUE" not in reply.text and "kund@example" not in reply.text
        assert utf16_length(reply.text) <= 4000
    assert "/uppdrag steer mis-111111111111" in reply.text
