"""Actor-bound dashboard sessions using local scheduling, Flask and synthetic Git."""

from __future__ import annotations

import json
import re
import shutil

import pytest

from ecom_ops.orchestration import MissionError, workspaces
from ecom_ops.orchestration.sessions import SessionService
from test_agent_workspaces import paths as paths
from test_dashboard_missions import ADMIN, MISSIONS, VIEWER, _field
from test_dashboard_missions import client as client

ROOT = "/ops/sessions"
GOAL = "Samordna kundservice och kampanjer."


def _new(page, **options):
    return {
        "_csrf": _field(page, "_csrf"),
        "ticket": _field(page, "ticket"),
        "goal": GOAL,
        **options,
    }


def _post_data(page, endpoint):
    html = page.get_data(as_text=True)
    form = re.search(rf'<form[^>]*action="{re.escape(endpoint)}"[^>]*>(.*?)</form>', html, re.S)
    assert form, endpoint
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]+)"', form[1]))
    assert fields.keys() >= {"ticket", "_csrf"}
    return fields


def _start(client, auth=VIEWER, **options):
    page = client.get(ROOT, auth=auth)
    form = _new(page, **(dict(groups=["support", "marketing"]) | options))
    result = client.post(ROOT + "/start", auth=auth, data=form)
    assert result.status_code == 303
    assert re.fullmatch(ROOT + "/ses-[0-9a-f]{12}", result.location)
    return result.location


def _thread(path, auth=VIEWER):
    return SessionService().session(path.split("/")[-1], actor=auth[0], channel="dashboard")


def _finish(path, auth=VIEWER):
    mid = _thread(path, auth)["turns"][-1]["mission_id"]
    return SessionService().wait(mid, actor=auth[0], channel="dashboard", timeout=15)


def test_authenticated_creation_has_csrf_idempotency_and_actor_isolation(client):
    assert client.get(ROOT).status_code == 401
    page = client.get(ROOT, auth=VIEWER)
    assert page.status_code == 200 and "no-store" in page.headers["Cache-Control"]
    html = page.get_data(as_text=True)
    assert 'name="worktree"' not in html and "sensitive-test-value" not in html
    assert not re.search(r"<script\b(?![^>]*\bsrc=)|\son\w+=|\sstyle=", html, re.I)
    form = _new(page, auto="1")
    endpoint = ROOT + "/start"
    assert client.post(endpoint, auth=VIEWER, data={"ticket": form["ticket"]}).status_code == 400
    assert client.post(endpoint, auth=ADMIN, data=form).status_code == 403
    assert client.post(endpoint, auth=VIEWER, data=dict(form, ticket="x")).status_code == 400
    response = client.post(endpoint, auth=VIEWER, data=form)
    assert response.status_code == 303
    path = response.location
    assert GOAL not in path and "goal=" not in path
    assert client.post(endpoint, auth=VIEWER, data=form).location == path
    assert len(SessionService().sessions(actor="jonatan")) == 1
    thread = _thread(path)
    assert thread["status"] == "queued" and len(thread["turns"]) == 1
    assert thread["id"] in client.get(ROOT, auth=VIEWER).get_data(as_text=True)
    assert thread["id"] not in client.get(ROOT, auth=ADMIN).get_data(as_text=True)
    for suffix in ("", "?progress=1"):
        assert client.get(path + suffix, auth=ADMIN).status_code == 404
    progress = client.get(path + "?progress=1", auth=VIEWER).get_data(as_text=True)
    assert "data-poll-url" in progress and "<html" not in progress
    assert "Bakgrundskörning avstängd" in progress and f"{path}/send" not in progress
    mid = thread["turns"][0]["mission_id"]
    assert f"{MISSIONS}/{mid}" in progress
    assert path in client.get(f"{MISSIONS}/{mid}", auth=VIEWER).get_data(as_text=True)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"auto": "0"},
        {"auto": "1", "groups": ["marketing"]},
        {"groups": ["support", "support"]},
        {"groups": ["health"]},
        {"groups": ["models"]},
        {"groups": ["support"], "site_id": "unregistered"},
        {"groups": ["support"], "goal": ["mål A", "mål B"]},
        {"groups": ["support"], "actor": "oscar"},
        {"groups": ["support"], "worktree": "yes"},
        {"groups": ["support"], "solo": "true"},
        {"groups": ["support"], "solo": ["1", "1"]},
        {"groups": ["support"], "root": "unknown"},
    ],
)
def test_never_accepts_ambiguous_or_unauthorized_forms(client, fields):
    form = _new(client.get(ROOT, auth=VIEWER), **fields)
    assert client.post(ROOT + "/start", auth=VIEWER, data=form).status_code == 400
    assert not SessionService().sessions(actor="jonatan")


def test_bad_goal_or_engineering_request_never_enters_history(client):
    page = client.get(ROOT, auth=VIEWER)
    form = _new(page, groups=["support"])
    endpoint = ROOT + "/start"
    assert client.post(endpoint, auth=VIEWER, data=dict(form, worktree="1")).status_code == 403
    bad = client.post(endpoint, auth=VIEWER, data=dict(form, goal="Hjälp private@example.org"))
    assert bad.location == ROOT
    assert "private@example" not in client.get(ROOT, auth=VIEWER).get_data(as_text=True)
    assert not SessionService().sessions(actor="jonatan")


def test_standalone_agent_answers_directly_then_invokes_review_and_forks(client):
    page = client.get(ROOT, auth=VIEWER).get_data(as_text=True)
    assert 'name="solo" value="1">' in page
    assert "Direktsvar saknar oberoende granskning" in page
    path = _start(client, solo="1", groups=["support"], goal="Granska kundservice")
    assert _finish(path)["status"] == "completed"
    thread = _thread(path)
    assert thread["solo"]
    reply = thread["turns"][0]
    assert reply["response"] and not reply["artifact_version"]
    detail = client.get(path, auth=VIEWER)
    html = detail.get_data(as_text=True)
    assert "Direktsvar · inte oberoende granskat" in html and "Simulerat svar" in html
    assert "Skicka till agenten" in html and "Öppna granskat förslag" not in html
    assert f"/{reply['mission_id']}/review/" not in html
    followup = _post_data(detail, path + "/send")
    followup["goal"] = "Låt teamet granska kundservice"
    assert client.post(path + "/send", auth=VIEWER, data=followup).location == path
    reviewed = _finish(path)
    assert reviewed["status"] == "completed"
    thread = _thread(path)
    assert thread["solo"] and len(thread["turns"]) == 2
    assert not thread["turns"][-1]["response"] and thread["turns"][-1]["artifact_version"] == 1
    detail = client.get(path, auth=VIEWER)
    html = detail.get_data(as_text=True)
    assert html.count("Direktsvar · inte oberoende granskat") == 1
    assert f"/{reviewed['id']}/review/1" in html
    fork = _post_data(detail, path + "/fork")
    fork["goal"] = "Granska kundservice"
    variant = client.post(path + "/fork", auth=VIEWER, data=fork).location
    assert variant != path and _thread(variant)["solo"]


def test_standalone_specialist_start_requires_explicit_choice(client):
    path = _start(client, groups=["support"])
    parent = _finish(path)
    assert not _thread(path)["solo"]
    page = client.get(f"{ROOT}?mission={parent['id']}", auth=VIEWER)
    assert 'name="solo" value="1">' in page.get_data(as_text=True)
    form = _new(
        page, agent_id="agent-1-1", mission_id=parent["id"], goal="Granska kundservice", solo="1"
    )
    child = client.post(ROOT + "/start", auth=VIEWER, data=form).location
    assert _thread(child)["solo"] and _thread(child)["groups"] == ["support"]
    assert _finish(child)["status"] == "completed"
    assert _thread(child)["turns"][0]["response"]


def test_conversation_fork_stale_actions_archive_reopen(client):
    path = _start(client)
    first_run = _finish(path)
    assert first_run["status"] == "completed"
    detail = client.get(path, auth=VIEWER)
    html = detail.get_data(as_text=True)
    assert "data-poll-url" not in html and "Öppna granskat förslag" in html
    assert "Simulerad bedömning" in html
    review = f"{MISSIONS}/{first_run['id']}/review/1"
    assert review in html and client.get(review, auth=VIEWER).status_code == 200
    assert client.get(review, auth=ADMIN).status_code == 404
    first = _post_data(detail, path + "/send")
    first["goal"] = "Följ upp utfallet för kampanjen."
    old_archive = _post_data(detail, path + "/archive")
    assert client.post(path + "/fork", auth=VIEWER, data=first).status_code == 400
    assert client.post(path + "/send", auth=ADMIN, data=first).status_code == 403
    for _ in range(2):
        assert client.post(path + "/send", auth=VIEWER, data=first).location == path
    assert len(_thread(path)["turns"]) == 2
    assert _finish(path)["status"] == "completed"
    client.post(path + "/archive", auth=VIEWER, data=old_archive)
    assert not _thread(path)["archived"]
    detail = client.get(path, auth=VIEWER)
    assert "Tidigare uppdrag (1)" in detail.get_data(as_text=True)
    fork = _post_data(detail, path + "/fork")
    fork["goal"] = "Prioritera kundservice först."
    variant = client.post(path + "/fork", auth=VIEWER, data=fork).location
    assert variant != path and _thread(variant)["origin"]["session_id"] == _thread(path)["id"]
    assert path in client.get(variant, auth=VIEWER).get_data(as_text=True)
    assert client.post(path + "/fork", auth=VIEWER, data=fork).location == variant
    assert client.post(variant + "/send", auth=VIEWER, data=first).status_code == 400
    for action, archived in [("archive", True), ("reopen", False)]:
        detail = client.get(path, auth=VIEWER)
        endpoint = path + "/" + action
        assert (
            client.post(endpoint, auth=VIEWER, data=_post_data(detail, endpoint)).location == path
        )
        assert _thread(path)["archived"] is archived
        assert not _thread(variant)["archived"]


def test_completed_specialist_owns_only_original_area(client):
    parent = _finish(_start(client))
    url = f"{ROOT}?mission={parent['id']}"
    assert client.get(url, auth=ADMIN).status_code == 404
    page = client.get(url, auth=VIEWER)
    form = _new(page, agent_id="agent-1-1", mission_id=parent["id"], goal="Planera supporten.")
    endpoint = ROOT + "/start"
    assert (
        client.post(endpoint, auth=VIEWER, data=dict(form, groups=["marketing"])).status_code == 400
    )
    assert (
        client.post(endpoint, auth=VIEWER, data=dict(form, agent_id="planner-1")).status_code == 400
    )
    assert (
        client.post(
            endpoint, auth=VIEWER, data=dict(form, mission_id="mis-" + "0" * 12)
        ).status_code
        == 400
    )
    child = client.post(endpoint, auth=VIEWER, data=form).location
    thread = _thread(child)
    assert thread["groups"] == ["support"] and thread["origin"]["mission_id"] == parent["id"]
    assert f"{parent['id']}#step-agent-1-1" in client.get(child, auth=VIEWER).get_data(as_text=True)
    assert _finish(child)["status"] == "completed"


def test_selected_site_enables_scoped_shop_checks(client):
    path = _start(client, groups=["support", "health"], site_id="mock-shop")
    thread = _thread(path)
    assert thread["site_id"] == "mock-shop" and set(thread["groups"]) == {"support", "health"}
    assert "mock-shop" in client.get(path, auth=VIEWER).get_data(as_text=True)


def test_mock_ticket_cannot_cross_the_mode_boundary(client, monkeypatch):
    import session_routes

    form = _new(client.get(ROOT, auth=VIEWER), groups=["support"])
    # Keep dashboard credentials and all integrations in mock mode.
    monkeypatch.setattr(session_routes, "mode", lambda: "live")
    assert client.post(ROOT + "/start", auth=VIEWER, data=form).status_code == 403
    assert not SessionService().sessions(actor="jonatan")


@pytest.mark.skipif(not shutil.which("git"), reason="Requires local Git")
def test_interrupted_workspace_creation_resumes_from_session_history(client, paths, monkeypatch):
    def interrupted(*args, **kwargs):
        raise MissionError("Arbetsytan kunde inte skapas.")

    page = client.get(ROOT, auth=ADMIN)
    form = _new(page, groups=["verification"], worktree="1", goal="Granska testsviten.")
    with monkeypatch.context() as change:
        change.setattr(workspaces, "create", interrupted)
        assert client.post(ROOT + "/start", auth=ADMIN, data=form).location == ROOT
    (pending,) = SessionService().sessions(actor="oscar")
    assert not pending["turns"] and pending["status"] == "preparing"
    path = ROOT + "/" + pending["id"]
    detail = client.get(path, auth=ADMIN)
    recovery = _post_data(detail, path + "/recover")
    assert client.post(path + "/recover", auth=ADMIN, data=recovery).location == path
    assert len(_thread(path, ADMIN)["turns"]) == 1
    completed = _finish(path, ADMIN)
    source = f"{ROOT}?mission={completed['id']}"
    page = client.get(source, auth=ADMIN)
    assert "Kräver en ny Git-arbetsyta" in page.get_data(as_text=True)
    spawn = _new(page, mission_id=completed["id"], agent_id="agent-1-1", goal="Granska testsviten.")
    assert client.post(ROOT + "/start", auth=ADMIN, data=spawn).location == source
    assert len(SessionService().sessions(actor="oscar")) == 1


@pytest.mark.skipif(not shutil.which("git"), reason="Requires local Git")
def test_workspace_removal_requires_archival_and_explicit_confirmation(client, paths):
    repo, _ = paths
    assert 'name="worktree"' in client.get(ROOT, auth=ADMIN).get_data(as_text=True)
    path = _start(client, ADMIN, groups=["verification"], worktree="1", goal="Granska testsviten.")
    item = _thread(path, ADMIN)
    space = item["workspace"]
    checkout = SessionService().base / "agent-workspaces" / item["id"]
    assert (checkout / "src" / "example.txt").read_bytes() == b"fixture\n"
    _finish(path, ADMIN)
    detail = client.get(path, auth=ADMIN)
    html = detail.get_data(as_text=True)
    assert space["branch"] in html and space["commit"] in html
    assert str(repo) not in html and str(checkout) not in html and 'name="confirm_drop"' not in html
    assert (
        client.post(
            path + "/archive", auth=ADMIN, data=_post_data(detail, path + "/archive")
        ).location
        == path
    )
    endpoint = path + "/remove_workspace"
    detail = client.get(path, auth=ADMIN)
    remove = _post_data(detail, endpoint)
    assert client.post(endpoint, auth=ADMIN, data=remove).status_code == 400 and checkout.is_dir()
    (checkout / "local.tmp").write_text("preserve", encoding="utf-8")
    assert endpoint not in client.get(path, auth=ADMIN).get_data(as_text=True)
    assert (checkout / "local.tmp").read_text(encoding="utf-8") == "preserve"
    (checkout / "local.tmp").unlink()
    assert client.post(endpoint, auth=ADMIN, data=dict(remove, confirm_drop="1")).location == path
    assert not checkout.exists() and _thread(path, ADMIN)["workspace_closed"]
    html = client.get(path, auth=ADMIN).get_data(as_text=True)
    assert "Arbetsytan är borttagen" in html and "/reopen" not in html


@pytest.mark.skipif(not shutil.which("git"), reason="Requires local Git")
def test_save_reviewed_artifact_into_own_checkout_refuses_stale_and_duplicate(client, paths):
    repo, _ = paths
    path = _start(client, ADMIN, groups=["verification"], worktree="1", goal="Granska testsviten.")
    item = _thread(path, ADMIN)
    checkout = SessionService().base / "agent-workspaces" / item["id"]
    row = _finish(path, ADMIN)
    detail = client.get(path, auth=ADMIN)
    endpoint = path + "/export"
    form = _post_data(detail, endpoint)
    assert form["version"] == "1"
    assert client.post(endpoint, auth=ADMIN, data=dict(form, version="2")).location == path
    name = "azom-" + row["id"] + "-v1.json"
    assert not (checkout / name).exists()
    assert client.post(endpoint, auth=VIEWER, data=form).status_code == 403
    assert client.post(endpoint, auth=ADMIN, data=form).location == path
    target = checkout / name
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["artifact"] == row["artifacts"][0]
    assert set(saved) == {"artifact", "mission_id", "mode", "base_commit"}
    assert not (repo / name).exists()
    target.write_bytes(b"edited")
    assert client.post(endpoint, auth=ADMIN, data=form).location == path
    assert target.read_bytes() == b"edited"
    assert _thread(path, ADMIN)["workspace"]["dirty"]
