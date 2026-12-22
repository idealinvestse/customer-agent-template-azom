"""Shared Telegram and Messenger entry point for bounded, read-only store missions."""

from __future__ import annotations

import logging
import re
from typing import Any

from ecom_ops.bot.callback_registry import build_callback
from ecom_ops.bot.progress_events import clip_utf16, sanitize_status_fragment
from ecom_ops.bot.reply import ActionButton, ActionMarkup, BotReply, bot_reply
from ecom_ops.rbac import Permission, require_permission, resolve_actor

_log = logging.getLogger(__name__)
_COMMAND = re.compile(r"/(?:uppdrag|mission)(?:@[a-z0-9_]+)?(?:\s+(.*))?", re.I | re.S)
_TELEGRAM_WRAPPER = re.compile(
    r"/(?:task(?:@\w+)?\s+|steer(?:@\w+)?\s+(?:(?:[a-f0-9]{4,32}|res-[a-f0-9]{4,12})\s+)?)",
    re.I,
)
# Only an entire, explicit request with a named store can start work from free text.
_STORE_REVIEW = re.compile(
    r"(?:kan du\s+)?(?:(?:starta|kör)\s+(?:en\s+)?parallell\s+granskning\s+av|(granska))"
    r"\s+(?:butiken|webbutiken|sajten)\s+([a-z][a-z0-9-]{0,62})(\s+parallellt)?[.?!]?",
    re.I,
)
_ID = re.compile(r"mis-[a-f0-9]{12}")
_SITE = re.compile(r"[a-z][a-z0-9-]{0,62}")
_VERBS = {
    "hjälp": "help",
    "planera": "plan",
    "starta": "start",
    "lista": "list",
    "historik": "history",
    "pausa": "pause",
    "fortsätt": "resume",
    "återuppta": "resume",
    "avbryt": "cancel",
    "försök-igen": "retry",
    "lägg-till": "add",
    "styr": "steer",
    "agenter": "agents",
    "förslag": "artifact",
    "omarbeta": "revise",
    "variant": "fork",
    "områden": "areas",
}
_GOAL_COMMANDS = ("team", "teamplan", "steer", "revise", "fork")
_FORK = re.compile(r"(mis-[a-f0-9]{12})\s+([1-9]\d?)\s+(.+)", re.I | re.S)
_REVISION = re.compile(r"(mis-[a-f0-9]{12})\s+(agent-\d-\d)\s+([1-9]\d?)\s+(.+)", re.I | re.S)
_ROLES = {
    "planner": "Planerare",
    "specialist": "Specialist",
    "reviewer": "Granskare",
    "synthesizer": "Sammanställare",
}
_GROUP_ALIASES = {
    "kundservice": "support",
    "e-post": "mail",
    "ordrar": "orders",
    "produkter": "catalog",
    "marknadsföring": "marketing",
    "lokalisering": "localization",
    "utveckling": "development",
    "modellrouter": "models",
    "kanaler": "channels",
    "godkännanden": "safety",
    "hälsa": "health",
    "driftstatus": "health",
    "drift": "health",
    "säkerhet": "security",
    "tillägg": "plugins",
    "backup": "recovery",
    "säkerhetskopior": "recovery",
    "testmiljö": "staging",
    "butiksanalys": "store",
    "butik": "store",
}
_STATES = {
    "queued": "Köat",
    "running": "Pågår",
    "paused": "Pausat",
    "cancelled": "Avbrutet",
    "completed": "Klart",
    "partial": "Delvis klart",
    "failed": "Misslyckat",
}
_TASK_STATES = {
    "pending": "Väntar",
    "running": "Pågår",
    "failed": "Misslyckades",
    "blocked": "Blockerad",
    "cancelled": "Avbruten",
}
_LEVELS = {
    "ok": "OK",
    "info": "Info",
    "warning": "Varning",
    "critical": "Kritiskt",
    "unknown": "Oklart",
}
MISSION_HELP = (
    "Samordna projektet eller granska en butik.\n"
    "/uppdrag session visar hur du startar en fristående agent\n"
    "/uppdrag områden visar tillåtna projektområden\n"
    "/uppdrag team projekt <mål> startar ett projektteam\n"
    "/uppdrag teamplan projekt --site mock-shop --groups support,plugins <mål> väljer omfattning\n"
    "/uppdrag start projekt support marketing hämtar underlag\n"
    "/uppdrag förslag <id> [version] visar teamets förslag\n"
    "/uppdrag omarbeta <id> <agent> <version> <återkoppling>\n"
    "/uppdrag variant <id> <version> <mål> startar ett nytt uppdrag med egen budget\n\n"
    "/uppdrag plan <sajt> [områden] visar planen\n"
    "/uppdrag start <sajt> [områden] startar arbetet\n"
    "/uppdrag list visar dina uppdrag i chatten\n"
    "/uppdrag status <id> visar resultat och nästa steg\n"
    "/uppdrag historik <id> visar de senaste händelserna\n"
    "/uppdrag add <id> <områden> utökar uppdraget\n"
    "/uppdrag pause|resume|cancel|retry <id>\n\n"
    "Modellteam för ett offentligt mål utan kunduppgifter eller hemligheter\n"
    "/uppdrag teamplan <sajt> <mål> visar ramarna\n"
    "/uppdrag team <sajt> <mål> startar teamet\n"
    "/uppdrag steer <id> <nytt mål> ändrar inriktningen\n"
    "/uppdrag agenter <id> visar vem som gjort vad\n\n"
    "Välj drift, säkerhet, tillägg, säkerhetskopior, testmiljö eller butik. Utelämna områden för att granska alla. "
    "Ange sajtens id från /wp sites.\n"
    "Exempel\n/uppdrag plan mock-shop drift säkerhet"
)


def _areas(tokens: list[str], groups: dict[str, str]) -> tuple[str, ...]:
    choices = re.split(r"\s*,\s*|\s+", " ".join(tokens))
    keys = tuple(dict.fromkeys(_GROUP_ALIASES.get(choice, choice) for choice in choices))
    if any(key not in groups for key in keys):
        return ()
    return keys


def _progress(item: dict[str, Any]) -> str:
    tasks = item["tasks"]
    done = sum(t["status"] == "succeeded" for t in tasks)
    return f"{_STATES.get(item['status'], 'Okänt läge')} · {done}/{len(tasks)} genomförda"


def _mode(item: dict[str, Any]) -> str:
    if not item.get("team"):
        return item["mode"]
    return "Simulerat modellteam (mock)" if item["mode"] == "mock" else "Modellteam (live)"


def _status_button(item: dict[str, Any], label: str) -> ActionButton:
    return ActionButton(
        label=label, payload=build_callback("mission_callback", "status", item["id"])
    )


def _subject(item):
    if item.get("project"):
        return "Projekt" + (f" · {item['site_id']}" if item.get("site_id") else "")
    return item["site_id"]


def _artifact_reply(mid, artifact):
    lines = [
        f"Förslag {artifact['version']} · {mid}",
        "Aktuell version" if artifact["current"] else "Arkiverad version",
    ]
    lines.append(sanitize_status_fragment(artifact["analysis"], max_len=640))
    for part in artifact["items"]:
        lines.extend(
            [
                f"\n{part['agent_id']} · " + sanitize_status_fragment(part["title"]),
                sanitize_status_fragment(part["proposal"], max_len=480),
                "Verifiera · " + sanitize_status_fragment(part["verify"], max_len=240),
                "Underlag · " + ", ".join(part["evidence"]),
            ]
        )
    if artifact["current"]:
        lines.append("Ändringar kräver separat godkännande.")
    return bot_reply(
        clip_utf16("\n".join(lines), 3500) + "\nAlla versioner finns under Uppdrag i dashboarden."
    )


def _list_reply(items: list[dict[str, Any]]) -> BotReply:
    if not items:
        return bot_reply(
            "Du har inga uppdrag i den här chatten. Skriv /uppdrag för att komma igång."
        )
    lines = ["Dina senaste uppdrag i chatten"]
    rows = []
    for index, item in enumerate(items, 1):
        lines.append(f"{index}. {_subject(item)} · {_mode(item)} · {_progress(item)}\n{item['id']}")
        if index <= 3:
            rows.append([_status_button(item, f"Visa uppdrag {index}")])
    lines.append("/uppdrag status <id>")
    return bot_reply("\n".join(lines), actions=ActionMarkup(rows=rows))


def _plan_reply(plan: dict[str, Any]) -> BotReply:
    target = "projekt" if plan.get("project") else plan["site_id"]
    if plan.get("project") and plan["site_id"]:
        target += f" --site {plan['site_id']}"
    if plan.get("team"):
        if plan.get("project") and plan["required"]:
            target += " --groups " + ",".join(plan["groups"])
        goal = sanitize_status_fragment(plan["goal"], max_len=240)
        allowed = ", ".join(t["label"] for t in plan["scope"])
        return bot_reply(
            f"{_mode(plan)} · {_subject(plan)}\nMål · {goal}\n"
            f"Tillåtna läsningar · {allowed}\n"
            "Planeraren fördelar arbetet vid start. Inget arbete har startats.\n\n"
            f"/uppdrag team {target} {goal}"
        )
    tasks = plan["tasks"]
    labels = {t["id"]: t["label"] for t in tasks}
    rows = [
        f"Plan för {_subject(plan)} · {plan['mode']} · {len(tasks)} kontroller",
        "Inget arbete har startats.",
    ]
    for task in tasks:
        parents = ", ".join(labels[key] for key in task["depends_on"])
        rows.append(f"• {task['label']}" + (f" efter {parents}" if parents else ""))
    rows.append(f"\n/uppdrag start {target} {' '.join(plan['groups'])}".rstrip())
    return bot_reply("\n".join(rows))


def _history_reply(item: dict[str, Any]) -> BotReply:
    labels = {t["id"]: t["label"] for t in item["tasks"]}
    lines = [f"Senaste händelser för {_subject(item)} · {_mode(item)} · {item['id']}"]
    for entry in item["events"][-10:]:
        stamp = entry["at"][:19].replace("T", " ")
        label = sanitize_status_fragment(labels.get(entry["task_id"]), max_len=60)
        message = sanitize_status_fragment(entry["message"], max_len=240)
        lines.append(f"{stamp} UTC · " + (f"{label} - " if label else "") + message)
    if len(lines) == 1:
        lines.append("Inga händelser ännu.")
    return bot_reply(
        clip_utf16("\n".join(lines), 3600),
        actions=ActionMarkup(rows=[[_status_button(item, "Visa status")]]),
    )


def _team_lines(item: dict[str, Any], *, details: bool = False) -> list[str]:
    stats = item["collaboration"]
    agents = [task for task in item["tasks"] if task.get("role") in _ROLES]
    reads = [task for task in item["tasks"] if not task.get("role")]
    lines = [
        f"{_mode(item)} · {_subject(item)} · {item['id']}",
        _progress(item),
        "Mål · " + sanitize_status_fragment(item["goal"], max_len=240),
    ]
    calls = f"{stats['calls']}/{stats['limit']} anrop"
    if stats["simulation"]:
        lines.append(f"{calls} i simulering. Inga externa modellanrop.")
    else:
        count = len(stats["models"])
        models = "1 modell" if count == 1 else f"{count} modeller"
        lines.append(f"{calls} · {models} · {stats['cost_usd']:.4f} USD")
        if stats["diverse"]:
            lines.append("En separat modell har granskat slutsatserna.")
    if stats.get("exchanges"):
        lines.append(f"Besvarade frågor mellan specialister · {stats['exchanges']}")
    if stats.get("investigations"):
        lines.append(f"Kompletterande granskningar · {stats['investigations']}")
    if stats["revisions"]:
        lines.append(f"Omarbetningar · {stats['revisions']}")
    if not details:
        if item.get("response"):
            lines.extend(
                [
                    "Direktsvar utan oberoende granskning",
                    sanitize_status_fragment(item["response"], max_len=640),
                ]
            )
        if item.get("analysis"):
            lines.append(sanitize_status_fragment(item["analysis"], max_len=640))
        elif item["status"] in ("failed", "partial"):
            lines.append("Granskningen är ofullständig. Kontrollera delresultaten.")
        if item.get("advice"):
            lines.append("Råd · " + sanitize_status_fragment(item["advice"], max_len=240))
        if item.get("next_step") and item.get("next_step") != item.get("advice"):
            lines.append(sanitize_status_fragment(item["next_step"]))
        faults = sorted({code for task in agents for code in task.get("failed_routes", [])})
        if faults:
            lines.append(
                "Misslyckade modellförsök · " + sanitize_status_fragment(", ".join(faults))
            )
        for task in agents:
            if task["status"] == "failed":
                reason = sanitize_status_fragment(task.get("summary"))
                lines.append(f"{_ROLES[task['role']]} misslyckades · {reason}")
        gaps = [
            t["label"]
            for t in reads
            if t["status"] in ("failed", "blocked")
            or t["status"] == "succeeded"
            and t.get("level") in ("critical", "warning", "unknown")
        ]
        if gaps:
            lines.append("Kontrollera särskilt · " + ", ".join(gaps))
        lines.append(f"/uppdrag agenter {item['id']}")
        agents = agents[-3:]
    for task in agents:
        state = (
            "Klar" if task["status"] == "succeeded" else _TASK_STATES.get(task["status"], "Okänt")
        )
        role = _ROLES[task["role"]]
        model = sanitize_status_fragment(task.get("model"), max_len=64)
        actor = f"{role} · {state}" + (f" · {model}" if model else "")
        if not details:
            lines.append(actor)
            continue
        detail = sanitize_status_fragment(task.get("summary") or task.get("objective"), max_len=135)
        route = sanitize_status_fragment(task.get("route"), max_len=48)
        if route:
            actor += f" ({route})"
        parent = sanitize_status_fragment(task.get("parent_id"), max_len=40)
        assignment = f"{parent} → {task['id']}" if parent else task["id"]
        if task.get("respondent_id"):
            respondent = sanitize_status_fragment(task["respondent_id"], max_len=40)
            assignment = f"Fråga från {parent} till {respondent}"
        lines.append(f"\n{actor} · {assignment}" + (f"\n{detail}" if detail else ""))
        if task.get("assigned") and not task.get("evidence"):
            lines.append("Tilldelat · " + sanitize_status_fragment(", ".join(task["assigned"])))
        if task.get("evidence"):
            lines.append("Underlag · " + sanitize_status_fragment(", ".join(task["evidence"])))
        if task.get("failed_routes"):
            lines.append(
                "Misslyckade försök · " + sanitize_status_fragment(", ".join(task["failed_routes"]))
            )
    if details and reads:
        lines.append("\nKontroller")
        for task in reads:
            state = _TASK_STATES.get(task["status"]) or _LEVELS.get(task.get("level"), "Oklart")
            summary = sanitize_status_fragment(task.get("summary"))
            lines.append(f"{task['id']} · {state}" + (f" · {summary}" if summary else ""))
    return lines


def _agent_reply(item: dict[str, Any]) -> BotReply:
    if not item.get("team"):
        return bot_reply(
            "Detta uppdrag använder fasta kontroller. Visa resultat med /uppdrag status "
            + item["id"]
        )
    lines = _team_lines(item, details=True)
    return bot_reply(
        clip_utf16("\n".join(lines), 3550) + "\nHela tidslinjen finns i dashboarden under Uppdrag.",
        actions=ActionMarkup(rows=[[_status_button(item, "Visa status")]]),
    )


def _status_reply(item: dict[str, Any], groups: dict[str, str]) -> BotReply:
    mid = item["id"]
    if item.get("team"):
        return _with_controls(item, _team_lines(item))
    lines = [
        f"{_subject(item)} · {item['mode']} · {mid}",
        _STATES.get(item["status"], "Okänt läge")
        + f" · {item['updated_at'][:16].replace('T', ' ')} UTC",
        " · ".join(groups[g] for g in item["groups"]),
    ]
    if item.get("summary"):
        lines.append(item["summary"])
    labels = {t["id"]: t["label"] for t in item["tasks"]}
    for task in item["tasks"]:
        state = task["status"]
        label = _TASK_STATES.get(state, "Oklart")
        if state == "succeeded":
            label = _LEVELS.get(task.get("level"), "Oklart")
        detail = task.get("summary") or ""
        if state == "cancelled":
            detail = ""
        elif state == "blocked" and task["depends_on"]:
            detail = "Kräver " + ", ".join(labels[key] for key in task["depends_on"])
        if task["attempts"] > 1:
            label += f" · försök {task['attempts']}"
        lines.append(f"• {label} · {task['label']}" + (f" – {detail}" if detail else ""))
    if item.get("next_step"):
        lines.append(f"\n{item['next_step']}")
    return _with_controls(item, lines)


def _with_controls(item: dict[str, Any], lines: list[str]) -> BotReply:
    mid = item["id"]
    if item.get("team"):
        lines = [clip_utf16("\n".join(lines), 3100)]
    available = item["available_actions"]
    if item.get("session_id"):
        lines.append(f"/uppdrag session visa {item['session_id']}")
    lines.extend(
        f"/uppdrag {verb} {mid}"
        for verb in ("pause", "resume", "cancel", "retry")
        if verb in available
    )
    if "add" in available:
        lines.append(f"/uppdrag add {mid} <områden>")
    if item.get("artifacts"):
        latest = item["artifacts"][-1]
        lines.append(f"/uppdrag förslag {mid} {latest['version']}")
        if "fork" in available:
            lines.append(f"/uppdrag variant {mid} {latest['version']} <mål> · egen budget")
        if "revise" in available:
            lines.append(
                f"/uppdrag omarbeta {mid} {item['revision_targets'][0]} {latest['version']} <återkoppling>"
            )
    if "steer" in available:
        lines.append(f"/uppdrag steer {mid} <nytt mål>")
    actions = ActionMarkup(
        rows=[
            [
                _status_button(item, "Uppdatera status"),
                ActionButton(
                    label="Historik", payload=build_callback("mission_callback", "history", mid)
                ),
            ]
        ]
    )
    return bot_reply("\n".join(lines), actions=actions)


def _command_parts(match: re.Match[str]) -> tuple[str, list[str], str]:
    body = match[1] or ""
    head = body.split(maxsplit=2) or ["help"]
    verb = head[0].lower()
    verb = _VERBS.get(verb, verb)
    if verb == "fork":
        match = _FORK.fullmatch(body.split(maxsplit=1)[1] if len(head) > 1 else "")
        if not match:
            return verb, [], ""
        return verb, [match[1].lower(), match[2]], match[3].strip()
    if verb == "revise":
        match = _REVISION.fullmatch(body.split(maxsplit=1)[1] if len(head) > 1 else "")
        if not match:
            return verb, [], ""
        return verb, [match[1].lower(), match[2].lower(), match[3]], match[4].strip()
    if (
        verb in ("teamplan", "team")
        and len(head) == 3
        and head[1].lower() in ("projekt", "project")
    ):
        # Only leading flags count. A change to the goal must never widen the selected scope.
        rest = head[2].strip()
        args = ["projekt"]
        for flag in ("--site", "--groups"):
            parts = rest.split(maxsplit=2)
            if parts and parts[0] == flag:
                if len(parts) != 3 or parts[1].startswith("--"):
                    return verb, [], ""
                if flag == "--site":
                    args.extend([flag, parts[1].lower()])
                else:
                    args.append(parts[1].lower())
                rest = parts[2].strip()
        if rest.startswith("--"):
            return verb, [], ""
        return verb, args, rest
    if verb in _GOAL_COMMANDS:
        # Only the target is an identifier. Keep case and separators in the goal.
        goal = head[2].strip() if len(head) == 3 else ""
        return verb, [part.lower() for part in head[1:2]], goal
    return verb, body.lower().split()[1:], ""


def queue_safe_mission_text(text: str, *, telegram: bool = False) -> str:
    """Reject private goals before the durable inbox, including Telegram routing wrappers."""
    raw = text.strip()
    if telegram:
        # /task and /steer are stripped by the router after the inbox is written.
        wrapper = _TELEGRAM_WRAPPER.match(raw)
        if wrapper:
            raw = raw[wrapper.end() :]
    match = _COMMAND.fullmatch(raw)
    if not match:
        return text
    verb, args, goal = _command_parts(match)
    if verb == "session":
        from .session_handlers import parse

        return text if parse(match[1]) else "/uppdrag session"
    project = bool(
        args and args[0] in ("projekt", "project") and verb in ("start", "plan", "team", "teamplan")
    )
    if verb not in _GOAL_COMMANDS and not project:
        return text
    from ecom_ops.orchestration.protocol import clean_goal
    from ecom_ops.orchestration.state import MissionError

    # Keep no user-supplied argument on rejection, even if the target is missing.
    # The ordinary missing-goal response explains how to submit a safe command.
    refusal = f"/uppdrag {verb}"
    target = _ID if verb in ("steer", "revise", "fork") else _SITE
    if not args or not target.fullmatch(args[0]):
        return refusal
    try:
        if project:
            from ecom_ops.orchestration import GROUPS
            from ecom_ops.orchestration.project import catalog

            tokens = args[1:]
            if tokens[:1] == ["--site"]:
                if len(tokens) < 2 or not _SITE.fullmatch(tokens[1]):
                    return refusal
                clean_goal(f"projekt {tokens[1]} kontroll")
                tokens = tokens[2:]
            if tokens and not _areas(tokens, {**GROUPS, **catalog()}):
                return refusal
            if verb in ("start", "plan"):
                return text
        clean_goal(goal)
        if verb not in ("steer", "revise", "fork"):
            # A missing site can split a credential like "Bearer ..." across
            # the target and goal. Check that boundary as well as the full goal.
            clean_goal(f"{args[0]} {goal}"[:240])
    except MissionError:
        return refusal
    return text


def handle_mission_command(
    handler: Any, chat_id: str | int, raw: str, *, actor: str, task_id: str | None = None
) -> BotReply | None:
    """Route authenticated bot input. Never infer a site from another turn."""
    match = _COMMAND.fullmatch(raw)
    if match:
        verb, args, goal = _command_parts(match)
    else:
        review = _STORE_REVIEW.fullmatch(raw)
        if not review or (review[1] and not review[3]):
            return None
        if (handler.store.get(chat_id) or {}).get("flow"):
            # Don't misread a draft, answer or clarification as a command.
            return None
        verb, args, goal = "start", [review[2].lower()], ""

    if verb == "session":
        from .session_handlers import handle

        return handle(handler, chat_id, actor, task_id, match[1])
    if verb == "fork" and not args:
        return bot_reply(
            "Skriv /uppdrag variant <id> <version> <mål> för ett nytt uppdrag med egen budget."
        )
    if verb == "revise" and not args:
        return bot_reply("Skriv /uppdrag omarbeta <id> <agent> <version> <återkoppling>.")
    if verb in _GOAL_COMMANDS and not 3 <= len(goal) <= 240:
        return bot_reply(
            "Skriv ett mål på en rad med 3–240 tecken utan kunduppgifter, länkar eller hemligheter."
        )
    if verb == "help":
        return bot_reply(MISSION_HELP)
    if verb in {"start", "plan", "team", "teamplan"}:
        if not args or not _SITE.fullmatch(args[0]):
            suffix = "<mål>" if verb in _GOAL_COMMANDS else "[områden]"
            return bot_reply(f"Ange ett sajt-id från /wp sites.\n/uppdrag {verb} <sajt> {suffix}")
    elif verb in {
        "status",
        "history",
        "agents",
        "revise",
        "fork",
        "artifact",
        "pause",
        "resume",
        "cancel",
        "retry",
        "add",
        "steer",
    }:
        if not args or not _ID.fullmatch(args[0]):
            return bot_reply("Ange hela uppdrags-id:t från /uppdrag list.")
        if verb == "artifact" and (
            len(args) > 2 or (len(args) == 2 and not re.fullmatch(r"[1-9]\d?", args[1]))
        ):
            return bot_reply("Skriv /uppdrag förslag <id> [version].")
        if verb not in ("add", "revise", "artifact", "fork") and len(args) != 1:
            return bot_reply(f"Skriv /uppdrag {verb} <id> med ett enda uppdrags-id.")
    elif verb not in ("list", "areas") or args:
        return bot_reply(MISSION_HELP)

    from ecom_ops.orchestration import GROUPS, MissionError, MissionService

    try:
        user = resolve_actor(actor)
        require_permission(user, Permission.READ)
        from ecom_ops.orchestration.project import available_groups

        if verb == "areas":
            labels = available_groups(user.name)
            return bot_reply(
                "Projektområden\n" + "\n".join(f"{k} · {v}" for k, v in labels.items())
            )
        is_project = (
            bool(match)
            and verb in {"plan", "start", "team", "teamplan"}
            and args[0]
            in {
                "projekt",
                "project",
            }
        )
        target = None if is_project or not args else args[0]
        area_args = args[1:]
        if is_project and area_args[:1] == ["--site"]:
            if len(area_args) < 2 or not _SITE.fullmatch(area_args[1]):
                return bot_reply("Ange en registrerad sajt efter --site.")
            target = area_args[1]
            area_args = area_args[2:]
        groups = available_groups(user.name, target) if is_project else GROUPS
        if verb not in {"plan", "teamplan", "list", "status", "history", "agents", "artifact"}:
            blocked = handler._mutations_blocked_reply()
            if blocked is not None:
                return blocked
        selected = (
            _areas(area_args, groups)
            if verb in {"start", "plan", "add", "team", "teamplan"} and area_args
            else None
        )
        if selected == () or (verb == "add" and not selected):
            return bot_reply("Välj minst ett giltigt område. " + ", ".join(groups.values()) + ".")
        service = MissionService()
        scope = {"actor": user.name, "channel": handler.channel, "peer_id": str(chat_id)}
        # Telegram retries a read turn using the same per-update task UUID.
        key = task_id if handler.channel == "telegram" else None
        if verb == "list":
            return _list_reply(service.list(**scope, limit=8))
        if verb == "teamplan":
            return _plan_reply(
                service.plan(
                    target,
                    actor=user.name,
                    team=True,
                    goal=goal,
                    groups=selected,
                    project=is_project,
                )
            )
        if verb == "plan":
            return _plan_reply(
                service.plan(target, actor=user.name, groups=selected, project=is_project)
            )
        if verb == "artifact":
            return _artifact_reply(
                args[0],
                service.artifact(args[0], version=int(args[1]) if len(args) > 1 else None, **scope),
            )
        if verb == "fork":
            item = service.fork(
                args[0], expected_version=int(args[1]), goal=goal, idempotency_key=key, **scope
            )
        elif verb == "revise":
            item = service.control(
                args[0],
                "revise",
                agent_id=args[1],
                expected_version=int(args[2]),
                goal=goal,
                idempotency_key=key,
                **scope,
            )
        elif verb == "team":
            item = service.start(
                target,
                team=True,
                goal=goal,
                groups=selected,
                project=is_project,
                idempotency_key=key,
                **scope,
            )
        elif verb == "steer":
            item = service.control(args[0], verb, goal=goal, idempotency_key=key, **scope)
        elif verb == "start":
            item = service.start(
                target, groups=selected, project=is_project, idempotency_key=key, **scope
            )
        elif verb in {"status", "history", "agents"}:
            item = service.get(args[0], **scope)
            if verb == "agents":
                return _agent_reply(item)
            if verb == "history":
                return _history_reply(item)
        else:
            item = service.control(args[0], verb, groups=selected, idempotency_key=key, **scope)
        return _status_reply(
            item, available_groups(user.name, item["site_id"]) if item.get("project") else GROUPS
        )
    except MissionError as exc:
        return bot_reply(str(exc))
    except PermissionError:
        return bot_reply("Du saknar behörighet för uppdraget.")
    except Exception as exc:
        _log.warning("Mission command failed (%s)", type(exc).__name__)
        return bot_reply(
            "Jag kunde inte bekräfta uppdragets status. Kontrollera /uppdrag list innan du försöker igen."
        )
