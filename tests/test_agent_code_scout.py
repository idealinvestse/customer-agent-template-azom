"""Scoped coding discovery on temporary worktrees, with no external model or checkout."""

from __future__ import annotations

import json

import pytest

from ecom_ops.orchestration import MissionError, code_scout, code_team
from ecom_ops.orchestration.sessions import SessionService
from test_agent_coding import CHECK, MODULE, PLAN
from test_agent_coding import space as space
from test_agent_sessions import ADMIN, _finish, _mid
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc
from test_agent_workspaces import _git
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_agent_sessions import _post_data, _start
from test_dashboard_missions import ADMIN as AUTH
from test_dashboard_missions import VIEWER
from test_dashboard_missions import client as client

AUTO = PLAN | dict(write=None, edit_under=["skills"])
TARGET = "lib/calc.py"
SUPPORT = "lib/values.py"
FORBIDDEN = "lib/tests/test_calc.py"
SAMPLE = AUTO | dict(edit_under=["lib"], commands=[["python", "-m", "py_compile", TARGET]])


def _tree(worktree):
    for path, data in {
        TARGET: "import values\nvalue = 1\n",
        SUPPORT: "def extra(): return 42\n",
        FORBIDDEN: "value = 1\n",
        "lib/hidden.py": "password = 'fixture-private-value'\n",
        "lib/vendor/third.py": "not_for_scout = True\n",
        "library/main.py": "value = 1\n",
        "lib/not_tracked.py": "value = 1\n",
        "lib/definition.png": "invalid",
    }.items():
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_text(data, encoding="utf-8")
        if "not_tracked" not in path:
            _git(worktree, "add", path)


@pytest.mark.parametrize("team_mode", [False, True])
def test_scout_restarts_narrows_and_hash_binds_the_verified_preview(svc, space, team_mode):
    sid, root = space
    _tree(root)
    opts = SAMPLE | dict(team=team_mode, idempotency_key="scout-one")
    started = svc.code(sid, **opts)
    mid = _mid(started)
    assert _mid(svc.code(sid, **opts)) == mid
    with pytest.raises(MissionError):
        svc.code(sid, **(opts | dict(edit_under=["library"])))
    row = _finish(SessionService(svc.base, background=False), started, "oscar")
    assert row["tasks"][0]["role"] == "code_scout"
    assert row["tasks"][1]["depends_on"] == ["code-scout"]
    assert row["coding"]["selection"] == dict(
        edit_under=["lib"],
        read_under=[],
        candidates=3,
        skipped=1,
        searches=0,
        write=[TARGET],
        read=[SUPPORT],
    )
    assert not row["coding"]["applied"]
    assert (root / TARGET).read_text().endswith("value = 1\n")
    with svc.store.connect() as db:
        raw = svc.store.load(db, mid)
        assert raw["_coding"]["write"] == [TARGET]
        assert raw["_coding"]["read"] == [SUPPORT]
        assert "selection" not in raw["_coding"]
        for label in [
            "fixture-private-value",
            "not_for_scout",
            "import values",
            "return 42",
            FORBIDDEN,
        ]:
            assert label not in json.dumps(raw)
    preview = svc.review_code(sid, **ADMIN, expected_revision=3)
    (root / SUPPORT).write_text("value = 91\n")
    with pytest.raises(MissionError):
        svc.apply_code(sid, **ADMIN, expected_revision=3, sha256=preview["sha256"])
    assert "value = 1" in (root / TARGET).read_text()


@pytest.mark.parametrize(
    "options",
    [
        dict(edit_under=["/root"]),
        dict(edit_under=["."]),
        dict(edit_under=["../skills"]),
        dict(edit_under=["skills*"]),
        dict(edit_under="skills"),
        dict(edit_under=[None]),
        dict(edit_under=["skills/"]),
        dict(edit_under=["skills", "skills/ecom_ops"]),
        dict(edit_under=["skills"], read_under=["SKILLS"]),
        dict(edit_under=["skills"] * 4),
        dict(edit_under=["nothing"]),
        dict(edit_under=None, read_under=["skills"]),
        dict(read=[MODULE]),
        dict(team=True, authors=2),
        dict(actor="jonatan"),
        dict(channel="telegram", peer_id="123"),
    ],
)
def test_scout_rejects_bad_scope_before_enqueuing(svc, space, options):
    sid, _ = space
    with pytest.raises(MissionError):
        svc.code(sid, **(AUTO | options))
    assert svc.session(sid, **ADMIN)["revision"] == 2


def test_scout_search_is_transient_and_cannot_promote_a_readonly_file(svc, space, monkeypatch):
    sid, root = space
    _tree(root)
    original = code_team._request
    prompts = []

    def choose(job, instruction, payload, validate, simulated, **kwargs):
        if job.task["role"] == "code_scout":
            prompts.append(json.loads(json.dumps(payload)))
            if len(prompts) == 1:
                simulated = dict(action="search", query="import values")
            else:
                simulated = dict(action="select", write=[TARGET], read=[SUPPORT, FORBIDDEN])
        return original(job, instruction, payload, validate, simulated, **kwargs)

    monkeypatch.setattr(code_team, "_request", choose)
    row = _finish(svc, svc.code(sid, **SAMPLE, apply=True), "oscar")
    assert row["coding"]["selection"]["searches"] == 1
    assert row["tasks"][0]["calls"] == 2 and row["collaboration"]["calls"] == 3
    assert {item["path"] for item in prompts[0]["candidates"]} == {TARGET, SUPPORT, FORBIDDEN}
    assert [item["path"] for item in prompts[0]["candidates"] if not item["editable"]] == [
        FORBIDDEN
    ]
    assert prompts[1]["search"]["matches"][0]["path"] == TARGET
    assert "fixture-private-value" not in json.dumps(prompts)
    assert (root / TARGET).read_text().endswith("value = 3\n")
    assert (root / FORBIDDEN).read_text() == "value = 1\n"
    with svc.store.connect() as db:
        assert "import values" not in json.dumps(svc.store.load(db, row["id"]))


def test_scout_invalidates_moved_source_before_the_first_model_call(svc, space):
    sid, root = space
    start = svc.code(sid, **AUTO, apply=True)
    (root / MODULE).write_text("value = 9\n")
    result = svc.wait(_mid(start), **ADMIN, timeout=10)
    assert result["status"] == "failed" and not result["coding"]["applied"]
    assert result["collaboration"]["calls"] == 0 and not result["coding"]["rounds"]
    assert (root / MODULE).read_text() == "value = 9\n"


def test_scout_selection_never_adds_other_paths_actions_or_duplicate_keys():
    plan = dict(
        write=[], read=[], selection=dict(writable=[MODULE], digests={MODULE: "x", FORBIDDEN: "y"})
    )
    for action in [
        dict(action="select", write=[MODULE], read=[MODULE]),
        dict(action="select", write=[FORBIDDEN], read=[]),
        dict(action="select", write=[MODULE], read=["etc/token.txt"]),
        dict(action="select", write=[], read=[FORBIDDEN]),
        dict(action="select", write=[MODULE], read=[FORBIDDEN], apply=True),
        dict(action="select", write=[[]], read=[]),
        dict(action="search", query="a"),
        dict(action="edit", edits=[]),
        dict(action="run", argv=CHECK),
    ]:
        with pytest.raises(ValueError):
            code_scout.parse(json.dumps(action), plan, can_search=True)
    for text in ['{"action":"stop","action":"stop"}', '{"action":"search","query":"abc"}']:
        with pytest.raises(ValueError):
            code_scout.parse(text, plan, can_search=False)


def test_dashboard_scoped_selection_is_private_and_shows_the_selected_files(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    finish_ui(path, AUTH)
    response = client.get(path, auth=AUTH)
    assert 'name="edit_under"' in response.get_data(as_text=True)
    endpoint = path + "/code"
    fields = _post_data(response, endpoint)
    options = fields | dict(goal=PLAN["goal"], edit_under="skills", commands=json.dumps(CHECK))
    assert client.post(endpoint, auth=VIEWER, data=options).status_code == 403
    assert client.post(endpoint, auth=AUTH, data=options).status_code == 303
    row = finish_ui(path, AUTH)
    assert row["coding"]["selection"]["write"] == [MODULE]
    page = client.get(path, auth=AUTH).get_data(as_text=True)
    assert "Agentens filval" in page and MODULE in page and "digests" not in page


def test_scoped_cli_job_applies_and_undoes_only_selected_code(repo, capsys):
    from ecom_ops.cli import main
    from test_agent_sessions import GIT

    def run(*args):
        assert main(["--mock", "--actor", "oscar", "ops", "missions", "session", *args]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"]
        return data

    s = run("start", "--groups", "codebase", "--goal", GIT["goal"], "--worktree")
    s = run(
        "code",
        s["id"],
        "--revision",
        str(s["revision"]),
        "--goal",
        PLAN["goal"],
        "--edit-under",
        "skills/ecom_ops",
        "--command",
        json.dumps(CHECK),
        "--apply",
        "--checkpoint",
    )
    job = s["turns"][-1]["coding"]
    assert job["applied"] and job["selection"]["write"] == [MODULE]
    s = run("undo-code", s["id"], "--revision", str(s["revision"]), "--sha256", job["after"])
    assert not s["workspace"]["dirty"]


def test_scout_never_expands_beyond_the_index_or_explicit_inputs(svc, space, monkeypatch):
    sid, root = space
    _tree(root)
    opts = PLAN | dict(write=[TARGET], read_under=["lib"], commands=SAMPLE["commands"])
    (root / "lib" / "outside.py").write_text("value = 1")
    (root / "lib" / "linked.py").hardlink_to(root / "lib" / "outside.py")
    _git(root, "add", "lib/linked.py")
    called = []
    original = code_team._request

    def examine(job, instruction, payload, validate, simulated, **kwargs):
        if job.task["role"] == "code_scout":
            called.append(payload["candidates"])
            assert not any(c["editable"] for c in payload["candidates"])
            assert {c["path"] for c in payload["candidates"]} == {FORBIDDEN, SUPPORT}
        return original(job, instruction, payload, validate, simulated, **kwargs)

    monkeypatch.setattr(code_team, "_request", examine)
    row = _finish(svc, svc.code(sid, **opts), "oscar")
    assert len(called) == 1
    assert row["coding"]["selection"]["write"] == []
    assert row["coding"]["selection"]["read"] == [SUPPORT]


def test_scout_rejects_input_over_budget_instead_of_sampling_an_arbitrary_prefix(
    svc, space, monkeypatch
):
    sid, root = space
    _tree(root)
    monkeypatch.setattr(code_scout, "MAX_CANDIDATES", 2)
    with pytest.raises(MissionError, match="128"):
        svc.code(sid, **SAMPLE)
    monkeypatch.setattr(code_scout, "MAX_CANDIDATES", 128)
    monkeypatch.setattr(code_scout, "MAX_BYTES", 12)
    with pytest.raises(MissionError, match="MiB"):
        svc.code(sid, **SAMPLE)
    assert svc.session(sid, **ADMIN)["revision"] == 2


@pytest.mark.parametrize(
    ("path", "protected"),
    [
        ("catalog/latest.py", False),
        ("catalog/contest.ts", False),
        ("catalog/CartTest.java", True),
        ("catalog/Cart.Test.ts", True),
        ("CATALOG/TESTS/unit.py", True),
        ("catalog/test_total.py", True),
    ],
)
def test_test_file_detection_does_not_match_unrelated_words(path, protected):
    assert bool(code_scout._TEST_PATH.search(path)) is protected
