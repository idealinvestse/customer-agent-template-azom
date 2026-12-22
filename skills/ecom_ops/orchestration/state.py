"""State transitions and reporting for read-only store missions."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

ACTIVE = ("queued", "running")
TERMINAL = ("completed", "partial", "failed", "cancelled")
MAX_ATTEMPTS = 3
MAX_AGE = 30 * 60


class MissionError(ValueError):
    """Only operator-safe messages may cross a surface boundary."""


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


def event(row, message: str, task_id: str = "") -> None:
    row["events"].append({"at": iso(time.time()), "task_id": task_id, "message": message})
    row["events"] = row["events"][-100:]


def reset(task: dict) -> None:
    task.update(status="pending", summary="", code="", level="unknown", elapsed_ms=0)
    task.pop("lease", None)


def reconcile_plan(plan: list[dict], existing: list[dict], *, max_tasks=16) -> list[dict]:
    """Maintain checkpoints only when the server's task contracts still match."""
    by_id = {t["id"]: t for t in existing}
    merged = []
    seen = set()
    for definition in plan:
        tid = definition["id"]
        if tid in seen or not set(definition["depends_on"]).issubset(seen):
            raise MissionError("Planen innehåller ogiltiga beroenden.")
        seen.add(tid)
        prev = by_id.get(tid)
        if prev is None:
            task = dict(definition, attempts=0)
            reset(task)
        else:
            if any(prev[key] != definition[key] for key in ("tool", "depends_on")):
                raise MissionError("Kontrollerna har ändrats. Starta ett nytt uppdrag.")
            task = prev
        merged.append(task)
    if not merged or not by_id.keys() <= seen or len(merged) > max_tasks:
        raise MissionError("Ogiltig plan. Starta ett nytt uppdrag.")
    return merged


def fail(task, code: str, reason: str) -> None:
    task.pop("lease", None)
    task.update(status="failed", code=code, level="unknown", summary=reason)


def needs_answer(row):
    return any(t["status"] == "pending" and t.get("waiting_for") for t in row["tasks"])


def runnable(task, done):
    return (
        task["status"] == "pending"
        and not task.get("waiting_for")
        and done.issuperset(task["depends_on"])
    )


def settle(row: dict, now: float) -> bool:
    """Resolve expired claims and transitive blockers before choosing work."""
    if row["status"] in TERMINAL:
        return False
    tasks = row["tasks"]
    before = row["status"]
    changed = False
    expired = now >= row["created"] + MAX_AGE
    by_id = {t["id"]: t for t in tasks}
    for task in tasks:
        if expired and task["status"] in ("running", "pending"):
            fail(task, "expired", "Underlaget är för gammalt. Starta om granskningen.")
            changed = True
        if task["status"] == "running" and task["lease"]["until"] <= now:
            if row.get("_coding"):
                fail(
                    task, "interrupted", "Kodjobbet avbröts. Kontrollera arbetsytan före nästa tur."
                )
            elif task["lease"].get("dispatched"):
                fail(
                    task,
                    "interrupted",
                    "Modellanropet avbröts. Kontrollera kostnaden före ett nytt försök.",
                )
            elif task["attempts"] >= MAX_ATTEMPTS:
                fail(task, "interrupted", "Kontrollen avbröts för många gånger.")
            else:
                reset(task)
            event(row, "Arbetarens lås gick ut. Tidigare delresultat finns kvar.", task["id"])
            changed = True
        if task["status"] == "pending" and any(
            by_id[dep]["status"] in ("blocked", "failed") for dep in task["depends_on"]
        ):
            task.update(
                status="blocked",
                code="dependency_failed",
                summary="En tidigare kontroll misslyckades.",
            )
            event(row, task["summary"], task["id"])
            changed = True
    if row.get("_coding") and any(t["status"] == "failed" for t in tasks):
        # A partial code change can never pass the integration gate. Revoke
        # sibling leases before they can reserve another call or save a draft.
        for task in tasks:
            if task["status"] in ("pending", "running"):
                task.pop("lease", None)
                task.update(
                    status="blocked", code="dependency_failed", summary="Kodjobbet stoppades."
                )
                changed = True
    states = {t["status"] for t in tasks}
    if not states.intersection({"pending", "running"}):
        if states == {"succeeded"}:
            row["status"] = "completed"
            event(
                row,
                "Kodjobbet är klart."
                if row.get("_coding")
                else "Sessionsagenten har svarat utan oberoende granskning."
                if row.get("response")
                else "Teamet har sammanställt sitt svar."
                if row.get("team")
                else "Samtliga kontroller har svarat.",
            )
        else:
            row["status"] = (
                "partial" if "succeeded" in states and not row.get("_coding") else "failed"
            )
            event(
                row, "Tidsgränsen för uppdraget gick ut." if expired else "Granskningen har luckor."
            )
    elif before in ACTIVE and "running" not in states and needs_answer(row):
        done = {t["id"] for t in tasks if t["status"] == "succeeded"}
        if not any(runnable(t, done) for t in tasks):
            row.update(status="paused", _paused_for_input=True)
            event(row, "Väntar på ditt svar i agentsessionen.")
    elif before != "paused" and row["status"] == "queued" and "running" in states:
        row["status"] = "running"
    return changed or before != row["status"]


def _retryable(row, task):
    if task["status"] != "failed" or task["attempts"] >= MAX_ATTEMPTS:
        return False
    if row.get("team"):
        from .protocol import MAX_CALLS, MAX_TURNS

        if task.get("turns", 0) >= MAX_TURNS or task.get("code") in (
            "disagreement",
            "turn_limit",
            "out_of_scope",
        ):
            return False
        return row["collaboration"]["calls"] < MAX_CALLS
    return True


def apply_control(row: dict, action: str, plan: list[dict] | None = None) -> None:
    state = row["status"]
    tasks = row["tasks"]
    if action == "cancel" and state in (*ACTIVE, "paused"):
        for t in tasks:
            if t["status"] in ("pending", "running"):
                t.pop("lease", None)
                t.update(status="cancelled", summary="Avbruten.")
        row["status"] = "cancelled"
        event(row, "Avbrutet. Redan färdiga resultat finns kvar.")
    elif action == "pause" and state in ACTIVE:
        row["status"] = "paused"
        event(row, "Pausat. Pågående läsningar får avslutas.")
    elif action == "resume" and state == "paused":
        row["status"] = "queued"
        event(row, "Återupptaget från senaste sparade delresultat.")
    elif action == "retry" and state in ("partial", "failed"):
        retry = [t for t in tasks if _retryable(row, t)]
        if not retry:
            raise MissionError("Inga fler försök återstår. Starta ett nytt uppdrag.")
        for t in retry:
            reset(t)
        for t in tasks:
            if t["status"] == "blocked":
                reset(t)
        row["status"] = "queued"
        event(row, "Försöker igen med misslyckade kontroller och deras beroenden.")
    elif action == "add" and plan and state != "cancelled":
        row["tasks"] = reconcile_plan(plan, tasks)
        if len(row["tasks"]) == len(tasks):
            raise MissionError("Alla valda kontroller ingår redan.")
        if state != "paused":
            row["status"] = "queued"
        event(row, "Planen har utökats. Tidigare kontroller behålls.")
    else:
        raise MissionError("Åtgärden är inte tillgänglig för det här uppdraget.")


def available_actions(row: dict) -> list[str]:
    from .specialists import GROUPS

    state = row["status"]
    if row.get("_coding"):
        return ["cancel"] if state in ACTIVE else []
    if needs_answer(row):
        return ["pause", "cancel"] if state in ACTIVE else ["cancel"]
    actions = []
    if state in ACTIVE:
        actions.append("pause")
    if state in (*ACTIVE, "paused"):
        actions.append("cancel")
    if (
        row.get("project")
        and state == "completed"
        and row.get("artifacts")
        and row["artifacts"][-1]["current"]
    ):
        if not row.get("_workspace"):
            actions.append("fork")
    if state == "cancelled" or row["created"] + MAX_AGE <= time.time():
        return actions
    if state == "paused":
        actions.append("resume")
    if state in ("partial", "failed") and any(_retryable(row, t) for t in row["tasks"]):
        actions.append("retry")
    if row.get("team"):
        from .team import can_steer, revision_targets

        if revision_targets(row):
            actions.append("revise")

        if can_steer(row):
            actions.append("steer")
    elif not row.get("project") and set(GROUPS).difference(row["groups"]):
        actions.append("add")
    return actions


def coding_outcome(row):
    if row["status"] == "cancelled":
        return "Kodjobbet avbröts."
    if row["status"] == "failed":
        return next(
            (t["summary"] for t in row["tasks"] if t["status"] == "failed"), "Kodjobbet stoppades."
        )
    return row["tasks"][-1]["summary"] or "Kodagenten verifierar arbetsytan."


def report(row: dict) -> dict[str, Any]:
    """Expose only allowlisted operator fields, never chat IDs, lease tokens or raw results."""
    # GET and list work without a daemon. Reflect expiration in this decoded
    # snapshot without taking a write lock or manufacturing newer timestamps.
    expiry = row["created"] + MAX_AGE
    if row["status"] not in TERMINAL and time.time() >= expiry:
        settle(row, expiry)
        row["updated"] = expiry
        row["events"][-1]["at"] = iso(expiry)
    tasks = [
        {k: v for k, v in t.items() if k not in ("lease", "item") and not k.startswith("_")}
        for t in row["tasks"]
    ]
    for task, source in zip(tasks, row["tasks"], strict=True):
        if source.get("role") == "specialist":
            task["assigned"] = list(source["_assigned"])
    reads = [t for t in tasks if not t.get("role")]
    state = row["status"]
    done = [t for t in reads if t["status"] == "succeeded"]
    alerts = [t for t in done if t["level"] in ("critical", "warning")]
    unknown = [t for t in done if t["level"] == "unknown"]
    text = (
        f"{len(done)} av {len(reads)} kontroller besvarade."
        if reads
        else "Inga kontroller har svarat ännu."
    )
    if len(reads) == 1:
        text = "Kontrollen är besvarad." if done else "Väntar på underlag från en kontroll."
        if state in TERMINAL and not done:
            text = "Kontrollen gav inget svar."
    if alerts:
        text += (
            " En kontroll har varningar."
            if len(alerts) == 1
            else f" Varningar i {len(alerts)} kontroller."
        )
    if unknown:
        text += f" Underlag saknas för {len(unknown)}."
    if state == "paused":
        next_step = "Återuppta uppdraget när du vill fortsätta."
    elif state == "cancelled":
        next_step = "Starta ett nytt uppdrag om du vill fortsätta."
    elif state in ACTIVE:
        next_step = "Följ uppdraget medan kontrollerna körs."
    elif time.time() >= row["created"] + MAX_AGE:
        next_step = "Starta ett nytt uppdrag för en aktuell bild."
    elif alerts:
        first = min(alerts, key=lambda x: x["level"] != "critical")
        next_step = f"Granska {first['label'].lower()} först. {first['summary']}"
    elif state in ("failed", "partial"):
        more = any(_retryable(row, t) for t in tasks)
        next_step = (
            "Kontrollera felet och försök igen med saknade delar."
            if more
            else "Försöken är slut. Kontrollera orsaken innan du startar på nytt."
        )
    elif unknown:
        next_step = f"Komplettera underlaget för {unknown[0]['label'].lower()} före beslut."
    else:
        next_step = "Granska resultaten före eventuella ändringar."
    extras = {}
    if row.get("team"):
        from .team import fields

        extras, prefix = fields(row)
        text = f"{prefix} {text}"
        if any(t["code"] == "out_of_scope" for t in tasks) and time.time() < expiry:
            next_step = "Ändra målet eller välj andra områden i ett nytt uppdrag."
        elif any(t["code"] == "disagreement" for t in tasks) and time.time() < expiry:
            next_step = "Jämför granskarens invändning med kontrollerna innan du går vidare."
        elif row.get("advice") and time.time() < expiry and not alerts and not unknown:
            next_step = row["advice"]
    if needs_answer(row):
        next_step = "Besvara agentens fråga i sessionen."
        extras["needs_answer"] = True
    if "coding" in row:
        extras["coding"] = row["coding"]
        text = coding_outcome(row)
        if state in TERMINAL and state != "cancelled":
            next_step = (
                "Granska ändringarna i Git-arbetsytan."
                if row["coding"]["applied"]
                else "Granska kontrollresultaten innan du fortsätter."
            )
    return {
        k: row[k] for k in ("id", "status", "site_id", "channel", "mode", "groups", "events")
    } | {
        **extras,
        **({"project": True} if row.get("project") else {}),
        **({"origin": dict(row["origin"])} if row.get("origin") else {}),
        **({"has_workspace": True} if row.get("_workspace") else {}),
        **({"local_models": True} if row.get("_local_pool") else {}),
        **({"session_id": row["session_id"], "turn": row["turn"]} if row.get("session_id") else {}),
        **({"queue_id": row["queue_id"]} if row.get("queue_id") else {}),
        "tasks": tasks,
        "summary": text,
        "next_step": next_step,
        "available_actions": available_actions(row),
        "created_at": iso(row["created"]),
        "updated_at": iso(row["updated"]),
    }
