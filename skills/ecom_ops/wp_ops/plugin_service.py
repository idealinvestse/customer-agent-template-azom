"""WordPress plugin lifecycle service: inventory, updates, auto-updates, diagnostics & recovery.

Enforces RBAC, kill switches (``AZOM_WP_DEPLOY_KILL`` and ``AZOM_WP_PLUGIN_MUTATE_KILL``),
fail-closed live env gates, immutable SHA-256 hash-pinned plans (12h TTL), Change Vault
snapshots, and strict ``azom-ops-bridge`` self-protection.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.audit import log_action
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.runtime_env import env_flag as env_flag
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.change_ledger import valid_change_id as valid_change_id
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text as redact_secret_text
from ecom_ops.wp_ops.file_paths import SEGMENT_RE as SEGMENT_RE
from ecom_ops.wp_ops.file_paths import SLUG_RE as SLUG_RE
from ecom_ops.wp_ops.file_paths import PathRejected as PathRejected
from ecom_ops.wp_ops.file_paths import TransportError as TransportError
from ecom_ops.wp_ops.file_paths import plan_expired as plan_expired
from ecom_ops.wp_ops.file_paths import sensitive_relative as sensitive_relative
from ecom_ops.wp_ops.file_transport import LocalTree
from ecom_ops.wp_ops.locks import advisory_file_lock
from ecom_ops.wp_ops.locks import hold_mutation_locks as hold_mutation_locks
from ecom_ops.wp_ops.locks import hold_site as hold_site
from ecom_ops.wp_ops.models import Site, WpOpsResult, fail_result
from ecom_ops.wp_ops.models import ok_result as ok_result
from ecom_ops.wp_ops.plugin_diagnostics import PluginDiagnosticsMixin
from ecom_ops.wp_ops.plugin_exec import PluginExecMixin
from ecom_ops.wp_ops.plugin_plans import PluginPlansMixin
from ecom_ops.wp_ops.plugin_policy import (
    AUTOUPDATE_PRESET_CHOICES as AUTOUPDATE_PRESET_CHOICES,
)
from ecom_ops.wp_ops.plugin_policy import (
    classify_update_risk as classify_update_risk,
)
from ecom_ops.wp_ops.plugin_policy import (
    default_autoupdate_policy as default_autoupdate_policy,
)
from ecom_ops.wp_ops.plugin_policy import (
    evaluate_autoupdate_drift as evaluate_autoupdate_drift,
)
from ecom_ops.wp_ops.plugin_policy import (
    is_bridge_plugin as is_bridge_plugin,
)
from ecom_ops.wp_ops.plugin_policy import (
    is_critical_plugin,
    normalize_plugin_slug,
)
from ecom_ops.wp_ops.plugin_policy import (
    normalize_autoupdate_preset as normalize_autoupdate_preset,
)
from ecom_ops.wp_ops.plugin_policy import (
    select_plugin_updates as select_plugin_updates,
)
from ecom_ops.wp_ops.plugin_policy import (
    validate_autoupdate_policy as validate_autoupdate_policy,
)
from ecom_ops.wp_ops.registry import load_sites, site_by_id
from ecom_ops.wp_ops.store import atomic_write_text
from ecom_ops.wp_ops.wporg_intel import fetch_component_intel as fetch_component_intel

_PLAN_TTL = timedelta(hours=12)
_PLU_RE = re.compile(r"^plu-[a-f0-9]{12}$")
_PAU_RE = re.compile(r"^pau-[a-f0-9]{12}$")
_PLR_RE = re.compile(r"^plr-[a-f0-9]{12}$")
_RECOVERY_ACTIONS = frozenset(
    {"rollback_snapshot", "deactivate", "quarantine_sftp", "restore_from_quarantine"}
)
_QUARANTINE_MARKER = ".azom-quarantine-"
_QUARANTINE_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.azom-quarantine-[a-f0-9]{8}$"
)
_STORE_LOCK = threading.RLock()
WOO_FUNNEL_CANARY_PATHS: tuple[str, ...] = ("/", "/shop/", "/cart/", "/checkout/")
DEFAULT_CANARY_PATHS: tuple[str, ...] = ("/",)
_FUNNEL_PLUGIN_KEYWORDS: tuple[str, ...] = (
    "woo",
    "checkout",
    "cart",
    "klarna",
    "stripe",
    "vipps",
    "svea",
    "payment",
    "theme",
    "elementor",
    "divi",
    "bricks",
    "oxygen",
    "flatsome",
    "woodmart",
    "storefront",
    "astra",
    "kadence",
    "generatepress",
    "beaver-builder",
    "wpbakery",
    "blocks",
)


def canary_paths_for_plugin(
    item: dict[str, Any],
    *,
    is_woocommerce_site: bool = True,
    site: Site | None = None,
    woo_essential_pages: dict[str, Any] | None = None,
) -> list[str]:
    """Select default funnel canary paths for a plugin update item."""
    slug = normalize_plugin_slug(str(item.get("slug") or item.get("plugin_file") or ""))
    critical = bool(item.get("is_critical")) or is_critical_plugin(slug)
    touches_funnel = critical or any(kw in slug for kw in _FUNNEL_PLUGIN_KEYWORDS)
    if touches_funnel and (is_woocommerce_site or critical or "woo" in slug):
        if site is not None or woo_essential_pages is not None:
            from ecom_ops.wp_ops.models import resolve_site_canary_paths

            return resolve_site_canary_paths(
                site,
                woo_essential_pages=woo_essential_pages,
                is_woocommerce=True,
                fallback_woo=WOO_FUNNEL_CANARY_PATHS,
            )
        return list(WOO_FUNNEL_CANARY_PATHS)
    return list(DEFAULT_CANARY_PATHS)


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _kill_switch_block() -> WpOpsResult | None:
    if env_flag("AZOM_WP_DEPLOY_KILL"):
        return fail_result(
            "DeployKillSwitchActive",
            "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
            executed=False,
        )
    if env_flag("AZOM_WP_PLUGIN_MUTATE_KILL"):
        return fail_result(
            "PluginMutateKillSwitchActive",
            "Nödstopp för plugin-ändringar (AZOM_WP_PLUGIN_MUTATE_KILL) är aktivt.",
            executed=False,
        )
    return None


class PluginOpsService(PluginDiagnosticsMixin, PluginPlansMixin, PluginExecMixin):
    """Lifecycle service for plugin inventory, canary updates, auto-updates, and recovery."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        bridge_factory: Callable[[Site], Any] | None = None,
        deploy_transport_factory: Callable[[Site], Any] | None = None,
        files_factory: Callable[[Site], Any] | None = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.registry_path = registry_path
        self.clock = clock or (lambda: wall_clock.now())
        self.bridge_factory = bridge_factory
        self.deploy_transport_factory = deploy_transport_factory
        self.files_factory = files_factory
        self.ledger = ChangeLedger(data_dir=self.data_dir)

    def _now(self) -> datetime:
        cur = self.clock()
        return cur.replace(tzinfo=UTC) if cur.tzinfo is None else cur

    def _update_plans_path(self) -> Path:
        return self.data_dir / "wp_plugin_update_plans.json"

    def _autoupdate_plans_path(self) -> Path:
        return self.data_dir / "wp_plugin_autoupdate_plans.json"

    def _recovery_plans_path(self) -> Path:
        return self.data_dir / "wp_plugin_recovery_plans.json"

    def _policies_path(self) -> Path:
        return self.data_dir / "wp_plugin_policies.json"

    def _audit(
        self,
        actor: str,
        *,
        action: str,
        target_id: str | None,
        success: bool,
        details: dict[str, Any],
    ) -> None:
        log_action(
            actor=actor,
            action=action,
            target="wp_plugins",
            target_id=target_id,
            success=success,
            details=details,
        )

    def _require(
        self,
        actor: str,
        *perms: Permission,
        action: str,
        target_id: str | None = None,
    ) -> tuple[Any | None, WpOpsResult | None]:
        try:
            resolved = resolve_actor(actor)
            for perm in perms:
                require_permission(resolved, perm)
            return resolved, None
        except AccessDenied as exc:
            self._audit(
                actor,
                action=action,
                target_id=target_id,
                success=False,
                details={"error_class": "AccessDenied", "executed": False},
            )
            return None, fail_result("AccessDenied", str(exc), executed=False)

    def _resolve_site(self, site_id: str) -> tuple[Site | None, WpOpsResult | None]:
        try:
            sites = load_sites(self.registry_path, data_dir=self.data_dir)
        except ValueError as exc:
            return None, fail_result("ConfigInvalid", str(exc), executed=False)
        site = site_by_id(sites, site_id)
        if site is None:
            return None, fail_result(
                "UnknownSite",
                "Okänd webbplats.",
                site_id=site_id,
                executed=False,
            )
        return site, None

    def _bridge_client(self, site: Site) -> tuple[Any | None, WpOpsResult | None]:
        if self.bridge_factory is not None:
            client = self.bridge_factory(site)
        else:
            from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

            client = bridge_client_for_site(site)
        if client is None:
            return None, fail_result(
                "BridgeUnconfigured",
                "Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                site_id=site.id,
                executed=False,
                live_calls=False,
            )
        return client, None

    def _deploy_transport(self, site: Site) -> Any | None:
        if self.deploy_transport_factory is not None:
            return self.deploy_transport_factory(site)
        if is_mock_mode():
            return None
        from ecom_ops.integrations.wp.sftp_deploy_transport import (
            SshDeployTransport,
            deploy_ssh_enabled,
        )

        if not deploy_ssh_enabled():
            return None
        return SshDeployTransport(site, self.data_dir)

    def _mock_local_tree(self, site: Site) -> LocalTree:
        if self.files_factory is not None:
            tr = self.files_factory(site)
            if isinstance(tr, LocalTree):
                return tr
        root = site.files_root or "/var/www/unconfigured"
        return LocalTree(root, self.data_dir / "wp_files_mock" / site.id)

    # --- JSON persistence helpers --------------------------------------- #

    def _load_json_dict(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _load_plans(self, path: Path) -> list[dict[str, Any]]:
        raw = self._load_json_dict(path)
        plans = raw.get("plans")
        if not isinstance(plans, list):
            return []
        return [dict(row) for row in plans if isinstance(row, dict)]

    def _save_plans(self, path: Path, plans: list[dict[str, Any]]) -> None:
        payload = json.dumps({"plans": plans}, ensure_ascii=False, indent=2)
        atomic_write_text(path, payload)

    def _append_plan(self, path: Path, plan: dict[str, Any]) -> None:
        with _STORE_LOCK, advisory_file_lock(path.with_suffix(".json.lock")):
            rows = self._load_plans(path)
            rows.append(dict(plan))
            self._save_plans(path, rows[-200:])

    def _update_plan(self, path: Path, updated: dict[str, Any]) -> None:
        pid = str(updated.get("plan_id") or "")
        with _STORE_LOCK, advisory_file_lock(path.with_suffix(".json.lock")):
            rows = self._load_plans(path)
            replaced = False
            for idx, row in enumerate(rows):
                if row.get("plan_id") == pid:
                    rows[idx] = dict(updated)
                    replaced = True
                    break
            if not replaced:
                rows.append(dict(updated))
            self._save_plans(path, rows[-200:])

    def _find_plan(self, path: Path, site_id: str, plan_id: str) -> dict[str, Any] | None:
        for row in self._load_plans(path):
            if row.get("plan_id") == plan_id and row.get("site_id") == site_id:
                return row
        return None


__all__ = ["PluginOpsService"]
