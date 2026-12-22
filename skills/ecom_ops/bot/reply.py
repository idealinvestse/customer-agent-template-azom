"""Structured bot replies — channel-neutral actions + Telegram markup."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ecom_ops.bot.dashboard_links import case_detail_url, cases_list_url, link_footer
from ecom_ops.research.clarifier import is_research_clarify_category

_WORKSPACE_PNG = re.compile(
    r"^(?:base|work|live|preview|change|focus|compare)-(?:desktop|mobile)\.png$"
)
_SAFE_SITE_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_REVIEW_DIR_RE = re.compile(r"^(?:wr|pv)-[a-z0-9][a-z0-9_-]{0,31}$")
_CLARIFY_ID_RE = re.compile(r"^cl-[0-9a-f]{12}$")
_QUICK_REPLY_ID_RE = re.compile(r"^qr-[0-9a-f]{12}$")
_WP_PLAN_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
_MAX_ATTACHMENTS = 6


@dataclass
class ActionButton:
    """Postback button (payload) or URL handoff (url). Exactly one of payload/url."""

    label: str
    payload: str | None = None
    url: str | None = None

    def __post_init__(self) -> None:
        has_p = bool(self.payload)
        has_u = bool(self.url)
        if has_p == has_u:
            raise ValueError("ActionButton requires exactly one of payload or url")


@dataclass
class ActionMarkup:
    rows: list[list[ActionButton]] = field(default_factory=list)


@dataclass
class BotReply:
    """Reply payload for chat transports (Telegram / Messenger)."""

    text: str
    reply_markup: dict[str, Any] | None = None
    actions: ActionMarkup | None = None
    needs_typing: bool = False
    attachments: tuple[str, ...] = ()
    degraded_reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.text

    def __contains__(self, item: object) -> bool:
        return item in self.text

    def lower(self) -> str:
        return self.text.lower()

    def splitlines(self, keepends: bool = False) -> list[str]:
        return self.text.splitlines(keepends=keepends)


def actions_to_telegram_markup(actions: ActionMarkup | None) -> dict[str, Any] | None:
    """Render ActionMarkup as Telegram InlineKeyboardMarkup (postbacks only + URL as url buttons)."""
    if not actions or not actions.rows:
        return None
    rows: list[list[dict[str, str]]] = []
    for row in actions.rows:
        tg_row: list[dict[str, str]] = []
        for btn in row:
            if btn.url:
                tg_row.append({"text": btn.label, "url": btn.url})
            elif btn.payload:
                tg_row.append({"text": btn.label, "callback_data": btn.payload})
        if tg_row:
            rows.append(tg_row)
    if not rows:
        return None
    return {"inline_keyboard": rows}


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    """Build Telegram InlineKeyboardMarkup from (label, callback_data) rows."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row]
            for row in rows
        ]
    }


def markup_from_postback_rows(rows: list[list[tuple[str, str]]]) -> tuple[ActionMarkup, dict[str, Any]]:
    """Convenience: postback-only rows → actions + telegram markup."""
    actions = ActionMarkup(
        rows=[
            [ActionButton(label=lab, payload=data) for lab, data in row]
            for row in rows
        ]
    )
    return actions, inline_keyboard(rows)


def telegram_markup_to_actions(markup: dict[str, Any] | None) -> ActionMarkup | None:
    """Reverse-parse Telegram InlineKeyboardMarkup into ActionMarkup."""
    if not markup or not isinstance(markup, dict):
        return None
    rows_out: list[list[ActionButton]] = []
    for row in markup.get("inline_keyboard") or []:
        if not isinstance(row, list):
            continue
        btns: list[ActionButton] = []
        for cell in row:
            if not isinstance(cell, dict):
                continue
            label = str(cell.get("text") or "…")[:64]
            if cell.get("url"):
                btns.append(ActionButton(label=label, url=str(cell["url"])))
            elif cell.get("callback_data"):
                btns.append(ActionButton(label=label, payload=str(cell["callback_data"])))
        if btns:
            rows_out.append(btns)
    return ActionMarkup(rows=rows_out) if rows_out else None


def yes_no_actions(*, yes_data: str, no_data: str) -> ActionMarkup:
    return ActionMarkup(
        rows=[
            [
                ActionButton(label="Ja", payload=yes_data),
                ActionButton(label="Nej", payload=no_data),
            ]
        ]
    )


def proposal_confirm_actions(proposal_id: str) -> ActionMarkup:
    """Build Ja/Nej buttons bound to a durable proposal id."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = str(proposal_id or "").strip()
    return yes_no_actions(
        yes_data=build_callback("proposal_yes", pid),
        no_data=build_callback("proposal_no", pid),
    )


def _validate_wp_plan_id(plan_id: str) -> str:
    from ecom_ops.bot.callback_registry import wpreview_payload_prefixes

    pid = str(plan_id or "").strip().lower()
    if _WP_PLAN_TOKEN_RE.fullmatch(pid) is None:
        raise ValueError(f"Invalid plan_id: {plan_id!r}")
    for prefix in wpreview_payload_prefixes():
        if len(f"{prefix}{pid}".encode()) > 64:
            raise ValueError(f"plan_id exceeds callback limit: {plan_id!r}")
    return pid


def wp_staging_push_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
) -> ActionMarkup:
    """Build Messenger/Telegram-safe actions (<=3 buttons, <=20 chars) for staging deploy."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    rows: list[list[ActionButton]] = [
        [
            ActionButton(label="Skicka till staging", payload=build_callback("wpreview_stg_push", pid)),
            ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
        ]
    ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_staging_review_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
    staging_url: str | None = None,
) -> ActionMarkup:
    """Build Messenger/Telegram-safe actions (<=3 buttons, <=20 chars) for staging sign-off."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    rows: list[list[ActionButton]] = [
        [
            ActionButton(label="Godkänn staging", payload=build_callback("wpreview_stg_ok", pid)),
            ActionButton(label="Begär ändring", payload=build_callback("wpreview_stg_no", pid)),
        ]
    ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    elif staging_url and staging_url.startswith("https://"):
        rows.append([ActionButton(label="Testa på staging", url=staging_url)])
    return ActionMarkup(rows=rows)


def wp_staging_global_confirm_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
) -> ActionMarkup:
    """Build explicit global-scope staging sign-off buttons (<=3 btns, <=20 chars)."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    rows: list[list[ActionButton]] = [
        [
            ActionButton(label="Godkänn globalt", payload=build_callback("wpreview_stg_ok_global", pid)),
            ActionButton(label="Begär ändring", payload=build_callback("wpreview_stg_no", pid)),
        ]
    ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_criterion_review_actions(
    plan_id: str,
    criterion_code: str,
    *,
    review_url: str | None = None,
) -> ActionMarkup:
    """Build Messenger/Telegram-safe actions (<=3 buttons, <=20 chars) for one manual criterion."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    code = str(criterion_code or "").strip().lower()
    rows: list[list[ActionButton]] = [
        [
            ActionButton(label="Godkänn kriterium", payload=build_callback("wpreview_crit_ok", pid, code)),
            ActionButton(label="Avvisa kriterium", payload=build_callback("wpreview_crit_no", pid, code)),
        ]
    ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_criterion_reviews_actions(
    plan_id: str,
    criterion_codes: list[str],
    *,
    review_url: str | None = None,
    max_criteria: int = 4,
) -> ActionMarkup:
    """Build approve/reject button rows for several pending criteria (capped)."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    rows: list[list[ActionButton]] = []
    seen: set[str] = set()
    for raw_code in list(criterion_codes or [])[:max_criteria]:
        code = str(raw_code or "").strip().lower()
        if not code or code in seen:
            continue
        seen.add(code)
        rows.append(
            [
                ActionButton(label="Godkänn kriterium", payload=build_callback("wpreview_crit_ok", pid, code)),
                ActionButton(label="Avvisa kriterium", payload=build_callback("wpreview_crit_no", pid, code)),
            ]
        )
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_staging_promote_actions(
    review_url: str | None,
    *,
    plan_id: str | None = None,
    allow_chat_promote_prep: bool = False,
    include_verify: bool = False,
) -> ActionMarkup | None:
    """Build Dashboard URL button and optional Oscar 2-step prod-prep / verify actions (<=3 btns, <=20 chars)."""
    from ecom_ops.bot.callback_registry import build_callback

    if plan_id and allow_chat_promote_prep:
        pid = _validate_wp_plan_id(plan_id)
        rows: list[list[ActionButton]] = [
            [
                ActionButton(label="Förbered prod", payload=build_callback("wpreview_prod_prep", pid)),
                ActionButton(label="Validera staging", payload=build_callback("wpreview_verify", pid)),
            ]
        ]
        if review_url:
            rows.append([ActionButton(label="Promovera Dashboard", url=review_url)])
        return ActionMarkup(rows=rows)
    if plan_id and include_verify:
        pid = _validate_wp_plan_id(plan_id)
        row: list[ActionButton] = [
            ActionButton(label="Validera deploy", payload=build_callback("wpreview_verify", pid))
        ]
        if review_url:
            row.append(ActionButton(label="Promovera Dashboard", url=review_url))
        return ActionMarkup(rows=[row])
    if not review_url:
        return None
    return ActionMarkup(rows=[[ActionButton(label="Promovera Dashboard", url=review_url)]])


def wp_prod_promote_confirm_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
    has_page_draft: bool = False,
    allow_page_publish: bool = False,
    is_existing_page: bool = False,
) -> ActionMarkup:
    """Build explicit 2nd-step SHA-pinned production promote confirmation buttons (<=3 btns, <=20 chars)."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    if has_page_draft and allow_page_publish:
        pub_label = "Uppdatera sida" if is_existing_page else "Publicera sida"
        rows: list[list[ActionButton]] = [
            [
                ActionButton(label="Prod-utkast", payload=build_callback("wpreview_prod_promote", pid)),
                ActionButton(label=pub_label, payload=build_callback("wpreview_prod_promote_publish", pid)),
                ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
            ]
        ]
    else:
        rows = [
            [
                ActionButton(label="Bekräfta prod", payload=build_callback("wpreview_prod_promote", pid)),
                ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
            ]
        ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_prod_promote_global_confirm_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
    has_page_draft: bool = False,
    allow_page_publish: bool = False,
) -> ActionMarkup:
    """Build explicit 2nd-step global-scope production promote buttons (<=3 btns, <=20 chars)."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    if has_page_draft and allow_page_publish:
        rows: list[list[ActionButton]] = [
            [
                ActionButton(
                    label="Global prod-utkast",
                    payload=build_callback("wpreview_prod_promote_global", pid),
                ),
                ActionButton(
                    label="Global + publicera",
                    payload=build_callback("wpreview_prod_promote_global_publish", pid),
                ),
            ],
            [ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid))],
        ]
    else:
        rows = [
            [
                ActionButton(
                    label="Bekräfta global prod",
                    payload=build_callback("wpreview_prod_promote_global", pid),
                ),
                ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
            ]
        ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_post_deploy_verify_actions(
    plan_id: str,
    *,
    target: str = "production",
    review_url: str | None = None,
    allow_chat_promote_prep: bool = False,
    rollback_url: str | None = None,
) -> ActionMarkup:
    """Build post-deploy verification action menu (<=3 btns, <=20 chars)."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    verify_label = "Validera prod" if target == "production" else "Validera staging"
    row1: list[ActionButton] = [
        ActionButton(label=verify_label, payload=build_callback("wpreview_verify", pid))
    ]
    if allow_chat_promote_prep:
        row1.append(ActionButton(label="Förbered prod", payload=build_callback("wpreview_prod_prep", pid)))
    rows: list[list[ActionButton]] = [row1]
    row2: list[ActionButton] = []
    if rollback_url:
        row2.append(ActionButton(label="Återställ (Web)", url=rollback_url))
    if review_url and len(row1) + len(row2) < 3:
        row2.append(ActionButton(label="Öppna granskning", url=review_url))
    if row2:
        rows.append(row2)
    return ActionMarkup(rows=rows)


def wp_staging_blocked_actions(review_url: str | None) -> ActionMarkup | None:
    """Build non-mutating Dashboard URL button when staging deploy is disabled or unprovisioned."""
    if not review_url:
        return None
    return ActionMarkup(rows=[[ActionButton(label="Öppna granskning", url=review_url)]])


def wp_partial_deploy_actions(
    plan_id: str,
    *,
    has_batch: bool = True,
) -> ActionMarkup:
    """Build bounded (<=3 btns, <=20 chars) partial-deploy recovery buttons."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    row1: list[ActionButton] = [
        ActionButton(label="Granska ändringar", payload=build_callback("wpreview_changes", pid)),
        ActionButton(label="Verifiera läge", payload=build_callback("wpreview_verify", pid)),
    ]
    rows: list[list[ActionButton]] = [row1]
    if has_batch:
        rows.append(
            [ActionButton(label="Förhandsvisa återst.", payload=build_callback("wpreview_rb_prev", pid))]
        )
    return ActionMarkup(rows=rows)


def wp_direct_deploy_actions(
    plan_id: str,
    *,
    target_env: str = "production",
    review_url: str | None = None,
) -> ActionMarkup:
    """Build 1-click backup-protected deploy buttons (<=3 btns, <=20 chars)."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    deploy_label = "Skicka till staging" if str(target_env or "").lower() == "staging" else "Skicka till prod"
    rows: list[list[ActionButton]] = [
        [
            ActionButton(label=deploy_label, payload=build_callback("wpreview_deploy_live", pid)),
            ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
        ]
    ]
    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def wp_post_deploy_rollback_actions(
    plan_id: str,
    *,
    change_id: str = "",
    review_url: str | None = None,
    change_url: str | None = None,
) -> ActionMarkup | None:
    """Build 1-click rollback button + optional Change Vault / Review URL buttons."""
    from ecom_ops.bot.callback_registry import build_callback

    del plan_id
    rows: list[list[ActionButton]] = []
    cid = str(change_id or "").strip().lower()
    row1: list[ActionButton] = []
    if re.fullmatch(r"chg-[0-9a-f]{12}", cid):
        row1.append(ActionButton(label="Återställ backup", payload=build_callback("wprollback_exec", cid)))
    if change_url:
        row1.append(ActionButton(label="Öppna ändring", url=change_url))
    elif review_url:
        row1.append(ActionButton(label="Öppna granskning", url=review_url))
    if row1:
        rows.append(row1)
    if change_url and review_url and len(row1) < 2:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows) if rows else None


def wp_push_draft_actions(plan_id: str) -> ActionMarkup:
    """Build HITL button pair for pushing a verified page draft to WP status=draft."""
    from ecom_ops.bot.callback_registry import build_callback

    pid = _validate_wp_plan_id(plan_id)
    return ActionMarkup(
        rows=[
            [
                ActionButton(
                    label="📝 Skicka WP-utkast",
                    payload=build_callback("wpreview_push_draft", pid),
                ),
                ActionButton(label="❌ Avbryt", payload=build_callback("wpreview_no", pid)),
            ]
        ]
    )


def wp_review_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
    include_stage: bool = True,
    include_push_draft: bool = False,
    include_staging_push: bool = False,
) -> ActionMarkup:
    """Build channel-neutral WP review actions (staging, optional draft push, dashboard URL)."""
    from ecom_ops.bot.callback_registry import build_callback

    if include_staging_push:
        return wp_staging_push_actions(plan_id, review_url=review_url)
    pid = _validate_wp_plan_id(plan_id)
    rows: list[list[ActionButton]] = []
    if include_stage:
        rows.append(
            [
                ActionButton(
                    label="Stagea till staging",
                    payload=build_callback("wpreview_stage", pid),
                ),
                ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
            ]
        )
        if include_push_draft:
            rows.append(
                [
                    ActionButton(
                        label="📝 Skicka WP-utkast",
                        payload=build_callback("wpreview_push_draft", pid),
                    )
                ]
            )
    elif include_push_draft:
        rows.append(
            [
                ActionButton(
                    label="📝 Skicka WP-utkast",
                    payload=build_callback("wpreview_push_draft", pid),
                ),
                ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid)),
            ]
        )
    else:
        rows.append([ActionButton(label="Avbryt", payload=build_callback("wpreview_no", pid))])

    if review_url:
        rows.append([ActionButton(label="Öppna granskning", url=review_url)])
    return ActionMarkup(rows=rows)


def bound_action_markup(
    actions: ActionMarkup | None,
    *,
    bound_proposal_id: str | None = None,
) -> ActionMarkup | None:
    """Optionally bind primary mutating action payloads to ``proposal:yes:<id>``."""
    pid = str(bound_proposal_id or "").strip()
    if not actions or not pid:
        return actions
    new_rows: list[list[ActionButton]] = []
    rebound = False
    for row in actions.rows:
        new_row: list[ActionButton] = []
        for btn in row:
            payload = btn.payload or ""
            if (
                not rebound
                and payload.startswith(("order:set:", "cases:approve:", "product:desc:"))
            ):
                new_row.append(ActionButton(label=btn.label, payload=f"proposal:yes:{pid}"))
                rebound = True
            else:
                new_row.append(btn)
        new_rows.append(new_row)
    return ActionMarkup(rows=new_rows)


def clarification_actions(
    clarify_id: str,
    proposal: Any,
    *,
    dialog_kind: str | None = None,
) -> ActionMarkup:
    """Build channel-neutral clarify buttons bound to a ``cl-<hex12>`` token."""
    cid = str(clarify_id or "").strip()
    if _CLARIFY_ID_RE.fullmatch(cid) is None:
        raise ValueError(f"Invalid clarify_id: {clarify_id!r}")

    if isinstance(proposal, dict):
        mode = str(proposal.get("mode") or "options").strip().lower()
        raw_options = list(proposal.get("options") or ())
        prop_kind = str(proposal.get("dialog_kind") or "").strip().lower()
        prop_cat = str(proposal.get("category") or "").strip().lower()
    else:
        mode = str(getattr(proposal, "mode", "options") or "options").strip().lower()
        raw_options = list(getattr(proposal, "options", ()) or ())
        prop_kind = str(getattr(proposal, "dialog_kind", "") or "").strip().lower()
        prop_cat = str(getattr(proposal, "category", "") or "").strip().lower()

    if dialog_kind is not None:
        resolved_kind = "research" if str(dialog_kind).strip().lower() == "research" else "change"
    elif prop_kind == "research" or is_research_clarify_category(prop_cat):
        resolved_kind = "research"
    else:
        resolved_kind = "change"

    if mode == "confirm" or not raw_options:
        confirm_label = (
            "✅ Starta research"
            if resolved_kind == "research"
            else "✅ Kör"
        )
        return ActionMarkup(
            rows=[
                [ActionButton(confirm_label, payload=f"clarify:go:{cid}")],
                [
                    ActionButton("✍️ Justera", payload=f"clarify:other:{cid}"),
                    ActionButton("✖️ Avbryt", payload=f"clarify:cancel:{cid}"),
                ],
            ]
        )

    rows: list[list[ActionButton]] = []
    for idx, opt in enumerate(raw_options[:4], start=1):
        if isinstance(opt, dict):
            raw_id = str(opt.get("id") or "")
            raw_label = str(opt.get("label") or f"Alternativ {idx}")
            recommended = bool(opt.get("recommended", False))
        else:
            raw_id = str(getattr(opt, "id", "") or "")
            raw_label = str(getattr(opt, "label", "") or f"Alternativ {idx}")
            recommended = bool(getattr(opt, "recommended", False))

        opt_id = re.sub(r"[^a-z0-9_-]+", "", raw_id.strip().lower())[:12] or str(idx)
        payload = f"clarify:pick:{cid}:{opt_id}"
        if len(payload.encode("utf-8")) > 64:
            opt_id = str(idx)
            payload = f"clarify:pick:{cid}:{opt_id}"

        clean_label = " ".join(raw_label.split()) or f"Alternativ {idx}"
        if resolved_kind == "research":
            if recommended:
                label = f"⭐ {clean_label[:18].rstrip()}"[:20]
            else:
                label = clean_label[:20].rstrip()
        else:
            if recommended:
                label = f"⭐ {clean_label[:18].rstrip()}"[:20] if len(clean_label) <= 24 else f"⭐ {clean_label}"[:48]
            else:
                label = clean_label[:48]
        rows.append([ActionButton(label=label, payload=payload)])

    rows.append(
        [
            ActionButton("✍️ Eget svar", payload=f"clarify:other:{cid}"),
            ActionButton("✖️ Avbryt", payload=f"clarify:cancel:{cid}"),
        ]
    )
    return ActionMarkup(rows=rows)


def quick_reply_actions(
    qr_id: str,
    qr_set: Any,
    *,
    extra_url_button: ActionButton | None = None,
) -> ActionMarkup:
    """Build channel-neutral 1–2 quick-reply buttons bound to a ``qr-<hex12>`` token.

    Payload format is ``qr:<qr_id>:<opt.id>`` (strictly 20 UTF-8 bytes <= 64B).
    Telegram layout places 2 buttons on one row when combined labels <= 28 chars,
    otherwise stacked one per row; an optional URL button is appended as the bottom row.
    """
    qid = str(qr_id or "").strip().lower()
    if _QUICK_REPLY_ID_RE.fullmatch(qid) is None:
        raise ValueError(f"Invalid qr_id: {qr_id!r}")

    if isinstance(qr_set, dict):
        raw_options = list(qr_set.get("options") or ())
        qr_source = str(qr_set.get("source") or "").strip()
    else:
        raw_options = list(getattr(qr_set, "options", ()) or ())
        qr_source = str(getattr(qr_set, "source", "") or "").strip()

    opt_cap = 3 if qr_source == "blocker_recovery" else 2
    valid_ids = {"1", "2", "3"} if qr_source == "blocker_recovery" else {"1", "2"}
    buttons: list[ActionButton] = []
    for idx, opt in enumerate(raw_options[:opt_cap], start=1):
        if isinstance(opt, dict):
            raw_id = str(opt.get("id") or idx).strip()
            raw_label = str(opt.get("label") or "").strip()
        else:
            raw_id = str(getattr(opt, "id", idx) or idx).strip()
            raw_label = str(getattr(opt, "label", "") or "").strip()
        opt_id = raw_id if raw_id in valid_ids else str(idx)
        payload = f"qr:{qid}:{opt_id}"
        encoded_len = len(payload.encode("utf-8"))
        if encoded_len != 20 or encoded_len > 64:
            raise ValueError(f"Invalid quick-reply callback payload: {payload!r}")
        label = " ".join(raw_label.split())[:20].rstrip()
        if not label:
            continue
        buttons.append(ActionButton(label=label, payload=payload))

    if not buttons:
        raise ValueError("quick_reply_actions requires at least 1 valid option")

    if len(buttons) == 3:
        if (len(buttons[0].label) + len(buttons[1].label)) <= 28:
            rows = [[buttons[0], buttons[1]], [buttons[2]]]
        else:
            rows = [[btn] for btn in buttons]
    elif len(buttons) == 2 and (len(buttons[0].label) + len(buttons[1].label)) <= 28:
        rows = [[buttons[0], buttons[1]]]
    else:
        rows = [[btn] for btn in buttons]

    if extra_url_button is not None and extra_url_button.url:
        rows.append([extra_url_button])

    return ActionMarkup(rows=rows)


def yes_no_keyboard(*, yes_data: str, no_data: str) -> dict[str, Any]:
    return actions_to_telegram_markup(
        yes_no_actions(yes_data=yes_data, no_data=no_data)
    ) or inline_keyboard([[("Ja", yes_data), ("Nej", no_data)]])


def approve_case_actions(case_id: str) -> ActionMarkup:
    """Postbacks use id8; dashboard URL prefers full case id when provided."""
    full = str(case_id or "").strip()
    id8 = full[:8]
    rows: list[list[ActionButton]] = [
        [
            ActionButton(label=f"Visa {id8}", payload=f"cases:show:{id8}"),
            ActionButton(label="Godkänn & skicka", payload=f"cases:approve:{id8}"),
        ]
    ]
    dash = case_detail_url(full)
    if dash:
        rows.append([ActionButton(label="Öppna i dashboard", url=dash)])
    return ActionMarkup(rows=rows)


def approve_case_keyboard(case_id8: str) -> dict[str, Any]:
    return actions_to_telegram_markup(approve_case_actions(case_id8)) or inline_keyboard(
        [
            [
                (f"Visa {case_id8}", f"cases:show:{case_id8}"),
                (f"Godkänn & skicka {case_id8}", f"cases:approve:{case_id8}"),
            ]
        ]
    )


def triage_cases_actions(case_id8s: list[str]) -> ActionMarkup | None:
    """Up to 3 suggest cases — show-only buttons so drafts are reviewed before approval."""
    ids = [c for c in case_id8s if c][:3]
    if not ids:
        return None
    rows: list[list[ActionButton]] = []
    # Keep <=2 case buttons so a dashboard URL fits under Messenger's 3-button cap.
    for id8 in ids[:2]:
        rows.append(
            [ActionButton(label=f"Visa {id8[:8]}", payload=f"cases:show:{id8[:8]}")]
        )
    dash = cases_list_url(suggest=True)
    if dash:
        rows.append([ActionButton(label="★ i dashboard", url=dash)])
    return ActionMarkup(rows=rows)


def triage_cases_keyboard(case_id8s: list[str]) -> dict[str, Any] | None:
    actions = triage_cases_actions(case_id8s)
    return actions_to_telegram_markup(actions) if actions else None


def _clip_utf8_bytes(text: str, max_bytes: int) -> str:
    """Clip ``text`` so its UTF-8 encoding does not exceed ``max_bytes``."""
    raw = str(text or "")
    if len(raw.encode("utf-8")) <= max_bytes:
        return raw
    out: list[str] = []
    used = 0
    for ch in raw:
        b = len(ch.encode("utf-8"))
        if used + b > max_bytes:
            break
        out.append(ch)
        used += b
    return "".join(out)


def order_status_confirm_actions(order_id: str, status: str) -> ActionMarkup:
    oid = _clip_utf8_bytes(str(order_id)[:12], 16)
    max_status_bytes = max(1, 64 - len(f"order:set:{oid}:".encode()))
    st = _clip_utf8_bytes(str(status)[:20], max_status_bytes)
    return ActionMarkup(
        rows=[
            [
                ActionButton(label=f"Bekräfta {oid}→{st}"[:20], payload=f"order:set:{oid}:{st}"),
                ActionButton(label="Avbryt", payload="order:cancel"),
            ]
        ]
    )


def order_status_confirm_keyboard(order_id: str, status: str) -> dict[str, Any]:
    actions = order_status_confirm_actions(order_id, status)
    return (
        actions_to_telegram_markup(actions)
        or inline_keyboard(
            [
                [
                    (actions.rows[0][0].label, actions.rows[0][0].payload or "order:cancel"),
                    ("Avbryt", "order:cancel"),
                ]
            ]
        )
    )


def product_desc_confirm_actions(product_id: str, *, publish: bool = False) -> ActionMarkup:
    pid = _clip_utf8_bytes(str(product_id or "0")[:12], 16)
    flag = "1" if publish else "0"
    return ActionMarkup(
        rows=[
            [
                ActionButton(label=f"Generera {pid}", payload=f"product:desc:{pid}:{flag}"),
                ActionButton(label="Avbryt", payload="product:cancel"),
            ]
        ]
    )


def product_desc_confirm_keyboard(product_id: str, *, publish: bool = False) -> dict[str, Any]:
    actions = product_desc_confirm_actions(product_id, publish=publish)
    return (
        actions_to_telegram_markup(actions)
        or inline_keyboard(
            [
                [
                    (
                        f"Generera produkt {str(product_id or '0')[:12]}",
                        actions.rows[0][0].payload or "product:cancel",
                    ),
                    ("Avbryt", "product:cancel"),
                ]
            ]
        )
    )


def as_reply(value: str | BotReply) -> BotReply:
    if isinstance(value, BotReply):
        if value.actions and not value.reply_markup:
            value.reply_markup = actions_to_telegram_markup(value.actions)
        elif value.reply_markup and not value.actions:
            value.actions = telegram_markup_to_actions(value.reply_markup)
        return value
    return BotReply(text=str(value or ""))


def bot_reply(
    text: str,
    *,
    actions: ActionMarkup | None = None,
    reply_markup: dict[str, Any] | None = None,
    needs_typing: bool = False,
    attachments: tuple[str, ...] = (),
    degraded_reason: str = "",
    meta: dict[str, Any] | None = None,
) -> BotReply:
    """Build BotReply with actions and telegram markup kept in sync."""
    if actions and not reply_markup:
        reply_markup = actions_to_telegram_markup(actions)
    elif reply_markup and not actions:
        actions = telegram_markup_to_actions(reply_markup)
    return BotReply(
        text=text,
        actions=actions,
        reply_markup=reply_markup,
        needs_typing=needs_typing,
        attachments=attachments,
        degraded_reason=str(degraded_reason or "").strip()[:80],
        meta=dict(meta or {}),
    )


def safe_workspace_attachments(
    paths: Iterable[str | Path],
    *,
    data_dir: Path | None = None,
) -> tuple[str, ...]:
    """Validate and deduplicate sandbox screenshot PNGs inside wp_workspaces/<site>/<wr|pv>/artifacts."""
    root_raw = data_dir or os.environ.get("AZOM_DATA_DIR", ".azom-data") or ".azom-data"
    base_root = (Path(root_raw) / "wp_workspaces").resolve()
    accepted: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if not raw or (isinstance(raw, str) and not raw.strip()):
            continue
        p = Path(raw)
        try:
            if p.is_symlink():
                continue
            resolved = p.resolve()
            try:
                rel = resolved.relative_to(base_root)
            except ValueError:
                continue
            if len(rel.parts) != 4:
                continue
            site_part, review_part, art_part, file_part = rel.parts
            if _SAFE_SITE_DIR_RE.fullmatch(site_part) is None:
                continue
            if _SAFE_REVIEW_DIR_RE.fullmatch(review_part) is None:
                continue
            if art_part != "artifacts":
                continue
            if _WORKSPACE_PNG.fullmatch(file_part) is None:
                continue
            if not resolved.is_file():
                continue
            size = resolved.stat().st_size
            if not (0 < size <= _MAX_ATTACHMENT_BYTES):
                continue
            with resolved.open("rb") as fh:
                if fh.read(8) != _PNG_MAGIC:
                    continue
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        accepted.append(key)
        if len(accepted) >= _MAX_ATTACHMENTS:
            break
    return tuple(accepted)


def with_dashboard_footer(text: str, url: str | None) -> str:
    foot = link_footer(url)
    if not foot:
        return text
    if foot in text:
        return text
    return f"{text.rstrip()}\n\n{foot}"


def chunk_text(text: str, *, limit: int = 4000) -> list[str]:
    """Split text into Telegram-safe chunks (prefer newline boundaries)."""
    raw = text or ""
    if len(raw) <= limit:
        return [raw] if raw else [""]
    chunks: list[str] = []
    rest = raw
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    return chunks
