"""WordPress & WooCommerce isolated PHP runtime, Chrome CDP browser, scope & acceptance verification tools."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp import woo_runtime as _woo_rt
from ecom_ops.wp_ops.change_impact import analyze_workspace_change_impact
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.review.workspace_io import read_manifest, tree_hash
from ecom_ops.wp_ops.review_workspace import ReviewError, workspace_root
from ecom_ops.wp_ops.static_checks import run_static_checks
from ecom_ops.wp_ops.store import atomic_write_text
from ecom_ops.wp_ops.tools.registry import register_tool
from ecom_ops.wp_ops.tools.types import ToolContext, ToolOutput
from ecom_ops.wp_ops.tools.validation import error_payload, safe_failure, short_text
from ecom_ops.wp_ops.tools.workspace import read_workspace_text_files
from ecom_ops.wp_ops.tools.workspace_io import authorize_editor_site
from ecom_ops.wp_ops.verification_policy import (
    EVIDENCE_ARTIFACT_FILES,
    VERIFIABLE_ACCEPTANCE_CRITERIA,
    VerificationPolicyService,
    bump_evidence_generation,
    classify_viewport_coverage,
    compute_evidence_digests,
    hold_workspace_verification_lock,
    invalidate_acceptance_verification,
    normalize_sha256,
    read_evidence_generation,
    resolve_verification_profile,
)
from ecom_ops.wp_ops.woo_dev_engine import (
    ALL_PURCHASE_FLOW_SCENARIOS,
    COMPONENT_SCOPES,
    analyze_deploy_coverage,
    build_synthetic_order_fixture,
    confirmation_render_is_verified,
    infer_site_locale_currency,
    render_order_confirmation_sandbox,
    resolve_render_context,
    run_cart_flow_sandbox,
    run_checkout_flow_sandbox,
    run_product_interactions_sandbox,
    verify_change_scope,
)

_LOG = logging.getLogger(__name__)
_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
_SAFE_IMG_REL_RE = re.compile(r"^(?:artifacts/)?[A-Za-z0-9][A-Za-z0-9._/-]{0,120}\.png$")
_SANDBOX_META_FILES = frozenset({"page_draft.json", "product_edits.json", "preview_overlay.json"})


# ---------------------------------------------------------------------------
# Outcome formatters
# ---------------------------------------------------------------------------


def _rt_inspect_outcome(data: dict[str, Any], _reads: int | None) -> str:
    tpl = short_text(data.get("active_confirmation_template"), 40)
    exec_flag = "runtime" if data.get("runtime_executed") else "ej-exekverad"
    return f"runtime-inspektion: {tpl or '-'} ({exec_flag})"


def _rt_trace_outcome(data: dict[str, Any], _reads: int | None) -> str:
    hooks = data.get("executed_hooks") or []
    return f"spårade {len(hooks)} hook-anrop" if data.get("runtime_executed") else "hook-spårning ej exekverad"


def _rt_order_outcome(data: dict[str, Any], _reads: int | None) -> str:
    oid = data.get("order_id") or "-"
    sc = short_text((data.get("fixture") or {}).get("scenario"), 24)
    return f"syntetisk order #{oid} ({sc})"


def _rt_confirm_outcome(data: dict[str, Any], _reads: int | None) -> str:
    st = short_text(data.get("status"), 28)
    app = short_text(data.get("functional_approval"), 28)
    return f"runtime-tacksida: {st} ({app})"


def _rt_product_outcome(data: dict[str, Any], _reads: int | None) -> str:
    tgt = data.get("target_render") if isinstance(data.get("target_render"), dict) else {}
    pid = tgt.get("product_id") or "-"
    st = "ok" if data.get("ok") and data.get("runtime_executed") else short_text(data.get("reason") or "ej-exekverad", 24)
    return f"produkttest #{pid}: {st}"


def _browser_interact_outcome(data: dict[str, Any], _reads: int | None) -> str:
    vps = data.get("viewports") if isinstance(data.get("viewports"), dict) else {}
    st = "ok" if data.get("ok") else short_text(data.get("reason") or "avvikelse", 28)
    return f"webbläsarkontroll ({len(vps)} vyer): {st}"


def _browser_console_outcome(data: dict[str, Any], _reads: int | None) -> str:
    total = int(data.get("total_errors") or 0)
    return "webbläsarkonsol ren" if total == 0 and data.get("browser_verified") else f"konsolfel: {total}"


def _visual_reg_outcome(data: dict[str, Any], _reads: int | None) -> str:
    st = short_text(data.get("status"), 24)
    ratio = data.get("diff_ratio")
    return f"visuell diff: {st} ({ratio})" if ratio is not None else f"visuell diff: {st}"


def _scope_outcome(data: dict[str, Any], _reads: int | None) -> str:
    st = "verifierad" if data.get("scope_verified") else f"fel ({len(data.get('findings') or [])})"
    return f"scope-kontroll: {st}"


def _accept_outcome(data: dict[str, Any], _reads: int | None) -> str:
    return "acceptanskriterier uppfyllda" if data.get("ready_for_staging") else f"acceptans blockerad ({len(data.get('blocking_reasons') or [])})"


def _diagnose_outcome(data: dict[str, Any], _reads: int | None) -> str:
    issues = data.get("root_causes") or []
    return "diagnos ren" if not issues else f"diagnos: {len(issues)} åtgärdspunkt(er)"


def _reset_outcome(data: dict[str, Any], _reads: int | None) -> str:
    removed = data.get("removed") or []
    return f"runtime återställd ({len(removed)} rensade)"


def _impact_outcome(data: dict[str, Any], _reads: int | None) -> str:
    profs = ", ".join(str(p) for p in (data.get("detected_profiles") or ())) or "-"
    missing = len(data.get("missing_criteria") or ())
    return f"påverkansanalys: {profs} ({missing} saknade krav)"


def _cart_flow_outcome(data: dict[str, Any], _reads: int | None) -> str:
    if data.get("error_class") == "StaleEvidenceRejected":
        return "varukorgstest avvisat (inaktuell revision)"
    return "varukorgstest godkänt" if data.get("passed") else "varukorgstest misslyckades"


def _checkout_flow_outcome(data: dict[str, Any], _reads: int | None) -> str:
    if data.get("error_class") == "StaleEvidenceRejected":
        return "kassaflödestest avvisat (inaktuell revision)"
    return "kassaflödestest godkänt" if data.get("passed") else "kassaflödestest misslyckades"


def _product_interactions_outcome(data: dict[str, Any], _reads: int | None) -> str:
    if data.get("error_class") == "StaleEvidenceRejected":
        return "produktvariationstest avvisat (inaktuell revision)"
    return "produktvariationer godkända" if data.get("passed") else "produktvariationer misslyckades"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _scrub(tools: Any, site_obj: Any, value: Any, *, max_len: int = 280) -> Any:
    if isinstance(value, str):
        return tools._scrub_bounded(site_obj, value, max_len=max_len)
    if isinstance(value, dict):
        return {str(k): _scrub(tools, site_obj, v, max_len=max_len) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(tools, site_obj, v, max_len=max_len) for v in value]
    return value


def _read_artifact_json(ws_root: Path, rel_path: str, *, expected_work_sha: str = "") -> dict[str, Any] | None:
    target = (ws_root / rel_path).resolve()
    base = ws_root.resolve()
    if base not in target.parents or target.is_symlink() or not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    if expected_work_sha:
        norm_expected = normalize_sha256(expected_work_sha)
        norm_art = normalize_sha256(parsed.get("work_sha256"))
        if not norm_expected or not norm_art or norm_art != norm_expected:
            return None
    return parsed


def _write_artifact_json(ws_root: Path, rel_path: str, payload: dict[str, Any]) -> None:
    target = (ws_root / rel_path).resolve()
    base = ws_root.resolve()
    if base not in target.parents or target.is_symlink():
        raise ReviewError("PathRejected")
    mc = read_manifest(ws_root).get("mission_contract")
    if isinstance(mc, dict) and mc.get("contract_sha256"):
        payload.setdefault("contract_sha256", str(mc["contract_sha256"]))
        payload.setdefault("contract_revision", int(mc.get("contract_revision") or 1))
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2))
    if target.name in EVIDENCE_ARTIFACT_FILES:
        invalidate_acceptance_verification(ws_root, trigger_artifact=target.name)


def snapshot_verification_state(plan_row: dict[str, Any], ws_root: Path, *, artifact: str = "") -> dict[str, Any]:
    """Capture immutable revision + per-artifact generation snapshot before unlocked execution."""
    mc = plan_row.get("mission_contract") if isinstance(plan_row.get("mission_contract"), dict) else {}
    return {
        "check_generation": int(plan_row.get("check_generation") or 0),
        "work_sha256": normalize_sha256(plan_row.get("work_sha256")),
        "tree_sha256": tree_hash(ws_root / "work"),
        "contract_sha256": normalize_sha256(mc.get("contract_sha256")),
        "contract_revision": int(mc.get("contract_revision") or 0),
        "artifact": Path(str(artifact or "")).name if artifact else "",
        "evidence_generation": read_evidence_generation(ws_root, artifact=artifact),
    }


def _stale_evidence_payload(
    *,
    site_id: str,
    plan_id: str,
    snap: dict[str, Any],
    reason: str,
    actual_gen: int,
) -> dict[str, Any]:
    err = error_payload("StaleEvidenceRejected")
    err.update(
        {
            "ok": False,
            "passed": False,
            "execution_status": "stale",
            "failure_class": "stale_evidence_rejected",
            "reason": reason,
            "site_id": site_id,
            "plan_id": plan_id,
            "work_sha256": snap["work_sha256"],
            "expected_generation": snap["evidence_generation"],
            "actual_generation": actual_gen,
        }
    )
    return err


def commit_workspace_evidence(
    tools: Any,
    ops: Any,
    *,
    site_id: str,
    plan_id: str,
    ws_root: Path,
    rel_path: str,
    snap: dict[str, Any],
    payload: dict[str, Any],
    extra_text_writes: list[tuple[str, str]] | None = None,
    extra_json_writes: list[tuple[str, dict[str, Any]]] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify revision/generation, publish evidence atomically, and preserve PlanStore -> verification lock order."""
    resolved_ops = ops or tools._review_plans()
    # 1. PlanStore read BEFORE entering hold_workspace_verification_lock (single strict lock order).
    latest_row = resolved_ops.get(plan_id, site_id=site_id)
    art_name = Path(rel_path).name

    stale_reason = ""
    actual_gen = int(snap["evidence_generation"])
    base = ws_root.resolve()
    with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
        cur_tree_sha = tree_hash(ws_root / "work")
        actual_gen = read_evidence_generation(ws_root, artifact=art_name)
        if not isinstance(latest_row, dict):
            stale_reason = "plan_missing"
        else:
            latest_gen = int(latest_row.get("check_generation") or 0)
            latest_work = normalize_sha256(latest_row.get("work_sha256"))
            mc_now = (
                latest_row.get("mission_contract")
                if isinstance(latest_row.get("mission_contract"), dict)
                else {}
            )
            latest_contract = normalize_sha256(mc_now.get("contract_sha256"))
            if latest_gen != int(snap["check_generation"]):
                stale_reason = "check_generation_changed"
            elif latest_work != snap["work_sha256"] or cur_tree_sha != snap["tree_sha256"]:
                stale_reason = "work_revision_changed"
            elif latest_contract != snap["contract_sha256"]:
                stale_reason = "contract_revision_changed"
            elif actual_gen != int(snap["evidence_generation"]):
                stale_reason = "concurrent_evidence_generation_conflict"

        if stale_reason:
            return False, _stale_evidence_payload(
                site_id=site_id,
                plan_id=plan_id,
                snap=snap,
                reason=stale_reason,
                actual_gen=actual_gen,
            )

        new_gen = bump_evidence_generation(ws_root, artifact=art_name)
        payload["site_id"] = site_id
        payload["plan_id"] = plan_id
        payload["work_sha256"] = snap["work_sha256"]
        if snap["contract_sha256"]:
            payload["contract_sha256"] = snap["contract_sha256"]
            payload["contract_revision"] = int(snap["contract_revision"] or 1)
        payload["evidence_generation"] = new_gen

        for erel, etext in extra_text_writes or ():
            etarget = (ws_root / erel).resolve()
            if base not in etarget.parents or etarget.is_symlink():
                raise ReviewError("PathRejected")
            atomic_write_text(etarget, etext)
        for jrel, jdoc in extra_json_writes or ():
            jdoc_copy = dict(jdoc)
            jdoc_copy["evidence_generation"] = new_gen
            _write_artifact_json(ws_root, jrel, jdoc_copy)
        _write_artifact_json(ws_root, rel_path, payload)

    # 2. Invalidate prior staging approval OUTSIDE hold_workspace_verification_lock on newer failure.
    exec_st = str(payload.get("execution_status") or "").strip().lower()
    is_failure = (
        payload.get("passed") is False
        or payload.get("ok") is False
        or exec_st in {"failed", "stale"}
        or (art_name == "acceptance_verification.json" and payload.get("ready_for_staging") is False)
    )
    if is_failure:
        store = getattr(resolved_ops, "store", None) or getattr(tools.service, "plans", None)
        if store is not None and hasattr(store, "invalidate_staging_approval_on_check_change"):
            store.invalidate_staging_approval_on_check_change(
                site_id,
                plan_id,
                reason=f"newer_check_failed:{art_name}",
                triggered_by=art_name,
            )
    return True, payload


def _load_plan_context(tools: Any, editor: Any, site_obj: Any, *, site_id: str, plan_id: str, actor: str) -> dict[str, Any]:
    from ecom_ops.wp_ops.tools.woo_dev import _load_theme_and_plugin_context

    return _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=actor,
        plan_id=plan_id,
        include_plugins=True,
    )


def _lookup_catalog_products(tools: Any, site_id: str) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    try:
        woo = tools._mock_woo_client(site_id=site_id)
        for row in woo.list_products(per_page=30):
            if not isinstance(row, dict) or not row.get("id"):
                continue
            cats: list[str] = []
            for c in row.get("categories") or ():
                if isinstance(c, dict) and c.get("slug"):
                    cats.append(str(c["slug"]).lower())
                elif isinstance(c, str) and c.strip():
                    cats.append(c.strip().lower())
            catalog.append(
                {
                    "id": int(row["id"]),
                    "name": str(row.get("name") or "")[:120],
                    "sku": str(row.get("sku") or "")[:40],
                    "slug": str(row.get("slug") or f"product-{row['id']}")[:80],
                    "price": str(row.get("regular_price") or row.get("price") or "1490"),
                    "regular_price": str(row.get("regular_price") or row.get("price") or "1490"),
                    "sale_price": str(row.get("sale_price") or ""),
                    "categories": cats,
                    "cross_sell_ids": [int(x) for x in (row.get("cross_sell_ids") or ()) if str(x).isdigit()],
                    "upsell_ids": [int(x) for x in (row.get("upsell_ids") or ()) if str(x).isdigit()],
                    "in_stock": str(row.get("stock_status") or "instock").lower() != "outofstock",
                    "purchasable": True,
                }
            )
    except Exception as exc:
        _LOG.debug("Woo mock catalog lookup skipped (%s)", type(exc).__name__)
    return catalog


def _parse_json_ws_files(ws_files: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    page_draft: dict[str, Any] | None = None
    product_edits: dict[str, Any] | None = None
    for fname, attr in (("page_draft.json", "pd"), ("product_edits.json", "pe")):
        raw = ws_files.get(fname)
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            if attr == "pd":
                page_draft = parsed
            else:
                product_edits = parsed
    return page_draft, product_edits


def _resolve_plan_and_root(
    tools: Any,
    ctx: ToolContext,
    arguments: dict[str, Any],
    *,
    ops: Any = None,
    write: bool = False,
) -> tuple[str, Any, Any, str, dict[str, Any], Path] | ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=write)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id = str(arguments["plan_id"])
    resolved_ops = ops or tools._review_plans()
    st_res = resolved_ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not st_res.ok:
        return tools._file_result(st_res, site_id)
    plan_row = resolved_ops.get(plan_id, site_id=site_id)
    if not isinstance(plan_row, dict):
        return ToolOutput(error_payload("ReviewPlanNotFound"), site_id)
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError as exc:
        return ToolOutput(error_payload(exc.error_class), site_id)
    return site_id, editor, site_obj, plan_id, plan_row, ws_root


# ---------------------------------------------------------------------------
# 12 Section-5 Runtime, Browser, Scope & Acceptance Verification Tools
# ---------------------------------------------------------------------------


@register_tool(
    name="wp_runtime_inspect",
    group="workspace",
    label="Inspektera faktiskt laddad mall & tema i runtime",
    short_label="Runtime-inspektion",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Valfri målsökväg (standard '/checkout/order-received/')."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_rt_inspect_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_inspect(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, _ws_root = resolved

    path = str(arguments.get("path") or "/checkout/order-received/").strip() or "/checkout/order-received/"
    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    static_ctx = resolve_render_context(
        path=path,
        theme_slug=ctx_files["theme_slug"],
        theme_files=ctx_files["theme_files"],
        active_plugins=ctx_files["active_plugins"],
    )
    rt = _woo_rt.execute_woo_php_runtime(
        ctx_files["theme_files"],
        mode="inspect",
        component_kind=str(plan_row.get("component_kind") or plan_row.get("kind") or "theme"),
        component_slug=str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child"),
    )
    payload = _scrub(tools, site_obj, rt, max_len=240)
    payload["ok"] = rt.get("availability") not in {"refused", "error"}
    payload["site_id"] = site_id
    payload["plan_id"] = plan_id
    payload["theme_slug"] = ctx_files["theme_slug"]
    payload["render_engine"] = static_ctx.get("render_engine")
    matched_files = static_ctx.get("matched_theme_files") or []
    payload.setdefault(
        "active_confirmation_template",
        matched_files[0] if matched_files else "default_woocommerce",
    )
    return ToolOutput(payload, site_id)


@register_tool(
    name="wp_runtime_trace_hooks",
    group="workspace",
    label="Spåra exekverade hooks i Woo-sandlåda",
    short_label="Spåra runtime-hooks",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "hooks": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 20,
                "description": "Valfri lista över hooks att exekvera och spåra.",
            },
            "scenario": {"type": "string", "description": "Valfritt order-scenario (t.ex. 'paid_order')."},
            "product_id": {"type": "integer", "minimum": 1, "description": "Valfritt produkt-ID att spåra produkthooks mot."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_rt_trace_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_trace_hooks(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, _ws_root = resolved

    hooks = arguments.get("hooks")
    if hooks is not None and (not isinstance(hooks, list) or not all(isinstance(h, str) for h in hooks)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    scenario = str(arguments.get("scenario") or "paid_order").strip().lower()
    try:
        fixture = build_synthetic_order_fixture(scenario)
    except ValueError as exc:
        err = error_payload("InvalidToolArguments")
        err["hint"] = str(exc)
        return ToolOutput(err, site_id)

    rt_payload: dict[str, Any] = {"fixture": fixture}
    if hooks is not None:
        rt_payload["hooks"] = [h.strip() for h in hooks if h.strip()][:20]
    raw_pid = arguments.get("product_id")
    if raw_pid is not None:
        if type(raw_pid) is not int or raw_pid < 1:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        catalog = _lookup_catalog_products(tools, site_id)
        rt_payload["catalog_products"] = catalog
        rt_payload["product"] = next((p for p in catalog if p["id"] == raw_pid), {"id": raw_pid, "name": f"Product #{raw_pid}", "price": "1990"})

    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    rt = _woo_rt.execute_woo_php_runtime(
        ctx_files["theme_files"],
        mode="trace_hooks",
        component_kind=str(plan_row.get("component_kind") or plan_row.get("kind") or "theme"),
        component_slug=str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child"),
        payload=rt_payload,
    )
    payload = _scrub(tools, site_obj, rt, max_len=240)
    payload["ok"] = rt.get("availability") not in {"refused", "error"}
    payload["site_id"] = site_id
    payload["plan_id"] = plan_id
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_runtime_create_order",
    group="workspace",
    label="Skapa syntetisk Woo-order i isolerad sandlåda",
    short_label="Skapa sandbox-order",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "scenario": {
                "type": "string",
                "enum": list(ALL_PURCHASE_FLOW_SCENARIOS),
                "description": "Köpflödesscenario för syntetisk order (standard 'paid_order').",
            },
            "currency": {"type": "string", "description": "Valutakod (t.ex. 'NOK')."},
            "locale": {"type": "string", "description": "Språk/locale (t.ex. 'nb_NO')."},
            "order_id": {"type": "integer", "minimum": 1, "description": "Valfritt syntetiskt order-ID."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_rt_order_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    mutates_workspace=False,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_create_order(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=True)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, _plan_row, ws_root = resolved

    scenario = str(arguments.get("scenario") or "paid_order").strip().lower()
    currency = str(arguments.get("currency") or "NOK").strip().upper()[:6] or "NOK"
    locale = str(arguments.get("locale") or "nb_NO").strip()[:16] or "nb_NO"
    if contains_real_pii({"scenario": scenario, "currency": currency, "locale": locale}):
        return ToolOutput(error_payload("RealPiiRefused"), site_id)

    catalog = _lookup_catalog_products(tools, site_id)
    try:
        fixture = build_synthetic_order_fixture(
            scenario,
            currency=currency,
            locale=locale,
            catalog_items=[
                {
                    "product_id": p["id"],
                    "name": p["name"],
                    "sku": p["sku"],
                    "slug": p["slug"],
                    "categories": p["categories"],
                    "cross_sell_ids": p["cross_sell_ids"],
                    "upsell_ids": p["upsell_ids"],
                    "quantity": 1,
                    "unit_price": float(p.get("price") or 1490),
                    "line_total": float(p.get("price") or 1490),
                    "in_stock": p["in_stock"],
                }
                for p in catalog
            ] or None,
        )
    except ValueError as exc:
        err = error_payload("InvalidToolArguments")
        err["hint"] = str(exc)
        return ToolOutput(err, site_id)

    raw_oid = arguments.get("order_id")
    if raw_oid is not None:
        if type(raw_oid) is not int or raw_oid < 1:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        fixture["order_id"] = raw_oid
        fixture["order_number"] = f"AZ-TEST-{raw_oid}"
        fixture["order_key"] = (
            "wc_order_synth_invalid_000" if fixture.get("valid_order_key") is False else f"wc_order_synth_valid_{raw_oid}"
        )

    oid = int(fixture["order_id"])
    with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
        _write_artifact_json(ws_root, f"artifacts/runtime_orders/{oid}.json", fixture)
    return ToolOutput(
        _scrub(
            tools,
            site_obj,
            {
                "ok": True,
                "site_id": site_id,
                "plan_id": plan_id,
                "order_id": oid,
                "fixture": fixture,
                "synthetic_data": True,
                "contains_real_pii": False,
                "side_effects_disarmed": fixture["side_effects_disarmed"],
            },
        ),
        site_id,
    )


@register_tool(
    name="wc_runtime_render_confirmation",
    group="workspace",
    label="Exekvera riktig WooCommerce-tacksida i sandlåda",
    short_label="Runtime-tacksida",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "order_id": {"type": "integer", "minimum": 1, "description": "Valfritt syntetiskt order-ID skapat av wc_runtime_create_order."},
            "scenario": {
                "type": "string",
                "enum": list(ALL_PURCHASE_FLOW_SCENARIOS),
                "description": "Köpflödesscenario om order_id utelämnas.",
            },
            "require_all_sections": {"type": "boolean", "description": "Kräv samtliga dynamiska sektioner i verklig HTML-utdata."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_rt_confirm_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_render_confirmation(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, ws_root = resolved

    req_all = arguments.get("require_all_sections", False)
    if type(req_all) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    fixture: dict[str, Any] | None = None
    if arguments.get("order_id") is not None:
        if type(arguments["order_id"]) is not int or arguments["order_id"] < 1:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        fixture = _read_artifact_json(ws_root, f"artifacts/runtime_orders/{arguments['order_id']}.json")
        if fixture is None:
            err = error_payload("NotFound")
            err["hint"] = f"Syntetisk order #{arguments['order_id']} saknas — skapa med wc_runtime_create_order."
            return ToolOutput(err, site_id)
    fixture_self_healed = False
    fixture_repairs: list[str] = []
    inf_loc, inf_cur, _ = infer_site_locale_currency(site_obj, site_id=site_id)
    if fixture is not None:
        from ecom_ops.integrations.wp.sandbox_self_heal import heal_corrupt_order_fixture

        fixture, fixture_self_healed, fixture_repairs = heal_corrupt_order_fixture(
            fixture,
            scenario=str(arguments.get("scenario") or fixture.get("scenario") or "paid_order"),
            currency=inf_cur,
            locale=inf_loc,
        )
    if fixture is None:
        scenario = str(arguments.get("scenario") or "paid_order").strip().lower()
        try:
            fixture = build_synthetic_order_fixture(scenario, currency=inf_cur, locale=inf_loc)
        except ValueError as exc:
            err = error_payload("InvalidToolArguments")
            err["hint"] = str(exc)
            return ToolOutput(err, site_id)

    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_order_confirmation.json")
    work_sha = snap["work_sha256"]
    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    catalog = _lookup_catalog_products(tools, site_id)
    rt_res = _woo_rt.execute_woo_php_runtime(
        ctx_files["theme_files"],
        mode="render_confirmation",
        component_kind=str(plan_row.get("component_kind") or plan_row.get("kind") or "theme"),
        component_slug=str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child"),
        payload={"fixture": fixture, "catalog_products": catalog},
    )
    rendered = render_order_confirmation_sandbox(
        ctx_files["theme_files"],
        fixture,
        viewport="both",
        require_all_sections=req_all,
        runtime_result=rt_res,
        file_sources=ctx_files.get("file_sources"),
    )
    extra_texts: list[tuple[str, str]] = []
    extra_jsons: list[tuple[str, dict[str, Any]]] = []
    if rendered.get("runtime_executed") and rendered.get("rendered_html"):
        render_verified = confirmation_render_is_verified(rendered)
        extra_texts.append(("artifacts/runtime_last_confirmation.html", str(rendered["rendered_html"])))
        extra_jsons.append(
            (
                "artifacts/stage_evidence_preview.json",
                {
                    "evidence_source": "sandbox_runtime",
                    "render_verified": render_verified,
                    "work_sha256": work_sha,
                    "html": str(rendered["rendered_html"])[:24000],
                    "html_sha256": str(rendered.get("rendered_sha256") or ""),
                    "template_sha256": work_sha,
                    "status": "rendered" if render_verified else "failed",
                    "issues": list(rendered.get("issues") or [])[:10],
                },
            )
        )
    raw_html_bounded = tools._scrub_bounded(site_obj, rendered.get("rendered_html") or "", max_len=2400)
    rendered_copy = {k: v for k, v in rendered.items() if k != "rendered_html"}
    payload = _scrub(tools, site_obj, rendered_copy, max_len=280)
    payload["rendered_html"] = raw_html_bounded
    payload["ok"] = True
    payload["site_id"] = site_id
    payload["plan_id"] = plan_id
    payload["work_sha256"] = work_sha
    if fixture_self_healed:
        payload["fixture_self_healed"] = True
        payload["fixture_repairs"] = fixture_repairs[:8]
    from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

    payload["verdict"] = extract_tool_verdict("wc_runtime_render_confirmation", payload)
    confirm_art = {k: v for k, v in payload.items() if k != "rendered_html"}
    ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_order_confirmation.json",
        snap=snap,
        payload=confirm_art,
        extra_text_writes=extra_texts,
        extra_json_writes=extra_jsons,
    )
    if not ok_commit:
        return ToolOutput(committed, site_id)
    payload["evidence_generation"] = committed.get("evidence_generation")
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_runtime_test_product",
    group="workspace",
    label="Exekvera produkt- & varianttest i isolerad PHP-sandlåda",
    short_label="Runtime-produkttest",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "product_id": {"type": "integer", "minimum": 1, "description": "Målproduktens ID att testa."},
            "variation_id": {"type": "integer", "minimum": 1, "description": "Valfritt variations-ID."},
            "control_product_id": {"type": "integer", "minimum": 1, "description": "Valfritt opåverkat kontrollprodukt-ID."},
            "expected_button_text": {"type": "string", "description": "Förväntad köpknappstext på målprodukten."},
            "expected_text": {"type": "string", "description": "Förväntad text i renderad produktsida."},
        },
        "required": ["plan_id", "product_id"],
        "additionalProperties": False,
    },
    outcome=_rt_product_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_test_product(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, ws_root = resolved

    raw_pid = arguments.get("product_id")
    if type(raw_pid) is not int or raw_pid < 1:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_vid = arguments.get("variation_id")
    if raw_vid is not None and (type(raw_vid) is not int or raw_vid < 1):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_ctrl = arguments.get("control_product_id", 999991)
    if type(raw_ctrl) is not int or raw_ctrl < 1 or raw_ctrl == raw_pid:
        raw_ctrl = 999991 if raw_pid != 999991 else 999992

    catalog = _lookup_catalog_products(tools, site_id)
    target_spec = dict(
        next(
            (p for p in catalog if p["id"] == raw_pid),
            {"id": raw_pid, "name": f"Product #{raw_pid}", "price": "2490", "categories": ["carplay"]},
        )
    )
    if raw_vid is not None:
        target_spec["variation_id"] = raw_vid
        target_spec["type"] = "variation"
        target_spec["parent_id"] = raw_pid
    ctrl_spec = dict(
        next(
            (p for p in catalog if p["id"] == raw_ctrl),
            {"id": raw_ctrl, "name": f"Unrelated Control #{raw_ctrl}", "price": "990", "categories": ["unrelated-control"]},
        )
    )

    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_product_test.json")
    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    rt = _woo_rt.execute_woo_php_runtime(
        ctx_files["theme_files"],
        mode="test_product",
        component_kind=str(plan_row.get("component_kind") or plan_row.get("kind") or "theme"),
        component_slug=str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child"),
        payload={
            "target_product": target_spec,
            "control_product": ctrl_spec,
            "catalog_products": catalog,
        },
    )
    work_sha = snap["work_sha256"]
    target_render = dict(rt.get("target_render") or {}) if isinstance(rt.get("target_render"), dict) else {}
    ctrl_render = dict(rt.get("control_render") or {}) if isinstance(rt.get("control_render"), dict) else {}

    mismatches: list[str] = []
    if rt.get("runtime_executed"):
        exp_btn = str(arguments.get("expected_button_text") or "").strip()
        if exp_btn and exp_btn not in str(target_render.get("single_button_text") or ""):
            mismatches.append(f"expected_button_text_mismatch:{exp_btn}")
        exp_txt = str(arguments.get("expected_text") or "").strip()
        if exp_txt and exp_txt not in str(target_render.get("rendered_html") or ""):
            mismatches.append(f"expected_text_missing:{exp_txt}")
        if rt.get("php_errors"):
            mismatches.append("php_runtime_error")
    else:
        mismatches.append(str(rt.get("reason") or "runtime_unavailable"))

    rt_exec = bool(rt.get("runtime_executed"))
    passed_prod = rt_exec and len(mismatches) == 0
    out_payload = _scrub(
        tools,
        site_obj,
        {
            "ok": True,
            "passed": passed_prod,
            "runtime_executed": rt_exec,
            "execution_status": "unavailable" if not rt_exec else ("passed" if passed_prod else "failed"),
            "evidence_source": "php_sandbox_runtime" if rt_exec else "static_fallback",
            "evidence_class": str(rt.get("evidence_class") or "static_precheck"),
            "availability": rt.get("availability"),
            "reason": rt.get("reason") or "",
            "assertions": list(rt.get("assertions") or ()),
            "assertions_executed": int(rt.get("assertions_executed") or len(rt.get("assertions") or ())),
            "site_id": site_id,
            "plan_id": plan_id,
            "work_sha256": work_sha,
            "target_render": target_render,
            "control_render": ctrl_render,
            "mismatches": mismatches,
            "php_errors": list(rt.get("php_errors") or ()),
        },
        max_len=360,
    )
    _ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_product_test.json",
        snap=snap,
        payload=out_payload,
    )
    return ToolOutput(committed, site_id)


@register_tool(
    name="wp_browser_interact",
    group="workspace",
    label="Kör Chrome CDP responsivitet- & klickkontroll i sandlåda",
    short_label="Chrome CDP-kontroll",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "html": {"type": "string", "description": "Valfri renderad HTML att ladda i loopback-Chrome (utelämnas för senaste runtime-HTML)."},
            "css": {"type": "string", "description": "Valfri CSS-sträng (utelämnas för CSS i arbetsytan)."},
            "viewports": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 6,
                "description": "Vyportar: mobile_small (360), mobile_normal (390), mobile_large (430), tablet (768), laptop (1366), desktop (1920) eller 'all'/'both'.",
            },
            "interactions": {
                "type": "array",
                "items": {"type": "object"},
                "maxItems": 8,
                "description": "Valfria DOM-interaktioner ([{action:'click'|'select', selector:'...', value?:'...'}]).",
            },
            "label": {"type": "string", "description": "Etikett för PNG-skärmdumpar (standard 'sandbox')."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_browser_interact_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_browser_interact(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    raw_label = str(arguments.get("label") or "sandbox").strip().lower()
    if _LABEL_RE.fullmatch(raw_label) is None:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    viewports = arguments.get("viewports")
    if viewports is not None and (not isinstance(viewports, list) or not all(isinstance(v, str) for v in viewports)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    interactions = arguments.get("interactions")
    if interactions is not None and (not isinstance(interactions, list) or not all(isinstance(i, dict) for i in interactions)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_browser_audit.json")
    ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
    html_src = arguments.get("html")
    if html_src is not None and not isinstance(html_src, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if not html_src:
        conf_file = ws_root / "artifacts" / "runtime_last_confirmation.html"
        if conf_file.is_file() and not conf_file.is_symlink():
            html_src = conf_file.read_text(encoding="utf-8", errors="replace")
        else:
            html_parts = [v for k, v in sorted(ws_files.items()) if k.lower().endswith(".html")]
            if not html_parts and isinstance(ws_files.get("page_draft.json"), str):
                try:
                    pd = json.loads(ws_files["page_draft.json"])
                    if isinstance(pd, dict) and pd.get("body_html"):
                        html_parts.append(str(pd["body_html"]))
                except json.JSONDecodeError:
                    pd = None
            if not html_parts:
                for rel_prod in (
                    "artifacts/runtime_product_test.json",
                    "artifacts/runtime_product_interactions.json",
                    "artifacts/runtime_cart_flow.json",
                    "artifacts/runtime_checkout_flow.json",
                    "artifacts/runtime_purchase_flow.json",
                ):
                    art_doc = _read_artifact_json(ws_root, rel_prod, expected_work_sha=snap["work_sha256"])
                    if isinstance(art_doc, dict):
                        tr = art_doc.get("target_render")
                        if isinstance(tr, dict) and isinstance(tr.get("rendered_html"), str) and tr["rendered_html"].strip():
                            html_parts.append(str(tr["rendered_html"]))
                            break
                        if isinstance(art_doc.get("rendered_html"), str) and art_doc["rendered_html"].strip():
                            html_parts.append(str(art_doc["rendered_html"]))
                            break
            html_src = "\n".join(html_parts)
    if not str(html_src or "").strip():
        err = error_payload("HtmlMissing")
        err["hint"] = "Ingen renderad HTML finns att testa — kör wc_runtime_render_confirmation eller skicka html."
        return ToolOutput(err, site_id)
    if contains_real_pii(html_src):
        return ToolOutput(error_payload("RealPiiRefused"), site_id)

    css_src = arguments.get("css")
    if css_src is not None and not isinstance(css_src, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if css_src is None:
        css_src = "\n".join(v for k, v in sorted(ws_files.items()) if k.lower().endswith(".css"))

    # Serialize screenshot/artifact writes with other verification writers;
    # the lock is released before commit_workspace_evidence re-acquires it.
    with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
        audit = _woo_rt.run_sandbox_browser_audit(
            str(html_src),
            ws_root / "artifacts",
            label=raw_label,
            viewports=viewports,
            interactions=interactions,
            css_text=str(css_src or ""),
        )
    payload = _scrub(tools, site_obj, dict(audit), max_len=280)
    vp_cov = classify_viewport_coverage(payload)
    payload["covered_viewport_classes"] = vp_cov["covered_classes"]
    payload["missing_viewport_classes"] = vp_cov["missing_classes"]
    payload["full_responsive_coverage"] = vp_cov["full_responsive_coverage"]
    br_ver = bool(payload.get("browser_verified"))
    is_passed = bool(payload.get("ok")) and (vp_cov["full_responsive_coverage"] if br_ver else False)
    payload["passed"] = is_passed
    payload["execution_status"] = "unavailable" if not br_ver else ("passed" if is_passed else "failed")
    payload["evidence_source"] = "real_browser_cdp" if br_ver else "static_fallback"
    ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_browser_audit.json",
        snap=snap,
        payload=payload,
    )
    return ToolOutput(committed, site_id)


@register_tool(
    name="wp_browser_console",
    group="workspace",
    label="Samla sanerade JavaScript-, konsol- och nätverksfel",
    short_label="Webbläsarkonsol",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_browser_console_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_browser_console(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    work_sha = str(plan_row.get("work_sha256") or "")
    audit = _read_artifact_json(ws_root, "artifacts/runtime_browser_audit.json", expected_work_sha=work_sha)
    if audit is None:
        return ToolOutput(
            {
                "ok": True,
                "browser_verified": False,
                "total_errors": 0,
                "console_errors": [],
                "js_exceptions": [],
                "network_errors": [],
                "egress_attempts": [],
                "reason": "browser_audit_not_run",
                "site_id": site_id,
                "plan_id": plan_id,
            },
            site_id,
        )
    c_errs = list(audit.get("console_errors") or ())
    j_errs = list(audit.get("js_exceptions") or ())
    n_errs = list(audit.get("network_errors") or ())
    e_errs = list(audit.get("egress_attempts") or ())
    total = len(c_errs) + len(j_errs) + len(n_errs) + len(e_errs)
    return ToolOutput(
        _scrub(
            tools,
            site_obj,
            {
                "ok": True,
                "browser_verified": bool(audit.get("browser_verified")),
                "clean": bool(audit.get("browser_verified")) and total == 0,
                "total_errors": total,
                "console_errors": c_errs,
                "js_exceptions": j_errs,
                "network_errors": n_errs,
                "egress_attempts": e_errs,
                "site_id": site_id,
                "plan_id": plan_id,
                "work_sha256": work_sha,
            },
        ),
        site_id,
    )


@register_tool(
    name="wp_visual_regression",
    group="workspace",
    label="Jämför verkliga PNG-skärmdumpar pixel för pixel (enskild eller multi-vyport)",
    short_label="Visuell regression",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "baseline_screenshot": {"type": "string", "description": "PNG-filnamn i arbetsytans artifacts/ som baslinje."},
            "candidate_screenshot": {"type": "string", "description": "PNG-filnamn i arbetsytans artifacts/ som kandidat."},
            "baseline_label": {"type": "string", "description": "Alternativt skärmdumpsprefix för multi-vyport (t.ex. 'before')."},
            "candidate_label": {"type": "string", "description": "Alternativt skärmdumpsprefix för multi-vyport (t.ex. 'after')."},
            "viewports": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 6,
                "description": "Vyportar för multi-vyport-jämförelse (standard: samtliga 6 vyportar).",
            },
            "max_diff_ratio": {"type": "number", "minimum": 0, "maximum": 1, "description": "Max tillåten pixelavvikelse (0.0–1.0, standard 0.01)."},
            "allowed_regions": {
                "type": "array",
                "items": {"type": "object"},
                "maxItems": 16,
                "description": "Avsedda ändringsregioner [{name?, selector, bbox:{x,y,width,height}}]; >=90% mask nekas.",
            },
            "protected_regions": {
                "type": "array",
                "items": {"type": "object"},
                "maxItems": 16,
                "description": "Skyddade regioner (header, nav, pris, varukorg, sidfot) [{name, selector?, bbox:{x,y,width,height}, max_diff_ratio?}].",
            },
            "required_visible_controls": {
                "type": "array",
                "items": {"type": "object"},
                "maxItems": 24,
                "description": "Krav på synliga/interaktiva kontroller [{selector, region?, visible?, width?, height?, aligned?, interactive?}].",
            },
            "render_metadata": {
                "type": "object",
                "description": "Pinning av baseline/kandidat-metadata ({baseline:{viewport,fixture_id,locale,font,renderer,clock_frozen,animations_frozen}, candidate:{...}}).",
            },
            "viewport_metrics": {
                "type": "object",
                "description": "Valfri vyport-DOM-mätning ({<vp>:{horizontal_overflow,client_width,scroll_width,controls}}).",
            },
            "reject_blank": {"type": "boolean", "description": "Neka helt enfärgade/tomma skärmdumpar."},
            "check_mobile_overflow": {"type": "boolean", "description": "Kontrollera horisontellt spill i mobil/surfplatta/desktop (standard true)."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_visual_reg_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_visual_regression(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    max_ratio = arguments.get("max_diff_ratio", 0.01)
    if isinstance(max_ratio, bool) or not isinstance(max_ratio, (int, float)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if not (0.0 <= float(max_ratio) <= 1.0):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    # Server policy: model-supplied thresholds can never exceed the cap.
    max_ratio = min(float(max_ratio), 0.05)
    allowed_regions = arguments.get("allowed_regions")
    if allowed_regions is not None and (not isinstance(allowed_regions, list) or not all(isinstance(r, dict) for r in allowed_regions)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    protected_regions = arguments.get("protected_regions")
    if protected_regions is not None and (not isinstance(protected_regions, list) or not all(isinstance(r, dict) for r in protected_regions)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    required_controls = arguments.get("required_visible_controls")
    if required_controls is not None and (not isinstance(required_controls, list) or not all(isinstance(r, dict) for r in required_controls)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    render_metadata = arguments.get("render_metadata")
    if render_metadata is not None and not isinstance(render_metadata, dict):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    viewport_metrics = arguments.get("viewport_metrics")
    if viewport_metrics is not None and not isinstance(viewport_metrics, dict):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    reject_blank = arguments.get("reject_blank")
    if reject_blank is not None and type(reject_blank) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    check_mobile_overflow = arguments.get("check_mobile_overflow", True)
    if type(check_mobile_overflow) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    # Server policy: overflow checks cannot be disabled by callers. Blank-capture
    # rejection is forced server-side for intent-aware comparisons inside
    # compare_png_visual_regression (plain diffs keep caller semantics).
    check_mobile_overflow = True
    # Allowed regions must never target a region the mission contract protects.
    _mc = plan_row.get("mission_contract") if isinstance(plan_row.get("mission_contract"), dict) else {}
    _protected_names = {
        str(r).strip().lower() for r in (_mc.get("protected_regions") or ()) if str(r).strip()
    }
    for _reg in list(allowed_regions or ()):
        _reg_idents = {
            str(_reg.get("name") or "").strip().lower(),
            str(_reg.get("selector") or "").strip().lower(),
        }
        if _reg_idents & _protected_names:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if not str(_reg.get("selector") or "").strip():
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    base_rel = str(arguments.get("baseline_screenshot") or "").strip().replace("\\", "/")
    cand_rel = str(arguments.get("candidate_screenshot") or "").strip().replace("\\", "/")
    base_label = str(arguments.get("baseline_label") or "").strip().lower()
    cand_label = str(arguments.get("candidate_label") or "").strip().lower()
    art_dir = (ws_root / "artifacts").resolve()
    work_sha = normalize_sha256(plan_row.get("work_sha256"))

    merged_vp_metrics: dict[str, Any] = dict(viewport_metrics or {})
    if check_mobile_overflow or required_controls is not None:
        br_doc = _read_artifact_json(ws_root, "artifacts/runtime_browser_audit.json", expected_work_sha=work_sha)
        if isinstance(br_doc, dict) and isinstance(br_doc.get("viewports"), dict):
            # Measured browser-audit rows always win over caller-supplied metrics.
            for vp_k, vp_row in br_doc["viewports"].items():
                if isinstance(vp_row, dict):
                    merged_vp_metrics[vp_k] = dict(vp_row)

    if base_label or cand_label:
        if _LABEL_RE.fullmatch(base_label) is None or _LABEL_RE.fullmatch(cand_label) is None:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if base_label == cand_label:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        vps = arguments.get("viewports")
        if vps is not None and (not isinstance(vps, list) or not all(isinstance(v, str) for v in vps)):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        resolved_ops = ops or tools._review_plans()
        snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_visual_regression.json")
        try:
            cmp_res = _woo_rt.compare_multi_viewport_visual_regression(
                art_dir,
                baseline_label=base_label,
                candidate_label=cand_label,
                viewports=vps,
                max_diff_ratio=float(max_ratio),
                allowed_regions=allowed_regions,
                protected_regions=protected_regions,
                required_visible_controls=required_controls,
                render_metadata=render_metadata,
                viewport_metrics=merged_vp_metrics or None,
                reject_blank=reject_blank,
                check_mobile_overflow=check_mobile_overflow,
            )
        except ReviewError as exc:
            return ToolOutput(error_payload(exc.error_class), site_id)
        payload = _scrub(tools, site_obj, cmp_res, max_len=240)
        payload["passed"] = bool(payload.get("ok"))
        payload["execution_status"] = "passed" if payload.get("ok") else "failed"
        _ok_commit, committed = commit_workspace_evidence(
            tools,
            resolved_ops,
            site_id=site_id,
            plan_id=plan_id,
            ws_root=ws_root,
            rel_path="artifacts/runtime_visual_regression.json",
            snap=snap,
            payload=payload,
        )
        return ToolOutput(committed, site_id)

    if not base_rel or not cand_rel:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange antingen baseline_screenshot + candidate_screenshot eller baseline_label + candidate_label."
        return ToolOutput(err, site_id)
    for rel in (base_rel, cand_rel):
        if _SAFE_IMG_REL_RE.fullmatch(rel) is None or ".." in rel:
            return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    base_name = base_rel[len("artifacts/") :] if base_rel.startswith("artifacts/") else base_rel
    cand_name = cand_rel[len("artifacts/") :] if cand_rel.startswith("artifacts/") else cand_rel
    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_visual_regression.json")
    try:
        cmp_res = _woo_rt.compare_png_visual_regression(
            art_dir / base_name,
            art_dir / cand_name,
            allowed_dir=art_dir,
            max_diff_ratio=float(max_ratio),
            allowed_regions=allowed_regions,
            protected_regions=protected_regions,
            required_visible_controls=required_controls,
            render_metadata=render_metadata,
            viewport_metrics=merged_vp_metrics or None,
            reject_blank=reject_blank,
            check_mobile_overflow=check_mobile_overflow,
        )
    except ReviewError as exc:
        return ToolOutput(error_payload(exc.error_class), site_id)
    payload = _scrub(tools, site_obj, cmp_res, max_len=240)
    payload["passed"] = bool(payload.get("ok"))
    payload["execution_status"] = "passed" if payload.get("ok") else "failed"
    _ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_visual_regression.json",
        snap=snap,
        payload=payload,
    )
    return ToolOutput(committed, site_id)


@register_tool(
    name="wp_verify_change_scope",
    group="workspace",
    label="Verifiera produkt-/butiksavgränsning (scope)",
    short_label="Scope-verifiering",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "intended_scope": {
                "type": "string",
                "enum": list(COMPONENT_SCOPES),
                "description": "Avsedd avgränsning (single_product, product_variation, selected_products, product_category, global).",
            },
            "intended_product_ids": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "maxItems": 30,
                "description": "Lista med avsedda produkt-ID:n som ändringen får påverka.",
            },
            "intended_variation_ids": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "maxItems": 30,
                "description": "Lista med avsedda variations-ID:n vid produktvariant-scope.",
            },
            "intended_category_slugs": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 20,
                "description": "Lista med avsedda WooCommerce-kategorisluggar vid kategori-scope.",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_scope_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_verify_change_scope(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
        ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
        work_sha = normalize_sha256(plan_row.get("work_sha256"))
        rt_prod = _read_artifact_json(ws_root, "artifacts/runtime_product_test.json", expected_work_sha=work_sha)
        res = verify_change_scope(
            ws_files,
            intended_scope=arguments.get("intended_scope"),
            intended_product_ids=arguments.get("intended_product_ids"),
            intended_variation_ids=arguments.get("intended_variation_ids"),
            intended_category_slugs=arguments.get("intended_category_slugs"),
            runtime_product_result=rt_prod,
        )
        payload = _scrub(tools, site_obj, res, max_len=240)
        payload["site_id"] = site_id
        payload["plan_id"] = plan_id
        payload["work_sha256"] = work_sha
        _write_artifact_json(ws_root, "artifacts/runtime_scope_check.json", payload)
        return ToolOutput(payload, site_id)


@register_tool(
    name="wp_verify_acceptance_criteria",
    group="workspace",
    label="Verifiera uppdragets acceptanskriterier före staging",
    short_label="Acceptanskriterier",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "criteria": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 16,
                "description": (
                    "Tilläggskriterier utöver arbetsytans obligatoriska verifieringsprofil "
                    f"(tillåtna: {', '.join(sorted(VERIFIABLE_ACCEPTANCE_CRITERIA))})."
                ),
            },
            "mode": {
                "type": "string",
                "enum": ["verify_and_persist", "inspect_only"],
                "description": "'verify_and_persist' sparar digest-bunden acceptansrapport; 'inspect_only' läser status utan att skriva.",
            },
            "persist": {
                "type": "boolean",
                "description": "False för ren skrivskyddad utvärdering utan att spara artifacts/acceptance_verification.json.",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_accept_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_verify_acceptance_criteria(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    raw_criteria = arguments.get("criteria")
    if raw_criteria is not None and (
        not isinstance(raw_criteria, list) or not all(isinstance(c, str) for c in raw_criteria)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    mode = str(arguments.get("mode") or "verify_and_persist").strip().lower()
    if mode not in {"verify_and_persist", "inspect_only"}:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    persist_arg = arguments.get("persist", True)
    if type(persist_arg) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    should_persist = bool(persist_arg and mode != "inspect_only")

    with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
        work_sha = normalize_sha256(plan_row.get("work_sha256"))
        ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
        page_draft, product_edits = _parse_json_ws_files(ws_files)

        rt_prod = _read_artifact_json(ws_root, "artifacts/runtime_product_test.json", expected_work_sha=work_sha)
        rt_pi = _read_artifact_json(ws_root, "artifacts/runtime_product_interactions.json", expected_work_sha=work_sha)
        pf_res = _read_artifact_json(ws_root, "artifacts/runtime_purchase_flow.json", expected_work_sha=work_sha)
        cf_res = _read_artifact_json(ws_root, "artifacts/runtime_cart_flow.json", expected_work_sha=work_sha)
        chk_res = _read_artifact_json(ws_root, "artifacts/runtime_checkout_flow.json", expected_work_sha=work_sha)
        conf_res = _read_artifact_json(ws_root, "artifacts/runtime_order_confirmation.json", expected_work_sha=work_sha)
        br_res = _read_artifact_json(ws_root, "artifacts/runtime_browser_audit.json", expected_work_sha=work_sha)
        vr_res = _read_artifact_json(ws_root, "artifacts/runtime_visual_regression.json", expected_work_sha=work_sha)
        sc_res = _read_artifact_json(ws_root, "artifacts/runtime_scope_check.json", expected_work_sha=work_sha)
        deploy_cov = analyze_deploy_coverage(
            ws_files,
            page_draft=page_draft,
            product_edits=product_edits,
            work_sha256=work_sha,
            runtime_product_results=rt_pi or rt_prod,
        )
        eval_phase = (
            "post_production"
            if str(plan_row.get("status") or "").strip().lower() == "deployed"
            or isinstance(plan_row.get("production_promotion"), dict)
            else (
                "staging"
                if isinstance(plan_row.get("staging_deploy"), dict)
                or str(plan_row.get("status") or "").strip().lower() in {"staging_deployed", "staging_approved"}
                else "pre_staging"
            )
        )
        evaluated = VerificationPolicyService.evaluate(
            criteria=raw_criteria,
            work_sha256=work_sha,
            workspace_files=ws_files,
            ws_root=ws_root,
            page_draft=page_draft,
            product_edits=product_edits,
            deploy_coverage=deploy_cov,
            purchase_flow_result=pf_res,
            confirmation_render_result=conf_res,
            cart_flow_result=cf_res,
            checkout_flow_result=chk_res,
            product_test_result=rt_prod,
            product_interactions_result=rt_pi,
            browser_audit_result=br_res,
            visual_regression_result=vr_res,
            scope_result=sc_res,
            enforce_profile_floor=True,
            phase=eval_phase,
            plan_row=plan_row,
        )
        ev_digests, ev_bundle = compute_evidence_digests(ws_root)
        from ecom_ops.wp_ops.quality_review import run_independent_quality_review

        mc_eval = plan_row.get("mission_contract") if isinstance(plan_row.get("mission_contract"), dict) else None
        qrev = run_independent_quality_review(
            workspace_files=ws_files,
            mission_contract=mc_eval,
            purchase_flow_result=pf_res,
            confirmation_render_result=conf_res,
            browser_audit_result=br_res,
            site_id=site_id,
        )
        evaluated["quality_review"] = qrev
        if qrev.get("blocking_findings"):
            merged_blocks = list(dict.fromkeys([*(evaluated.get("blocking_reasons") or ()), *qrev["blocking_findings"]]))
            evaluated["blocking_reasons"] = merged_blocks
            evaluated["ready_for_staging"] = False
        payload = _scrub(tools, site_obj, evaluated, max_len=240)
        payload["quality_review"] = qrev
        payload["site_id"] = site_id
        payload["plan_id"] = plan_id
        payload["mode"] = "verify_and_persist" if should_persist else "inspect_only"
        payload["persisted"] = should_persist
        payload["invalidated"] = False
        payload["evidence_digests"] = ev_digests
        payload["evidence_bundle_sha256"] = ev_bundle
        if should_persist:
            _write_artifact_json(ws_root, "artifacts/acceptance_verification.json", payload)
    from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

    payload["verdict"] = extract_tool_verdict("wp_verify_acceptance_criteria", payload)
    if should_persist and payload.get("ready_for_staging") is False:
        resolved_ops = ops or tools._review_plans()
        store = getattr(resolved_ops, "store", None) or getattr(tools.service, "plans", None)
        if store is not None and hasattr(store, "invalidate_staging_approval_on_check_change"):
            store.invalidate_staging_approval_on_check_change(
                site_id,
                plan_id,
                reason="acceptance_verification_failed",
                triggered_by="acceptance_verification.json",
            )
    return ToolOutput(payload, site_id)


@register_tool(
    name="wp_runtime_diagnose",
    group="workspace",
    label="Sammanställ PHP-, DOM-, scope- och acceptansfel för självläkning",
    short_label="Runtime-diagnos",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_diagnose_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_diagnose(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    work_sha = str(plan_row.get("work_sha256") or "")
    ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
    code_files = {k: v for k, v in ws_files.items() if k.lower() not in _SANDBOX_META_FILES}
    static_res = run_static_checks(
        code_files,
        component_kind=str(plan_row.get("component_kind") or plan_row.get("kind") or "theme"),
    )
    page_draft, product_edits = _parse_json_ws_files(ws_files)
    rt_prod = _read_artifact_json(ws_root, "artifacts/runtime_product_test.json", expected_work_sha=work_sha)
    rt_pi = _read_artifact_json(ws_root, "artifacts/runtime_product_interactions.json", expected_work_sha=work_sha)
    pf_res = _read_artifact_json(ws_root, "artifacts/runtime_purchase_flow.json", expected_work_sha=work_sha)
    conf_res = _read_artifact_json(ws_root, "artifacts/runtime_order_confirmation.json", expected_work_sha=work_sha)
    acc_res = _read_artifact_json(ws_root, "artifacts/acceptance_verification.json", expected_work_sha=work_sha)
    prev_ev = _read_artifact_json(ws_root, "artifacts/stage_evidence_preview.json", expected_work_sha=work_sha)
    cf_res = _read_artifact_json(ws_root, "artifacts/runtime_cart_flow.json", expected_work_sha=work_sha)
    chk_res = _read_artifact_json(ws_root, "artifacts/runtime_checkout_flow.json", expected_work_sha=work_sha)
    br_res = _read_artifact_json(ws_root, "artifacts/runtime_browser_audit.json", expected_work_sha=work_sha)
    sc_res = _read_artifact_json(ws_root, "artifacts/runtime_scope_check.json", expected_work_sha=work_sha)
    cov = analyze_deploy_coverage(
        ws_files,
        page_draft=page_draft,
        product_edits=product_edits,
        work_sha256=work_sha,
        runtime_product_results=rt_pi or rt_prod,
    )

    root_causes: list[dict[str, str]] = []
    next_actions: list[str] = []
    php_errors_out: list[str] = []
    static_findings_out: list[dict[str, Any]] = []
    failed_scenarios_out: list[str] = []
    check_rows = [r for r in (plan_row.get("checks") or ()) if isinstance(r, dict)]
    for crow in check_rows:
        cjob = str(crow.get("job") or "")
        cst = str(crow.get("status") or "").lower()
        if cst == "failed":
            c_finds = [str(x) for x in (crow.get("findings") or ()) if str(x).strip()]
            c_errs = [e for e in (crow.get("errors") or ()) if isinstance(e, dict)]
            if c_errs:
                for ce in c_errs[:10]:
                    static_findings_out.append(
                        {
                            "job": cjob,
                            "file": str(ce.get("file") or ""),
                            "line": int(ce.get("line") or 0),
                            "source": str(ce.get("source") or ""),
                            "message": str(ce.get("message") or ""),
                        }
                    )
            root_causes.append(
                {
                    "layer": f"check_{cjob}",
                    "rule": str(crow.get("reason") or "check_failed"),
                    "path": str(c_errs[0].get("file") if c_errs else cjob),
                    "detail": c_finds[0] if c_finds else str(crow.get("summary") or f"{cjob} failed"),
                }
            )
            next_actions.append(f"Åtgärda misslyckad kontroll '{cjob}': {c_finds[0] if c_finds else crow.get('summary') or ''}.")
        elif cst == "unavailable":
            rsn = str(crow.get("reason") or "runtime_unavailable")
            root_causes.append(
                {
                    "layer": "host_environment",
                    "rule": rsn,
                    "path": cjob,
                    "detail": str(crow.get("summary") or f"{cjob} unavailable: {rsn}"),
                }
            )
            next_actions.append(f"Hostmiljön saknar '{cjob}' ({rsn}) — använd 'Kolla miljön igen' efter installation.")

    from ecom_ops.wp_ops.review.capabilities import probe_host_capabilities

    req_jobs = [str(r.get("job")) for r in check_rows if r.get("policy") == "required" and r.get("job")]
    cap_report = probe_host_capabilities(
        site=site_obj,
        data_dir=tools.service.data_dir,
        required_jobs=req_jobs or None,
    )
    missing_caps = list(cap_report.get("missing_capabilities") or [])

    for viol in _woo_rt.scan_php_sandbox_violations(code_files):
        root_causes.append(
            {
                "layer": "sandbox_policy",
                "rule": str(viol.get("rule")),
                "path": str(viol.get("path")),
                "detail": f"Förbjudet anrop {viol.get('symbol')}() på rad {viol.get('line')}",
            }
        )
        next_actions.append("Ta bort förbjudna PHP-anrop (shell, nätverk, filskrivning, eval) — de körs aldrig i sandlådan.")
    for f in static_res.get("findings") or ():
        if isinstance(f, dict) and f.get("severity") in {"high", "medium"}:
            static_findings_out.append(
                {
                    "job": "woo_static",
                    "file": str(f.get("path") or ""),
                    "line": int(f.get("line") or 0),
                    "source": str(f.get("rule") or ""),
                    "message": str(f.get("message") or ""),
                }
            )
            root_causes.append(
                {"layer": "static_php", "rule": str(f.get("rule")), "path": str(f.get("path")), "detail": str(f.get("message"))}
            )

    for cname, cdoc in (("purchase_flow", pf_res), ("order_confirmation", conf_res)):
        if isinstance(cdoc, dict):
            for perr in cdoc.get("php_errors") or ():
                s_err = str(perr).strip()
                if s_err and s_err not in php_errors_out:
                    php_errors_out.append(s_err)
            for sc in cdoc.get("failed_scenarios") or ():
                s_sc = str(sc).strip()
                if s_sc and s_sc not in failed_scenarios_out:
                    failed_scenarios_out.append(s_sc)
            if not cdoc.get("passed"):
                for perr in cdoc.get("php_errors") or ():
                    root_causes.append(
                        {"layer": cname, "rule": "php_runtime_error", "path": "woocommerce", "detail": str(perr)}
                    )
                for iss in cdoc.get("issues") or ():
                    root_causes.append(
                        {"layer": cname, "rule": str(iss), "path": "woocommerce", "detail": f"{cname}: {iss}"}
                    )
                next_actions.extend(str(h) for h in (cdoc.get("remediation_hints") or ()))

    if isinstance(pf_res, dict) and not pf_res.get("passed"):
        for sc in pf_res.get("failed_scenarios") or ():
            root_causes.append({"layer": "purchase_flow", "rule": str(sc), "path": "woocommerce", "detail": f"Scenario '{sc}' misslyckades"})
        next_actions.extend(str(h) for h in (pf_res.get("remediation_hints") or ()))
    if isinstance(prev_ev, dict) and prev_ev.get("render_verified") is False:
        root_causes.append(
            {
                "layer": "stage_preview_evidence",
                "rule": "render_not_verified",
                "path": "artifacts/stage_evidence_preview.json",
                "detail": f"Förhandsvisningsrendering ej verifierad: {prev_ev.get('issues') or prev_ev.get('status')}",
            }
        )
    if isinstance(acc_res, dict) and acc_res.get("ready_for_staging") is False:
        for br in acc_res.get("blocking_reasons") or ():
            root_causes.append(
                {"layer": "acceptance", "rule": str(br), "path": "artifacts/acceptance_verification.json", "detail": f"Acceptanskriterium blockerat: {br}"}
            )
    for layer_name, art_doc in (
        ("cart_flow", cf_res),
        ("checkout_flow", chk_res),
        ("product_interactions", rt_pi),
        ("product_runtime", rt_prod),
    ):
        if isinstance(art_doc, dict) and art_doc.get("passed") is False:
            for iss in (art_doc.get("issues") or art_doc.get("mismatches") or ()):
                root_causes.append({"layer": layer_name, "rule": str(iss), "path": "woocommerce", "detail": f"{layer_name} misslyckades: {iss}"})
            next_actions.extend(str(h) for h in (art_doc.get("remediation_hints") or ()))
    if isinstance(br_res, dict) and not br_res.get("ok"):
        for vp_name, vp_data in (br_res.get("viewports") or {}).items():
            if isinstance(vp_data, dict) and not vp_data.get("ok"):
                root_causes.append(
                    {
                        "layer": "browser_dom",
                        "rule": "horizontal_overflow" if vp_data.get("horizontal_overflow") else "layout_issue",
                        "path": str(vp_name),
                        "detail": f"Viewport {vp_name}: overflow={vp_data.get('overflow_selectors')}, overlap={vp_data.get('overlapping_elements')}",
                    }
                )
        next_actions.append("Åtgärda responsiv CSS (max-width: 100%, @media <= 768px) och rensa JS-/nätverksfel.")
    if isinstance(sc_res, dict) and not sc_res.get("ok"):
        for sf in sc_res.get("findings") or ():
            root_causes.append({"layer": "change_scope", "rule": str(sf), "path": "inc/", "detail": "Otillåten produkt-/butiksavgränsning"})
        next_actions.append("Lägg till eller justera scope-guard via wp_workspace_hook_extension(scope=...).")
    if not cov.get("all_changes_deployable"):
        for br in cov.get("blocking_reasons") or ():
            root_causes.append({"layer": "deploy_coverage", "rule": str(br), "path": "product_edits.json", "detail": "Ändring saknar bunden kod/hook"})
        next_actions.append("Koppla obundna fält och eventuella okopplade inc/*.php-moduler via functions.php.")

    profile_info = resolve_verification_profile(
        ws_root=ws_root,
        workspace_files=ws_files,
        page_draft=page_draft,
        product_edits=product_edits,
    )
    from ecom_ops.wp_ops.quality_review import run_independent_quality_review
    from ecom_ops.wp_ops.repair_memory import RepairMemoryStore
    from ecom_ops.wp_ops.self_healing import diagnose_minimum_discriminator

    qrev_diag = run_independent_quality_review(
        workspace_files=ws_files,
        mission_contract=plan_row.get("mission_contract") if isinstance(plan_row.get("mission_contract"), dict) else None,
        purchase_flow_result=pf_res,
        confirmation_render_result=conf_res,
        browser_audit_result=br_res,
        site_id=site_id,
    )

    base_diag = diagnose_minimum_discriminator(
        root_causes=root_causes,
        php_errors=php_errors_out,
        static_findings=static_findings_out,
        failed_scenarios=failed_scenarios_out,
        missing_capabilities=missing_caps,
        browser_audit=br_res if isinstance(br_res, dict) else None,
    )
    mem_ranked: list[str] = []
    avoid_strats: list[str] = []
    try:
        from ecom_ops.wp_ops.self_healing import canonical_failure_family

        mem_store = RepairMemoryStore(tools.service.data_dir)
        norm_fam = canonical_failure_family(base_diag.failure_family)
        fam_candidates = [base_diag.recommended_strategy, *base_diag.alternative_strategies]
        mem_ranked = mem_store.rank_strategies(
            failure_family=norm_fam,
            candidates=fam_candidates,
            site_id=site_id,
            theme_arch=str(plan_row.get("theme_architecture") or ""),
        )
        avoid_strats = mem_store.failed_strategies(
            failure_family=norm_fam,
        )
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        _LOG.debug("repair_memory_diagnose_lookup_failed (%s)", type(exc).__name__)
        mem_ranked = []
        avoid_strats = []
    diag_res = diagnose_minimum_discriminator(
        root_causes=root_causes,
        php_errors=php_errors_out,
        static_findings=static_findings_out,
        failed_scenarios=failed_scenarios_out,
        missing_capabilities=missing_caps,
        browser_audit=br_res if isinstance(br_res, dict) else None,
        tried_strategies=avoid_strats,
        memory_ranked_strategies=mem_ranked,
    )
    diag_summary = (
        "Inga blockerande fel hittades i sandlåda eller hostkontroller."
        if not root_causes
        else "; ".join(f"{rc['layer']}:{rc['rule']} ({rc['detail'][:80]})" for rc in root_causes[:3])
    )
    payload = _scrub(
        tools,
        site_obj,
        {
            "ok": True,
            "clean": len(root_causes) == 0,
            "site_id": site_id,
            "plan_id": plan_id,
            "work_sha256": normalize_sha256(work_sha),
            "verification_profile": profile_info["profile_id"],
            "mandatory_criteria": profile_info["mandatory_criteria"],
            "summary": diag_summary,
            "php_errors": php_errors_out[:12],
            "static_findings": static_findings_out[:15],
            "failed_scenarios": failed_scenarios_out[:15],
            "missing_capabilities": missing_caps,
            "environment_fingerprint": str(cap_report.get("environment_fingerprint") or ""),
            "root_causes": root_causes[:30],
            "next_actions": list(dict.fromkeys([*next_actions, diag_res.repair_hypothesis]))[:12],
            "diagnosis": diag_res.to_dict(),
            "quality_review": qrev_diag,
            "recommended_strategy": diag_res.recommended_strategy,
            "alternative_strategies": list(diag_res.alternative_strategies),
            "avoid_strategies": avoid_strats,
        },
        max_len=240,
    )
    from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

    payload["verdict"] = extract_tool_verdict("wp_runtime_diagnose", payload)
    return ToolOutput(payload, site_id)


@register_tool(
    name="wp_runtime_reset",
    group="workspace",
    label="Återställ temporär sandbox-runtime",
    short_label="Återställ runtime",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "clear_artifacts": {"type": "boolean", "description": "Rensa även skärmdumpar och övriga testartefakter i artifacts/."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_reset_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    mutates_workspace=False,
    untrusted_output=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_runtime_reset(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=True)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, _site_obj, plan_id, _plan_row, ws_root = resolved

    clear_all = arguments.get("clear_artifacts", False)
    if type(clear_all) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
        res = _woo_rt.reset_plan_runtime(ws_root, clear_artifacts=clear_all)
    res["site_id"] = site_id
    res["plan_id"] = plan_id
    return ToolOutput(res, site_id)


@register_tool(
    name="wp_analyze_change_impact",
    group="workspace",
    label="Analysera ändringspåverkan i arbetsyta (base vs work) och saknade verifieringskrav",
    short_label="Ändringsanalys",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_impact_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    parallel_safe=True,
    mutates_workspace=False,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_analyze_change_impact(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    work_sha = normalize_sha256(plan_row.get("work_sha256"))
    ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
    page_draft, product_edits = _parse_json_ws_files(ws_files)

    impact = analyze_workspace_change_impact(
        ws_root=ws_root,
        workspace_files=ws_files,
        page_draft=page_draft,
        product_edits=product_edits,
    )
    profile_info = resolve_verification_profile(
        ws_root=ws_root,
        workspace_files=ws_files,
        page_draft=page_draft,
        product_edits=product_edits,
    )
    summary = VerificationPolicyService.inspect_workspace_summary(ws_root, work_sha256=work_sha)
    criteria_rows = summary.get("blocking_reasons") or []
    loaded = VerificationPolicyService.load_evidence_artifacts(ws_root, expected_work_sha=work_sha)
    eval_phase = (
        "post_production"
        if str(plan_row.get("status") or "").strip().lower() == "deployed"
        or isinstance(plan_row.get("production_promotion"), dict)
        else (
            "staging"
            if isinstance(plan_row.get("staging_deploy"), dict)
            or str(plan_row.get("status") or "").strip().lower() in {"staging_deployed", "staging_approved"}
            else "pre_staging"
        )
    )
    eval_res = VerificationPolicyService.evaluate(
        work_sha256=work_sha,
        workspace_files=ws_files,
        ws_root=ws_root,
        page_draft=page_draft,
        product_edits=product_edits,
        purchase_flow_result=loaded.get("runtime_purchase_flow.json"),
        confirmation_render_result=loaded.get("runtime_order_confirmation.json"),
        cart_flow_result=loaded.get("runtime_cart_flow.json"),
        checkout_flow_result=loaded.get("runtime_checkout_flow.json"),
        product_test_result=loaded.get("runtime_product_test.json"),
        product_interactions_result=loaded.get("runtime_product_interactions.json"),
        browser_audit_result=loaded.get("runtime_browser_audit.json"),
        visual_regression_result=loaded.get("runtime_visual_regression.json"),
        scope_result=loaded.get("runtime_scope_check.json"),
        enforce_profile_floor=True,
        phase=eval_phase,
        plan_row=plan_row,
    )
    missing_criteria = [
        str(r["criterion"])
        for r in eval_res.get("criteria_results") or ()
        if not r.get("ok")
    ]
    payload = _scrub(
        tools,
        site_obj,
        {
            "ok": True,
            "site_id": site_id,
            "plan_id": plan_id,
            "work_sha256": work_sha,
            "change_records": [c.to_dict() for c in impact.changes],
            "changed_targets": list(impact.to_dict()["changed_paths"]),
            "detected_profiles": list(profile_info["detected_profiles"]),
            "primary_profile_id": profile_info["profile_id"],
            "functional_woo": bool(profile_info["functional_woo"]),
            "catalog_wide_impact": bool(impact.catalog_wide_impact),
            "unknown_woo_signals": list(impact.unknown_woo_signals),
            "uninspectable_files": list(impact.uninspectable_files),
            "requires_investigation": bool(impact.requires_investigation),
            "required_criteria": list(profile_info["mandatory_criteria"]),
            "missing_criteria": missing_criteria,
            "blocking_reasons": list(dict.fromkeys([*impact.blocking_reasons, *criteria_rows, *(eval_res.get("blocking_reasons") or ())])),
        },
        max_len=240,
    )
    return ToolOutput(payload, site_id)


def _mission_outcome(data: dict[str, Any], _reads: int | None) -> str:
    reqs = data.get("requirements") or []
    passed = sum(1 for r in reqs if isinstance(r, dict) and r.get("ok"))
    st = "klar" if data.get("ready_for_staging") else "ej klar"
    return f"uppdragsstatus ({passed}/{len(reqs)} krav): {st}"


@register_tool(
    name="wp_verify_mission_completion",
    group="workspace",
    label="Skrivskyddad kontroll av uppdragskontrakt, krav och saknade bevis",
    short_label="Uppdragsstatus",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_mission_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    parallel_safe=True,
    mutates_workspace=False,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_verify_mission_completion(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, plan_row, ws_root = resolved

    work_sha = normalize_sha256(plan_row.get("work_sha256"))
    ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
    page_draft, product_edits = _parse_json_ws_files(ws_files)
    loaded = VerificationPolicyService.load_evidence_artifacts(ws_root, expected_work_sha=work_sha)
    mc = plan_row.get("mission_contract") if isinstance(plan_row.get("mission_contract"), dict) else None
    eval_phase = (
        "post_production"
        if str(plan_row.get("status") or "").strip().lower() == "deployed"
        or isinstance(plan_row.get("production_promotion"), dict)
        else (
            "staging"
            if isinstance(plan_row.get("staging_deploy"), dict)
            or str(plan_row.get("status") or "").strip().lower() in {"staging_deployed", "staging_approved"}
            else "pre_staging"
        )
    )
    eval_res = VerificationPolicyService.evaluate(
        work_sha256=work_sha,
        workspace_files=ws_files,
        ws_root=ws_root,
        page_draft=page_draft,
        product_edits=product_edits,
        purchase_flow_result=loaded.get("runtime_purchase_flow.json"),
        confirmation_render_result=loaded.get("runtime_order_confirmation.json"),
        cart_flow_result=loaded.get("runtime_cart_flow.json"),
        checkout_flow_result=loaded.get("runtime_checkout_flow.json"),
        product_test_result=loaded.get("runtime_product_test.json"),
        product_interactions_result=loaded.get("runtime_product_interactions.json"),
        browser_audit_result=loaded.get("runtime_browser_audit.json"),
        visual_regression_result=loaded.get("runtime_visual_regression.json"),
        scope_result=loaded.get("runtime_scope_check.json"),
        enforce_profile_floor=True,
        mission_contract=mc,
        phase=eval_phase,
        plan_row=plan_row,
    )
    acc_doc = _read_artifact_json(ws_root, "artifacts/acceptance_verification.json", expected_work_sha=work_sha)
    gate_err = VerificationPolicyService.check_promotion_gate(ws_root, work_sha, plan_row=plan_row)
    acc_ready = bool(eval_res.get("ready_for_staging")) and gate_err is None
    reqs = list(eval_res.get("requirement_results") or ())
    missing_criteria = [
        str(r["criterion"])
        for r in eval_res.get("criteria_results") or ()
        if not r.get("ok")
    ]
    blocks = list(eval_res.get("blocking_reasons") or ())
    if gate_err is not None:
        for b in gate_err.get("blocking_reasons") or ():
            if b not in blocks:
                blocks.append(str(b))
    next_action = ""
    for req in reqs:
        if not req.get("ok") and req.get("next_action"):
            next_action = str(req["next_action"])
            break
    if not next_action and missing_criteria:
        next_action = "wp_verify_acceptance_criteria"
    elif not next_action and acc_doc is None and eval_res.get("ready_for_staging"):
        next_action = "wp_verify_acceptance_criteria"

    payload = _scrub(
        tools,
        site_obj,
        {
            "ok": True,
            "site_id": site_id,
            "plan_id": plan_id,
            "work_sha256": work_sha,
            "mission_id": eval_res.get("mission_id") or "",
            "contract_sha256": eval_res.get("contract_sha256") or "",
            "contract_revision": int(eval_res.get("contract_revision") or 0),
            "profile": eval_res.get("profile") or "",
            "detected_profiles": list(eval_res.get("detected_profiles") or ()),
            "ready_for_staging": acc_ready,
            "acceptance_persisted": acc_doc is not None and not bool((acc_doc or {}).get("invalidated")),
            "requirements": reqs,
            "criteria_results": list(eval_res.get("criteria_results") or ()),
            "missing_criteria": missing_criteria,
            "evaluation_phase": eval_phase,
            "pending_human_reviews": list(eval_res.get("pending_human_review") or ()),
            "pending_staging_reviews": list(eval_res.get("pending_staging_reviews") or ()),
            "pending_post_production_reviews": list(eval_res.get("pending_post_production_reviews") or ()),
            "blocking_reasons": blocks,
            "next_action": next_action,
        },
        max_len=240,
    )
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_test_cart_flow",
    group="workspace",
    label="Exekvera isolerat WooCommerce-varukorgsflöde (antal, kupong, frakt & moms)",
    short_label="Testa varukorg",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "coupon_code": {"type": "string", "description": "Valfri kupongkod för testberäkning (standard AZOM10)."},
            "coupon_percent": {"type": "number", "minimum": 0, "maximum": 100, "description": "Rabatt i procent (standard 10)."},
            "shipping_method": {"type": "string", "description": "Fraktsätt (t.ex. flat_rate eller free_shipping)."},
            "shipping_cost": {"type": "number", "minimum": 0, "description": "Fraktkostnad före moms (standard 100)."},
            "tax_rate": {"type": "number", "minimum": 0, "maximum": 1, "description": "Momssats 0.0–1.0 (standard 0.25)."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_cart_flow_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    mutates_workspace=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_test_cart_flow(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, ws_root = resolved

    coupon_code = str(arguments.get("coupon_code") or "AZOM10").strip()[:32]
    coupon_pct = arguments.get("coupon_percent", 10.0)
    ship_cost = arguments.get("shipping_cost", 100.0)
    tax_rate = arguments.get("tax_rate", 0.25)
    for num in (coupon_pct, ship_cost, tax_rate):
        if isinstance(num, bool) or not isinstance(num, (int, float)):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    ship_method = str(arguments.get("shipping_method") or "flat_rate").strip()[:40]

    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_cart_flow.json")
    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    catalog = _lookup_catalog_products(tools, site_id)
    cart_items = [
        {"id": p["id"], "name": p["name"], "sku": p["sku"], "price": p["price"], "in_stock": p["in_stock"]}
        for p in catalog[:2]
    ]
    comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
    comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child")
    res = run_cart_flow_sandbox(
        ctx_files["theme_files"],
        cart_items=cart_items or None,
        coupon_code=coupon_code,
        coupon_percent=float(coupon_pct),
        shipping_method=ship_method,
        shipping_cost=float(ship_cost),
        tax_rate=float(tax_rate),
        component_kind=comp_kind,
        component_slug=comp_slug,
    )
    raw_html_bounded = tools._scrub_bounded(site_obj, res.get("rendered_html") or "", max_len=1600)
    res_no_html = {k: v for k, v in res.items() if k != "rendered_html"}
    payload = _scrub(tools, site_obj, res_no_html, max_len=280)
    payload["rendered_html"] = raw_html_bounded
    _ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_cart_flow.json",
        snap=snap,
        payload=payload,
    )
    return ToolOutput(committed, site_id)


@register_tool(
    name="wc_test_checkout_flow",
    group="workspace",
    label="Exekvera isolerat WooCommerce-kassaflöde (validering, frakt & betalningsfel)",
    short_label="Testa kassaflöde",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "required_validation_callback": {"type": "string", "description": "Valfri förväntad PHP-callback för kassavalidering."},
            "require_custom_field": {"type": "string", "description": "Valfritt anpassat fält-ID som måste vara obligatoriskt i kassan."},
            "shipping_method": {"type": "string", "description": "Fraktsätt att verifiera (standard flat_rate)."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_checkout_flow_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    mutates_workspace=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_test_checkout_flow(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, ws_root = resolved

    req_cb = str(arguments.get("required_validation_callback") or "").strip()[:80]
    req_field = str(arguments.get("require_custom_field") or "").strip()[:80]
    ship_method = str(arguments.get("shipping_method") or "flat_rate").strip()[:40]

    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_checkout_flow.json")
    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
    comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child")
    res = run_checkout_flow_sandbox(
        ctx_files["theme_files"],
        required_validation_callback=req_cb,
        require_custom_field=req_field,
        shipping_method=ship_method,
        component_kind=comp_kind,
        component_slug=comp_slug,
    )
    raw_html_bounded = tools._scrub_bounded(site_obj, res.get("rendered_html") or "", max_len=1600)
    res_no_html = {k: v for k, v in res.items() if k != "rendered_html"}
    payload = _scrub(tools, site_obj, res_no_html, max_len=280)
    payload["rendered_html"] = raw_html_bounded
    _ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_checkout_flow.json",
        snap=snap,
        payload=payload,
    )
    return ToolOutput(committed, site_id)


@register_tool(
    name="wc_test_product_interactions",
    group="workspace",
    label="Testa produktvariationer, lager, SKU, köpknapp & kontrollprodukt i PHP-sandlåda",
    short_label="Testa produktvariationer",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "product_id": {"type": "integer", "minimum": 1, "description": "Målproduktens ID."},
            "control_product_id": {"type": "integer", "minimum": 1, "description": "Opåverkad kontrollprodukts ID."},
            "expected_sku": {"type": "string", "description": "Förväntad SKU på vald variant."},
            "expected_button_text": {"type": "string", "description": "Förväntad text på köpknapp."},
            "expected_price": {"type": "string", "description": "Förväntat pris på vald variant."},
            "quantity": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Antal att lägga i simulerad varukorg."},
        },
        "required": ["plan_id", "product_id"],
        "additionalProperties": False,
    },
    outcome=_product_interactions_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    mutates_workspace=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_test_product_interactions(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, editor, site_obj, plan_id, plan_row, ws_root = resolved

    raw_pid = arguments.get("product_id")
    if type(raw_pid) is not int or raw_pid < 1:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_ctrl = arguments.get("control_product_id", 999991)
    if type(raw_ctrl) is not int or raw_ctrl < 1 or raw_ctrl == raw_pid:
        raw_ctrl = 999991 if raw_pid != 999991 else 999992
    qty = arguments.get("quantity", 2)
    if type(qty) is not int or qty < 1:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    catalog = _lookup_catalog_products(tools, site_id)
    target_spec = dict(
        next(
            (p for p in catalog if p["id"] == raw_pid),
            {"id": raw_pid, "name": f"Product #{raw_pid}", "sku": f"AZ-{raw_pid}", "price": "2490", "categories": ["carplay"]},
        )
    )
    ctrl_spec = dict(
        next(
            (p for p in catalog if p["id"] == raw_ctrl),
            {"id": raw_ctrl, "name": f"Unrelated Control #{raw_ctrl}", "sku": f"AZ-{raw_ctrl}", "price": "990", "categories": ["unrelated-control"]},
        )
    )

    resolved_ops = ops or tools._review_plans()
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_product_interactions.json")
    ctx_files = _load_plan_context(tools, editor, site_obj, site_id=site_id, plan_id=plan_id, actor=ctx.actor)
    comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
    comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or ctx_files["theme_slug"] or "azom-child")
    res = run_product_interactions_sandbox(
        ctx_files["theme_files"],
        target_product=target_spec,
        control_product=ctrl_spec,
        expected_sku=str(arguments.get("expected_sku") or ""),
        expected_button_text=str(arguments.get("expected_button_text") or ""),
        expected_price=str(arguments.get("expected_price") or ""),
        quantity=qty,
        component_kind=comp_kind,
        component_slug=comp_slug,
    )
    raw_html_bounded = tools._scrub_bounded(site_obj, res.get("rendered_html") or "", max_len=1600)
    res_no_html = {k: v for k, v in res.items() if k != "rendered_html"}
    payload = _scrub(tools, site_obj, res_no_html, max_len=280)
    payload["rendered_html"] = raw_html_bounded
    _ok_commit, committed = commit_workspace_evidence(
        tools,
        resolved_ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_product_interactions.json",
        snap=snap,
        payload=payload,
    )
    return ToolOutput(committed, site_id)


def _pending_reviews_outcome(data: dict[str, Any], _reads: int | None) -> str:
    rows = data.get("pending_reviews") or []
    actionable = sum(1 for r in rows if isinstance(r, dict) and r.get("actionable_now") and not r.get("ok"))
    return f"granskningskö ({actionable} kräver åtgärd nu / {len(rows)} totalt)"


@register_tool(
    name="wp_get_pending_reviews",
    group="workspace",
    label="Hämta fassplittrade mänskliga granskningskriterier (sandbox, staging, post-produktion)",
    short_label="Granskningskö",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_pending_reviews_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    parallel_safe=True,
    mutates_workspace=False,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_get_pending_reviews(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, _plan_row, _ws_root = resolved

    res = tools.service.get_pending_reviews(site_id, plan_id, actor=ctx.actor)
    if not res.ok:
        return ToolOutput(safe_failure(res), site_id)
    payload = _scrub(tools, site_obj, dict(res.data or {}), max_len=240)
    return ToolOutput(payload, site_id)


def _staging_render_outcome(data: dict[str, Any], _reads: int | None) -> str:
    verdict = str(data.get("verdict") or "okänd")
    return f"oberoende staging-rendering: {verdict}"


@register_tool(
    name="wp_verify_staging_render",
    group="workspace",
    label="Verifiera faktiskt renderad staging-kopia oberoende (ursprung, aktivt tema, readback, cache och tillgångar)",
    short_label="Staging-rendering",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "fixture_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Syntetiska staging-fixture-ID (valfritt, utan PII).",
            },
            "render_probe": {
                "type": "object",
                "description": "Valfri oberoende render-probdata från staging-spegel.",
            },
            "rendered_samples": {
                "type": "object",
                "description": "Valfria renderade HTML-prover nycklade på scenario/fixture.",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_staging_render_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    parallel_safe=False,
    mutates_workspace=False,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_verify_staging_render(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    resolved = _resolve_plan_and_root(tools, ctx, arguments, ops=ops, write=False)
    if isinstance(resolved, ToolOutput):
        return resolved
    site_id, _editor, site_obj, plan_id, _plan_row, _ws_root = resolved

    fixture_ids = arguments.get("fixture_ids")
    if fixture_ids is not None and (
        not isinstance(fixture_ids, list) or not all(isinstance(x, str) for x in fixture_ids)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    render_probe = arguments.get("render_probe")
    if render_probe is not None and not isinstance(render_probe, dict):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    rendered_samples = arguments.get("rendered_samples")
    if rendered_samples is not None and (
        not isinstance(rendered_samples, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in rendered_samples.items())
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    res = tools.service.verify_staging_render(
        site_id,
        plan_id,
        actor=ctx.actor,
        fixture_ids=fixture_ids,
        render_probe=render_probe,
        rendered_samples=rendered_samples,
    )
    raw = dict(res.data or {})
    if not res.ok and "verdict" not in raw:
        return ToolOutput(safe_failure(res), site_id)
    payload = _scrub(tools, site_obj, raw, max_len=280)
    return ToolOutput(payload, site_id)


__all__ = [
    "commit_workspace_evidence",
    "handle_analyze_change_impact",
    "handle_get_pending_reviews",
    "handle_verify_mission_completion",
    "handle_verify_staging_render",
    "handle_browser_console",
    "handle_browser_interact",
    "handle_runtime_create_order",
    "handle_runtime_diagnose",
    "handle_runtime_inspect",
    "handle_runtime_render_confirmation",
    "handle_runtime_reset",
    "handle_runtime_test_product",
    "handle_runtime_trace_hooks",
    "handle_test_cart_flow",
    "handle_test_checkout_flow",
    "handle_test_product_interactions",
    "handle_verify_acceptance_criteria",
    "handle_verify_change_scope",
    "handle_visual_regression",
    "snapshot_verification_state",
]
