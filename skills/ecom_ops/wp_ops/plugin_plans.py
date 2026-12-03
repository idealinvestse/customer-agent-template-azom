"""WordPress plugin planning mixin: SHA-256-pinned update, auto-update & recovery plans."""

from __future__ import annotations

import importlib
import json
import logging
import sys
import uuid
from typing import Any

from ecom_ops.rbac import Permission
from ecom_ops.wp_ops.change_ledger import valid_change_id
from ecom_ops.wp_ops.file_paths import SLUG_RE, plan_expired
from ecom_ops.wp_ops.locks import advisory_file_lock, hold_site
from ecom_ops.wp_ops.models import WpOpsResult, fail_result, ok_result
from ecom_ops.wp_ops.plugin_policy import (
    AUTOUPDATE_PRESET_CHOICES,
    default_autoupdate_policy,
    evaluate_autoupdate_drift,
    is_bridge_plugin,
    is_critical_plugin,
    normalize_autoupdate_preset,
    normalize_plugin_slug,
    select_plugin_updates,
    validate_autoupdate_policy,
)
from ecom_ops.wp_ops.store import atomic_write_text

logger = logging.getLogger(__name__)

_ORIG_SELECT_PLUGIN_UPDATES = select_plugin_updates
_ORIG_EVALUATE_AUTOUPDATE_DRIFT = evaluate_autoupdate_drift
_ORIG_VALIDATE_AUTOUPDATE_POLICY = validate_autoupdate_policy
_ORIG_DEFAULT_AUTOUPDATE_POLICY = default_autoupdate_policy
_ORIG_NORMALIZE_AUTOUPDATE_PRESET = normalize_autoupdate_preset
_ORIG_NORMALIZE_PLUGIN_SLUG = normalize_plugin_slug
_ORIG_IS_BRIDGE_PLUGIN = is_bridge_plugin
_ORIG_IS_CRITICAL_PLUGIN = is_critical_plugin
_ORIG_PLAN_EXPIRED = plan_expired
_ORIG_VALID_CHANGE_ID = valid_change_id
_ORIG_HOLD_SITE = hold_site
_ORIG_ADVISORY_FILE_LOCK = advisory_file_lock
_ORIG_ATOMIC_WRITE_TEXT = atomic_write_text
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


class PluginPlansMixin:
    """Mixin providing SHA-256-pinned planning and auto-update policy management."""

    def plan_plugin_updates(
        self: Any,
        site_id: str,
        *,
        actor: str,
        selection_mode: str = "policy",
        slugs: list[str] | None = None,
        policy: str = "non_critical_only",
        exclude_slugs: list[str] | None = None,
        include_critical: bool = False,
        canary: bool = True,
    ) -> WpOpsResult:
        """Build an immutable, SHA-256-pinned ``plu-*`` plugin update plan (never executes)."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _select_updates = _ps_attr(
            "select_plugin_updates", select_plugin_updates, _ORIG_SELECT_PLUGIN_UPDATES
        )
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)

        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        needed = (
            Permission.WP_OPS_ADMIN
            if (site.environment == "production" or include_critical)
            else Permission.WP_OPS_OPERATE
        )
        _actor, denied = self._require(
            actor, needed, action="wp_plugin_update_plan", target_id=site.id
        )
        if denied is not None:
            return denied

        inv = self.plugin_inventory(site.id, actor=actor, include_updates=True, include_wporg=False)
        if not inv.ok:
            return inv
        inv_data = inv.data or {}

        try:
            selection = _select_updates(
                list(inv_data.get("plugins") or []),
                selection_mode=selection_mode,
                slugs=slugs,
                policy=policy,
                exclude_slugs=exclude_slugs,
                include_critical=include_critical,
                canary=canary,
                wp_version=str(inv_data.get("wp_version") or ""),
                php_version=str(inv_data.get("php_version") or ""),
            )
        except ValueError as exc:
            return _fail("InvalidPlanArguments", str(exc), site_id=site.id, executed=False)

        warnings = list(selection["warnings"])
        constants = dict(inv_data.get("constants") or {})
        if constants.get("disallow_file_mods"):
            warnings.append(
                "DISALLOW_FILE_MODS är aktiv på sajten — live-uppdatering via Bridge kommer blockeras tills konstanten stängs av."
            )

        woo_essential_pages: dict[str, Any] | None = None
        if bool(site.woocommerce) and not getattr(site, "canary_paths", ()):
            woo_diag_fn = getattr(self, "bridge_woo_diagnostics", None)
            if callable(woo_diag_fn):
                try:
                    wdiag = woo_diag_fn(site.id, log_lines=10, actor=actor)
                    wdata = (
                        wdiag.data
                        if (getattr(wdiag, "ok", False) and isinstance(getattr(wdiag, "data", None), dict))
                        else {}
                    )
                    inner = (
                        wdata.get("woo_diagnostics")
                        if isinstance(wdata.get("woo_diagnostics"), dict)
                        else wdata
                    )
                    if isinstance(inner, dict) and isinstance(inner.get("essential_pages"), dict):
                        woo_essential_pages = dict(inner["essential_pages"])
                except Exception:
                    woo_essential_pages = None

        batches_with_canary: list[dict[str, Any]] = []
        plan_canary_paths: list[str] = []
        per_plugin_canary_paths: dict[str, list[str]] = {}
        canary_fn = ps.canary_paths_for_plugin
        for batch in list(selection["batches"]):
            batch_copy = dict(batch)
            enriched_plugins: list[dict[str, Any]] = []
            for pitem in list(batch.get("plugins") or []):
                p_copy = dict(pitem)
                try:
                    c_paths = canary_fn(
                        p_copy,
                        is_woocommerce_site=bool(site.woocommerce),
                        site=site,
                        woo_essential_pages=woo_essential_pages,
                    )
                except TypeError:
                    c_paths = canary_fn(p_copy, is_woocommerce_site=bool(site.woocommerce))
                p_copy["canary_paths"] = c_paths
                pslug = str(p_copy.get("slug") or "")
                if pslug:
                    per_plugin_canary_paths[pslug] = c_paths
                for cp in c_paths:
                    if cp not in plan_canary_paths:
                        plan_canary_paths.append(cp)
                enriched_plugins.append(p_copy)
            batch_copy["plugins"] = enriched_plugins
            batches_with_canary.append(batch_copy)
        if not plan_canary_paths:
            plan_canary_paths = list(ps.DEFAULT_CANARY_PATHS)

        preconditions: dict[str, Any] = {
            "canary_paths": plan_canary_paths,
            "per_plugin_canary_paths": per_plugin_canary_paths,
            "disallow_file_mods": bool(constants.get("disallow_file_mods")),
            "requires_allow_critical": bool(selection["has_critical"]),
        }

        now = self._now()
        plan_id = "plu-" + uuid.uuid4().hex[:12]
        canonical_body = {
            "plan_id": plan_id,
            "site_id": site.id,
            "environment": site.environment,
            "selection_mode": str(selection_mode).strip().lower(),
            "policy": str(policy).strip().lower(),
            "include_critical": bool(include_critical),
            "canary": bool(canary),
            "batches": batches_with_canary,
        }
        plan_sha256 = ps._canonical_sha256(canonical_body)
        plan: dict[str, Any] = {
            **canonical_body,
            "plan_sha256": plan_sha256,
            "selected_count": len(selection["selected"]),
            "skipped": selection["skipped"],
            "warnings": warnings,
            "has_critical": bool(selection["has_critical"]),
            "disallow_file_mods": bool(constants.get("disallow_file_mods")),
            "canary_paths": plan_canary_paths,
            "preconditions": preconditions,
            "status": "planned",
            "executed": False,
            "approval_required": True,
            "created_by": actor,
            "created_at": now.isoformat(),
            "expires_at": (now + ps._PLAN_TTL).isoformat(),
            "results": [],
        }
        with _hold_site(site.id):
            self._append_plan(self._update_plans_path(), plan)

        self._audit(
            actor,
            action="wp_plugin_update_plan",
            target_id=f"{site.id}:{plan_id}",
            success=True,
            details={
                "plan_id": plan_id,
                "plan_sha256": plan_sha256,
                "selected_count": plan["selected_count"],
                "has_critical": plan["has_critical"],
                "canary_paths": plan_canary_paths,
                "executed": False,
            },
        )
        return _ok(
            f"Uppdateringsplan {plan_id} skapad ({plan['selected_count']} plugin(s), godkännande krävs).",
            plan=plan,
            plan_id=plan_id,
            plan_sha256=plan_sha256,
            batches=plan["batches"],
            skipped=plan["skipped"],
            warnings=plan["warnings"],
            has_critical=plan["has_critical"],
            canary_paths=plan_canary_paths,
            preconditions=preconditions,
            executed=False,
            approval_required=True,
            live_calls=bool(inv_data.get("live_calls", False)),
        )

    def list_plugin_update_plans(self: Any, site_id: str, *, actor: str) -> WpOpsResult:
        """List stored ``plu-*`` update plans for ``site_id``."""
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _expired = _ps_attr("plan_expired", plan_expired, _ORIG_PLAN_EXPIRED)

        _actor, denied = self._require(
            actor, Permission.WP_OPS_READ, action="wp_plugin_update_plan_list", target_id=site_id
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)
        now = self._now()
        rows: list[dict[str, Any]] = []
        for plan in self._load_plans(self._update_plans_path()):
            if plan.get("site_id") != site.id:
                continue
            item = dict(plan)
            if item.get("status") == "planned" and _expired(item, now):
                item["status"] = "expired"
            rows.append(item)
        rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return _ok(
            f"{len(rows)} uppdateringsplan(er).",
            site_id=site.id,
            plans=rows,
            executed=False,
            live_calls=False,
        )

    def get_autoupdate_policy(self: Any, site_id: str, *, actor: str) -> WpOpsResult:
        """Read declarative per-site auto-update policy (or fail-closed default)."""
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _validate_policy = _ps_attr(
            "validate_autoupdate_policy", validate_autoupdate_policy, _ORIG_VALIDATE_AUTOUPDATE_POLICY
        )
        _default_policy = _ps_attr(
            "default_autoupdate_policy", default_autoupdate_policy, _ORIG_DEFAULT_AUTOUPDATE_POLICY
        )

        _actor, denied = self._require(
            actor, Permission.WP_OPS_READ, action="wp_plugin_autoupdate_policy_get", target_id=site_id
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)
        store = self._load_json_dict(self._policies_path())
        sites_map = store.get("sites") if isinstance(store.get("sites"), dict) else {}
        stored = sites_map.get(site.id)
        if isinstance(stored, dict):
            try:
                pol = _validate_policy(site.id, stored)
                is_default = False
            except ValueError:
                pol = _default_policy(site.id)
                is_default = True
        else:
            pol = _default_policy(site.id)
            is_default = True
        return _ok(
            "Autouppdateringspolicy hämtad.",
            site_id=site.id,
            policy=pol,
            is_default=is_default,
            executed=False,
            live_calls=False,
        )

    def save_autoupdate_policy(
        self: Any, site_id: str, *, actor: str, policy: dict[str, Any]
    ) -> WpOpsResult:
        """Validate and persist a per-site auto-update policy."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _validate_policy = _ps_attr(
            "validate_autoupdate_policy", validate_autoupdate_policy, _ORIG_VALIDATE_AUTOUPDATE_POLICY
        )
        _file_lock = _ps_attr("advisory_file_lock", advisory_file_lock, _ORIG_ADVISORY_FILE_LOCK)
        _atomic_write = _ps_attr("atomic_write_text", atomic_write_text, _ORIG_ATOMIC_WRITE_TEXT)

        _actor, denied = self._require(
            actor, Permission.WP_OPS_ADMIN, action="wp_plugin_autoupdate_policy_save", target_id=site_id
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)
        try:
            clean = _validate_policy(site.id, policy)
        except ValueError as exc:
            err_cls = (
                "BridgeSelfProtectionRefused"
                if "azom-ops-bridge" in str(exc)
                else "InvalidPolicy"
            )
            return _fail(err_cls, str(exc), site_id=site.id, executed=False)
        clean["updated_at"] = self._now().isoformat()
        clean["updated_by"] = actor

        path = self._policies_path()
        with ps._STORE_LOCK, _file_lock(path.with_suffix(".json.lock")):
            store = self._load_json_dict(path)
            sites_map = dict(store.get("sites") or {}) if isinstance(store.get("sites"), dict) else {}
            sites_map[site.id] = clean
            _atomic_write(
                path, json.dumps({"sites": sites_map}, ensure_ascii=False, indent=2)
            )

        self._audit(
            actor,
            action="wp_plugin_autoupdate_policy_save",
            target_id=site.id,
            success=True,
            details={"preset": clean["preset"], "allow_critical": clean["allow_critical"]},
        )
        return _ok(
            "Autouppdateringspolicy sparad.",
            site_id=site.id,
            policy=clean,
            executed=False,
            live_calls=False,
        )

    def check_autoupdate_drift(self: Any, site_id: str, *, actor: str) -> WpOpsResult:
        """Compare live WordPress ``auto_update_plugins`` + constants/filters against site policy."""
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _eval_drift = _ps_attr(
            "evaluate_autoupdate_drift", evaluate_autoupdate_drift, _ORIG_EVALUATE_AUTOUPDATE_DRIFT
        )

        pol_res = self.get_autoupdate_policy(site_id, actor=actor)
        if not pol_res.ok:
            return pol_res
        inv_res = self.plugin_inventory(site_id, actor=actor, include_updates=False, include_wporg=False)
        if not inv_res.ok:
            return inv_res
        policy = dict((pol_res.data or {}).get("policy") or {})
        inv = inv_res.data or {}
        drift = _eval_drift(
            list(inv.get("plugins") or []),
            policy,
            constants=dict(inv.get("constants") or {}),
            autoupdate_filters=list(inv.get("autoupdate_filters") or []),
        )
        return _ok(
            "Autouppdateringsdrift kontrollerad."
            if drift["in_sync"]
            else f"Drift upptäckt för {drift['drift_count']} plugin(s).",
            site_id=inv.get("site_id", site_id),
            policy=policy,
            **drift,
            executed=False,
            live_calls=bool(inv.get("live_calls", False)),
        )

    def plan_plugin_autoupdate(
        self: Any,
        site_id: str,
        *,
        actor: str,
        preset: str = "non_critical_only",
        changes: list[dict[str, Any]] | None = None,
        allow_critical: bool = False,
    ) -> WpOpsResult:
        """Create an immutable ``pau-*`` plan for ``auto_update_plugins`` changes (never executes)."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _norm_preset = _ps_attr(
            "normalize_autoupdate_preset",
            normalize_autoupdate_preset,
            _ORIG_NORMALIZE_AUTOUPDATE_PRESET,
        )
        _norm_slug = _ps_attr("normalize_plugin_slug", normalize_plugin_slug, _ORIG_NORMALIZE_PLUGIN_SLUG)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)
        _is_critical = _ps_attr("is_critical_plugin", is_critical_plugin, _ORIG_IS_CRITICAL_PLUGIN)
        _eval_drift = _ps_attr(
            "evaluate_autoupdate_drift", evaluate_autoupdate_drift, _ORIG_EVALUATE_AUTOUPDATE_DRIFT
        )
        _default_policy = _ps_attr(
            "default_autoupdate_policy", default_autoupdate_policy, _ORIG_DEFAULT_AUTOUPDATE_POLICY
        )
        _validate_policy = _ps_attr(
            "validate_autoupdate_policy", validate_autoupdate_policy, _ORIG_VALIDATE_AUTOUPDATE_POLICY
        )
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)

        _actor, denied = self._require(
            actor, Permission.WP_OPS_ADMIN, action="wp_plugin_autoupdate_plan", target_id=site_id
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        try:
            clean_preset = _norm_preset(preset)
        except ValueError:
            return _fail(
                "InvalidPlanArguments",
                f"Ogiltig preset: {preset!r}. Tillåtna: {', '.join(AUTOUPDATE_PRESET_CHOICES)}.",
                site_id=site.id,
                executed=False,
            )

        inv_res = self.plugin_inventory(site.id, actor=actor, include_updates=False, include_wporg=False)
        if not inv_res.ok:
            return inv_res
        inv = inv_res.data or {}
        plugins = list(inv.get("plugins") or [])
        by_slug = {str(p.get("slug") or ""): p for p in plugins}
        by_file = {str(p.get("plugin_file") or ""): p for p in plugins}

        planned_changes: list[dict[str, Any]] = []
        warnings: list[str] = []

        if changes is not None:
            if not isinstance(changes, list):
                return _fail("InvalidPlanArguments", "changes måste vara en lista.", executed=False)
            if clean_preset == "custom" and not changes:
                return _fail(
                    "InvalidPlanArguments",
                    "Preset 'custom' kräver explicita 'changes' eller 'allow_slugs' i policyn.",
                    site_id=site.id,
                    executed=False,
                )
            for row in changes:
                if not isinstance(row, dict):
                    return _fail("InvalidPlanArguments", "Ogiltig rad i changes.", executed=False)
                if type(row.get("enabled")) is not bool:
                    return _fail(
                        "InvalidPlanArguments",
                        "Varje post i changes måste ange boolean 'enabled'.",
                        site_id=site.id,
                        executed=False,
                    )
                raw_target = str(
                    row.get("plugin_file") or row.get("plugin") or row.get("slug") or ""
                ).strip()
                slug = _norm_slug(raw_target)
                if not slug or not SLUG_RE.fullmatch(slug):
                    return _fail("InvalidPlanArguments", "Saknar giltigt plugin-slug eller fil.", executed=False)
                if _is_bridge(slug) or _is_bridge(raw_target):
                    return _fail(
                        "BridgeSelfProtectionRefused",
                        "azom-ops-bridge kan aldrig få autouppdatering ändrad.",
                        site_id=site.id,
                        executed=False,
                    )
                enabled = bool(row["enabled"])
                if enabled and _is_critical(slug) and not allow_critical:
                    return _fail(
                        "CriticalApprovalRequired",
                        f"Kritiskt plugin '{slug}' kräver allow_critical=True för att aktivera autouppdatering.",
                        site_id=site.id,
                        executed=False,
                    )
                matched = by_file.get(raw_target) or by_slug.get(slug)
                plugin_file = (
                    str(matched.get("plugin_file") or raw_target)
                    if matched is not None
                    else raw_target
                )
                if "/" not in plugin_file and not plugin_file.endswith(".php"):
                    plugin_file = f"{slug}/{slug}.php"
                planned_changes.append(
                    {
                        "slug": slug,
                        "plugin_file": plugin_file,
                        "enabled": enabled,
                        "is_critical": _is_critical(slug),
                    }
                )
            drift_warnings = _eval_drift(
                plugins,
                _default_policy(site.id),
                constants=dict(inv.get("constants") or {}),
                autoupdate_filters=list(inv.get("autoupdate_filters") or []),
            )["override_warnings"]
            warnings.extend(drift_warnings)
        else:
            stored_pol = self.get_autoupdate_policy(site.id, actor=actor)
            base_pol = dict((stored_pol.data or {}).get("policy") or _default_policy(site.id))
            base_pol["preset"] = clean_preset
            base_pol["allow_critical"] = bool(allow_critical)
            try:
                base_pol = _validate_policy(site.id, base_pol)
            except ValueError as exc:
                return _fail(
                    "InvalidPlanArguments",
                    str(exc),
                    site_id=site.id,
                    executed=False,
                )
            drift = _eval_drift(
                plugins,
                base_pol,
                constants=dict(inv.get("constants") or {}),
                autoupdate_filters=list(inv.get("autoupdate_filters") or []),
            )
            planned_changes = [
                {
                    "slug": item["slug"],
                    "plugin_file": item["plugin_file"],
                    "enabled": bool(item["enabled"]),
                    "is_critical": _is_critical(item["slug"]),
                }
                for item in drift["desired_changes"]
            ]
            warnings.extend(drift["override_warnings"])

        now = self._now()
        plan_id = "pau-" + uuid.uuid4().hex[:12]
        canonical_body = {
            "plan_id": plan_id,
            "site_id": site.id,
            "environment": site.environment,
            "preset": clean_preset,
            "allow_critical": bool(allow_critical),
            "changes": planned_changes,
        }
        plan_sha256 = ps._canonical_sha256(canonical_body)
        plan: dict[str, Any] = {
            **canonical_body,
            "plan_sha256": plan_sha256,
            "warnings": warnings,
            "status": "planned",
            "executed": False,
            "approval_required": True,
            "created_by": actor,
            "created_at": now.isoformat(),
            "expires_at": (now + ps._PLAN_TTL).isoformat(),
        }
        with _hold_site(site.id):
            self._append_plan(self._autoupdate_plans_path(), plan)

        self._audit(
            actor,
            action="wp_plugin_autoupdate_plan",
            target_id=f"{site.id}:{plan_id}",
            success=True,
            details={"plan_id": plan_id, "changes_count": len(planned_changes), "executed": False},
        )
        return _ok(
            f"Autouppdateringsplan {plan_id} skapad ({len(planned_changes)} ändring(ar), godkännande krävs).",
            plan=plan,
            plan_id=plan_id,
            plan_sha256=plan_sha256,
            changes=planned_changes,
            warnings=warnings,
            executed=False,
            approval_required=True,
            live_calls=bool(inv.get("live_calls", False)),
        )

    def plan_plugin_recovery(
        self: Any,
        site_id: str,
        *,
        actor: str,
        slug: str,
        action: str,
        change_id: str | None = None,
    ) -> WpOpsResult:
        """Create an immutable ``plr-*`` recovery/quarantine plan (never executes)."""
        ps = _ps_mod()
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _norm_slug = _ps_attr("normalize_plugin_slug", normalize_plugin_slug, _ORIG_NORMALIZE_PLUGIN_SLUG)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)
        _is_critical = _ps_attr("is_critical_plugin", is_critical_plugin, _ORIG_IS_CRITICAL_PLUGIN)
        _valid_chg = _ps_attr("valid_change_id", valid_change_id, _ORIG_VALID_CHANGE_ID)
        _hold_site = _ps_attr("hold_site", hold_site, _ORIG_HOLD_SITE)

        _actor, denied = self._require(
            actor, Permission.WP_OPS_ADMIN, action="wp_plugin_recovery_plan", target_id=site_id
        )
        if denied is not None:
            return denied

        clean_action = str(action or "").strip().lower()
        if clean_action not in ps._RECOVERY_ACTIONS:
            return _fail(
                "InvalidRecoveryAction",
                f"Ogiltig återställningsåtgärd: {action!r}.",
                site_id=site_id,
                executed=False,
            )

        raw_slug = str(slug or "").strip()
        clean_slug = _norm_slug(raw_slug)
        if not clean_slug or not SLUG_RE.fullmatch(clean_slug):
            return _fail("SlugRejected", "Ogiltigt plugin-slug.", site_id=site_id, executed=False)
        if _is_bridge(clean_slug) or _is_bridge(raw_slug):
            return _fail(
                "BridgeSelfProtectionRefused",
                "azom-ops-bridge är självskyddad och kan aldrig avaktiveras eller sättas i karantän.",
                site_id=site_id,
                executed=False,
            )

        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        if "/" in raw_slug:
            plugin_file = raw_slug
        else:
            plugin_file = f"{clean_slug}/{clean_slug}.php"
            try:
                inv = self.plugin_inventory(site.id, actor=actor, include_updates=False)
                if inv.ok:
                    for row in list(inv.data.get("plugins") or []):
                        if _norm_slug(str(row.get("slug") or "")) == clean_slug:
                            resolved_pf = str(row.get("plugin_file") or "").strip()
                            if resolved_pf:
                                plugin_file = resolved_pf
                                break
            except Exception as exc:
                logger.debug("Plugin inventory lookup failed while normalizing slug %s: %s", clean_slug, exc)
        backup_id = ""
        verified_change_id = ""
        if clean_action == "rollback_snapshot":
            cid = str(change_id or "").strip()
            if not _valid_chg(cid):
                return _fail(
                    "UnknownChange",
                    "rollback_snapshot kräver ett giltigt change_id (chg-...).",
                    site_id=site.id,
                    executed=False,
                )
            rec = self.ledger.get_change(site.id, cid)
            if rec is None:
                return _fail("UnknownChange", "Ändringen hittades inte.", site_id=site.id, executed=False)
            verify = self.ledger.verify_snapshot(site.id, cid)
            if not verify.get("verified"):
                return _fail(
                    str(verify.get("error_class") or "SnapshotCorrupted"),
                    "Snapshotets integritet kunde inte verifieras.",
                    site_id=site.id,
                    executed=False,
                )
            meta = rec.get("metadata") or {}
            snap_before: dict[str, Any] = {}
            backup_id = str(meta.get("backup_id") or "")
            if not backup_id or not meta.get("slug"):
                snap = self.ledger.snapshots.read_snapshot(site.id, cid)
                snap_before = dict(snap.get("before") or {})
                if not backup_id:
                    backup_id = str(snap_before.get("backup_id") or "")
            rec_slug = _norm_slug(
                str(
                    meta.get("slug")
                    or meta.get("plugin_file")
                    or snap_before.get("slug")
                    or snap_before.get("plugin_file")
                    or ""
                )
            )
            if not rec_slug or rec_slug != clean_slug:
                return _fail(
                    "SlugMismatch",
                    f"Ändring {cid} tillhör inte plugin '{clean_slug}'.",
                    site_id=site.id,
                    executed=False,
                )
            if not backup_id:
                return _fail(
                    "BackupMissing",
                    "Ändringen saknar backup_id för plugin-återställning.",
                    site_id=site.id,
                    executed=False,
                )
            plugin_file = str(meta.get("plugin_file") or snap_before.get("plugin_file") or plugin_file)
            verified_change_id = cid

        now = self._now()
        plan_id = "plr-" + uuid.uuid4().hex[:12]
        canonical_body = {
            "plan_id": plan_id,
            "site_id": site.id,
            "environment": site.environment,
            "slug": clean_slug,
            "plugin_file": plugin_file,
            "action": clean_action,
            "change_id": verified_change_id,
            "backup_id": backup_id,
        }
        plan_sha256 = ps._canonical_sha256(canonical_body)
        plan: dict[str, Any] = {
            **canonical_body,
            "plan_sha256": plan_sha256,
            "is_critical": _is_critical(clean_slug),
            "status": "planned",
            "executed": False,
            "approval_required": True,
            "created_by": actor,
            "created_at": now.isoformat(),
            "expires_at": (now + ps._PLAN_TTL).isoformat(),
        }
        with _hold_site(site.id):
            self._append_plan(self._recovery_plans_path(), plan)

        self._audit(
            actor,
            action="wp_plugin_recovery_plan",
            target_id=f"{site.id}:{plan_id}",
            success=True,
            details={"plan_id": plan_id, "slug": clean_slug, "recovery_action": clean_action, "executed": False},
        )
        return _ok(
            f"Återställningsplan {plan_id} skapad ({clean_action} på {clean_slug}, godkännande krävs).",
            plan=plan,
            plan_id=plan_id,
            plan_sha256=plan_sha256,
            executed=False,
            approval_required=True,
            live_calls=False,
        )


__all__ = ["PluginPlansMixin"]
