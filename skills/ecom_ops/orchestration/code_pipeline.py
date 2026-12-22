"""Queue phases for an isolated, reviewed coding job.

Only the integration task can publish. Concurrent authors read one immutable
input and save disjoint replacement ranges outside the mission transcript.
"""

from __future__ import annotations

import hashlib
import json
import time

from . import code_decisions, code_files, code_review, code_team, driver
from .state import MissionError, event, settle
from .team import coding_task

_STALE = "Kodteamets underlag har ändrats eller saknas. Starta ett nytt jobb."
_NO_CHANGE = "Kodteamet föreslog ingen ny ändring."
_DISAGREEMENT = "Kodteamet kunde inte uppfylla alla kontroller och få ett oberoende godkännande."


def _finish(job, summary, *, additions=(), changes=None, next_plan=None):
    """Attach the draft and schedule successors in one ownership-checked transaction."""
    with job.store.connect(write=True) as db:
        row, task = job._current(db)
        if next_plan is not None:
            if task["role"] != "code_scout" or "selection" not in row["_coding"]:
                raise MissionError(_STALE)
            row["_coding"] = next_plan
        if changes is not None:
            data = json.dumps(changes, ensure_ascii=False, separators=(",", ":"))
            task["draft_sha256"] = hashlib.sha256(data.encode()).hexdigest()
            db.execute("INSERT INTO code_drafts VALUES (?,?,?)", (row["id"], task["id"], data))
        task.pop("lease")
        task.update(
            status="succeeded",
            code="passed",
            level="ok",
            summary=summary,
            elapsed_ms=round((time.monotonic() - job.started) * 1000),
        )
        row["tasks"].extend(additions)
        if task["role"] == "code_review":
            row["collaboration"]["revisions"] += 1
        event(row, summary, task["id"])
        settle(row, time.time())
        job.store.save(db, row)


def _wave(job, assignments, number, feedback):
    parent = job.task["id"]
    authors = [
        coding_task(
            "code_author",
            f"author-{number}-{i}",
            f"Kodagent {i}" if number == 1 else f"Rättning {number - 1}",
            item["objective"],
            parent=parent,
            depends=[parent],
            paths=item["files"],
            wave=number,
            _feedback=feedback,
        )
        for i, item in enumerate(assignments, 1)
    ]
    review = coding_task(
        "code_review",
        f"review-{number}",
        f"Integration och granskning {number}",
        job.row["goal"],
        parent=parent,
        depends=[a["id"] for a in authors],
        wave=number,
    )
    return [*authors, review]


def _plan(job):
    feedback = job._verify(job.before)
    job.ensure_environment(feedback)
    decision = job._call(lambda: code_team.plan(job, job._text_files(job.initial), feedback))
    if decision["action"] != "delegate":
        raise MissionError("Samordnaren kunde inte fördela uppdraget.")
    assignments = decision["assignments"]
    _finish(
        job,
        f"Samordnaren fördelade filerna på {len(assignments)} kodagenter.",
        additions=_wave(job, assignments, 1, feedback),
    )


def _compose(job, through):
    """Read only earlier, completed waves. Never depend on sibling completion order."""
    files = job.initial
    authors = set(job.plan.get("prior_authors", []))
    first_models = set()
    first_count = 0
    with job.store.connect() as db:
        for task in job.row["tasks"]:
            if task["role"] != "code_author" or task["wave"] > through:
                continue
            if task["status"] != "succeeded" or not set(task["paths"]) <= set(job.plan["write"]):
                raise MissionError(_STALE)
            if job.plan.get("distinct_authors") and task["wave"] == 1:
                used = {driver.canonical_model(name) for name in task.get("_models", [])}
                if (
                    not used
                    or "" in used
                    or first_models.intersection(used)
                    or not used.issubset(task.get("_claimed_models", []))
                ):
                    raise driver.DriverError("model_not_distinct")
                first_models.update(used)
                first_count += 1
                authors.update(used)
            record = db.execute(
                "SELECT changes FROM code_drafts WHERE mission_id=? AND task_id=?",
                (job.row["id"], task["id"]),
            ).fetchone()
            if not record or hashlib.sha256(record[0].encode()).hexdigest() != task["draft_sha256"]:
                raise MissionError(_STALE)
            files, patches = code_review.restore(files, task["paths"], json.loads(record[0]))
            if patches:
                authors.update(task["_models"])
    if through and job.plan.get("distinct_authors") and first_count != job.plan["authors"]:
        raise driver.DriverError("model_not_distinct")
    code_files.digest(files)  # Revalidate aggregate size and sensitive content after integration.
    return files, authors


def _author(job):
    task = job.task
    files, _ = _compose(job, task["wave"] - 1)
    paths = task["paths"]
    plan = job.plan | dict(
        write=paths,
        read=[p for p in job.paths if p not in paths],
        assignment=task["objective"],
        step_limit=code_team.AUTHOR_STEPS,
    )
    feedback = dict(task["_feedback"])
    focus = None
    while job.steps < code_team.AUTHOR_STEPS:
        decision = job._decision(files, feedback, focus, context=job.row | {"_coding": plan})
        action = decision["action"]
        if action == "read":
            focus = decision
        elif action == "search":
            feedback["search"] = code_decisions.search(job._text_files(files), decision["query"])
        elif action == "run":
            result, output = job._command(files, decision["argv"])
            feedback["diagnostic"] = result | dict(output=output)
            job.diagnostics.append(result)
            job._checkpoint("Kodagentens extra kontroll är klar.")
        elif action in ("edit", "unchanged"):
            candidate = files | decision.get("candidate", {})
            if any(k not in paths and v != files.get(k) for k, v in candidate.items()):
                raise MissionError(_STALE)
            changes = code_review.replacements(paths, files, candidate)
            if task["wave"] > 1 and not changes:
                raise MissionError(_NO_CHANGE)
            _finish(job, f"Kodagenten föreslog ändringar i {len(changes)} filer.", changes=changes)
            return
        else:
            raise MissionError("En kodagent kunde inte slutföra sin del.")
    raise MissionError("Kodagenten nådde sin turgräns.")


def _baseline(job):
    if not job.plan["page"]:
        return
    with job.store.connect() as db:
        for view in job.result["rounds"][0]["views"]:
            item = db.execute(
                "SELECT png FROM mission_images WHERE mission_id=? AND slot=?",
                (job.row["id"], view["slot"]),
            ).fetchone()
            if item and hashlib.sha256(item[0]).hexdigest() == view["sha256"]:
                job.baseline[view["slot"]] = item[0]
    if job.plan.get("max_change_percent") is not None and len(job.baseline) != 2:
        raise MissionError(_STALE)


def _review(job):
    number = job.task["wave"]
    files, authors = _compose(job, number)
    if files == job.before or files == job.initial:
        raise MissionError(_NO_CHANGE)
    _baseline(job)
    feedback = job._verify(files)
    job.ensure_environment(feedback)
    if feedback["ok"]:
        decision = job._call(
            lambda: code_team.review(job, job._text_files(files), feedback, sorted(authors))
        )
        reviewer = driver.canonical_model(job.model)
        if not reviewer or reviewer in {driver.canonical_model(m) for m in authors}:
            raise driver.DriverError("model_not_distinct")
        if decision["action"] == "accept":
            job.result["reviewed_sha256"] = feedback["sha256"]
            job.result["reviewer"] = reviewer
            return job._complete(files)
        if decision["action"] != "revise":
            raise MissionError(_DISAGREEMENT)
        # One owner revises just the requested path, with the integrated code
        # and a bounded comment. All earlier authors stay excluded from review.
        paths = [decision["path"]]
        objective = decision["reason"]
        feedback["review"] = decision
        summary = f"Granskaren begärde en rättning på rad {decision['line']} i {decision['path']}."
    else:
        # A failing integration check may span more than one assignment.
        paths = job.author_plan()["write"]
        objective = "Åtgärda den misslyckade gemensamma kontrollen"
        summary = "Teamets ändringar klarade inte den gemensamma kontrollen."
    if number >= code_decisions.MAX_EDITS:
        raise MissionError(_DISAGREEMENT)
    additions = _wave(job, [dict(objective=objective, files=paths)], number + 1, feedback)
    _finish(job, summary, additions=additions)


def run(job):
    return {"code_plan": _plan, "code_author": _author, "code_review": _review}[job.task["role"]](
        job
    )
