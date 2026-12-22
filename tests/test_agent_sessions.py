"""End-to-end independent sessions with synthetic model, ledger and Git inputs."""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ecom_ops.orchestration import (
    MissionError,
    artifact_review,
    protocol,
    turns,
    worker,
    workspaces,
)
from ecom_ops.orchestration.sessions import SessionService, workspace_allowed
from ecom_ops.orchestration.store import RETENTION
from ecom_ops.rbac import ROLE_PERMISSIONS, Permission
from ecom_ops.runtime_env import overlay_key_allowed
from test_team_runtime import routed as routed

OWNER = dict(actor="jonatan")
ADMIN = dict(actor="oscar")
FIRST = dict(goal="Planera prioriteringar inom kundservice.", groups=["support"])
NEXT = dict(goal="Följ upp föregående förslag.", expected_revision=1)


@pytest.fixture
def svc(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    return SessionService(tmp_path / "data", background=False)


def _mid(s):
    return s["turns"][-1]["mission_id"]


def _finish(svc, s, actor="jonatan"):
    row = svc.wait(_mid(s), actor=actor, timeout=12)
    assert row["status"] == "completed", row["tasks"]
    assert row["session_id"] == s["id"]
    return row


def test_independent_threads_history_restarts_and_replay(svc, routed):
    s = svc.create_session(**OWNER, **FIRST, idempotency_key="new")
    sid = s["id"]
    assert svc.create_session(**OWNER, **FIRST, idempotency_key="new") == s
    with pytest.raises(MissionError):
        svc.send(sid, **OWNER, **NEXT)
    first = _finish(svc, s)
    assert first["turn"] == 1
    assert svc.session(sid, **OWNER)["turns"][0]["artifact_version"] == 1
    svc = SessionService(svc.base, background=False)
    routed.calls.clear()
    second = svc.send(sid, **OWNER, **NEXT, idempotency_key="second")
    assert svc.send(sid, **OWNER, **NEXT, idempotency_key="second") == second
    with pytest.raises(MissionError):
        svc.send(sid, **OWNER, **(NEXT | {"goal": "Något annat."}), idempotency_key="second")
    row = _finish(svc, second)
    assert row["turn"] == 2 and row["collaboration"]["calls"] == 5
    assert row["artifacts"][0]["version"] == 1
    for role, ctx, _ in routed.calls:
        assert ctx["session_objective"] == FIRST["goal"]
        if role == "specialist":
            assert "history" not in ctx
            assert ctx["reference_items"][0]["area"] == "support"
        else:
            assert ctx["history"] == [{key: first[key] for key in ("goal", "analysis", "advice")}]
        assert "mis-" not in json.dumps(ctx)
    assert len(svc.sessions(**OWNER)[0]["turns"]) == 2
    with pytest.raises(MissionError):
        svc.control(first["id"], "steer", goal="Ett nytt mål för supporten.", **OWNER)
    with pytest.raises(MissionError):
        svc.send(sid, **OWNER, **NEXT)
    assert len(svc.session(sid, **OWNER)["turns"]) == 2


def test_concurrent_new_messages_cannot_double_book_and_archive_preserves_history(svc):
    s = svc.create_session(**OWNER, **FIRST)
    sid = s["id"]
    _finish(svc, s)

    def send(_):
        try:
            return svc.send(sid, **OWNER, **NEXT)
        except MissionError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(filter(None, pool.map(send, range(4))))
    assert len(results) == 1
    second = _finish(svc, results[0])
    with svc.store.connect(write=True) as db:
        svc.store.maintain(db, time.time() + RETENTION + 10)
    archived = svc.manage(sid, "archive", **OWNER, expected_revision=2)
    assert len(archived["turns"]) == 2
    assert archived["available_actions"] == ["reopen"]
    with pytest.raises(MissionError):
        svc.control(second["id"], "steer", goal="Ändra en gammal tur.", **OWNER)
    opened = svc.manage(sid, "reopen", **OWNER, expected_revision=3)
    assert opened["revision"] == 4 and "send" in opened["available_actions"]
    svc.manage(sid, "archive", **OWNER, expected_revision=4)
    with svc.store.connect(write=True) as db:
        svc.store.maintain(db, time.time() + RETENTION + 10)
    assert not svc.sessions(**OWNER)
    assert not svc.list(**OWNER)


def test_spawn_and_fork_are_independent_with_no_private_data(svc):
    s = svc.create_session(**OWNER, goal="Granska kampanjer och support")
    mid = _mid(s)
    worker._run(svc.store, *svc.store.claim("mock", mid))
    root = svc.get(mid, **OWNER)
    specialist = next(t for t in root["tasks"] if t.get("role") == "specialist")
    child = svc.create_session(
        **OWNER, mission_id=mid, agent_id=specialist["id"], goal="Fortsätt självständigt"
    )
    assert child["groups"] == specialist["assigned"]
    svc.control(mid, "cancel", **OWNER)
    assert _finish(svc, child)["status"] == "completed"
    variant = svc.fork_session(child["id"], **OWNER, **NEXT)
    assert variant["id"] != child["id"] and variant["origin"]["session_id"] == child["id"]
    assert len(variant["turns"]) == 1
    svc.manage(child["id"], "archive", **OWNER, expected_revision=1)
    _finish(svc, variant)
    for bad in ({"agent_id": "planner-1"}, {"agent_id": specialist["id"], "groups": ["models"]}):
        with pytest.raises(MissionError):
            svc.create_session(**OWNER, mission_id=mid, goal="Nytt uppdrag", **bad)
    assert not svc.sessions(**ADMIN)
    with pytest.raises(MissionError):
        svc.session(child["id"], **ADMIN)


def test_explicit_artifact_feedback_rechecks_current_turn_and_respects_cas(svc):
    s = svc.create_session(**OWNER, **FIRST)
    first = _finish(svc, s)
    mid = first["id"]
    thread = artifact_review.update(
        svc,
        mid,
        "comment",
        **OWNER,
        agent_id="agent-1-1",
        field="proposal",
        version=1,
        generation=0,
        text="Klargör vad vi ska göra först.",
    )["threads"][0]
    assert "Klargör" not in json.dumps(svc.session(s["id"], **OWNER), ensure_ascii=False)
    artifact_review.update(
        svc,
        mid,
        "revise",
        **OWNER,
        version=1,
        generation=1,
        thread_id=thread["id"],
        message_id=thread["messages"][0]["id"],
    )
    _finish(svc, s)
    assert svc.session(s["id"], **OWNER)["turns"][0]["artifact_version"] == 2
    with pytest.raises(MissionError):
        svc.send(s["id"], **OWNER, **NEXT)
    second = svc.send(s["id"], **OWNER, goal="Följ upp det nya förslaget", expected_revision=2)
    _finish(svc, second)
    with pytest.raises(MissionError):
        svc.control(
            mid,
            "revise",
            agent_id="agent-1-1",
            goal="Använd ny återkoppling.",
            expected_version=2,
            **OWNER,
        )


def test_automatic_followup_is_limited_and_permission_changes_block_access(svc, monkeypatch):
    s = svc.create_session(**OWNER, goal=FIRST["goal"])
    _finish(svc, s)
    second = svc.send(s["id"], **OWNER, **NEXT)
    row = _finish(svc, second)
    assert set(row["artifacts"][0]["evidence"]) == {"support"}
    monkeypatch.setitem(
        ROLE_PERMISSIONS, "viewer", ROLE_PERMISSIONS["viewer"] - {Permission.CASE_REPLY}
    )
    assert not svc.sessions(**OWNER)
    with pytest.raises(MissionError):
        svc.session(s["id"], **OWNER)
    with pytest.raises(MissionError):
        svc.fork_session(s["id"], **OWNER, goal="Ny uppföljning", expected_revision=2)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    folder = tmp_path / "source"
    folder.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=folder, stderr=subprocess.DEVNULL
        )

    git("init", "-q")
    module = folder / "skills" / "ecom_ops"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text("value = 1\n", encoding="utf-8")
    git("add", "skills")
    git(
        "-c",
        "user.name=Tester",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "-qm",
        "fixture",
    )
    (module / "local_only.py").write_text("value = 2\n", encoding="utf-8")
    monkeypatch.setattr(workspaces, "_REPO", folder)
    return folder


GIT = dict(**ADMIN, groups=["codebase"], goal="Granska kodbasen", worktree=True)


def test_checkout_used_for_first_and_forked_turns_without_touching_primary(svc, repo):
    s = svc.create_session(**GIT, idempotency_key="checkout")
    sid = s["id"]
    assert s["workspace"]["branch"] == "azom/agents/" + sid
    assert not s["workspace"]["dirty"]
    assert "local_only" not in json.dumps(s)
    folder = svc.base / "agent-workspaces" / sid
    module = folder / "skills" / "ecom_ops"
    assert not (module / "local_only.py").exists()
    (module / "another.py").write_text("test = 1\n")
    first = _finish(svc, s, "oscar")
    assert "Pythonmoduler 2," in first["artifacts"][0]["evidence"]["codebase"]["summary"]
    assert "fork" not in first["available_actions"]
    with pytest.raises(MissionError):
        svc.fork(first["id"], expected_version=1, goal="Nytt projekt", **ADMIN)
    with pytest.raises(MissionError):
        svc.create_session(
            **ADMIN, mission_id=first["id"], agent_id="agent-1-1", goal="Granska kodbasen"
        )
    state = svc.session(sid, **ADMIN)
    assert state["workspace"]["changed"] == 1
    fork = svc.fork_session(
        sid, **ADMIN, expected_revision=state["revision"], goal="Gör en egen bedömning"
    )
    assert fork["workspace"]["commit"] == s["workspace"]["commit"]
    assert fork["workspace"]["branch"] != s["workspace"]["branch"]
    alt = _finish(svc, fork, "oscar")
    assert "Pythonmoduler 1," in alt["artifacts"][0]["evidence"]["codebase"]["summary"]
    assert (repo / "skills/ecom_ops/local_only.py").is_file()
    archived = svc.manage(sid, "archive", **ADMIN, expected_revision=state["revision"])
    with pytest.raises(MissionError):
        svc.manage(sid, "remove_workspace", **ADMIN, expected_revision=archived["revision"])
    assert (module / "another.py").is_file()
    assert svc.session(sid, **ADMIN)["workspace"]["dirty"]
    clean = svc.manage(fork["id"], "archive", **ADMIN, expected_revision=fork["revision"])
    removed = svc.manage(
        fork["id"], "remove_workspace", **ADMIN, expected_revision=clean["revision"]
    )
    assert removed["workspace_closed"] and not removed["available_actions"]
    assert not (svc.base / "agent-workspaces" / fork["id"]).exists()
    assert (module / "another.py").is_file()


def test_workspace_live_gate_invalid_scope_and_recovery(svc, monkeypatch, repo):
    assert not overlay_key_allowed("AZOM_AGENT_WORKTREES_ENABLED")
    assert workspace_allowed("oscar") and not workspace_allowed("jonatan")
    with pytest.raises(MissionError):
        svc.create_session(**OWNER, **FIRST, worktree=True)
    with pytest.raises(MissionError):
        svc.create_session(**ADMIN, **FIRST, worktree=True)
    create = workspaces.create

    def interrupted(*args, **kwargs):
        create(*args, **kwargs)
        raise RuntimeError("untrusted detail")

    monkeypatch.setattr(workspaces, "create", interrupted)
    with pytest.raises(MissionError) as err:
        svc.create_session(**GIT)
    assert "untrusted detail" not in str(err.value)
    pending = svc.sessions(**ADMIN)[0]
    assert pending["available_actions"] == ["recover", "remove_workspace"] and not pending["turns"]
    monkeypatch.setattr(workspaces, "create", create)
    ready = svc.manage(pending["id"], "recover", **ADMIN, expected_revision=pending["revision"])
    assert len(ready["turns"]) == 1
    _finish(svc, ready, "oscar")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_MISSIONS_LIVE_ENABLED", "1")
    monkeypatch.setenv("AZOM_MISSION_MODELS_ENABLED", "1")
    monkeypatch.delenv("AZOM_AGENT_WORKTREES_ENABLED", raising=False)
    assert not workspace_allowed("oscar")
    assert not svc.sessions(**ADMIN)
    monkeypatch.setenv("AZOM_AGENT_WORKTREES_ENABLED", "1")
    assert workspace_allowed("oscar")


def test_disabled_checkout_worker_skips_workspace_missions(svc, monkeypatch, repo):
    s = svc.create_session(**GIT)
    sid = s["id"]
    mid = _mid(s)
    monkeypatch.setattr("ecom_ops.orchestration.store.workspace_worker_enabled", lambda _: False)
    assert not svc.store.has_work("mock", mid)
    assert not svc.store.claim("mock", mid)
    monkeypatch.setattr("ecom_ops.orchestration.store.workspace_worker_enabled", lambda _: True)
    _finish(svc, s, "oscar")
    monkeypatch.setattr("ecom_ops.orchestration.sessions.workspace_worker_enabled", lambda _: False)
    with pytest.raises(MissionError):
        svc.send(sid, **ADMIN, expected_revision=s["revision"], goal="Följ upp kodbasen.")
    assert len(svc.session(sid, **ADMIN)["turns"]) == 1


def test_permanent_checkout_failure_can_be_retired(svc, repo, monkeypatch):
    def refused(*a, **kw):
        raise MissionError("Lokala filer saknas.")

    monkeypatch.setattr(workspaces, "create", refused)
    with pytest.raises(MissionError):
        svc.create_session(**GIT)
    pending = svc.sessions(**ADMIN)[0]
    retired = svc.manage(
        pending["id"], "remove_workspace", expected_revision=pending["revision"], **ADMIN
    )
    assert retired["archived"] and not retired["turns"] and not retired["workspace"]


def test_specialist_scope_does_not_add_bridge_for_health_prerequisite(svc):
    s = svc.create_session(**OWNER, goal="Granska tillägg", groups=["plugins"], site_id="mock-shop")
    row = _finish(svc, s)
    child = svc.create_session(
        **OWNER, mission_id=row["id"], agent_id="agent-1-1", goal="Undersök tilläggen"
    )
    separate = _finish(svc, child)
    assert {t["id"] for t in separate["scope"]} == {"plugins", "health"}
    assert "bridge" not in separate["artifacts"][0]["evidence"]
    variant = svc.fork_session(child["id"], **OWNER, **NEXT)
    assert "bridge" not in _finish(svc, variant)["artifacts"][0]["evidence"]


def test_old_turn_and_archived_session_no_longer_offer_edits(svc, monkeypatch):
    monkeypatch.setattr("ecom_ops.orchestration.sessions._MAX_SESSIONS", 1)
    first = svc.create_session(**OWNER, **FIRST)
    row = _finish(svc, first)
    second = svc.send(first["id"], **NEXT, **OWNER)
    _finish(svc, second)
    assert not svc.get(row["id"], **OWNER)["available_actions"]
    assert not svc.get(row["id"], **OWNER)["revision_targets"]
    with pytest.raises(MissionError):
        svc.create_session(**OWNER, **FIRST)
    archived = svc.manage(first["id"], "archive", **OWNER, expected_revision=2)
    assert not svc.get(_mid(second), **OWNER)["available_actions"]
    assert svc.create_session(**OWNER, **FIRST)["id"] != first["id"]
    with pytest.raises(MissionError):
        svc.manage(first["id"], "reopen", **OWNER, expected_revision=archived["revision"])


def test_changed_worktree_cannot_use_steered_cache(svc, repo):
    s = svc.create_session(**GIT)
    original = _finish(svc, s, "oscar")
    assert "Pythonmoduler 1," in original["artifacts"][0]["evidence"]["codebase"]["summary"]
    package = svc.base / "agent-workspaces" / s["id"] / "skills" / "ecom_ops"
    (package / "changed.py").write_text("value=42")
    svc.control(original["id"], "steer", goal="Uppdatera kodanalysen", **ADMIN)
    updated = _finish(svc, s, "oscar")
    assert "Pythonmoduler 2," in updated["artifacts"][-1]["evidence"]["codebase"]["summary"]
    with pytest.raises(MissionError):
        svc.export(s["id"], expected_revision=s["revision"], version=1, **ADMIN)


def test_solo_turn_reads_then_recruits_specialists_and_filters_unreviewed_history(svc, routed):
    s = svc.create_session(**OWNER, goal="Granska kundservice", solo=True)
    mid = _mid(s)
    first = _finish(svc, s)
    assert first["response"] and first["response_checks"] == ["support"]
    assert (
        not first["analysis"] and not first["artifacts"] and not first["collaboration"]["diverse"]
    )
    assert [role for role, _, _ in routed.calls] == ["planner", "planner"]
    with pytest.raises(MissionError):
        svc.artifact(mid, **OWNER)
    with pytest.raises(MissionError):
        svc.control(
            mid,
            "revise",
            **OWNER,
            agent_id="agent-1-1",
            expected_version=1,
            goal="Visa mer detaljer.",
        )
    routed.calls.clear()

    def decide(role, view):
        if role == "planner":
            if not view["observations"]:
                return dict(action="read", checks=["support"])
            return dict(assign=[dict(checks=["support"], objective="Kontrollera prioriteringar.")])
        return turns.simulate(role, view)

    routed.decide = decide
    second = svc.send(s["id"], **OWNER, expected_revision=1, goal="Låt teamet granska kundservice.")
    result = _finish(svc, second)
    assert not result["response"] and result["analysis"] and result["collaboration"]["diverse"]
    assert len(result["artifacts"]) == 1
    assert sum(t["id"] == "support" for t in result["tasks"]) == 1
    assert routed.calls[0][1]["observations"] == {}
    assert routed.calls[0][1]["history"][0]["unreviewed_answer"] == first["response"]
    assert all(
        "unreviewed_answer" not in json.dumps(ctx)
        for role, ctx, _ in routed.calls
        if role != "planner"
    )
    assert svc.fork_session(s["id"], **OWNER, expected_revision=2, goal="Följ upp granskningen.")[
        "solo"
    ]


@pytest.mark.parametrize(
    "bad",
    [
        dict(action="answer", summary="Färdig granskning.", evidence=["support"]),
        dict(action="read", checks=["support"]),
        dict(action="read", checks=["codebase"]),
        dict(assign=[dict(checks=["marketing"], objective="Kontrollera en sak.")]),
        dict(action="answer", summary="Felaktigt underlag.", evidence=["support", "marketing"]),
    ],
)
def test_direct_answer_cannot_skip_required_reads_repeat_or_escalate(bad):
    view = dict(
        session_agent=True,
        observations={"support": {}},
        catalog={"support": {}, "marketing": {}},
        required=["marketing"],
        turns_left=4,
        remaining_calls=10,
        max_specialists=2,
    )
    with pytest.raises(ValueError):
        protocol.validate("planner", view, json.dumps(bad))
    view.update(turns_left=1)
    with pytest.raises(ValueError):
        protocol.validate("planner", view, json.dumps(dict(action="read", checks=["marketing"])))
