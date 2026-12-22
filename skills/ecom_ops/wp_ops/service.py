"""WordPress site health, local mock backups, and typed theme or plugin edits.

Slim facade delegating health probes to ``HealthChecker``, backup manifests and
staging restore drills to ``BackupService``, RBAC/locking/audit to
``WpOpsPolicy``, and file/review workflows to ``FileEditor``, ``FileChangeOps``,
and ``ReviewPlans``. Live SSH stays off unless mock mode is off and the owner
sets ``AZOM_WP_FILES_SSH=1``.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.audit import log_action
from ecom_ops.rbac import AccessDenied, Permission, resolve_actor
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.backup import BackupProvider, BackupService, MockBackup
from ecom_ops.wp_ops.config import data_dir_path
from ecom_ops.wp_ops.connectors import MockRest, MockUptime, RestConnector, UptimeConnector
from ecom_ops.wp_ops.file_changes import FileChangeOps
from ecom_ops.wp_ops.file_plans import RawFileReadCache
from ecom_ops.wp_ops.files import FileEditor
from ecom_ops.wp_ops.health import HealthChecker
from ecom_ops.wp_ops.locks import hold_site as _hold_site
from ecom_ops.wp_ops.locks import site_lock as _site_lock
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.policy import WpOpsPolicy
from ecom_ops.wp_ops.registry import load_sites, site_by_id
from ecom_ops.wp_ops.review_plan import ReviewPlans
from ecom_ops.wp_ops.ssh_settings import (
    SettingsRejected,
    describe_deploy_ssh,
    describe_ssh,
    save_deploy_ssh,
    save_ssh,
)
from ecom_ops.wp_ops.store import WpOpsStore

__all__ = ["WpOpsResult", "WpOpsService", "_site_lock"]


class WpOpsService:
    """Registry, mock probes, backups, SSH settings, and file/workspace facade.

    Production updates and restores are not implemented. ``restore`` refuses
    even for an actor who holds ``WP_OPS_RESTORE``. A staging drill records a
    local manifest check and does not copy site files. Theme and plugin edits
    use a typed path inside the site files root. They are not Phase 4 updates.
    """

    def __init__(
        self,
        *,
        registry_path: Path | None = None,
        data_dir: Path | None = None,
        uptime: UptimeConnector | None = None,
        rest: RestConnector | None = None,
        backup: BackupProvider | None = None,
        clock: Callable[[], datetime] | None = None,
        files_factory: Callable[[Site], Any] | None = None,
        bridge_factory: Callable[[Site], Any] | None = None,
        deploy_transport_factory: Callable[[Site], Any] | None = None,
    ) -> None:
        self.registry_path = registry_path
        base = data_dir_path(data_dir)
        self.data_dir = base
        self.files_factory = files_factory
        self.bridge_factory = bridge_factory
        self.deploy_transport_factory = deploy_transport_factory
        self.store = WpOpsStore(base / "wp_ops_state.json")
        self.uptime = uptime or MockUptime()
        self.rest = rest or MockRest()
        self.backup = backup or MockBackup()
        self.clock = clock or (lambda: wall_clock.now())
        self._raw_read_cache = RawFileReadCache()

    def clear_read_cache(self) -> None:
        """Clear the bounded short-TTL raw file read cache on this service instance."""
        self._raw_read_cache.clear()

    def _policy(self) -> WpOpsPolicy:
        return WpOpsPolicy(
            registry_path=self.registry_path,
            data_dir=self.data_dir,
            audit_fn=log_action,
            lock_fn=_site_lock,
        )

    def _backup_service(self) -> BackupService:
        return BackupService(
            store=self.store,
            policy=self._policy(),
            provider=self.backup,
            clock=self.clock,
        )

    def _health_checker(self) -> HealthChecker:
        return HealthChecker(
            store=self.store,
            policy=self._policy(),
            backups=self._backup_service(),
            uptime=self.uptime,
            rest=self.rest,
            clock=self.clock,
            bridge_factory=self.bridge_factory,
        )

    def list_sites(self, *, actor: str) -> WpOpsResult:
        policy = self._policy()
        denied = policy.require(actor, Permission.WP_OPS_READ)
        if denied is not None:
            return denied
        sites, config_err = policy.load_all_sites()
        if config_err is not None:
            return config_err
        health = self._health_checker()
        state = health.safe_state()
        if isinstance(state, WpOpsResult):
            return state
        rows = [health.summary(site, state) for site in sites]
        return WpOpsResult(ok=True, message="sites", data={"sites": rows, "live_calls": False})

    def show_site(self, site_id: str, *, actor: str) -> WpOpsResult:
        policy = self._policy()
        denied = policy.require(actor, Permission.WP_OPS_READ)
        if denied is not None:
            return denied
        sites, config_err = policy.load_all_sites()
        if config_err is not None:
            return config_err
        site = site_by_id(sites, site_id)
        if site is None:
            return WpOpsResult(
                ok=False,
                message="Unknown site",
                data={"error_class": "UnknownSite", "site_id": site_id, "live_calls": False},
            )
        backups = self._backup_service()
        health = HealthChecker(
            store=self.store,
            policy=policy,
            backups=backups,
            uptime=self.uptime,
            rest=self.rest,
            clock=self.clock,
            bridge_factory=self.bridge_factory,
        )
        state = health.safe_state()
        if isinstance(state, WpOpsResult):
            return state
        return WpOpsResult(
            ok=True,
            message="site",
            data={
                "site": health.summary(site, state),
                "checks": backups.overlay_backup_check(
                    health.checks_for(state, site.id), site, state
                ),
                "incidents": health.incidents_for(state, site.id),
                "backups": backups.backups_for(state, site.id),
                "drills": self._drills_for(state, site.id),
                "staging_targets": health.staging_targets(sites),
                "live_calls": False,
            },
        )

    def _drills_for(self, state: dict[str, Any], site_id: str) -> list[dict[str, Any]]:
        """Preserved hook (patched by dashboard regression tests)."""
        return self._backup_service().drills_for(state, site_id)

    def run_checks(self, site_id: str, *, actor: str, scheduled: bool = False) -> WpOpsResult:
        return self._health_checker().run_checks(site_id, actor=actor, scheduled=scheduled)

    def run_due(self, *, actor: str) -> WpOpsResult:
        return self._health_checker().run_due(actor=actor)

    def restore(self, site_id: str, *, actor: str, change_ref: str = "") -> WpOpsResult:
        """Refuse every restore. The change reference is not stored or returned."""
        return self._backup_service().restore(site_id, actor=actor, change_ref=change_ref)

    def create_backup(self, site_id: str, *, actor: str) -> WpOpsResult:
        """Store one local mock manifest. Files and database are labels, not bytes."""
        return self._backup_service().create_backup(site_id, actor=actor)

    def list_backups(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._backup_service().list_backups(site_id, actor=actor)

    def restore_drill(self, backup_id: str, *, target_site_id: str, actor: str) -> WpOpsResult:
        """Record a staging drill of a verified manifest. Production targets are refused."""
        return self._backup_service().restore_drill(backup_id, target_site_id=target_site_id, actor=actor)

    @contextmanager
    def hold_site(self, site_id: str) -> Iterator[None]:
        with _hold_site(site_id):
            yield

    def _file_editor(self) -> FileEditor:
        def factory(site: Site):
            if self.files_factory is not None:
                return self.files_factory(site)
            from ecom_ops.integrations.wp_files_ssh import build_file_transport

            return build_file_transport(site, self.data_dir)

        factory_token = id(self.files_factory) if self.files_factory is not None else 0
        return FileEditor(
            registry_path=self.registry_path,
            store=self.store,
            clock=self.clock,
            factory=factory,
            audit=self._audit_raw,
            need=self._need,
            lock=_site_lock,
            read_cache=self._raw_read_cache,
            factory_token=factory_token,
        )

    def _file_changes(self) -> FileChangeOps:
        return FileChangeOps(self._file_editor())

    def _review_plans(self) -> ReviewPlans:
        return ReviewPlans(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
            transport_factory=self.files_factory,
        )

    def list_components(self, site_id: str, kind: str, *, actor: str) -> WpOpsResult:
        return self._file_editor().list_components(site_id, kind, actor=actor)

    def list_files(self, site_id: str, kind: str, slug: str, *, actor: str) -> WpOpsResult:
        return self._file_editor().list_files(site_id, kind, slug, actor=actor)

    def read_file(
        self,
        site_id: str,
        kind: str,
        slug: str,
        relative: str,
        *,
        actor: str,
        admin_only: bool = False,
    ) -> WpOpsResult:
        return self._file_editor().read_file(
            site_id, kind, slug, relative, actor=actor, admin_only=admin_only
        )

    def propose_file(
        self,
        site_id: str,
        kind: str,
        slug: str,
        relative: str,
        new_text: str,
        *,
        actor: str,
    ) -> WpOpsResult:
        return self._file_editor().propose(site_id, kind, slug, relative, new_text, actor=actor)

    def apply_file(
        self, site_id: str, plan_id: str, new_text: str, *, actor: str
    ) -> WpOpsResult:
        return self._file_editor().apply(site_id, plan_id, new_text, actor=actor)

    def list_component_tree(
        self, site_id: str, kind: str, slug: str, relative: str, *, actor: str
    ) -> WpOpsResult:
        return self._file_changes().list_tree(site_id, kind, slug, relative, actor=actor)

    def search_component(
        self,
        site_id: str,
        kind: str,
        slug: str,
        relative: str,
        query: str,
        *,
        actor: str,
        extensions: list[str] | None = None,
        case_insensitive: bool = True,
        mode: str = "literal",
        context_lines: int = 0,
    ) -> WpOpsResult:
        return self._file_changes().search(
            site_id,
            kind,
            slug,
            relative,
            query,
            actor=actor,
            extensions=extensions,
            case_insensitive=case_insensitive,
            mode=mode,
            context_lines=context_lines,
        )

    def propose_file_diff(
        self,
        site_id: str,
        kind: str,
        slug: str,
        relative: str,
        new_text: str,
        base_sha256: str,
        summary: str,
        *,
        actor: str,
        parent_slug: str | None = None,
    ) -> WpOpsResult:
        return self._file_changes().propose(
            site_id,
            kind,
            slug,
            relative,
            new_text,
            base_sha256,
            summary,
            actor=actor,
            create=False,
            parent_slug=parent_slug,
        )

    def propose_new_file(
        self,
        site_id: str,
        kind: str,
        slug: str,
        relative: str,
        new_text: str,
        base_sha256: str,
        summary: str,
        *,
        actor: str,
        parent_slug: str | None = None,
    ) -> WpOpsResult:
        return self._file_changes().propose(
            site_id,
            kind,
            slug,
            relative,
            new_text,
            base_sha256,
            summary,
            actor=actor,
            create=True,
            parent_slug=parent_slug,
        )

    def validate_file_plan(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().validate(site_id, plan_id, actor=actor)

    def preview_file_stage(self, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().preview_stage(plan_id, actor=actor)

    def stage_file_plan(self, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().stage(plan_id, actor=actor)

    def deny_file_plan(self, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().deny(plan_id, actor=actor)

    def request_file_production(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().request_production(site_id, plan_id, actor=actor)

    def deploy_file_production(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().deploy_production(site_id, plan_id, actor=actor)

    def verify_file_plan(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().verify(site_id, plan_id, actor=actor)

    def rollback_file_plan(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().rollback(site_id, plan_id, actor=actor)

    def review_file_plan(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return self._file_changes().review(site_id, plan_id, actor=actor)

    def list_workspaces(
        self,
        site_id: str | None = None,
        *,
        actor: str,
        status: str | None = None,
        include_terminal: bool = False,
    ) -> WpOpsResult:
        return self._review_plans().list_plans(
            site_id, actor=actor, status=status, include_terminal=include_terminal
        )

    def workspace_list_files(
        self, site_id: str, plan_id: str, rel_dir: str = "", *, actor: str
    ) -> WpOpsResult:
        return self._review_plans().workspace_list_files(site_id, plan_id, rel_dir, actor=actor)

    def workspace_read_file(
        self,
        site_id: str,
        plan_id: str,
        rel_path: str,
        *,
        actor: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> WpOpsResult:
        return self._review_plans().workspace_read_file(
            site_id, plan_id, rel_path, actor=actor, start_line=start_line, end_line=end_line
        )

    def workspace_diff(
        self, site_id: str, plan_id: str, rel_path: str | None = None, *, actor: str
    ) -> WpOpsResult:
        return self._review_plans().workspace_diff(site_id, plan_id, rel_path, actor=actor)

    def workspace_apply_changes(
        self,
        site_id: str,
        plan_id: str,
        changes: list[dict[str, Any]],
        *,
        actor: str,
        allow_create: bool = True,
        allow_delete: bool = True,
    ) -> WpOpsResult:
        return self._review_plans().workspace_apply_changes(
            site_id,
            plan_id,
            changes,
            actor=actor,
            allow_create=allow_create,
            allow_delete=allow_delete,
        )

    def workspace_bulk_replace(
        self,
        site_id: str,
        plan_id: str,
        find: str,
        replace: str,
        *,
        actor: str,
        mode: str = "literal",
        extensions: list[str] | None = None,
        path_prefix: str | None = None,
        dry_run: bool = False,
        include_parent: bool = False,
    ) -> WpOpsResult:
        return self._review_plans().workspace_bulk_replace(
            site_id,
            plan_id,
            find,
            replace,
            actor=actor,
            mode=mode,
            extensions=extensions,
            path_prefix=path_prefix,
            dry_run=dry_run,
            include_parent=include_parent,
        )

    def workspace_scaffold(
        self,
        site_id: str,
        plan_id: str,
        template: str,
        *,
        actor: str,
        component_slug: str | None = None,
    ) -> WpOpsResult:
        return self._review_plans().workspace_scaffold(
            site_id, plan_id, template, actor=actor, component_slug=component_slug
        )

    def workspace_theme_json(
        self, site_id: str, plan_id: str, operations: list[dict[str, Any]], *, actor: str
    ) -> WpOpsResult:
        return self._review_plans().workspace_theme_json(site_id, plan_id, operations, actor=actor)

    def push_page_draft(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        base_sha256: str,
        work_sha256: str,
        client: Any = None,
    ) -> dict[str, Any]:
        """Push a verified ``work/page_draft.json`` to WordPress as ``status='draft'`` (Oscar-only HITL)."""
        return self._review_plans().push_page_draft(
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha256,
            work_sha256=work_sha256,
            client=client,
        )

    def ssh_settings(self, site_id: str, *, actor: str) -> WpOpsResult:
        denied = self._policy().require(actor, Permission.WP_OPS_READ, action="wp_ops_ssh_settings")
        if denied is not None:
            return denied
        registry_site, site, failed = self._ssh_site(site_id)
        if failed is not None:
            return failed
        assert registry_site is not None and site is not None
        try:
            view = describe_ssh(
                site,
                registry_site,
                self.data_dir,
                include_paths=self._ssh_admin(actor),
            )
        except ValueError as exc:
            return self._config_error(str(exc))
        return WpOpsResult(ok=True, message="ssh settings", data={"ssh": view, "live_calls": False})

    def save_ssh_settings(
        self,
        site_id: str,
        *,
        actor: str,
        files_root: str,
        ssh_host: str,
        ssh_user: str,
        ssh_port: str,
        ssh_identity_file: str,
        private_key: str,
        clear_key: bool,
        global_user: str,
        global_port: str,
        global_identity_file: str,
        host_public_key: str = "",
    ) -> WpOpsResult:
        denied = self._policy().require(actor, Permission.WP_OPS_ADMIN, action="wp_ops_ssh_settings")
        if denied is not None:
            return denied
        registry_site, _site, failed = self._ssh_site(site_id)
        if failed is not None:
            return failed
        assert registry_site is not None
        try:
            saved = save_ssh(
                self.data_dir,
                registry_site,
                files_root=files_root,
                ssh_host=ssh_host,
                ssh_user=ssh_user,
                ssh_port=ssh_port,
                ssh_identity_file=ssh_identity_file,
                private_key=private_key,
                clear_key=clear_key,
                global_user=global_user,
                global_port=global_port,
                global_identity_file=global_identity_file,
                host_public_key=host_public_key,
            )
        except SettingsRejected as exc:
            self._audit_ssh(actor, site_id, success=False, changed=[], identity_present=False)
            return WpOpsResult(
                ok=False,
                message=str(exc),
                data={"error_class": "ConfigInvalid", "live_calls": False},
            )
        except ValueError as exc:
            return self._config_error(str(exc))
        self._audit_ssh(
            actor,
            site_id,
            success=True,
            changed=list(saved["changed"]),
            identity_present=bool(saved["identity_present"]),
        )
        return WpOpsResult(
            ok=True,
            message="SSH-inställningar sparade",
            data={"changed": list(saved["changed"]), "live_calls": False},
        )

    def _ssh_site(self, site_id: str) -> tuple[Site | None, Site | None, WpOpsResult | None]:
        try:
            registry_sites = load_sites(
                self.registry_path, data_dir=self.data_dir, apply_overlay=False
            )
            sites = load_sites(self.registry_path, data_dir=self.data_dir)
        except ValueError as exc:
            return None, None, self._config_error(str(exc))
        registry_site = site_by_id(registry_sites, site_id)
        site = site_by_id(sites, site_id)
        if registry_site is None or site is None:
            return None, None, WpOpsResult(
                ok=False,
                message="Unknown site",
                data={"error_class": "UnknownSite", "site_id": site_id, "live_calls": False},
            )
        return registry_site, site, None

    @staticmethod
    def _ssh_admin(actor: str) -> bool:
        try:
            return resolve_actor(actor).has(Permission.WP_OPS_ADMIN)
        except AccessDenied:
            return False

    def _audit_ssh(
        self,
        actor: str,
        site_id: str,
        *,
        success: bool,
        changed: list[str],
        identity_present: bool,
    ) -> None:
        self._audit_raw(
            actor,
            action="wp_ops_ssh_settings",
            target_id=site_id,
            success=success,
            details={
                "changed": changed,
                "identity_present": identity_present,
                "live_calls": False,
            },
        )

    def _need(
        self,
        actor: str,
        permission: Permission,
        *,
        site: Site | None = None,
        action: str = "wp_ops_read",
    ) -> WpOpsResult | None:
        return self._policy().require(actor, permission, site=site, action=action)

    def _audit_raw(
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
            target="wp_sites",
            target_id=target_id,
            success=success,
            details=details,
        )

    @staticmethod
    def _config_error(message: str) -> WpOpsResult:
        return WpOpsResult(
            ok=False,
            message=message,
            data={"error_class": "ConfigInvalid", "live_calls": False},
        )

    # --- Change ledger, rollback, deploy SSH & bridge facades ------------ #

    def list_changes(
        self,
        site_id: str | None = None,
        *,
        actor: str,
        category: str | None = None,
        status: str | None = None,
        batch_id: str | None = None,
        limit: int = 50,
    ) -> WpOpsResult:
        denied = self._policy().require(actor, Permission.WP_OPS_READ, action="wp_ops_changes_list")
        if denied is not None:
            return denied
        from ecom_ops.wp_ops.change_ledger import ChangeLedger

        rows = ChangeLedger(data_dir=self.data_dir).list_changes(
            site_id, category=category, status=status, batch_id=batch_id, limit=limit
        )
        return WpOpsResult(ok=True, message="changes", data={"changes": rows, "live_calls": False})

    def preview_change_rollback(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        allow_drift_override: bool = False,
    ) -> dict[str, Any]:
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        return ChangeRollbackService(
            data_dir=self.data_dir, registry_path=self.registry_path
        ).preview_rollback(
            site_id,
            change_id,
            actor=actor,
            allow_drift_override=allow_drift_override,
        )

    def execute_change_rollback(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        expected_before_sha256: str,
        dry_run: bool = False,
        allow_drift_override: bool = False,
    ) -> WpOpsResult:
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        return ChangeRollbackService(
            data_dir=self.data_dir, registry_path=self.registry_path
        ).execute_rollback(
            site_id,
            change_id,
            actor=actor,
            expected_before_sha256=expected_before_sha256,
            dry_run=dry_run,
            allow_drift_override=allow_drift_override,
        )

    def inspect_write_outcome(self, site_id: str, change_id: str, *, actor: str) -> dict[str, Any]:
        """Read-only classification of an uncertain write / interrupted rollback (WP_OPS_READ)."""
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        return ChangeRollbackService(
            data_dir=self.data_dir, registry_path=self.registry_path
        ).inspect_write_outcome(site_id, change_id, actor=actor)

    def reconcile_write_outcome(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        manual_resolution: str = "",
    ) -> dict[str, Any]:
        """Persist reconciliation of an uncertain write / interrupted rollback (WP_OPS_ADMIN, locked)."""
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        return ChangeRollbackService(
            data_dir=self.data_dir, registry_path=self.registry_path
        ).reconcile_write_outcome(
            site_id,
            change_id,
            actor=actor,
            manual_resolution=manual_resolution,
        )

    def preview_batch_rollback(
        self,
        site_id: str,
        batch_id: str,
        *,
        actor: str,
        allow_drift_override: bool = False,
    ) -> dict[str, Any]:
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        return ChangeRollbackService(
            data_dir=self.data_dir, registry_path=self.registry_path
        ).preview_batch_rollback(
            site_id,
            batch_id,
            actor=actor,
            allow_drift_override=allow_drift_override,
        )

    def execute_batch_rollback(
        self,
        site_id: str,
        batch_id: str,
        *,
        actor: str,
        confirm_batch_id: str,
        dry_run: bool = False,
        allow_drift_override: bool = False,
    ) -> dict[str, Any]:
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        return ChangeRollbackService(
            data_dir=self.data_dir, registry_path=self.registry_path
        ).execute_batch_rollback(
            site_id,
            batch_id,
            actor=actor,
            confirm_batch_id=confirm_batch_id,
            dry_run=dry_run,
            allow_drift_override=allow_drift_override,
        )

    def deploy_ssh_settings(self, site_id: str, *, actor: str) -> WpOpsResult:
        denied = self._policy().require(actor, Permission.WP_OPS_READ, action="wp_ops_ssh_settings")
        if denied is not None:
            return denied
        _reg, site, failed = self._ssh_site(site_id)
        if failed is not None or site is None:
            return failed or self._config_error("Unknown site")
        view = describe_deploy_ssh(site, self.data_dir, include_paths=self._ssh_admin(actor))
        return WpOpsResult(ok=True, message="deploy ssh settings", data={"deploy_ssh": view, "live_calls": False})

    def save_deploy_ssh_settings(
        self,
        site_id: str,
        *,
        actor: str,
        deploy_ssh_user: str,
        files_root: str = "",
        ssh_host: str = "",
        ssh_port: str = "",
        host_public_key: str = "",
        private_key: str = "",
        clear_key: bool = False,
    ) -> WpOpsResult:
        denied = self._policy().require(actor, Permission.WP_OPS_ADMIN, action="wp_ops_ssh_settings")
        if denied is not None:
            return denied
        registry_site, _site, failed = self._ssh_site(site_id)
        if failed is not None or registry_site is None:
            return failed or self._config_error("Unknown site")
        try:
            saved = save_deploy_ssh(
                self.data_dir,
                registry_site,
                deploy_ssh_user=deploy_ssh_user,
                files_root=files_root,
                ssh_host=ssh_host,
                ssh_port=ssh_port,
                host_public_key=host_public_key,
                private_key=private_key,
                clear_key=clear_key,
            )
        except SettingsRejected as exc:
            return WpOpsResult(
                ok=False,
                message=str(exc),
                data={"error_class": "ConfigInvalid", "live_calls": False},
            )
        self._audit_raw(
            actor,
            action="wp_ops_deploy_ssh_settings",
            target_id=site_id,
            success=True,
            details={"deploy_key_stored": bool(saved.get("deploy_key_stored")), "live_calls": False},
        )
        return WpOpsResult(
            ok=True,
            message="Deploy-SSH-inställningar sparade",
            data={**saved, "live_calls": False},
        )

    def _bridge_client_for_site(self, site: Site) -> Any:
        if self.bridge_factory is not None:
            return self.bridge_factory(site)
        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

        return bridge_client_for_site(site)

    def _bridge_resolve(
        self,
        site_id: str,
        *,
        actor: str,
        permission: Permission,
        action: str,
        check_deploy_kill: bool = False,
        check_plugin_kill: bool = False,
    ) -> tuple[Site | None, Any | None, WpOpsResult | None]:
        if check_deploy_kill and env_flag("AZOM_WP_DEPLOY_KILL"):
            return (
                None,
                None,
                WpOpsResult(
                    ok=False,
                    message="Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                    data={"error_class": "DeployKillSwitchActive", "live_calls": False},
                ),
            )
        if check_plugin_kill and env_flag("AZOM_WP_PLUGIN_MUTATE_KILL"):
            return (
                None,
                None,
                WpOpsResult(
                    ok=False,
                    message="Nödstopp för plugin-ändringar (AZOM_WP_PLUGIN_MUTATE_KILL) är aktivt.",
                    data={"error_class": "PluginMutateKillSwitchActive", "live_calls": False},
                ),
            )
        denied = self._policy().require(actor, permission, action=action)
        if denied is not None:
            return None, None, denied
        sites, config_err = self._policy().load_all_sites()
        if config_err is not None:
            return None, None, config_err
        site = site_by_id(sites, site_id)
        if site is None:
            return (
                None,
                None,
                WpOpsResult(
                    ok=False,
                    message="Unknown site",
                    data={"error_class": "UnknownSite", "site_id": site_id, "live_calls": False},
                ),
            )
        client = self._bridge_client_for_site(site)
        if client is None:
            return (
                None,
                None,
                WpOpsResult(
                    ok=False,
                    message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                    data={"error_class": "BridgeUnconfigured", "site_id": site.id, "live_calls": False},
                ),
            )
        return site, client, None

    def _bridge_read(
        self,
        site_id: str,
        *,
        actor: str,
        action: str,
        fn: Callable[[Any], Any],
        result_key: str,
        ok_message: str,
        err_prefix: str,
        extra_data: dict[str, Any] | None = None,
    ) -> WpOpsResult:
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_READ,
            action=action,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        live_calls = bool(getattr(client, "is_live", False))
        try:
            payload = fn(client)
        except Exception as exc:
            return WpOpsResult(
                ok=False,
                message=f"{err_prefix}: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "live_calls": live_calls},
            )
        data: dict[str, Any] = {
            result_key: payload,
            "site_id": site.id,
            "live_calls": live_calls,
        }
        if extra_data:
            data.update(extra_data)
        return WpOpsResult(ok=True, message=ok_message, data=data)

    def bridge_health(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_health",
            fn=lambda client: client.health(),
            result_key="health",
            ok_message="Bridge-hälsokontroll klar",
            err_prefix="Bridge-hälsokontroll misslyckades",
        )

    def bridge_translations(
        self, site_id: str, *, post_id: int | None = None, actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_translations",
            fn=lambda client: client.translations(post_id=post_id),
            result_key="translations",
            ok_message="Översättningar hämtade",
            err_prefix="Översättningsläsning misslyckades",
        )

    def bridge_capabilities(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_capabilities",
            fn=lambda client: client.capabilities(),
            result_key="capabilities",
            ok_message="Bridge-kapaciteter hämtade",
            err_prefix="Läsning av Bridge-kapaciteter misslyckades",
        )

    def bridge_revisions(
        self, site_id: str, post_id: int | None = None, *, actor: str
    ) -> WpOpsResult:
        pid = int(post_id) if post_id is not None else None
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_revisions",
            fn=lambda client: client.revisions(post_id=pid),
            result_key="revisions",
            ok_message="Revisioner hämtade",
            err_prefix="Läsning av revisioner misslyckades",
            extra_data={"post_id": pid},
        )

    def bridge_canary_probe(
        self, site_id: str, *, actor: str, canary_paths: list[str] | None = None
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_canary_probe",
            fn=lambda client: client.canary_probe(canary_paths=canary_paths),
            result_key="canary",
            ok_message="Canary-probe körd via Azom Ops Bridge.",
            err_prefix="Canary-probe misslyckades",
        )

    def bridge_files_tree(
        self,
        site_id: str,
        *,
        kind: str,
        slug: str,
        depth: int = 3,
        max_entries: int = 250,
        actor: str,
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_files_tree",
            fn=lambda client: client.files_tree(
                kind=kind, slug=slug, depth=depth, max_entries=max_entries
            ),
            result_key="tree",
            ok_message="Filträd hämtat via Bridge.",
            err_prefix="Hämtning av filträd misslyckades",
        )

    def bridge_files_search(
        self,
        site_id: str,
        *,
        kind: str,
        slug: str,
        query: str,
        mode: str = "literal",
        max_matches: int = 50,
        context_lines: int = 1,
        actor: str,
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_files_search",
            fn=lambda client: client.files_search(
                kind=kind,
                slug=slug,
                query=query,
                mode=mode,
                max_matches=max_matches,
                context_lines=context_lines,
            ),
            result_key="search",
            ok_message="Filsökning klar via Bridge.",
            err_prefix="Filsökning via Bridge misslyckades",
        )

    def bridge_get_snapshot(
        self,
        site_id: str,
        *,
        kind: str,
        slug: str = "",
        path: str = "",
        item_id: int | None = None,
        actor: str,
    ) -> WpOpsResult:
        """Read one remote file/entity snapshot via Azom Ops Bridge (admin-only)."""
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_snapshot",
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        live_calls = bool(getattr(client, "is_live", False))
        try:
            snap = client.get_snapshot(kind=kind, slug=slug, path=path, item_id=item_id)
        except Exception as exc:
            return WpOpsResult(
                ok=False,
                message=f"Filläsning via Bridge misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "live_calls": live_calls},
            )
        return WpOpsResult(
            ok=True,
            message="Fil-snapshot hämtad via Bridge.",
            data={"snapshot": snap, "site_id": site.id, "live_calls": live_calls},
        )

    def bridge_theme_architecture(
        self, site_id: str, *, include_theme_json: bool = True, actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_theme_architecture",
            fn=lambda client: client.theme_architecture(include_theme_json=include_theme_json),
            result_key="theme_architecture",
            ok_message="Temaarkitektur hämtad via Bridge.",
            err_prefix="Läsning av temaarkitektur misslyckades",
        )

    def bridge_woo_config(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_woo_config",
            fn=lambda client: client.woo_config(),
            result_key="woo_config",
            ok_message="WooCommerce-konfiguration hämtad via Bridge.",
            err_prefix="Läsning av WooCommerce-konfiguration misslyckades",
        )

    def bridge_woo_diagnostics(
        self, site_id: str, *, log_lines: int = 80, actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_woo_diagnostics",
            fn=lambda client: client.woo_diagnostics(log_lines=log_lines),
            result_key="woo_diagnostics",
            ok_message="WooCommerce-diagnostik hämtad via Bridge.",
            err_prefix="WooCommerce-diagnostik misslyckades",
        )

    def bridge_performance_diagnostics(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_performance",
            fn=lambda client: client.performance_diagnostics(),
            result_key="performance",
            ok_message="Prestandadiagnostik hämtad via Bridge.",
            err_prefix="Prestandadiagnostik misslyckades",
        )

    def bridge_log_summary(
        self, site_id: str, *, log_lines: int = 150, actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_log_summary",
            fn=lambda client: client.log_summary(log_lines=log_lines),
            result_key="log_summary",
            ok_message="Loggsammanfattning hämtad via Bridge.",
            err_prefix="Läsning av loggsammanfattning misslyckades",
        )

    def bridge_seo_diagnostics(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_seo_diagnostics",
            fn=lambda client: client.seo_diagnostics(),
            result_key="seo_diagnostics",
            ok_message="SEO-diagnostik hämtad via Bridge.",
            err_prefix="SEO-diagnostik misslyckades",
        )

    def bridge_cron_status(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_cron",
            fn=lambda client: client.cron_status(),
            result_key="cron",
            ok_message="WP-Cron-status hämtad via Bridge.",
            err_prefix="Läsning av WP-Cron-status misslyckades",
        )

    def bridge_security_audit(
        self, site_id: str, *, include_checksums: bool = False, actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_security_audit",
            fn=lambda client: client.security_audit(include_checksums=include_checksums),
            result_key="security_audit",
            ok_message="Säkerhetsgranskning hämtad via Bridge.",
            err_prefix="Säkerhetsgranskning misslyckades",
        )

    def bridge_options_get(
        self, site_id: str, *, keys: list[str] | None = None, actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_options_get",
            fn=lambda client: client.get_options(keys=keys),
            result_key="options",
            ok_message="WordPress-inställningar hämtade via Bridge.",
            err_prefix="Läsning av WordPress-inställningar misslyckades",
        )

    def bridge_custom_styles_get(
        self, site_id: str, *, kind: str = "custom_css", actor: str
    ) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_custom_styles_get",
            fn=lambda client: client.get_custom_styles(kind=kind),
            result_key="custom_styles",
            ok_message="Anpassade stilar hämtade via Bridge.",
            err_prefix="Läsning av anpassade stilar misslyckades",
        )

    def bridge_job_get(self, site_id: str, job_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_job_get",
            fn=lambda client: client.get_job(job_id),
            result_key="job",
            ok_message="Jobbstatus hämtad via Bridge.",
            err_prefix="Läsning av jobbstatus misslyckades",
        )

    def bridge_job_list(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._bridge_read(
            site_id,
            actor=actor,
            action="wp_ops_bridge_job_list",
            fn=lambda client: client.list_jobs(),
            result_key="jobs",
            ok_message="Jobblista hämtad via Bridge.",
            err_prefix="Läsning av jobblista misslyckades",
        )

    def bridge_cache_flush(
        self,
        site_id: str,
        *,
        scope: str = "all",
        targets: list[Any] | None = None,
        actor: str,
    ) -> WpOpsResult:
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_cache",
            check_deploy_kill=True,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        from ecom_ops.wp_ops.change_ledger import safe_record_change

        live_calls = bool(getattr(client, "is_live", False))
        try:
            flush_fn = client.flush_cache
            try:
                params = inspect.signature(flush_fn).parameters
            except (TypeError, ValueError):
                params = {}
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if scope == "all" and targets is None and not (has_varkw or "scope" in params):
                res = flush_fn()
            elif has_varkw or ("scope" in params and "targets" in params):
                res = flush_fn(scope=scope, targets=targets)
            else:
                res = flush_fn()
        except Exception as exc:
            return WpOpsResult(
                ok=False,
                message=f"Cache-rensning misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "live_calls": live_calls},
            )
        safe_record_change(
            data_dir=self.data_dir,
            site_id=site.id,
            environment=site.environment,
            category="cache_flush",
            transport="bridge",
            actor=actor,
            summary=f"Cache rensad ({', '.join(res.get('flushed') or [])})",
            target_ref=f"cache:{site.id}",
            before_data={"flushed": False, "scope": scope},
            after_data=res,
        )
        return WpOpsResult(
            ok=True,
            message="Cache rensad via Azom Ops Bridge.",
            data={"result": res, "site_id": site.id, "live_calls": live_calls},
        )

    def bridge_maintenance(
        self, site_id: str, *, enabled: bool, duration_seconds: int = 300, actor: str
    ) -> WpOpsResult:
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_maint",
            check_deploy_kill=True,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        from ecom_ops.wp_ops.change_ledger import safe_record_change

        live_calls = bool(getattr(client, "is_live", False))
        try:
            res = client.set_maintenance(enabled=enabled, duration_seconds=duration_seconds)
        except Exception as exc:
            return WpOpsResult(
                ok=False,
                message=f"Underhållsläge misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "live_calls": live_calls},
            )
        safe_record_change(
            data_dir=self.data_dir,
            site_id=site.id,
            environment=site.environment,
            category="maintenance",
            transport="bridge",
            actor=actor,
            summary=f"Underhållsläge {'PÅ' if enabled else 'AV'}",
            target_ref=f"maintenance:{site.id}",
            before_data={"enabled": not enabled},
            after_data=res,
        )
        return WpOpsResult(
            ok=True,
            message=f"Underhållsläge {'aktiverat' if enabled else 'avaktiverat'}.",
            data={"result": res, "site_id": site.id, "live_calls": live_calls},
        )

    def bridge_vault_gc(
        self,
        site_id: str,
        *,
        max_snapshots: int = 50,
        max_backup_bytes: int = 262_144_000,
        actor: str,
    ) -> WpOpsResult:
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_vault_gc",
            check_deploy_kill=True,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        live_calls = bool(getattr(client, "is_live", False))
        try:
            res = client.vault_gc(max_snapshots=max_snapshots, max_backup_bytes=max_backup_bytes)
        except Exception as exc:
            self._audit_raw(
                actor,
                action="wp_ops_bridge_vault_gc",
                target_id=site.id,
                success=False,
                details={"error": str(exc)[:160], "live_calls": live_calls},
            )
            return WpOpsResult(
                ok=False,
                message=f"Valvrensning misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "live_calls": live_calls},
            )
        self._audit_raw(
            actor,
            action="wp_ops_bridge_vault_gc",
            target_id=site.id,
            success=True,
            details={"max_snapshots": max_snapshots, "max_backup_bytes": max_backup_bytes, "live_calls": live_calls},
        )
        return WpOpsResult(
            ok=True,
            message="Bridge-valv rensat (GC).",
            data={"result": res, "site_id": site.id, "live_calls": live_calls},
        )

    def bridge_options_apply(
        self,
        site_id: str,
        *,
        options: dict[str, Any],
        expected_before_sha256: str = "",
        actor: str,
    ) -> WpOpsResult:
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_options_apply",
            check_deploy_kill=True,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        if not isinstance(options, dict) or not options:
            return WpOpsResult(
                ok=False,
                message="options måste vara en icke-tom ordbok.",
                data={"error_class": "InvalidOptions", "site_id": site.id, "live_calls": False},
            )
        from ecom_ops.wp_ops.change_ledger import safe_record_change

        live_calls = bool(getattr(client, "is_live", False))
        req_id = "chg-" + uuid.uuid4().hex[:12]
        try:
            res = client.apply_options(
                change_id=req_id,
                options=dict(options),
                expected_before_sha256=str(expected_before_sha256 or "").strip(),
            )
        except Exception as exc:
            self._audit_raw(
                actor,
                action="wp_ops_bridge_options_apply",
                target_id=site.id,
                success=False,
                details={"keys": sorted(str(k) for k in options), "error": str(exc)[:160], "live_calls": live_calls},
            )
            return WpOpsResult(
                ok=False,
                message=f"Uppdatering av WordPress-inställningar misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "live_calls": live_calls},
            )
        if not isinstance(res, dict) or not res.get("ok"):
            return WpOpsResult(
                ok=False,
                message=str((res or {}).get("error") or "Bridge nekade uppdatering av inställningar.")[:160],
                data={"error_class": "BridgeError", "result": res, "site_id": site.id, "live_calls": live_calls},
            )
        before_opts = dict(res.get("before") or {})
        after_opts = dict(res.get("after") or options)
        before_sha = str(res.get("before_sha256") or "")
        after_sha = str(res.get("after_sha256") or "")
        ledger_row = safe_record_change(
            data_dir=self.data_dir,
            site_id=site.id,
            environment=site.environment,
            category="wp_option",
            transport="bridge",
            actor=actor,
            summary=f"WP-inställningar uppdaterade ({', '.join(sorted(str(k) for k in options))})",
            target_ref=f"wp_option:{','.join(sorted(str(k) for k in options))[:80]}",
            before_data={"options": before_opts, "sha256": before_sha},
            after_data={"options": after_opts, "sha256": after_sha},
            metadata={
                "bridge_change_id": req_id,
                "keys": sorted(str(k) for k in options),
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            },
        )
        cid = str((ledger_row or {}).get("change_id") or "")
        self._audit_raw(
            actor,
            action="wp_ops_bridge_options_apply",
            target_id=site.id,
            success=True,
            details={"keys": sorted(str(k) for k in options), "change_id": cid, "live_calls": live_calls},
        )
        return WpOpsResult(
            ok=True,
            message=f"WordPress-inställningar uppdaterade (snapshot {cid or req_id}).",
            data={"result": res, "change_id": cid, "site_id": site.id, "live_calls": live_calls},
        )

    def bridge_custom_styles_apply(
        self,
        site_id: str,
        *,
        kind: str = "custom_css",
        content: str = "",
        expected_before_sha256: str = "",
        probe_health: bool = True,
        actor: str,
    ) -> WpOpsResult:
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_custom_styles_apply",
            check_deploy_kill=True,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        from ecom_ops.wp_ops.change_ledger import safe_record_change

        style_kind = str(kind or "custom_css").strip() or "custom_css"
        live_calls = bool(getattr(client, "is_live", False))
        req_id = "chg-" + uuid.uuid4().hex[:12]
        try:
            res = client.apply_custom_styles(
                change_id=req_id,
                kind=style_kind,
                content=content,
                expected_before_sha256=str(expected_before_sha256 or "").strip(),
                probe_health=bool(probe_health),
            )
        except Exception as exc:
            self._audit_raw(
                actor,
                action="wp_ops_bridge_custom_styles_apply",
                target_id=site.id,
                success=False,
                details={"kind": style_kind, "error": str(exc)[:160], "live_calls": live_calls},
            )
            return WpOpsResult(
                ok=False,
                message=f"Uppdatering av anpassade stilar misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "live_calls": live_calls},
            )
        if not isinstance(res, dict) or not res.get("ok"):
            return WpOpsResult(
                ok=False,
                message=str((res or {}).get("error") or "Bridge nekade uppdatering av anpassade stilar.")[:160],
                data={"error_class": "BridgeError", "result": res, "site_id": site.id, "live_calls": live_calls},
            )
        stylesheet = str(res.get("stylesheet") or site.id)
        before_content = str(res.get("before") or "")
        after_content = str(res.get("after") if res.get("after") is not None else content)
        before_sha = str(res.get("before_sha256") or "")
        after_sha = str(res.get("after_sha256") or "")
        ledger_row = safe_record_change(
            data_dir=self.data_dir,
            site_id=site.id,
            environment=site.environment,
            category="theme_styles",
            transport="bridge",
            actor=actor,
            summary=f"Temastilar ({style_kind}) uppdaterade för {stylesheet}",
            target_ref=f"theme_styles:{style_kind}:{stylesheet}",
            before_data={
                "kind": style_kind,
                "stylesheet": stylesheet,
                "content": before_content,
                "sha256": before_sha,
            },
            after_data={
                "kind": style_kind,
                "stylesheet": stylesheet,
                "content": after_content,
                "sha256": after_sha,
            },
            metadata={
                "kind": style_kind,
                "stylesheet": stylesheet,
                "bridge_change_id": req_id,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            },
        )
        cid = str((ledger_row or {}).get("change_id") or "")
        self._audit_raw(
            actor,
            action="wp_ops_bridge_custom_styles_apply",
            target_id=site.id,
            success=True,
            details={"kind": style_kind, "stylesheet": stylesheet, "change_id": cid, "live_calls": live_calls},
        )
        return WpOpsResult(
            ok=True,
            message=f"Temastilar ({style_kind}) uppdaterade (snapshot {cid or req_id}).",
            data={"result": res, "change_id": cid, "site_id": site.id, "live_calls": live_calls},
        )

    def bridge_plugin_toggle(
        self,
        site_id: str,
        *,
        plugin_file: str,
        active: bool,
        probe_health: bool = True,
        actor: str,
    ) -> WpOpsResult:
        from ecom_ops.wp_ops.plugin_policy import is_bridge_plugin

        clean_plugin = str(plugin_file or "").strip()
        if not clean_plugin or ".." in clean_plugin:
            return WpOpsResult(
                ok=False,
                message="Ogiltig plugin_file.",
                data={"error_class": "InvalidTarget", "site_id": site_id, "executed": False, "live_calls": False},
            )
        if is_bridge_plugin(clean_plugin):
            return WpOpsResult(
                ok=False,
                message="azom-ops-bridge är självskyddad och kan aldrig växlas.",
                data={
                    "error_class": "BridgeSelfProtectionRefused",
                    "site_id": site_id,
                    "executed": False,
                    "live_calls": False,
                },
            )
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_plugin_toggle",
            check_deploy_kill=True,
            check_plugin_kill=True,
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        from ecom_ops.wp_ops.change_ledger import safe_record_change

        live_calls = bool(getattr(client, "is_live", False))
        try:
            res = client.toggle_plugin(
                plugin_file=clean_plugin,
                active=bool(active),
                probe_health=bool(probe_health),
            )
        except Exception as exc:
            self._audit_raw(
                actor,
                action="wp_ops_bridge_plugin_toggle",
                target_id=f"{site.id}:{clean_plugin}",
                success=False,
                details={"active": bool(active), "error": str(exc)[:160], "live_calls": live_calls},
            )
            return WpOpsResult(
                ok=False,
                message=f"Plugin-växling misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "executed": False, "live_calls": live_calls},
            )
        if not isinstance(res, dict) or not res.get("ok"):
            self._audit_raw(
                actor,
                action="wp_ops_bridge_plugin_toggle",
                target_id=f"{site.id}:{clean_plugin}",
                success=False,
                details={"active": bool(active), "result": res, "live_calls": live_calls},
            )
            return WpOpsResult(
                ok=False,
                message=str((res or {}).get("error") or "Bridge rapporterade misslyckad plugin-växling.")[:160],
                data={
                    "error_class": "BridgePluginToggleFailed",
                    "result": res,
                    "site_id": site.id,
                    "executed": False,
                    "live_calls": live_calls,
                },
            )
        was_active = not bool(active)
        ledger_row = safe_record_change(
            data_dir=self.data_dir,
            site_id=site.id,
            environment=site.environment,
            category="plugin_toggle",
            transport="bridge",
            actor=actor,
            summary=f"Plugin {clean_plugin} {'aktiverad' if active else 'avaktiverad'} via Bridge",
            target_ref=f"plugin:{clean_plugin}",
            before_data={
                "plugin_file": clean_plugin,
                "active": was_active,
                "status": "active" if was_active else "inactive",
            },
            after_data={
                "plugin_file": clean_plugin,
                "active": bool(active),
                "status": "active" if active else "inactive",
                "http_status": int(res.get("http_status") or 200),
            },
            metadata={"plugin_file": clean_plugin, "active": bool(active)},
        )
        cid = str((ledger_row or {}).get("change_id") or "")
        self._audit_raw(
            actor,
            action="wp_ops_bridge_plugin_toggle",
            target_id=f"{site.id}:{clean_plugin}",
            success=True,
            details={"active": bool(active), "change_id": cid, "live_calls": live_calls},
        )
        return WpOpsResult(
            ok=True,
            message=f"Plugin {clean_plugin} {'aktiverad' if active else 'avaktiverad'} (snapshot {cid or 'ingen'}).",
            data={"result": res, "change_id": cid, "site_id": site.id, "executed": True, "live_calls": live_calls},
        )

    def bridge_job_create(
        self,
        site_id: str,
        *,
        kind: str,
        params: dict[str, Any] | None = None,
        sync_fallback: bool = False,
        actor: str,
    ) -> WpOpsResult:
        from ecom_ops.wp_ops.plugin_policy import is_bridge_plugin

        clean_kind = str(kind or "").strip()
        clean_params = dict(params or {})
        if clean_kind == "plugin_update":
            target_pf = str(clean_params.get("plugin_file") or clean_params.get("slug") or "")
            if target_pf and is_bridge_plugin(target_pf):
                return WpOpsResult(
                    ok=False,
                    message="azom-ops-bridge kan aldrig uppdateras via jobb.",
                    data={"error_class": "BridgeSelfProtectionRefused", "site_id": site_id, "live_calls": False},
                )
        site, client, err = self._bridge_resolve(
            site_id,
            actor=actor,
            permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_bridge_job_create",
            check_deploy_kill=True,
            check_plugin_kill=(clean_kind == "plugin_update"),
        )
        if err is not None or site is None or client is None:
            return err or WpOpsResult(
                ok=False,
                message="Azom Ops Bridge är inte aktiverad eller saknar hemlighet.",
                data={"error_class": "BridgeUnconfigured", "live_calls": False},
            )
        live_calls = bool(getattr(client, "is_live", False))
        try:
            res = client.create_job(
                kind=clean_kind,
                params=clean_params,
                sync_fallback=bool(sync_fallback),
            )
        except Exception as exc:
            self._audit_raw(
                actor,
                action="wp_ops_bridge_job_create",
                target_id=site.id,
                success=False,
                details={"kind": clean_kind, "error": str(exc)[:160], "live_calls": live_calls},
            )
            return WpOpsResult(
                ok=False,
                message=f"Skapande av Bridge-jobb misslyckades: {str(exc)[:160]}",
                data={"error_class": "BridgeError", "site_id": site.id, "live_calls": live_calls},
            )
        self._audit_raw(
            actor,
            action="wp_ops_bridge_job_create",
            target_id=site.id,
            success=True,
            details={
                "kind": clean_kind,
                "job_id": (
                    ((res.get("job") or {}).get("job_id") if isinstance(res.get("job"), dict) else None)
                    or res.get("job_id")
                    or ""
                )
                if isinstance(res, dict)
                else "",
                "live_calls": live_calls,
            },
        )
        return WpOpsResult(
            ok=True,
            message="Bridge-jobb skapat.",
            data={"job": res, "site_id": site.id, "live_calls": live_calls},
        )

    # --- Plugin lifecycle, policy, auto-updates, diagnostics & recovery -- #

    def _plugin_service(self) -> Any:
        from ecom_ops.wp_ops.plugin_service import PluginOpsService

        return PluginOpsService(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
            bridge_factory=self.bridge_factory,
            deploy_transport_factory=self.deploy_transport_factory,
            files_factory=self.files_factory,
        )

    def plugin_inventory(
        self,
        site_id: str,
        *,
        actor: str,
        include_updates: bool = True,
        include_wporg: bool = False,
    ) -> WpOpsResult:
        return self._plugin_service().plugin_inventory(
            site_id,
            actor=actor,
            include_updates=include_updates,
            include_wporg=include_wporg,
        )

    def mu_plugins_and_dropins(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._plugin_service().mu_plugins_and_dropins(site_id, actor=actor)

    def plugin_diagnostics(
        self,
        site_id: str,
        *,
        actor: str,
        hooks: list[str] | None = None,
        log_lines: int = 80,
    ) -> WpOpsResult:
        return self._plugin_service().plugin_diagnostics(
            site_id, actor=actor, hooks=hooks, log_lines=log_lines
        )

    def plan_plugin_updates(
        self,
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
        return self._plugin_service().plan_plugin_updates(
            site_id,
            actor=actor,
            selection_mode=selection_mode,
            slugs=slugs,
            policy=policy,
            exclude_slugs=exclude_slugs,
            include_critical=include_critical,
            canary=canary,
        )

    def execute_plugin_update_plan(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        expected_sha256: str,
        allow_critical: bool = False,
    ) -> WpOpsResult:
        return self._plugin_service().execute_plugin_update_plan(
            site_id,
            plan_id,
            actor=actor,
            expected_sha256=expected_sha256,
            allow_critical=allow_critical,
        )

    def list_plugin_update_plans(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._plugin_service().list_plugin_update_plans(site_id, actor=actor)

    def get_autoupdate_policy(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._plugin_service().get_autoupdate_policy(site_id, actor=actor)

    def save_autoupdate_policy(
        self, site_id: str, *, actor: str, policy: dict[str, Any]
    ) -> WpOpsResult:
        return self._plugin_service().save_autoupdate_policy(site_id, actor=actor, policy=policy)

    def check_autoupdate_drift(self, site_id: str, *, actor: str) -> WpOpsResult:
        return self._plugin_service().check_autoupdate_drift(site_id, actor=actor)

    def plan_plugin_autoupdate(
        self,
        site_id: str,
        *,
        actor: str,
        preset: str = "non_critical_only",
        changes: list[dict[str, Any]] | None = None,
        allow_critical: bool = False,
    ) -> WpOpsResult:
        return self._plugin_service().plan_plugin_autoupdate(
            site_id,
            actor=actor,
            preset=preset,
            changes=changes,
            allow_critical=allow_critical,
        )

    def execute_plugin_autoupdate_plan(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        expected_sha256: str,
    ) -> WpOpsResult:
        return self._plugin_service().execute_plugin_autoupdate_plan(
            site_id, plan_id, actor=actor, expected_sha256=expected_sha256
        )

    def plan_plugin_recovery(
        self,
        site_id: str,
        *,
        actor: str,
        slug: str,
        action: str,
        change_id: str | None = None,
    ) -> WpOpsResult:
        return self._plugin_service().plan_plugin_recovery(
            site_id, actor=actor, slug=slug, action=action, change_id=change_id
        )

    def execute_plugin_recovery_plan(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        expected_sha256: str,
    ) -> WpOpsResult:
        return self._plugin_service().execute_plugin_recovery_plan(
            site_id, plan_id, actor=actor, expected_sha256=expected_sha256
        )

    def quarantine_plugin(
        self,
        site_id: str,
        slug: str,
        *,
        actor: str,
        kind: str = "plugin",
    ) -> WpOpsResult:
        return self._plugin_service().quarantine_plugin(site_id, slug, actor=actor, kind=kind)

    def unquarantine_plugin(
        self,
        site_id: str,
        slug: str,
        *,
        actor: str,
        quarantine_name: str = "",
        kind: str = "plugin",
    ) -> WpOpsResult:
        return self._plugin_service().unquarantine_plugin(
            site_id, slug, actor=actor, quarantine_name=quarantine_name, kind=kind
        )

    # --- Staging mirror & 4-stage production promotion facade ------------ #

    def _staging_promotion(self) -> Any:
        from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

        return StagingPromotionService(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
            bridge_factory=self.bridge_factory,
            deploy_transport_factory=self.deploy_transport_factory,
            files_factory=self.files_factory,
        )

    def staging_status(
        self,
        site_id: str,
        *,
        actor: str,
        component_kind: str = "",
        component_slug: str = "",
        compare_parity: bool = False,
        bridge_client: Any = None,
        prod_bridge_client: Any = None,
    ) -> WpOpsResult:
        return self._staging_promotion().staging_status(
            site_id,
            actor=actor,
            component_kind=component_kind,
            component_slug=component_slug,
            compare_parity=compare_parity,
            bridge_client=bridge_client,
            prod_bridge_client=prod_bridge_client,
        )

    def deploy_to_staging(
        self,
        site_id: str,
        plan_id: str,
        *,
        base_sha256: str,
        work_sha256: str,
        actor: str,
        transport_mode: str = "auto",
        page_status: str = "publish",
        allow_status_downgrade: bool = False,
        require_acceptance_criteria: bool | None = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
    ) -> WpOpsResult:
        return self._staging_promotion().deploy_to_staging(
            site_id,
            plan_id,
            base_sha256=base_sha256,
            work_sha256=work_sha256,
            actor=actor,
            transport_mode=transport_mode,
            page_status=page_status,
            allow_status_downgrade=allow_status_downgrade,
            require_acceptance_criteria=require_acceptance_criteria,
            bridge_client=bridge_client,
            deploy_transport=deploy_transport,
            wp_client=wp_client,
            woo_client=woo_client,
            health_check_fn=health_check_fn,
            canary_paths=canary_paths,
        )

    def approve_staging_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        work_sha256: str,
        actor: str,
        note: str = "",
        confirm_global_scope: bool = False,
    ) -> WpOpsResult:
        return self._staging_promotion().approve_staging_review(
            site_id,
            plan_id,
            work_sha256=work_sha256,
            actor=actor,
            note=note,
            confirm_global_scope=confirm_global_scope,
        )

    def reject_staging_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        work_sha256: str,
        actor: str,
        note: str = "",
        rollback: bool = False,
        bridge_client: Any = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
    ) -> WpOpsResult:
        return self._staging_promotion().reject_staging_review(
            site_id,
            plan_id,
            work_sha256=work_sha256,
            actor=actor,
            note=note,
            rollback=rollback,
            bridge_client=bridge_client,
            deploy_transport=deploy_transport,
            wp_client=wp_client,
            woo_client=woo_client,
        )

    def promote_to_production(
        self,
        site_id: str,
        plan_id: str,
        *,
        base_sha256: str,
        work_sha256: str,
        actor: str,
        transport_mode: str = "auto",
        publish_page: bool = False,
        allow_status_downgrade: bool = False,
        confirm_global_scope: bool = False,
        confirm_large_price_change: bool = False,
        require_acceptance_criteria: bool | None = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
        post_deploy_probe: dict[str, Any] | None = None,
    ) -> WpOpsResult:
        return self._staging_promotion().promote_to_production(
            site_id,
            plan_id,
            base_sha256=base_sha256,
            work_sha256=work_sha256,
            actor=actor,
            transport_mode=transport_mode,
            publish_page=publish_page,
            allow_status_downgrade=allow_status_downgrade,
            confirm_global_scope=confirm_global_scope,
            confirm_large_price_change=confirm_large_price_change,
            require_acceptance_criteria=require_acceptance_criteria,
            bridge_client=bridge_client,
            deploy_transport=deploy_transport,
            wp_client=wp_client,
            woo_client=woo_client,
            health_check_fn=health_check_fn,
            canary_paths=canary_paths,
            post_deploy_probe=post_deploy_probe,
        )

    def verify_deployment(
        self,
        site_id: str,
        plan_id: str,
        *,
        target: str = "auto",
        actor: str,
        bridge_client: Any = None,
        woo_client: Any = None,
        wp_client: Any = None,
        allow_cache_flush: bool = True,
    ) -> WpOpsResult:
        return self._staging_promotion().verify_deployment(
            site_id,
            plan_id,
            target=target,
            actor=actor,
            bridge_client=bridge_client,
            woo_client=woo_client,
            wp_client=wp_client,
            allow_cache_flush=allow_cache_flush,
        )

    def compare_staging_production(
        self,
        site_id: str,
        *,
        actor: str,
        component_kind: str = "",
        component_slug: str = "",
        bridge_client: Any = None,
        prod_bridge_client: Any = None,
        woo_client: Any = None,
        prod_woo_client: Any = None,
        product_ids: list[str] | None = None,
    ) -> WpOpsResult:
        return self._staging_promotion().compare_staging_production(
            site_id,
            actor=actor,
            component_kind=component_kind,
            component_slug=component_slug,
            bridge_client=bridge_client,
            prod_bridge_client=prod_bridge_client,
            woo_client=woo_client,
            prod_woo_client=prod_woo_client,
            product_ids=product_ids,
        )

    def run_staging_order_confirmation_check(
        self,
        site_id: str,
        *,
        actor: str,
        bridge_client: Any = None,
        cleanup: bool = True,
        work_sha256: str = "",
    ) -> WpOpsResult:
        return self._staging_promotion().run_staging_order_confirmation_check(
            site_id,
            actor=actor,
            bridge_client=bridge_client,
            cleanup=cleanup,
            work_sha256=work_sha256,
        )

    def get_pending_reviews(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
    ) -> WpOpsResult:
        return self._staging_promotion().get_pending_reviews(site_id, plan_id, actor=actor)

    def record_criterion_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        criterion: str,
        decision: str,
        work_sha256: str,
        actor: str,
        note: str = "",
        callback_token: str = "",
    ) -> WpOpsResult:
        return self._staging_promotion().record_criterion_review(
            site_id,
            plan_id,
            criterion=criterion,
            decision=decision,
            work_sha256=work_sha256,
            actor=actor,
            note=note,
            callback_token=callback_token,
        )

    def verify_staging_render(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        bridge_client: Any = None,
        woo_client: Any = None,
        fixture_ids: list[str] | None = None,
        render_probe: dict[str, Any] | None = None,
        rendered_samples: dict[str, str] | None = None,
    ) -> WpOpsResult:
        return self._staging_promotion().verify_staging_render(
            site_id,
            plan_id,
            actor=actor,
            bridge_client=bridge_client,
            woo_client=woo_client,
            fixture_ids=fixture_ids,
            render_probe=render_probe,
            rendered_samples=rendered_samples,
        )

    def mission_status_sv(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
    ) -> WpOpsResult:
        """Return one sanitized, actor-scoped Swedish mission status report (read-only)."""
        from ecom_ops.wp_ops.review_workspace import ReviewError, workspace_root
        from ecom_ops.wp_ops.status_report_sv import build_mission_status_report_sv

        denied = self._policy().require(actor, Permission.WP_OPS_READ, action="wp_mission_status_sv")
        if denied is not None:
            return denied
        sites = load_sites(self.registry_path, data_dir=self.data_dir)
        reg_site = site_by_id(sites, site_id)
        plans_api = self._review_plans()
        plan = plans_api.get(plan_id, site_id=site_id)
        if not isinstance(plan, dict):
            return WpOpsResult(
                ok=False,
                message=f"Okänd granskningsplan: {plan_id}.",
                data={"error_class": "UnknownPlan", "plan_id": plan_id},
            )
        owner_site = str(plan.get("site_id") or site_id or "").strip()
        try:
            ws_root = workspace_root(self.data_dir, owner_site, str(plan.get("plan_id") or plan_id))
        except (ReviewError, ValueError, OSError):
            ws_root = None
        pr_res = self.get_pending_reviews(owner_site, str(plan.get("plan_id") or plan_id), actor=actor)
        report = build_mission_status_report_sv(
            site_id=owner_site,
            plan_id=str(plan.get("plan_id") or plan_id),
            plan_row=plan,
            ws_root=ws_root,
            actor=actor,
            pending_reviews_data=pr_res.data if pr_res.ok and isinstance(pr_res.data, dict) else None,
            site_env=str(getattr(reg_site, "environment", "production") or "production"),
        )
        return WpOpsResult(ok=True, message=report["headline_sv"], data=report)
