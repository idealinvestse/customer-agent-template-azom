"""Offline dashboard flow through the real Flask login and SQLite mission service."""

from __future__ import annotations

import importlib.util
import re
import sys
import time
from pathlib import Path

import pytest
from itsdangerous import TimestampSigner

from ecom_ops.orchestration import MissionService
from ecom_ops.rbac import Actor

DASH = Path(__file__).resolve().parents[1] / "infrastructure" / "dashboard"
MISSIONS = "/ops/missions"
VIEWER = ("jonatan", "jonatan")
ADMIN = ("oscar", "oscar")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "synthetic-dashboard-key")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "sensitive-test-value")
    monkeypatch.syspath_prepend(str(DASH))
    spec = importlib.util.spec_from_file_location("azom_missions_dashboard", DASH / "app.py")
    assert spec and spec.loader
    app = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, app)
    spec.loader.exec_module(app)
    app.app.config["TESTING"] = True
    return app.app.test_client()


def _field(response, key):
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    match = re.search(rf'name="{key}" value="([^"]+)"', body)
    assert match, key
    return match[1]


def _preview(client, groups=("plugins", "recovery")):
    preview = {"_csrf": _field(client.get(MISSIONS, auth=VIEWER), "_csrf"), "site_id": "mock-shop"}
    return client.post(f"{MISSIONS}/plan", auth=VIEWER, data={**preview, "groups": list(groups)})


def _start_form(client, groups=("plugins", "recovery")):
    response = _preview(client, groups)
    return {key: _field(response, key) for key in ("_csrf", "selection")}


def test_preview_is_read_only_scoped_and_safe_to_resubmit(client):
    assert client.get(MISSIONS).status_code == 401
    preview = _preview(client)
    html = preview.get_data(as_text=True)
    assert "wp_plugin_inventory" in html and "wp_backup_status" in html
    assert "wp_site_status" in html and 'href="#step-health"' in html
    assert "wp_staging_status" not in html and "sensitive-test-value" not in html
    assert not MissionService().list(actor="jonatan")
    form = {key: _field(preview, key) for key in ("_csrf", "selection")}
    assert client.post(f"{MISSIONS}/start", auth=ADMIN, data=form).status_code == 403
    forged = dict(form, selection=form["selection"] + "xyz")
    assert client.post(f"{MISSIONS}/start", auth=VIEWER, data=forged).status_code == 400
    assert not MissionService().list(actor="oscar")
    response = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form)
    assert response.status_code == 303
    assert client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location == response.location
    (mission,) = MissionService().list(actor="jonatan")
    assert mission["channel"] == "dashboard"
    assert mission["status"] == "queued"
    assert response.location == f"{MISSIONS}/{mission['id']}"
    assert mission["id"] in client.get(MISSIONS, auth=VIEWER).get_data(as_text=True)
    assert mission["id"] not in client.get(MISSIONS, auth=ADMIN).get_data(as_text=True)
    assert client.get(response.location, auth=ADMIN).status_code == 404
    assert client.get(f"{response.location}?progress=1", auth=ADMIN).status_code == 404
    assert client.post(f"{response.location}/cancel", auth=ADMIN, data=form).status_code == 404
    assert MissionService().get(mission["id"], actor="jonatan")["status"] == "queued"


def test_partial_refresh_pause_add_resume_cancel(client):
    form = _start_form(client, ("health",))
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    page = client.get(path, auth=VIEWER)
    assert page.status_code == 200
    assert "no-store" in page.headers["Cache-Control"]
    html = page.get_data(as_text=True)
    assert "js/missions.js" in html and "data-poll-url" in html
    assert "Bakgrundskörning avstängd" in html and "Testdata" in html
    assert not re.search(r"<script\b(?![^>]*\bsrc=)|\son\w+=|\sstyle=", html, re.I)
    assert client.post(f"{path}/cancel", auth=VIEWER).status_code == 400
    assert client.post(f"{path}/launch", auth=VIEWER, data=form).status_code == 404
    assert client.get(f"{path}/cancel", auth=VIEWER).status_code == 405
    for action, expected in [
        ("pause", "paused"),
        ("add", "paused"),
        ("resume", "queued"),
        ("cancel", "cancelled"),
    ]:
        body = {"_csrf": form["_csrf"]}
        if action == "add":
            body["groups"] = "recovery"
        result = client.post(f"{path}/{action}", auth=VIEWER, data=body)
        assert result.status_code == 303 and result.location == path
        assert MissionService().get(path.split("/")[-1], actor="jonatan")["status"] == expected
    progress = client.get(f"{path}?progress=1", auth=VIEWER).get_data(as_text=True)
    assert "Avbrutet" in progress and "wp_backup_status" in progress
    assert 'id="mission-progress"' in progress and "data-poll-url" not in progress
    assert "<html" not in progress and "<form" not in progress


def test_replayed_pause_does_not_override_a_later_resume(client):
    form = _start_form(client)
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    page = client.get(path, auth=VIEWER)
    pause = {key: _field(page, key) for key in ("_csrf", "request_key")}
    assert pause["request_key"].endswith("-pause")
    assert client.post(f"{path}/pause", auth=VIEWER, data=pause).status_code == 303
    page = client.get(path, auth=VIEWER)
    resume = {key: _field(page, key) for key in ("_csrf", "request_key")}
    assert resume["request_key"].endswith("-resume")
    assert client.post(f"{path}/resume", auth=VIEWER, data=resume).status_code == 303
    assert client.post(f"{path}/pause", auth=VIEWER, data=pause).status_code == 303
    assert MissionService().get(path.split("/")[-1], actor="jonatan")["status"] == "queued"


def test_csrf_and_invalid_form_never_start_work(client):
    form = _start_form(client)
    for endpoint in ("plan", "start"):
        assert (
            client.post(
                f"{MISSIONS}/{endpoint}", auth=VIEWER, data={"site_id": "mock-shop"}
            ).status_code
            == 400
        )
    assert client.get(f"{MISSIONS}/missing", auth=VIEWER).status_code == 404
    for site, groups in [
        ("not-a-site", ["health"]),
        ("mock-shop", []),
        ("mock-shop", ["anything"]),
        ("mock-shop", ["plugins", "plugins"]),
    ]:
        data = {"_csrf": form["_csrf"], "site_id": site, "groups": groups}
        assert client.post(f"{MISSIONS}/plan", auth=VIEWER, data=data).status_code == 400
    assert not MissionService().list(actor="jonatan")


def test_access_requires_wp_read_and_selection_cannot_switch_mode(client, monkeypatch):
    import mission_routes

    form = _start_form(client)
    monkeypatch.setattr(mission_routes, "is_mock_mode", lambda: False)
    response = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form)
    assert response.status_code == 303 and response.location == MISSIONS
    assert not MissionService().list(actor="jonatan")
    monkeypatch.setattr(mission_routes, "resolve_actor", lambda name: Actor(name, "no_permissions"))
    assert client.get(MISSIONS, auth=VIEWER).status_code == 403
    assert client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).status_code == 403


def test_preview_shows_when_only_planning_is_available(client, monkeypatch):
    import mission_routes

    monkeypatch.setattr(mission_routes, "enabled", lambda: False)
    html = _preview(client).get_data(as_text=True)
    assert "Start i drift är avstängd" in html and "Starta uppdrag" not in html
    assert not MissionService().list(actor="jonatan")


def test_stale_preview_cannot_start_a_mission(client, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()) - 1801)
        form = _start_form(client)
    response = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form, follow_redirects=True)
    assert "Planen är för gammal" in response.get_data(as_text=True)
    assert not MissionService().list(actor="jonatan")


def test_changed_plan_requires_another_preview(client, monkeypatch):
    from ecom_ops.orchestration import specialists

    form = _start_form(client)
    original = specialists.plan
    monkeypatch.setattr(specialists, "plan", lambda groups: original((*groups, "staging")))
    response = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form, follow_redirects=True)
    assert "Granska en ny plan" in response.get_data(as_text=True)
    assert not MissionService().list(actor="jonatan")


def test_mock_worker_completion_replaces_progress_with_dependency_results(client):
    form = _start_form(client, ("security", "recovery"))
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    mission = MissionService().wait(path.split("/")[-1], actor="jonatan", timeout=10)
    assert mission["status"] == "completed"
    fragment = client.get(f"{path}?progress=1", auth=VIEWER).get_data(as_text=True)
    assert "data-poll-url" not in fragment and "Klart" in fragment
    assert 'href="#step-health"' in fragment and "wp_security_findings" in fragment
    assert mission["summary"] in fragment and mission["next_step"] in fragment
    assert "sensitive-test-value" not in fragment


def test_missing_site_registry_is_safe(client, monkeypatch):
    import mission_routes

    def broken(**kwargs):
        raise ValueError("sensitive-test-value")

    monkeypatch.setattr(mission_routes, "load_sites", broken)
    page = client.get(MISSIONS, auth=VIEWER).get_data(as_text=True)
    assert "Ingen webbplats tillgänglig" in page
    assert "sensitive-test-value" not in page and "Visa plan" not in page


def test_failed_checks_show_retry_and_escape_the_timeline(client):
    form = _start_form(client)
    path = client.post(f"{MISSIONS}/start", auth=VIEWER, data=form).location
    service = MissionService()
    mid = path.split("/")[-1]
    with service.store.connect(write=True) as db:
        row = service.store.load(db, mid, actor="jonatan", owner=None, mode="mock")
        for task in row["tasks"]:
            task.update(
                status="failed", code="timeout", summary="Kontrollen tog för lång tid.", attempts=1
            )
        row["status"] = "failed"
        row["events"][0]["message"] = "<script>alert(1)</script>"
        service.store.save(db, row)
    html = client.get(path, auth=VIEWER).get_data(as_text=True)
    assert "Försök igen" in html and "Kontrollen tog för lång tid." in html
    assert "&lt;script&gt;" in html and "<script>alert" not in html
    assert "data-poll-url" not in html
    assert client.post(f"{path}/retry", auth=VIEWER, data=form).status_code == 303
    assert service.get(mid, actor="jonatan")["status"] == "queued"
