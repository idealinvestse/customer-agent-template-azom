"""Cross-domain decisions, version semantics, user surfaces and permission boundaries."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.mission_handlers import queue_safe_mission_text
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cli import main
from ecom_ops.orchestration import (
    MissionError,
    MissionService,
    operations,
    project,
    specialists,
    turns,
    worker,
)
from ecom_ops.orchestration.capabilities import Evidence
from ecom_ops.rbac import ROLE_PERMISSIONS, Permission
from test_team_runtime import routed as routed

OWNER = {"actor": "jonatan"}
TEAM = dict(OWNER, project=True, team=True, goal="Samordna support och marknadsföring.")


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    return MissionService(background=False)


def _run(svc, **opts):
    mid = svc.start(**(TEAM | opts))["id"]
    return svc.wait(mid, actor=opts.get("actor", "jonatan"), timeout=10)


def test_real_project_does_not_depend_on_wp_and_filters_authorization(svc, monkeypatch):
    monkeypatch.setattr(specialists, "validate_site", lambda *a: pytest.fail("WP dependency"))
    monkeypatch.setitem(
        ROLE_PERMISSIONS, "viewer", frozenset({Permission.READ, Permission.MARKETING_READ})
    )
    assert list(project.available_groups("jonatan")) == ["marketing"]
    row = _run(svc, goal="Förbered en kampanj")
    assert row["status"] == "completed" and not row["site_id"] and row["project"]
    assert row["artifacts"][0]["items"][0]["area"] == "marketing"
    assert row["artifacts"][0]["evidence"]["marketing"]["level"] == "unknown"
    assert all("item" not in task for task in row["tasks"])
    for groups in (["support"], ["channels"], ["health"], [], ["models", "marketing"]):
        with pytest.raises(MissionError):
            svc.start(**TEAM, groups=groups)
    with pytest.raises(MissionError):
        svc.start("mock-shop", project=True, **OWNER)


@pytest.mark.parametrize("goal", ["Granska modellroutern", "Granska tillägg", "Granska kanalerna"])
def test_scoped_out_goal_cannot_trigger_unrelated_reads(svc, goal):
    result = _run(svc, goal=goal)
    assert result["status"] == "failed" and not result["artifacts"]
    assert result["tasks"][0]["code"] == "out_of_scope"
    assert len(result["tasks"]) == 1 and "retry" not in result["available_actions"]
    assert result["collaboration"]["calls"] == 1


def test_project_mixed_site_binding_and_full_scope(svc, monkeypatch):
    seen = []
    original = specialists.execute

    def read(task, **kwargs):
        assert task["target"] == specialists.validate_site("mock-shop", "oscar")
        seen.append(task["id"])
        return original(task, **kwargs)

    monkeypatch.setattr(specialists, "execute", read)
    required = svc.plan("mock-shop", actor="oscar", project=True)
    assert len(required["tasks"]) > 16
    row = svc.start(
        "mock-shop", actor="oscar", project=True, expected_plan_digest=required["plan_digest"]
    )
    final = svc.wait(row["id"], actor="oscar", timeout=40)
    assert final["status"] == "completed", [
        (t["id"], t["code"]) for t in final["tasks"] if t["code"]
    ]
    assert len(seen) == 7 and len(set(seen)) == 7
    assert "add" not in final["available_actions"]
    with pytest.raises(MissionError):
        svc.start("mock-shop", actor="oscar", expected_plan_digest=required["plan_digest"])


def test_project_permissions_are_checked_before_pause_cancel_read_or_model_turn(svc, monkeypatch):
    mid = svc.start(**TEAM, groups=["marketing"])["id"]
    claim = svc.store.claim("mock", mid)
    monkeypatch.setitem(
        ROLE_PERMISSIONS, "viewer", ROLE_PERMISSIONS["viewer"] - {Permission.MARKETING_READ}
    )
    for action in ("cancel", "pause"):
        with pytest.raises(MissionError):
            svc.control(mid, action, **OWNER)
    with pytest.raises(MissionError):
        svc.get(mid, **OWNER)
    assert svc.list(**OWNER) == []
    with svc.store.connect() as db:
        assert svc.store.load(db, mid)["status"] == "running"
    worker._run(svc.store, *claim)
    with svc.store.connect() as db:
        row = svc.store.load(db, mid)
        assert row["tasks"][0]["code"] == "access_revoked"
        assert not row["collaboration"]["calls"]


def test_local_source_cannot_export_unvalidated_strings(svc, monkeypatch):
    caps = tuple(
        replace(c, read=lambda _: Evidence("ok", "Raw user@example.org"))
        if c.key == "marketing"
        else c
        for c in operations.CAPABILITIES
    )
    monkeypatch.setattr(operations, "CAPABILITIES", caps)
    failed = _run(svc, groups=["marketing"])
    assert failed["status"] == "partial" and not failed["artifacts"]
    with svc.store.connect() as db:
        assert "user@example" not in json.dumps(svc.store.load(db, failed["id"]))


def test_real_router_can_share_one_peer_result_and_require_verification(svc, routed):
    def decide(role, view):
        if role == "reviewer" and not view["previous_request"]:
            return dict(
                action="revise",
                target="agent-1-1",
                consult="agent-1-2",
                summary="Stäm av kampanjplanen med supporten.",
                evidence=["support"],
            )
        answer = turns.simulate(role, view)
        if role == "specialist" and view.get("consultation"):
            answer["item"]["proposal"] = "Samordna kampanjstart med bemanningen i kundservice."
        return answer

    routed.decide = decide
    done = _run(svc, groups=["support", "marketing"])
    assert done["status"] == "completed", done["summary"]
    assert done["collaboration"]["diverse"] and done["collaboration"]["revisions"] == 1
    consulted = [v for r, v, _ in routed.calls if r == "specialist" and v.get("consultation")]
    assert len(consulted) == 1 and consulted[0]["consultation"]["item"]["area"] == "marketing"
    assert set(consulted[0]["observations"]) == {"support"}
    artifact = svc.artifact(done["id"], **OWNER)
    assert len(artifact["items"]) == 2 and artifact["version"] == 1
    assert "bemanningen" in artifact["items"][0]["proposal"]
    assert all(item["verify"] for item in artifact["items"])
    assert not any("item" in t for t in done["tasks"])
    reviewers = {model for role, _, model in routed.calls if role == "reviewer"}
    assert not reviewers.intersection(m for r, _, m in routed.calls if r == "specialist")


@pytest.mark.parametrize("bad", ["area", "verify", "grant", "secret", "disagree"])
def test_rejected_plan_is_never_an_artifact(svc, routed, bad):
    def decide(role, view):
        answer = turns.simulate(role, view)
        if bad == "disagree" and role == "reviewer":
            answer["action"] = "disagree"
        elif "item" in answer:
            item = answer["item"]
            if bad == "area":
                item["area"] = "models"
            if bad == "verify":
                item.pop("verify")
            if bad == "grant":
                item["approve"] = True
            if bad == "secret":
                item["proposal"] = "Bearer secret_value"
        return answer

    routed.decide = decide
    final = _run(svc, groups=["marketing"])
    assert final["status"] == "partial" and not final["artifacts"]
    assert not any("item" in t for t in final["tasks"])
    assert "secret_value" not in json.dumps(final)
    assert "fork" not in final["available_actions"]
    with pytest.raises(MissionError):
        svc.artifact(final["id"], **OWNER)


def test_conditional_revision_versions_and_isolated_variant(svc, monkeypatch):
    calls = []

    def read(ctx):
        calls.append(ctx.actor)
        return Evidence("info", f"Antal observationer {len(calls)}.")

    monkeypatch.setattr(
        operations,
        "CAPABILITIES",
        tuple(
            replace(c, read=read) if c.key == "marketing" else c for c in operations.CAPABILITIES
        ),
    )
    first = _run(svc, groups=["support", "marketing"])
    mid = first["id"]
    target = first["revision_targets"][1]
    proposal = dict(
        OWNER, agent_id=target, expected_version=1, goal="Prioritera risker inför kampanjstart"
    )
    with pytest.raises(MissionError):
        svc.control(mid, "revise", **(proposal | {"agent_id": "planner-1"}))
    for invalid in (None, True, 0, "1"):
        with pytest.raises(MissionError):
            svc.control(mid, "revise", **(proposal | {"expected_version": invalid}))
    changed = svc.control(mid, "revise", **proposal, idempotency_key="reply-1")
    assert not changed["analysis"] and not changed["artifacts"][0]["current"]
    assert changed == svc.control(mid, "revise", **proposal, idempotency_key="reply-1")
    with pytest.raises(MissionError):
        svc.artifact(mid, **OWNER)
    second = MissionService(background=False).wait(mid, **OWNER, timeout=10)
    assert second["collaboration"]["calls"] == first["collaboration"]["calls"] + 3
    assert len(calls) == 1
    v1 = svc.artifact(mid, version=1, **OWNER)
    v2 = svc.artifact(mid, **OWNER)
    assert not v1["current"] and v2["current"] and v2["version"] == 2
    assert v2["changes"]["updated"] == ["marketing"]
    assert v2["changes"]["unchanged"] == ["support"]
    assert v1["items"][0] == v2["items"][0] and v1["items"][1] != v2["items"][1]
    with pytest.raises(MissionError):
        svc.control(mid, "revise", **proposal)
    with pytest.raises(MissionError):
        svc.fork(mid, goal="Ta fram ett alternativ", expected_version=1, **OWNER)

    def fork(_):
        return MissionService(background=False).fork(
            mid,
            goal="Bedöm en annan kampanj",
            expected_version=2,
            idempotency_key="branch",
            **OWNER,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        copies = list(pool.map(fork, range(6)))
    assert len({c["id"] for c in copies}) == 1
    new = copies[0]
    assert new["id"] != mid and new["groups"] == first["groups"]
    assert not new["artifacts"] and not new["collaboration"]["calls"]
    assert new["origin"] == {"mission_id": mid, "version": 2}
    variant = svc.wait(new["id"], **OWNER, timeout=10)
    assert variant["status"] == "completed" and len(calls) == 2
    assert variant["artifacts"][0]["evidence"] != v2["evidence"]
    assert svc.get(mid, **OWNER) == second
    with pytest.raises(MissionError):
        svc.fork(mid, goal="Bedöm en annan kampanj", expected_version=2, actor="oscar")


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_project_team_from_chat_through_revision_and_fork(svc, tmp_path, channel):
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    bot.channel = channel

    def command(text):
        return bot.handle(101, "/uppdrag " + text).text

    assert "support" in command("områden") and "models" not in command("områden")
    assert "Projekt" in command("plan projekt support marketing")
    assert "team projekt" in command("teamplan projekt Granska support")
    first = command("team projekt Granska support och kampanjer")
    assert "Projekt" in first and "None" not in first
    mid = re.search("mis-[a-f0-9]{12}", first)[0]
    svc.wait(mid, **OWNER, timeout=10)
    assert "Förslag 1" in command(f"förslag {mid}")
    assert "omarbeta" in command(f"status {mid}")
    for verb in (f"omarbeta {mid} agent-1-1 1", f"variant {mid} 1"):
        assert "private" not in queue_safe_mission_text(
            f"/mission {verb} Fel private@example.invalid", telegram=True
        )
    assert "Köat" in command(f"omarbeta {mid} agent-1-1 1 Visa en annan prioritering")
    svc.wait(mid, **OWNER, timeout=10)
    assert "Arkiverad" in command(f"förslag {mid} 1")
    assert "Förslag 2" in command(f"förslag {mid}")
    forked = command(f"variant {mid} 2 Prioritera kundservice")
    branch = re.search("mis-[a-f0-9]{12}", forked)[0]
    assert branch != mid and svc.get(branch, **OWNER)["origin"]["mission_id"] == mid
    assert "Förslag 2" not in bot.handle(102, f"/uppdrag förslag {mid}").text


def test_project_cli(svc, capsys):
    def cli(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert "support" in cli("areas")["areas"]
    assert "health" in cli("areas", "--site", "mock-shop")["areas"]
    flags = (
        "--project",
        "--team",
        "--goal",
        "Bedöm risker i marknadsföring",
        "--groups",
        "marketing",
    )
    assert cli("plan", *flags)["project"]
    mid = cli("start", *flags)["id"]
    assert cli("artifact", mid)["artifact"]["version"] == 1
    updated = cli(
        "revise",
        mid,
        "--version",
        "1",
        "--agent",
        "agent-1-1",
        "--feedback",
        "Prioritera uppföljning",
    )
    assert len(updated["artifacts"]) == 2
    variant = cli("fork", mid, "--version", "2", "--goal", "Förbered en kampanj", "--enqueue")
    assert variant["origin"]["mission_id"] == mid


def test_chat_project_and_site_scope_survive_preview(svc, tmp_path):
    bot = BotHandler(store=ConversationStore(tmp_path / "chat.json"))
    scope = "projekt --site mock-shop --groups support,marketing,plugins"
    raw = f"/uppdrag teamplan {scope} Granska lansering"
    assert queue_safe_mission_text(raw, telegram=True) == raw
    preview = bot.handle(101, raw).text
    command = preview.splitlines()[-1]
    assert command == f"/uppdrag team {scope} Granska lansering", preview
    assert not svc.list(**OWNER)
    mid = re.search("mis-[a-f0-9]{12}", bot.handle(101, command).text)[0]
    row = svc.wait(mid, **OWNER, timeout=10)
    assert row["status"] == "completed" and row["site_id"] == "mock-shop"
    assert set(row["artifacts"][0]["evidence"]) == {"support", "marketing", "plugins", "health"}
    for suffix in (
        "--unknown test",
        "--groups --site Z",
        "--groups models Granska konton",
        "--site bad.invalid Granska butik",
    ):
        bot.handle(101, "/uppdrag team projekt " + suffix)
    assert len(svc.list(**OWNER)) == 1
    assert "private" not in queue_safe_mission_text(
        "/uppdrag team projekt --groups support,private@example.org Ny analys"
    )
    assert "private" not in queue_safe_mission_text(
        "/uppdrag start projekt support private@example.org"
    )
