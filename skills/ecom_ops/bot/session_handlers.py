"""Private, explicitly scoped conversation controls shared by Telegram and Messenger."""

from __future__ import annotations

import re

from ecom_ops.orchestration.handoffs import REFERENCE

from .progress_events import clip_utf16
from .reply import bot_reply

HELP = (
    "/uppdrag session lista\n"
    "/uppdrag session agent <fråga> ger direktsvar eller delegerar\n"
    "/uppdrag session start <mål>\n"
    "/uppdrag session dialog <mål> låter teamet ställa följdfrågor\n"
    "/uppdrag session svara <ses-id> <revision> <ask-id> <svar>\n"
    "/uppdrag session visa <ses-id>\n"
    "/uppdrag session fråga <ses-id> <revision> <mål>\n"
    "/uppdrag session hämta <ses-id> <revision> <referens> <mål>\n"
    "/uppdrag session köa <ses-id> <revision> <mål>\n"
    "/uppdrag session stryk|först <ses-id> <revision> <q-id>\n"
    "/uppdrag session ändra <ses-id> <revision> <q-id> <mål>\n"
    "/uppdrag session fortsätt <ses-id> <revision>\n"
    "/uppdrag session variant <ses-id> <revision> <mål>\n"
    "/uppdrag session frigör <mis-id> <agent-id> <mål>\n"
    "/uppdrag session arkivera|öppna <ses-id> <revision>\n"
    "Varje ny tur kan använda upp till 24 modellanrop i skarp drift."
)

_SID = r"(ses-[a-f0-9]{12})"
_REV = r"([1-9][0-9]{0,7})"
_ACTIONS = {
    "lista": r"",
    "agent": r"(.+)",
    "start": r"(.+)",
    "dialog": r"(.+)",
    "svara": rf"{_SID}\s+{_REV}\s+(ask-[a-f0-9]{{12}})\s+(.+)",
    "visa": _SID,
    "hämta": rf"{_SID}\s+{_REV}\s+({REFERENCE})\s+(.+)",
    "fråga": rf"{_SID}\s+{_REV}\s+(.+)",
    "köa": rf"{_SID}\s+{_REV}\s+(.+)",
    "stryk": rf"{_SID}\s+{_REV}\s+(q-[a-f0-9]{{12}})",
    "först": rf"{_SID}\s+{_REV}\s+(q-[a-f0-9]{{12}})",
    "ändra": rf"{_SID}\s+{_REV}\s+(q-[a-f0-9]{{12}})\s+(.+)",
    "fortsätt": rf"{_SID}\s+{_REV}",
    "variant": rf"{_SID}\s+{_REV}\s+(.+)",
    "frigör": r"(mis-[a-f0-9]{12})\s+(agent-[1-9]-[1-9](?:-peer)?)\s+(.+)",
    "arkivera": rf"{_SID}\s+{_REV}",
    "öppna": rf"{_SID}\s+{_REV}",
}


def parse(body):
    """Use the same strict grammar before the inbox and during dispatch."""
    from ecom_ops.orchestration.protocol import clean_goal
    from ecom_ops.orchestration.state import MissionError

    parts = body.split(maxsplit=2)
    if len(parts) < 2:
        return None
    action = parts[1].lower()
    if action not in _ACTIONS:
        return None
    match = re.fullmatch(_ACTIONS[action], parts[2] if len(parts) == 3 else "", re.S)
    if not match:
        return None
    values = list(match.groups())
    if action == "svara":
        from ecom_ops.orchestration.clarifications import clean_answer

        try:
            values[-1] = clean_answer(values[-1])
        except MissionError:
            return None
    if action in (
        "agent",
        "start",
        "dialog",
        "fråga",
        "variant",
        "frigör",
        "köa",
        "ändra",
        "hämta",
    ):
        try:
            values[-1] = clean_goal(values[-1])
        except MissionError:
            return None
    return action, values


def handle(handler, chat_id, actor, task_id, body):
    from ecom_ops.orchestration.sessions import SessionService
    from ecom_ops.orchestration.state import MissionError

    parsed = parse(body)
    if not parsed:
        return bot_reply(HELP)
    action, values = parsed
    if action not in ("visa", "lista"):
        blocked = handler._mutations_blocked_reply()
        if blocked is not None:
            return blocked
    scope = dict(actor=actor, channel=handler.channel, peer_id=str(chat_id))
    key = task_id if handler.channel == "telegram" else None
    try:
        svc = SessionService()
        if action == "lista":
            rows = svc.sessions(**scope, limit=8)
            lines = [s["id"] + " · " + s["title"] for s in rows]
            return bot_reply(
                "\n".join(lines + ["/uppdrag session visa <ses-id>"]) if lines else HELP
            )
        if action in ("agent", "start", "dialog", "frigör"):
            origin = dict(mission_id=values[0], agent_id=values[1]) if action == "frigör" else {}
            s = svc.create_session(
                **scope,
                **origin,
                solo=action == "agent",
                interactive=action == "dialog",
                goal=values[-1],
                idempotency_key=key,
            )
        elif action == "svara":
            s = svc.answer(
                values[0],
                **scope,
                expected_revision=int(values[1]),
                question_id=values[2],
                text=values[3],
                idempotency_key=key,
            )
        elif action == "visa":
            s = svc.session(values[0], **scope)
        elif action in ("köa", "stryk", "först", "ändra", "fortsätt"):
            operation = {
                "köa": "queue",
                "stryk": "unqueue",
                "först": "prioritize",
                "ändra": "edit_queue",
                "fortsätt": "resume_queue",
            }[action]
            s = svc.queue_message(
                values[0],
                operation,
                **scope,
                expected_revision=int(values[1]),
                goal=values[-1] if action in ("köa", "ändra") else None,
                message_id=values[2] if action in ("stryk", "först", "ändra") else None,
                idempotency_key=key,
            )
        elif action == "hämta":
            s = svc.send(
                values[0],
                **scope,
                expected_revision=int(values[1]),
                collect=[values[2]],
                goal=values[3],
                idempotency_key=key,
            )
        elif action in ("fråga", "variant"):
            run = svc.send if action == "fråga" else svc.fork_session
            s = run(
                values[0],
                **scope,
                expected_revision=int(values[1]),
                goal=values[2],
                idempotency_key=key,
            )
        else:
            s = svc.manage(
                values[0],
                "archive" if action == "arkivera" else "reopen",
                **scope,
                expected_revision=int(values[1]),
            )
    except MissionError as exc:
        return bot_reply(str(exc))
    except Exception:
        return bot_reply(
            "Kunde inte bekräfta sessionens status. Kontrollera /uppdrag session lista."
        )
    return bot_reply(_format(s))


def _format(s):
    sid = s["id"]
    rev = s["revision"]
    title = "Simulerad session" if s["mode"] == "mock" else "Agentsession"
    lines = [f"{title} · {sid} · revision {rev}", s["title"]]
    if s["archived"]:
        lines.append("Arkiverad.")
    if "answer" in s["available_actions"]:
        lines.append("Agenten behöver ditt svar. Utelämna kunduppgifter och hemligheter.")
        for item in s["turns"][-1].get("questions", []):
            if item["open"]:
                lines.append(item["label"] + " · " + item["question"])
                if item["choices"]:
                    lines.append(" · ".join(item["choices"]))
                lines.append(f"/uppdrag session svara {sid} {rev} {item['id']} <svar>")
    for turn in s["turns"][-4:]:
        lines.append(f"{turn['mission_id']} · {turn['goal']}")
    if s["turns"]:
        latest = s["turns"][-1]
        mid = latest["mission_id"]
        if latest["response"]:
            lines.extend(["Direktsvar utan oberoende granskning", latest["response"]])
        if latest["analysis"]:
            lines.extend([latest["analysis"], latest["advice"]])
        lines.append(f"/uppdrag status {mid}")
        if latest["artifact_version"]:
            lines.append(f"/uppdrag förslag {mid} {latest['artifact_version']}")
    if s.get("children"):
        lines.append("Undersessioner")
        for child in s["children"][:4]:
            lines.append(f"{child['id']} · {child['status']}")
            ref = child.get("reference") or child.get("wait_reference")
            if ref and "send" in s["available_actions"]:
                if child.get("wait_reference"):
                    lines.append("Starta en ny granskning när förslaget är klart")
                lines.append(f"/uppdrag session hämta {sid} {rev} {ref} <mål>")
    if waiting := s.get("awaiting"):
        if waiting["state"] == "waiting":
            lines.append(f"Väntar på {len(waiting['mission_ids'])} av {waiting['total']} förslag.")
        elif waiting["state"] == "ready":
            lines.append("Alla förslag är klara. Du kan fortsätta kön.")
        else:
            lines.append(
                "Ett valt uppdrag har ändrats eller saknar förslag. Stryk frågan och välj på nytt."
            )
    if s.get("pending"):
        lines.append("I kö:")
        lines.extend(item["id"] + " · " + item["goal"] for item in s["pending"])
        lines.append(f"/uppdrag session stryk {sid} {rev} <q-id>")
    for action, verb in (
        ("queue", "köa"),
        ("resume_queue", "fortsätt"),
        ("send", "fråga"),
        ("fork", "variant"),
        ("reopen", "öppna"),
        ("archive", "arkivera"),
    ):
        if action in s["available_actions"]:
            tail = " <mål>" if action in ("send", "fork", "queue") else ""
            lines.append(f"/uppdrag session {verb} {sid} {rev}{tail}")
    lines.append(f"/uppdrag session visa {sid}")
    return clip_utf16("\n".join(lines), 3400)
