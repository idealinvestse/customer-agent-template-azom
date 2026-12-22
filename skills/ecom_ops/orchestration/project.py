"""Project-wide capabilities and scope checks shared by every mission transport."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import yaml

from ecom_ops.rbac import Permission, require_permission, resolve_actor

from . import specialists
from .capabilities import Capability, Context, Evidence
from .protocol import clean_evidence
from .state import MissionError


def catalog() -> dict[str, Capability]:
    from . import engineering, operations, platforms

    result = {}
    for cap in (*operations.CAPABILITIES, *platforms.CAPABILITIES, *engineering.CAPABILITIES):
        if (
            cap.key in result
            or cap.key in (*specialists.GROUPS, "bridge")
            or not re.fullmatch("[a-z][a-z_]{1,39}", cap.key)
            or not cap.permissions
            or not callable(cap.read)
        ):
            raise MissionError("Projektets områden behöver kontrolleras.")
        result[cap.key] = cap
    return result


def available_groups(actor: str, site_id: str | None = None) -> dict[str, str]:
    if not isinstance(actor, str) or not actor.strip():
        raise MissionError("Behörighet saknas.")
    try:
        user = resolve_actor(actor)
        require_permission(user, Permission.READ)
        if site_id is not None:
            require_permission(user, Permission.WP_OPS_READ)
    # The dashboard can still render the admin configuration pages when
    # a new installation has an incomplete or invalid role configuration.
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        raise MissionError("Behörighet saknas.") from None
    groups = {
        key: cap.label
        for key, cap in catalog().items()
        if all(user.has(p) for p in cap.permissions)
    }
    if site_id is not None:
        groups.update(specialists.GROUPS)
    return groups


def plan(site_id, actor, groups, *, include_bridge=True):
    available = available_groups(actor, site_id)
    if groups is not None and (
        not isinstance(groups, (tuple, list))
        or not groups
        or any(not isinstance(k, str) or k not in available for k in groups)
    ):
        raise MissionError("Välj tillåtna projektområden. Butikskontroller kräver en sajt.")
    selected = [k for k in available if groups is None or k in groups]
    if not selected:
        raise MissionError("Inga projektområden är tillgängliga.")
    site_target = None
    if site_id is not None:
        try:
            site_target = specialists.validate_site(site_id, actor)
        except (ValueError, PermissionError):
            raise MissionError("Kontrollera sajtens id och din läsbehörighet.") from None
    caps = catalog()
    tasks = [
        dict(id=k, label=available[k], tool="project_" + k, depends_on=[])
        for k in selected
        if k in caps
    ]
    wp = tuple(k for k in selected if k in specialists.GROUPS)
    if wp:
        tasks.extend(t for t in specialists.plan(wp) if include_bridge or t["id"] != "bridge")
    policy = [(k, list(caps[k].permissions)) for k in selected if k in caps]
    marker = json.dumps(
        ["project-v1", site_id, site_target, policy, selected, tasks],
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return selected, tasks, {"project": hashlib.sha256(marker).hexdigest(), "site": site_target}


def authorized(row) -> bool:
    """Rebuild the signed scope even after a worker or configuration change."""
    try:
        groups, tasks, target = plan(
            row["site_id"], row["actor"], row["groups"], include_bridge=not row.get("_omit_bridge")
        )
        if groups != row["groups"] or row["target"] != target:
            return False
        if row.get("team") and row["scope"] != tasks:
            return False
        expected = {t["id"]: t for t in tasks}
        for task in row["tasks"]:
            if task.get("role"):
                if not row.get("team") or not set(task["_assigned"]) <= expected.keys():
                    return False
            elif task["id"] not in expected or any(
                task[k] != v for k, v in expected[task["id"]].items()
            ):
                return False
        return True
    except (ValueError, PermissionError, KeyError, TypeError):
        return False


def execute(row, task, base: Path, context):
    """Call a local adapter or a vetted WP read. Never accept model-provided arguments."""
    from .specialists import execute as wp_read

    if not authorized(row):
        return _failure("access_revoked", "Behörighet eller uppdrag har ändrats.")
    cap = catalog().get(task["id"])
    if cap is None:
        if not row["site_id"]:
            return _failure("invalid_task", "Kontrollen kräver en sajt.")
        return wp_read(
            dict(task, target=row["target"]["site"]),
            site_id=row["site_id"],
            actor=row["actor"],
            context=context,
        )
    try:
        checkout = None
        if row.get("_workspace") and task["id"] in {"codebase", "verification"}:
            from . import workspaces

            checkout = workspaces.root(base, row["session_id"], row["_workspace"])
        result = cap.read(
            Context(
                base=base,
                actor=row["actor"],
                site_id=row["site_id"],
                mode=row["mode"],
                checkout=checkout,
            )
        )
        if checkout is not None:
            workspaces.root(base, row["session_id"], row["_workspace"])
        if not isinstance(result, Evidence) or result.level not in {
            "critical",
            "warning",
            "unknown",
            "info",
            "ok",
        }:
            raise ValueError("invalid_evidence")
        summary = clean_evidence(result.summary)
        level = result.level
    except FileNotFoundError:
        summary, level = "Sparat underlag saknas för det här området.", "unknown"
    except Exception:
        return _failure("read_failed", "Projektunderlaget kunde inte läsas eller valideras.")
    return dict(status="succeeded", level=level, summary=summary, code="")


def _failure(code, summary):
    return dict(status="failed", level="unknown", code=code, summary=summary)
