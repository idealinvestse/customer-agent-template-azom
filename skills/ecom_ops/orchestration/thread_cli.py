"""CLI for long-lived agent sessions and version-specific artifact feedback."""

from __future__ import annotations

from . import artifact_review
from .sessions import SessionService
from .state import ACTIVE

_RUN = ("start", "spawn", "send", "fork", "code", "revise-code")
_QUEUE = ("queue", "unqueue", "edit-queue", "prioritize", "resume-queue")
_MANAGE = ("archive", "reopen", "remove-workspace", "recover")


def register(actions):
    sessions = actions.add_parser("session", help="Independent project agent sessions")
    commands = sessions.add_subparsers(dest="operation", required=True)
    for action in (
        "list",
        "show",
        "wait",
        "answer",
        "export",
        "diff",
        "files",
        "apply-code",
        "undo-code",
        *_RUN,
        *_QUEUE,
        *_MANAGE,
    ):
        sub = commands.add_parser(action)
        if action == "spawn":
            sub.add_argument("mission_id")
            sub.add_argument("--agent", required=True)
        elif action == "start":
            sub.add_argument("--site", dest="site_id")
            sub.add_argument("--groups", nargs="+")
            sub.add_argument(
                "--repository",
                dest="repositories",
                action="append",
                help="Additional configured local Git alias with --worktree (repeatable)",
            )
        elif action != "list":
            sub.add_argument("session_id")
        if action == "send":
            sub.add_argument(
                "--collect",
                action="append",
                help="Use a child reference or wait_reference from session show. Review up to four together once all are ready.",
            )
        if action in ("start", "spawn", "code"):
            sub.add_argument(
                "--local-models",
                action="store_true",
                help="Oscar only. Use real local model sockets with mock data and no cloud fallback",
            )
        if action == "answer":
            sub.add_argument("--question", dest="question_id", required=True)
            sub.add_argument("--text", required=True)
            sub.add_argument("--key", dest="idempotency_key")
            sub.add_argument("--enqueue", action="store_true")
        if action in ("start", "spawn"):
            sub.add_argument(
                "--interactive",
                action="store_true",
                help="Allow operator clarification questions in this session",
            )
            sub.add_argument(
                "--solo",
                action="store_true",
                help="Allow direct factual answers or delegation to a review team",
            )
            sub.add_argument(
                "--worktree",
                action="store_true",
                help="Oscar only. Isolated checkout for engineering work",
            )
        if action == "export":
            sub.add_argument("--version", type=int, required=True)
        if action == "files":
            sub.add_argument("--query", default="", help="Part of a tracked project path")
            sub.add_argument("--offset", type=int, default=0)
        if action == "code":
            sub.add_argument(
                "--git-state", help="Require the HEAD and index returned by session files"
            )
            sub.add_argument(
                "--read", action="append", help="Additional input or test file (repeatable)"
            )
            sub.add_argument(
                "--write", action="append", help="Allow editing this path (repeatable)"
            )
            sub.add_argument(
                "--edit-under",
                action="append",
                metavar="DIR",
                help="Allow the agent to find editable tracked source files in this directory (up to three)",
            )
            sub.add_argument(
                "--read-under",
                action="append",
                metavar="DIR",
                help="Allow read-only dependency selection from tracked files under this directory",
            )
            sub.add_argument(
                "--command",
                dest="checks",
                action="append",
                default=[],
                help="Required check as a JSON argv array (repeatable)",
            )
            sub.add_argument(
                "--max-change-percent",
                type=int,
                metavar="0..100",
                help="Reject a candidate if either viewport exceeds this changed pixel percentage.",
            )
            sub.add_argument(
                "--record-steps",
                action="store_true",
                help="Save a private thumbnail before and after each browser step",
            )
            sub.add_argument(
                "--step",
                action="append",
                help="Repeat up to six browser steps. Use an ID, label or named role. Apps also accept follow, submit and response after click or an Enter or Space key press.",
            )
            sub.add_argument(
                "--page",
                help="HTML file to check at desktop and mobile widths, or a route like /kassa with --app",
            )
            sub.add_argument(
                "--visual-check",
                help="Require a local vision model to answer yes at both widths. Use a short visual question with --page and --local-models.",
            )
            sub.add_argument(
                "--app",
                help="Python WSGI/ASGI or Node HTTP/Fetch entry file in a disposable Docker container",
            )
            sub.add_argument(
                "--team",
                action="store_true",
                help="Delegate disjoint edits to up to three agents and require independent model review",
            )
            sub.add_argument(
                "--distinct-authors",
                action="store_true",
                help="Require a separate model per first-wave author. Use --team with --authors 2 or 3.",
            )
            sub.add_argument(
                "--authors",
                type=int,
                choices=(1, 2, 3),
                help="Require exactly this many authors in the first wave with --team",
            )
            sub.add_argument(
                "--allow-commands",
                action="store_true",
                help="Allow agent-selected sandbox diagnostics",
            )
            sub.add_argument(
                "--apply", action="store_true", help="Save verified edits in this session worktree"
            )
        if action in ("code", "apply-code"):
            sub.add_argument(
                "--checkpoint",
                action="store_true",
                help="Keep a private 30-minute undo checkpoint when saving",
            )
        if action == "diff":
            sub.add_argument(
                "--saved",
                action="store_true",
                help="Inspect what undoing the latest saved change would do",
            )
        if action in ("apply-code", "revise-code", "undo-code"):
            sub.add_argument("--sha256", required=True)
        if action == "revise-code":
            sub.add_argument("--path", required=True, help="One changed path from session diff")
            sub.add_argument(
                "--line", required=True, type=int, help="Line in the proposed replacement"
            )
        if action in (
            "send",
            "answer",
            "fork",
            "code",
            "revise-code",
            "export",
            "diff",
            "files",
            "apply-code",
            "undo-code",
            *_MANAGE,
            *_QUEUE,
        ):
            sub.add_argument("--revision", type=int, required=True)
        if action in _QUEUE:
            sub.add_argument("--key", dest="idempotency_key")
            if action in ("queue", "edit-queue"):
                sub.add_argument("--goal", required=True)
            if action not in ("queue", "resume-queue"):
                sub.add_argument("--message", dest="message_id", required=True)
        if action in _RUN:
            sub.add_argument("--goal", required=True)
            sub.add_argument("--key", dest="idempotency_key")
            sub.add_argument("--enqueue", action="store_true")
    review = actions.add_parser("review", help="Discuss a specific version of a project artifact")
    commands = review.add_subparsers(dest="operation", required=True)
    for action in ("show", "comment", "reply", "resolve", "reopen", "revise"):
        sub = commands.add_parser(action)
        sub.add_argument("mission_id")
        sub.add_argument("--version", type=int, required=action != "show")
        if action != "show":
            sub.add_argument("--generation", type=int, required=True)
            if action == "comment":
                sub.add_argument("--agent", dest="agent_id", required=True)
                sub.add_argument("--field", choices=tuple(artifact_review.FIELDS), required=True)
                sub.add_argument("--start", type=int)
                sub.add_argument("--end", type=int)
            else:
                sub.add_argument("--thread", dest="thread_id", required=True)
        if action in ("comment", "reply"):
            sub.add_argument("--text", required=True)
        if action == "revise":
            sub.add_argument("--message", dest="message_id", required=True)
            sub.add_argument("--enqueue", action="store_true")


def run(args):
    svc = SessionService(background=False)
    actor = args.actor
    action = args.operation
    if args.mission_action == "review":
        if action == "show":
            return {
                "ok": True,
                **artifact_review.review(svc, args.mission_id, actor=actor, version=args.version),
            }
        options = {
            k: getattr(args, k, None)
            for k in ("agent_id", "field", "start", "end", "text", "thread_id", "message_id")
        }
        result = artifact_review.update(
            svc,
            args.mission_id,
            action,
            actor=actor,
            version=args.version,
            generation=args.generation,
            **options,
        )
        if action == "revise" and not args.enqueue:
            result = svc.wait(args.mission_id, actor=actor)
            return {"ok": result["status"] == "completed", **result}
        return {"ok": True, **result}
    if action in _QUEUE:
        return {
            "ok": True,
            **svc.queue_message(
                args.session_id,
                action.replace("-", "_"),
                actor=actor,
                expected_revision=args.revision,
                idempotency_key=args.idempotency_key,
                goal=getattr(args, "goal", None),
                message_id=getattr(args, "message_id", None),
            ),
        }
    if action == "files":
        return {
            "ok": True,
            **svc.files(
                args.session_id,
                actor=actor,
                expected_revision=args.revision,
                query=args.query,
                offset=args.offset,
            ),
        }
    if action == "diff":
        return {
            "ok": True,
            **svc.review_code(
                args.session_id, actor=actor, expected_revision=args.revision, saved=args.saved
            ),
        }
    if action in ("apply-code", "undo-code"):
        call = svc.apply_code if action == "apply-code" else svc.undo_code
        return {
            "ok": True,
            **call(
                args.session_id,
                actor=actor,
                expected_revision=args.revision,
                sha256=args.sha256,
                **({"checkpoint": args.checkpoint} if action == "apply-code" else {}),
            ),
        }
    if action == "export":
        name = svc.export(
            args.session_id, actor=actor, expected_revision=args.revision, version=args.version
        )
        return {"ok": True, "file": name, "session_id": args.session_id}
    if action == "list":
        return {"ok": True, "sessions": svc.sessions(actor=actor)}
    if action == "answer":
        result = svc.answer(
            args.session_id,
            actor=actor,
            expected_revision=args.revision,
            question_id=args.question_id,
            text=args.text,
            idempotency_key=args.idempotency_key,
        )
    elif action in _RUN:
        options = dict(actor=actor, goal=args.goal, idempotency_key=args.idempotency_key)
        if action in ("start", "spawn"):
            options["interactive"] = args.interactive
        if action in ("start", "spawn", "code"):
            options["local_models"] = args.local_models
        if action == "code":
            from .coding import parse_commands

            result = svc.code(
                args.session_id,
                expected_revision=args.revision,
                **options,
                git_state=args.git_state,
                write=args.write,
                read=args.read,
                edit_under=args.edit_under,
                read_under=args.read_under,
                commands=parse_commands(args.checks),
                page=args.page,
                steps=args.step,
                record_steps=args.record_steps,
                checkpoint=args.checkpoint,
                max_change_percent=args.max_change_percent,
                app=args.app,
                visual_check=args.visual_check,
                apply=args.apply,
                allow_commands=args.allow_commands,
                team=args.team,
                authors=args.authors,
                distinct_authors=args.distinct_authors,
            )
        elif action == "revise-code":
            result = svc.revise_code(
                args.session_id,
                expected_revision=args.revision,
                sha256=args.sha256,
                path=args.path,
                line=args.line,
                **options,
            )
        elif action in ("send", "fork"):
            call = svc.send if action == "send" else svc.fork_session
            if action == "send":
                options["collect"] = args.collect
            result = call(args.session_id, expected_revision=args.revision, **options)
        elif action == "start":
            result = svc.create_session(
                **options,
                solo=args.solo,
                groups=args.groups,
                repositories=args.repositories,
                site_id=args.site_id,
                worktree=args.worktree,
            )
        else:
            result = svc.create_session(
                **options,
                solo=args.solo,
                mission_id=args.mission_id,
                agent_id=args.agent,
                worktree=args.worktree,
            )
    elif action in _MANAGE:
        result = svc.manage(
            args.session_id, action.replace("-", "_"), actor=actor, expected_revision=args.revision
        )
    else:
        result = svc.session(args.session_id, actor=actor)
    if action == "wait" or ((action in _RUN or action == "answer") and not args.enqueue):
        if result["status"] in ACTIVE or result["status"] == "waiting":
            result = svc.wait_session(
                result["id"],
                actor=actor,
                timeout=430 if "coding" in result["turns"][-1] else 180,
            )
        return {"ok": result["status"] in ("paused", "completed"), **result}
    return {"ok": True, **result}
