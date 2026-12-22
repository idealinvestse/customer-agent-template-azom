"""Fixed, read-only WordPress checks for durable missions.

The persisted plan is untrusted. Reconstruct the tool and arguments from the
local catalog, and only retain aggregate evidence and fixed Swedish messages.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ecom_ops.rbac import Permission, require_permission, resolve_actor
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.models import SITE_ID_RE
from ecom_ops.wp_ops.registry import (
    load_sites,
    paired_production_site,
    paired_staging_site,
    site_by_id,
)

GROUPS = {
    "health": "Driftstatus",
    "security": "Säkerhet",
    "plugins": "Tillägg",
    "recovery": "Säkerhetskopior",
    "staging": "Testmiljö",
    "store": "Butiksanalys",
}


def validate_site(site_id: str, actor: str) -> str:
    """Require an explicit actor and exact registry ID without connecting to a site."""
    if not isinstance(actor, str) or not actor.strip():
        raise PermissionError("Behörighet saknas.")
    try:
        require_permission(resolve_actor(actor), Permission.WP_OPS_READ)
    except PermissionError:
        raise PermissionError("Behörighet saknas.") from None
    except Exception:
        raise ValueError("Behörighetsregistret kunde inte läsas.") from None
    if not isinstance(site_id, str) or not SITE_ID_RE.fullmatch(site_id):
        raise ValueError("Ogiltigt sajt-id.")
    try:
        sites = load_sites(apply_overlay=False)
        site = site_by_id(sites, site_id)
    except Exception:
        # Config parser errors may include verbatim lines from the registry.
        raise ValueError("Sajtregistret kunde inte läsas.") from None
    if site is None:
        raise ValueError("Sajten finns inte i registret.")

    paired = (paired_production_site if site.environment == "staging" else paired_staging_site)(
        sites, site_id
    )
    targets = [
        (s.id, s.canonical_url, s.environment, s.staging_site_id, s.production_site_id)
        for s in (site, paired)
        if s is not None
    ]
    return hashlib.sha256(json.dumps(targets).encode()).hexdigest()


def _count(value: Any, maximum: int = 100_000) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("Ogiltigt antal.")
    return value


def _health(data: dict) -> tuple[str, str]:
    incidents = _count(data["open_incidents"])
    checks = data["checks"]
    failed = sum(check["result"] == "fail" for check in checks)
    if data["status"] == "attention":
        return (
            "warning",
            f"Sajten har markerats som otillgänglig. Kontrollera driften och öppna incidenter ({incidents}).",
        )
    if incidents or failed:
        return (
            "warning",
            f"Sparad driftstatus visar {incidents} öppna incidenter och {failed} fel. Kontrollera driften.",
        )
    if data["status"] != "ok" or not checks:
        return "unknown", "Aktuell driftstatus saknas. Kör en ny hälsokontroll."
    verified = sum(check["result"] in ("ok", "verified") for check in checks)
    level = "ok" if verified == len(checks) else "unknown"
    return (
        level,
        f"{verified} av {len(checks)} sparade kontroller är godkända. Inga öppna incidenter.",
    )


def _recovery(data: dict) -> tuple[str, str]:
    if data.get("status") == "verified_mock_metadata":
        return (
            "info",
            "Endast testmanifestet har verifierats. Kontrollera den riktiga säkerhetskopian separat.",
        )
    return (
        "warning",
        "Ingen verifierad säkerhetskopia kan styrkas. Kontrollera kopian hos driftleverantören.",
    )


def _store(data: dict) -> tuple[str, str]:
    run = data.get("latest_run")
    if data.get("status") == "no_snapshot":
        return (
            "unknown",
            "Ingen sparad analys finns. Starta en butiksanalys för att få ett underlag.",
        )
    if run["provenance"] not in ("mock", "live"):
        raise ValueError
    if run["site_id"] != data["site_id"] or run["status"] not in ("completed", "partial"):
        raise ValueError
    findings = _count(run["findings_count"])
    score = _count(run["security_score"], 100)
    source = "Sparad testanalys" if run["provenance"] == "mock" else "Sparad butiksanalys"
    if run["status"] == "partial":
        return "warning", f"{source} är ofullständig. Granska de {findings} registrerade fynden."
    level = "warning" if findings else "info"
    return level, f"{source} visar {findings} fynd och ett säkerhetsbetyg på {score}/100."


def _security(data: dict) -> tuple[str, str]:
    if data.get("coverage") != "wp_bridge":
        return (
            "unknown",
            "Säkerhetsunderlag saknas. Kontrollera anslutningen till WordPress Bridge.",
        )
    findings = data["findings"]
    if not isinstance(findings, list):
        raise ValueError
    severe = sum(row["severity"] in ("critical", "high") for row in findings)
    if severe:
        return (
            "critical",
            f"{severe} av {len(findings)} säkerhetsfynd är allvarliga. Be Oscar granska dem direkt.",
        )
    if findings:
        return (
            "warning",
            f"Bridge rapporterar {len(findings)} säkerhetsfynd. Granska dem före nästa ändring.",
        )
    if data.get("status") != "ok":
        return "unknown", "Säkerhetskontrollen gav inget entydigt besked."
    return "ok", "Inga fynd i de kontroller som Bridge utförde."


def _staging(data: dict) -> tuple[str, str]:
    if data.get("safety_error") == "BridgeHostMismatch":
        return (
            "critical",
            "Bridge svarar för fel värd. Stoppa driftsättning och be Oscar kontrollera kopplingen.",
        )
    if data["paired"] is not True:
        return "warning", "Koppling till en testmiljö saknas. Kontrollera sajtregistret."
    safety = data.get("staging_safety")
    if (
        not safety
        or data.get("safety_error")
        or data.get("staging_mirror_state") == "unprovisioned"
    ):
        return (
            "unknown",
            "Testmiljöns skydd kunde inte verifieras. Kontrollera anslutningen till testmiljön.",
        )
    required = (
        "ok",
        "safe_for_staging_deploy",
        "is_staging",
        "noindex_ok",
        "mail_sink_active",
        "webhooks_paused",
        "staging_guard_active",
    )
    payments = safety.get("payment_gateways_safe") or {}
    if (
        any(safety.get(k) is not True for k in required)
        or payments.get("safe") is not True
        or payments.get("unsafe_gateways")
        or safety.get("blocking_reasons") != []
        or data.get("staging_mirror_state") not in ("mock", "live_ready")
    ):
        return (
            "critical",
            "Testmiljön klarar inte säkerhetskraven. Stoppa driftsättning och kontakta Oscar.",
        )
    return "ok", "Testmiljön klarar skyddskontrollen. Driftsättning kräver separat godkännande."


def _plugins(data: dict) -> tuple[str, str]:
    total = _count(data["total"])
    returned = _count(data["returned"], min(total, 120))
    updates = _count(data["updates_available"], returned)
    if data["truncated"] is not False or returned < total:
        return (
            "warning",
            f"Ofullständig inventering. Minst {updates} uppdateringar hittades bland {returned} tillägg.",
        )
    if updates:
        return (
            "warning",
            f"{updates} av {total} tillägg har uppdateringar. Granska dem i testmiljön.",
        )
    return "ok", f"Inga tillgängliga uppdateringar rapporterades för {total} tillägg."


def _bridge(data: dict) -> tuple[str, str]:
    health = data["health"]
    if health["maintenance_active"] is True:
        return (
            "warning",
            "Bridge rapporterar aktivt underhåll. Kontrollera butikens tillgänglighet.",
        )
    if health["maintenance_active"] is not False:
        raise ValueError
    return "ok", f"Bridge svarar och rapporterar {_count(health['active_plugins'])} aktiva tillägg."


# Topological order is independent of request order. Inventory and Bridge
# checks share the registered site snapshot. Local history can run alongside it.
_CHECKS = {
    "health": ("wp_site_status", (), _health),
    "recovery": ("wp_backup_status", (), _recovery),
    "store": ("wp_shop_intel_status", (), _store),
    "bridge": ("wp_bridge_health", ("health",), _bridge),
    "security": ("wp_security_findings", ("health",), _security),
    "plugins": ("wp_plugin_inventory", ("health",), _plugins),
    "staging": ("wp_staging_status", ("health",), _staging),
}


def plan(groups: tuple[str, ...]) -> list[dict]:
    """Build the smallest closed set of checks for the selected groups."""
    if not groups or any(not isinstance(k, str) or k not in GROUPS for k in groups):
        raise ValueError("Välj minst ett giltigt område.")
    wanted = set(groups)
    if "health" in wanted:
        wanted.add("bridge")
    for key in reversed(_CHECKS):
        if key in wanted:
            wanted.update(_CHECKS[key][1])
    return [
        {
            "id": key,
            "label": GROUPS.get(key, "WordPress Bridge"),
            "tool": tool,
            "depends_on": list(deps),
        }
        for key, (tool, deps, _) in _CHECKS.items()
        if key in wanted
    ]


def _failed(code: str, summary: str) -> dict:
    return {"status": "failed", "level": "unknown", "code": code, "summary": summary}


def execute(task: dict, *, site_id: str, actor: str, context: dict[str, dict]) -> dict:
    """Dispatch one audited read under current permissions, with no supplied tool arguments."""
    key = task.get("id")
    if not isinstance(key, str) or key not in _CHECKS:
        return _failed("invalid_task", "Okänd kontroll.")
    tool, deps, summarize = _CHECKS[key]
    if task.get("tool") != tool or task.get("depends_on") != list(deps):
        return _failed("invalid_task", "Kontrollens definition har ändrats.")
    if any(
        not isinstance(context.get(dep), dict) or context[dep].get("status") != "succeeded"
        for dep in deps
    ):
        return _failed("dependency_failed", "Föregående kontroll saknas eller misslyckades.")
    try:
        target = validate_site(site_id, actor)
        if task.get("target", target) != target:
            return _failed("target_changed", "Sajtens koppling har ändrats. Granska en ny plan.")
    except PermissionError:
        return _failed("access_denied", "Du saknar läsbehörighet.")
    except ValueError:
        return _failed("invalid_site", "Kontrollera sajtregistret.")

    from ecom_ops.wp_ops.agent_tools import WpAgentTools
    from ecom_ops.wp_ops.tools.registry import PARALLEL_SAFE_TOOLS, READ_ONLY_TOOLS

    if tool not in READ_ONLY_TOOLS or tool not in PARALLEL_SAFE_TOOLS:
        return _failed("invalid_task", "Verktyget är inte godkänt för parallell läsning.")
    try:
        out = WpAgentTools().execute(tool, {"site_id": site_id}, actor=actor, channel="mission")
    except PermissionError:
        return _failed("access_denied", "Du saknar läsbehörighet.")
    except TimeoutError:
        return _failed("timeout", "Tidsgränsen för kontrollen nåddes.")
    except Exception:
        return _failed("read_failed", "Kontrollen kunde inte genomföras.")
    if not isinstance(getattr(out, "data", None), dict):
        return _failed("invalid_result", "Verktyget saknar läsbart svar.")
    if out.data.get("ok") is not True or out.data.get("status") in ("failed", "error", "denied"):
        if out.data.get("error_class") == "AccessDenied":
            return _failed("access_denied", "Du saknar läsbehörighet.")
        return _failed("read_failed", "Verktyget kunde inte hämta underlaget.")
    if getattr(out, "site_id", None) != site_id or out.data.get("site_id") != site_id:
        return _failed("invalid_result", "Kontrollen gäller inte den valda sajten.")
    try:
        level, summary = summarize(out.data)
    except (AttributeError, KeyError, TypeError, ValueError):
        return _failed("invalid_result", "Svaret saknar tillförlitligt underlag.")
    if key in ("bridge", "security", "plugins", "staging"):
        if is_mock_mode():
            summary = "Testdata. " + summary
        elif out.data.get("live_calls") is not True and level == "ok":
            level, summary = "unknown", "En aktuell kontroll av sajten saknas."
    return {"status": "succeeded", "level": level, "summary": summary, "code": ""}
