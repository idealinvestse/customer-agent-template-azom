"""Private artifact notes, anchored excerpts and explicit, conditional resubmission."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from ecom_ops.cli import main
from ecom_ops.orchestration import MissionError, MissionService, artifact_review, turns
from ecom_ops.orchestration.sessions import SessionService
from ecom_ops.rbac import ROLE_PERMISSIONS, Permission
from test_dashboard_missions import ADMIN, VIEWER, _field
from test_dashboard_missions import client as client
from test_dashboard_project_missions import GOAL, _start, _wait

OWNER = {"actor": "jonatan"}
TEAM = dict(OWNER, project=True, team=True, groups=["support", "marketing"], goal=GOAL)
TEXT = "Kontrollera detta med ansvarig före start."
REPLY = "Lägg till sista datum för återkoppling."


@pytest.fixture
def ready(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    service = MissionService(background=False)
    mid = service.start(**TEAM)["id"]
    mission = service.wait(mid, timeout=15, **OWNER)
    assert mission["status"] == "completed", mission
    return service, mid, mission


def _comment(svc, mid, **options):
    return artifact_review.update(
        svc,
        mid,
        "comment",
        **(
            dict(OWNER, version=1, generation=0, agent_id="agent-1-1", field="proposal", text=TEXT)
            | options
        ),
    )


def _change(svc, mid, action, thread, generation, **options):
    return artifact_review.update(
        svc, mid, action, version=1, thread_id=thread, generation=generation, **OWNER, **options
    )


def test_anchored_comment_is_private_and_durable_and_revision_uses_only_selected_feedback(
    ready, monkeypatch
):
    svc, mid, first = ready
    original = first["artifacts"][0]
    item = original["items"][0]
    assert artifact_review.review(svc, mid, **OWNER) == dict(
        version=1, current=True, generation=0, threads=[]
    )
    note = _comment(svc, mid, start=1, end=9)
    (thread,) = note["threads"]
    assert thread["quote"] == item["proposal"][1:9]
    assert thread["start"] == 1 and thread["end"] == 9
    assert thread["messages"][0]["text"] == TEXT
    reopened = MissionService(svc.base, background=False)
    assert artifact_review.review(reopened, mid, **OWNER) == note
    assert svc.artifact(mid, **OWNER) == original
    assert TEXT not in json.dumps(svc.get(mid, **OWNER), ensure_ascii=False)
    assert TEXT not in json.dumps(svc.list(**OWNER), ensure_ascii=False)
    tid = thread["id"]
    answered = _change(svc, mid, "reply", tid, 1, text=REPLY)
    selected = answered["threads"][0]["messages"][-1]["id"]
    resolved = _change(svc, mid, "resolve", tid, 2)
    assert resolved["threads"][0]["resolved"]
    for action, extra in (
        ("reply", dict(text=REPLY)),
        ("resolve", {}),
        ("revise", dict(message_id=selected)),
    ):
        with pytest.raises(MissionError):
            _change(svc, mid, action, tid, 3, **extra)
    assert _change(svc, mid, "reopen", tid, 3)["generation"] == 4
    called = []
    original_simulate = turns.simulate

    def observe(role, view):
        called.append((role, view))
        return original_simulate(role, view)

    monkeypatch.setattr(turns, "simulate", observe)
    pending = _change(svc, mid, "revise", tid, 4, message_id=selected)
    assert pending["status"] == "queued" and not pending["artifacts"][0]["current"]
    assert TEXT not in json.dumps(pending, ensure_ascii=False)
    with pytest.raises(MissionError):
        _change(svc, mid, "revise", tid, 4, message_id=selected)
    finished = svc.wait(mid, **OWNER, timeout=15)
    assert finished["status"] == "completed"
    assert [r for r, _ in called] == ["specialist", "reviewer", "synthesizer"]
    assert TEXT not in json.dumps(called, ensure_ascii=False)
    assert REPLY in called[0][1]["feedback"] and "2–9" in called[0][1]["feedback"]
    assert called[0][1]["assigned"] == [item["area"]]
    assert finished["artifacts"][0] == dict(original, current=False)
    assert artifact_review.review(svc, mid, **OWNER)["threads"] == []
    older = artifact_review.review(svc, mid, version=1, **OWNER)
    assert not older["current"] and older["generation"] == 5
    assert older["threads"][0]["submitted_message_id"] == selected
    with pytest.raises(MissionError):
        _comment(svc, mid, generation=5)


def test_generation_prevents_concurrent_overwrites(ready):
    svc, mid, _ = ready
    barrier = Barrier(2)

    def start(index):
        other = MissionService(svc.base, background=False)
        barrier.wait(timeout=10)
        try:
            return _comment(other, mid, text=f"Kontrollera alternativ {index}.")
        except MissionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, range(2)))
    assert results.count(None) == 1
    state = artifact_review.review(svc, mid, **OWNER)
    assert state["generation"] == 1 and len(state["threads"]) == 1


def test_archived_and_superseded_session_turns_only_allow_historical_read():
    svc = SessionService(background=False)
    session = svc.create_session(**OWNER, groups=["support"], goal="Prioritera kundservice.")
    sid = session["id"]
    mid = session["turns"][0]["mission_id"]
    assert svc.wait(mid, **OWNER, timeout=15)["status"] == "completed"
    thread = _comment(svc, mid)["threads"][0]
    revision = svc.session(sid, **OWNER)["revision"]
    archived = svc.manage(sid, "archive", expected_revision=revision, **OWNER)
    assert not artifact_review.review(svc, mid, **OWNER, version=1)["current"]
    with pytest.raises(MissionError):
        _change(svc, mid, "resolve", thread["id"], 1)
    active = svc.manage(sid, "reopen", expected_revision=archived["revision"], **OWNER)
    assert artifact_review.review(svc, mid, **OWNER, version=1)["current"]
    svc.send(
        sid, expected_revision=active["revision"], goal="Granska risker i kundservice.", **OWNER
    )
    with pytest.raises(MissionError):
        _change(svc, mid, "revise", thread["id"], 1, message_id=thread["messages"][0]["id"])
    snapshot = artifact_review.review(svc, mid, version=1, **OWNER)
    assert snapshot["threads"] == [thread] and not snapshot["current"]
    assert svc.get(mid, **OWNER)["status"] == "completed"


def test_hidden_across_permissions_channels_modes_and_invalid_inputs(ready, monkeypatch):
    svc, mid, _ = ready
    for change in (
        dict(actor="oscar"),
        dict(channel="telegram", peer_id=101),
        dict(start=-1, end=2),
        dict(start=1, end=1),
        dict(start=3),
        dict(end=10),
        dict(start=1, end=999),
        dict(start=False, end=4),
        dict(version=True),
        dict(version=99),
        dict(generation=False),
        dict(generation=1),
        dict(field="analysis"),
        dict(agent_id="review-1"),
        dict(field=[]),
        dict(message_id="unsafe"),
        dict(text="<script>"),
        dict(text="Ring kunden privat."),
        dict(text="Skriv till demo@example.com"),
        dict(text="flera\nrader"),
        dict(text="Ord " * 51),
        dict(text="Y" * 201),
    ):
        with pytest.raises(MissionError):
            _comment(svc, mid, **change)
    assert artifact_review.review(svc, mid, **OWNER)["generation"] == 0
    first = _comment(svc, mid, field="verify")
    thread = first["threads"][0]
    item = svc.artifact(mid, **OWNER)["items"][0]
    assert thread["quote"] == item["verify"]
    second = _comment(svc, mid, generation=1, field="title")
    with pytest.raises(MissionError):
        _change(
            svc,
            mid,
            "revise",
            thread["id"],
            2,
            message_id=second["threads"][1]["messages"][0]["id"],
        )
    with pytest.raises(MissionError):
        artifact_review.review(svc, mid, actor="oscar")
    with monkeypatch.context() as m:
        m.setenv("AZOM_USE_MOCK", "0")
        with pytest.raises(MissionError):
            artifact_review.review(svc, mid, **OWNER)
    with monkeypatch.context() as m:
        m.setitem(
            ROLE_PERMISSIONS, "viewer", ROLE_PERMISSIONS["viewer"] - {Permission.MARKETING_READ}
        )
        with pytest.raises(MissionError):
            artifact_review.review(svc, mid, **OWNER)
        with pytest.raises(MissionError):
            _change(svc, mid, "resolve", thread["id"], 2)
    assert artifact_review.review(svc, mid, **OWNER) == second


def test_discussion_limits_and_rollback_on_rejected_revision(ready, monkeypatch):
    svc, mid, first = ready
    state = _comment(svc, mid)
    thread = state["threads"][0]
    monkeypatch.setattr(artifact_review, "MAX_THREADS", 1)
    with pytest.raises(MissionError):
        _comment(svc, mid, generation=1)
    monkeypatch.setattr(artifact_review, "MAX_MESSAGES", 1)
    with pytest.raises(MissionError):
        _change(svc, mid, "reply", thread["id"], 1, text=REPLY)

    def no_capacity(*args):
        raise MissionError("Fullt.")

    monkeypatch.setattr(svc.store, "check_capacity", no_capacity)
    with pytest.raises(MissionError, match="Fullt"):
        _change(svc, mid, "revise", thread["id"], 1, message_id=thread["messages"][0]["id"])
    assert artifact_review.review(svc, mid, **OWNER) == state
    assert svc.get(mid, **OWNER)["artifacts"] == first["artifacts"]


def test_review_cli_uses_same_anchored_thread_and_conditional_dispatch(ready, capsys):
    svc, mid, original = ready

    def cli(action, *args):
        assert (
            main(["--mock", "--actor", "jonatan", "ops", "missions", "review", action, mid, *args])
            == 0
        )
        return json.loads(capsys.readouterr().out)

    assert cli("show")["generation"] == 0
    version = ["--version", "1"]
    created = cli(
        "comment",
        *version,
        "--generation",
        "0",
        "--agent",
        "agent-1-1",
        "--field",
        "proposal",
        "--start",
        "0",
        "--end",
        "5",
        "--text",
        TEXT,
    )
    thread = created["threads"][0]
    assert thread["quote"] == original["artifacts"][0]["items"][0]["proposal"][:5]
    target = [*version, "--thread", thread["id"]]
    result = cli("reply", *target, "--generation", "1", "--text", REPLY)
    assert cli("resolve", *target, "--generation", "2")["threads"][0]["resolved"]
    assert not cli("reopen", *target, "--generation", "3")["threads"][0]["resolved"]
    selected = result["threads"][0]["messages"][-1]["id"]
    revised = cli("revise", *target, "--generation", "4", "--message", selected)
    assert revised["status"] == "completed" and cli("show")["version"] == 2
    assert cli("show", *version)["threads"][0]["submitted_message_id"] == selected
    assert not artifact_review.review(svc, mid, **OWNER)["threads"]


def test_review_ui_csrf_privacy_conditional_submission_and_word_diff(client):
    path = _start(client, team="1", goal=GOAL)
    first = _wait(path)
    artifact = first["artifacts"][0]
    proposal = artifact["items"][0]
    page = f"{path}/review/1"
    assert page in client.get(path, auth=VIEWER).get_data(as_text=True)
    assert client.get(page, auth=ADMIN).status_code == 404
    assert client.get(page).status_code == 401
    assert client.get(page + "?compare=1", auth=VIEWER).status_code == 400
    response = client.get(page, auth=VIEWER)
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    html = response.get_data(as_text=True)
    assert "data-comment-form" in html and "js/mission-review.js" in html
    assert not re.search(r"<script\b(?![^>]*\bsrc=)|\son\w+=|\sstyle=", html, re.I)
    base = dict(_csrf=_field(response, "_csrf"), generation=_field(response, "generation"))
    form = dict(
        **base, text=TEXT, agent_id=proposal["agent_id"], field="proposal", start="2", end="19"
    )
    post = page + "/comment"
    assert client.post(post, auth=VIEWER, data={}).status_code == 400
    assert client.post(post, auth=ADMIN, data=form).status_code == 404
    for extra in (
        dict(quote="Fake"),
        dict(generation=["0", "1"]),
        dict(start="-1"),
        dict(field=["title", "proposal"]),
    ):
        assert client.post(post, auth=VIEWER, data=form | extra).status_code == 400
    assert (
        client.post(post, auth=VIEWER, data=dict(form, text="fake@example.com")).status_code == 303
    )
    accepted = client.post(post, auth=VIEWER, data=form)
    assert accepted.status_code == 303 and accepted.location.startswith(page + "#thread-")
    stale = client.post(post, auth=VIEWER, data=form, follow_redirects=True)
    assert "Granskningen har ändrats" in stale.get_data(as_text=True)
    assert TEXT not in client.get(path, auth=VIEWER).get_data(as_text=True)
    assert client.get(path + "?artifact=1", auth=VIEWER).json["artifact"] == artifact
    response = client.get(page, auth=VIEWER)
    html = response.get_data(as_text=True)
    assert html.count(TEXT) == 1 and proposal["proposal"][2:19] in html
    assert "fake@example.com" not in html and "data-show-excerpt" in html
    thread = _field(response, "thread_id")
    for idx, action in enumerate(("reply", "resolve", "reopen"), 1):
        data = dict(base, generation=str(idx), thread_id=thread)
        if action == "reply":
            data["text"] = REPLY
        updated = client.post(f"{page}/{action}", auth=VIEWER, data=data)
        assert updated.status_code == 303 and updated.location == accepted.location
    response = client.get(page, auth=VIEWER)
    assert REPLY in response.get_data(as_text=True)
    selected = dict(
        base, thread_id=thread, generation="4", message_id=_field(response, "message_id")
    )
    revision = client.post(page + "/revise", auth=VIEWER, data=selected)
    assert revision.status_code == 303 and revision.location == path
    second = _wait(path)
    assert second["collaboration"]["corrections"] == 1
    archived = client.get(page, auth=VIEWER).get_data(as_text=True)
    assert (
        "Använd som återkoppling" in archived
        and TEXT in archived
        and "data-comment-form" not in archived
    )
    new = client.get(path + "/review/2", auth=VIEWER).get_data(as_text=True)
    assert REPLY not in new and TEXT not in new and "Tidigare" in new and "<mark>" in new
    assert client.get(path + "/review/2?compare=2", auth=VIEWER).status_code == 400
    assert client.get(path + "/review/2?compare=1&compare=1", auth=VIEWER).status_code == 400
    assert client.get(path + "/review/2?compare=1", auth=VIEWER).status_code == 200


def test_variant_comparison_never_copies_notes_and_safely_escapes_text(client, monkeypatch):
    path = _start(client, team="1", goal=GOAL)
    mission = _wait(path)
    svc = MissionService(background=False)
    _comment(svc, mission["id"])
    clone = svc.fork(
        mission["id"], **OWNER, goal="Prioritera support inför kampanj.", expected_version=1
    )
    variant = svc.wait(clone["id"], **OWNER, timeout=10)
    assert variant["status"] == "completed"
    assert artifact_review.review(svc, clone["id"], **OWNER)["threads"] == []
    injected = "<script>attack()</script>"
    original = MissionService.get

    def get(self, mid, **kw):
        row = original(self, mid, **kw)
        if mid == clone["id"]:
            row["artifacts"][0]["items"][0]["proposal"] = injected
        return row

    monkeypatch.setattr(MissionService, "get", get)
    url = path.rsplit("/", 1)[0] + "/" + clone["id"] + "/review/1"
    html = client.get(url, auth=VIEWER).get_data(as_text=True)
    assert "Ursprungsförslag" in html and TEXT not in html and injected not in html
    assert "&lt;" in html and "&gt;" in html
