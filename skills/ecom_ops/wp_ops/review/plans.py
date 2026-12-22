"""Slim ``ReviewPlans`` orchestrator and canonical public read-model API.

Delegates persistence to ``review.store``, checks to ``review.check_executor``,
previews to ``review.preview_coordinator``, and HITL deploys to ``review.deploy``.
"""

from __future__ import annotations

import base64
import contextlib
import difflib
import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.audit import log_action
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.wp_ops.config import data_dir_path
from ecom_ops.wp_ops.file_paths import (
    ALLOWED_EXTENSIONS,
    MAX_FILE_BYTES,
    SEGMENT_RE,
    SKIP_DIRS,
    PathRejected,
    TransportError,
    resolve_dir,
    resolve_file,
    sensitive_relative,
)
from ecom_ops.wp_ops.file_transport import transport_list_entries, transport_open_batch
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.pii import (
    _DK_CPR_RE,
    _EMAIL_IN_TEXT_RE,
    _NO_FODSELSNUMMER_RE,
    _NORDIC_PHONE_RE,
    _SE_PERSONNUMMER_RE,
)
from ecom_ops.wp_ops.registry import load_sites, site_by_id
from ecom_ops.wp_ops.review import (
    check_executor,
    deploy,
    preview_coordinator,
)
from ecom_ops.wp_ops.review.risk import text_is_review_approval, tree_risk
from ecom_ops.wp_ops.review.runner import SandboxGate
from ecom_ops.wp_ops.review.scaffolds import (
    child_skeleton,
    mu_plugin_skeleton,
    plugin_skeleton,
    scaffold_work,
)
from ecom_ops.wp_ops.review.store import (
    _FORK_BLOCKED_STATUSES,
    _MAX_RESEARCH_IDS,
    _NON_EDITABLE,
    _NON_EXPIRING_STATUSES,
    _PREVIEW_TTL,
    _PROTECTED_STAGING_OR_LIVE_STATUSES,
    _TERMINAL,
    _TTL,
    PlanStore,
    _clean_variant_group,
    _fail,
    _generation,
    _ok,
    _prepared,
    _resolve_parent_theme,
    _unified,
    effective_expires_at,
    normalize_research_ids,
    public_plan,
    same_target,
)
from ecom_ops.wp_ops.review.workspace_io import (
    PLAN_ID,
    RESEARCH_ID,
    SLUG,
    ReviewError,
    VerifiedPlugin,
    VerifiedTheme,
    _prune_empty_dirs,
    _resolve_work_target,
    copy_research_dir,
    iter_files,
    new_plan_id,
    place_work_file,
    restore_work_from_base,
    site_plugin_slug,
    tree_hash,
    workspace_root,
    write_diff,
    write_manifest,
    write_research_snapshot,
    write_tree,
)
from ecom_ops.wp_ops.review.workspace_ops import (
    apply_work_changes,
    bulk_replace_work,
    create_work_file,
    list_work_changes,
    list_work_files,
    patch_work_file,
    read_work_file,
    theme_json_work,
    work_diff,
)
from ecom_ops.wp_ops.store import atomic_write_text

_LAST_AGENT_EDIT_MAX_BYTES = 256 * 1024


def _write_last_agent_edit_snapshot(
    root: Path,
    *,
    action: str,
    actor: str,
    before_work_sha256: str,
    after_work_sha256: str,
    pre_files: dict[str, bytes],
    post_files: dict[str, bytes],
) -> None:
    """Persist a bounded per-edit undo snapshot under ``artifacts/last_agent_edit.json``."""
    snap_path = root / "artifacts" / "last_agent_edit.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    touched: list[dict[str, Any]] = []
    total_bytes = 0
    oversized = False
    for rel in sorted(set(pre_files) | set(post_files)):
        old_b = pre_files.get(rel)
        new_b = post_files.get(rel)
        if old_b == new_b:
            continue
        if old_b is None:
            touched.append(
                {
                    "path": rel,
                    "existed": False,
                    "content_b64": "",
                    "sha256": "",
                }
            )
            continue
        total_bytes += len(old_b)
        if total_bytes > _LAST_AGENT_EDIT_MAX_BYTES:
            oversized = True
            break
        touched.append(
            {
                "path": rel,
                "existed": True,
                "content_b64": base64.b64encode(old_b).decode("ascii"),
                "sha256": hashlib.sha256(old_b).hexdigest(),
            }
        )
    payload: dict[str, Any] = {
        "version": 1,
        "action": str(action),
        "actor": str(actor),
        "before_work_sha256": before_work_sha256,
        "after_work_sha256": after_work_sha256,
        "rolled_back": False,
        "rollback_available": not oversized and bool(touched),
        "reason": "snapshot_exceeds_256kib" if oversized else ("" if touched else "no_changes"),
        "touched_files": [] if oversized else touched,
    }
    atomic_write_text(snap_path, json.dumps(payload, ensure_ascii=False, indent=2))


def _redact_pii_text(txt: str) -> str:
    """Replace real PII tokens with a marker before anything hits disk."""
    out = _EMAIL_IN_TEXT_RE.sub("[redacted-pii:email]", str(txt or ""))
    out = _NORDIC_PHONE_RE.sub("[redacted-pii:phone]", out)
    out = _SE_PERSONNUMMER_RE.sub("[redacted-pii:se_personnummer]", out)
    out = _NO_FODSELSNUMMER_RE.sub("[redacted-pii:no_fodselsnummer]", out)
    out = _DK_CPR_RE.sub("[redacted-pii:dk_cpr]", out)
    return out


class ReviewPlans:
    """Orchestrates isolated ``wr-*`` WordPress review workspaces and HITL gates."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        transport_factory: Callable[[Site], object] | None = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.registry_path = registry_path
        self.clock = clock or (lambda: wall_clock.now())
        self.transport_factory = transport_factory
        self.gate = SandboxGate()
        self.store = PlanStore(data_dir=self.data_dir, clock=self.clock, gate=self.gate)
        self.path = self.store.path

    def decide_text(self, text: str, *, actor: str) -> WpOpsResult:
        del actor
        approved = text_is_review_approval(text)
        return _fail("TextNotApproval", "Fritext ändrar inte granskningen.", changed=approved)

    def _new_plan_record(
        self,
        *,
        plan_id: str,
        site: Site,
        kind: str,
        slug: str,
        work_slug: str,
        risk: str,
        status: str,
        theme_relationship: str,
        root: Path,
        summary: str,
        variant_group: str,
        error_class: str = "",
        forked_from: str = "",
        preview_path: str = "",
        focus_selector: str = "",
        page_draft: dict[str, Any] | None = None,
        research_ids: list[str] | None = None,
        mission_contract: dict[str, Any] | None = None,
        chat_binding: str = "",
    ) -> dict[str, Any]:
        now = self._now()
        record: dict[str, Any] = {
            "plan_id": plan_id,
            "site_id": site.id,
            "environment": site.environment,
            "kind": kind,
            "slug": slug,
            "work_slug": work_slug,
            "risk": risk,
            "status": status,
            "theme_relationship": theme_relationship,
            "base_sha256": tree_hash(root / "base"),
            "work_sha256": tree_hash(root / "work"),
            "created_at": now.isoformat(),
            "expires_at": (now + _TTL).isoformat(),
            "extended": False,
            "checks": [],
            "check_run": {},
            "check_generation": 0,
            "sandbox": self.gate.stop(
                {"plan_id": plan_id, "engine": "unavailable", "state": "unavailable"}
            ),
            "comments": [],
            "label": "mock",
            "error_class": error_class,
            "superseded_by": "",
            "review_path": f"/wp/{site.id}/reviews/{plan_id}",
            "summary": summary,
            "variant_group": variant_group,
            "forked_from": forked_from,
            "preview_path": preview_path,
            "focus_selector": focus_selector,
            "research_ids": normalize_research_ids(research_ids),
            "staging_deploy": None,
            "staging_approval": None,
            "staging_history": [],
            "production_promotion": None,
        }
        if page_draft is not None:
            record["page_draft"] = dict(page_draft)
        if isinstance(mission_contract, dict):
            from ecom_ops.wp_ops.mission_contract import canonicalize_mission_contract

            record["mission_contract"] = canonicalize_mission_contract(
                {**dict(mission_contract), "site_id": site.id, "plan_id": plan_id}
            )
        if chat_binding:
            record["chat_binding"] = str(chat_binding)[:120]
        if kind == "theme" and theme_relationship == "no_child" and isinstance(slug, str) and slug.endswith("-child") and len(slug) > 6:
            record["active_theme"] = slug[:-6]
        return record

    def open(
        self,
        site_id: str,
        kind: str,
        slug: str = "",
        *,
        actor: str,
        summary: str = "",
        verified_theme: VerifiedTheme | None = None,
        verified_plugin: VerifiedPlugin | None = None,
        variant_group: str = "",
        base_plan_id: str = "",
        copy_page_draft: bool = False,
        mission_contract: dict[str, Any] | None = None,
        chat_binding: str = "",
    ) -> WpOpsResult:
        if base_plan_id and str(base_plan_id).strip():
            return self.fork(
                site_id,
                str(base_plan_id).strip(),
                actor=actor,
                summary=summary,
                variant_group=variant_group,
                copy_page_draft=copy_page_draft,
                mission_contract=mission_contract,
                chat_binding=chat_binding,
            )
        denied = self._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_open")
        if denied is not None:
            return denied
        site, missing = self._site(site_id)
        if missing is not None or site is None:
            return missing if missing is not None else _fail("UnknownSite", "Okänd webbplats.")
        if kind not in {"theme", "plugin", "mu_plugin"}:
            return _fail("InvalidTarget", "Ogiltig komponent.")
        try:
            clean_vg = _clean_variant_group(variant_group)
        except ReviewError as exc:
            return _fail(exc.error_class, "Ogiltig variant_group.")
        summary = _redact_pii_text(str(summary or "")[:200])
        try:
            built = self._prepare(site, kind, slug, verified_theme, verified_plugin)
        except ReviewError as exc:
            return _fail(exc.error_class, exc.error_class)
        if built["status"] in {"rejected", "fork_not_approved"}:
            self._audit_bare(
                actor,
                "wp_review_open",
                False,
                site_id=site.id,
                kind=kind,
                slug=built["slug"],
                status=built["status"],
                error_class=built["error_class"],
            )
            return _fail(
                built["error_class"] or built["status"],
                built["error_class"] or built["status"],
                site_id=site.id,
                status=built["status"],
            )
        plan_id = new_plan_id()
        root = workspace_root(self.data_dir, site.id, plan_id)
        root.mkdir(parents=True, exist_ok=True)
        (root / "base").mkdir()
        (root / "work").mkdir()
        if built["files"]:
            write_tree(root / "base", built["files"])
            write_tree(root / "work", built["files"])
        plan = self._new_plan_record(
            plan_id=plan_id,
            site=site,
            kind=kind,
            slug=built["slug"],
            work_slug=built["slug"],
            risk=tree_risk(built["slug"], built["files"], summary),
            status=built["status"],
            theme_relationship=built["theme_relationship"],
            root=root,
            summary=summary,
            variant_group=clean_vg,
            error_class=built["error_class"],
            mission_contract=mission_contract,
            chat_binding=chat_binding,
        )
        write_diff(root, "")
        write_manifest(root, plan)
        self.store.append_and_supersede(
            plan,
            variant_group=clean_vg,
            save_fn=self._save,
            file_lock_fn=self._store_file_lock,
        )
        self._audit(actor, plan, "wp_review_open", True, variant_group=clean_vg)
        return _ok(
            "Arbetsytan är skapad. Sajten skrevs inte.",
            plan_id=plan_id,
            site_id=site.id,
            status=plan["status"],
            risk=plan["risk"],
            theme_relationship=plan["theme_relationship"],
            active_theme=plan.get("active_theme") or (plan["slug"] if kind == "theme" and plan["theme_relationship"] != "no_child" else ""),
            variant_group=clean_vg,
            forked_from="",
            research_ids=plan["research_ids"],
            review_path=plan["review_path"],
            login_required=True,
            environment=site.environment,
        )

    def fork(
        self,
        site_id: str,
        source_plan_id: str,
        *,
        actor: str,
        summary: str = "",
        variant_group: str = "",
        copy_page_draft: bool = True,
        mission_contract: dict[str, Any] | None = None,
        chat_binding: str = "",
    ) -> WpOpsResult:
        """Clone an existing workspace's ``base/``, ``work/``, and ``origin/`` into a new ``wr-*``."""
        denied = self._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_fork")
        if denied is not None:
            return denied
        site, missing = self._site(site_id)
        if missing is not None or site is None:
            return missing if missing is not None else _fail("UnknownSite", "Okänd webbplats.")
        try:
            clean_vg_req = _clean_variant_group(variant_group)
        except ReviewError as exc:
            return _fail(exc.error_class, "Ogiltig variant_group.")

        source = self._row(site.id, source_plan_id)
        if source is None:
            return _fail("UnknownPlan", "Okänd plan.")
        blocked = self._fresh(source, allow_superseded_read=False)
        if blocked is not None:
            return blocked
        source_status = str(source.get("status") or "")
        if source_status in _FORK_BLOCKED_STATUSES or not source_status:
            return _fail(
                "ForkRefused",
                "Endast en aktiv, validerad plan kan förgrenas.",
                plan_id=source_plan_id,
                status=source_status,
            )
        try:
            src_root = workspace_root(self.data_dir, site.id, source_plan_id)
        except ReviewError as exc:
            return _fail(exc.error_class, exc.error_class)
        if not (src_root / "base").is_dir() or not (src_root / "work").is_dir():
            return _fail("WorkspaceNotResumable", "Källarbetsytan saknas.")

        base_files = iter_files(src_root / "base")
        work_files = iter_files(src_root / "work")
        origin_files = iter_files(src_root / "origin") if (src_root / "origin").is_dir() else []

        src_has_page_draft = isinstance(source.get("page_draft"), dict) or (
            preview_coordinator._load_page_draft(src_root / "work") is not None
        )
        if not copy_page_draft:
            base_files = [(rel, raw) for rel, raw in base_files if rel != "page_draft.json"]
            work_files = [(rel, raw) for rel, raw in work_files if rel != "page_draft.json"]

        clean_vg = clean_vg_req or str(source.get("variant_group") or "")
        clean_summary = _redact_pii_text(str(summary or source.get("summary") or "")[:200])
        plan_id = new_plan_id()
        root = workspace_root(self.data_dir, site.id, plan_id)
        root.mkdir(parents=True, exist_ok=True)
        (root / "base").mkdir()
        (root / "work").mkdir()
        if base_files:
            write_tree(root / "base", base_files)
        if work_files:
            write_tree(root / "work", work_files)
        if origin_files:
            write_tree(root / "origin", origin_files)
        try:
            copy_research_dir(src_root, root)
        except ReviewError as exc:
            return _fail(exc.error_class, exc.error_class)

        slug = str(source.get("slug") or "")
        source_research_ids = normalize_research_ids(source.get("research_ids"))
        source_page_draft: dict[str, Any] | None = None
        if copy_page_draft:
            raw_pd = source.get("page_draft")
            if isinstance(raw_pd, dict):
                source_page_draft = raw_pd
            else:
                source_page_draft = preview_coordinator._load_page_draft(root / "work")
        raw_preview_path = str(source.get("preview_path") or "")
        inherited_preview_path = (
            ""
            if (not copy_page_draft and (src_has_page_draft or "/reviews/" in raw_preview_path))
            else raw_preview_path
        )
        inherited_contract: dict[str, Any] | None = None
        if isinstance(mission_contract, dict):
            inherited_contract = dict(mission_contract)
        elif isinstance(source.get("mission_contract"), dict):
            from ecom_ops.wp_ops.mission_contract import canonicalize_mission_contract

            src_mc = dict(source["mission_contract"])
            inherited_contract = canonicalize_mission_contract(
                {
                    **src_mc,
                    "plan_id": plan_id,
                    "contract_revision": 1,
                    "scope_confirmed_by": "",
                    # Inherited scope is unconfirmed on the new plan: keep the
                    # legacy/unconfirmed semantics so gates demand reconfirmation.
                    "legacy_reconstructed": True,
                    "requires_scope_confirmation": True,
                    "revision_history": [
                        {
                            "revision": 1,
                            "actor": actor,
                            "action": "forked",
                            "added": [str(r.get("requirement_id")) for r in (src_mc.get("requirements") or ()) if isinstance(r, dict)],
                            "removed": [],
                            "note": f"Ärvde omfattning från {source_plan_id} utan bevis eller godkännanden",
                        }
                    ],
                }
            )
        # Never inherit the source chat binding implicitly: the caller must
        # bind the fork to its own chat explicitly (empty stays unbound).
        inherited_chat = str(chat_binding or "").strip()
        plan = self._new_plan_record(
            plan_id=plan_id,
            site=site,
            kind=str(source.get("kind") or "theme"),
            slug=slug,
            work_slug=str(source.get("work_slug") or slug),
            risk=tree_risk(slug, work_files, clean_summary),
            status="validated",
            theme_relationship=str(source.get("theme_relationship") or "unknown"),
            root=root,
            summary=clean_summary,
            variant_group=clean_vg,
            forked_from=source_plan_id,
            preview_path=inherited_preview_path,
            focus_selector=str(source.get("focus_selector") or ""),
            page_draft=source_page_draft if isinstance(source_page_draft, dict) else None,
            research_ids=source_research_ids,
            mission_contract=inherited_contract,
            chat_binding=inherited_chat,
        )
        write_diff(root, _unified(root))
        write_manifest(root, plan)
        self.store.append_and_supersede(
            plan,
            variant_group=clean_vg,
            save_fn=self._save,
            file_lock_fn=self._store_file_lock,
        )
        changed = list_work_changes(root)
        self._audit(
            actor,
            plan,
            "wp_review_fork",
            True,
            forked_from=source_plan_id,
            variant_group=clean_vg,
            changed_files=len(changed),
            research_count=len(plan["research_ids"]),
        )
        return _ok(
            "Ny arbetsyta klonades från tidigare förslag. Sajten skrevs inte.",
            plan_id=plan_id,
            site_id=site.id,
            forked_from=source_plan_id,
            variant_group=clean_vg,
            preview_path=plan["preview_path"],
            focus_selector=plan["focus_selector"],
            research_ids=plan["research_ids"],
            status=plan["status"],
            risk=plan["risk"],
            theme_relationship=plan["theme_relationship"],
            changed_files=changed,
            review_path=plan["review_path"],
            login_required=True,
            environment=site.environment,
        )

    def place(self, site_id: str, plan_id: str, relative: str, data: bytes, *, actor: str) -> WpOpsResult:
        def _do(_plan: dict[str, Any], root: Path):
            place_work_file(root, relative, data)
            return {"audit": {"path": relative, "bytes": len(data)}, "public": {}}, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_place",
            message="Arbetsytan uppdaterades.",
            mutate=_do,
        )

    def _refresh_locked(self, plan: dict[str, Any], *, actor: str) -> dict[str, Any]:
        del actor
        site_id = str(plan.get("site_id") or "")
        plan_id = str(plan.get("plan_id") or "")
        root = workspace_root(self.data_dir, site_id, plan_id)
        prev_work_sha = str(plan.get("work_sha256") or "")
        prev_status = str(plan.get("status") or "")
        prev_sd = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else None
        prev_sa = plan.get("staging_approval") if isinstance(plan.get("staging_approval"), dict) else None
        new_work_sha = tree_hash(root / "work")
        plan["work_sha256"] = new_work_sha
        plan["base_sha256"] = tree_hash(root / "base")
        plan["risk"] = tree_risk(
            str(plan.get("slug") or ""),
            iter_files(root / "work"),
            str(plan.get("summary") or ""),
        )
        staging_work_sha = str(
            (prev_sa or {}).get("work_sha256")
            or (prev_sd or {}).get("work_sha256")
            or prev_work_sha
        )
        had_staging = bool(
            prev_sd is not None
            or prev_sa is not None
            or prev_status in {"staging_deployed", "staging_approved"}
        )
        if had_staging and new_work_sha == staging_work_sha:
            # No-op refresh on a staging-deployed / staging-approved plan: preserve checks & check_run
            # so promote_to_production() is not deadlocked by EvidenceMissing.
            pass
        else:
            plan["check_generation"] = _generation(plan) + 1
            plan["checks"] = []
            plan["check_run"] = {}
        if (
            had_staging
            and new_work_sha != staging_work_sha
            and prev_status != "deploy_verification_failed"
        ):
            history = list(plan.get("staging_history") or [])
            history.append(
                {
                    "invalidated_at": self._now().isoformat(),
                    "reason": "work_sha256_changed",
                    "previous_status": prev_status,
                    "previous_work_sha256": staging_work_sha,
                    "new_work_sha256": new_work_sha,
                    "staging_deploy": prev_sd,
                    "staging_approval": prev_sa,
                }
            )
            plan["staging_history"] = history[-20:]
            plan["staging_deploy"] = None
            plan["staging_approval"] = None
            plan["status"] = "checks_incomplete"
        elif plan.get("status") in {
            "tests_passed",
            "tests_failed",
            "checks_incomplete",
            "checks_running",
            "review_requested",
            "approved_for_staging",
        }:
            plan["status"] = "validated"
        write_diff(root, _unified(root))
        write_manifest(root, plan)
        self._replace(plan)
        return plan

    def _load_editable_locked(
        self, site_id: str, plan_id: str
    ) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
        plan = self._row(site_id, plan_id)
        if plan is None:
            return None, _fail("UnknownPlan", "Okänd plan.")
        blocked = self._fresh(plan)
        if blocked is not None:
            return None, blocked
        if plan.get("status") in _NON_EDITABLE:
            return None, _fail(
                str(plan.get("error_class") or "PlanNotEditable"),
                "Planen kan inte redigeras.",
            )
        return plan, None

    def _mutate_workspace(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        action: str,
        message: str,
        mutate: Callable[[dict[str, Any], Path], tuple[dict[str, Any] | None, WpOpsResult | None]],
        extra_perms: tuple[Permission, ...] = (),
        use_str_error: bool = False,
        should_refresh: Callable[[dict[str, Any]], bool] | None = None,
        audit_on_noop: bool = True,
    ) -> WpOpsResult:
        """Shared transactional wrapper for editable workspace mutations."""
        denied = self._need(actor, Permission.WP_OPS_OPERATE, *extra_perms, action=action)
        if denied is not None:
            return denied
        with self._locks(site_id, plan_id):
            plan, blocked = self._load_editable_locked(site_id, plan_id)
            if blocked is not None:
                return blocked
            assert plan is not None
            try:
                root = workspace_root(self.data_dir, site_id, plan_id)
                pre_files = dict(iter_files(root / "work"))
                before_work_sha = tree_hash(root / "work")
                outcome, err = mutate(plan, root)
            except ReviewError as exc:
                return _fail(exc.error_class, str(exc) if use_str_error else exc.error_class)
            if err is not None:
                return err
            assert outcome is not None
            did_refresh = should_refresh(outcome) if should_refresh is not None else True
            if did_refresh:
                plan = self._refresh_locked(plan, actor=actor)
                if (
                    action != "wp_review_last_edit_rollback"
                    and str(plan.get("work_sha256") or "") != before_work_sha
                ):
                    _write_last_agent_edit_snapshot(
                        root,
                        action=action,
                        actor=actor,
                        before_work_sha256=before_work_sha,
                        after_work_sha256=str(plan.get("work_sha256") or ""),
                        pre_files=pre_files,
                        post_files=dict(iter_files(root / "work")),
                    )
        if did_refresh or audit_on_noop:
            self._audit(actor, plan, action, True, **outcome.get("audit", {}))
        return _ok(
            message,
            plan_id=plan_id,
            site_id=site_id,
            work_sha256=plan["work_sha256"],
            base_sha256=plan["base_sha256"],
            risk=plan["risk"],
            status=plan["status"],
            review_path=plan["review_path"],
            login_required=True,
            **outcome.get("public", {}),
        )

    def refresh(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_refresh")
        if denied is not None:
            return denied
        with self._locks(site_id, plan_id):
            plan, blocked = self._load_editable_locked(site_id, plan_id)
            if blocked is not None:
                return blocked
            assert plan is not None
            plan = self._refresh_locked(plan, actor=actor)
        self._audit(actor, plan, "wp_review_refresh", True)
        return _ok(
            "Arbetsytan uppdaterades.",
            plan_id=plan_id,
            site_id=site_id,
            status=plan["status"],
            risk=plan["risk"],
        )

    def patch_file(
        self,
        site_id: str,
        plan_id: str,
        relative: str,
        old_text: str,
        new_text: str,
        *,
        actor: str,
        base_sha256: str | None = None,
    ) -> WpOpsResult:
        """Patch one unique string occurrence in an editable workspace file."""

        def _do(_plan: dict[str, Any], root: Path):
            meta = patch_work_file(root, relative, old_text, new_text, base_sha256=base_sha256)
            return {
                "audit": {"path": meta["path"], "bytes": meta["byte_length"]},
                "public": {
                    "path": meta["path"],
                    "before_sha256": meta["before_sha256"],
                    "after_sha256": meta["after_sha256"],
                },
            }, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_patch",
            message="Arbetsytan patchades.",
            mutate=_do,
        )

    def create_file(
        self,
        site_id: str,
        plan_id: str,
        relative: str,
        content: str,
        *,
        actor: str,
    ) -> WpOpsResult:
        """Create a new text file in an editable workspace."""

        def _do(_plan: dict[str, Any], root: Path):
            meta = create_work_file(root, relative, content)
            return {
                "audit": {"path": meta["path"], "bytes": meta["byte_length"]},
                "public": {"path": meta["path"], "after_sha256": meta["after_sha256"]},
            }, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_create_file",
            message="Fil skapad i arbetsytan.",
            mutate=_do,
        )

    def _read_parent_file_bytes(
        self,
        site: Site,
        parent_slug: str,
        relative: str,
        *,
        transport: Any | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Read one file from ``parent_slug`` via SFTP/local transport or Bridge fallback."""
        tr = transport if transport is not None else self._transport(site)
        try:
            abs_path = resolve_file(site.files_root, "theme", parent_slug, relative)
            return tr.read_bytes(abs_path), None  # type: ignore[attr-defined]
        except PathRejected:
            return None, "PathRejected"
        except TransportError as exc:
            err_cls = exc.error_class
            try:
                from ecom_ops.integrations.wp.bridge_client import (
                    BridgeError,
                    bridge_client_for_site,
                )

                bc = bridge_client_for_site(site)
                if bc is not None and bc.is_live:
                    snap = bc.get_snapshot(kind="theme_file", slug=parent_slug, path=relative)
                    if isinstance(snap, dict):
                        snap_obj = snap.get("snapshot") if isinstance(snap.get("snapshot"), dict) else snap
                        if not snap_obj.get("exists", True):
                            return None, "FileMissing"
                        raw_b64 = str(snap_obj.get("content") or "")
                        return (base64.b64decode(raw_b64, validate=False) if raw_b64 else b""), None
            except (BridgeError, OSError, ValueError, TypeError):
                pass
            return None, err_cls

    def _find_parent_theme_files_for_replace(
        self,
        site: Site,
        parent_slug: str,
        find: str,
        *,
        mode: str,
        extensions: list[str] | None,
        path_prefix: str | None,
        existing_work_paths: set[str],
        max_files: int = 30,
    ) -> tuple[dict[str, bytes], str | None]:
        """Find parent theme files matching ``find`` for bulk replace."""
        import re as _re

        from ecom_ops.wp_ops.search import (
            SEARCH_BYTES,
            SEARCH_FILES,
            _normalize_extensions,
            validate_safe_regex,
        )

        compiled: _re.Pattern[str] | None = None
        if mode == "regex":
            validate_safe_regex(find)
            compiled = _re.compile(find)
        allowed_exts = _normalize_extensions(extensions, allowed=ALLOWED_EXTENSIONS)
        clean_prefix = "/".join(
            p for p in str(path_prefix or "").strip().replace("\\", "/").split("/") if p
        )
        matched_bytes: dict[str, bytes] = {}
        transport = self._transport(site)
        transport_failed = False

        try:
            root_dir = resolve_dir(site.files_root, "theme", parent_slug, clean_prefix)
            stack: list[tuple[str, str]] = [(clean_prefix, root_dir)]
            scanned_files = 0
            scanned_bytes = 0
            with transport_open_batch(transport):
                while stack and scanned_files < SEARCH_FILES and scanned_bytes < SEARCH_BYTES and len(matched_bytes) < max_files:
                    prefix, cur_dir = stack.pop(0)
                    try:
                        entries = transport_list_entries(transport, cur_dir)
                    except (PathRejected, TransportError):
                        if prefix == clean_prefix and not matched_bytes and scanned_files == 0:
                            transport_failed = True
                            break
                        entries = []
                    for name, is_dir in entries:
                        if sensitive_relative(name) or name.lower() in SKIP_DIRS or not SEGMENT_RE.fullmatch(name):
                            continue
                        rel = f"{prefix}/{name}" if prefix else name
                        if is_dir:
                            try:
                                stack.append((rel, resolve_dir(site.files_root, "theme", parent_slug, rel)))
                            except PathRejected:
                                continue
                            continue
                        if rel in existing_work_paths:
                            continue
                        suffix = Path(name).suffix.lower()
                        if suffix not in allowed_exts:
                            continue
                        if scanned_files >= SEARCH_FILES or scanned_bytes >= SEARCH_BYTES:
                            break
                        try:
                            abs_path = resolve_file(site.files_root, "theme", parent_slug, rel)
                            raw = transport.read_bytes(abs_path)  # type: ignore[attr-defined]
                        except (PathRejected, TransportError):
                            continue
                        if len(raw) > MAX_FILE_BYTES or b"\x00" in raw:
                            continue
                        try:
                            txt = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                        scanned_files += 1
                        scanned_bytes += len(raw)
                        hit = (compiled.search(txt) is not None) if compiled is not None else (find in txt)
                        if hit:
                            matched_bytes[rel] = raw
                            if len(matched_bytes) >= max_files:
                                break
        except (PathRejected, TransportError):
            transport_failed = True

        if transport_failed or (not matched_bytes):
            try:
                from ecom_ops.integrations.wp.bridge_client import (
                    BridgeError,
                    bridge_client_for_site,
                )

                bc = bridge_client_for_site(site)
                if bc is not None and bc.is_live:
                    res = bc.files_search(
                        kind="theme",
                        slug=parent_slug,
                        query=find,
                        mode=mode,
                        max_matches=max_files * 2,
                        context_lines=0,
                    )
                    search_obj = dict((res or {}).get("search") or res or {})
                    seen_paths: list[str] = []
                    for m in search_obj.get("matches") or []:
                        if not isinstance(m, dict):
                            continue
                        p = str(m.get("path") or "").strip("/")
                        if not p or p in existing_work_paths or p in seen_paths:
                            continue
                        if clean_prefix and p != clean_prefix and not p.startswith(clean_prefix + "/"):
                            continue
                        if allowed_exts is not None and Path(p).suffix.lower() not in allowed_exts:
                            continue
                        seen_paths.append(p)
                    for p in seen_paths[:max_files]:
                        snap = bc.get_snapshot(kind="theme_file", slug=parent_slug, path=p)
                        snap_obj = (snap or {}).get("snapshot") if isinstance((snap or {}).get("snapshot"), dict) else (snap or {})
                        if not snap_obj.get("exists", True):
                            continue
                        raw_b64 = str(snap_obj.get("content") or "")
                        raw = base64.b64decode(raw_b64, validate=False) if raw_b64 else b""
                        if len(raw) > MAX_FILE_BYTES or b"\x00" in raw:
                            continue
                        try:
                            txt = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                        hit = (compiled.search(txt) is not None) if compiled is not None else (find in txt)
                        if hit:
                            matched_bytes[p] = raw
            except (BridgeError, OSError, ValueError, TypeError) as exc:
                if transport_failed:
                    return matched_bytes, type(exc).__name__
        return matched_bytes, None

    def copy_from_parent(
        self,
        site_id: str,
        plan_id: str,
        relative: str = "",
        *,
        actor: str,
        parent_slug: str | None = None,
        paths: list[str] | None = None,
    ) -> WpOpsResult:
        """Copy one or more text files read-only from a parent theme into the child workspace."""

        def _do(plan: dict[str, Any], root: Path):
            if plan.get("kind") != "theme":
                return None, _fail("InvalidTarget", "Endast teman har föräldratema.")
            resolved_parent = _resolve_parent_theme(root, str(plan.get("slug") or ""), parent_slug)
            if not resolved_parent:
                return None, _fail("ParentThemeUnknown", "Föräldratemat är okänt.")
            site, missing = self._site(site_id)
            if missing is not None or site is None:
                return None, (missing if missing is not None else _fail("UnknownSite", "Okänd webbplats."))

            targets: list[str] = []
            if isinstance(relative, str) and relative.strip():
                targets.append(relative.strip())
            if paths:
                for p in paths:
                    sp = str(p or "").strip()
                    if sp and sp not in targets:
                        targets.append(sp)
            if not targets:
                return None, _fail("InvalidToolArguments", "Ange path eller paths.")
            is_batch = paths is not None
            targets = targets[:30]

            copied_metas: list[dict[str, Any]] = []
            skipped_existing: list[str] = []
            errors: list[dict[str, str]] = []
            transport = self._transport(site)
            with transport_open_batch(transport):
                for rel_item in targets:
                    if is_batch and (root / "work" / rel_item).is_file():
                        skipped_existing.append(rel_item)
                        continue
                    raw_bytes, err_cls = self._read_parent_file_bytes(
                        site,
                        resolved_parent,
                        rel_item,
                        transport=transport,
                    )
                    if raw_bytes is None:
                        if not is_batch:
                            msg = "Sökvägen avvisades." if err_cls == "PathRejected" else str(err_cls or "FileMissing")
                            return None, _fail(str(err_cls or "FileMissing"), msg)
                        errors.append({"path": rel_item, "error_class": str(err_cls or "FileMissing")})
                        continue
                    if len(raw_bytes) > 65536:
                        if not is_batch:
                            return None, _fail("FileTooLarge", "Filen är för stor.")
                        errors.append({"path": rel_item, "error_class": "FileTooLarge"})
                        continue
                    if b"\x00" in raw_bytes:
                        if not is_batch:
                            return None, _fail("NotText", "Filen är inte giltig UTF-8-text.")
                        errors.append({"path": rel_item, "error_class": "NotText"})
                        continue
                    try:
                        text = raw_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        if not is_batch:
                            return None, _fail("NotText", "Filen är inte giltig UTF-8-text.")
                        errors.append({"path": rel_item, "error_class": "NotText"})
                        continue
                    write_tree(root / "origin", [(rel_item, text.encode("utf-8"))])
                    meta = create_work_file(root, rel_item, text)
                    copied_metas.append(meta)

            if is_batch and not copied_metas and not skipped_existing and errors:
                first_err = errors[0]["error_class"]
                return None, _fail(first_err, first_err, errors=errors)

            copied_paths = [m["path"] for m in copied_metas]
            public_payload: dict[str, Any] = {
                "parent_slug": resolved_parent,
                "copied_paths": copied_paths,
                "skipped_existing": skipped_existing,
                "count": len(copied_paths),
            }
            if copied_metas:
                public_payload["path"] = copied_metas[0]["path"]
                public_payload["after_sha256"] = copied_metas[0]["after_sha256"]
            elif skipped_existing:
                public_payload["path"] = skipped_existing[0]
            if errors:
                public_payload["errors"] = errors
            return {
                "audit": {
                    "parent_slug": resolved_parent,
                    "path": copied_paths[0] if copied_paths else "",
                    "copied_paths": copied_paths,
                    "bytes": sum(int(m["byte_length"]) for m in copied_metas),
                },
                "public": public_payload,
            }, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_copy_parent",
            message="Fil(er) kopierade från föräldratemat.",
            mutate=_do,
            extra_perms=(Permission.WP_OPS_ADMIN,),
        )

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
        """Atomically apply multi-file edit/create/delete/revert operations in ``work/``."""

        def _do(_plan: dict[str, Any], root: Path):
            res = apply_work_changes(
                root,
                changes,
                allow_create=allow_create,
                allow_delete=allow_delete,
            )
            return {
                "audit": {"count": res["count"]},
                "public": {"applied": res["applied"], "count": res["count"]},
            }, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_apply_changes",
            message="Ändringarna sparades i arbetsytan.",
            mutate=_do,
            use_str_error=True,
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
        """Preview or apply literal/regex search-and-replace across ``work/`` (and optionally parent theme) files."""

        def _do(plan: dict[str, Any], root: Path):
            copied_from_parent: list[str] = []
            extra_preview: dict[str, bytes] | None = None
            parent_slug: str | None = None
            if include_parent and plan.get("kind") == "theme":
                parent_slug = _resolve_parent_theme(root, str(plan.get("slug") or ""), None)
                if parent_slug:
                    site, missing = self._site(site_id)
                    if missing is not None or site is None:
                        return None, (missing if missing is not None else _fail("UnknownSite", "Okänd webbplats."))
                    existing_work = {rel for rel, _raw in iter_files(root / "work")}
                    try:
                        matched_parent, _err = self._find_parent_theme_files_for_replace(
                            site,
                            parent_slug,
                            find,
                            mode=mode,
                            extensions=extensions,
                            path_prefix=path_prefix,
                            existing_work_paths=existing_work,
                        )
                    except ValueError as exc:
                        return None, _fail("InvalidSearch", str(exc))
                    if matched_parent:
                        if dry_run:
                            extra_preview = matched_parent
                        else:
                            for rel_p, raw_p in sorted(matched_parent.items()):
                                txt_p = raw_p.decode("utf-8")
                                write_tree(root / "origin", [(rel_p, raw_p)])
                                create_work_file(root, rel_p, txt_p)
                                copied_from_parent.append(rel_p)
            res = bulk_replace_work(
                root,
                find,
                replace,
                mode=mode,
                extensions=extensions,
                path_prefix=path_prefix,
                dry_run=dry_run,
                extra_preview_files=extra_preview,
            )
            if include_parent and parent_slug:
                res["parent_slug"] = parent_slug
            if copied_from_parent:
                res["copied_from_parent"] = copied_from_parent
            return {
                "audit": {
                    "files_changed": res["files_changed"],
                    "total_matches": res["total_matches"],
                    "copied_from_parent": copied_from_parent,
                },
                "public": res,
            }, None

        msg = (
            "Förhandsgranskning av massersättning."
            if dry_run
            else "Massersättning genomförd i arbetsytan."
        )
        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_bulk_replace",
            message=msg,
            mutate=_do,
            use_str_error=True,
            should_refresh=lambda out: (not dry_run and out["public"]["files_changed"] > 0),
            audit_on_noop=False,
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
        """Scaffold child theme, site plugin, or WooCommerce HPOS compatibility files."""

        def _do(plan: dict[str, Any], root: Path):
            slug = component_slug or str(plan.get("work_slug") or plan.get("slug") or "") or None
            res = scaffold_work(root, template, component_slug=slug)
            return {
                "audit": {
                    "template": template,
                    "created": res["created"],
                    "updated": res["updated"],
                    "skipped": res["skipped"],
                },
                "public": res,
            }, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_scaffold",
            message="Mall skapad i arbetsytan.",
            mutate=_do,
            use_str_error=True,
            should_refresh=lambda out: bool(out["public"]["created"] or out["public"]["updated"]),
            audit_on_noop=True,
        )

    def workspace_theme_json(
        self,
        site_id: str,
        plan_id: str,
        operations: list[dict[str, Any]],
        *,
        actor: str,
    ) -> WpOpsResult:
        """Apply validated JSON pointer operations to ``work/theme.json``."""

        def _do(plan: dict[str, Any], root: Path):
            if plan.get("kind") != "theme":
                return None, _fail("InvalidTarget", "theme.json gäller endast teman.")
            seed_json: str | None = None
            if (
                not (root / "work" / "theme.json").exists()
                and not (root / "base" / "theme.json").exists()
                and plan.get("theme_relationship") == "child"
            ):
                parent_slug = _resolve_parent_theme(root, str(plan.get("slug") or ""), None)
                if parent_slug:
                    site, missing = self._site(site_id)
                    if missing is None and site is not None:
                        try:
                            abs_parent = resolve_file(site.files_root, "theme", parent_slug, "theme.json")
                            raw = self._transport(site).read_bytes(abs_parent)  # type: ignore[attr-defined]
                            if isinstance(raw, bytes) and len(raw) <= 65536 and b"\x00" not in raw:
                                seed_json = raw.decode("utf-8")
                        except (PathRejected, TransportError, UnicodeDecodeError, AttributeError):
                            seed_json = None
            res = theme_json_work(root, operations, seed_json=seed_json)
            return {
                "audit": {"changed_paths": res["changed_paths"], "version": res["version"]},
                "public": res,
            }, None

        return self._mutate_workspace(
            site_id,
            plan_id,
            actor=actor,
            action="wp_review_theme_json",
            message="theme.json uppdaterades i arbetsytan.",
            mutate=_do,
            use_str_error=True,
        )

    @staticmethod
    def _workspace_diff_stats(root: Path) -> tuple[list[dict[str, Any]], int, int]:
        """Compute per-file ``+added/-removed`` line counts without exposing raw file content."""
        base_files = dict(iter_files(root / "base"))
        work_files = dict(iter_files(root / "work"))
        rows: list[dict[str, Any]] = []
        total_added = 0
        total_removed = 0
        for rel in sorted(set(base_files) | set(work_files)):
            old_b = base_files.get(rel)
            new_b = work_files.get(rel)
            if old_b == new_b:
                continue
            change = "created" if old_b is None else "deleted" if new_b is None else "modified"
            old_lines = old_b.decode("utf-8", errors="replace").splitlines() if old_b is not None else []
            new_lines = new_b.decode("utf-8", errors="replace").splitlines() if new_b is not None else []
            added = 0
            removed = 0
            if change == "created":
                added = len(new_lines)
            elif change == "deleted":
                removed = len(old_lines)
            else:
                matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
                for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                    if tag in {"replace", "insert"}:
                        added += j2 - j1
                    if tag in {"replace", "delete"}:
                        removed += i2 - i1
            total_added += added
            total_removed += removed
            rows.append(
                {
                    "path": rel,
                    "change": change,
                    "added": added,
                    "removed": removed,
                }
            )
        return rows, total_added, total_removed

    @staticmethod
    def _next_required_step(
        plan: dict[str, Any],
        *,
        changed_count: int,
        has_preview: bool,
        staging_ready: bool,
    ) -> str:
        status = str(plan.get("status") or "")
        if status in {"deployed", "verified"}:
            return "done"
        if status in _TERMINAL or status == "rolled_back" or plan.get("superseded_by"):
            return "open_new_workspace"
        if status == "staging_approved":
            return "promote_to_production"
        if status == "staging_deployed":
            return "human_staging_approval"
        if status == "staged":
            return "verify_staging"
        if changed_count == 0:
            return "make_workspace_changes"
        if status == "tests_failed":
            return "fix_failed_checks"
        if staging_ready:
            return "deploy_to_staging"
        if status != "tests_passed":
            return "run_checks" if has_preview else "preview_and_run_checks"
        return "review_and_stage"

    def workspace_status(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        include_diff_summary: bool = False,
    ) -> WpOpsResult:
        """Return workspace status, changed file list, and check summary."""
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_status")
        if denied is not None:
            return denied
        plan = self.store.get_or_expire(site_id, plan_id, replace_fn=self._replace)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        if plan.get("status") == "expired":
            return _fail(
                "Expired", "Planen har gått ut.", plan_id=plan_id, site_id=site_id, status="expired"
            )
        if plan.get("status") == "not_resumable":
            return _fail(
                "WorkspaceNotResumable",
                "Planens arbetsyta finns inte i backupen och kan inte återupptas.",
                plan_id=plan_id,
                site_id=site_id,
                status="not_resumable",
            )
        root: Path | None = None
        try:
            root = workspace_root(self.data_dir, site_id, plan_id)
        except ReviewError:
            root = None

        diff_summary_meta: dict[str, int] | None = None
        if include_diff_summary and root is not None:
            changed, total_added, total_removed = self._workspace_diff_stats(root)
            diff_summary_meta = {
                "files_changed": len(changed),
                "total_added": total_added,
                "total_removed": total_removed,
            }
        else:
            changed = list_work_changes(root) if root is not None else []

        pub = self._public(plan)
        extra_fields: dict[str, Any] = {}
        if include_diff_summary:
            from ecom_ops.bot.dashboard_links import sandbox_preview_url

            preview_meta = preview_coordinator.read_preview_meta(self.data_dir, site_id, plan_id)
            raw_pv_json = (
                preview_coordinator.load_workspace_json(
                    root / "artifacts", "preview.json", max_bytes=512 * 1024
                )
                if root is not None
                else None
            )
            screenshots = (
                preview_coordinator.list_artifact_pngs(root / "artifacts")
                if root is not None
                else []
            )
            has_preview_html = self.safe_preview_html_path(site_id, plan_id) is not None
            raw_vh = raw_pv_json.get("visual_health") if isinstance(raw_pv_json, dict) else None
            visual_health_ok: bool | None = (
                preview_coordinator._evaluate_visual_health_ok(raw_vh)
                if isinstance(raw_vh, dict)
                else None
            )
            preview_rendered = bool(has_preview_html or screenshots)
            ready, ready_reason = self.staging_readiness(plan, changed_count=len(changed))
            extra_fields["diff_summary"] = diff_summary_meta or {
                "files_changed": len(changed),
                "total_added": 0,
                "total_removed": 0,
            }
            extra_fields["preview_status"] = {
                "preview_url": sandbox_preview_url(site_id, plan_id),
                "preview_html_ready": has_preview_html,
                "preview_rendered_changes": preview_rendered,
                "visual_health_ok": visual_health_ok,
                "screenshots": screenshots,
                "preview_kind": str(preview_meta.get("preview_kind") or ""),
                "path": str(preview_meta.get("path") or plan.get("preview_path") or ""),
            }
            extra_fields["staging_ready"] = ready
            extra_fields["staging_reason"] = ready_reason
            extra_fields["next_required_step"] = self._next_required_step(
                plan,
                changed_count=len(changed),
                has_preview=preview_rendered,
                staging_ready=ready,
            )

        return _ok(
            "Arbetsytestatus.",
            plan_id=plan_id,
            site_id=site_id,
            kind=plan.get("kind"),
            slug=plan.get("slug"),
            status=plan.get("status"),
            risk=plan.get("risk"),
            theme_relationship=plan.get("theme_relationship"),
            base_sha256=plan.get("base_sha256"),
            work_sha256=plan.get("work_sha256"),
            changed_files=changed,
            research_ids=pub["research_ids"],
            check_run=pub["check_run"],
            checks=[
                {
                    "job": c.get("job"),
                    "status": c.get("status"),
                    "reason": c.get("reason", ""),
                    "executed": c.get("executed") is True,
                    "simulated": c.get("simulated") is True,
                }
                for c in pub["checks"]
            ],
            review_path=plan.get("review_path"),
            login_required=True,
            **extra_fields,
        )

    def get(self, plan_id: str, *, site_id: str | None = None) -> dict[str, Any] | None:
        """Look up a single plan by id (optionally scoped to site_id)."""
        if not PLAN_ID.fullmatch(str(plan_id or "")):
            return None
        for row in self._load():
            if row.get("plan_id") != plan_id:
                continue
            row_site = str(row.get("site_id") or "")
            if site_id is not None and row_site != site_id:
                continue
            return self._row(row_site, plan_id)
        return None

    def list_plans(
        self,
        site_id: str | None = None,
        *,
        actor: str,
        status: str | None = None,
        include_terminal: bool = False,
    ) -> WpOpsResult:
        """List review workspaces, optionally filtered by site_id or status."""
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_list")
        if denied is not None:
            return denied
        if site_id is not None and site_id != "":
            site, missing = self._site(site_id)
            if missing is not None:
                return missing
            assert site is not None
            target_site = site.id
        else:
            target_site = None

        rows: list[dict[str, Any]] = []
        for plan in self._load():
            if target_site is not None and plan.get("site_id") != target_site:
                continue
            row_status = str(plan.get("status") or "")
            if status is not None and status != "":
                if row_status != status:
                    continue
            elif not include_terminal and (row_status in _TERMINAL or self._past(plan)):
                continue
            rows.append(self._view(plan, include_diff=False))
        rows.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return _ok("Arbetsytor.", site_id=target_site, plans=rows)

    def workspace_list_files(
        self, site_id: str, plan_id: str, rel_dir: str = "", *, actor: str
    ) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_list_files")
        if denied is not None:
            return denied
        plan = self._row(site_id, plan_id)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        blocked = self._fresh(plan, allow_superseded_read=True)
        if blocked is not None:
            return blocked
        try:
            root = workspace_root(self.data_dir, site_id, plan_id)
            listed = list_work_files(root, rel_dir)
        except ReviewError as exc:
            return _fail(exc.error_class, str(exc))
        return _ok(
            "Filer i arbetsytan.",
            plan_id=plan_id,
            site_id=site_id,
            review_path=plan.get("review_path"),
            login_required=True,
            **listed,
        )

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
        denied = self._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_read_file")
        if denied is not None:
            return denied
        plan = self._row(site_id, plan_id)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        blocked = self._fresh(plan, allow_superseded_read=True)
        if blocked is not None:
            return blocked
        try:
            root = workspace_root(self.data_dir, site_id, plan_id)
            loaded = read_work_file(root, rel_path, start_line=start_line, end_line=end_line)
        except ReviewError as exc:
            return _fail(exc.error_class, str(exc))
        self._audit(
            actor,
            plan,
            "wp_review_read_file",
            True,
            path=loaded["path"],
            bytes=loaded["byte_length"],
        )
        return _ok(
            "Fil läst från arbetsytan.",
            plan_id=plan_id,
            site_id=site_id,
            review_path=plan.get("review_path"),
            login_required=True,
            **loaded,
        )

    def workspace_diff(
        self,
        site_id: str,
        plan_id: str,
        rel_path: str | None = None,
        *,
        actor: str,
    ) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_diff")
        if denied is not None:
            return denied
        plan = self._row(site_id, plan_id)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        blocked = self._fresh(plan, allow_superseded_read=True)
        if blocked is not None:
            return blocked
        try:
            root = workspace_root(self.data_dir, site_id, plan_id)
            diff_data = work_diff(root, rel_path)
        except ReviewError as exc:
            return _fail(exc.error_class, str(exc))
        return _ok(
            "Diff i arbetsytan.",
            plan_id=plan_id,
            site_id=site_id,
            review_path=plan.get("review_path"),
            login_required=True,
            **diff_data,
        )

    # --- Checks, previews, artifacts, and deploy delegations ---

    def run_checks(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        return check_executor.execute_checks(self, site_id, plan_id, actor=actor)

    def _run_sandbox_catalog(
        self,
        plan: dict[str, Any],
        root: Path,
        kind: str,
        files: list[tuple[str, str]],
        risk: str,
        artifact_dir: Path,
    ) -> list[dict[str, Any]]:
        return check_executor.run_sandbox_catalog(self, plan, root, kind, files, risk, artifact_dir)

    def _reusable_live_baseline_dir(
        self,
        site_id: str,
        plan: dict[str, Any],
        *,
        clean_path: str,
        full_page: bool,
    ) -> Path | None:
        return preview_coordinator.reusable_live_baseline_dir(
            self, site_id, plan, clean_path=clean_path, full_page=full_page
        )

    def build_overlay_html(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        path: str = "/",
        use_cache: bool = True,
    ) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
        return preview_coordinator.build_overlay_html(
            self, site_id, plan_id, actor=actor, path=path, use_cache=use_cache
        )

    def live_preview(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        path: str = "/",
        focus_section: str | None = None,
        focus_selector: str | None = None,
        focus_text: str | None = None,
        full_page: bool = False,
        reuse_live_baseline: bool = True,
        preview_shim: dict[str, Any] | None = None,
        mode: str = "full",
        viewports: list[str] | None = None,
    ) -> WpOpsResult:
        return preview_coordinator.live_preview(
            self,
            site_id,
            plan_id,
            actor=actor,
            path=path,
            focus_section=focus_section,
            focus_selector=focus_selector,
            focus_text=focus_text,
            full_page=full_page,
            reuse_live_baseline=reuse_live_baseline,
            preview_shim=preview_shim,
            mode=mode,
            viewports=viewports,
        )

    def build_variant_comparison(
        self,
        site_id: str,
        plan_ids: list[str] | tuple[str, ...],
    ) -> Path | None:
        return preview_coordinator.build_variant_comparison(self.data_dir, site_id, plan_ids)

    def artifact_file(
        self, site_id: str, plan_id: str, name: str, *, actor: str
    ) -> tuple[Path | None, WpOpsResult | None]:
        return preview_coordinator.artifact_file(self, site_id, plan_id, name, actor=actor)

    def list_artifacts(self, site_id: str, plan_id: str, *, actor: str) -> list[str]:
        if not self._holds(actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT):
            return []
        if self._row(site_id, plan_id) is None:
            return []
        try:
            art_dir = workspace_root(self.data_dir, site_id, plan_id) / "artifacts"
        except ReviewError:
            return []
        return preview_coordinator.list_artifact_pngs(art_dir)

    def safe_preview_html_path(self, site_id: str, plan_id: str) -> Path | None:
        """Publicly resolve ``artifacts/preview.html`` strictly inside the plan workspace."""
        return preview_coordinator.resolve_safe_preview_html_path(self.data_dir, site_id, plan_id)

    def preview_html_file(
        self, site_id: str, plan_id: str, *, actor: str
    ) -> tuple[Path | None, WpOpsResult | None]:
        """Resolve ``artifacts/preview.html`` safely for ``WP_OPS_READ`` actors."""
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_preview_html")
        if denied is not None:
            return None, denied
        if not PLAN_ID.fullmatch(str(plan_id or "")):
            return None, _fail("UnknownPlan", "Okänd plan.")
        plan = self.store.get_or_expire(site_id, plan_id, replace_fn=self._replace)
        if plan is None:
            return None, _fail("UnknownPlan", "Okänd plan.")
        if plan.get("status") == "expired":
            return None, _fail("Expired", "Planen har gått ut.", plan_id=plan_id, site_id=site_id)
        candidate = self.safe_preview_html_path(site_id, plan_id)
        if candidate is None:
            return None, _fail("PreviewNotFound", "Ingen sandbox-förhandsvisning har skapats ännu.")
        return candidate, None

    def has_preview_html(self, site_id: str, plan_id: str, *, actor: str) -> bool:
        """Check whether ``artifacts/preview.html`` exists for this plan without writing audit logs."""
        if not self._holds(actor, Permission.WP_OPS_READ):
            return False
        if not PLAN_ID.fullmatch(str(plan_id or "")):
            return False
        if self._row(site_id, plan_id) is None:
            return False
        return self.safe_preview_html_path(site_id, plan_id) is not None

    def bind_mission_contract(
        self,
        site_id: str,
        plan_id: str,
        contract: dict[str, Any],
        *,
        actor: str,
        chat_binding: str = "",
    ) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_bind_mission_contract")
        if denied is not None:
            return denied
        return self.store.bind_mission_contract(
            site_id,
            plan_id,
            contract,
            chat_binding=chat_binding,
            save_fn=self._save,
            file_lock_fn=self._store_file_lock,
            replace_fn=self._replace,
        )

    def confirm_legacy_scope(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        note: str = "",
    ) -> WpOpsResult:
        """Confirm reconstructed mission scope for a legacy plan without deleting historical data."""
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_confirm_legacy_scope")
        if denied is not None:
            return denied
        clean_actor = str(actor or "").strip().lower()
        if clean_actor not in {"jonatan", "oscar"}:
            return _fail("AgentCannotSelfApprove", "Endast människa kan bekräfta äldre arbetsyteskop.")
        from ecom_ops.wp_ops.change_impact import analyze_workspace_change_impact
        from ecom_ops.wp_ops.mission_contract import (
            canonicalize_mission_contract,
            reconstruct_legacy_mission_contract,
        )

        with self._locks(site_id, plan_id):
            plan = self._row(site_id, plan_id)
            if plan is None:
                return _fail("UnknownPlan", "Okänd plan.")
            blocked = self._fresh(plan)
            if blocked is not None:
                return blocked
            root = workspace_root(self.data_dir, site_id, plan_id)
            mc = plan.get("mission_contract")
            if not isinstance(mc, dict):
                impact = analyze_workspace_change_impact(ws_root=root)
                mc = reconstruct_legacy_mission_contract(plan, impact)
            mc = canonicalize_mission_contract(
                {**dict(mc), "scope_confirmed_by": clean_actor, "requires_scope_confirmation": False}
            )
            plan["mission_contract"] = mc
            if note:
                plan.setdefault("comments", []).append(
                    {"actor": clean_actor, "at": self._now().isoformat(), "text": str(note)[:300]}
                )
            write_manifest(root, plan)
            self._replace(plan)
            self._audit(actor, plan, "wp_confirm_legacy_scope", True, contract_sha256=mc["contract_sha256"])
            return _ok("Äldre arbetsyteskop bekräftat.", plan_id=plan_id, site_id=site_id, mission_contract=mc)

    def show(self, site_id: str, plan_id: str, *, actor: str, include_diff: bool = False) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_show")
        if denied is not None:
            return denied
        include_diff = include_diff and self._holds(actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT)
        plan = self.store.get_or_expire(site_id, plan_id, replace_fn=self._replace)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        if plan.get("status") == "expired":
            return _fail(
                "Expired", "Planen har gått ut.", plan_id=plan_id, site_id=site_id, status="expired"
            )
        view = self._view(plan, include_diff=include_diff)
        return _ok("Plan.", plan=view, diff=view.get("diff", "") if include_diff else "")

    def list_site(self, site_id: str, *, actor: str) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_list")
        if denied is not None:
            return denied
        site, missing = self._site(site_id)
        if missing is not None or site is None:
            return missing if missing is not None else _fail("UnknownSite", "Okänd webbplats.")
        rows = [
            self._view(plan, include_diff=False)
            for plan in self._load()
            if plan.get("site_id") == site.id
        ]
        return _ok("Lista.", site_id=site.id, plans=rows)

    # --- Canonical public read-model API (RV-01, consumed by PR 6.2 & PR 6.3) ---

    def verify_current_evidence(self, plan: dict[str, Any]) -> WpOpsResult | None:
        """Public check that ``plan`` has fresh, publishable evidence matching its current tree."""
        return check_executor.verify_current_evidence(self.data_dir, plan)

    def _require_current_evidence(self, plan: dict[str, Any]) -> WpOpsResult | None:
        return self.verify_current_evidence(plan)

    def staging_readiness(
        self,
        plan: dict[str, Any],
        *,
        changed_count: int | None = None,
    ) -> tuple[bool, str]:
        """Return ``(ready, swedish_reason)`` indicating whether ``plan`` may be staged."""
        status = str(plan.get("status") or "")
        if status == "deployed":
            return False, "redan promoverad till produktion"
        if status == "verified":
            return False, "verifierad i produktion"
        if status == "rolled_back":
            return False, "återställd"
        if status == "staging_approved":
            return False, "godkänd på staging (redo för produktion)"
        if status == "staging_deployed":
            return False, "deployad på staging (väntar på granskning)"
        if status == "staged":
            return False, "redan i staging"
        if status in _TERMINAL:
            return False, status
        if plan.get("superseded_by"):
            return False, "ersatt av nyare plan"
        if plan.get("environment") != "staging":
            has_paired_staging = False
            site_id = str(plan.get("site_id") or "")
            if site_id:
                try:
                    from ecom_ops.wp_ops.registry import paired_staging_site

                    has_paired_staging = paired_staging_site(self._sites(), site_id) is not None
                except Exception:
                    has_paired_staging = False
            if not has_paired_staging:
                return False, "endast staging kan stageas"
        if status != "tests_passed":
            return False, f"kontroller ej godkända ({status})"
        evidence = self._require_current_evidence(plan)
        if evidence is not None:
            reason = str((evidence.data or {}).get("error_class") or "EvidenceMissing")
            return False, f"bevis saknas ({reason})"
        if changed_count is not None and changed_count == 0:
            return False, "inga ändringar"
        if plan.get("risk") == "high":
            return True, "redo för staging (varning: hög risk — extra backup tas automatiskt)"
        return True, "redo för staging"

    def _describe_row(
        self,
        plan: dict[str, Any],
        *,
        include_diff: bool,
        include_artifacts: bool,
        include_changed_files: bool,
        check_preview_html: bool,
    ) -> dict[str, Any]:
        site_id = str(plan.get("site_id") or "")
        plan_id = str(plan.get("plan_id") or "")
        view = self._view(plan, include_diff=include_diff)
        preview_meta = preview_coordinator.read_preview_meta(self.data_dir, site_id, plan_id)
        page_draft_meta = preview_coordinator.read_page_draft_meta(self.data_dir, site_id, plan_id)
        is_standalone = bool(page_draft_meta) or preview_meta.get("preview_kind") == "standalone_page"
        changed_files: list[dict[str, str]] | None = None
        if include_changed_files:
            try:
                changed_files = list_work_changes(workspace_root(self.data_dir, site_id, plan_id))
            except ReviewError:
                changed_files = []
        ready, ready_reason = self.staging_readiness(
            plan,
            changed_count=len(changed_files) if changed_files is not None else None,
        )
        entry: dict[str, Any] = {
            **view,
            "summary": str(plan.get("summary") or "")[:200],
            "preview_meta": preview_meta,
            "page_draft_meta": page_draft_meta,
            "is_standalone": is_standalone,
            "staging_ready": ready,
            "staging_reason": ready_reason,
        }
        if check_preview_html:
            entry["has_preview_html"] = self.safe_preview_html_path(site_id, plan_id) is not None
        if include_artifacts:
            try:
                art_dir = workspace_root(self.data_dir, site_id, plan_id) / "artifacts"
                entry["artifacts"] = preview_coordinator.list_artifact_pngs(art_dir)
            except ReviewError:
                entry["artifacts"] = []
        if changed_files is not None:
            entry["changed_files"] = changed_files
        return entry

    def describe_plan(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        include_diff: bool = False,
    ) -> WpOpsResult:
        """Canonical single-plan read model for dashboard and bot surfaces."""
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_show")
        if denied is not None:
            return denied
        can_admin = self._holds(actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT)
        plan = self.store.get_or_expire(site_id, plan_id, replace_fn=self._replace)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        if plan.get("status") == "expired":
            return _fail(
                "Expired", "Planen har gått ut.", plan_id=plan_id, site_id=site_id, status="expired"
            )
        detail = self._describe_row(
            plan,
            include_diff=include_diff and can_admin,
            include_artifacts=can_admin,
            include_changed_files=True,
            check_preview_html=True,
        )
        return _ok("Plan.", plan=detail, diff=detail.get("diff", "") if (include_diff and can_admin) else "")

    def describe_site_plans(
        self,
        site_id: str,
        *,
        actor: str,
        check_preview_html: bool = False,
    ) -> WpOpsResult:
        """Canonical site-level plan read model (single JSON load, N+1-safe by default)."""
        denied = self._need(actor, Permission.WP_OPS_READ, action="wp_review_list")
        if denied is not None:
            return denied
        site, missing = self._site(site_id)
        if missing is not None or site is None:
            return missing if missing is not None else _fail("UnknownSite", "Okänd webbplats.")
        rows = [
            self._describe_row(
                plan,
                include_diff=False,
                include_artifacts=False,
                include_changed_files=False,
                check_preview_html=check_preview_html,
            )
            for plan in self._load()
            if plan.get("site_id") == site.id
        ]
        return _ok("Lista.", site_id=site.id, plans=rows)

    def attach_research(
        self,
        site_id: str,
        plan_id: str,
        research_id: str,
        *,
        actor: str,
        summary_snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        """Attach a scrubbed ``res-*`` research brief snapshot to a ``wr-*`` plan without altering ``work/``."""

        def _err(error_class: str, message: str, **extra: Any) -> dict[str, Any]:
            return {
                "ok": False,
                "error_class": error_class,
                "message": message,
                "site_id": site_id,
                "plan_id": plan_id,
                "executed": False,
                "live_calls": False,
                **extra,
            }

        if not (
            self._holds(actor, Permission.WP_OPS_OPERATE)
            or self._holds(actor, Permission.WP_OPS_ADMIN)
        ):
            self._audit_bare(
                actor,
                "wp_review_attach_research",
                False,
                site_id=site_id,
                plan_id=plan_id,
                error_class="AccessDenied",
            )
            return _err("AccessDenied", "Saknar behörighet.")

        site, missing = self._site(site_id)
        if missing is not None or site is None:
            return _err("UnknownSite", "Okänd webbplats.")
        clean_pid = str(plan_id or "").strip()
        if PLAN_ID.fullmatch(clean_pid) is None:
            return _err("UnknownPlan", "Okänd plan.")
        clean_rid = str(research_id or "").strip()
        if RESEARCH_ID.fullmatch(clean_rid) is None:
            return _err("InvalidToolArguments", "Ogiltigt research-id.")
        if not isinstance(summary_snapshot, dict):
            return _err("InvalidToolArguments", "Ogiltig research-sammanfattning.")

        with self._locks(site.id, clean_pid):
            plan = self._row(site.id, clean_pid)
            if plan is None:
                return _err("UnknownPlan", "Okänd plan.")
            blocked = self._fresh(plan, allow_superseded_read=False)
            if blocked is not None:
                return _err(
                    str((blocked.data or {}).get("error_class") or "StalePlan"),
                    blocked.message,
                )
            if str(plan.get("status") or "") in _NON_EDITABLE:
                return _err("PlanNotEditable", "Planen kan inte uppdateras.")
            try:
                root = workspace_root(self.data_dir, site.id, clean_pid)
            except ReviewError as exc:
                return _err(exc.error_class, exc.error_class)

            existing_ids = normalize_research_ids(plan.get("research_ids"))
            if clean_rid not in existing_ids:
                if len(existing_ids) >= _MAX_RESEARCH_IDS:
                    return _err(
                        "ResearchLimitReached",
                        f"Max {_MAX_RESEARCH_IDS} research-rapporter kan kopplas till en plan.",
                    )
                updated_ids = [*existing_ids, clean_rid]
            else:
                updated_ids = existing_ids

            try:
                write_research_snapshot(root, clean_rid, summary_snapshot)
            except ReviewError as exc:
                return _err(exc.error_class, exc.error_class)

            plan["research_ids"] = updated_ids
            self._replace(plan)
            write_manifest(root, plan)
            work_sha256 = str(plan.get("work_sha256") or "")

        self._audit(
            actor,
            plan,
            "wp_review_attach_research",
            True,
            research_id=clean_rid,
            research_count=len(updated_ids),
        )
        return {
            "ok": True,
            "site_id": site.id,
            "plan_id": clean_pid,
            "research_id": clean_rid,
            "research_ids": updated_ids,
            "work_sha256": work_sha256,
            "executed": False,
            "live_calls": False,
        }

    def comment(self, site_id: str, plan_id: str, text: str, *, actor: str) -> WpOpsResult:
        denied = self._need(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_review_comment"
        )
        if denied is not None:
            return denied
        cleaned = str(text or "").strip()
        if not cleaned:
            return _fail("InvalidComment", "Tom synpunkt.")
        cleaned = _redact_pii_text(cleaned[:500])
        with self._locks(site_id, plan_id):
            plan = self._row(site_id, plan_id)
            if plan is None:
                return _fail("UnknownPlan", "Okänd plan.")
            blocked = self._fresh(plan)
            if blocked is not None:
                return blocked
            status = str(plan.get("status") or "")
            comments = list(plan.get("comments") or [])
            comments.append({"actor": actor, "at": self._now().isoformat(), "text": cleaned})
            plan["comments"] = comments
            plan["status"] = status
            self._replace(plan)
        self._audit(actor, plan, "wp_review_comment", True, chars=len(cleaned))
        return _ok("Synpunkten är sparad.", plan_id=plan_id, site_id=site_id, status=status)

    def approve_staging(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        base_sha256: str,
        work_sha256: str,
    ) -> WpOpsResult:
        return deploy.approve_staging(
            self,
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha256,
            work_sha256=work_sha256,
        )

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
        return deploy.push_page_draft(
            self,
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha256,
            work_sha256=work_sha256,
            client=client,
        )

    def request_production(
        self,
        site_id: str,
        plan_id: str,
        *,
        actor: str,
        base_sha256: str,
        work_sha256: str,
    ) -> WpOpsResult:
        return deploy.request_production(
            self,
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha256,
            work_sha256=work_sha256,
        )

    def preview(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        denied = self._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_preview")
        if denied is not None:
            return denied
        with self._locks(site_id, plan_id):
            plan = self._row(site_id, plan_id)
            if plan is None:
                return _fail("UnknownPlan", "Okänd plan.")
            blocked = self._fresh(plan)
            if blocked is not None:
                return blocked
            if plan.get("status") != "tests_passed":
                return _fail(
                    "PreviewBlocked",
                    "Förhandsvisningen startades inte.",
                    plan_id=plan_id,
                    status=plan.get("status"),
                )
            evidence = self._require_current_evidence(plan)
            if evidence is not None:
                return evidence
            site, missing = self._site(site_id)
            if missing is not None or site is None:
                return missing if missing is not None else _fail("UnknownSite", "Okänd webbplats.")
            try:
                record = self.gate.start(site, plan_id, high_risk=plan.get("risk") == "high")
            except ReviewError as exc:
                plan["sandbox"] = self.gate.stop(dict(plan.get("sandbox") or {}))
                self._replace(plan)
                return _fail(exc.error_class, exc.error_class, plan_id=plan_id)
            record["preview_expires_at"] = (self._now() + _PREVIEW_TTL).isoformat()
            record["payments_enabled"] = False
            record["checkout_enabled"] = False
            plan["sandbox"] = record
            self._replace(plan)
            running = record.get("state") == "running" and record.get("engine") not in {
                None,
                "unavailable",
            }
        self._audit(actor, plan, "wp_review_preview", running, outcome=record.get("state"))
        if not running:
            return _fail(
                "PreviewBlocked",
                "Förhandsvisningen startades inte.",
                plan_id=plan_id,
                site_id=site_id,
                status=plan.get("status"),
                sandbox=record,
            )
        return _ok(
            "Förhandsvisningen är bokförd.",
            plan_id=plan_id,
            site_id=site_id,
            sandbox=record,
            status=plan["status"],
        )

    def rollback(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        denied = self._need(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_review_rollback"
        )
        if denied is not None:
            return denied
        with self._locks(site_id, plan_id):
            plan = self._row(site_id, plan_id)
            if plan is None:
                return _fail("UnknownPlan", "Okänd plan.")
            root = workspace_root(self.data_dir, site_id, plan_id)
            try:
                restore_work_from_base(root)
            except ReviewError as exc:
                return _fail(exc.error_class, exc.error_class)
            plan["work_sha256"] = tree_hash(root / "work")
            plan["sandbox"] = self.gate.stop(dict(plan.get("sandbox") or {}))
            plan["status"] = "rolled_back"
            write_diff(root, "")
            self._replace(plan)
        self._audit(actor, plan, "wp_review_rollback", True, restore="not_called")
        return _ok(
            "Arbetsytan återställdes från basen.",
            plan_id=plan_id,
            site_id=site_id,
            status="rolled_back",
            restore="not_called",
        )

    def rollback_last_sandbox_edit(
        self,
        site_id: str,
        plan_id: str,
        *,
        expected_work_sha256: str,
        actor: str,
    ) -> WpOpsResult:
        """Undo only the files touched by the most recent agent sandbox edit."""
        denied = self._need(
            actor,
            Permission.WP_OPS_OPERATE,
            action="wp_review_last_edit_rollback",
        )
        if denied is not None:
            return denied
        clean_expected = str(expected_work_sha256 or "").strip().lower()
        with self._locks(site_id, plan_id):
            plan, blocked = self._load_editable_locked(site_id, plan_id)
            if blocked is not None:
                return blocked
            assert plan is not None
            root = workspace_root(self.data_dir, site_id, plan_id)
            snap_path = root / "artifacts" / "last_agent_edit.json"
            if snap_path.is_symlink() or not snap_path.is_file():
                return _fail("SnapshotUnavailable", "Ingen återställningspunkt för senaste redigeringen.")
            try:
                snapshot = json.loads(snap_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeError):
                return _fail("SnapshotUnavailable", "Återställningspunkten kunde inte läsas.")
            if not isinstance(snapshot, dict) or snapshot.get("rolled_back") is True:
                return _fail("SnapshotUnavailable", "Senaste redigeringen är redan återställd.")
            if snapshot.get("rollback_available") is not True:
                reason = str(snapshot.get("reason") or "snapshot_unavailable")
                return _fail("SnapshotUnavailable", reason)

            current_work_sha = tree_hash(root / "work")
            snap_after_sha = str(snapshot.get("after_work_sha256") or "").strip().lower()
            if (
                not clean_expected
                or current_work_sha != clean_expected
                or snap_after_sha != clean_expected
            ):
                return _fail(
                    "RevisionStale",
                    "Arbetsytan har ändrats sedan den senaste redigeringen.",
                    current_work_sha256=current_work_sha,
                    expected_work_sha256=clean_expected,
                )

            raw_touched = snapshot.get("touched_files")
            if not isinstance(raw_touched, list) or not raw_touched:
                return _fail("SnapshotUnavailable", "Inga ändrade filer finns registrerade i återställningspunkten.")

            validated_ops: list[tuple[str, bool, bytes | None]] = []
            for entry in raw_touched:
                if not isinstance(entry, dict):
                    return _fail("SnapshotUnavailable", "Ogiltig filpost i återställningspunkten.")
                rel = str(entry.get("path") or "").strip()
                existed = bool(entry.get("existed"))
                if not rel:
                    return _fail("SnapshotUnavailable", "Tom filsökväg i återställningspunkten.")
                if not existed:
                    validated_ops.append((rel, False, None))
                    continue
                b64 = entry.get("content_b64")
                expected_file_sha = str(entry.get("sha256") or "").strip().lower()
                if not isinstance(b64, str) or len(expected_file_sha) != 64:
                    return _fail("SnapshotUnavailable", "Ogiltig innehållssignatur i återställningspunkten.")
                try:
                    raw_bytes = base64.b64decode(b64.encode("ascii"), validate=True)
                except Exception:
                    return _fail("SnapshotUnavailable", "Kunde inte avkoda återställningsdata.")
                if hashlib.sha256(raw_bytes).hexdigest() != expected_file_sha:
                    return _fail("SnapshotUnavailable", "Kontrollsumma för återställningsfil stämmer inte.")
                validated_ops.append((rel, True, raw_bytes))

            try:
                for rel, existed, raw_bytes in validated_ops:
                    if not existed:
                        work_dir, dest, clean_rel = _resolve_work_target(root, rel)
                        if dest.is_symlink():
                            raise ReviewError("PathRejected")
                        if dest.is_file():
                            dest.unlink()
                            _prune_empty_dirs(work_dir, clean_rel.split("/"))
                    else:
                        assert raw_bytes is not None
                        place_work_file(root, rel, raw_bytes)
                plan = self._refresh_locked(plan, actor=actor)
            except ReviewError as exc:
                return _fail(exc.error_class, exc.error_class)

            snapshot["rolled_back"] = True
            snapshot["rolled_back_at"] = self._now().isoformat()
            snapshot["rolled_back_work_sha256"] = str(plan.get("work_sha256") or "")
            atomic_write_text(snap_path, json.dumps(snapshot, ensure_ascii=False, indent=2))
            restored_files = [rel for rel, _ex, _b in validated_ops]

        self._audit(
            actor,
            plan,
            "wp_review_last_edit_rollback",
            True,
            restored_files=restored_files,
            before_work_sha256=snapshot.get("before_work_sha256"),
        )
        return _ok(
            "Senaste sandlådeändringen återställdes.",
            plan_id=plan_id,
            site_id=site_id,
            status=plan["status"],
            work_sha256=plan["work_sha256"],
            base_sha256=plan["base_sha256"],
            before_work_sha256=snapshot.get("before_work_sha256"),
            restored_files=restored_files,
        )

    def extend(self, site_id: str, plan_id: str, *, actor: str) -> WpOpsResult:
        denied = self._need(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_review_extend"
        )
        if denied is not None:
            return denied
        with self._locks(site_id, plan_id):
            plan = self._row(site_id, plan_id)
            if plan is None:
                return _fail("UnknownPlan", "Okänd plan.")
            if str(plan.get("status") or "") in _NON_EXPIRING_STATUSES:
                return _fail("PlanNotEditable", "Planen kan inte förlängas.")
            if plan.get("status") == "expired" or self._past(plan):
                self._mark_expired(plan)
                return _fail("Expired", "Planen har gått ut.")
            if plan.get("extended"):
                return _fail("ExtendUsed", "Planen är redan förlängd en gång.")
            current = effective_expires_at(plan)
            if current is None:
                return _fail("Expired", "Planen har gått ut.")
            plan["expires_at"] = (current + _TTL).isoformat()
            plan["extended"] = True
            self._replace(plan)
        self._audit(actor, plan, "wp_review_extend", True)
        return _ok("Planen förlängdes tolv timmar.", plan_id=plan_id, expires_at=plan["expires_at"])

    def expire_due(self, *, actor: str = "agent") -> int:
        count = 0
        for plan in self._load():
            if plan.get("status") in ({"expired"} | _NON_EXPIRING_STATUSES) or not self._past(plan):
                continue
            self._mark_expired(plan)
            self._audit(actor, plan, "wp_review_expire", True)
            count += 1
        return count

    def note_process_restart(self, *, actor: str = "agent") -> int:
        count = 0
        for plan in self._load():
            sandbox = dict(plan.get("sandbox") or {})
            if sandbox.get("state") not in {"created", "started", "running"}:
                continue
            sandbox["state"] = "stopped"
            sandbox["container"] = "stopped"
            sandbox["port"] = None
            plan["sandbox"] = sandbox
            if str(plan.get("status") or "") not in _PROTECTED_STAGING_OR_LIVE_STATUSES:
                plan["status"] = "sandbox_expired"
            self._replace(plan)
            self._audit(actor, plan, "wp_review_restart", True, outcome="stopped")
            count += 1
        return count

    # --- Component preparation & internal hooks (preserved for Section 5 monkeypatches) ---

    def _prepare(
        self,
        site: Site,
        kind: str,
        slug: str,
        verified_theme: VerifiedTheme | None,
        verified_plugin: VerifiedPlugin | None,
    ) -> dict[str, Any]:
        if kind == "plugin":
            return self._prepare_plugin(site, slug, verified_plugin)
        if kind == "mu_plugin":
            return self._prepare_mu_plugin(site, slug)
        return self._prepare_theme(site, slug, verified_theme)

    def _prepare_mu_plugin(self, site: Site, slug: str) -> dict[str, Any]:
        from ecom_ops.wp_ops.plugin_policy import is_bridge_plugin
        from ecom_ops.wp_ops.review.component_reader import read_site_component

        default_slug = f"azom-mu-{site.id}"
        chosen = slug or default_slug
        if not SLUG.fullmatch(chosen):
            raise ReviewError("SlugRejected")
        if chosen == "woocommerce":
            return _prepared([], "rejected", "unknown", "WooCoreRefused", chosen)
        if is_bridge_plugin(chosen):
            return _prepared([], "rejected", "unknown", "BridgeSelfProtectionRefused", chosen)
        files = read_site_component(self._transport(site), site.files_root, "mu_plugin", chosen)
        if files:
            return _prepared(files, "validated", "mu_plugin", "", chosen)
        if chosen.startswith("azom-"):
            return _prepared(mu_plugin_skeleton(chosen), "validated", "mu_plugin", "", chosen)
        return _prepared([], "fork_not_approved", "unknown", "ThirdPartyPluginRefused", chosen)

    def _prepare_plugin(
        self, site: Site, slug: str, verified: VerifiedPlugin | None
    ) -> dict[str, Any]:
        from ecom_ops.wp_ops.plugin_policy import is_bridge_plugin
        from ecom_ops.wp_ops.review.component_reader import read_site_component

        reserved = site_plugin_slug(site.id)
        chosen = slug or reserved
        if not SLUG.fullmatch(chosen):
            raise ReviewError("SlugRejected")
        if chosen == "woocommerce":
            return _prepared([], "rejected", "unknown", "WooCoreRefused", chosen)
        if is_bridge_plugin(chosen):
            return _prepared([], "rejected", "unknown", "BridgeSelfProtectionRefused", chosen)
        if verified is not None:
            if not SLUG.fullmatch(verified.slug) or verified.slug != chosen:
                return _prepared([], "rejected", "unknown", "PluginNotVerified", chosen)
            files = read_site_component(self._transport(site), site.files_root, "plugin", chosen)
            if not files:
                return _prepared([], "draft", "existing_plugin", "ComponentMissing", chosen)
            return _prepared(files, "validated", "existing_plugin", "", chosen)
        if chosen == reserved:
            return _prepared(plugin_skeleton(reserved), "validated", "site_plugin", "", reserved)
        if chosen.startswith("azom-"):
            files = read_site_component(self._transport(site), site.files_root, "plugin", chosen)
            if files:
                return _prepared(files, "validated", "site_plugin", "", chosen)
            return _prepared(plugin_skeleton(chosen), "validated", "site_plugin", "", chosen)
        return _prepared([], "fork_not_approved", "unknown", "ThirdPartyPluginRefused", chosen)

    def _prepare_theme(self, site: Site, slug: str, verified: VerifiedTheme | None) -> dict[str, Any]:
        from ecom_ops.wp_ops.review.component_reader import read_site_component

        if verified is None:
            return _prepared([], "draft", "unknown", "", slug or "")
        if not SLUG.fullmatch(verified.stylesheet) or not SLUG.fullmatch(verified.template):
            raise ReviewError("SlugRejected")
        if verified.template == verified.stylesheet:
            child = f"{verified.stylesheet}-child"
            if not SLUG.fullmatch(child):
                raise ReviewError("SlugRejected")
            return _prepared(child_skeleton(verified.stylesheet), "validated", "no_child", "", child)
        if slug == verified.template:
            return _prepared([], "rejected", "child", "ParentThemeBlocked", slug)
        if slug != verified.stylesheet:
            return _prepared([], "draft", "unknown", "ThemeRelationshipUnknown", slug)
        files = read_site_component(self._transport(site), site.files_root, "theme", slug)
        if not files:
            return _prepared([], "draft", "child", "ComponentMissing", slug)
        return _prepared(files, "validated", "child", "", slug)

    def _holds(self, actor: str, *perms: Permission) -> bool:
        try:
            resolved = resolve_actor(actor)
        except AccessDenied:
            return False
        return all(resolved.has(perm) for perm in perms)

    def _need(self, actor: str, *perms: Permission, action: str) -> WpOpsResult | None:
        try:
            resolved = resolve_actor(actor)
            for perm in perms:
                require_permission(resolved, perm)
        except AccessDenied:
            self._audit_bare(actor, action, False, error_class="AccessDenied")
            return _fail("AccessDenied", "Saknar behörighet.")
        return None

    def _site(self, site_id: str) -> tuple[Site | None, WpOpsResult | None]:
        site = site_by_id(self._sites(), site_id)
        if site is None:
            return None, _fail("UnknownSite", "Okänd webbplats.", site_id=site_id)
        return site, None

    def _sites(self) -> tuple[Site, ...]:
        return load_sites(self.registry_path, data_dir=self.data_dir)

    def _transport(self, site: Site) -> object:
        if self.transport_factory is not None:
            return self.transport_factory(site)
        from ecom_ops.integrations.wp_files_ssh import build_file_transport

        return build_file_transport(site, self.data_dir)

    def _now(self) -> datetime:
        return self.store.now()

    def _past(self, plan: dict[str, Any]) -> bool:
        return self.store.is_past(plan)

    def _locks(self, site_id: str, plan_id: str):
        return self.store.locks(site_id, plan_id)

    @contextlib.contextmanager
    def _store_file_lock(self) -> Iterator[None]:
        with self.store.file_lock():
            yield

    def _load(self) -> list[dict[str, Any]]:
        return self.store.load()

    def _save(self, plans: list[dict[str, Any]]) -> None:
        self.store.save(plans)

    def _replace(self, plan: dict[str, Any]) -> None:
        self.store.replace(plan, save_fn=self._save, file_lock_fn=self._store_file_lock)

    def _row(self, site_id: str, plan_id: str) -> dict[str, Any] | None:
        return self.store.find_row(site_id, plan_id, replace_fn=self._replace)

    def _fresh(self, plan: dict[str, Any], *, allow_superseded_read: bool = False) -> WpOpsResult | None:
        return self.store.fresh_guard(
            plan, allow_superseded_read=allow_superseded_read, replace_fn=self._replace
        )

    def _gate(self, plan: dict[str, Any], base_sha256: str, work_sha256: str) -> WpOpsResult | None:
        return self.store.gate_guard(plan, base_sha256, work_sha256, replace_fn=self._replace)

    def _expire_if_due(self, plan: dict[str, Any]) -> None:
        if plan.get("status") != "expired" and self._past(plan):
            self._mark_expired(plan)

    def _mark_expired(self, plan: dict[str, Any]) -> None:
        self.store.mark_expired(plan, replace_fn=self._replace)

    def _view(self, plan: dict[str, Any], *, include_diff: bool) -> dict[str, Any]:
        return self.store.view(plan, include_diff=include_diff)

    def _public(self, plan: dict[str, Any]) -> dict[str, Any]:
        return public_plan(plan)

    def _same_target(self, older: dict[str, Any], plan: dict[str, Any]) -> bool:
        return same_target(older, plan)

    def _audit(self, actor: str, plan: dict[str, Any], action: str, success: bool, **extra: Any) -> None:
        details = {
            "site_id": plan.get("site_id"),
            "plan_id": plan.get("plan_id"),
            "status": plan.get("status"),
            "base_sha256": plan.get("base_sha256"),
            "work_sha256": plan.get("work_sha256"),
            "live_calls": False,
        }
        details.update(extra)
        self._audit_bare(actor, action, success, **details)

    def _audit_bare(self, actor: str, action: str, success: bool, **details: Any) -> None:
        hidden = {"diff", "text", "source", "new_text", "content", "body", "summary"}
        safe = {key: value for key, value in details.items() if key not in hidden}
        log_action(
            actor=actor,
            action=action,
            target="wp_sites",
            target_id=str(safe.get("site_id") or safe.get("plan_id") or "") or None,
            success=success,
            details=safe,
        )


__all__ = [
    "ReviewPlans",
]
