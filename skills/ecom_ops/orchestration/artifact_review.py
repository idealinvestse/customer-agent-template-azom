"""Private, version-bound comments on reviewed proposals.

The public report never includes the discussion. Updating a thread and dispatching
a selected comment share the same transaction, version check and task budget.
"""

from __future__ import annotations

import secrets
import time

from ecom_ops.read_scheduler import check_read_owner

from . import team
from .protocol import clean_goal
from .service import _check_execution, _scope, source_authorized
from .state import MissionError, iso

FIELDS = {"title": "Rubrik", "proposal": "Förslag", "verify": "Kontroll"}
MAX_MESSAGES = 64
MAX_THREADS = 24
MAX_TEXT = 200
_INVALID = "Kontrollera valda fält och markeringen i förslaget."
_STALE = "Granskningen har ändrats. Läs den senaste versionen och försök igen."


def _load(service, db, mission_id, scope, version):
    row = service.store.load(db, mission_id, **scope)
    if not (row.get("project") and row.get("team") and source_authorized(row)):
        raise MissionError("Granskningen är inte tillgänglig.")
    for artifact in reversed(row["artifacts"]):
        if (version is None and artifact["current"]) or (
            type(version) is int and artifact["version"] == version
        ):
            if row.get("session_id"):
                from .sessions import current_session_run

                if not current_session_run(db, row):
                    # Superseded session turns are immutable even if this was
                    # their final edition. Do not mutate the artifact itself.
                    artifact = dict(artifact, current=False)
            notes = row.setdefault("_reviews", {}).setdefault(
                str(artifact["version"]), {"generation": 0, "threads": []}
            )
            return row, artifact, notes
    raise MissionError("Det saknas ett granskat förslag för versionen.")


def _view(artifact, notes):
    return dict(notes, version=artifact["version"], current=artifact["current"])


def review(service, mission_id, *, actor, channel="cli", peer_id=None, version=None):
    """Fetch one discussion, including historical threads on archived editions."""
    scope = _scope(actor, channel, peer_id)
    with service.store.connect() as db:
        db.execute("BEGIN")
        _, artifact, notes = _load(service, db, mission_id, scope, version)
    return _view(artifact, notes)


def _find(entries, key, value):
    for entry in entries:
        if entry[key] == value:
            return entry
    raise MissionError(_INVALID)


def _message(text):
    try:
        text = clean_goal(text)
        if len(text) > MAX_TEXT:
            raise MissionError
    except MissionError:
        raise MissionError(
            "Skriv 3–200 tecken på en rad utan kunduppgifter, länkar eller hemligheter."
        ) from None
    return dict(id=secrets.token_hex(8), text=text, at=iso(time.time()))


def _comment(artifact, agent_id, field, start, end, text):
    item = _find(artifact["items"], "agent_id", agent_id)
    if not isinstance(field, str) or field not in FIELDS:
        raise MissionError(_INVALID)
    source = item[field]
    if start is None and end is None:
        start, end = 0, len(source)
    if not (
        type(start) is int
        and type(end) is int
        and 0 <= start < end <= len(source)
        and source[start:end].strip()
    ):
        raise MissionError(_INVALID)
    # Never trust a client-supplied excerpt. Offsets count Unicode code points.
    return dict(
        id=secrets.token_hex(8),
        agent_id=agent_id,
        field=field,
        start=start,
        end=end,
        quote=source[start:end],
        resolved=False,
        messages=[_message(text)],
    )


def _dispatch(service, db, row, thread, message_id, version):
    message = _find(thread["messages"], "id", message_id)
    if row.get("session_id"):
        from .sessions import require_current

        require_current(db, row)
    _check_execution(True)
    service.store.check_capacity(db, row["actor"])
    # The specialist already receives the entire prior proposal. Only the
    # explicitly submitted message and its precise anchor become instructions.
    field = FIELDS[thread["field"]]
    feedback = clean_goal(
        f"{field} tecken {thread['start'] + 1}–{thread['end']}. {message['text']}"
    )
    team.revise(row, thread["agent_id"], feedback, version)
    thread["submitted_message_id"] = message_id
    thread["submitted_at"] = iso(time.time())


def update(
    service,
    mission_id,
    action,
    *,
    actor,
    version,
    generation,
    channel="cli",
    peer_id=None,
    agent_id=None,
    field=None,
    start=None,
    end=None,
    text=None,
    thread_id=None,
    message_id=None,
):
    """Optimistic write on a current edition. A submitted message starts a new review."""
    scope = _scope(actor, channel, peer_id)
    if (
        type(version) is not int
        or type(generation) is not int
        or action not in ("comment", "reply", "resolve", "reopen", "revise")
        or (action == "comment") != (thread_id is None)
        or (action == "revise") != (message_id is not None)
        or (action in ("reply", "comment")) != (text is not None)
        or (action != "comment" and any(v is not None for v in (agent_id, field, start, end)))
    ):
        raise MissionError(_INVALID)
    with service.store.connect(write=True) as db:
        row, artifact, notes = _load(service, db, mission_id, scope, version)
        if (
            not artifact["current"]
            or row["status"] != "completed"
            or notes["generation"] != generation
        ):
            raise MissionError(_STALE)
        threads = notes["threads"]
        if (
            action in ("comment", "reply")
            and sum(len(t["messages"]) for t in threads) >= MAX_MESSAGES
        ):
            raise MissionError("Den här versionen har redan 64 kommentarer.")
        if action == "comment":
            if len(threads) >= MAX_THREADS:
                raise MissionError("Den här versionen har redan 24 trådar.")
            threads.append(_comment(artifact, agent_id, field, start, end, text))
        else:
            thread = _find(threads, "id", thread_id)
            if thread["resolved"] != (action == "reopen"):
                raise MissionError("Kontrollera om tråden är öppen eller löst.")
            if action == "reply":
                thread["messages"].append(_message(text))
            elif action == "revise":
                _dispatch(service, db, row, thread, message_id, version)
            else:
                thread["resolved"] = action == "resolve"
        notes["generation"] += 1
        check_read_owner()
        service.store.save(db, row)
    return service._wake(row) if action == "revise" else _view(artifact, notes)
