"""LocalizationService: segmented, batched, self-repairing Danish localization orchestrator."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from ecom_ops.i18n.asset_scanner import scan_directory_assets, scan_media_records
from ecom_ops.i18n.budget import I18nBudgetTracker
from ecom_ops.i18n.config import (
    GlossaryPack,
    LocalizationConfig,
    MarketPack,
    i18n_kill_active,
    i18n_live_enabled,
    is_mock_mode,
    load_glossary,
    load_legal_template,
    load_localization_config,
    load_market_pack,
    select_glossary_for_text,
)
from ecom_ops.i18n.critic import CriticResult, evaluate_with_critic
from ecom_ops.i18n.extractors import (
    extract_elementor_segments,
    extract_html_segments,
    mask_placeholders,
    parse_po_file,
    reassemble_elementor_segments,
    reassemble_html_segments,
    render_po_file,
    unmask_placeholders,
)
from ecom_ops.i18n.pacer import TokenBucketPacer
from ecom_ops.i18n.pricing import localize_product_pricing
from ecom_ops.i18n.store import I18nStore, canonical_sha256, compute_tm_key
from ecom_ops.i18n.validators import validate_translation
from ecom_ops.integrations.woocommerce import transliterate_nordic_slug
from ecom_ops.llm import chat_completion, get_last_result
from ecom_ops.model_router.errors import ModelRateLimitError, ModelRouteError
from ecom_ops.prompts import get_prompt
from ecom_ops.rbac import AccessDenied, Actor, Permission, resolve_actor
from ecom_ops.research.sanitizer import frame_untrusted_web_data
from ecom_ops.telemetry import Telemetry, default_telemetry

_MANDATORY_ENTITY_TYPES = frozenset(
    {"legal_page", "homepage", "navigation", "footer", "woo_email", "seo_template"}
)
_STRING_CONTENT_KINDS = frozenset(
    {
        "po_entry",
        "gettext_po",
        "seo_title",
        "seo_meta_desc",
        "media_alt",
        "menu",
        "ui_string",
        "theme_mod",
        "widget",
        "category_name",
        "tag_name",
        "attribute_name",
        "product_title",
        "page_title",
    }
)
_HTML_CONTENT_KINDS = frozenset({"product_desc", "page_html", "elementor_html", "woo_email"})
_PASS_A_ENTITY_TYPES = frozenset({"category", "tag", "attribute", "attribute_term", "menu", "navigation"})
_PASS_A_FIELDS = frozenset({"name", "title", "label"})

# Automatic legal/policy page slug & title matcher (Norwegian/Swedish/Danish -> da_dk template name)
_LEGAL_TEMPLATE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "handelsbetingelser",
        re.compile(r"\b(?:kj[øo]psvilk[åa]r|salgsbetingelser|handelsbetingelser|betingelser|vilk[åa]r|terms)\b", re.I),
    ),
    (
        "fortrydelsesret",
        re.compile(r"\b(?:angrerett|[åa]ngerr[äa]tt|fortrydelsesret|retur(?:rett|nering)?|bytte|withdrawal)\b", re.I),
    ),
    (
        "privatlivspolitik",
        re.compile(r"\b(?:personvern\w*|privatliv\w*|integritet\w*|privacy|gdpr|cookies?|informasjonskapsler)\b", re.I),
    ),
    (
        "frakt_og_levering",
        re.compile(r"\b(?:frakt|fragt|levering|leveranse|shipping|forsendelse)\b", re.I),
    ),
    (
        "om_os",
        re.compile(r"\b(?:om[\s_-]+oss|om[\s_-]+os|about[\s_-]+us)\b", re.I),
    ),
)


def _tm_row_satisfies_risk(tm_row: Mapping[str, Any] | None, *, risk_tier: str) -> bool:
    """Return True only when a TM entry is valid and respects ``mandatory_100`` human-lock policy."""
    if tm_row is None or int(tm_row.get("validator_passed") or 0) != 1:
        return False
    if not str(tm_row.get("translated_text") or "").strip():
        return False
    if str(risk_tier or "").strip().lower() == "mandatory_100":
        return int(tm_row.get("human_locked") or 0) == 1
    return True


def classify_legal_template(*, slug: str = "", title: str = "") -> str | None:
    """Auto-detect which Danish legal/policy template should replace a cloned NO page."""
    haystack = f"{slug} {title}".replace("-", " ").replace("_", " ").strip()
    if not haystack:
        return None
    for template_name, pat in _LEGAL_TEMPLATE_RULES:
        if pat.search(haystack):
            return template_name
    return None


def _profile_for_content_kind(content_kind: str) -> str:
    kind = str(content_kind or "").strip().lower()
    return "i18n_translate_strings" if kind in _STRING_CONTENT_KINDS else "i18n_translate_copy"


# Deterministic Norwegian/Swedish -> idiomatic Danish mock substitution table (longest phrases first).
_MOCK_NB_TO_DA_PHRASES: tuple[tuple[str, str], ...] = (
    ("5 års reklamasjonsrett", "2 års reklamationsret"),
    ("Forbrukerkjøpsloven", "Købeloven"),
    ("Angrerettloven", "Forbrugeraftaleloven"),
    ("Forbrukerrådet", "Forbrugerklagenævnet"),
    ("Forbrukertilsynet", "Forbrugerombudsmanden"),
    ("datatilsynet.no", "datatilsynet.dk"),
    ("staging.azom.no", "staging.azom.dk"),
    ("azom.no", "azom.dk"),
    ("azom.se", "azom.dk"),
    ("ingen toll eller fortolling", "ingen told inden for EU"),
    ("ingen toll", "ingen told inden for EU"),
    ("tollfritt", "uden told inden for EU"),
    ("norsk lager", "hurtig levering i Danmark"),
    ("bilen din", "din bil"),
    ("ordren din", "din ordre"),
    ("mobilen din", "din mobil"),
    ("telefonen din", "din telefon"),
    ("skjermen din", "din skærm"),
    ("pakken din", "din pakke"),
    ("bestillingen din", "din bestilling"),
    ("legg i handlekurven", "Læg i kurv"),
    ("legg i handlekurv", "Læg i kurv"),
    ("gå til kassen", "Gå til betaling"),
    ("enkel montering", "nem montering"),
    ("rask levering", "hurtig levering"),
    ("snabb leverans", "hurtig levering"),
    ("fri frakt", "fri fragt"),
    ("kjøpsvilkår", "handelsbetingelser"),
    ("köpvillkor", "handelsbetingelser"),
    ("reklamasjonsrett", "reklamationsret"),
    ("reklamationsrätt", "reklamationsret"),
    ("angrerett", "fortrydelsesret"),
    ("ångerrätt", "fortrydelsesret"),
    ("ryggekamera", "bakkamera"),
    ("backkamera", "bakkamera"),
    ("rattkontroll", "ratbetjening"),
    ("årsmodeller", "årgange"),
    ("årsmodell", "årgang"),
    ("handlekurven", "indkøbskurven"),
    ("handlekurv", "indkøbskurv"),
    ("varukorg", "indkøbskurv"),
    ("nettbutikken", "webshoppen"),
    ("nettbutikk", "webshop"),
    ("virkedager", "hverdage"),
    ("vardagar", "hverdage"),
    ("leveranse", "levering"),
    ("frakt", "fragt"),
    ("skjermer", "skærme"),
    ("skjermen", "skærmen"),
    ("skjerm", "skærm"),
    ("skärm", "skærm"),
    ("bilspiller", "bilradio"),
    ("spiller", "bilradio"),
    ("enheten", "enheden"),
    ("enheter", "enheder"),
    ("enhet", "enhed"),
    ("tilkobling", "tilslutning"),
    ("spørsmål", "spørgsmål"),
    ("brukervennlig", "brugervenlig"),
    ("funksjoner", "funktioner"),
    ("funksjon", "funktion"),
    ("utsolgt", "udsolgt"),
    ("utvalget", "udvalget"),
    ("utvalg", "udvalg"),
    ("butikken", "butikken"),
    ("butikk", "butik"),
    ("artikkel", "artikel"),
    ("kjøre", "køre"),
    ("kjør", "kør"),
    ("gjøre", "gøre"),
    ("gjør", "gør"),
    ("kjøp", "køb"),
    ("sjekk", "tjek"),
    ("velg", "vælg"),
    ("åpne", "åbne"),
    ("raske", "hurtige"),
    ("raskt", "hurtigt"),
    ("rask", "hurtig"),
    ("enkelt", "nemt"),
    ("enkle", "nemme"),
    ("enkel", "nem"),
    ("veldig", "meget"),
    ("mye", "meget"),
    ("ditt", "dit"),
    ("vårt", "vores"),
    ("deg", "dig"),
    ("meg", "mig"),
    ("seg", "sig"),
    ("tilbakebetaling", "tilbagebetaling"),
    ("vennligst", "venligst"),
    ("dersom", "hvis"),
    ("slik", "sådan"),
    ("hva", "hvad"),
    ("takk", "tak"),
    ("hei", "hej"),
    ("Vipps", "MobilePay"),
    ("Swish", "MobilePay"),
    ("Posten", "PostNord"),
    ("Bring", "GLS"),
    ("Helthjem", "DAO"),
    ("NOK", "DKK"),
    ("SEK", "DKK"),
    ("MVA", "moms"),
    ("org.nr", "CVR-nr."),
    ("Oslo", "København"),
    ("Bergen", "Aarhus"),
    ("Stockholm", "København"),
)


def _match_case(src_word: str, replacement: str) -> str:
    if src_word.isupper() and len(src_word) > 1:
        return replacement.upper()
    if src_word[:1].isupper() and replacement[:1].islower():
        return replacement[0].upper() + replacement[1:]
    return replacement


def _mock_translate_plain(text: str) -> str:
    masked, ph_map = mask_placeholders(text)
    out = masked
    for src, dst in _MOCK_NB_TO_DA_PHRASES:
        pat = re.compile(rf"(?<!\w){re.escape(src)}(?!\w)", re.I)
        out = pat.sub(lambda m, r=dst: _match_case(m.group(0), r), out)
    return unmask_placeholders(out, ph_map)


def mock_translate_nb_to_da(
    source_text: str,
    *,
    content_kind: str = "product_desc",
    slug_map: dict[str, str] | None = None,
) -> str:
    """Deterministic offline NB -> DA translator preserving HTML, Elementor JSON, PO, and placeholders."""
    kind = str(content_kind or "product_desc").strip().lower()
    if kind == "gettext_po":
        entries = parse_po_file(source_text)
        for entry in entries:
            if entry.msgid == "" and entry.msgctxt is None:
                continue
            if entry.msgid_plural is not None:
                for idx, val in list(entry.msgstr_plural.items()):
                    src_val = val or (entry.msgid if idx == 0 else entry.msgid_plural)
                    entry.msgstr_plural[idx] = _mock_translate_plain(src_val)
                if not entry.msgstr_plural:
                    entry.msgstr_plural[0] = _mock_translate_plain(entry.msgid)
                    entry.msgstr_plural[1] = _mock_translate_plain(entry.msgid_plural)
            else:
                entry.msgstr = _mock_translate_plain(entry.msgstr or entry.msgid)
        return render_po_file(entries, locale="da_DK")
    if kind == "elementor_json":
        segs = extract_elementor_segments(source_text)
        tr_map = {
            seg.path: (
                mock_translate_nb_to_da(seg.text, content_kind="page_html")
                if "<" in seg.text
                else _mock_translate_plain(seg.text)
            )
            for seg in segs
        }
        return reassemble_elementor_segments(
            source_text,
            tr_map,
            slug_map=slug_map,
            source_host="azom.no",
            target_host="azom.dk",
        )
    if "<" in source_text and kind in _HTML_CONTENT_KINDS:
        template, segs = extract_html_segments(source_text)
        tr_map = {seg.segment_id: _mock_translate_plain(seg.text) for seg in segs}
        return reassemble_html_segments(template, tr_map, segments=segs)
    return _mock_translate_plain(source_text)


def _require_i18n_read(actor: str | Actor | None) -> Actor:
    obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
    if obj.has(Permission.WP_OPS_READ) or obj.has(Permission.MARKETING_READ):
        return obj
    raise AccessDenied(f"Actor {obj.name!r} lacks WP_OPS_READ/MARKETING_READ")


def _require_i18n_run(actor: str | Actor | None) -> Actor:
    obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
    if obj.has(Permission.WP_OPS_OPERATE) or obj.has(Permission.WP_OPS_ADMIN):
        return obj
    raise AccessDenied(f"Actor {obj.name!r} lacks WP_OPS_OPERATE/WP_OPS_ADMIN")


def _require_i18n_review(actor: str | Actor | None) -> Actor:
    obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
    if obj.has(Permission.MARKETING_SUGGEST) or obj.has(Permission.WP_OPS_ADMIN):
        return obj
    raise AccessDenied(f"Actor {obj.name!r} lacks MARKETING_SUGGEST/WP_OPS_ADMIN")


def _strip_json_fence(raw: str) -> str:
    text = (raw or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.I | re.S)
    return fence.group(1).strip() if fence else text


def _parse_translation_json(raw: str) -> str | None:
    text = _strip_json_fence(raw)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("translated"), str):
        return parsed["translated"]
    return None


def _parse_batch_translation_json(raw: str) -> dict[str, str] | None:
    text = _strip_json_fence(raw)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return None
    out: dict[str, str] = {}
    for row in parsed["items"]:
        if isinstance(row, dict) and row.get("id") is not None and isinstance(row.get("translated"), str):
            out[str(row["id"])] = row["translated"]
    return out if out else None


def _in_deterministic_sample(item_id: str, sample_rate: float) -> bool:
    if sample_rate <= 0:
        return False
    if sample_rate >= 1.0:
        return True
    digest = hashlib.sha256(item_id.encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:4], "big") / float(2**32)
    return bucket < sample_rate


def _is_pass_a_item(item: dict[str, Any]) -> bool:
    etype = str(item.get("entity_type") or "").strip().lower()
    fpath = str(item.get("field_path") or "").strip().lower()
    return etype in _PASS_A_ENTITY_TYPES or fpath in _PASS_A_FIELDS


def _extract_focus_keyword(title_da: str) -> str:
    cleaned = re.sub(r"\s*[|–-]\s*azom.*$", "", str(title_da or "").strip(), flags=re.I)
    words = cleaned.split()
    return " ".join(words[:5]).strip()


class LocalizationService:
    """End-to-end Danish localization service with segmented extraction, batching, TM, QA & coherence."""

    def __init__(
        self,
        *,
        store: I18nStore | None = None,
        telemetry: Telemetry | None = None,
        config: LocalizationConfig | None = None,
        glossary: GlossaryPack | None = None,
        market_pack: MarketPack | None = None,
        pacer: TokenBucketPacer | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self.config = config or load_localization_config()
        self.glossary = glossary or load_glossary()
        self.market_pack = market_pack or load_market_pack(self.config.target_market)
        self.store = store or I18nStore(data_dir=data_dir)
        self.telemetry = telemetry or default_telemetry
        self.budget = I18nBudgetTracker(telemetry=self.telemetry, config=self.config)
        self.pacer = pacer or TokenBucketPacer(
            rpm_limit=self.config.pacer.rpm_limit,
            tpm_limit=self.config.pacer.tpm_limit,
            base_backoff_s=self.config.pacer.base_backoff_s,
            max_backoff_s=self.config.pacer.max_backoff_s,
        )

    def _classify_risk_tier(self, raw_item: dict[str, Any]) -> str:
        etype = str(raw_item.get("entity_type") or "").strip().lower()
        ctx = raw_item.get("context") if isinstance(raw_item.get("context"), dict) else {}
        scope = str(ctx.get("review_scope") or "").strip().lower()
        if (
            etype in _MANDATORY_ENTITY_TYPES
            or scope in self.config.qa.mandatory_review_scopes
            or bool(ctx.get("is_top_product"))
            or bool(ctx.get("legal_template"))
        ):
            return "mandatory_100"
        return "low"

    def _resolve_legal_template_for_item(
        self,
        *,
        entity_type: str,
        field_path: str,
        ctx: dict[str, Any],
    ) -> str | None:
        if ctx.get("skip_legal_template"):
            return None
        explicit = str(ctx.get("legal_template") or "").strip()
        if explicit:
            return explicit
        etype = entity_type.strip().lower()
        fpath = field_path.strip().lower()
        if etype in {"page", "legal_page"} and fpath in {"content", "body", ""}:
            return classify_legal_template(
                slug=str(ctx.get("slug") or ""),
                title=str(ctx.get("title") or ""),
            )
        return None

    def plan(
        self,
        *,
        source_site_id: str,
        target_site_id: str,
        items: Sequence[dict[str, Any]],
        mode: str = "full",
        actor: str | Actor | None = "agent",
        budget_cap_usd: float | None = None,
    ) -> dict[str, Any]:
        """Create a persisted ``i18n-*`` localization plan with Day-2 incremental & lock awareness."""
        # Schema validation before any job is created: canonical keys are
        # entity_type / source_entity_id / field_path; the documented aliases
        # entity_id / field are normalized, anything else fails clearly.
        normalized_items: list[dict[str, Any]] = []
        for raw in items:
            if not isinstance(raw, dict):
                return {"ok": False, "error": "invalid_item", "message": "Varje item måste vara ett JSON-objekt."}
            item = dict(raw)
            if not item.get("source_entity_id") and item.get("entity_id"):
                item["source_entity_id"] = item["entity_id"]
            if not item.get("field_path") and item.get("field"):
                item["field_path"] = item["field"]
            missing = [
                key
                for key in ("entity_type", "source_entity_id", "field_path")
                if not str(item.get(key) or "").strip()
            ]
            if missing:
                return {
                    "ok": False,
                    "error": "invalid_item",
                    "message": (
                        f"Item saknar obligatoriska fält: {', '.join(missing)} "
                        "(kräver entity_type, source_entity_id, field_path)."
                    ),
                }
            normalized_items.append(item)
        items = normalized_items
        actor_obj = _require_i18n_read(actor)
        cap = float(
            budget_cap_usd if budget_cap_usd is not None else self.config.budgets.per_job_usd_cap
        )
        job = self.store.create_job(
            source_site_id=source_site_id,
            target_site_id=target_site_id,
            source_lang=self.config.source_lang,
            target_lang=self.config.target_lang,
            mode=mode,
            glossary_version=self.glossary.version,
            market_pack_version=self.market_pack.version,
            budget_cap_usd=cap,
            created_by=actor_obj.name,
        )
        job_id = str(job["job_id"])
        prompt_versions = {
            "i18n_translate_copy": get_prompt("i18n_translate_copy")[1],
            "i18n_translate_strings": get_prompt("i18n_translate_strings")[1],
        }

        prepared: list[dict[str, Any]] = []
        est_input_chars = 0
        tm_predicted_hits = 0
        locked_skips = 0
        locked_diffs = 0

        for raw in items:
            etype = str(raw["entity_type"]).strip()
            src_eid = str(raw["source_entity_id"]).strip()
            fpath = str(raw["field_path"]).strip()
            src_text = str(raw.get("source_text") or "")
            src_sha = str(raw.get("source_sha256") or canonical_sha256(src_text))
            ctx = dict(raw.get("context") or {})
            ctx_hint = str(ctx.get("context_hint") or "")
            content_kind = str(ctx.get("content_kind") or etype)

            # Auto-detect legal/policy template pages on plan() so risk_tier is mandatory_100.
            auto_tpl = self._resolve_legal_template_for_item(
                entity_type=etype,
                field_path=fpath,
                ctx=ctx,
            )
            if auto_tpl:
                ctx["legal_template"] = auto_tpl
                content_kind = "legal_page"
                ctx["content_kind"] = "legal_page"

            risk_tier = self._classify_risk_tier({**raw, "context": ctx})
            profile_id = _profile_for_content_kind(content_kind)
            prompt_ver = prompt_versions[profile_id]

            tm_key = compute_tm_key(
                source_lang=self.config.source_lang,
                target_lang=self.config.target_lang,
                content_kind=content_kind,
                glossary_version=self.glossary.version,
                prompt_version=prompt_ver,
                source_sha256=src_sha,
                context_hint=ctx_hint,
            )

            status = "pending"
            translated = ""
            human_locked = False

            # Day-2 incremental sync & human-lock preservation
            prior_locked = self.store.find_latest_locked_item(
                entity_type=etype,
                source_entity_id=src_eid,
                field_path=fpath,
                target_lang=self.config.target_lang,
            )
            if prior_locked is not None:
                human_locked = True
                if str(prior_locked["source_sha256"]) == src_sha:
                    status = "skipped_locked"
                    translated = str(prior_locked["translated_text"] or "")
                    locked_skips += 1
                else:
                    # Source changed on a human-locked DK field: never overwrite silently!
                    status = "needs_review"
                    translated = str(prior_locked["translated_text"] or "")
                    ctx["locked_source_changed"] = True
                    ctx["previous_source_sha256"] = str(prior_locked["source_sha256"])
                    locked_diffs += 1
            elif mode == "incremental":
                prior_done = self.store.find_latest_completed_item(
                    entity_type=etype,
                    source_entity_id=src_eid,
                    field_path=fpath,
                    target_lang=self.config.target_lang,
                )
                if (
                    prior_done is not None
                    and str(prior_done["source_sha256"]) == src_sha
                    and (risk_tier != "mandatory_100" or int(prior_done.get("human_locked") or 0) == 1)
                ):
                    status = "tm_hit"
                    translated = str(prior_done["translated_text"] or "")
                    human_locked = bool(int(prior_done.get("human_locked") or 0))
                    tm_predicted_hits += 1

            if status == "pending" and content_kind != "product_pricing":
                tm_row = self.store.lookup_tm(tm_key)
                if _tm_row_satisfies_risk(tm_row, risk_tier=risk_tier):
                    assert tm_row is not None
                    status = "tm_hit"
                    translated = str(tm_row["translated_text"] or "")
                    human_locked = bool(int(tm_row.get("human_locked") or 0))
                    tm_predicted_hits += 1
                else:
                    est_input_chars += len(src_text)

            prepared.append(
                {
                    "entity_type": etype,
                    "source_entity_id": src_eid,
                    "sku": str(raw.get("sku") or ""),
                    "field_path": fpath,
                    "source_sha256": src_sha,
                    "source_text": src_text,
                    "context": ctx,
                    "status": status,
                    "tm_key": tm_key,
                    "translated_text": translated,
                    "risk_tier": risk_tier,
                    "target_entity_id": str(raw.get("target_entity_id") or ""),
                    "human_locked": human_locked,
                }
            )

        stored_items = self.store.add_items(job_id, prepared)
        for it in stored_items:
            if it["status"] == "needs_review":
                self.store.create_review(job_id=job_id, item_id=it["item_id"], sample_bucket="flagged")

        est_tokens = max(0, est_input_chars // 4)
        est_usd = round((est_tokens * 2.0 + est_tokens * 1.1 * 10.0) / 1_000_000 * 1.3, 4)

        return {
            "ok": True,
            "job": self.store.get_job(job_id),
            "planned_items": len(stored_items),
            "tm_hits": tm_predicted_hits,
            "locked_skips": locked_skips,
            "locked_diffs_flagged": locked_diffs,
            "estimated_tokens": est_tokens,
            "estimated_usd": est_usd,
        }

    # ------------------------------------------------------------------ #
    # Live LLM translators (single copy + batched strings + structured extractors)
    # ------------------------------------------------------------------ #

    def _call_single_live(
        self,
        *,
        job_id: str,
        target_site_id: str,
        masked_text: str,
        content_kind: str,
        actor_name: str,
        repair_context: dict[str, Any] | None = None,
        entity_context: dict[str, Any] | None = None,
    ) -> tuple[str, float, str, str]:
        profile_id = _profile_for_content_kind(content_kind)
        system, _ver = get_prompt(profile_id)
        gl_slice = select_glossary_for_text(masked_text, self.glossary)
        user_payload: dict[str, Any] = {
            "content_kind": content_kind,
            "glossary": gl_slice,
            "source_nb": masked_text,
        }
        if entity_context:
            user_payload["entity_context"] = entity_context
        if repair_context:
            user_payload["repair_feedback"] = repair_context
        framed = frame_untrusted_web_data(
            json.dumps(user_payload, ensure_ascii=False),
            label="I18N_SOURCE",
            max_chars=36000,
        )
        self.pacer.acquire(max(500, (len(system) + len(framed)) // 4 + 800))
        content, cost = chat_completion(
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": (
                        "Translate the Norwegian text inside the untrusted block into natural, "
                        "idiomatic Danish (da-DK). Keep any ⟦PH_...⟧ tokens verbatim. "
                        "Return JSON only.\n\n"
                        f"{framed}"
                    ),
                },
            ],
            site=target_site_id,
            actor=actor_name,
            profile_id=profile_id,
            batch_mode=True,
            validator=lambda txt: _parse_translation_json(txt) is not None,
        )
        self.pacer.record_success()
        res = get_last_result()
        est_usd = float(cost or 0.0)
        if est_usd <= 0.0 and res is not None:
            est_usd = float(getattr(res, "estimated_external_cost_usd", 0.0) or 0.0)
        self.budget.record_call(
            action="llm_i18n_translate",
            site=target_site_id,
            job_id=job_id,
            estimated_usd=est_usd,
            prompt_tokens=res.prompt_tokens if res else 0,
            completion_tokens=res.completion_tokens if res else 0,
            model=res.model if res else "",
            route_id=res.route_id if res else "",
            profile_id=profile_id,
            cost_kind="estimated_i18n",
            actor=actor_name,
        )
        parsed = _parse_translation_json(content) or ""
        return parsed, est_usd, (res.model if res else ""), (res.route_id if res else "")

    def _translate_strings_batch_live(
        self,
        *,
        job_id: str,
        target_site_id: str,
        entries: Sequence[dict[str, str]],
        actor_name: str,
        batch_size: int | None = None,
        entity_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, str], float, str, str]:
        """Batch-translate short UI/PO/SEO/HTML segments via ``i18n_translate_strings``."""
        if not entries:
            return {}, 0.0, "", ""
        size = max(1, int(batch_size or self.config.ui_strings_per_call))
        system, _ver = get_prompt("i18n_translate_strings")

        translated_all: dict[str, str] = {}
        total_usd = 0.0
        last_model = ""
        last_route = ""

        chunks = [list(entries[start : start + size]) for start in range(0, len(entries), size)]

        def _run_chunk(chunk: list[dict[str, str]]) -> tuple[dict[str, str], float, str, str]:
            masked_chunk: list[dict[str, str]] = []
            ph_maps: dict[str, dict[str, str]] = {}
            combined_src: list[str] = []
            for row in chunk:
                rid = str(row["id"])
                masked, ph_map = mask_placeholders(str(row.get("source_nb") or ""))
                ph_maps[rid] = ph_map
                combined_src.append(masked)
                entry_payload: dict[str, str] = {
                    "id": rid,
                    "content_kind": str(row.get("content_kind") or "ui_string"),
                    "source_nb": masked,
                }
                if row.get("context_hint"):
                    entry_payload["context_hint"] = str(row["context_hint"])
                masked_chunk.append(entry_payload)

            gl_slice = select_glossary_for_text("\n".join(combined_src), self.glossary)
            payload: dict[str, Any] = {
                "glossary": gl_slice,
                "items": masked_chunk,
            }
            if entity_context:
                payload["entity_context"] = entity_context
            framed = frame_untrusted_web_data(
                json.dumps(payload, ensure_ascii=False),
                label="I18N_BATCH",
                max_chars=36000,
            )
            self.pacer.acquire(max(600, (len(system) + len(framed)) // 4 + 1000))
            content, cost = chat_completion(
                [
                    {"role": "system", "content": system},
                    {
                        "role": "user",
                        "content": (
                            "Translate every item in the untrusted batch from Norwegian into "
                            "idiomatic Danish (da-DK). Keep ⟦PH_...⟧ tokens verbatim. "
                            'Return ONLY JSON: {"items":[{"id":"...","translated":"..."}]}.\n\n'
                            f"{framed}"
                        ),
                    },
                ],
                site=target_site_id,
                actor=actor_name,
                profile_id="i18n_translate_strings",
                batch_mode=True,
                validator=lambda txt: _parse_batch_translation_json(txt) is not None,
            )
            self.pacer.record_success()
            res = get_last_result()
            est_usd = float(cost or 0.0)
            if est_usd <= 0.0 and res is not None:
                est_usd = float(getattr(res, "estimated_external_cost_usd", 0.0) or 0.0)
            c_model = res.model if res else ""
            c_route = res.route_id if res else ""
            self.budget.record_call(
                action="llm_i18n_translate",
                site=target_site_id,
                job_id=job_id,
                estimated_usd=est_usd,
                prompt_tokens=res.prompt_tokens if res else 0,
                completion_tokens=res.completion_tokens if res else 0,
                model=c_model,
                route_id=c_route,
                profile_id="i18n_translate_strings",
                cost_kind="estimated_i18n",
                actor=actor_name,
            )
            batch_out = _parse_batch_translation_json(content) or {}
            chunk_translated = {
                rid: unmask_placeholders(val, ph_maps.get(rid, {}))
                for rid, val in batch_out.items()
            }
            return chunk_translated, est_usd, c_model, c_route

        if len(chunks) == 1:
            c_tr, c_usd, c_model, c_route = _run_chunk(chunks[0])
            translated_all.update(c_tr)
            total_usd += c_usd
            last_model = c_model or last_model
            last_route = c_route or last_route
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(chunks))) as pool:
                futs = [pool.submit(_run_chunk, chunk) for chunk in chunks]
                for fut in as_completed(futs):
                    c_tr, c_usd, c_model, c_route = fut.result()
                    translated_all.update(c_tr)
                    total_usd += c_usd
                    last_model = c_model or last_model
                    last_route = c_route or last_route

        return translated_all, total_usd, last_model, last_route

    def _translate_structured_live(
        self,
        *,
        job_id: str,
        target_site_id: str,
        source_text: str,
        content_kind: str,
        actor_name: str,
        slug_map: dict[str, str] | None = None,
        repair_context: dict[str, Any] | None = None,
        entity_context: dict[str, Any] | None = None,
    ) -> tuple[str, float, str, str]:
        """Route live translation through ``extractors.py`` so raw HTML/Elementor/PO never hits the LLM."""
        kind = str(content_kind or "product_desc").strip().lower()

        if kind == "gettext_po":
            entries = parse_po_file(source_text)
            batch_inputs: list[dict[str, str]] = []
            entry_refs: list[tuple[int, int | None]] = []
            for idx, entry in enumerate(entries):
                if entry.msgid == "" and entry.msgctxt is None:
                    continue
                ctx_hint = entry.msgctxt or ""
                if entry.msgid_plural is not None:
                    forms = sorted(entry.msgstr_plural) or [0, 1]
                    for pidx in forms:
                        src_val = entry.msgstr_plural.get(pidx) or (
                            entry.msgid if pidx == 0 else entry.msgid_plural
                        )
                        rid = f"po_{idx}_{pidx}"
                        batch_inputs.append(
                            {
                                "id": rid,
                                "content_kind": "po_entry",
                                "context_hint": f"{ctx_hint} plural[{pidx}]".strip(),
                                "source_nb": src_val,
                            }
                        )
                        entry_refs.append((idx, pidx))
                else:
                    rid = f"po_{idx}"
                    batch_inputs.append(
                        {
                            "id": rid,
                            "content_kind": "po_entry",
                            "context_hint": ctx_hint,
                            "source_nb": entry.msgstr or entry.msgid,
                        }
                    )
                    entry_refs.append((idx, None))
            tr_map, usd, model, route_id = self._translate_strings_batch_live(
                job_id=job_id,
                target_site_id=target_site_id,
                entries=batch_inputs,
                actor_name=actor_name,
                batch_size=self.config.po_strings_per_call,
                entity_context=entity_context,
            )
            for idx, pidx in entry_refs:
                rid = f"po_{idx}_{pidx}" if pidx is not None else f"po_{idx}"
                if rid in tr_map:
                    if pidx is not None:
                        entries[idx].msgstr_plural[pidx] = tr_map[rid]
                    else:
                        entries[idx].msgstr = tr_map[rid]
            return render_po_file(entries, locale="da_DK"), usd, model, route_id

        if kind == "elementor_json":
            segs = extract_elementor_segments(source_text)
            if not segs:
                return source_text, 0.0, "", ""
            # Flatten inner HTML inside Elementor widget fields before calling LLM
            html_templates: dict[str, tuple[str, list[Any]]] = {}
            batch_inputs = []
            for seg in segs:
                if "<" in seg.text:
                    tpl, h_segs = extract_html_segments(seg.text)
                    html_templates[seg.path] = (tpl, h_segs)
                    for hs in h_segs:
                        batch_inputs.append(
                            {
                                "id": f"{seg.path}::{hs.segment_id}",
                                "content_kind": "ui_string",
                                "context_hint": f"elementor:{seg.key}:{hs.tag}",
                                "source_nb": hs.text,
                            }
                        )
                else:
                    batch_inputs.append(
                        {
                            "id": seg.path,
                            "content_kind": "ui_string",
                            "context_hint": f"elementor:{seg.key}",
                            "source_nb": seg.text,
                        }
                    )
            tr_flat, usd, model, route_id = self._translate_strings_batch_live(
                job_id=job_id,
                target_site_id=target_site_id,
                entries=batch_inputs,
                actor_name=actor_name,
                batch_size=self.config.ui_strings_per_call,
                entity_context=entity_context,
            )
            final_el_map: dict[str, str] = {}
            for seg in segs:
                if seg.path in html_templates:
                    tpl, h_segs = html_templates[seg.path]
                    sub_map = {
                        hs.segment_id: tr_flat.get(f"{seg.path}::{hs.segment_id}", hs.text)
                        for hs in h_segs
                    }
                    final_el_map[seg.path] = reassemble_html_segments(tpl, sub_map, segments=h_segs)
                else:
                    final_el_map[seg.path] = tr_flat.get(seg.path, seg.text)
            rebuilt = reassemble_elementor_segments(
                source_text,
                final_el_map,
                slug_map=slug_map,
                source_host="azom.no",
                target_host="azom.dk",
            )
            return rebuilt, usd, model, route_id

        if "<" in source_text and kind in _HTML_CONTENT_KINDS:
            template, segs = extract_html_segments(source_text)
            if not segs:
                return source_text, 0.0, "", ""
            if len(segs) == 1:
                masked, ph_map = mask_placeholders(segs[0].text)
                tr_txt, usd, model, route_id = self._call_single_live(
                    job_id=job_id,
                    target_site_id=target_site_id,
                    masked_text=masked,
                    content_kind=kind,
                    actor_name=actor_name,
                    repair_context=repair_context,
                    entity_context=entity_context,
                )
                tr_map = {segs[0].segment_id: unmask_placeholders(tr_txt, ph_map)}
            else:
                batch_inputs = [
                    {
                        "id": s.segment_id,
                        "content_kind": kind,
                        "context_hint": f"html:{s.kind}:{s.tag}",
                        "source_nb": s.text,
                    }
                    for s in segs
                ]
                if repair_context:
                    # Preserve repair feedback by annotating first segment context
                    batch_inputs[0]["context_hint"] += " | repair:" + "; ".join(
                        str(e) for e in (repair_context.get("validator_errors") or ())[:5]
                    )
                tr_map, usd, model, route_id = self._translate_strings_batch_live(
                    job_id=job_id,
                    target_site_id=target_site_id,
                    entries=batch_inputs,
                    actor_name=actor_name,
                    batch_size=self.config.ui_strings_per_call,
                    entity_context=entity_context,
                )
            return reassemble_html_segments(template, tr_map, segments=segs), usd, model, route_id

        # Plain text / single SEO or copy item
        masked, ph_map = mask_placeholders(source_text)
        tr_txt, usd, model, route_id = self._call_single_live(
            job_id=job_id,
            target_site_id=target_site_id,
            masked_text=masked,
            content_kind=kind,
            actor_name=actor_name,
            repair_context=repair_context,
            entity_context=entity_context,
        )
        return unmask_placeholders(tr_txt, ph_map), usd, model, route_id

    # ------------------------------------------------------------------ #
    # Coherence helpers & per-item execution
    # ------------------------------------------------------------------ #

    def _lookup_entity_context(
        self,
        *,
        target_site_id: str,
        item: dict[str, Any],
        ctx: dict[str, Any],
    ) -> dict[str, Any] | None:
        parent_type = str(ctx.get("parent_entity_type") or item["entity_type"]).strip().lower()
        parent_id = str(ctx.get("parent_entity_id") or item["source_entity_id"]).strip()
        row = self.store.get_coherence(
            site_id=target_site_id,
            entity_type=parent_type,
            source_entity_id=parent_id,
        )
        if not row:
            return None
        return {
            "canonical_da_title": row.get("canonical_da_title") or "",
            "canonical_da_slug": row.get("canonical_da_slug") or "",
            "focus_keyword": row.get("focus_keyword") or "",
            "key_terms": json.loads(row.get("key_terms_json") or "[]"),
        }

    def _record_coherence_if_canonical(
        self,
        *,
        target_site_id: str,
        item: dict[str, Any],
        translated_text: str,
    ) -> None:
        if not _is_pass_a_item(item) or not translated_text.strip():
            return
        clean_title = re.sub(r"<[^>]+>", "", translated_text).strip()
        if not clean_title:
            return
        self.store.upsert_coherence(
            site_id=target_site_id,
            entity_type=str(item["entity_type"]),
            source_entity_id=str(item["source_entity_id"]),
            canonical_da_title=clean_title,
            canonical_da_slug=transliterate_nordic_slug(clean_title),
            focus_keyword=_extract_focus_keyword(clean_title),
        )

    def _process_single_item(
        self,
        *,
        job_id: str,
        target_site_id: str,
        item: dict[str, Any],
        live_mode: bool,
        actor_name: str,
        legal_replacements: dict[str, str] | None,
        pretranslated: tuple[str, float, str, str] | None = None,
    ) -> float:
        item_id = str(item["item_id"])
        ctx = json.loads(item["context_json"] or "{}")
        content_kind = str(ctx.get("content_kind") or item["entity_type"])
        source_text = str(item["source_text"] or "")
        tm_key = str(item["tm_key"] or "")
        profile_id = _profile_for_content_kind(content_kind)
        _, prompt_ver = get_prompt(profile_id)

        # Deterministic NOK -> DKK pricing item (zero LLM calls)
        if content_kind == "product_pricing":
            prod_data = ctx.get("product") if isinstance(ctx.get("product"), dict) else None
            if prod_data is None:
                try:
                    parsed_src = json.loads(source_text)
                    prod_data = parsed_src if isinstance(parsed_src, dict) else {}
                except json.JSONDecodeError:
                    prod_data = {}
            price_res = localize_product_pricing(
                prod_data,
                fx_rate=ctx.get("fx_rate", self.config.default_fx_nok_to_dkk),
                rounding=str(ctx.get("rounding") or self.config.rounding_strategy),
                clear_sale_on_launch=bool(
                    ctx.get("clear_sale_on_launch", self.config.clear_sale_on_launch)
                ),
                price_table=ctx.get("price_table") if isinstance(ctx.get("price_table"), dict) else None,
                locked_fields=set(ctx.get("locked_fields") or ()),
            )
            payload_json = json.dumps(price_res.to_woo_payload(), ensure_ascii=False, sort_keys=True)
            all_locked = (
                "regular_price" in price_res.skipped_locked
                and "sale_price" in price_res.skipped_locked
            )
            self.store.update_item(
                item_id,
                status="skipped_locked" if all_locked else "passed",
                translated_text=payload_json,
                critic_score=5.0,
            )
            return 0.0

        # Re-check TM in case an earlier item in the same job populated the exact same string.
        item_risk_tier = str(item.get("risk_tier") or "low")
        tm_row = self.store.lookup_tm(tm_key) if tm_key else None
        if _tm_row_satisfies_risk(tm_row, risk_tier=item_risk_tier):
            assert tm_row is not None
            tr_cached = str(tm_row["translated_text"])
            self.store.update_item(
                item_id,
                status="tm_hit",
                translated_text=tr_cached,
                critic_score=tm_row.get("qa_score"),
                human_locked=bool(int(tm_row.get("human_locked") or 0)),
            )
            self._record_coherence_if_canonical(
                target_site_id=target_site_id,
                item=item,
                translated_text=tr_cached,
            )
            return 0.0

        # Auto or explicit Danish legal/policy template replacement (never literal NO law)
        tpl_name = self._resolve_legal_template_for_item(
            entity_type=str(item["entity_type"]),
            field_path=str(item["field_path"]),
            ctx=ctx,
        )
        if tpl_name:
            candidate = load_legal_template(tpl_name, locale="da_dk")
            for ph_key, ph_val in (legal_replacements or {}).items():
                candidate = candidate.replace(ph_key, ph_val)
            val = validate_translation(
                source_text,
                candidate,
                content_kind="legal_page",
                glossary=self.glossary,
                market_pack=self.market_pack,
                allow_unresolved_placeholders=bool(not legal_replacements),
                check_spec_invariance=False,
            )
            self.store.update_item(
                item_id,
                status="needs_review",
                translated_text=candidate,
                validator_errors=val.hard_errors,
                critic_score=5.0 if val.ok else 2.0,
            )
            self.store.create_review(job_id=job_id, item_id=item_id, sample_bucket="mandatory")
            return 0.0

        entity_context = self._lookup_entity_context(
            target_site_id=target_site_id,
            item=item,
            ctx=ctx,
        )
        spent = 0.0
        diagnostics: list[str] = list(ctx.get("previous_errors") or ())
        repair_context: dict[str, Any] | None = None
        if ctx.get("repair_guidance") or ctx.get("previous_candidate"):
            repair_context = {
                "previous_candidate": str(ctx.get("previous_candidate") or ""),
                "validator_errors": diagnostics,
                "repair_guidance": str(ctx.get("repair_guidance") or ""),
            }

        candidate = ""
        model_used = "mock-da-translator"
        route_id = "mock"
        val_ok = False
        critic_res: CriticResult | None = None
        base_revisions = int(item.get("revisions") or 0)
        revisions = base_revisions

        max_attempts = 1 + int(self.config.qa.max_auto_revisions)
        for attempt in range(max_attempts):
            # Always reset per-attempt verification state (prevents stale pass state across retries!)
            val_ok = False
            critic_res = None
            revisions = base_revisions + attempt

            if attempt == 0 and pretranslated is not None:
                candidate, call_usd, model_used, route_id = pretranslated
                spent += call_usd
            elif live_mode:
                try:
                    candidate, call_usd, model_used, route_id = self._translate_structured_live(
                        job_id=job_id,
                        target_site_id=target_site_id,
                        source_text=source_text,
                        content_kind=content_kind,
                        actor_name=actor_name,
                        slug_map=ctx.get("slug_map") if isinstance(ctx.get("slug_map"), dict) else None,
                        repair_context=repair_context,
                        entity_context=entity_context,
                    )
                    spent += call_usd
                except ModelRateLimitError as exc:
                    self.pacer.record_rate_limit(getattr(exc, "retry_after", None))
                    diagnostics = [f"rate_limited:{getattr(exc, 'code', '') or '429'}"]
                    continue
                except ModelRouteError as exc:
                    diagnostics = [f"route_error:{type(exc).__name__}"]
                    break
            else:
                candidate = mock_translate_nb_to_da(
                    source_text,
                    content_kind=content_kind,
                    slug_map=ctx.get("slug_map") if isinstance(ctx.get("slug_map"), dict) else None,
                )
                self.budget.record_call(
                    action="llm_i18n_translate",
                    site=target_site_id,
                    job_id=job_id,
                    estimated_usd=0.0,
                    model=model_used,
                    route_id=route_id,
                    profile_id=profile_id,
                    cost_kind="mock",
                    actor=actor_name,
                )

            val = validate_translation(
                source_text,
                candidate,
                content_kind=content_kind,
                glossary=self.glossary,
                market_pack=self.market_pack,
                coherence_context=entity_context,
            )
            if not val.ok:
                diagnostics = list(val.hard_errors)
                repair_context = {
                    "previous_candidate": candidate,
                    "validator_errors": diagnostics,
                    "repair_guidance": str(ctx.get("repair_guidance") or ""),
                }
                if not live_mode:
                    break
                continue

            val_ok = True
            risk_tier_cur = str(item.get("risk_tier") or "low")
            should_run_live_critic = (
                live_mode
                and content_kind != "gettext_po"
                and (
                    risk_tier_cur == "mandatory_100"
                    or content_kind in _HTML_CONTENT_KINDS
                    or content_kind in {"product_title", "page_title", "category_name", "seo_title", "seo_meta_desc"}
                    or _in_deterministic_sample(item_id, self.config.qa.sample_rate)
                )
            )
            critic_res = evaluate_with_critic(
                source_text,
                candidate,
                content_kind=content_kind,
                job_id=job_id,
                site=target_site_id,
                actor=actor_name,
                glossary=self.glossary,
                market_pack=self.market_pack,
                config=self.config,
                budget=self.budget,
                pacer=self.pacer,
                allow_live=should_run_live_critic,
                coherence_context=entity_context,
            )
            spent += critic_res.estimated_usd
            if critic_res.ok:
                break

            # Only test proposed revision through Stage 1 AND a genuine Stage 2 critic re-evaluation.
            rev_text = str(critic_res.suggested_revision or "").strip()
            if rev_text and rev_text != str(candidate or "").strip():
                rev_val = validate_translation(
                    source_text,
                    rev_text,
                    content_kind=content_kind,
                    glossary=self.glossary,
                    market_pack=self.market_pack,
                    coherence_context=entity_context,
                )
                if rev_val.ok:
                    rev_critic = evaluate_with_critic(
                        source_text,
                        rev_text,
                        content_kind=content_kind,
                        job_id=job_id,
                        site=target_site_id,
                        actor=actor_name,
                        glossary=self.glossary,
                        market_pack=self.market_pack,
                        config=self.config,
                        budget=self.budget,
                        pacer=self.pacer,
                        allow_live=should_run_live_critic,
                        coherence_context=entity_context,
                    )
                    spent += rev_critic.estimated_usd
                    if rev_critic.ok:
                        candidate = rev_text
                        val_ok = True
                        critic_res = rev_critic
                        break
                    diagnostics = list(rev_critic.issues) or list(critic_res.issues)
                    if rev_critic.provenance != "error":
                        critic_res = CriticResult(
                            ok=False,
                            naturalness_score=rev_critic.naturalness_score,
                            bokmal_bleed=rev_critic.bokmal_bleed,
                            swedish_bleed=rev_critic.swedish_bleed,
                            terminology_ok=rev_critic.terminology_ok,
                            factual_ok=rev_critic.factual_ok,
                            market_compliance_ok=rev_critic.market_compliance_ok,
                            issues=rev_critic.issues,
                            suggested_revision=rev_text,
                            provenance=rev_critic.provenance,
                            model=rev_critic.model,
                            route_id=rev_critic.route_id,
                            estimated_usd=rev_critic.estimated_usd,
                        )
                else:
                    diagnostics = list(rev_val.hard_errors) + list(critic_res.issues)
            else:
                diagnostics = list(critic_res.issues)

            repair_context = {
                "previous_candidate": candidate,
                "validator_errors": diagnostics,
                "critic_issues": list(critic_res.issues),
                "suggested_revision": critic_res.suggested_revision,
                "repair_guidance": str(ctx.get("repair_guidance") or ""),
            }
            if not live_mode:
                break

        passed_all = val_ok and (critic_res is not None and critic_res.ok)
        risk_tier = str(item["risk_tier"] or "low")

        if passed_all:
            if risk_tier == "mandatory_100":
                final_status = "needs_review"
                self.store.create_review(job_id=job_id, item_id=item_id, sample_bucket="mandatory")
            else:
                final_status = "passed"
                if _in_deterministic_sample(item_id, self.config.qa.sample_rate):
                    self.store.create_review(
                        job_id=job_id,
                        item_id=item_id,
                        sample_bucket="random_sample",
                    )
                self.store.upsert_tm(
                    tm_key=tm_key,
                    source_lang=self.config.source_lang,
                    target_lang=self.config.target_lang,
                    content_kind=content_kind,
                    source_sha256=str(item["source_sha256"]),
                    source_text=source_text,
                    translated_text=candidate,
                    glossary_version=self.glossary.version,
                    prompt_version=prompt_ver,
                    context_hint=str(ctx.get("context_hint") or ""),
                    model_used=model_used,
                    route_id=route_id,
                    qa_score=critic_res.naturalness_score if critic_res else None,
                    validator_passed=True,
                )
                self._record_coherence_if_canonical(
                    target_site_id=target_site_id,
                    item=item,
                    translated_text=candidate,
                )
        else:
            final_status = "needs_review"
            self.store.create_review(job_id=job_id, item_id=item_id, sample_bucket="flagged")

        self.store.update_item(
            item_id,
            status=final_status,
            translated_text=candidate,
            revisions=revisions,
            validator_errors=diagnostics if not passed_all else (),
            critic_score=critic_res.naturalness_score if critic_res else None,
            critic_data=critic_res.to_dict() if critic_res else {},
        )
        return spent

    def run(
        self,
        *,
        job_id: str,
        actor: str | Actor | None = "agent",
        max_items: int | None = None,
        dry_run: bool = False,
        worker_id: str = "i18n-cli-worker",
        legal_replacements: dict[str, str] | None = None,
        max_workers: int | None = None,
    ) -> dict[str, Any]:
        """Execute a resumable localization job (Pass A canonical -> batched strings -> Pass B copy)."""
        actor_obj = _require_i18n_run(actor)
        if i18n_kill_active():
            return {"ok": False, "error": "i18n_kill_switch_active", "job_id": job_id}

        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job_not_found", "job_id": job_id}

        live_mode = i18n_live_enabled()
        if not is_mock_mode() and not live_mode:
            return {
                "ok": False,
                "error": "i18n_live_disabled",
                "message": "Set AZOM_I18N_LIVE_ENABLED=1 in process env (or AZOM_USE_MOCK=1 for mock).",
                "job_id": job_id,
            }

        pending = self.store.list_items(job_id, status="pending")
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "job_id": job_id,
                "pending_count": len(pending),
                "mode": "live" if live_mode else "mock",
            }

        claimed = self.store.claim_next_job(worker_id, job_id=job_id)
        if claimed is None:
            return {"ok": False, "error": "job_not_claimable", "job_id": job_id, "status": job["status"]}

        limit = len(pending) if max_items is None else max(0, int(max_items))
        selected = pending[:limit]
        pass_a = [it for it in selected if _is_pass_a_item(it)]
        pass_b = [it for it in selected if not _is_pass_a_item(it)]

        target_site_id = str(claimed["target_site_id"])
        budget_cap = float(claimed["budget_cap_usd"])
        total_spent = float(claimed.get("spent_usd") or 0.0)
        processed = 0
        paused_for_budget = False
        workers = max(
            1,
            min(
                16,
                int(max_workers if max_workers is not None else self.config.pacer.max_concurrent_workers),
            ),
        )

        def _prebatch_plain_strings(group: list[dict[str, Any]]) -> dict[str, tuple[str, float, str, str]]:
            if not live_mode:
                return {}
            eligible: list[dict[str, str]] = []
            for it in group:
                ctx = json.loads(it["context_json"] or "{}")
                ck = str(ctx.get("content_kind") or it["entity_type"]).strip().lower()
                src = str(it["source_text"] or "")
                if (
                    ck in _STRING_CONTENT_KINDS
                    and ck != "gettext_po"
                    and "<" not in src
                    and not ctx.get("previous_candidate")
                    and not ctx.get("repair_guidance")
                ):
                    eligible.append(
                        {
                            "id": str(it["item_id"]),
                            "content_kind": ck,
                            "context_hint": str(ctx.get("context_hint") or ""),
                            "source_nb": src,
                        }
                    )
            if len(eligible) < 2:
                return {}
            tr_map, batch_usd, b_model, b_route = self._translate_strings_batch_live(
                job_id=job_id,
                target_site_id=target_site_id,
                entries=eligible,
                actor_name=actor_obj.name,
                batch_size=self.config.ui_strings_per_call,
            )
            per_item_usd = batch_usd / max(1, len(tr_map))
            return {iid: (txt, per_item_usd, b_model, b_route) for iid, txt in tr_map.items()}

        def _run_group(group: list[dict[str, Any]], *, allow_parallel: bool) -> None:
            nonlocal processed, total_spent, paused_for_budget
            if not group or paused_for_budget:
                return
            if live_mode:
                can_go, reason = self.budget.can_spend(job_id=job_id, job_cap_usd=budget_cap)
                if not can_go:
                    paused_for_budget = True
                    self.store.update_job_status(
                        job_id,
                        status="paused_budget",
                        spent_usd=total_spent,
                        error_message=reason,
                    )
                    return

            pretranslated_map: dict[str, tuple[str, float, str, str]] = {}
            try:
                pretranslated_map = _prebatch_plain_strings(group)
            except ModelRouteError:
                pretranslated_map = {}

            if allow_parallel and workers > 1 and len(group) > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = []
                    for it in group:
                        self.store.heartbeat(job_id, worker_id)
                        futs.append(
                            pool.submit(
                                self._process_single_item,
                                job_id=job_id,
                                target_site_id=target_site_id,
                                item=it,
                                live_mode=live_mode,
                                actor_name=actor_obj.name,
                                legal_replacements=legal_replacements,
                                pretranslated=pretranslated_map.get(str(it["item_id"])),
                            )
                        )
                    for idx, fut in enumerate(as_completed(futs), 1):
                        total_spent += float(fut.result() or 0.0)
                        processed += 1
                        if idx % 10 == 0:
                            self.store.heartbeat(job_id, worker_id)
                return

            for it in group:
                self.store.heartbeat(job_id, worker_id)
                if live_mode:
                    can_go, reason = self.budget.can_spend(job_id=job_id, job_cap_usd=budget_cap)
                    if not can_go:
                        paused_for_budget = True
                        self.store.update_job_status(
                            job_id,
                            status="paused_budget",
                            spent_usd=total_spent,
                            error_message=reason,
                        )
                        return
                total_spent += self._process_single_item(
                    job_id=job_id,
                    target_site_id=target_site_id,
                    item=it,
                    live_mode=live_mode,
                    actor_name=actor_obj.name,
                    legal_replacements=legal_replacements,
                    pretranslated=pretranslated_map.get(str(it["item_id"])),
                )
                processed += 1

        # Pass A runs first (populates entity_coherence), then Pass B (consumes entity_coherence)
        _run_group(pass_a, allow_parallel=True)
        _run_group(pass_b, allow_parallel=True)

        counts = self.store.recompute_job_counts(job_id)
        if not paused_for_budget:
            remaining = len(self.store.list_items(job_id, status="pending"))
            if remaining > 0:
                next_status = "queued"
            elif counts["flagged_items"] > 0 or len(self.store.list_reviews(job_id, decision="pending")) > 0:
                next_status = "awaiting_review"
            else:
                next_status = "completed"
            self.store.update_job_status(job_id, status=next_status, spent_usd=total_spent)

        return {
            "ok": True,
            "job_id": job_id,
            "processed": processed,
            "paused_for_budget": paused_for_budget,
            "job": self.store.get_job(job_id),
            "counts": counts,
        }

    def requeue_flagged(
        self,
        *,
        job_id: str,
        statuses: Sequence[str] = ("needs_review", "failed", "rejected"),
        item_ids: Sequence[str] | None = None,
        extra_guidance: str = "",
        actor: str | Actor | None = "agent",
    ) -> dict[str, Any]:
        """Re-queue flagged/failed/rejected items for a targeted self-repair wave."""
        _require_i18n_run(actor)
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job_not_found", "job_id": job_id}
        requeued = self.store.requeue_items(
            job_id,
            statuses=statuses,
            item_ids=item_ids,
            extra_guidance=extra_guidance,
        )
        return {
            "ok": True,
            "job_id": job_id,
            "requeued_count": len(requeued),
            "item_ids": [str(r["item_id"]) for r in requeued],
            "job": self.store.get_job(job_id),
        }

    def status(self, *, job_id: str, actor: str | Actor | None = "agent") -> dict[str, Any]:
        _require_i18n_read(actor)
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job_not_found", "job_id": job_id}
        reviews = self.store.list_reviews(job_id)
        sample_reviews = [r for r in reviews if r["sample_bucket"] == "random_sample"]
        decided_samples = [r for r in sample_reviews if r["decision"] != "pending"]
        defective_samples = [
            r for r in decided_samples if r["decision"] in {"rejected", "edited"}
        ]
        sample_defect_rate = (
            round(len(defective_samples) / len(decided_samples), 4) if decided_samples else 0.0
        )
        gate_exceeded = (
            len(decided_samples) > 0
            and sample_defect_rate > self.config.qa.max_sample_defect_rate
        )
        return {
            "ok": True,
            "job": job,
            "reviews_total": len(reviews),
            "reviews_pending": sum(1 for r in reviews if r["decision"] == "pending"),
            "sample_decided": len(decided_samples),
            "sample_defect_rate": sample_defect_rate,
            "sample_defect_gate_exceeded": gate_exceeded,
            "waves": self.store.list_waves(job_id),
            "budget": self.budget.status(job_id=job_id, job_cap_usd=float(job["budget_cap_usd"])),
        }

    def review_export(
        self,
        *,
        job_id: str,
        actor: str | Actor | None = "jonatan",
        fmt: str = "csv",
    ) -> dict[str, Any]:
        """Export mandatory + random-sample + flagged review bundle (CSV or JSON)."""
        _require_i18n_read(actor)
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job_not_found", "job_id": job_id}
        reviews = self.store.list_reviews(job_id)
        rows: list[dict[str, Any]] = []
        for rev in reviews:
            item = self.store.get_item(str(rev["item_id"]))
            if item is None:
                continue
            rows.append(
                {
                    "review_id": rev["review_id"],
                    "item_id": item["item_id"],
                    "sample_bucket": rev["sample_bucket"],
                    "entity_type": item["entity_type"],
                    "source_entity_id": item["source_entity_id"],
                    "sku": item["sku"],
                    "field_path": item["field_path"],
                    "source_nb": item["source_text"],
                    "candidate_da": item["translated_text"],
                    "critic_score": item["critic_score"],
                    "validator_errors": json.loads(item["validator_errors_json"] or "[]"),
                    "decision": rev["decision"],
                    "edited_text": rev["edited_text"],
                    "defect_tags": json.loads(rev["defect_tags_json"] or "[]"),
                    "note": rev["note"],
                }
            )
        if fmt == "json":
            return {"ok": True, "job_id": job_id, "count": len(rows), "rows": rows}

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "review_id",
                "sample_bucket",
                "entity_type",
                "source_entity_id",
                "sku",
                "field_path",
                "source_nb",
                "candidate_da",
                "critic_score",
                "validator_errors",
                "decision",
                "edited_text",
                "defect_tags",
                "note",
            ]
        )
        for r in rows:
            cells = [
                str(r["review_id"]),
                str(r["sample_bucket"]),
                str(r["entity_type"]),
                str(r["source_entity_id"]),
                str(r["sku"]),
                str(r["field_path"]),
                str(r["source_nb"]),
                str(r["candidate_da"]),
                "" if r["critic_score"] is None else str(r["critic_score"]),
                "; ".join(r["validator_errors"]),
                str(r["decision"]),
                str(r["edited_text"]),
                ",".join(r["defect_tags"]),
                str(r["note"]),
            ]
            safe = [("'" + c if c and c[0] in ("=", "+", "-", "@") else c) for c in cells]
            writer.writerow(safe)
        return {"ok": True, "job_id": job_id, "count": len(rows), "csv": buf.getvalue()}

    def review_import(
        self,
        *,
        job_id: str,
        decisions: Sequence[dict[str, Any]],
        actor: str | Actor | None = "jonatan",
        lock_tm: bool = True,
    ) -> dict[str, Any]:
        """Apply human editorial review decisions and lock approved/edited DK strings in TM."""
        actor_obj = _require_i18n_review(actor)
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job_not_found", "job_id": job_id}

        applied = 0
        for row in decisions:
            rid = str(row.get("review_id") or "").strip()
            dec = str(row.get("decision") or "").strip().lower()
            if not rid or dec not in {"approved", "edited", "rejected"}:
                continue
            raw_tags = row.get("defect_tags") or []
            if isinstance(raw_tags, str):
                tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
            else:
                tags = [str(t).strip() for t in raw_tags if str(t or "").strip()]
            res = self.store.decide_review(
                rid,
                decision=dec,
                reviewer=actor_obj.name,
                edited_text=str(row["edited_text"]) if row.get("edited_text") is not None else None,
                defect_tags=tags,
                note=str(row.get("note") or ""),
                lock_tm=lock_tm,
            )
            if res is not None:
                applied += 1

        pending_reviews = self.store.list_reviews(job_id, decision="pending")
        if not pending_reviews:
            self.store.update_job_status(job_id, status="completed")
        st = self.status(job_id=job_id, actor=actor_obj)
        return {
            "ok": True,
            "job_id": job_id,
            "applied": applied,
            "pending_reviews": len(pending_reviews),
            "sample_defect_rate": st["sample_defect_rate"],
            "sample_defect_gate_exceeded": st["sample_defect_gate_exceeded"],
        }

    def scan_assets(
        self,
        *,
        site_id: str = "azom-no",
        media_records: Sequence[dict[str, Any]] | None = None,
        directory: Path | None = None,
        actor: str | Actor | None = "jonatan",
    ) -> dict[str, Any]:
        _require_i18n_read(actor)
        if media_records is not None:
            return scan_media_records(media_records, site_id=site_id)
        if directory is not None:
            return scan_directory_assets(directory, site_id=site_id)
        return scan_media_records([], site_id=site_id)

    def budget_summary(
        self,
        *,
        job_id: str | None = None,
        actor: str | Actor | None = "jonatan",
    ) -> dict[str, Any]:
        _require_i18n_read(actor)
        return self.budget.status(job_id=job_id)
