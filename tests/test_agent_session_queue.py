"""Durable follow-ups across foreground, background and authenticated messaging clients."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.mission_handlers import queue_safe_mission_text
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cli import main
from ecom_ops.orchestration import MissionError, sessions
from ecom_ops.orchestration.sessions import SessionService
from test_agent_sessions import FIRST, OWNER, _mid
from test_agent_sessions import svc as svc
from test_dashboard_agent_sessions import _finish, _post_data, _start, _thread
from test_dashboard_missions import VIEWER
from test_dashboard_missions import client as client

GOALS = ["Kontrollera leveranser", "Prioritera återbetalningar", "Sammanfatta arbetet"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")


def _queue(svc, s, goal):
    return svc.queue_message(s["id"], "queue", **OWNER, expected_revision=s["revision"], goal=goal)


def test_fifo_reorder_edit_remove_and_restart(svc):
    s = svc.create_session(**OWNER, **FIRST)
    sid = s["id"]
    for goal in GOALS:
        s = _queue(svc, s, goal)
    assert len(s["turns"]) == 1 and len(s["pending"]) == 3
    a, b, c = s["pending"]
    s = svc.queue_message(sid, "prioritize", **OWNER, expected_revision=4, message_id=c["id"])
    s = svc.queue_message(sid, "unqueue", **OWNER, expected_revision=5, message_id=b["id"])
    s = svc.queue_message(
        sid,
        "edit_queue",
        **OWNER,
        expected_revision=6,
        message_id=a["id"],
        goal="Följ upp lösta frågor",
    )
    assert [q["id"] for q in s["pending"]] == [c["id"], a["id"]]
    result = SessionService(svc.base, background=False).wait_session(sid, **OWNER, timeout=45)
    assert result["revision"] == 9
    assert [t["goal"] for t in result["turns"]] == [
        FIRST["goal"],
        GOALS[2],
        "Följ upp lösta frågor",
    ]
    assert all(t["status"] == "completed" for t in result["turns"])
    assert [t["queue_id"] for t in result["turns"]] == [None, c["id"], a["id"]]
    assert not result["pending"] and "send" in result["available_actions"]
    with svc.store.connect() as db:
        latest = svc.store.load(db, _mid(result))
        assert latest["_history"][-1]["goal"] == GOALS[2]


def test_atomic_promotion_continues_after_cancel_only_with_explicit_resume(svc):
    s = svc.create_session(**OWNER, **FIRST)
    sid, mid = s["id"], _mid(s)
    s = _queue(svc, s, GOALS[0])
    svc.control(mid, "cancel", **OWNER)
    held = svc.wait_session(sid, **OWNER)
    assert held["pending"] and held["status"] == "cancelled"
    assert "resume_queue" in held["available_actions"]
    assert "send" not in held["available_actions"]
    with pytest.raises(MissionError):
        svc.manage(sid, "archive", **OWNER, expected_revision=held["revision"])
    resumed = svc.queue_message(sid, "resume_queue", **OWNER, expected_revision=held["revision"])
    assert _mid(resumed) != mid and not resumed["pending"]
    result = svc.wait_session(sid, **OWNER)
    assert result["status"] == "completed" and len(result["turns"]) == 2


def test_replayed_requests_and_two_workers_cannot_duplicate_messages(svc):
    s = svc.create_session(**OWNER, **FIRST)

    def queue(_):
        return svc.queue_message(
            s["id"],
            "queue",
            **OWNER,
            expected_revision=1,
            goal=GOALS[0],
            idempotency_key="replayed-follow-up",
        )

    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(queue, range(2)))
    assert a["pending"] == b["pending"] and len(a["pending"]) == 1
    with pytest.raises(MissionError):
        _queue(svc, s, "Dubbel fråga")
    with pytest.raises(MissionError):
        svc.queue_message(
            s["id"],
            "queue",
            **OWNER,
            expected_revision=1,
            goal=GOALS[1],
            idempotency_key="replayed-follow-up",
        )
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: svc.wait(_mid(s), **OWNER, timeout=30), range(2)))
    next_turn = svc.session(s["id"], **OWNER)
    assert not next_turn["pending"] and len(next_turn["turns"]) == 2
    assert next_turn["turns"][-1]["status"] == "queued"
    assert queue(0)["turns"] == next_turn["turns"]


def test_queue_bounds_permissions_and_resumption_while_disabled(svc, monkeypatch):
    s = svc.create_session(**OWNER, **FIRST, solo=True)
    for i in range(5):
        s = _queue(svc, s, f"Deluppgift nummer {i}")
    with pytest.raises(MissionError):
        _queue(svc, s, GOALS[0])
    with pytest.raises(MissionError):
        svc.queue_message(
            s["id"],
            "unqueue",
            actor="oscar",
            expected_revision=s["revision"],
            message_id=s["pending"][0]["id"],
        )
    with pytest.raises(MissionError):
        svc.queue_message(
            s["id"],
            "edit_queue",
            **OWNER,
            expected_revision=s["revision"],
            message_id=s["pending"][0]["id"],
            goal="Följ upp a@example.invalid",
        )
    svc.control(_mid(s), "cancel", **OWNER)
    s = svc.session(s["id"], **OWNER)
    monkeypatch.setattr(sessions, "source_authorized", lambda _: False)
    with pytest.raises(MissionError):
        svc.queue_message(s["id"], "resume_queue", **OWNER, expected_revision=s["revision"])
    # The owner can still remove a prompt without authorizing any model.
    s = svc.queue_message(
        s["id"],
        "unqueue",
        **OWNER,
        expected_revision=s["revision"],
        message_id=s["pending"][0]["id"],
    )
    assert len(s["pending"]) == 4
    monkeypatch.setattr(sessions, "_MAX_TURNS", 5)
    assert "queue" not in s["available_actions"]


def test_pausing_blocks_promotion_and_completed_form_race_is_safe(svc):
    s = svc.create_session(**OWNER, **FIRST)
    svc.control(_mid(s), "pause", **OWNER)
    s = _queue(svc, svc.session(s["id"], **OWNER), GOALS[0])
    held = svc.wait_session(s["id"], **OWNER)
    assert len(held["pending"]) == 1 and held["status"] == "paused"
    svc.control(_mid(s), "resume", **OWNER)
    done = svc.wait_session(s["id"], **OWNER, timeout=35)
    assert len(done["turns"]) == 2 and done["status"] == "completed"
    immediate = _queue(svc, done, GOALS[1])
    assert immediate["status"] == "queued" and not immediate["pending"]
    assert immediate["turns"][-1]["goal"] == GOALS[1]


def test_queue_ui_tickets_and_owner(client):
    path = _start(client)
    post = path + "/queue"
    fields = _post_data(client.get(path, auth=VIEWER), post)
    options = fields | {"goal": GOALS[0]}
    assert client.post(post, auth=VIEWER, data=options | dict(team="1")).status_code == 400
    for _ in range(2):
        assert client.post(post, auth=VIEWER, data=options).status_code == 303
    s = _thread(path)
    assert len(s["pending"]) == 1
    page = client.get(path, auth=VIEWER)
    assert "Följdfrågor i kö" in page.get_data(as_text=True)
    edit = path + "/edit_queue"
    fields = _post_data(page, edit)
    assert client.post(edit, auth=VIEWER, data=fields | dict(goal=GOALS[1])).status_code == 303
    assert _finish(path)["status"] == "completed"
    assert _thread(path)["turns"][-1]["goal"] == GOALS[1]


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_scoped_chat_queue(tmp_path, channel):
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    bot.channel = channel

    def ask(value, peer=712):
        command = "/uppdrag session " + value
        assert queue_safe_mission_text(command, telegram=channel == "telegram") == command
        return bot.handle(peer, command).text

    sid = re.search("ses-[a-f0-9]{12}", ask("start Planera kundservice"))[0]
    queued = ask(f"köa {sid} 1 {GOALS[0]}")
    qid = re.search("q-[a-f0-9]{12}", queued)[0]
    assert qid not in ask(f"visa {sid}", 713)
    assert GOALS[1] in ask(f"ändra {sid} 2 {qid} {GOALS[1]}")
    assert qid not in ask(f"stryk {sid} 3 {qid}")
    unsafe = f"/uppdrag session köa {sid} 4 Svara a@example.org"
    assert "example.org" not in queue_safe_mission_text(unsafe, telegram=channel == "telegram")


def test_foreground_cli_drains_existing_queue(capsys):
    def run(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", "session", *args]) == 0
        return json.loads(capsys.readouterr().out)

    sid = run("start", "--groups", "support", "--goal", FIRST["goal"], "--enqueue")["id"]
    queued = run("queue", sid, "--revision", "1", "--goal", GOALS[0])
    assert queued["pending"][0]["goal"] == GOALS[0]
    result = run("wait", sid)
    assert [t["goal"] for t in result["turns"]] == [FIRST["goal"], GOALS[0]]
    assert result["status"] == "completed" and not result["pending"]
