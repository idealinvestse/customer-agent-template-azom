"""Safe, hash-pinned per-change rollback service backed by ``ChangeLedger``.

Preserves existing fail-closed ``BackupService.restore()`` (``RestoreNotInMvp``)
and ``FileChangeOps.rollback()`` invariants while providing verified per-change
rollback for dashboard/CLI recovery once ``AZOM_WP_RESTORE_ENABLED=1`` (in live)
or in mock mode.
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import ExitStack
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn

from ecom_ops.audit import log_action
from ecom_ops.integrations.wp.bridge_client import BridgeError
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.runtime_env import env_flag
from ecom_ops.wp_ops.change_ledger import ChangeLedger, valid_batch_id, valid_change_id
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.direct_write_policy import (
    DirectWritePolicyError,
    _is_monkeypatched,
    accepts_kwarg,
    build_verified_site_context,
    extract_wp_item_snapshot_fields,
    html_content_matches,
    is_definitive_write_rejection,
    poll_readback,
    product_field_matches,
    should_auto_bind_entity_drift_client,
    verify_independent_wp_readback,
    verify_product_fields,
)
from ecom_ops.wp_ops.file_paths import (
    PathRejected,
    TransportError,
    resolve_file,
    resolve_mu_root_file,
)
from ecom_ops.wp_ops.file_transport import LocalTree, transport_is_remote
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks, hold_site
from ecom_ops.wp_ops.models import Site, WpOpsResult, fail_result, ok_result
from ecom_ops.wp_ops.registry import load_sites, site_by_id
from ecom_ops.wp_ops.rollback_readback import (
    MATCH,
    MISMATCH,
    NOT_SUPPORTED,
    UNAVAILABLE,
    readback_matches,
)
from ecom_ops.wp_ops.ssh_settings import load_deploy_overlay, stored_deploy_key_file

logger = logging.getLogger(__name__)

_UNCERTAIN_RPC_MARKERS = (
    "timeout",
    "timed out",
    "partial",
    "unknown",
    "unreachable",
    "unavailable",
    "connection",
    "transport",
    "500",
    "502",
    "503",
    "504",
)
_REFUSAL_RPC_MARKERS = (
    "denied",
    "forbidden",
    "unauthorized",
    "invalid",
    "mismatch",
    "not_found",
    "not found",
    "rejected",
    "blocked",
    "refused",
    "disabled",
)


def _raise_bridge_rpc_failure(
    res: Any, *, default_message: str, default_code: str
) -> NoReturn:
    if not isinstance(res, dict):
        raise BridgeError(
            redact_secret_text(default_message)[:180],
            status=500,
            error_code="unexpected_response_shape",
            bridge_response=None,
        )
    raw_err = str(res.get("error") or res.get("message") or default_message)
    err_code = str(res.get("error_code") or res.get("code") or res.get("error") or default_code)
    msg = redact_secret_text(raw_err)[:180]
    if res.get("auto_reverted") is True:
        raise BridgeError(msg, status=422, error_code=err_code, bridge_response=res)
    raw_status = (
        res.get("status")
        if isinstance(res.get("status"), int) and not isinstance(res.get("status"), bool)
        else (
            res.get("http_status")
            if isinstance(res.get("http_status"), int) and not isinstance(res.get("http_status"), bool)
            else 0
        )
    )
    if raw_status > 0:
        raise BridgeError(msg, status=raw_status, error_code=err_code, bridge_response=res)
    low = f"{err_code} {raw_err}".lower()
    if any(m in low for m in _REFUSAL_RPC_MARKERS) and not any(
        m in low for m in _UNCERTAIN_RPC_MARKERS
    ):
        status = 403 if any(m in low for m in ("denied", "forbidden", "unauthorized")) else 422
        raise BridgeError(msg, status=status, error_code=err_code, bridge_response=res)
    raise BridgeError(msg, status=500, error_code=err_code, bridge_response=res)


_FILE_CATEGORIES = frozenset({"file_edit", "workspace_deploy", "mu_plugin_deploy", "staging_deploy"})
_PLUGIN_MUTATE_CATEGORIES = frozenset(
    {"plugin_update", "plugin_autoupdate", "plugin_quarantine", "plugin_rollback", "plugin_toggle"}
)
_SEO_CATEGORIES = frozenset({"seo_meta", "media_alt", "seo_redirect"})
_I18N_CATEGORIES = frozenset({"i18n_elementor", "i18n_site_strings", "i18n_catalog"})
_SEO_META_ROLLBACK_FIELDS = (
    "meta_title",
    "meta_description",
    "focus_keyphrase",
    "canonical",
    "robots",
    "og_title",
    "og_description",
    "schema_type",
    "slug",
    "title",
    "excerpt",
)
_SEO_PLUGIN_ONLY_FIELDS = frozenset(
    {
        "meta_title",
        "meta_description",
        "focus_keyphrase",
        "canonical",
        "robots",
        "og_title",
        "og_description",
        "schema_type",
    }
)
_SEO_WOO_REST_FIELDS = ("name", "slug", "description", "short_description")
_SEO_WP_REST_FIELDS = ("title", "content", "excerpt", "slug")
_MEDIA_ALT_ROLLBACK_FIELDS = ("alt_text", "title", "caption", "description")
_SKIPPABLE_BATCH_REASONS = frozenset(
    {"AlreadyRolledBack", "WriteNotAccepted", "NoRemoteChangeToRollback"}
)
_IGNORED_DRIFT_FIELDS = frozenset({"id", "readback_error", "write_error"})
_ROLLBACK_ATTEMPT_STATUSES = frozenset(
    {
        "prepared",
        "write_outcome_unknown",
        "rollback_outcome_unknown",
        "rollback_verification_failed",
        "rollback_unverified",
        "write_failed",
    }
)
_PENDING_ROLLBACK_STATUSES = frozenset(
    {"prepared", "rollback_outcome_unknown", "rollback_unverified"}
)
_RECONCILE_SETTLEABLE_ROLLBACK_STATUSES = _PENDING_ROLLBACK_STATUSES | {"rollback_verification_failed"}


def _norm_page_template_rb(val: Any) -> str:
    text = str(val or "").strip()
    return "" if text == "default" else text
_VOLATILE_ROLLBACK_META_KEYS = frozenset(
    {
        "intended_after",
        "verification_status",
        "write_outcome_unknown",
        "write_accepted",
        "reconciled_applied",
        "reconciled_unchanged",
        "reconciled_after_error",
        "manual_review_required",
        "rollback_required",
        "error_class",
        "rollback_status",
        "last_rollback_change_id",
        "rollback_verification",
        "rollback_verification_detail",
        "before_fields_sha256",
    }
)
_NON_INTENDED_AFTER_KEYS = frozenset(
    {
        "id",
        "readback_error",
        "write_error",
        "transport",
        "live_calls",
        "canary_ok",
        "canary_results",
        "url",
        "link",
        "edit_url",
        "change_id",
        "page_css",
        "page_template",
    }
)


def _normalize_product_dict(curr: Any, keys: Any = ()) -> dict[str, Any]:
    if isinstance(curr, dict):
        return curr
    if curr is None:
        return {}
    raw = getattr(curr, "raw", None)
    out = dict(raw) if isinstance(raw, dict) else {}
    for key in set(keys) | {
        "id",
        "name",
        "slug",
        "sku",
        "regular_price",
        "sale_price",
        "price",
        "stock_quantity",
        "stock_status",
        "manage_stock",
        "description",
        "short_description",
    }:
        val = getattr(curr, key, None)
        if val is not None:
            out[key] = val
    return out


def _resolve_rollback_abs(files_root: str, kind: str, slug: str, rel: str) -> str:
    if kind == "mu_plugin" and slug in {"", "_root", "mu-plugins"}:
        return resolve_mu_root_file(files_root, rel)
    return resolve_file(files_root, kind, slug, rel)


def _best_effort_bridge_cache_flush(site: Site | None, bridge_client: Any = None) -> None:
    try:
        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site, bridge_enabled

        bc = bridge_client or (
            bridge_client_for_site(site) if (site is not None and bridge_enabled()) else None
        )
        if bc is not None:
            bc.flush_cache()
    except Exception as exc:
        logger.debug(
            "Best-effort bridge cache flush failed for %s: %s",
            getattr(site, "id", ""),
            type(exc).__name__,
        )


def _deploy_kill_active() -> bool:
    return env_flag("AZOM_WP_DEPLOY_KILL")


def _plugin_mutate_kill_active() -> bool:
    return env_flag("AZOM_WP_PLUGIN_MUTATE_KILL")


def _page_draft_is_rollbackable(snap: dict[str, Any] | None) -> bool:
    """Return True if a ``page_draft`` snapshot can be safely rolled back (update or publish)."""
    if not isinstance(snap, dict) or snap.get("kind") != "entity":
        return False
    before = snap.get("before") if isinstance(snap.get("before"), dict) else {}
    after = snap.get("after") if isinstance(snap.get("after"), dict) else {}
    if not before:
        return False
    existed = before.get("exists") is True or str(before.get("exists")) == "True"
    if existed:
        return any(before.get(k) is not None for k in ("title", "content", "status"))
    was_created = before.get("exists") is False or str(before.get("exists")) == "False"
    if was_created and str(after.get("status") or "").strip().lower() == "publish":
        return True
    return False


def _seo_kill_active() -> bool:
    return env_flag("AZOM_SEO_KILL")


def _i18n_kill_active() -> bool:
    return env_flag("AZOM_WP_I18N_KILL")


def _restore_live_enabled() -> bool:
    return env_flag("AZOM_WP_RESTORE_ENABLED") and not _deploy_kill_active()


class ChangeRollbackService:
    """Preview and execute verified per-change rollbacks from ``ChangeLedger``."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.registry_path = registry_path
        self.ledger = ChangeLedger(data_dir=self.data_dir)

    def _resolve_site(self, site_id: str) -> Site | None:
        try:
            sites = load_sites(self.registry_path, data_dir=self.data_dir)
            return site_by_id(sites, site_id)
        except Exception:
            return None

    def _audit(
        self,
        actor: str,
        *,
        site_id: str,
        change_id: str,
        success: bool,
        details: dict[str, Any],
    ) -> WpOpsResult | None:
        try:
            log_action(
                actor=actor,
                action="wp_ops_change_rollback",
                target="wp_changes",
                target_id=f"{site_id}:{change_id}",
                success=success,
                details=details,
            )
            return None
        except Exception:
            return fail_result(
                "AuditUnavailable",
                "Auditloggen kunde inte skrivas; återställning avbröts.",
                executed=False,
            )

    def _reconcile_uncertain_for_rollback(
        self,
        record: dict[str, Any],
        snap: dict[str, Any],
        *,
        site: Site | None,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        persist: bool = True,
        outcome: dict[str, Any] | None = None,
    ) -> str:
        """Reconcile ``prepared`` / ``write_outcome_unknown`` rows before rollback evaluation.

        With ``persist=False`` (read-only preview) the classification is computed from a remote
        read but NEVER written to Change Vault; the would-be finalization is returned via ``outcome``.
        Persisting is reserved for callers holding the site mutation lock with write permission.
        """

        def finalize(_site_id: str, _cid: str, **kwargs: Any) -> None:
            if outcome is not None:
                outcome.update(kwargs)
                outcome["persisted"] = bool(persist)
            if persist:
                self.ledger.finalize_change(_site_id, _cid, **kwargs)

        cat = str(record.get("category") or "")
        meta = dict(record.get("metadata") or {})
        domain = meta.get("domain") or None
        status_now = str(record.get("status") or "").strip().lower()
        fallback_reason = (
            "PreparedStateUnverified" if status_now == "prepared" else "WriteOutcomeUnknown"
        )
        if not isinstance(snap, dict) or snap.get("kind") != "entity":
            return fallback_reason

        before = dict(snap.get("before") or {})
        after = dict(snap.get("after") or {})
        field_keys = [
            str(k)
            for k in (
                meta.get("fields")
                or [
                    k
                    for k in before
                    if k not in {"id", "exists", "before_sha256", "page_template", "slug"}
                ]
            )
            if str(k)
        ]
        if cat in {"page_draft", "staging_page_deploy"} and not field_keys:
            field_keys = [k for k in ("title", "content", "status") if k in before or k in after]
        if cat == "plugin_toggle" and not field_keys:
            field_keys = ["status"]

        intended_raw = meta.get("intended_after")
        if isinstance(intended_raw, dict) and intended_raw:
            intended_after = dict(intended_raw)
        else:
            intended_after = {
                k: v for k, v in after.items() if k not in _NON_INTENDED_AFTER_KEYS and v is not None
            }
        before_subset = {k: before[k] for k in field_keys if k in before}

        site_id = str(record.get("site_id") or "")
        cid = str(record.get("change_id") or "")

        if cat in {"product", "staging_product_deploy"}:
            if woo_client is None and not should_auto_bind_entity_drift_client("woo"):
                return fallback_reason
            try:
                woo = woo_client or self._woo_client(site, domain=domain, use_mock=is_mock_mode())
                pid = str(meta.get("product_id") or str(record.get("target_ref") or "").split(":")[-1])
                curr = _normalize_product_dict(woo.get_product(pid), set(before_subset) | set(intended_after))
            except Exception:
                return fallback_reason
            if not curr:
                return fallback_reason
            if before_subset and not verify_product_fields(before_subset, curr):
                finalize(
                    site_id,
                    cid,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={
                        "write_accepted": False,
                        "reconciled_unchanged": True,
                        "write_outcome_unknown": False,
                    },
                )
                return "NoRemoteChangeToRollback"
            if intended_after and not verify_product_fields(intended_after, curr):
                observed_after = {"id": pid, **{k: curr.get(k) for k in intended_after if k in curr}}
                finalize(
                    site_id,
                    cid,
                    status="applied",
                    after_data=observed_after,
                    verification_status="verified",
                    metadata_updates={
                        "write_accepted": True,
                        "reconciled_applied": True,
                        "write_outcome_unknown": False,
                        "manual_review_required": False,
                        "rollback_required": False,
                        "error_class": "",
                    },
                )
                return ""
            return fallback_reason

        if cat in {"seo_meta", "media_alt", "seo_redirect"}:
            reconcile_snap = dict(snap)
            if not after and isinstance(intended_after, dict) and intended_after:
                reconcile_snap["after"] = dict(intended_after)
            clients = self._readback_clients(
                record,
                site,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
            )
            if reconcile_snap.get("after"):
                after_status, _ = readback_matches(
                    record,
                    reconcile_snap,
                    side="after",
                    clients=clients,
                )
                if after_status == MATCH:
                    finalize(
                        site_id,
                        cid,
                        status="applied",
                        after_data=dict(reconcile_snap["after"]),
                        verification_status="verified",
                        metadata_updates={
                            "write_accepted": True,
                            "reconciled_applied": True,
                            "write_outcome_unknown": False,
                            "manual_review_required": False,
                            "rollback_required": False,
                            "error_class": "",
                        },
                    )
                    return ""
            if reconcile_snap.get("before"):
                before_status, _ = readback_matches(
                    record,
                    reconcile_snap,
                    side="before",
                    clients=clients,
                )
                if before_status == MATCH:
                    finalize(
                        site_id,
                        cid,
                        status="write_failed",
                        verification_status="write_failed",
                        metadata_updates={
                            "write_accepted": False,
                            "reconciled_unchanged": True,
                            "write_outcome_unknown": False,
                        },
                    )
                    return "NoRemoteChangeToRollback"
            return fallback_reason

        wp_kind = (
            "page"
            if cat in {"page", "staging_page_deploy", "page_draft"}
            else ("post" if cat == "post" else ("settings" if cat == "settings" else ("plugin_status" if cat == "plugin_toggle" else "")))
        )
        if not wp_kind:
            return fallback_reason

        iid = str(meta.get("item_id") or str(record.get("target_ref") or "").split(":")[-1])
        curr_wp: Any = None
        if cat in {"staging_page_deploy", "page_draft"} and record.get("transport") == "bridge" and wp_client is None:
            from ecom_ops.integrations.wp.bridge_client import (
                bridge_client_for_site,
                bridge_enabled,
            )

            bc = bridge_client or (
                bridge_client_for_site(site)
                if (site is not None and (is_mock_mode() or bridge_enabled()))
                else None
            )
            if bc is None or not hasattr(getattr(bc, "transport", None), "pages_store"):
                return fallback_reason
            pages_store = bc.transport.pages_store
            curr_row = pages_store.get(int(iid)) if iid.isdigit() else None
            if before.get("exists") is False and curr_row is None:
                finalize(
                    site_id,
                    cid,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={
                        "write_accepted": False,
                        "reconciled_unchanged": True,
                        "write_outcome_unknown": False,
                    },
                )
                return "NoRemoteChangeToRollback"
            if curr_row is None:
                return fallback_reason
            curr_wp = curr_row
        else:
            if wp_client is None and not should_auto_bind_entity_drift_client("wp"):
                return fallback_reason
            try:
                wp = wp_client or self._wp_client(site, domain=domain, use_mock=is_mock_mode())
                if wp_kind == "page":
                    if not hasattr(wp, "get_page"):
                        return fallback_reason
                    try:
                        curr_wp = wp.get_page(iid, context="edit")
                    except TypeError:
                        curr_wp = wp.get_page(iid)
                elif wp_kind == "post":
                    if not hasattr(wp, "get_post"):
                        return fallback_reason
                    try:
                        curr_wp = wp.get_post(iid, context="edit")
                    except TypeError:
                        curr_wp = wp.get_post(iid)
                elif wp_kind == "settings":
                    curr_wp = wp.get_settings()
                elif wp_kind == "plugin_status":
                    curr_wp = wp.list_plugins()
            except Exception:
                return fallback_reason
            if before.get("exists") is False and wp_kind == "page" and curr_wp is None:
                finalize(
                    site_id,
                    cid,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={
                        "write_accepted": False,
                        "reconciled_unchanged": True,
                        "write_outcome_unknown": False,
                    },
                )
                return "NoRemoteChangeToRollback"
            if curr_wp is None:
                return fallback_reason

        plugin_id = str(meta.get("plugin_id") or str(record.get("target_ref") or "").split(":")[-1])
        if before_subset and verify_independent_wp_readback(
            before_subset, curr_wp, kind=wp_kind, plugin_id=plugin_id
        ).verified:
            finalize(
                site_id,
                cid,
                status="write_failed",
                verification_status="write_failed",
                metadata_updates={
                    "write_accepted": False,
                    "reconciled_unchanged": True,
                    "write_outcome_unknown": False,
                },
            )
            return "NoRemoteChangeToRollback"
        if intended_after and verify_independent_wp_readback(
            intended_after, curr_wp, kind=wp_kind, plugin_id=plugin_id
        ).verified:
            if wp_kind in {"page", "post"}:
                obs_snap, _ = extract_wp_item_snapshot_fields(curr_wp)
                observed_after: dict[str, Any] = {"id": int(iid) if iid.isdigit() else iid, **obs_snap}
                if isinstance(curr_wp, dict) and curr_wp.get("slug"):
                    observed_after["slug"] = str(curr_wp["slug"])
            elif wp_kind == "plugin_status" and isinstance(curr_wp, list):
                observed_after = {"plugin": plugin_id, "status": str(intended_after.get("status") or "")}
            elif isinstance(curr_wp, dict):
                observed_after = dict(curr_wp)
            else:
                observed_after = dict(intended_after)
            finalize(
                site_id,
                cid,
                status="applied",
                after_data=observed_after,
                verification_status="verified",
                metadata_updates={
                    "write_accepted": True,
                    "reconciled_applied": True,
                    "write_outcome_unknown": False,
                    "manual_review_required": False,
                    "rollback_required": False,
                    "error_class": "",
                },
            )
            return ""
        return fallback_reason

    def _evaluate_rollback_eligibility(
        self,
        record: dict[str, Any],
        *,
        actor_obj: Any,
        allow_drift_override: bool = False,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        persist_reconciliation: bool = False,
        deploy_transport: Any = None,
    ) -> dict[str, Any]:
        """Single source of truth for preview, locked single rollback, and batch rollback.

        ``persist_reconciliation`` must only be True for callers holding the site mutation lock
        with restore/admin permission. Preview paths evaluate read-only and never mutate Change Vault.
        """
        site_id = str(record.get("site_id") or "")
        change_id = str(record.get("change_id") or "")
        verify = self.ledger.verify_snapshot(site_id, change_id)
        can_see_diff = bool(
            actor_obj.has(Permission.WP_OPS_ADMIN) and actor_obj.has(Permission.CODE_EDIT)
        )
        drift_detected = False
        drift_note = ""
        drift_status = "no_drift"
        current_state_unavailable = False
        block_reason = ""
        block_message = ""

        seo_kill = record["category"] in _SEO_CATEGORIES and _seo_kill_active()
        i18n_kill = record["category"] in _I18N_CATEGORIES and _i18n_kill_active()
        plugin_kill = record["category"] in _PLUGIN_MUTATE_CATEGORIES and _plugin_mutate_kill_active()
        rec_meta = dict(record.get("metadata") or {})
        non_reversible_plugin_rb = (
            record["category"] == "plugin_rollback"
            and rec_meta.get("recovery_action") != "deactivate"
        )
        snap_for_eval: dict[str, Any] | None = None
        if verify.get("verified"):
            try:
                snap_for_eval = self.ledger.snapshots.read_snapshot(site_id, change_id)
            except Exception:
                snap_for_eval = None

        page_draft_manual_trash = (
            record["category"] == "page_draft"
            and not _page_draft_is_rollbackable(snap_for_eval)
        )
        if not verify.get("verified"):
            block_reason = str(verify.get("error_class") or "SnapshotCorrupted")
            block_message = "Snapshotets integritet kunde inte verifieras."
        elif record.get("status") == "rolled_back" or record.get("rolled_back_by"):
            block_reason = "AlreadyRolledBack"
            block_message = f"Ändring {change_id} är redan återställd."
        elif _deploy_kill_active():
            block_reason = "DeployKillSwitchActive"
            block_message = "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt."
        elif plugin_kill:
            block_reason = "PluginMutateKillSwitchActive"
            block_message = "Nödstopp för plugin-ändringar (AZOM_WP_PLUGIN_MUTATE_KILL) är aktivt."
        elif seo_kill:
            block_reason = "SeoKillSwitchActive"
            block_message = "Nödstopp för SEO-ändringar (AZOM_SEO_KILL) är aktivt."
        elif i18n_kill:
            block_reason = "I18nKillSwitchActive"
            block_message = "Nödstopp för i18n-ändringar (AZOM_WP_I18N_KILL) är aktivt."
        elif not is_mock_mode() and not _restore_live_enabled():
            block_reason = "RestoreGateDisabled"
            block_message = (
                "Live-återställning är avstängd (sätt AZOM_WP_RESTORE_ENABLED=1 i processmiljön)."
            )
        elif record["category"] in {"cache_flush", "maintenance"} or non_reversible_plugin_rb:
            block_reason = "NonReversibleOperation"
            block_message = f"Kategorin '{record['category']}' kan inte återställas automatiskt."
        elif page_draft_manual_trash:
            block_reason = "DraftManualTrash"
            block_message = "Nyskapat sidutkast måste papperskorgas manuellt."

        status_lower = str(record.get("status") or "").strip().lower()
        reconciliation: dict[str, Any] = {}
        if not block_reason and rec_meta.get("rollback_of") and status_lower in _ROLLBACK_ATTEMPT_STATUSES:
            block_reason = "RollbackAttemptRecord"
            block_message = (
                "Posten är ett återställningsförsök med ofullständigt utfall — stäm av originaländringen "
                f"{rec_meta.get('rollback_of')} i stället."
            )

        if not block_reason and verify.get("verified"):
            child_reason, child_message = self._resolve_pending_rollback_attempts(
                record,
                snap_for_eval or {},
                persist=persist_reconciliation,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
                deploy_transport=deploy_transport,
            )
            if child_reason:
                block_reason = child_reason
                block_message = child_message
                if child_reason == "AlreadyRolledBack":
                    refreshed_rb = self.ledger.get_change(site_id, change_id)
                    if refreshed_rb is not None:
                        record = refreshed_rb

        not_accepted_write = status_lower == "write_failed" and not bool(rec_meta.get("write_accepted"))
        if not block_reason and not_accepted_write:
            block_reason = "WriteNotAccepted"
            block_message = "Skrivningen avvisades innan den utfördes — ingen fjärrändring att återställa."

        if not block_reason and (
            status_lower in {"write_outcome_unknown", "prepared"}
            or bool(rec_meta.get("write_outcome_unknown"))
        ):
            site_obj = self._resolve_site(site_id)
            rec_reason = self._reconcile_uncertain_for_rollback(
                record,
                snap_for_eval or {},
                site=site_obj,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
                persist=persist_reconciliation,
                outcome=reconciliation,
            )
            if rec_reason:
                block_reason = rec_reason
                if rec_reason == "NoRemoteChangeToRollback":
                    block_message = "Avstämning bekräftade att ursprungligt värde aldrig skrevs över."
                elif rec_reason == "PreparedStateUnverified":
                    block_message = "Påbörjad WAL-post ('prepared') kunde inte bekräftas mot målsystemet."
                else:
                    block_message = (
                        "Skrivresultatet är okänt (write_outcome_unknown) och målsystemet kunde inte stämmas av."
                    )
            elif persist_reconciliation:
                refreshed = self.ledger.get_change(site_id, change_id)
                if refreshed is not None:
                    record = refreshed
                try:
                    snap_for_eval = self.ledger.snapshots.read_snapshot(site_id, change_id)
                except Exception:
                    snap_for_eval = snap_for_eval
            else:
                # Read-only preview: evaluate against the observed state without persisting it.
                record = {**record, "status": str(reconciliation.get("status") or "applied")}
                observed_after = reconciliation.get("after_data")
                if isinstance(snap_for_eval, dict) and isinstance(observed_after, dict):
                    snap_for_eval = {**snap_for_eval, "after": dict(observed_after)}

        if not block_reason and verify.get("verified"):
            snap = snap_for_eval or self.ledger.snapshots.read_snapshot(site_id, change_id)
            drift_detected, drift_note, current_state_unavailable, drift_status = (
                self._inspect_drift_state(
                    record,
                    snap,
                    woo_client=woo_client,
                    wp_client=wp_client,
                    bridge_client=bridge_client,
                )
            )
            is_prod = str(record.get("environment") or "").strip().lower() == "production"
            if current_state_unavailable:
                block_reason = "CurrentStateUnavailable"
                block_message = (
                    drift_note
                    or "Kunde inte läsa nuvarande läge på sajten för säkerhetskontroll före återställning."
                )
            elif drift_detected and not allow_drift_override:
                block_reason = "PostChangeDriftDetected"
                block_message = (
                    drift_note
                    or f"Ändringen {change_id} har skrivits över efter snapshot — kräver uttryckligt drift-override av Oscar."
                )
            elif drift_status == "drift_unknown" and is_prod and not allow_drift_override:
                block_reason = "DriftCheckUnknown"
                block_message = (
                    drift_note
                    or f"Driftkontroll mot produktion ({change_id}) kunde inte bekräftas — kräver aktiv läsning eller uttryckligt drift-override av Oscar."
                )

        return {
            "record": record,
            "verify": verify,
            "snap": snap_for_eval,
            "can_see_diff": can_see_diff,
            "drift_detected": drift_detected,
            "drift_note": drift_note,
            "drift_status": drift_status,
            "current_state_unavailable": current_state_unavailable,
            "can_rollback": block_reason == "",
            "block_reason": block_reason,
            "block_message": block_message,
            "reconciliation_pending": bool(reconciliation) and not bool(reconciliation.get("persisted")),
            "reconciliation_status": str(reconciliation.get("status") or ""),
        }

    def preview_rollback(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        allow_drift_override: bool = False,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        _persist_reconciliation: bool = False,
    ) -> dict[str, Any]:
        """Return snapshot verification, reverse diff, drift check, and rollback readiness.

        Read-only: never mutates Change Vault (``_persist_reconciliation`` is internal and only
        honoured for restore/admin actors from callers that already hold the site mutation lock).
        """
        try:
            actor_obj = resolve_actor(actor)
            require_permission(actor_obj, Permission.WP_OPS_READ)
        except AccessDenied as exc:
            return {"ok": False, "error_class": "AccessDenied", "message": str(exc)}
        persist = bool(
            _persist_reconciliation
            and actor_obj.has(Permission.WP_OPS_ADMIN)
            and actor_obj.has(Permission.WP_OPS_RESTORE)
        )

        if not valid_change_id(change_id):
            return {"ok": False, "error_class": "UnknownChange", "message": "Ogiltigt ändrings-id."}

        record = self.ledger.get_change(site_id, change_id)
        if record is None:
            return {"ok": False, "error_class": "UnknownChange", "message": "Ändringen hittades inte."}

        elig = self._evaluate_rollback_eligibility(
            record,
            actor_obj=actor_obj,
            allow_drift_override=allow_drift_override,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            persist_reconciliation=persist,
        )
        eval_record = elig["record"]
        can_see_diff = bool(elig["can_see_diff"])
        diff_info = (
            self.ledger.read_snapshot_diff(site_id, change_id)
            if can_see_diff
            else {"ok": True, "kind": "redacted", "diff": "", "fields": []}
        )

        return {
            "ok": True,
            "change": eval_record,
            "verified": bool(elig["verify"].get("verified")),
            "verify": elig["verify"],
            "diff": diff_info,
            "drift_detected": bool(elig["drift_detected"]),
            "drift_note": str(elig["drift_note"] or ""),
            "drift_status": str(elig.get("drift_status") or "no_drift"),
            "current_state_unavailable": bool(elig["current_state_unavailable"]),
            "can_rollback": bool(elig["can_rollback"]),
            "block_reason": str(elig["block_reason"] or ""),
            "block_message": str(elig["block_message"] or ""),
            "can_see_diff": can_see_diff,
            "drift_override_applied": bool(
                allow_drift_override and (elig["drift_detected"] or elig.get("drift_status") == "drift_unknown")
            ),
            "reconciliation_pending": bool(elig.get("reconciliation_pending")),
            "reconciliation_status": str(elig.get("reconciliation_status") or ""),
        }

    def inspect_write_outcome(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
    ) -> dict[str, Any]:
        """Read-only classification of an uncertain write or interrupted rollback (no persistence)."""
        try:
            actor_obj = resolve_actor(actor)
            require_permission(actor_obj, Permission.WP_OPS_READ)
        except AccessDenied as exc:
            return {"ok": False, "error_class": "AccessDenied", "message": str(exc)}
        if not valid_change_id(change_id):
            return {"ok": False, "error_class": "UnknownChange", "message": "Ogiltigt ändrings-id."}
        record = self.ledger.get_change(site_id, change_id)
        if record is None:
            return {"ok": False, "error_class": "UnknownChange", "message": "Ändringen hittades inte."}
        target = self._reconcile_target_record(record)
        status_now = str(target.get("status") or "").strip().lower()
        try:
            snap = self.ledger.snapshots.read_snapshot(target["site_id"], target["change_id"])
        except Exception:
            snap = {}
        outcome: dict[str, Any] = {}
        classification = "settled"
        if status_now in {"prepared", "write_outcome_unknown"}:
            reason = self._reconcile_uncertain_for_rollback(
                target,
                snap,
                site=self._resolve_site(str(target["site_id"])),
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
                persist=False,
                outcome=outcome,
            )
            classification = (
                "applied" if not reason else ("not_applied" if reason == "NoRemoteChangeToRollback" else "unknown")
            )
        else:
            pending_reason, pending_msg = self._resolve_pending_rollback_attempts(
                target,
                snap,
                persist=False,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
            )
            if pending_reason == "RollbackOutcomeUnknown":
                classification = "rollback_pending"
                outcome["status"] = "rollback_outcome_unknown"
                outcome["message"] = pending_msg
            elif pending_reason == "RollbackUnverified":
                classification = "rollback_unverified"
                outcome["status"] = "rollback_unverified"
                outcome["message"] = pending_msg
            elif pending_reason:
                outcome["message"] = pending_msg
        return {
            "ok": True,
            "change_id": str(target["change_id"]),
            "site_id": str(target["site_id"]),
            "status": status_now,
            "classification": classification,
            "would_be_status": str(outcome.get("status") or ""),
            "persisted": False,
            "message": str(outcome.get("message") or ""),
        }

    def reconcile_write_outcome(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        manual_resolution: str = "",
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
    ) -> dict[str, Any]:
        """Persist the reconciled outcome of an uncertain write or interrupted rollback.

        Requires ``WP_OPS_ADMIN`` and runs under the same site mutation lock as writers, so it
        can never race an in-flight write. ``manual_resolution`` (``applied`` / ``not_applied`` /
        ``rolled_back``) is an audited Oscar-only override for targets without a readback path.
        """
        try:
            actor_obj = resolve_actor(actor)
            require_permission(actor_obj, Permission.WP_OPS_ADMIN)
            if manual_resolution:
                require_permission(actor_obj, Permission.WP_OPS_RESTORE)
        except AccessDenied as exc:
            return {"ok": False, "error_class": "AccessDenied", "message": str(exc)}
        manual = str(manual_resolution or "").strip().lower()
        if manual == "write_failed":
            manual = "not_applied"
        if manual and manual not in {"applied", "not_applied", "rolled_back"}:
            return {"ok": False, "error_class": "InvalidResolution", "message": "Ogiltig manuell avstämning."}
        if not valid_change_id(change_id):
            return {"ok": False, "error_class": "UnknownChange", "message": "Ogiltigt ändrings-id."}
        initial = self.ledger.get_change(site_id, change_id)
        if initial is None:
            return {"ok": False, "error_class": "UnknownChange", "message": "Ändringen hittades inte."}
        resolved_site_id = str(initial["site_id"])
        stack = ExitStack()
        try:
            stack.enter_context(
                hold_mutation_locks(
                    f"site:{resolved_site_id}",
                    timeout=60.0,
                    lock_dir=self.data_dir / "locks",
                )
            )
            stack.enter_context(hold_site(resolved_site_id))
        except LockTimeout as exc:
            stack.close()
            return {
                "ok": False,
                "error_class": "LockTimeout",
                "error_kind": exc.error_class,
                "message": exc.message,
            }
        except Exception:
            stack.close()
            raise
        with stack:
            record = self.ledger.get_change(resolved_site_id, change_id) or initial
            target = self._reconcile_target_record(record)
            tsite = str(target["site_id"])
            tcid = str(target["change_id"])
            previous_status = str(target.get("status") or "").strip().lower()
            try:
                snap = self.ledger.snapshots.read_snapshot(tsite, tcid)
            except Exception:
                snap = {}
            classification = "settled"
            message = ""
            if previous_status in {"prepared", "write_outcome_unknown"}:
                if manual in {"applied", "not_applied"}:
                    self.ledger.finalize_change(
                        tsite,
                        tcid,
                        status="applied" if manual == "applied" else "write_failed",
                        verification_status="manual",
                        metadata_updates={
                            "write_accepted": manual == "applied",
                            "write_outcome_unknown": False,
                            "manual_resolution": manual,
                            "manual_resolution_by": actor_obj.name,
                        },
                    )
                    classification = manual
                else:
                    reason = self._reconcile_uncertain_for_rollback(
                        target,
                        snap,
                        site=self._resolve_site(tsite),
                        woo_client=woo_client,
                        wp_client=wp_client,
                        bridge_client=bridge_client,
                        persist=True,
                    )
                    classification = (
                        "applied"
                        if not reason
                        else ("not_applied" if reason == "NoRemoteChangeToRollback" else "unknown")
                    )
            else:
                attempts = self.ledger.find_rollback_attempts(tsite, tcid)
                latest = attempts[0] if attempts else None
                pending = bool(
                    latest is not None
                    and str(latest.get("status") or "").strip().lower()
                    in _RECONCILE_SETTLEABLE_ROLLBACK_STATUSES
                )
                if pending and manual in {"rolled_back", "not_applied"} and latest is not None:
                    lid = str(latest["change_id"])
                    if manual == "rolled_back":
                        self.ledger.finalize_change(
                            tsite,
                            lid,
                            status="applied",
                            verification_status="manual",
                            metadata_updates={
                                "rollback_verification": "manual",
                                "reconciliation_pending": False,
                                "manual_review_required": False,
                                "manual_resolution_by": actor_obj.name,
                            },
                        )
                        self.ledger.finalize_change(
                            tsite,
                            tcid,
                            status=str(target.get("status") or "applied"),
                            metadata_updates={
                                "rollback_status": "rolled_back",
                                "last_rollback_change_id": lid,
                                "rollback_verification": "manual",
                                "reconciliation_pending": False,
                                "manual_review_required": False,
                                "manual_resolution_by": actor_obj.name,
                            },
                        )
                        self.ledger.mark_rolled_back(tsite, tcid, rollback_change_id=lid)
                        message = f"Återställning {lid} bekräftades manuellt som genomförd."
                    else:
                        self.ledger.finalize_change(
                            tsite,
                            lid,
                            status="write_failed",
                            verification_status="manual",
                            metadata_updates={
                                "write_accepted": False,
                                "rollback_verification": "manual",
                                "reconciliation_pending": False,
                                "manual_review_required": False,
                                "manual_resolution_by": actor_obj.name,
                            },
                        )
                        self.ledger.finalize_change(
                            tsite,
                            tcid,
                            status=str(target.get("status") or "applied"),
                            metadata_updates={
                                "rollback_status": "",
                                "rollback_verification": "not_applied",
                                "reconciliation_pending": False,
                                "manual_review_required": False,
                                "manual_resolution_by": actor_obj.name,
                            },
                        )
                        message = f"Återställningsförsök {lid} markerades manuellt som ej utfört."
                    classification = manual
                elif pending:
                    reason, message = self._resolve_pending_rollback_attempts(
                        target,
                        snap,
                        persist=True,
                        woo_client=woo_client,
                        wp_client=wp_client,
                        bridge_client=bridge_client,
                        deploy_transport=deploy_transport,
                    )
                    classification = (
                        "rolled_back"
                        if reason == "AlreadyRolledBack"
                        else (
                            "rollback_unverified"
                            if reason == "RollbackUnverified"
                            else ("rollback_unknown" if reason == "RollbackOutcomeUnknown" else "rollback_not_applied")
                        )
                    )
            refreshed = self.ledger.get_change(tsite, tcid) or target
        try:
            log_action(
                actor=actor_obj.name,
                action="wp_ops_reconcile_write",
                target="wp_changes",
                target_id=f"{tsite}:{tcid}",
                success=classification not in {"unknown", "rollback_unknown", "rollback_unverified"},
                details={
                    "previous_status": previous_status,
                    "status": refreshed.get("status"),
                    "classification": classification,
                    "manual_resolution": manual,
                },
            )
        except Exception:
            logger.warning("Reconcile audit write failed for %s", tcid)
        return {
            "ok": classification not in {"unknown", "rollback_unknown", "rollback_unverified"},
            "error_class": (
                "WriteOutcomeUnknown"
                if classification == "unknown"
                else (
                    "RollbackUnverified"
                    if classification == "rollback_unverified"
                    else ("RollbackOutcomeUnknown" if classification == "rollback_unknown" else None)
                )
            ),
            "change_id": tcid,
            "site_id": tsite,
            "previous_status": previous_status,
            "status": str(refreshed.get("status") or ""),
            "classification": classification,
            "persisted": True,
            "message": message,
        }

    def _reconcile_target_record(self, record: dict[str, Any]) -> dict[str, Any]:
        """Redirect a rollback-attempt row to its original change (reconciliation is per original)."""
        meta = dict(record.get("metadata") or {})
        orig_id = str(meta.get("rollback_of") or "")
        if orig_id and valid_change_id(orig_id):
            orig = self.ledger.get_change(str(record.get("site_id") or ""), orig_id)
            if orig is not None:
                return orig
        return record

    def execute_rollback(
        self,
        site_id: str,
        change_id: str,
        *,
        actor: str,
        expected_before_sha256: str,
        dry_run: bool = False,
        allow_drift_override: bool = False,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
    ) -> WpOpsResult:
        """Execute a verified, hash-pinned rollback and record a linked audit/ledger entry."""
        if _deploy_kill_active():
            return fail_result(
                "DeployKillSwitchActive",
                "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                executed=False,
            )
        try:
            actor_obj = resolve_actor(actor)
            require_permission(actor_obj, Permission.WP_OPS_RESTORE)
            require_permission(actor_obj, Permission.WP_OPS_ADMIN)
        except AccessDenied as exc:
            return fail_result("AccessDenied", str(exc), executed=False)

        if not valid_change_id(change_id):
            return fail_result("UnknownChange", "Ogiltigt ändrings-id.", executed=False)

        initial_record = self.ledger.get_change(site_id, change_id)
        if initial_record is None:
            return fail_result("UnknownChange", "Ändringen hittades inte.", executed=False)

        resolved_site_id = str(initial_record["site_id"])
        try:
            with (
                hold_mutation_locks(
                    f"site:{resolved_site_id}",
                    timeout=60.0,
                    lock_dir=self.data_dir / "locks",
                ),
                hold_site(resolved_site_id),
            ):
                return self._execute_rollback_locked(
                    resolved_site_id,
                    change_id,
                    actor_obj=actor_obj,
                    expected_before_sha256=expected_before_sha256,
                    dry_run=dry_run,
                    allow_drift_override=allow_drift_override,
                    woo_client=woo_client,
                    wp_client=wp_client,
                    bridge_client=bridge_client,
                    deploy_transport=deploy_transport,
                )
        except LockTimeout as exc:
            return fail_result(
                "LockTimeout",
                exc.message,
                executed=False,
                error_kind=exc.error_class,
            )

    def _execute_rollback_locked(
        self,
        resolved_site_id: str,
        change_id: str,
        *,
        actor_obj: Any,
        expected_before_sha256: str,
        dry_run: bool = False,
        allow_drift_override: bool = False,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> WpOpsResult:
        record = self.ledger.get_change(resolved_site_id, change_id)
        if record is None:
            return fail_result("UnknownChange", "Ändringen hittades inte.", executed=False)

        if record["category"] in _FILE_CATEGORIES:
            try:
                require_permission(actor_obj, Permission.CODE_EDIT)
            except AccessDenied as exc:
                return fail_result("AccessDenied", str(exc), executed=False)

        if str(expected_before_sha256 or "").strip() != str(record["before_sha256"]):
            return fail_result(
                "DigestMismatch",
                "Låst before_sha256 matchar inte ändringens snapshot.",
                executed=False,
            )

        elig = self._evaluate_rollback_eligibility(
            record,
            actor_obj=actor_obj,
            allow_drift_override=allow_drift_override,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            persist_reconciliation=True,
            deploy_transport=deploy_transport,
        )
        eval_record = elig["record"]
        if not elig["can_rollback"]:
            reason = str(elig["block_reason"] or "RollbackBlocked")
            self._audit(
                actor_obj.name,
                site_id=eval_record["site_id"],
                change_id=change_id,
                success=False,
                details={
                    "error_class": reason,
                    "executed": False,
                    "drift_detected": bool(elig["drift_detected"]),
                },
            )
            return fail_result(
                reason,
                str(elig["block_message"] or elig["drift_note"] or f"Återställning blockerad ({reason})."),
                executed=False,
                live_calls=False if reason == "RestoreGateDisabled" else None,
                drift_detected=bool(elig["drift_detected"]),
                drift_note=str(elig["drift_note"] or ""),
                drift_status=str(elig.get("drift_status") or "no_drift"),
            )

        snap = elig["snap"] or self.ledger.snapshots.read_snapshot(eval_record["site_id"], change_id)
        drift_override = bool(
            allow_drift_override and (elig["drift_detected"] or elig.get("drift_status") == "drift_unknown")
        )
        if dry_run:
            return ok_result(
                "Torrkörning: snapshot verifierat och klart för återställning.",
                change_id=change_id,
                site_id=eval_record["site_id"],
                category=eval_record["category"],
                dry_run=True,
                executed=False,
                before_sha256=eval_record["before_sha256"],
                drift_detected=bool(elig["drift_detected"]),
                drift_note=str(elig["drift_note"] or ""),
                drift_status=str(elig.get("drift_status") or "no_drift"),
                drift_override=drift_override,
            )

        site = self._resolve_site(eval_record["site_id"])
        attempt = self._record_rollback_attempt(
            eval_record,
            snap,
            actor_obj=actor_obj,
            drift_override=drift_override,
            extra_metadata=extra_metadata,
        )
        attempt_id = str(attempt["change_id"])
        used: dict[str, Any] = {}
        apply_exc: Exception | None = None
        outcome: dict[str, Any] = {}
        try:
            outcome = self._apply_reverse(
                eval_record,
                snap,
                site=site,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
                deploy_transport=deploy_transport,
                used=used,
                attempt_id=attempt_id,
            )
        except Exception as exc:
            apply_exc = exc

        clients = self._readback_clients(
            eval_record,
            site,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            deploy_transport=deploy_transport,
            used=used,
        )
        files_root = str(getattr(site, "files_root", "") or "")

        def _read_before() -> tuple[str, str]:
            return readback_matches(eval_record, snap, side="before", clients=clients, files_root=files_root)

        transport_used = str(outcome.get("transport") or eval_record["transport"])
        live_calls = bool(outcome.get("live_calls")) if outcome else (not is_mock_mode())
        reconciled_after_error = ""
        if apply_exc is not None:
            definitive = is_definitive_write_rejection(apply_exc)
            if definitive:
                self.ledger.finalize_change(
                    eval_record["site_id"],
                    attempt_id,
                    status="write_failed",
                    verification_status="write_failed",
                    metadata_updates={
                        "write_accepted": False,
                        "error_class": type(apply_exc).__name__,
                        "rollback_verification": "not_applied",
                    },
                )
                self._audit(
                    actor_obj.name,
                    site_id=eval_record["site_id"],
                    change_id=change_id,
                    success=False,
                    details={
                        "error_class": "RollbackFailed",
                        "category": eval_record["category"],
                        "reason": redact_secret_text(str(apply_exc))[:160],
                        "rollback_attempt_id": attempt_id,
                    },
                )
                return fail_result(
                    "RollbackFailed",
                    f"Återställning misslyckades: {redact_secret_text(str(apply_exc))[:160]}",
                    executed=False,
                    rollback_attempt_id=attempt_id,
                )
            last, accepted, _reads = poll_readback(
                _read_before,
                accept=lambda res: isinstance(res, tuple) and res[0] == MATCH,
            )
            state, detail = last if isinstance(last, tuple) else (UNAVAILABLE, "")
            if not accepted:
                status_out = "rollback_outcome_unknown"
                return self._finish_unverified_rollback(
                    eval_record,
                    attempt_id,
                    actor_obj=actor_obj,
                    status=status_out,
                    detail=(
                        f"Återställningen avbröts ({type(apply_exc).__name__}) och resultatet kunde inte bekräftas. "
                        + (detail or "")
                    ).strip(),
                    transport=transport_used,
                    live_calls=live_calls,
                )
            reconciled_after_error = type(apply_exc).__name__
        else:
            last, _accepted, _reads = poll_readback(
                _read_before,
                accept=lambda res: isinstance(res, tuple) and res[0] in {MATCH, NOT_SUPPORTED},
            )
            state, detail = last if isinstance(last, tuple) else (UNAVAILABLE, "")
            if state == MISMATCH:
                return self._finish_unverified_rollback(
                    eval_record,
                    attempt_id,
                    actor_obj=actor_obj,
                    status="rollback_verification_failed",
                    detail=detail or "Återläsning efter återställning matchar inte ursprungsvärdet.",
                    transport=transport_used,
                    live_calls=live_calls,
                )
            if state == NOT_SUPPORTED:
                return self._finish_unverified_rollback(
                    eval_record,
                    attempt_id,
                    actor_obj=actor_obj,
                    status="rollback_unverified",
                    detail=detail
                    or f"Kategorin '{eval_record['category']}' saknar oberoende återläsning efter återställning.",
                    transport=transport_used,
                    live_calls=live_calls,
                )
            if state != MATCH:
                return self._finish_unverified_rollback(
                    eval_record,
                    attempt_id,
                    actor_obj=actor_obj,
                    status="rollback_outcome_unknown",
                    detail=detail or "Målsystemet kunde inte läsas efter återställningen.",
                    transport=transport_used,
                    live_calls=live_calls,
                )

        verification = "verified"
        attempt_meta: dict[str, Any] = {
            "write_accepted": True,
            "rollback_verification": verification,
            "rollback_verification_detail": "",
            "rollback_transport": transport_used,
        }
        if reconciled_after_error:
            attempt_meta["reconciled_after_error"] = reconciled_after_error
        self.ledger.finalize_change(
            eval_record["site_id"],
            attempt_id,
            status="applied",
            verification_status=verification,
            metadata_updates=attempt_meta,
        )
        self.ledger.finalize_change(
            eval_record["site_id"],
            change_id,
            status=str(eval_record.get("status") or "applied"),
            metadata_updates={
                "rollback_status": "rolled_back",
                "last_rollback_change_id": attempt_id,
                "rollback_verification": verification,
                "reconciliation_pending": False,
                "manual_review_required": False,
            },
        )
        self.ledger.mark_rolled_back(
            eval_record["site_id"],
            change_id,
            rollback_change_id=attempt_id,
        )
        audit_err = self._audit(
            actor_obj.name,
            site_id=eval_record["site_id"],
            change_id=change_id,
            success=True,
            details={
                "rollback_change_id": attempt_id,
                "category": eval_record["category"],
                "transport": transport_used,
                "live_calls": live_calls,
                "drift_override": drift_override,
                "executed": True,
                "rollback_verification": verification,
            },
        )
        if audit_err is not None:
            logger.warning("Post-rollback audit write failed for %s", change_id)
        message = f"Ändring {change_id} återställd och verifierad (ny post {attempt_id})."
        return ok_result(
            message,
            change_id=change_id,
            rollback_change_id=attempt_id,
            site_id=eval_record["site_id"],
            executed=True,
            live_calls=live_calls,
            transport=transport_used,
            drift_override=drift_override,
            audit_warning=audit_err is not None,
            rollback_verified=True,
            rollback_verification=verification,
        )

    def _record_rollback_attempt(
        self,
        eval_record: dict[str, Any],
        snap: dict[str, Any],
        *,
        actor_obj: Any,
        drift_override: bool,
        extra_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Write the rollback attempt as a ``prepared`` WAL row BEFORE touching the target.

        If the process dies mid-rollback, the prepared row (``parent_change_id`` = original)
        is found by the next preview/execute/reconcile and blocks blind retries.
        """
        orig_meta = dict(eval_record.get("metadata") or {})
        rb_meta: dict[str, Any] = {k: v for k, v in orig_meta.items() if k not in _VOLATILE_ROLLBACK_META_KEYS}
        rb_meta["rollback_of"] = eval_record["change_id"]
        rb_meta["verification_status"] = "prepared"
        if drift_override:
            rb_meta["drift_override"] = True
        if extra_metadata:
            rb_meta.update(extra_metadata)
        summary = f"Återställning av {eval_record['change_id']}: {eval_record['summary']}"[:220]
        if snap["kind"] == "files":
            reverse_entries = [
                {
                    "path": str(e.get("path") or ""),
                    "op": "updated" if e.get("before_present") else "deleted",
                }
                for e in list(snap.get("entries") or [])
                if isinstance(e, dict) and e.get("path")
            ]
            return self.ledger.record_change(
                site_id=eval_record["site_id"],
                environment=eval_record["environment"],
                category=eval_record["category"],
                transport=eval_record["transport"],
                actor=actor_obj.name,
                summary=summary,
                target_ref=eval_record["target_ref"],
                file_entries=reverse_entries,
                before_files=snap["after_files"],
                after_files=snap["before_files"],
                status="prepared",
                parent_change_id=eval_record["change_id"],
                metadata=rb_meta,
            )
        before_state = dict(snap.get("before") or {})
        intended = {
            k: v for k, v in before_state.items() if k not in {"id", "exists", "before_sha256"} and v is not None
        }
        if intended:
            rb_meta["intended_after"] = intended
        return self.ledger.record_change(
            site_id=eval_record["site_id"],
            environment=eval_record["environment"],
            category=eval_record["category"],
            transport=eval_record["transport"],
            actor=actor_obj.name,
            summary=summary,
            target_ref=eval_record["target_ref"],
            before_data=snap["after"],
            after_data=snap["before"],
            status="prepared",
            parent_change_id=eval_record["change_id"],
            metadata=rb_meta,
        )

    def _finish_unverified_rollback(
        self,
        eval_record: dict[str, Any],
        attempt_id: str,
        *,
        actor_obj: Any,
        status: str,
        detail: str,
        transport: str,
        live_calls: bool,
    ) -> WpOpsResult:
        """Persist a rollback that could not be verified; NEVER marks the original as rolled_back."""
        change_id = str(eval_record["change_id"])
        site_id = str(eval_record["site_id"])
        if status == "rollback_verification_failed":
            verification = "mismatch"
            error_class = "RollbackVerificationFailed"
        elif status == "rollback_unverified":
            verification = "unverified"
            error_class = "RollbackUnverified"
        else:
            verification = "unknown"
            error_class = "RollbackOutcomeUnknown"
        attempt_meta: dict[str, Any] = {
            "rollback_verification": verification,
            "rollback_verification_detail": str(detail or "")[:240],
            "rollback_transport": transport,
            "reconciliation_pending": True,
            "manual_review_required": True,
        }
        if status == "rollback_unverified":
            attempt_meta["write_accepted"] = True
        self.ledger.finalize_change(
            site_id,
            attempt_id,
            status=status,
            verification_status=status,
            metadata_updates=attempt_meta,
        )
        self.ledger.finalize_change(
            site_id,
            change_id,
            status=str(eval_record.get("status") or "applied"),
            metadata_updates={
                "rollback_status": status,
                "last_rollback_change_id": attempt_id,
                "rollback_verification": verification,
                "reconciliation_pending": True,
                "manual_review_required": True,
            },
        )
        self._audit(
            actor_obj.name,
            site_id=site_id,
            change_id=change_id,
            success=False,
            details={
                "error_class": error_class,
                "category": eval_record["category"],
                "rollback_attempt_id": attempt_id,
                "executed": True,
                "rollback_verification": verification,
            },
        )
        if status == "rollback_verification_failed":
            message = (
                f"Återställningen av {change_id} skickades men efterkontrollen visar att ursprungsvärdet "
                f"INTE är återställt ({detail}). Ändringen är inte markerad som återställd."
            )
        elif status == "rollback_unverified":
            message = (
                f"Återställningen av {change_id} skickades (post {attempt_id}), men resultatet kunde inte "
                f"verifieras oberoende ({detail}). Ändringen är INTE markerad som återställd — "
                "kontrollera målsystemet och stäm av med 'wp reconcile'."
            )
        else:
            message = (
                f"Återställningen av {change_id} har okänt utfall ({detail}). Kör inte om i blindo — "
                "stäm av med 'wp reconcile' innan nytt försök."
            )
        return fail_result(
            error_class,
            message,
            executed=True,
            outcome_unknown=status == "rollback_outcome_unknown",
            rollback_unverified=status == "rollback_unverified",
            rollback_change_id=attempt_id,
            rollback_attempt_id=attempt_id,
            site_id=site_id,
            live_calls=live_calls,
            transport=transport,
            rollback_verified=False,
            rollback_verification=verification,
        )

    def _readback_clients(
        self,
        record: dict[str, Any],
        site: Site | None,
        *,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
        used: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return the clients used for independent readback (never writes).

        After a rollback write, the exact clients that performed the write are used (``used``),
        so in-memory/mock transports are read back from the same instance. For crash recovery
        (no ``used``), clients are bound with the same rules as drift checks.
        """
        if used:
            return {k: v for k, v in used.items() if v is not None}
        meta = dict(record.get("metadata") or {})
        domain = meta.get("domain") or None
        out: dict[str, Any] = {}
        use_mock = is_mock_mode()
        woo = woo_client
        if woo is None and should_auto_bind_entity_drift_client("woo"):
            try:
                woo = self._woo_client(site, domain=domain, use_mock=use_mock)
            except Exception:
                woo = None
        wp = wp_client
        if wp is None and should_auto_bind_entity_drift_client("wp"):
            try:
                wp = self._wp_client(site, domain=domain, use_mock=use_mock)
            except Exception:
                wp = None
        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site, bridge_enabled

        bc = bridge_client
        if bc is None and site is not None:
            patched = _is_monkeypatched(
                bridge_client_for_site,
                "ecom_ops.integrations.wp.bridge_client",
                "bridge_client_for_site",
            )
            if (not use_mock and bridge_enabled()) or (use_mock and patched):
                try:
                    bc = bridge_client_for_site(site)
                except Exception:
                    bc = None
        orig_transport = str(record.get("transport") or "").strip().lower()
        out["woo"] = woo
        out["wp"] = wp
        if record.get("category") in _FILE_CATEGORIES or record.get("category") == "plugin_quarantine":
            if deploy_transport is not None:
                out["deploy"] = deploy_transport
            elif orig_transport == "bridge" and bc is not None:
                out["bridge"] = bc
            elif site is not None and use_mock:
                try:
                    from ecom_ops.integrations.wp_files_ssh import build_file_transport

                    transport = build_file_transport(site, self.data_dir)
                    if isinstance(transport, LocalTree) and not transport_is_remote(transport):
                        out["local"] = transport
                except Exception as exc:
                    logger.debug("Local mock file transport bind skipped (%s)", type(exc).__name__)
            elif site is not None and orig_transport == "sftp_deploy":
                try:
                    from ecom_ops.integrations.wp.sftp_deploy_transport import (
                        SshDeployTransport,
                        deploy_ssh_enabled,
                    )

                    overlay = load_deploy_overlay(self.data_dir).get(site.id, {})
                    if (
                        deploy_ssh_enabled()
                        and str(overlay.get("deploy_ssh_user") or "").strip().casefold().endswith("-wp-deployer")
                        and stored_deploy_key_file(self.data_dir, site.id).is_file()
                    ):
                        out["deploy"] = SshDeployTransport(site, self.data_dir)
                except Exception as exc:
                    logger.debug("SFTP deploy transport bind skipped (%s)", type(exc).__name__)
            elif bc is not None:
                out["bridge"] = bc
        elif bc is not None:
            out["bridge"] = bc
        return {k: v for k, v in out.items() if v is not None}

    def _resolve_pending_rollback_attempts(
        self,
        record: dict[str, Any],
        snap: dict[str, Any],
        *,
        persist: bool,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
    ) -> tuple[str, str]:
        """Detect (and, when ``persist``, settle) an interrupted or unknown earlier rollback attempt."""
        site_id = str(record.get("site_id") or "")
        change_id = str(record.get("change_id") or "")
        try:
            attempts = self.ledger.find_rollback_attempts(site_id, change_id)
        except Exception:
            return "", ""
        if not attempts:
            return "", ""
        latest = attempts[0]
        latest_id = str(latest.get("change_id") or "")
        latest_status = str(latest.get("status") or "").strip().lower()
        if latest_status == "applied":
            # Verified rollback recorded but the original was never marked (crash between the writes).
            if persist:
                self.ledger.mark_rolled_back(site_id, change_id, rollback_change_id=latest_id)
            return "AlreadyRolledBack", f"Ändring {change_id} är redan återställd ({latest_id})."
        if latest_status not in _PENDING_ROLLBACK_STATUSES:
            return "", ""
        if not persist:
            if latest_status == "rollback_unverified":
                return (
                    "RollbackUnverified",
                    f"Tidigare återställningsförsök ({latest_id}) saknar oberoende verifiering — "
                    "kontrollera målsystemet och stäm av via wp reconcile.",
                )
            return (
                "RollbackOutcomeUnknown",
                f"Ett tidigare återställningsförsök ({latest_id}) avbröts eller har okänt utfall — "
                "stäm av (wp reconcile) innan nytt försök.",
            )
        site = self._resolve_site(site_id)
        clients = self._readback_clients(
            record,
            site,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            deploy_transport=deploy_transport,
        )
        files_root = str(getattr(site, "files_root", "") or "")
        before_state, before_detail = readback_matches(
            record, snap, side="before", clients=clients, files_root=files_root
        )
        if before_state == MATCH:
            self.ledger.finalize_change(
                site_id,
                latest_id,
                status="applied",
                verification_status="verified",
                metadata_updates={
                    "write_accepted": True,
                    "rollback_verification": "verified",
                    "reconciled_after_interruption": True,
                    "reconciliation_pending": False,
                    "manual_review_required": False,
                },
            )
            self.ledger.finalize_change(
                site_id,
                change_id,
                status=str(record.get("status") or "applied"),
                metadata_updates={
                    "rollback_status": "rolled_back",
                    "last_rollback_change_id": latest_id,
                    "rollback_verification": "verified",
                    "reconciliation_pending": False,
                    "manual_review_required": False,
                },
            )
            self.ledger.mark_rolled_back(site_id, change_id, rollback_change_id=latest_id)
            return (
                "AlreadyRolledBack",
                f"Avbrutet återställningsförsök {latest_id} bekräftades som genomfört vid avstämning.",
            )
        after_state, _after_detail = readback_matches(
            record, snap, side="after", clients=clients, files_root=files_root
        )
        if after_state == MATCH:
            self.ledger.finalize_change(
                site_id,
                latest_id,
                status="write_failed",
                verification_status="write_failed",
                metadata_updates={
                    "write_accepted": False,
                    "reconciled_unchanged": True,
                    "rollback_verification": "not_applied",
                    "reconciliation_pending": False,
                    "manual_review_required": False,
                },
            )
            self.ledger.finalize_change(
                site_id,
                change_id,
                status=str(record.get("status") or "applied"),
                metadata_updates={
                    "rollback_status": "",
                    "last_rollback_change_id": latest_id,
                    "reconciliation_pending": False,
                    "manual_review_required": False,
                },
            )
            return "", ""
        if latest_status == "rollback_unverified" and before_state == NOT_SUPPORTED:
            return (
                "RollbackUnverified",
                f"Tidigare återställningsförsök {latest_id} saknar oberoende återläsning: "
                f"{before_detail or 'stäm av manuellt via wp reconcile'}",
            )
        return (
            "RollbackOutcomeUnknown",
            f"Tidigare återställningsförsök {latest_id} kunde inte stämmas av: "
            f"{before_detail or 'målsystemet matchar varken före- eller efterläge'}",
        )

    def preview_batch_rollback(
        self,
        site_id: str,
        batch_id: str,
        *,
        actor: str = "jonatan",
        allow_drift_override: bool = False,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        _persist_reconciliation: bool = False,
    ) -> dict[str, Any]:
        """Preview transactional batch rollback for ``batch_id`` in reverse chronological order."""
        try:
            actor_obj = resolve_actor(actor)
            require_permission(actor_obj, Permission.WP_OPS_READ)
        except AccessDenied as exc:
            return {"ok": False, "error_class": "AccessDenied", "message": str(exc)}

        bid = str(batch_id or "").strip()
        if not bid or not valid_batch_id(bid):
            return {
                "ok": False,
                "error_class": "UnknownBatch",
                "message": "Ogiltigt batch_id.",
                "site_id": site_id,
                "batch_id": bid,
            }

        rows = self.ledger.list_batch_changes(bid, site_id=site_id)
        if not rows:
            return {
                "ok": False,
                "error_class": "UnknownBatch",
                "message": f"Inga ändringar hittades för batch {bid}.",
                "site_id": site_id,
                "batch_id": bid,
                "total": 0,
                "items": [],
                "can_rollback": False,
            }

        items: list[dict[str, Any]] = []
        rollbackable_count = 0
        already_rolled_back_count = 0
        skipped_items: list[dict[str, str]] = []
        blocked_items: list[dict[str, Any]] = []
        drift_count = 0

        for row in rows:
            prev = self.preview_rollback(
                row["site_id"],
                row["change_id"],
                actor=actor,
                allow_drift_override=allow_drift_override,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
                _persist_reconciliation=_persist_reconciliation,
            )
            items.append(prev)
            if prev.get("drift_detected"):
                drift_count += 1
            reason = str(prev.get("block_reason") or prev.get("error_class") or "")
            if prev.get("can_rollback"):
                rollbackable_count += 1
            elif reason == "AlreadyRolledBack":
                already_rolled_back_count += 1
            elif reason in {"WriteNotAccepted", "NoRemoteChangeToRollback"}:
                skipped_items.append({"change_id": str(row["change_id"]), "reason": reason})
            else:
                blocked_items.append(prev)

        block_reason = ""
        if _deploy_kill_active():
            block_reason = "DeployKillSwitchActive"
        elif blocked_items:
            block_reason = str(
                blocked_items[0].get("block_reason")
                or blocked_items[0].get("error_class")
                or "BatchItemBlocked"
            )
        elif rollbackable_count == 0 and skipped_items:
            block_reason = str(skipped_items[0]["reason"])
        elif rollbackable_count == 0 and already_rolled_back_count > 0:
            block_reason = "AlreadyRolledBack"

        can_rollback = bool(rollbackable_count > 0 and not blocked_items and not _deploy_kill_active())
        unverified_count = sum(
            1
            for prev in items
            if str(prev.get("block_reason") or "")
            in {
                "RollbackUnverified",
                "RollbackOutcomeUnknown",
                "RollbackVerificationFailed",
                "WriteOutcomeUnknown",
                "PreparedStateUnverified",
            }
            or str((prev.get("change") or {}).get("status") or "")
            in {
                "prepared",
                "write_outcome_unknown",
                "rollback_outcome_unknown",
                "rollback_unverified",
                "rollback_verification_failed",
            }
            or str(((prev.get("change") or {}).get("metadata") or {}).get("rollback_status") or "")
            in {"rollback_unverified", "rollback_outcome_unknown", "rollback_verification_failed"}
        )
        drift_unknown_count = sum(
            1 for prev in items if str(prev.get("drift_status") or "") == "drift_unknown"
        )
        return {
            "ok": True,
            "site_id": str(rows[0]["site_id"]),
            "batch_id": bid,
            "total": len(rows),
            "rollbackable_count": rollbackable_count,
            "already_rolled_back_count": already_rolled_back_count,
            "skipped_failed_count": len(skipped_items),
            "skipped_items": skipped_items,
            "blocked_count": len(blocked_items),
            "drift_count": drift_count,
            "drift_unknown_count": drift_unknown_count,
            "unverified_count": unverified_count,
            "can_rollback": can_rollback,
            "block_reason": block_reason,
            "change_ids": [r["change_id"] for r in rows],
            "items": items,
        }

    def execute_batch_rollback(
        self,
        site_id: str,
        batch_id: str,
        *,
        actor: str = "oscar",
        confirm_batch_id: str = "",
        dry_run: bool = False,
        allow_drift_override: bool = False,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
    ) -> dict[str, Any]:
        """Roll back all changes in ``batch_id`` in reverse chronological order under site lock."""
        bid = str(batch_id or "").strip()
        if _deploy_kill_active():
            return {
                "ok": False,
                "error_class": "DeployKillSwitchActive",
                "message": "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                "site_id": site_id,
                "batch_id": bid,
                "executed": False,
                "rolled_back": [],
                "failed": [],
            }

        try:
            actor_obj = resolve_actor(actor)
            require_permission(actor_obj, Permission.WP_OPS_RESTORE)
            require_permission(actor_obj, Permission.WP_OPS_ADMIN)
        except AccessDenied as exc:
            return {
                "ok": False,
                "error_class": "AccessDenied",
                "message": str(exc),
                "site_id": site_id,
                "batch_id": bid,
                "executed": False,
                "rolled_back": [],
                "failed": [],
            }

        if not bid or not valid_batch_id(bid):
            return {
                "ok": False,
                "error_class": "UnknownBatch",
                "message": "Ogiltigt batch_id.",
                "site_id": site_id,
                "batch_id": bid,
                "executed": False,
                "rolled_back": [],
                "failed": [],
            }

        if str(confirm_batch_id or "").strip() != bid:
            return {
                "ok": False,
                "error_class": "BatchConfirmationMismatch",
                "message": "confirm_batch_id måste matcha batch_id exakt.",
                "site_id": site_id,
                "batch_id": bid,
                "executed": False,
                "rolled_back": [],
                "failed": [],
            }

        if not is_mock_mode() and not _restore_live_enabled():
            return {
                "ok": False,
                "error_class": "RestoreGateDisabled",
                "message": "Live-återställning är avstängd (sätt AZOM_WP_RESTORE_ENABLED=1 i processmiljön).",
                "site_id": site_id,
                "batch_id": bid,
                "executed": False,
                "live_calls": False,
                "rolled_back": [],
                "failed": [],
            }

        initial_rows = self.ledger.list_batch_changes(bid, site_id=site_id)
        if not initial_rows:
            return {
                "ok": False,
                "error_class": "UnknownBatch",
                "message": f"Inga ändringar hittades för batch {bid}.",
                "site_id": site_id,
                "batch_id": bid,
                "executed": False,
                "rolled_back": [],
                "failed": [],
            }

        resolved_site_id = str(initial_rows[0]["site_id"])
        stack = ExitStack()
        try:
            stack.enter_context(
                hold_mutation_locks(
                    f"site:{resolved_site_id}",
                    timeout=60.0,
                    lock_dir=self.data_dir / "locks",
                )
            )
            stack.enter_context(hold_site(resolved_site_id))
        except LockTimeout as exc:
            stack.close()
            return {
                "ok": False,
                "error_class": "LockTimeout",
                "error_kind": exc.error_class,
                "message": exc.message,
                "site_id": resolved_site_id,
                "batch_id": bid,
                "executed": False,
                "rolled_back": [],
                "failed": [],
            }
        except Exception:
            stack.close()
            raise
        with stack:
            preview = self.preview_batch_rollback(
                resolved_site_id,
                bid,
                actor=actor,
                allow_drift_override=allow_drift_override,
                woo_client=woo_client,
                wp_client=wp_client,
                bridge_client=bridge_client,
                _persist_reconciliation=True,
            )
            if not preview.get("ok"):
                return {
                    "ok": False,
                    "error_class": str(preview.get("error_class") or "UnknownBatch"),
                    "message": str(preview.get("message") or "Kunde inte förhandsgranska batch-återställning."),
                    "site_id": resolved_site_id,
                    "batch_id": bid,
                    "executed": False,
                    "rolled_back": [],
                    "failed": [],
                }

            for item_prev in list(preview.get("items") or []):
                chg = item_prev.get("change") or {}
                if chg.get("category") in _FILE_CATEGORIES:
                    try:
                        require_permission(actor_obj, Permission.CODE_EDIT)
                    except AccessDenied as exc:
                        return {
                            "ok": False,
                            "error_class": "AccessDenied",
                            "message": str(exc),
                            "site_id": resolved_site_id,
                            "batch_id": bid,
                            "executed": False,
                            "rolled_back": [],
                            "failed": [],
                        }

            if not preview.get("can_rollback"):
                reason = str(preview.get("block_reason") or "BatchNotRollbackable")
                return {
                    "ok": False,
                    "error_class": reason,
                    "message": f"Batch {bid} kan inte återställas ({reason}).",
                    "site_id": resolved_site_id,
                    "batch_id": bid,
                    "executed": False,
                    "preview": preview,
                    "rolled_back": [],
                    "failed": [],
                }

            rollbackable_records = [
                item_prev["change"]
                for item_prev in list(preview.get("items") or [])
                if item_prev.get("can_rollback") and isinstance(item_prev.get("change"), dict)
            ]
            already_rb_count = int(preview.get("already_rolled_back_count") or 0)
            skipped_failed_count = int(preview.get("skipped_failed_count") or 0)
            skipped_items = list(preview.get("skipped_items") or [])
            skipped_count = already_rb_count + skipped_failed_count

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "site_id": resolved_site_id,
                    "batch_id": bid,
                    "executed": False,
                    "planned_change_ids": [r["change_id"] for r in rollbackable_records],
                    "skipped_count": skipped_count,
                    "skipped_failed_count": skipped_failed_count,
                    "skipped_items": skipped_items,
                    "rolled_back": [],
                    "failed": [],
                    "message": f"Torrkörning: {len(rollbackable_records)} ändring(ar) i batch {bid} redo för återställning.",
                }

            rolled_back: list[dict[str, Any]] = []
            failed: list[dict[str, Any]] = []
            not_attempted: list[dict[str, Any]] = []
            for idx, rec in enumerate(rollbackable_records):
                res = self._execute_rollback_locked(
                    resolved_site_id,
                    rec["change_id"],
                    actor_obj=actor_obj,
                    expected_before_sha256=rec["before_sha256"],
                    dry_run=False,
                    allow_drift_override=allow_drift_override,
                    woo_client=woo_client,
                    wp_client=wp_client,
                    bridge_client=bridge_client,
                    deploy_transport=deploy_transport,
                    extra_metadata={"rollback_of_batch_id": bid},
                )
                if res.ok:
                    rolled_back.append(
                        {
                            "change_id": rec["change_id"],
                            "rollback_change_id": res.data.get("rollback_change_id"),
                            "category": rec["category"],
                            "target_ref": rec["target_ref"],
                            "rollback_verification": res.data.get("rollback_verification"),
                        }
                    )
                else:
                    failed.append(
                        {
                            "change_id": rec["change_id"],
                            "category": rec["category"],
                            "target_ref": rec["target_ref"],
                            "error_class": res.data.get("error_class"),
                            "message": res.message,
                            "executed": bool(res.data.get("executed")),
                            "rollback_change_id": res.data.get("rollback_change_id")
                            or res.data.get("rollback_attempt_id"),
                            "rollback_verification": res.data.get("rollback_verification"),
                        }
                    )
                    not_attempted = [
                        {
                            "change_id": r["change_id"],
                            "category": r["category"],
                            "target_ref": r["target_ref"],
                        }
                        for r in rollbackable_records[idx + 1 :]
                    ]
                    break

        try:
            log_action(
                actor=actor_obj.name,
                action="wp_ops_batch_rollback",
                target="wp_changes",
                target_id=f"{resolved_site_id}:{bid}",
                success=len(failed) == 0,
                details={
                    "batch_id": bid,
                    "rolled_back_count": len(rolled_back),
                    "failed_count": len(failed),
                    "skipped_count": skipped_count,
                    "skipped_failed_count": skipped_failed_count,
                    "drift_override": bool(allow_drift_override),
                    "rollback_change_ids": [r["rollback_change_id"] for r in rolled_back],
                },
            )
        except Exception:
            logger.warning("Post-batch-rollback audit write failed for %s", bid)

        unverified_count = sum(
            1 for r in rolled_back if r.get("rollback_verification") != "verified"
        ) + sum(
            1
            for f in failed
            if f.get("error_class")
            in {"RollbackUnverified", "RollbackVerificationFailed", "RollbackOutcomeUnknown"}
            or f.get("rollback_verification") in {"unverified", "mismatch", "unknown"}
        )
        ok_all = len(failed) == 0 and unverified_count == 0
        return {
            "ok": ok_all,
            "site_id": resolved_site_id,
            "batch_id": bid,
            "executed": len(rolled_back) > 0,
            "rolled_back_count": len(rolled_back),
            "failed_count": len(failed),
            "skipped_count": skipped_count,
            "skipped_failed_count": skipped_failed_count,
            "skipped_items": skipped_items,
            "rolled_back": rolled_back,
            "rollback_change_ids": [r["rollback_change_id"] for r in rolled_back if r.get("rollback_change_id")],
            "failed": failed,
            "not_attempted": not_attempted,
            "not_attempted_count": len(not_attempted),
            "unverified_count": unverified_count,
            "error_class": None if ok_all else "BatchRollbackPartialFailure",
            "message": (
                f"Batch {bid} återställd ({len(rolled_back)} ändring(ar) i omvänd ordning)."
                if ok_all
                else f"Batch-återställning för {bid} avbröts efter {len(rolled_back)} verifierade och {len(failed)} ej verifierade/misslyckade steg."
            ),
        }

    def _detect_drift(
        self,
        record: dict[str, Any],
        snap: dict[str, Any],
        *,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
    ) -> tuple[bool, str]:
        drift_detected, drift_note, _, _ = self._inspect_drift_state(
            record,
            snap,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
        )
        return drift_detected, drift_note

    def _inspect_drift_and_availability(
        self,
        record: dict[str, Any],
        snap: dict[str, Any],
        *,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
    ) -> tuple[bool, str, bool]:
        """Return ``(drift_detected, drift_note, current_state_unavailable)``."""
        drift_detected, drift_note, current_state_unavailable, _ = self._inspect_drift_state(
            record,
            snap,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
        )
        return drift_detected, drift_note, current_state_unavailable

    @staticmethod
    def _optional_drift_bridge(site: Site | None, bridge_client: Any) -> Any:
        if bridge_client is not None:
            return bridge_client
        if site is None:
            return None
        from ecom_ops.integrations.wp.bridge_client import (
            bridge_client_for_site,
            bridge_enabled,
        )

        if (not is_mock_mode() and bridge_enabled()) or (
            is_mock_mode()
            and _is_monkeypatched(
                bridge_client_for_site,
                "ecom_ops.integrations.wp.bridge_client",
                "bridge_client_for_site",
            )
        ):
            try:
                return bridge_client_for_site(site)
            except Exception as exc:
                logger.debug("Optional drift Bridge bind skipped (%s)", type(exc).__name__)
        return None

    def _inspect_drift_state(
        self,
        record: dict[str, Any],
        snap: dict[str, Any],
        *,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
    ) -> tuple[bool, str, bool, str]:
        """Return ``(drift_detected, drift_note, current_state_unavailable, drift_status)``."""
        cat = record["category"]
        meta = record.get("metadata") or {}
        domain = meta.get("domain") or None
        site = self._resolve_site(record["site_id"])
        if snap["kind"] == "entity":
            after = snap.get("after") or {}
            if cat in {"product", "staging_product_deploy"}:
                client = woo_client
                if client is None and should_auto_bind_entity_drift_client("woo"):
                    try:
                        client = self._woo_client(site, domain=domain, use_mock=is_mock_mode())
                    except Exception as exc:
                        return (
                            False,
                            f"Kunde inte ansluta till WooCommerce för driftkontroll: {redact_secret_text(str(exc))[:160]}",
                            True,
                            "drift_unknown",
                        )
                if client is None or not hasattr(client, "get_product"):
                    return (
                        False,
                        "Driftkontroll hoppades över (WooCommerce-klient för läsning saknas).",
                        False,
                        "drift_unknown",
                    )
                pid = str(meta.get("product_id") or record["target_ref"].split(":")[-1])
                try:
                    curr_raw = client.get_product(pid)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa produkt #{pid} för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                curr = _normalize_product_dict(curr_raw, after.keys())
                if not curr:
                    return (
                        False,
                        f"Tomt produktsvar för #{pid} vid driftkontroll.",
                        True,
                        "drift_unknown",
                    )
                for k, v in after.items():
                    if k in _IGNORED_DRIFT_FIELDS:
                        continue
                    if not product_field_matches(k, v, curr.get(k)):
                        return (
                            True,
                            f"Produktfält '{k}' har ändrats sedan {record['change_id']}.",
                            False,
                            "drift_detected",
                        )
                return False, "", False, "no_drift"

            if cat in {"page", "post"}:
                client = wp_client
                if client is None and should_auto_bind_entity_drift_client("wp"):
                    try:
                        client = self._wp_client(site, domain=domain, use_mock=is_mock_mode())
                    except Exception as exc:
                        return (
                            False,
                            f"Kunde inte ansluta till WordPress för driftkontroll: {redact_secret_text(str(exc))[:160]}",
                            True,
                            "drift_unknown",
                        )
                getter = "get_page" if cat == "page" else "get_post"
                if client is None or not hasattr(client, getter):
                    return (
                        False,
                        f"Driftkontroll hoppades över (WordPress-klient för {cat} saknas).",
                        False,
                        "drift_unknown",
                    )
                iid = str(meta.get("item_id") or record["target_ref"].split(":")[-1])
                try:
                    try:
                        curr = getattr(client, getter)(iid, context="edit")
                    except TypeError:
                        curr = getattr(client, getter)(iid)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa nuvarande {cat} #{iid} för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                if curr is None:
                    return (
                        False,
                        f"Kunde inte läsa nuvarande {cat} #{iid} för driftkontroll.",
                        True,
                        "drift_unknown",
                    )
                curr_fields, present_fields = extract_wp_item_snapshot_fields(curr)
                if (
                    after.get("title") is not None
                    and "title" in present_fields
                    and curr_fields["title"] != str(after.get("title") or "")
                ):
                    return True, "Titel har ändrats sedan snapshot togs.", False, "drift_detected"
                if (
                    after.get("status") is not None
                    and "status" in present_fields
                    and curr_fields["status"] != str(after.get("status") or "")
                ):
                    return True, "Status har ändrats sedan snapshot togs.", False, "drift_detected"
                if (
                    after.get("content") is not None
                    and "content" in present_fields
                    and not html_content_matches(after.get("content"), curr_fields.get("content"))
                ):
                    return True, "Innehåll har ändrats sedan snapshot togs.", False, "drift_detected"
                return False, "", False, "no_drift"

            if cat in {"staging_page_deploy", "page_draft"}:
                iid = str(meta.get("item_id") or record["target_ref"].split(":")[-1])
                use_bridge = record.get("transport") == "bridge" or bridge_client is not None
                if use_bridge and wp_client is None:
                    from ecom_ops.integrations.wp.bridge_client import (
                        bridge_client_for_site,
                        bridge_enabled,
                    )

                    bc = bridge_client or (
                        bridge_client_for_site(site)
                        if (site is not None and (is_mock_mode() or bridge_enabled()))
                        else None
                    )
                    if bc is not None and hasattr(getattr(bc, "transport", None), "pages_store"):
                        pages_store = bc.transport.pages_store
                        curr_row = pages_store.get(int(iid)) if iid.isdigit() else None
                        if curr_row is None:
                            return (
                                False,
                                f"Sida #{iid} saknades i Bridge vid driftkontroll.",
                                False,
                                "drift_unknown",
                            )
                        if after.get("title") is not None and str(curr_row.get("title") or "") != str(after.get("title")):
                            return True, "Titel har ändrats sedan snapshot togs.", False, "drift_detected"
                        if after.get("status") is not None and str(curr_row.get("status") or "") != str(after.get("status")):
                            return True, "Status har ändrats sedan snapshot togs.", False, "drift_detected"
                        if (
                            after.get("content") is not None
                            and curr_row.get("content") is not None
                            and not html_content_matches(after.get("content"), curr_row.get("content"))
                        ):
                            return True, "Innehåll har ändrats sedan snapshot togs.", False, "drift_detected"
                        if (
                            "page_css" in after
                            and after.get("page_css") is not None
                            and str(curr_row.get("page_css") or "").strip() != str(after.get("page_css") or "").strip()
                        ):
                            return True, "Sidans CSS har ändrats sedan snapshot togs.", False, "drift_detected"
                        if (
                            "page_template" in after
                            and after.get("page_template") is not None
                            and _norm_page_template_rb(curr_row.get("page_template"))
                            != _norm_page_template_rb(after.get("page_template"))
                        ):
                            return True, "Sidmall har ändrats sedan snapshot togs.", False, "drift_detected"
                        return False, "", False, "no_drift"
                    return (
                        False,
                        "Driftkontroll hoppades över i live-läge."
                        if not is_mock_mode()
                        else "Driftkontroll hoppades över (Bridge saknar sidläsning).",
                        False,
                        "drift_unknown",
                    )

                client = wp_client
                if client is None and should_auto_bind_entity_drift_client("wp"):
                    try:
                        client = self._wp_client(site, domain=domain, use_mock=is_mock_mode())
                    except Exception as exc:
                        return (
                            False,
                            f"Kunde inte ansluta till WordPress för driftkontroll: {redact_secret_text(str(exc))[:160]}",
                            True,
                            "drift_unknown",
                        )
                if client is None or not hasattr(client, "get_page"):
                    return (
                        False,
                        "Driftkontroll hoppades över (WordPress-klient för sidläsning saknas).",
                        False,
                        "drift_unknown",
                    )
                try:
                    try:
                        curr = client.get_page(iid, context="edit")
                    except TypeError:
                        curr = client.get_page(iid)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa sida #{iid} för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                if curr is None:
                    return (
                        False,
                        f"Kunde inte läsa sida #{iid} för driftkontroll.",
                        True,
                        "drift_unknown",
                    )
                curr_fields, present_fields = extract_wp_item_snapshot_fields(curr)
                if (
                    after.get("title") is not None
                    and "title" in present_fields
                    and curr_fields["title"] != str(after.get("title") or "")
                ):
                    return True, "Titel har ändrats sedan snapshot togs.", False, "drift_detected"
                if (
                    after.get("status") is not None
                    and "status" in present_fields
                    and curr_fields["status"] != str(after.get("status") or "")
                ):
                    return True, "Status har ändrats sedan snapshot togs.", False, "drift_detected"
                if (
                    after.get("content") is not None
                    and "content" in present_fields
                    and not html_content_matches(after.get("content"), curr_fields.get("content"))
                ):
                    return True, "Innehåll har ändrats sedan snapshot togs.", False, "drift_detected"
                raw_d = getattr(curr, "raw", curr if isinstance(curr, dict) else {})
                raw_d = raw_d if isinstance(raw_d, dict) else {}
                meta_d = raw_d.get("meta") if isinstance(raw_d.get("meta"), dict) else {}
                if "page_template" in after and after.get("page_template") is not None:
                    has_tpl = any(k in raw_d for k in ("template", "page_template")) or ("_wp_page_template" in meta_d)
                    if has_tpl:
                        act_tpl = _norm_page_template_rb(
                            raw_d["template"]
                            if "template" in raw_d
                            else (
                                raw_d["page_template"]
                                if "page_template" in raw_d
                                else meta_d.get("_wp_page_template")
                            )
                        )
                        if act_tpl != _norm_page_template_rb(after.get("page_template")):
                            return True, "Sidmall har ändrats sedan snapshot togs.", False, "drift_detected"
                if "page_css" in after and after.get("page_css") is not None:
                    has_css = ("page_css" in raw_d) or ("_azom_page_css" in meta_d)
                    if has_css:
                        act_css = str(
                            raw_d["page_css"] if "page_css" in raw_d else meta_d.get("_azom_page_css") or ""
                        ).strip()
                        if act_css != str(after.get("page_css") or "").strip():
                            return True, "Sidans CSS har ändrats sedan snapshot togs.", False, "drift_detected"
                return False, "", False, "no_drift"

            if cat == "seo_meta":
                ref_parts = str(record.get("target_ref") or "").split(":")
                obj_type = str(
                    meta.get("object_type")
                    or after.get("object_type")
                    or (ref_parts[0] if len(ref_parts) >= 2 else "all")
                )
                try:
                    obj_id = int(str(meta.get("object_id") or after.get("object_id") or ref_parts[-1]))
                except ValueError:
                    obj_id = 0
                before = snap.get("before") or {}
                all_seo_keys = (
                    set(_SEO_META_ROLLBACK_FIELDS)
                    | set(_SEO_WOO_REST_FIELDS)
                    | set(_SEO_WP_REST_FIELDS)
                )
                changed_keys = (
                    {
                        k
                        for k in all_seo_keys
                        if k in before
                        and k in after
                        and str(before.get(k) or "") != str(after.get(k) or "")
                    }
                    if before
                    else set()
                )
                check_keys = changed_keys or set(_SEO_META_ROLLBACK_FIELDS)
                orig_transport = str(record.get("transport") or "").strip().lower()
                is_rest_only = (
                    bridge_client is None
                    and orig_transport in {"wp_rest", "woo_rest"}
                    and not (check_keys & _SEO_PLUGIN_ONLY_FIELDS)
                )
                if is_rest_only:
                    if obj_id > 0 and obj_type == "product":
                        client = woo_client
                        if client is None and should_auto_bind_entity_drift_client("woo"):
                            try:
                                client = self._woo_client(site, domain=domain, use_mock=is_mock_mode())
                            except Exception as exc:
                                return (
                                    False,
                                    f"Kunde inte ansluta till WooCommerce för driftkontroll: {redact_secret_text(str(exc))[:160]}",
                                    True,
                                    "drift_unknown",
                                )
                        if client is None or not hasattr(client, "get_product"):
                            return (
                                False,
                                "Driftkontroll hoppades över (WooCommerce-klient saknas).",
                                False,
                                "drift_unknown",
                            )
                        try:
                            curr_raw = client.get_product(str(obj_id))
                        except Exception as exc:
                            return (
                                False,
                                f"Kunde inte läsa produkt #{obj_id} för driftkontroll ({type(exc).__name__}).",
                                True,
                                "drift_unknown",
                            )
                        curr = _normalize_product_dict(curr_raw, after.keys())
                        if not curr:
                            return (
                                False,
                                f"Tomt produktsvar för #{obj_id} vid driftkontroll.",
                                True,
                                "drift_unknown",
                            )
                        for k in _SEO_WOO_REST_FIELDS:
                            if k in check_keys and k in after and not product_field_matches(k, after.get(k), curr.get(k)):
                                return True, f"SEO-fält '{k}' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                        return False, "", False, "no_drift"
                    if obj_id > 0 and obj_type in {"page", "post"}:
                        client = wp_client
                        if client is None and should_auto_bind_entity_drift_client("wp"):
                            try:
                                client = self._wp_client(site, domain=domain, use_mock=is_mock_mode())
                            except Exception as exc:
                                return (
                                    False,
                                    f"Kunde inte ansluta till WordPress för driftkontroll: {redact_secret_text(str(exc))[:160]}",
                                    True,
                                    "drift_unknown",
                                )
                        getter = "get_page" if obj_type == "page" else "get_post"
                        if client is None or not hasattr(client, getter):
                            return (
                                False,
                                "Driftkontroll hoppades över (WordPress-klient saknas).",
                                False,
                                "drift_unknown",
                            )
                        try:
                            try:
                                curr = getattr(client, getter)(str(obj_id), context="edit")
                            except TypeError:
                                curr = getattr(client, getter)(str(obj_id))
                        except Exception as exc:
                            return (
                                False,
                                f"Kunde inte läsa {obj_type} #{obj_id} för driftkontroll ({type(exc).__name__}).",
                                True,
                                "drift_unknown",
                            )
                        if curr is None:
                            return (
                                False,
                                f"Kunde inte läsa {obj_type} #{obj_id} för driftkontroll.",
                                True,
                                "drift_unknown",
                            )
                        curr_fields, present_fields = extract_wp_item_snapshot_fields(curr)
                        raw_item = getattr(curr, "raw", curr if isinstance(curr, dict) else {}) or {}
                        for k in _SEO_WP_REST_FIELDS:
                            if k not in check_keys or k not in after:
                                continue
                            if k == "content":
                                if "content" in present_fields and not html_content_matches(
                                    after.get("content"), curr_fields.get("content")
                                ):
                                    return True, f"SEO-fält 'content' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                            elif k in present_fields:
                                if str(curr_fields.get(k) or "") != str(after.get(k) or ""):
                                    return True, f"SEO-fält '{k}' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                            elif k in raw_item:
                                cur_v = raw_item.get(k)
                                cur_str = str(cur_v.get("raw") if isinstance(cur_v, dict) and cur_v.get("raw") is not None else (cur_v.get("rendered") if isinstance(cur_v, dict) else cur_v) or "")
                                if cur_str != str(after.get(k) or ""):
                                    return True, f"SEO-fält '{k}' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                        return False, "", False, "no_drift"
                    return (
                        False,
                        "Driftkontroll hoppades över (REST-objekt ej läsbart).",
                        False,
                        "drift_unknown",
                    )

                bc = self._optional_drift_bridge(site, bridge_client)
                if bc is None or not hasattr(bc, "seo_entities"):
                    return (
                        False,
                        "Driftkontroll hoppades över (live Bridge ej aktiv)."
                        if not is_mock_mode()
                        else "Driftkontroll hoppades över (Bridge-klient saknas).",
                        False,
                        "drift_unknown",
                    )
                if obj_id <= 0:
                    return (
                        False,
                        "Driftkontroll hoppades över (saknar SEO objekt-ID).",
                        False,
                        "drift_unknown",
                    )
                term_tax = (
                    str(meta.get("taxonomy") or after.get("taxonomy") or "").strip().lower() or None
                )
                lookup_kw: dict[str, Any] = {}
                if obj_type == "term" and term_tax:
                    lookup_kw["taxonomy"] = term_tax
                try:
                    try:
                        listing = bc.seo_entities(
                            object_type=obj_type, object_id=obj_id, limit=1, page=1, **lookup_kw
                        )
                    except TypeError:
                        listing = bc.seo_entities(object_type=obj_type, limit=100, page=1)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa SEO-läge via Bridge för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                match = next(
                    (
                        row
                        for row in (listing.get("entities") or [])
                        if int(row.get("object_id") or 0) == obj_id
                        and (obj_type == "all" or str(row.get("object_type") or "") == obj_type)
                    ),
                    None,
                )
                if match is None:
                    return (
                        False,
                        f"SEO-objekt {obj_type}:{obj_id} hittades inte via Bridge vid driftkontroll.",
                        False,
                        "drift_unknown",
                    )
                for k in _SEO_META_ROLLBACK_FIELDS:
                    if (
                        k in check_keys
                        and k in after
                        and str(match.get(k) or "") != str(after.get(k) or "")
                    ):
                        return True, f"SEO-fält '{k}' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                return False, "", False, "no_drift"

            if cat == "media_alt":
                ref_parts = str(record.get("target_ref") or "").split(":")
                try:
                    mid = int(str(meta.get("media_id") or after.get("media_id") or ref_parts[-1]))
                except ValueError:
                    mid = 0
                if mid <= 0:
                    return False, "Driftkontroll hoppades över (ogiltigt media-ID).", False, "drift_unknown"
                use_bridge = bridge_client is not None or record.get("transport") == "bridge"
                if use_bridge:
                    bc = self._optional_drift_bridge(site, bridge_client)
                    if bc is None or not hasattr(bc, "seo_media_inventory"):
                        return (
                            False,
                            "Driftkontroll hoppades över (live Bridge ej aktiv)."
                            if not is_mock_mode()
                            else "Driftkontroll hoppades över (Bridge-klient saknas).",
                            False,
                            "drift_unknown",
                        )
                    try:
                        try:
                            inv = bc.seo_media_inventory(media_id=mid, limit=1, page=1)
                        except TypeError:
                            inv = bc.seo_media_inventory(limit=100, page=1)
                    except Exception as exc:
                        return (
                            False,
                            f"Kunde inte läsa media-ALT via Bridge för driftkontroll ({type(exc).__name__}).",
                            True,
                            "drift_unknown",
                        )
                    match = next(
                        (row for row in (inv.get("media") or []) if int(row.get("media_id") or 0) == mid),
                        None,
                    )
                    if match is None:
                        return False, f"Media #{mid} hittades inte via Bridge vid driftkontroll.", False, "drift_unknown"
                    before = snap.get("before") or {}
                    changed_keys = (
                        {
                            k
                            for k in _MEDIA_ALT_ROLLBACK_FIELDS
                            if k in before
                            and k in after
                            and str(before.get(k) or "") != str(after.get(k) or "")
                        }
                        if before
                        else set()
                    )
                    check_keys = changed_keys or set(_MEDIA_ALT_ROLLBACK_FIELDS)
                    for k in _MEDIA_ALT_ROLLBACK_FIELDS:
                        if (
                            k in check_keys
                            and k in after
                            and str(match.get(k) or "") != str(after.get(k) or "")
                        ):
                            return True, f"Mediafält '{k}' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                    return False, "", False, "no_drift"

                client = wp_client
                if client is None and should_auto_bind_entity_drift_client("wp"):
                    try:
                        client = self._wp_client(site, domain=domain, use_mock=is_mock_mode())
                    except Exception as exc:
                        return (
                            False,
                            f"Kunde inte ansluta till WordPress för media-driftkontroll: {redact_secret_text(str(exc))[:160]}",
                            True,
                            "drift_unknown",
                        )
                if client is None or not hasattr(client, "get_media"):
                    return (
                        False,
                        "Driftkontroll hoppades över i live-läge."
                        if not is_mock_mode()
                        else "Driftkontroll hoppades över (WordPress-klient för media saknas).",
                        False,
                        "drift_unknown",
                    )
                try:
                    curr = client.get_media(mid)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa media #{mid} för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                before = snap.get("before") or {}
                changed_keys = (
                    {
                        k
                        for k in _MEDIA_ALT_ROLLBACK_FIELDS
                        if k in before
                        and k in after
                        and str(before.get(k) or "") != str(after.get(k) or "")
                    }
                    if before
                    else set()
                )
                check_keys = changed_keys or set(_MEDIA_ALT_ROLLBACK_FIELDS)
                for k in _MEDIA_ALT_ROLLBACK_FIELDS:
                    if k not in check_keys or k not in after:
                        continue
                    raw_val = curr.get(k)
                    if isinstance(raw_val, dict):
                        curr_str = str(raw_val.get("raw") or raw_val.get("rendered") or "")
                    else:
                        curr_str = str(raw_val or "")
                    if curr_str != str(after.get(k) or ""):
                        return True, f"Mediafält '{k}' har ändrats sedan {record['change_id']}.", False, "drift_detected"
                return False, "", False, "no_drift"

            if cat in _I18N_CATEGORIES:
                bc = self._optional_drift_bridge(site, bridge_client)
                if bc is None:
                    return (
                        False,
                        "Driftkontroll hoppades över (live Bridge ej aktiv)."
                        if not is_mock_mode()
                        else "Driftkontroll hoppades över (Bridge-klient saknas).",
                        False,
                        "drift_unknown",
                    )
                expected_after = str(
                    after.get("after_sha256")
                    or after.get("sha256")
                    or meta.get("after_sha256")
                    or ""
                ).strip().lower()
                if not expected_after:
                    return (
                        False,
                        f"Driftkontroll hoppades över ({cat} saknar after_sha256).",
                        False,
                        "drift_unknown",
                    )
                ref_parts = str(record.get("target_ref") or "").split(":")
                try:
                    if cat == "i18n_elementor" and hasattr(bc, "i18n_elementor_get"):
                        try:
                            pid = int(str(meta.get("post_id") or after.get("post_id") or ref_parts[-1]))
                        except ValueError:
                            pid = 0
                        if pid > 0:
                            curr_el = bc.i18n_elementor_get(post_id=pid)
                            curr_sha = str((curr_el or {}).get("before_sha256") or "").strip().lower()
                            if curr_sha and curr_sha != expected_after:
                                return True, f"Elementor-data för post {pid} har ändrats sedan {record['change_id']}.", False, "drift_detected"
                            if curr_sha:
                                return False, "", False, "no_drift"
                    elif cat == "i18n_site_strings" and hasattr(bc, "i18n_site_strings_get"):
                        sc = str(meta.get("scope") or after.get("scope") or (ref_parts[-1] if len(ref_parts) >= 2 else "all")).strip().lower() or "all"
                        curr_ss = bc.i18n_site_strings_get(scope=sc)
                        curr_sha = str((curr_ss or {}).get("before_sha256") or "").strip().lower()
                        if curr_sha and curr_sha != expected_after:
                            return True, f"Webbplatssträngar ({sc}) har ändrats sedan {record['change_id']}.", False, "drift_detected"
                        if curr_sha:
                            return False, "", False, "no_drift"
                    elif cat == "i18n_catalog" and hasattr(bc, "i18n_catalog_get"):
                        sc = str(meta.get("scope") or after.get("scope") or (ref_parts[1] if len(ref_parts) >= 4 else "loco_plugin")).strip().lower()
                        dom = str(meta.get("domain") or after.get("domain") or (ref_parts[2] if len(ref_parts) >= 4 else "")).strip()
                        loc = str(meta.get("locale") or after.get("locale") or (ref_parts[3] if len(ref_parts) >= 4 else "da_DK")).strip()
                        if dom:
                            curr_cat = bc.i18n_catalog_get(scope=sc, domain=dom, locale=loc)
                            curr_sha = str((curr_cat or {}).get("before_sha256") or "").strip().lower()
                            if curr_sha and curr_sha != expected_after:
                                return True, f"Språkkatalog {dom}-{loc} har ändrats sedan {record['change_id']}.", False, "drift_detected"
                            if curr_sha:
                                return False, "", False, "no_drift"
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa i18n-läge via Bridge för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                return False, f"Driftkontroll hoppades över för {cat}.", False, "drift_unknown"

            if cat in {"plugin_update", "plugin_autoupdate", "wp_option", "seo_redirect", "theme_styles"}:
                bc = self._optional_drift_bridge(site, bridge_client)
                if bc is None:
                    return (
                        False,
                        f"Driftkontroll hoppades över (Bridge saknas för {cat}).",
                        False,
                        "drift_unknown",
                    )
                status_cur, detail_cur = readback_matches(
                    record,
                    snap,
                    side="after",
                    clients={"bridge": bc},
                    files_root=str(getattr(site, "files_root", "") or ""),
                )
                if status_cur == MATCH:
                    return False, "", False, "no_drift"
                if status_cur == MISMATCH:
                    return True, detail_cur or f"Mål {cat} har ändrats sedan {record['change_id']}.", False, "drift_detected"
                if status_cur == UNAVAILABLE:
                    return False, detail_cur or f"Kunde inte läsa {cat} via Bridge för driftkontroll.", True, "drift_unknown"
                return False, detail_cur or f"Driftkontroll stöds inte för {cat}.", False, "drift_unknown"

            return False, f"Driftkontroll hoppades över för kategori '{cat}'.", False, "drift_unknown"

        # Files drift check: check Bridge first when transport == "bridge", otherwise LocalTree (mock) or SFTP/Bridge (live)
        orig_transport = str(record.get("transport") or "").strip().lower()
        checked = False
        if site is not None and orig_transport == "bridge":
            bc = self._optional_drift_bridge(site, bridge_client)
            if bc is None or not hasattr(bc, "get_snapshot"):
                return (
                    False,
                    "Driftkontroll hoppades över i live-läge."
                    if not is_mock_mode()
                    else "Driftkontroll hoppades över (Bridge saknar snapshot-läsning).",
                    False,
                    "drift_unknown",
                )
            import base64

            kind = str(meta.get("kind") or "theme")
            slug = str(meta.get("slug") or "")
            snap_kind = (
                "theme_file"
                if kind == "theme"
                else ("mu_plugin_file" if kind == "mu_plugin" else "plugin_file")
            )
            for entry in snap.get("entries") or []:
                rel = str(entry.get("path") or "")
                if not rel:
                    continue
                checked = True
                try:
                    live_snap = bc.get_snapshot(kind=snap_kind, slug=slug, path=rel)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa fil {rel} via Bridge för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                curr_bytes = (
                    base64.b64decode(str(live_snap.get("content") or ""))
                    if live_snap.get("exists")
                    else None
                )
                expected = snap["after_files"].get(rel)
                if curr_bytes != expected:
                    return True, f"Filen {rel} har ändrats sedan {record['change_id']}.", False, "drift_detected"
        elif site is not None and is_mock_mode():
            from ecom_ops.integrations.wp_files_ssh import build_file_transport

            transport = build_file_transport(site, self.data_dir)
            if isinstance(transport, LocalTree):
                kind = str(meta.get("kind") or "theme")
                slug = str(meta.get("slug") or "")
                for entry in snap.get("entries") or []:
                    rel = str(entry.get("path") or "")
                    if not rel or (not slug and kind != "mu_plugin"):
                        continue
                    try:
                        abs_path = _resolve_rollback_abs(site.files_root, kind, slug, rel)
                        if (
                            orig_transport == "sftp_deploy"
                            and not Path(abs_path).exists()
                            and not Path(abs_path).parent.exists()
                        ):
                            continue
                        checked = True
                        curr_bytes = transport.read_bytes(abs_path)
                    except (PathRejected, TransportError, ValueError):
                        checked = True
                        curr_bytes = None
                    expected = snap["after_files"].get(rel)
                    if curr_bytes != expected:
                        return True, f"Filen {rel} har ändrats sedan {record['change_id']}.", False, "drift_detected"
        elif site is not None and not is_mock_mode():
            if orig_transport == "sftp_deploy" and bridge_client is None:
                from ecom_ops.integrations.wp.sftp_deploy_transport import (
                    SshDeployTransport,
                    deploy_ssh_enabled,
                )

                deploy_overlay = load_deploy_overlay(self.data_dir).get(site.id, {})
                has_deploy_ssh = (
                    deploy_ssh_enabled()
                    and str(deploy_overlay.get("deploy_ssh_user") or "").strip().casefold().endswith("-wp-deployer")
                    and stored_deploy_key_file(self.data_dir, site.id).is_file()
                )
                if not has_deploy_ssh:
                    return False, "Driftkontroll hoppades över (SFTP-deployer ej konfigurerad).", False, "drift_unknown"
                dt = SshDeployTransport(site, self.data_dir)
                dt_root = dt.files_root or site.files_root
                kind = str(meta.get("kind") or "theme")
                slug = str(meta.get("slug") or "")
                try:
                    with dt._session() as sftp:
                        for entry in snap.get("entries") or []:
                            rel = str(entry.get("path") or "")
                            if not rel or (not slug and kind != "mu_plugin"):
                                continue
                            checked = True
                            abs_path = _resolve_rollback_abs(dt_root, kind, slug, rel)
                            try:
                                dt._check_chain_no_symlink(sftp, abs_path)
                                with sftp.open(abs_path, "rb") as fh:
                                    curr_bytes: bytes | None = fh.read()
                            except FileNotFoundError:
                                curr_bytes = None
                            except PathRejected as exc:
                                return (
                                    False,
                                    f"Ogiltig filsökväg vid SFTP-driftkontroll ({exc}).",
                                    True,
                                    "drift_unknown",
                                )
                            expected = snap["after_files"].get(rel)
                            if curr_bytes != expected:
                                return True, f"Filen {rel} har ändrats sedan {record['change_id']}.", False, "drift_detected"
                    if checked:
                        return False, "", False, "no_drift"
                    return False, "Driftkontroll hoppades över (inga filer att kontrollera).", False, "drift_unknown"
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa fil via SFTP för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )

            from ecom_ops.integrations.wp.bridge_client import (
                bridge_client_for_site,
                bridge_enabled,
            )

            bc = bridge_client or (bridge_client_for_site(site) if bridge_enabled() else None)
            if bc is None or not hasattr(bc, "get_snapshot"):
                return False, "Driftkontroll hoppades över i live-läge.", False, "drift_unknown"
            import base64

            kind = str(meta.get("kind") or "theme")
            slug = str(meta.get("slug") or "")
            snap_kind = (
                "theme_file"
                if kind == "theme"
                else ("mu_plugin_file" if kind == "mu_plugin" else "plugin_file")
            )
            for entry in snap.get("entries") or []:
                rel = str(entry.get("path") or "")
                if not rel:
                    continue
                checked = True
                try:
                    live_snap = bc.get_snapshot(kind=snap_kind, slug=slug, path=rel)
                except Exception as exc:
                    return (
                        False,
                        f"Kunde inte läsa fil {rel} via Bridge för driftkontroll ({type(exc).__name__}).",
                        True,
                        "drift_unknown",
                    )
                curr_bytes = (
                    base64.b64decode(str(live_snap.get("content") or ""))
                    if live_snap.get("exists")
                    else None
                )
                expected = snap["after_files"].get(rel)
                if curr_bytes != expected:
                    return True, f"Filen {rel} har ändrats sedan {record['change_id']}.", False, "drift_detected"
        del domain
        if checked:
            return False, "", False, "no_drift"
        return False, "Driftkontroll hoppades över (läsbar filtransport saknas).", False, "drift_unknown"

    def _apply_reverse(
        self,
        record: dict[str, Any],
        snap: dict[str, Any],
        *,
        site: Site | None,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        deploy_transport: Any = None,
        used: dict[str, Any] | None = None,
        attempt_id: str = "",
    ) -> dict[str, Any]:
        cat = record["category"]
        meta = record.get("metadata") or {}
        domain = meta.get("domain") or None
        use_mock = is_mock_mode()
        used = used if used is not None else {}
        clean_attempt = re.sub(r"[^A-Za-z0-9_-]", "", str(attempt_id or record["change_id"]))
        rb_change_id = f"rb-{clean_attempt}"[:48]
        if len(rb_change_id) < 4:
            rb_change_id = f"rb-{re.sub(r'[^A-Za-z0-9_-]', '', str(record['change_id']))}"[:48]

        if snap["kind"] == "entity":
            before = dict(snap.get("before") or {})
            after = dict(snap.get("after") or {})
            if cat in {"product", "staging_product_deploy"}:
                woo = woo_client or self._woo_client(site, domain=domain, use_mock=use_mock)
                used["woo"] = woo
                pid = str(meta.get("product_id") or record["target_ref"].split(":")[-1])
                fields = {k: v for k, v in before.items() if v is not None and k != "id"}
                if not fields:
                    raise ValueError("MissingBeforeSnapshot")
                write_kwargs = self._product_rollback_write_kwargs(woo, pid, fields)
                woo.update_product(pid, fields, **write_kwargs)
                return {"transport": "woo_rest", "live_calls": not use_mock}

            if cat == "product_variation":
                woo = woo_client or self._woo_client(site, domain=domain, use_mock=use_mock)
                used["woo"] = woo
                pid = str(meta.get("product_id") or "")
                vid = str(meta.get("variation_id") or record["target_ref"].split(":")[-1])
                fields = {k: v for k, v in before.items() if v is not None and k != "id"}
                if not pid or not fields:
                    raise ValueError("MissingBeforeSnapshot")
                sale_raw = fields.get("sale_price")
                woo.update_product_variation(
                    pid,
                    vid,
                    fields,
                    allow_empty=True,
                    allow_sale_price_write=bool(
                        sale_raw is not None and str(sale_raw).strip() != ""
                    ),
                )
                return {"transport": "woo_rest", "live_calls": not use_mock}

            if cat == "order":
                woo = woo_client or self._woo_client(site, domain=domain, use_mock=use_mock)
                used["woo"] = woo
                oid = str(meta.get("order_id") or record["target_ref"].split(":")[-1])
                prev_status = str(before.get("status") or "").strip()
                if not prev_status:
                    raise ValueError("Missing previous order status in snapshot")
                woo.update_order_status(oid, prev_status)
                return {"transport": "woo_rest", "live_calls": not use_mock}

            if cat in {"staging_page_deploy", "page_draft"}:
                iid = str(meta.get("item_id") or record["target_ref"].split(":")[-1])
                existed = before.get("exists") is True or str(before.get("exists")) == "True"
                was_created = before.get("exists") is False or str(before.get("exists")) == "False"
                if cat == "page_draft":
                    if not before or (not existed and not was_created):
                        raise ValueError("Draft-skapande kräver manuell papperskorg i wp-admin.")
                    if was_created and str(after.get("status") or "").strip().lower() != "publish":
                        raise ValueError("Draft-skapande kräver manuell papperskorg i wp-admin.")
                    if existed and before.get("id"):
                        iid = str(before["id"])
                if not was_created:
                    # Existing page updated: restore real prior fields (never clobber with <p></p>).
                    target_title = before.get("title")
                    target_content = before.get("content")
                    target_status = before.get("status")
                    if target_title is None and target_content is None and target_status is None:
                        raise ValueError("MissingBeforeSnapshot")
                    restore_status = str(target_status or "draft")
                    target_slug = str(
                        before.get("slug") or after.get("slug") or meta.get("slug") or ""
                    )
                    target_css: str | None = (
                        str(before["page_css"]) if "page_css" in before and before["page_css"] is not None else None
                    )
                    target_template: str | None = (
                        str(before["page_template"])
                        if "page_template" in before and before["page_template"] is not None
                        else None
                    )
                else:
                    # Newly created page: demote to draft while keeping content intact.
                    restore_status = "draft"
                    target_title = after.get("title")
                    target_content = after.get("content")
                    target_slug = str(after.get("slug") or meta.get("slug") or "")
                    target_css = None
                    target_template = None

                use_bridge = record.get("transport") == "bridge" or bridge_client is not None
                if use_bridge and wp_client is None:
                    bc = self._resolve_bridge_client(
                        site,
                        bridge_client,
                        use_mock=use_mock,
                        missing_msg="Ingen aktiv Bridge-transport för sidåterställning.",
                    )
                    used["bridge"] = bc
                    allow_prod_pub = bool(
                        restore_status == "publish"
                        and site is not None
                        and site.environment == "production"
                    )
                    page_kw: dict[str, Any] = {}
                    if restore_status.strip().lower() != "publish" and accepts_kwarg(
                        bc.pages_upsert, "allow_status_downgrade"
                    ):
                        page_kw["allow_status_downgrade"] = True
                    res = bc.pages_upsert(
                        slug=target_slug,
                        title=str(target_title if target_title is not None else (target_slug or f"page-{iid}")),
                        content=str(target_content if target_content is not None else "<p></p>"),
                        page_css=target_css,
                        status=restore_status,
                        page_id=int(iid) if iid.isdigit() else None,
                        page_template=target_template,
                        allow_prod_publish=allow_prod_pub,
                        change_id=rb_change_id,
                        **page_kw,
                    )
                    if not isinstance(res, dict) or not res.get("ok"):
                        _raise_bridge_rpc_failure(
                            res,
                            default_message="BridgePageRollbackFailed",
                            default_code="BridgePageRollbackFailed",
                        )
                    return {"transport": "bridge", "live_calls": bool(getattr(bc, "is_live", not use_mock))}

                wp = wp_client or self._wp_client(site, domain=domain, use_mock=use_mock)
                used["wp"] = wp
                wp.update_page(
                    iid,
                    title=target_title if not was_created else None,
                    content=target_content if not was_created else None,
                    status=restore_status,
                    page_template=target_template if not was_created else None,
                    allow_empty=True,
                    max_content_len=524_288,
                )
                return {"transport": "wp_rest", "live_calls": not use_mock}

            if cat in {"page", "post"}:
                wp = wp_client or self._wp_client(site, domain=domain, use_mock=use_mock)
                used["wp"] = wp
                iid = str(meta.get("item_id") or record["target_ref"].split(":")[-1])
                title_v = before.get("title")
                content_v = before.get("content")
                status_v = before.get("status")
                if title_v is None and content_v is None and status_v is None:
                    raise ValueError("MissingBeforeSnapshot")
                if cat == "post":
                    wp.update_post(
                        iid,
                        title=title_v,
                        content=content_v,
                        status=status_v,
                        allow_empty=True,
                        max_content_len=524_288,
                    )
                else:
                    wp.update_page(
                        iid,
                        title=title_v,
                        content=content_v,
                        status=status_v,
                        allow_empty=True,
                        max_content_len=524_288,
                    )
                return {"transport": "wp_rest", "live_calls": not use_mock}

            if cat == "settings":
                wp = wp_client or self._wp_client(site, domain=domain, use_mock=use_mock)
                used["wp"] = wp
                wp.update_site_identity(
                    title=before.get("title"),
                    description=before.get("description"),
                )
                return {"transport": "wp_rest", "live_calls": not use_mock}

            if cat in {"plugin_toggle", "plugin"}:
                from ecom_ops.integrations.wp.bridge_client import (
                    bridge_client_for_site,
                    bridge_enabled,
                )

                plugin_id = str(
                    meta.get("plugin_file")
                    or before.get("plugin_file")
                    or meta.get("plugin")
                    or before.get("plugin")
                    or record["target_ref"].split(":")[-1]
                ).strip()
                if isinstance(before.get("active"), bool):
                    want_active = bool(before["active"])
                else:
                    prev_status = str(before.get("status") or "").strip()
                    if prev_status not in {"active", "inactive"}:
                        raise ValueError("Missing previous plugin status in snapshot")
                    want_active = prev_status == "active"

                orig_transport = str(record.get("transport") or "").strip().lower()
                bc = bridge_client
                if bc is None and site is not None and (
                    orig_transport == "bridge" or (not use_mock and bridge_enabled())
                ):
                    bc = bridge_client_for_site(site)

                if bc is not None:
                    try:
                        res = bc.toggle_plugin(
                            plugin_file=plugin_id,
                            active=want_active,
                            probe_health=True,
                        )
                    except Exception:
                        if orig_transport == "bridge" or bridge_client is not None:
                            raise
                        bc = None
                    else:
                        if not isinstance(res, dict) or not res.get("ok"):
                            _raise_bridge_rpc_failure(
                                res,
                                default_message="Bridge plugin toggle rollback failed",
                                default_code="BridgePluginToggleFailed",
                            )
                        used["bridge"] = bc
                        return {
                            "transport": "bridge",
                            "live_calls": bool(getattr(bc, "is_live", not use_mock)),
                        }

                wp = wp_client or self._wp_client(site, domain=domain, use_mock=use_mock)
                used["wp"] = wp
                wp.set_plugin_status(plugin_id, "active" if want_active else "inactive")
                return {"transport": "wp_rest", "live_calls": not use_mock}

            if cat == "wp_option":
                bc = self._resolve_bridge_client(
                    site, bridge_client, use_mock=use_mock, missing_msg="Bridge krävs för återställning av wp_option."
                )
                used["bridge"] = bc
                options = (
                    dict(before["options"])
                    if isinstance(before.get("options"), dict)
                    else {
                        k: v
                        for k, v in before.items()
                        if k not in {"sha256", "before_sha256", "after_sha256"}
                    }
                )
                if not options:
                    raise ValueError("MissingBeforeSnapshot")
                after_snap = dict(snap.get("after") or {})
                expected_sha = str(
                    after_snap.get("sha256")
                    or after_snap.get("after_sha256")
                    or meta.get("after_sha256")
                    or ""
                ).strip()
                if not expected_sha and hasattr(bc, "get_options"):
                    cur_opts = bc.get_options(keys=list(options.keys()))
                    expected_sha = str((cur_opts or {}).get("sha256") or "").strip()
                res = bc.apply_options(
                    change_id=rb_change_id,
                    options=options,
                    expected_before_sha256=expected_sha,
                )
                if not isinstance(res, dict) or not res.get("ok"):
                    _raise_bridge_rpc_failure(
                        res,
                        default_message="Bridge wp_option rollback failed",
                        default_code="BridgeOptionRollbackFailed",
                    )
                return {
                    "transport": "bridge",
                    "live_calls": bool(getattr(bc, "is_live", not use_mock)),
                }

            if cat == "seo_redirect":
                bc = self._resolve_bridge_client(
                    site,
                    bridge_client,
                    use_mock=use_mock,
                    missing_msg="Bridge krävs för återställning av SEO-omdirigeringar.",
                )
                used["bridge"] = bc
                before_rules = list(before.get("rules") or before.get("redirects") or [])
                after_snap = dict(snap.get("after") or {})
                after_rules = list(after_snap.get("rules") or after_snap.get("redirects") or [])
                reverse_rules: list[dict[str, Any]] = []
                before_sources: set[str] = set()
                for entry in before_rules:
                    if not isinstance(entry, dict) or not entry.get("source"):
                        continue
                    src = str(entry["source"])
                    before_sources.add(src)
                    reverse_rules.append(
                        {
                            "op": str(entry.get("op") or "upsert"),
                            "source": src,
                            "target": str(entry.get("target") or ""),
                            "status_code": int(entry.get("status_code") or 301),
                            "enabled": bool(entry.get("enabled", True)),
                        }
                    )
                for entry in after_rules:
                    if not isinstance(entry, dict) or not entry.get("source"):
                        continue
                    src = str(entry["source"])
                    if src not in before_sources:
                        reverse_rules.append({"op": "delete", "source": src})
                if not reverse_rules:
                    raise ValueError("MissingBeforeSnapshot")
                expected_sha = str(
                    after_snap.get("after_sha256")
                    or after_snap.get("sha256")
                    or meta.get("after_sha256")
                    or ""
                ).strip()
                res = bc.seo_apply_redirects(
                    change_id=rb_change_id,
                    rules=reverse_rules,
                    expected_before_sha256=expected_sha,
                )
                if not isinstance(res, dict) or not res.get("ok"):
                    _raise_bridge_rpc_failure(
                        res,
                        default_message="Bridge seo_redirect rollback failed",
                        default_code="BridgeRedirectRollbackFailed",
                    )
                return {
                    "transport": "bridge",
                    "live_calls": bool(getattr(bc, "is_live", not use_mock)),
                }

            if cat == "theme_styles":
                bc = self._resolve_bridge_client(
                    site,
                    bridge_client,
                    use_mock=use_mock,
                    missing_msg="Bridge krävs för återställning av temastilar.",
                )
                used["bridge"] = bc
                style_kind = str(meta.get("kind") or before.get("kind") or "custom_css").strip() or "custom_css"
                if "content" not in before and "css" not in before:
                    raise ValueError("MissingBeforeSnapshot")
                before_content = str(before["content"] if "content" in before else before.get("css") or "")
                after_snap = dict(snap.get("after") or {})
                expected_sha = str(
                    after_snap.get("sha256")
                    or after_snap.get("after_sha256")
                    or meta.get("after_sha256")
                    or ""
                ).strip()
                res = bc.apply_custom_styles(
                    change_id=rb_change_id,
                    kind=style_kind,
                    content=before_content,
                    expected_before_sha256=expected_sha,
                    probe_health=True,
                )
                if not isinstance(res, dict) or not res.get("ok"):
                    _raise_bridge_rpc_failure(
                        res,
                        default_message="Bridge theme_styles rollback failed",
                        default_code="BridgeThemeStylesRollbackFailed",
                    )
                return {
                    "transport": "bridge",
                    "live_calls": bool(getattr(bc, "is_live", not use_mock)),
                }

            if cat == "plugin_update":
                from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

                bc = bridge_client or (bridge_client_for_site(site) if site is not None else None)
                if bc is None:
                    raise ValueError("Bridge krävs för återställning av plugin-uppdatering.")
                used["bridge"] = bc
                backup_id = str(meta.get("backup_id") or before.get("backup_id") or "").strip()
                plugin_file = str(meta.get("plugin_file") or before.get("plugin_file") or "").strip()
                if not backup_id or not plugin_file:
                    raise ValueError("Missing backup_id or plugin_file in snapshot")
                res = bc.rollback_plugin(
                    change_id=record["change_id"],
                    plugin_file=plugin_file,
                    backup_id=backup_id,
                    probe_health=True,
                )
                if not isinstance(res, dict) or not res.get("ok"):
                    _raise_bridge_rpc_failure(
                        res,
                        default_message="Bridge plugin rollback failed",
                        default_code="BridgePluginRollbackFailed",
                    )
                return {"transport": "bridge", "live_calls": bool(getattr(bc, "is_live", not use_mock))}

            if cat == "plugin_autoupdate":
                from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

                bc = bridge_client or (bridge_client_for_site(site) if site is not None else None)
                if bc is None:
                    raise ValueError("Bridge krävs för återställning av autouppdateringar.")
                used["bridge"] = bc
                before_list = {str(p) for p in list(before.get("auto_update_plugins") or []) if p}
                after_list = {str(p) for p in list((snap.get("after") or {}).get("auto_update_plugins") or []) if p}
                changes: list[dict[str, Any]] = []
                for pf in sorted(before_list - after_list):
                    changes.append({"plugin_file": pf, "enabled": True})
                for pf in sorted(after_list - before_list):
                    changes.append({"plugin_file": pf, "enabled": False})
                if changes:
                    bc.set_plugin_autoupdates(changes=changes)
                return {"transport": "bridge", "live_calls": bool(getattr(bc, "is_live", not use_mock))}

            if cat == "plugin_quarantine":
                if site is None:
                    raise ValueError("UnknownSite for plugin quarantine rollback")
                orig_action = str(meta.get("action") or before.get("action") or "quarantine")
                q_kind = str(meta.get("kind") or before.get("kind") or "plugin")
                q_target = str(meta.get("target") or before.get("target") or "")
                q_name = str(meta.get("quarantine_name") or (snap.get("after") or {}).get("quarantine_name") or "")
                if not q_target:
                    raise ValueError("Missing target in quarantine snapshot")
                if bridge_client is not None:
                    used["bridge"] = bridge_client
                if deploy_transport is not None:
                    used["deploy"] = deploy_transport
                    if orig_action == "quarantine":
                        if q_kind == "mu_plugin":
                            deploy_transport.unquarantine_mu_plugin(q_target, quarantine_name=q_name)
                        else:
                            deploy_transport.unquarantine_plugin(q_target, quarantine_name=q_name)
                    else:
                        if q_kind == "mu_plugin":
                            deploy_transport.quarantine_mu_plugin(q_target)
                        else:
                            deploy_transport.quarantine_plugin(q_target)
                    return {"transport": "sftp_deploy", "live_calls": not use_mock}
                if use_mock:
                    from ecom_ops.wp_ops.plugin_service import PluginOpsService

                    svc = PluginOpsService(data_dir=self.data_dir, registry_path=self.registry_path)
                    used["local"] = svc._mock_local_tree(site)
                    if orig_action == "quarantine":
                        svc._mock_unquarantine(site, q_target, quarantine_name=q_name, kind=q_kind)
                    else:
                        svc._mock_quarantine(site, q_target, kind=q_kind)
                    return {"transport": "local_mock", "live_calls": False}
                from ecom_ops.integrations.wp.sftp_deploy_transport import (
                    SshDeployTransport,
                    deploy_ssh_enabled,
                )

                if not deploy_ssh_enabled():
                    raise ValueError("Deploy SFTP är inte aktiverad för karantän-rollback.")
                dt = SshDeployTransport(site, self.data_dir)
                used["deploy"] = dt
                if orig_action == "quarantine":
                    if q_kind == "mu_plugin":
                        dt.unquarantine_mu_plugin(q_target, quarantine_name=q_name)
                    else:
                        dt.unquarantine_plugin(q_target, quarantine_name=q_name)
                else:
                    if q_kind == "mu_plugin":
                        dt.quarantine_mu_plugin(q_target)
                    else:
                        dt.quarantine_plugin(q_target)
                return {"transport": "sftp_deploy", "live_calls": True}

            if cat == "plugin_rollback":
                if meta.get("recovery_action") == "deactivate" and "active" in before:
                    from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

                    bc = bridge_client or (bridge_client_for_site(site) if site is not None else None)
                    if bc is None:
                        raise ValueError("Bridge krävs för att återaktivera plugin.")
                    used["bridge"] = bc
                    plugin_file = str(meta.get("plugin_file") or before.get("plugin_file") or "")
                    res = bc.toggle_plugin(
                        plugin_file=plugin_file,
                        active=bool(before.get("active")),
                        probe_health=True,
                    )
                    if not isinstance(res, dict) or not res.get("ok"):
                        _raise_bridge_rpc_failure(
                            res,
                            default_message="Bridge plugin toggle rollback failed",
                            default_code="BridgePluginToggleFailed",
                        )
                    return {"transport": "bridge", "live_calls": bool(getattr(bc, "is_live", not use_mock))}
                raise ValueError("Plugin rollback entry cannot be rolled back automatically.")

            if cat == "seo_meta":
                ref_parts = str(record.get("target_ref") or "").split(":")
                obj_type = str(
                    meta.get("object_type")
                    or before.get("object_type")
                    or (ref_parts[0] if len(ref_parts) >= 2 else "product")
                ).strip().lower()
                obj_id = int(str(meta.get("object_id") or before.get("object_id") or ref_parts[-1]))
                after = dict(snap.get("after") or {})
                all_seo_keys = (
                    set(_SEO_META_ROLLBACK_FIELDS)
                    | set(_SEO_WOO_REST_FIELDS)
                    | set(_SEO_WP_REST_FIELDS)
                )
                if after:
                    changed: dict[str, Any] = {
                        k: before[k]
                        for k in all_seo_keys
                        if k in before and before[k] is not None and k in after and before[k] != after.get(k)
                    }
                    if not changed:
                        changed = {
                            k: before[k]
                            for k in all_seo_keys
                            if k in before and before[k] is not None and before[k] != after.get(k)
                        }
                else:
                    changed = {
                        k: before[k]
                        for k in all_seo_keys
                        if k in before and before[k] is not None
                    }
                # Never send an empty slug (PHP class-seo.php rejects empty slug with HTTP 400 on drafts).
                if "slug" in changed and not str(changed["slug"] or "").strip():
                    changed.pop("slug", None)
                if not changed:
                    raise ValueError("MissingBeforeSnapshot")

                seo_plugin_changed = {k: v for k, v in changed.items() if k in _SEO_PLUGIN_ONLY_FIELDS}
                bridge_fields = {k: v for k, v in changed.items() if k in _SEO_META_ROLLBACK_FIELDS}
                extra_content_fields = {k: v for k, v in changed.items() if k not in _SEO_META_ROLLBACK_FIELDS}

                from ecom_ops.integrations.wp.bridge_client import (
                    bridge_client_for_site,
                    bridge_enabled,
                )

                orig_transport = str(record.get("transport") or "").strip().lower()
                prefer_rest_only = (
                    bridge_client is None
                    and orig_transport in {"woo_rest", "wp_rest"}
                    and not seo_plugin_changed
                )
                bc = None
                if not prefer_rest_only:
                    bc = bridge_client or (
                        bridge_client_for_site(site)
                        if (site is not None and (use_mock or bridge_enabled()))
                        else None
                    )
                if seo_plugin_changed and bc is None:
                    raise ValueError(
                        "Bridge krävs för återställning av SEO-plugin-metadata (kan inte återställas via REST)."
                    )

                transports_used: list[str] = []
                live_used = False
                if bc is not None and bridge_fields:
                    term_tax = (
                        str(meta.get("taxonomy") or before.get("taxonomy") or after.get("taxonomy") or "")
                        .strip()
                        .lower()
                        or None
                    )
                    meta_kw: dict[str, Any] = {}
                    if obj_type == "term" and term_tax:
                        meta_kw["taxonomy"] = term_tax
                    res = bc.seo_update_meta(
                        change_id=rb_change_id,
                        object_type=obj_type,
                        object_id=obj_id,
                        fields=bridge_fields,
                        **meta_kw,
                    )
                    if not isinstance(res, dict) or not res.get("ok"):
                        _raise_bridge_rpc_failure(
                            res,
                            default_message="Bridge SEO meta rollback failed",
                            default_code="BridgeSeoMetaRollbackFailed",
                        )
                    used["bridge"] = bc
                    transports_used.append("bridge")
                    live_used = live_used or bool(getattr(bc, "is_live", not use_mock))

                rest_needed = extra_content_fields if "bridge" in transports_used else changed
                if rest_needed:
                    if obj_type == "product":
                        woo_fields = {
                            k: rest_needed[k]
                            for k in _SEO_WOO_REST_FIELDS
                            if k in rest_needed and rest_needed[k] is not None
                        }
                        if "title" in rest_needed and "name" not in woo_fields:
                            woo_fields["name"] = rest_needed["title"]
                        if woo_fields:
                            woo = woo_client or self._woo_client(site, domain=domain, use_mock=use_mock)
                            used["woo"] = woo
                            woo.update_product(str(obj_id), woo_fields, allow_empty=True)
                            transports_used.append("woo_rest")
                            live_used = live_used or (not use_mock)
                    elif obj_type in {"page", "post"}:
                        wp_fields = {
                            k: rest_needed[k]
                            for k in _SEO_WP_REST_FIELDS
                            if k in rest_needed and rest_needed[k] is not None
                        }
                        if wp_fields:
                            wp = wp_client or self._wp_client(site, domain=domain, use_mock=use_mock)
                            used["wp"] = wp
                            if obj_type == "post":
                                wp.update_post(
                                    str(obj_id),
                                    title=wp_fields.get("title"),
                                    content=wp_fields.get("content"),
                                    excerpt=wp_fields.get("excerpt"),
                                    slug=wp_fields.get("slug"),
                                    allow_empty=True,
                                    max_content_len=524_288,
                                )
                            else:
                                wp.update_page(
                                    str(obj_id),
                                    title=wp_fields.get("title"),
                                    content=wp_fields.get("content"),
                                    excerpt=wp_fields.get("excerpt"),
                                    slug=wp_fields.get("slug"),
                                    allow_empty=True,
                                    max_content_len=524_288,
                                )
                            transports_used.append("wp_rest")
                            live_used = live_used or (not use_mock)

                if not transports_used:
                    raise ValueError("Bridge krävs för återställning av SEO-metadata.")
                return {
                    "transport": "+".join(transports_used) if len(transports_used) > 1 else transports_used[0],
                    "live_calls": live_used,
                }

            if cat == "media_alt":
                ref_parts = str(record.get("target_ref") or "").split(":")
                mid = int(str(meta.get("media_id") or before.get("media_id") or ref_parts[-1]))
                fields = {
                    k: before[k]
                    for k in _MEDIA_ALT_ROLLBACK_FIELDS
                    if k in before and before[k] is not None
                }
                if not fields:
                    raise ValueError("MissingBeforeSnapshot")

                if bridge_client is not None or record.get("transport") == "bridge":
                    from ecom_ops.integrations.wp.bridge_client import (
                        bridge_client_for_site,
                        bridge_enabled,
                    )

                    bc = bridge_client or (
                        bridge_client_for_site(site)
                        if (site is not None and (use_mock or bridge_enabled()))
                        else None
                    )
                    if bc is not None:
                        res = bc.seo_update_media(
                            change_id=rb_change_id,
                            media_id=mid,
                            fields=fields,
                        )
                        if not isinstance(res, dict) or not res.get("ok"):
                            _raise_bridge_rpc_failure(
                                res,
                                default_message="Bridge media rollback failed",
                                default_code="BridgeMediaRollbackFailed",
                            )
                        used["bridge"] = bc
                        return {"transport": "bridge", "live_calls": bool(getattr(bc, "is_live", not use_mock))}

                wp = wp_client or self._wp_client(site, domain=domain, use_mock=use_mock)
                used["wp"] = wp
                wp.update_media(
                    mid,
                    alt_text=fields.get("alt_text"),
                    title=fields.get("title"),
                    caption=fields.get("caption"),
                    description=fields.get("description"),
                    allow_empty=True,
                )
                return {"transport": "wp_rest", "live_calls": not use_mock}

            if cat in _I18N_CATEGORIES:
                bc = self._resolve_bridge_client(
                    site,
                    bridge_client,
                    use_mock=use_mock,
                    missing_msg=f"Bridge krävs för återställning av {cat}.",
                )
                used["bridge"] = bc
                bridge_change_id = str(
                    meta.get("bridge_change_id")
                    or after.get("bridge_change_id")
                    or after.get("change_id")
                    or before.get("bridge_change_id")
                    or record["change_id"]
                ).strip()
                if not bridge_change_id:
                    raise ValueError("Missing bridge_change_id for i18n rollback")
                res = bc.rollback_snapshot(bridge_change_id, probe_health=True)
                if not isinstance(res, dict) or not res.get("ok"):
                    _raise_bridge_rpc_failure(
                        res,
                        default_message=f"Bridge {cat} rollback failed",
                        default_code="BridgeSnapshotRollbackFailed",
                    )
                return {
                    "transport": "bridge",
                    "live_calls": bool(getattr(bc, "is_live", not use_mock)),
                }

            raise ValueError(f"Unsupported entity rollback category: {cat}")

        # File / workspace rollback
        if site is None:
            raise ValueError("UnknownSite for file rollback")
        entries = list(snap.get("entries") or [])
        first_entry = entries[0] if entries and isinstance(entries[0], dict) else {}
        ref_parts = str(record.get("target_ref") or "").split(":")
        ref_kind = ref_parts[0] if len(ref_parts) >= 2 and ref_parts[0] in {"theme", "plugin", "mu_plugin"} else ""
        ref_slug = ref_parts[1] if len(ref_parts) >= 2 and ref_parts[0] in {"theme", "plugin", "mu_plugin"} else ""
        kind = str(meta.get("kind") or first_entry.get("kind") or ref_kind or "theme")
        slug = str(meta.get("slug") or first_entry.get("slug") or ref_slug or "")
        before_files = dict(snap.get("before_files") or {})
        reverse_entries: list[dict[str, Any]] = []
        for entry in entries:
            rel = str(entry.get("path") or "")
            was_present = bool(entry.get("before_present"))
            rev_op = "updated" if was_present else "deleted"
            reverse_entries.append({"path": rel, "op": rev_op})

        if deploy_transport is not None:
            dt_root = getattr(deploy_transport, "files_root", "") or site.files_root
            created = [e["path"] for e in entries if not e.get("before_present")]
            files_abs = {
                _resolve_rollback_abs(dt_root, kind, slug, rel): data
                for rel, data in before_files.items()
            }
            created_abs = [_resolve_rollback_abs(dt_root, kind, slug, rel) for rel in created]
            deploy_transport.rollback_bundle(files_abs, created_abs)
            used["deploy"] = deploy_transport
            _best_effort_bridge_cache_flush(site, bridge_client)
            return {"transport": "sftp_deploy", "live_calls": not use_mock, "reverse_entries": reverse_entries}

        if bridge_client is not None:
            rb_res = bridge_client.rollback(
                change_id=record["change_id"],
                kind=kind,
                slug=slug,
                entries=reverse_entries,
                files=before_files,
            )
            if isinstance(rb_res, dict) and rb_res.get("ok") is False:
                _raise_bridge_rpc_failure(
                    rb_res,
                    default_message="BridgeRollbackFailed",
                    default_code="BridgeRollbackFailed",
                )
            used["bridge"] = bridge_client
            return {
                "transport": "bridge",
                "live_calls": bool(getattr(bridge_client, "is_live", not use_mock)),
                "reverse_entries": reverse_entries,
            }

        if use_mock:
            if record.get("transport") == "bridge":
                from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

                mock_bc = bridge_client_for_site(site)
                if mock_bc is not None:
                    rb_res = mock_bc.rollback(
                        change_id=record["change_id"],
                        kind=kind,
                        slug=slug,
                        entries=reverse_entries,
                        files=before_files,
                    )
                    if isinstance(rb_res, dict) and rb_res.get("ok") is False:
                        _raise_bridge_rpc_failure(
                            rb_res,
                            default_message="BridgeRollbackFailed",
                            default_code="BridgeRollbackFailed",
                        )
                    used["bridge"] = mock_bc
                    return {
                        "transport": "bridge",
                        "live_calls": False,
                        "reverse_entries": reverse_entries,
                    }
            from ecom_ops.integrations.wp_files_ssh import build_file_transport

            transport = build_file_transport(site, self.data_dir)
            if not isinstance(transport, LocalTree) or transport_is_remote(transport):
                raise ValueError("LocalTree required for mock rollback")
            for entry in entries:
                rel = str(entry.get("path") or "")
                abs_path = _resolve_rollback_abs(site.files_root, kind, slug, rel)
                if entry.get("before_present"):
                    data = before_files[rel]
                    local_dest = transport._local_checked(abs_path)
                    if local_dest.is_file():
                        transport.write_bytes(abs_path, data)
                    else:
                        transport.create_bytes(abs_path, data, overwrite=True)
                else:
                    local_dest = transport._local_checked(abs_path)
                    if local_dest.is_file():
                        local_dest.unlink()
            used["local"] = transport
            return {"transport": "local_mock", "live_calls": False, "reverse_entries": reverse_entries}

        # Live file rollback: prefer dedicated SFTP deployer only when configured for site, else Bridge
        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site, bridge_enabled
        from ecom_ops.integrations.wp.sftp_deploy_transport import (
            SshDeployTransport,
            deploy_ssh_enabled,
        )

        deploy_overlay = load_deploy_overlay(self.data_dir).get(site.id, {})
        has_deploy_ssh = (
            deploy_ssh_enabled()
            and str(deploy_overlay.get("deploy_ssh_user") or "").strip().casefold().endswith("-wp-deployer")
            and stored_deploy_key_file(self.data_dir, site.id).is_file()
        )
        if has_deploy_ssh:
            dt = SshDeployTransport(site, self.data_dir)
            dt_root = dt.files_root or site.files_root
            files_abs = {
                _resolve_rollback_abs(dt_root, kind, slug, rel): data
                for rel, data in before_files.items()
            }
            created_abs = [
                _resolve_rollback_abs(dt_root, kind, slug, e["path"])
                for e in entries
                if not e.get("before_present")
            ]
            dt.rollback_bundle(files_abs, created_abs)
            used["deploy"] = dt
            _best_effort_bridge_cache_flush(site, bridge_client)
            return {"transport": "sftp_deploy", "live_calls": True, "reverse_entries": reverse_entries}

        if bridge_enabled():
            bc = bridge_client_for_site(site)
            if bc is not None:
                rb_res = bc.rollback(
                    change_id=record["change_id"],
                    kind=kind,
                    slug=slug,
                    entries=reverse_entries,
                    files=before_files,
                )
                if isinstance(rb_res, dict) and rb_res.get("ok") is False:
                    _raise_bridge_rpc_failure(
                        rb_res,
                        default_message="BridgeRollbackFailed",
                        default_code="BridgeRollbackFailed",
                    )
                used["bridge"] = bc
                return {"transport": "bridge", "live_calls": True, "reverse_entries": reverse_entries}

        raise ValueError("Ingen live-rollbacktransport (AZOM_WP_DEPLOY_SSH / AZOM_WP_BRIDGE_ENABLED) är aktiverad.")

    @staticmethod
    def _product_rollback_write_kwargs(woo: Any, pid: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Choose ``update_product`` kwargs up front for a rollback, keeping Omnibus guards.

        Restoring a non-empty ``sale_price`` requires the explicit ``allow_sale_price_write`` opt-in of
        the WooCommerce client. It is only granted when the restored value comes from the verified
        snapshot (caller already checked the digest) and stays strictly below the regular price that
        will be in effect after the rollback (restored ``regular_price`` or the current one).
        """
        kwargs: dict[str, Any] = {"allow_empty": True}
        sale_raw = fields.get("sale_price")
        if sale_raw is None or str(sale_raw).strip() == "":
            return kwargs
        regular_raw = fields.get("regular_price")
        if regular_raw is None or str(regular_raw).strip() == "":
            try:
                current = _normalize_product_dict(woo.get_product(pid), ("regular_price",))
            except Exception as exc:
                raise ValueError(
                    f"OmnibusGuard: kunde inte läsa ordinarie pris för produkt #{pid} "
                    f"({type(exc).__name__}) — kampanjpriset återställs inte."
                ) from exc
            regular_raw = current.get("regular_price")
        try:
            sale_dec = Decimal(str(sale_raw).strip())
            reg_dec = Decimal(str(regular_raw).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(
                f"OmnibusGuard: ogiltigt pris för produkt #{pid} — kampanjpriset återställs inte."
            ) from exc
        if sale_dec >= reg_dec:
            raise ValueError(
                f"OmnibusGuard: kampanjpris {sale_dec} måste vara lägre än ordinarie pris {reg_dec} "
                f"för produkt #{pid} — kampanjpriset återställs inte."
            )
        if not accepts_kwarg(woo.update_product, "allow_sale_price_write"):
            raise ValueError(
                "SalePriceRollbackUnsupported: WooCommerce-klienten stöder inte uttrycklig kampanjprisskrivning."
            )
        kwargs["allow_sale_price_write"] = True
        return kwargs

    @staticmethod
    def _resolve_bridge_client(
        site: Site | None,
        bridge_client: Any,
        *,
        use_mock: bool,
        missing_msg: str,
    ) -> Any:
        from ecom_ops.integrations.wp.bridge_client import (
            bridge_client_for_site,
            bridge_enabled,
        )

        bc = bridge_client or (
            bridge_client_for_site(site)
            if (site is not None and (use_mock or bridge_enabled()))
            else None
        )
        if bc is None:
            raise ValueError(missing_msg)
        return bc

    @staticmethod
    def _woo_client(site: Site | None, *, domain: str | None, use_mock: bool) -> Any:
        from ecom_ops.integrations import woocommerce as woo_mod

        if site is not None:
            ctx = build_verified_site_context(site, domain=domain)
            if not use_mock:
                client = ctx.woo_client(use_mock=False)
                if client is None:
                    prefix = (
                        "Staging WooCommerce-klient"
                        if site.environment == "staging"
                        else "WooCommerce-klient"
                    )
                    raise ValueError(
                        f"{prefix} saknar isolerade nycklar för {site.id} (WOO_SECRET_*)."
                    )
                return client
            site_patched = _is_monkeypatched(
                woo_mod.woo_client_for_site,
                "ecom_ops.integrations.woocommerce",
                "woo_client_for_site",
            )
            env_patched = _is_monkeypatched(
                woo_mod.client_from_env,
                "ecom_ops.integrations.woocommerce",
                "client_from_env",
            )
            if site.environment == "staging" and not (env_patched and not site_patched):
                client = woo_mod.woo_client_for_site(site, use_mock=True, fallback_to_env=False)
                if client is None:
                    raise ValueError(
                        f"Staging WooCommerce-klient saknar isolerade nycklar för {site.id} (WOO_SECRET_*)."
                    )
                return client
            if not (env_patched and not site_patched):
                client = woo_mod.woo_client_for_site(site, use_mock=True, fallback_to_env=False)
                if client is not None:
                    return client
        elif not use_mock:
            raise ValueError(
                "WooCommerce-klient kan inte bindas utan verifierad sajt i live-läge."
            )
        return woo_mod.client_from_env(use_mock=use_mock, domain=domain)

    @staticmethod
    def _wp_client(site: Site | None, *, domain: str | None, use_mock: bool) -> Any:
        from ecom_ops.integrations import wp_client_from_env
        from ecom_ops.integrations.wp import component_reads as comp_mod

        wp_client_for_site = comp_mod._facade_attr(
            "wp_client_for_site", comp_mod.wp_client_for_site
        )

        if not use_mock:
            if site is None:
                raise ValueError(
                    "WordPress-klient kan inte bindas utan verifierad sajt i live-läge."
                )
            env_lower = str(getattr(site, "environment", "") or "").strip().lower()
            ctx = build_verified_site_context(site, domain=domain)
            if env_lower == "staging":
                per_site = ctx.wp_client(use_mock=False)
                if per_site is None:
                    raise ValueError(
                        f"Staging WordPress-klient saknar isolerad hemlighet ({site.secret_ref}) för {site.id}."
                    )
                return per_site
            req_mkt = str(domain or "").strip().lower().removeprefix("azom.")
            site_mkt = (
                site.resolved_market().strip().lower()
                if hasattr(site, "resolved_market") and callable(site.resolved_market)
                else ""
            )
            if req_mkt in {"no", "se", "dk", "fi"} and site_mkt and req_mkt != site_mkt:
                raise DirectWritePolicyError(
                    f"Marknad/domän '{domain}' matchar inte sajt '{site.id}' ({site_mkt}) (SiteDomainMismatch) — ingen ändring utfördes."
                )
            per_site = ctx.wp_client(use_mock=False)
            if per_site is not None:
                return per_site
            eff_mkt = site_mkt or (req_mkt if req_mkt in {"no", "se", "dk", "fi"} else "")
            if (
                eff_mkt in {"no", "se", "dk", "fi"}
                and os.environ.get(f"WP_USERNAME_{eff_mkt.upper()}", "").strip()
                and os.environ.get(f"WP_APP_PASSWORD_{eff_mkt.upper()}", "").strip()
            ):
                return wp_client_from_env(
                    base_url=str(site.canonical_url) if site.canonical_url else None,
                    use_mock=False,
                    domain=eff_mkt,
                )
            raise ValueError(
                f"WordPress-klient saknar isolerad hemlighet ({site.secret_ref}) för {site.id}."
            )
        if site is not None:
            site_patched = _is_monkeypatched(
                wp_client_for_site,
                "ecom_ops.integrations.wp.component_reads",
                "wp_client_for_site",
            )
            if site_patched:
                per_site = wp_client_for_site(site, use_mock=True, fallback_to_env=False)
                if per_site is not None:
                    return per_site
        return wp_client_from_env(
            base_url=None,
            use_mock=use_mock,
            domain=domain,
        )


__all__ = ["ChangeRollbackService"]
