"""Signed project plans, cross-domain reviews and versioned agent feedback via Flask."""

from __future__ import annotations

import re

import pytest

from ecom_ops.orchestration import MissionService
from ecom_ops.orchestration.project import available_groups
from ecom_ops.rbac import ROLE_PERMISSIONS, Permission
from test_dashboard_missions import ADMIN, MISSIONS, VIEWER, _field
from test_dashboard_missions import client as client

PROJECT = f"{MISSIONS}?project=1"
GOAL = "Granska prioriteringar inom kundservice och marknadsföring."


def _plan(client, auth=VIEWER, **options):
    page = client.get(PROJECT, auth=auth)
    data = {"_csrf": _field(page, "_csrf"), "project": "1", "groups": ["support", "marketing"]}
    return client.post(f"{MISSIONS}/plan", auth=auth, data={**data, **options})


def _signed(preview):
    return {key: _field(preview, key) for key in ("_csrf", "selection")}


def _start(client, auth=VIEWER, **options):
    form = _signed(_plan(client, auth, **options))
    response = client.post(f"{MISSIONS}/start", auth=auth, data=form)
    assert response.status_code == 303 and response.location.startswith(f"{MISSIONS}/mis-")
    return response.location


def _wait(path, actor="jonatan"):
    result = MissionService().wait(path.split("/")[-1], actor=actor, timeout=15)
    assert result["status"] == "completed", result["summary"]
    return result


def test_project_picker_scoped_by_actor_and_runs_without_wp_permission(client, monkeypatch):
    assert "project=1" in client.get(MISSIONS, auth=VIEWER).get_data(as_text=True)
    viewer = client.get(PROJECT, auth=VIEWER).get_data(as_text=True)
    assert 'name="project" value="1"' in viewer and "data-project-site" in viewer
    assert "Utan webbplats" in viewer and "Rensa urval" in viewer
    assert 'data-select-areas="support orders mail"' in viewer
    assert 'data-select-areas="runtime channels models safety"' not in viewer
    for key in available_groups("jonatan"):
        assert f'name="groups" value="{key}" checked' in viewer
    assert 'name="groups" value="runtime"' not in viewer
    admin = client.get(PROJECT, auth=ADMIN).get_data(as_text=True)
    assert 'name="groups" value="runtime"' in admin
    assert 'data-select-areas="runtime channels models safety"' in admin
    assert _plan(client, groups=["runtime"]).status_code == 400
    monkeypatch.setitem(
        ROLE_PERMISSIONS, "viewer", ROLE_PERMISSIONS["viewer"] - {Permission.WP_OPS_READ}
    )
    page = client.get(PROJECT, auth=VIEWER).get_data(as_text=True)
    assert 'name="groups" value="support"' in page and 'name="groups" value="seo"' not in page
    assert "data-project-site" not in page and "mock-shop" not in page
    assert _plan(client, site_id="mock-shop", groups=["security"]).status_code == 400
    path = _start(client)
    done = _wait(path)
    assert done["project"] and done["site_id"] is None
    assert set(done["groups"]) == {"support", "marketing"} and not done.get("team")
    assert client.get(path, auth=VIEWER).status_code == 200


@pytest.mark.parametrize(
    "changes",
    [
        {"project": ["0", "1"]},
        {"site_id": ["mock-shop", "mock-shop"]},
        {"site_id": "unknown"},
        {"groups": ["plugins"]},
        {"project": "0", "site_id": "mock-shop"},
        {"groups": ["support", "support"]},
        {"groups": []},
        {"project": "true"},
    ],
)
def test_bad_project_scope_rejected_before_signed_preview(client, changes):
    assert _plan(client, **changes).status_code == 400
    assert not MissionService().list(actor="jonatan")


def test_signed_project_selection_ignores_changed_scope_and_keeps_model_team_opt_in(client):
    page = _plan(client)
    html = page.get_data(as_text=True)
    assert "Hela projektet" in html and "project_support" in html
    assert "Starta uppdrag" in html and "Starta agentteam" not in html
    assert "wp_" not in html and ">None<" not in html
    form = _signed(page)
    assert not MissionService().list(actor="jonatan")
    assert client.post(f"{MISSIONS}/start", auth=ADMIN, data=form).status_code == 403
    changed = dict(form, project="0", site_id="mock-shop", team="1", goal=GOAL, groups=["plugins"])
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=changed).location
    assert client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location == path
    info = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert "data-poll-url" in info and ">None<" not in info and "project=1" in info
    assert client.get(path, auth=ADMIN).status_code == 404
    assert (
        client.post(f"{path}/add", auth=VIEWER, data=dict(form, groups="plugins")).status_code
        == 400
    )
    result = _wait(path)
    assert result["site_id"] is None and not result.get("team")
    assert {t["id"] for t in result["tasks"]} == {"support", "marketing"}
    done = client.get(f"{path}?progress=1", auth=VIEWER).get_data(as_text=True)
    assert 'href="/cases"' in done and 'href="/marketing"' in done
    assert "Lägg till kontroller" not in done and "data-poll-url" not in done
    assert "sensitive-test-value" not in done and "/ops/runtime" not in done


def test_scoped_plan_expires_when_permission_is_revoked(client, monkeypatch):
    form = _signed(_plan(client))
    monkeypatch.setitem(
        ROLE_PERMISSIONS, "viewer", ROLE_PERMISSIONS["viewer"] - {Permission.MARKETING_READ}
    )
    for endpoint in ("plan", "start"):
        res = client.post(f"{MISSIONS}/{endpoint}", auth=VIEWER, data=form, follow_redirects=True)
        assert "inte längre tillgängliga" in res.get_data(as_text=True)
    assert not MissionService().list(actor="jonatan")


def test_registered_site_mixes_domain_checks_and_preserves_selection_on_edit(client):
    options = dict(
        site_id="mock-shop", groups=["plugins", "seo", "research", "development", "catalog"]
    )
    form = _signed(_plan(client, **options))
    edit = client.post(f"{MISSIONS}/plan", auth=VIEWER, data=form).get_data(as_text=True)
    assert 'name="project" value="1"' in edit and 'value="mock-shop" selected' in edit
    for key in options["groups"]:
        assert f'name="groups" value="{key}" checked' in edit
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    result = _wait(path)
    assert result["site_id"] == "mock-shop" and result["project"]
    assert {t["id"] for t in result["tasks"]} == set(options["groups"]) | {"health"}
    html = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert "Projekt · mock-shop" in html and 'href="#step-health"' in html
    assert all(f'href="/{area}"' in html for area in ("wp", "research", "seo"))
    assert not re.search(r"<script\b(?![^>]*\bsrc=)|\son\w+=|\sstyle=", html, re.I)


def test_full_admin_can_follow_up_on_runtime_in_dashboard(client):
    path = _start(client, ADMIN, groups=["runtime", "channels", "safety"])
    _wait(path, "oscar")
    detail = client.get(f"{path}?progress=1", auth=ADMIN).get_data(as_text=True)
    assert 'href="/ops/runtime"' in detail
    assert client.get(path, auth=VIEWER).status_code == 404


def test_project_planner_mode_retained_and_goal_never_appears_in_redirect(client):
    unsafe = _plan(client, team="1", goal="Skriv kund@example.org", groups=[], auto="1")
    assert unsafe.status_code == 303 and "project=1" in unsafe.location
    assert "goal=" not in unsafe.location and "example" not in unsafe.location
    preview = _plan(client, team="1", goal=GOAL, groups=[], auto="1")
    html = preview.get_data(as_text=True)
    assert "Tillåtna kontroller" in html and GOAL in html and "project_runtime" not in html
    assert "sensitive-test-value" not in html
    form = _signed(preview)
    edit = client.post(f"{MISSIONS}/plan", auth=VIEWER, data=form)
    assert not edit.request.query_string and 'name="auto" value="1" checked' in edit.get_data(
        as_text=True
    )
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    report = MissionService().get(path.split("/")[-1], actor="jonatan")
    assert report["project"] and report["team"] and report["goal"] == GOAL
    assert set(report["groups"]) == set(available_groups("jonatan"))


def test_feedback_rechecks_current_version_and_only_reopens_selected_specialist(client):
    path = _start(client, team="1", goal=GOAL)
    first = _wait(path)
    artifact = first["artifacts"][-1]
    assert artifact["current"] and artifact["version"] == 1
    page = client.get(path, auth=VIEWER)
    html = page.get_data(as_text=True)
    assert "Aktuell version 1" in html and "Begär omarbetning" in html
    assert all(
        i["title"] in html and i["verify"] in html and i["proposal"] in html
        for i in artifact["items"]
    )
    agent = first["revision_targets"][0]
    form = {
        "_csrf": _field(page, "_csrf"),
        "request_key": re.search(r'name="request_key" value="([^"]+-revise)"', html)[1],
        "agent_id": agent,
        "version": _field(page, "version"),
        "goal": "Förklara varför denna åtgärd bör prioriteras.",
    }
    endpoint = f"{path}/revise"
    assert client.post(endpoint, auth=ADMIN, data=form).status_code == 404
    assert (
        client.post(endpoint, auth=VIEWER, data=dict(form, agent_id="review-1")).status_code == 400
    )
    assert (
        client.post(endpoint, auth=VIEWER, data=dict(form, version=["1", "2"])).status_code == 400
    )
    assert (
        client.post(
            endpoint, auth=VIEWER, data=dict(form, goal="Skriv till kund@example.org")
        ).status_code
        == 303
    )
    assert _wait(path)["artifacts"] == [artifact]
    assert client.post(endpoint, auth=VIEWER, data=form).status_code == 303
    pending = client.get(f"{path}?progress=1", auth=VIEWER).get_data(as_text=True)
    assert "Arkiverad version 1" in pending and "Aktuell version" not in pending
    assert "Underlag vid granskningen" in pending and "Begär omarbetning" not in pending
    assert "kund@example.org" not in pending
    second = _wait(path)
    assert second["collaboration"]["corrections"] == 1
    assert [a["current"] for a in second["artifacts"]] == [False, True]
    assert client.post(endpoint, auth=VIEWER, data=form).status_code == 303
    stale = client.post(
        endpoint, auth=VIEWER, data=dict(form, request_key="stale-tab"), follow_redirects=True
    )
    current = stale.get_data(as_text=True)
    assert "Aktuell version 2" in current and "Arkiverad version 1" in current
    assert _wait(path)["artifacts"] == second["artifacts"]


def test_artifact_text_is_escaped_history_never_links_to_new_evidence(client, monkeypatch):
    path = _start(client, team="1", goal=GOAL)
    result = _wait(path)
    value = "<script>alert(1)</script>"
    result["artifacts"][0]["items"][0].update(title=value, proposal=value, verify=value)
    monkeypatch.setattr(MissionService, "get", lambda *args, **kwargs: result)
    current = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert value not in current and current.count("&lt;script&gt;") >= 3
    archived = result["artifacts"][0]
    archived.update(current=False, goal=value, analysis=value, advice=value)
    archived["evidence"]["support"]["summary"] = value
    previous = (
        client.get(path, auth=VIEWER)
        .get_data(as_text=True)
        .split('id="version-1"')[1]
        .split("</details>")[0]
    )
    assert value not in previous and previous.count("&lt;script&gt;") >= 7
    assert 'href="#step-' not in previous and "/revise" not in previous


def test_project_team_steering_archives_prior_answer_before_replanning(client):
    path = _start(client, team="1", goal=GOAL, groups=["support"])
    _wait(path)
    page = client.get(path, auth=VIEWER)
    csrf = _field(page, "_csrf")
    response = client.post(
        f"{path}/steer",
        auth=VIEWER,
        data={"_csrf": csrf, "goal": "Följ upp olösta supportärenden."},
    )
    assert response.status_code == 303
    pending = client.get(f"{path}?progress=1", auth=VIEWER).get_data(as_text=True)
    assert "Arkiverad version 1" in pending and "Aktuell version" not in pending
    second = _wait(path)
    assert second["project"] and second["groups"] == ["support"]
    assert second["artifacts"][-1]["version"] == 2
    assert second["artifacts"][-1]["goal"] == "Följ upp olösta supportärenden."


def test_new_variant_has_fresh_budget_version_link_and_independent_evidence(client):
    path = _start(client, team="1", goal=GOAL)
    original = _wait(path)
    page = client.get(path, auth=VIEWER)
    html = page.get_data(as_text=True)
    assert "Skapa en fristående variant" in html
    assert "egen budget" in html and f"{path}/fork" in html
    assert 'id="version-1"' in html
    endpoint = path + "/fork"
    form = {
        "_csrf": _field(page, "_csrf"),
        "request_key": re.search(r'name="request_key" value="([^"]+-fork)"', html)[1],
        "version": "1",
        "goal": "Ta fram en alternativ prioritering för kundservice.",
    }
    assert client.post(endpoint, auth=ADMIN, data=form).status_code == 404
    assert client.post(endpoint, auth=VIEWER, data=dict(form, request_key="")).status_code == 400
    assert client.post(endpoint, auth=VIEWER, data=dict(form, version="2")).location == path
    assert (
        client.post(endpoint, auth=VIEWER, data=dict(form, goal="Mejla kund@example.org")).location
        == path
    )
    assert len(MissionService().list(actor="jonatan")) == 1
    fork = client.post(endpoint, auth=VIEWER, data=form).location
    assert fork != path and fork.startswith(f"{MISSIONS}/mis-")
    assert client.post(endpoint, auth=VIEWER, data=form).location == fork
    variant = MissionService().get(fork.split("/")[-1], actor="jonatan")
    assert variant["origin"] == {"mission_id": original["id"], "version": 1}
    assert variant["collaboration"]["calls"] == 0 and not variant["artifacts"]
    assert variant["goal"] == form["goal"] and variant["groups"] == original["groups"]
    assert client.get(fork, auth=ADMIN).status_code == 404
    assert f'href="{path}#version-1"' in client.get(fork, auth=VIEWER).get_data(as_text=True)
    assert _wait(fork)["artifacts"][-1]["version"] == 1
    assert _wait(path) == original
    assert len(MissionService().list(actor="jonatan")) == 2
    new_page = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert form["request_key"] not in new_page


def test_team_shortcut_passes_domains_but_never_case_identifiers(client):
    page = client.get("/cases?status=open&search=private-value", auth=VIEWER)
    assert page.status_code == 200
    link = re.search(
        r'href="([^"]+)" class="az-nav-link" title="Förbered ett projektuppdrag',
        page.get_data(as_text=True),
    )[1]
    assert "private-value" not in link
    assert "project=1" in link and "team=1" in link and "groups=support" in link
    assert "groups=runtime" not in link
    assert not MissionService().list(actor="jonatan")


def test_reviewed_snapshot_download_is_role_scoped_and_contains_no_internal_state(client):
    path = _start(client, team="1", goal=GOAL)
    mission = _wait(path)
    url = f"{path}?artifact=1"
    assert client.get(url, auth=ADMIN).status_code == 404
    assert client.get(f"{path}?artifact=2", auth=VIEWER).status_code == 404
    assert client.get(url + "&artifact=1", auth=VIEWER).status_code == 400
    assert url in client.get(path, auth=VIEWER).get_data(as_text=True)
    file = client.get(url, auth=VIEWER)
    assert file.is_json and file.json["artifact"] == mission["artifacts"][0]
    assert file.json["simulation"] and file.json["mode"] == "mock"
    assert "attachment" in file.headers["Content-Disposition"]
    assert "no-store" in file.headers["Cache-Control"]
    assert file.json["artifact"]["evidence"]["support"]["read_at"]
    assert file.json["artifact"]["reviewed_at"]
    assert all(
        k not in file.get_data(as_text=True)
        for k in ("_models", "_prior", "_feedback", "lease", "owner")
    )
