"""Sandbox-only workspace product edit and page draft handlers."""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.wp_ops.file_policy import is_safe_pure_css_file
from ecom_ops.wp_ops.html_sanitize import UNSAFE_PRODUCT_HTML_RE, sanitize_page_draft_html
from ecom_ops.wp_ops.review_workspace import ReviewError
from ecom_ops.wp_ops.tools.bridge import staging_push_readiness
from ecom_ops.wp_ops.tools.registry import register_tool
from ecom_ops.wp_ops.tools.types import (
    FILE_PATH_RE,
    FILE_SHA_RE,
    PAGE_DRAFT_FILE,
    PAGE_DRAFT_MAX_CSS_BYTES,
    PAGE_DRAFT_MAX_HTML_BYTES,
    PAGE_DRAFT_TYPES,
    PAGE_SLUG_RE,
    PRODUCT_EDIT_LIMITS,
    PRODUCT_EDITS_FILE,
    ToolContext,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.validation import error_payload, short_text
from ecom_ops.wp_ops.tools.workspace_io import (
    read_workspace_json,
    upsert_workspace_json,
)


def _product_edit_outcome(data: dict[str, Any], _reads: int | None) -> str:
    fields = data.get("updated_fields")
    if isinstance(fields, list):
        return f"produktändring sparad ({len(fields)} fält)"
    return "produktändring sparad"


def _page_draft_outcome(data: dict[str, Any], _reads: int | None) -> str:
    draft = data.get("page_draft")
    slug = short_text(draft.get("slug"), 40) if isinstance(draft, dict) else ""
    return f"sidutkast /{slug}/ sparat" if slug else "sidutkast sparat"


@register_tool(
    name="wp_workspace_product_edit",
    group="workspace",
    label="Redigera produkt i sandlåda",
    short_label="Produktändring (sandbox)",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "product_path": {"type": "string", "description": "Publik produktsökväg (t.ex. '/produkt/carplay-adapter/')."},
            "product_id": {"type": ["integer", "string"], "description": "Valfritt WooCommerce produkt-ID (positivt heltal)."},
            "expected_sku": {"type": "string", "description": "Bindande SKU-krav: stoppar skrivning om målproduktens SKU avviker (max 64 tecken)."},
            "expected_name": {"type": "string", "description": "Bindande namnkrav: stoppar skrivning om målproduktens nuvarande namn avviker (max 200 tecken)."},
            "expected_slug": {"type": "string", "description": "Bindande slug-krav: stoppar skrivning om målproduktens nuvarande slug avviker (max 120 tecken)."},
            "title": {"type": "string", "description": "Ny produkttitel (Produktdata i WooCommerce, max 200 tecken)."},
            "short_description": {"type": "string", "description": "Ny kort beskrivning/HTML (Produktdata i WooCommerce, max 2000 tecken)."},
            "description": {"type": "string", "description": "Ny fullständig produktbeskrivning/HTML (Produktdata i WooCommerce, max 8000 tecken)."},
            "display_price_text": {
                "type": "string",
                "description": (
                    "Endast visuellt visningspris i förhandsvisning (max 64 tecken). "
                    "Ändrar ALDRIG WooCommerce regular_price — kräver woocommerce_get_price_html-hook via wp_workspace_hook_extension för deploy."
                ),
            },
            "price": {
                "type": "string",
                "description": (
                    "Äldre alias för visuellt visningspris i sandbox-förhandsvisning (max 64 tecken). "
                    "Ändrar ALDRIG WooCommerce regular_price vid deploy; använd regular_price/sale_price för verklig prisändring."
                ),
            },
            "regular_price": {
                "type": "string",
                "description": "KOMMERSIELL PRISÄNDRING: Nytt verkligt ordinarie pris i WooCommerce (max 64 tecken).",
            },
            "sale_price": {
                "type": "string",
                "description": "KOMMERSIELL KAMPANJPRISÄNDRING: Nytt verkligt kampanjpris i WooCommerce (max 64 tecken).",
            },
            "stock_quantity": {
                "type": ["integer", "string"],
                "description": "KOMMERSIELL LAGERÄNDRING: Nytt lagersaldo som icke-negativt heltal (0–999999).",
            },
            "allow_zero_price": {
                "type": "boolean",
                "description": "Uttrycklig flagga som krävs för att spara pris 0 på ordinarie pris eller kampanjpris.",
            },
            "confirm_large_price_change": {
                "type": "boolean",
                "description": "Uttrycklig bekräftelse vid mycket stor prisförändring (>=40 % sänkning eller >=100 % höjning).",
            },
            "button_text": {
                "type": "string",
                "description": (
                    "Design-/UI-overlay för köpknappstext i förhandsvisning (max 120 tecken). "
                    "Kräver deploybar hook/mall (t.ex. wp_workspace_hook_extension preset='product_button_text') före staging/prod."
                ),
            },
            "badge_text": {
                "type": "string",
                "description": (
                    "Design-/UI-overlay för badge-/etikettext i förhandsvisning (max 120 tecken). "
                    "Kräver deploybar hook/mall (t.ex. wp_workspace_hook_extension preset='product_badge') före staging/prod."
                ),
            },
            "replacements": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "description": "Lista med 1–20 exakta textbyten (old_text -> new_text) på produktsidan.",
                "items": {
                    "type": "object",
                    "properties": {
                        "old_text": {"type": "string", "description": "Befintlig text att ersätta (max 500 tecken)."},
                        "new_text": {"type": "string", "description": "Ny ersättningstext (max 500 tecken)."},
                    },
                    "required": ["old_text", "new_text"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["plan_id", "product_path"],
        "additionalProperties": False,
    },
    outcome=_product_edit_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_product_edit(
    tools: Any,
    ctx: ToolContext,
    arguments: dict[str, Any],
    *,
    ops: Any,
) -> ToolOutput:
    from ecom_ops.integrations.wp_live_preview import validate_preview_path

    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    try:
        actor_obj = resolve_actor(ctx.actor)
        require_permission(actor_obj, Permission.WP_OPS_OPERATE)
    except AccessDenied:
        denied = error_payload("AccessDenied")
        denied["status"] = "denied"
        return ToolOutput(denied, site_id)

    raw_path = arguments.get("product_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange en giltig product_path (t.ex. '/produkt/slug/')."
        return ToolOutput(err, site_id)
    try:
        clean_product_path = validate_preview_path(raw_path)
    except ReviewError as exc:
        return ToolOutput(error_payload(exc.error_class), site_id)

    product_id: int | None = None
    if "product_id" in arguments:
        product_id = tools._parse_product_id(arguments.get("product_id"))
        if product_id is None:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    from ecom_ops.wp_ops.commercial_validation import (
        CommercialValidationError,
        parse_commercial_price,
        parse_stock_quantity,
        validate_price_pair,
    )

    site_model_pre = tools._site_model(site_id)
    market_cur = {"no": "NOK", "se": "SEK", "dk": "DKK", "fi": "EUR"}.get(
        str(site_model_pre.resolved_market() if site_model_pre is not None else "").lower(),
        "",
    )
    allow_zero_price = bool(arguments.get("allow_zero_price", False))
    confirm_large_price = bool(arguments.get("confirm_large_price_change", False))

    identity_hints: dict[str, str] = {}
    for id_key, max_id_len in (("expected_sku", 64), ("expected_name", 200), ("expected_slug", 120)):
        if id_key in arguments and arguments[id_key] is not None:
            raw_id_val = arguments[id_key]
            if not isinstance(raw_id_val, str) or "\x00" in raw_id_val or len(raw_id_val) > max_id_len:
                return ToolOutput(error_payload("InvalidToolArguments"), site_id)
            clean_id_val = raw_id_val.strip()
            if clean_id_val:
                identity_hints[id_key] = clean_id_val

    updates: dict[str, Any] = {}
    for field_name, max_len in PRODUCT_EDIT_LIMITS.items():
        if field_name not in arguments:
            continue
        val = arguments[field_name]
        if not isinstance(val, str):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if "\x00" in val or len(val) > max_len:
            err = error_payload("InvalidToolArguments")
            err["hint"] = f"Fältet '{field_name}' överskrider maxlängden ({max_len} tecken) eller innehåller ogiltiga byte."
            return ToolOutput(err, site_id)
        try:
            val.encode("utf-8")
        except UnicodeEncodeError:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if UNSAFE_PRODUCT_HTML_RE.search(val):
            err = error_payload("InvalidToolArguments")
            err["hint"] = f"Fältet '{field_name}' får inte innehålla <script>, <iframe> eller inline event-handlers."
            return ToolOutput(err, site_id)
        updates[field_name] = val

    try:
        reg_dec = None
        sale_dec = None
        if "regular_price" in updates:
            reg_dec, updates["regular_price"] = parse_commercial_price(
                updates["regular_price"],
                field_name="regular_price",
                currency=market_cur,
                allow_empty=False,
                allow_zero=allow_zero_price,
            )
        if "sale_price" in updates:
            sale_dec, updates["sale_price"] = parse_commercial_price(
                updates["sale_price"],
                field_name="sale_price",
                currency=market_cur,
                allow_empty=True,
                allow_zero=allow_zero_price,
            )
        validate_price_pair(reg_dec, sale_dec)
        if "stock_quantity" in arguments:
            updates["stock_quantity"] = parse_stock_quantity(arguments["stock_quantity"])
    except CommercialValidationError as exc:
        err = error_payload(exc.error_class)
        err["hint"] = exc.message
        if exc.field:
            err["field"] = exc.field
        return ToolOutput(err, site_id)

    if "replacements" in arguments:
        raw_reps = arguments["replacements"]
        if not isinstance(raw_reps, list) or not raw_reps or len(raw_reps) > 20:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        clean_replacements: list[dict[str, str]] = []
        for item in raw_reps:
            if (
                not isinstance(item, dict)
                or set(item) != {"old_text", "new_text"}
                or not isinstance(item.get("old_text"), str)
                or not isinstance(item.get("new_text"), str)
            ):
                return ToolOutput(error_payload("InvalidToolArguments"), site_id)
            old_t = item["old_text"]
            new_t = item["new_text"]
            if not old_t or len(old_t) > 500 or len(new_t) > 500 or "\x00" in old_t or "\x00" in new_t:
                return ToolOutput(error_payload("InvalidToolArguments"), site_id)
            try:
                old_t.encode("utf-8")
                new_t.encode("utf-8")
            except UnicodeEncodeError:
                return ToolOutput(error_payload("InvalidToolArguments"), site_id)
            if UNSAFE_PRODUCT_HTML_RE.search(new_t):
                err = error_payload("InvalidToolArguments")
                err["hint"] = "replacements.new_text får inte innehålla <script>, <iframe> eller inline event-handlers."
                return ToolOutput(err, site_id)
            clean_replacements.append({"old_text": old_t, "new_text": new_t})
        updates["replacements"] = clean_replacements

    if not updates:
        err = error_payload("InvalidToolArguments")
        err["hint"] = (
            "Ange minst ett ändringsfält (title, short_description, description, regular_price, "
            "sale_price, stock_quantity, display_price_text, price, button_text, badge_text eller replacements)."
        )
        return ToolOutput(err, site_id)

    file_exists, existing_raw, existing_data, read_err = read_workspace_json(
        ops, tools.service.data_dir, site_id, plan_id, PRODUCT_EDITS_FILE, actor=ctx.actor
    )
    if read_err is not None:
        return tools._file_result(read_err, site_id)

    existing_path = existing_data.get("product_path") if file_exists and isinstance(existing_data, dict) else None
    if existing_path and existing_path != clean_product_path:
        err = error_payload("InvalidToolArguments")
        err["hint"] = (
            f"Arbetsytan {plan_id} innehåller redan ändringar för {existing_path}. "
            "Skriv inte över den med en annan produkt: öppna en ny arbetsyta per produkt "
            "med wp_open_review_workspace(variant_group=...) eller wp_workspace_fork."
        )
        err["recovery_tool"] = "wp_open_review_workspace"
        return ToolOutput(err, site_id)

    if file_exists and existing_data.get("product_path") == clean_product_path:
        merged: dict[str, Any] = dict(existing_data)
        merged["schema_version"] = 1
        merged["product_path"] = clean_product_path
    else:
        merged = {
            "schema_version": 1,
            "product_path": clean_product_path,
        }

    if product_id is not None:
        merged["product_id"] = product_id
    for id_key, id_val in identity_hints.items():
        merged[id_key] = id_val
    if allow_zero_price:
        merged["allow_zero_price"] = True
    if confirm_large_price:
        merged["confirm_large_price_change"] = True

    for field_name, val in updates.items():
        if field_name == "replacements":
            prev_reps = merged.get("replacements") if isinstance(merged.get("replacements"), list) else []
            by_old: dict[str, str] = {}
            order: list[str] = []
            for entry in prev_reps:
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("old_text"), str)
                    and isinstance(entry.get("new_text"), str)
                ):
                    if entry["old_text"] not in by_old:
                        order.append(entry["old_text"])
                    by_old[entry["old_text"]] = entry["new_text"]
            for entry in val:
                if entry["old_text"] not in by_old:
                    order.append(entry["old_text"])
                by_old[entry["old_text"]] = entry["new_text"]
            merged["replacements"] = [{"old_text": old_k, "new_text": by_old[old_k]} for old_k in order[:20]]
        else:
            merged[field_name] = val

    new_json = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    write_res = upsert_workspace_json(
        ops,
        tools.service.data_dir,
        site_id,
        plan_id,
        PRODUCT_EDITS_FILE,
        new_json,
        actor=ctx.actor,
        existing_state=(file_exists, existing_raw),
    )

    if not write_res.ok:
        return tools._file_result(write_res, site_id)

    wdata = dict(write_res.data or {})
    updated_fields = sorted(updates.keys())
    from ecom_ops.wp_ops.woo_dev_engine import classify_product_edit_layers

    edit_layers = classify_product_edit_layers(merged)
    preview_only_fields = list(edit_layers["display_price_only"]) + list(edit_layers["design_preview_only"])
    deploy_coverage_warning = (
        f"OBS: Fälten {', '.join(preview_only_fields)} är enbart visuella förhandsgranskningsfält i product_edits.json "
        "och deployas INTE automatiskt till WooCommerce REST. Lägg till motsvarande kod i arbetsytan med "
        "wp_workspace_hook_extension och verifiera med wp_verify_deploy_coverage före staging."
        if preview_only_fields
        else ""
    )
    commercial_price_warning = (
        f"💰 KOMMERSIELL PRISÄNDRING: {', '.join(edit_layers['commercial_price'])} kommer att ändra riktigt WooCommerce-pris vid deploy."
        if edit_layers["commercial_price_change"]
        else ""
    )
    site_model = tools._site_model(site_id)
    readiness = staging_push_readiness(
        tools.service,
        site_model,
        site_lookup=getattr(tools, "_site_model", None),
    )
    staging_step_note = (
        f"och kör därefter wp_workspace_run_checks(site_id='{site_id}', plan_id='{plan_id}') "
        "för att verifiera inför staging."
        if readiness.get("staging_ready")
        else (
            f"och kör därefter wp_workspace_run_checks(site_id='{site_id}', plan_id='{plan_id}') "
            f"för sandlådeverifiering (staging-kopian är ej aktiverad/provisionerad ännu: "
            f"{readiness.get('missing_reason') or readiness.get('staging_mirror_state')}; "
            "påstå inte att 'Skicka till staging' är tillgänglig)."
        )
    )
    out_payload: dict[str, Any] = {
        "ok": True,
        "status": wdata.get("status") or "validated",
        "plan_id": plan_id,
        "site_id": site_id,
        "path": PRODUCT_EDITS_FILE,
        "product_path": clean_product_path,
        "product_id": merged.get("product_id"),
        "updated_fields": updated_fields,
        "edit_layers": edit_layers,
        "commercial_price_change": bool(edit_layers["commercial_price_change"]),
        "preview_only_fields": preview_only_fields,
        "work_sha256": wdata.get("work_sha256"),
        "base_sha256": wdata.get("base_sha256"),
        "risk": wdata.get("risk"),
        "staging_ready": bool(readiness.get("staging_ready")),
        "staging_deploy_enabled": bool(readiness.get("staging_deploy_enabled")),
        "staging_mirror_state": str(readiness.get("staging_mirror_state") or ""),
        "review_path": f"/wp/{site_id}/reviews/{plan_id}",
        "login_required": True,
        "executed": False,
        "live_calls": False,
        "hint": (
            f"Produktändringen är sparad i sandlådan ({plan_id}) utan skrivning till live WooCommerce. "
            f"Kör wp_preview_page(site_id='{site_id}', plan_id='{plan_id}', path='{clean_product_path}', focus_text=...) "
            "för att ta skärmdumpar och skapa klickbar sandbox-URL (preview_url), "
            f"{staging_step_note}"
            + (f" {deploy_coverage_warning}" if deploy_coverage_warning else "")
            + (f" {commercial_price_warning}" if commercial_price_warning else "")
        ),
    }
    if deploy_coverage_warning:
        out_payload["deploy_coverage_warning"] = deploy_coverage_warning
    if commercial_price_warning:
        out_payload["commercial_price_warning"] = commercial_price_warning
    return ToolOutput(out_payload, site_id=site_id)


@register_tool(
    name="wp_workspace_page_draft",
    group="workspace",
    label="Skapa sidutkast i sandlåda",
    short_label="Sidutkast (sandbox)",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "slug": {"type": "string", "description": "URL-slug för sidutkastet (a-z, 0-9, -, _, max 80 tecken)."},
            "title": {"type": "string", "description": "Sidtitel (icke-tom, max 200 tecken)."},
            "page_type": {
                "type": "string",
                "enum": ["thankyou", "landing", "campaign", "comparison", "upsell", "faq", "custom"],
                "description": "Sidmallstyp: 'thankyou', 'landing', 'campaign', 'comparison', 'upsell', 'faq' eller 'custom'.",
            },
            "body_html": {"type": "string", "description": "Sidinnehåll i säker HTML utan script/iframe (max 48 KiB)."},
            "page_css": {"type": "string", "description": "Valfri ren CSS för sidan (max 24 KiB, utan @import/script)."},
            "shell_path": {"type": "string", "description": "Publik sidväg för skalrendering (t.ex. '/', aldrig /checkout eller /cart)."},
            "template_file": {"type": "string", "description": "Valfri relativ mallfilsökväg i temat."},
            "focus_selector": {"type": "string", "description": "Valfri CSS-selektor att fokusera vid skärmdump/inspektion."},
            "synthetic_context": {"type": "object", "description": "Valfri syntetisk noll-PII exempeldata (aldrig riktig kunddata)."},
            "target_mode": {
                "type": "string",
                "enum": ["create_new", "update_existing", "review_copy"],
                "description": (
                    "Målläge vid deploy: 'create_new' (standard, nekar slug-kollision mot befintlig publicerad sida), "
                    "'update_existing' (uppdaterar angivet target_page_id/befintlig sida med bevarad status/CSS) "
                    "eller 'review_copy' (skapar separat icke-krockande utkastkopia utan att röra publicerad live-sida)."
                ),
            },
            "target_page_id": {
                "type": ["integer", "string"],
                "description": "Befintligt WordPress-sid-ID vid target_mode='update_existing'.",
            },
            "expected_before_sha256": {
                "type": "string",
                "description": "Valfri låst 64-teckens SHA-256-hash för målsidans innehåll före uppdatering (driftlås).",
            },
            "preserve_existing_meta": {
                "type": "boolean",
                "description": "Bevara befintlig sid-CSS och sidmall vid uppdatering när fälten lämnas tomma (standard true).",
            },
            "clear_page_css": {
                "type": "boolean",
                "description": "Rensa befintlig _azom_page_css explicit vid uppdatering (standard false).",
            },
            "clear_page_template": {
                "type": "boolean",
                "description": "Rensa befintlig _wp_page_template explicit vid uppdatering (standard false).",
            },
            "allow_status_downgrade": {
                "type": "boolean",
                "description": "Tillåt uttrycklig nedgradering från publish till draft vid uppdatering (standard false).",
            },
            "design_reference_only": {
                "type": "boolean",
                "description": "Om true sparas sidutkastet endast som visuell designreferens i artifacts/design_reference.json och inkluderas aldrig i staging/prod-deploy.",
            },
        },
        "required": ["plan_id", "slug", "title", "body_html"],
        "additionalProperties": False,
    },
    outcome=_page_draft_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_page_draft(
    tools: Any,
    ctx: ToolContext,
    arguments: dict[str, Any],
    *,
    ops: Any,
) -> ToolOutput:
    from ecom_ops.integrations.wp_live_preview import (
        _STATIC_ASSET_HOSTS,
        _allowed_site_hosts,
        validate_focus_options,
        validate_preview_path,
    )

    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    try:
        actor_obj = resolve_actor(ctx.actor)
        require_permission(actor_obj, Permission.WP_OPS_OPERATE)
    except AccessDenied:
        denied = error_payload("AccessDenied")
        denied["status"] = "denied"
        return ToolOutput(denied, site_id)

    raw_slug = arguments.get("slug")
    raw_title = arguments.get("title")
    raw_body = arguments.get("body_html")
    raw_type = arguments.get("page_type", "custom")
    if isinstance(raw_type, str):
        norm_type = raw_type.strip().lower().replace("-", "_").replace(" ", "_")
        _type_synonyms = {
            "thank_you": "thankyou",
            "order_received": "thankyou",
            "order_confirmation": "thankyou",
            "tack": "thankyou",
            "tacksida": "thankyou",
            "takkeside": "thankyou",
            "checkout": "thankyou",
            "landing_page": "landing",
            "landningssida": "landing",
            "kampanj": "campaign",
            "compare": "comparison",
            "jamforelse": "comparison",
            "cross_sell": "upsell",
            "merforsaljning": "upsell",
        }
        raw_type = _type_synonyms.get(norm_type, norm_type or "custom")
    raw_css = arguments.get("page_css", "")
    raw_shell = arguments.get("shell_path", "/")
    raw_template = arguments.get("template_file", "")
    raw_focus = arguments.get("focus_selector")
    raw_ctx = arguments.get("synthetic_context")
    raw_target_mode = arguments.get("target_mode", "create_new")
    raw_target_page_id = arguments.get("target_page_id")
    raw_expected_sha = arguments.get("expected_before_sha256", "")
    preserve_existing_meta = bool(arguments.get("preserve_existing_meta", True))
    clear_page_css = bool(arguments.get("clear_page_css", False))
    clear_page_template = bool(arguments.get("clear_page_template", False))
    allow_status_downgrade = bool(arguments.get("allow_status_downgrade", False))

    target_mode = str(raw_target_mode or "create_new").strip().lower()
    if target_mode not in {"create_new", "update_existing", "review_copy"}:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "target_mode måste vara 'create_new', 'update_existing' eller 'review_copy'."
        return ToolOutput(err, site_id)

    target_page_id: int | None = None
    if raw_target_page_id is not None and str(raw_target_page_id).strip() != "":
        if isinstance(raw_target_page_id, bool):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        try:
            parsed_tid = int(raw_target_page_id)
        except (TypeError, ValueError):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if parsed_tid <= 0:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        target_page_id = parsed_tid

    expected_before_sha256 = ""
    if raw_expected_sha is not None and str(raw_expected_sha).strip() != "":
        cand_sha = str(raw_expected_sha).strip().lower()
        if FILE_SHA_RE.fullmatch(cand_sha) is None:
            err = error_payload("InvalidToolArguments")
            err["hint"] = "expected_before_sha256 måste vara en giltig 64-teckens SHA-256-hexsträng."
            return ToolOutput(err, site_id)
        expected_before_sha256 = cand_sha

    if not isinstance(raw_slug, str) or PAGE_SLUG_RE.fullmatch(raw_slug.strip().strip("/").lower()) is None:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange ett giltigt slug (t.ex. 'tack', 'takk-for-bestillingen', 'sommarkampanj')."
        return ToolOutput(err, site_id)
    slug = raw_slug.strip().strip("/").lower()

    if not isinstance(raw_title, str) or not raw_title.strip() or len(raw_title.strip()) > 200 or "\x00" in raw_title:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange en icke-tom sidtitel i title (max 200 tecken)."
        return ToolOutput(err, site_id)
    title = " ".join(raw_title.split()).strip()

    if not isinstance(raw_type, str) or raw_type not in PAGE_DRAFT_TYPES:
        allowed_types = sorted(PAGE_DRAFT_TYPES)
        err = error_payload("InvalidToolArguments")
        err["allowed_page_types"] = allowed_types
        err["hint"] = f"Ogiltig page_type. Använd en av: {', '.join(allowed_types)}."
        return ToolOutput(err, site_id)

    if not isinstance(raw_body, str) or not raw_body.strip() or "\x00" in raw_body:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange icke-tom HTML i body_html."
        return ToolOutput(err, site_id)
    if len(raw_body.encode("utf-8")) > PAGE_DRAFT_MAX_HTML_BYTES:
        err = error_payload("FileTooLarge")
        err["hint"] = "body_html får vara högst 48 KiB."
        return ToolOutput(err, site_id)
    if UNSAFE_PRODUCT_HTML_RE.search(raw_body):
        err = error_payload("InvalidToolArguments")
        err["hint"] = "body_html får inte innehålla <script>, <iframe>, <object>, <embed>, javascript: eller inline on*-attribut."
        return ToolOutput(err, site_id)

    page_css = ""
    if raw_css is not None:
        if not isinstance(raw_css, str) or "\x00" in raw_css:
            err = error_payload("InvalidToolArguments")
            err["hint"] = "page_css måste vara en giltig CSS-sträng utan null-tecken."
            return ToolOutput(err, site_id)
        if len(raw_css.encode("utf-8")) > PAGE_DRAFT_MAX_CSS_BYTES:
            err = error_payload("FileTooLarge")
            err["hint"] = "page_css får vara högst 24 KiB."
            return ToolOutput(err, site_id)
        if raw_css.strip() and not is_safe_pure_css_file("page-draft.css", raw_css):
            err = error_payload("InvalidToolArguments")
            err["hint"] = "page_css får endast innehålla säker CSS (ingen PHP, <script>, javascript: eller @import)."
            return ToolOutput(err, site_id)
        page_css = raw_css

    try:
        shell_path = validate_preview_path(raw_shell if isinstance(raw_shell, str) else "/")
    except ReviewError as exc:
        err = error_payload(exc.error_class)
        err["hint"] = "shell_path måste vara en publik sida på sajten (t.ex. '/' eller '/butikk/'), aldrig /checkout eller /cart."
        return ToolOutput(err, site_id)

    template_file = ""
    if raw_template is not None and raw_template != "":
        if not isinstance(raw_template, str) or FILE_PATH_RE.fullmatch(raw_template.strip()) is None:
            return ToolOutput(error_payload("InvalidFileTarget"), site_id)
        template_file = raw_template.strip()

    clean_focus: str | None = None
    if raw_focus is not None:
        if not isinstance(raw_focus, str):
            err = error_payload("InvalidToolArguments")
            err["hint"] = "focus_selector måste vara en textsträng (CSS-selektor)."
            return ToolOutput(err, site_id)
        if raw_focus.strip():
            try:
                _, clean_focus, _, _ = validate_focus_options(focus_selector=raw_focus)
            except ReviewError as exc:
                return ToolOutput(error_payload(exc.error_class), site_id)

    synthetic_ctx: dict[str, Any] = {}
    if raw_ctx is not None:
        if not isinstance(raw_ctx, dict):
            err = error_payload("InvalidToolArguments")
            err["hint"] = "synthetic_context måste vara ett JSON-objekt (dict)."
            return ToolOutput(err, site_id)
        if tools._contains_real_pii(raw_ctx):
            from ecom_ops.wp_ops.pii import detect_pii_kinds

            kinds = detect_pii_kinds(raw_ctx)
            err = error_payload("RealPiiRefused")
            if kinds:
                err["pii_kinds"] = kinds
            kind_note = f" (matchade kategorier: {', '.join(kinds)})" if kinds else ""
            err["hint"] = (
                f"synthetic_context får aldrig innehålla riktiga kundmejl, telefonnummer eller personnummer{kind_note}. "
                "Använd syntetiska adresser som 'test@example.invalid' (eller hämta via wp_build_sample_data)."
            )
            return ToolOutput(err, site_id)
        synthetic_ctx = dict(raw_ctx)

    site_model = tools._site_model(site_id)
    allowed_img_hosts: frozenset[str] = _STATIC_ASSET_HOSTS
    if site_model is not None and site_model.canonical_url:
        parsed_site = urllib.parse.urlparse(str(site_model.canonical_url))
        site_host = (parsed_site.hostname or "").strip().lower().rstrip(".")
        if site_host:
            allowed_img_hosts = _allowed_site_hosts(site_host) | _STATIC_ASSET_HOSTS

    sanitized_html = sanitize_page_draft_html(raw_body, allowed_hosts=allowed_img_hosts)
    if any(
        tools._contains_real_pii(field)
        for field in (title, raw_body, sanitized_html, page_css, synthetic_ctx)
    ):
        from ecom_ops.wp_ops.pii import detect_pii_kinds

        kinds = detect_pii_kinds((title, raw_body, sanitized_html, page_css, synthetic_ctx))
        err = error_payload("RealPiiRefused")
        if kinds:
            err["pii_kinds"] = kinds
        kind_note = f" (matchade kategorier: {', '.join(kinds)})" if kinds else ""
        err["hint"] = (
            f"Sidutkast får inte innehålla riktiga kundmejl, telefonnummer eller personnummer/PII{kind_note}. "
            "Använd syntetisk exempeldata (t.ex. 'test@example.invalid') eller publika butiksadresser som 'support@azom.dk'."
        )
        return ToolOutput(err, site_id)
    synthetic_ctx["contains_real_pii"] = False
    synthetic_ctx["synthetic_data"] = True
    draft_obj: dict[str, Any] = {
        "schema_version": 1,
        "slug": slug,
        "title": title,
        "page_type": raw_type,
        "shell_path": shell_path,
        "template_file": template_file,
        "focus_selector": clean_focus or "",
        "body_html": sanitized_html,
        "page_css": page_css,
        "target_mode": target_mode,
        "preserve_existing_meta": preserve_existing_meta,
        "clear_page_css": clear_page_css,
        "clear_page_template": clear_page_template,
        "allow_status_downgrade": allow_status_downgrade,
        "synthetic_context": synthetic_ctx,
        "synthetic_data": True,
        "contains_real_pii": False,
    }
    if target_page_id is not None:
        draft_obj["target_page_id"] = target_page_id
    if expected_before_sha256:
        draft_obj["expected_before_sha256"] = expected_before_sha256
    new_json = json.dumps(draft_obj, ensure_ascii=False, indent=2) + "\n"
    if len(new_json.encode("utf-8")) > 65536:
        err = error_payload("FileTooLarge")
        err["hint"] = "Sammanlagd page_draft.json överskrider 64 KiB; korta ned body_html eller page_css."
        return ToolOutput(err, site_id)

    plan_row: dict[str, Any] | None = None
    with __import__("contextlib").suppress(Exception):
        plan_row = ops.get(plan_id, site_id=site_id)
    has_dynamic_contract = False
    has_dynamic_woo_code = False
    if isinstance(plan_row, dict) and isinstance(plan_row.get("mission_contract"), dict):
        mc_obj = plan_row["mission_contract"]
        if not mc_obj.get("legacy_reconstructed"):
            mc_ttype = str(mc_obj.get("target_type") or "").strip().lower()
            has_dynamic_contract = mc_ttype in {"thankyou_page", "checkout", "cart", "single_product"}
    try:
        from ecom_ops.wp_ops.mission_contract import is_dynamic_woo_code_file
        from ecom_ops.wp_ops.review.workspace_io import tree_hash, workspace_root
        from ecom_ops.wp_ops.store import atomic_write_text

        ws_root_obj = workspace_root(tools.service.data_dir, site_id, plan_id)
        work_dir_obj = ws_root_obj / "work"
        base_dir_obj = ws_root_obj / "base"
        if work_dir_obj.is_dir():
            for fp in sorted(work_dir_obj.rglob("*")):
                if fp.is_symlink() or not fp.is_file():
                    continue
                rel_fp = fp.relative_to(work_dir_obj).as_posix()
                base_fp = base_dir_obj / rel_fp
                try:
                    cur_bytes = fp.read_bytes()
                    if base_fp.is_file() and not base_fp.is_symlink() and base_fp.read_bytes() == cur_bytes:
                        continue
                    txt_fp = cur_bytes.decode("utf-8", errors="ignore") if b"\x00" not in cur_bytes else ""
                except OSError:
                    continue
                if is_dynamic_woo_code_file(rel_fp, txt_fp):
                    has_dynamic_woo_code = True
                    break
    except ReviewError:
        ws_root_obj = None

    raw_design_ref = arguments.get("design_reference_only")
    if raw_design_ref is not None and type(raw_design_ref) is not bool:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "design_reference_only måste vara true eller false."
        return ToolOutput(err, site_id)
    route_to_design_ref = bool(raw_design_ref) or has_dynamic_contract or has_dynamic_woo_code

    if route_to_design_ref and ws_root_obj is not None and isinstance(plan_row, dict):
        fresh_err = ops._fresh(plan_row) if hasattr(ops, "_fresh") else None
        if fresh_err is not None:
            return tools._file_result(fresh_err, site_id)
        art_dir = ws_root_obj / "artifacts"
        if art_dir.is_symlink():
            return ToolOutput(error_payload("PathRejected"), site_id)
        art_dir.mkdir(parents=True, exist_ok=True)
        dest = art_dir / "design_reference.json"
        if dest.is_symlink():
            return ToolOutput(error_payload("PathRejected"), site_id)
        design_payload = {
            **draft_obj,
            "design_reference_only": True,
            "deliverable": False,
        }
        atomic_write_text(dest, json.dumps(design_payload, ensure_ascii=False, indent=2) + "\n")
        cur_work_sha = tree_hash(ws_root_obj / "work")
        cur_base_sha = tree_hash(ws_root_obj / "base")
        draft_summary = {
            "slug": slug,
            "title": title,
            "page_type": raw_type,
            "shell_path": shell_path,
            "template_file": template_file,
            "target_mode": target_mode,
            "synthetic_data": True,
            "design_reference_only": True,
        }
        if target_page_id is not None:
            draft_summary["target_page_id"] = target_page_id
        readiness = staging_push_readiness(
            tools.service,
            site_model,
            site_lookup=getattr(tools, "_site_model", None),
        )
        ref_out: dict[str, Any] = {
            "ok": True,
            "status": "design_reference_saved",
            "plan_id": plan_id,
            "site_id": site_id,
            "path": "artifacts/design_reference.json",
            "design_reference_only": True,
            "deliverable": False,
            "page_draft_saved": False,
            "page_draft": draft_summary,
            "target_mode": target_mode,
            "focus_selector": clean_focus,
            "work_sha256": cur_work_sha,
            "base_sha256": cur_base_sha,
            "risk": str(plan_row.get("risk") or "low"),
            "staging_ready": bool(readiness.get("staging_ready")),
            "staging_deploy_enabled": bool(readiness.get("staging_deploy_enabled")),
            "staging_mirror_state": str(readiness.get("staging_mirror_state") or ""),
            "review_path": f"/wp/{site_id}/reviews/{plan_id}",
            "login_required": True,
            "synthetic_data": True,
            "contains_real_pii": False,
            "executed": False,
            "live_calls": False,
            "recommended_dynamic_tools": [
                "wc_inspect_checkout_flow",
                "wp_resolve_render_context",
                "wp_workspace_block_template",
                "wp_workspace_hook_extension",
                "wc_test_purchase_flow",
            ],
            "note": (
                "Sparad som visuell designreferens i artifacts/design_reference.json (ej deployerbar page_draft.json). "
                "Kör wp_preview_page(plan_id=...) för visuell förhandsvisning, men bygg den riktiga dynamiska "
                "WooCommerce-tacksidan via wp_workspace_block_template / wp_workspace_hook_extension + wc_test_purchase_flow."
            ),
        }
        return ToolOutput(ref_out, site_id=site_id)

    write_res = upsert_workspace_json(
        ops,
        tools.service.data_dir,
        site_id,
        plan_id,
        PAGE_DRAFT_FILE,
        new_json,
        actor=ctx.actor,
    )
    if not write_res.ok:
        return tools._file_result(write_res, site_id)

    wdata = dict(write_res.data or {})
    draft_summary = {
        "slug": slug,
        "title": title,
        "page_type": raw_type,
        "shell_path": shell_path,
        "template_file": template_file,
        "target_mode": target_mode,
        "synthetic_data": True,
    }
    if target_page_id is not None:
        draft_summary["target_page_id"] = target_page_id
    readiness = staging_push_readiness(
        tools.service,
        site_model,
        site_lookup=getattr(tools, "_site_model", None),
    )
    staging_note = (
        "och kör därefter wp_workspace_run_checks(plan_id=...) för att verifiera inför staging."
        if readiness.get("staging_ready")
        else (
            f"och kör därefter wp_workspace_run_checks(plan_id=...) för sandlådeverifiering "
            f"(staging-kopian är ej aktiverad/provisionerad ännu: "
            f"{readiness.get('missing_reason') or readiness.get('staging_mirror_state')}; "
            "påstå inte att 'Skicka till staging' är tillgänglig)."
        )
    )
    is_thankyou_draft = str(raw_type or "").strip().lower() == "thankyou" or any(
        tok in str(slug or "").lower() for tok in ("thank", "tack", "takk", "ordre", "order-received", "confirmation")
    )
    thankyou_warning = (
        "OBS: page_draft.json skapar bara en fristående WP-utkast-/prototypsida — den ändrar INTE "
        "WooCommerces live checkout/order-received-mall (t.ex. templates/order-confirmation.html, "
        "wc-order-confirmation.php eller woocommerce/checkout/thankyou.php) eller GA4/Google Ads/Meta purchase-spårning. "
        "För riktig dynamisk WooCommerce-tacksida: kör wc_inspect_checkout_flow + wp_resolve_render_context "
        "och använd wp_workspace_block_template / wp_workspace_hook_extension + wc_test_purchase_flow."
        if is_thankyou_draft
        else ""
    )
    draft_payload: dict[str, Any] = {
        "ok": True,
        "status": wdata.get("status") or "validated",
        "plan_id": plan_id,
        "site_id": site_id,
        "path": PAGE_DRAFT_FILE,
        "page_draft": draft_summary,
        "target_mode": target_mode,
        "focus_selector": clean_focus,
        "work_sha256": wdata.get("work_sha256"),
        "base_sha256": wdata.get("base_sha256"),
        "risk": wdata.get("risk"),
        "staging_ready": bool(readiness.get("staging_ready")),
        "staging_deploy_enabled": bool(readiness.get("staging_deploy_enabled")),
        "staging_mirror_state": str(readiness.get("staging_mirror_state") or ""),
        "review_path": f"/wp/{site_id}/reviews/{plan_id}",
        "login_required": True,
        "synthetic_data": True,
        "contains_real_pii": False,
        "executed": False,
        "live_calls": False,
        "note": (
            "Sidutkast sparat i arbetsytans work/page_draft.json. "
            "Kör wp_preview_page(plan_id=...) för att rendera sidan i sajtens riktiga skal (desktop + mobil), "
            f"{staging_note}"
            + (f" {thankyou_warning}" if thankyou_warning else "")
        ),
    }
    if thankyou_warning:
        draft_payload["checkout_template_warning"] = thankyou_warning
        draft_payload["recommended_dynamic_tools"] = [
            "wc_inspect_checkout_flow",
            "wp_resolve_render_context",
            "wp_workspace_block_template",
            "wp_workspace_hook_extension",
            "wc_test_purchase_flow",
        ]
    return ToolOutput(draft_payload, site_id=site_id)


__all__ = [
    "handle_workspace_page_draft",
    "handle_workspace_product_edit",
]
