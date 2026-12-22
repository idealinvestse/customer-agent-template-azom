"""Authenticated, actor-scoped dashboard for parallel read-only missions."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from difflib import SequenceMatcher

import yaml
from flask import (
    Blueprint,
    Flask,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from itsdangerous import BadData, SignatureExpired, URLSafeTimedSerializer

from auth import _auth_required
from ecom_ops.orchestration import GROUPS, MissionError, MissionService
from ecom_ops.orchestration import artifact_review as reviews
from ecom_ops.orchestration.project import available_groups
from ecom_ops.orchestration.protocol import MAX_CALLS, clean_goal
from ecom_ops.orchestration.service import enabled, models_enabled
from ecom_ops.orchestration.state import MAX_AGE
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.registry import load_sites
from support import _dashboard_context, _data_dir, _flash

_log = logging.getLogger("azom.dashboard.missions")
_bp = Blueprint("missions", __name__, url_prefix="/ops/missions")
_ID = re.compile(r"mis-[a-f0-9]{12}")
_PROJECT_PRESETS = {
    "Kundflöde": ("support", "orders", "mail"),
    "Marknad": ("marketing", "research", "catalog", "seo"),
    "Webbutveckling": ("development", "localization", "seo"),
    "Kod och tester": ("codebase", "verification"),
    "Drift": ("runtime", "channels", "models", "safety"),
}
_ACTIONS = frozenset({"pause", "resume", "cancel", "retry", "add", "steer", "revise", "fork"})


@_bp.before_request
@_auth_required
def _authorize() -> None:
    try:
        require_permission(resolve_actor(g.actor["name"]), Permission.READ)
    except AccessDenied:
        abort(403)


@_bp.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _sites() -> dict[str, str]:
    if not resolve_actor(g.actor["name"]).has(Permission.WP_OPS_READ):
        return {}
    # Avoid fetching any health data or reading credential bindings to populate the picker.
    try:
        sites = load_sites(data_dir=_data_dir(), apply_overlay=False)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _log.warning("Mission site registry unavailable (%s)", type(exc).__name__)
        return {}
    return {site.id: site.display_name for site in sites}


def _selected_groups(allowed: dict[str, str]) -> list[str]:
    groups = request.form.getlist("groups")
    if not groups or len(groups) != len(set(groups)) or not set(groups).issubset(allowed):
        abort(400)
    return groups


def _selection_signer() -> URLSafeTimedSerializer:
    # A resubmitted preview must keep its original actor, target, mode and request key.
    return URLSafeTimedSerializer(current_app.secret_key, salt="dashboard-mission-preview-v1")


def _signed_selection() -> dict:
    if len(request.form.getlist("selection")) != 1:
        abort(400)
    try:
        selected = _selection_signer().loads(request.form.get("selection", ""), max_age=MAX_AGE)
    except SignatureExpired:
        raise MissionError("Planen är för gammal. Granska en ny plan.") from None
    except BadData:
        abort(400)
    if g.actor["name"] != selected["actor"]:
        abort(403)
    site = selected["site"]
    project = selected.get("project", False)
    if selected["mock"] != is_mock_mode() or ((site or not project) and site not in _sites()):
        raise MissionError("Driftläget eller webbplatsen har ändrats. Granska en ny plan.")
    if (
        project
        and selected["groups"]
        and not set(selected["groups"]).issubset(available_groups(g.actor["name"], site))
    ):
        raise MissionError("De valda områdena är inte längre tillgängliga. Granska en ny plan.")
    return selected


def _goal() -> str:
    # The service enforces privacy rules before the goal enters a signed plan.
    values = request.form.getlist("goal")
    if len(values) != 1:
        raise MissionError("Ange ett mål på 3–240 tecken.")
    return values[0]


@_bp.get("")
def index():
    team = request.args.get("team") == "1"
    groups = None if team and request.args.get("auto") == "1" else request.args.getlist("groups")
    return _workspace(
        request.args.get("site"), groups, team=team, project=request.args.get("project") == "1"
    )


def _edit_redirect(site, groups, team, project):
    return redirect(
        url_for(
            "missions.index",
            site=site,
            groups=groups,
            project=1 if project else None,
            team=1 if team else None,
            auto=1 if groups is None else None,
        ),
        code=303,
    )


def _workspace(site, groups, *, team=False, goal="", project=False):
    sites = _sites()
    if site not in sites:
        site = next(iter(sites)) if not project and len(sites) == 1 else None
    areas = available_groups(g.actor["name"], site) if project else GROUPS
    # Keep optional site checks unselected until the operator explicitly opts in.
    project_areas = (
        {key: label for key, label in areas.items() if key not in GROUPS} if project else {}
    )
    selected = (
        groups if groups and set(groups).issubset(areas) else (project_areas if project else GROUPS)
    )
    return render_template(
        "missions.html",
        **_dashboard_context(
            sites=sites,
            site=site,
            groups=project_areas if project else GROUPS,
            site_groups=GROUPS if project and sites else {},
            selected_groups=selected,
            presets={
                label: " ".join(keys)
                for label, keys in _PROJECT_PRESETS.items()
                if set(keys).issubset(project_areas)
            },
            project=project,
            mock=is_mock_mode(),
            team=team,
            auto=groups is None,
            goal=goal,
            missions=MissionService().list(actor=g.actor["name"], channel="dashboard", limit=20),
        ),
    )


@_bp.post("/plan")
def plan():
    if "selection" in request.form:
        # Edit a preview by POST so that the goal never enters a URL or access log.
        try:
            selected = _signed_selection()
        except MissionError as exc:
            _flash(str(exc), "warn")
            return redirect(url_for("missions.index"), code=303)
        return _workspace(
            selected["site"],
            selected["groups"],
            team=selected.get("team", False),
            project=selected.get("project", False),
            goal=selected.get("goal", ""),
        )
    actor = g.actor["name"]
    if (
        request.form.getlist("project") not in ([], ["0"], ["1"])
        or len(request.form.getlist("site_id")) > 1
    ):
        abort(400)
    project = request.form.get("project") == "1"
    site = request.form.get("site_id") or None
    sites = _sites() if site else {}
    if (site or not project) and site not in sites:
        abort(400)
    if request.form.getlist("team") not in ([], ["0"], ["1"]):
        abort(400)
    team = request.form.get("team") == "1"
    if request.form.getlist("auto") not in ([], ["1"]) or ("auto" in request.form and not team):
        abort(400)
    areas = available_groups(actor, site) if project else GROUPS
    groups = None if "auto" in request.form else _selected_groups(areas)
    try:
        options = {"team": True, "goal": _goal()} if team else {}
        preview = MissionService().plan(
            site, actor=actor, groups=groups, project=project, **options
        )
    except MissionError as exc:
        _flash(str(exc), "error")
        return _edit_redirect(site, groups, team, project)
    mock = preview["mode"] == "mock"
    selection = _selection_signer().dumps(
        {
            "actor": actor,
            "site": site,
            "project": project,
            "groups": groups,
            "team": team,
            "goal": preview["goal"] if team else "",
            "mock": mock,
            "key": secrets.token_hex(16),
            "plan_digest": preview["plan_digest"],
        }
    )
    return render_template(
        "mission_plan.html",
        **_dashboard_context(
            preview=preview,
            selection=selection,
            site_label=sites[site] if site else "Hela projektet",
            groups=areas,
            mock=mock,
            call_limit=MAX_CALLS,
            can_start=enabled() and (not team or models_enabled()),
        ),
    )


@_bp.post("/start")
def start():
    try:
        selected = _signed_selection()
    except MissionError as exc:
        _flash(str(exc), "warn")
        return redirect(url_for("missions.index"), code=303)
    actor = g.actor["name"]
    team = selected.get("team", False)
    project = selected.get("project", False)
    try:
        if team and not models_enabled():
            raise MissionError("Teamkörning är avstängd. Kontakta Oscar för att aktivera den.")
        mission = MissionService().start(
            selected["site"],
            actor=actor,
            project=project,
            groups=selected["groups"],
            channel="dashboard",
            idempotency_key=selected["key"],
            expected_plan_digest=selected["plan_digest"],
            **({"team": True, "goal": selected["goal"]} if team else {}),
        )
    except MissionError as exc:
        _flash(str(exc), "error")
        return _edit_redirect(selected["site"], selected["groups"], team, project)
    return redirect(url_for("missions.detail", mission_id=mission["id"]), code=303)


def _workspaces(mission):
    """Offer known review pages only for evidence the operator could actually read."""
    completed = {
        t["id"] for t in mission["tasks"] if t["status"] == "succeeded" and not t.get("role")
    }
    pages = [
        ({"support", "orders"}, "Ärenden", "cases_list"),
        ({"marketing"}, "Marknadsföring", "marketing_home"),
        ({"research"}, "Research", "research.research_hub"),
        ({"seo"}, "SEO", "seo.seo_hub"),
        ({"store", "catalog"}, "Butiksanalys", "shop_intel.shop_intel_index"),
        (set(GROUPS) | {"development", "localization"}, "Webbplatser", "wp_sites"),
    ]
    links = [(label, url_for(endpoint)) for keys, label, endpoint in pages if completed & keys]
    if completed & {"runtime", "channels", "models", "safety"} and resolve_actor(
        g.actor["name"]
    ).has(Permission.ADMIN):
        links.append(("Driftstatus", "/ops/runtime"))
    return links


@_bp.get("/<mission_id>")
def detail(mission_id: str):
    if not _ID.fullmatch(mission_id):
        abort(404)
    try:
        mission = MissionService().get(mission_id, actor=g.actor["name"], channel="dashboard")
    except MissionError:
        abort(404)
    if "artifact" in request.args:
        raw = request.args.getlist("artifact")
        if len(raw) != 1 or not re.fullmatch(r"[1-9]\d?", raw[0]):
            abort(400)
        artifact = next(
            (a for a in mission.get("artifacts", []) if a["version"] == int(raw[0])), None
        )
        if artifact is None:
            abort(404)
        response = jsonify(
            mission_id=mission_id,
            mode=mission["mode"],
            site_id=mission["site_id"],
            artifact=artifact,
            simulation=mission["collaboration"]["simulation"],
        )
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{mission_id}-v{raw[0]}.json"'
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    synthesis = next(
        (
            step
            for step in reversed(mission["tasks"])
            if step.get("role") == "synthesizer" and step["status"] == "succeeded"
        ),
        {},
    )
    context = {
        "mission": mission,
        "max_calls": MAX_CALLS,
        # A new visit may create another variant, but a resubmitted form must
        # never consume a second budget or enqueue a second mission.
        "fork_key": secrets.token_hex(16) if "fork" in mission["available_actions"] else None,
        "workspaces": _workspaces(mission) if mission.get("project") else [],
        "references": synthesis.get("evidence", []),
        # Form resubmission must never consume another attempt after a quick failure.
        "revision": hashlib.sha256(json.dumps(mission, sort_keys=True).encode()).hexdigest(),
        "available": {}
        if mission.get("project")
        else {key: label for key, label in GROUPS.items() if key not in mission["groups"]},
        "worker_disabled": env_flag("AZOM_DISABLE_BACKGROUND_WORKERS", default=False),
        "team_disabled": mission.get("team") and not models_enabled(),
    }
    if request.args.get("progress") == "1":
        return render_template("_mission_progress.html", **context)
    return render_template("mission_detail.html", **_dashboard_context(**context))


def _diff_fields(before, after):
    """Keep the original whitespace and let Jinja escape each text span."""
    rows = []
    for field, label in reviews.FIELDS.items():
        old, new = (
            re.findall(r"\s+|\w+|[^\w\s]+", (item or {}).get(field, "")) for item in (before, after)
        )
        left, right = [], []
        for operation, a, b, c, d in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if a < b:
                left.append(("".join(old[a:b]), operation != "equal"))
            if c < d:
                right.append(("".join(new[c:d]), operation != "equal"))
        rows.append(dict(field=field, label=label, left=left, right=right))
    return rows


def _comparison(mission, artifact, previous, discussion):
    old = {i["area"]: i for i in previous["items"]} if previous else {}
    new = {i["area"]: i for i in artifact["items"]}
    labels = {t["id"]: t["label"] for t in mission["scope"]}
    rows = []
    for area in dict.fromkeys([*new, *old]):
        before, after = old.get(area), new.get(area)
        fields = _diff_fields(before, after)
        status = ""
        if previous:
            if not before:
                status = "Tillkommit"
            elif not after:
                status = "Utgått"
            else:
                status = "Ändrat" if any(r["left"] != r["right"] for r in fields) else "Oförändrat"
        rows.append(
            dict(
                area=area,
                label=labels.get(area, area),
                item=after,
                fields=fields,
                status=status,
                threads=[
                    t for t in discussion["threads"] if after and t["agent_id"] == after["agent_id"]
                ],
            )
        )
    return rows


def _baseline(service, mission, version):
    candidates = [a for a in mission["artifacts"] if a["version"] < version]
    if "compare" in request.args:
        values = request.args.getlist("compare")
        if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]?", values[0]):
            abort(400)
        for candidate in candidates:
            if candidate["version"] == int(values[0]):
                return candidate
        abort(400)
    if candidates:
        return candidates[-1]
    if mission.get("origin"):
        try:
            return service.artifact(
                mission["origin"]["mission_id"],
                actor=g.actor["name"],
                channel="dashboard",
                version=mission["origin"]["version"],
            )
        except MissionError:
            # A fork can outlive its source or lose access to that mission.
            return None
    return None


@_bp.get("/<mission_id>/review/<int:version>")
def review_artifact(mission_id: str, version: int):
    if not _ID.fullmatch(mission_id):
        abort(404)
    service = MissionService()
    scope = dict(actor=g.actor["name"], channel="dashboard")
    try:
        mission = service.get(mission_id, **scope)
        discussion = reviews.review(service, mission_id, version=version, **scope)
    except MissionError:
        abort(404)
    artifact = next((a for a in mission["artifacts"] if a["version"] == version), None)
    if not artifact:
        abort(404)
    previous = _baseline(service, mission, version)
    return render_template(
        "mission_artifact_review.html",
        **_dashboard_context(
            mission=mission,
            artifact=artifact,
            previous=previous,
            discussion=discussion,
            comparison=_comparison(mission, artifact, previous, discussion),
            fields=reviews.FIELDS,
            max_text=reviews.MAX_TEXT,
        ),
    )


@_bp.post("/<mission_id>/review/<int:version>/<action>")
def change_review(mission_id: str, version: int, action: str):
    inputs = {
        "comment": {"agent_id", "field", "text", "start", "end"},
        "reply": {"thread_id", "text"},
        "resolve": {"thread_id"},
        "reopen": {"thread_id"},
        "revise": {"thread_id", "message_id"},
    }
    if not _ID.fullmatch(mission_id) or action not in inputs:
        abort(404)
    scope = dict(actor=g.actor["name"], channel="dashboard")
    service = MissionService()
    try:
        reviews.review(service, mission_id, version=version, **scope)
    except MissionError:
        abort(404)
    allowed = inputs[action] | {"generation", "_csrf"}
    if set(request.form) - allowed or any(len(request.form.getlist(k)) != 1 for k in request.form):
        abort(400)
    values = {k: request.form.get(k) for k in allowed - {"_csrf"}}
    for key in ("generation", "start", "end"):
        if key not in values:
            continue
        if key != "generation" and not values[key]:
            values[key] = None
        elif not re.fullmatch(r"[0-9]{1,9}", values[key] or ""):
            abort(400)
        else:
            values[key] = int(values[key])
    target = url_for("missions.review_artifact", mission_id=mission_id, version=version)
    try:
        updated = reviews.update(service, mission_id, action, version=version, **scope, **values)
    except MissionError as exc:
        _flash(str(exc), "error")
        return redirect(target, code=303)
    if action == "revise":
        _flash("Återkopplingen har lämnats till specialisten för ny granskning.", "success")
        return redirect(url_for("missions.detail", mission_id=mission_id), code=303)
    thread_id = values.get("thread_id") or updated["threads"][-1]["id"]
    return redirect(f"{target}#thread-{thread_id}", code=303)


@_bp.post("/<mission_id>/<action>")
def control(mission_id: str, action: str):
    if not _ID.fullmatch(mission_id) or action not in _ACTIONS:
        abort(404)
    service = MissionService()
    actor = g.actor["name"]
    try:
        mission = service.get(mission_id, actor=actor, channel="dashboard")
    except MissionError:
        abort(404)
    try:
        if action == "add" and mission.get("project"):
            abort(400)
        extra = {"groups": _selected_groups(GROUPS)} if action == "add" else {}
        if action in ("revise", "fork"):
            versions = request.form.getlist("version")
            if (
                not mission.get("project")
                or not mission.get("team")
                or len(versions) != 1
                or not re.fullmatch(r"[1-9][0-9]{0,5}", versions[0])
            ):
                abort(400)
            version = int(versions[0])
        if action == "fork":
            keys = request.form.getlist("request_key")
            if len(keys) != 1 or not re.fullmatch(r"[0-9a-f]{32}-fork", keys[0]):
                abort(400)
            variant = service.fork(
                mission_id,
                actor=actor,
                channel="dashboard",
                goal=clean_goal(_goal()),
                expected_version=version,
                idempotency_key=keys[0],
            )
            return redirect(url_for("missions.detail", mission_id=variant["id"]), code=303)
        if action == "revise":
            agents = request.form.getlist("agent_id")
            if len(agents) != 1:
                abort(400)
            # Replay of an already accepted form goes to the idempotency layer.
            # The service rechecks the target and current version under the write lock.
            if not any(
                item["agent_id"] == agents[0]
                for artifact in mission.get("artifacts", [])
                if artifact["version"] == version
                for item in artifact["items"]
            ):
                abort(400)
            extra = {
                "goal": clean_goal(_goal()),
                "agent_id": agents[0],
                "expected_version": version,
            }
        if action == "steer":
            extra = {"goal": _goal()}
        service.control(
            mission_id,
            action,
            actor=actor,
            channel="dashboard",
            idempotency_key=request.form.get("request_key"),
            **extra,
        )
    except MissionError as exc:
        _flash(str(exc), "error")
    return redirect(url_for("missions.detail", mission_id=mission_id), code=303)


# Use only the dashboard section. Query strings, record IDs and free text
# must never become part of a proposed team goal or be copied to another view.
_SHORTCUTS = {
    "cases": ("support", "orders", "mail"),
    "marketing": ("marketing", "research", "catalog"),
    "shop-intel": ("catalog", "seo"),
    "research": ("research", "marketing"),
    "seo": ("seo", "catalog", "localization"),
    "wp": ("development", "localization", "seo"),
    "ops": ("runtime", "channels", "models", "safety"),
    "oscar": ("codebase", "verification", "models"),
}


def _team_shortcut():
    actor = getattr(g, "actor", None)
    if not actor or request.blueprint == "missions":
        return {}
    areas = _SHORTCUTS.get(request.path.strip("/").partition("/")[0])
    if not areas:
        return {}
    try:
        allowed = available_groups(actor["name"])
    except (KeyError, MissionError):
        return {}
    selected = [key for key in areas if key in allowed]
    if not selected:
        return {}
    return {"project_shortcut": url_for("missions.index", project=1, team=1, groups=selected)}


def register_mission_routes(app: Flask) -> None:
    app.register_blueprint(_bp)
    app.context_processor(_team_shortcut)
