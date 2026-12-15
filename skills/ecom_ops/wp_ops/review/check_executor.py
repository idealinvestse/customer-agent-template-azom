"""Check catalog execution and current-evidence verification for review plans.

Looks up ``run_catalog`` through the ``ecom_ops.wp_ops.review_plan`` facade module
so test monkeypatches targeting ``ecom_ops.wp_ops.review_plan.run_catalog`` remain
effective without leaking real local processes.
"""

from __future__ import annotations

import logging
import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import is_dataclass
from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import Any

from ecom_ops.rbac import Permission
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.models import WpOpsResult
from ecom_ops.wp_ops.review.capabilities import probe_host_capabilities
from ecom_ops.wp_ops.review.checks import (
    JOBS,
    PROFILE,
    PROFILE_VERSION,
    bind_artifacts,
    is_page_draft_only,
    requirements,
    run_catalog,
    run_is_publishable,
    run_job,
    stamp_run,
    suite_status,
)
from ecom_ops.wp_ops.review.preview_coordinator import list_artifact_pngs
from ecom_ops.wp_ops.review.runner import sandbox_enabled, versions_unknown
from ecom_ops.wp_ops.review.store import (
    _NON_EDITABLE,
    _diff_ops,
    _fail,
    _generation,
    _ok,
    _resolve_parent_theme,
    _text_files,
    _unified,
)
from ecom_ops.wp_ops.review.workspace_io import (
    ReviewError,
    tree_hash,
    workspace_root,
    write_diff,
    write_manifest,
)

_FACADE_MODULE = "ecom_ops.wp_ops.review_plan"
_LOG = logging.getLogger(__name__)
_BRIDGE_VERSION_CACHE_TTL_S = 300.0
_BRIDGE_VERSION_CACHE_LOCK = threading.Lock()
_BRIDGE_VERSION_CACHE: dict[str, tuple[float, dict[str, str]]] = {}


def _changed_text_files(root: Path) -> list[tuple[str, str]]:
    """Return ``(rel, text)`` pairs for files added or modified in ``work/`` vs ``base/``."""
    out: list[tuple[str, str]] = []
    for op, rel, data, _existed in _diff_ops(root):
        if op == "write" and data is not None:
            out.append((rel, data.decode("utf-8", errors="replace")))
    return out


def _effective_check_files(root: Path) -> tuple[list[tuple[str, str]], bool]:
    """Scope standalone ``page_draft.json`` workspaces to changed draft files only."""
    changed = _changed_text_files(root)
    if is_page_draft_only(changed):
        return changed, True
    return _text_files(root / "work"), False


def _hydrate_site_versions_from_bridge(site: Any) -> Any:
    """Populate missing WP/PHP/Woo versions from live Bridge ``health()`` (TTL-cached)."""
    if site is None or not versions_unknown(site) or is_mock_mode():
        return site
    site_id = str(getattr(site, "id", "") or "").strip()
    now = time.monotonic()
    cached_versions: dict[str, str] | None = None
    if site_id:
        with _BRIDGE_VERSION_CACHE_LOCK:
            entry = _BRIDGE_VERSION_CACHE.get(site_id)
            if entry is not None and (now - entry[0]) <= _BRIDGE_VERSION_CACHE_TTL_S:
                cached_versions = dict(entry[1])

    if cached_versions is None:
        try:
            from ecom_ops.integrations.wp.bridge_client import BridgeError, bridge_client_for_site

            bc = bridge_client_for_site(site)
            if bc is None or not bc.is_live:
                return site
            health = bc.health()
        except (BridgeError, OSError, RuntimeError, ValueError) as exc:
            _LOG.debug("Bridge version hydration skipped for %s (%s)", site_id, type(exc).__name__)
            return site
        if not isinstance(health, dict):
            return site
        cached_versions = {
            "wordpress_version": str(health.get("wp_version") or health.get("wordpress_version") or "").strip()[:32],
            "php_version": str(health.get("php_version") or "").strip()[:32],
            "woo_version": str(health.get("woocommerce_version") or health.get("woo_version") or "").strip()[:32],
        }
        if site_id and any(cached_versions.values()):
            with _BRIDGE_VERSION_CACHE_LOCK:
                _BRIDGE_VERSION_CACHE[site_id] = (now, dict(cached_versions))

    updates: dict[str, str] = {}
    for field_name in ("wordpress_version", "php_version", "woo_version"):
        cur = str(getattr(site, field_name, "") or "").strip().lower()
        val = str(cached_versions.get(field_name) or "").strip()
        if cur in {"", "unknown", "unconfigured"} and val:
            updates[field_name] = val
    if not updates:
        return site
    if is_dataclass(site) and not isinstance(site, type):
        try:
            return dataclass_replace(site, **updates)
        except TypeError:
            return site
    return site


def _classify_check_retryability(
    status: str,
    checks: list[dict[str, Any]],
) -> tuple[bool, list[str], list[str]]:
    """Return ``(retryable, non_retryable_reasons, unavailable_jobs)`` for a check run."""
    unavailable_jobs: list[str] = []
    non_retryable_reasons: list[str] = []
    failed_jobs: list[str] = []
    for row in checks:
        if not isinstance(row, dict):
            continue
        job = str(row.get("job") or "").strip()
        st = str(row.get("status") or "").strip().lower()
        if st == "failed" and job:
            failed_jobs.append(job)
        elif st == "unavailable" and job:
            unavailable_jobs.append(job)
            reason = str(row.get("reason") or row.get("sandbox_error_code") or "runtime_unavailable").strip()
            if reason and reason not in non_retryable_reasons:
                non_retryable_reasons.append(reason)
    if status == "checks_incomplete" and not failed_jobs and unavailable_jobs:
        return False, non_retryable_reasons, unavailable_jobs
    return True, non_retryable_reasons, unavailable_jobs


def resolve_run_catalog() -> Callable[..., list[dict[str, Any]]]:
    """Return ``review_plan.run_catalog`` when loaded so facade monkeypatches take effect."""
    facade = sys.modules.get(_FACADE_MODULE)
    if facade is not None:
        fn = getattr(facade, "run_catalog", None)
        if callable(fn):
            return fn
    return run_catalog


def verify_current_evidence(data_dir: Path, plan: dict[str, Any]) -> WpOpsResult | None:
    """Return ``None`` when ``plan`` has fresh, publishable check evidence for its current tree."""
    plan_id = str(plan.get("plan_id") or "")
    site_id = str(plan.get("site_id") or "")
    try:
        root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError as exc:
        return _fail(exc.error_class, exc.error_class, plan_id=plan_id)
    if not (root / "base").is_dir() or not (root / "work").is_dir():
        return _fail(
            "WorkspaceNotResumable",
            "Arbetsytan saknas.",
            plan_id=plan_id,
            status="not_resumable",
        )
    base_now = tree_hash(root / "base")
    work_now = tree_hash(root / "work")
    if base_now != plan.get("base_sha256") or work_now != plan.get("work_sha256"):
        return _fail("RevisionStale", "Revisionen har ändrats.", plan_id=plan_id, site_id=site_id)
    files, _page_draft_only = _effective_check_files(root)
    kind = str(plan.get("kind") or "")
    risk = str(plan.get("risk") or "low")
    run = plan.get("check_run") if isinstance(plan.get("check_run"), dict) else {}
    if not run_is_publishable(kind, files, risk, list(plan.get("checks") or []), run):
        return _fail("EvidenceMissing", "Körningsbeviset räcker inte.", plan_id=plan_id, site_id=site_id)
    if run.get("base_sha256") != base_now or run.get("work_sha256") != work_now:
        return _fail(
            "RevisionStale",
            "Körningen gäller en äldre revision.",
            plan_id=plan_id,
            site_id=site_id,
        )
    if run.get("site_id") != site_id or run.get("plan_id") != plan_id:
        return _fail(
            "EvidenceMismatch",
            "Körningen gäller en annan plan.",
            plan_id=plan_id,
            site_id=site_id,
        )
    return None


def run_sandbox_catalog(
    plans_obj: Any,
    plan: dict[str, Any],
    root: Path,
    kind: str,
    files: list[tuple[str, str]],
    risk: str,
    artifact_dir: Path,
) -> list[dict[str, Any]]:
    """Run local vertical theme/plugin sandbox checks when enabled, falling back to ``run_catalog``."""
    catalog_fn = resolve_run_catalog()
    site_id = str(plan.get("site_id") or "")
    plan_id = str(plan.get("plan_id") or "")
    slug = str(plan.get("slug") or "")
    if is_page_draft_only(files):
        return catalog_fn(kind, files, risk, artifact_dir=artifact_dir)
    site, missing = plans_obj._site(site_id)
    if missing is not None or site is None:
        return catalog_fn(kind, files, risk, artifact_dir=artifact_dir)
    site = _hydrate_site_versions_from_bridge(site)
    try:
        if kind == "theme":
            from ecom_ops.integrations.wp_browser_smoke import run_vertical_theme_render
            from ecom_ops.wp_ops.review.theme_cache import resolve_or_cache_parent_theme

            parent_theme_slug: str | None = None
            parent_theme_dir: Path | None = None
            pt_info: dict[str, Any] = {}
            if plan.get("theme_relationship") == "child" or (root / "base" / "style.css").is_file():
                resolved_parent = _resolve_parent_theme(root, slug, None)
                if resolved_parent:
                    parent_theme_slug = resolved_parent
                    transport = plans_obj._transport(site)
                    bridge_cli = None
                    try:
                        from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

                        bridge_cli = bridge_client_for_site(site)
                    except Exception:
                        bridge_cli = None
                    pt_info = resolve_or_cache_parent_theme(
                        plans_obj.data_dir,
                        site,
                        resolved_parent,
                        transport=transport,
                        bridge_client=bridge_cli,
                        fetch=True,
                    )
                    if pt_info.get("available") and pt_info.get("path") is not None:
                        parent_theme_dir = Path(pt_info["path"])
            kwargs: dict[str, Any] = {
                "site": site,
                "site_id": site_id,
                "plan_id": plan_id,
                "slug": slug,
                "base_dir": root / "base",
                "work_dir": root / "work",
                "artifact_dir": artifact_dir,
                "risk": risk,
            }
            if parent_theme_slug is not None:
                kwargs["parent_theme_slug"] = parent_theme_slug
                if parent_theme_dir is not None:
                    kwargs["parent_theme_dir"] = parent_theme_dir
            outcome = run_vertical_theme_render(**kwargs)
            rows = list(outcome["checks"])
            if parent_theme_slug is not None and pt_info:
                for row in rows:
                    if isinstance(row, dict) and row.get("job") == "browser_smoke":
                        row["parent_theme_origin"] = str(pt_info.get("source") or "none")
                        if pt_info.get("sha256"):
                            row["parent_theme_sha256"] = str(pt_info["sha256"])
                        if pt_info.get("reason"):
                            row["parent_theme_reason"] = str(pt_info["reason"])
            return rows
        if kind == "plugin":
            from ecom_ops.integrations.wp_browser_smoke import run_vertical_plugin_smoke

            outcome = run_vertical_plugin_smoke(
                site=site,
                site_id=site_id,
                plan_id=plan_id,
                slug=slug,
                base_dir=root / "base",
                work_dir=root / "work",
                artifact_dir=artifact_dir,
                risk=risk,
            )
            return list(outcome["checks"])
    except ReviewError as exc:
        err_code = str(exc.error_class or "SandboxError").strip() or "SandboxError"
        err_detail = str(exc or err_code).strip()[:200]
        fallback_rows = catalog_fn(kind, files, risk, artifact_dir=artifact_dir)
        annotated: list[dict[str, Any]] = []
        target_tagged = False
        for row in fallback_rows:
            item = dict(row) if isinstance(row, dict) else row
            if (
                isinstance(item, dict)
                and item.get("job") == "browser_smoke"
                and item.get("status") == "unavailable"
            ):
                item["reason"] = f"sandbox_error:{err_code}"
                item["sandbox_error_code"] = err_code
                item["sandbox_error_detail"] = err_detail
                item["summary"] = (
                    f"browser_smoke unavailable: {err_code} ({err_detail})"
                    if err_detail and err_detail != err_code
                    else f"browser_smoke unavailable: {err_code}"
                )
                target_tagged = True
            annotated.append(item)
        if not target_tagged:
            for item in annotated:
                if isinstance(item, dict) and item.get("status") == "unavailable":
                    job_name = str(item.get("job") or "sandbox")
                    item["reason"] = f"sandbox_error:{err_code}"
                    item["sandbox_error_code"] = err_code
                    item["sandbox_error_detail"] = err_detail
                    item["summary"] = (
                        f"{job_name} unavailable: {err_code} ({err_detail})"
                        if err_detail and err_detail != err_code
                        else f"{job_name} unavailable: {err_code}"
                    )
                    break
        return annotated
    return catalog_fn(kind, files, risk, artifact_dir=artifact_dir)


def _maybe_run_theme_preview(
    plans_obj: Any,
    site_id: str,
    plan_id: str,
    kind: str,
    *,
    actor: str,
    preview_path: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if kind != "theme":
        return None, None
    from ecom_ops.integrations.wp_live_preview import live_preview_enabled

    if not live_preview_enabled():
        return None, None
    effective_path = str(preview_path or "").strip() or "/"
    try:
        pv = plans_obj.live_preview(site_id, plan_id, actor=actor, path=effective_path)
        if pv.ok:
            return dict(pv.data or {}), None
        return None, str((pv.data or {}).get("error_class") or "LivePreviewFailed")
    except ReviewError as exc:
        return None, exc.error_class
    except Exception:
        return None, "LivePreviewFailed"


def execute_checks(
    plans_obj: Any,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    force: bool = False,
) -> WpOpsResult:
    """Run check catalog for one review plan, stamp evidence, and optionally run live preview."""
    denied = plans_obj._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_checks")
    if denied is not None:
        return denied
    cached_hit: dict[str, Any] | None = None
    with plans_obj._locks(site_id, plan_id):
        plan = plans_obj._row(site_id, plan_id)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        blocked = plans_obj._fresh(plan)
        if blocked is not None:
            return blocked
        cur_status = str(plan.get("status") or "")
        if cur_status in {"rejected", "fork_not_approved", "draft"}:
            return _fail(
                str(plan.get("error_class") or "NotValidated"),
                "Planen är inte validerad.",
            )
        if cur_status in (_NON_EDITABLE | {"staging_deployed", "staging_approved"}):
            return _fail(
                "PlanNotEditable",
                f"Kontroller kan inte köras för en plan med status '{cur_status}'.",
                plan_id=plan_id,
                site_id=site_id,
                status=cur_status,
            )
        root = workspace_root(plans_obj.data_dir, site_id, plan_id)
        files, page_draft_only = _effective_check_files(root)
        kind = str(plan.get("kind") or "")
        risk = str(plan.get("risk") or "low")
        policy = requirements(kind, files, risk)
        base_now_pre = tree_hash(root / "base")
        work_now_pre = tree_hash(root / "work")
        existing_run = plan.get("check_run") if isinstance(plan.get("check_run"), dict) else {}
        existing_checks = list(plan.get("checks") or [])
        cur_sandbox = sandbox_enabled()
        site_pre, _ = plans_obj._site(site_id)
        parent_slug_pre = ""
        if kind == "theme" and (
            plan.get("theme_relationship") == "child" or (root / "base" / "style.css").is_file()
        ):
            parent_slug_pre = str(_resolve_parent_theme(root, str(plan.get("slug") or ""), None) or "")
        req_jobs_pre = [j for j, lvl in policy.items() if lvl == "required"]
        cap_report = probe_host_capabilities(
            site=site_pre,
            parent_theme_slug=parent_slug_pre,
            data_dir=plans_obj.data_dir,
            transport=plans_obj._transport(site_pre) if site_pre is not None else None,
            required_jobs=req_jobs_pre,
        )
        cur_env_fp = str(cap_report.get("environment_fingerprint") or "")
        cur_per_job_fp = dict(cap_report.get("per_job_fingerprints") or {})
        prev_env_fp = str(existing_run.get("environment_fingerprint") or "")
        prev_per_job_fp = (
            dict(existing_run.get("per_job_fingerprints"))
            if isinstance(existing_run.get("per_job_fingerprints"), dict)
            else {}
        )
        same_snapshot = (
            not force
            and cur_status in {"tests_passed", "tests_failed", "checks_incomplete"}
            and bool(existing_checks)
            and bool(existing_run.get("run_id"))
            and existing_run.get("site_id") == site_id
            and existing_run.get("plan_id") == plan_id
            and existing_run.get("base_sha256") == base_now_pre
            and existing_run.get("work_sha256") == work_now_pre
            and existing_run.get("policy") == policy
            and bool(existing_run.get("sandbox_enabled", cur_sandbox)) == cur_sandbox
        )
        env_matches = (prev_env_fp == cur_env_fp) if prev_env_fp else True
        if same_snapshot and env_matches:
            artifact_dir = root / "artifacts"
            cached_shots = list_artifact_pngs(artifact_dir)[:4]
            retryable, non_retryable_reasons, unavailable_jobs = _classify_check_retryability(
                cur_status, existing_checks
            )
            reused_ok = [
                str(r.get("job"))
                for r in existing_checks
                if isinstance(r, dict) and r.get("status") == "passed" and r.get("job")
            ]
            cached_hit = {
                "plan_id": plan_id,
                "site_id": site_id,
                "status": cur_status,
                "checks": existing_checks,
                "check_run": dict(existing_run),
                "screenshots": cached_shots,
                "screenshot_paths": [str(artifact_dir / name) for name in cached_shots],
                "sandbox_representative": False,
                "cached": True,
                "page_draft_only": page_draft_only,
                "work_sha256": work_now_pre,
                "retryable": retryable,
                "non_retryable_reasons": non_retryable_reasons,
                "unavailable_jobs": unavailable_jobs,
                "environment_fingerprint": cur_env_fp,
                "per_job_fingerprints": cur_per_job_fp,
                "host_capabilities": dict(cap_report.get("capabilities") or {}),
                "missing_capabilities": list(cap_report.get("missing_capabilities") or []),
                "rerun_jobs": [],
                "reused_jobs": reused_ok,
            }
        else:
            targeted_affected: set[str] = set()
            targeted_reused_rows: dict[str, dict[str, Any]] = {}
            if same_snapshot and not env_matches:
                for row in existing_checks:
                    if not isinstance(row, dict):
                        continue
                    jname = str(row.get("job") or "")
                    if not jname:
                        continue
                    changed_fp = bool(
                        prev_per_job_fp and cur_per_job_fp.get(jname) != prev_per_job_fp.get(jname)
                    )
                    if changed_fp or row.get("status") == "unavailable":
                        targeted_affected.add(jname)
                    elif row.get("status") in {"passed", "not_applicable"}:
                        targeted_reused_rows[jname] = dict(row)
                for jname in policy:
                    if jname not in targeted_reused_rows:
                        targeted_affected.add(jname)
            generation = _generation(plan) + 1
            run_id = "cr-" + secrets.token_hex(6)
            snapshot = {
                "run_id": run_id,
                "site_id": site_id,
                "plan_id": plan_id,
                "base_sha256": base_now_pre,
                "work_sha256": work_now_pre,
                "policy": policy,
                "sandbox_enabled": cur_sandbox,
                "environment_fingerprint": cur_env_fp,
                "per_job_fingerprints": cur_per_job_fp,
                "profile": PROFILE,
                "profile_version": PROFILE_VERSION,
                "started_at": plans_obj._now().isoformat(),
                "finished_at": "",
                "published": False,
            }
            plan["check_generation"] = generation
            plan["status"] = "checks_running"
            plan["check_run"] = snapshot
            plan["host_capabilities"] = dict(cap_report.get("capabilities") or {})
            plan["missing_capabilities"] = list(cap_report.get("missing_capabilities") or [])
            plans_obj._replace(plan)
            artifact_dir = root / "artifacts"

    if cached_hit is not None:
        return _ok("Kontrollerna är redan aktuella för denna revision (cache).", **cached_hit)

    rerun_jobs: list[str] = []
    reused_jobs: list[str] = []
    try:
        if targeted_affected and targeted_reused_rows:
            needs_sandbox = bool(
                sandbox_enabled()
                and not page_draft_only
                and ({"browser_smoke", "egress_probe"} & targeted_affected)
            )
            cat_fn = resolve_run_catalog()
            if needs_sandbox:
                fresh_rows = plans_obj._run_sandbox_catalog(plan, root, kind, files, risk, artifact_dir)
                by_job = {
                    str(r.get("job")): dict(r)
                    for r in fresh_rows
                    if isinstance(r, dict) and r.get("job")
                }
            elif cat_fn is not run_catalog:
                fresh_rows = cat_fn(kind, files, risk, artifact_dir=artifact_dir)
                by_job = {
                    str(r.get("job")): dict(r)
                    for r in fresh_rows
                    if isinstance(r, dict) and r.get("job")
                }
            else:
                from ecom_ops.integrations.wp.local_runtime import runtime_dir_from_env

                rt_dir = runtime_dir_from_env()
                rt_arg = rt_dir if rt_dir.exists() else None
                by_job = {}
                for job in JOBS:
                    if job in targeted_affected:
                        by_job[job] = run_job(
                            job, kind, files, risk, artifact_dir=artifact_dir, runtime_dir=rt_arg
                        )
            results = []
            for job in JOBS:
                if job in targeted_reused_rows and job not in targeted_affected:
                    results.append(dict(targeted_reused_rows[job]))
                    reused_jobs.append(job)
                elif job in by_job:
                    results.append(by_job[job])
                    rerun_jobs.append(job)
                else:
                    results.append(run_job(job, kind, files, risk, artifact_dir=artifact_dir))
                    rerun_jobs.append(job)
        elif page_draft_only:
            results = resolve_run_catalog()(kind, files, risk, artifact_dir=artifact_dir)
            rerun_jobs = [str(r.get("job")) for r in results if isinstance(r, dict) and r.get("job")]
        elif sandbox_enabled():
            results = plans_obj._run_sandbox_catalog(plan, root, kind, files, risk, artifact_dir)
            rerun_jobs = [str(r.get("job")) for r in results if isinstance(r, dict) and r.get("job")]
        else:
            results = resolve_run_catalog()(kind, files, risk, artifact_dir=artifact_dir)
            rerun_jobs = [str(r.get("job")) for r in results if isinstance(r, dict) and r.get("job")]
        crashed = False
    except Exception:
        results = []
        crashed = True

    if not crashed and cur_sandbox and not page_draft_only and parent_slug_pre:
        # Refresh capability fingerprint in case _run_sandbox_catalog just cached parent_theme.
        refreshed = probe_host_capabilities(
            site=site_pre,
            parent_theme_slug=parent_slug_pre,
            data_dir=plans_obj.data_dir,
            transport=None,
            required_jobs=req_jobs_pre,
        )
        cap_report = refreshed
        snapshot["environment_fingerprint"] = str(refreshed.get("environment_fingerprint") or cur_env_fp)
        snapshot["per_job_fingerprints"] = dict(refreshed.get("per_job_fingerprints") or cur_per_job_fp)

    with plans_obj._locks(site_id, plan_id):
        plan = plans_obj._row(site_id, plan_id)
        if plan is None:
            return _fail("UnknownPlan", "Okänd plan.")
        if plan.get("status") == "not_resumable":
            return _fail(
                "WorkspaceNotResumable",
                "Planens arbetsyta finns inte i backupen och kan inte återupptas.",
                plan_id=plan_id,
                status="not_resumable",
            )
        if plan.get("status") == "expired" or plans_obj._past(plan):
            if plan.get("status") != "expired":
                plans_obj._mark_expired(plan)
            return _fail("Expired", "Planen har gått ut.", plan_id=plan_id, status="expired")
        if _generation(plan) != generation:
            return _fail(
                "StaleRun",
                "En nyare ändring finns. Den här körningen skrevs inte.",
                plan_id=plan_id,
                site_id=site_id,
                status=plan.get("status"),
            )
        root = workspace_root(plans_obj.data_dir, site_id, plan_id)
        base_now = tree_hash(root / "base")
        work_now = tree_hash(root / "work")
        stamped = stamp_run(
            results,
            run_id=run_id,
            site_id=site_id,
            plan_id=plan_id,
            base_sha256=str(snapshot["base_sha256"]),
            work_sha256=str(snapshot["work_sha256"]),
            policy=policy,
            profile=PROFILE,
            profile_version=PROFILE_VERSION,
        )
        bind_artifacts(artifact_dir, stamped, snapshot)
        moved = base_now != snapshot["base_sha256"] or work_now != snapshot["work_sha256"]
        status = "checks_incomplete" if crashed or moved else suite_status(kind, files, risk, stamped)
        published = False
        if status == "tests_passed" and not moved and not crashed:
            candidate = {**snapshot, "published": True, "finished_at": plans_obj._now().isoformat()}
            if run_is_publishable(kind, files, risk, stamped, candidate):
                published = True
                snapshot = candidate
            else:
                status = "checks_incomplete"
        if not published:
            snapshot = {**snapshot, "published": False, "finished_at": plans_obj._now().isoformat()}
        plan["checks"] = stamped
        plan["status"] = status
        plan["check_run"] = snapshot
        plan["base_sha256"] = base_now
        plan["work_sha256"] = work_now
        plan["error_class"] = "RevisionChanged" if moved else ""
        plan["host_capabilities"] = dict(cap_report.get("capabilities") or {})
        plan["missing_capabilities"] = list(cap_report.get("missing_capabilities") or [])
        write_diff(root, _unified(root))
        write_manifest(root, plan)
        plans_obj._replace(plan)

    retryable, non_retryable_reasons, unavailable_jobs = _classify_check_retryability(
        status, stamped
    )
    failed_jobs = [
        str(row.get("job"))
        for row in stamped
        if isinstance(row, dict) and row.get("status") == "failed" and row.get("job")
    ]
    jobs_summary = {
        str(row.get("job")): str(row.get("status"))
        for row in stamped
        if isinstance(row, dict) and row.get("job")
    }
    plans_obj._audit(
        actor,
        plan,
        "wp_review_check",
        status == "tests_passed" or (status == "checks_incomplete" and not failed_jobs),
        outcome=status,
        run_id=run_id,
        jobs_summary=jobs_summary,
        failed_jobs=failed_jobs,
        unavailable_jobs=unavailable_jobs,
        page_draft_only=page_draft_only,
        cached=False,
    )

    sandbox_error_code: str | None = None
    sandbox_error_detail: str | None = None
    for row in results:
        if isinstance(row, dict) and row.get("sandbox_error_code"):
            sandbox_error_code = str(row.get("sandbox_error_code"))[:80]
            sandbox_error_detail = str(row.get("sandbox_error_detail") or sandbox_error_code)[:200]
            break

    browser_row = next(
        (r for r in results if isinstance(r, dict) and r.get("job") == "browser_smoke"),
        None,
    )
    rep_sandbox = (
        isinstance(browser_row, dict)
        and browser_row.get("status") in {"passed", "failed"}
        and browser_row.get("reason") != "sandbox_not_representative"
    )
    sandbox_shots = (
        [n for n in list_artifact_pngs(artifact_dir) if n.startswith(("base-", "work-"))]
        if rep_sandbox
        else []
    )
    preview_data, preview_error = _maybe_run_theme_preview(
        plans_obj,
        site_id,
        plan_id,
        kind,
        actor=actor,
        preview_path=str(plan.get("preview_path") or "").strip() or "/",
    )

    screenshots: list[str] = []
    if preview_data and preview_data.get("preview_rendered_changes") is not False:
        for name in preview_data.get("screenshots") or []:
            if isinstance(name, str) and name not in screenshots:
                screenshots.append(name)
    for name in sandbox_shots:
        if name not in screenshots:
            screenshots.append(name)
    screenshots = screenshots[:4]

    out_extra: dict[str, Any] = {
        "plan_id": plan_id,
        "site_id": site_id,
        "status": status,
        "checks": stamped,
        "check_run": snapshot,
        "screenshots": screenshots,
        "screenshot_paths": [str(artifact_dir / name) for name in screenshots],
        "sandbox_representative": rep_sandbox,
        "cached": False,
        "page_draft_only": page_draft_only,
        "work_sha256": work_now,
        "retryable": retryable,
        "non_retryable_reasons": non_retryable_reasons,
        "unavailable_jobs": unavailable_jobs,
        "environment_fingerprint": str(snapshot.get("environment_fingerprint") or cur_env_fp),
        "per_job_fingerprints": dict(snapshot.get("per_job_fingerprints") or cur_per_job_fp),
        "host_capabilities": dict(cap_report.get("capabilities") or {}),
        "missing_capabilities": list(cap_report.get("missing_capabilities") or []),
        "rerun_jobs": rerun_jobs,
        "reused_jobs": reused_jobs,
    }
    if sandbox_error_code is not None:
        out_extra["sandbox_error_code"] = sandbox_error_code
        out_extra["sandbox_error_detail"] = sandbox_error_detail

    preview_noop = preview_data is not None and preview_data.get("preview_rendered_changes") is False
    if preview_data is not None:
        out_extra["preview"] = preview_data
        out_extra["preview_rendered_changes"] = not preview_noop
        out_extra["visual_health_ok"] = bool(preview_data.get("visual_health_ok", True))
        out_extra["needs_visual_fix"] = bool(preview_data.get("needs_visual_fix", preview_noop))
        out_extra["self_check_image_path"] = (
            preview_data.get("self_check_image_path") if not preview_noop else None
        )
        out_extra["new_unpreviewed_files"] = list(preview_data.get("new_unpreviewed_files") or [])
        if preview_noop:
            out_extra["preview_status"] = "noop"
            out_extra["preview_noop_reason"] = preview_data.get("preview_noop_reason")
            out_extra["preview_hint"] = preview_data.get("preview_hint")
            out_extra["preview_note"] = str(
                preview_data.get("preview_hint")
                or "Ingen synlig ändring kunde renderas i statisk live-overlay."
            )
        else:
            out_extra["preview_status"] = "ok"
            out_extra["preview_note"] = (
                "Live-overlay-förhandsvisning lyckades med riktiga skärmdumpar från livesajten "
                "(lokal PHP-sandlåda är inte representativ för temat)."
                if not rep_sandbox
                else "Live-overlay-förhandsvisning lyckades."
            )
    elif preview_error is not None:
        out_extra["preview_error"] = preview_error
        out_extra["preview_status"] = "failed"
        out_extra["preview_note"] = f"Live-overlay-förhandsvisning misslyckades ({preview_error})."
    else:
        out_extra["preview_status"] = "skipped"
        out_extra["preview_note"] = ""

    msg = (
        "Kontrollerna är bokförda. Live-overlay-förhandsvisning gav inga synliga statiska ändringar."
        if preview_noop
        else (
            "Kontrollerna är bokförda. Live-overlay-förhandsvisning skapades med riktiga skärmdumpar "
            "från livesajten (lokal PHP-sandlåda är inte representativ för temat)."
            if preview_data is not None and not rep_sandbox
            else "Kontrollerna är bokförda."
        )
    )
    return _ok(msg, **out_extra)


__all__ = [
    "execute_checks",
    "resolve_run_catalog",
    "run_sandbox_catalog",
    "verify_current_evidence",
]
