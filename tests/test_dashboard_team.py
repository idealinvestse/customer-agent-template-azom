"""Offline agent teams through the same authenticated dashboard and worker as fixed checks."""

from __future__ import annotations

import re

from ecom_ops.orchestration import GROUPS, MissionService
from test_dashboard_missions import ADMIN, MISSIONS, VIEWER, _field
from test_dashboard_missions import client as client

GOAL = "Granska riskerna för butikens drift."


def _plan(client, **options):
    data = {
        "_csrf": _field(client.get(MISSIONS, auth=VIEWER), "_csrf"),
        "site_id": "mock-shop",
        "team": "1",
        "goal": GOAL,
        "groups": ["security", "recovery"],
    }
    return client.post(f"{MISSIONS}/plan", auth=VIEWER, data={**data, **options})


def _selection(preview):
    return {key: _field(preview, key) for key in ("_csrf", "selection")}


def _start(client, **options):
    form = _selection(_plan(client, **options))
    result = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form)
    assert result.status_code == 303 and result.location.startswith(f"{MISSIONS}/mis-")
    return result.location


def test_team_choice_is_explicit_and_signed_with_the_goal_and_scope(client):
    page = client.get(MISSIONS, auth=VIEWER).get_data(as_text=True)
    assert re.search(r'name="team" value="0"\s+checked', page)
    assert "kunduppgifter" in page and "hemligheter" in page
    preview = _plan(client)
    html = preview.get_data(as_text=True)
    assert GOAL in html and "Simulerat team" in html and "Starta agentteam" in html
    assert "wp_security_findings" in html and "wp_staging_status" not in html
    assert "sensitive-test-value" not in html and "no-store" in preview.headers["Cache-Control"]
    form = _selection(preview)
    edit = client.post(f"{MISSIONS}/plan", auth=VIEWER, data=form)
    assert edit.status_code == 200 and not edit.request.query_string
    assert f'value="{GOAL}"' in edit.get_data(as_text=True)
    assert re.search(r'name="team" value="1"\s+checked', edit.get_data(as_text=True))
    assert client.post(f"{MISSIONS}/plan", auth=ADMIN, data=form).status_code == 403
    assert client.post(f"{MISSIONS}/start", auth=ADMIN, data=form).status_code == 403
    assert not MissionService().list(actor="jonatan")

    changed = dict(form, team="0", goal="Ändrat mål", groups=["staging"], auto="1")
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=changed).location
    assert client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location == path
    (mission,) = MissionService().list(actor="jonatan")
    assert mission["team"] and mission["goal"] == GOAL
    assert set(mission["groups"]) == {"security", "recovery"}
    assert [step["role"] for step in mission["tasks"]] == ["planner"]
    assert GOAL in client.get(MISSIONS, auth=VIEWER).get_data(as_text=True)
    assert client.get(path, auth=ADMIN).status_code == 404


def test_planner_choice_survives_edit_and_start_without_checked_boxes(client):
    preview = _plan(client, auto="1", groups=[])
    assert "Planeraren väljer" in preview.get_data(as_text=True)
    form = _selection(preview)
    edit = client.post(f"{MISSIONS}/plan", auth=VIEWER, data=form).get_data(as_text=True)
    assert 'name="auto" value="1" checked' in edit
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    mission = MissionService().get(path.split("/")[-1], actor="jonatan")
    assert set(mission["groups"]) == set(GROUPS)


def test_private_or_ambiguous_team_inputs_never_reach_the_preview(client):
    for goal in ("", "ab", "y" * 241, "Kund test@example.org", "<script>test</script>", "en\nrad"):
        response = _plan(client, goal=goal)
        assert response.status_code == 303 and "goal" not in response.location
        assert "team=1" in response.location
        page = client.get(response.location, auth=VIEWER).get_data(as_text=True)
        assert "test@example.org" not in page and "<script>test" not in page
    assert _plan(client, goal=[GOAL, GOAL]).status_code == 303
    assert _plan(client, team=["0", "1"]).status_code == 400
    assert _plan(client, team="0", auto="1").status_code == 400
    assert _plan(client, auto="invalid").status_code == 400
    assert _plan(client, groups=[]).status_code == 400
    assert not MissionService().list(actor="jonatan")


def test_switching_off_model_access_after_review_stops_start(client, monkeypatch):
    import mission_routes

    form = _selection(_plan(client))
    monkeypatch.setattr(mission_routes, "models_enabled", lambda: False)
    html = _plan(client).get_data(as_text=True)
    assert "Teamkörning är avstängd" in html and "Starta agentteam" not in html
    assert "Starta uppdrag" in _plan(client, team="0").get_data(as_text=True)
    result = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form)
    assert result.status_code == 303 and "team=1" in result.location
    assert not MissionService().list(actor="jonatan")


def test_completed_team_shows_roles_and_links_to_verified_evidence(client):
    path = _start(client)
    assert "data-poll-url" in client.get(path, auth=VIEWER).get_data(as_text=True)
    mission = MissionService().wait(path.split("/")[-1], actor="jonatan", timeout=10)
    assert mission["status"] == "completed"
    response = client.get(f"{path}?progress=1", auth=VIEWER)
    html = response.get_data(as_text=True)
    assert "no-store" in response.headers["Cache-Control"] and "data-poll-url" not in html
    assert "Simulerat agentteam" in html and "Flera modeller medverkade" not in html
    assert "Teamets bedömning" in html and mission["analysis"] and mission["analysis"] in html
    assert mission["advice"] and mission["advice"] in html
    stats = mission["collaboration"]
    assert f"{stats['calls']} av {stats['limit']}" in html and "0,0000 USD" in html
    assert all(model in html for model in stats["models"])
    assert all(role in html for role in ["Planerare", "Specialist", "Granskare", "Sammanställare"])
    assert "Delegerat av" in html and "modellsteg" in html
    assert "Tilldelade kontroller" in html and "2 anrop" in html
    answer = next(t for t in mission["tasks"] if t.get("role") == "synthesizer")
    assessment = html.split('id="analysis-heading"')[1].split("</section>")[0]
    assert answer["evidence"]
    for ref in answer["evidence"]:
        assert f'href="#step-{ref}"' in assessment and f'id="step-{ref}"' in html
    assert "sensitive-test-value" not in html and "/add" not in html


def test_steering_a_paused_team_is_private_and_idempotent(client):
    path = _start(client, groups=["health"])
    service = MissionService()
    mid = path.split("/")[-1]
    service.control(mid, "pause", actor="jonatan")
    page = client.get(path, auth=VIEWER)
    html = page.get_data(as_text=True)
    assert f"{path}/steer" in html and f"{path}/add" not in html
    csrf = _field(page, "_csrf")
    key = re.search(r'name="request_key" value="([^"]+-steer)"', html)[1]
    change = {"goal": "Kontrollera butikens status.", "request_key": key}
    assert client.post(f"{path}/steer", auth=VIEWER, data=change).status_code == 400
    change["_csrf"] = csrf
    assert client.post(f"{path}/steer", auth=ADMIN, data=change).status_code == 404
    bad = dict(change, goal="Kund test@example.org")
    assert client.post(f"{path}/steer", auth=VIEWER, data=bad).status_code == 303
    assert service.get(mid, actor="jonatan")["goal"] == GOAL
    for _ in range(2):
        response = client.post(f"{path}/steer", auth=VIEWER, data=change)
        assert response.status_code == 303 and response.location == path
    updated = service.get(mid, actor="jonatan")
    assert updated["status"] == "paused" and updated["goal"] == change["goal"]
    assert updated["collaboration"]["steers"] == 1 and updated["groups"] == ["health"]
    service.control(mid, "cancel", actor="jonatan")
    assert f"{path}/steer" not in client.get(path, auth=VIEWER).get_data(as_text=True)


def test_agent_outputs_are_escaped_and_fallback_failure_is_visible(client, monkeypatch):
    path = _start(client)
    report = MissionService().get(path.split("/")[-1], actor="jonatan")
    unsafe = "<script>alert(1)</script>"
    report.update(analysis=unsafe, advice=unsafe)
    report["tasks"][0].update(
        model="reserve-model", route="reserve-route", failed_routes=["auth"], objective=unsafe
    )
    report["collaboration"].update(simulation=False, diverse=True, cost_usd=0.1234)
    monkeypatch.setattr(MissionService, "get", lambda *args, **kwargs: report)
    html = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert unsafe not in html and html.count("&lt;script&gt;") >= 3
    assert "Misslyckade modellförsök" in html and "inloggning" in html
    assert "reserve-model" in html and "reserve-route" in html
    assert "Flera modeller medverkade" in html and "0,1234 USD" in html
