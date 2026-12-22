"""Durable, bounded delegation. Each agent step is one isolated model turn.

The caller applies these transitions inside the same transaction that verifies
the task lease. A child never edits its parent or talks directly to a provider.
"""

from __future__ import annotations

import time

from .protocol import MAX_CALLS, MAX_REVISIONS, MAX_SPECIALISTS, MAX_STEERS, MAX_TURNS, clean_goal
from .state import MAX_AGE, MissionError, event, fail, iso, reset

_LABELS = {
    "planner": "Samordnare",
    "specialist": "Specialist",
    "reviewer": "Oberoende granskare",
    "synthesizer": "Sammanställning",
}


def _agent(role, tid, objective, *, parent="", depends=(), checks=(), label=None):
    task = dict(
        id=tid,
        role=role,
        label=label or _LABELS[role],
        parent_id=parent,
        objective=objective,
        depends_on=list(depends),
        tool="model_" + role,
        attempts=0,
        turns=0,
        calls=0,
        cost_usd=0.0,
        model="",
        route="",
        evidence=[],
        failed_routes=[],
        _assigned=list(checks),
        _models=[],
        _requested=[],
    )
    reset(task)
    return task


def coding_task(role, tid, label, objective, *, depends=(), parent="", **details):
    return _agent(role, tid, objective, parent=parent, depends=depends, label=label) | details


def planner(goal, epoch=1):
    return _agent("planner", f"planner-{epoch}", goal)


def initialize(row, preview):
    row.update(
        team=True,
        goal=preview["goal"],
        scope=preview["scope"],
        analysis="",
        advice="",
        _epoch=1,
        _required=preview["required"],
        _cache={},
        collaboration={
            "calls": 0,
            "limit": MAX_CALLS,
            "models": [],
            "cost_usd": 0.0,
            "diverse": False,
            "simulation": row["mode"] == "mock" and not row.get("_local_pool"),
            "revisions": 0,
            "steers": 0,
            "investigations": 0,
        },
    )


def can_steer(row):
    c = row["collaboration"]
    return (
        row["status"] != "cancelled"
        and c["steers"] < MAX_STEERS
        and time.time() < row["created"] + MAX_AGE
        and MAX_CALLS - c["calls"] >= 5
    )


def _archive(row):
    if row.get("artifacts"):
        row["artifacts"][-1]["current"] = False


def revision_targets(row):
    if not (
        row.get("project")
        and row.get("team")
        and row["status"] == "completed"
        and row["artifacts"]
        and row["artifacts"][-1]["current"]
        and time.time() < row["created"] + MAX_AGE
    ):
        return []
    stats = row["collaboration"]
    if MAX_CALLS - stats["calls"] < 3 or stats.get("corrections", 0) >= 2:
        return []
    if any(
        t["turns"] >= MAX_TURNS
        for t in row["tasks"]
        if t.get("role") in ("reviewer", "synthesizer")
    ):
        return []
    return [t["id"] for t in _root_agents(row) if t["turns"] < MAX_TURNS]


def revise(row, agent_id, feedback, expected_version):
    """Retain the accepted edition as history. Reopen only the affected decision chain."""
    if agent_id not in revision_targets(row):
        raise MissionError("Den specialisten kan inte omarbeta förslaget just nu.")
    if row["artifacts"][-1]["version"] != expected_version:
        raise MissionError("Förslaget har ändrats. Läs den senaste versionen först.")
    _archive(row)
    stats = row["collaboration"]
    stats["corrections"] = stats.get("corrections", 0) + 1
    stats["diverse"] = False
    for task in row["tasks"]:
        if task["id"] == agent_id:
            _prepare_revision(task, feedback)
        elif task.get("role") in ("reviewer", "synthesizer"):
            task["_feedback"] = feedback
        else:
            continue
        reset(task)
        task.update(attempts=0, evidence=[])
    row.update(status="queued", analysis="", advice="")
    event(row, "En specialist fick återkoppling. Förslaget behöver granskas på nytt.", agent_id)


def _prepare_revision(task, feedback):
    task["_prior"] = task["summary"]
    if "item" in task:
        task["_prior_item"] = task.pop("item")
    task.pop("_consult", None)
    task["_feedback"] = feedback


def _proposal_changes(before, after):
    """Compare reviewed proposals by unique area, ignoring agent IDs and timestamps."""

    def index(items):
        return {
            item["area"]: tuple(item[key] for key in ("title", "proposal", "verify"))
            for item in items
        }

    prior, current = index(before), index(after)
    common = prior.keys() & current.keys()
    return dict(
        added=sorted(current.keys() - prior.keys()),
        removed=sorted(prior.keys() - current.keys()),
        updated=sorted(k for k in common if current[k] != prior[k]),
        unchanged=sorted(k for k in common if current[k] == prior[k]),
    )


def _publish(row, decision):
    versions = row["artifacts"]
    previous = versions[-1]["items"] if versions else row.get("_reference")
    items = [
        dict(t["item"], agent_id=t["id"], evidence=list(t["evidence"])) for t in _root_agents(row)
    ]
    versions.append(
        dict(
            version=len(versions) + 1,
            reviewed_at=iso(time.time()),
            reviewers=[t["model"] for t in row["tasks"] if t.get("role") == "reviewer"],
            goal=row["goal"],
            current=True,
            analysis=decision["analysis"],
            advice=decision["advice"],
            items=items,
            changes=_proposal_changes(previous, items) if previous else None,
            evidence={
                t["id"]: {"level": t["level"], "summary": t["summary"], "read_at": t.get("read_at")}
                for t in row["tasks"]
                if not t.get("role") and t["status"] == "succeeded"
            },
        )
    )


def steer(row, goal):
    if not can_steer(row) or goal == row["goal"]:
        raise MissionError("Välj ett nytt mål eller starta ett nytt uppdrag.")
    # Replacing the graph also invalidates all old leases. Reuse verified
    # reads only on demand, never analysis from the old goal.
    _archive(row)
    row["_cache"].update(
        {t["id"]: t for t in row["tasks"] if not t.get("role") and t["status"] == "succeeded"}
    )
    if row.get("_workspace"):
        # A local user can change files or HEAD between two objectives.
        for key in ("codebase", "verification"):
            row["_cache"].pop(key, None)
    row["_epoch"] += 1
    row["collaboration"]["steers"] += 1
    row["collaboration"]["diverse"] = False
    row.update(
        goal=goal,
        tasks=[planner(goal, row["_epoch"])],
        analysis="",
        advice="",
        status="paused" if row["status"] == "paused" else "queued",
    )
    if row.get("solo"):
        row["tasks"][0]["label"] = "Sessionsagent"
        row.pop("response", None)
        row.pop("response_checks", None)
    event(row, "Målet ändrades. Teamet planerar om med återstående budget.")


def _specialists(row):
    return [t for t in row["tasks"] if t.get("role") == "specialist"]


def _root_agents(row):
    return [t for t in _specialists(row) if t["parent_id"].startswith(("planner-", "review-"))]


def _conclusion(task):
    return {k: task[k] for k in ("objective", "summary", "evidence", "item") if k in task}


def _append_unique(items, additions):
    for value in additions:
        if value not in items:
            items.append(value)


def exclusions(row, task):
    if task["role"] == "reviewer":
        return tuple(sorted({m for t in _specialists(row) for m in t["_models"]}))
    if task["role"] in ("synthesizer", "specialist"):
        return tuple(next(t["_models"] for t in row["tasks"] if t.get("role") == "reviewer"))
    return ()


def _review_context(row, task, remaining, observations, catalog):
    # A missing check can only come from the operator's original catalog.
    # A reviewer may open another branch or request a correction, never
    # skip a missing required check or revive a spent specialist.
    roots = _root_agents(row)
    revision_targets = [t["id"] for t in roots if t["turns"] < MAX_TURNS]
    can_revisit = task["turns"] + 2 <= MAX_TURNS
    new_checks = {}
    if can_revisit and len(roots) < MAX_SPECIALISTS and remaining >= 5:
        new_checks = {k: v for k, v in catalog.items() if k not in observations}
    return dict(
        revisions_left=min(
            MAX_REVISIONS - row["collaboration"]["revisions"], max(0, (remaining - 2) // 2)
        )
        if revision_targets and can_revisit
        else 0,
        revision_targets=revision_targets,
        additional_checks=new_checks,
        previous_request=task.get("_feedback", ""),
    )


def _exchanges(row, requester=None):
    """Only the sender, critic and editor see the validated question and answer."""
    return [
        dict(
            sender=t["parent_id"],
            respondent=t["respondent_id"],
            question=t["_question"],
            answer=t["_answer"],
            evidence=t["evidence"],
        )
        for t in _specialists(row)
        if "_answer" in t and (requester is None or t["parent_id"] == requester)
    ]


def context(row, task):
    """A session view with no route configuration, secrets or unrelated sibling transcripts."""
    role = task["role"]
    remaining = MAX_CALLS - row["collaboration"]["calls"]
    base = {"goal": clean_goal(row["goal"]), "mode": row["mode"], "remaining_calls": remaining}
    if row.get("project"):
        if row.get("interactive"):
            from . import clarifications

            base.update(clarifications.context(row, task, remaining))
        base["project"] = True
        if row.get("session_id"):
            base["session_objective"] = row["_objective"]
            if role in ("planner", "reviewer", "synthesizer"):
                base["history"] = [
                    turn
                    for turn in row["_history"]
                    if role == "planner" or "unreviewed_answer" not in turn
                ]
            if row.get("_workspace"):
                base["isolated_checkout"] = True
        if row.get("_proposals"):
            from .handoffs import context as proposal_context

            if proposals := proposal_context(row, task):
                base["peer_proposals"] = proposals
        if row.get("_reference") and not task.get("respondent_id"):
            # A fork gets the previous deliverable, never prior conclusions as fresh observations.
            base["reference_items"] = [
                item
                for item in row["_reference"]
                if role != "specialist" or item["area"] in task["_assigned"]
            ]
    catalog = {t["id"]: t["label"] for t in row["scope"]}
    if role == "planner":
        if row.get("solo"):
            base.update(
                session_agent=True,
                turns_left=MAX_TURNS - task["turns"],
                observations={
                    t["id"]: {"level": t["level"], "summary": t["summary"]}
                    for t in row["tasks"]
                    if not t.get("role") and t["status"] == "succeeded"
                },
            )
        # One plan, one read and report per specialist, review and synthesis.
        return dict(
            base,
            catalog=catalog,
            required=row["_required"],
            max_specialists=min(MAX_SPECIALISTS, max(0, (remaining - 3) // 2)),
        )
    evidence = {
        t["id"]: {"level": t["level"], "summary": t["summary"]}
        for t in row["tasks"]
        if not t.get("role") and t["status"] == "succeeded"
    }
    if role == "specialist":
        if task.get("respondent_id"):
            # A reply is a separate turn in the recipient's domain. It depends
            # on a read, never on a sibling report, even for mutual questions.
            (area,) = task["_assigned"]
            return dict(
                base,
                objective=task["objective"],
                question=task["_question"],
                observations={area: evidence[area]},
            )
        if task.get("_basis"):
            base["review_context"] = {k: evidence[k] for k in task["_basis"]}
        if row.get("project"):
            base.update(
                prepare_item=task in _root_agents(row),
                prior_item=task.get("_prior_item"),
                consultation=task.get("_consult"),
            )
        assigned = task["_assigned"]
        peers = {
            t["id"]: _conclusion(t)
            for t in _specialists(row)
            if t["parent_id"] == task["id"]
            and not t.get("respondent_id")
            and t["status"] == "succeeded"
        }
        requested = set(task["_requested"])
        for peer in peers.values():
            requested.update(peer["evidence"])
        observed = {k: evidence[k] for k in assigned if k in requested and k in evidence}
        # Leave room for unfinished agents and the two final decisions.
        # Concurrent calls are charged authoritatively by Store.reserve_call.
        needed = 2 + sum(
            1 + int(bool(set(t["_assigned"]) - set(t["_requested"])))
            for t in _specialists(row)
            if t["status"] in ("running", "pending")
        )
        missing = [k for k in assigned if k not in observed]
        if base.get("prepare_item"):
            replies = _exchanges(row, task["id"])
            if replies:
                base["peer_reply"] = replies[0]
            elif not missing and task["turns"] + 2 <= MAX_TURNS and remaining >= needed + 2:
                # The sender sees no other agent's private draft or transcript.
                base["askable"] = {
                    t["id"]: t["_assigned"]
                    for t in _root_agents(row)
                    if t["id"] != task["id"] and t["status"] not in ("failed", "blocked")
                }
        return dict(
            base,
            objective=task["objective"],
            assigned=assigned,
            catalog={k: catalog[k] for k in assigned},
            observations=observed,
            missing=missing,
            must_batch_reads=remaining <= needed or MAX_TURNS - task["turns"] <= 2,
            can_delegate=task["parent_id"].startswith(("planner-", "review-"))
            and not peers
            and len(missing) > 1
            and remaining >= needed + 3
            and task["turns"] + 3 <= MAX_TURNS,
            delegated_reports=peers,
            feedback=task.get("_feedback", ""),
            prior=task.get("_prior", ""),
            turns_left=MAX_TURNS - task["turns"],
        )
    if row.get("project") and (exchanges := _exchanges(row)):
        base["peer_exchanges"] = exchanges
    base.update(observations=evidence, reports={t["id"]: _conclusion(t) for t in _root_agents(row)})
    if role == "reviewer":
        base.update(_review_context(row, task, remaining, evidence, catalog))
    elif role == "synthesizer":
        base["review"] = _conclusion(next(t for t in row["tasks"] if t.get("role") == "reviewer"))
    return base


def _assign(row, task, decisions):
    epoch = row["_epoch"]
    root = task["id"]
    agents = [
        _agent(
            "specialist",
            f"agent-{epoch}-{index}",
            d["objective"],
            parent=root,
            depends=[root],
            checks=d["checks"],
            label=f"Specialist {index}",
        )
        for index, d in enumerate(decisions, 1)
    ]
    reviewer = _agent(
        "reviewer",
        f"review-{epoch}",
        "Pröva slutsatserna mot hämtade uppgifter.",
        parent=root,
        depends=[t["id"] for t in agents],
    )
    editor = _agent(
        "synthesizer",
        f"answer-{epoch}",
        "Väg samman de granskade resultaten.",
        parent=root,
        depends=[reviewer["id"]],
    )
    row["tasks"].extend([*agents, reviewer, editor])
    for agent in agents:
        event(row, f"Tilldelat {agent['label'].lower()}. {agent['objective']}", agent["id"])
    task["summary"] = (
        "Tilldelade uppdraget till en specialist."
        if len(agents) == 1
        else f"Fördelade uppdraget på {len(agents)} specialister."
    )


def _request_reads(row, task, ids):
    needed = set(ids)
    for check in reversed(row["scope"]):
        if check["id"] in needed:
            needed.update(check["depends_on"])
    existing = {t["id"]: t for t in row["tasks"] if not t.get("role")}
    for definition in row["scope"]:
        key = definition["id"]
        if key in needed and key not in existing:
            check = row["_cache"].get(key)
            if check is None:
                check = dict(definition, attempts=0, parent_id=task["id"])
                reset(check)
            else:
                check = dict(check, parent_id=task["id"])
                event(row, "Återanvänder sparad kontroll.", key)
            existing[key] = check
    row["tasks"] = [existing[d["id"]] for d in row["scope"] if d["id"] in existing] + [
        t for t in row["tasks"] if t.get("role")
    ]
    _append_unique(task["depends_on"], ids)
    _append_unique(task["_requested"], ids)
    names = ", ".join(existing[key]["label"] for key in ids)
    task["summary"] = f"Begärde underlag för {names}."


def _delegate(row, task, decision):
    sub = _agent(
        "specialist",
        task["id"] + "-peer",
        decision["objective"],
        parent=task["id"],
        depends=task.get("_basis", [task["parent_id"]]),
        checks=decision["checks"],
        label=task["label"] + " B",
    )
    row["tasks"].insert(row["tasks"].index(task), sub)
    task["depends_on"].append(sub["id"])
    task["summary"] = "Delegerade en delkontroll. " + sub["objective"]


def _ask(row, task, decision):
    """Queue one reply scoped to the recipient's assigned area and the current epoch."""
    peer = next(t for t in _root_agents(row) if t["id"] == decision["target"])
    area = decision["area"]
    reply = _agent(
        "specialist",
        task["id"] + "-question",
        peer["objective"],
        parent=task["id"],
        checks=[area],
        label="Svar från " + peer["label"].lower(),
    )
    reply.update(respondent_id=peer["id"], _question=decision["question"])
    row["tasks"].insert(row["tasks"].index(task), reply)
    _request_reads(row, reply, [area])
    reply["summary"] = ""
    task["depends_on"].append(reply["id"])
    task["summary"] = "Ställde en fråga till " + peer["label"].lower() + "."


def _investigate(row, reviewer, decision):
    number = len(_root_agents(row)) + 1
    # The reviewer commissioned this agent and now waits for it. Depend
    # only on its cited evidence, never on the waiting reviewer itself.
    agent = _agent(
        "specialist",
        f"agent-{row['_epoch']}-{number}",
        decision["objective"],
        parent=reviewer["id"],
        depends=decision["evidence"],
        checks=decision["checks"],
        label=f"Specialist {number}",
    )
    agent["_basis"] = decision["evidence"]
    row["tasks"].insert(row["tasks"].index(reviewer), agent)
    reviewer["depends_on"].append(agent["id"])
    reviewer["_feedback"] = decision["objective"]
    reviewer["summary"] = "Granskaren bad en ny specialist om underlag. " + decision["objective"]
    row["collaboration"]["investigations"] += 1
    event(row, "Tilldelat " + agent["label"].lower() + ". " + agent["objective"], agent["id"])
    _continue(reviewer)


def _continue(task):
    if task["turns"] >= MAX_TURNS:
        fail(task, "turn_limit", "Agentens turer är slut. Kontrollera delresultaten.")
    else:
        task.update(status="pending", attempts=0, level="unknown", evidence=[])


def commit(row, task, result):
    """Commit a validated decision atomically with new edges and next steps."""
    decision = result["decision"]
    collaboration = row["collaboration"]
    task.update(
        model=result["model"],
        route=result["route"],
        turns=task["turns"] + 1,
        level="info",
        status="succeeded",
        evidence=decision.get("evidence", []),
        summary=decision.get("summary", ""),
        code="",
    )
    _append_unique(task["_models"], [result["model"]])
    _append_unique(collaboration["models"], [result["model"]])
    _append_unique(task["failed_routes"], result["failed_routes"])
    if result["fallback"] or result["failed_routes"]:
        event(row, "En modellväg misslyckades. En reservväg svarade.", task["id"])
    role, action = task["role"], decision.get("action")
    if action == "clarify":
        from .clarifications import ask

        _continue(task)
        ask(row, task, decision)
    elif role == "planner" and action == "answer":
        row.update(response=decision["summary"], response_checks=decision["evidence"])
        task["summary"] = "Direktsvar från sessionsagenten. Ingen oberoende granskning."
    elif role == "planner" and action == "read":
        _request_reads(row, task, decision["checks"])
        _continue(task)
    elif role == "planner":
        if decision.get("blocked"):
            fail(
                task,
                "out_of_scope",
                "Målet ligger utanför valda eller tillåtna områden. Kontrollera urvalet och eventuell sajt.",
            )
        else:
            _assign(row, task, decision["assign"])
    elif action == "read":
        _request_reads(row, task, decision["checks"])
        _continue(task)
    elif action == "ask":
        _ask(row, task, decision)
        _continue(task)
    elif action == "reply":
        task["_answer"] = decision["summary"]
        task["summary"] = "Frågan besvarades med hänvisning till underlaget."
        collaboration["exchanges"] = collaboration.get("exchanges", 0) + 1
    elif action == "delegate":
        _delegate(row, task, decision)
        _continue(task)
    elif role == "specialist" and "item" in decision:
        task["item"] = decision["item"]
    elif role == "reviewer":
        if action == "investigate":
            _investigate(row, task, decision)
        elif action == "revise":
            target = next(t for t in _root_agents(row) if t["id"] == decision["target"])
            _prepare_revision(target, decision["summary"])
            task["_feedback"] = decision["summary"]
            if "consult" in decision:
                peer = next(t for t in _root_agents(row) if t["id"] == decision["consult"])
                target["_consult"] = _conclusion(peer)
                event(
                    row,
                    "Granskaren delade en bedömning från " + peer["label"].lower() + ".",
                    target["id"],
                )
            collaboration["revisions"] += 1
            _continue(target)
            _continue(task)
            event(row, "Omarbetning begärd av " + target["label"].lower() + ".", task["id"])
        elif action == "disagree":
            fail(task, "disagreement", "Granskaren avstyrker slutsatsen. " + task["summary"])
        else:
            collaboration["diverse"] = not collaboration["simulation"]
    elif role == "synthesizer":
        if row.get("project"):
            _publish(row, decision)
        row.update(analysis=decision["analysis"], advice=decision["advice"])
        task["summary"] = "Resultaten har sammanställts med källhänvisningar."
    event(row, task["summary"], task["id"])


def fields(row):
    c = row["collaboration"]
    text = "Simulerat modellteam." if c["simulation"] else "Modellteam."
    if row.get("response"):
        text = (
            "Simulerat direktsvar." if c["simulation"] else "Direktsvar utan oberoende granskning."
        )
    text += f" {c['calls']} av {c['limit']} modellanrop."
    if row["status"] in ("failed", "partial") and not row["analysis"]:
        failed = next((t for t in row["tasks"] if t.get("role") and t["status"] == "failed"), None)
        if failed:
            text += " " + failed["summary"]
        text += " Teamet har ingen gemensam slutsats."
    return {
        "team": True,
        **(
            {
                "solo": True,
                "response": row.get("response", ""),
                "response_checks": row.get("response_checks", []),
            }
            if row.get("solo")
            else {}
        ),
        "scope": row["scope"],
        "goal": row["goal"],
        "analysis": row["analysis"],
        "advice": row["advice"],
        "collaboration": dict(c),
        **({"handoffs": row["handoffs"]} if row.get("handoffs") else {}),
        **(
            {"artifacts": row["artifacts"], "revision_targets": revision_targets(row)}
            if row.get("project")
            else {}
        ),
    }, text
