"""Version-bound results from directly related sessions.

Only the parent can request a new review. It can select a finished edition or
wait for a specific active run. A child cannot address a sibling.
"""

from __future__ import annotations

import json
import re

from . import protocol
from .service import source_authorized
from .state import TERMINAL, MissionError, report

MAX_RESULTS = 4
REFERENCE = r"ses-[0-9a-f]{12}:r[1-9][0-9]{0,8}:(?:v[1-9][0-9]{0,3}|mis-[0-9a-f]{12})"
_STALE = "Det valda resultatet är inte tillgängligt. Läs in undersessionerna på nytt."


def validate(refs):
    if (
        not isinstance(refs, list)
        or not 1 <= len(refs) <= MAX_RESULTS
        or any(not isinstance(ref, str) or not re.fullmatch(REFERENCE, ref) for ref in refs)
        or len({ref.partition(":")[0] for ref in refs}) != len(refs)
    ):
        raise MissionError(
            "Välj ett till fyra granskade förslag eller pågående uppdrag från olika undersessioner."
        )
    return list(refs)


def _related(db, parent):
    # A fork records the source session. A detached agent records its source
    # mission, which must be an actual turn of this parent. Compare owners
    # exactly even when the dashboard has wider visibility than a chat.
    return db.execute(
        """SELECT a.snapshot, m.snapshot FROM agent_sessions a
           LEFT JOIN missions m ON m.id=json_extract(a.snapshot,'$.latest')
           WHERE a.actor=? AND a.mode=? AND a.owner=? AND a.id!=?
             AND json_extract(a.snapshot,'$.archived') IS NOT 1
             AND (json_extract(a.snapshot,'$.origin.session_id')=? OR
                  json_extract(a.snapshot,'$.origin.mission_id') IN (
                     SELECT mission_id FROM session_turns WHERE session_id=?))
           ORDER BY a.updated DESC, a.id""",
        (
            parent["actor"],
            parent["mode"],
            parent["owner"],
            parent["id"],
            parent["id"],
            parent["id"],
        ),
    )


def _compatible(parent, child):
    # The project fingerprint includes the allowed area list and differs for a
    # narrower specialist. Each fingerprint is independently revalidated.
    if (
        child["target"]["site"] != parent["target"]["site"]
        or any(
            child.get(k) != parent.get(k)
            for k in ("actor", "owner", "mode", "site_id", "_local_pool")
        )
        or not {t["id"] for t in child["scope"]} <= {t["id"] for t in parent["scope"]}
    ):
        return False
    if {"codebase", "verification"}.intersection(child["groups"]):
        left, right = parent.get("workspace") or {}, child.get("workspace") or {}
        if any(left.get(k) != right.get(k) for k in ("commit", "repositories")):
            return False
    return True


def _results(db, parent):
    for raw, latest in _related(db, parent):
        child = json.loads(raw)
        if not _compatible(parent, child) or not source_authorized(child):
            continue
        row = json.loads(latest) if latest else {}
        if row and (
            row.get("session_id") != child["id"]
            or row.get("id") != child["latest"]
            or not source_authorized(row)
        ):
            continue
        if row and row["status"] not in TERMINAL:
            report(row)
        state = child["operation"] or row.get("status", "unknown")
        info = dict(
            id=child["id"],
            revision=child["revision"],
            title=child["title"],
            mission_id=child["latest"],
            status=state,
            groups=child["groups"],
        )
        artifact = None
        eligible = (
            row
            and not row.get("_coding")
            and not child.get("pending")
            and row["collaboration"]["simulation"]
            == (child["mode"] == "mock" and not child.get("_local_pool"))
        )
        if eligible and state in ("queued", "running"):
            info["wait_reference"] = _run_ref(info)
        if (
            eligible
            and state == "completed"
            and row.get("artifacts")
            and row["artifacts"][-1]["current"]
        ):
            artifact = row["artifacts"][-1]
            info.update(
                reference=f"{child['id']}:r{child['revision']}:v{artifact['version']}",
                version=artifact["version"],
                titles=[item["title"] for item in artifact["items"]],
            )
        yield info, artifact


def children(db, parent):
    return [info for info, _ in _results(db, parent)]


def _run_ref(info):
    return f"{info['id']}:r{info['revision']}:{info['mission_id']}"


def waiting_parent(db, child):
    origin = child.get("origin") or {}
    if "session_id" in origin:
        return origin["session_id"]
    if "mission_id" in origin:
        link = db.execute(
            "SELECT session_id FROM session_turns WHERE mission_id=?", (origin["mission_id"],)
        ).fetchone()
        if link:
            return link[0]
    return None


def collect(db, parent, refs):
    """Resolve the entire set again, even if only one child has just finished.

    An in-flight selection binds the exact run and child revision. It stays
    valid across normal completion. A steer, retry or new message invalidates
    it. Never take a partial snapshot or silently accept a replacement.
    """
    requested = set(validate(refs))
    ready = {}
    waiting = {}
    for info, artifact in _results(db, parent):
        if artifact:
            for ref in (info["reference"], _run_ref(info)):
                if ref in requested:
                    ready[ref] = (info, artifact)
        elif info.get("wait_reference") in requested:
            waiting[info["wait_reference"]] = info["mission_id"]
    if set(ready) | set(waiting) != requested:
        raise MissionError(_STALE)
    if waiting:
        return {"waiting": [waiting[ref] for ref in refs if ref in waiting]}
    allowed = {task["id"] for task in parent["scope"]}
    sources, proposals = [], []
    required = list(parent["required"])
    for ref in refs:
        info, artifact = ready[ref]
        items = []
        checks = list(artifact["evidence"])
        if not checks or not set(checks) <= allowed:
            raise MissionError(_STALE)
        for item in artifact["items"]:
            if item["area"] not in checks or not set(item["evidence"]) <= set(checks):
                raise MissionError(_STALE)
            try:
                items.append(
                    dict(
                        area=item["area"],
                        title=protocol._text(item["title"], 90),
                        proposal=protocol._text(item["proposal"], 480),
                        verify=protocol._text(item["verify"], 240),
                    )
                )
            except (TypeError, KeyError, ValueError):
                raise MissionError(_STALE) from None
        if not items:
            raise MissionError(_STALE)
        required.extend(key for key in checks if key not in required)
        sources.append({k: info[k] for k in ("id", "mission_id", "revision", "version")})
        proposals.append(items)
    return dict(sources=sources, proposals=proposals, required=required)


def context(row, task):
    if not row.get("_proposals") or task.get("respondent_id"):
        return []
    visible = []
    for index, items in enumerate(row["_proposals"], 1):
        chosen = [
            item
            for item in items
            if task["role"] != "specialist" or item["area"] in task["_assigned"]
        ]
        if chosen:
            visible.append(dict(source=index, items=chosen))
    return visible
