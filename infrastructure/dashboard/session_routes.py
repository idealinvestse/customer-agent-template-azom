"""Actor-scoped, persistent project sessions in the authenticated dashboard."""

from __future__ import annotations

import re
import secrets

from flask import (
    Blueprint,
    Flask,
    Response,
    abort,
    current_app,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from itsdangerous import BadData, URLSafeTimedSerializer

from auth import _auth_required
from ecom_ops.model_router.local_inference import pool_id, visual_enabled
from ecom_ops.orchestration import GROUPS, MissionError
from ecom_ops.orchestration.project import available_groups
from ecom_ops.orchestration.protocol import MAX_CALLS, clean_goal
from ecom_ops.orchestration.repositories import MAX_EXTRA, aliases
from ecom_ops.orchestration.service import mode, models_enabled
from ecom_ops.orchestration.sessions import SessionService, workspace_allowed
from ecom_ops.orchestration.state import MAX_AGE
from ecom_ops.rbac import AccessDenied
from ecom_ops.runtime_env import env_flag
from mission_routes import _PROJECT_PRESETS, _sites
from support import _dashboard_context, _flash

_bp = Blueprint("agent_sessions", __name__, url_prefix="/ops/sessions")
_ID = re.compile(r"ses-[0-9a-f]{12}")
_MISSION = re.compile(r"mis-[0-9a-f]{12}")
_QUEUE = {"queue", "edit_queue", "prioritize", "unqueue", "resume_queue"}
_ACTIONS = {
    *_QUEUE,
    "answer",
    "apply_code",
    "undo_code",
    "revise_code",
    "code",
    "export",
    "send",
    "fork",
    "archive",
    "reopen",
    "remove_workspace",
    "recover",
}
_ENGINEERING = {"codebase", "verification"}


@_bp.before_request
@_auth_required
def _authorize() -> None:
    g.session_scope = {"actor": g.actor["name"], "channel": "dashboard"}
    try:
        g.session_groups = available_groups(g.actor["name"])
    except (MissionError, AccessDenied):
        abort(403)
    g.agent_service = SessionService()
    g.can_isolate = workspace_allowed(g.actor["name"])
    g.has_local_models = g.actor["name"] == "oscar" and mode() == "mock" and bool(pool_id())


@_bp.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="dashboard-agent-session-v1")


def _ticket(action, target=None, revision=None):
    # Never submit the actor, mode, specialist's assignment or workspace path
    # as editable form fields. A replay retains its original request key.
    return _signer().dumps(
        [g.actor["name"], mode(), action, target, revision, secrets.token_hex(16)]
    )


def _read_ticket(action, target=None):
    raw = request.form.getlist("ticket")
    if len(raw) != 1:
        abort(400)
    try:
        actor, run_mode, name, bound, revision, key = _signer().loads(raw[0], max_age=MAX_AGE)
    except BadData:
        abort(400)
    if actor != g.actor["name"] or run_mode != mode():
        abort(403)
    if action != name or target != bound:
        abort(400)
    return revision, "session-" + key


def _form(*allowed):
    fields = request.form
    if set(fields).difference({"_csrf", "ticket", *allowed}) or any(
        len(fields.getlist(key)) != 1
        for key in fields
        if key not in ("groups", "repositories", "collect")
    ):
        abort(400)
    for key in (
        "auto",
        "team",
        "distinct_authors",
        "interactive",
        "solo",
        "worktree",
        "confirm_drop",
        "apply",
        "allow_commands",
        "record_steps",
        "checkpoint",
        "local_models",
    ):
        if key in fields and fields[key] != "1":
            abort(400)
    return fields


def _specialists(service, mission_id):
    if not mission_id:
        return []
    if not _MISSION.fullmatch(mission_id):
        abort(404)
    try:
        mission = service.get(mission_id, **g.session_scope)
    except MissionError:
        abort(404)
    if not mission.get("project") or not mission.get("team"):
        abort(404)
    return [
        dict(
            task,
            requires_worktree=bool(
                mission.get("has_workspace") and _ENGINEERING.intersection(task["assigned"])
            ),
        )
        for task in mission["tasks"]
        if task.get("role") == "specialist" and not task.get("respondent_id")
    ]


@_bp.get("")
def index():
    service = g.agent_service
    mission_id = request.args.get("mission") or None
    specialists = _specialists(service, mission_id)
    groups = g.session_groups
    sites = {} if mission_id else _sites()
    can_isolate = g.can_isolate and (
        not mission_id or any(_ENGINEERING.intersection(t["assigned"]) for t in specialists)
    )
    return render_template(
        "agent_sessions.html",
        **_dashboard_context(
            sessions=service.sessions(**g.session_scope),
            mission_id=mission_id,
            specialists=specialists,
            groups={**groups, **GROUPS, "bridge": "Brygga"} if mission_id else groups,
            sites=sites,
            site_groups=GROUPS if sites else {},
            presets={
                label: " ".join(keys)
                for label, keys in _PROJECT_PRESETS.items()
                if set(keys).issubset(groups)
            },
            ticket=_ticket("start", mission_id),
            can_isolate=can_isolate,
            repositories=aliases() if can_isolate and not mission_id else [],
            max_repositories=MAX_EXTRA,
            has_local_models=g.has_local_models,
            enabled=models_enabled(),
            mock=mode() == "mock",
            call_limit=MAX_CALLS,
        ),
    )


@_bp.post("/start")
def start():
    service = g.agent_service
    source = request.form.get("mission_id") or None
    _, key = _read_ticket("start", source)
    if source:
        form = _form(
            "mission_id", "agent_id", "goal", "worktree", "solo", "local_models", "interactive"
        )
        agents = {t["id"]: t["assigned"] for t in _specialists(service, source)}
        agent_id = form.get("agent_id")
        if agent_id not in agents:
            abort(400)
        selected = agents[agent_id]
        options = dict(mission_id=source, agent_id=agent_id)
    else:
        form = _form(
            "site_id",
            "groups",
            "team",
            "auto",
            "goal",
            "worktree",
            "solo",
            "local_models",
            "interactive",
            "repositories",
        )
        site = form.get("site_id") or None
        if site and site not in _sites():
            abort(400)
        selected = form.getlist("groups")
        allowed = {**g.session_groups, **(GROUPS if site else {})}
        if (
            ("auto" in form and selected)
            or ("auto" not in form and not selected)
            or len(selected) != len(set(selected))
            or not set(selected).issubset(allowed)
        ):
            abort(400)
        options = dict(groups=selected or None, site_id=site)
        if "repositories" in form:
            if not g.can_isolate:
                abort(403)
            options["repositories"] = form.getlist("repositories")
    if "local_models" in form:
        if not g.has_local_models:
            abort(403)
        options["local_models"] = True
    if "solo" in form:
        options["solo"] = True
    if "interactive" in form:
        options["interactive"] = True
    worktree = "worktree" in form
    if worktree and not g.can_isolate:
        abort(403)
    try:
        if worktree and not _ENGINEERING.intersection(selected):
            raise MissionError("Välj kodbas eller tester för en separat Git-arbetsyta.")
        thread = service.create_session(
            **g.session_scope,
            **options,
            worktree=worktree,
            goal=clean_goal(form.get("goal")),
            idempotency_key=key,
        )
    except MissionError as exc:
        _flash(str(exc), "warn")
        return redirect(url_for("agent_sessions.index", mission=source), code=303)
    return redirect(url_for("agent_sessions.detail", session_id=thread["id"]), code=303)


def _session(service, session_id):
    if not _ID.fullmatch(session_id):
        abort(404)
    try:
        return service.session(session_id, **g.session_scope)
    except MissionError:
        abort(404)


@_bp.get("/<session_id>")
def detail(session_id):
    thread = _session(g.agent_service, session_id)
    values = dict(
        thread=thread,
        has_local_models=g.has_local_models,
        has_visual=g.has_local_models and visual_enabled(),
        area_labels={**g.session_groups, **GROUPS},
        tickets={
            action: _ticket(action, session_id, thread["revision"])
            for action in thread["available_actions"]
            if action in _ACTIONS and action not in ("apply_code", "undo_code", "answer")
        },
        question_tickets={
            q["id"]: _ticket("answer", session_id + "/" + q["id"], thread["revision"])
            for q in (
                thread["turns"][-1].get("questions", [])
                if "answer" in thread["available_actions"]
                else []
            )
            if q["open"]
        },
        enabled=models_enabled(),
        call_limit=MAX_CALLS,
        worker_disabled=env_flag("AZOM_DISABLE_BACKGROUND_WORKERS", default=False),
    )
    if request.args.get("progress") == "1":
        return render_template("_agent_session_progress.html", **values)
    return render_template("agent_session.html", **_dashboard_context(**values))


@_bp.post("/<session_id>/files")
def files(session_id):
    if not g.can_isolate or not _ID.fullmatch(session_id):
        abort(404)
    revision, _ = _read_ticket("code", session_id)
    form = _form("query", "offset")
    offset = form.get("offset", "0")
    if not re.fullmatch(r"[0-9]{1,5}", offset):
        abort(400)
    try:
        return g.agent_service.files(
            session_id,
            **g.session_scope,
            expected_revision=revision,
            query=form.get("query", ""),
            offset=int(offset),
        )
    except MissionError as exc:
        return {"error": str(exc)}, 409


@_bp.get("/<session_id>/diff")
def diff(session_id):
    thread = _session(g.agent_service, session_id)
    try:
        proposal = g.agent_service.review_code(
            session_id,
            **g.session_scope,
            expected_revision=thread["revision"],
            saved=request.args.get("saved") == "1",
        )
    except MissionError as exc:
        _flash(str(exc), "warn")
        return redirect(url_for("agent_sessions.detail", session_id=session_id), code=303)
    for patch in proposal["patches"]:
        old, new = patch["old"], patch["new"]
        i = j = 0
        while i < min(len(old), len(new)) and old[i] == new[i]:
            i += 1
        while i + j < min(len(old), len(new)) and old[-j - 1] == new[-j - 1]:
            j += 1
        patch.update(start=i, end=j)
    return render_template(
        "code_review.html",
        **_dashboard_context(
            proposal=proposal,
            ticket=_ticket(
                "undo_code" if proposal["saved"] else "apply_code", session_id, proposal["revision"]
            ),
            revision_ticket=_ticket("revise_code", session_id, proposal["revision"])
            if not proposal["saved"] and "code" in thread["available_actions"]
            else None,
        ),
    )


@_bp.get("/images/<mission_id>/<slot>.png")
def image(mission_id, slot):
    if not _MISSION.fullmatch(mission_id) or not re.fullmatch(
        r"[0-4]-(390|1280)(?:-diff|-step-[0-6])?", slot
    ):
        abort(404)
    try:
        data = g.agent_service.image(mission_id, slot, **g.session_scope)
    except MissionError:
        abort(404)
    return Response(
        data,
        mimetype="image/png",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@_bp.post("/<session_id>/<action>")
def control(session_id, action):
    if action not in _ACTIONS or not _ID.fullmatch(session_id):
        abort(404)
    target = session_id
    if action == "answer":
        question_id = request.form.get("question_id", "")
        if not re.fullmatch("ask-[a-f0-9]{12}", question_id):
            abort(400)
        target += "/" + question_id
    revision, key = _read_ticket(action, target)
    service = g.agent_service
    _session(service, session_id)
    try:
        if action == "answer":
            form = _form("question_id", "text")
            service.answer(
                session_id,
                **g.session_scope,
                expected_revision=revision,
                idempotency_key=key,
                question_id=form["question_id"],
                text=form.get("text"),
            )
        elif action in _QUEUE:
            names = []
            if action in ("queue", "edit_queue"):
                names.append("goal")
            if action not in ("queue", "resume_queue"):
                names.append("message_id")
            form = _form(*names)
            service.queue_message(
                session_id,
                action,
                **g.session_scope,
                expected_revision=revision,
                idempotency_key=key,
                goal=form.get("goal"),
                message_id=form.get("message_id"),
            )
        elif action == "undo_code":
            form = _form("sha256")
            service.undo_code(
                session_id, **g.session_scope, expected_revision=revision, sha256=form.get("sha256")
            )
            _flash("Kodändringen har ångrats i arbetsytan.", "ok")
        elif action == "apply_code":
            form = _form("sha256", "checkpoint")
            service.apply_code(
                session_id,
                **g.session_scope,
                expected_revision=revision,
                sha256=form.get("sha256"),
                checkpoint="checkpoint" in form,
            )
            _flash("Den granskade ändringen sparades i arbetsytan.", "ok")
        elif action == "revise_code":
            if not g.can_isolate:
                abort(403)
            form = _form("goal", "path", "line", "sha256")
            line = form.get("line", "")
            if not re.fullmatch(r"[1-9][0-9]{0,5}", line):
                abort(400)
            service.revise_code(
                session_id,
                **g.session_scope,
                expected_revision=revision,
                idempotency_key=key,
                goal=form.get("goal"),
                path=form.get("path"),
                line=int(line),
                sha256=form.get("sha256"),
            )
            _flash("Rättningen har köats för en ny förhandsvisning.", "ok")
        elif action == "code":
            from ecom_ops.orchestration.coding import parse_commands

            if not g.can_isolate:
                abort(403)
            form = _form(
                "goal",
                "write",
                "read",
                "edit_under",
                "read_under",
                "git_state",
                "commands",
                "page",
                "app",
                "steps",
                "max_change_percent",
                "record_steps",
                "visual_check",
                "local_models",
                "checkpoint",
                "apply",
                "allow_commands",
                "team",
                "authors",
                "distinct_authors",
            )

            authors = form.get("authors", "")
            if authors not in ("", "1", "2", "3"):
                abort(400)
            limit = form.get("max_change_percent", "").strip()
            if limit and not re.fullmatch(r"[0-9]{1,3}", limit):
                abort(400)

            def lines(field):
                return [p.strip() for p in form.get(field, "").splitlines() if p.strip()]

            service.code(
                session_id,
                **g.session_scope,
                expected_revision=revision,
                idempotency_key=key,
                goal=form.get("goal"),
                git_state=form.get("git_state") or None,
                write=lines("write"),
                read=lines("read"),
                edit_under=lines("edit_under"),
                read_under=lines("read_under"),
                commands=parse_commands(lines("commands")),
                page=form.get("page", "").strip() or None,
                app=form.get("app", "").strip() or None,
                steps=lines("steps"),
                record_steps="record_steps" in form,
                visual_check=form.get("visual_check", "").strip() or None,
                local_models="local_models" in form,
                checkpoint="checkpoint" in form,
                max_change_percent=int(limit) if limit else None,
                apply="apply" in form,
                allow_commands="allow_commands" in form,
                team="team" in form,
                authors=int(authors) if authors else None,
                distinct_authors="distinct_authors" in form,
            )
        elif action == "export":
            value = _form("version").get("version", "")
            if not re.fullmatch("[1-9][0-9]?", value) or not g.can_isolate:
                abort(400)
            name = service.export(
                session_id, **g.session_scope, expected_revision=revision, version=int(value)
            )
            _flash("Förslaget sparades i arbetsytan som " + name, "ok")
        elif action in ("send", "fork"):
            form = _form("goal", "collect") if action == "send" else _form("goal")
            run = service.send if action == "send" else service.fork_session
            result = run(
                session_id,
                **g.session_scope,
                expected_revision=revision,
                goal=clean_goal(form.get("goal")),
                idempotency_key=key,
                **({"collect": form.getlist("collect")} if "collect" in form else {}),
            )
            session_id = result["id"]
        else:
            if action == "remove_workspace":
                if _form("confirm_drop").get("confirm_drop") != "1":
                    abort(400)
            else:
                _form()
            service.manage(session_id, action, **g.session_scope, expected_revision=revision)
    except MissionError as exc:
        _flash(str(exc), "warn")
    return redirect(url_for("agent_sessions.detail", session_id=session_id), code=303)


def register_session_routes(app: Flask) -> None:
    app.register_blueprint(_bp)
