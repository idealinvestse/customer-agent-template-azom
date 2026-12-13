"""WordPress plugin execution mixin: canary updates, auto-update writes, recovery & WSOD quarantine."""

from __future__ import annotations

import importlib
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ecom_ops.rbac import Permission
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.file_paths import (
    SEGMENT_RE,
    SLUG_RE,
    PathRejected,
    TransportError,
    plan_expired,
    sensitive_relative,
)
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks, hold_site
from ecom_ops.wp_ops.models import Site, WpOpsResult, fail_result, ok_result
from ecom_ops.wp_ops.plugin_policy import (
    is_bridge_plugin,
    normalize_plugin_slug,
)

_ORIG_ENV_FLAG = env_flag
_ORIG_IS_MOCK_MODE = is_mock_mode
_ORIG_HOLD_MUTATION_LOCKS = hold_mutation_locks
_ORIG_HOLD_SITE = hold_site
_ORIG_PLAN_EXPIRED = plan_expired
_ORIG_SENSITIVE_RELATIVE = sensitive_relative
_ORIG_IS_BRIDGE_PLUGIN = is_bridge_plugin
_ORIG_NORMALIZE_PLUGIN_SLUG = normalize_plugin_slug
_ORIG_FAIL_RESULT = fail_result
_ORIG_OK_RESULT = ok_result


def _ps_mod() -> Any:
    mod = sys.modules.get("ecom_ops.wp_ops.plugin_service")
    if mod is None:
        mod = importlib.import_module("ecom_ops.wp_ops.plugin_service")
    return mod


def _ps_attr(name: str, local_val: Any, orig_val: Any) -> Any:
    """Resolve a monkeypatchable symbol, honoring patches on ``plugin_service``."""
    ps = sys.modules.get("ecom_ops.wp_ops.plugin_service")
    if ps is not None and hasattr(ps, name):
        ps_val = getattr(ps, name)
        if ps_val is not orig_val:
            return ps_val
    return local_val


def _collect_canary_results(step_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"slug": sr["slug"], **cr}
        for sr in step_results
        for cr in sr.get("canary_results", [])
    ]


class PluginExecMixin:
    """Mixin providing plan execution, canary batches, recovery, and out-of-band quarantine."""

    def _load_verified_plan(
        self: Any,
        *,
        site: Site,
        plans_path: Path,
        plan_id: str,
        expected_sha256: str,
        not_found_msg: str,
        canonical_payload_fn: Callable[[dict[str, Any]], dict[str, Any]],
        include_status_on_not_executable: bool = False,
    ) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
        """Load a stored plan inside a held site lock and verify status, TTL, and SHA-256."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _expired = _ps_attr("plan_expired", plan_expired, _ORIG_PLAN_EXPIRED)

        plan = self._find_plan(plans_path, site.id, plan_id)
        if plan is None:
            return None, _fail("UnknownPlan", not_found_msg, executed=False)
        if plan.get("status") != "planned":
            extra = {"status": plan.get("status")} if include_status_on_not_executable else {}
            return None, _fail(
                "PlanNotExecutable",
                f"Planen kan inte köras (status={plan.get('status')}).",
                plan_id=plan_id,
                executed=False,
                **extra,
            )
        if _expired(plan, self._now()):
            plan["status"] = "expired"
            self._update_plan(plans_path, plan)
            return None, _fail("Expired", "Planen har gått ut (12h TTL).", plan_id=plan_id, executed=False)

        recomputed = ps._canonical_sha256(canonical_payload_fn(plan))
        if (
            str(expected_sha256 or "").strip() != str(plan.get("plan_sha256") or "")
            or recomputed != plan.get("plan_sha256")
        ):
            return None, _fail(
                "DigestMismatch",
                "Låst plan_sha256 matchar inte planen."
                if include_status_on_not_executable
                else "Låst plan_sha256 matchar inte.",
                plan_id=plan_id,
                executed=False,
            )
        return plan, None

    def _resolve_quarantine_transport(
        self: Any,
        site: Site,
        *,
        gate_msg: str,
        ssh_msg: str,
    ) -> tuple[Any | None, str, bool, WpOpsResult | None]:
        """Enforce restore gates and resolve SFTP/mock transport for quarantine actions."""
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _mock_mode = _ps_attr("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
        _env_flag = _ps_attr("env_flag", env_flag, _ORIG_ENV_FLAG)

        if not _mock_mode():
            if not _env_flag("AZOM_WP_RESTORE_ENABLED"):
                return (
                    None,
                    "",
                    False,
                    _fail(
                        "RestoreGateDisabled",
                        gate_msg,
                        site_id=site.id,
                        executed=False,
                        live_calls=False,
                    ),
                )
            dt = self._deploy_transport(site)
            if dt is None:
                return (
                    None,
                    "",
                    False,
                    _fail(
                        "DeploySshUnconfigured",
                        ssh_msg,
                        site_id=site.id,
                        executed=False,
                        live_calls=False,
                    ),
                )
            return dt, "sftp_deploy", True, None
        dt = self.deploy_transport_factory(site) if self.deploy_transport_factory is not None else None
        return dt, ("sftp_deploy" if dt is not None else "local_mock"), False, None

    def execute_plugin_update_plan(
        self: Any,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        expected_sha256: str,
        allow_critical: bool = False,
    ) -> WpOpsResult:
        """Execute a hash-pinned ``plu-*`` plan sequentially with canary stop-on-fail."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _mock_mode = _ps_attr("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
        _env_flag = _ps_attr("env_flag", env_flag, _ORIG_ENV_FLAG)
        _hold_mut = _ps_attr("hold_mutation_locks", hold_mutation_locks, _ORIG_HOLD_MUTATION_LOCKS)
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)
        _norm_slug = _ps_attr("normalize_plugin_slug", normalize_plugin_slug, _ORIG_NORMALIZE_PLUGIN_SLUG)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)

        killed = ps._kill_switch_block()
        if killed is not None:
            return killed

        _actor, denied = self._require(
            actor,
            Permission.WP_OPS_ADMIN,
            action="wp_plugin_update_execute",
            target_id=f"{site_id}:{plan_id}",
        )
        if denied is not None:
            return denied

        if not _mock_mode():
            if not _env_flag("AZOM_WP_PLUGIN_UPDATES_ENABLED"):
                return _fail(
                    "PluginUpdatesDisabled",
                    "Live-uppdatering av plugins är avstängd (sätt AZOM_WP_PLUGIN_UPDATES_ENABLED=1 i processmiljön).",
                    site_id=site_id,
                    plan_id=plan_id,
                    executed=False,
                    live_calls=False,
                )
            if not _env_flag("AZOM_WP_BRIDGE_ENABLED"):
                return _fail(
                    "BridgeDisabled",
                    "Azom Ops Bridge krävs för plugin-uppdateringar (AZOM_WP_BRIDGE_ENABLED=1).",
                    site_id=site_id,
                    plan_id=plan_id,
                    executed=False,
                    live_calls=False,
                )

        if not ps._PLU_RE.fullmatch(str(plan_id or "").strip()):
            return _fail("UnknownPlan", "Ogiltigt plan-id.", executed=False)

        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        try:
            with (
                _hold_mut(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks"),
                _hold_site(site.id),
            ):
                plan, plan_err = self._load_verified_plan(
                site=site,
                plans_path=self._update_plans_path(),
                plan_id=plan_id,
                expected_sha256=expected_sha256,
                not_found_msg="Uppdateringsplanen hittades inte.",
                canonical_payload_fn=lambda p: {
                    "plan_id": p["plan_id"],
                    "site_id": p["site_id"],
                    "environment": p["environment"],
                    "selection_mode": p["selection_mode"],
                    "policy": p["policy"],
                    "include_critical": bool(p["include_critical"]),
                    "canary": bool(p["canary"]),
                    "batches": p["batches"],
                },
                include_status_on_not_executable=True,
            )
            if plan_err is not None or plan is None:
                return plan_err or _fail("UnknownPlan", "Uppdateringsplanen hittades inte.", executed=False)

            if plan.get("has_critical") and not allow_critical:
                return _fail(
                    "CriticalApprovalRequired",
                    "Planen innehåller kritiska WooCommerce-/betalplugins och kräver explicit allow_critical=True.",
                    plan_id=plan_id,
                    executed=False,
                )

            batches = list(plan.get("batches") or [])
            if not batches:
                return _fail(
                    "NoUpdatesSelected",
                    "Planen innehåller inga valda plugin-uppdateringar.",
                    plan_id=plan_id,
                    executed=False,
                )

            client, bridge_err = self._bridge_client(site)
            if bridge_err is not None or client is None:
                return bridge_err or _fail("BridgeUnconfigured", "Bridge ej konfigurerad.", executed=False)

            step_results: list[dict[str, Any]] = []
            change_ids: list[str] = []
            live_calls = bool(getattr(client, "is_live", False))
            canary_fn = ps.canary_paths_for_plugin

            for batch in batches:
                stage = str(batch.get("stage") or "batch")
                for item in list(batch.get("plugins") or []):
                    slug = _norm_slug(str(item.get("slug") or item.get("plugin_file") or ""))
                    plugin_file = str(item.get("plugin_file") or "")
                    from_ver = str(item.get("from_version") or "")
                    to_ver = str(item.get("to_version") or "")
                    if _is_bridge(slug) or _is_bridge(plugin_file):
                        return _fail(
                            "BridgeSelfProtectionRefused",
                            "azom-ops-bridge kan aldrig uppdateras via automatik.",
                            plan_id=plan_id,
                            executed=bool(change_ids),
                        )

                    req_id = "chg-" + uuid.uuid4().hex[:12]
                    if item.get("canary_paths"):
                        item_canary_paths = list(item.get("canary_paths") or [])
                    else:
                        try:
                            item_canary_paths = list(
                                canary_fn(item, is_woocommerce_site=bool(site.woocommerce), site=site)
                            )
                        except TypeError:
                            item_canary_paths = list(
                                canary_fn(item, is_woocommerce_site=bool(site.woocommerce))
                            )
                    try:
                        res = client.update_plugin(
                            change_id=req_id,
                            plugin_file=plugin_file,
                            target_version=to_ver or None,
                            backup_before=True,
                            probe_health=True,
                            canary_paths=item_canary_paths,
                        )
                    except Exception as exc:
                        res = {
                            "ok": False,
                            "plugin_file": plugin_file,
                            "slug": slug,
                            "from_version": from_ver,
                            "to_version": to_ver,
                            "backup_id": "",
                            "backup_sha256": "",
                            "http_status": 0,
                            "auto_reverted": False,
                            "canary_results": [],
                            "error": str(exc)[:160],
                        }

                    ok_step = bool(res.get("ok"))
                    auto_reverted = bool(res.get("auto_reverted"))
                    backup_id = str(res.get("backup_id") or "")
                    backup_sha = str(res.get("backup_sha256") or "")
                    step_canary_results = [
                        dict(cr) for cr in list(res.get("canary_results") or []) if isinstance(cr, dict)
                    ]
                    ledger_row = self.ledger.record_change(
                        site_id=site.id,
                        environment=site.environment,
                        category="plugin_update",
                        transport="bridge",
                        actor=actor,
                        summary=f"Plugin-uppdatering {slug}: {from_ver} -> {res.get('to_version') or to_ver}",
                        target_ref=f"plugin:{slug}",
                        before_data={
                            "slug": slug,
                            "plugin_file": plugin_file,
                            "version": from_ver,
                            "backup_id": backup_id,
                            "backup_sha256": backup_sha,
                        },
                        after_data={
                            "slug": slug,
                            "plugin_file": plugin_file,
                            "version": str(res.get("to_version") or (from_ver if not ok_step else to_ver)),
                            "http_status": int(res.get("http_status") or 0),
                            "auto_reverted": auto_reverted,
                            "backup_id": backup_id,
                            "canary_paths": item_canary_paths,
                            "canary_results": step_canary_results,
                            "error": res.get("error"),
                        },
                        status="applied" if ok_step else ("rolled_back" if auto_reverted else "failed"),
                        batch_id=plan_id,
                        metadata={
                            "plan_id": plan_id,
                            "stage": stage,
                            "slug": slug,
                            "plugin_file": plugin_file,
                            "backup_id": backup_id,
                            "backup_sha256": backup_sha,
                            "bridge_change_id": req_id,
                            "canary_paths": item_canary_paths,
                            "canary_results": step_canary_results,
                        },
                    )
                    step_rec = {
                        "slug": slug,
                        "plugin_file": plugin_file,
                        "stage": stage,
                        "ok": ok_step,
                        "from_version": from_ver,
                        "to_version": str(res.get("to_version") or to_ver),
                        "backup_id": backup_id,
                        "http_status": int(res.get("http_status") or 0),
                        "auto_reverted": auto_reverted,
                        "canary_paths": item_canary_paths,
                        "canary_results": step_canary_results,
                        "error": res.get("error"),
                        "change_id": ledger_row["change_id"],
                    }
                    step_results.append(step_rec)
                    change_ids.append(ledger_row["change_id"])

                    if not ok_step:
                        all_canary_results = _collect_canary_results(step_results)
                        plan["status"] = "halted_on_failure"
                        plan["executed"] = True
                        plan["executed_at"] = self._now().isoformat()
                        plan["executed_by"] = actor
                        plan["results"] = step_results
                        plan["canary_results"] = all_canary_results
                        self._update_plan(self._update_plans_path(), plan)
                        self._audit(
                            actor,
                            action="wp_plugin_update_execute",
                            target_id=f"{site.id}:{plan_id}",
                            success=False,
                            details={
                                "error_class": "CanaryUpdateHalted",
                                "halted_at": slug,
                                "auto_reverted": auto_reverted,
                                "completed": len(step_results) - 1,
                                "canary_results": step_canary_results,
                                "live_calls": live_calls,
                            },
                        )
                        return _fail(
                            "CanaryUpdateHalted",
                            f"Uppdateringen stoppades vid '{slug}' (canary stop-on-fail; auto_reverted={auto_reverted}).",
                            site_id=site.id,
                            plan_id=plan_id,
                            halted_at=slug,
                            results=step_results,
                            canary_results=all_canary_results,
                            change_ids=change_ids,
                            executed=len(step_results) > 1,
                            live_calls=live_calls,
                        )

            all_canary_results = _collect_canary_results(step_results)
            plan["status"] = "executed"
            plan["executed"] = True
            plan["executed_at"] = self._now().isoformat()
            plan["executed_by"] = actor
            plan["results"] = step_results
            plan["canary_results"] = all_canary_results
            self._update_plan(self._update_plans_path(), plan)
        except LockTimeout as exc:
            return _fail("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

        self._audit(
            actor,
            action="wp_plugin_update_execute",
            target_id=f"{site.id}:{plan_id}",
            success=True,
            details={
                "updated_count": len(step_results),
                "change_ids": change_ids,
                "live_calls": live_calls,
            },
        )
        return _ok(
            f"Uppdateringsplan {plan_id} genomförd ({len(step_results)} plugin(s)).",
            site_id=site.id,
            plan_id=plan_id,
            results=step_results,
            canary_results=all_canary_results,
            change_ids=change_ids,
            executed=True,
            live_calls=live_calls,
        )

    def execute_plugin_autoupdate_plan(
        self: Any,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        expected_sha256: str,
    ) -> WpOpsResult:
        """Execute a hash-pinned ``pau-*`` plan against Bridge with Change Vault snapshot."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _mock_mode = _ps_attr("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
        _env_flag = _ps_attr("env_flag", env_flag, _ORIG_ENV_FLAG)
        _hold_mut = _ps_attr("hold_mutation_locks", hold_mutation_locks, _ORIG_HOLD_MUTATION_LOCKS)
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)

        killed = ps._kill_switch_block()
        if killed is not None:
            return killed

        _actor, denied = self._require(
            actor,
            Permission.WP_OPS_ADMIN,
            action="wp_plugin_autoupdate_execute",
            target_id=f"{site_id}:{plan_id}",
        )
        if denied is not None:
            return denied

        if not _mock_mode():
            if not _env_flag("AZOM_WP_AUTOUPDATE_WRITE_ENABLED"):
                return _fail(
                    "AutoupdateWriteDisabled",
                    "Skrivning av autouppdateringar är avstängd (sätt AZOM_WP_AUTOUPDATE_WRITE_ENABLED=1 i processmiljön).",
                    site_id=site_id,
                    plan_id=plan_id,
                    executed=False,
                    live_calls=False,
                )
            if not _env_flag("AZOM_WP_BRIDGE_ENABLED"):
                return _fail(
                    "BridgeDisabled",
                    "Azom Ops Bridge krävs för autouppdateringsändringar (AZOM_WP_BRIDGE_ENABLED=1).",
                    site_id=site_id,
                    plan_id=plan_id,
                    executed=False,
                    live_calls=False,
                )

        if not ps._PAU_RE.fullmatch(str(plan_id or "").strip()):
            return _fail("UnknownPlan", "Ogiltigt plan-id.", executed=False)

        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        try:
            with (
                _hold_mut(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks"),
                _hold_site(site.id),
            ):
                plan, plan_err = self._load_verified_plan(
                site=site,
                plans_path=self._autoupdate_plans_path(),
                plan_id=plan_id,
                expected_sha256=expected_sha256,
                not_found_msg="Autouppdateringsplanen hittades inte.",
                canonical_payload_fn=lambda p: {
                    "plan_id": p["plan_id"],
                    "site_id": p["site_id"],
                    "environment": p["environment"],
                    "preset": p["preset"],
                    "allow_critical": bool(p["allow_critical"]),
                    "changes": p["changes"],
                },
            )
            if plan_err is not None or plan is None:
                return plan_err or _fail("UnknownPlan", "Autouppdateringsplanen hittades inte.", executed=False)

            bridge_changes: list[dict[str, Any]] = []
            for item in list(plan.get("changes") or []):
                pfile = str(item.get("plugin_file") or "")
                if _is_bridge(pfile) or _is_bridge(str(item.get("slug") or "")):
                    return _fail(
                        "BridgeSelfProtectionRefused",
                        "azom-ops-bridge kan aldrig få autouppdatering ändrad.",
                        plan_id=plan_id,
                        executed=False,
                    )
                bridge_changes.append({"plugin_file": pfile, "enabled": bool(item.get("enabled"))})

            if not bridge_changes:
                plan["status"] = "executed"
                plan["executed"] = True
                plan["executed_at"] = self._now().isoformat()
                plan["executed_by"] = actor
                self._update_plan(self._autoupdate_plans_path(), plan)
                return _ok(
                    f"Autouppdateringsplan {plan_id} hade inga ändringar att applicera (redan i synk).",
                    site_id=site.id,
                    plan_id=plan_id,
                    change_id="",
                    result={"ok": True, "before": [], "after": [], "applied": [], "filter_warnings": []},
                    executed=False,
                    live_calls=False,
                )

            client, bridge_err = self._bridge_client(site)
            if bridge_err is not None or client is None:
                return bridge_err or _fail("BridgeUnconfigured", "Bridge ej konfigurerad.", executed=False)
            live_calls = bool(getattr(client, "is_live", False))
            try:
                res = client.set_plugin_autoupdates(changes=bridge_changes)
            except Exception as exc:
                return _fail(
                    "BridgeError",
                    f"Autouppdateringsändring misslyckades: {str(exc)[:160]}",
                    site_id=site.id,
                    plan_id=plan_id,
                    executed=False,
                    live_calls=live_calls,
                )

            ledger_row = self.ledger.record_change(
                site_id=site.id,
                environment=site.environment,
                category="plugin_autoupdate",
                transport="bridge",
                actor=actor,
                summary=f"Autouppdateringar uppdaterade ({len(bridge_changes)} ändring(ar))",
                target_ref=f"autoupdate:{site.id}",
                before_data={"auto_update_plugins": list(res.get("before") or [])},
                after_data={"auto_update_plugins": list(res.get("after") or [])},
                status="applied",
                metadata={
                    "plan_id": plan_id,
                    "applied": list(res.get("applied") or []),
                    "filter_warnings": list(res.get("filter_warnings") or []),
                },
            )
            plan["status"] = "executed"
            plan["executed"] = True
            plan["executed_at"] = self._now().isoformat()
            plan["executed_by"] = actor
            plan["change_id"] = ledger_row["change_id"]
            self._update_plan(self._autoupdate_plans_path(), plan)
        except LockTimeout as exc:
            return _fail("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

        self._audit(
            actor,
            action="wp_plugin_autoupdate_execute",
            target_id=f"{site.id}:{plan_id}",
            success=True,
            details={"change_id": ledger_row["change_id"], "live_calls": live_calls},
        )
        return _ok(
            f"Autouppdateringsplan {plan_id} genomförd (snapshot {ledger_row['change_id']}).",
            site_id=site.id,
            plan_id=plan_id,
            change_id=ledger_row["change_id"],
            result=res,
            executed=True,
            live_calls=live_calls,
        )

    def execute_plugin_recovery_plan(
        self: Any,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        expected_sha256: str,
    ) -> WpOpsResult:
        """Execute a hash-pinned ``plr-*`` recovery plan with Change Vault recording."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _mock_mode = _ps_attr("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
        _env_flag = _ps_attr("env_flag", env_flag, _ORIG_ENV_FLAG)
        _hold_mut = _ps_attr("hold_mutation_locks", hold_mutation_locks, _ORIG_HOLD_MUTATION_LOCKS)
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)

        killed = ps._kill_switch_block()
        if killed is not None:
            return killed

        _actor, denied = self._require(
            actor,
            Permission.WP_OPS_ADMIN,
            Permission.WP_OPS_RESTORE,
            action="wp_plugin_recovery_execute",
            target_id=f"{site_id}:{plan_id}",
        )
        if denied is not None:
            return denied

        if not _mock_mode() and not _env_flag("AZOM_WP_RESTORE_ENABLED"):
            return _fail(
                "RestoreGateDisabled",
                "Live-återställning är avstängd (sätt AZOM_WP_RESTORE_ENABLED=1 i processmiljön).",
                site_id=site_id,
                plan_id=plan_id,
                executed=False,
                live_calls=False,
            )

        if not ps._PLR_RE.fullmatch(str(plan_id or "").strip()):
            return _fail("UnknownPlan", "Ogiltigt plan-id.", executed=False)

        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        try:
            with (
                _hold_mut(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks"),
                _hold_site(site.id),
            ):
                plan, plan_err = self._load_verified_plan(
                site=site,
                plans_path=self._recovery_plans_path(),
                plan_id=plan_id,
                expected_sha256=expected_sha256,
                not_found_msg="Återställningsplanen hittades inte.",
                canonical_payload_fn=lambda p: {
                    "plan_id": p["plan_id"],
                    "site_id": p["site_id"],
                    "environment": p["environment"],
                    "slug": p["slug"],
                    "plugin_file": p["plugin_file"],
                    "action": p["action"],
                    "change_id": p["change_id"],
                    "backup_id": p["backup_id"],
                },
            )
            if plan_err is not None or plan is None:
                return plan_err or _fail("UnknownPlan", "Återställningsplanen hittades inte.", executed=False)

            slug = str(plan["slug"])
            if _is_bridge(slug) or _is_bridge(str(plan.get("plugin_file") or "")):
                return _fail(
                    "BridgeSelfProtectionRefused",
                    "azom-ops-bridge är självskyddad.",
                    plan_id=plan_id,
                    executed=False,
                )

            rec_action = str(plan["action"])
            if rec_action in {"quarantine_sftp", "restore_from_quarantine"}:
                if rec_action == "quarantine_sftp":
                    out = self._quarantine_locked(site, slug, actor=actor, kind="plugin", plan_id=plan_id)
                else:
                    out = self._unquarantine_locked(
                        site, slug, actor=actor, quarantine_name="", kind="plugin", plan_id=plan_id
                    )
                if not out.ok:
                    return out
                plan["status"] = "executed"
                plan["executed"] = True
                plan["executed_at"] = self._now().isoformat()
                plan["executed_by"] = actor
                plan["result_change_id"] = (out.data or {}).get("change_id", "")
                self._update_plan(self._recovery_plans_path(), plan)
                return _ok(
                    out.message,
                    site_id=site.id,
                    plan_id=plan_id,
                    action=rec_action,
                    **{k: v for k, v in (out.data or {}).items() if k not in {"site_id", "plan_id"}},
                )

            if not _mock_mode() and not _env_flag("AZOM_WP_BRIDGE_ENABLED"):
                return _fail(
                    "BridgeDisabled",
                    "Azom Ops Bridge krävs för denna återställning (AZOM_WP_BRIDGE_ENABLED=1).",
                    site_id=site.id,
                    plan_id=plan_id,
                    executed=False,
                    live_calls=False,
                )

            client, bridge_err = self._bridge_client(site)
            if bridge_err is not None or client is None:
                return bridge_err or _fail("BridgeUnconfigured", "Bridge ej konfigurerad.", executed=False)
            live_calls = bool(getattr(client, "is_live", False))

            if rec_action == "rollback_snapshot":
                res: dict[str, Any] = {}
                failed_exc: Exception | None = None
                try:
                    raw_res = client.rollback_plugin(
                        change_id=str(plan.get("change_id") or plan_id),
                        plugin_file=str(plan["plugin_file"]),
                        backup_id=str(plan["backup_id"]),
                        probe_health=True,
                    )
                    if isinstance(raw_res, dict):
                        res = raw_res
                except Exception as exc:
                    failed_exc = exc
                    attached = getattr(exc, "bridge_response", None)
                    if isinstance(attached, dict):
                        res = dict(attached)

                if failed_exc is not None or not res.get("ok"):
                    raw_err = (
                        res.get("error")
                        or res.get("error_code")
                        or (str(failed_exc) if failed_exc is not None else "")
                        or "Bridge rapporterade misslyckad plugin-återställning."
                    )
                    scrubbed_err = redact_secret_text(str(raw_err), redact_whole_lines=True)[:200]
                    http_status = int(res.get("http_status") or (500 if failed_exc is not None else 0))
                    failed_row = self.ledger.record_change(
                        site_id=site.id,
                        environment=site.environment,
                        category="plugin_rollback",
                        transport="bridge",
                        actor=actor,
                        summary=f"Misslyckad plugin-rollback {slug} från {plan['backup_id']}",
                        target_ref=f"plugin:{slug}",
                        before_data={
                            "slug": slug,
                            "plugin_file": plan["plugin_file"],
                            "backup_id": str(plan["backup_id"]),
                        },
                        after_data={
                            "slug": slug,
                            "plugin_file": plan["plugin_file"],
                            "backup_id": str(plan["backup_id"]),
                            "restored_version": str(res.get("restored_version") or ""),
                            "http_status": http_status,
                            "error": scrubbed_err,
                        },
                        status="rollback_probe_failed",
                        parent_change_id=str(plan.get("change_id") or "") or None,
                        metadata={
                            "plan_id": plan_id,
                            "slug": slug,
                            "plugin_file": plan["plugin_file"],
                            "backup_id": plan["backup_id"],
                            "http_status": http_status,
                            "error": scrubbed_err,
                        },
                    )
                    self._audit(
                        actor,
                        action="wp_plugin_recovery_execute",
                        target_id=f"{site.id}:{plan_id}",
                        success=False,
                        details={
                            "error_class": "RollbackFailed",
                            "recovery_action": rec_action,
                            "slug": slug,
                            "change_id": failed_row["change_id"],
                            "http_status": http_status,
                            "error": scrubbed_err,
                            "live_calls": live_calls,
                        },
                    )
                    fail_kwargs: dict[str, Any] = {
                        "site_id": site.id,
                        "plan_id": plan_id,
                        "change_id": failed_row["change_id"],
                        "executed": False,
                        "live_calls": live_calls,
                    }
                    if res:
                        fail_kwargs["result"] = res
                    return _fail(
                        "RollbackFailed",
                        f"Plugin-återställning misslyckades: {scrubbed_err}"[:200],
                        **fail_kwargs,
                    )
                ledger_row = self.ledger.record_change(
                    site_id=site.id,
                    environment=site.environment,
                    category="plugin_rollback",
                    transport="bridge",
                    actor=actor,
                    summary=f"Plugin-rollback {slug} från {plan['backup_id']}",
                    target_ref=f"plugin:{slug}",
                    before_data={"slug": slug, "plugin_file": plan["plugin_file"]},
                    after_data={
                        "slug": slug,
                        "plugin_file": plan["plugin_file"],
                        "restored_version": str(res.get("restored_version") or ""),
                        "backup_id": str(plan["backup_id"]),
                        "http_status": int(res.get("http_status") or 200),
                    },
                    status="applied",
                    parent_change_id=str(plan.get("change_id") or "") or None,
                    metadata={
                        "plan_id": plan_id,
                        "slug": slug,
                        "plugin_file": plan["plugin_file"],
                        "backup_id": plan["backup_id"],
                    },
                )
                if plan.get("change_id"):
                    self.ledger.mark_rolled_back(
                        site.id,
                        str(plan["change_id"]),
                        rollback_change_id=ledger_row["change_id"],
                    )
            else:
                try:
                    res = client.toggle_plugin(
                        plugin_file=str(plan["plugin_file"]),
                        active=False,
                        probe_health=True,
                    )
                except Exception as exc:
                    return _fail(
                        "DeactivateFailed",
                        f"Avaktivering misslyckades: {str(exc)[:160]}",
                        site_id=site.id,
                        plan_id=plan_id,
                        executed=False,
                        live_calls=live_calls,
                    )
                if not res.get("ok"):
                    return _fail(
                        "DeactivateFailed",
                        "Bridge rapporterade misslyckad avaktivering.",
                        site_id=site.id,
                        plan_id=plan_id,
                        result=res,
                        executed=False,
                        live_calls=live_calls,
                    )
                ledger_row = self.ledger.record_change(
                    site_id=site.id,
                    environment=site.environment,
                    category="plugin_rollback",
                    transport="bridge",
                    actor=actor,
                    summary=f"Nödavaktivering av plugin {slug}",
                    target_ref=f"plugin:{slug}",
                    before_data={"slug": slug, "plugin_file": plan["plugin_file"], "active": True},
                    after_data={
                        "slug": slug,
                        "plugin_file": plan["plugin_file"],
                        "active": False,
                        "http_status": int(res.get("http_status") or 200),
                    },
                    status="applied",
                    metadata={
                        "plan_id": plan_id,
                        "slug": slug,
                        "plugin_file": plan["plugin_file"],
                        "recovery_action": "deactivate",
                    },
                )

            plan["status"] = "executed"
            plan["executed"] = True
            plan["executed_at"] = self._now().isoformat()
            plan["executed_by"] = actor
            plan["result_change_id"] = ledger_row["change_id"]
            self._update_plan(self._recovery_plans_path(), plan)
        except LockTimeout as exc:
            return _fail("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

        self._audit(
            actor,
            action="wp_plugin_recovery_execute",
            target_id=f"{site.id}:{plan_id}",
            success=True,
            details={
                "recovery_action": rec_action,
                "slug": slug,
                "change_id": ledger_row["change_id"],
                "live_calls": live_calls,
            },
        )
        return _ok(
            f"Återställningsplan {plan_id} genomförd ({rec_action} på {slug}).",
            site_id=site.id,
            plan_id=plan_id,
            action=rec_action,
            change_id=ledger_row["change_id"],
            result=res,
            executed=True,
            live_calls=live_calls,
        )

    def quarantine_plugin(
        self: Any,
        site_id: str,
        slug: str,
        *,
        actor: str,
        kind: str = "plugin",
    ) -> WpOpsResult:
        """Quarantine a plugin dir or MU-plugin out-of-band via ``SshDeployTransport`` (or mock tree)."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _hold_mut = _ps_attr("hold_mutation_locks", hold_mutation_locks, _ORIG_HOLD_MUTATION_LOCKS)
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)

        killed = ps._kill_switch_block()
        if killed is not None:
            return killed
        _actor, denied = self._require(
            actor,
            Permission.WP_OPS_ADMIN,
            Permission.WP_OPS_RESTORE,
            action="wp_plugin_quarantine",
            target_id=f"{site_id}:{slug}",
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)
        try:
            with (
                _hold_mut(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks"),
                _hold_site(site.id),
            ):
                return self._quarantine_locked(site, slug, actor=actor, kind=kind)
        except LockTimeout as exc:
            return _fail("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

    def unquarantine_plugin(
        self: Any,
        site_id: str,
        slug: str,
        *,
        actor: str,
        quarantine_name: str = "",
        kind: str = "plugin",
    ) -> WpOpsResult:
        """Restore a quarantined plugin dir or MU-plugin out-of-band."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _hold_mut = _ps_attr("hold_mutation_locks", hold_mutation_locks, _ORIG_HOLD_MUTATION_LOCKS)
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)

        killed = ps._kill_switch_block()
        if killed is not None:
            return killed
        _actor, denied = self._require(
            actor,
            Permission.WP_OPS_ADMIN,
            Permission.WP_OPS_RESTORE,
            action="wp_plugin_unquarantine",
            target_id=f"{site_id}:{slug}",
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)
        try:
            with (
                _hold_mut(f"site:{site.id}", timeout=60.0, lock_dir=self.data_dir / "locks"),
                _hold_site(site.id),
            ):
                return self._unquarantine_locked(
                    site, slug, actor=actor, quarantine_name=quarantine_name, kind=kind
                )
        except LockTimeout as exc:
            return _fail("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

    def _validate_quarantine_target(self: Any, slug: str, kind: str) -> tuple[str, WpOpsResult | None]:
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _norm_slug = _ps_attr("normalize_plugin_slug", normalize_plugin_slug, _ORIG_NORMALIZE_PLUGIN_SLUG)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)
        _sens_rel = _ps_attr("sensitive_relative", sensitive_relative, _ORIG_SENSITIVE_RELATIVE)

        clean_kind = str(kind or "plugin").strip().lower()
        if clean_kind not in {"plugin", "mu_plugin"}:
            return "", _fail("InvalidTarget", "kind måste vara 'plugin' eller 'mu_plugin'.", executed=False)
        clean = str(slug or "").strip()
        if _is_bridge(clean):
            return "", _fail(
                "BridgeSelfProtectionRefused",
                "azom-ops-bridge är självskyddad och kan aldrig sättas i karantän.",
                executed=False,
            )
        if clean_kind == "plugin":
            norm = _norm_slug(clean)
            if not norm or not SLUG_RE.fullmatch(norm):
                return "", _fail("SlugRejected", "Ogiltigt plugin-slug.", executed=False)
            return norm, None
        if (
            not clean
            or "/" in clean
            or "\\" in clean
            or clean in {".", ".."}
            or _sens_rel(clean)
            or ps._QUARANTINE_MARKER in clean
        ):
            return "", _fail("PathRejected", "Ogiltigt MU-plugin-mål.", executed=False)
        if clean.lower().endswith(".php"):
            if SEGMENT_RE.fullmatch(clean) is None:
                return "", _fail("PathRejected", "Ogiltigt MU-plugin-filnamn.", executed=False)
            return clean, None
        if not SLUG_RE.fullmatch(clean):
            return "", _fail("SlugRejected", "Ogiltigt MU-plugin-slug.", executed=False)
        return clean, None

    def _quarantine_locked(
        self: Any,
        site: Site,
        slug: str,
        *,
        actor: str,
        kind: str = "plugin",
        plan_id: str = "",
    ) -> WpOpsResult:
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)

        target, invalid = self._validate_quarantine_target(slug, kind)
        if invalid is not None:
            return invalid
        clean_kind = str(kind or "plugin").strip().lower()

        dt, transport_name, live_calls, gate_err = self._resolve_quarantine_transport(
            site,
            gate_msg="Live-karantän kräver AZOM_WP_RESTORE_ENABLED=1 i processmiljön.",
            ssh_msg="Out-of-band karantän kräver AZOM_WP_DEPLOY_SSH=1 och *-wp-deployer-nyckel.",
        )
        if gate_err is not None:
            return gate_err

        try:
            if dt is not None:
                res = (
                    dt.quarantine_mu_plugin(target)
                    if clean_kind == "mu_plugin"
                    else dt.quarantine_plugin(target)
                )
            else:
                res = self._mock_quarantine(site, target, kind=clean_kind)
        except (PathRejected, TransportError) as exc:
            err_cls = exc.error_class if isinstance(exc, TransportError) else "PathRejected"
            return _fail(
                err_cls,
                f"Karantän misslyckades ({err_cls}).",
                site_id=site.id,
                executed=False,
                live_calls=live_calls,
            )

        q_name = str(res.get("quarantine_name") or "")
        ledger_row = self.ledger.record_change(
            site_id=site.id,
            environment=site.environment,
            category="plugin_quarantine",
            transport=transport_name,
            actor=actor,
            summary=f"Karantän ({clean_kind}): {target} -> {q_name}",
            target_ref=f"{clean_kind}:{target}",
            before_data={"action": "quarantine", "kind": clean_kind, "target": target, "quarantined": False},
            after_data={
                "action": "quarantine",
                "kind": clean_kind,
                "target": target,
                "quarantined": True,
                "quarantine_name": q_name,
            },
            status="applied",
            metadata={
                "action": "quarantine",
                "kind": clean_kind,
                "target": target,
                "quarantine_name": q_name,
                "plan_id": plan_id,
            },
        )
        self._audit(
            actor,
            action="wp_plugin_quarantine",
            target_id=f"{site.id}:{target}",
            success=True,
            details={"kind": clean_kind, "quarantine_name": q_name, "change_id": ledger_row["change_id"]},
        )
        return _ok(
            f"{target} satt i karantän ({q_name}).",
            site_id=site.id,
            kind=clean_kind,
            target=target,
            quarantine_name=q_name,
            change_id=ledger_row["change_id"],
            transport=transport_name,
            executed=True,
            live_calls=live_calls,
        )

    def _unquarantine_locked(
        self: Any,
        site: Site,
        slug: str,
        *,
        actor: str,
        quarantine_name: str = "",
        kind: str = "plugin",
        plan_id: str = "",
    ) -> WpOpsResult:
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)

        target, invalid = self._validate_quarantine_target(slug, kind)
        if invalid is not None:
            return invalid
        clean_kind = str(kind or "plugin").strip().lower()

        dt, transport_name, live_calls, gate_err = self._resolve_quarantine_transport(
            site,
            gate_msg="Återställning från karantän kräver AZOM_WP_RESTORE_ENABLED=1 i processmiljön.",
            ssh_msg="Out-of-band återställning kräver AZOM_WP_DEPLOY_SSH=1 och *-wp-deployer-nyckel.",
        )
        if gate_err is not None:
            return gate_err

        try:
            if dt is not None:
                res = (
                    dt.unquarantine_mu_plugin(target, quarantine_name=quarantine_name)
                    if clean_kind == "mu_plugin"
                    else dt.unquarantine_plugin(target, quarantine_name=quarantine_name)
                )
            else:
                res = self._mock_unquarantine(
                    site, target, quarantine_name=quarantine_name, kind=clean_kind
                )
        except (PathRejected, TransportError) as exc:
            err_cls = exc.error_class if isinstance(exc, TransportError) else "PathRejected"
            return _fail(
                err_cls,
                f"Återställning från karantän misslyckades ({err_cls}).",
                site_id=site.id,
                executed=False,
                live_calls=live_calls,
            )

        restored_from = str(res.get("restored_from") or quarantine_name)
        ledger_row = self.ledger.record_change(
            site_id=site.id,
            environment=site.environment,
            category="plugin_quarantine",
            transport=transport_name,
            actor=actor,
            summary=f"Återställd från karantän ({clean_kind}): {restored_from} -> {target}",
            target_ref=f"{clean_kind}:{target}",
            before_data={
                "action": "unquarantine",
                "kind": clean_kind,
                "target": target,
                "quarantined": True,
                "quarantine_name": restored_from,
            },
            after_data={
                "action": "unquarantine",
                "kind": clean_kind,
                "target": target,
                "quarantined": False,
            },
            status="applied",
            metadata={
                "action": "unquarantine",
                "kind": clean_kind,
                "target": target,
                "quarantine_name": restored_from,
                "plan_id": plan_id,
            },
        )
        self._audit(
            actor,
            action="wp_plugin_unquarantine",
            target_id=f"{site.id}:{target}",
            success=True,
            details={"kind": clean_kind, "restored_from": restored_from, "change_id": ledger_row["change_id"]},
        )
        return _ok(
            f"{target} återställd från karantän ({restored_from}).",
            site_id=site.id,
            kind=clean_kind,
            target=target,
            restored_from=restored_from,
            change_id=ledger_row["change_id"],
            transport=transport_name,
            executed=True,
            live_calls=live_calls,
        )

    def _mock_quarantine(self: Any, site: Site, target: str, *, kind: str) -> dict[str, Any]:
        ps = _ps_mod()
        tree = self._mock_local_tree(site)
        folder = "mu-plugins" if kind == "mu_plugin" else "plugins"
        parent = tree._local_checked(f"{tree.remote_root}/wp-content/{folder}")
        src = tree._local_checked(f"{tree.remote_root}/wp-content/{folder}/{target}")
        if not src.exists():
            raise TransportError("FileMissing")
        if src.is_symlink():
            raise PathRejected("symlink")
        if kind == "plugin" and not src.is_dir():
            raise PathRejected("directory")
        qid = uuid.uuid4().hex[:8]
        q_name = f"{target}{ps._QUARANTINE_MARKER}{qid}"
        dst = parent / q_name
        src.rename(dst)
        return {"ok": True, "folder": folder, "target": target, "quarantine_name": q_name, "quarantine_id": qid}

    def _mock_unquarantine(
        self: Any, site: Site, target: str, *, quarantine_name: str = "", kind: str
    ) -> dict[str, Any]:
        ps = _ps_mod()
        tree = self._mock_local_tree(site)
        folder = "mu-plugins" if kind == "mu_plugin" else "plugins"
        parent = tree._local_checked(f"{tree.remote_root}/wp-content/{folder}")
        dst = tree._local_checked(f"{tree.remote_root}/wp-content/{folder}/{target}")
        if dst.exists():
            raise TransportError("FileExistsConflict")
        prefix = f"{target}{ps._QUARANTINE_MARKER}"
        chosen = str(quarantine_name or "").strip()
        if chosen:
            if not chosen.startswith(prefix) or ps._QUARANTINE_NAME_RE.fullmatch(chosen) is None:
                raise PathRejected("quarantine_name")
        else:
            if not parent.is_dir():
                raise TransportError("FileMissing")
            matches = sorted(
                p.name
                for p in parent.iterdir()
                if not p.is_symlink()
                and p.name.startswith(prefix)
                and ps._QUARANTINE_NAME_RE.fullmatch(p.name)
            )
            if not matches:
                raise TransportError("FileMissing")
            chosen = matches[-1]
        src = tree._local_checked(f"{tree.remote_root}/wp-content/{folder}/{chosen}")
        if not src.exists() or src.is_symlink():
            raise TransportError("FileMissing")
        src.rename(dst)
        return {"ok": True, "folder": folder, "target": target, "restored_from": chosen}


__all__ = ["PluginExecMixin"]
