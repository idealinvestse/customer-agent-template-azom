"""Dynamic web-app verification: synthetic Python and JavaScript apps in a disposable Docker container."""

from __future__ import annotations

import io
import json
import os
import threading
import time

import pytest

from ecom_ops.orchestration import MissionError, coding, command_box
from ecom_ops.orchestration import app_box as box
from ecom_ops.orchestration import browser_check as browser
from test_agent_browser_check import needs_browser
from test_agent_command_box import _TEST_DOCKER_IMAGE, _TEST_DOCKER_SOCKET
from test_agent_sessions import ADMIN, GIT, _finish, _mid
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc

APP = "src/app.py"
IMAGE = "sha256:" + "a" * 64
needs_docker = pytest.mark.skipif(
    not _TEST_DOCKER_IMAGE, reason="opt in with AZOM_TEST_AGENT_DOCKER_IMAGE"
)

SOURCE = b"""
import json

PAGE = '''<!doctype html>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0}main{width: 650px;background:#074094;color:white;font:20px sans-serif}</style>
<main><h1>Kassa</h1><input id="namn"><button id="skicka">Skicka</button><p id="svar" hidden></p></main>
<script src="/app.js"></script>'''
SCRIPT = '''
document.getElementById('skicka').onclick = async () => {
  const r = await fetch('/api/order', {method: 'POST',
    headers: {'content-type': 'application/json'}, body: JSON.stringify({qty: 3})});
  const d = await r.json();
  const p = document.getElementById('svar');
  p.textContent = 'Totalt ' + d.total; p.hidden = false;
};'''


def application(environ, start_response):
    path = environ['PATH_INFO']
    if path == '/kassa':
        body, kind = PAGE.encode(), 'text/html; charset=utf-8'
    elif path == '/app.js':
        body, kind = SCRIPT.encode(), 'text/javascript'
    elif path == '/api/order' and environ['REQUEST_METHOD'] == 'POST':
        qty = json.loads(environ['wsgi.input'].read(int(environ['CONTENT_LENGTH'])))['qty']
        body, kind = json.dumps({'total': qty * 43}).encode(), 'application/json'
    else:
        start_response('404 Not Found', [('Content-Type', 'text/plain')])
        return [b'missing']
    start_response('200 OK', [('Content-Type', kind)])
    return [body]
"""


# --- Pure validation. No container, browser or network. ---


@pytest.mark.parametrize(
    "target",
    [
        "",
        "x",
        "/a b",
        "/a#b",
        "/%zz",
        "/a/../b",
        "/./a",
        "//x",
        "/a\\b",
        "/\u00e5",
        pytest.param("/" + "a" * 2048, id="too-long"),
    ],
)
def test_request_rejects_unsafe_targets(target):
    with pytest.raises(box.AppError) as caught:
        box._request("GET", target, b"", "")
    assert caught.value.code == "invalid_app"


@pytest.mark.parametrize(
    ("method", "body", "mime"),
    [
        ("DELETE", b"", ""),
        ("GET", b"x", "text/plain"),
        ("POST", b"x", "application/xml"),
        ("POST", pytest.param(b"x" * 65537, id="large"), "text/plain"),
        ("POST", "x", "text/plain"),
    ],
)
def test_request_rejects_unsafe_methods_and_bodies(method, body, mime):
    with pytest.raises(box.AppError):
        box._request(method, "/ok", body, mime)


def test_request_encodes_only_bounded_messages():
    assert box._request("GET", "/a?b=1", b"", "ignored") == ["GET", "/a?b=1", "", ""]
    frame = box._request("POST", "/api", b'{"a":1}', "Application/JSON; charset=utf-8")
    assert frame == ["POST", "/api", "eyJhIjoxfQ==", "application/json"]


@pytest.mark.parametrize(
    "value",
    [
        None,
        [200, "text/html"],
        ["200", "text/html", ""],
        [True, "text/html", ""],
        [302, "text/html", ""],
        [200, "application/x-shockwave-flash", ""],
        [200, "text/html", 5],
        [200, "text/html", "not base64!"],
        pytest.param([200, "text/html", "eA==" * 400_000], id="too-large"),
    ],
)
def test_response_fails_closed(value):
    with pytest.raises(box.AppError) as caught:
        box._response(value)
    assert caught.value.code == "app_failed"


def test_response_accepts_known_types_and_error_statuses():
    assert box._response([200, "text/html", "aGk="]) == (200, "text/html", b"hi")
    assert box._response([503, "application/json", ""]) == (503, "application/json", b"")


@pytest.mark.parametrize(
    "name", ["", "azom-app-short", "azom-app-" + "G" * 32, "other-" + "a" * 32]
)
def test_cleanup_ignores_names_it_did_not_issue(name, monkeypatch):
    monkeypatch.setattr(box, "_call", lambda *a: pytest.fail("no docker command"))
    assert box.cleanup(name) is False


def test_serve_validates_before_touching_docker(monkeypatch):
    monkeypatch.setattr(box, "_start", lambda *a: pytest.fail("no container"))
    files = {APP: SOURCE}
    for kwargs, args in [
        (dict(image="latest"), (files, APP)),
        (dict(image=IMAGE, name="x"), (files, APP)),
        (dict(image=IMAGE, timeout_s=0), (files, APP)),
        (dict(image=IMAGE, timeout_s=float("nan")), (files, APP)),
        (dict(image=IMAGE), (files, "src/app.js")),
        (dict(image=IMAGE), ({APP: b""}, APP)),
        (dict(image=IMAGE), ({"../app.py": b"x"}, "../app.py")),
    ]:
        with pytest.raises(box.AppError), box.serve(*args, **kwargs):
            pytest.fail("must not start")


class _Proc:
    """A fake container broker. It answers one JSON line per request."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.stdin = _Pipe(self)
        self.stdout = io.BytesIO()
        self.seen = []

    def reply(self, line):
        self.seen.append(json.loads(line))
        self.stdout = io.BytesIO(json.dumps(self.answers.pop(0)).encode() + b"\n")


class _Pipe:
    def __init__(self, proc):
        self.proc = proc

    def write(self, data):
        self.proc.reply(data)

    def flush(self):
        pass


def test_channel_allows_one_request_and_dies_after_a_protocol_failure():
    proc = _Proc([[200, "text/html", "aGk="], [200, "text/bogus", ""]])
    app = box._App(proc, time.monotonic() + 5)
    assert app.request("GET", "/") == (200, "text/html", b"hi")
    with pytest.raises(box.AppError):
        app.request("GET", "/")
    with pytest.raises(box.AppError):
        app.request("GET", "/")
    assert len(proc.seen) == 2


def test_channel_enforces_request_count_and_total_bytes():
    proc = _Proc([[200, "text/plain", "eA=="]] * 300)
    app = box._App(proc, time.monotonic() + 30)
    app.requests = 256
    with pytest.raises(box.AppError):
        app.request("GET", "/")
    app = box._App(_Proc([[200, "text/plain", "eA=="]]), time.monotonic() + 5)
    app.remaining = 0
    with pytest.raises(box.AppError):
        app.request("GET", "/")


def test_channel_times_out_instead_of_blocking_on_a_silent_app():
    gate = threading.Event()

    class Silent(_Proc):
        def reply(self, line):
            class Blocked:
                def readline(self, _):
                    gate.wait(3)
                    return b""

            self.stdout = Blocked()

    app = box._App(Silent([]), time.monotonic() + 0.2)
    with pytest.raises(box.AppError) as caught:
        app.request("GET", "/")
    gate.set()
    assert caught.value.code == "timeout"


# --- Planning and the browser entrypoint ---


@pytest.mark.parametrize(
    "bad",
    [
        dict(app="src/app.js", page="/kassa"),
        dict(app="src/other.py", page="/kassa"),
        dict(app=APP, page="kassa"),
        dict(app=APP, page="/kassa?x=1"),
        dict(app=APP, page="/../etc"),
        dict(app=APP, page="https://example.com/"),
        dict(app=APP, page=None),
        dict(app=7, page="/kassa"),
    ],
)
def test_plan_rejects_an_unsafe_app_or_route(bad):
    with pytest.raises(MissionError):
        coding._plan([], [APP], [], bad["page"], False, False, [], bad["app"])


def test_plan_accepts_one_app_with_a_route_and_interaction_steps():
    steps = ["click #skicka", "text #svar Totalt 129"]
    plan = coding._plan([APP], [], [], "/kassa", False, False, steps, APP)
    assert plan["app"] == APP and plan["page"] == "/kassa" and plan["steps"] == steps
    with pytest.raises(MissionError):
        # Binary assets are static-only, so they cannot ride along with an app.
        coding._plan([], [APP, "logo.png"], [], "/kassa", False, False, [], APP)


def test_dynamic_check_needs_a_pinned_local_image(monkeypatch):
    monkeypatch.delenv("AZOM_AGENT_COMMAND_IMAGE", raising=False)
    result = browser.verify({APP: SOURCE}, "/kassa", timeout_s=5, check=lambda: None, app=APP)
    assert result == {"ok": False, "code": "unavailable", "views": []}
    for page, app in [("kassa", APP), ("/kassa", "src/app.js"), ("/kassa", "missing.py")]:
        got = browser.verify({APP: SOURCE}, page, timeout_s=5, check=lambda: None, app=app)
        assert got == {"ok": False, "code": "invalid_app", "views": []}


# --- Real Docker. Opt in with AZOM_TEST_AGENT_DOCKER_IMAGE on a Linux or WSL host. ---


@pytest.fixture
def docker(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_AGENT_COMMAND_IMAGE", _TEST_DOCKER_IMAGE)
    if _TEST_DOCKER_SOCKET is not None:
        monkeypatch.setenv("AZOM_AGENT_DOCKER_SOCKET", _TEST_DOCKER_SOCKET)

    def leftovers():
        status, data = box._call(
            [
                *box._cli(str(tmp_path), _TEST_DOCKER_SOCKET),
                "ps",
                "--all",
                "--quiet",
                "--filter",
                "label=azom.app",
            ],
            str(tmp_path),
            time.monotonic() + 15,
        )
        assert status == 0
        return data.split()

    assert leftovers() == []
    yield leftovers
    assert leftovers() == []


@needs_docker
def test_real_container_serves_get_post_and_has_no_escape_hatches(docker, monkeypatch):
    files = {APP: SOURCE}
    with box.serve(
        files, APP, image=_TEST_DOCKER_IMAGE, socket=_TEST_DOCKER_SOCKET, timeout_s=30
    ) as app:
        status, mime, body = app.request("GET", "/kassa")
        assert (status, mime) == (200, "text/html") and b"Kassa" in body
        status, mime, body = app.request("POST", "/api/order", b'{"qty": 2}', "application/json")
        assert (status, mime, json.loads(body)) == (200, "application/json", {"total": 86})
        assert app.request("GET", "/missing")[0] == 404
        assert len(docker()) == 1
    assert docker() == []


@needs_docker
def test_real_container_cannot_reach_the_network_or_host(docker):
    hostile = b"""
import socket
def application(environ, start_response):
    try:
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        out = b"socket"
    except PermissionError:
        out = b"blocked"
    start_response('200 OK', [('Content-Type', 'text/plain')])
    return [out + (b" docker" if __import__('os').path.exists('/var/run/docker.sock') else b"")]
"""
    with box.serve(
        {"app.py": hostile}, "app.py", image=_TEST_DOCKER_IMAGE, socket=_TEST_DOCKER_SOCKET
    ) as app:
        assert app.request("GET", "/")[2] == b"blocked"


@needs_docker
def test_real_container_is_removed_after_a_broken_app_and_after_cancellation(docker):
    with (
        pytest.raises(box.AppError) as caught,
        box.serve(
            {"app.py": b"raise SystemExit(3)"},
            "app.py",
            image=_TEST_DOCKER_IMAGE,
            socket=_TEST_DOCKER_SOCKET,
        ),
    ):
        pytest.fail("a broken app must not become ready")
    assert caught.value.code in ("app_failed", "unavailable")
    with (
        pytest.raises(RuntimeError),
        box.serve({APP: SOURCE}, APP, image=_TEST_DOCKER_IMAGE, socket=_TEST_DOCKER_SOCKET),
    ):
        raise RuntimeError("cancelled")


@needs_docker
@needs_browser
def test_chrome_drives_a_dynamic_app_through_clicks_and_a_real_post(docker):
    steps = ["hidden #svar", "click #skicka", "visible #svar", "text #svar Totalt 129"]
    result = browser.verify(
        {APP: SOURCE.replace(b"width: 650px;", b"width: min(100%, 650px);")},
        "/kassa",
        timeout_s=60,
        check=lambda: None,
        steps=steps,
        app=APP,
    )
    assert result["ok"] and result["code"] == "passed", result
    for view in result["views"]:
        assert view["app_requests"] >= 3 and view["app_errors"] == 0
        assert view["png"].startswith(b"\x89PNG") and not view["overflow"]
    broken = browser.verify(
        {APP: SOURCE}, "/kassa", timeout_s=60, check=lambda: None, steps=steps, app=APP
    )
    desktop, mobile = broken["views"]
    assert broken["code"] == "layout_failed" and desktop["ok"] and mobile["overflow"]


@needs_docker
@needs_browser
def test_dynamic_app_fails_when_a_step_never_becomes_true(docker):
    result = browser.verify(
        {APP: SOURCE.replace(b"width: 650px;", b"width: 100%;")},
        "/kassa",
        timeout_s=60,
        check=lambda: None,
        steps=["click #skicka", "text #svar Totalt 1"],
        app=APP,
    )
    assert not result["ok"] and {v["failed_step"] for v in result["views"]} == {2}


@needs_docker
@needs_browser
def test_agent_fixes_a_dynamic_app_for_mobile(svc, repo, docker):  # noqa: F811
    s = svc.create_session(**GIT)
    _finish(svc, s, "oscar")
    root = svc.base / "agent-workspaces" / s["id"]
    (root / "src").mkdir(exist_ok=True)
    (root / APP).write_bytes(SOURCE)
    options = dict(
        **ADMIN,
        goal="Anpassa appen f\u00f6r mobil",
        expected_revision=2,
        write=[APP],
        page="/kassa",
        app=APP,
        steps=["click #skicka", "text #svar Totalt 129"],
        apply=True,
    )
    started = svc.code(s["id"], **options)
    row = svc.wait(_mid(started), **ADMIN, timeout=180)
    assert row["status"] == "completed", row["tasks"]
    before, after = row["coding"]["rounds"]
    assert not before["ok"] and before["views"][1]["overflow"]
    assert after["ok"] and all(v["app_requests"] >= 3 for v in after["views"])
    assert b"min(100%" in (root / APP).read_bytes()
    assert os.path.exists(root / APP) and b"650px" not in (root / APP).read_bytes().replace(
        b"min(100%, 650px)", b""
    )


def test_command_box_still_validates_images_the_same_way():
    assert command_box._IMAGE.fullmatch(IMAGE)
    assert not command_box._IMAGE.fullmatch("python:latest")


@pytest.mark.parametrize("step", ["follow #go /next", "submit #go /done", "response POST /api/do"])
def test_app_only_navigation_steps_require_explicit_safe_targets(step):
    steps = ["click #go", step] if step.startswith("response") else [step]
    assert browser.valid_steps(steps, dynamic=True)
    assert not browser.valid_steps(steps)
    for target in (
        "https://example.invalid",
        "//host",
        "/../etc",
        "/a?secret=1",
        "/%2f",
        "/app#part",
    ):
        assert not browser.valid_steps(
            [*steps[:-1], step.rsplit(" ", 1)[0] + " " + target], dynamic=True
        )
    assert not browser.valid_steps(["response POST /api/do"], dynamic=True)
    assert not browser.valid_steps(["click #go", "response DELETE /api/do"], dynamic=True)


FLOW = b"""
def application(env, respond):
    path=env["PATH_INFO"]
    respond("200 OK", [("Content-Type","text/html; charset=utf-8")])
    if path=="/":
        return [b'<a id="open" href="/checkout">Open checkout</a>']
    if path=="/checkout":
        return [b'<form method="post" action="/done"><input id="qty" name="qty"><button id="submit">Save</button></form>']
    if path=="/done" and env["REQUEST_METHOD"]=="POST":
        data=env["wsgi.input"].read(int(env["CONTENT_LENGTH"]))
        if data==b"qty=3":
            return [b'<main id="receipt">Saved 3</main>']
    return [b"Failure"]
"""


@needs_docker
@needs_browser
def test_chrome_checks_multiple_documents_and_form_post(docker):
    result = browser.verify(
        {APP: FLOW},
        "/",
        app=APP,
        steps=[
            "follow #open /checkout",
            "fill #qty 3",
            "submit #submit /done",
            "text #receipt Saved 3",
        ],
        timeout_s=55,
        check=lambda: None,
    )
    assert result["ok"], (
        result["code"],
        [(v["failed_step"], v["app_errors"], v["blocked_requests"]) for v in result["views"]],
    )
    assert [v["documents"] for v in result["views"]] == [3, 3]


@needs_docker
@needs_browser
def test_client_side_success_cannot_replace_the_required_server_response(docker):
    source = SOURCE.replace(b"width: 650px;", b"width: 100%;")
    for route, success in [("/api/order", True), ("/api/other", False)]:
        result = browser.verify(
            {APP: source},
            "/kassa",
            app=APP,
            steps=["click #skicka", "response POST " + route, "text #svar Totalt 129"],
            timeout_s=55,
            check=lambda: None,
        )
        assert result["ok"] is success, result["code"]
        assert [v["responses"] for v in result["views"]] == [int(success)] * 2
        if not success:
            assert all(v["failed_step"] == 2 for v in result["views"])


@needs_docker
@needs_browser
def test_visual_change_limit_stops_otherwise_successful_app(svc, repo, docker):
    s = svc.create_session(**GIT)
    _finish(svc, s, "oscar")
    root = svc.base / "agent-workspaces" / s["id"]
    (root / "src").mkdir(exist_ok=True)
    source = SOURCE.replace(b"width: 650px;", b"width: 100%;").replace(b"#074094", b"seagreen")
    (root / APP).write_bytes(source)
    pending = svc.code(
        s["id"],
        **ADMIN,
        expected_revision=s["revision"],
        goal='Byt "seagreen" mot "purple"',
        write=[APP],
        app=APP,
        page="/kassa",
        apply=True,
        max_change_percent=0,
        steps=["click #skicka", "response POST /api/order", "text #svar Totalt 129"],
    )
    job = svc.wait(_mid(pending), **ADMIN, timeout=140)
    before, after = job["coding"]["rounds"]
    assert before["ok"] and not after["ok"] and after["browser"] == "change_limit"
    assert job["status"] == "failed" and not job["coding"]["applied"]
    assert all(v["difference"]["pixels"] > 0 and v["responses"] == 1 for v in after["views"])
    assert (root / APP).read_bytes() == source


@needs_docker
@needs_browser
def test_client_router_and_local_json_proof_gate_reviewed_team_edit(svc, repo, docker):
    """The UI lies about the total before the fix. Only API data can satisfy the check."""
    session = svc.create_session(**GIT)
    _finish(svc, session, "oscar")
    root = svc.base / "agent-workspaces" / session["id"]
    (root / "src").mkdir(exist_ok=True)
    source = (
        SOURCE.replace(b"width: 650px;", b"width: 100%;")
        .replace(
            b"p.textContent = 'Totalt ' + d.total;",
            b"p.textContent = 'Totalt 129'; history.pushState({}, '', '/klart');",
        )
        .replace(b"qty * 43", b"qty * 40")
        .replace(b"{'total':", b"{'internal':'PRIVATE_SERVER_DATA','total':")
    )
    (root / APP).write_bytes(source)
    steps = [
        "click #skicka",
        "response POST /api/order",
        "json total 129",
        "location /klart",
        "text #svar Totalt 129",
    ]
    run = svc.code(
        session["id"],
        **ADMIN,
        expected_revision=session["revision"],
        goal='Byt "qty * 40" mot "qty * 43"',
        write=[APP],
        app=APP,
        page="/kassa",
        steps=steps,
        record_steps=True,
        team=True,
        apply=True,
        max_change_percent=100,
    )
    mid = _mid(run)
    result = svc.wait(mid, **ADMIN, timeout=150)
    assert result["status"] == "completed", result["summary"]
    job = result["coding"]
    before, after = job["rounds"]
    assert not before["ok"] and all(v["failed_step"] == 3 for v in before["views"])
    assert job["reviewed_sha256"] == after["sha256"] and job["applied"]
    assert after["ok"] and len(after["views"]) == 2
    for v in after["views"]:
        assert (v["documents"], v["responses"], v["json_checks"], v["locations"]) == (1, 1, 1, 1)
        assert [f["step"] for f in v["frames"]] == list(range(len(steps) + 1))
        slot = v["frames"][0]["slot"]
        assert svc.image(mid, slot, **ADMIN).startswith(b"\x89PNG")
        with pytest.raises(MissionError):
            svc.image(mid, slot, actor="jonatan")
    assert b"qty * 43" in (root / APP).read_bytes()
    with svc.store.connect() as db:
        raw = json.dumps(svc.store.load(db, mid))
        assert "PRIVATE_SERVER_DATA" not in raw
        assert (
            db.execute("SELECT COUNT(*) FROM code_drafts WHERE mission_id=?", (mid,)).fetchone()[0]
            == 0
        )


def test_cleanup_failure_wins_over_a_broken_app(monkeypatch):
    class Failed:
        stdin = io.BytesIO()
        stdout = io.BytesIO()

        def poll(self):
            return 1

        def wait(self, timeout):
            return 1

    monkeypatch.setattr(box, "_start", lambda *a: Failed())
    monkeypatch.setattr(box, "cleanup", lambda *a, **kw: False)
    with (
        pytest.raises(box.AppError, match="cleanup_failed"),
        box.serve({APP: SOURCE}, APP, image=IMAGE),
    ):
        pytest.fail("A failed app must not become ready")
