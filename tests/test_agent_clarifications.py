"""Agent questions pause only the work that needs the operator's answer."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.mission_handlers import queue_safe_mission_text
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cli import main
from ecom_ops.orchestration import MissionError, protocol, turns, worker
from ecom_ops.orchestration.sessions import SessionService
from ecom_ops.orchestration.state import MAX_AGE
from test_agent_browser_check import needs_browser
from test_agent_sessions import OWNER, _mid
from test_agent_sessions import svc as svc
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_agent_sessions import _post_data, _start, _thread
from test_dashboard_missions import ADMIN as AUTH
from test_dashboard_missions import DASH, VIEWER
from test_dashboard_missions import client as client

ASK = dict(goal="Fråga mig om kundservice innan du planerar.", groups=["support"], interactive=True)
PREFERENCE = "Prioritera återkoppling på returer"


def _open(service, **changes):
    s = service.create_session(**OWNER, **(ASK | changes))
    result = service.wait_session(s["id"], **OWNER, timeout=10)
    assert result["status"] == "paused" and "answer" in result["available_actions"]
    item = result["turns"][0]["questions"][0]
    assert item["open"] and item["answer"] is None
    return result, dict(
        **OWNER, expected_revision=result["revision"], question_id=item["id"], text=PREFERENCE
    )


@pytest.mark.parametrize("solo", [False, True])
def test_operator_answer_survives_restart_and_resumes_exact_task_once(svc, monkeypatch, solo):
    s, opt = _open(svc, solo=solo)
    mid = _mid(s)
    row = svc.get(mid, **OWNER)
    assert row["available_actions"] == ["cancel"] and row["needs_answer"]
    assert row["collaboration"]["calls"] == 1
    assert svc.store.claim("mock", mid) is None
    assert not svc.store.has_work("mock", mid)
    for action, changes in [("resume", {}), ("steer", dict(goal="Välj ett nytt mål"))]:
        with pytest.raises(MissionError):
            svc.control(mid, action, **OWNER, **changes)
    after = SessionService(svc.base, background=False)
    prompt_views = []
    simulate = turns.simulate

    def observe(role, view):
        prompt_views.append((role, view))
        return simulate(role, view)

    monkeypatch.setattr(turns, "simulate", observe)
    opt["idempotency_key"] = "answer-once"
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: after.answer(s["id"], **opt), range(2)))
    assert all(v["revision"] == 2 for v in results)
    with pytest.raises(MissionError):
        after.answer(s["id"], **(opt | dict(text="Något annat")))
    finished = after.wait_session(s["id"], **OWNER, timeout=15)
    assert finished["status"] == "completed"
    assert len(finished["turns"]) == 1 and _mid(finished) == mid
    answered = finished["turns"][0]["questions"][0]
    assert not answered["open"] and answered["answer"] == PREFERENCE
    assert "answer" not in finished["available_actions"]
    assert all(
        v["clarifications"] == [dict(question=answered["question"], answer=PREFERENCE)]
        for _, v in prompt_views
    )
    assert not any(v.get("can_clarify") for role, v in prompt_views if role == "planner")
    assert after.get(mid, **OWNER)["collaboration"]["calls"] == len(prompt_views) + 1
    assert after.answer(s["id"], **opt)["revision"] == 2
    with pytest.raises(MissionError):
        after.answer(s["id"], **(opt | dict(idempotency_key="fresh", expected_revision=2)))


def test_one_specialist_can_ask_while_its_sibling_finishes(svc, monkeypatch):
    simulate = turns.simulate
    seen = []

    def consult(role, view):
        if role == "specialist" and view.get("can_clarify") and "support" in view["missing"]:
            return dict(
                action="clarify", question="Vilken kundserviceuppgift är viktigast?", choices=[]
            )
        seen.append((role, view))
        return simulate(role, view)

    monkeypatch.setattr(turns, "simulate", consult)
    s, opt = _open(svc, goal="Jämför support och marknadsföring", groups=["support", "marketing"])
    row = svc.get(_mid(s), **OWNER)
    agents = [t for t in row["tasks"] if t.get("role") == "specialist"]
    assert {t["status"] for t in agents} == {"succeeded", "pending"}
    assert agents[0]["id"] != agents[1]["id"]
    assert any(t["id"] == "marketing" and t["status"] == "succeeded" for t in row["tasks"])
    assert not any("clarifications" in v for _, v in seen)
    svc.answer(s["id"], **opt)
    finished = svc.wait_session(s["id"], **OWNER, timeout=15)
    assert finished["status"] == "completed"
    assert {r for r, v in seen if "clarifications" in v} == {
        "specialist",
        "reviewer",
        "synthesizer",
    }
    assert all("clarifications" not in v for _, v in seen if "marketing" in v.get("missing", []))


def test_cancel_expiry_wrong_actor_and_outdated_revision_never_accept_answers(svc):
    s, opt = _open(svc)
    for changed in [
        dict(actor="oscar"),
        dict(expected_revision=99),
        dict(question_id="ask-000000000000"),
        dict(text="mail@example.com"),
        dict(text="Lösenord till sajten"),
        dict(text="ny\nrad"),
        dict(text="https://invalid.test"),
        dict(text="x" * 241),
        dict(question_id="q-aaaaaaaaaaaa"),
    ]:
        with pytest.raises(MissionError):
            svc.answer(s["id"], **(opt | changed))
    assert svc.session(s["id"], **OWNER)["revision"] == 1
    svc.control(_mid(s), "cancel", **OWNER)
    with pytest.raises(MissionError):
        svc.answer(s["id"], **(opt | dict(expected_revision=2)))
    s, opt = _open(svc)
    with svc.store.connect(write=True) as db:
        row = svc.store.load(db, _mid(s))
        row["created"] = time.time() - MAX_AGE - 1
        svc.store.save(db, row)
    with pytest.raises(MissionError):
        svc.answer(s["id"], **opt)
    assert "answer" not in svc.session(s["id"], **OWNER)["available_actions"]


def test_manual_pause_is_not_overridden_by_an_answer(svc):
    s = svc.create_session(**OWNER, **ASK)
    claim = svc.store.claim("mock", _mid(s))
    svc.control(_mid(s), "pause", **OWNER)
    worker._run(svc.store, *claim)
    stopped = svc.session(s["id"], **OWNER)
    q = stopped["turns"][-1]["questions"][0]
    reply = svc.answer(
        s["id"],
        **OWNER,
        expected_revision=stopped["revision"],
        text=PREFERENCE,
        question_id=q["id"],
    )
    assert reply["status"] == "paused" and "answer" not in reply["available_actions"]
    svc.control(_mid(s), "resume", **OWNER)
    assert svc.wait_session(s["id"], **OWNER, timeout=10)["status"] == "completed"


def test_invalid_or_unrequested_model_questions_cannot_change_the_graph():
    base = dict(
        action="clarify", question="Vad vill du jämföra?", choices=["Försäljning", "Leveranstider"]
    )
    for changed in [
        dict(choices=["en sak"]),
        dict(choices=["en sak", "En sak"]),
        dict(question="Ange ditt lösenord"),
        dict(question="a@b.se"),
        dict(choices=["Hemligt", "Api-nyckel"]),
        dict(tool="run"),
        dict(choices=["abc"] * 4),
        dict(choices=None),
    ]:
        with pytest.raises(ValueError):
            protocol.validate("planner", {"can_clarify": True}, json.dumps(base | changed))
    for role, context in [("planner", {}), ("reviewer", {"can_clarify": True}), ("specialist", {})]:
        with pytest.raises(ValueError):
            protocol.validate(role, context, json.dumps(base))


def test_cli_answer_continues_the_same_ambiguous_request(svc, capsys):
    def run(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", "session", *args]) == 0
        return json.loads(capsys.readouterr().out)

    s = run("start", "--solo", "--interactive", "--goal", "Hjälp mig att välja")
    assert s["status"] == "paused"
    q = s["turns"][0]["questions"][0]
    assert q["choices"] == []
    reply = run(
        "answer",
        s["id"],
        "--revision",
        str(s["revision"]),
        "--question",
        q["id"],
        "--text",
        "Kundservice",
    )
    assert reply["status"] == "completed" and reply["turns"][0]["response"]


def test_signed_dashboard_answers_bind_actor_session_and_specific_question(client):
    path = _start(client, VIEWER, groups=["support"], goal=ASK["goal"], interactive="1")
    assert finish_ui(path)["status"] == "paused"
    endpoint = path + "/answer"
    page = client.get(path, auth=VIEWER)
    assert "Väntar på ditt svar" in page.get_data(as_text=True)
    fields = _post_data(page, endpoint) | dict(text=PREFERENCE)
    assert client.post(endpoint, auth=AUTH, data=fields).status_code == 403
    assert (
        client.post(
            endpoint, auth=VIEWER, data=fields | dict(question_id="ask-000000000000")
        ).status_code
        == 400
    )
    assert client.post(endpoint, auth=VIEWER, data=fields | dict(apply="1")).status_code == 400
    assert (
        client.post(endpoint, auth=VIEWER, data=fields | dict(text="a@example.org")).status_code
        == 303
    )
    assert "answer" in _thread(path)["available_actions"]
    for _ in range(2):
        assert client.post(endpoint, auth=VIEWER, data=fields).status_code == 303
    assert finish_ui(path)["status"] == "completed"
    done = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert PREFERENCE in done and "data-agent-answer" not in done
    assert _thread(path)["revision"] == 2


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_scoped_chat_clarification_uses_the_same_session_and_drops_private_input(tmp_path, channel):
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    bot.channel = channel
    svc = SessionService(background=False)

    def send(text, peer=411):
        command = "/uppdrag session " + text
        assert queue_safe_mission_text(command, telegram=channel == "telegram") == command
        return bot.handle(peer, command).text

    text = send("dialog " + ASK["goal"])
    sid = re.search("ses-[a-f0-9]{12}", text)[0]
    mid = re.search("mis-[a-f0-9]{12}", text)[0]
    assert svc.wait(mid, **OWNER, timeout=10)["status"] == "paused"
    pending = send("visa " + sid)
    qid = re.search("ask-[a-f0-9]{12}", pending)[0]
    assert "Kortare svarstid" in pending
    assert qid not in send("visa " + sid, 412)
    answer = f"svara {sid} 1 {qid} "
    for unsafe in ["Skriv a@example.org", "Ange lösenordet här", "https://example.org"]:
        assert (
            queue_safe_mission_text(
                "/uppdrag session " + answer + unsafe, telegram=channel == "telegram"
            )
            == "/uppdrag session"
        )
    send(answer + PREFERENCE, 412)
    assert qid in send("visa " + sid)
    assert "revision 2" in send(answer + PREFERENCE)
    assert svc.wait(mid, **OWNER, timeout=10)["status"] == "completed"
    assert qid not in send("visa " + sid)


@needs_browser
def test_chromium_suggestion_is_editable_and_submit_is_explicit(client):
    from urllib.parse import parse_qsl, urlsplit

    from playwright.sync_api import sync_playwright

    from ecom_ops.integrations.wp.cdp_browser import find_browser_binary

    path = _start(client, VIEWER, groups=["support"], goal=ASK["goal"], interactive="1")
    assert finish_ui(path)["status"] == "paused"
    script = (DASH / "static/js/missions.js").read_text(encoding="utf-8")
    submissions = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "agent.invalid":
            route.abort()
        elif url.path == path and req.method == "GET":
            page = client.get(path + ("?" + url.query if url.query else ""), auth=VIEWER)
            route.fulfill(content_type="text/html; charset=utf-8", body=page.data)
        elif url.path == "/static/js/missions.js":
            route.fulfill(content_type="application/javascript", body=script)
        elif url.path == path + "/answer" and req.method == "POST":
            form = dict(parse_qsl(req.post_data))
            result = client.post(url.path, data=form, auth=VIEWER)
            submissions.append((result.status_code, form["text"]))
            route.fulfill(content_type="text/plain", body="submitted")
        else:
            route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            chromium_sandbox=True,
            executable_path=str(find_browser_binary()),
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        try:
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(7000)
            page.route("**/*", serve)
            page.goto("https://agent.invalid" + path)
            page.get_by_role("button", name="Kortare svarstid", exact=True).press("Enter")
            editor = page.get_by_role("textbox", name="Ditt svar", exact=True)
            assert editor.input_value() == "Kortare svarstid" and submissions == []
            editor.fill(PREFERENCE)
            page.get_by_role("button", name="Skicka svar till agenten").press("Enter")
            page.wait_for_url("https://agent.invalid" + path + "/answer")
            assert submissions == [(303, PREFERENCE)]
        finally:
            browser.close()
    assert finish_ui(path)["status"] == "completed"


def test_two_questions_pause_independently_and_hold_followup_until_both_are_done(svc, monkeypatch):
    first_goal = "Jämför support och marknadsföring"
    next_goal = "Följ upp båda områdena"
    seen = []
    simulate = turns.simulate

    def ask_once(role, view):
        seen.append((role, view))
        if role == "specialist" and view["goal"] == first_goal and view.get("can_clarify"):
            area = view["missing"][0]
            return dict(action="clarify", question=f"Vilket mål gäller för {area}?", choices=[])
        return simulate(role, view)

    monkeypatch.setattr(turns, "simulate", ask_once)
    s, opt = _open(svc, goal=first_goal, groups=["support", "marketing"])
    sid = s["id"]
    first, second = s["turns"][0]["questions"]
    assert first["agent_id"] != second["agent_id"] and second["open"]
    queued = svc.queue_message(
        sid, "queue", **OWNER, goal=next_goal, expected_revision=s["revision"]
    )
    with pytest.raises(MissionError):
        svc.answer(sid, **opt)
    svc.answer(sid, **(opt | dict(expected_revision=queued["revision"])))
    half = svc.wait_session(sid, **OWNER, timeout=15)
    assert half["status"] == "paused" and len(half["pending"]) == 1
    assert [q["open"] for q in half["turns"][0]["questions"]] == [False, True]
    assert not svc.store.has_work("mock", _mid(half))
    assert (
        next(t for t in svc.get(_mid(half), **OWNER)["tasks"] if t["id"] == first["agent_id"])[
            "status"
        ]
        == "succeeded"
    )
    other = "Prioritera återkommande frågor"
    svc.answer(
        sid, **OWNER, text=other, question_id=second["id"], expected_revision=half["revision"]
    )
    done = SessionService(svc.base, background=False).wait_session(sid, **OWNER, timeout=35)
    assert [t["status"] for t in done["turns"]] == ["completed", "completed"]
    assert not done["pending"] and not done["turns"][1].get("questions")
    assert [a["answer"] for a in done["turns"][0]["questions"]] == [PREFERENCE, other]
    for role, view in seen:
        if view["goal"] == next_goal:
            assert "clarifications" not in view
        elif role == "specialist" and view.get("clarifications"):
            assert len(view["clarifications"]) == 1
            q = view["clarifications"][0]
            assert q["answer"] == (PREFERENCE if first["question"] == q["question"] else other)
        elif role in ("reviewer", "synthesizer"):
            assert {a["answer"] for a in view["clarifications"]} == {PREFERENCE, other}
