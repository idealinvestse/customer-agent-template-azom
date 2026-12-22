"""OpenClaw-compatible slash commands for Azom Telegram bot (datalasse-style)."""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ecom_ops import __version__
from ecom_ops.bot.mission_handlers import MISSION_HELP
from ecom_ops.bot.recovery import (
    FOOTER_CASE_NOT_FOUND,
    approve_fail_reply,
    approve_success_reply,
    case_not_found_text,
    empty_queue_text,
    with_recovery,
)
from ecom_ops.bot.reply import BotReply
from ecom_ops.bot.store import ConversationStore, clamp_messages
from ecom_ops.rbac import Permission
from ecom_ops.security import mask_email

log = logging.getLogger(__name__)

HandlerFn = Callable[["CommandContext"], str | BotReply]

_PINNED_CASE_APPROVAL: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("_PINNED_CASE_APPROVAL", default=None)
)


def set_pinned_case_approval(
    pin: dict[str, Any] | None,
) -> contextvars.Token[dict[str, Any] | None]:
    """Bind a callback's snapshotted approval payload for the current /cases approve dispatch."""
    return _PINNED_CASE_APPROVAL.set(pin)


def reset_pinned_case_approval(
    token: contextvars.Token[dict[str, Any] | None],
) -> None:
    """Restore the prior pinned-approval context variable."""
    _PINNED_CASE_APPROVAL.reset(token)


def _persist_case_session(
    ctx: CommandContext,
    case: Any,
    *,
    approval_snapshot: dict[str, Any] | None = None,
    clear_approval: bool = False,
) -> None:
    """Sticky case id + market (+ order + reviewed approval snapshot)."""
    from ecom_ops.order_context import woo_domain_from_market

    updates: dict[str, Any] = {"last_case_id8": case.id[:8]}
    market = woo_domain_from_market(getattr(case, "market", None))
    if market:
        updates["last_market"] = market
    if getattr(case, "order_id", None):
        updates["last_order_id"] = str(case.order_id)
    if approval_snapshot is not None:
        updates["last_case_approval"] = dict(approval_snapshot)
    elif clear_approval:
        updates["last_case_approval"] = None
    ctx.save_session(**updates)


@dataclass
class CommandContext:
    chat_id: str | int
    text: str
    args: str
    store: ConversationStore
    slots: dict[str, Any] = field(default_factory=dict)
    channel: str = "telegram"

    @property
    def session(self) -> dict[str, Any]:
        state = self.store.get(self.chat_id) or {}
        session = dict(state.get("session") or {})
        return session

    def save_session(self, **updates: Any) -> None:
        def _mutate(prev: dict[str, Any]) -> dict[str, Any]:
            state = dict(prev) if prev else {
                "flow": None,
                "step": None,
                "slots": {},
                "messages": [],
                "tool_digest": "",
                "updated_at": 0,
            }
            session = dict(state.get("session") or {})
            session.update(updates)
            state["session"] = session
            state["messages"] = clamp_messages(state.get("messages"))
            state["tool_digest"] = str(state.get("tool_digest") or "")
            # preserve flow if mid-dialog
            return state

        update_atomic = getattr(self.store, "update_atomic", None)
        if callable(update_atomic):
            update_atomic(self.chat_id, _mutate)
            return
        prev = self.store.get(self.chat_id) or {}
        self.store.set(self.chat_id, _mutate(prev))


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    handler: HandlerFn
    aliases: tuple[str, ...] = ()
    permission: Permission | None = None


def _parse_command(text: str) -> tuple[str | None, str]:
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return None, raw
    # Telegram: /cmd@botname args
    first, _, rest = raw.partition(" ")
    cmd = first[1:].split("@", 1)[0].lower()
    return cmd or None, rest.strip()


def cmd_help(ctx: CommandContext) -> str:
    return (
        "AzomOps · OpenClaw hybrid\n"
        "Skriv fritt som i vanlig chat — jag håller tråd, hämtar tools och "
        "följer upp (“den ordern”, “samma ärende”).\n"
        "Sajändringar (orderstatus, produkttext) bara efter bekräftelse-knapp.\n"
        "Kundmail: /cases approve eller knappen — aldrig silent send.\n\n"
        "Vanliga:\n"
        "/status · /whoami · /new · /reset · /stop\n"
        "Telegram har också /jobs, /cancel [job-id] och Oscars /reconcile.\n"
        "/tools · /tasks · /usage · /model · /context\n"
        "/order · /cases · /wp · /seo · /shop-intel · /uppdrag · /search · /research · /oauth · /ops · /health · /brief · /marketing · /commands"
    )


def cmd_commands(ctx: CommandContext) -> str:
    lines = ["Kommandokatalog (OpenClaw-kompatibel + Azom):"]
    if ctx.channel == "telegram":
        lines.append(
            "Telegram: /jobs, /cancel [job-id] och Oscars "
            "/reconcile <job-id> done|not_applied."
        )
    for spec in COMMANDS:
        alias = f" (alias: {', '.join('/' + a for a in spec.aliases)})" if spec.aliases else ""
        lines.append(f"/{spec.name} — {spec.description}{alias}")
    return "\n".join(lines)


def cmd_status(ctx: CommandContext) -> str:
    import os

    from ecom_ops.config import load_app_config
    from ecom_ops.oauth.gmail import GmailOAuthStore, gmail_oauth_configured

    try:
        from ecom_ops.budget import budget_status

        cfg = load_app_config()
        budget = budget_status()
        mock = os.environ.get("AZOM_USE_MOCK", "").lower() in {"1", "true", "yes"}
        session = ctx.session
        budget_line = (
            f"OpenRouter: ${budget['used_usd']:.4f} / ${budget['cap_usd']:g}"
            + (" WARN near cap" if budget.get("near_cap") else "")
        )
        return (
            f"AzomOps status\n"
            f"Version: {__version__}\n"
            f"Runtime: {'mock' if mock else 'live'}\n"
            f"Customer: {cfg.customer.customer}\n"
            f"Domains: {', '.join(cfg.customer.domains)}\n"
            f"{budget_line}\n"
            f"Gmail OAuth: {'connected' if GmailOAuthStore().has_tokens() else 'not connected'}"
            f" / configured={gmail_oauth_configured()}\n"
            f"Telegram: {'yes' if os.environ.get('TELEGRAM_BOT_TOKEN') else 'no'}\n"
            f"Session model: {session.get('model', 'default')}\n"
            f"Verbose: {session.get('verbose', 'off')}\n"
            f"Think: {session.get('think', 'default')}"
        )
    except Exception as exc:
        return f"Status error: {exc}"


def cmd_whoami(ctx: CommandContext) -> str:
    from ecom_ops.bot.actors import ChannelActorDenied, resolve_channel_actor

    try:
        actor = resolve_channel_actor(ctx.channel, ctx.chat_id)
    except ChannelActorDenied:
        map_name = (
            "MESSENGER_ACTOR_MAP"
            if ctx.channel == "messenger"
            else "TELEGRAM_ACTOR_MAP"
        )
        if ctx.channel == "messenger":
            return (
                f"Sender / session\n"
                f"channel: messenger\n"
                f"peer_id: {ctx.chat_id}\n"
                f"actor: (ej mappad — {map_name})\n"
                f"Alias: /id"
            )
        return (
            f"Sender / session\n"
            f"chat_id: {ctx.chat_id}\n"
            f"actor: (ej mappad — {map_name})\n"
            f"Alias: /id"
        )
    if ctx.channel == "messenger":
        return (
            f"Sender / session\n"
            f"channel: messenger\n"
            f"peer_id: {ctx.chat_id}\n"
            f"actor: {actor}\n"
            f"Alias: /id"
        )
    return (
        f"Sender / session\n"
        f"chat_id: {ctx.chat_id}\n"
        f"actor: {actor}\n"
        f"Alias: /id"
    )


def cmd_new(ctx: CommandContext) -> str:
    model = ctx.args.strip() or None
    ctx.store.clear(ctx.chat_id)
    if model:
        ctx.store.set(
            ctx.chat_id,
            {
                "flow": None,
                "step": None,
                "slots": {},
                "messages": [],
                "tool_digest": "",
                "session": {"model": model},
            },
        )
        return f"Ny session startad. Model pin: {model}"
    return "Ny session startad (/new). Föregående dialog rensad."


def cmd_reset(ctx: CommandContext) -> str:
    soft = ctx.args.lower().startswith("soft")
    session = ctx.session if soft else {}
    ctx.store.clear(ctx.chat_id)
    if soft and session:
        ctx.store.set(
            ctx.chat_id,
            {
                "flow": None,
                "step": None,
                "slots": {},
                "messages": [],
                "tool_digest": "",
                "session": session,
            },
        )
        return "Session reset (soft) — settings behållna, dialog rensad."
    return "Session reset. Skriv /status eller /help."


def cmd_stop(ctx: CommandContext) -> str:
    def _clear_flow(state: dict[str, Any]) -> dict[str, Any] | None:
        session = (state or {}).get("session") or {}
        messages = clamp_messages((state or {}).get("messages"))
        digest = str((state or {}).get("tool_digest") or "")
        if not (session or messages or digest):
            return None
        return {
            "flow": None,
            "step": None,
            "slots": {},
            "messages": messages,
            "tool_digest": digest,
            "session": session,
        }

    update_atomic = getattr(ctx.store, "update_atomic", None)
    if callable(update_atomic):
        update_atomic(ctx.chat_id, _clear_flow)
    else:
        state = ctx.store.get(ctx.chat_id) or {}
        updated = _clear_flow(state)
        ctx.store.clear(ctx.chat_id)
        if updated is not None:
            ctx.store.set(ctx.chat_id, updated)
    return "Stop — pågående flöde avbrutet."


def cmd_tools(ctx: CommandContext) -> str:
    verbose = "verbose" in ctx.args.lower()
    chat_tools = [
        ("lookup_order", "Orderfakta från WooCommerce (read-only)"),
        ("list_recent_orders", "Senaste ordrar (read-only)"),
        ("list_cases / show_case", "Ärenden (read-only)"),
        ("ops_snapshot", "Status, budget och readiness"),
        ("propose_order_status", "Orderstatusförslag med bekräftelseknapp"),
        ("list_products / show_product", "Produktdata (read-only)"),
        ("propose_product_desc / propose_product_update", "Produkttext eller produktfält med bekräftelse"),
        ("list_pages / show_page / list_posts / show_post", "WordPress-innehåll (read-only)"),
        ("propose_page_update / propose_post_update", "Sid- eller inläggsfält med bekräftelse"),
        ("show_site / propose_site_update", "Sajttitel/tagline; ändring kräver bekräftelse"),
        ("list_themes / list_plugins", "Tema- och pluginstatus (read-only)"),
        ("propose_plugin_status", "Plugin på/av; Oscar och bekräftelse krävs"),
        ("propose_regenerate", "Nytt ärendeutkast med bekräftelse; skickar inte"),
        ("wp_list_sites / wp_site_status", "Registrerade WordPress-sajter och status"),
        ("wp_backup_status / wp_security_findings", "WordPress backupstatus och kända säkerhetsfynd"),
        ("wp_prepare_update_plan / wp_prepare_restore_plan", "Låsta planförhandsgranskningar; kan inte godkännas eller köras"),
        ("wp_list_open_operations", "Öppna WordPress-driftärenden"),
        ("wp_component_context / wp_list_components", "Tema- och plugin-kontext samt lista"),
        ("wp_theme_overview / wp_plugin_overview", "Samlad tema- och pluginöversikt (hooks/HPOS)"),
        ("wp_list_component_tree / wp_search_component", "Filträd och källkodssökning"),
        ("wp_read_theme_plugin_file", "Läs rad-/bytefönster (Oscar)"),
        ("wp_open_review_workspace / wp_workspace_*", "Säker granskningsarbetsyta (wr-*), patch, diff, refactor och kontroller"),
        ("wp_list_workspaces / wp_workspace_list_files / wp_workspace_read_file / wp_workspace_diff", "Lista, läsa filer och se diff i wr-*-arbetsyta"),
        ("wp_workspace_apply_changes / wp_workspace_bulk_replace / wp_workspace_scaffold", "Flera ändringar, massersättning och barntema-/sajtplugin-mall"),
        ("wp_workspace_theme_json / wp_workspace_copy_woo_template / wp_workspace_static_checks", "theme.json-uppdatering, Woo-mallkopia och statiska kontroller"),
        ("wp_code_index / wp_template_hierarchy / wc_template_overrides_audit", "Kodindex, mallhierarki och WooCommerce override-granskning"),
        ("wp_component_intel / wp_playbook", "WordPress.org-komponentinfo och WP/Woo-playbooks"),
        ("wp_propose_file_diff / wp_propose_new_file", "Enfils diffplan (fe-*) med hashar"),
        (
            "wp_seo_audit / wp_seo_plan_meta / wp_seo_batch_plan / wp_seo_drift_digest / wp_seo_strategy / wp_seo_campaign / wp_seo_link_package / wp_seo_autopilot",
            "SEO Studio: audit (GSC/paritet/deep-crawl/diff), meta-/batch-plan, veckodigest, strategi, kampanj, kvalitetssäkrade SEO-butiker, länkpaket & autopilot (HITL)",
        ),
        (
            "wp_shop_intel_status / wp_shop_intel_query / wp_shop_intel_security_audit / wp_shop_intel_run",
            "Webshop Intelligence: butiksdossier, säkerhet & drift (read-only)",
        ),
        (
            "web_search / web_fetch / web_research_start",
            "Webbsökning, sidhämtning och asynkron research (read-only)",
        ),
    ]
    slash_tools = [
        (
            "/uppdrag plan|start|list|status|historik|add|pause|resume|cancel|retry",
            "Samordna projekt och butikskontroller. Se /uppdrag områden och /uppdrag team projekt",
        ),
        (
            "/wp sites | use <site-id> | plugins | mu-plugins | plans | plan <id> | changes | rollback <id> | bridge | clear",
            "Välj sajt, hantera plugins/MU-plugins, granskningsplaner (wr-*), Change Vault & bridge",
        ),
        (
            "/seo scan | product | page | media | batch | gsc | parity | diff | digest | verify | strategy | campaign | links | vendors | autopilot | plans | plan <id>",
            "SEO Studio: audit, batchplan, GSC, paritet, diff, digest, verifiering, strategi, kampanj, SEO-butiker, autopilot & länkpaket (read-only / utkast)",
        ),
        (
            "/shop-intel run | status | query | security | diff (alias: /store-learn)",
            "Webshop Intelligence: butiksinlärning, säkerhetspoäng & drift (read-only)",
        ),
        (
            "/search <fråga> [--market SE|NO|DK] [--profile <id>]",
            "Snabbsök webben (read-only)",
        ),
        (
            "/research start|list|status|show|cancel|steer",
            "Djupare asynkron research",
        ),
        ("order-status", "Uppdatera Woo-orderstatus (operator/CLI)"),
        ("product-desc", "Generera produktbeskrivning"),
        ("support", "Klassificera och skapa kundutkast"),
        ("mail", "Skicka/hämta/svara enligt RBAC och approve-flöde"),
        ("cases", "Hämta, granska, godkänna eller stänga ärenden"),
        ("ssh", "Allowlistad SSH-health"),
        ("escalation", "Skapa ärende till Oscar"),
    ]
    lines = ["Chat-verktyg (läsning och förslag med bekräftelse):"]
    for name, desc in chat_tools:
        lines.append(f"• {name} — {desc}" if verbose else f"• {name}")
    lines.append("Slash / CLI:")
    for name, desc in slash_tools:
        lines.append(f"• {name} — {desc}" if verbose else f"• {name}")
    lines.append("WP-driftverktygen är site-bundna och behörighetskontrolleras på servern.")
    lines.append("De gör högst 3 anrop / 30 sekunder; update- och restoreplaner är endast förhandsgranskningar.")
    lines.append("Kundmail kräver explicit /cases approve eller Godkänn & skicka.")
    if not verbose:
        lines.append("(/tools verbose för beskrivningar)")
    return "\n".join(lines)


def cmd_tasks(ctx: CommandContext) -> str:
    lines = ["Tasks / köer:"]
    try:
        from ecom_ops.cases.service import CaseService

        cases = CaseService().list_open(limit=5)
        lines.append(f"Öppna cases: {len(cases)}")
        for c in cases[:5]:
            lines.append(f"  - [{c.category}] {c.subject[:40]}")
    except Exception as exc:
        lines.append(f"Cases: error ({exc})")
    try:
        import json
        import os
        from pathlib import Path

        path = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data")) / "escalations.jsonl"
        open_n = 0
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    obj = json.loads(line)
                    if obj.get("status", "open") == "open":
                        open_n += 1
                except json.JSONDecodeError:
                    pass
        lines.append(f"Öppna eskaleringar: {open_n}")
    except Exception:
        lines.append("Eskaleringar: n/a")
    return "\n".join(lines)


def cmd_usage(ctx: CommandContext) -> str:
    from ecom_ops.config import load_app_config
    from ecom_ops.telemetry import Telemetry

    arg = ctx.args.strip().lower() or "cost"
    cfg = load_app_config()
    cost = Telemetry().sum_cost_usd()
    if arg in {"off", "tokens", "full"}:
        ctx.save_session(usage=arg)
        return f"Usage footer: {arg}"
    if arg in {"reset", "clear", "default"}:
        ctx.save_session(usage="off")
        return "Usage override cleared."
    return (
        f"Usage / cost\n"
        f"Local telemetry cost: ${cost:.4f}\n"
        f"OpenRouter cap: ${cfg.limits.openrouter_cap}\n"
        f"Session usage mode: {ctx.session.get('usage', 'off')}\n"
        f"Tips: /usage cost | /usage off"
    )


def cmd_oauth(ctx: CommandContext) -> BotReply:
    from ecom_ops.bot.telegram_oauth import handle_oauth_command

    return handle_oauth_command(ctx.chat_id, ctx.args, channel=ctx.channel)


def cmd_model(ctx: CommandContext) -> str | BotReply:
    arg = ctx.args.strip()
    if arg.lower().startswith("oauth"):
        from ecom_ops.bot.telegram_oauth import handle_oauth_command

        return handle_oauth_command(ctx.chat_id, arg[5:].strip(), channel=ctx.channel)
    if not arg or arg in {"status", "list"}:
        import os

        from ecom_ops.model_router import get_model_router

        tg_route = (os.environ.get("AZOM_TELEGRAM_MODEL_ROUTE") or "").strip()
        router = get_model_router()
        preferred = router.preferred_route_id() if hasattr(router, "preferred_route_id") else ""
        active = tg_route or preferred or "openrouter"
        if active in {"xai_grok_build", "xai_api_key"}:
            model = (os.environ.get("XAI_MODEL") or "grok-4").strip()
            return (
                f"Model\n"
                f"Session: {ctx.session.get('model', 'default')}\n"
                f"Aktiv rutt: {active} · {model} (LLM-chat på fritext)\n"
                "Session-pin används bara när aktiv/OpenRouter-rutt körs."
            )
        if active == "chatgpt_oauth":
            model = (os.environ.get("OPENAI_MODEL") or "gpt-5.2").strip()
            return (
                f"Model\n"
                f"Session: {ctx.session.get('model', 'default')}\n"
                f"Aktiv rutt: chatgpt_oauth · {model} (LLM-chat på fritext)\n"
                "Session-pin används bara på OpenRouter-slots."
            )
        or_model = (os.environ.get("OPENROUTER_MODEL") or "deepseek/deepseek-v4.1-flash-1017").strip()
        return (
            f"Model\n"
            f"Session: {ctx.session.get('model', 'default')}\n"
            f"Aktiv rutt: openrouter · {or_model} (LLM-chat på fritext)\n"
            f"Sätt: /model <name> · /model default"
        )
    if arg == "default":
        ctx.save_session(model="default")
        return "Model pin cleared (default)."
    ctx.save_session(model=arg)
    return f"Model pin: {arg} (används på OpenRouter-slots i LLM-chat)."


def cmd_verbose(ctx: CommandContext) -> str:
    arg = (ctx.args.strip().lower() or "status")
    if arg in {"on", "off", "full"}:
        ctx.save_session(verbose=arg)
        return f"Verbose: {arg}"
    return f"Verbose: {ctx.session.get('verbose', 'off')} — /verbose on|off|full"


def cmd_think(ctx: CommandContext) -> str:
    arg = (ctx.args.strip().lower() or "status")
    if arg and arg != "status":
        ctx.save_session(think=arg)
        return f"Think level: {arg}"
    return f"Think: {ctx.session.get('think', 'default')} — /think <level|default>"


def cmd_skill(ctx: CommandContext) -> str:
    name = (ctx.args.strip() or "ecom-ops").lower()
    if name in {"ecom-ops", "ecom_ops", "list"}:
        return (
            "Skill: ecom-ops\n"
            "Actions: order-status, product-desc, product-data, pages, posts, "
            "site-text, themes, plugins, WordPress ops reads/previews, support, mail, ssh, cases\n"
            "WP context: /wp sites, /wp use <site-id>, /wp plugins [site-id], /wp mu-plugins [site-id], "
            "/wp plans [site-id], /wp plan <plan-id>, /wp changes [site-id], /wp rollback <change-id>, "
            "/wp bridge [site-id], /wp clear; plans are preview-only\n"
            "CLI: python -m ecom_ops --help\n"
            "Docs: skills/ecom-ops/SKILL.md"
        )
    if name in {"wordpress-seo", "seo"}:
        return (
            "Skill: wordpress-seo\n"
            "Tools: wp_seo_audit, wp_seo_plan_meta, wp_seo_batch_plan, wp_seo_drift_digest, wp_seo_strategy, wp_seo_campaign, wp_seo_link_package, wp_seo_autopilot\n"
            "Slash: /seo scan|product|page|media|batch|gsc|parity|diff|digest|verify|strategy|campaign|links|vendors|autopilot|plans|plan\n"
            "Docs: skills/wordpress-seo/SKILL.md · docs/SEO_STUDIO.md"
        )
    return f"Okänd skill {name!r}. Prova /skill ecom-ops eller /skill wordpress-seo"


def cmd_context(ctx: CommandContext) -> str:
    state = ctx.store.get(ctx.chat_id)
    flow = (state or {}).get("flow")
    n_msg = len((state or {}).get("messages") or [])
    model = ctx.session.get("model", "default")
    digest = str((state or {}).get("tool_digest") or "").strip()
    digest_line = digest.replace("\n", " · ")[:200] if digest else "(none)"
    sticky_order = ctx.session.get("last_order_id") or "(none)"
    sticky_case = ctx.session.get("last_case_id8") or "(none)"
    wp_ctx = ctx.session.get("wp_ops_context")
    wp_site = (
        str(wp_ctx.get("site_id") or "").strip()
        if isinstance(wp_ctx, dict)
        else ""
    ) or "(none)"
    last_market = str(ctx.session.get("last_market") or "").strip() or "(none)"
    return (
        f"Context\n"
        f"flow: {flow or 'idle'}\n"
        f"turns: {n_msg}\n"
        f"model: {model}\n"
        f"wp_site: {wp_site}\n"
        f"last_market: {last_market}\n"
        f"last_order_id: {sticky_order}\n"
        f"last_case_id8: {sticky_case}\n"
        f"last_product_id: {ctx.session.get('last_product_id') or '(none)'}\n"
        f"last_page_id: {ctx.session.get('last_page_id') or '(none)'}\n"
        f"last_post_id: {ctx.session.get('last_post_id') or '(none)'}\n"
        f"tool_digest: {digest_line}\n"
        f"session keys: {', '.join(sorted(ctx.session.keys())) or '(none)'}\n"
        f"/new rensar historik · /reset soft behåller settings"
    )


# Azom domain commands (kept as first-class)

def _format_ssh_health_line(r: Any, *, redact_fn: Any) -> str:
    cmd = r.result.command if r.result else "?"
    if not r.ok:
        err = redact_fn((r.result.stderr if r.result else "") or r.message or "fail").strip()
        short_err = " ".join(err.split())[:100]
        return f"  {cmd}: fail ({short_err})" if short_err else f"  {cmd}: fail"
    out = redact_fn(r.result.stdout if r.result else "").strip()
    if cmd == "uptime" and "load average:" in out:
        part = out.split("load average:", 1)[1].strip()
        up_head = out.split("load average:", 1)[0].strip().rstrip(",")
        return f"  uptime: ok ({up_head}, load {part[:40]})"
    if cmd == "df -h":
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        root_ln = next((ln for ln in lines[1:] if ln.endswith(" /") or " / " in ln), lines[-1] if lines else "")
        if root_ln:
            return f"  df -h: ok ({' '.join(root_ln.split())[:80]})"
    if cmd == "free -m":
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        mem_ln = next((ln for ln in lines if ln.lower().startswith("mem:")), lines[0] if lines else "")
        parts = mem_ln.split()
        if len(parts) >= 4:
            return f"  free -m: ok (used {parts[2]}/{parts[1]} MB, free {parts[3]} MB)"
    summary = " ".join(out.split())[:80]
    return f"  {cmd}: ok ({summary})" if summary else f"  {cmd}: ok"


def cmd_health(ctx: CommandContext) -> str:
    try:
        from ecom_ops.actions.ssh_ops import SSHOpsService
        from ecom_ops.bot.actors import ChannelActorDenied, resolve_channel_actor
        from ecom_ops.security import redact_secrets, validate_site
        from ecom_ops.wp_ops.config import is_mock_mode
        from ecom_ops.wp_ops.registry import (
            load_sites,
            resolve_site_id_from_text,
            site_by_id,
            site_for_market,
        )

        try:
            actor = resolve_channel_actor(ctx.channel, ctx.chat_id)
        except ChannelActorDenied:
            map_name = (
                "MESSENGER_ACTOR_MAP"
                if ctx.channel == "messenger"
                else "TELEGRAM_ACTOR_MAP"
            )
            return (
                "Din chat saknar actor-mapping. "
                f"Be Oscar uppdatera {map_name}."
            )

        sites = load_sites()
        raw_arg = " ".join(str(ctx.args or "").strip().split())
        target_sites: list[str] = []
        if raw_arg.casefold() in {"all", "alla"}:
            target_sites = [s.id for s in sites if s.environment == "production"] or ["azom"]
        elif raw_arg:
            exact = site_by_id(sites, raw_arg)
            if exact is not None:
                target_sites = [exact.id]
            else:
                matched = resolve_site_id_from_text(raw_arg)
                if matched:
                    target_sites = [matched]
                else:
                    target_sites = [validate_site(raw_arg)]
        else:
            wp_ctx = ctx.session.get("wp_ops_context")
            sticky_site = str(wp_ctx.get("site_id") or "").strip() if isinstance(wp_ctx, dict) else ""
            if sticky_site and site_by_id(sites, sticky_site) is not None:
                target_sites = [sticky_site]
            else:
                last_market = str(ctx.session.get("last_market") or "").strip()
                m_site = site_for_market(sites, last_market) if last_market else None
                if m_site is not None:
                    target_sites = [m_site.id]
                elif not is_mock_mode():
                    target_sites = [s.id for s in sites if s.environment == "production"] or ["azom"]
                else:
                    target_sites = ["azom"]

        svc = SSHOpsService()
        blocks: list[str] = []
        for site_id in target_sites:
            results = svc.health(site=site_id, actor=actor)
            lines = [f"SSH health ({site_id}):"]
            for r in results:
                lines.append(_format_ssh_health_line(r, redact_fn=redact_secrets))
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)
    except Exception:
        return "SSH health misslyckades (kontrollera konfiguration eller loggar)."


def cmd_marketing(ctx: CommandContext) -> str:
    """Read-only Google Ads + GA4 snapshot (no mutates)."""
    from ecom_ops.bot.chat_agent import tool_marketing_snapshot

    return tool_marketing_snapshot()


def cmd_brief(ctx: CommandContext) -> str:
    """Daily brief: customer + cases queue + readiness + budget (SA4)."""
    try:
        from ecom_ops.budget import budget_status
        from ecom_ops.cases.service import CaseService
        from ecom_ops.config import load_app_config
        from ecom_ops.kpis import support_kpis_last_days
        from ecom_ops.ops_status import readiness_from_last_poll

        cfg = load_app_config()
        budget = budget_status()
        ready = readiness_from_last_poll()
        open_n = escalated_n = suggest_n = 0
        stuck_line = ""
        try:
            cases = CaseService().list_open(limit=50)
            open_n = sum(1 for c in cases if c.status == "open")
            escalated_n = sum(1 for c in cases if c.status == "escalated")
            suggest_n = sum(1 for c in cases if getattr(c, "suggest_approve", False))
            ranked = sorted(
                cases,
                key=lambda c: (
                    0 if c.status == "escalated" else 1,
                    c.created_at or "",
                ),
            )
            if ranked:
                top = ranked[0]
                stuck_line = (
                    f"Stuck top: {top.id[:8]} · {top.status} · "
                    f"{top.category or '?'}"
                )
        except Exception as exc:
            log.warning("Daily brief CaseService.list_open failed (%s)", type(exc).__name__)
        kpis = support_kpis_last_days(days=7)
        age = ready.get("last_poll_age_sec")
        age_s = f"{int(age)}s" if isinstance(age, (int, float)) else "—"
        ready_flag = "stale" if ready.get("stale") else ("ok" if ready.get("ok") else "warn")
        lines = [
            "Daily brief",
            f"Customer: {cfg.customer.customer}",
            f"Domains: {', '.join(cfg.customer.domains)}",
            (
                f"Cases: open {open_n} · escalated {escalated_n} · "
                f"★ {suggest_n} · queue {open_n + escalated_n}"
            ),
            f"Poll readiness: {ready_flag} · age {age_s}",
            (
                f"Budget: ${budget.get('used_usd', 0):.4f} / "
                f"${budget.get('cap_usd', cfg.limits.openrouter_cap)}"
                + (" · NEAR CAP" if budget.get("near_cap") else "")
            ),
            f"KPI 7d: {kpis.get('message')}",
        ]
        if stuck_line:
            lines.append(stuck_line)
        if budget.get("near_cap"):
            lines.append(f"⚠ {budget.get('message')}")
        if ready.get("stale") and not ready.get("ok"):
            lines.append("⚠ Cases poll stale — check azom-cases-poll.timer")
        return "\n".join(lines)
    except Exception as exc:
        return f"Brief error: {exc}"


def cmd_cases(ctx: CommandContext) -> str | BotReply:
    """ /cases | /cases show <id> | /cases approve <id> | /cases close <id> """
    try:
        from ecom_ops.bot.actors import ChannelActorDenied, resolve_channel_actor
        from ecom_ops.cases.service import CaseService

        try:
            actor = resolve_channel_actor(ctx.channel, ctx.chat_id)
        except ChannelActorDenied:
            map_name = (
                "MESSENGER_ACTOR_MAP"
                if ctx.channel == "messenger"
                else "TELEGRAM_ACTOR_MAP"
            )
            return (
                "Din chat saknar actor-mapping. "
                f"Be Oscar lägga till dig i {map_name}."
            )
        svc = CaseService()
        parts = ctx.args.split(maxsplit=1)
        sub = (parts[0].lower() if parts else "list")
        rest = parts[1].strip() if len(parts) > 1 else ""

        if not ctx.args.strip():
            sub = "list"

        if sub in {"help", "?"}:
            return (
                "/cases — lista öppna+eskalerade\n"
                "/cases show <id8> — detalj + draft\n"
                "/cases approve <id8> — skicka draft\n"
                "/cases regenerate <id8> — nytt utkast (skickar inte)\n"
                "/cases close <id8> — stäng utan svar"
            )

        if sub in {"list", "ls"}:
            cases = svc.list_open(limit=10)
            if not cases:
                return empty_queue_text()
            # Escalated → high → suggest-approve → newest
            cases = list(cases)
            cases.sort(key=lambda c: c.created_at or "", reverse=True)
            cases.sort(key=lambda c: 0 if getattr(c, "suggest_approve", False) else 1)
            cases.sort(key=lambda c: 0 if (c.priority or "") == "high" else 1)
            cases.sort(key=lambda c: 0 if c.status == "escalated" else 1)
            lines = [f"Kö ({len(cases)}):"]
            for c in cases:
                badge = "!" if c.priority == "high" or c.status == "escalated" else "-"
                if getattr(c, "suggest_approve", False):
                    conf = getattr(c, "classify_confidence", None)
                    conf_s = f" {conf:.0%}" if isinstance(conf, (int, float)) else ""
                    suggest = f" ★föreslå{conf_s}"
                else:
                    suggest = ""
                lines.append(
                    f"{badge} {c.id[:8]} | {c.status} | {c.category}{suggest} | {c.subject[:36]}"
                )
            lines.append("\n/cases show|approve|close <id8>  (★föreslå = bekräfta med approve)")
            return "\n".join(lines)

        if sub in {"show", "get", "view"}:
            if not rest:
                return "Ange id: /cases show <id8>"
            case = svc.store.resolve_id_prefix(rest) or svc.get(rest)
            if not case:
                return case_not_found_text(rest)
            if case.status in {"open", "escalated"}:
                svc.store.mark_viewed(case.id)
            too_long = (
                len(str(getattr(case, "draft_reply", "") or ""))
                > MAX_CHAT_APPROVAL_DRAFT_CHARS
            )
            snap = None if too_long else _record_case_approval(case, svc=svc, actor=actor)
            _persist_case_session(ctx, case, approval_snapshot=snap, clear_approval=snap is None)
            return _case_show_reply(case)

        if sub in {"approve", "reply", "send"}:
            if not rest:
                return "Ange id: /cases approve <id8>"
            if ctx.channel == "messenger":
                from ecom_ops.bot.actors import messenger_mutations_allowed

                if not messenger_mutations_allowed():
                    return (
                        "Muterande Messenger-åtgärder är blockerade: "
                        "MESSENGER_PAGE_ACCESS_TOKEN saknas (prod)."
                    )
            case = svc.store.resolve_id_prefix(rest) or svc.get(rest)
            if not case:
                return case_not_found_text(rest)
            from ecom_ops.cases.approve import STALE_DRAFT_APPROVAL_MSG

            # Resolve next before send — current case leaves the open queue on success.
            nxt_before = svc.next_in_queue(case.id)
            pinned = _PINNED_CASE_APPROVAL.get()
            session_pin = ctx.session.get("last_case_approval")
            matched_pin: dict[str, Any] | None = None
            if isinstance(pinned, dict) and str(pinned.get("draft_sha256") or ""):
                pin_cid = str(pinned.get("case_id") or pinned.get("target_id") or "")
                if not pin_cid or pin_cid == case.id or case.id.startswith(pin_cid):
                    matched_pin = pinned
            elif isinstance(session_pin, dict) and session_pin.get("case_id") == case.id:
                matched_pin = session_pin

            approve_kwargs: dict[str, Any] = {"actor": actor}
            if matched_pin is not None:
                approve_kwargs["expected_draft_sha256"] = (
                    matched_pin.get("draft_sha256") or None
                )
                if "inbound_id" in matched_pin:
                    approve_kwargs["expected_inbound_id"] = matched_pin.get("inbound_id")
                if matched_pin.get("recipient"):
                    approve_kwargs["expected_recipient"] = matched_pin.get("recipient")
                if matched_pin.get("mailbox_id"):
                    approve_kwargs["expected_mailbox_id"] = matched_pin.get("mailbox_id")
                nonce_val = matched_pin.get("approval_nonce") or matched_pin.get("nonce")
                if nonce_val:
                    approve_kwargs["approval_nonce"] = nonce_val
                approve_kwargs["require_snapshot"] = True

            result = svc.approve_and_send(case.id, **approve_kwargs)
            if result.ok:
                _persist_case_session(ctx, case, clear_approval=True)
                next_id = nxt_before.id if nxt_before else None
                return approve_success_reply(case.id, next_case_id=next_id)
            if result.message == STALE_DRAFT_APPROVAL_MSG:
                refreshed = svc.get(case.id) or case
                too_long = (
                    len(str(getattr(refreshed, "draft_reply", "") or ""))
                    > MAX_CHAT_APPROVAL_DRAFT_CHARS
                )
                new_snap = (
                    None
                    if too_long
                    else _record_case_approval(refreshed, svc=svc, actor=actor)
                )
                _persist_case_session(
                    ctx,
                    refreshed,
                    approval_snapshot=new_snap,
                    clear_approval=new_snap is None,
                )
                fresh_reply = _case_show_reply(refreshed)
                return BotReply(
                    text=f"{STALE_DRAFT_APPROVAL_MSG}\n\n{fresh_reply.text}",
                    actions=fresh_reply.actions,
                    reply_markup=fresh_reply.reply_markup,
                    meta=dict(getattr(fresh_reply, "meta", {}) or {}),
                )
            return approve_fail_reply(case.id, result.message)

        if sub in {"regenerate", "regen", "redraft"}:
            target = rest
            if not target:
                sticky = str(ctx.session.get("last_case_id8") or "").strip()
                if sticky:
                    target = sticky
                else:
                    return "Ange id: /cases regenerate <id8> (eller öppna ett case först)"
            case = svc.store.resolve_id_prefix(target) or svc.get(target)
            if not case:
                return case_not_found_text(target)
            result = svc.regenerate_draft(case.id, actor=actor)
            if result.ok:
                refreshed = svc.get(case.id) or case
                too_long = (
                    len(str(getattr(refreshed, "draft_reply", "") or ""))
                    > MAX_CHAT_APPROVAL_DRAFT_CHARS
                )
                snap = (
                    None
                    if too_long
                    else _record_case_approval(refreshed, svc=svc, actor=actor)
                )
                _persist_case_session(
                    ctx, refreshed, approval_snapshot=snap, clear_approval=snap is None
                )
                return _case_show_reply(refreshed)
            return with_recovery(
                f"Misslyckades: {result.message}",
                footer=FOOTER_CASE_NOT_FOUND,
            )

        if sub == "close":
            if not rest:
                return "Ange id: /cases close <id8>"
            if ctx.channel == "messenger":
                from ecom_ops.bot.actors import messenger_mutations_allowed

                if not messenger_mutations_allowed():
                    return (
                        "Muterande Messenger-åtgärder är blockerade: "
                        "MESSENGER_PAGE_ACCESS_TOKEN saknas (prod)."
                    )
            case = svc.store.resolve_id_prefix(rest) or svc.get(rest)
            if not case:
                return case_not_found_text(rest)
            result = svc.close(case.id, actor=actor, reason=ctx.channel or "telegram")
            if result.ok:
                return f"Stängt. Case {case.id[:8]}."
            return with_recovery(f"Misslyckades: {result.message}")

        # Bare id prefix: /cases <id8>
        case = svc.store.resolve_id_prefix(sub) or svc.get(sub)
        if case:
            if case.status in {"open", "escalated"}:
                svc.store.mark_viewed(case.id)
            too_long = (
                len(str(getattr(case, "draft_reply", "") or ""))
                > MAX_CHAT_APPROVAL_DRAFT_CHARS
            )
            snap = None if too_long else _record_case_approval(case, svc=svc, actor=actor)
            _persist_case_session(ctx, case, approval_snapshot=snap, clear_approval=snap is None)
            return _case_show_reply(case)

        return (
            f"Okänt: /cases {sub}\n"
            "/cases · show · approve · regenerate · close"
        )
    except Exception as exc:
        return f"Cases error: {exc}"


MAX_CHAT_APPROVAL_DRAFT_CHARS = 10000


def _format_case_show(case: Any) -> str:
    full_draft = str(getattr(case, "draft_reply", "") or "")
    too_long = len(full_draft) > MAX_CHAT_APPROVAL_DRAFT_CHARS
    if too_long:
        draft_display = (
            f"{full_draft[:800]}\n\n"
            f"... [utkastet har {len(full_draft)} tecken (> {MAX_CHAT_APPROVAL_DRAFT_CHARS}) "
            "och visas inte i sin helhet här — öppna dashboarden för full granskning innan godkännande]"
        )
    else:
        draft_display = full_draft
    mailbox_id = str(getattr(case, "mailbox_id", "") or "")
    lines = [
        f"Case {case.id[:8]} ({case.status})",
        f"Från: {mask_email(getattr(case, 'from_addr', '') or '')}",
        f"Brevlåda: {mailbox_id}" if mailbox_id else "Brevlåda: (okänd)",
        f"Ämne: {case.subject}",
        f"Kategori: {case.category} · prio: {case.priority or 'normal'}",
    ]
    if getattr(case, "suggest_approve", False):
        conf = getattr(case, "classify_confidence", None)
        conf_s = f" ({conf:.0%})" if isinstance(conf, (int, float)) else ""
        lines.append(f"★ Föreslå godkänn{conf_s}")
        if not too_long:
            lines.append(f"Bekräfta skicka: /cases approve {case.id[:8]}")
    if case.order_id:
        lines.append(f"Order: {case.order_id}")
    if case.escalation_id:
        lines.append(f"Eskalering: {case.escalation_id}")
    lines.append(f"\nDraft:\n{draft_display or '(tom)'}")
    if too_long:
        from ecom_ops.bot.dashboard_links import case_detail_url

        dash = case_detail_url(str(getattr(case, "id", "") or ""))
        if dash:
            lines.append(f"\nDashboard: {dash}")
        lines.append(
            f"/cases regenerate {case.id[:8]} · /cases close {case.id[:8]}"
        )
    else:
        lines.append(
            f"\n/cases approve {case.id[:8]} · /cases regenerate {case.id[:8]} · "
            f"/cases close {case.id[:8]}"
        )
    return "\n".join(lines)


def _record_case_approval(
    case: Any, *, svc: Any = None, actor: Any = None
) -> dict[str, Any] | None:
    """Record a reviewed-draft approval snapshot (Round 15 P0-2)."""
    if svc is None or actor is None:
        return None
    if len(str(getattr(case, "draft_reply", "") or "")) > MAX_CHAT_APPROVAL_DRAFT_CHARS:
        return None
    try:
        return svc.store.record_approval_snapshot(
            str(getattr(case, "id", "")),
            actor=str(getattr(actor, "name", actor) or ""),
        )
    except Exception as exc:
        log.warning("case_approval_snapshot_failed (%s)", type(exc).__name__)
        return None


def _case_show_reply(case: Any, *, svc: Any = None, actor: Any = None) -> BotReply:
    """Case show with explicit approve button (same path as /cases approve)."""
    full_draft = str(getattr(case, "draft_reply", "") or "")
    too_long = len(full_draft) > MAX_CHAT_APPROVAL_DRAFT_CHARS
    if svc is not None and actor is not None and not too_long:
        _record_case_approval(case, svc=svc, actor=actor)
    from ecom_ops.bot.dashboard_links import case_detail_url
    from ecom_ops.bot.reply import (
        ActionButton,
        ActionMarkup,
        actions_to_telegram_markup,
        approve_case_actions,
    )

    text = _format_case_show(case)
    if too_long:
        dash = case_detail_url(str(getattr(case, "id", "") or ""))
        actions = (
            ActionMarkup(rows=[[ActionButton(label="Öppna i dashboard", url=dash)]])
            if dash
            else None
        )
        return BotReply(
            text=text,
            actions=actions,
            reply_markup=actions_to_telegram_markup(actions) if actions else None,
            meta={"allow_case_approve": False},
        )
    actions = approve_case_actions(case.id)
    return BotReply(
        text=text,
        actions=actions,
        reply_markup=actions_to_telegram_markup(actions),
        meta={"allow_case_approve": True},
    )


def cmd_order(ctx: CommandContext) -> str:
    """Handled specially in BotHandler for multi-step; this is for bare /order."""
    arg = ctx.args.strip()
    if arg:
        return f"__ORDER__:{arg}"
    return "__ORDER_PROMPT__"


def cmd_wp(ctx: CommandContext) -> str:
    """WordPress site & review workspace command usage summary."""
    del ctx
    return (
        "/wp sites · /wp use <site-id> · /wp plugins [site-id] · "
        "/wp mu-plugins [site-id] · /wp plans [site-id] · /wp plan <plan-id> · "
        "/wp changes [site-id] · /wp rollback <change-id> · /wp bridge [site-id] · /wp clear"
    )


def cmd_seo(ctx: CommandContext) -> str:
    """SEO Studio command usage summary (dispatched directly by BotHandler)."""
    del ctx
    return (
        "/seo scan · /seo product · /seo page · /seo media · /seo batch · "
        "/seo gsc · /seo parity · /seo diff · /seo digest · /seo verify · "
        "/seo strategy · /seo campaign · /seo links · /seo vendors · /seo autopilot · "
        "/seo plans · /seo plan <id>"
    )


def cmd_shop_intel(ctx: CommandContext) -> str:
    """Shop Intelligence command usage summary (dispatched directly by BotHandler)."""
    del ctx
    return (
        "/shop-intel run [site-id] [full|quick|security] · "
        "/shop-intel status [site-id] · /shop-intel query [site-id] <domän|sökord> · "
        "/shop-intel security [site-id] · /shop-intel diff [site-id] "
        "(alias: /store-learn)"
    )


def cmd_search(ctx: CommandContext) -> str:
    """Quick read-only web search command (dispatched by BotHandler)."""
    arg = ctx.args.strip()
    if not arg or arg.lower() in {"help", "?"}:
        return (
            "Användning: /search <sökfråga> [--market SE|NO|DK] [--profile <id>] "
            "(t.ex. /search postnord driftstörning)"
        )
    return f"__SEARCH__:{arg}"


def cmd_cancel(ctx: CommandContext) -> str:
    """Cancel a specific research job (/cancel res-...) or clear current dialog flow."""
    arg = ctx.args.strip()
    if arg:
        return f"__CANCEL__:{arg}"
    return cmd_stop(ctx)


def cmd_jobs(ctx: CommandContext) -> str:
    """List active and recent jobs for this chat (dispatched by BotHandler)."""
    del ctx
    return "__JOBS__"


def cmd_steer(ctx: CommandContext) -> str:
    """Steer a running or queued research job (dispatched by BotHandler)."""
    return f"__STEER__:{ctx.args.strip()}"


def cmd_research(ctx: CommandContext) -> str:
    """Deep async research command (dispatched by BotHandler)."""
    arg = ctx.args.strip()
    return f"__RESEARCH__:{arg}"


def cmd_ops(ctx: CommandContext) -> str:
    """Oscar-only runtime health summary (poller, queues, breakers, OAuth TTL, disk, errors)."""
    from ecom_ops.bot.actors import ChannelActorDenied, resolve_channel_actor
    from ecom_ops.rbac import Permission, resolve_actor
    from ecom_ops.runtime_health import (
        collect_runtime_snapshot,
        format_ops_telegram_summary,
    )

    try:
        actor_name = resolve_channel_actor(ctx.channel, ctx.chat_id)
    except ChannelActorDenied:
        return "Åtkomst nekad: /ops är endast tillgängligt för Oscar (admin)."
    actor = resolve_actor(actor_name)
    if not actor.has(Permission.ADMIN):
        return "Åtkomst nekad: /ops är endast tillgängligt för Oscar (admin)."
    return format_ops_telegram_summary(collect_runtime_snapshot())


COMMANDS: list[CommandSpec] = [
    CommandSpec("help", "Kort hjälp", cmd_help),
    CommandSpec("commands", "Full kommandokatalog", cmd_commands),
    CommandSpec("status", "Runtime/status (OpenClaw-style)", cmd_status),
    CommandSpec("whoami", "Visa chat_id / actor", cmd_whoami, aliases=("id",)),
    CommandSpec("new", "Ny session", cmd_new),
    CommandSpec("reset", "Reset session (soft behåller settings)", cmd_reset),
    CommandSpec("stop", "Avbryt pågående flöde", cmd_stop),
    CommandSpec("cancel", "Avbryt pågående flöde eller jobb", cmd_cancel),
    CommandSpec("jobs", "Lista jobb i denna chatt", cmd_jobs),
    CommandSpec("steer", "Styr pågående jobb", cmd_steer),
    CommandSpec("tools", "Lista agent-tools", cmd_tools),
    CommandSpec("tasks", "Öppna cases + eskaleringar", cmd_tasks),
    CommandSpec("usage", "Kostnad / usage-läge", cmd_usage),
    CommandSpec("model", "Visa/sätt session model pin", cmd_model),
    CommandSpec("verbose", "Verbose on|off|full", cmd_verbose, aliases=("v",)),
    CommandSpec("think", "Think-nivå", cmd_think, aliases=("thinking", "t")),
    CommandSpec("skill", "Kör/visa skill", cmd_skill),
    CommandSpec("context", "Session context", cmd_context),
    CommandSpec("health", "SSH health checks", cmd_health),
    CommandSpec("brief", "KPI brief", cmd_brief),
    CommandSpec("marketing", "Ads+GA4 snapshot (read-only)", cmd_marketing, aliases=("ads", "ga4")),
    CommandSpec("cases", "Ärenden: list|show|approve|close", cmd_cases),
    CommandSpec("order", "Orderstatus (read-only)", cmd_order),
    CommandSpec("wp", "WP: sites|use|plugins|mu-plugins|plans|changes|rollback|bridge|clear", cmd_wp),
    CommandSpec(
        "seo",
        "SEO Studio: scan|autopilot|vendors|batch|gsc|parity|links|plans",
        cmd_seo,
    ),
    CommandSpec(
        "uppdrag",
        "Parallella butikskontroller",
        lambda ctx: MISSION_HELP,
        aliases=("mission",),
        permission=Permission.WP_OPS_READ,
    ),
    CommandSpec(
        "shop-intel",
        "Webshop Intelligence & säkerhetsdrift",
        cmd_shop_intel,
        aliases=("store-learn",),
    ),
    CommandSpec(
        "search",
        "Snabbsök webben (read-only)",
        cmd_search,
        aliases=("web",),
        permission=Permission.WEB_SEARCH,
    ),
    CommandSpec(
        "research",
        "Djupare research (start/list/status/show/cancel/steer)",
        cmd_research,
        permission=Permission.WEB_SEARCH,
    ),
    CommandSpec("oauth", "Oscar: länka ChatGPT Plus & xAI OAuth", cmd_oauth),
    CommandSpec("ops", "Oscar: drifthälsa, köer & disk", cmd_ops),
]

_BY_NAME: dict[str, CommandSpec] = {}
for _spec in COMMANDS:
    _BY_NAME[_spec.name] = _spec
    for _a in _spec.aliases:
        _BY_NAME[_a] = _spec


TELEGRAM_MENU_COMMANDS: list[dict[str, str]] = [
    {"command": s.name, "description": s.description[:40]}
    for s in COMMANDS
    if s.name
    in {
        "help",
        "commands",
        "status",
        "whoami",
        "new",
        "reset",
        "stop",
        "tools",
        "tasks",
        "usage",
        "model",
        "cases",
        "order",
        "health",
        "brief",
        "skill",
        "wp",
        "seo",
        "uppdrag",
        "search",
        "research",
        "oauth",
        "ops",
    }
]


def _check_command_permission(
    spec: CommandSpec,
    channel: str,
    chat_id: str | int,
) -> str | None:
    if spec.permission is None:
        return None
    from ecom_ops.bot.actors import ChannelActorDenied, resolve_channel_actor
    from ecom_ops.rbac import AccessDenied, require_permission, resolve_actor

    try:
        actor_name = resolve_channel_actor(channel, chat_id)
    except ChannelActorDenied:
        map_name = (
            "MESSENGER_ACTOR_MAP" if channel == "messenger" else "TELEGRAM_ACTOR_MAP"
        )
        return (
            "Din chat saknar actor-mapping. "
            f"Be Oscar lägga till dig i {map_name}."
        )
    try:
        actor = resolve_actor(actor_name)
        require_permission(actor, spec.permission)
    except AccessDenied:
        return f"Åtkomst nekad: /{spec.name} kräver behörighet {spec.permission.value}."
    return None


def dispatch_openclaw_command(
    chat_id: str | int,
    text: str,
    store: ConversationStore,
    *,
    channel: str = "telegram",
) -> str | BotReply | None:
    """Return reply if text is an OpenClaw/Azom slash command, else None."""
    name, args = _parse_command(text)
    if not name:
        return None
    # /start → help
    if name == "start":
        name = "help"
    spec = _BY_NAME.get(name)
    if not spec:
        return f"Okänt kommando /{name}. /commands · /help"
    norm_channel = (channel or "telegram").strip().lower()
    denied = _check_command_permission(spec, norm_channel, chat_id)
    if denied is not None:
        return denied
    ctx = CommandContext(
        chat_id=chat_id,
        text=text,
        args=args,
        store=store,
        channel=norm_channel,
    )
    return spec.handler(ctx)
