"""Direct specialist questions through the durable graph and a network-free router."""

from __future__ import annotations

import json

import pytest

from ecom_ops.bot.mission_handlers import _team_lines
from ecom_ops.orchestration import MissionService, protocol, turns, worker
from test_team_runtime import routed as routed

OWNER = {"actor": "jonatan"}
TEAM = dict(
    OWNER,
    project=True,
    team=True,
    goal="Samordna kundservice och kampanjer. Fråga varandra om beroenden.",
    groups=["support", "marketing"],
)


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    return MissionService(background=False)


def test_mutual_questions_use_independent_turns_with_one_observation_and_no_draft(svc, routed):
    answer = "Särskild avstämning krävs för det här området."
    question = "Vilken uppgift behöver vi ta hänsyn till"

    def decide(role, view):
        result = turns.simulate(role, view)
        if view.get("question"):
            result["summary"] = answer
        return result

    routed.decide = decide
    mid = svc.start(**TEAM)["id"]
    final = svc.wait(mid, **OWNER, timeout=15)
    assert final["status"] == "completed", final["tasks"]
    assert final["collaboration"]["exchanges"] == 2
    assert final["collaboration"]["calls"] == len(routed.calls) == 11
    assert final["collaboration"]["cost_usd"] == pytest.approx(0.11)
    assert final["collaboration"]["diverse"]
    assert len(final["artifacts"][0]["items"]) == 2
    public = json.dumps(final, ensure_ascii=False)
    assert question not in public and answer not in public
    rows = [t for t in final["tasks"] if t.get("respondent_id")]
    assert len(rows) == 2
    assert {t["parent_id"] for t in rows} == {t["respondent_id"] for t in rows}
    assert all(t["parent_id"] != t["respondent_id"] for t in rows)
    assert all(t["depends_on"] == t["assigned"] == t["evidence"] for t in rows)
    assert all(t["turns"] == 1 for t in rows)
    assert sum(not t.get("role") for t in final["tasks"]) == 2
    views = [ctx for role, ctx, _ in routed.calls if role == "specialist"]
    inboxes = [ctx for ctx in views if ctx.get("question")]
    assert len(inboxes) == 2
    for ctx in inboxes:
        assert set(ctx) == {
            "goal",
            "mode",
            "remaining_calls",
            "project",
            "objective",
            "question",
            "observations",
        }
        assert len(ctx["observations"]) == 1
        assert question in ctx["question"]
    after = [ctx for ctx in views if "peer_reply" in ctx]
    assert len(after) == 2
    for ctx in after:
        assert not ctx.get("askable")
        assert ctx["peer_reply"]["answer"] == answer
        assert set(ctx["observations"]).isdisjoint(ctx["peer_reply"]["evidence"])
        assert ctx["delegated_reports"] == {}
    for role, ctx, _ in routed.calls:
        if role in {"reviewer", "synthesizer"}:
            assert len(ctx["peer_exchanges"]) == 2
            assert len(ctx["reports"]) == 2
    chat = "\n".join(_team_lines(final, details=True))
    assert "Besvarade frågor mellan specialister · 2" in chat
    assert "Fråga från agent-1-1 till agent-1-2" in chat
    assert answer not in chat and question not in chat


def test_paused_question_survives_restart_without_calling_the_recipient_twice(svc):
    mid = svc.start(**TEAM)["id"]
    for _ in range(12):
        claim = svc.store.claim("mock", mid)
        assert claim
        worker._run(svc.store, *claim)
        if any(t.get("respondent_id") for t in svc.get(mid, **OWNER)["tasks"]):
            break
    else:
        pytest.fail("No question was queued")
    svc.control(mid, "pause", **OWNER)
    other = MissionService(svc.base, background=False)
    assert other.store.claim("mock", mid) is None
    other.control(mid, "resume", **OWNER)
    final = other.wait(mid, timeout=10, **OWNER)
    assert final["status"] == "completed"
    assert final["collaboration"]["exchanges"] == 2
    assert final["collaboration"]["calls"] == 11
    assert sum(t["calls"] for t in final["tasks"] if t.get("respondent_id")) == 2
    assert all("beroendet" in item["proposal"] for item in final["artifacts"][0]["items"])


@pytest.mark.parametrize(
    "invalid",
    [
        {"target": "agent-1-1"},
        {"area": "support"},
        {"area": "models"},
        {"target": "agent-2-2"},
        {"question": "Kontakta test@example.org"},
        {"question": "Q" * 161},
        {"route": "chatgpt_oauth"},
        {"target": []},
    ],
)
def test_invalid_recipient_wrong_epoch_or_untrusted_question_is_rejected(invalid):
    view = {"observations": {"support": {}}, "askable": {"agent-1-2": ["marketing"]}}
    request = dict(
        action="ask", target="agent-1-2", area="marketing", question="Vilket beroende finns?"
    )
    assert protocol.validate("specialist", view, json.dumps(request)) == request
    with pytest.raises(ValueError):
        protocol.validate("specialist", view, json.dumps(request | invalid))
    with pytest.raises(ValueError):
        protocol.validate("specialist", {"observations": {}}, json.dumps(request))


@pytest.mark.parametrize(
    "invalid",
    [
        {"action": "report"},
        {"action": "ask"},
        {"evidence": ["support"]},
        {"summary": "Kontakta test@example.org"},
        {"summary": "Q" * 241},
        {"item": {}},
    ],
)
def test_a_reply_cannot_publish_or_reassign_work_or_expand_scope(invalid):
    view = {"observations": {"marketing": {}}, "question": "Vilket beroende finns?"}
    reply = dict(action="reply", summary="Kontrollera utfallet.", evidence=["marketing"])
    assert protocol.validate("specialist", view, json.dumps(reply)) == reply
    with pytest.raises(ValueError):
        protocol.validate("specialist", view, json.dumps(reply | invalid))


def test_invalid_received_answer_blocks_dependent_report_before_review(svc, routed):
    def decide(role, view):
        result = turns.simulate(role, view)
        if view.get("question"):
            result["summary"] = "Dold uppgift private@example.org"
        return result

    routed.decide = decide
    mid = svc.start(**TEAM)["id"]
    result = svc.wait(mid, **OWNER, timeout=15)
    assert result["status"] == "partial"
    assert not result["artifacts"] and not result["analysis"]
    assert any(t.get("respondent_id") and t["code"] == "invalid_schema" for t in result["tasks"])
    assert not any(role in ("reviewer", "synthesizer") for role, _, _ in routed.calls)
    with svc.store.connect() as db:
        assert "private@example.org" not in json.dumps(svc.store.load(db, mid))


@pytest.mark.parametrize(
    ("goal", "wanted"),
    [
        (TEAM["goal"], {"support", "marketing"}),
        ("Granska modulberoenden och testsvit.", {"codebase", "verification"}),
        ("Samordna hela projektet.", {"support", "marketing", "codebase", "verification"}),
        ("Ordna en resa.", set()),
    ],
)
def test_automatic_selection_requires_a_matching_domain_or_whole_project_goal(goal, wanted):
    catalog = dict.fromkeys(["support", "marketing", "codebase", "verification"], "Kontroll")
    view = dict(project=True, goal=goal, required=[], catalog=catalog, max_specialists=4)
    result = turns.simulate("planner", view)
    protocol.validate("planner", view, json.dumps(result))
    if wanted:
        assert {k for a in result["assign"] for k in a["checks"]} == wanted
    else:
        assert result == {"blocked": True}


def test_required_groups_cannot_be_blocked_and_fenced_json_is_accepted():
    catalog = dict.fromkeys(["support", "marketing"], "Kontroll")
    required = dict(
        project=True,
        goal="Planera kundservice",
        required=["support"],
        catalog=catalog,
        max_specialists=4,
    )
    with pytest.raises(ValueError, match="incomplete_scope"):
        protocol.validate("planner", required, json.dumps({"blocked": True}))
    assigned = protocol.validate(
        "planner",
        required,
        '```json\n{"assign":[{"objective":"Granska kundservice","checks":["support"]}]}\n```',
    )
    assert assigned["assign"][0]["checks"] == ["support"]
    with pytest.raises(ValueError, match="invalid_response"):
        protocol.validate(
            "planner",
            required,
            'Här är planen:\n{"assign":[{"objective":"Granska kundservice","checks":["support"]}]}',
        )
    open_scope = dict(
        project=True, goal="Ordna en resa.", required=[], catalog=catalog, max_specialists=4
    )
    assert protocol.validate("planner", open_scope, json.dumps({"blocked": True})) == {
        "blocked": True
    }


def test_specialist_instructions_require_check_ids_in_evidence():
    view = dict(
        project=True,
        prepare_item=True,
        goal="Planera kundservice",
        objective="Granska kundservice",
        missing=[],
        observations={"support": {"level": "unknown", "summary": "Sparat underlag saknas."}},
        catalog={"support": "Kundservice"},
    )
    system = protocol.messages("specialist", view)[0]["content"]
    assert "evidence array must contain only those check ID strings" in system
    assert 'evidence may contain only observation keys such as ["support"]' in system
