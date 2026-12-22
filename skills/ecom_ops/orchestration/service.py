"""Actor-scoped, channel-aware coordination of read-only shop reviews."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path

import yaml

from ecom_ops.rbac import Permission, require_permission, resolve_actor
from ecom_ops.read_scheduler import check_read_owner
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode

from . import project as projects
from . import specialists
from . import team as teams
from .protocol import clean_goal
from .specialists import GROUPS
from .state import (
    ACTIVE,
    MAX_AGE,
    MissionError,
    apply_control,
    event,
    reconcile_plan,
    report,
    settle,
)
from .store import Store


def mode() -> str:
    return "mock" if is_mock_mode() else "live"


def enabled() -> bool:
    return is_mock_mode() or os.environ.get("AZOM_MISSIONS_LIVE_ENABLED", "").strip() == "1"


def models_enabled() -> bool:
    """Live agent calls need a separate process-only opt-in in addition to live reads."""
    return is_mock_mode() or (
        os.environ.get("AZOM_USE_MOCK") == "0"
        and os.environ.get("AZOM_MISSIONS_LIVE_ENABLED") == "1"
        and os.environ.get("AZOM_MISSION_MODELS_ENABLED") == "1"
    )


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _actor(actor):
    if not isinstance(actor, str) or not actor.strip():
        raise MissionError("Behörighet saknas.")
    try:
        resolved = resolve_actor(actor)
        require_permission(resolved, Permission.READ)
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        raise MissionError("Behörighet saknas.") from None
    return resolved.name


def _peer_ok(channel, peer, actor):
    from ecom_ops.bot.actors import channel_peer_allowed, resolve_channel_actor

    try:
        return (
            bool(peer)
            and channel_peer_allowed(channel, peer)
            and resolve_channel_actor(channel, peer) == actor
        )
    except Exception:
        return False


def _scope(actor, channel, peer_id):
    actor = _actor(actor)
    if channel in ("telegram", "messenger"):
        peer = str(peer_id or "")
        if not _peer_ok(channel, peer, actor):
            raise MissionError("Kontrollera kanalens behörigheter.")
        owner = _digest(channel, peer)
    elif channel in ("dashboard", "cli") and peer_id is None:
        owner = None
    else:
        raise MissionError("Ogiltig kanal.")
    return {"actor": actor, "mode": mode(), "owner": owner}


def local_models(actor, channel):
    from ecom_ops.model_router.local_inference import pool_id

    identity = pool_id()
    if actor != "oscar" or channel not in ("dashboard", "cli") or not identity or mode() != "mock":
        raise MissionError(
            "Lokala modeller kräver Oscar, testläge och lokalt konfigurerade modellsocklar."
        )
    return identity


def source_authorized(row, *, require_inference=True) -> bool:
    """Check current mapping without saving a raw channel ID in the mission store."""
    if row["mode"] != mode() or not enabled() or (row.get("team") and not models_enabled()):
        return False
    if require_inference and row.get("_local_pool"):
        try:
            if row["_local_pool"] != local_models(row["actor"], row["channel"]):
                return False
        except MissionError:
            return False
    if row.get("_coding"):
        from .store import coding_enabled

        if not row.get("_workspace") or not coding_enabled(row["mode"]):
            return False
    if row.get("_workspace") or row.get("workspace"):
        from .repositories import matches
        from .sessions import workspace_allowed

        if not workspace_allowed(row["actor"]) or not matches(
            row.get("_workspace") or row["workspace"]
        ):
            return False
    if row.get("project") and not projects.authorized(row):
        return False
    channel, actor = row["channel"], row["actor"]
    if channel in ("dashboard", "cli"):
        return True
    if channel not in ("telegram", "messenger"):
        return False
    from ecom_ops.bot.actors import effective_telegram_allowlist, parse_actor_map

    peers = set(parse_actor_map(channel))
    if channel == "telegram":
        peers.update(effective_telegram_allowlist())
    else:
        peers.update(
            p.strip() for p in os.getenv("MESSENGER_ALLOWED_PSIDS", "").split(",") if p.strip()
        )
    if not peers and is_mock_mode():
        return _peer_ok(channel, "mock", actor)
    return any(_digest(channel, p) == row["owner"] and _peer_ok(channel, p, actor) for p in peers)


def _groups(groups):
    if groups is None:
        return list(GROUPS)
    if (
        not isinstance(groups, (tuple, list))
        or not groups
        or any(not isinstance(g, str) or g not in GROUPS for g in groups)
    ):
        raise MissionError("Välj minst ett giltigt område.")
    return [g for g in GROUPS if g in groups]


def _key(scope, channel, key):
    if key is None:
        return None
    if not isinstance(key, str) or not 1 <= len(key) <= 256:
        raise MissionError("Ogiltigt anrops-id.")
    return _digest(scope, channel, key)


def _validate(site_id, actor):
    try:
        return specialists.validate_site(site_id, actor)
    except (ValueError, PermissionError):
        raise MissionError("Kontrollera sajtens id och din läsbehörighet.") from None


def _visible(row):
    if row.get("project"):
        return projects.authorized(row)
    return resolve_actor(row["actor"]).has(Permission.WP_OPS_READ)


def _report(row, db=None):
    if not _visible(row):
        raise MissionError("Behörighet eller uppdrag har ändrats.")
    result = report(row)
    if db is not None and row.get("session_id"):
        from .sessions import current_session_run

        if not current_session_run(db, row):
            result.update(available_actions=[], revision_targets=[])
    return result


def _target(row):
    if row.get("project"):
        return projects.plan(
            row["site_id"], row["actor"], row["groups"], include_bridge=not row.get("_omit_bridge")
        )[2]
    return _validate(row["site_id"], row["actor"])


def _check_execution(team=False):
    if not enabled():
        raise MissionError("Driftläget för uppdrag är avstängt. Kontakta Oscar.")
    if team and not models_enabled():
        raise MissionError("Modellteam är avstängda i drift. Kontakta Oscar.")


class MissionService:
    def __init__(self, data_dir: Path | str | None = None, *, background: bool = True):
        self.base = data_dir_path(Path(data_dir) if data_dir else None).resolve()
        self.background = background
        self._store = None

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.base)
        return self._store

    def _wake(self, row):
        if self.background and row["status"] in ACTIVE:
            from .worker import start_workers

            start_workers(self.base)
        return _report(row)

    @staticmethod
    def plan(site_id=None, *, actor, groups=None, team=False, goal=None, project=False):
        actor = _actor(actor)
        if type(project) is not bool:
            raise MissionError("Ogiltigt projektläge.")
        extra = {"project": True} if project else {}
        if project:
            selected, tasks, target = projects.plan(site_id, actor, groups)
        else:
            target = _validate(site_id, actor)
            selected = _groups(groups)
            tasks = specialists.plan(tuple(selected))
        if team is True:
            clean = clean_goal(goal)
            required = [t["id"] for t in tasks] if groups is not None else []
            agent = teams.planner(clean)
            return {
                **extra,
                "site_id": site_id,
                "groups": selected,
                "mode": mode(),
                "scope": tasks,
                "team": True,
                "goal": clean,
                "tasks": [{k: v for k, v in agent.items() if not k.startswith("_")}],
                "required": required,
                "plan_digest": _digest(
                    "team-v1", actor, mode(), target, selected, tasks, clean, required
                ),
            }
        if team is not False or goal is not None:
            raise MissionError("Mål kräver ett uttryckligt val av modellteam.")
        return {
            **extra,
            "site_id": site_id,
            "groups": selected,
            "mode": mode(),
            "tasks": tasks,
            "plan_digest": _digest(actor, mode(), target, selected, tasks),
        }

    def start(
        self,
        site_id=None,
        *,
        actor,
        groups=None,
        channel="cli",
        peer_id=None,
        idempotency_key=None,
        expected_plan_digest=None,
        project=False,
        team=False,
        goal=None,
    ):
        scope = _scope(actor, channel, peer_id)
        preview = self.plan(
            site_id, actor=scope["actor"], groups=groups, team=team, goal=goal, project=project
        )
        _check_execution(team)
        digest = _key(scope, channel, idempotency_key)
        target = _target(dict(preview, actor=scope["actor"]))
        current_digest = _digest(
            scope["actor"], scope["mode"], target, preview["groups"], preview["tasks"]
        )
        if team:
            current_digest = _digest(
                "team-v1",
                scope["actor"],
                scope["mode"],
                target,
                preview["groups"],
                preview["scope"],
                preview["goal"],
                preview["required"],
            )
        if preview["plan_digest"] != current_digest or (
            expected_plan_digest is not None and current_digest != expected_plan_digest
        ):
            raise MissionError("Planen eller webbplatsen har ändrats. Granska en ny plan.")
        intent = _digest("start", current_digest)
        with self.store.connect(write=True) as db:
            now = time.time()
            self.store.maintain(db, now)
            row = self.store.previous(db, digest, intent, **scope)
            if row is None:
                self.store.check_capacity(db, scope["actor"])
                row = dict(
                    scope,
                    id="mis-" + secrets.token_hex(6),
                    site_id=site_id,
                    target=target,
                    channel=channel,
                    status="queued",
                    created=now,
                    last_pick=0,
                    events=[],
                    groups=preview["groups"],
                    tasks=[teams.planner(preview["goal"])]
                    if team
                    else reconcile_plan(preview["tasks"], [], max_tasks=32 if project else 16),
                )
                if project:
                    row.update(project=True, artifacts=[])
                if team:
                    teams.initialize(row, preview)
                row["owner"] = scope["owner"] or ""
                event(row, "Uppdraget har lagts i kön.")
                check_read_owner()
                self.store.save(db, row)
                self.store.remember(db, digest, intent, row["id"])
        return self._wake(row)

    def get(self, mission_id, *, actor, channel="cli", peer_id=None):
        scope = _scope(actor, channel, peer_id)
        with self.store.connect() as db:
            return _report(self.store.load(db, mission_id, **scope), db)

    def fork(
        self,
        mission_id,
        *,
        actor,
        goal,
        expected_version,
        channel="cli",
        peer_id=None,
        idempotency_key=None,
    ):
        """Create an independent alternative. No active locks, reads or decisions are inherited."""
        scope = _scope(actor, channel, peer_id)
        goal = clean_goal(goal)
        if type(expected_version) is not int or expected_version < 1:
            raise MissionError("Ange versionen av det granskade förslaget.")
        digest = _key(scope, channel, idempotency_key)
        intent = _digest("fork", mission_id, expected_version, goal)
        _check_execution(True)
        with self.store.connect(write=True) as db:
            now = time.time()
            self.store.maintain(db, now)
            row = self.store.previous(db, digest, intent, **scope)
            if row is None:
                parent = self.store.load(db, mission_id, **scope)
                if parent.get("_workspace"):
                    raise MissionError(
                        "Skapa varianten i agentsessionen för en separat Git-arbetsyta."
                    )
                if not (
                    parent.get("project")
                    and parent.get("team")
                    and parent["status"] == "completed"
                    and parent.get("artifacts")
                    and source_authorized(parent)
                ):
                    raise MissionError("Välj ett tillgängligt projekt med granskat förslag.")
                artifact = parent["artifacts"][-1]
                if not artifact["current"] or artifact["version"] != expected_version:
                    raise MissionError("Förslaget har ändrats. Läs den senaste versionen först.")
                self.store.check_capacity(db, scope["actor"])
                row = dict(
                    scope,
                    id="mis-" + secrets.token_hex(6),
                    site_id=parent["site_id"],
                    channel=channel,
                    project=True,
                    artifacts=[],
                    created=now,
                    last_pick=0,
                    events=[],
                    target=parent["target"],
                    groups=parent["groups"],
                    tasks=[teams.planner(goal)],
                    status="queued",
                    origin=dict(mission_id=mission_id, version=expected_version),
                    _omit_bridge=parent.get("_omit_bridge", False),
                )
                row["owner"] = scope["owner"] or ""
                if parent.get("_local_pool"):
                    local_models(scope["actor"], channel)
                    row["_local_pool"] = parent["_local_pool"]
                row["_reference"] = [
                    {key: item[key] for key in ("area", "title", "proposal", "verify")}
                    for item in artifact["items"]
                ]
                teams.initialize(
                    row, dict(goal=goal, scope=parent["scope"], required=parent["_required"])
                )
                event(row, "En ny variant har startats. Underlaget hämtas på nytt.")
                check_read_owner()
                self.store.save(db, row)
                self.store.remember(db, digest, intent, row["id"])
        return self._wake(row)

    def artifact(self, mission_id, *, actor, channel="cli", peer_id=None, version=None):
        row = self.get(mission_id, actor=actor, channel=channel, peer_id=peer_id)
        for artifact in reversed(row.get("artifacts", [])):
            if (version is None and artifact["current"]) or (
                type(version) is int and artifact["version"] == version
            ):
                return artifact
        raise MissionError("Inget granskat förslag finns för den versionen.")

    def list(self, *, actor, channel="cli", peer_id=None, limit=8):
        scope = _scope(actor, channel, peer_id)
        rows = self.store.visible(limit=limit, **scope)
        with self.store.connect() as db:
            return [_report(row, db) for row in rows if _visible(row)]

    def control(
        self,
        mission_id,
        action,
        *,
        agent_id=None,
        expected_version=None,
        actor,
        channel="cli",
        peer_id=None,
        groups=None,
        goal=None,
        idempotency_key=None,
    ):
        scope = _scope(actor, channel, peer_id)
        digest = _key(scope, channel, idempotency_key)
        extra = _groups(groups) if action == "add" and groups is not None else []
        if action == "revise":
            if (
                not isinstance(agent_id, str)
                or type(expected_version) is not int
                or expected_version < 1
            ):
                raise MissionError("Välj en specialist och rätt version av förslaget.")
        elif agent_id is not None or expected_version is not None:
            raise MissionError("Ange en specialist bara vid omarbetning.")
        if action in ("steer", "revise"):
            goal = clean_goal(goal)
        elif goal is not None:
            raise MissionError("Använd styrning för att ändra uppdragets mål.")
        if action == "revise":
            intent = _digest(action, mission_id, agent_id, goal, expected_version)
        elif goal:
            intent = _digest(action, mission_id, extra, goal)
        else:
            intent = _digest(action, mission_id, extra)
        with self.store.connect(write=True) as db:
            row = self.store.previous(db, digest, intent, **scope)
            if row is None:
                row = self.store.load(db, mission_id, **scope)
                if not _visible(row):
                    raise MissionError("Behörighet eller uppdrag har ändrats.")
                from .state import needs_answer

                if needs_answer(row) and action not in ("pause", "cancel"):
                    raise MissionError("Besvara agentens fråga i sessionen först.")
                if row.get("_coding") and action != "cancel":
                    raise MissionError(
                        "Kodjobb kan bara avbrytas. Starta en ny tur för att ändra uppdraget."
                    )
                now = time.time()
                if row.get("session_id"):
                    from .sessions import require_current

                    require_current(db, row)
                if action not in ("cancel", "pause"):
                    _check_execution(row.get("team"))
                    if row["created"] + MAX_AGE <= now:
                        raise MissionError("Underlaget är för gammalt. Starta ett nytt uppdrag.")
                    if row.get("target") != _target(row):
                        raise MissionError("Sajtens koppling har ändrats. Starta ett nytt uppdrag.")
                    if not source_authorized(row):
                        raise MissionError("Den ursprungliga kanalens behörighet har ändrats.")
                settle(row, now)
                if (action == "steer" and not row.get("team")) or (
                    action == "add" and (row.get("team") or row.get("project"))
                ):
                    raise MissionError("Åtgärden passar inte det här uppdraget.")
                if action in ("add", "retry", "steer", "revise") and row["status"] in (
                    "failed",
                    "partial",
                    "completed",
                ):
                    self.store.check_capacity(db, row["actor"])
                plan = None
                if extra:
                    row["groups"] = _groups(row["groups"] + extra)
                    plan = specialists.plan(tuple(row["groups"]))
                if action == "revise":
                    teams.revise(row, agent_id, goal, expected_version)
                elif action == "steer":
                    teams.steer(row, goal)
                else:
                    apply_control(row, action, plan)
                settle(row, now)
                check_read_owner()
                self.store.save(db, row)
                self.store.remember(db, digest, intent, mission_id)
        return self._wake(row)

    def wait(self, mission_id, *, actor, timeout=180, channel="cli", peer_id=None):
        """Drive only the requested mission, including when no daemon is running."""
        from .worker import drive

        current = self.get(mission_id, actor=actor, channel=channel, peer_id=peer_id)
        if current["status"] in ACTIVE:
            _check_execution(current.get("team"))
            if current.get("local_models"):
                with self.store.connect() as db:
                    local = self.store.load(db, mission_id, **_scope(actor, channel, peer_id))
                    if not source_authorized(local):
                        raise MissionError(
                            "Uppdragets lokala modeller är inte tillgängliga i den här processen."
                        )
            if "coding" in current:
                from .store import coding_enabled

                if not coding_enabled(current["mode"]):
                    raise MissionError("Kodjobb är avstängda i den här processen.")
            if current.get("has_workspace"):
                from .sessions import workspace_allowed

                if not workspace_allowed(_actor(actor)):
                    raise MissionError("Git-arbetsytor är avstängda i den här processen.")
                from .repositories import matches

                with self.store.connect() as db:
                    job = self.store.load(db, mission_id, **_scope(actor, channel, peer_id))
                if not matches(job["_workspace"]):
                    raise MissionError(
                        "Sessionens Git-arkiv är inte tillgängliga i den här processen."
                    )
            drive(self.store, mission_id, current["mode"], timeout)
        return self.get(mission_id, actor=actor, channel=channel, peer_id=peer_id)
