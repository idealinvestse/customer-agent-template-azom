"""Safe live/staging deploy orchestrator with pre-change snapshots and auto-rollback.

Preserves existing fail-closed ``BackupNotVerified`` behavior on legacy
``request_production`` routes while offering gated, verified deployment through
either ``azom-ops-bridge`` (``AZOM_WP_BRIDGE_ENABLED=1``) or ``SshDeployTransport``
(``AZOM_WP_DEPLOY_SSH=1``) when ``AZOM_WP_LIVE_DEPLOY_ENABLED=1``.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import os
from pathlib import Path
from typing import Any

from ecom_ops.audit import log_action
from ecom_ops.integrations.wp.bridge_client import (
    BridgeError,
    WpBridgeClient,
    bridge_client_for_site,
    bridge_enabled,
)
from ecom_ops.integrations.wp.sftp_deploy_transport import (
    SshDeployTransport,
    deploy_ssh_enabled,
)
from ecom_ops.rbac import Permission
from ecom_ops.runtime_env import env_flag, staging_deploy_enabled, staging_first_required
from ecom_ops.wp_ops.change_ledger import ChangeLedger, record_high_risk_pre_backup
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.file_paths import (
    resolve_file,
    resolve_mu_root_file,
    sha256_digest,
)
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks
from ecom_ops.wp_ops.models import Site, WpOpsResult, fail_result, ok_result
from ecom_ops.wp_ops.registry import check_production_isolation, paired_staging_site
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.store import (
    _SANDBOX_ONLY_FILES,
    _TERMINAL,
    _diff_ops,
    check_staging_approval,
)
from ecom_ops.wp_ops.review.workspace_io import workspace_root, write_manifest

logger = logging.getLogger(__name__)


def _resolve_deploy_abs(files_root: str, kind: str, slug: str, rel: str) -> str:
    if kind == "mu_plugin" and slug in {"", "_root", "mu-plugins"}:
        return resolve_mu_root_file(files_root, rel)
    return resolve_file(files_root, kind, slug, rel)


def live_deploy_enabled() -> bool:
    if env_flag("AZOM_WP_DEPLOY_KILL"):
        return False
    return env_flag("AZOM_WP_LIVE_DEPLOY_ENABLED") and not is_mock_mode()


def _apply_files_with_compat(
    client_obj: Any,
    *,
    change_id: str,
    kind: str,
    slug: str,
    entries: list[dict[str, Any]],
    files: dict[str, bytes],
    expected_before_hashes: dict[str, str],
    dry_run: bool,
    canary_paths: list[str],
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "change_id": change_id,
        "kind": kind,
        "slug": slug,
        "entries": entries,
        "files": files,
        "expected_before_hashes": expected_before_hashes,
    }
    try:
        params = inspect.signature(client_obj.apply_files).parameters
    except (TypeError, ValueError):
        params = {}
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_varkw or "dry_run" in params:
        kwargs["dry_run"] = dry_run
    if has_varkw or "canary_paths" in params:
        kwargs["canary_paths"] = list(canary_paths)
    try:
        return client_obj.apply_files(**kwargs)
    except BridgeError as exc:
        # /apply reports a failed canary over HTTP 500 even when the Bridge
        # restored every file. Keep the deploy failed and record the reversion
        # through the same ledger path as a structured failure response.
        reply = exc.bridge_response
        if (
            dry_run
            or exc.status != 500
            or exc.error_code != "canary_probe_failed"
            or not isinstance(reply, dict)
            or reply.get("error_code") != "canary_probe_failed"
            or reply.get("ok") is not False
            or reply.get("auto_reverted") is not True
            or reply.get("rollback_errors", []) != []
        ):
            raise
        return {
            "ok": False,
            "error_code": "canary_probe_failed",
            "http_status": exc.status,
            "auto_reverted": True,
            "error": "Hälsokontrollen misslyckades. Bridge återställde filerna automatiskt.",
        }


def _supports_apply_dry_run(client_obj: Any) -> bool:
    try:
        params = inspect.signature(client_obj.apply_files).parameters
    except (TypeError, ValueError):
        return False
    return "dry_run" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class DeployOrchestrator:
    """Orchestrates verified workspace deploys with ChangeLedger snapshots & auto-rollback."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
        clock: Any = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.registry_path = registry_path
        self.plans = ReviewPlans(data_dir=self.data_dir, registry_path=registry_path, clock=clock)
        self.ledger = ChangeLedger(data_dir=self.data_dir)

    def deploy_workspace(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        base_sha256: str,
        work_sha256: str,
        transport_mode: str = "auto",
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: SshDeployTransport | None = None,
        health_check_fn: Any = None,
        dry_run: bool = False,
        preflight_dry_run: bool = True,
        canary_paths: list[str] | None = None,
        target_site_override: Site | None = None,
        parent_change_id: str | None = None,
        category_override: str | None = None,
        batch_id: str | None = None,
        update_plan_status: bool = True,
        extra_metadata: dict[str, Any] | None = None,
        confirm_global_scope: bool = False,
        allow_internal_promotion: bool = False,
        acquire_site_lock: bool = True,
        require_acceptance_criteria: bool | None = None,
    ) -> WpOpsResult:
        if env_flag("AZOM_WP_DEPLOY_KILL"):
            return fail_result(
                "DeployKillSwitchActive",
                "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                executed=False,
            )

        denied = self.plans._need(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_live_deploy"
        )
        if denied is not None:
            return denied

        resolved_target_site: Site | None = target_site_override
        if resolved_target_site is None:
            try:
                plan_site_probe, _ = self.plans._site(site_id)
                resolved_target_site = plan_site_probe
            except Exception:
                resolved_target_site = None

        if not is_mock_mode():
            is_staging_target = (
                resolved_target_site is not None and resolved_target_site.environment == "staging"
            )
            if is_staging_target:
                if not (staging_deploy_enabled() or live_deploy_enabled()):
                    return fail_result(
                        "StagingDeployDisabled",
                        "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1 i processmiljön).",
                        executed=False,
                        live_calls=False,
                    )
            elif not live_deploy_enabled():
                return fail_result(
                    "LiveDeployDisabled",
                    "Live-deploy är avstängd (kräver AZOM_WP_LIVE_DEPLOY_ENABLED=1 i processmiljön).",
                    executed=False,
                    live_calls=False,
                )

        lock_site_id = (
            resolved_target_site.id
            if resolved_target_site is not None and resolved_target_site.id
            else site_id
        )
        try:
            lock_cm = (
                hold_mutation_locks(
                    f"site:{lock_site_id}",
                    timeout=60.0,
                    lock_dir=self.data_dir / "locks",
                )
                if acquire_site_lock
                else contextlib.nullcontext()
            )
            with lock_cm:
                return self._deploy_workspace_locked(
                    site_id,
                    plan_id,
                    actor=actor,
                    base_sha256=base_sha256,
                    work_sha256=work_sha256,
                    transport_mode=transport_mode,
                    bridge_client=bridge_client,
                    deploy_transport=deploy_transport,
                    health_check_fn=health_check_fn,
                    dry_run=dry_run,
                    preflight_dry_run=preflight_dry_run,
                    canary_paths=canary_paths,
                    target_site_override=target_site_override,
                    parent_change_id=parent_change_id,
                    category_override=category_override,
                    batch_id=batch_id,
                    update_plan_status=update_plan_status,
                    extra_metadata=extra_metadata,
                    confirm_global_scope=confirm_global_scope,
                    allow_internal_promotion=allow_internal_promotion,
                    require_acceptance_criteria=require_acceptance_criteria,
                )
        except LockTimeout as exc:
            return fail_result(
                "LockTimeout",
                exc.message,
                executed=False,
                error_kind=exc.error_class,
            )

    def _deploy_workspace_locked(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        base_sha256: str,
        work_sha256: str,
        transport_mode: str = "auto",
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: SshDeployTransport | None = None,
        health_check_fn: Any = None,
        dry_run: bool = False,
        preflight_dry_run: bool = True,
        canary_paths: list[str] | None = None,
        target_site_override: Site | None = None,
        parent_change_id: str | None = None,
        category_override: str | None = None,
        batch_id: str | None = None,
        update_plan_status: bool = True,
        extra_metadata: dict[str, Any] | None = None,
        confirm_global_scope: bool = False,
        allow_internal_promotion: bool = False,
        require_acceptance_criteria: bool | None = None,
    ) -> WpOpsResult:
        with self.plans._locks(site_id, plan_id):
            plan = self.plans._row(site_id, plan_id)
            if plan is None:
                return fail_result("UnknownPlan", "Okänd plan.", executed=False)
            blocked = self.plans._gate(plan, base_sha256, work_sha256)
            if blocked is not None:
                return blocked
            status_val = str(plan.get("status") or "")
            if status_val in _TERMINAL or plan.get("superseded_by"):
                return fail_result(
                    "PlanNotDeployable",
                    "Planen är ersatt eller avslutad och kan inte deployas.",
                    executed=False,
                    status=status_val,
                )
            if status_val not in {
                "tests_passed",
                "staged",
                "production_review",
                "staging_deployed",
                "staging_approved",
            }:
                return fail_result(
                    "TestsNotPassed",
                    "Kontrollerna är inte godkända för deploy.",
                    executed=False,
                    plan_id=plan_id,
                    status=status_val,
                )
            evidence = self.plans._require_current_evidence(plan)
            if evidence is not None:
                return evidence
            is_high_risk = str(plan.get("risk") or "").lower() == "high"
            high_risk_backup_id = str((extra_metadata or {}).get("high_risk_backup_change_id") or "").strip()
            plan_site, missing = self.plans._site(site_id)
            if missing is not None or plan_site is None:
                return missing or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
            site = target_site_override if target_site_override is not None else plan_site
            paired_stg = (
                paired_staging_site(self.plans._sites(), site.id)
                if site.environment == "production"
                else None
            )

            if target_site_override is None and site.environment == "production":
                isolated, iso_err, iso_msg = check_production_isolation(site, paired_stg)
                if not isolated:
                    return fail_result(
                        iso_err,
                        iso_msg,
                        executed=False,
                        plan_id=plan_id,
                        site_id=site.id,
                    )

            if site.environment == "production" and staging_first_required():
                gate_err = check_staging_approval(
                    plan,
                    expected_staging_site_id=paired_stg.id if paired_stg is not None else "",
                    now=self.plans._now(),
                    work_sha256=work_sha256,
                )
                if gate_err is not None:
                    return fail_result(
                        gate_err[0],
                        gate_err[1],
                        executed=False,
                        plan_id=plan_id,
                        site_id=site.id,
                        staging_site_id=paired_stg.id if paired_stg is not None else "",
                        status=status_val,
                    )

            root = workspace_root(self.data_dir, site_id, plan_id)
            diff_ops = [
                entry for entry in _diff_ops(root) if entry[1] not in _SANDBOX_ONLY_FILES
            ]
            if not diff_ops:
                return fail_result("NoChange", "Inga deployerbara tema-/plugin-ändringar.", executed=False)

            if target_site_override is None and not allow_internal_promotion:
                from ecom_ops.wp_ops.staging_promotion import (
                    _check_acceptance_gate,
                    _load_staging_observation,
                    _promotion_partial_block,
                    _resolve_plan_global_scope_components,
                )
                from ecom_ops.wp_ops.verification_policy import hold_workspace_verification_lock

                if site.environment == "production":
                    partial_block = _promotion_partial_block(plan, plan_id=plan_id, site_id=site.id)
                    if partial_block is not None:
                        return partial_block
                    if staging_first_required():
                        work_dir = root / "work"
                        if (work_dir / "page_draft.json").is_file() or (work_dir / "product_edits.json").is_file():
                            return fail_result(
                                "MultiArtifactPromotionRequired",
                                (
                                    "Arbetsytan innehåller sidutkast eller produktändringar utöver kodfiler. "
                                    "Använd 4-stegs promovering (wp promote eller Dashboard 'Promovera till produktion')."
                                ),
                                executed=False,
                                plan_id=plan_id,
                                site_id=site.id,
                            )
                if site.environment == "production" and staging_first_required() and not is_mock_mode():
                    sd_row = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}
                    _obs, obs_err = _load_staging_observation(
                        root,
                        work_sha256=work_sha256,
                        staging_change_id=str(sd_row.get("change_id") or ""),
                        staging_site_id=paired_stg.id if paired_stg is not None else "",
                    )
                    if obs_err:
                        return fail_result(
                            "StagingObservationRequired",
                            f"Giltig staging-observation saknas ({obs_err}).",
                            executed=False,
                            plan_id=plan_id,
                            site_id=site.id,
                            blocking_reasons=[obs_err],
                        )
                if (
                    staging_first_required()
                    or require_acceptance_criteria is True
                    or os.environ.get("AZOM_WP_REQUIRE_ACCEPTANCE", "").strip() == "1"
                ):
                    with hold_workspace_verification_lock(self.data_dir, site_id, plan_id):
                        acc_gate = _check_acceptance_gate(
                            root,
                            work_sha256,
                            require_acceptance_criteria=require_acceptance_criteria,
                            environment=site.environment,
                            plan_row=plan,
                        )
                    if acc_gate is not None:
                        return acc_gate
                if site.environment == "production":
                    global_comps = _resolve_plan_global_scope_components(
                        root,
                        plan,
                        changed_paths=[e[1] for e in diff_ops],
                    )
                    if global_comps and not confirm_global_scope:
                        return fail_result(
                            "GlobalScopeApprovalRequired",
                            (
                                "Arbetsytan innehåller globala butiksändringar som påverkar ALLA produkter. "
                                "Bekräfta uttryckligen med kryssrutan 'Jag godkänner globala butiksändringar' "
                                "eller --confirm-global-scope."
                            ),
                            executed=False,
                            plan_id=plan_id,
                            site_id=site.id,
                            global_scope_components=global_comps,
                        )

            # In mock mode with no explicit live transport injected, reuse staging LocalTree for staging,
            # or InMemory Bridge when transport_mode=="bridge".
            selected = self._select_transport(
                site,
                transport_mode=transport_mode,
                bridge_client=bridge_client,
                deploy_transport=deploy_transport,
            )
            if isinstance(selected, WpOpsResult):
                return selected
            mode, client_obj = selected

            kind = str(plan.get("kind") or "")
            slug = str(plan.get("slug") or "")
            file_entries: list[dict[str, Any]] = []
            before_files: dict[str, bytes] = {}
            after_files: dict[str, bytes] = {}
            expected_before_hashes: dict[str, str] = {}

            for op, rel, new_bytes, _in_base in diff_ops:
                mapped_op = "deleted" if op == "delete" else "updated"
                if op != "delete" and new_bytes is not None:
                    after_files[rel] = new_bytes
                base_file = root / "base" / rel
                if base_file.is_file():
                    raw_b = base_file.read_bytes()
                    before_files[rel] = raw_b
                    expected_before_hashes[rel] = sha256_digest(raw_b)
                elif op != "delete":
                    mapped_op = "created"
                    expected_before_hashes[rel] = sha256_digest(b"")
                file_entries.append({"path": rel, "op": mapped_op})

            if mode == "bridge":
                assert isinstance(client_obj, WpBridgeClient)
                from ecom_ops.wp_ops.models import resolve_site_canary_paths

                resolved_canary_paths = resolve_site_canary_paths(
                    site,
                    explicit=list(canary_paths) if canary_paths is not None else None,
                )
                change_row: dict[str, Any] | None = None
                try:
                    # Refresh live pre-write bytes via Bridge snapshot when present
                    snap_kind = (
                        "theme_file"
                        if kind == "theme"
                        else ("mu_plugin_file" if kind == "mu_plugin" else "plugin_file")
                    )
                    ledger_category = (
                        str(category_override)
                        if category_override
                        else ("mu_plugin_deploy" if kind == "mu_plugin" else "workspace_deploy")
                    )
                    prior_after_hashes: dict[str, set[str]] = {}
                    prior_created_paths: set[str] = set()
                    if site.environment == "staging":
                        prior_after_hashes, prior_created_paths = self._prior_staging_file_state(
                            site.id, plan
                        )
                    for entry in file_entries:
                        rel = entry["path"]
                        snap = client_obj.get_snapshot(
                            kind=snap_kind,
                            slug=slug,
                            path=rel,
                        )
                        if snap.get("exists"):
                            import base64

                            raw_b = base64.b64decode(str(snap.get("content") or ""))
                            live_sha = sha256_digest(raw_b)
                            after_sha = (
                                sha256_digest(after_files[rel]) if rel in after_files else ""
                            )
                            prior_hashes = prior_after_hashes.get(rel, set())
                            if entry["op"] == "created":
                                allow_staging_overwrite = site.environment == "staging" and (
                                    rel in prior_created_paths
                                    or live_sha in prior_hashes
                                    or (bool(after_sha) and live_sha == after_sha)
                                )
                                if not allow_staging_overwrite:
                                    return fail_result(
                                        "FileExistsConflict",
                                        f"Filen {rel} finns redan på live-sajten.",
                                        executed=False,
                                        live_calls=client_obj.is_live,
                                    )
                                entry["op"] = "updated"
                                before_files[rel] = raw_b
                                expected_before_hashes[rel] = live_sha
                                continue
                            base_sha = expected_before_hashes.get(rel, "")
                            if base_sha and live_sha != base_sha:
                                # Allow idempotent or iterate-on-staging re-deploy when remote matches
                                # either the new work bytes or a prior staging deploy of the same plan_id.
                                allow_staging_drift = site.environment == "staging" and (
                                    (bool(after_sha) and live_sha == after_sha)
                                    or live_sha in prior_hashes
                                )
                                if not allow_staging_drift:
                                    return fail_result(
                                        "StaleFile",
                                        f"Live-filen {rel} har ändrats sedan arbetsytan skapades (digest-avvikelse).",
                                        executed=False,
                                        live_calls=client_obj.is_live,
                                    )
                            before_files[rel] = raw_b
                            expected_before_hashes[rel] = live_sha
                        else:
                            if client_obj.is_live and rel in before_files:
                                return fail_result(
                                    "StaleFile",
                                    f"Live-filen {rel} saknas men fanns i arbetsytans bas.",
                                    executed=False,
                                    live_calls=True,
                                )
                            before_files.pop(rel, None)
                            expected_before_hashes[rel] = sha256_digest(b"")
                            if entry["op"] != "deleted":
                                entry["op"] = "created"

                    if dry_run or (preflight_dry_run and _supports_apply_dry_run(client_obj)):
                        dry_res = _apply_files_with_compat(
                            client_obj,
                            change_id=f"dry-{plan_id}",
                            kind=kind,
                            slug=slug,
                            entries=file_entries,
                            files=after_files,
                            expected_before_hashes=expected_before_hashes,
                            dry_run=True,
                            canary_paths=resolved_canary_paths,
                        )
                        if isinstance(dry_res, dict) and dry_res.get("ok") is False:
                            return fail_result(
                                "BridgeDryRunFailed",
                                str(dry_res.get("error") or "Bridge dry-run misslyckades."),
                                executed=False,
                                dry_run=dry_run,
                                live_calls=client_obj.is_live,
                                bridge_result=dry_res,
                            )
                        if dry_run:
                            return ok_result(
                                f"Torrkörning via Azom Ops Bridge godkänd ({len(file_entries)} fil(er)).",
                                plan_id=plan_id,
                                site_id=site.id,
                                transport="bridge",
                                dry_run=True,
                                executed=False,
                                live_calls=client_obj.is_live,
                                canary_paths=resolved_canary_paths,
                                bridge_result=dry_res,
                            )

                    if is_high_risk and not high_risk_backup_id:
                        hr_row = record_high_risk_pre_backup(
                            self.ledger,
                            site_id=site.id,
                            environment=site.environment,
                            transport="bridge",
                            actor=actor,
                            operation="deploy_workspace",
                            plan_id=plan_id,
                            target_ref=f"{kind}/{slug}",
                            file_entries=file_entries,
                            before_files=before_files,
                            metadata={"base_sha256": base_sha256, "work_sha256": work_sha256},
                        )
                        high_risk_backup_id = str(hr_row["change_id"])
                    change_row = self.ledger.record_change(
                        site_id=site.id,
                        environment=site.environment,
                        category=ledger_category,
                        transport="bridge",
                        actor=actor,
                        summary=str(plan.get("summary") or f"Bridge deploy {plan_id}"),
                        target_ref=f"{plan_id}:{kind}/{slug}",
                        file_entries=file_entries,
                        before_files=before_files,
                        after_files=after_files,
                        status="pending",
                        parent_change_id=parent_change_id,
                        batch_id=batch_id,
                        metadata={
                            "plan_id": plan_id,
                            "plan_site_id": site_id,
                            "kind": kind,
                            "slug": slug,
                            "canary_paths": resolved_canary_paths,
                            "high_risk_warning": is_high_risk,
                            "high_risk_backup_change_id": high_risk_backup_id,
                            **dict(extra_metadata or {}),
                        },
                    )
                    res = _apply_files_with_compat(
                        client_obj,
                        change_id=change_row["change_id"],
                        kind=kind,
                        slug=slug,
                        entries=file_entries,
                        files=after_files,
                        expected_before_hashes=expected_before_hashes,
                        dry_run=False,
                        canary_paths=resolved_canary_paths,
                    )
                    http_status = int(res.get("http_status") or 200) if isinstance(res, dict) else 200
                    canary_results = (
                        [dict(cr) for cr in list(res.get("canary_results") or []) if isinstance(cr, dict)]
                        if isinstance(res, dict)
                        else []
                    )
                    if isinstance(res, dict) and res.get("ok") is False:
                        auto_rev = (
                            res.get("auto_reverted") is True
                            and res.get("rollback_errors", []) == []
                        )
                        self.ledger.mark_status(
                            site.id,
                            change_row["change_id"],
                            "rolled_back" if auto_rev else "failed",
                        )
                        log_action(
                            actor=actor,
                            action="wp_live_deploy",
                            target="wp_sites",
                            target_id=site.id,
                            success=False,
                            details={
                                "plan_id": plan_id,
                                "change_id": change_row["change_id"],
                                "transport": "bridge",
                                "http_status": http_status,
                                "canary_paths": resolved_canary_paths,
                                "canary_results": canary_results,
                                "auto_reverted": auto_rev,
                                "error": str(res.get("error") or "BridgeDeployFailed")[:160],
                            },
                        )
                        return fail_result(
                            "BridgeDeployFailed",
                            str(res.get("error") or "Bridge-deploy misslyckades.")[:160],
                            executed=False,
                            live_calls=client_obj.is_live,
                            http_status=http_status,
                            canary_paths=resolved_canary_paths,
                            canary_results=canary_results,
                            bridge_result=res,
                            change_id=change_row["change_id"],
                            expected_before_sha256=str(change_row.get("before_sha256") or ""),
                            auto_reverted=auto_rev,
                        )
                    if health_check_fn is not None and not health_check_fn():
                        rb_entries = [
                            {
                                "path": e["path"],
                                "op": "deleted" if e["op"] == "created" else "updated",
                            }
                            for e in file_entries
                        ]
                        rb_ok = True
                        try:
                            client_obj.rollback(
                                change_id=change_row["change_id"],
                                kind=kind,
                                slug=slug,
                                entries=rb_entries,
                                files=before_files,
                            )
                        except Exception:
                            rb_ok = False
                        try:
                            self.ledger.mark_status(
                                site.id,
                                change_row["change_id"],
                                "rolled_back" if rb_ok else "failed",
                            )
                        except Exception as mark_exc:
                            logger.warning(
                                "Failed to mark ledger status after post-deploy health failure (%s): %s",
                                change_row["change_id"],
                                type(mark_exc).__name__,
                            )
                        log_action(
                            actor=actor,
                            action="wp_live_deploy",
                            target="wp_sites",
                            target_id=site.id,
                            success=False,
                            details={
                                "plan_id": plan_id,
                                "change_id": change_row["change_id"],
                                "transport": "bridge",
                                "error": "PostDeployHealthFailed",
                                "auto_rolled_back": rb_ok,
                            },
                        )
                        return fail_result(
                            "PostDeployHealthFailed",
                            "Hälsokontroll efter Bridge-deploy misslyckades (automatisk återställning körd)."
                            if rb_ok
                            else "Hälsokontroll efter Bridge-deploy misslyckades och automatisk återställning fick fel.",
                            executed=False,
                            live_calls=client_obj.is_live,
                        )
                except Exception as exc:
                    if change_row is not None:
                        try:
                            self.ledger.mark_status(site.id, change_row["change_id"], "failed")
                        except Exception as mark_exc:
                            logger.warning(
                                "Failed to mark ledger status failed (%s): %s",
                                change_row["change_id"],
                                type(mark_exc).__name__,
                            )
                    log_action(
                        actor=actor,
                        action="wp_live_deploy",
                        target="wp_sites",
                        target_id=site.id,
                        success=False,
                        details={"plan_id": plan_id, "transport": "bridge", "error": str(exc)[:160]},
                    )
                    return fail_result(
                        "BridgeDeployFailed",
                        f"Bridge-deploy misslyckades (inga ändringar kvar live): {str(exc)[:160]}",
                        executed=False,
                        live_calls=client_obj.is_live,
                    )
                self.ledger.mark_status(site.id, change_row["change_id"], "applied")
                if update_plan_status:
                    plan["status"] = "deployed"
                    self.plans._replace(plan)
                    write_manifest(root, plan)
                log_action(
                    actor=actor,
                    action="wp_live_deploy",
                    target="wp_sites",
                    target_id=site.id,
                    success=True,
                    details={
                        "plan_id": plan_id,
                        "change_id": change_row["change_id"],
                        "transport": "bridge",
                        "http_status": http_status,
                        "canary_paths": resolved_canary_paths,
                        "canary_results": canary_results,
                        "live_calls": client_obj.is_live,
                        "high_risk_warning": is_high_risk,
                        "high_risk_backup_change_id": high_risk_backup_id,
                    },
                )
                msg = f"Deployad via Azom Ops Bridge (snapshot {change_row['change_id']})."
                if is_high_risk and high_risk_backup_id:
                    msg += f" Varning (hög risk): extra förhandsbackup {high_risk_backup_id}."
                return ok_result(
                    msg,
                    plan_id=plan_id,
                    site_id=site.id,
                    change_id=change_row["change_id"],
                    expected_before_sha256=str(change_row.get("before_sha256") or ""),
                    backup_change_id=high_risk_backup_id or str(change_row["change_id"]),
                    auto_reverted=False,
                    transport="bridge",
                    executed=True,
                    live_calls=client_obj.is_live,
                    http_status=http_status,
                    canary_paths=resolved_canary_paths,
                    canary_results=canary_results,
                    bridge_result=res,
                    high_risk_warning=is_high_risk,
                    high_risk_backup_change_id=high_risk_backup_id,
                )

            # mode == "sftp_deploy"
            assert isinstance(client_obj, SshDeployTransport)
            sftp_changes: list[tuple[str, str, bytes | None]] = []
            sftp_expected_hashes: dict[str, str] = {}
            for entry in file_entries:
                rel = entry["path"]
                abs_path = _resolve_deploy_abs(client_obj.files_root, kind, slug, rel)
                if rel in expected_before_hashes:
                    sftp_expected_hashes[abs_path] = expected_before_hashes[rel]
                if entry["op"] == "deleted":
                    sftp_changes.append(("delete", abs_path, None))
                elif entry["op"] == "created":
                    sftp_changes.append(("create", abs_path, after_files[rel]))
                else:
                    sftp_changes.append(("write", abs_path, after_files[rel]))
            if dry_run:
                return ok_result(
                    f"Torrkörning via *-wp-deployer SFTP godkänd ({len(sftp_changes)} fil(er)).",
                    plan_id=plan_id,
                    site_id=site.id,
                    transport="sftp_deploy",
                    dry_run=True,
                    executed=False,
                    live_calls=False,
                )
            sftp_live = not is_mock_mode()
            if is_high_risk and not high_risk_backup_id:
                hr_row = record_high_risk_pre_backup(
                    self.ledger,
                    site_id=site.id,
                    environment=site.environment,
                    transport="sftp_deploy",
                    actor=actor,
                    operation="deploy_workspace",
                    plan_id=plan_id,
                    target_ref=f"{kind}/{slug}",
                    file_entries=file_entries,
                    before_files=before_files,
                    metadata={"base_sha256": base_sha256, "work_sha256": work_sha256},
                )
                high_risk_backup_id = str(hr_row["change_id"])
            try:
                bundle_res = client_obj.atomic_apply_bundle(
                    sftp_changes,
                    health_check_fn=health_check_fn,
                    expected_before_hashes=sftp_expected_hashes,
                )
            except Exception as exc:
                err_cls = str(getattr(exc, "error_class", "") or "")
                log_action(
                    actor=actor,
                    action="wp_live_deploy",
                    target="wp_sites",
                    target_id=site.id,
                    success=False,
                    details={"plan_id": plan_id, "transport": "sftp_deploy", "error": str(exc)[:160]},
                )
                if err_cls == "StaleFile":
                    return fail_result(
                        "StaleFile",
                        f"Målfilen har ändrats på servern sedan arbetsytan skapades: {str(exc)[:160]}",
                        executed=False,
                        live_calls=sftp_live,
                    )
                return fail_result(
                    "SftpDeployFailed",
                    f"Deploy SFTP misslyckades (automatisk återställning körd): {str(exc)[:160]}",
                    executed=False,
                    live_calls=sftp_live,
                )

            # Record actual pre-deploy remote bytes captured by SFTP atomic_apply_bundle
            remote_before: dict[str, bytes] = {}
            for entry in file_entries:
                rel = entry["path"]
                abs_path = _resolve_deploy_abs(client_obj.files_root, kind, slug, rel)
                if abs_path in bundle_res.get("before_bytes", {}):
                    remote_before[rel] = bundle_res["before_bytes"][abs_path]
                    if entry["op"] == "created":
                        entry["op"] = "updated"
                elif entry["op"] != "deleted":
                    entry["op"] = "created"
            ledger_warning = False
            change_id_val = ""
            before_sha_val = ""
            try:
                sftp_category = (
                    str(category_override)
                    if category_override
                    else ("mu_plugin_deploy" if kind == "mu_plugin" else "workspace_deploy")
                )
                change_row = self.ledger.record_change(
                    site_id=site.id,
                    environment=site.environment,
                    category=sftp_category,
                    transport="sftp_deploy",
                    actor=actor,
                    summary=str(plan.get("summary") or f"SFTP deploy {plan_id}"),
                    target_ref=f"{plan_id}:{kind}/{slug}",
                    file_entries=file_entries,
                    before_files=remote_before,
                    after_files=after_files,
                    status="applied",
                    parent_change_id=parent_change_id,
                    batch_id=batch_id,
                    metadata={
                        "plan_id": plan_id,
                        "plan_site_id": site_id,
                        "kind": kind,
                        "slug": slug,
                        "high_risk_warning": is_high_risk,
                        "high_risk_backup_change_id": high_risk_backup_id,
                        **dict(extra_metadata or {}),
                    },
                )
                change_id_val = str(change_row["change_id"])
                before_sha_val = str(change_row.get("before_sha256") or "")
            except Exception:
                ledger_warning = True
            if update_plan_status:
                plan["status"] = "deployed"
                self.plans._replace(plan)
                write_manifest(root, plan)
            log_action(
                actor=actor,
                action="wp_live_deploy",
                target="wp_sites",
                target_id=site.id,
                success=True,
                details={
                    "plan_id": plan_id,
                    "change_id": change_id_val,
                    "transport": "sftp_deploy",
                    "live_calls": sftp_live,
                    "ledger_warning": ledger_warning,
                    "high_risk_warning": is_high_risk,
                    "high_risk_backup_change_id": high_risk_backup_id,
                },
            )
            msg = f"Deployad via *-wp-deployer SFTP (snapshot {change_id_val or 'varning'}).".strip()
            if is_high_risk and high_risk_backup_id:
                msg += f" Varning (hög risk): extra förhandsbackup {high_risk_backup_id}."
            return ok_result(
                msg,
                plan_id=plan_id,
                site_id=site.id,
                change_id=change_id_val,
                expected_before_sha256=before_sha_val,
                backup_change_id=high_risk_backup_id or change_id_val,
                auto_reverted=False,
                transport="sftp_deploy",
                executed=True,
                live_calls=sftp_live,
                high_risk_warning=is_high_risk,
                high_risk_backup_change_id=high_risk_backup_id,
                ledger_warning=ledger_warning,
            )

    def _prior_staging_file_state(
        self,
        staging_site_id: str,
        plan: dict[str, Any],
    ) -> tuple[dict[str, set[str]], set[str]]:
        """Collect previously deployed staging file hashes and created paths for ``plan_id``.

        Enables the iterate-on-staging loop (Jonatan rejects with ``rollback=False``,
        agent edits ``wr-*`` to v2 while ``base/`` still holds prod v0, Oscar re-deploys v2).
        """
        plan_id = str(plan.get("plan_id") or "")
        change_ids: list[str] = []
        seen: set[str] = set()

        def _collect_sd(sd: Any) -> None:
            if not isinstance(sd, dict):
                return
            if str(sd.get("staging_site_id") or "") not in {"", staging_site_id}:
                return
            raw_ids: list[Any] = []
            if sd.get("change_id"):
                raw_ids.append(sd["change_id"])
            if isinstance(sd.get("change_ids"), list):
                raw_ids.extend(sd["change_ids"])
            for raw_cid in raw_ids:
                cid = str(raw_cid or "").strip()
                if cid and cid not in seen:
                    seen.add(cid)
                    change_ids.append(cid)

        _collect_sd(plan.get("staging_deploy"))
        for hist in list(plan.get("staging_history") or []):
            if isinstance(hist, dict):
                _collect_sd(hist.get("staging_deploy"))

        if plan_id:
            try:
                for row in self.ledger.list_changes(site_id=staging_site_id, limit=100):
                    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
                    if str(meta.get("plan_id") or "") != plan_id:
                        continue
                    cid = str(row.get("change_id") or "").strip()
                    if cid and cid not in seen:
                        seen.add(cid)
                        change_ids.append(cid)
            except Exception as exc:
                logger.debug(
                    "Unable to query prior staging changes for %s: %s",
                    staging_site_id,
                    type(exc).__name__,
                )

        prior_after_hashes: dict[str, set[str]] = {}
        prior_created_paths: set[str] = set()
        for cid in change_ids:
            try:
                snap = self.ledger.snapshots.read_snapshot(staging_site_id, cid)
            except Exception:
                continue
            if not isinstance(snap, dict) or snap.get("kind") != "files":
                continue
            for rel, content_bytes in (snap.get("after_files") or {}).items():
                if isinstance(content_bytes, (bytes, bytearray)):
                    prior_after_hashes.setdefault(str(rel), set()).add(sha256_digest(bytes(content_bytes)))
            for entry in snap.get("entries") or []:
                if isinstance(entry, dict) and not entry.get("before_present") and entry.get("path"):
                    prior_created_paths.add(str(entry["path"]))
        return prior_after_hashes, prior_created_paths

    def _select_transport(
        self,
        site: Any,
        *,
        transport_mode: str,
        bridge_client: WpBridgeClient | None,
        deploy_transport: SshDeployTransport | None,
    ) -> tuple[str, Any] | WpOpsResult:
        mode = str(transport_mode or "auto").strip().lower()
        if mode in {"auto", "bridge"}:
            bc = bridge_client or (
                bridge_client_for_site(site) if (is_mock_mode() or bridge_enabled()) else None
            )
            if bc is not None:
                return "bridge", bc
            if mode == "bridge":
                return fail_result(
                    "BridgeUnconfigured",
                    "Azom Ops Bridge är inte aktiverad eller saknar WP_BRIDGE_SECRET_<SITE>.",
                    executed=False,
                )
        if mode in {"auto", "sftp_deploy"}:
            if deploy_transport is not None:
                return "sftp_deploy", deploy_transport
            if deploy_ssh_enabled():
                return "sftp_deploy", SshDeployTransport(site, self.data_dir)
            if mode == "sftp_deploy":
                return fail_result(
                    "DeploySshUnconfigured",
                    "Deploy SFTP är inte aktiverad (AZOM_WP_DEPLOY_SSH=1).",
                    executed=False,
                )
        return fail_result(
            "DeployTransportUnavailable",
            "Ingen godkänd deploy-transport (Bridge eller *-wp-deployer SFTP) är konfigurerad.",
            executed=False,
        )


__all__ = ["DeployOrchestrator", "live_deploy_enabled"]
