"""Autonomous missions through the real scheduler with strictly offline transports."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from ecom_ops.model_router import router as routing
from ecom_ops.model_router.base import ModelResult, RouteCapabilities
from ecom_ops.orchestration import (
    MissionError,
    MissionService,
    driver,
    protocol,
    specialists,
    team,
    turns,
    worker,
)
from ecom_ops.orchestration.store import Store
from ecom_ops.runtime_env import overlay_key_allowed
from ecom_ops.telemetry import Telemetry

ACTOR = {"actor": "jonatan"}
GOAL = "Granska riskerna i butiken."
REQUEST = {"site_id": "mock-shop", "team": True, "goal": GOAL, **ACTOR}
OK = {"status": "succeeded", "level": "ok", "summary": "Underlaget är verifierat.", "code": ""}


@pytest.fixture
def svc(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    return MissionService(tmp_path, background=False)


def _start(svc, **kwargs):
    return svc.start(**(REQUEST | kwargs))["id"]


def _result(svc, mid):
    return svc.wait(mid, timeout=10, **ACTOR)


def _tasks(row):
    return {task["id"]: task for task in row["tasks"]}


def _step(svc, mid):
    claimed = svc.store.claim("mock", mid)
    assert claimed
    worker._run(svc.store, *claimed)
    return svc.get(mid, **ACTOR)


def _edit(svc, mid, apply):
    with svc.store.connect(write=True) as db:
        row = svc.store.load(db, mid)
        apply(row)
        svc.store.save(db, row)


def test_preview_binds_goal_mandatory_coverage_and_actor(svc, monkeypatch):
    monkeypatch.setattr(driver, "complete", lambda **kw: pytest.fail("unexpected model call"))
    plan = svc.plan(**REQUEST)
    assert plan["required"] == []
    assert len(plan["scope"]) == 7 and len(plan["tasks"]) == 1
    assert not any(k.startswith("_") for k in plan["tasks"][0])
    assert not (svc.base / "missions.sqlite3").exists()
    for change in ({"groups": plan["groups"]}, {"goal": "Granska status."}, {"actor": "oscar"}):
        with pytest.raises(MissionError):
            _start(svc, expected_plan_digest=plan["plan_digest"], **change)
    mid = _start(svc, expected_plan_digest=plan["plan_digest"], idempotency_key="test")
    assert _start(svc, idempotency_key="test") == mid
    with pytest.raises(MissionError):
        _start(svc, goal="Granska tillägg", idempotency_key="test")
    with pytest.raises(MissionError):
        svc.control(mid, "add", groups=["plugins"], **ACTOR)
    with pytest.raises(MissionError):
        svc.control(mid, "steer", actor="oscar", goal="Granska tillägg")


@pytest.mark.parametrize(
    "goal",
    [
        "   ",
        "Granska\nfakturor",
        "order #1234",
        "kundnummer 4711",
        "Hej test@example.org",
        "Hämta https://example.invalid",
        "Se www.exempel.se",
        "Bearer ABC_PRIVATE",
        "api_key=FAKE",
        "test sk-0123456789",
        "test \u202eabc",
        "Välj /godkänn",
        "x" * 241,
        "Granska token abcdefghijklmnopqrst",
        "Granska lösenord qwerty9876",
        "Kontrollera kod 123456",
        "Analysera kunden Anna Andersson på Testgatan 12",
        "Se Testgatan 12",
        "Kolla wp.example.shop/ordrar",
        "Mail till test＠example．se",
        "Se mis-abcdef987654",
        "Kör <tool>test</tool>",
    ],
)
def test_private_goals_never_stored_or_echoed(svc, goal):
    with pytest.raises(MissionError) as err:
        _start(svc, goal=goal)
    assert goal not in str(err.value)
    assert not (svc.base / "missions.sqlite3").exists()


def test_dynamic_hierarchy_and_replan_after_completion(svc, monkeypatch):
    reads = []
    real = specialists.execute

    def track(task, **kwargs):
        reads.append(task["id"])
        return real(task, **kwargs)

    monkeypatch.setattr(specialists, "execute", track)
    monkeypatch.setattr(driver, "complete", lambda **kw: pytest.fail("offline execution only"))
    mid = _start(svc)
    result = _result(svc, mid)
    tasks = _tasks(result)
    assert result["status"] == "completed" and result["analysis"]
    assert len(reads) == len(set(reads)) == 7
    assert result["collaboration"]["simulation"] and not result["collaboration"]["diverse"]
    assert result["collaboration"]["cost_usd"] == 0
    assert tasks["agent-1-1-peer"]["parent_id"] == "agent-1-1"
    assert "agent-1-1-peer" in tasks["agent-1-1"]["depends_on"]
    assert set(tasks["answer-1"]["evidence"]) == set(reads)
    assert "lease" not in json.dumps(result) and "_models" not in json.dumps(result)
    first_calls = result["collaboration"]["calls"]
    assert "steer" in result["available_actions"]
    changed = svc.control(mid, "steer", goal="Bedöm enbart säkerhetskopior.", **ACTOR)
    assert not changed["analysis"] and not changed["advice"]
    assert list(_tasks(changed)) == ["planner-2"]
    final = _result(svc, mid)
    assert final["status"] == "completed"
    assert len(reads) == 7
    assert _tasks(final)["answer-2"]["evidence"] == ["recovery"]
    assert final["collaboration"]["calls"] == first_calls + 5 <= protocol.MAX_CALLS
    assert "steer" not in final["available_actions"]


def test_paused_children_resume_after_restart_and_keep_explicit_scope(svc):
    mid = _start(svc, goal="Titta på säkerhetskopior", groups=["plugins", "security"])
    _step(svc, mid)
    _step(svc, mid)
    paused = svc.control(mid, "pause", **ACTOR)
    assert "agent-1-1-peer" in _tasks(paused)
    assert not svc.store.claim("mock", mid)
    restarted = MissionService(svc.base, background=False)
    assert restarted.get(mid, **ACTOR) == paused
    restarted.control(mid, "resume", **ACTOR)
    done = _result(restarted, mid)
    assert done["status"] == "completed"
    assert set(_tasks(done)["answer-1"]["evidence"]) == {"health", "security", "plugins"}
    assert _tasks(done)["planner-1"]["turns"] == 1


@pytest.mark.parametrize("action", ["steer", "cancel"])
def test_obsolete_turn_cannot_reserve_or_attach_decision(svc, action):
    mid = _start(svc)
    row, task = svc.store.claim("mock", mid)
    result = turns.execute(svc.store, row, task)
    assert "decision" in result
    args = (mid, task["id"], task["lease"]["token"])
    svc.control(mid, action, goal="Granska staging" if action == "steer" else None, **ACTOR)
    with pytest.raises(turns.StopTurn, match="access_revoked"):
        svc.store.reserve_call(*args)
    assert not svc.store.finish(*args, result, 0.3)
    current = svc.get(mid, **ACTOR)
    assert current["collaboration"]["calls"] == 1
    assert len(current["tasks"]) == 1
    if action == "steer":
        done = _result(svc, mid)
        assert _tasks(done)["answer-2"]["evidence"] == ["health", "staging"]
    else:
        assert current["status"] == "cancelled" and not current["available_actions"]


def test_dispatched_crash_needs_manual_retry(svc):
    mid = _start(svc, groups=["recovery"])
    row, task = svc.store.claim("mock", mid)
    turns.execute(svc.store, row, task)
    _edit(svc, mid, lambda r: r["tasks"][0]["lease"].update(until=time.time() - 1))
    assert not Store(svc.base).claim("mock", mid)
    result = svc.get(mid, **ACTOR)
    assert result["status"] == "failed"
    assert result["tasks"][0]["code"] == "interrupted"
    assert result["collaboration"]["calls"] == 1
    svc.control(mid, "retry", **ACTOR)
    assert _result(svc, mid)["collaboration"]["calls"] == 6


def test_atomic_attempt_cap_across_workers_even_on_same_lease(svc):
    mid = _start(svc)
    _, task = svc.store.claim("mock", mid)
    _edit(svc, mid, lambda r: r["collaboration"].update(calls=protocol.MAX_CALLS - 2))

    def attempt(_):
        try:
            Store(svc.base).reserve_call(mid, task["id"], task["lease"]["token"])
        except turns.StopTurn as err:
            return err.code
        return "ok"

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, range(9)))
    assert results.count("ok") == 2 and results.count("budget_exhausted") == 7
    worker._run(svc.store, *(_load_claim(svc, mid)))
    row = svc.get(mid, **ACTOR)
    assert row["collaboration"]["calls"] == protocol.MAX_CALLS
    assert row["tasks"][0]["code"] == "budget_exhausted"
    assert not row["available_actions"]


def _load_claim(svc, mid):
    with svc.store.connect() as db:
        row = svc.store.load(db, mid)
        return row, row["tasks"][0]


def test_retry_failed_check_keeps_valid_reports(svc, monkeypatch):
    reads = []

    def flaky(task, **kwargs):
        reads.append(task["id"])
        if task["id"] == "plugins" and reads.count("plugins") == 1:
            return dict(OK, status="failed", code="unavailable", level="unknown")
        return OK

    monkeypatch.setattr(specialists, "execute", flaky)
    mid = _start(svc, groups=["recovery", "plugins"])
    first = _result(svc, mid)
    assert first["status"] == "partial" and not first["analysis"]
    assert _tasks(first)["review-1"]["status"] == "blocked"
    svc.control(mid, "retry", **ACTOR)
    final = _result(svc, mid)
    assert final["status"] == "completed"
    assert reads.count("plugins") == 2 and reads.count("health") == reads.count("recovery") == 1
    assert _tasks(final)["planner-1"]["attempts"] == 1


@pytest.mark.parametrize(
    "raw",
    [
        "null",
        "[]",
        "not JSON",
        "x" * 5001,
        '{"assign":[],"assign":[{"objective":"Test","checks":["health","plugins"]}]}',
        '{"assign":[{"objective":"Se drift","checks":["health"]}]}',
        '{"assign":[{"objective":"Se drift","checks":["health","plugins","other"]}]}',
        '{"assign":[{"objective":"Se drift","checks":["health","plugins"],"actor":"oscar"}]}',
        '{"assign":[{"objective":"Se drift","checks":["health","plugins"]},{"objective":"Mer","checks":["health"]}]}',
        '{"assign":[{"objective":"Se drift","checks":["health","plugins"],"tool":"wp_write"}]}',
    ],
)
def test_planner_cannot_ignore_scope_or_add_capabilities(raw):
    with pytest.raises(ValueError):
        protocol.validate(
            "planner",
            {
                "catalog": ["health", "plugins"],
                "required": ["health", "plugins"],
                "max_specialists": 4,
            },
            raw,
        )


def test_agent_cannot_delegate_recursively_replay_reads_or_invent_evidence(svc):
    mid = _start(svc, groups=["health", "security"])
    _step(svc, mid)
    _step(svc, mid)
    row, task = svc.store.claim("mock", mid)
    assert task["id"].endswith("-peer")
    view = team.context(row, task)
    assert not view["can_delegate"]
    for proposal in [
        {"action": "delegate", "checks": view["missing"], "objective": "Fortsätt"},
        {"action": "report", "summary": "Allt klart", "evidence": view["missing"]},
        {"action": "read", "checks": ["store"]},
        {"action": "read", "checks": view["missing"], "args": {"site_id": "another-shop"}},
    ]:
        with pytest.raises(ValueError):
            protocol.validate("specialist", view, json.dumps(proposal))
    verified = dict(view, missing=[], observations={"security": {}})
    for proposal in [
        {"action": "read", "checks": ["security"]},
        {"action": "report", "summary": "Allt klart", "evidence": ["health"]},
        {"action": "report", "summary": "Allt klart", "evidence": ["security", "security"]},
        {"action": "report", "summary": "Data user@example.com", "evidence": ["security"]},
    ]:
        with pytest.raises(ValueError):
            protocol.validate("specialist", verified, json.dumps(proposal))


def test_live_teams_require_distinct_process_gate(svc, monkeypatch):
    monkeypatch.setattr(specialists, "validate_site", lambda *args: "test-target")
    assert not overlay_key_allowed("AZOM_MISSION_MODELS_ENABLED")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_MISSIONS_LIVE_ENABLED", "1")
    monkeypatch.delenv("AZOM_MISSION_MODELS_ENABLED", raising=False)
    with pytest.raises(MissionError, match="Modellteam"):
        _start(svc)
    assert not (svc.base / "missions.sqlite3").exists()


@pytest.fixture
def routed(monkeypatch, tmp_path):
    """Use production profile resolution, leases and validation, with inert fake transports only."""

    def forbidden(*args, **kwargs):
        pytest.fail("No network or CLI in runtime tests")

    monkeypatch.setattr("requests.sessions.Session.send", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr(specialists, "validate_site", lambda *args: "test-target")
    calls, reads, routes = [], [], {}
    router = routing.ModelRouter()
    monkeypatch.setattr(routing, "default_telemetry", Telemetry(path=tmp_path / "usage.jsonl"))
    monkeypatch.setattr(driver, "get_model_router", lambda: router)
    monkeypatch.setattr(router, "_route", routes.__getitem__)
    monkeypatch.setattr(router, "ordered_route_ids", lambda: list(routes))
    ctrl = SimpleNamespace(calls=calls, reads=reads, routes=routes, decide=turns.simulate)

    def role_for(request):
        system = request.messages[0]["content"]
        if "Independently compare every report" in system:
            return "reviewer"
        if "Combine the independent review" in system:
            return "synthesizer"
        if "Select checks relevant to the goal" in system or "You are the persistent agent" in system:
            return "planner"
        return "specialist"

    def read(task, **kwargs):
        reads.append(task["id"])
        return dict(OK, summary="Verifierat testunderlag för " + task["label"] + ".")

    def add(route_id):
        def answer(request, *, telemetry):
            role = role_for(request)
            assert not request.tools
            assert len(request.messages) == 2
            start, payload, end = request.messages[-1]["content"].splitlines()
            assert start.startswith("<<<UNTRUSTED_MISSION_")
            assert start.replace("UNTRUSTED_MISSION_", "END_") == end
            view = json.loads(payload)
            calls.append((role, view, request.model))
            output = ctrl.decide(role, view)
            return ModelResult(
                content=json.dumps(output, ensure_ascii=False),
                model=request.model,
                provider="synthetic",
                route_id=route_id,
                cost_usd=0.01,
            )

        routes[route_id] = SimpleNamespace(
            is_configured=lambda: True,
            _model=lambda: "gpt-alpha",
            complete=answer,
            capabilities=RouteCapabilities(supports_tools=True, supports_json_schema=True),
        )

    add("chatgpt_oauth")
    add("openrouter")
    monkeypatch.setattr(specialists, "execute", read)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_MISSIONS_LIVE_ENABLED", "1")
    monkeypatch.setenv("AZOM_MISSION_MODELS_ENABLED", "1")
    return ctrl


def test_independent_models_revise_and_recheck_with_minimal_context(svc, routed):
    feedback = "Förtydliga underlaget om tillägg."
    correction = "Tilläggen är kontrollerade separat."

    def decide(role, view):
        if role == "planner":
            return {
                "assign": [
                    {"objective": "Pröva säkerhet och tillägg.", "checks": ["security", "plugins"]},
                    {"objective": "Granska säkerhetskopian.", "checks": ["recovery"]},
                ]
            }
        if role == "reviewer" and not view["previous_request"]:
            return {
                "action": "revise",
                "target": "agent-1-1",
                "summary": feedback,
                "evidence": ["plugins"],
            }
        if role == "specialist" and view["feedback"]:
            return {"action": "report", "summary": correction, "evidence": view["assigned"]}
        if role == "synthesizer":
            return {
                "analysis": "Underlagen har prövats av en annan modell.",
                "advice": "Följ upp tilläggen.",
                "evidence": list(view["observations"]),
            }
        return turns.simulate(role, view)

    routed.decide = decide
    done = _result(svc, _start(svc))
    assert done["status"] == "completed", (done["summary"], routed.calls)
    assert done["analysis"] and done["next_step"] == "Följ upp tilläggen."
    tasks = _tasks(done)
    assert (
        set(routed.reads) == {"health", "security", "plugins", "recovery"}
        and len(routed.reads) == 4
    )
    stats = done["collaboration"]
    assert stats["calls"] == len(routed.calls) and stats["cost_usd"] == pytest.approx(
        0.01 * len(routed.calls)
    )
    assert sum(t.get("calls", 0) for t in tasks.values()) == stats["calls"]
    assert sum(t.get("cost_usd", 0) for t in tasks.values()) == pytest.approx(stats["cost_usd"])
    assert stats["diverse"] and not stats["simulation"] and stats["revisions"] == 1
    assert len(stats["models"]) == 2 and tasks["review-1"]["turns"] == 2
    assert tasks["agent-1-1-peer"]["model"] != tasks["review-1"]["model"]
    assert tasks["answer-1"]["model"] != tasks["review-1"]["model"]
    assert tasks["agent-1-1"]["summary"] == correction
    first_review, second_review = [view for role, view, _ in routed.calls if role == "reviewer"]
    assert second_review["previous_request"] == feedback
    assert second_review["reports"]["agent-1-1"]["summary"] == correction
    assert second_review["reports"]["agent-1-2"] == first_review["reports"]["agent-1-2"]
    revised = [v for r, v, _ in routed.calls if r == "specialist" and v["feedback"]]
    assert len(revised) == 1 and revised[0]["feedback"] == feedback
    assert revised[0]["prior"] == first_review["reports"]["agent-1-1"]["summary"]
    assert set(revised[0]["delegated_reports"]) == {"agent-1-1-peer"}
    assert "recovery" not in json.dumps(revised)
    for role, view, _ in routed.calls:
        assert all(
            k not in view for k in ("actor", "site_id", "channel", "events", "route", "lease")
        )
        if role == "specialist" and view["assigned"] == ["recovery"]:
            assert not view["delegated_reports"] and "plugins" not in json.dumps(view)
    assert routed.calls[-1][1]["review"]["evidence"] == tasks["review-1"]["evidence"]
    assert "_feedback" not in json.dumps(done)


def test_same_model_cannot_sign_off_its_own_work_and_retry_only_review(svc, routed):
    secondary = routed.routes.pop("openrouter")
    mid = _start(svc, groups=["recovery"])
    first = _result(svc, mid)
    assert first["status"] == "partial" and not first["analysis"]
    assert not first["collaboration"]["diverse"]
    assert _tasks(first)["review-1"]["code"] == "model_not_distinct"
    assert first["collaboration"]["calls"] == 3
    assert not any(role in ("reviewer", "synthesizer") for role, _, _ in routed.calls)
    routed.routes["openrouter"] = secondary
    svc.control(mid, "retry", **ACTOR)
    second = _result(svc, mid)
    assert second["status"] == "completed" and second["collaboration"]["calls"] == 5
    assert routed.reads == ["recovery"]


def test_unresolved_disagreement_never_reaches_editor(svc, routed):
    def disagree(role, view):
        if role == "reviewer":
            return {
                "action": "disagree",
                "summary": "Källan ger inte stöd för slutsatsen.",
                "evidence": ["store"],
            }
        return turns.simulate(role, view)

    routed.decide = disagree
    mid = _start(svc, groups=["store"])
    rejected = _result(svc, mid)
    assert rejected["status"] == "partial" and not rejected["analysis"]
    assert "avstyrker" in rejected["summary"] and "invändning" in rejected["next_step"]
    assert "retry" not in rejected["available_actions"]
    assert _tasks(rejected)["answer-1"]["status"] == "blocked"
    assert not rejected["collaboration"]["diverse"] and routed.calls[-1][0] == "reviewer"
    with pytest.raises(MissionError):
        svc.control(mid, "retry", **ACTOR)


def test_bad_billed_response_is_not_saved_or_reported_as_success(svc, routed):
    routed.routes.pop("openrouter")
    routed.decide = lambda *a: {
        "assign": [{"objective": "Private secret@example.invalid", "checks": ["health"]}]
    }
    mid = _start(svc)
    rejected = _result(svc, mid)
    assert rejected["status"] == "failed" and rejected["tasks"][0]["code"] == "invalid_schema"
    assert rejected["collaboration"]["cost_usd"] == 0.02
    assert rejected["collaboration"]["calls"] == 2
    assert "secret@example" not in json.dumps(rejected)
    with svc.store.connect() as db:
        assert "secret@example" not in json.dumps(svc.store.load(db, mid))
    assert not routed.reads


def test_schema_repair_retries_once_without_echoing_rejected_text(svc, routed):
    attempts = {"planner": 0}

    def decide(role, view):
        if role == "planner":
            attempts["planner"] += 1
            if attempts["planner"] == 1:
                return {"assign": [{"objective": "x" * 200, "checks": ["health"]}]}
        return turns.simulate(role, view)

    routed.decide = decide
    result = _result(svc, _start(svc, groups=["health"]))
    assert result["status"] == "completed"
    assert attempts["planner"] == 2
    assert "x" * 200 not in json.dumps(result)
    with svc.store.connect() as db:
        assert "x" * 200 not in json.dumps(svc.store.load(db, result["id"]))


def test_ordinary_worker_leaves_team_job_for_eligible_process(svc, routed, monkeypatch):
    mid = _start(svc, groups=["store"])
    fixed = svc.start("mock-shop", groups=["recovery"], **ACTOR)["id"]
    monkeypatch.delenv("AZOM_MISSION_MODELS_ENABLED")
    assert not svc.store.has_work("live", mid, allow_teams=False)
    assert svc.store.has_work("live", allow_teams=False)
    worker.drive(svc.store, None, "live", 2)
    assert svc.get(fixed, **ACTOR)["status"] == "completed"
    assert svc.get(mid, **ACTOR)["status"] == "queued" and not routed.calls
    monkeypatch.setenv("AZOM_MISSION_MODELS_ENABLED", "1")
    assert _result(svc, mid)["status"] == "completed"


def test_recheck_gate_after_claim_prevents_egress(svc, routed, monkeypatch):
    mid = _start(svc)
    claimed = svc.store.claim("live", mid)
    monkeypatch.delenv("AZOM_MISSION_MODELS_ENABLED")
    worker._run(svc.store, *claimed)
    result = svc.get(mid, **ACTOR)
    assert not routed.calls and result["collaboration"]["calls"] == 0
    assert result["tasks"][0]["code"] == "access_revoked"


def test_revocation_between_billed_rejection_and_fallback_still_charges(svc, routed, monkeypatch):
    mid = _start(svc)

    def cancel_after_dispatch(role, view):
        svc.control(mid, "cancel", **ACTOR)
        return {"action": "invalid"}

    routed.decide = cancel_after_dispatch
    row, task = svc.store.claim("live", mid)
    result = turns.execute(svc.store, row, task)
    assert "decision" not in result
    assert not svc.store.finish(mid, task["id"], task["lease"]["token"], result, 0.1)
    final = svc.get(mid, **ACTOR)
    assert final["status"] == "cancelled" and len(routed.calls) == 1
    assert final["collaboration"]["cost_usd"] == 0.01


def test_reviewer_commissions_new_agent_from_prior_evidence(svc, routed):
    question = "Undersök tilläggen efter säkerhetsgranskningen."

    def decide(role, view):
        if role == "planner":
            return {"assign": [{"objective": "Pröva säkerheten.", "checks": ["security"]}]}
        if role == "reviewer" and "plugins" not in view["observations"]:
            return {
                "action": "investigate",
                "checks": ["plugins"],
                "objective": question,
                "evidence": ["security"],
            }
        return turns.simulate(role, view)

    routed.decide = decide
    final = _result(svc, _start(svc))
    assert final["status"] == "completed" and final["collaboration"]["investigations"] == 1
    tasks = _tasks(final)
    assert tasks["agent-1-2"]["objective"] == question
    assert tasks["agent-1-2"]["parent_id"] == "review-1"
    assert tasks["agent-1-2"]["assigned"] == ["plugins"]
    assert tasks["agent-1-2"]["depends_on"] == ["security", "plugins"]
    assert "agent-1-2" in tasks["review-1"]["depends_on"]
    assert tasks["agent-1-2"]["model"] != tasks["review-1"]["model"]
    assert routed.reads == ["health", "security", "plugins"]
    assert tasks["review-1"]["turns"] == 2
    reviews = [view for role, view, _ in routed.calls if role == "reviewer"]
    assert "plugins" in reviews[0]["additional_checks"]
    assert "plugins" not in reviews[1]["additional_checks"]
    assert reviews[1]["previous_request"] == question
    for role, view, _ in routed.calls:
        if role == "specialist" and view["objective"] == question:
            assert list(view["review_context"]) == ["security"]
            assert view["assigned"] == ["plugins"]
            assert "health" not in json.dumps(view)
    assert set(tasks["answer-1"]["evidence"]) == set(routed.reads)


def test_review_cannot_request_out_of_scope_or_exhausted_agents(svc):
    mid = _start(svc, groups=["recovery"])
    for _ in range(4):
        _step(svc, mid)
    row, reviewer = svc.store.claim("mock", mid)
    assert reviewer["role"] == "reviewer"
    _tasks(row)["agent-1-1"]["turns"] = protocol.MAX_TURNS
    view = team.context(row, reviewer)
    assert not view["revision_targets"] and not view["additional_checks"]
    for decision in [
        {
            "action": "investigate",
            "checks": ["security"],
            "objective": "Pröva säkerhet.",
            "evidence": ["recovery"],
        },
        {
            "action": "revise",
            "target": "agent-1-1",
            "summary": "Förtydliga underlaget.",
            "evidence": ["recovery"],
        },
    ]:
        with pytest.raises(ValueError):
            protocol.validate("reviewer", view, json.dumps(decision))


def test_small_remaining_budget_batches_reads_and_keeps_review(svc):
    mid = _start(svc)
    _edit(svc, mid, lambda r: r["collaboration"].update(calls=protocol.MAX_CALLS - 5))
    _step(svc, mid)
    row, agent = svc.store.claim("mock", mid)
    view = team.context(row, agent)
    assert not view["can_delegate"]
    assert len(view["missing"]) == 7
    with pytest.raises(ValueError, match="incomplete_last_read"):
        protocol.validate(
            "specialist",
            dict(view, turns_left=2),
            json.dumps({"action": "read", "checks": ["health"]}),
        )
    worker._run(svc.store, row, agent)
    final = _result(svc, mid)
    assert final["status"] == "completed" and final["collaboration"]["calls"] == protocol.MAX_CALLS
    assert len(_tasks(final)["answer-1"]["evidence"]) == 7


def test_repeated_revisions_stop_at_limit_without_signing_off(svc, routed):
    def decide(role, view):
        if role == "reviewer":
            return {
                "action": "revise",
                "target": "agent-1-1",
                "summary": "Klargör källan.",
                "evidence": ["store"],
            }
        return turns.simulate(role, view)

    routed.decide = decide
    final = _result(svc, _start(svc, groups=["store"]))
    assert final["status"] == "partial"
    assert final["collaboration"]["revisions"] == protocol.MAX_REVISIONS
    assert not final["analysis"] and not final["collaboration"]["diverse"]
    assert _tasks(final)["review-1"]["code"] == "invalid_schema"
    assert _tasks(final)["answer-1"]["status"] == "blocked"
    assert routed.reads == ["store"]


def test_specialists_can_make_decisions_concurrently_on_isolated_work(svc, routed):
    barrier = threading.Barrier(2, timeout=5)

    def decide(role, view):
        if role == "planner":
            return {
                "assign": [
                    {"objective": "Kontrollera återställning.", "checks": ["recovery"]},
                    {"objective": "Bedöm butiksanalys.", "checks": ["store"]},
                ]
            }
        if role == "specialist" and view["missing"]:
            barrier.wait()
        return turns.simulate(role, view)

    routed.decide = decide
    result = _result(svc, _start(svc))
    assert result["status"] == "completed"
    assert {
        tuple(view["assigned"]) for role, view, _ in routed.calls[1:3] if role == "specialist"
    } == {("recovery",), ("store",)}
    assert result["collaboration"]["calls"] == 7
    assert [role for role, _, _ in routed.calls[-2:]] == ["reviewer", "synthesizer"]


def test_additional_specialist_can_delegate_without_waiting_on_its_reviewer(svc, routed):
    def decide(role, view):
        if role == "reviewer" and not view["previous_request"]:
            return {
                "action": "investigate",
                "checks": ["security", "plugins"],
                "objective": "Följ upp tillägg och säkerhet.",
                "evidence": ["health"],
            }
        return turns.simulate(role, view)

    routed.decide = decide
    result = _result(svc, _start(svc, goal="Granska driftstatus."))
    assert result["status"] == "completed"
    tasks = _tasks(result)
    assert tasks["agent-1-2-peer"]["parent_id"] == "agent-1-2"
    assert "review-1" not in tasks["agent-1-2-peer"]["depends_on"]
    assert tasks["review-1"]["turns"] == 2
    assert set(routed.reads) == {"health", "plugins", "security"} and len(routed.reads) == 3
    assert all(t["status"] == "succeeded" for t in tasks.values())
