"""Cross-channel checks with the real queue filter, bot handlers and ops CLI."""

import json
import re

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.mission_handlers import queue_safe_mission_text
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cli import main
from ecom_ops.orchestration.sessions import SessionService


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_scoped_chat_controls(tmp_path, channel):
    svc = SessionService(background=False)
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    bot.channel = channel

    def ask(cmd):
        text = "/uppdrag session " + cmd
        assert queue_safe_mission_text(text, telegram=channel == "telegram") == text
        return bot.handle(101, text).text

    created = ask("start Planera kundservice och kampanjer")
    sid = re.search("ses-[a-f0-9]{12}", created)[0]
    mid = re.search("mis-[a-f0-9]{12}", created)[0]
    assert sid in ask("lista")
    assert sid not in bot.handle(102, f"/uppdrag session visa {sid}").text
    svc.wait(mid, actor="jonatan", timeout=10)
    assert f"fråga {sid} 1" in ask("visa " + sid)
    spawn = ask(f"frigör {mid} agent-1-1 Följ leveransfrågor")
    assert "ses-" in spawn and sid not in spawn
    next_turn = ask(f"fråga {sid} 1 Följ upp föregående förslag")
    assert "revision 2" in next_turn
    assert "ändrats" in ask(f"fråga {sid} 1 Dubbelt meddelande")
    svc.wait(
        svc.session(sid, actor="jonatan")["turns"][-1]["mission_id"], actor="jonatan", timeout=10
    )
    variant = ask(f"variant {sid} 2 Prioritera kampanjer")
    assert "ses-" in variant and sid not in variant
    assert "Arkiverad" in ask(f"arkivera {sid} 2")
    assert f"fråga {sid} 4" in ask(f"öppna {sid} 3")


@pytest.mark.parametrize(
    "prefix", ["/task /uppdrag", "/steer /mission", "/uppdrag", "/uppdrag@bot"]
)
@pytest.mark.parametrize(
    "body",
    [
        "start",
        "fråga ses-abcdef123456 1",
        "variant ses-abcdef123456 2",
        "frigör mis-abcdef123456 agent-1-2",
        "visa",
        "lista",
    ],
)
def test_no_private_goal_in_durable_inbox(prefix, body):
    unsafe = f"{prefix} session {body} Test private@example.invalid"
    assert queue_safe_mission_text(unsafe, telegram=True) == "/uppdrag session"


def test_session_and_artifact_cli(capsys):
    def run(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", *args]) == 0
        value = json.loads(capsys.readouterr().out)
        assert value["ok"], value
        return value

    def session(*args):
        return run("session", *args)

    result = session(
        "start", "--goal", "Prioritera kundservice", "--groups", "support", "--key", "session-a"
    )
    sid = result["id"]
    mid = result["turns"][0]["mission_id"]
    assert session("show", sid) == result and session("list")["sessions"][0]["id"] == sid
    assert run("review", "show", mid)["generation"] == 0

    def note(cmd, generation, *args):
        return run("review", cmd, mid, "--version", "1", "--generation", str(generation), *args)

    thread = note(
        "comment",
        0,
        "--agent",
        "agent-1-1",
        "--field",
        "proposal",
        "--start",
        "0",
        "--end",
        "3",
        "--text",
        "Förtydliga början.",
    )["threads"][0]
    assert len(thread["quote"]) == 3
    target = ["--thread", thread["id"]]
    reply = note("reply", 1, *target, "--text", "Ange vem som är ansvarig.")["threads"][0][
        "messages"
    ][-1]
    assert note("resolve", 2, *target)["threads"][0]["resolved"]
    assert not note("reopen", 3, *target)["threads"][0]["resolved"]
    updated = note("revise", 4, *target, "--message", reply["id"])
    assert updated["artifacts"][-1]["version"] == 2
    assert "Förtydliga början." not in json.dumps(updated, ensure_ascii=False)
    second = session("send", sid, "--revision", "2", "--goal", "Följ upp förslaget")
    assert len(second["turns"]) == 2 and second["revision"] == 3
    fork = session("fork", sid, "--revision", "3", "--goal", "Pröva alternativ", "--enqueue")
    assert session("wait", fork["id"])["status"] == "completed"
    child = session("spawn", mid, "--agent", "agent-1-1", "--goal", "Gör en separat bedömning")
    assert child["origin"]["mission_id"] == mid
    assert session("archive", sid, "--revision", "3")["archived"]
    assert not session("reopen", sid, "--revision", "4")["archived"]


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_solo_direct_answer_in_chat(tmp_path, channel):
    svc = SessionService(background=False)
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    bot.channel = channel
    msg = "/uppdrag session agent Granska kundservice"
    assert queue_safe_mission_text(msg) == msg
    assert queue_safe_mission_text(msg + " test@example.org") == "/uppdrag session"
    reply = bot.handle(101, msg).text
    mid = re.search("mis-[a-f0-9]{12}", reply)[0]
    sid = re.search("ses-[a-f0-9]{12}", reply)[0]
    svc.wait(mid, actor="jonatan", timeout=10)
    assert "Direktsvar" in bot.handle(101, f"/uppdrag session visa {sid}").text
    assert "Direktsvar" in bot.handle(101, f"/uppdrag status {mid}").text


def test_solo_cli(capsys):
    assert (
        main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "ops",
                "missions",
                "session",
                "start",
                "--solo",
                "--goal",
                "Granska kundservice",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert (
        result["solo"]
        and result["turns"][0]["response"]
        and result["turns"][0]["artifact_version"] is None
    )
