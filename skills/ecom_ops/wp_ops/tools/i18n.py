"""WordPress Nordic Localization (`i18n`) agent tools.

Exposes 7 bounded, typed tools (4 read-only / parallel-safe + 3 staging-scoped
execution tools) backed by ``ecom_ops.i18n`` (``SiteDiscoveryEngine``,
``LocalizationService``, ``StagingTranslationApplier``,
``StagingLocalizationVerifier``, and ``SiteLocalizationOrchestrator``).

Hard safety invariants:
- ZERO production-cutover or production-write tools.
- Every execution tool (``wp_i18n_plan_wave``, ``wp_i18n_run_wave``,
  ``wp_i18n_apply_staging``) hard-blocks any target site where
  ``site.environment != "staging"`` (``ProductionWriteRefused``).
- Live staging writes require ``AZOM_USE_MOCK=0``,
  ``AZOM_WP_I18N_WRITE_ENABLED=1``, unset kill switches
  (``AZOM_WP_I18N_KILL``, ``AZOM_WP_DEPLOY_KILL``), and a passing
  ``GET /staging/safety`` Bridge check.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ecom_ops.i18n.applier import ProductionWriteRefused, StagingTranslationApplier
from ecom_ops.i18n.asset_scanner import scan_media_records
from ecom_ops.i18n.config import load_localization_config
from ecom_ops.i18n.discover import SiteDiscoveryEngine
from ecom_ops.i18n.orchestrator import SiteLocalizationOrchestrator
from ecom_ops.i18n.service import LocalizationService
from ecom_ops.i18n.store import I18nStore
from ecom_ops.i18n.verifier import StagingLocalizationVerifier
from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site
from ecom_ops.integrations.wp.component_reads import woo_client_for_site, wp_client_for_site
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.security import SecurityError
from ecom_ops.seo.market_map import MarketSyncMap
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.telemetry import Telemetry
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.tools.registry import register_tool
from ecom_ops.wp_ops.tools.types import SITE_ID_RE, ToolContext, ToolOutput
from ecom_ops.wp_ops.tools.validation import (
    error_class_token,
    error_payload,
    safe_failure,
    short_text,
)

logger = logging.getLogger(__name__)

JOB_ID_RE = re.compile(r"^i18n-[a-f0-9]{12}$")
_LANG_RE = re.compile(r"^[a-z]{2,3}(?:[-_][A-Za-z]{2})?$")
_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,120}$", re.I)
_VALID_MODES = ("full", "incremental")


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _data_dir(tools: Any) -> Path | None:
    d = getattr(getattr(tools, "service", None), "data_dir", None)
    return Path(d) if d is not None else None


def _registry_path(tools: Any) -> Path | None:
    p = getattr(getattr(tools, "service", None), "registry_path", None)
    return Path(p) if p is not None else None


def _require_perm(actor: str, perm: Permission, site_id: str) -> ToolOutput | None:
    try:
        actor_obj = resolve_actor(actor)
        require_permission(actor_obj, perm)
    except AccessDenied:
        denied = error_payload("AccessDenied")
        denied["status"] = "denied"
        return ToolOutput(denied, site_id=site_id)
    return None


def _require_any_perm(
    actor: str, perms: tuple[Permission, ...], site_id: str
) -> ToolOutput | None:
    try:
        actor_obj = resolve_actor(actor)
        if any(actor_obj.has(p) for p in perms):
            return None
        raise AccessDenied(f"Actor {actor_obj.name!r} lacks required i18n permission")
    except AccessDenied:
        denied = error_payload("AccessDenied")
        denied["status"] = "denied"
        return ToolOutput(denied, site_id=site_id)


def _require_site(tools: Any, site_id: str, actor: str) -> tuple[Any, ToolOutput | None]:
    shown = tools.service.show_site(site_id, actor=actor)
    if not shown.ok:
        return None, ToolOutput(safe_failure(shown), site_id=site_id)
    site_obj = tools._site_model(site_id)
    if site_obj is None:
        return None, ToolOutput(error_payload("UnknownSiteOrDenied"), site_id=site_id)
    return site_obj, None


def _require_staging_site(tools: Any, site_id: str, actor: str) -> tuple[Any, ToolOutput | None]:
    site_obj, err = _require_site(tools, site_id, actor)
    if err is not None:
        return None, err
    env = str(getattr(site_obj, "environment", "") or "").strip().lower()
    if env != "staging":
        payload = error_payload("ProductionWriteRefused")
        payload["status"] = "blocked"
        payload["environment"] = env or "unknown"
        payload["hint"] = (
            f"Sajten '{site_id}' har environment='{env or 'unknown'}'. "
            "Autonom lokalisering får ENDAST planera, köra och applicera mot en staging-spegel "
            "(environment='staging'). Produktionslansering kräver mänsklig granskning och Oscars "
            "4-stegs cutover via CLI/Dashboard."
        )
        return None, ToolOutput(payload, site_id=site_id)
    return site_obj, None


def _build_clients_for_site(site_obj: Any) -> tuple[Any, Any, Any]:
    """Return isolated ``(woo, wp, bridge)`` clients for ``site_obj``."""
    mock = is_mock_mode()
    woo = woo_client_for_site(site_obj, use_mock=mock, fallback_to_env=False)
    wp = wp_client_for_site(site_obj, use_mock=mock, fallback_to_env=False)
    bridge = bridge_client_for_site(site_obj, force_mock=mock)
    return woo, wp, bridge


def _verify_live_staging_safety(bridge: Any, site_id: str) -> ToolOutput | None:
    if is_mock_mode():
        return None
    if bridge is None:
        payload = error_payload("StagingSafetyBlocked")
        payload["status"] = "blocked"
        payload["hint"] = (
            f"Bridge-klient saknas för staging-sajten '{site_id}'. "
            "Kontrollera WP_BRIDGE_SECRET_* och kör wp_staging_status innan skrivning."
        )
        payload["recovery_tool"] = "wp_staging_status"
        return ToolOutput(payload, site_id=site_id)
    try:
        safety = bridge.staging_safety()
    except Exception:
        safety = None
    if not isinstance(safety, dict) or safety.get("safe_for_staging_deploy") is not True:
        payload = error_payload("StagingSafetyBlocked")
        payload["status"] = "blocked"
        payload["hint"] = (
            f"GET /staging/safety passerade inte för '{site_id}'. "
            "Kontrollera azom-staging-guard MU-plugin, WP_ENVIRONMENT_TYPE=staging och wp_staging_status."
        )
        payload["recovery_tool"] = "wp_staging_status"
        return ToolOutput(payload, site_id=site_id)
    return None


def _i18n_service(tools: Any) -> LocalizationService:
    dd = _data_dir(tools)
    tel_path = (dd / "telemetry.jsonl") if dd is not None else None
    return LocalizationService(
        config=load_localization_config(),
        data_dir=dd,
        telemetry=Telemetry(path=tel_path) if tel_path is not None else Telemetry(),
    )


def _scrub_str(
    tools: Any,
    site_obj: Any,
    value: Any,
    *,
    max_len: int = 240,
    trunc_state: dict[str, bool] | None = None,
) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = redact_secret_text(value, redact_whole_lines=True)
    if trunc_state is not None and len(" ".join(cleaned.splitlines()).strip()) > max_len:
        trunc_state["truncated"] = True
    return tools._scrub_bounded(site_obj, cleaned, max_len=max_len)


def _scrub_obj(
    tools: Any,
    site_obj: Any,
    obj: Any,
    *,
    depth: int = 0,
    trunc_state: dict[str, bool] | None = None,
) -> Any:
    local_root = trunc_state is None
    state = trunc_state if trunc_state is not None else {"truncated": False}
    if isinstance(obj, str):
        return _scrub_str(
            tools,
            site_obj,
            obj,
            max_len=140 if depth >= 4 else 240,
            trunc_state=state,
        )
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if depth >= 6:
        state["truncated"] = True
        return "[truncated]"
    if isinstance(obj, list):
        if len(obj) > 25:
            state["truncated"] = True
        return [
            _scrub_obj(tools, site_obj, item, depth=depth + 1, trunc_state=state)
            for item in obj[:25]
        ]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        dict_clipped = len(obj) > 40
        for idx, (k, v) in enumerate(obj.items()):
            if idx >= 40:
                state["truncated"] = True
                break
            clean_k = _scrub_str(tools, site_obj, str(k), max_len=48, trunc_state=state)
            out[clean_k] = _scrub_obj(tools, site_obj, v, depth=depth + 1, trunc_state=state)
        if dict_clipped or (local_root and state["truncated"]):
            out.setdefault("truncated", True)
        return out
    return _scrub_str(tools, site_obj, str(obj), max_len=140, trunc_state=state)


def _parse_waves(raw_waves: Any) -> tuple[list[int] | None, bool]:
    if raw_waves is None:
        return None, True
    if not isinstance(raw_waves, list) or not raw_waves or len(raw_waves) > 4:
        return None, False
    out: list[int] = []
    for item in raw_waves:
        if type(item) is not int or item not in {1, 2, 3, 4}:
            return None, False
        if item not in out:
            out.append(item)
    return out, True


def _source_host_for(site_obj: Any, fallback: str = "azom.no") -> str:
    url = str(getattr(site_obj, "canonical_url", "") or "").strip()
    host = (urlparse(url).hostname or "").strip().lower()
    return host or fallback


def _discover_outcome(data: dict[str, Any], _reads: int | None) -> str:
    total = data.get("total_items")
    assets = data.get("flagged_assets_count")
    if isinstance(total, int):
        a_txt = f", {assets} bildflaggor" if isinstance(assets, int) else ""
        return f"i18n-inventering: {total} objekt{a_txt}"
    return "i18n-inventering klar"


def _status_outcome(data: dict[str, Any], _reads: int | None) -> str:
    job = data.get("job")
    if isinstance(job, dict) and job.get("job_id"):
        jid = short_text(job.get("job_id"), 24)
        st = short_text(job.get("status"), 24) or "okänd"
        return f"i18n {jid}: {st}"
    jobs = data.get("recent_jobs")
    if isinstance(jobs, list):
        return f"i18n-status: {len(jobs)} jobb"
    return "i18n-status läst"


def _verify_outcome(data: dict[str, Any], _reads: int | None) -> str:
    score = data.get("readiness_score")
    defects = data.get("defect_count")
    if isinstance(score, (int, float)):
        d_txt = f", {defects} avvikelser" if isinstance(defects, int) else ""
        return f"staging-verifiering: {score:.1f}/100{d_txt}"
    return "staging-verifiering klar"


def _assets_outcome(data: dict[str, Any], _reads: int | None) -> str:
    total = data.get("total_scanned")
    if total is None:
        total = data.get("total_assets")
    flagged = data.get("flagged_count")
    if isinstance(total, int) and isinstance(flagged, int):
        return f"media-skanning: {flagged}/{total} flaggade"
    return "media-skanning klar"


def _plan_outcome(data: dict[str, Any], _reads: int | None) -> str:
    jid = short_text(data.get("job_id"), 24)
    total = data.get("total_items")
    if jid and isinstance(total, int):
        return f"planerade {jid} ({total} objekt)"
    return f"planerade {jid}" if jid else "i18n-våg planerad"


def _run_outcome(data: dict[str, Any], _reads: int | None) -> str:
    jid = short_text(data.get("job_id"), 24)
    st = short_text(data.get("status"), 32)
    score = data.get("readiness_score")
    if isinstance(score, (int, float)):
        return f"i18n {jid}: {st} ({score:.1f}/100)"
    return f"i18n {jid}: {st}" if jid and st else "i18n-våg körd"


def _apply_outcome(data: dict[str, Any], _reads: int | None) -> str:
    bid = short_text(data.get("batch_id"), 24)
    n = data.get("applied_items_count")
    if bid and isinstance(n, int):
        return f"staging-applicering {bid}: {n} objekt"
    return f"staging-applicering {bid}" if bid else "staging-applicering klar"


# ============================================================================ #
# 4 Read-Only / Parallel-Safe Tools (WP_OPS_READ)
# ============================================================================ #


@register_tool(
    name="wp_i18n_discover",
    group="file",
    label="Inventera alla översättningsbara sajtytor (produkter, sidor, Elementor, strängar, SEO, media)",
    short_label="i18n-inventering",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID (används som källsajt om source_site_id utelämnas).",
            },
            "source_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt källsajt-ID att inventera (t.ex. 'azom-no' eller 'mock-shop').",
            },
            "target_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt målsajt-ID (t.ex. 'azom-dk-staging' eller 'mock-staging').",
            },
            "mode": {
                "type": "string",
                "enum": list(_VALID_MODES),
                "description": "Inventeringsläge: 'full' (hela sajten) eller 'incremental' (endast ändrade olåsta fält).",
            },
            "waves": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1, "maximum": 4},
                "description": "Valfri lista med vågor (1..4) att inkludera.",
            },
            "source_lang": {
                "type": "string",
                "description": "Källspråk (standard 'nb').",
            },
            "target_lang": {
                "type": "string",
                "description": "Målspråk (standard 'da').",
            },
        },
        "additionalProperties": False,
    },
    outcome=_discover_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=True,
    parallel_safe=True,
    capability_group="i18n",
)
def handle_i18n_discover(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    base_site_id = str(ctx.site_id)
    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, base_site_id)
    if denied is not None:
        return denied

    source_site_id = str(arguments.get("source_site_id") or base_site_id).strip()
    if not SITE_ID_RE.match(source_site_id):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=base_site_id)
    src_obj, src_err = _require_site(tools, source_site_id, ctx.actor)
    if src_err is not None:
        return src_err

    raw_target = str(
        arguments.get("target_site_id")
        or getattr(src_obj, "staging_site_id", "")
        or ""
    ).strip()
    if not raw_target:
        paired_prod = str(getattr(src_obj, "production_site_id", "") or "").strip()
        if (
            not arguments.get("source_site_id")
            and str(getattr(src_obj, "environment", "") or "").strip().lower() == "staging"
            and paired_prod
        ):
            raw_target = source_site_id
            source_site_id = paired_prod
            src_obj, src_err = _require_site(tools, source_site_id, ctx.actor)
            if src_err is not None:
                return src_err
    if not raw_target or not SITE_ID_RE.match(raw_target):
        payload = error_payload("InvalidToolArguments")
        payload["hint"] = (
            f"Ange target_site_id (staging-spegel) eller konfigurera staging_site_id för '{source_site_id}'."
        )
        return ToolOutput(payload, site_id=source_site_id)
    if raw_target == source_site_id:
        payload = error_payload("InvalidToolArguments")
        payload["hint"] = (
            f"source_site_id och target_site_id får inte vara samma sajt ('{source_site_id}'). "
            "Ange en separat staging-spegel som target_site_id."
        )
        return ToolOutput(payload, site_id=source_site_id)

    mode = str(arguments.get("mode") or "full").strip().lower()
    if mode not in _VALID_MODES:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=source_site_id)

    waves, waves_ok = _parse_waves(arguments.get("waves"))
    if not waves_ok:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=source_site_id)

    source_lang = str(arguments.get("source_lang") or "nb").strip()
    target_lang = str(arguments.get("target_lang") or "da").strip()
    if not (_LANG_RE.match(source_lang) and _LANG_RE.match(target_lang)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=source_site_id)

    try:
        woo, wp, bridge = _build_clients_for_site(src_obj)
        engine = SiteDiscoveryEngine(
            woo_client=woo,
            wp_client=wp,
            bridge_client=bridge,
            data_dir=_data_dir(tools),
        )
        manifest = engine.discover_site(
            source_site_id,
            raw_target,
            mode=mode,
            waves=waves,
            source_lang=source_lang,
            target_lang=target_lang,
        )
    except ValueError:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=source_site_id)
    except Exception:
        return ToolOutput(error_payload("I18nDiscoveryFailed"), site_id=source_site_id)

    asset_manifest = manifest.asset_manifest if isinstance(manifest.asset_manifest, dict) else {}
    sample_items = [
        {
            "entity_type": it.get("entity_type"),
            "source_entity_id": it.get("source_entity_id"),
            "field_path": it.get("field_path"),
            "wave": (it.get("context") or {}).get("wave"),
            "content_kind": (it.get("context") or {}).get("content_kind"),
        }
        for it in manifest.items[:10]
    ]
    payload: dict[str, Any] = {
        "ok": True,
        "source_site_id": source_site_id,
        "target_site_id": raw_target,
        "mode": mode,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "total_items": len(manifest.items),
        "surface_counts": _scrub_obj(tools, src_obj, manifest.surface_counts),
        "seeded_mappings": manifest.seeded_mappings,
        "skipped_locked": manifest.skipped_locked,
        "skipped_unchanged": manifest.skipped_unchanged,
        "language_pack_status": _scrub_obj(tools, src_obj, manifest.language_pack_status),
        "asset_manifest_count": int(
            asset_manifest.get("total_scanned") or asset_manifest.get("total_assets") or 0
        ),
        "flagged_assets_count": int(asset_manifest.get("flagged_count") or 0),
        "hardcoded_php_candidates_count": len(manifest.hardcoded_php_candidates),
        "warnings": _scrub_obj(tools, src_obj, manifest.warnings[:15]),
        "sample_items": _scrub_obj(tools, src_obj, sample_items),
        "live_calls": not is_mock_mode(),
    }
    return ToolOutput(payload, site_id=source_site_id)


@register_tool(
    name="wp_i18n_status",
    group="file",
    label="Visa lokaliseringsjobb, våghistorik, isolerad USD-budget och MarketSyncMap-antal",
    short_label="i18n-status",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID (valfritt om sticky site_id finns).",
            },
            "job_id": {
                "type": "string",
                "pattern": JOB_ID_RE.pattern,
                "description": "Valfritt lokaliseringsjobb-ID (i18n-<12 hex>).",
            },
            "source_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt källsajt-ID för MarketSyncMap-filtrering.",
            },
            "target_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt målsajt-ID för MarketSyncMap-filtrering.",
            },
        },
        "additionalProperties": False,
    },
    outcome=_status_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=True,
    parallel_safe=True,
    capability_group="i18n",
)
def handle_i18n_status(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, site_id)
    if denied is not None:
        return denied
    site_obj, site_err = _require_site(tools, site_id, ctx.actor)
    if site_err is not None:
        return site_err

    raw_job = arguments.get("job_id")
    job_id: str | None = None
    if raw_job is not None:
        if not isinstance(raw_job, str) or not JOB_ID_RE.match(raw_job.strip()):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        job_id = raw_job.strip()

    src_filter = str(arguments.get("source_site_id") or "").strip() or None
    tgt_filter = str(arguments.get("target_site_id") or "").strip() or None
    if src_filter and not SITE_ID_RE.match(src_filter):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    if tgt_filter and not SITE_ID_RE.match(tgt_filter):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)

    dd = _data_dir(tools)
    svc = _i18n_service(tools)
    store = svc.store
    market_map = MarketSyncMap(data_dir=dd)

    try:
        budget = svc.budget_summary(job_id=job_id, actor=ctx.actor)
        job_detail: dict[str, Any] | None = None
        waves: list[dict[str, Any]] = []
        recent_jobs: list[dict[str, Any]] = []
        if job_id:
            st = svc.status(job_id=job_id, actor=ctx.actor)
            if not st.get("ok"):
                return ToolOutput(
                    error_payload(error_class_token(st.get("error_class")) or "JobNotFound"),
                    site_id=site_id,
                )
            job_detail = st
            waves = store.list_waves(job_id)
            if src_filter is None:
                src_filter = str((st.get("job") or {}).get("source_site_id") or "") or None
            if tgt_filter is None:
                tgt_filter = str((st.get("job") or {}).get("target_site_id") or "") or None
        else:
            recent_jobs = store.list_jobs(limit=10)
            if recent_jobs and src_filter is None and tgt_filter is None:
                src_filter = str(recent_jobs[0].get("source_site_id") or "") or None
                tgt_filter = str(recent_jobs[0].get("target_site_id") or "") or None

        mappings = market_map.list_mappings(
            source_site_id=src_filter,
            target_site_id=tgt_filter,
        )
        by_type: dict[str, int] = {}
        locked_count = 0
        for row in mappings:
            et = str(row.get("source_type") or "unknown")
            by_type[et] = by_type.get(et, 0) + 1
            if row.get("field_locks"):
                locked_count += 1
    except AccessDenied:
        denied_out = error_payload("AccessDenied")
        denied_out["status"] = "denied"
        return ToolOutput(denied_out, site_id=site_id)
    except Exception:
        return ToolOutput(error_payload("I18nStatusFailed"), site_id=site_id)

    payload: dict[str, Any] = {
        "ok": True,
        "site_id": site_id,
        "budget": _scrub_obj(tools, site_obj, budget),
        "market_sync_map": {
            "source_site_id": src_filter or "",
            "target_site_id": tgt_filter or "",
            "total_mappings": len(mappings),
            "locked_entities": locked_count,
            "by_entity_type": by_type,
        },
        "live_calls": False,
    }
    if job_detail is not None:
        payload["job"] = _scrub_obj(tools, site_obj, job_detail.get("job"))
        payload["status_counts"] = _scrub_obj(tools, site_obj, job_detail.get("status_counts") or {})
        payload["sampling_gate"] = _scrub_obj(tools, site_obj, job_detail.get("sampling_gate") or {})
        payload["waves"] = _scrub_obj(tools, site_obj, waves)
    else:
        payload["recent_jobs"] = _scrub_obj(tools, site_obj, recent_jobs)
    return ToolOutput(payload, site_id=site_id)


@register_tool(
    name="wp_i18n_verify_staging",
    group="file",
    label="Kör sluten verifiering av lokaliserad staging-spegel (SiteReadinessReport + läckagekontroll)",
    short_label="Verifiera staging-i18n",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat staging-sajt-ID att verifiera (t.ex. 'azom-dk-staging' eller 'mock-staging').",
            },
            "source_host": {
                "type": "string",
                "description": "Källdomän som inte får läcka kvar i länkar (standard 'azom.no').",
            },
            "job_id": {
                "type": "string",
                "pattern": JOB_ID_RE.pattern,
                "description": "Valfritt lokaliseringsjobb-ID vars objekt inkluderas i verifieringen.",
            },
            "target_readiness_score": {
                "type": "number",
                "minimum": 0,
                "maximum": 100,
                "description": "Målpoäng för konvergens (0–100, standard 95.0).",
            },
        },
        "additionalProperties": False,
    },
    outcome=_verify_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=True,
    parallel_safe=True,
    capability_group="i18n",
)
def handle_i18n_verify_staging(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, site_id)
    if denied is not None:
        return denied
    site_obj, site_err = _require_site(tools, site_id, ctx.actor)
    if site_err is not None:
        return site_err

    source_host = str(arguments.get("source_host") or "azom.no").strip().lower()
    if not _HOST_RE.match(source_host):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)

    raw_job = arguments.get("job_id")
    job_items: list[dict[str, Any]] | None = None
    if raw_job is not None:
        if not isinstance(raw_job, str) or not JOB_ID_RE.match(raw_job.strip()):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        store = I18nStore(data_dir=_data_dir(tools))
        job_items = store.list_items(raw_job.strip())

    raw_target_score = arguments.get("target_readiness_score", 95.0)
    if isinstance(raw_target_score, bool) or not isinstance(raw_target_score, (int, float)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    target_score = float(raw_target_score)
    if not (0.0 <= target_score <= 100.0):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)

    try:
        woo, wp, bridge = _build_clients_for_site(site_obj)
        verifier = StagingLocalizationVerifier(
            woo_client=woo,
            wp_client=wp,
            bridge_client=bridge,
            source_host=source_host,
        )
        report = verifier.verify_site(
            site_id,
            target_readiness_score=target_score,
            job_items=job_items,
        )
    except Exception:
        return ToolOutput(error_payload("I18nVerifyFailed"), site_id=site_id)

    data = report.to_dict()
    data["defects"] = _scrub_obj(tools, site_obj, data.get("defects") or [])
    data["next_wave_items"] = _scrub_obj(tools, site_obj, data.get("next_wave_items") or [])
    data["surface_coverage"] = _scrub_obj(tools, site_obj, data.get("surface_coverage") or {})
    data["live_calls"] = not is_mock_mode()
    return ToolOutput(data, site_id=site_id)


@register_tool(
    name="wp_i18n_scan_assets",
    group="file",
    label="Skanna bild- och PDF-tillgångar efter sannolik inbakad norsk text",
    short_label="Skanna bildtext",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID vars mediabibliotek skannas.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "Max antal mediaposter att hämta (1–200, standard 100).",
            },
        },
        "additionalProperties": False,
    },
    outcome=_assets_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=True,
    parallel_safe=True,
    capability_group="i18n",
)
def handle_i18n_scan_assets(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, site_id)
    if denied is not None:
        return denied
    site_obj, site_err = _require_site(tools, site_id, ctx.actor)
    if site_err is not None:
        return site_err

    raw_limit = arguments.get("limit", 100)
    if type(raw_limit) is not int or not (1 <= raw_limit <= 200):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)

    try:
        _woo, wp, bridge = _build_clients_for_site(site_obj)
        media_records: list[dict[str, Any]] = []
        if bridge is not None and hasattr(bridge, "seo_media_inventory"):
            mres = bridge.seo_media_inventory(limit=raw_limit, page=1)
            if isinstance(mres, dict) and mres.get("ok"):
                raw_media = mres.get("media") if "media" in mres else mres.get("items")
                media_records = [r for r in (raw_media or []) if isinstance(r, dict)]
        elif wp is not None and hasattr(wp, "list_media"):
            media_records = list(wp.list_media(per_page=min(raw_limit, 50), page=1) or [])
        manifest = scan_media_records(media_records, site_id=site_id)
    except Exception:
        return ToolOutput(error_payload("I18nAssetScanFailed"), site_id=site_id)

    out = _scrub_obj(tools, site_obj, manifest)
    if isinstance(out, dict):
        out["ok"] = True
        out["site_id"] = site_id
        out["live_calls"] = not is_mock_mode()
    return ToolOutput(out if isinstance(out, dict) else {"ok": True, "site_id": site_id}, site_id=site_id)


# ============================================================================ #
# 3 Staging-Scoped Execution Tools (WP_OPS_OPERATE / WP_OPS_ADMIN; NO PROD!)
# ============================================================================ #


@register_tool(
    name="wp_i18n_plan_wave",
    group="file",
    label="Skapa lokaliseringsjobb (i18n-*) från full/inkrementell sajtinventering för staging-spegel",
    short_label="Planera i18n-våg",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat målsajt-ID (måste ha environment='staging').",
            },
            "source_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt källsajt-ID (standard: målsajtens kopplade production_site_id).",
            },
            "target_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt målsajt-ID (måste ha environment='staging'; överskriver site_id).",
            },
            "mode": {
                "type": "string",
                "enum": list(_VALID_MODES),
                "description": "Läge: 'full' eller 'incremental'.",
            },
            "waves": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1, "maximum": 4},
                "description": "Valfri delmängd vågor (1..4) att inkludera i jobbet.",
            },
            "source_lang": {
                "type": "string",
                "description": "Källspråk (standard 'nb').",
            },
            "target_lang": {
                "type": "string",
                "description": "Målspråk (standard 'da').",
            },
            "budget_cap_usd": {
                "type": "number",
                "minimum": 0.01,
                "maximum": 200.0,
                "description": "Valfritt isolerat USD-budgettak för detta jobb.",
            },
        },
        "additionalProperties": False,
    },
    outcome=_plan_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=False,
    parallel_safe=False,
    capability_group="i18n",
)
def handle_i18n_plan_wave(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    base_site_id = str(ctx.site_id)
    target_site_id = str(arguments.get("target_site_id") or base_site_id).strip()
    if not SITE_ID_RE.match(target_site_id):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=base_site_id)

    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, target_site_id)
    if denied is not None:
        return denied
    denied_exec = _require_any_perm(
        ctx.actor,
        (Permission.WP_OPS_OPERATE, Permission.WP_OPS_ADMIN),
        target_site_id,
    )
    if denied_exec is not None:
        return denied_exec

    target_obj, tgt_err = _require_staging_site(tools, target_site_id, ctx.actor)
    if tgt_err is not None:
        return tgt_err

    source_site_id = str(
        arguments.get("source_site_id")
        or getattr(target_obj, "production_site_id", "")
        or target_site_id
    ).strip()
    if not SITE_ID_RE.match(source_site_id):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)
    src_obj, src_err = _require_site(tools, source_site_id, ctx.actor)
    if src_err is not None:
        return src_err

    mode = str(arguments.get("mode") or "full").strip().lower()
    if mode not in _VALID_MODES:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    waves, waves_ok = _parse_waves(arguments.get("waves"))
    if not waves_ok:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    source_lang = str(arguments.get("source_lang") or "nb").strip()
    target_lang = str(arguments.get("target_lang") or "da").strip()
    if not (_LANG_RE.match(source_lang) and _LANG_RE.match(target_lang)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    raw_cap = arguments.get("budget_cap_usd")
    budget_cap: float | None = None
    if raw_cap is not None:
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)) or float(raw_cap) <= 0:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)
        budget_cap = float(raw_cap)

    try:
        woo, wp, bridge = _build_clients_for_site(src_obj)
        dd = _data_dir(tools)
        engine = SiteDiscoveryEngine(
            woo_client=woo,
            wp_client=wp,
            bridge_client=bridge,
            data_dir=dd,
        )
        manifest = engine.discover_site(
            source_site_id,
            target_site_id,
            mode=mode,
            waves=waves,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        svc = _i18n_service(tools)
        plan_res = svc.plan(
            source_site_id=source_site_id,
            target_site_id=target_site_id,
            items=manifest.items,
            mode=mode,
            actor=ctx.actor,
            budget_cap_usd=budget_cap,
        )
        if not plan_res.get("ok"):
            return ToolOutput(
                error_payload(error_class_token(plan_res.get("error_class")) or "I18nPlanFailed"),
                site_id=target_site_id,
            )
        job = plan_res["job"]
        job_id = str(job["job_id"])
        svc.store.record_wave(
            job_id=job_id,
            wave_number=0,
            stage="discover_and_plan",
            status="completed",
            summary={
                "source_site_id": source_site_id,
                "target_site_id": target_site_id,
                "total_items": len(manifest.items),
                "surface_counts": dict(manifest.surface_counts),
            },
        )
    except AccessDenied:
        denied_out = error_payload("AccessDenied")
        denied_out["status"] = "denied"
        return ToolOutput(denied_out, site_id=target_site_id)
    except Exception:
        return ToolOutput(error_payload("I18nPlanFailed"), site_id=target_site_id)

    payload: dict[str, Any] = {
        "ok": True,
        "job_id": job_id,
        "source_site_id": source_site_id,
        "target_site_id": target_site_id,
        "environment": target_obj.environment,
        "mode": mode,
        "total_items": len(manifest.items),
        "surface_counts": _scrub_obj(tools, target_obj, manifest.surface_counts),
        "seeded_mappings": manifest.seeded_mappings,
        "skipped_locked": manifest.skipped_locked,
        "skipped_unchanged": manifest.skipped_unchanged,
        "budget_cap_usd": job.get("budget_cap_usd"),
        "live_calls": not is_mock_mode(),
    }
    return ToolOutput(payload, site_id=target_site_id)


@register_tool(
    name="wp_i18n_run_wave",
    group="file",
    label="Kör lokaliseringsvåg med självkorrigering + cross-family critic (eller full autonom staging-loop)",
    short_label="Kör i18n-våg",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat målsajt-ID (måste ha environment='staging').",
            },
            "source_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt källsajt-ID (standard: målsajtens production_site_id).",
            },
            "target_site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Valfritt målsajt-ID (måste ha environment='staging'; överskriver site_id).",
            },
            "job_id": {
                "type": "string",
                "pattern": JOB_ID_RE.pattern,
                "description": "Valfritt befintligt jobb-ID (i18n-*) att köra direkt i stället för ny full orkestrering.",
            },
            "mode": {
                "type": "string",
                "enum": list(_VALID_MODES),
                "description": "Läge vid autonom orkestrering: 'full' eller 'incremental'.",
            },
            "apply_to_staging": {
                "type": "boolean",
                "description": "Applicera godkända översättningar till staging-spegeln i loopen (standard false).",
            },
            "max_waves": {
                "type": "integer",
                "minimum": 1,
                "maximum": 5,
                "description": "Max antal självkorrigerande vågor (1–5, standard 3).",
            },
            "max_items": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "description": "Valfritt max antal objekt per våg (1–500).",
            },
            "target_readiness_score": {
                "type": "number",
                "minimum": 0,
                "maximum": 100,
                "description": "Målpoäng för konvergens (0–100, standard 95.0).",
            },
            "budget_cap_usd": {
                "type": "number",
                "minimum": 0.01,
                "maximum": 200.0,
                "description": "Valfritt isolerat USD-budgettak.",
            },
            "dry_run": {
                "type": "boolean",
                "description": "Kör utan externa skrivningar (standard false).",
            },
        },
        "additionalProperties": False,
    },
    outcome=_run_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=False,
    parallel_safe=False,
    capability_group="i18n",
)
def handle_i18n_run_wave(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    base_site_id = str(ctx.site_id)
    target_site_id = str(arguments.get("target_site_id") or base_site_id).strip()
    if not SITE_ID_RE.match(target_site_id):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=base_site_id)

    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, target_site_id)
    if denied is not None:
        return denied
    denied_exec = _require_any_perm(
        ctx.actor,
        (Permission.WP_OPS_OPERATE, Permission.WP_OPS_ADMIN),
        target_site_id,
    )
    if denied_exec is not None:
        return denied_exec

    target_obj, tgt_err = _require_staging_site(tools, target_site_id, ctx.actor)
    if tgt_err is not None:
        return tgt_err

    raw_job = arguments.get("job_id")
    job_id: str | None = None
    if raw_job is not None:
        if not isinstance(raw_job, str) or not JOB_ID_RE.match(raw_job.strip()):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)
        job_id = raw_job.strip()

    mode = str(arguments.get("mode") or "full").strip().lower()
    if mode not in _VALID_MODES:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    apply_to_staging = bool(arguments.get("apply_to_staging", False))
    dry_run = bool(arguments.get("dry_run", False))
    max_waves = arguments.get("max_waves", 3)
    if type(max_waves) is not int or not (1 <= max_waves <= 5):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    max_items = arguments.get("max_items")
    if max_items is not None and (type(max_items) is not int or not (1 <= max_items <= 500)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    raw_score = arguments.get("target_readiness_score", 95.0)
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)
    target_score = float(raw_score)
    if not (0.0 <= target_score <= 100.0):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)

    raw_cap = arguments.get("budget_cap_usd")
    budget_cap: float | None = None
    if raw_cap is not None:
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)) or float(raw_cap) <= 0:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)
        budget_cap = float(raw_cap)

    dd = _data_dir(tools)
    reg_path = _registry_path(tools)
    svc = _i18n_service(tools)

    # Single-job execution path when caller passes an existing job_id without autonomous multi-wave apply
    if job_id is not None and not apply_to_staging:
        existing_job = svc.store.get_job(job_id)
        if existing_job is None:
            return ToolOutput(error_payload("JobNotFound"), site_id=target_site_id)
        if str(existing_job.get("target_site_id") or "") != target_site_id:
            return ToolOutput(error_payload("SiteMismatch"), site_id=target_site_id)
        try:
            res = svc.run(
                job_id=job_id,
                actor=ctx.actor,
                max_items=max_items,
                dry_run=dry_run,
            )
        except AccessDenied:
            denied_out = error_payload("AccessDenied")
            denied_out["status"] = "denied"
            return ToolOutput(denied_out, site_id=target_site_id)
        except Exception:
            return ToolOutput(error_payload("I18nRunFailed"), site_id=target_site_id)
        payload = {
            "ok": bool(res.get("ok")),
            "job_id": job_id,
            "target_site_id": target_site_id,
            "status": short_text((res.get("job") or {}).get("status") or res.get("status"), 32),
            "processed": res.get("processed", 0),
            "status_counts": _scrub_obj(tools, target_obj, res.get("status_counts") or {}),
            "budget": _scrub_obj(tools, target_obj, res.get("budget") or {}),
            "live_calls": not is_mock_mode(),
        }
        return ToolOutput(payload, site_id=target_site_id)

    # Autonomous multi-wave orchestration path
    source_site_id = str(
        arguments.get("source_site_id")
        or getattr(target_obj, "production_site_id", "")
        or target_site_id
    ).strip()
    if not SITE_ID_RE.match(source_site_id):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=target_site_id)
    src_obj, src_err = _require_site(tools, source_site_id, ctx.actor)
    if src_err is not None:
        return src_err

    effective_apply = apply_to_staging and not dry_run
    woo, wp, bridge = _build_clients_for_site(target_obj)
    if effective_apply:
        safety_err = _verify_live_staging_safety(bridge, target_site_id)
        if safety_err is not None:
            return safety_err

    try:
        seo_svc = SeoStudioService(data_dir=dd)
        market_map = MarketSyncMap(data_dir=dd)
        discovery_engine: SiteDiscoveryEngine | None = None
        if source_site_id != target_site_id:
            src_woo, src_wp, src_bridge = _build_clients_for_site(src_obj)
            discovery_engine = SiteDiscoveryEngine(
                woo_client=src_woo,
                wp_client=src_wp,
                bridge_client=src_bridge,
                market_map=market_map,
                data_dir=dd,
            )
        orch = SiteLocalizationOrchestrator(
            discovery=discovery_engine,
            service=svc,
            market_map=market_map,
            woo_client=woo,
            wp_client=wp,
            bridge_client=bridge,
            seo_service=seo_svc,
            data_dir=dd,
            registry_path=reg_path,
        )
        res = orch.run_autonomous(
            source_site_id,
            target_site_id,
            actor=ctx.actor,
            mode=mode,
            apply_to_staging=effective_apply,
            max_waves=max_waves,
            target_readiness_score=target_score,
            max_items=max_items,
            budget_cap_usd=budget_cap,
            target_site=target_obj,
            source_host=_source_host_for(src_obj),
        )
    except ProductionWriteRefused:
        return ToolOutput(error_payload("ProductionWriteRefused"), site_id=target_site_id)
    except SecurityError:
        return ToolOutput(error_payload("I18nWriteBlocked"), site_id=target_site_id)
    except AccessDenied:
        denied_out = error_payload("AccessDenied")
        denied_out["status"] = "denied"
        return ToolOutput(denied_out, site_id=target_site_id)
    except Exception:
        return ToolOutput(error_payload("I18nOrchestrationFailed"), site_id=target_site_id)

    report = res.get("readiness_report") if isinstance(res.get("readiness_report"), dict) else {}
    last_apply = res.get("last_apply") if isinstance(res.get("last_apply"), dict) else {}
    asset_m = res.get("asset_manifest") if isinstance(res.get("asset_manifest"), dict) else {}
    out_payload: dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "status": short_text(res.get("status"), 40),
        "job_id": short_text(res.get("job_id"), 24),
        "source_site_id": source_site_id,
        "target_site_id": target_site_id,
        "mode": mode,
        "apply_to_staging": effective_apply,
        "waves_executed": int(res.get("waves_executed") or 0),
        "converged": bool(res.get("converged")),
        "readiness_score": report.get("readiness_score"),
        "coverage_pct": report.get("coverage_pct"),
        "defect_count": report.get("defect_count"),
        "batch_id": short_text(last_apply.get("batch_id"), 32),
        "asset_manifest_count": int(
            asset_m.get("total_scanned") or asset_m.get("total_assets") or 0
        ),
        "flagged_assets_count": int(asset_m.get("flagged_count") or 0),
        "budget": _scrub_obj(tools, target_obj, res.get("budget") or {}),
        "live_calls": not is_mock_mode(),
    }
    return ToolOutput(out_payload, site_id=target_site_id)


@register_tool(
    name="wp_i18n_apply_staging",
    group="file",
    label="Applicera godkända översättningar till staging-spegel i beroendeordning med Change Vault batch_id",
    short_label="Applicera till staging",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat målsajt-ID (måste ha environment='staging').",
            },
            "job_id": {
                "type": "string",
                "pattern": JOB_ID_RE.pattern,
                "description": "Lokaliseringsjobb-ID (i18n-<12 hex>) att applicera på staging.",
            },
            "source_host": {
                "type": "string",
                "description": "Källdomän för intern länk-omskrivning (standard 'azom.no').",
            },
            "dry_run": {
                "type": "boolean",
                "description": "Förhandskör utan att skriva till staging (standard false).",
            },
            "include_needs_review": {
                "type": "boolean",
                "description": "Inkludera objekt med status needs_review på staging-spegeln (standard false).",
            },
            "apply_packs": {
                "type": "boolean",
                "description": "Installera da_DK språkpaket via Bridge under applicering (standard false).",
            },
            "propose_redirects": {
                "type": "boolean",
                "description": "Skapa 301-omdirigeringar för ändrade slugs via SEO Studio (standard true).",
            },
        },
        "required": ["job_id"],
        "additionalProperties": False,
    },
    outcome=_apply_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    read_only=False,
    parallel_safe=False,
    capability_group="i18n",
)
def handle_i18n_apply_staging(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    denied = _require_perm(ctx.actor, Permission.WP_OPS_READ, site_id)
    if denied is not None:
        return denied
    denied_exec = _require_any_perm(
        ctx.actor,
        (Permission.WP_OPS_OPERATE, Permission.WP_OPS_ADMIN),
        site_id,
    )
    if denied_exec is not None:
        return denied_exec

    target_obj, tgt_err = _require_staging_site(tools, site_id, ctx.actor)
    if tgt_err is not None:
        return tgt_err

    raw_job = arguments.get("job_id")
    if not isinstance(raw_job, str) or not JOB_ID_RE.match(raw_job.strip()):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    job_id = raw_job.strip()

    source_host = str(arguments.get("source_host") or "azom.no").strip().lower()
    if not _HOST_RE.match(source_host):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)

    dry_run = bool(arguments.get("dry_run", False))
    include_needs_review = bool(arguments.get("include_needs_review", False))
    apply_packs = bool(arguments.get("apply_packs", False))
    propose_redirects = bool(arguments.get("propose_redirects", True))

    if _env_true("AZOM_WP_I18N_KILL") or _env_true("AZOM_WP_DEPLOY_KILL"):
        payload = error_payload("I18nKillSwitchActive")
        payload["status"] = "blocked"
        return ToolOutput(payload, site_id=site_id)

    if not is_mock_mode() and not dry_run and not _env_true("AZOM_WP_I18N_WRITE_ENABLED"):
        payload = error_payload("I18nWriteDisabled")
        payload["status"] = "blocked"
        payload["hint"] = (
            "Live staging-skrivning kräver AZOM_WP_I18N_WRITE_ENABLED=1 i processmiljön."
        )
        return ToolOutput(payload, site_id=site_id)

    dd = _data_dir(tools)
    reg_path = _registry_path(tools)
    store = I18nStore(data_dir=dd)
    job = store.get_job(job_id)
    if job is None:
        return ToolOutput(error_payload("JobNotFound"), site_id=site_id)
    if str(job.get("target_site_id") or "") != site_id:
        return ToolOutput(error_payload("SiteMismatch"), site_id=site_id)

    woo, wp, bridge = _build_clients_for_site(target_obj)
    if not dry_run:
        safety_err = _verify_live_staging_safety(bridge, site_id)
        if safety_err is not None:
            return safety_err

    try:
        applier = StagingTranslationApplier(
            store=store,
            market_map=MarketSyncMap(data_dir=dd),
            ledger=ChangeLedger(data_dir=dd),
            woo_client=woo,
            wp_client=wp,
            bridge_client=bridge,
            seo_service=SeoStudioService(data_dir=dd),
            data_dir=dd,
            registry_path=reg_path,
        )
        res = applier.apply_job(
            job_id,
            actor=ctx.actor,
            target_site=target_obj,
            source_host=source_host,
            include_needs_review=include_needs_review,
            dry_run=dry_run,
            apply_packs=apply_packs,
            propose_redirects=propose_redirects,
        )
    except ProductionWriteRefused:
        return ToolOutput(error_payload("ProductionWriteRefused"), site_id=site_id)
    except SecurityError:
        return ToolOutput(error_payload("I18nWriteBlocked"), site_id=site_id)
    except Exception:
        return ToolOutput(error_payload("I18nApplyFailed"), site_id=site_id)

    out = _scrub_obj(tools, target_obj, res)
    if isinstance(out, dict):
        out["live_calls"] = not is_mock_mode()
    return ToolOutput(out if isinstance(out, dict) else {"ok": False, "site_id": site_id}, site_id=site_id)


__all__ = [
    "JOB_ID_RE",
    "handle_i18n_apply_staging",
    "handle_i18n_discover",
    "handle_i18n_plan_wave",
    "handle_i18n_run_wave",
    "handle_i18n_scan_assets",
    "handle_i18n_status",
    "handle_i18n_verify_staging",
]
