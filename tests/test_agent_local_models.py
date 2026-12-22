"""Offline inference policy, real Unix transport with synthetic model responses."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from ecom_ops.model_router import local_inference
from ecom_ops.model_router.router import ModelRouter
from ecom_ops.orchestration import MissionError, driver
from ecom_ops.orchestration.turns import StopTurn
from ecom_ops.runtime_env import overlay_key_allowed
from test_agent_app_box import APP, SOURCE, needs_browser, needs_docker
from test_agent_app_box import docker as docker
from test_agent_coding import MODULE, PLAN
from test_agent_coding import space as space
from test_agent_repositories import CROSS, _values
from test_agent_repositories import linked as linked
from test_agent_repositories import origins as origins
from test_agent_sessions import ADMIN, _finish, _mid
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc

_KEY = "AZOM_AGENT_LOCAL_MODELS"
_TEST_POOL = os.environ.get("AZOM_TEST_AGENT_LOCAL_MODELS")
_TEST_VISION = os.environ.get("AZOM_TEST_AGENT_VISION_MODELS")
_TEST_DISTINCT = os.environ.get("AZOM_TEST_AGENT_DISTINCT_MODELS")
_GOAL = "Bedöm underlaget för kundservice."
_LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Unix peer credentials require Linux")


def test_local_pool_can_never_be_requested_through_a_dashboard_overlay_or_by_default(
    svc, monkeypatch
):
    assert not overlay_key_allowed(_KEY)
    monkeypatch.delenv(_KEY, raising=False)
    assert local_inference.pool_id() is None
    with pytest.raises(MissionError):
        svc.create_session(**ADMIN, goal=_GOAL, groups=["support"], local_models=True)
    with pytest.raises(driver.DriverError, match="disabled"):
        driver.complete(
            role="coder",
            messages=[dict(role="user", content=_GOAL)],
            timeout_s=5,
            local_pool="stale",
            excluded_models=(),
            validator=json.loads,
            before_call=lambda: pytest.fail(),
        )


@pytest.mark.parametrize(
    "invalid",
    [
        "{}",
        '{"id":"model"}',
        "[null]",
        '[{"id":"a","socket":"https://a.sock"}]',
        '[{"id":"a","socket":"/a/../b.sock"}]',
        '[{"id":"a","socket":"//a/b.sock"}]',
        '[{"id":"a","socket":"/a/a.sock","headers":{}}]',
        '[{"id":"a","socket":"/a/a.sock","roles":["unknown"]}]',
        '[{"id":"a","socket":"/a/a.sock"},{"id":"a","socket":"/a/b.sock"}]',
        '[{"id":"a","socket":"/a/a.sock"},{"id":"b","socket":"/a/a.sock"}]',
        '[{"id":"secret-demo","socket":"/a/a.sock"}]',
        '[{"id":"model","socket":"/a/a.sock","roles":[]}]',
    ],
)
def test_local_configuration_is_a_closed_list_of_unix_sockets(monkeypatch, invalid):
    monkeypatch.setenv(_KEY, invalid)
    assert local_inference.pool_id() is None


@pytest.fixture
def pool(monkeypatch):
    if sys.platform != "linux":
        pytest.skip("Unix model sockets require Linux")
    from socketserver import UnixStreamServer

    def no_cloud(*args, **kwargs):
        pytest.fail("A local decision attempted cloud resolution or network access")

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setattr(ModelRouter, "ordered_route_ids", no_cloud)
    monkeypatch.setattr("socket.getaddrinfo", no_cloud)
    models = []
    servers = []
    calls = []
    with tempfile.TemporaryDirectory(prefix="azmodel-", dir="/tmp") as tmp:

        def add(model, roles=None):
            path = str(Path(tmp) / (model + ".sock"))
            entry = dict(id=model, socket=path)
            if roles is not None:
                entry["roles"] = roles
            models.append(entry)
            monkeypatch.setenv(_KEY, json.dumps(models))
            state = SimpleNamespace(
                advertised=model,
                vision=False,
                served=model,
                status=200,
                content='{"ok":true}',
                fn=None,
                delay=0,
                extra={},
            )

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def reply(self, status, data):
                    body = json.dumps(data).encode()
                    try:
                        self.send_response(status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

                def do_GET(self):
                    if self.path == "/props":
                        self.reply(200, {"modalities": {"vision": state.vision}})
                        return
                    assert self.path == "/v1/models"
                    self.reply(200, dict(data=[dict(id=state.advertised)]))

                def do_POST(self):
                    assert self.path == "/v1/chat/completions"
                    assert not self.headers.get("Authorization") and not self.headers.get("Cookie")
                    data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    calls.append((model, data))
                    if state.delay:
                        time.sleep(state.delay)
                    value = state.fn(data) if state.fn else state.content
                    message = dict(role="assistant", content=value, **state.extra)
                    self.reply(
                        state.status,
                        dict(
                            model=state.served,
                            choices=[dict(message=message, finish_reason="stop")],
                        ),
                    )

            server = UnixStreamServer(path, Handler)
            os.chmod(path, 0o600)
            thread = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
            thread.start()
            servers.append((server, thread))
            return state

        def run(**options):
            return driver.complete(
                **(
                    dict(
                        role="coder",
                        messages=[dict(role="user", content=_GOAL)],
                        timeout_s=2,
                        excluded_models=(),
                        local_pool=local_inference.pool_id(),
                        before_call=lambda: None,
                        validator=json.loads,
                    )
                    | options
                )
            )

        try:
            yield SimpleNamespace(add=add, models=models, calls=calls, run=run)
        finally:
            for server, thread in servers:
                server.shutdown()
                server.server_close()
                thread.join(2)


@_LINUX
def test_socket_failure_accounting_reservations_and_role_filter(pool):
    a = pool.add("first", ["coder"])
    b = pool.add("second", ["coder", "reviewer"])
    a.status = 429
    reservations = []
    result = pool.run(before_call=lambda: reservations.append(1))
    assert len(reservations) == 2 and result["failed_routes"] == ["rate_limit"]
    assert result["model"] == "second" and result["route"] == "local_llama"
    assert result["cost_usd"] == 0 and result["decision"] == {"ok": True}
    assert [name for name, _ in pool.calls] == ["first", "second"]
    assert all(not data.get("tools") and not data.get("stream") for _, data in pool.calls)
    b.served = "first"
    with pytest.raises(driver.DriverError, match="model_not_distinct"):
        pool.run(role="reviewer", excluded_models=("first",))
    with pytest.raises(driver.DriverError, match="model_not_distinct"):
        pool.run(role="reviewer", excluded_models=("second",))
    assert len(pool.calls) == 3


@_LINUX
def test_refuse_another_model_or_unsafe_socket_before_sending_source(pool):
    state = pool.add("expected")
    path = Path(pool.models[0]["socket"])
    state.advertised = "different"
    with pytest.raises(driver.DriverError, match="model_not_distinct"):
        pool.run(before_call=lambda: pytest.fail("Unexpected reservation"))
    assert not pool.calls
    state.advertised = "expected"
    path.chmod(0o666)
    with pytest.raises(driver.DriverError, match="config"):
        pool.run()
    assert not pool.calls


@_LINUX
def test_local_socket_checks_response_deadline_and_cancellation(pool):
    state = pool.add("fixture")
    state.content = "PRIVATE_INVALID_RESPONSE"
    with pytest.raises(driver.DriverError, match="invalid_schema") as exc:
        pool.run()
    assert "PRIVATE" not in repr(exc.value)
    state.content = '{"ok":true}'
    state.extra = {"tool_calls": [dict(name="ignored")]}
    with pytest.raises(driver.DriverError, match="invalid_schema"):
        pool.run()
    state.extra = {}

    def cancelled():
        raise StopTurn("access_revoked")

    with pytest.raises(StopTurn):
        pool.run(before_call=cancelled)
    assert len(pool.calls) == 2
    state.delay = 0.25
    with pytest.raises(driver.DriverError, match="timeout"):
        pool.run(timeout_s=0.1)


@_LINUX
def test_local_job_requires_same_worker_pool_and_never_switches_to_simulation(
    pool, svc, space, monkeypatch
):
    sid, root = space
    code = pool.add("author", ["coder"])
    critic = pool.add("critic", ["reviewer"])

    def decide(data):
        if "Partition" in data["messages"][0]["content"]:
            return json.dumps(
                dict(
                    action="delegate",
                    assignments=[dict(objective="Granska värdet", files=[MODULE])],
                )
            )
        return json.dumps(
            dict(action="edit", edits=[dict(path=MODULE, old="value = 1", new="value = 7")])
        )

    code.fn = decide
    critic.content = json.dumps(dict(action="accept", files=[MODULE]))
    s = svc.code(sid, **PLAN, team=True, local_models=True, apply=True, checkpoint=True)
    mid = _mid(s)
    with monkeypatch.context() as m:
        m.delenv(_KEY)
        assert not svc.store.has_work("mock", mid)
        assert svc.store.claim("mock", mid) is None
        with pytest.raises(MissionError):
            svc.wait(mid, **ADMIN, timeout=1)
    row = _finish(svc, s, "oscar")
    assert row["local_models"] and not row["collaboration"]["simulation"]
    assert row["coding"]["reviewer"] == "critic"
    assert (root / MODULE).read_text().strip() == "value = 7"
    assert row["collaboration"]["calls"] == 3 and len(pool.calls) == 3
    with svc.store.connect() as db:
        raw = json.dumps(svc.store.load(db, mid))
        assert pool.models[0]["socket"] not in raw and "value = 7" not in raw
    monkeypatch.delenv(_KEY)
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=row["coding"]["after"])
    assert (root / MODULE).read_text().strip() == "value = 1"
    assert len(pool.calls) == 3


@_LINUX
def test_standalone_session_and_queued_followup_keep_local_binding(pool, svc):
    model = pool.add("lead", ["planner"])

    def turn(data):
        frame = json.loads(data["messages"][-1]["content"].splitlines()[1])
        if not frame["observations"]:
            return json.dumps(dict(action="read", checks=["support"]))
        return json.dumps(
            dict(
                action="answer",
                summary="Det saknas säkra aktuella uppgifter.",
                evidence=["support"],
            )
        )

    model.fn = turn
    with pytest.raises(MissionError):
        svc.create_session(actor="jonatan", goal=_GOAL, groups=["support"], local_models=True)
    s = svc.create_session(**ADMIN, goal=_GOAL, groups=["support"], local_models=True, solo=True)
    svc.queue_message(s["id"], "queue", **ADMIN, goal="Läs underlaget igen", expected_revision=1)
    s = svc.wait_session(s["id"], **ADMIN, timeout=35)
    assert s["local_models"] and len(s["turns"]) == 2 and all(t["response"] for t in s["turns"])
    assert len(pool.calls) == 4
    fork = svc.fork_session(
        s["id"], **ADMIN, goal="Kontrollera läget", expected_revision=s["revision"]
    )
    assert fork["local_models"]
    row = _finish(svc, fork, "oscar")
    planner = next(task for task in row["tasks"] if task.get("role") == "planner")
    assert planner["route"] == "local_llama" and planner["model"] == "lead"
    assert row["local_models"] and len(pool.calls) == 6


@_LINUX
@needs_browser
@needs_docker
@pytest.mark.skipif(not _TEST_POOL, reason="opt in with AZOM_TEST_AGENT_LOCAL_MODELS")
def test_real_local_team_fixes_and_reverts_a_dynamic_app(svc, space, monkeypatch, docker):
    """Two actual local models, a Git worktree, an offline API and a browser."""
    sid, root = space
    monkeypatch.setenv(_KEY, _TEST_POOL)
    (root / "src").mkdir(exist_ok=True)
    source = SOURCE.replace(b"width: 650px;", b"width: 100%;").replace(b"qty * 43", b"qty * 40")
    (root / APP).write_bytes(source)
    goal = (
        "Change the unit price from 40 to 43 in the order API. "
        "Replace only the expression qty * 40 with qty * 43"
    )
    s = svc.code(
        sid,
        **ADMIN,
        expected_revision=2,
        goal=goal,
        write=[APP],
        app=APP,
        page="/kassa",
        steps=[
            "click #skicka",
            "response POST /api/order",
            "json total 129",
            "text #svar Totalt 129",
        ],
        record_steps=True,
        team=True,
        local_models=True,
        checkpoint=True,
        apply=True,
    )
    result = svc.wait(_mid(s), **ADMIN, timeout=390)
    assert result["status"] == "completed", [t["code"] for t in result["tasks"]]
    report = result["coding"]
    assert not result["collaboration"]["simulation"] and result["collaboration"]["diverse"]
    assert report["reviewed_sha256"] == report["after"]
    assert all(t["route"] == "local_llama" for t in result["tasks"] if t["model"])
    assert report["reviewer"] not in {
        t["model"] for t in result["tasks"] if t["role"] == "code_author"
    }
    assert not report["rounds"][0]["ok"] and report["rounds"][-1]["ok"]
    views = report["rounds"][-1]["views"]
    assert len(views) == 2 and all(v["app_requests"] >= 3 and v["ok"] for v in views)
    assert (root / APP).read_bytes() == source.replace(b"qty * 40", b"qty * 43")
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=report["after"])
    assert (root / APP).read_bytes() == source
    assert docker() == []


@_LINUX
@pytest.mark.skipif(not _TEST_POOL, reason="opt in with AZOM_TEST_AGENT_LOCAL_MODELS")
def test_real_local_team_publishes_reviewed_project_artifact(svc, monkeypatch):
    monkeypatch.setenv(_KEY, _TEST_POOL)
    s = svc.create_session(
        **ADMIN,
        groups=["support"],
        goal="Granska kundservice och föreslå en förbättring med ett tydligt test.",
        local_models=True,
    )
    row = svc.wait(_mid(s), **ADMIN, timeout=300)
    assert row["status"] == "completed", [t["code"] for t in row["tasks"]]
    tasks = [t for t in row["tasks"] if t.get("role")]
    assert all(t["route"] == "local_llama" for t in tasks)
    assert {t["role"] for t in tasks} == {"planner", "specialist", "reviewer", "synthesizer"}
    assert row["collaboration"]["diverse"] and not row["collaboration"]["simulation"]
    assert row["collaboration"]["calls"] >= 5
    reviewer = next(t["model"] for t in tasks if t["role"] == "reviewer")
    assert all(t["model"] != reviewer for t in tasks if t["role"] == "specialist")
    assert row["analysis"] and row["advice"]
    artifact = row["artifacts"][-1]
    assert artifact["current"] and artifact["items"][0]["area"] == "support"
    assert artifact["items"][0]["proposal"] and artifact["items"][0]["verify"]


@_LINUX
@pytest.mark.parametrize("team", [False, True])
def test_local_source_search_uses_author_scope_and_never_persists_matches(svc, space, pool, team):
    sid, root = space
    hint = "IN_MEMORY_TRACE"
    (root / "helper.py").write_text(f"# å {hint}\n", encoding="utf-8")
    (root / "outside.py").write_text(f"# {hint}\n", encoding="utf-8")
    author = pool.add("writer", ["coder"])
    critic = pool.add("review", ["reviewer"])
    critic.content = json.dumps(dict(action="accept", files=[MODULE]))
    requests = []

    def next_step(data):
        frame = json.loads(data["messages"][-1]["content"].splitlines()[2])
        schema = data["response_format"]["schema"]
        if "Partition" in data["messages"][0]["content"]:
            return json.dumps(
                dict(
                    action="delegate",
                    assignments=[dict(files=[MODULE], objective="Justera värdet")],
                )
            )
        requests.append((frame, schema))
        if "search" not in frame["verification"]:
            return json.dumps(dict(action="search", query=hint))
        return json.dumps(
            dict(action="edit", edits=[dict(path=MODULE, old="value = 1", new="value = 4")])
        )

    author.fn = next_step
    s = svc.code(sid, **PLAN, team=team, read=["helper.py"], local_models=True)
    row = _finish(svc, s, "oscar")
    assert len(requests) == 2
    frame, schema = requests[-1]
    matches = frame["verification"]["search"]
    assert not matches["truncated"]
    assert matches["matches"] == [dict(path="helper.py", start=4, line=1, excerpt=f"# å {hint}\n")]
    assert "outside.py" not in json.dumps(frame)
    assert {v["properties"]["action"]["const"] for v in schema["anyOf"]} == (
        {"search", "edit", "stop", "read"} | ({"unchanged"} if team else set())
    )
    assert hint not in json.dumps(row) and hint not in json.dumps(schema)
    with svc.store.connect() as db:
        assert hint not in json.dumps(svc.store.load(db, _mid(s)))


@_LINUX
def test_invalid_local_batch_is_discarded_before_a_single_fresh_attempt(pool, svc, space):
    sid, _ = space
    writer = pool.add("writer", ["coder"])
    edit = dict(path=MODULE, old="value = 1", new="value = 4")

    def decide(data):
        if len(pool.calls) == 1:
            return json.dumps(
                dict(action="edit", edits=[edit, edit | {"new": "PRIVATE_BAD_REPLACEMENT"}])
            )
        return json.dumps(dict(action="edit", edits=[edit]))

    writer.fn = decide
    row = _finish(svc, svc.code(sid, **PLAN, local_models=True), "oscar")
    task = row["tasks"][0]
    assert task["calls"] == 2 and task["failed_routes"] == ["invalid_schema"]
    assert len(pool.calls) == 2
    repair = pool.calls[1][1]
    assert "PRIVATE_BAD_REPLACEMENT" not in json.dumps(repair)
    assert repair["response_format"]["schema"]["anyOf"][0]["properties"]["edits"]["maxItems"] == 1
    assert (
        svc.review_code(sid, **ADMIN, expected_revision=3)["patches"][0]["new"].strip()
        == "value = 4"
    )
    assert "PRIVATE_BAD_REPLACEMENT" not in json.dumps(row)


@_LINUX
@needs_docker
@pytest.mark.skipif(not _TEST_POOL, reason="opt in with AZOM_TEST_AGENT_LOCAL_MODELS")
def test_real_local_team_three_independent_authors_in_three_repositories(
    svc, linked, monkeypatch, docker
):
    """The read-only test reads each actual path from inside the isolated container."""
    sid, trees = linked
    monkeypatch.setenv(_KEY, _TEST_POOL)
    (trees["azom"] / "verify.py").write_text(
        """from pathlib import Path
for name in ("azom/skills/ecom_ops/__init__.py", "api/example.py", "web/example.py"):
    assert Path(name).read_text().strip() == "value = 3"
""",
        encoding="utf-8",
    )
    plan = CROSS | dict(
        authors=3,
        read=["azom/verify.py"],
        commands=[["python3", "azom/verify.py"]],
        goal="Replace the exact line value = 1 with value = 3 in each writable file.",
        local_models=True,
        apply=True,
        checkpoint=True,
    )
    s = svc.code(sid, **plan)
    row = svc.wait(_mid(s), **ADMIN, timeout=420)
    assert row["status"] == "completed", [t["code"] for t in row["tasks"]]
    writers = [t for t in row["tasks"] if t["role"] == "code_author" and t["wave"] == 1]
    assert len(writers) == 3 and {t["paths"][0] for t in writers} == set(CROSS["write"])
    assert all(t["route"] == "local_llama" for t in writers)
    assert row["coding"]["reviewer"] not in {t["model"] for t in writers}
    assert row["coding"]["after"] == row["coding"]["reviewed_sha256"]
    assert not row["coding"]["rounds"][0]["ok"] and row["coding"]["rounds"][-1]["ok"]
    assert _values(trees) == ["value = 3"] * 3
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=row["coding"]["after"])
    assert _values(trees) == ["value = 1"] * 3
    assert docker() == []


_BUTTON = b"""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{display:grid;place-items:center;min-height:84vh}
button{background:#1268e5;width:80vw;height:52vh;color:white;border:0;border-radius:20px;font:bold 48px Arial}</style>
<button id="submit">Reserve</button>"""
_QUESTION = "Is the background of the large button blue?"


@_LINUX
@needs_browser
@needs_docker
@pytest.mark.skipif(not _TEST_VISION, reason="opt in with AZOM_TEST_AGENT_VISION_MODELS")
def test_real_local_vision_distinguishes_mobile_only_mismatch_in_docker(
    svc, space, monkeypatch, docker
):
    sid, root = space
    monkeypatch.setenv(_KEY, _TEST_VISION)
    entry = "booking.py"
    source = b"""import pathlib
async def application(scope,receive,send):
    assert scope["type"]=="http"
    await send({"type":"http.response.start","status":200,"headers":[(b"content-type",b"text/html")]})
    await send({"type":"http.response.body","body":pathlib.Path("page.html").read_bytes()})
"""
    (root / entry).write_bytes(source)
    page = root / "page.html"
    for rev, expected in [(2, ["yes", "no"]), (3, ["yes", "yes"])]:
        override = b"<style>@media(max-width:600px){button{background:#fbcb04}}</style>"
        page.write_bytes(_BUTTON + (override if rev == 2 else b""))
        s = svc.code(
            sid,
            **ADMIN,
            goal="Check the reservation screen.",
            expected_revision=rev,
            local_models=True,
            read=[entry, "page.html"],
            app=entry,
            page="/",
            steps=["visible #submit"],
            visual_check=_QUESTION,
        )
        result = svc.wait(_mid(s), **ADMIN, timeout=220)
        check = result["coding"]["rounds"][0]
        assert [v["visual"]["answer"] for v in check["views"]] == expected
        assert result["status"] == ("failed" if rev == 2 else "completed")
        assert check["browser"] == ("visual_mismatch" if rev == 2 else "passed")
        assert result["collaboration"]["calls"] == 2 and not result["collaboration"]["simulation"]
        configured = {
            driver.canonical_model(m["id"])
            for m in json.loads(_TEST_VISION)
            if m.get("roles") == ["visual"]
        }
        assert {v["visual"]["model"] for v in check["views"]} <= configured
        assert not result["coding"]["applied"]
        assert docker() == []


def _screen(size=(390, 844)):
    from io import BytesIO

    image = pytest.importorskip("PIL.Image")
    from PIL.PngImagePlugin import PngInfo

    meta = PngInfo()
    meta.add_text("comment", "discarded-test-metadata")
    data = BytesIO()
    image.new("RGB", size, "#1268e5").save(data, format="PNG", pnginfo=meta)
    return data.getvalue()


def _inspect_case(pool, **overrides):
    from ecom_ops.orchestration import visual_review

    request = dict(
        role="visual",
        messages=[
            {"role": "system", "content": "Assess the screenshot."},
            {"role": "user", "content": _QUESTION},
        ],
        validator=visual_review._validate,
        local_schema=visual_review._SCHEMA,
        local_image=_screen(),
    )
    return pool.run(**(request | overrides))


@_LINUX
def test_screenshot_requires_explicit_single_purpose_socket_and_verified_vision_support(pool):
    import base64

    pool.add("coder")
    assert not local_inference.visual_enabled()
    with pytest.raises(driver.DriverError, match="config"):
        _inspect_case(pool)
    visual = pool.add("eyes", ["visual"])
    assert local_inference.visual_enabled()
    with pytest.raises(driver.DriverError, match="config"):
        _inspect_case(pool)
    visual.vision = True
    for changes in [
        {"role": "coder"},
        {"local_pool": None},
        {"local_image": None},
        {"local_image": b"bad"},
        {"local_image": _screen((10, 20))},
        {"local_image": "https://example.invalid/photo"},
        {"messages": [dict(role="user", content=_QUESTION)]},
    ]:
        with pytest.raises(driver.DriverError, match="config"):
            _inspect_case(pool, **changes)
    assert not pool.calls
    visual.content = '{"answer":"yes"}'
    result = _inspect_case(pool)
    assert result["decision"] == "yes" and result["model"] == "eyes"
    assert len(pool.calls) == 1
    model, request = pool.calls[0]
    assert model == "eyes" and request["max_tokens"] == 48
    media, text = request["messages"][1]["content"]
    assert text == {"type": "text", "text": _QUESTION}
    uri = media["image_url"]["url"]
    assert uri.startswith("data:image/png;base64,")
    png = base64.b64decode(uri.partition(",")[2], validate=True)
    assert png.startswith(b"\x89PNG") and b"discarded-test-metadata" not in png


@_LINUX
def test_mixed_visual_and_general_model_privileges_are_rejected(monkeypatch):
    monkeypatch.setenv(
        _KEY, json.dumps([dict(id="mixed", roles=["visual", "reviewer"], socket="/tmp/unit.sock")])
    )
    assert local_inference.pool_id() is None


@pytest.mark.parametrize(
    "value",
    [
        "true",
        "[]",
        '{"answer":true}',
        '{"answer":"yes","answer":"no"}',
        '{"answer":"yes","extra":0}',
        '{"answer":"ok"}',
        "yes",
        '{"answer":"YES"}',
    ],
)
def test_local_visual_verdict_has_no_free_text_or_ambiguous_success(value):
    from ecom_ops.orchestration.visual_review import _validate

    with pytest.raises(ValueError):
        _validate(value)


@_LINUX
def test_visual_config_requires_page_and_explicit_inference(svc, space, pool):
    sid, root = space
    (root / "page.html").write_bytes(_BUTTON)
    opts = dict(
        **ADMIN,
        goal="Check the reservation screen.",
        expected_revision=2,
        local_models=True,
        read=["page.html"],
        page="page.html",
        visual_check=_QUESTION,
    )
    pool.add("coder")
    with pytest.raises(MissionError):
        svc.code(sid, **opts)
    pool.add("eyes", ["visual"])
    for changes in [
        dict(local_models=False),
        dict(visual_check="test@example.org"),
        dict(page=None, commands=[["python", "-V"]]),
    ]:
        with pytest.raises(MissionError):
            svc.code(sid, **(opts | changes))
    assert not pool.calls and svc.session(sid, **ADMIN)["revision"] == 2


@_LINUX
@needs_browser
@pytest.mark.parametrize("answer", ["no", "uncertain", "unparseable"])
def test_negative_or_invalid_image_check_cannot_be_approved(svc, space, pool, answer):
    sid, root = space
    (root / "page.html").write_bytes(_BUTTON)
    eyes = pool.add("eyes", ["visual"])
    eyes.vision = True
    eyes.content = json.dumps({"answer": answer})
    s = svc.code(
        sid,
        **ADMIN,
        goal="Inspect the interface.",
        expected_revision=2,
        local_models=True,
        read=["page.html"],
        page="page.html",
        visual_check=_QUESTION,
    )
    row = svc.wait(_mid(s), **ADMIN, timeout=45)
    assert row["status"] == "failed" and not row["coding"]["applied"]
    report = row["coding"]["rounds"][0]
    assert not report["ok"]
    if answer == "unparseable":
        assert (
            report["browser"] == "visual_unavailable"
            and row["tasks"][0]["code"] == "invalid_schema"
        )
        assert len(pool.calls) == 1
    else:
        assert report["browser"] == "visual_mismatch"
        assert [v["visual"]["answer"] for v in report["views"]] == [answer, answer]
        assert len(pool.calls) == 2
    assert "apply_code" not in svc.session(sid, **ADMIN)["available_actions"]
    assert "data:image/" not in json.dumps(row)
    with svc.store.connect() as db:
        raw = db.execute("SELECT snapshot FROM missions WHERE id=?", (_mid(s),)).fetchone()[0]
        assert "data:image" not in raw and "unparseable" not in raw


@_LINUX
@needs_browser
@needs_docker
@pytest.mark.skipif(
    not _TEST_VISION or os.environ.get("AZOM_TEST_AGENT_NODE") != "1",
    reason="opt in with AZOM_TEST_AGENT_VISION_MODELS and a pinned Node image",
)
def test_real_three_models_repair_node_screen_then_review_and_undo(svc, space, monkeypatch, docker):
    """Use a separate local vision model, editor and reviewer on synthetic files."""
    sid, root = space
    monkeypatch.setenv(_KEY, _TEST_VISION)
    app = b"""import fs from 'node:fs';
export function fetch(req) {
  const page = fs.readFileSync('index.html', 'utf8');
  const css = fs.readFileSync('style.css', 'utf8');
  return new Response(page.replace('STYLESHEET',css), {headers:{'content-type':'text/html'}});
}
"""
    index = (
        b'<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
        b'<style>STYLESHEET</style><button id="submit">Reserve</button>'
    )
    before = (
        b"body{display:grid;place-items:center;min-height:84vh}\n"
        b"button{background:#fbcb04;width:80vw;height:52vh;color:white;border:0;border-radius:20px;font:bold 48px Arial}\n"
    )
    (root / "server.mjs").write_bytes(app)
    (root / "index.html").write_bytes(index)
    (root / "style.css").write_bytes(before)
    s = svc.code(
        sid,
        **ADMIN,
        expected_revision=2,
        goal="Change the button background color from #fbcb04 to #1268e5. Replace only #fbcb04 with #1268e5.",
        team=True,
        local_models=True,
        checkpoint=True,
        apply=True,
        write=["style.css"],
        read=["index.html", "server.mjs"],
        app="server.mjs",
        page="/",
        steps=["visible #submit"],
        visual_check=_QUESTION,
    )
    row = svc.wait(_mid(s), **ADMIN, timeout=430)
    assert row["status"] == "completed", [t["code"] for t in row["tasks"]]
    report = row["coding"]
    first, last = report["rounds"][0], report["rounds"][-1]
    assert first["browser"] == "visual_mismatch" and last["browser"] == "passed"
    assert [v["visual"]["answer"] for v in first["views"]] == ["no", "no"]
    assert [v["visual"]["answer"] for v in last["views"]] == ["yes", "yes"]
    author = next(t["model"] for t in row["tasks"] if t["role"] == "code_author")
    assert len({author, report["reviewer"], last["views"][0]["visual"]["model"]}) == 3
    assert 7 <= row["collaboration"]["calls"] <= 24
    assert report["applied"] and report["reviewed_sha256"] == report["after"]
    assert (root / "style.css").read_bytes() == before.replace(b"#fbcb04", b"#1268e5")
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=report["after"])
    assert (root / "style.css").read_bytes() == before
    assert (root / "index.html").read_bytes() == index and (root / "server.mjs").read_bytes() == app
    assert docker() == []


def _two_writers(svc, space, pool):
    sid, root = space
    (root / "other.py").write_text("value = 1\n", encoding="utf-8")
    files = [MODULE, "other.py"]
    plan = PLAN | dict(write=files, team=True, authors=2, distinct_authors=True, local_models=True)
    lead = pool.add("alpha", ["coder"])
    peer = pool.add("beta", ["coder"])

    def decide(request):
        if "Partition" in request["messages"][0]["content"]:
            return json.dumps(
                dict(
                    action="delegate",
                    assignments=[dict(files=[path], objective="Justera värdet") for path in files],
                )
            )
        frame = json.loads(request["messages"][-1]["content"].splitlines()[2])
        (name,) = frame["writable"]
        return json.dumps(
            dict(action="edit", edits=[dict(path=name, old="value = 1", new="value = 3")])
        )

    lead.fn = peer.fn = decide
    review = pool.add("independent", ["reviewer"])
    review.content = json.dumps(dict(action="accept", files=files))
    return sid, plan, lead, peer


@_LINUX
def test_distinct_writers_claim_concurrently_and_review_with_a_third_model(svc, space, pool):
    sid, plan, lead, peer = _two_writers(svc, space, pool)
    barrier = threading.Barrier(2)
    original = lead.fn

    def wait_for_peer(data):
        if "Partition" not in data["messages"][0]["content"]:
            barrier.wait(timeout=8)
        return original(data)

    lead.fn = peer.fn = wait_for_peer
    row = _finish(svc, svc.code(sid, **plan), "oscar")
    authors = [t for t in row["tasks"] if t["role"] == "code_author"]
    assert row["coding"]["distinct_authors"] and len(authors) == 2
    assert {t["model"] for t in authors} == {"alpha", "beta"}
    assert row["coding"]["reviewer"] == "independent" and row["collaboration"]["calls"] == 4
    assert not barrier.broken
    assert "_claimed_models" not in json.dumps(row)
    with svc.store.connect() as db:
        tasks = svc.store.load(db, row["id"])["tasks"]
        assert all(
            t["_claimed_models"] == [t["model"]] for t in tasks if t["role"] == "code_author"
        )


@_LINUX
def test_distinct_writers_do_not_fall_back_to_a_sibling_on_failure(svc, space, pool):
    sid, plan, _, peer = _two_writers(svc, space, pool)
    peer.status = 429
    started = svc.code(sid, **(plan | dict(apply=True)))
    row = svc.wait(_mid(started), **ADMIN, timeout=30)
    assert row["status"] == "failed" and not row["coding"]["applied"]
    assert sum(name == "alpha" for name, _ in pool.calls) <= 2
    assert not any(name == "independent" for name, _ in pool.calls)
    assert (space[1] / "other.py").read_text().strip() == "value = 1"
    assert (space[1] / MODULE).read_text().strip() == "value = 1"


@_LINUX
def test_distinct_writer_setup_counts_real_aliases_and_leaves_an_independent_reviewer(
    svc, space, pool
):
    sid, _ = space
    opts = PLAN | dict(
        team=True, write=[MODULE, "other.py"], authors=2, distinct_authors=True, local_models=True
    )
    pool.add("editor")
    pool.add("editor-latest")
    pool.add("review")
    with pytest.raises(MissionError):
        svc.code(sid, **opts)
    pool.add("other")
    for changes in (
        dict(authors=None),
        dict(authors=1),
        dict(distinct_authors=1),
        dict(local_models=False),
    ):
        with pytest.raises(MissionError):
            svc.code(sid, **(opts | changes))
    assert not pool.calls
    created = svc.code(sid, **opts)
    with svc.store.connect() as db:
        assert svc.store.load(db, _mid(created))["_coding"]["reserved_reviewer"] == "other"


@_LINUX
def test_model_claim_denial_or_cancellation_precedes_inference_reservation(pool):
    pool.add("writer")
    pool.add("other")
    reservations = []
    result = pool.run(
        claim_model=lambda name: name == "other",
        before_call=lambda: reservations.append(1),
    )
    assert result["model"] == "other" and len(reservations) == len(pool.calls) == 1
    assert pool.calls[0][0] == "other"
    with pytest.raises(driver.DriverError, match="model_not_distinct"):
        pool.run(claim_model=lambda name: False, before_call=lambda: reservations.append(1))

    def stop(name):
        raise StopTurn("access_revoked")

    with pytest.raises(StopTurn):
        pool.run(claim_model=stop, before_call=lambda: reservations.append(1))
    assert len(reservations) == len(pool.calls) == 1


@_LINUX
@needs_docker
@pytest.mark.skipif(not _TEST_DISTINCT, reason="opt in with AZOM_TEST_AGENT_DISTINCT_MODELS")
def test_real_different_editor_models_share_one_cross_repository_acceptance_check(
    svc, linked, monkeypatch, docker
):
    sid, trees = linked
    monkeypatch.setenv(_KEY, _TEST_DISTINCT)
    (trees["azom"] / "verify.py").write_text(
        """from pathlib import Path
for name in ("api/example.py", "web/example.py"):
    assert Path(name).read_text().strip() == "value = 3"
""",
        encoding="utf-8",
    )
    plan = CROSS | dict(
        write=["api/example.py", "web/example.py"],
        authors=2,
        distinct_authors=True,
        read=["azom/verify.py"],
        commands=[["python3", "azom/verify.py"]],
        goal="Replace the exact line value = 1 with value = 3 in each writable file.",
        local_models=True,
        apply=True,
        checkpoint=True,
    )
    s = svc.code(sid, **plan)
    row = svc.wait(_mid(s), **ADMIN, timeout=360)
    assert row["status"] == "completed", [t["code"] for t in row["tasks"]]
    writers = [t for t in row["tasks"] if t["role"] == "code_author" and t["wave"] == 1]
    assert len({t["model"] for t in writers}) == len(writers) == 2
    assert {t["paths"][0] for t in writers} == set(plan["write"])
    assert row["coding"]["reviewer"] not in {t["model"] for t in writers}
    assert row["coding"]["after"] == row["coding"]["reviewed_sha256"]
    assert not row["coding"]["rounds"][0]["ok"] and row["coding"]["rounds"][-1]["ok"]
    assert _values(trees) == ["value = 1", "value = 3", "value = 3"]
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=row["coding"]["after"])
    assert _values(trees) == ["value = 1"] * 3 and docker() == []


@_LINUX
@needs_docker
@pytest.mark.skipif(not _TEST_POOL, reason="opt in with AZOM_TEST_AGENT_LOCAL_MODELS")
def test_real_local_team_discovers_the_implementation_before_editing(
    svc, space, monkeypatch, docker
):
    from test_agent_workspaces import _git

    sid, root = space
    monkeypatch.setenv(_KEY, _TEST_POOL)
    (root / "store").mkdir()
    for module, content in (
        ("prices.py", b"def unit_price():\n    return 40\n"),
        ("taxes.py", b"def tax_rate():\n    return 12\n"),
        ("stock.py", b"def quantity():\n    return 8\n"),
    ):
        (root / "store" / module).write_bytes(content)
    _git(root, "add", "store")
    (root / "verify.py").write_text(
        "from store.prices import unit_price\nassert unit_price() == 43\n", encoding="utf-8"
    )
    plan = PLAN | dict(
        write=None,
        edit_under=["store"],
        read=["verify.py"],
        commands=[["python3", "verify.py"]],
        goal="Change only the function unit_price. Replace return 40 with return 43. No extra dependencies are needed.",
        local_models=True,
        team=True,
        apply=True,
        checkpoint=True,
    )
    before = {p.name: p.read_bytes() for p in (root / "store").glob("*.py")}
    row = svc.wait(_mid(svc.code(sid, **plan)), **ADMIN, timeout=320)
    assert row["status"] == "completed", [t["code"] for t in row["tasks"]]
    result = row["coding"]
    assert result["selection"]["write"] == ["store/prices.py"]
    assert row["tasks"][0]["role"] == "code_scout" and row["tasks"][0]["calls"] >= 1
    assert not result["rounds"][0]["ok"] and result["rounds"][-1]["ok"]
    assert result["reviewed_sha256"] == result["after"]
    assert (root / "store/prices.py").read_bytes() == before["prices.py"].replace(b"40", b"43")
    for name in ("taxes.py", "stock.py"):
        assert (root / "store" / name).read_bytes() == before[name]
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=result["after"])
    assert before == {p.name: p.read_bytes() for p in (root / "store").glob("*.py")}
    assert docker() == []


@_LINUX
def test_editor_gets_progress_after_repeated_inspection_and_a_final_decision_only(svc, space, pool):
    sid, _ = space
    writer = pool.add("writer", ["coder"])
    critic = pool.add("critic", ["reviewer"])
    critic.content = json.dumps(dict(action="accept", files=[MODULE]))
    frames = []

    def turn(data):
        if "Partition" in data["messages"][0]["content"]:
            return json.dumps(
                dict(
                    action="delegate",
                    assignments=[dict(objective="Justera värdet", files=[MODULE])],
                )
            )
        view = json.loads(data["messages"][-1]["content"].splitlines()[2])
        allowed = {
            item["properties"]["action"]["const"]
            for item in data["response_format"]["schema"]["anyOf"]
        }
        frames.append((view.get("recent_actions", []), allowed))
        if len(frames) < 3:
            return json.dumps(dict(action="search", query="PRIVATE_QUERY"))
        if len(frames) == 3:
            return json.dumps(dict(action="read", path=MODULE, start=0))
        return json.dumps(
            dict(action="edit", edits=[dict(path=MODULE, old="value = 1", new="value = 4")])
        )

    writer.fn = turn
    s = svc.code(sid, **PLAN, team=True, allow_commands=True, local_models=True)
    row = _finish(svc, s, "oscar")
    assert len(frames) == 4
    assert "search" in frames[1][1] and "search" not in frames[2][1]
    assert frames[3] == (["search", "search", "read"], {"edit", "unchanged", "stop"})
    task = next(t for t in row["tasks"] if t["role"] == "code_author")
    assert task["actions"] == ["search", "search", "read", "edit"]
    assert task["calls"] == 4
    assert "PRIVATE_QUERY" not in json.dumps(row)
    with svc.store.connect() as db:
        assert "PRIVATE_QUERY" not in json.dumps(svc.store.load(db, _mid(s)))


@_LINUX
@pytest.mark.skipif(not _TEST_POOL, reason="opt in with AZOM_TEST_AGENT_LOCAL_MODELS")
def test_real_local_model_asks_before_prioritising_support(svc, monkeypatch):
    monkeypatch.setenv(_KEY, _TEST_POOL)
    s = svc.create_session(
        **ADMIN,
        groups=["support"],
        goal="Fråga mig först om jag vill prioritera kortare svarstid eller tydligare svar för kundservice. Läs sedan support och ge ett förslag.",
        local_models=True,
        interactive=True,
        solo=True,
    )
    mid = _mid(s)
    paused = svc.wait_session(s["id"], **ADMIN, timeout=180)
    assert paused["status"] == "paused", [v["code"] for v in svc.get(mid, **ADMIN)["tasks"]]
    questions = paused["turns"][0]["questions"]
    assert len(questions) == 1 and questions[0]["open"]
    svc.answer(
        s["id"],
        **ADMIN,
        text="Prioritera kortare svarstid",
        question_id=questions[0]["id"],
        expected_revision=paused["revision"],
    )
    done = svc.wait_session(s["id"], **ADMIN, timeout=180)
    assert done["status"] == "completed" and done["turns"][0]["response"]
    row = svc.get(mid, **ADMIN)
    assert row["collaboration"]["calls"] >= 3 and not row["collaboration"]["simulation"]
    assert all(t["route"] == "local_llama" for t in row["tasks"] if t.get("role"))
    assert any(t["id"] == "support" and t["status"] == "succeeded" for t in row["tasks"])
