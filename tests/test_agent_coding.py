"""Real temporary Git worktrees and synthetic coding decisions. No live model or remote."""

from __future__ import annotations

import json
import sys

import pytest

from ecom_ops.orchestration import MissionError, code_decisions, coding, command_box, worker
from ecom_ops.orchestration.sessions import SessionService
from test_agent_browser_check import needs_browser
from test_agent_command_box import _TEST_BWRAP
from test_agent_sessions import ADMIN, GIT, _finish, _mid
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_agent_sessions import _post_data, _start
from test_dashboard_missions import ADMIN as AUTH
from test_dashboard_missions import VIEWER
from test_dashboard_missions import client as client
from test_team_driver import team as team

MODULE = "skills/ecom_ops/__init__.py"
CHECK = ["python", "-m", "py_compile", MODULE]
PLAN = dict(
    **ADMIN,
    goal='Byt "value = 1" mot "value = 3"',
    expected_revision=2,
    write=[MODULE],
    commands=[CHECK],
)
PAGE = b'<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><style>body{margin:0}main{width: 900px; background:#074094;color:white;font:24px sans-serif}</style><main>Example</main>'


@pytest.fixture
def space(svc, repo):
    s = svc.create_session(**GIT)
    _finish(svc, s, "oscar")
    root = svc.base / "agent-workspaces" / s["id"]
    return s["id"], root


def test_preview_apply_restart_and_replay(svc, space, repo):
    sid, root = space
    baseline = (root / MODULE).read_bytes()
    s = svc.code(sid, **PLAN, idempotency_key="test-code")
    mid = _mid(s)
    assert svc.get(mid, **ADMIN)["available_actions"] == ["cancel"]
    assert _mid(svc.code(sid, **PLAN, idempotency_key="test-code")) == mid
    with pytest.raises(MissionError):
        svc.code(sid, **PLAN, idempotency_key="test-code", apply=True)
    for act in ("pause", "retry"):
        with pytest.raises(MissionError):
            svc.control(mid, act, **ADMIN)
    result = _finish(SessionService(svc.base, background=False), s, "oscar")
    job = result["coding"]
    assert result["available_actions"] == [] and job["mode"] == "preview"
    assert not job["applied"] and (root / MODULE).read_bytes() == baseline
    assert [r["ok"] for r in job["rounds"]] == [True, True]
    assert job["before"] != job["after"] and result["collaboration"]["calls"] == 1
    s = svc.code(sid, **(PLAN | dict(expected_revision=3, apply=True)))
    assert _finish(svc, s, "oscar")["coding"]["applied"]
    assert (root / MODULE).read_text().strip() == "value = 3"
    assert (repo / MODULE).read_text().strip() == "value = 1"
    assert svc.session(sid, **ADMIN)["workspace"]["dirty"]
    with pytest.raises(MissionError):
        svc.code(sid, **PLAN)


def test_failed_checks_and_external_change_do_not_write(svc, space):
    sid, root = space
    opts = PLAN | dict(apply=True, goal='Byt "value = 1" mot "value ="')
    s = svc.code(sid, **opts)
    result = svc.wait(_mid(s), **ADMIN, timeout=10)
    assert result["status"] == "failed" and not result["coding"]["applied"]
    assert result["coding"]["rounds"][-1]["commands"][0]["exit_code"] == 1
    assert (root / MODULE).read_text().strip() == "value = 1"
    s = svc.code(sid, **(PLAN | dict(apply=True, expected_revision=3)))
    (root / MODULE).write_text("value = 9")
    result = svc.wait(_mid(s), **ADMIN, timeout=10)
    assert result["status"] == "failed" and not result["coding"]["rounds"]
    assert (root / MODULE).read_text() == "value = 9"


@needs_browser
def test_visual_job_and_image_access(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    assert finish_ui(path, AUTH)["status"] == "completed"
    sid = path.rsplit("/", 1)[1]
    service = SessionService()
    root = service.base / "agent-workspaces" / sid
    (root / "index.html").write_bytes(
        PAGE.replace(b"width: 900px;", b"text-align:right;width: 900px;")
        + b"""
    <button id="open" onclick="document.getElementById('panel').hidden=false">Open</button>
    <div id="panel" hidden><img src="logo.svg"> Information</div>"""
    )
    (root / "logo.svg").write_bytes(
        b'<svg width="8" height="8" xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8"/></svg>'
    )
    endpoint = path + "/code"
    fields = _post_data(client.get(path, auth=AUTH), endpoint)
    options = dict(
        **fields,
        goal="Anpassa sidan för mobil",
        write="index.html",
        page="index.html",
        read="logo.svg",
        max_change_percent="100",
        steps="hidden #panel\nclick #open\nvisible #panel",
        record_steps="1",
        apply="1",
    )
    assert client.post(endpoint, auth=AUTH, data=options | dict(apply="true")).status_code == 400
    assert client.post(endpoint, auth=VIEWER, data=options).status_code == 403
    assert client.post(endpoint, auth=AUTH, data=options).status_code == 303
    # The baseline and candidate each have an independent 45-second browser budget.
    pending = service.session(sid, **ADMIN, channel="dashboard")
    row = service.wait(_mid(pending), **ADMIN, channel="dashboard", timeout=110)
    assert row["status"] == "completed", row["tasks"]
    before, after = row["coding"]["rounds"]
    assert not before["ok"] and after["ok"] and row["coding"]["applied"]
    assert after["views"][0]["failed_step"] == 0 and row["coding"]["steps"][-1] == "visible #panel"
    assert b"min(100%" in (root / "index.html").read_bytes()
    html = client.get(path, auth=AUTH).get_data(as_text=True)
    assert "För brett innehåll" in html and "Sparat i arbetsytan" in html
    link = f"/ops/sessions/images/{row['id']}/0-390.png"
    assert row["coding"]["max_change_percent"] == 100
    assert after["views"][1]["difference"]["pixels"] > 0
    film = link.replace("0-390.png", "1-390-step-3.png")
    assert film in html and "Visa bildserie" in html
    assert client.get(film, auth=AUTH).mimetype == "image/png"
    assert client.get(film, auth=VIEWER).status_code == 404
    assert client.get(film.replace("step-3", "step-7"), auth=AUTH).status_code == 404
    overlay = link.replace("0-390.png", "1-390-diff.png")
    assert overlay in html and "Visa ändrade pixlar" in html
    assert client.get(overlay, auth=VIEWER).status_code == 404
    assert client.get(overlay, auth=AUTH).mimetype == "image/png"
    assert link in html and client.get(link).status_code == 401
    assert client.get(link, auth=VIEWER).status_code == 404
    response = client.get(link, auth=AUTH)
    assert response.data.startswith(b"\x89PNG") and response.mimetype == "image/png"
    assert "no-store" in response.headers["Cache-Control"]
    assert client.get(link.replace("0-", "3-"), auth=AUTH).status_code == 404
    assert client.get(link.replace("0-", "x-"), auth=AUTH).status_code == 404


def test_agent_corrects_a_failed_edit_and_launches_diagnostic(svc, space, monkeypatch):
    sid, root = space
    hidden = "DO_NOT_PERSIST_INPUT"
    (root / "sample.py").write_text(f"# {hidden}\n")
    seen = []

    def decide(row, files, feedback, focus, step, reserve, timeout):
        reserve()
        seen.append((feedback, focus))
        decisions = [
            dict(action="read", path="sample.py", start=1),
            dict(action="run", argv=CHECK),
            dict(action="edit", edits=[dict(path=MODULE, old="value = 1", new="value =")]),
            dict(
                action="edit",
                edits=[
                    dict(path=MODULE, old="value =", new="value = 9"),
                    dict(path="added.py", old="", new="result = 9\n"),
                ],
            ),
        ]
        decision = code_decisions.parse(json.dumps(decisions[step]), row["_coding"], files)
        return dict(
            decision=decision,
            model="test-model",
            route="test",
            failed_routes=["rate_limit"] if step == 1 else [],
            cost_usd=0.01,
        )

    monkeypatch.setattr(code_decisions, "decide", decide)
    s = svc.code(
        sid,
        **(
            PLAN
            | dict(write=[MODULE, "added.py"], read=["sample.py"], allow_commands=True, apply=True)
        ),
    )
    row = _finish(svc, s, "oscar")
    assert [r["ok"] for r in row["coding"]["rounds"]] == [True, False, True]
    assert seen[1][1]["path"] == "sample.py" and seen[2][0]["diagnostic"]["ok"]
    assert "SyntaxError" in seen[3][0]["output"][0]
    assert row["tasks"][0]["failed_routes"] == ["rate_limit"]
    assert row["collaboration"]["calls"] == 4 and row["collaboration"]["cost_usd"] == 0.04
    assert (root / MODULE).read_text().strip() == "value = 9"
    assert (root / "added.py").read_text() == "result = 9\n"
    with svc.store.connect() as db:
        raw = json.dumps(svc.store.load(db, row["id"]))
        assert hidden not in raw and "SyntaxError" not in raw and "value = 9" not in raw


def test_cancellation_and_downgrade_block_publish(svc, space, monkeypatch):
    sid, root = space
    s = svc.code(sid, **PLAN, apply=True)
    mid = _mid(s)
    original = command_box.run

    def cancel(files, *args, **kwargs):
        result = original(files, *args, **kwargs)
        if b"value = 3" in files[MODULE]:
            svc.control(mid, "cancel", **ADMIN)
        return result

    monkeypatch.setattr(command_box, "run", cancel)
    assert svc.wait(mid, **ADMIN, timeout=10)["status"] == "cancelled"
    assert (root / MODULE).read_text().strip() == "value = 1"
    rev = svc.session(sid, **ADMIN)["revision"]
    s = svc.code(sid, **(PLAN | dict(expected_revision=rev, apply=True)))
    row, task = svc.store.claim("mock", _mid(s))
    monkeypatch.setattr("ecom_ops.orchestration.sessions.workspace_allowed", lambda _: False)
    worker._run(svc.store, row, task)
    assert svc.get(_mid(s), **ADMIN)["tasks"][0]["code"] == "access_revoked"
    assert (root / MODULE).read_text().strip() == "value = 1"


def test_scope_and_bad_commands(svc, space, monkeypatch):
    from ecom_ops.runtime_env import overlay_key_allowed

    sid, root = space
    for name in ("AZOM_AGENT_CODING_ENABLED", "AZOM_AGENT_COMMAND_IMAGE", "AZOM_AGENT_BWRAP"):
        assert not overlay_key_allowed(name)
    for invalid in [
        dict(write=["../a.py"]),
        dict(write=[".env"]),
        dict(actor="jonatan"),
        dict(channel="telegram", peer_id="123"),
        dict(commands=[]),
        dict(commands=["cmd"]),
        dict(read=[MODULE]),
        dict(read=["missing.py"]),
        dict(commands=[["python", "-c", "print(1)"]]),
        dict(commands=[["test", "--token", "abc"]]),
        dict(commands=[CHECK] * 5),
        dict(allow_commands=True, write=[], read=[MODULE]),
        dict(apply=1),
        dict(page="https://invalid.invalid"),
        dict(page=MODULE),
    ]:
        with pytest.raises(MissionError):
            svc.code(sid, **(PLAN | invalid))
    with pytest.raises(MissionError):
        coding.parse_commands(["bogus"])
    s = svc.code(sid, **(PLAN | dict(read=[MODULE], write=[])))
    with monkeypatch.context() as m:
        m.setattr("ecom_ops.orchestration.store.coding_enabled", lambda _: False)
        assert not svc.store.has_work("mock", _mid(s))
        assert not svc.store.claim("mock", _mid(s))
        with pytest.raises(MissionError):
            svc.wait(_mid(s), **ADMIN, timeout=2)
    result = _finish(svc, s, "oscar")
    assert result["coding"]["mode"] == "verify" and result["collaboration"]["calls"] == 0


def test_bound_preview_approval(svc, space):
    sid, root = space
    s = svc.code(sid, **PLAN)
    _finish(svc, s, "oscar")
    args = dict(**ADMIN, expected_revision=s["revision"])
    proposal = svc.review_code(sid, **args)
    assert proposal["patches"][0]["new"].strip() == "value = 3"
    for overrides in [dict(actor="jonatan"), dict(expected_revision=1)]:
        with pytest.raises(MissionError):
            svc.review_code(sid, **(args | overrides))
    with pytest.raises(MissionError):
        svc.apply_code(sid, **args, sha256="0" * 64)
    old = (root / MODULE).read_bytes()
    (root / MODULE).write_text("value = 4")
    with pytest.raises(MissionError):
        svc.apply_code(sid, **args, sha256=proposal["sha256"])
    (root / MODULE).write_bytes(old)
    done = svc.apply_code(sid, **args, sha256=proposal["sha256"])
    assert done["turns"][-1]["coding"]["applied"]
    assert "apply_code" not in done["available_actions"]
    assert (root / MODULE).read_text().strip() == "value = 3"
    with pytest.raises(MissionError):
        svc.apply_code(sid, **args, sha256=proposal["sha256"])


def test_commit_failure_rolls_back(svc, space, monkeypatch):
    from ecom_ops.orchestration.store import Store

    sid, root = space
    prior = Store.save

    def fail(db, row):
        if row.get("coding", {}).get("applied"):
            raise OSError("private-error-payload")
        prior(db, row)

    monkeypatch.setattr(Store, "save", staticmethod(fail))
    mid = _mid(svc.code(sid, **PLAN, apply=True))
    row = svc.wait(mid, **ADMIN, timeout=10)
    assert row["status"] == "failed" and not row["coding"]["applied"]
    assert (root / MODULE).read_text().strip() == "value = 1"
    assert "private-error-payload" not in json.dumps(row)


def test_dashboard_preview_and_confirmation(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    finish_ui(path, AUTH)
    endpoint = path + "/code"
    fields = _post_data(client.get(path, auth=AUTH), endpoint)
    options = dict(**fields, goal=PLAN["goal"], write=MODULE, commands=json.dumps(CHECK))
    assert client.post(endpoint, auth=AUTH, data=options).status_code == 303
    row = finish_ui(path, AUTH)
    assert row["status"] == "completed"
    task_page = client.get("/ops/missions/" + row["id"], auth=AUTH)
    assert task_page.status_code == 200 and "Visa kontroller och ändringar" in task_page.get_data(
        as_text=True
    )
    assert client.get(path + "/diff", auth=VIEWER).status_code == 404
    page = client.get(path + "/diff", auth=AUTH)
    assert b"value = <mark>3</mark>" in page.data and b"value = <mark>1</mark>" in page.data
    apply = path + "/apply_code"
    fields = _post_data(page, apply)
    assert client.post(apply, auth=AUTH, data=fields).status_code == 303
    assert client.get(path + "/diff", auth=AUTH).status_code == 303
    assert client.post(apply, auth=AUTH, data=fields).status_code == 303
    assert finish_ui(path, AUTH)["coding"]["applied"]


def test_ops_cli_coding(repo, capsys):
    from ecom_ops.cli import main

    def run(*args):
        assert main(["--mock", "--actor", "oscar", "ops", "missions", "session", *args]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"]
        return data

    s = run("start", "--groups", "codebase", "--goal", GIT["goal"], "--worktree")
    listing = run("files", s["id"], "--revision", str(s["revision"]), "--query", "skills/")
    assert listing["files"] == [dict(path=MODULE, read_only=False)]
    s = run(
        "code",
        s["id"],
        "--revision",
        str(s["revision"]),
        "--git-state",
        listing["git_state"],
        "--goal",
        PLAN["goal"],
        "--write",
        MODULE,
        "--command",
        json.dumps(CHECK),
    )
    rev = [s["id"], "--revision", str(s["revision"])]
    proposal = run("diff", *rev)
    assert proposal["patches"][0]["path"] == MODULE
    assert run("apply-code", *rev, "--sha256", proposal["sha256"])["workspace"]["dirty"]


def test_coder_route_uses_real_profile_and_synthetic_transport(team):
    row = dict(
        mode="live",
        goal="Lägg till en funktion",
        _coding=dict(write=["src.py"], read=[], commands=[CHECK], allow_commands=False, page=None),
    )
    text = "print(1)\n" + "# test text\n" * 8000
    change = dict(action="edit", edits=[dict(path="src.py", old="print(1)", new="print(2)")])
    team.add("chatgpt_oauth", value=json.dumps(change), cost=0.01)
    decision = code_decisions.decide(
        row,
        {"src.py": text.encode()},
        {"ok": False},
        dict(path="src.py", start=0),
        1,
        lambda: team.events.append("reserve"),
        64,
    )
    assert decision["decision"]["candidate"]["src.py"].startswith(b"print(2)")
    assert decision["cost_usd"] == 0.01 and team.events[0] == "reserve"
    req = team.events[1]
    assert req.untrusted_data_isolation
    assert "BEGIN_DATA_" in req.messages[1]["content"] and len(req.messages[1]["content"]) < 42000


@pytest.mark.parametrize(
    "decision",
    [
        None,
        {"action": "run", "argv": ["python"]},
        {"action": "read", "path": "a.py", "start": -1},
        {"action": "edit", "edits": []},
        {"action": "edit", "edits": [dict(path="b.py", old="b", new="x")]},
        {"action": "edit", "edits": [dict(path="a.py", old="x", new="y")]},
        {"action": "stop", "other": 1},
    ],
)
def test_coder_rejects_bad_decisions(decision):
    with pytest.raises(ValueError):
        code_decisions.parse(
            json.dumps(decision),
            dict(write=["a.py"], allow_commands=False),
            {"a.py": b"xx", "b.py": b"b"},
        )


def test_coder_accepts_one_fenced_json_object():
    parsed = code_decisions.parse(
        '```json\n{"action":"stop"}\n```',
        dict(write=["a.py"], allow_commands=False),
        {"a.py": b"xx"},
    )
    assert parsed == {"action": "stop"}


def test_failed_model_and_exhaustion_preserve_files(svc, space, monkeypatch):
    from ecom_ops.orchestration import driver

    sid, root = space

    def fail(row, files, feedback, focus, step, reserve, timeout):
        reserve()
        raise driver.DriverError("auth", cost_usd=0.02)

    monkeypatch.setattr(code_decisions, "decide", fail)
    s = svc.code(sid, **PLAN, apply=True)
    job = svc.wait(_mid(s), **ADMIN, timeout=12)
    assert job["tasks"][0]["failed_routes"] == ["auth"]
    assert job["collaboration"]["cost_usd"] == 0.02

    def loop(row, files, feedback, focus, step, reserve, timeout):
        reserve()
        return dict(
            decision=dict(action="read", path=MODULE, start=0),
            model="test",
            route="test",
            failed_routes=[],
            cost_usd=0,
        )

    monkeypatch.setattr(code_decisions, "decide", loop)
    s = svc.code(sid, **(PLAN | dict(expected_revision=s["revision"], apply=True)))
    job = svc.wait(_mid(s), **ADMIN, timeout=12)
    assert job["status"] == "failed" and job["collaboration"]["calls"] == code_decisions.MAX_STEPS
    assert (root / MODULE).read_text().strip() == "value = 1"


@pytest.mark.skipif(
    sys.platform != "linux" or not _TEST_BWRAP, reason="Requires trusted Bubblewrap on Linux"
)
def test_real_sandbox_gates_workspace_save(svc, repo, monkeypatch):
    monkeypatch.setenv("AZOM_AGENT_BWRAP", _TEST_BWRAP)
    s = svc.create_session(**GIT)
    _finish(svc, s, "oscar")
    root = svc.base / "agent-workspaces" / s["id"]
    (root / "app.py").write_text("value = 1\n")
    (root / "test_app.py").write_text(
        "import unittest, app, pathlib\n"
        "class TestApp(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        pathlib.Path('sandbox_only.txt').write_text('temporary')\n"
        "        self.assertEqual(app.value, 3)\n"
    )
    s = svc.code(
        s["id"],
        **(
            PLAN
            | dict(
                write=["app.py"],
                read=["test_app.py"],
                apply=True,
                expected_revision=s["revision"],
                commands=[["python3", "-m", "unittest", "test_app"]],
            )
        ),
    )
    row = svc.wait(_mid(s), **ADMIN, timeout=105)
    assert row["status"] == "completed", row["coding"]
    before, after = row["coding"]["rounds"]
    assert before["commands"][0]["exit_code"] == 1 and after["commands"][0]["exit_code"] == 0
    assert after["commands"][0]["engine"] == "bubblewrap" and row["coding"]["applied"]
    assert (root / "app.py").read_text() == "value = 3\n"
    assert not (root / "sandbox_only.txt").exists()


def test_pixel_comparison_has_exact_threshold_and_channel_tolerance():
    from io import BytesIO

    from PIL import Image

    from ecom_ops.orchestration.visual_diff import compare

    size = (390, 844)
    img = Image.new("RGB", size)

    def png():
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    before = png()
    img.putpixel((0, 0), (0, 15, 0))
    stats, overlay = compare(before, png(), size, 0)
    assert stats["within_limit"] and not stats["pixels"] and overlay is None
    img.paste((0, 16, 0), (0, 0, 195, 844))
    stats, overlay = compare(before, png(), size, 50)
    assert stats["within_limit"] and stats["percent"] == 50
    assert Image.open(BytesIO(overlay)).getpixel((0, 0)) == (225, 23, 96)
    img.putpixel((300, 1), (255, 0, 0))
    assert not compare(before, png(), size, 50)[0]["within_limit"]
    with pytest.raises(MissionError):
        compare(before, png(), (1280, 800), 100)


@pytest.mark.parametrize("limit", [-1, 101, True, 0.5, "1"])
def test_visual_limits_fail_closed(limit):
    with pytest.raises(MissionError):
        coding._plan(["page.html"], [], [], "page.html", True, False, [], max_change_percent=limit)
    with pytest.raises(MissionError):
        coding._plan([], ["page.html"], [], "page.html", False, False, [], max_change_percent=0)


@pytest.mark.parametrize("reason", ["cleanup_failed", "invalid_page", "duplicate_width"])
def test_failed_capture_does_not_dispatch_coder(svc, space, monkeypatch, reason):
    from ecom_ops.orchestration import browser_check

    sid, root = space
    (root / "index.html").write_bytes(PAGE)
    result = dict(ok=False, code=reason, views=[])
    if reason == "duplicate_width":
        result.update(ok=True, code="passed", views=[dict(width=390, height=844)] * 2)
    monkeypatch.setattr(browser_check, "verify", lambda *a, **kw: result)
    monkeypatch.setattr(
        code_decisions, "decide", lambda *a, **kw: pytest.fail("Unexpected model dispatch")
    )
    job = svc.code(
        sid,
        **ADMIN,
        expected_revision=2,
        goal="Anpassa sidan för mobil",
        write=["index.html"],
        page="index.html",
        apply=True,
        max_change_percent=5 if reason == "invalid_page" else None,
    )
    row = svc.wait(_mid(job), **ADMIN, timeout=15)
    assert row["status"] == "failed" and row["collaboration"]["calls"] == 0
    assert (root / "index.html").read_bytes() == PAGE


def test_code_search_is_literal_bounded_and_rejects_other_fields():
    from ecom_ops.orchestration import code_decisions

    files = {f"src/{i}.py": (b"xx *.\n" * 100) for i in range(10)}
    plan = dict(write=list(files), allow_commands=False)
    for query in ["*", None, 2, "..\n", "ok\x00", "x" * 121, "  "]:
        with pytest.raises(ValueError):
            code_decisions.parse(json.dumps(dict(action="search", query=query)), plan, files)
    with pytest.raises(ValueError):
        code_decisions.parse(
            json.dumps(dict(action="search", query="ok", path="/other")), plan, files
        )
    result = code_decisions.search(files, "*.")
    assert result["truncated"] and len(result["matches"]) == 20
    assert {m["line"] for m in result["matches"]} == set(range(1, 6))
    assert code_decisions.search(files, ".*") == dict(matches=[], truncated=False)


@pytest.mark.parametrize(
    "decision",
    [
        dict(action="search", query="value"),
        dict(action="read", path=MODULE, start=0),
        dict(action="run", argv=CHECK),
    ],
)
def test_final_turn_rejects_inspection_even_if_the_route_ignores_the_schema(decision):
    plan = dict(write=[MODULE], allow_commands=True, closed_actions=["read", "search", "run"])
    with pytest.raises(ValueError, match="unavailable_action"):
        code_decisions.parse(json.dumps(decision), plan, {MODULE: b"value = 1"})
