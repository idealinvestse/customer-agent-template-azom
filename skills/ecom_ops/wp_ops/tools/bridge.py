"""WordPress Companion Bridge & Change Ledger read-only agent tools."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ecom_ops.wp_ops.change_ledger import BATCH_ID_RE, valid_batch_id
from ecom_ops.wp_ops.tools.registry import count_outcome, register_tool, status_outcome
from ecom_ops.wp_ops.tools.types import (
    INTEL_SLUG_RE,
    REVIEW_PLAN_RE,
    SITE_ID_RE,
    ToolContext,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.validation import error_payload, safe_failure, short_text

_PARITY_COMPONENT_KINDS = frozenset({"theme", "plugin", "mu_plugin"})


def _staging_status_outcome(data: dict[str, Any], _reads: int | None) -> str:
    dep_ver = data.get("deployment_verification")
    if isinstance(dep_ver, dict) and dep_ver.get("verdict"):
        verdict = short_text(dep_ver.get("verdict"), 16)
        tgt = short_text(dep_ver.get("target"), 24)
        return f"deploy-validering ({tgt or 'auto'}: {verdict})"
    state = str(data.get("staging_mirror_state") or "").strip().lower()
    stg_id = short_text(data.get("staging_site_id"), 32)
    if state == "unprovisioned":
        return f"staging-kopia ej provisionerad ({stg_id})" if stg_id else "staging-kopia ej provisionerad"
    if data.get("paired") is False or state == "unpaired":
        return "ingen staging-kopia kopplad"
    safety = data.get("staging_safety")
    if isinstance(safety, dict):
        if safety.get("safe_for_staging_deploy") is True:
            return f"staging-kopia klar ({stg_id})" if stg_id else "staging-kopia klar"
        if safety.get("safe_for_staging_deploy") is False:
            return f"staging-kopia blockerad ({stg_id})" if stg_id else "staging-kopia blockerad"
    if state == "live_ready":
        return f"staging-kopia klar ({stg_id})" if stg_id else "staging-kopia klar"
    if state == "live_blocked":
        return f"staging-kopia blockerad ({stg_id})" if stg_id else "staging-kopia blockerad"
    return f"staging-status läst ({stg_id})" if stg_id else "staging-status läst"


def _compact_staging_plan(
    tools: Any, site_obj: Any, row: dict[str, Any], fallback_site_id: str
) -> dict[str, Any]:
    plan_id = short_text(row.get("plan_id"), 32)
    plan_site_id = short_text(row.get("site_id"), 64) or fallback_site_id
    deploy = row.get("staging_deploy") if isinstance(row.get("staging_deploy"), dict) else {}
    approval = row.get("staging_approval") if isinstance(row.get("staging_approval"), dict) else {}
    out: dict[str, Any] = {
        "plan_id": plan_id,
        "site_id": plan_site_id,
        "status": short_text(row.get("status"), 32),
        "summary": tools._scrub_bounded(site_obj, row.get("summary") or "", max_len=140),
        "work_sha256": short_text(row.get("work_sha256"), 64),
        "staging_site_id": short_text(deploy.get("staging_site_id") or approval.get("staging_site_id"), 64),
        "preview_url": tools._scrub_bounded(
            site_obj,
            deploy.get("staging_page_url") or deploy.get("preview_url") or "",
            max_len=160,
        ),
        "staging_change_id": short_text(
            deploy.get("change_id") or approval.get("staging_change_id"), 32
        ),
        "deployed_at": short_text(deploy.get("deployed_at"), 40),
        "dashboard_path": f"/wp/{plan_site_id}/reviews/{plan_id}" if plan_id else f"/wp/{plan_site_id}",
    }
    if approval:
        out["approved_by"] = short_text(approval.get("approved_by"), 32)
        out["approved_at"] = short_text(approval.get("approved_at"), 40)
        if approval.get("note"):
            out["note"] = tools._scrub_bounded(site_obj, approval.get("note") or "", max_len=120)
    prod_promo = row.get("production_promotion")
    if isinstance(prod_promo, dict) and prod_promo:
        out["production_promotion"] = {
            "change_id": short_text(prod_promo.get("change_id"), 32),
            "promoted_by": short_text(prod_promo.get("promoted_by"), 32),
            "promoted_at": short_text(prod_promo.get("promoted_at"), 40),
            "prod_page_status": short_text(prod_promo.get("prod_page_status"), 24),
            "prod_page_url": tools._scrub_bounded(
                site_obj, prod_promo.get("prod_page_url") or "", max_len=160
            ),
        }
    last_ver = row.get("last_post_deploy_verification")
    if isinstance(last_ver, dict) and last_ver:
        out["last_post_deploy_verification"] = {
            "verdict": short_text(last_ver.get("verdict"), 16),
            "target": short_text(last_ver.get("target"), 24),
            "canary_passed": int(last_ver.get("canary_passed") or 0),
            "canary_total": int(last_ver.get("canary_total") or 0),
            "verified_at": short_text(last_ver.get("verified_at"), 40),
        }
    return out


def _bridge_translations_outcome(data: dict[str, Any], _reads: int | None) -> str:
    tr = data.get("translations")
    if isinstance(tr, dict):
        langs = tr.get("languages")
        provider = short_text(tr.get("provider"), 24) or "none"
        if isinstance(langs, list):
            return f"översättningar ({provider}): {len(langs)} språk"
    return "översättningar lästa"


@register_tool(
    name="wp_bridge_health",
    group="file",
    label="Läs bridge-hälsa och miljö",
    short_label="Bridge-hälsa",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID (t.ex. 'mock-staging' eller 'azom-no').",
            },
        },
        "additionalProperties": False,
    },
    outcome=status_outcome("bridge-hälsa", default_status="ok"),
    in_wp_schemas=True,
    in_file_schemas=True,
    in_extra_file_tools=True,
    deep_phase=True,
    capability_group="drift_analysis",
    untrusted_output=True,
    read_only=True,
)
def handle_bridge_health(
    tools: Any, ctx: ToolContext, _arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    res = tools.service.bridge_health(site_id, actor=ctx.actor)
    if not res.ok:
        payload = dict(safe_failure(res))
        if payload.get("error_class") == "BridgeUnconfigured":
            alts = list_provisioned_staging_sites(
                exclude_site_ids={site_id},
                registry_path=getattr(tools.service, "registry_path", None),
                data_dir=getattr(tools.service, "data_dir", None),
            )
            if alts:
                payload["available_staging_sites"] = alts
                payload["alternative_staging_hint_sv"] = format_provisioned_staging_alternatives_sv(alts)
        return ToolOutput(payload, site_id=site_id)
    raw = dict((res.data or {}).get("health") or {})
    site_obj = tools._site_model(site_id)
    theme_obj = raw.get("theme") if isinstance(raw.get("theme"), dict) else {}
    active_theme = (
        theme_obj.get("name")
        or theme_obj.get("stylesheet")
        or raw.get("active_theme")
        or ""
    )
    wp_version = raw.get("wordpress_version") or raw.get("wp_version") or ""
    woo_version = raw.get("woocommerce_version") or raw.get("woo_version") or ""
    health_view: dict[str, Any] = {
        "wp_version": short_text(wp_version, 32),
        "woo_version": short_text(woo_version, 32),
        "wordpress_version": short_text(wp_version, 32),
        "woocommerce_version": short_text(woo_version, 32),
        "php_version": short_text(raw.get("php_version"), 32),
        "active_theme": short_text(active_theme, 64),
        "active_plugins": int(raw.get("active_plugins") or 0)
        if isinstance(raw.get("active_plugins"), int)
        else len(raw.get("active_plugins") or [])
        if isinstance(raw.get("active_plugins"), list)
        else 0,
        "multilingual": short_text(raw.get("multilingual"), 32) or "none",
        "maintenance_active": bool(raw.get("maintenance_active")),
        "opcache_enabled": bool(raw.get("opcache_enabled")),
        "memory_limit": short_text(raw.get("memory_limit"), 24),
        "site_url": tools._scrub_bounded(site_obj, raw.get("site_url") or "", max_len=160),
        "home_url": tools._scrub_bounded(site_obj, raw.get("home_url") or "", max_len=160),
    }
    if type(raw.get("schema_version")) is int:
        health_view["schema_version"] = raw["schema_version"]
    if raw.get("bridge_version"):
        health_view["bridge_version"] = short_text(raw.get("bridge_version"), 32)
    if isinstance(raw.get("vault_in_uploads"), bool):
        health_view["vault_in_uploads"] = raw["vault_in_uploads"]
    if isinstance(raw.get("opcache_restricted"), bool):
        health_view["opcache_restricted"] = raw["opcache_restricted"]
    if isinstance(raw.get("capabilities"), list):
        health_view["capabilities"] = [
            short_text(c, 48) for c in raw["capabilities"][:40] if isinstance(c, str) and c.strip()
        ]
    return ToolOutput(
        {
            "ok": True,
            "status": "ok",
            "site_id": site_id,
            "health": health_view,
            "live_calls": bool((res.data or {}).get("live_calls")),
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_list_translations",
    group="file",
    label="Läs språk och översättningar (WPML/Polylang)",
    short_label="Översättningar",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID (valfritt om sticky site_id finns).",
            },
            "post_id": {
                "type": "integer",
                "minimum": 1,
                "description": "Valfritt WordPress-inläggs- eller produkt-ID (>= 1) för att hämta översättningskopplingar.",
            },
        },
        "additionalProperties": False,
    },
    outcome=_bridge_translations_outcome,
    in_wp_schemas=True,
    in_file_schemas=True,
    in_extra_file_tools=True,
    deep_phase=True,
    capability_group="drift_analysis",
    untrusted_output=True,
    read_only=True,
)
def handle_list_translations(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    post_id_raw = arguments.get("post_id")
    post_id: int | None = None
    if post_id_raw is not None:
        if isinstance(post_id_raw, bool) or not isinstance(post_id_raw, int) or post_id_raw < 1:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        post_id = post_id_raw
    res = tools.service.bridge_translations(site_id, post_id=post_id, actor=ctx.actor)
    if not res.ok:
        return ToolOutput(safe_failure(res), site_id=site_id)
    raw = dict((res.data or {}).get("translations") or {})
    site_obj = tools._site_model(site_id)
    raw_langs = [lang for lang in (raw.get("languages") or []) if isinstance(lang, dict)]
    langs_total = len(raw_langs)
    truncated = langs_total > 20
    langs: list[dict[str, Any]] = []
    for lang in raw_langs[:20]:
        raw_name = str(lang.get("name") or "")
        if len(" ".join(raw_name.split())) > 48:
            truncated = True
        langs.append(
            {
                "code": short_text(lang.get("code"), 16),
                "name": short_text(raw_name, 48),
                "locale": short_text(lang.get("locale"), 24),
                "active": bool(lang.get("active")),
            }
        )
    tr_map: dict[str, dict[str, Any]] = {}
    raw_map = raw.get("translations")
    raw_map_items = [(code, entry) for code, entry in raw_map.items() if isinstance(entry, dict)] if isinstance(raw_map, dict) else []
    map_total = len(raw_map_items)
    if map_total > 20:
        truncated = True
    for code, entry in raw_map_items[:20]:
        raw_title = str(entry.get("title") or "")
        if len(" ".join(raw_title.splitlines()).strip()) > 120:
            truncated = True
        if len(str(code)) > 16:
            truncated = True
        tr_map[str(code)[:16]] = {
            "id": entry.get("id"),
            "status": short_text(entry.get("status"), 24),
            "title": tools._scrub_bounded(site_obj, raw_title, max_len=120),
        }
    return ToolOutput(
        {
            "ok": True,
            "status": "ok",
            "site_id": site_id,
            "total": langs_total,
            "returned": len(langs),
            "truncated": truncated,
            "translations": {
                "provider": short_text(raw.get("provider"), 32) or "none",
                "default_lang": short_text(raw.get("default_lang"), 16),
                "languages": langs,
                "languages_total": langs_total,
                "languages_returned": len(langs),
                "post_id": raw.get("post_id"),
                "translations": tr_map,
                "translations_total": map_total,
                "translations_returned": len(tr_map),
                "truncated": truncated,
            },
            "live_calls": bool((res.data or {}).get("live_calls")),
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_change_history",
    group="file",
    label="Visa ändringslogg och snapshots",
    short_label="Ändringslogg",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID (valfritt om sticky site_id finns).",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": "Max antal ändringsposter att hämta (1–50, standard 10).",
            },
            "category": {
                "type": "string",
                "description": "Valfri kategori att filtrera ändringsloggen på (t.ex. 'seo_meta', 'plugin_update').",
            },
            "batch_id": {
                "type": "string",
                "pattern": BATCH_ID_RE.pattern,
                "description": "Valfritt batch-ID (t.ex. 'seob-...' eller 'wp-batch-...') för att filtrera ändringsloggen till en specifik batch.",
            },
        },
        "additionalProperties": False,
    },
    outcome=count_outcome("changes", "ändringar", "ändringslogg läst"),
    in_wp_schemas=True,
    in_file_schemas=True,
    in_extra_file_tools=True,
    deep_phase=True,
    capability_group="drift_analysis",
    untrusted_output=True,
    read_only=True,
)
def handle_change_history(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    shown = tools.service.show_site(site_id, actor=ctx.actor)
    if not shown.ok:
        return ToolOutput(safe_failure(shown), site_id=site_id)
    limit = arguments.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 50):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    raw_cat = arguments.get("category")
    category: str | None = None
    if raw_cat is not None:
        if not isinstance(raw_cat, str):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        category = raw_cat.strip()[:48] or None
    raw_batch = arguments.get("batch_id")
    batch_id: str | None = None
    if raw_batch is not None:
        if not isinstance(raw_batch, str):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        clean_batch = raw_batch.strip()
        if clean_batch:
            if not valid_batch_id(clean_batch):
                return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
            batch_id = clean_batch
    res = tools.service.list_changes(
        site_id, actor=ctx.actor, category=category, batch_id=batch_id, limit=limit
    )
    if not res.ok:
        return ToolOutput(safe_failure(res), site_id=site_id)
    site_obj = tools._site_model(site_id)
    rows: list[dict[str, Any]] = []
    for row in (res.data or {}).get("changes") or []:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("change_id") or "")
        rows.append(
            {
                "change_id": cid,
                "category": short_text(row.get("category"), 32),
                "batch_id": short_text(row.get("batch_id"), 64),
                "transport": short_text(row.get("transport"), 24),
                "actor": short_text(row.get("actor"), 32),
                "target_ref": tools._scrub_bounded(site_obj, row.get("target_ref") or "", max_len=96),
                "summary": tools._scrub_bounded(site_obj, row.get("summary") or "", max_len=160),
                "status": short_text(row.get("status"), 24),
                "snapshot_verified": bool(row.get("snapshot_verified")),
                "created_at": short_text(row.get("created_at"), 40),
                "dashboard_path": f"/wp/{site_id}/changes/{cid}" if cid else f"/wp/{site_id}/changes",
            }
        )
    dash_path = (
        f"/wp/{site_id}/changes?batch_id={batch_id}"
        if batch_id
        else f"/wp/{site_id}/changes"
    )
    return ToolOutput(
        {
            "ok": True,
            "status": "ok",
            "site_id": site_id,
            "changes": rows,
            "dashboard_path": dash_path,
            "live_calls": False,
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_staging_status",
    group="file",
    label="Läs staging-kopia, säkerhetsskydd, paritet och kö",
    short_label="Staging-status",
    schema={
        "type": "object",
        "properties": {
            "site_id": {
                "type": "string",
                "pattern": SITE_ID_RE.pattern,
                "description": "Registrerat sajt-ID (t.ex. 'azom-no' eller 'mock-shop').",
            },
            "component_kind": {
                "type": "string",
                "enum": ["theme", "plugin", "mu_plugin"],
                "description": "Valfri komponenttyp för filparitetskontroll mellan produktion och staging.",
            },
            "component_slug": {
                "type": "string",
                "pattern": INTEL_SLUG_RE.pattern,
                "description": "Valfri komponentslug för filparitetskontroll (kräver component_kind).",
            },
            "verify_plan_id": {
                "type": "string",
                "pattern": r"^wr-[a-f0-9]{12}$",
                "description": (
                    "Valfritt granskningsplan-ID (wr-...) för live skrivskyddad post-deploy-validering "
                    "(Bridge-hälsa, kanarieflöde, sidstatus, rollback-snapshot)."
                ),
            },
            "verify_target": {
                "type": "string",
                "enum": ["auto", "staging", "production"],
                "description": "Målmiljö för verify_plan_id: 'auto' (standard), 'staging' eller 'production'.",
            },
        },
        "additionalProperties": False,
    },
    outcome=_staging_status_outcome,
    in_wp_schemas=True,
    in_file_schemas=True,
    in_extra_file_tools=True,
    deep_phase=False,
    capability_group="drift_analysis",
    untrusted_output=True,
    parallel_safe=True,
    read_only=True,
)
def handle_staging_status(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any]
) -> ToolOutput:
    site_id = str(ctx.site_id)
    raw_kind = arguments.get("component_kind")
    raw_slug = arguments.get("component_slug")
    clean_kind = ""
    clean_slug = ""
    if raw_kind is not None:
        if not isinstance(raw_kind, str):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        clean_kind = raw_kind.strip().lower()
        if clean_kind and clean_kind not in _PARITY_COMPONENT_KINDS:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    if raw_slug is not None:
        if not isinstance(raw_slug, str):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
        clean_slug = raw_slug.strip()
        if clean_slug and not INTEL_SLUG_RE.fullmatch(clean_slug):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    if bool(clean_kind) != bool(clean_slug):
        payload = dict(error_payload("InvalidToolArguments"))
        payload["hint"] = (
            "Ange både component_kind och component_slug vid paritetskontroll, eller utelämna båda."
        )
        return ToolOutput(payload, site_id=site_id)

    raw_verify_pid = arguments.get("verify_plan_id")
    verify_plan_id = ""
    if raw_verify_pid is not None:
        if not isinstance(raw_verify_pid, str) or not REVIEW_PLAN_RE.fullmatch(raw_verify_pid.strip().lower()):
            payload = dict(error_payload("InvalidToolArguments"))
            payload["hint"] = "verify_plan_id måste vara ett giltigt wr-plan-id (wr-xxxxxxxxxxxx)."
            return ToolOutput(payload, site_id=site_id)
        verify_plan_id = raw_verify_pid.strip().lower()

    raw_verify_target = arguments.get("verify_target", "auto")
    if not isinstance(raw_verify_target, str) or raw_verify_target.strip().lower() not in {
        "auto",
        "staging",
        "production",
    }:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id=site_id)
    verify_target = raw_verify_target.strip().lower()

    res = tools.service.staging_status(
        site_id,
        actor=ctx.actor,
        component_kind=clean_kind,
        component_slug=clean_slug,
    )
    if not res.ok:
        return ToolOutput(safe_failure(res), site_id=site_id)

    raw = dict(res.data or {})
    site_obj = tools._site_model(site_id)
    stg_id = short_text(raw.get("staging_site_id"), 64)
    stg_obj = tools._site_model(stg_id) if stg_id else site_obj

    safety_view: dict[str, Any] | None = None
    raw_safety = raw.get("staging_safety")
    if isinstance(raw_safety, dict):
        gw = raw_safety.get("payment_gateways_safe")
        gw_view: dict[str, Any] | None = None
        if isinstance(gw, dict):
            unsafe = [
                short_text(item, 48)
                for item in (gw.get("unsafe_gateways") or [])[:20]
                if isinstance(item, str) and item.strip()
            ]
            gw_view = {"safe": bool(gw.get("safe")), "unsafe_gateways": unsafe}
        sync_raw = raw_safety.get("sync_metadata")
        sync_view: dict[str, Any] | None = None
        if isinstance(sync_raw, dict):
            sync_view = {
                "synced_at": short_text(sync_raw.get("synced_at"), 40),
                "source_host": tools._scrub_bounded(stg_obj, sync_raw.get("source_host") or "", max_len=120),
                "sync_version": short_text(sync_raw.get("sync_version"), 24),
            }
        reasons = [
            short_text(item, 64)
            for item in (raw_safety.get("blocking_reasons") or [])[:15]
            if isinstance(item, str) and item.strip()
        ]
        raw_bp = raw_safety.get("blog_public")
        if isinstance(raw_bp, bool):
            blog_public_val: int | None = int(raw_bp)
        elif isinstance(raw_bp, int):
            blog_public_val = raw_bp
        elif isinstance(raw_bp, str) and raw_bp.strip() in {"0", "1"}:
            blog_public_val = int(raw_bp.strip())
        else:
            blog_public_val = None
        safety_view = {
            "ok": bool(raw_safety.get("ok")),
            "safe_for_staging_deploy": bool(raw_safety.get("safe_for_staging_deploy")),
            "wp_environment_type": short_text(raw_safety.get("wp_environment_type"), 32),
            "bridge_env": short_text(raw_safety.get("bridge_env"), 32),
            "is_staging": bool(raw_safety.get("is_staging")),
            "blog_public": blog_public_val,
            "noindex_ok": bool(raw_safety.get("noindex_ok")),
            "mail_sink_active": bool(raw_safety.get("mail_sink_active")),
            "payment_gateways_safe": gw_view,
            "webhooks_paused": bool(raw_safety.get("webhooks_paused")),
            "active_webhooks_count": int(raw_safety.get("active_webhooks_count") or 0)
            if isinstance(raw_safety.get("active_webhooks_count"), int)
            else 0,
            "staging_guard_active": bool(raw_safety.get("staging_guard_active")),
            "sync_metadata": sync_view,
            "home_host": tools._scrub_bounded(stg_obj, raw_safety.get("home_host") or "", max_len=120),
            "blocking_reasons": reasons,
        }
        if raw_safety.get("error"):
            safety_view["error"] = tools._scrub_bounded(stg_obj, raw_safety.get("error") or "", max_len=160)

    parity_view: dict[str, Any] | None = None
    raw_parity = raw.get("parity")
    if isinstance(raw_parity, dict):
        parity_view = {
            "kind": short_text(raw_parity.get("kind"), 24),
            "slug": short_text(raw_parity.get("slug"), 80),
            "in_sync": raw_parity.get("in_sync") if isinstance(raw_parity.get("in_sync"), bool) else None,
            "prod_count": int(raw_parity.get("prod_count") or 0)
            if isinstance(raw_parity.get("prod_count"), int)
            else 0,
            "staging_count": int(raw_parity.get("staging_count") or 0)
            if isinstance(raw_parity.get("staging_count"), int)
            else 0,
            "only_in_production": [
                tools._scrub_bounded(site_obj, str(p), max_len=120)
                for p in (raw_parity.get("only_in_production") or [])[:20]
            ],
            "only_in_staging": [
                tools._scrub_bounded(stg_obj, str(p), max_len=120)
                for p in (raw_parity.get("only_in_staging") or [])[:20]
            ],
            "changed_files": [
                tools._scrub_bounded(site_obj, str(p), max_len=120)
                for p in (raw_parity.get("changed_files") or [])[:20]
            ],
            "truncated": bool(raw_parity.get("truncated")),
        }
        if raw_parity.get("error"):
            parity_view["error"] = tools._scrub_bounded(site_obj, raw_parity.get("error") or "", max_len=160)

    pending_review = [
        _compact_staging_plan(tools, site_obj, row, site_id)
        for row in (raw.get("pending_staging_review") or [])[:10]
        if isinstance(row, dict)
    ]
    ready_promote = [
        _compact_staging_plan(tools, site_obj, row, site_id)
        for row in (raw.get("ready_for_promotion") or [])[:10]
        if isinstance(row, dict)
    ]
    recent_deployed = [
        _compact_staging_plan(tools, site_obj, row, site_id)
        for row in (raw.get("recent_deployed") or [])[:5]
        if isinstance(row, dict)
    ]

    deployment_verification: dict[str, Any] | None = None
    verify_live_calls = False
    if verify_plan_id:
        ver_res = tools.service.verify_deployment(
            site_id,
            verify_plan_id,
            target=verify_target,
            actor=ctx.actor,
            allow_cache_flush=False,
        )
        v_raw = dict(ver_res.data or {})
        verify_live_calls = bool(v_raw.get("live_calls"))
        if v_raw.get("error_class"):
            deployment_verification = {
                "ok": False,
                "error_class": short_text(v_raw.get("error_class"), 48),
                "message": tools._scrub_bounded(site_obj, ver_res.message or "", max_len=180),
                "plan_id": verify_plan_id,
            }
        else:
            tgt_obj = tools._site_model(str(v_raw.get("target_site_id") or "")) or site_obj
            deployment_verification = {
                "ok": bool(v_raw.get("ok")),
                "verdict": short_text(v_raw.get("verdict"), 16),
                "target": short_text(v_raw.get("target"), 24),
                "target_site_id": short_text(v_raw.get("target_site_id"), 64),
                "plan_id": verify_plan_id,
                "bridge_ok": v_raw.get("bridge_ok"),
                "wp_version": short_text(v_raw.get("wp_version"), 24),
                "woo_version": short_text(v_raw.get("woo_version"), 24),
                "php_version": short_text(v_raw.get("php_version"), 24),
                "canary_paths": [
                    short_text(p, 80) for p in (v_raw.get("canary_paths") or [])[:10] if p
                ],
                "canary_passed": int(v_raw.get("canary_passed") or 0),
                "canary_total": int(v_raw.get("canary_total") or 0),
                "canary_failures": [
                    short_text(x, 64) for x in (v_raw.get("canary_failures") or [])[:6] if x
                ],
                "cache_flush_recommended": bool(v_raw.get("cache_flush_recommended")),
                "page_status": short_text(v_raw.get("page_status"), 24),
                "page_http_status": v_raw.get("page_http_status"),
                "page_check_status": short_text(v_raw.get("page_check_status"), 32),
                "change_id": short_text(v_raw.get("change_id"), 32),
                "snapshot_recorded": bool(v_raw.get("snapshot_recorded")),
                "warnings": [
                    tools._scrub_bounded(tgt_obj, str(w), max_len=140)
                    for w in (v_raw.get("warnings") or [])[:5]
                ],
                "issues": [
                    tools._scrub_bounded(tgt_obj, str(i), max_len=140)
                    for i in (v_raw.get("issues") or [])[:5]
                ],
                "verified_at": short_text(v_raw.get("verified_at"), 40),
            }
    raw_gates = raw.get("gates") if isinstance(raw.get("gates"), dict) else {}
    gates_view = {
        "mock_mode": bool(raw_gates.get("mock_mode")),
        "staging_first_required": bool(raw_gates.get("staging_first_required")),
        "staging_deploy_enabled": bool(raw_gates.get("staging_deploy_enabled")),
        "staging_safety_required": bool(raw_gates.get("staging_safety_required")),
        "live_deploy_enabled": bool(raw_gates.get("live_deploy_enabled")),
        "allow_prod_page_publish": bool(raw_gates.get("allow_prod_page_publish")),
        "deploy_kill_active": bool(raw_gates.get("deploy_kill_active")),
    }

    out_payload: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "site_id": site_id,
        "environment": short_text(raw.get("environment"), 24),
        "paired": bool(raw.get("paired")),
        "production_site_id": short_text(raw.get("production_site_id"), 64),
        "production_url": tools._scrub_bounded(site_obj, raw.get("production_url") or "", max_len=160),
        "staging_site_id": stg_id,
        "staging_url": tools._scrub_bounded(stg_obj, raw.get("staging_url") or "", max_len=160),
        "staging_bridge_configured": bool(raw.get("staging_bridge_configured")),
        "prod_bridge_configured": bool(raw.get("prod_bridge_configured")),
        "staging_mirror_state": short_text(raw.get("staging_mirror_state"), 24),
        "unprovisioned_reason": short_text(raw.get("unprovisioned_reason"), 120),
        "provenance": short_text(raw.get("provenance"), 24),
        "staging_safety": safety_view,
        "safety_error": short_text(raw.get("safety_error"), 64),
        "parity": parity_view,
        "pending_staging_review": pending_review,
        "ready_for_promotion": ready_promote,
        "recent_deployed": recent_deployed,
        "deployment_verification": deployment_verification,
        "gates": gates_view,
        "dashboard_path": f"/wp/{site_id}",
        "live_calls": bool(raw.get("live_calls")) or verify_live_calls,
    }
    if str(raw.get("staging_mirror_state") or "").strip().lower() == "unprovisioned":
        alts = list_provisioned_staging_sites(
            exclude_site_ids={site_id, stg_id},
            registry_path=getattr(tools.service, "registry_path", None),
            data_dir=getattr(tools.service, "data_dir", None),
        )
        if alts:
            out_payload["available_staging_sites"] = alts
            out_payload["alternative_staging_hint_sv"] = format_provisioned_staging_alternatives_sv(alts)

    return ToolOutput(out_payload, site_id=site_id)


def staging_push_readiness(
    service: Any,
    site_obj: Any,
    *,
    site_lookup: Any = None,
) -> dict[str, Any]:
    """Return zero-network staging push readiness truth for ``site_obj``."""
    from ecom_ops.integrations.wp.bridge_client import (
        bridge_client_for_site,
        bridge_enabled,
        bridge_secret_env_name,
    )
    from ecom_ops.runtime_env import staging_deploy_enabled
    from ecom_ops.wp_ops.config import is_mock_mode
    from ecom_ops.wp_ops.registry import load_sites, site_by_id

    if site_obj is None:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": staging_deploy_enabled(),
            "staging_mirror_state": "unknown",
            "staging_site_id": "",
            "staging_url": "",
            "missing_reason": "unknown_site",
        }
    mock_mode = is_mock_mode()
    env = str(getattr(site_obj, "environment", "") or "").strip().lower()
    stg_obj: Any = None
    if env == "staging":
        stg_obj = site_obj
    elif env == "production" and getattr(site_obj, "staging_site_id", ""):
        stg_id_ref = str(site_obj.staging_site_id)
        if callable(site_lookup):
            try:
                cand = site_lookup(stg_id_ref)
                if cand is not None and str(getattr(cand, "environment", "") or "").strip().lower() == "staging":
                    stg_obj = cand
            except Exception:
                stg_obj = None
        if stg_obj is None:
            try:
                sites = load_sites(
                    getattr(service, "registry_path", None),
                    data_dir=getattr(service, "data_dir", None),
                )
                cand = site_by_id(sites, stg_id_ref)
                if cand is not None and str(cand.environment or "").strip().lower() == "staging":
                    stg_obj = cand
            except Exception:
                stg_obj = None

    stg_id = stg_obj.id if stg_obj is not None else ""
    stg_url = str(stg_obj.canonical_url or "") if stg_obj is not None else ""
    deploy_flag = True if mock_mode else staging_deploy_enabled()

    if mock_mode:
        paired = stg_obj is not None
        return {
            "staging_ready": paired,
            "staging_deploy_enabled": True,
            "staging_mirror_state": "mock" if paired else "unpaired",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": "" if paired else "unpaired",
        }

    if stg_obj is None:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": deploy_flag,
            "staging_mirror_state": "unpaired",
            "staging_site_id": "",
            "staging_url": "",
            "missing_reason": "unpaired",
        }

    if not bridge_enabled():
        return {
            "staging_ready": False,
            "staging_deploy_enabled": deploy_flag,
            "staging_mirror_state": "unprovisioned",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": "bridge_disabled",
        }

    stg_bc = bridge_client_for_site(stg_obj)
    if stg_bc is None:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": deploy_flag,
            "staging_mirror_state": "unprovisioned",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": f"missing_staging_bridge_secret:{bridge_secret_env_name(stg_obj.id)}",
        }

    if not deploy_flag:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": False,
            "staging_mirror_state": "configured",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": "staging_deploy_disabled",
        }

    return {
        "staging_ready": True,
        "staging_deploy_enabled": True,
        "staging_mirror_state": "configured",
        "staging_site_id": stg_id,
        "staging_url": stg_url,
        "missing_reason": "",
    }


def list_provisioned_staging_sites(
    *,
    exclude_site_ids: Iterable[str] = (),
    registry_path: Path | None = None,
    data_dir: Path | None = None,
    limit: int = 5,
) -> list[dict[str, str]]:
    """Return active provisioned staging sites from registry/env without network calls."""
    from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site, bridge_enabled
    from ecom_ops.wp_ops.config import is_mock_mode
    from ecom_ops.wp_ops.registry import load_sites

    if limit <= 0:
        return []
    mock_mode = is_mock_mode()
    if not mock_mode and not bridge_enabled():
        return []

    excluded = {str(item or "").strip().lower() for item in exclude_site_ids if str(item or "").strip()}
    try:
        sites = load_sites(path=registry_path, data_dir=data_dir, apply_overlay=False)
    except Exception:
        return []

    out: list[dict[str, str]] = []
    for site in sorted(sites, key=lambda item: str(getattr(item, "id", "") or "")):
        if str(getattr(site, "environment", "") or "").strip().lower() != "staging":
            continue
        sid = str(getattr(site, "id", "") or "").strip()
        if not sid or sid.lower() in excluded:
            continue
        if not mock_mode and bridge_client_for_site(site) is None:
            continue
        out.append(
            {
                "site_id": sid,
                "canonical_url": str(getattr(site, "canonical_url", "") or "").strip(),
                "display_name": str(getattr(site, "display_name", "") or sid).strip(),
                "market": str(getattr(site, "market", "") or "").strip(),
            }
        )
        if len(out) >= limit:
            break
    return out


def format_provisioned_staging_alternatives_sv(alternatives: Sequence[Mapping[str, Any]]) -> str:
    """Format provisioned alternative staging sites into a concise Swedish hint without switching sites."""
    items: list[str] = []
    for row in alternatives:
        if not isinstance(row, Mapping):
            continue
        sid = str(row.get("site_id") or "").strip()
        if not sid:
            continue
        url = str(row.get("canonical_url") or "").strip()
        items.append(f"`{sid}` ({url})" if url else f"`{sid}`")
    if not items:
        return ""
    if len(items) == 1:
        return (
            f"Tips: en annan aktiv staging-sajt finns redo: {items[0]}. "
            "Menade du den? Skriv rätt domän/sajt-ID (eller /reset för att byta sajt)."
        )
    return (
        f"Tips: andra aktiva staging-sajter som är redo: {', '.join(items)}. "
        "Menade du någon av dem? Skriv rätt domän/sajt-ID (eller /reset för att byta sajt)."
    )


def append_unprovisioned_staging_hint_sv(
    text: str,
    *,
    site_id: str,
    registry_path: Path | None = None,
    data_dir: Path | None = None,
    site_obj: Any = None,
    service: Any = None,
) -> str:
    """Append an idempotent Swedish staging-alternative hint when ``site_id`` is unprovisioned."""
    from ecom_ops.wp_ops.registry import load_sites, site_by_id

    clean_site_id = str(site_id or "").strip()
    if not clean_site_id:
        return text

    target_site = site_obj
    if target_site is None:
        try:
            sites = load_sites(path=registry_path, data_dir=data_dir, apply_overlay=False)
            target_site = site_by_id(sites, clean_site_id)
        except Exception:
            target_site = None
    if target_site is None:
        return text

    readiness = staging_push_readiness(service, target_site)
    if str(readiness.get("staging_mirror_state") or "").strip().lower() != "unprovisioned":
        return text

    alts = list_provisioned_staging_sites(
        exclude_site_ids={clean_site_id, str(readiness.get("staging_site_id") or "")},
        registry_path=registry_path,
        data_dir=data_dir,
    )
    if not alts:
        return text

    lower_text = (text or "").lower()
    for alt in alts:
        alt_id = str(alt.get("site_id") or "").strip().lower()
        alt_host = (urlparse(str(alt.get("canonical_url") or "")).hostname or "").strip().lower()
        if (alt_id and alt_id in lower_text) or (alt_host and alt_host in lower_text):
            return text

    hint = format_provisioned_staging_alternatives_sv(alts)
    if not hint:
        return text
    stripped = (text or "").rstrip()
    return f"{stripped}\n\n{hint}" if stripped else hint


__all__ = [
    "append_unprovisioned_staging_hint_sv",
    "format_provisioned_staging_alternatives_sv",
    "handle_bridge_health",
    "handle_change_history",
    "handle_list_translations",
    "handle_staging_status",
    "list_provisioned_staging_sites",
    "staging_push_readiness",
]
