"""Versioned, operator-selected review of results from child sessions."""

from __future__ import annotations

import json
import re

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.mission_handlers import queue_safe_mission_text
from ecom_ops.bot.store import ConversationStore
from ecom_ops.orchestration import MissionError, artifact_review
from ecom_ops.orchestration.handoffs import validate
from ecom_ops.orchestration.sessions import SessionService
from test_agent_sessions import FIRST, OWNER, _finish, _mid
from test_agent_sessions import svc as svc
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_agent_sessions import _post_data, _start
from test_dashboard_missions import VIEWER
from test_dashboard_missions import client as client
from test_team_runtime import routed as routed

GOAL = "Jämför förslagen och kontrollera uppgifterna på nytt."
BOTH = dict(groups=["support", "marketing"], goal="Granska kundservice och kampanjer")


def _fork(svc, s):
    return svc.fork_session(s["id"], **OWNER, expected_revision=s["revision"], goal=FIRST["goal"])


def test_parent_selects_reviewed_children_and_reads_every_area_again(svc, routed):
    s = svc.create_session(**OWNER, **BOTH)
    first = _finish(svc, s)
    children = []
    for agent in first["tasks"]:
        if agent.get("role") != "specialist":
            continue
        child = svc.create_session(
            **OWNER, mission_id=first["id"], agent_id=agent["id"], goal="Föreslå ett nästa steg."
        )
        children.append(child["id"])
        pending = svc.session(s["id"], **OWNER)["children"]
        assert child["id"] in {c["id"] for c in pending if "reference" not in c}
        _finish(svc, child)
    assert len(children) == 2
    parent = svc.session(s["id"], **OWNER)
    refs = [c["reference"] for c in parent["children"]]
    assert len(refs) == 2 and len(parent["turns"]) == 1
    assert "children" not in svc.session(children[0], **OWNER)
    routed.calls.clear()
    request = dict(**OWNER, goal=GOAL, expected_revision=1, collect=refs, idempotency_key="collect")
    new = svc.send(s["id"], **request)
    assert svc.send(s["id"], **request) == new
    with pytest.raises(MissionError):
        svc.send(s["id"], **(request | dict(collect=refs[:1])))
    row = _finish(svc, new)
    assert {s["id"] for s in row["handoffs"]} == set(children)
    assert set(row["artifacts"][-1]["evidence"]) == {"support", "marketing"}
    assert row["handoffs"] == new["turns"][-1]["handoffs"]
    assert "_proposals" not in row and "peer_proposals" not in row
    roles = set()
    for role, ctx, _ in routed.calls:
        roles.add(role)
        assert not any(child in json.dumps(ctx) for child in children)
        items = [item for group in ctx["peer_proposals"] for item in group["items"]]
        assert all(set(item) == {"area", "title", "proposal", "verify"} for item in items)
        if role == "specialist":
            assert len(items) == 1 and items[0]["area"] in ctx["assigned"]
        else:
            assert len(items) == 2
    assert roles == {"planner", "specialist", "reviewer", "synthesizer"}


def test_only_current_reviewed_versions_of_direct_children_can_be_selected(svc):
    parent = svc.create_session(**OWNER, **FIRST)
    _finish(svc, parent)
    child = _fork(svc, parent)
    child_row = _finish(svc, child)
    ref = svc.session(parent["id"], **OWNER)["children"][0]["reference"]
    assert ref == child["id"] + ":r1:v1"
    next_child = _fork(svc, child)
    _finish(svc, next_child)
    other = svc.create_session(**OWNER, **FIRST)
    _finish(svc, other)
    options = dict(**OWNER, expected_revision=1, goal=GOAL)
    for wrong in (
        ref[:-1] + "2",
        ref.replace(":r1", ":r2"),
        next_child["id"] + ":r1:v1",
        other["id"] + ":r1:v1",
    ):
        with pytest.raises(MissionError):
            svc.send(parent["id"], **options, collect=[wrong])
    with pytest.raises(MissionError):
        svc.send(other["id"], **options, collect=[ref])
    # Comments are private even when the version is selected.
    target = child_row["artifacts"][0]["items"][0]["agent_id"]
    artifact_review.update(
        svc,
        _mid(child),
        "comment",
        **OWNER,
        version=1,
        generation=0,
        agent_id=target,
        field="title",
        text="Privat kommentar om rubriken",
    )
    restarted = SessionService(svc.base, background=False)
    collected = restarted.send(parent["id"], **options, collect=[ref])
    with svc.store.connect() as db:
        data = json.dumps(svc.store.load(db, _mid(collected)))
        assert "Privat kommentar" not in data and "threads" not in data
    _finish(svc, collected)
    svc.manage(child["id"], "archive", **OWNER, expected_revision=1)
    assert "children" not in svc.session(parent["id"], **OWNER)
    reopened = svc.manage(child["id"], "reopen", **OWNER, expected_revision=2)
    assert reopened["revision"] == 3
    with pytest.raises(MissionError):
        svc.send(parent["id"], **(options | dict(expected_revision=2)), collect=[ref])
    assert len(svc.session(parent["id"], **OWNER)["turns"]) == 2


def test_unreviewed_work_is_visible_but_cannot_be_collected(svc):
    s = svc.create_session(**OWNER, **FIRST, solo=True)
    _finish(svc, s)
    child = svc.fork_session(s["id"], **OWNER, expected_revision=1, goal="Granska kundservice")
    row = _finish(svc, child)
    assert row["response"]
    parent = svc.session(s["id"], **OWNER)
    assert parent["children"][0]["status"] == "completed"
    assert "reference" not in parent["children"][0]
    with pytest.raises(MissionError):
        svc.send(s["id"], **OWNER, expected_revision=1, goal=GOAL, collect=[child["id"] + ":r1:v1"])


def test_reference_parser_rejects_duplicate_children_more_than_four_and_non_id_input():
    ref = "ses-aaaaaaaaaaaa:r1:v1"
    for value in (
        ref,
        [],
        [None],
        [ref, ref],
        [ref, ref[:-1] + "2"],
        ["bad"],
        [ref + ":credential"],
        [f"ses-{i:012x}:r2:v1" for i in range(5)],
    ):
        with pytest.raises(MissionError):
            validate(value)


def test_dashboard_links_to_versions_and_collects_once(client):
    path = _start(client, VIEWER, **BOTH)
    finish_ui(path, VIEWER)
    ticket = _post_data(client.get(path, auth=VIEWER), path + "/fork")
    fork = client.post(path + "/fork", auth=VIEWER, data=ticket | dict(goal=GOAL)).location
    progress = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert fork in progress and "data-poll-url=" in progress
    finish_ui(fork, VIEWER)
    page = client.get(path, auth=VIEWER)
    text = page.get_data(as_text=True)
    reference = re.search(r'name="collect" value="([^"]+)"', text)[1]
    assert "Undersessioner" in text and reference == fork.split("/")[-1] + ":r1:v1"
    data = _post_data(page, path + "/send") | dict(goal=GOAL, collect=reference)
    assert client.post(path + "/send", auth=VIEWER, data=data).status_code == 303
    row = finish_ui(path, VIEWER)
    assert row["handoffs"][0]["id"] in reference
    assert "Förslag som ingår" in client.get(path, auth=VIEWER).get_data(as_text=True)


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_scoped_chat_handoff_requires_original_chat_and_filters_goal(
    channel, tmp_path, monkeypatch
):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    service = SessionService(background=False)
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    bot.channel = channel

    def ask(cmd):
        return bot.handle(101, "/uppdrag session " + cmd).text

    def complete(text):
        mid = re.search(r"/uppdrag status (mis-[a-f0-9]{12})", text)[1]
        result = service.wait(mid, actor="jonatan", timeout=10)
        assert result["status"] == "completed"
        return result

    first = complete(ask("start Planera kundservice"))
    sid = first["session_id"]
    child = complete(ask(f"variant {sid} 1 Förbättra kundservice"))
    ref = child["session_id"] + ":r1:v1"
    assert ref in ask("visa " + sid)
    assert ref not in bot.handle(102, "/uppdrag session visa " + sid).text
    args = f"hämta {sid} 1 {ref} "
    invalid = "/uppdrag session " + args + "Kontakta anna@example.invalid"
    assert queue_safe_mission_text(invalid, telegram=channel == "telegram") == "/uppdrag session"
    row = complete(ask(args + GOAL))
    assert row["handoffs"][0]["id"] == child["session_id"]


def test_collect_cli(capsys):
    from ecom_ops.cli import main

    def run(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", "session", *args]) == 0
        return json.loads(capsys.readouterr().out)

    s = run("start", "--goal", FIRST["goal"], "--groups", "support")
    sid = s["id"]
    child = run("fork", sid, "--revision", "1", "--goal", GOAL)
    ref = run("show", sid)["children"][0]["reference"]
    turn = run("send", sid, "--revision", "1", "--goal", GOAL, "--collect", ref)
    assert turn["ok"] and turn["turns"][-1]["handoffs"][0]["id"] == child["id"]


def _waiting(svc, parent, children):
    selected = svc.session(parent["id"], **OWNER)["children"]
    refs = {c["id"]: c.get("wait_reference") or c.get("reference") for c in selected}
    args = dict(
        **OWNER,
        goal=GOAL,
        expected_revision=parent["revision"],
        collect=[refs[item["id"]] for item in children],
        idempotency_key="await-" + parent["id"],
    )
    pending = svc.send(parent["id"], **args)
    assert svc.send(parent["id"], **args) == pending
    assert pending["status"] == "waiting" and len(pending["turns"]) == 1
    assert set(pending["available_actions"]) == {"unqueue", "edit_queue"}
    assert "collect" not in pending["pending"][0]
    return pending, args


def test_two_children_finish_concurrently_and_parent_runs_once_after_restart(svc):
    from concurrent.futures import ThreadPoolExecutor

    parent = svc.create_session(**OWNER, **FIRST)
    _finish(svc, parent)
    children = [_fork(svc, parent), _fork(svc, parent)]
    pending, args = _waiting(svc, parent, children)
    assert pending["awaiting"]["mission_ids"] == list(map(_mid, children))
    assert pending["revision"] == 2
    new_service = SessionService(svc.base, background=False)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda child: _finish(new_service, child), reversed(children)))
    active = new_service.session(parent["id"], **OWNER)
    assert active["status"] == "queued" and not active["pending"]
    assert "awaiting" not in active and len(active["turns"]) == 2
    assert active["turns"][-1]["queue_id"] == pending["pending"][0]["id"]
    row = _finish(new_service, active)
    assert [s["mission_id"] for s in row["handoffs"]] == list(map(_mid, children))
    assert row["artifacts"][-1]["current"]
    replay = svc.send(parent["id"], **args)
    assert replay["revision"] == 3 and len(replay["turns"]) == 2


def test_foreground_wait_drives_selected_children_but_not_siblings(svc):
    parent = svc.create_session(**OWNER, **FIRST)
    first = _finish(svc, parent)
    fork = _fork(svc, parent)
    _finish(svc, fork)
    ignored = _fork(svc, parent)
    agent = next(t for t in first["tasks"] if t.get("role") == "specialist")
    detached = svc.create_session(
        **OWNER, goal=FIRST["goal"], mission_id=first["id"], agent_id=agent["id"]
    )
    pending, _ = _waiting(svc, parent, [detached, fork])
    assert pending["awaiting"] == dict(total=2, mission_ids=[_mid(detached)], state="waiting")
    assert svc.wait_session(parent["id"], **OWNER, timeout=0) == pending
    ready = SessionService(svc.base, background=False).wait_session(
        parent["id"], **OWNER, timeout=25
    )
    assert ready["status"] == "completed" and not ready["pending"]
    assert [r["id"] for r in ready["turns"][-1]["handoffs"]] == [detached["id"], fork["id"]]
    assert svc.session(ignored["id"], **OWNER)["status"] == "queued"


@pytest.mark.parametrize("event", ["cancel", "steer", "unreviewed", "replaced"])
def test_failed_or_changed_child_never_starts_an_unrequested_turn(svc, event):
    parent = svc.create_session(**OWNER, **FIRST, solo=event == "unreviewed")
    _finish(svc, parent)
    child = svc.fork_session(parent["id"], **OWNER, expected_revision=1, goal="Granska kundservice")
    other = _fork(svc, parent)
    if event == "replaced":
        _finish(svc, other)
    pending, _ = _waiting(svc, parent, [child, other])
    if event == "cancel":
        svc.control(_mid(child), "cancel", **OWNER)
    elif event == "steer":
        svc.control(_mid(child), "steer", goal=GOAL, **OWNER)
        _finish(svc, child)
    elif event == "unreviewed":
        assert _finish(svc, child)["response"]
    else:
        replacement = svc.send(other["id"], **OWNER, expected_revision=1, goal=GOAL)
        _finish(svc, replacement)
        _finish(svc, child)
    stopped = svc.wait_session(parent["id"], **OWNER, timeout=1)
    assert stopped["status"] == "action_required"
    assert stopped["awaiting"]["state"] == "blocked" and stopped["awaiting"]["mission_ids"] == []
    assert len(stopped["turns"]) == 1
    assert "resume_queue" not in stopped["available_actions"]
    with pytest.raises(MissionError):
        svc.queue_message(parent["id"], "resume_queue", **OWNER, expected_revision=2)
    restored = svc.queue_message(
        parent["id"],
        "unqueue",
        **OWNER,
        expected_revision=2,
        message_id=pending["pending"][0]["id"],
    )
    assert restored["status"] == "completed" and not restored["pending"]
    assert "send" in restored["available_actions"]


def test_cancel_wait_preserves_child_and_manual_resume_cannot_skip_dependencies(svc):
    parent = svc.create_session(**OWNER, **FIRST)
    _finish(svc, parent)
    child = _fork(svc, parent)
    pending, _ = _waiting(svc, parent, [child])
    with pytest.raises(MissionError):
        svc.queue_message(parent["id"], "resume_queue", **OWNER, expected_revision=2)
    assert svc.session(parent["id"], **OWNER) == pending
    svc.queue_message(
        parent["id"],
        "unqueue",
        **OWNER,
        expected_revision=2,
        message_id=pending["pending"][0]["id"],
    )
    assert _finish(svc, child)["status"] == "completed"
    assert len(svc.session(parent["id"], **OWNER)["turns"]) == 1


def test_completed_run_reference_stays_valid_across_the_submit_race(svc):
    parent = svc.create_session(**OWNER, **FIRST)
    _finish(svc, parent)
    child = _fork(svc, parent)
    ref = svc.session(parent["id"], **OWNER)["children"][0]["wait_reference"]
    assert ref == child["id"] + ":r1:" + _mid(child)
    _finish(svc, child)
    with pytest.raises(MissionError):
        svc.send(parent["id"], **OWNER, expected_revision=1, goal=GOAL, collect=[ref[:-2] + "zz"])
    new = svc.send(parent["id"], **OWNER, expected_revision=1, goal=GOAL, collect=[ref])
    assert new["status"] == "queued" and new["turns"][-1]["handoffs"][0]["version"] == 1


def test_dashboard_can_wait_for_a_child_without_polling_from_a_worker(client):
    path = _start(client, VIEWER, **BOTH)
    finish_ui(path)
    ticket = _post_data(client.get(path, auth=VIEWER), path + "/fork")
    child = client.post(path + "/fork", auth=VIEWER, data=ticket | dict(goal=GOAL)).location
    page = client.get(path, auth=VIEWER)
    ref = re.search(r'name="collect" value="([^"]+)"', page.get_data(as_text=True))[1]
    assert ":r1:mis-" in ref
    data = _post_data(page, path + "/send") | dict(goal=GOAL, collect=ref)
    assert client.post(path + "/send", auth=VIEWER, data=data).status_code == 303
    text = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert "Väntar på 1 av 1 förslag" in text and "data-poll-url" in text
    assert "/resume_queue" not in text
    finish_ui(child)
    row = finish_ui(path)
    assert row["handoffs"][0]["id"] in ref and row["queue_id"]


def test_ready_but_busy_parent_requires_explicit_resume_and_keeps_edited_objective(
    svc, monkeypatch
):
    parent = svc.create_session(**OWNER, **FIRST)
    _finish(svc, parent)
    child = _fork(svc, parent)
    pending, _ = _waiting(svc, parent, [child])
    question = pending["pending"][0]["id"]
    changed = "Sammanfatta förslaget och prioritera nästa steg."
    svc.queue_message(
        parent["id"], "edit_queue", **OWNER, expected_revision=2, goal=changed, message_id=question
    )

    def full(*_args):
        raise MissionError("Fullt")

    with monkeypatch.context() as context:
        context.setattr(type(svc.store), "check_capacity", staticmethod(full))
        _finish(svc, child)
    ready = svc.session(parent["id"], **OWNER)
    assert ready["status"] == "action_required" and ready["awaiting"]["state"] == "ready"
    assert "resume_queue" in ready["available_actions"]
    started = svc.queue_message(parent["id"], "resume_queue", **OWNER, expected_revision=3)
    result = _finish(svc, started)
    assert result["goal"] == changed and result["queue_id"] == question
    assert result["handoffs"][0]["id"] == child["id"]


def test_pending_selection_rechecks_other_child_access_and_stays_private(svc, monkeypatch):
    from ecom_ops.orchestration import handoffs

    parent = svc.create_session(**OWNER, **FIRST)
    _finish(svc, parent)
    first, last = _fork(svc, parent), _fork(svc, parent)
    _finish(svc, first)
    _waiting(svc, parent, [first, last])
    original = handoffs.source_authorized
    monkeypatch.setattr(
        handoffs, "source_authorized", lambda row: row["id"] != first["id"] and original(row)
    )
    _finish(svc, last)
    stopped = svc.session(parent["id"], **OWNER)
    assert stopped["awaiting"]["state"] == "blocked" and len(stopped["turns"]) == 1
    assert first["id"] not in json.dumps(stopped) and _mid(first) not in json.dumps(stopped)
    with pytest.raises(MissionError):
        svc.queue_message(parent["id"], "resume_queue", **OWNER, expected_revision=2)


def test_cli_may_wait_for_a_running_fork_and_reports_the_promoted_question(capsys, monkeypatch):
    from ecom_ops.cli import main

    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")

    def run(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", "session", *args]) == 0
        return json.loads(capsys.readouterr().out)

    parent = run("start", "--goal", FIRST["goal"], "--groups", "support")
    sid = parent["id"]
    child = run("fork", sid, "--revision", "1", "--goal", GOAL, "--enqueue")
    ref = run("show", sid)["children"][0]["wait_reference"]
    assert _mid(child) in ref
    final = run("send", sid, "--revision", "1", "--goal", GOAL, "--collect", ref)
    assert final["status"] == "completed" and not final["pending"]
    assert final["turns"][-1]["queue_id"] and final["turns"][-1]["handoffs"][0]["id"] == child["id"]
