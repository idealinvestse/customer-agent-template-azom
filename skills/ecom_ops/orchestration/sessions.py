"""Persistent agent threads. Each message owns one independently scheduled project run."""

from __future__ import annotations

import json
import secrets
import time

from ecom_ops.rbac import Permission, resolve_actor
from ecom_ops.read_scheduler import check_read_owner

from . import clarifications, handoffs, project, team
from .protocol import clean_goal
from .service import (
    MissionService,
    _check_execution,
    _digest,
    _key,
    _scope,
    _visible,
    enabled,
    mode,
    models_enabled,
    source_authorized,
)
from .state import TERMINAL, MissionError, coding_outcome, event, iso, needs_answer, report
from .store import RETENTION, Store, coding_enabled, workspace_worker_enabled

_MAX_TURNS = 32
_MAX_QUEUED = 5
_MAX_SESSIONS = 40
_NOT_FOUND = "Sessionen saknas eller är inte tillgänglig."
_STALE = "Sessionen har ändrats. Läs den senaste turen först."


def workspace_allowed(actor):
    if actor != "oscar" or not enabled() or not models_enabled():
        return False
    if not workspace_worker_enabled(mode()):
        return False
    try:
        user = resolve_actor(actor)
        return all(user.has(p) for p in (Permission.READ, Permission.ADMIN, Permission.CODE_EDIT))
    except Exception:
        return False


def _check_quota(db, scope):
    count = db.execute(
        """SELECT count(*) FROM agent_sessions WHERE actor=? AND mode=?
        AND (json_extract(snapshot, '$.archived') IS NOT 1 OR json_extract(snapshot, '$.workspace') IS NOT NULL)""",
        (scope["actor"], scope["mode"]),
    ).fetchone()[0]
    if count >= _MAX_SESSIONS:
        raise MissionError("Arkivera en äldre session och stäng eventuell Git-arbetsyta först.")


def _save(db, session):
    check_read_owner()
    db.execute(
        """INSERT INTO agent_sessions VALUES (?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET updated=excluded.updated,snapshot=excluded.snapshot""",
        (
            session["id"],
            session["actor"],
            session["owner"],
            session["mode"],
            time.time(),
            json.dumps(session, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        ),
    )


def _load(db, sid, scope, revision=None):
    item = db.execute(
        """SELECT snapshot FROM agent_sessions WHERE id=? AND actor=? AND mode=?
        AND (? IS NULL OR owner=?)""",
        (sid, scope["actor"], scope["mode"], scope["owner"], scope["owner"]),
    ).fetchone()
    if not item:
        raise MissionError(_NOT_FOUND)
    s = json.loads(item[0])
    if not _visible(s):
        raise MissionError(_NOT_FOUND)
    if revision is not None and (type(revision) is not int or revision != s["revision"]):
        raise MissionError(_STALE)
    return s


def _collect_refs(s):
    pending = s.get("pending")
    return pending[0].get("collect") if pending else None


def current_session_run(db, row):
    s = _load(db, row["session_id"], row)
    return (
        s["latest"] == row["id"]
        and not s["archived"]
        and not s["operation"]
        and not _collect_refs(s)
    )


def require_current(db, row):
    """Only the current run is mutable, regardless of which surface issued the control."""
    s = _load(db, row["session_id"], row)
    if s["latest"] != row["id"] or s["archived"] or s["operation"] or _collect_refs(s):
        raise MissionError("Den här sessionsturen är låst. Öppna den aktuella sessionen.")
    s["revision"] += 1
    _save(db, s)


def _last(db, s):
    if not s["latest"]:
        return None
    return Store.load(db, s["latest"], actor=s["actor"], owner=s["owner"], mode=s["mode"])


def _actions(s, last):
    if s["operation"]:
        if time.time() < s["busy_until"]:
            return []
        return ["recover", "remove_workspace"] if s["operation"] == "preparing" else ["recover"]
    if s["workspace_closed"]:
        return []
    if s["archived"]:
        return ["reopen", "remove_workspace"] if s["workspace"] else ["reopen"]
    pending = s.get("pending", [])
    if _collect_refs(s):
        return ["unqueue", "edit_queue", "resume_queue"]
    if pending or (last and last["status"] not in TERMINAL):
        actions = ["unqueue", "edit_queue", "prioritize"] if pending else []
        if last and last["status"] in TERMINAL:
            return [*actions, "resume_queue"]
        if last and last.get("interactive") and needs_answer(last):
            actions.append("answer")
        if (
            last
            and not last.get("_coding")
            and len(pending) < _MAX_QUEUED
            and s["count"] + len(pending) < _MAX_TURNS
        ):
            actions.append("queue")
        return actions
    actions = ["archive", "fork"] + (["send"] if s["count"] < _MAX_TURNS else [])
    if (
        s["workspace"]
        and "codebase" in s["groups"]
        and coding_enabled(s["mode"])
        and workspace_allowed(s["actor"])
    ):
        if "send" in actions:
            actions.append("code")
        if (
            last
            and last.get("coding", {}).get("review_until", 0) > time.time()
            and last["status"] == "completed"
            and not last["coding"]["applied"]
        ):
            actions.append("apply_code")
        if (
            last
            and last["status"] == "completed"
            and last.get("coding", {}).get("applied")
            and last["coding"].get("checkpoint_until", 0) > time.time()
        ):
            actions.append("undo_code")
    if (
        s["workspace"]
        and last
        and last["status"] == "completed"
        and last["artifacts"]
        and last["artifacts"][-1]["current"]
    ):
        actions.append("export")
    return actions


def _recent(db, s):
    """Retain the latest public responses, with direct answers explicitly unreviewed."""
    history, items = [], []
    for (blob,) in db.execute(
        """SELECT m.snapshot FROM session_turns t JOIN missions m ON m.id=t.mission_id
        WHERE t.session_id=? AND m.status='completed' ORDER BY t.seq DESC LIMIT 3""",
        (s["id"],),
    ):
        row = json.loads(blob)
        if row.get("response"):
            history.append(
                dict(
                    goal=row["goal"],
                    unreviewed_answer=row["response"],
                    areas=row["response_checks"],
                )
            )
            continue
        if not row["artifacts"] or not row["artifacts"][-1]["current"]:
            continue
        version = row["artifacts"][-1]
        history.append({k: version[k] for k in ("goal", "analysis", "advice")})
        if not items:
            items = [
                {k: i[k] for k in ("area", "title", "proposal", "verify")} for i in version["items"]
            ]
    if not history:
        return s["seed"]
    return dict(history=history[::-1], items=items)


def _enqueue(db, s, goal, *, collected=None):
    if not source_authorized(s):
        raise MissionError(_NOT_FOUND)
    Store.check_capacity(db, s["actor"])
    if s["latest"]:
        db.execute("DELETE FROM code_previews WHERE mission_id=?", (s["latest"],))
        db.execute("DELETE FROM code_checkpoints WHERE mission_id=?", (s["latest"],))
    memory = _recent(db, s)
    mid = "mis-" + secrets.token_hex(6)
    row = {
        k: s[k]
        for k in ("actor", "mode", "owner", "site_id", "channel", "target", "groups", "project")
    }
    s["count"] += 1
    row.update(
        id=mid,
        last_pick=0,
        events=[],
        status="queued",
        created=time.time(),
        tasks=[team.planner(goal)],
        artifacts=[],
        session_id=s["id"],
        turn=s["count"],
        _history=memory["history"],
        _objective=s["title"],
        solo=s.get("solo", False),
        _omit_bridge=s.get("_omit_bridge", False),
    )
    if s.get("interactive"):
        row["interactive"] = True
    if s.get("_local_pool"):
        row["_local_pool"] = s["_local_pool"]
    if collected:
        row.update(solo=False, handoffs=collected["sources"], _proposals=collected["proposals"])
    if row["solo"]:
        row["tasks"][0]["label"] = "Sessionsagent"
    if memory["items"]:
        row["_reference"] = memory["items"]
    if s["workspace"]:
        row["_workspace"] = s["workspace"]
    required = collected["required"] if collected else s["required"]
    team.initialize(row, dict(goal=goal, scope=s["scope"], required=required))
    if collected:
        event(row, f"Ny granskning av förslag från {len(collected['sources'])} undersessioner.")
    event(row, "En ny tur har startats i agentsessionen.")
    s.update(latest=mid, revision=s["revision"] + 1)
    _save(db, s)
    Store.save(db, row)
    db.execute("INSERT INTO session_turns VALUES (?,?,?)", (s["id"], s["count"], mid))
    return row


def _dequeue(db, s):
    refs = _collect_refs(s)
    collected = handoffs.collect(db, s, refs) if refs else None
    if collected and collected.get("waiting"):
        raise MissionError("Vänta på att alla valda uppdrag är färdiga.")
    message = s["pending"].pop(0)
    row = _enqueue(db, s, message["goal"], collected=collected)
    row["queue_id"] = message["id"]
    event(row, "Nästa fråga i sessionskön har startat.")
    Store.save(db, row)
    return row


def advance_queue(db, previous):
    """Promote once, in the same transaction that completed the predecessor.

    A blocked source or a full queue leaves the follow-up visible for explicit
    resumption. Never discard the completed answer if access has changed.
    """
    if (
        previous["status"] != "completed"
        or not previous.get("session_id")
        or previous.get("_coding")
    ):
        return
    try:
        session = _load(db, previous["session_id"], previous)
        if (
            session["latest"] != previous["id"]
            or not source_authorized(previous)
            or session["archived"]
            or session["operation"]
        ):
            return
        if session.get("pending"):
            _dequeue(db, session)
            return
        # A child completion can advance only an explicitly queued parent
        # question that names this exact run. The same SQLite transaction
        # serializes sibling completions, cancellation and parent resumption.
        if parent_id := handoffs.waiting_parent(db, session):
            parent = _load(db, parent_id, session)
            refs = _collect_refs(parent)
            if (
                refs
                and any(ref.endswith(":" + previous["id"]) for ref in refs)
                and not parent["archived"]
                and not parent["operation"]
                and source_authorized(parent)
                and _last(db, parent)["status"] == "completed"
            ):
                _dequeue(db, parent)
    except MissionError:
        # _enqueue performs authorization and capacity checks before any writes.
        return


def _workspace_summary(record):
    if not record:
        return None
    summary = {k: record[k] for k in ("branch", "commit")}
    if record.get("repositories"):
        summary["repositories"] = {
            "azom": dict(summary),
            **{
                alias: dict(branch=record["branch"], commit=entry["commit"])
                for alias, entry in record["repositories"].items()
            },
        }
    return summary


def _snapshot(db, s):
    turns = []
    last = None
    for (data,) in db.execute(
        """SELECT m.snapshot FROM session_turns t JOIN missions m ON m.id=t.mission_id
        WHERE t.session_id=? ORDER BY t.seq""",
        (s["id"],),
    ):
        row = json.loads(data)
        # Match the public projection for expired tasks, even without an active worker.
        if row["status"] not in TERMINAL:
            report(row)
        if row.get("coding", {}).get("page"):
            slots = (
                {
                    key
                    for (key,) in db.execute(
                        "SELECT slot FROM mission_images WHERE mission_id=?", (row["id"],)
                    )
                }
                if row["updated"] + RETENTION > time.time()
                and coding_enabled(s["mode"])
                and workspace_allowed(s["actor"])
                else set()
            )
            for item in row["coding"]["rounds"]:
                for view in item["views"]:
                    if view.get("overlay") not in slots:
                        view.pop("overlay", None)
                    if "frames" in view:
                        view["frames"] = [f for f in view["frames"] if f["slot"] in slots]
                    if view["slot"] not in slots:
                        view["slot"] = None
        last = row
        turns.append(
            {k: row[k] for k in ("goal", "status", "analysis", "advice")}
            | dict(
                mission_id=row["id"],
                queue_id=row.get("queue_id"),
                **({"questions": clarifications.transcript(row)} if row.get("_questions") else {}),
                **({"handoffs": row["handoffs"]} if row.get("handoffs") else {}),
                **(
                    {
                        "coding": row["coding"],
                        "outcome": coding_outcome(row),
                        "agents": [
                            {
                                k: t[k]
                                for k in (
                                    "id",
                                    "label",
                                    "status",
                                    "model",
                                    "calls",
                                    "summary",
                                    "paths",
                                    "failed_routes",
                                    "actions",
                                )
                                if k in t
                            }
                            for t in row["tasks"]
                        ],
                        "calls": row["collaboration"]["calls"],
                        "cost_usd": row["collaboration"]["cost_usd"],
                    }
                    if "coding" in row
                    else {}
                ),
                response=row.get("response", ""),
                created_at=iso(row["created"]),
                artifact_version=next(
                    (v["version"] for v in reversed(row["artifacts"]) if v["current"]), None
                ),
            )
        )
    status = s["operation"] or ("archived" if s["archived"] else last["status"])
    actions = _actions(s, last)
    awaiting = {}
    if refs := _collect_refs(s):
        # Keep raw bindings private, including after a child is no longer visible.
        info = dict(total=len(refs), mission_ids=[], state="blocked")
        try:
            if source_authorized(s):
                waiting = handoffs.collect(db, s, refs).get("waiting", [])
                info.update(mission_ids=waiting, state="waiting" if waiting else "ready")
        except MissionError:
            pass
        status = "waiting" if info["state"] == "waiting" else "action_required"
        if info["state"] != "ready":
            actions = [key for key in actions if key != "resume_queue"]
        awaiting = {"awaiting": info}
    return {
        k: s[k]
        for k in (
            "id",
            "title",
            "groups",
            "site_id",
            "mode",
            "revision",
            "archived",
            "origin",
            "workspace_closed",
        )
    } | dict(
        status=status,
        solo=s.get("solo", False),
        turns=turns,
        **({"interactive": True} if s.get("interactive") else {}),
        local_models=bool(s.get("_local_pool")),
        pending=[
            {k: v for k, v in item.items() if k != "collect"} for item in s.get("pending", [])
        ],
        available_actions=actions,
        **awaiting,
        workspace=_workspace_summary(s["workspace"]),
    )


def _revision(value):
    if type(value) is not int or value < 1:
        raise MissionError(_STALE)
    return value


def _replay(db, key, intent):
    if key:
        prior = db.execute(
            "SELECT intent,session_id FROM session_requests WHERE digest=?", (key,)
        ).fetchone()
        if prior:
            if intent != prior[0]:
                raise MissionError("Anrops-id har redan använts för en annan sessionsåtgärd.")
            return prior[1]
    return None


def _spawn_scope(db, scope, mid, agent_id):
    parent = Store.load(db, mid, **scope)
    if not (parent.get("project") and parent.get("team") and source_authorized(parent)):
        raise MissionError(_NOT_FOUND)
    task = next(
        (
            t
            for t in parent["tasks"]
            if t["id"] == agent_id and t.get("role") == "specialist" and not t.get("respondent_id")
        ),
        None,
    )
    if not task:
        raise MissionError("Välj en specialist från projektuppdraget.")
    # 'bridge' is a check belonging to the health group.
    groups = list(dict.fromkeys("health" if k == "bridge" else k for k in task["_assigned"]))
    return parent, task, groups


class SessionService(MissionService):
    def sessions(self, *, actor, channel="cli", peer_id=None, limit=40):
        scope = _scope(actor, channel, peer_id)
        with self.store.connect() as db:
            db.execute("BEGIN")
            result = []
            for (blob,) in db.execute(
                """SELECT snapshot FROM agent_sessions WHERE actor=? AND mode=?
                AND (? IS NULL OR owner=?) ORDER BY updated DESC""",
                (scope["actor"], scope["mode"], scope["owner"], scope["owner"]),
            ):
                s = json.loads(blob)
                if _visible(s):
                    result.append(_snapshot(db, s))
                    if len(result) >= max(1, min(limit, _MAX_SESSIONS)):
                        break
            return result

    def session(self, sid, *, actor, channel="cli", peer_id=None):
        scope = _scope(actor, channel, peer_id)
        with self.store.connect() as db:
            db.execute("BEGIN")
            s = _load(db, sid, scope)
            result = _snapshot(db, s)
            if not s["archived"] and not s["operation"] and source_authorized(s):
                if linked := handoffs.children(db, s):
                    result["children"] = linked
        if s["workspace"] and not s["operation"]:
            from . import workspaces

            try:
                if not workspace_allowed(scope["actor"]):
                    raise MissionError("Arbetsytor är avstängda.")
                status = workspaces.status(self.base, sid, s["workspace"])
                result["workspace"].update(
                    {
                        k: status[k]
                        for k in (
                            "head",
                            "dirty",
                            "changed",
                            "staged",
                            "unstaged",
                            "untracked",
                            "ignored",
                            "repositories",
                        )
                        if k in status
                    }
                )
            except MissionError as exc:
                result["workspace"]["error"] = str(exc)
        return result

    def create_session(
        self,
        *,
        actor,
        goal,
        groups=None,
        site_id=None,
        worktree=False,
        solo=False,
        interactive=False,
        local_models=False,
        repositories=None,
        mission_id=None,
        agent_id=None,
        channel="cli",
        peer_id=None,
        idempotency_key=None,
    ):
        return self._create(
            actor,
            channel,
            peer_id,
            goal,
            idempotency_key,
            groups=groups,
            site_id=site_id,
            worktree=worktree,
            solo=solo,
            interactive=interactive,
            local_models=local_models,
            repositories=repositories,
            mission_id=mission_id,
            agent_id=agent_id,
        )

    def fork_session(
        self,
        sid,
        *,
        actor,
        goal,
        expected_revision,
        channel="cli",
        peer_id=None,
        idempotency_key=None,
    ):
        return self._create(
            actor,
            channel,
            peer_id,
            goal,
            idempotency_key,
            parent_id=sid,
            revision=_revision(expected_revision),
        )

    def _create(
        self,
        actor,
        channel,
        peer_id,
        goal,
        key,
        *,
        groups=None,
        site_id=None,
        worktree=False,
        solo=False,
        interactive=False,
        local_models=False,
        repositories=None,
        mission_id=None,
        agent_id=None,
        parent_id=None,
        revision=None,
    ):
        scope = _scope(actor, channel, peer_id)
        _check_execution(True)
        goal = clean_goal(goal)
        if (
            type(solo) is not bool
            or type(interactive) is not bool
            or type(local_models) is not bool
            or type(worktree) is not bool
            or (mission_id is None) != (agent_id is None)
        ):
            raise MissionError("Ogiltiga sessionsinställningar.")
        from .repositories import validate as validate_repositories

        aliases = validate_repositories(repositories)
        if aliases and (
            not worktree or mission_id or parent_id or channel not in ("cli", "dashboard")
        ):
            raise MissionError("Välj extra Git-arkiv i en ny separat arbetsyta.")
        pool = None
        if local_models:
            from .service import local_models as require_local

            pool = require_local(scope["actor"], channel)
        digest = _key(scope, channel, key)
        intent = _digest(
            "session",
            goal,
            groups,
            site_id,
            worktree,
            solo,
            mission_id,
            agent_id,
            parent_id,
            revision,
            *([pool] if pool else []),
            *([aliases] if aliases else []),
            *(["interactive"] if interactive else []),
        )
        with self.store.connect() as db:
            prior = _replay(db, digest, intent)
        if prior:
            return self.session(prior, actor=actor, channel=channel, peer_id=peer_id)
        start = None
        companions = None
        if worktree:
            if not workspace_allowed(scope["actor"]):
                raise MissionError("Git-arbetsytor kräver Oscar och aktiverat stöd.")
            from . import workspaces

            start = workspaces.base_commit()
            if aliases:
                companions = workspaces.pin_repositories(aliases, self.base)
        new_sid = "ses-" + secrets.token_hex(6)
        row = None
        with self.store.connect(write=True) as db:
            self.store.maintain(db, time.time())
            prior = _replay(db, digest, intent)
            if not prior:
                omit_bridge = False
                seed = dict(history=[], items=[])
                origin = None
                title = goal
                if parent_id:
                    parent = _load(db, parent_id, scope, revision)
                    if "fork" not in _actions(parent, _last(db, parent)) or not source_authorized(
                        parent
                    ):
                        raise MissionError("Sessionen kan inte förgrenas nu.")
                    solo = parent.get("solo", False)
                    omit_bridge = parent.get("_omit_bridge", False)
                    seed = _recent(db, parent)
                    title = parent["title"]
                    site_id = parent["site_id"]
                    groups = parent["groups"] if parent["required"] else None
                    origin = dict(session_id=parent_id, revision=revision)
                    if parent["workspace"]:
                        worktree = True
                        start = parent["workspace"]["commit"]
                        companions = parent["workspace"].get("repositories")
                elif mission_id is not None:
                    if groups is not None or site_id is not None:
                        raise MissionError("Specialisten har redan en avgränsad tilldelning.")
                    parent, task, groups = _spawn_scope(db, scope, mission_id, agent_id)
                    # A dependent health read is not permission to add the Bridge check.
                    omit_bridge = "bridge" not in task["_assigned"]
                    title = task["objective"]
                    site_id = parent["site_id"]
                    origin = dict(mission_id=mission_id, agent_id=agent_id)
                    if parent.get("_workspace") and {"codebase", "verification"}.intersection(
                        groups
                    ):
                        if not worktree:
                            raise MissionError(
                                "Välj en separat Git-arbetsyta för den här specialisten."
                            )
                        start = parent["_workspace"]["commit"]
                        companions = parent["_workspace"].get("repositories")
                selected, checks, target = project.plan(
                    site_id, scope["actor"], groups, include_bridge=not omit_bridge
                )
                if parent_id and (selected != parent["groups"] or target != parent["target"]):
                    raise MissionError(_STALE)
                if mission_id is not None and not {t["id"] for t in checks} <= {
                    t["id"] for t in parent["scope"]
                }:
                    raise MissionError("Specialisten saknar behörighet för en nödvändig kontroll.")
                record = None
                if worktree:
                    if not (
                        workspace_allowed(scope["actor"])
                        and groups
                        and {"codebase", "verification"}.intersection(groups)
                    ):
                        raise MissionError(
                            "Välj kodbas eller testinventering för en Git-arbetsyta."
                        )
                    from . import workspaces

                    record = workspaces.record(new_sid, start)
                    if companions:
                        record["repositories"] = companions
                _check_quota(db, scope)
                s = dict(
                    scope,
                    id=new_sid,
                    solo=solo,
                    _omit_bridge=omit_bridge,
                    title=title,
                    site_id=site_id,
                    mode=scope["mode"],
                    channel=channel,
                    groups=selected,
                    scope=checks,
                    target=target,
                    team=True,
                    project=True,
                    tasks=[],
                    required=[t["id"] for t in checks] if groups else [],
                    origin=origin,
                    seed=seed,
                    count=0,
                    latest=None,
                    archived=False,
                    workspace=record,
                    workspace_closed=False,
                    revision=0,
                    operation=None,
                    busy_until=0,
                )
                if parent_id or mission_id:
                    pool = parent.get("_local_pool") or pool
                    interactive = interactive or parent.get("interactive", False)
                if interactive:
                    s["interactive"] = True
                if pool:
                    s["_local_pool"] = pool
                s["owner"] = scope["owner"] or ""
                if worktree:
                    self.store.check_capacity(db, s["actor"])
                    s.update(operation="preparing", first_goal=goal, revision=1)
                    self._reserve(db, s)
                else:
                    row = _enqueue(db, s, goal)
                if digest:
                    db.execute(
                        "INSERT INTO session_requests VALUES (?,?,?)", (digest, intent, new_sid)
                    )
        if not prior:
            if worktree:
                self._workspace_operation(s, scope)
            else:
                self._wake(row)
        return self.session(prior or new_sid, actor=actor, channel=channel, peer_id=peer_id)

    def files(self, sid, **request):
        from .coding import catalog

        return catalog(self, sid, **request)

    def code(self, sid, **request):
        """Start a deliberately scoped coding turn from CLI or dashboard."""
        from .coding import start

        return start(self, sid, **request)

    def revise_code(self, sid, **request):
        from .code_review import revise

        return revise(self, sid, **request)

    def review_code(self, sid, *, actor, expected_revision, channel="cli", saved=False):
        from .code_review import review

        return review(self, sid, actor, channel, expected_revision, saved=saved)

    def apply_code(self, sid, *, actor, expected_revision, sha256, channel="cli", checkpoint=False):
        from .code_review import apply

        return apply(self, sid, actor, channel, expected_revision, sha256, checkpoint=checkpoint)

    def undo_code(self, sid, *, actor, expected_revision, sha256, channel="cli"):
        from .code_review import undo

        return undo(self, sid, actor, channel, expected_revision, sha256)

    def image(self, mid, slot, *, actor, channel="dashboard"):
        scope = _scope(actor, channel, None)
        with self.store.connect() as db:
            row = self.store.load(db, mid, **scope)
            if (
                row.get("_coding")
                and workspace_allowed(scope["actor"])
                and _visible(row)
                and coding_enabled(scope["mode"])
                and row["updated"] + RETENTION > time.time()
            ):
                record = db.execute(
                    "SELECT png FROM mission_images WHERE mission_id=? AND slot=?", (mid, slot)
                ).fetchone()
                if record:
                    return record[0]
        raise MissionError("Bilden är inte tillgänglig.")

    def send(
        self,
        sid,
        *,
        actor,
        goal,
        expected_revision,
        collect=None,
        channel="cli",
        peer_id=None,
        idempotency_key=None,
    ):
        scope = _scope(actor, channel, peer_id)
        goal = clean_goal(goal)
        _check_execution(True)
        digest = _key(scope, channel, idempotency_key)
        refs = handoffs.validate(collect) if collect is not None else []
        intent = _digest("send", sid, goal, _revision(expected_revision), *([refs] if refs else []))
        with self.store.connect(write=True) as db:
            self.store.maintain(db, time.time())
            prior = _replay(db, digest, intent)
            if not prior:
                s = _load(db, sid, scope, expected_revision)
                last = _last(db, s)
                if "send" not in _actions(s, last):
                    raise MissionError(
                        "Vänta på den aktuella turen eller starta en separat session."
                    )
                collected = handoffs.collect(db, s, refs) if refs else None
                if collected and collected.get("waiting"):
                    if (
                        not source_authorized(s)
                        or last["status"] != "completed"
                        or last.get("_coding")
                    ):
                        raise MissionError("Välj en avslutad granskning i huvudsessionen.")
                    s["pending"] = [
                        dict(
                            id="q-" + secrets.token_hex(6),
                            goal=goal,
                            queued_at=iso(time.time()),
                            collect=refs,
                        )
                    ]
                    s["revision"] += 1
                    _save(db, s)
                    row = Store.load(db, collected["waiting"][0], **scope)
                else:
                    row = _enqueue(db, s, goal, collected=collected)
                if digest:
                    db.execute("INSERT INTO session_requests VALUES (?,?,?)", (digest, intent, sid))
        if not prior:
            self._wake(row)
        return self.session(sid, actor=actor, channel=channel, peer_id=peer_id)

    def export(self, sid, *, actor, expected_revision, version, channel="cli", peer_id=None):
        """Oscar action on a current reviewed proposal. The export path is never a model argument."""
        from . import workspaces

        scope = _scope(actor, channel, peer_id)
        if channel not in ("cli", "dashboard") or not workspace_allowed(scope["actor"]):
            raise MissionError(_NOT_FOUND)
        with self.store.connect() as db:
            s = _load(db, sid, scope, _revision(expected_revision))
            if "export" not in _actions(s, _last(db, s)) or not source_authorized(s):
                raise MissionError(_NOT_FOUND)
        target = workspaces.export_target(self.base, sid, s["workspace"])
        with self.store.connect(write=True) as db:
            s = _load(db, sid, scope, expected_revision)
            row = _last(db, s)
            if "export" not in _actions(s, row) or not source_authorized(row):
                raise MissionError(_NOT_FOUND)
            artifact = row["artifacts"][-1]
            if type(version) is not int or version != artifact["version"]:
                raise MissionError(_STALE)
            payload = dict(
                mission_id=row["id"],
                mode=s["mode"],
                base_commit=s["workspace"]["commit"],
                artifact=artifact,
            )
            check_read_owner()
            name = workspaces.write_proposal(
                target,
                row["id"],
                version,
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(),
            )
            event(row, "Det granskade förslaget sparades i sessionens Git-arbetsyta.")
            self.store.save(db, row)
        return "azom/" + name if s["workspace"].get("repositories") else name

    def answer(self, sid, **kwargs):
        return clarifications.answer(self, sid, **kwargs)

    def queue_message(
        self,
        sid,
        action,
        *,
        actor,
        expected_revision,
        goal=None,
        message_id=None,
        channel="cli",
        peer_id=None,
        idempotency_key=None,
    ):
        """A follow-up is a new read-only turn. It can never create a coding grant."""
        scope = _scope(actor, channel, peer_id)
        if action not in ("queue", "unqueue", "edit_queue", "prioritize", "resume_queue"):
            raise MissionError("Okänd köåtgärd.")
        if action in ("queue", "edit_queue"):
            goal = clean_goal(goal)
        elif goal is not None:
            raise MissionError("Åtgärden tar inte emot något mål.")
        if action in ("queue", "resume_queue"):
            if message_id is not None:
                raise MissionError("Välj ingen särskild fråga för åtgärden.")
        elif not isinstance(message_id, str):
            raise MissionError("Välj en fråga i kön.")
        revision = _revision(expected_revision)
        key = _key(scope, channel, idempotency_key)
        intent = _digest("queue_message", action, sid, revision, message_id, goal)
        row = None
        with self.store.connect(write=True) as db:
            self.store.maintain(db, time.time())
            prior = _replay(db, key, intent)
            if not prior:
                s = _load(db, sid, scope, revision)
                last = _last(db, s)
                actions = _actions(s, last)
                # A normally completed turn can finish between rendering the
                # queue form and submitting it. Begin immediately in that case.
                immediate = (
                    action == "queue"
                    and "send" in actions
                    and last
                    and last["status"] == "completed"
                    and not last.get("_coding")
                )
                if action not in actions and not immediate:
                    raise MissionError("Köåtgärden är inte tillgänglig. Läs in sessionen på nytt.")
                if action != "unqueue":
                    _check_execution(True)
                    if not source_authorized(s):
                        raise MissionError(_NOT_FOUND)
                pending = s.setdefault("pending", [])
                if action == "queue":
                    pending.append(
                        dict(id="q-" + secrets.token_hex(6), goal=goal, queued_at=iso(time.time()))
                    )
                elif action != "resume_queue":
                    index = next(
                        (i for i, item in enumerate(pending) if item["id"] == message_id), None
                    )
                    if index is None:
                        raise MissionError("Frågan finns inte längre i kön.")
                    if action == "edit_queue":
                        pending[index]["goal"] = goal
                    elif action == "prioritize":
                        pending.insert(0, pending.pop(index))
                    else:
                        pending.pop(index)
                if action == "resume_queue" or immediate:
                    row = _dequeue(db, s)
                else:
                    s["revision"] += 1
                    _save(db, s)
                    if action == "queue":
                        row = last
                if key:
                    db.execute("INSERT INTO session_requests VALUES (?,?,?)", (key, intent, sid))
        if row:
            self._wake(row)
        return self.session(sid, actor=actor, channel=channel, peer_id=peer_id)

    def wait_session(self, sid, *, actor, channel="cli", peer_id=None, timeout=180):
        """Drive successive queued turns within one foreground time budget."""
        scope = dict(actor=actor, channel=channel, peer_id=peer_id)
        end = time.monotonic() + max(0, timeout)
        result = self.session(sid, **scope)
        while result["status"] in ("running", "queued", "waiting") and time.monotonic() < end:
            waiting = result.get("awaiting", {}).get("mission_ids", [])
            mid = waiting[0] if waiting else result["turns"][-1]["mission_id"]
            self.wait(mid, timeout=max(0, end - time.monotonic()), **scope)
            result = self.session(sid, **scope)
            if (
                mid in result.get("awaiting", {}).get("mission_ids", [])
                or result["turns"][-1]["mission_id"] == mid
            ):
                break
        return result

    def manage(self, sid, action, *, actor, expected_revision, channel="cli", peer_id=None):
        scope = _scope(actor, channel, peer_id)
        with self.store.connect(write=True) as db:
            self.store.maintain(db, time.time())
            s = _load(db, sid, scope, _revision(expected_revision))
            if action not in (
                "archive",
                "reopen",
                "remove_workspace",
                "recover",
            ) or action not in _actions(s, _last(db, s)):
                raise MissionError("Åtgärden är inte tillgänglig för den här sessionen.")
            s["revision"] += 1
            if action in ("archive", "reopen"):
                if action == "reopen" and not s["workspace"]:
                    _check_quota(db, scope)
                s["archived"] = action == "archive"
                _save(db, s)
            else:
                if action == "remove_workspace":
                    s["operation"] = "removing"
                self._reserve(db, s)
        if s["operation"]:
            self._workspace_operation(s, scope)
        return self.session(sid, actor=actor, channel=channel, peer_id=peer_id)

    @staticmethod
    def _reserve(db, s):
        if not (
            workspace_allowed(s["actor"])
            and source_authorized(s, require_inference=s["operation"] == "preparing")
        ):
            raise MissionError(_NOT_FOUND)
        count = 1 + len(s["workspace"].get("repositories", {}))
        s.update(lease=secrets.token_hex(16), busy_until=time.time() + 180 * count)
        _save(db, s)

    def _workspace_operation(self, request, scope):
        """Git runs outside SQLite locks. Pending operations survive process termination."""
        from . import workspaces

        sid = request["id"]
        preparing = request["operation"] == "preparing"
        record = request["workspace"]
        row = None
        try:
            if not (
                workspace_allowed(request["actor"])
                and source_authorized(request, require_inference=preparing)
            ):
                raise MissionError(_NOT_FOUND)
            if preparing:
                created = workspaces.create(
                    self.base,
                    sid,
                    start_commit=record["commit"],
                    **(
                        {"companions": record["repositories"]} if record.get("repositories") else {}
                    ),
                )
                if record != created:
                    raise MissionError("Arbetsytan matchar inte den beställda versionen.")
            else:
                workspaces.remove(self.base, sid, record)
            with self.store.connect(write=True) as db:
                s = _load(db, sid, scope)
                if s.get("lease") != request["lease"]:
                    raise MissionError(_STALE)
                s.update(operation=None, busy_until=0)
                s.pop("lease")
                if preparing:
                    row = _enqueue(db, s, s.pop("first_goal"))
                else:
                    s.update(workspace=None, workspace_closed=True, archived=True)
                    _save(db, s)
        except Exception as exc:
            with self.store.connect(write=True) as db:
                s = _load(db, sid, scope)
                if s.get("lease") == request["lease"]:
                    s.update(busy_until=0)
                    s.pop("lease")
                    if not preparing:
                        s["operation"] = None if s["latest"] else "preparing"
                    _save(db, s)
            reason = (
                str(exc) if isinstance(exc, MissionError) else "Kontrollera Git-installationen."
            )
            raise MissionError(f"Arbetsytan för {sid} kunde inte hanteras. {reason}") from None
        if row:
            self._wake(row)
