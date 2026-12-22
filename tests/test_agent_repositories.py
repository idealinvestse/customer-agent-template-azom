"""Real, local Git repositories and cross-repository changes. No remotes."""

from __future__ import annotations

import json

import pytest

from ecom_ops.orchestration import MissionError, code_files, repositories
from ecom_ops.runtime_env import overlay_key_allowed
from test_agent_coding import MODULE, PLAN
from test_agent_sessions import ADMIN, GIT, _finish, _mid
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc
from test_agent_workspaces import _git
from test_dashboard_agent_sessions import ROOT, _post_data, _start
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_missions import ADMIN as AUTH
from test_dashboard_missions import VIEWER
from test_dashboard_missions import client as client

CONFIG = "AZOM_AGENT_REPOSITORIES"
PATHS = ["azom/" + MODULE, "api/example.py", "web/example.py"]
CROSS = PLAN | dict(write=PATHS, commands=[["python", "-m", "py_compile", *PATHS]], team=True)


@pytest.fixture
def origins(repo, monkeypatch):
    result = {"azom": repo}
    for name in ("api", "web"):
        source = repo.parent / ("origin " + name)
        source.mkdir()
        _git(source, "init", "-q")
        (source / "example.py").write_text("value = 1\n")
        _git(source, "add", "example.py")
        _git(source, "commit", "-qm", "Synthetic source")
        (source / "example.py").write_text("value = 77\n")
        result[name] = source
    monkeypatch.setenv(CONFIG, json.dumps({k: str(v) for k, v in result.items() if k != "azom"}))
    return result


def _trees(svc, sid):
    return {
        "azom": svc.base / "agent-workspaces" / sid,
        **{
            name: svc.base / "agent-repositories" / name / "agent-workspaces" / sid
            for name in ("api", "web")
        },
    }


@pytest.fixture
def linked(svc, origins):
    s = svc.create_session(**GIT, repositories=["web", "api"], idempotency_key="group")
    _finish(svc, s, "oscar")
    return s["id"], _trees(svc, s["id"])


def _values(trees):
    return [
        (trees[head] / path).read_text().strip()
        for head, path in (name.split("/", 1) for name in PATHS)
    ]


def _retire(svc, sid):
    thread = svc.session(sid, **ADMIN)
    archived = svc.manage(sid, "archive", expected_revision=thread["revision"], **ADMIN)
    return svc.manage(sid, "remove_workspace", expected_revision=archived["revision"], **ADMIN)


def test_three_repositories_share_preview_checks_and_reversible_publication(svc, origins, linked):
    sid, trees = linked
    assert _values(trees) == ["value = 1"] * 3
    assert _values(origins) == ["value = 1", "value = 77", "value = 77"]
    options = dict(**ADMIN, expected_revision=2)
    listing = svc.files(sid, **options)
    assert {f["path"] for f in listing["files"]} == set(PATHS)
    for name, folder in trees.items():
        assert _git(folder, "rev-parse", "HEAD") == _git(origins[name], "rev-parse", "HEAD")
        assert _git(folder, "branch", "--show-current") == "azom/agents/" + sid
    with pytest.raises(MissionError):
        svc.code(sid, **PLAN)
    row = _finish(svc, svc.code(sid, **CROSS, git_state=listing["git_state"]), "oscar")
    assert row["coding"]["repositories"] == ["azom", "api", "web"]
    assert row["coding"]["reviewed_sha256"] == row["coding"]["after"]
    assert len([t for t in row["tasks"] if t["role"] == "code_author"]) == 3
    preview = svc.review_code(sid, **ADMIN, expected_revision=3)
    assert {p["repository"] for p in preview["patches"]} == set(trees)
    assert _values(trees) == ["value = 1"] * 3
    saved = svc.apply_code(
        sid, **ADMIN, expected_revision=3, sha256=preview["sha256"], checkpoint=True
    )
    assert _values(trees) == ["value = 3"] * 3 and saved["workspace"]["changed"] == 3
    assert all(
        r["dirty"] and r["changed"] == 1 for r in saved["workspace"]["repositories"].values()
    )
    assert _values(origins) == ["value = 1", "value = 77", "value = 77"]
    restored = svc.undo_code(
        sid, **ADMIN, expected_revision=saved["revision"], sha256=preview["sha256"]
    )
    assert not restored["workspace"]["dirty"] and _values(trees) == ["value = 1"] * 3
    with svc.store.connect() as db:
        raw = db.execute("SELECT snapshot FROM agent_sessions WHERE id=?", (sid,)).fetchone()[0]
        assert "origin api" not in raw and "origin web" not in raw
    assert _retire(svc, sid)["workspace_closed"] and not any(p.exists() for p in trees.values())


def test_late_write_failure_rolls_back_even_another_repository(svc, linked, monkeypatch):
    sid, trees = linked
    original = code_files._Directory.write
    written = []

    def interrupted(self, name, old, new):
        if b"value = 3" in new:
            if len(written) == 2:
                raise OSError("private filesystem error")
            written.append(name)
        return original(self, name, old, new)

    monkeypatch.setattr(code_files._Directory, "write", interrupted)
    s = svc.code(sid, **CROSS, apply=True, checkpoint=True)
    row = svc.wait(_mid(s), **ADMIN, timeout=30)
    assert len(written) == 2 and _values(trees) == ["value = 1"] * 3
    assert row["status"] == "failed" and not row["coding"]["applied"]
    assert "private filesystem" not in json.dumps(row)
    with svc.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM code_checkpoints").fetchone()[0] == 0


def test_changed_index_in_any_repository_invalidates_catalog_and_approval(svc, linked):
    sid, trees = linked
    listing = svc.files(sid, **ADMIN, expected_revision=2)
    folder = trees["api"]
    (folder / "new.py").write_text("# Changed")
    _git(folder, "add", "new.py")
    with pytest.raises(MissionError, match="index"):
        svc.code(sid, **CROSS, git_state=listing["git_state"])
    row = _finish(svc, svc.code(sid, **CROSS), "oscar")
    _git(folder, "rm", "-q", "--cached", "new.py")
    with pytest.raises(MissionError, match="index"):
        svc.apply_code(sid, **ADMIN, expected_revision=3, sha256=row["coding"]["after"])
    assert _values(trees) == ["value = 1"] * 3
    with pytest.raises(MissionError):
        _retire(svc, sid)
    assert all(p.exists() for p in trees.values())


def test_fork_and_detached_specialist_use_original_commits_and_isolated_branches(
    svc, origins, linked
):
    sid, trees = linked
    source = origins["api"]
    _git(source, "add", "example.py")
    _git(source, "commit", "-qm", "Later change")
    (trees["web"] / "example.py").write_text("value = 88\n")
    parent = svc.session(sid, **ADMIN)
    row = svc.get(_mid(parent), **ADMIN)
    fork = svc.fork_session(sid, **ADMIN, expected_revision=2, goal=GIT["goal"])
    agent = next(t for t in row["tasks"] if t.get("role") == "specialist")
    child = svc.create_session(
        **ADMIN, mission_id=row["id"], agent_id=agent["id"], worktree=True, goal=GIT["goal"]
    )
    for s in (fork, child):
        _finish(svc, s, "oscar")
        assert _values(_trees(svc, s["id"])) == ["value = 1"] * 3
        assert s["workspace"]["branch"] != parent["workspace"]["branch"]
        assert (
            s["workspace"]["repositories"]["api"]["commit"]
            == parent["workspace"]["repositories"]["api"]["commit"]
        )
    assert (trees["web"] / "example.py").read_text().strip() == "value = 88"
    assert (source / "example.py").read_text().strip() == "value = 77"


@pytest.mark.parametrize(
    "value",
    [
        "[1]",
        '{"../web":"/tmp/web"}',
        '{"web":"https://example.invalid/repo"}',
        '{"web":"//network/share"}',
        '{"web":"relative"}',
        '{"web":true}',
        '{"web":"/tmp/web","web":"/tmp/second"}',
        '{"web":"/tmp/web","api":"/tmp/web/api"}',
        '{"azom":"/tmp/web"}',
        '{"web":"/tmp/../other"}',
        '{"token-private":"/tmp/web"}',
    ],
)
def test_bad_machine_configuration_disables_repository_selection(value, monkeypatch):
    assert not overlay_key_allowed(CONFIG)
    monkeypatch.setenv(CONFIG, value)
    assert not repositories.aliases()


def test_extra_repository_requires_an_explicit_authorized_checkout(svc, origins):
    assert repositories.aliases() == ["api", "web"]
    for bad in (
        dict(repositories="web"),
        dict(repositories=["web", "web"]),
        dict(repositories=["unknown"]),
        dict(repositories=[str(origins["api"])]),
        dict(worktree=False),
        dict(actor="jonatan"),
        dict(groups=["support"]),
        dict(channel="telegram"),
    ):
        with pytest.raises(MissionError):
            svc.create_session(**(GIT | dict(repositories=["web"]) | bad))
    assert not svc.sessions(**ADMIN)


def test_missing_or_changed_alias_stops_claims_and_does_not_redirect_a_job(
    svc, linked, monkeypatch, tmp_path
):
    sid, trees = linked
    s = svc.code(sid, **CROSS)
    mid = _mid(s)
    with monkeypatch.context() as m:
        m.setenv(
            CONFIG,
            json.dumps({"api": str(tmp_path / "other"), "web": str(tmp_path / "origin web")}),
        )
        assert not svc.store.has_work("mock", mid)
        assert not svc.store.claim("mock", mid)
        with pytest.raises(MissionError, match="Git-arkiv"):
            svc.wait(mid, **ADMIN, timeout=1)
        assert "error" in svc.session(sid, **ADMIN)["workspace"]
    assert _values(trees) == ["value = 1"] * 3
    assert _finish(svc, s, "oscar")["coding"]["team"]


def test_bad_companion_is_rejected_before_the_first_checkout(svc, origins):
    source = origins["web"]
    (source / ".env").write_text("EXAMPLE_ONLY=1")
    _git(source, "add", ".env")
    _git(source, "commit", "-qm", "Forbidden fixture")
    with pytest.raises(MissionError):
        svc.create_session(**GIT, repositories=["api", "web"])
    s = svc.sessions(**ADMIN)[0]
    assert not any(p.exists() for p in _trees(svc, s["id"]).values())
    assert svc.manage(s["id"], "remove_workspace", expected_revision=s["revision"], **ADMIN)[
        "workspace_closed"
    ]


def test_repo_selector_dashboard_and_grouped_diff(client, origins):
    index = client.get(ROOT, auth=AUTH)
    assert b'name="repositories"' in index.data
    assert b'name="repositories"' not in client.get(ROOT, auth=VIEWER).data
    path = _start(
        client,
        AUTH,
        groups=["codebase"],
        worktree="1",
        goal=GIT["goal"],
        repositories=["api", "web"],
    )
    finish_ui(path, AUTH)
    page = client.get(path, auth=AUTH)
    assert (
        b"agent-repositories/web/agent-workspaces/" in page.data and b"origin web" not in page.data
    )
    options = _post_data(page, path + "/code") | dict(
        goal=PLAN["goal"],
        write="\n".join(PATHS),
        team="1",
        commands=json.dumps(CROSS["commands"][0]),
    )
    assert client.post(path + "/code", auth=AUTH, data=options).status_code == 303
    assert finish_ui(path, AUTH)["status"] == "completed"
    diff = client.get(path + "/diff", auth=AUTH).get_data(as_text=True)
    for name in origins:
        assert "Git-arkiv · " + name in diff


def test_cli_accepts_configured_aliases_and_keeps_real_paths_private(origins, capsys):
    from ecom_ops.cli import main

    assert (
        main(
            [
                "--mock",
                "--actor",
                "oscar",
                "ops",
                "missions",
                "session",
                "start",
                "--goal",
                GIT["goal"],
                "--groups",
                "codebase",
                "--worktree",
                "--repository",
                "api",
                "--repository",
                "web",
            ]
        )
        == 0
    )
    s = json.loads(capsys.readouterr().out)
    assert s["ok"] and set(s["workspace"]["repositories"]) == set(origins)
    assert "origin api" not in json.dumps(s)
