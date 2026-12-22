"""Operator clarifications within one active session run. They never convey permissions."""

from __future__ import annotations

import re
import secrets
import time

from ecom_ops.read_scheduler import check_read_owner
from ecom_ops.security import collect_env_secret_values

from . import protocol
from .state import ACTIVE, MissionError, event, settle

_STALE = "Frågan är inte längre öppen i den här sessionsturen."
_INPUT = "Svara med 3–240 tecken på en rad utan kunduppgifter, länkar eller hemligheter."
_SENSITIVE = re.compile(
    r"(?i)\b(?:lösenord\w*|password\w*|passwd|passcode|secret\w*|token\w*|"
    r"api[ _-]?(?:key|nyckel)\w*|engångskod\w*|bearer|oauth|pin[ -]?kod\w*)\b"
)


def _text(value, length):
    cleaned = protocol._text(value, length)
    if _SENSITIVE.search(cleaned) or any(v in cleaned for v in collect_env_secret_values()):
        raise ValueError("invalid_clarification")
    return cleaned


def validate(role, context, result):
    if not context.get("can_clarify") or role not in ("planner", "specialist"):
        raise ValueError("clarification_disabled")
    protocol._fields(result, "action", "question", "choices")
    question = _text(result["question"], 200)
    choices = result["choices"]
    if not isinstance(choices, list) or len(choices) not in (0, 2, 3):
        raise ValueError("invalid_choices")
    choices = [_text(label, 72) for label in choices]
    if len(set(label.casefold() for label in choices)) != len(choices):
        raise ValueError("duplicate_choice")
    return dict(action="clarify", question=question, choices=choices)


def context(row, task, remaining):
    if not row.get("interactive") or not row.get("session_id") or row.get("_coding"):
        return {}
    if task.get("respondent_id"):
        return {}
    values = {}
    role = task["role"]
    current = [q for q in row.get("_questions", ()) if q["epoch"] == row["_epoch"]]
    if (
        (role == "planner" or (role == "specialist" and task["parent_id"].startswith("planner-")))
        and remaining >= (4 if role == "planner" else 2)
        and task["turns"] + 1 < protocol.MAX_TURNS
        and not any(q["agent_id"] == task["id"] for q in current)
    ):
        values["can_clarify"] = True
    # The planner's answer is shared by the team. A specialist's preference
    # goes only to that specialist and the final review and synthesis.
    answers = [
        dict(question=q["question"], answer=q["answer"])
        for q in current
        if q["answer"] is not None
        and (
            q["agent_id"] == task["id"]
            or q["agent_id"].startswith("planner-")
            or role in ("reviewer", "synthesizer")
        )
    ]
    if answers:
        values["clarifications"] = answers
    return values


def ask(row, task, decision):
    qid = "ask-" + secrets.token_hex(6)
    row.setdefault("_questions", []).append(
        dict(
            id=qid,
            epoch=row["_epoch"],
            agent_id=task["id"],
            label=task["label"],
            question=decision["question"],
            choices=decision["choices"],
            answer=None,
        )
    )
    task.update(waiting_for=qid, summary="Agenten behöver ett förtydligande i sessionen.")


def transcript(row):
    """Expose questions only through the session owner's view."""
    waiting = {
        t["waiting_for"] for t in row["tasks"] if t.get("waiting_for") and t["status"] == "pending"
    }
    return [
        {k: v for k, v in q.items() if k != "epoch"} | {"open": q["id"] in waiting}
        for q in row.get("_questions", ())
    ]


def clean_answer(text):
    try:
        return _text(text, 240)
    except ValueError:
        raise MissionError(_INPUT) from None


def answer(
    service,
    sid,
    *,
    actor,
    expected_revision,
    question_id,
    text,
    channel="cli",
    peer_id=None,
    idempotency_key=None,
):
    """Commit a single reply together with lease eligibility for exactly its task."""
    from . import sessions
    from .service import _check_execution, _digest, _key, _scope, source_authorized

    scope = _scope(actor, channel, peer_id)
    revision = sessions._revision(expected_revision)
    if not isinstance(question_id, str) or not re.fullmatch("ask-[a-f0-9]{12}", question_id):
        raise MissionError(_STALE)
    text = clean_answer(text)
    key = _key(scope, channel, idempotency_key)
    intent = _digest("answer", sid, revision, question_id, text)
    row = None
    with service.store.connect(write=True) as db:
        service.store.maintain(db, time.time())
        if not sessions._replay(db, key, intent):
            _check_execution(True)
            s = sessions._load(db, sid, scope, revision)
            row = sessions._last(db, s)
            if not row or not source_authorized(s) or not source_authorized(row):
                raise MissionError(_STALE)
            settle(row, time.time())
            if "answer" not in sessions._actions(s, row) or row.get("_coding"):
                raise MissionError(_STALE)
            item = next((q for q in row["_questions"] if q["id"] == question_id), None)
            task = next(
                (
                    t
                    for t in row["tasks"]
                    if t.get("waiting_for") == question_id and t["status"] == "pending"
                ),
                None,
            )
            if (
                not item
                or not task
                or item["answer"] is not None
                or task["id"] != item["agent_id"]
                or item["epoch"] != row["_epoch"]
            ):
                raise MissionError(_STALE)
            item["answer"] = text
            task.pop("waiting_for")
            task["summary"] = "Operatören har svarat."
            if row["status"] == "paused" and row.pop("_paused_for_input", False):
                row["status"] = "queued"
            event(row, "Operatören har besvarat agentens fråga.", task["id"])
            settle(row, time.time())
            check_read_owner()
            sessions.require_current(db, row)
            service.store.save(db, row)
            if key:
                db.execute("INSERT INTO session_requests VALUES (?,?,?)", (key, intent, sid))
    if row and row["status"] in ACTIVE:
        service._wake(row)
    return service.session(sid, actor=actor, channel=channel, peer_id=peer_id)
