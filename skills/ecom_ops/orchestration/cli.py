"""CLI surface. Explicit foreground runs can operate without a background daemon."""

from __future__ import annotations

import argparse

from .service import MissionService
from .specialists import GROUPS
from .state import ACTIVE, MissionError

_RUN_ACTIONS = ("start", "add", "resume", "retry", "steer", "revise", "fork")


def register(parser: argparse.ArgumentParser) -> None:
    from . import thread_cli

    actions = parser.add_subparsers(dest="mission_action", required=True)
    thread_cli.register(actions)
    for action, help_text in {
        "plan": "Preview a dependency plan without starting a mission",
        "start": "Run a store or project mission",
        "areas": "List authorized project areas for this actor",
        "artifact": "Read an accepted project proposal and its evidence",
        "revise": "Send feedback on a version to one project specialist",
        "fork": "Start an independent alternative with a new budget and fresh evidence",
        "list": "Show your recent missions",
        "status": "Show the task graph, evidence and timeline",
        "wait": "Run remaining work and wait for a result",
        "pause": "Stop dispatching new checks",
        "resume": "Continue from saved results",
        "cancel": "Cancel remaining work",
        "add": "Extend a mission with new checks",
        "retry": "Retry failed checks and their dependants",
        "steer": "Change the goal of a model team within its existing scope",
    }.items():
        sub = actions.add_parser(action, help=help_text)
        if action in ("start", "plan"):
            sub.add_argument(
                "--site", dest="site_id", help="Registry site ID, optional with --project"
            )
            sub.add_argument(
                "--project", action="store_true", help="Coordinate across project domains"
            )
            sub.add_argument(
                "--team",
                action="store_true",
                help="Delegate to a model team (simulated in mock mode)",
            )
        elif action == "areas":
            sub.add_argument("--site", dest="site_id")
        elif action != "list":
            sub.add_argument("mission_id")
        if action == "fork":
            sub.add_argument("--version", type=int, required=True)
            sub.add_argument("--goal", required=True)
        if action in ("revise", "artifact"):
            sub.add_argument("--version", type=int, required=action == "revise")
        if action == "revise":
            sub.add_argument("--agent", required=True)
            sub.add_argument("--feedback", required=True)
        if action in ("start", "plan", "steer"):
            sub.add_argument(
                "--goal",
                help="Public objective for a team (3–240 characters, no customer data or secrets)",
            )
        if action in ("start", "plan", "add"):
            sub.add_argument(
                "--groups",
                nargs="+",
                choices=list(GROUPS) if action == "add" else None,
                required=action == "add",
            )
        if action not in ("plan", "list", "status", "wait", "artifact", "areas"):
            sub.add_argument(
                "--key", dest="idempotency_key", help="Unique operation ID for retries"
            )
        if action in _RUN_ACTIONS:
            sub.add_argument(
                "--enqueue", action="store_true", help="Leave execution to a daemon or a later wait"
            )


def run(args: argparse.Namespace) -> dict:
    if args.mission_action in ("session", "review"):
        from . import thread_cli

        return thread_cli.run(args)
    service = MissionService(background=False)
    action = args.mission_action
    actor = args.actor
    options = {}
    if action == "areas":
        from .project import available_groups

        if args.site_id:
            service.plan(args.site_id, actor=actor, project=True)
        return {"ok": True, "areas": available_groups(actor, args.site_id)}
    if action == "artifact":
        return {
            "ok": True,
            "id": args.mission_id,
            "artifact": service.artifact(args.mission_id, actor=actor, version=args.version),
        }
    if action == "revise":
        options.update(agent_id=args.agent, goal=args.feedback, expected_version=args.version)
    if action in ("plan", "start"):
        if not args.project and not args.site_id:
            raise MissionError("Ange --site eller välj --project.")
        options["project"] = args.project
    if action in ("plan", "start", "steer"):
        team = action == "steer" or args.team
        if not team and args.goal is not None:
            raise MissionError("Använd --team tillsammans med --goal.")
        if team:
            goal = (args.goal or "").strip()
            if not 3 <= len(goal) <= 240:
                raise MissionError(
                    "Ange --goal med 3–240 tecken utan kunduppgifter eller hemligheter."
                )
            options["goal"] = goal
            if action != "steer":
                options["team"] = True
    if action == "plan":
        return {
            "ok": True,
            **service.plan(args.site_id, actor=actor, groups=args.groups, **options),
        }
    if action == "list":
        return {"ok": True, "missions": service.list(actor=actor, limit=20)}
    if action == "fork":
        result = service.fork(
            args.mission_id,
            actor=actor,
            expected_version=args.version,
            goal=args.goal,
            idempotency_key=args.idempotency_key,
        )
    elif action == "start":
        result = service.start(
            args.site_id,
            actor=actor,
            groups=args.groups,
            idempotency_key=args.idempotency_key,
            **options,
        )
    elif action in ("status", "wait"):
        result = service.get(args.mission_id, actor=actor)
    else:
        result = service.control(
            args.mission_id,
            action,
            actor=actor,
            groups=getattr(args, "groups", None),
            idempotency_key=args.idempotency_key,
            **options,
        )
    waiting = action in (*_RUN_ACTIONS, "wait") and not getattr(args, "enqueue", False)
    if waiting and result["status"] in ACTIVE:
        result = service.wait(result["id"], actor=actor)
    return {"ok": not waiting or result["status"] in ("paused", "completed"), **result}
