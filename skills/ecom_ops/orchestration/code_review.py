"""Short-lived reviewed changes, separate from the public mission transcript."""

from __future__ import annotations

import json
import time

from . import code_files, sessions, workspaces
from .protocol import clean_goal
from .service import _digest, _key, _scope, source_authorized
from .state import MissionError, event, iso
from .store import Store

_UNAVAILABLE = "Förhandsvisningen saknas eller har löpt ut. Starta ett nytt kodjobb."
_STALE = "Underlaget eller arbetsytan har ändrats. Granska en ny förhandsvisning."


def replacements(paths, before, after):
    """Store only replacement lines. The caller must bind the result to an input digest."""
    changes = {}
    for path in paths:
        if before.get(path) == after.get(path):
            continue
        old = before.get(path, b"").decode().splitlines(keepends=True)
        new = after[path].decode().splitlines(keepends=True)
        start = 0
        while start < min(len(old), len(new)) and old[start] == new[start]:
            start += 1
        end, stop = len(old), len(new)
        while min(end, stop) > start and old[end - 1] == new[stop - 1]:
            end -= 1
            stop -= 1
        changes[path] = [start, end, "".join(new[start:stop])]
    return changes


def restore(before, writable, changes):
    """Reconstruct a private draft without granting it any additional paths."""
    after, patches = dict(before), []
    for name, (start, end, text) in changes.items():
        if name not in writable:
            raise MissionError(_STALE)
        lines = before.get(name, b"").decode().splitlines(keepends=True)
        if type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(lines):
            raise MissionError(_STALE)
        patches.append(
            dict(
                path=name,
                line=start + 1,
                end_line=start + max(1, len(text.splitlines())),
                old="".join(lines[start:end]),
                new=text,
            )
        )
        after[name] = ("".join(lines[:start]) + text + "".join(lines[end:])).encode()
    return after, patches


def offer(db, row, before, after):
    """Keep a validated review candidate for up to 30 minutes."""
    changes = replacements(row["_coding"]["write"], before, after)
    until = time.time() + 1800
    row["coding"]["review_until"] = until
    db.execute(
        "INSERT INTO code_previews VALUES (?,?,?)",
        (row["id"], until, json.dumps(changes, ensure_ascii=False)),
    )


def _require(db, sid, scope, revision):
    s = sessions._load(db, sid, scope, sessions._revision(revision))
    row = sessions._last(db, s)
    if "apply_code" not in sessions._actions(s, row) or not source_authorized(row):
        raise MissionError(_UNAVAILABLE)
    return s, row


def _load(service, sid, scope, revision):
    with service.store.connect() as db:
        db.execute("BEGIN")
        s, row = _require(db, sid, scope, revision)
        record = db.execute(
            "SELECT changes FROM code_previews WHERE mission_id=? AND expires>?",
            (row["id"], time.time()),
        ).fetchone()
        if not record:
            raise MissionError(_UNAVAILABLE)
    plan = row["_coding"]
    root, _ = workspaces.coding_root(
        service.base, sid, s["workspace"], expected=plan.get("git_state")
    )
    paths = plan["write"] + plan["read"]
    before = code_files.snapshot(root, paths, assets=plan["assets"])
    if code_files.digest(before) != plan["before"]:
        raise MissionError(_STALE)
    after, patches = restore(before, plan["write"], json.loads(record[0]))
    if not patches or code_files.digest(after) != row["coding"]["after"]:
        raise MissionError(_STALE)
    return row, root, before, after, patches


def review(service, sid, actor, channel, revision, *, saved=False):
    load = _load_checkpoint if saved else _load
    row, _, _, _, patches = load(service, sid, _scope(actor, channel, None), revision)
    if row["_workspace"].get("repositories"):
        for patch in patches:
            patch["repository"] = patch["path"].split("/", 1)[0]
        patches.sort(key=lambda patch: patch["repository"])
    return dict(
        session_id=sid,
        mission_id=row["id"],
        revision=revision,
        sha256=row["coding"]["after"],
        saved=saved,
        expires=iso(row["coding"]["checkpoint_until" if saved else "review_until"]),
        team=row["_coding"].get("team", False),
        patches=patches,
    )


def apply(service, sid, actor, channel, revision, expected, *, checkpoint=False):
    if type(checkpoint) is not bool:
        raise MissionError(_STALE)
    scope = _scope(actor, channel, None)
    preview, root, before, after, _ = _load(service, sid, scope, revision)
    with service.store.connect(write=True) as db:
        s, row = _require(db, sid, scope, revision)
        plan = row["_coding"]
        if (
            row["id"] != preview["id"]
            or row["coding"]["after"] != expected
            or row["coding"]["before"] != preview["coding"]["before"]
            or plan != preview["_coding"]
        ):
            raise MissionError(_STALE)

        def check():
            if time.time() >= row["coding"]["review_until"] or not source_authorized(row):
                raise MissionError(_UNAVAILABLE)

        def finalize():
            check()
            if checkpoint:
                save_checkpoint(db, row, before, after)
            row["coding"].pop("review_until", None)
            row["coding"].update(applied=True, approved_at=iso(time.time()))
            message = "Den granskade ändringen är sparad i Git-arbetsytan."
            row["tasks"][-1]["summary"] = message
            event(row, message, row["tasks"][-1]["id"])
            Store.save(db, row)
            s["revision"] += 1
            sessions._save(db, s)
            db.execute("DELETE FROM code_previews WHERE mission_id=?", (row["id"],))
            db.commit()

        code_files.publish(
            root,
            plan["write"] + plan["read"],
            before,
            after,
            assets=plan["assets"],
            check=check,
            finalize=finalize,
        )
    return service.session(sid, actor=actor, channel=channel)


def revise(
    service,
    sid,
    *,
    actor,
    expected_revision,
    sha256,
    path,
    line,
    goal,
    channel="cli",
    idempotency_key=None,
):
    """Start a new preview from the exact selected proposal, never a new write grant."""
    from .coding import enqueue

    scope = _scope(actor, channel, None)
    if channel not in ("cli", "dashboard") or not sessions.workspace_allowed(scope["actor"]):
        raise MissionError(_UNAVAILABLE)
    goal = clean_goal(goal)
    revision = sessions._revision(expected_revision)
    if (
        type(line) is not int
        or line < 1
        or not isinstance(path, str)
        or not isinstance(sha256, str)
    ):
        raise MissionError(_STALE)
    key = _key(scope, channel, idempotency_key)
    intent = _digest("revise_code", sid, revision, sha256, path, line, goal)
    store = service.store
    with store.connect() as db:
        prior = sessions._replay(db, key, intent)
    if prior:
        return service.session(sid, actor=actor, channel=channel)

    preview, _, before, after, patches = _load(service, sid, scope, revision)
    if sha256 != preview["coding"]["after"] or not any(
        p["path"] == path and p["line"] <= line <= p["end_line"] for p in patches
    ):
        raise MissionError(_STALE)
    plan = preview["_coding"].copy()
    plan.pop("authors", None)  # A line correction always has a single writable path.
    plan.pop("distinct_authors", None)
    authors = set(plan.get("prior_authors", []))
    for task in preview["tasks"]:
        if task["role"] in ("coder", "code_author"):
            authors.update(task.get("_models", []))
    ref = dict(
        mission_id=preview["id"],
        sha256=sha256,
        path=path,
        line=line,
        original_goal=plan.get("revision", {}).get("original_goal", preview["goal"]),
    )
    plan.update(apply=False, allow_commands=False, revision=ref, prior_authors=sorted(authors))
    draft = json.dumps(replacements(plan["write"], before, after), ensure_ascii=False)
    with store.connect(write=True) as db:
        store.maintain(db, time.time())
        prior = sessions._replay(db, key, intent)
        if not prior:
            session, current = _require(db, sid, scope, revision)
            if (
                current["id"] != preview["id"]
                or current["_coding"] != preview["_coding"]
                or current["coding"]["after"] != sha256
                or "code" not in sessions._actions(session, current)
            ):
                raise MissionError(_STALE)
            row = enqueue(store, db, session, goal, plan)
            db.execute("INSERT INTO code_drafts VALUES (?,?,?)", (row["id"], "seed", draft))
            if key:
                db.execute("INSERT INTO session_requests VALUES (?,?,?)", (key, intent, sid))
    if not prior:
        service._wake(row)
    return service.session(sid, actor=actor, channel=channel)


def load_seed(job):
    """Reconstruct a revision privately and recheck all selected texts and assets."""
    with job.store.connect() as db:
        record = db.execute(
            "SELECT changes FROM code_drafts WHERE mission_id=? AND task_id='seed'",
            (job.row["id"],),
        ).fetchone()
    if not record:
        raise MissionError(_STALE)
    files, _ = restore(job.before, job.plan["write"], json.loads(record[0]))
    if code_files.digest(files) != job.plan["revision"]["sha256"]:
        raise MissionError(_STALE)
    return files


_UNDO = "Återställningspunkten saknas, har gått ut eller hör till en äldre tur."


def save_checkpoint(db, row, before, after):
    """Keep only removed lines and the exact names of newly created files."""
    if not row["_coding"].get("git_state"):
        raise MissionError(_STALE)
    existing = [path for path in row["_coding"]["write"] if path in before]
    inverse = replacements(existing, after, before)
    created = sorted(after.keys() - before.keys())
    expires = time.time() + 1800
    row["coding"].update(checkpoint_until=expires, created_files=created)
    db.execute(
        "INSERT INTO code_checkpoints VALUES (?,?,?)",
        (row["id"], expires, json.dumps(inverse, ensure_ascii=False)),
    )


def _require_checkpoint(db, sid, scope, revision):
    session = sessions._load(db, sid, scope, sessions._revision(revision))
    row = sessions._last(db, session)
    # Restoring the bound bytes must remain possible when an operator takes
    # a local model offline. All project, channel, workspace and code gates apply.
    if "undo_code" not in sessions._actions(session, row) or not source_authorized(
        row, require_inference=False
    ):
        raise MissionError(_UNDO)
    return session, row


def _load_checkpoint(service, sid, scope, revision):
    with service.store.connect() as db:
        db.execute("BEGIN")
        session, row = _require_checkpoint(db, sid, scope, revision)
        record = db.execute(
            "SELECT changes FROM code_checkpoints WHERE mission_id=? AND expires>?",
            (row["id"], time.time()),
        ).fetchone()
        if not record:
            raise MissionError(_UNDO)
    plan = row["_coding"]
    root, _ = workspaces.coding_root(
        service.base, sid, session["workspace"], expected=plan["git_state"]
    )
    files = code_files.snapshot(root, plan["write"] + plan["read"], assets=plan["assets"])
    if code_files.digest(files) != row["coding"]["after"]:
        raise MissionError(_STALE)
    original, patches = restore(files, plan["write"], json.loads(record[0]))
    for name in row["coding"]["created_files"]:
        if name not in plan["write"] or name not in original:
            raise MissionError(_STALE)
        patches.append(
            dict(path=name, line=1, old=original.pop(name).decode(), new="", remove=True)
        )
    if not patches or code_files.digest(original) != plan["before"]:
        raise MissionError(_STALE)
    return row, root, files, original, patches


def undo(service, sid, actor, channel, revision, expected):
    scope = _scope(actor, channel, None)
    previous, root, files, original, _ = _load_checkpoint(service, sid, scope, revision)
    with service.store.connect(write=True) as db:
        session, row = _require_checkpoint(db, sid, scope, revision)
        plan = row["_coding"]
        if (
            row["id"] != previous["id"]
            or row["coding"]["after"] != expected
            or row["coding"] != previous["coding"]
            or plan != previous["_coding"]
        ):
            raise MissionError(_STALE)

        def check():
            if time.time() >= row["coding"]["checkpoint_until"] or not source_authorized(
                row, require_inference=False
            ):
                raise MissionError(_UNDO)

        def finalize():
            check()
            row["coding"].pop("checkpoint_until")
            row["coding"].update(applied=False, reverted_at=iso(time.time()))
            message = "Den sparade kodändringen har ångrats i Git-arbetsytan."
            row["tasks"][-1]["summary"] = message
            event(row, message, row["tasks"][-1]["id"])
            Store.save(db, row)
            session["revision"] += 1
            sessions._save(db, session)
            db.execute("DELETE FROM code_checkpoints WHERE mission_id=?", (row["id"],))
            db.commit()

        code_files.restore_checkpoint(
            root,
            plan["write"] + plan["read"],
            files,
            original,
            created=row["coding"]["created_files"],
            assets=plan["assets"],
            expected_sha256=plan["before"],
            check=check,
            finalize=finalize,
        )
    return service.session(sid, actor=actor, channel=channel)
