"""Comprehensive tests for Phase 3 Danish Localization, TM, QA & Eval Engine."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from ecom_ops.budget import budget_status
from ecom_ops.i18n import (
    DANISH_PLURAL_FORMS,
    CriticResult,
    I18nBudgetTracker,
    I18nStore,
    LocalizationService,
    TokenBucketPacer,
    canonical_sha256,
    check_html_tag_parity,
    classify_legal_template,
    compute_tm_key,
    convert_nok_to_dkk,
    evaluate_with_critic,
    export_manifest_csv,
    extract_elementor_segments,
    extract_html_segments,
    format_dkk_display,
    i18n_live_enabled,
    load_glossary,
    load_legal_template,
    load_localization_config,
    load_market_pack,
    localize_product_pricing,
    mask_placeholders,
    mock_translate_nb_to_da,
    parse_po_file,
    reassemble_elementor_segments,
    reassemble_html_segments,
    render_po_file,
    run_i18n_eval,
    scan_directory_assets,
    scan_media_records,
    select_glossary_for_text,
    unmask_placeholders,
    validate_translation,
    verify_placeholders,
)
from ecom_ops.model_router.profiles import (
    load_profiles,
    reset_profile_cache_for_tests,
    resolve_mounts_for_execution,
)
from ecom_ops.rbac import AccessDenied
from ecom_ops.telemetry import Telemetry

# --------------------------------------------------------------------------- #
# 1. Model Profiles, Prompts, Configs, Legal Templates & Isolated Budget
# --------------------------------------------------------------------------- #


def test_i18n_model_profiles_isolated_from_global_route_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    reset_profile_cache_for_tests()

    catalog = load_profiles(force=True)
    assert len(catalog.profiles) == 12

    for pid in ("i18n_translate_copy", "i18n_translate_strings", "i18n_qa_critic"):
        prof = catalog.profiles[pid]
        assert prof.use_global_route_order is False
        assert prof.untrusted_data_isolation is True
        assert prof.fallback_policy.batch_mode is True
        assert prof.runtime_policy_mode == "none"

        # Even when global order puts chatgpt_oauth first, i18n profiles stay on OpenRouter quality models
        slots, allow_fb = resolve_mounts_for_execution(
            prof,
            route_order_list=["chatgpt_oauth", "xai_grok_build", "xai_api_key", "openrouter"],
        )
        assert allow_fb is True
        assert slots[0].route_id == "openrouter"
        assert all(s.route_id != "chatgpt_oauth" for s in slots)

    # Translator uses Claude Sonnet while critic uses a different model family (GPT-6.2-sol)
    assert catalog.profiles["i18n_translate_copy"].mounts[0].model_id == "anthropic/claude-sonnet-5.5"
    assert catalog.profiles["i18n_qa_critic"].mounts[0].model_id == "openai/gpt-6.2-sol"


def test_i18n_configs_and_legal_templates_load() -> None:
    cfg = load_localization_config()
    assert cfg.source_market == "no"
    assert cfg.target_market == "dk"
    assert cfg.budgets.per_job_usd_cap == 50.0
    assert cfg.budgets.monthly_usd_cap == 75.0
    assert cfg.qa.sample_rate == 0.15

    gl = load_glossary()
    assert gl.version == "1.0"
    assert "Apple CarPlay" in gl.do_not_translate
    assert gl.preferred_terms["skjerm"] == "skærm"
    assert gl.false_friends["rask"]["use_instead"] == "hurtig"
    subset = select_glossary_for_text("Trådløs Apple CarPlay skjerm med enkel montering", gl)
    assert "skjerm" in subset["preferred_terms"]
    assert "Apple CarPlay" in subset["do_not_translate"]

    mp = load_market_pack("dk")
    assert mp.currency == "DKK"
    assert mp.vat_percent == 25
    assert mp.withdrawal_days == 14
    assert mp.statutory_claim_years == 2
    assert "MobilePay" in mp.allowed_payments
    assert "Vipps" in mp.forbidden_payments
    assert "DAO" in mp.allowed_carriers

    for tpl_name in (
        "handelsbetingelser",
        "fortrydelsesret",
        "privatlivspolitik",
        "frakt_og_levering",
        "om_os",
    ):
        html = load_legal_template(tpl_name)
        assert "azom.dk" in html
        # Templates pass validation when unresolved placeholders are explicitly allowed during drafting
        val = validate_translation(
            "Kjøpsvilkår",
            html,
            content_kind="legal_page",
            allow_unresolved_placeholders=True,
            check_spec_invariance=False,
        )
        assert val.ok, f"Template {tpl_name} failed validation: {val.hard_errors}"

    assert classify_legal_template(slug="kjopsvilkar") == "handelsbetingelser"
    assert classify_legal_template(title="Angrerett og retur") == "fortrydelsesret"
    assert classify_legal_template(slug="personvernerklaering") == "privatlivspolitik"
    assert classify_legal_template(slug="frakt-og-levering") == "frakt_og_levering"
    assert classify_legal_template(slug="om-oss") == "om_os"
    assert classify_legal_template(slug="carplay-volvo-xc60") is None


def test_i18n_budget_isolated_from_live_openrouter_cap_and_fail_closed_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tel = Telemetry(path=tmp_path / "telemetry.jsonl")
    tracker = I18nBudgetTracker(telemetry=tel)

    tracker.record_call(
        action="llm_i18n_translate",
        site="azom-dk-staging",
        job_id="i18n-111111111111",
        estimated_usd=42.5,
        prompt_tokens=200_000,
        completion_tokens=150_000,
        model="anthropic/claude-sonnet-5.5",
        route_id="openrouter_api_key",
        profile_id="i18n_translate_copy",
    )

    # Live support $100 OpenRouter cap MUST remain $0.00!
    assert tel.sum_cost_usd() == 0.0
    live_st = budget_status(telemetry=tel)
    assert live_st["used_usd"] == 0.0
    assert live_st["near_cap"] is False

    # Isolated i18n budget sees the spend and enforces per-job cap
    st = tracker.status(job_id="i18n-111111111111", job_cap_usd=50.0)
    assert st["allowed"] is True
    assert st["near_cap"] is True
    assert st["job_usd"] == pytest.approx(42.5)

    tracker.record_call(
        action="llm_i18n_critic",
        site="azom-dk-staging",
        job_id="i18n-111111111111",
        estimated_usd=10.0,
        model="openai/gpt-6.2-sol",
        route_id="openrouter_api_key",
        profile_id="i18n_qa_critic",
    )
    allowed, reason = tracker.can_spend(job_id="i18n-111111111111", job_cap_usd=50.0)
    assert allowed is False
    assert reason == "i18n_job_usd_cap"

    # Fail-closed live gate checks
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_I18N_LIVE_ENABLED", "1")
    monkeypatch.delenv("AZOM_I18N_KILL", raising=False)
    assert i18n_live_enabled() is False

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert i18n_live_enabled() is True

    monkeypatch.setenv("AZOM_I18N_KILL", "1")
    assert i18n_live_enabled() is False


def test_token_bucket_pacer_enforces_rpm_tpm_and_retry_after() -> None:
    now = [100.0]
    slept: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    pacer = TokenBucketPacer(
        rpm_limit=2,
        tpm_limit=1000,
        base_backoff_s=2.0,
        max_backoff_s=10.0,
        clock=fake_clock,
        sleep_fn=fake_sleep,
        jitter_fn=lambda a, b: 0.25,
    )
    assert pacer.acquire(400) == 0.0
    assert pacer.acquire(400) == 0.0
    # Third call exceeds RPM=2 and TPM=1000 -> must wait
    waited = pacer.acquire(400)
    assert waited > 0.0
    assert pacer.total_acquires == 3

    cd = pacer.record_rate_limit(retry_after_s=5.0)
    assert cd == pytest.approx(5.25)
    waited_rl = pacer.acquire(100)
    assert waited_rl >= 5.25


# --------------------------------------------------------------------------- #
# 2. Deterministic NOK -> DKK Pricing & Omnibus Launch Guard
# --------------------------------------------------------------------------- #


def test_deterministic_pricing_omnibus_and_locks() -> None:
    assert convert_nok_to_dkk("1499", fx_rate=0.65, rounding="nearest_10_minus_1") == "969"
    assert convert_nok_to_dkk("2490", fx_rate=0.65, rounding="end_in_99") == "1599"
    assert format_dkk_display("1499") == "1.499 kr."
    assert format_dkk_display("1499.5") == "1.499,50 kr."

    # Omnibus launch guard strips cloned Norwegian sale_price
    res = localize_product_pricing(
        {"id": "10", "sku": "AZ-10", "regular_price": "2490", "sale_price": "1990"},
        fx_rate=0.65,
        clear_sale_on_launch=True,
    )
    assert res.regular_price == "1619"
    assert res.sale_price is None
    assert res.sale_stripped_by_omnibus is True
    assert res.to_woo_payload() == {"regular_price": "1619", "sale_price": ""}

    # Day-2 locked fields are never overwritten
    res_locked = localize_product_pricing(
        {"id": "10", "sku": "AZ-10", "regular_price": "2490", "sale_price": "1990"},
        locked_fields={"regular_price", "sale_price"},
    )
    assert res_locked.skipped_locked == ("regular_price", "sale_price")
    assert res_locked.to_woo_payload() == {}


# --------------------------------------------------------------------------- #
# 3. Structural Extractors (HTML/Gutenberg, Elementor JSON, PO, Placeholders)
# --------------------------------------------------------------------------- #


def test_html_gutenberg_and_placeholder_roundtrip() -> None:
    src = (
        '<!-- wp:paragraph {"className":"lead"} -->'
        '<p class="lead">Rask levering for <strong>BMW E90</strong> med [azom_badge id="1"]!</p>'
        "<!-- /wp:paragraph -->"
        '<img src="/img/cp.webp" alt="Trådløs CarPlay skjerm" />'
    )
    tpl, segs = extract_html_segments(src)
    assert '<!-- wp:paragraph {"className":"lead"} -->' in tpl
    assert 'src="/img/cp.webp"' in tpl
    assert len(segs) >= 3

    tr = {s.segment_id: mock_translate_nb_to_da(s.text, content_kind="plain") for s in segs}
    rebuilt = reassemble_html_segments(tpl, tr, segments=segs)
    assert '<!-- wp:paragraph {"className":"lead"} -->' in rebuilt
    assert '[azom_badge id="1"]' in rebuilt
    assert 'alt="Trådløs CarPlay skærm"' in rebuilt
    assert "Hurtig levering" in rebuilt
    val = validate_translation(src, rebuilt, content_kind="page_html")
    assert val.ok, val.hard_errors

    masked, ph_map = mask_placeholders("Ordre %1$s: %d varer ({total}) %%")
    assert "%1$s" not in masked
    assert unmask_placeholders(masked, ph_map) == "Ordre %1$s: %d varer ({total}) %%"
    ok, errs = verify_placeholders("Ordre %1$s (%d)", "Ordre %1$s (%d)")
    assert ok and not errs
    ok_bad, errs_bad = verify_placeholders("Ordre %1$s (%d)", "Ordre %1$s")
    assert not ok_bad and any("%d" in e for e in errs_bad)


def test_elementor_json_extract_reassemble_and_link_rewrite() -> None:
    el_data = [
        {
            "id": "sec1",
            "elType": "section",
            "settings": {"background_color": "#000000"},
            "elements": [
                {
                    "id": "w_head",
                    "elType": "widget",
                    "widgetType": "heading",
                    "settings": {
                        "title": "Enkel montering av CarPlay skjerm",
                        "link": {"url": "https://azom.no/butikk/carplay-skjerm/"},
                    },
                },
                {
                    "id": "w_tabs",
                    "elType": "widget",
                    "widgetType": "tabs",
                    "settings": {
                        "tabs": [
                            {
                                "tab_title": "Frakt og leveranse",
                                "tab_content": "<p>Rask levering på 1–3 virkedager.</p>",
                            }
                        ]
                    },
                },
            ],
        }
    ]
    raw_json = json.dumps(el_data, ensure_ascii=False)
    segs = extract_elementor_segments(raw_json)
    paths = [s.path for s in segs]
    assert "w_head.settings.title" in paths
    assert "w_tabs.settings.tabs[0].tab_title" in paths
    assert "w_tabs.settings.tabs[0].tab_content" in paths

    tr_map = {
        "w_head.settings.title": "Nem montering af CarPlay skærm",
        "w_tabs.settings.tabs[0].tab_title": "Fragt og levering",
        "w_tabs.settings.tabs[0].tab_content": "<p>Hurtig levering på 1–3 hverdage.</p>",
    }
    out_json = reassemble_elementor_segments(
        raw_json,
        tr_map,
        slug_map={"/butikk/carplay-skjerm/": "/butik/carplay-skaerm/"},
        source_host="azom.no",
        target_host="azom.dk",
    )
    parsed = json.loads(out_json)
    head = parsed[0]["elements"][0]["settings"]
    assert head["title"] == "Nem montering af CarPlay skærm"
    assert head["link"]["url"] == "https://azom.dk/butik/carplay-skaerm/"
    assert parsed[0]["settings"]["background_color"] == "#000000"


def test_po_file_parse_and_render_with_msgctxt_and_danish_plurals() -> None:
    po_src = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Language: nb_NO\\n"\n'
        '\n'
        '#. translators: %d is product count\n'
        'msgctxt "cart summary"\n'
        'msgid "%d item in cart"\n'
        'msgid_plural "%d items in cart"\n'
        'msgstr[0] "%d vare i handlekurven"\n'
        'msgstr[1] "%d varer i handlekurven"\n'
    )
    entries = parse_po_file(po_src)
    assert len(entries) == 2
    assert entries[1].msgctxt == "cart summary"
    assert entries[1].msgid_plural == "%d items in cart"
    entries[1].msgstr_plural[0] = "%d vare i indkøbskurven"
    entries[1].msgstr_plural[1] = "%d varer i indkøbskurven"

    rendered = render_po_file(entries, locale="da_DK")
    assert "Language: da_DK" in rendered
    assert f"Plural-Forms: {DANISH_PLURAL_FORMS}" in rendered
    assert 'msgctxt "cart summary"' in rendered
    reparsed = parse_po_file(rendered)
    assert reparsed[1].msgstr_plural[1] == "%d varer i indkøbskurven"


# --------------------------------------------------------------------------- #
# 4. SQLite TM Store, Day-2 Locked-Field Sync & Full LocalizationService Flow
# --------------------------------------------------------------------------- #


def test_store_tm_day2_locks_and_service_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))

    tel = Telemetry(path=tmp_path / "tel.jsonl")
    store = I18nStore(data_dir=tmp_path / "data")
    svc = LocalizationService(store=store, telemetry=tel)

    # Jonatan (viewer) cannot run translation jobs, but can plan & review
    plan1 = svc.plan(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        actor="jonatan",
        mode="full",
        items=[
            {
                "entity_type": "product",
                "source_entity_id": "101",
                "sku": "AZ-GOLF7",
                "field_path": "description",
                "source_text": "<p>Trådløs Apple CarPlay skjerm for VW Golf 7 (2013-2019) med enkel montering og rask levering.</p>",
                "context": {"content_kind": "product_desc", "is_top_product": True},
            },
            {
                "entity_type": "legal_page",
                "source_entity_id": "201",
                "field_path": "content",
                "source_text": "Kjøpsvilkår",
                "context": {"content_kind": "legal_page", "legal_template": "handelsbetingelser"},
            },
            {
                "entity_type": "product",
                "source_entity_id": "102",
                "sku": "AZ-DAB-1",
                "field_path": "short_description",
                "source_text": "Kompakt DAB+ adapter med enkel montering og fri frakt.",
                "context": {"content_kind": "product_desc"},
            },
        ],
    )
    assert plan1["ok"] is True
    job1_id = plan1["job"]["job_id"]
    assert plan1["planned_items"] == 3

    with pytest.raises(AccessDenied):
        svc.run(job_id=job1_id, actor="jonatan")

    run1 = svc.run(
        job_id=job1_id,
        actor="agent",
        legal_replacements={
            "{{AZOM_DK_COMPANY_NAME}}": "Azom Denmark ApS",
            "{{AZOM_DK_CVR}}": "12345678",
        },
    )
    assert run1["ok"] is True
    assert run1["processed"] == 3
    assert tel.sum_cost_usd() == 0.0  # OpenRouter live cap untouched

    # Export review bundle (mandatory top product + legal page must be present)
    exp_json = svc.review_export(job_id=job1_id, actor="jonatan", fmt="json")
    assert exp_json["count"] >= 2
    exp_csv = svc.review_export(job_id=job1_id, actor="jonatan", fmt="csv")
    assert "review_id,sample_bucket" in exp_csv["csv"]

    # Jonatan edits & approves the top product -> locks it in TM (human_locked=1)
    top_review = next(r for r in exp_json["rows"] if r["source_entity_id"] == "101")
    custom_da = (
        "<p>Trådløs Apple CarPlay skærm til VW Golf 7 (2013-2019) — håndredigeret dansk tekst med "
        "nem montering og hurtig levering.</p>"
    )
    imp = svc.review_import(
        job_id=job1_id,
        actor="jonatan",
        decisions=[
            {
                "review_id": top_review["review_id"],
                "decision": "edited",
                "edited_text": custom_da,
                "note": "Godkendt af dansk redaktør",
            }
        ],
        lock_tm=True,
    )
    assert imp["ok"] is True
    assert imp["applied"] == 1

    # Day-2 incremental plan:
    # - 101 source UNCHANGED -> skipped_locked (preserves Jonatan's Danish copy)
    # - 102 source UNCHANGED -> tm_hit (0 tokens)
    plan2 = svc.plan(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        actor="agent",
        mode="incremental",
        items=[
            {
                "entity_type": "product",
                "source_entity_id": "101",
                "sku": "AZ-GOLF7",
                "field_path": "description",
                "source_text": "<p>Trådløs Apple CarPlay skjerm for VW Golf 7 (2013-2019) med enkel montering og rask levering.</p>",
                "context": {"content_kind": "product_desc"},
            },
            {
                "entity_type": "product",
                "source_entity_id": "102",
                "sku": "AZ-DAB-1",
                "field_path": "short_description",
                "source_text": "Kompakt DAB+ adapter med enkel montering og fri frakt.",
                "context": {"content_kind": "product_desc"},
            },
        ],
    )
    assert plan2["locked_skips"] == 1
    assert plan2["tm_hits"] == 1
    assert plan2["estimated_tokens"] == 0
    items2 = store.list_items(plan2["job"]["job_id"])
    item_101 = next(i for i in items2 if i["source_entity_id"] == "101")
    assert item_101["status"] == "skipped_locked"
    assert item_101["translated_text"] == custom_da

    # Day-2 incremental plan when locked source 101 CHANGES -> flagged needs_review, NEVER silently overwritten!
    plan3 = svc.plan(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        actor="agent",
        mode="incremental",
        items=[
            {
                "entity_type": "product",
                "source_entity_id": "101",
                "sku": "AZ-GOLF7",
                "field_path": "description",
                "source_text": "<p>OPPDATERT: Trådløs Apple CarPlay skjerm for VW Golf 7 (2013-2019) med 64GB.</p>",
                "context": {"content_kind": "product_desc"},
            }
        ],
    )
    assert plan3["locked_diffs_flagged"] == 1
    item3 = store.list_items(plan3["job"]["job_id"])[0]
    assert item3["status"] == "needs_review"
    assert item3["translated_text"] == custom_da


def test_tm_human_locked_refuses_overwrite_without_force(tmp_path: Path) -> None:
    store = I18nStore(data_dir=tmp_path)
    src = "Fri frakt i hele landet"
    key = compute_tm_key(
        source_lang="nb",
        target_lang="da",
        content_kind="ui",
        glossary_version="1.0",
        prompt_version="1.0",
        source_sha256=canonical_sha256(src),
    )
    store.upsert_tm(
        tm_key=key,
        source_lang="nb",
        target_lang="da",
        content_kind="ui",
        source_sha256=canonical_sha256(src),
        source_text=src,
        translated_text="Fri fragt i hele Danmark",
        glossary_version="1.0",
        prompt_version="1.0",
        human_locked=True,
        locked_by="jonatan",
    )
    # Automated overwrite attempt without force_locked keeps locked translation
    kept = store.upsert_tm(
        tm_key=key,
        source_lang="nb",
        target_lang="da",
        content_kind="ui",
        source_sha256=canonical_sha256(src),
        source_text=src,
        translated_text="Gratis levering overalt",
        glossary_version="1.0",
        prompt_version="1.0",
    )
    assert kept["translated_text"] == "Fri fragt i hele Danmark"
    assert kept["human_locked"] == 1


# --------------------------------------------------------------------------- #
# 5. Stage 2 Critic, Asset Scanner & i18n-eval CI Gate
# --------------------------------------------------------------------------- #


def test_critic_mock_flags_bokmal_and_passes_idiomatic_danish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    good = evaluate_with_critic(
        "Rask levering og enkel montering av CarPlay skjerm.",
        "Hurtig levering og nem montering af CarPlay skærm.",
        content_kind="product_desc",
    )
    assert good.ok is True
    assert good.naturalness_score >= 4.0
    assert good.bokmal_bleed is False

    bad = evaluate_with_critic(
        "Rask levering med Vipps og 5 års reklamasjonsrett.",
        "Rask levering med Vipps og 5 års reklamasjonsrett.",
        content_kind="product_desc",
    )
    assert bad.ok is False
    assert bad.bokmal_bleed is True
    assert bad.market_compliance_ok is False


def _fake_png_bytes(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"


def test_visual_and_pdf_asset_scanner(tmp_path: Path) -> None:
    # Create synthetic banner PNG + installation PDF + clean product photo
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "hero-gratis-frakt-banner.png").write_bytes(_fake_png_bytes(1200, 300))
    (uploads / "carplay-unit-front.png").write_bytes(_fake_png_bytes(800, 800))
    (uploads / "bruksanvisning-carplay-no.pdf").write_bytes(b"%PDF-1.4\n%fake\n")

    manifest_dir = scan_directory_assets(uploads, site_id="azom-no")
    assert manifest_dir["total_scanned"] == 3
    assert manifest_dir["flagged_count"] == 2
    assert manifest_dir["counts"]["pdfs"] == 1
    assert manifest_dir["counts"]["high"] == 2

    csv_text = export_manifest_csv(manifest_dir)
    assert "bruksanvisning-carplay-no.pdf" in csv_text
    assert "hero-gratis-frakt-banner.png" in csv_text

    manifest_records = scan_media_records(
        [
            {
                "id": 42,
                "source_url": "https://azom.no/wp-content/uploads/vipps-badge.png",
                "mime_type": "image/png",
                "alt_text": "Betal med Vipps — 5 års garanti",
                "width": 400,
                "height": 120,
            },
            {
                "id": 43,
                "source_url": "https://azom.no/wp-content/uploads/cable.jpg",
                "mime_type": "image/jpeg",
                "alt_text": "USB-C kabel",
                "width": 600,
                "height": 600,
            },
        ],
        site_id="azom-no",
    )
    assert manifest_records["flagged_count"] == 1
    assert manifest_records["items"][0]["asset_id"] == "42"
    assert manifest_records["items"][0]["priority"] == "high"


def test_i18n_eval_ci_gate_passes_above_95_percent() -> None:
    report = run_i18n_eval(allow_llm=False)
    assert report["n"] >= 18
    assert report["ok"] is True, f"i18n-eval failed: {report}"
    assert report["pass_rate"] >= 0.95

    # Lowercase Danish "nok" ("enough") must NOT trigger currency NOK false positive
    ok_danish = validate_translation(
        "Skjermen er stor nok til klar navigasjon.",
        "Skærmen er stor nok til tydelig navigation.",
        content_kind="product_desc",
    )
    assert ok_danish.ok, ok_danish.hard_errors


# --------------------------------------------------------------------------- #
# 6. Wave A Deep Engine Upgrades (Segmented Live, Batching, Self-Repair, Coherence, Pricing, Waves)
# --------------------------------------------------------------------------- #


def test_html_href_src_parity_and_coherence_drift_checks() -> None:
    ok_href, errs_href = check_html_tag_parity(
        '<p><a href="/produkt/a">Link</a><img src="/a.png" alt="A" /></p>',
        '<p><a href="/produkt/b">Link</a><img src="/b.png" alt="A" /></p>',
    )
    assert not ok_href
    assert any("html_href_mismatch" in e for e in errs_href)
    assert any("html_src_mismatch" in e for e in errs_href)

    val = validate_translation(
        "Trådløs CarPlay skjerm Volvo XC60",
        "Helt urelateret biltilbehør overskrift her",
        content_kind="seo_title",
        coherence_context={
            "canonical_da_title": "Trådløs Apple CarPlay skærm til Volvo XC60",
            "focus_keyword": "CarPlay skærm Volvo XC60",
        },
    )
    assert any("coherence_drift" in w for w in val.warnings)


def test_live_segmented_extraction_batching_and_po_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_I18N_LIVE_ENABLED", "1")
    monkeypatch.delenv("AZOM_I18N_KILL", raising=False)
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))

    captured_calls: list[dict[str, object]] = []

    class _FakeRes:
        prompt_tokens = 120
        completion_tokens = 90
        model = "anthropic/claude-sonnet-5.5"
        route_id = "openrouter_api_key"
        estimated_external_cost_usd = 0.002

    def fake_chat_completion(messages, *, profile_id=None, **kwargs):
        user_msg = messages[-1]["content"]
        captured_calls.append({"profile_id": profile_id, "user_msg": user_msg})

        if profile_id == "i18n_qa_critic":
            return (
                json.dumps(
                    {
                        "naturalness_score": 4.9,
                        "bokmal_bleed": False,
                        "swedish_bleed": False,
                        "terminology_ok": True,
                        "factual_ok": True,
                        "market_compliance_ok": True,
                        "issues": [],
                        "suggested_revision": "",
                    }
                ),
                0.001,
            )

        # Ensure raw Gutenberg comments and raw Elementor structural JSON NEVER reach the translator LLM!
        assert "<!-- wp:paragraph" not in user_msg
        assert '"elType"' not in user_msg

        # Extract JSON inside <<<UNTRUSTED_...>>> block
        m = user_msg.split("\n", 2)[-1]
        lines = [ln for ln in m.splitlines() if not ln.startswith("<<<")]
        payload = json.loads("\n".join(lines))
        if "items" in payload:
            out_items = [
                {
                    "id": row["id"],
                    "translated": mock_translate_nb_to_da(row["source_nb"], content_kind="plain"),
                }
                for row in payload["items"]
            ]
            return json.dumps({"items": out_items}, ensure_ascii=False), 0.002
        return (
            json.dumps(
                {
                    "translated": mock_translate_nb_to_da(payload["source_nb"], content_kind="plain"),
                    "notes": "",
                },
                ensure_ascii=False,
            ),
            0.002,
        )

    monkeypatch.setattr("ecom_ops.i18n.service.chat_completion", fake_chat_completion)
    monkeypatch.setattr("ecom_ops.i18n.service.get_last_result", lambda: _FakeRes())
    monkeypatch.setattr("ecom_ops.i18n.critic.chat_completion", fake_chat_completion)
    monkeypatch.setattr("ecom_ops.i18n.critic.get_last_result", lambda: _FakeRes())

    tel = Telemetry(path=tmp_path / "tel.jsonl")
    store = I18nStore(data_dir=tmp_path / "data")
    svc = LocalizationService(store=store, telemetry=tel)

    po_src = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Language: nb_NO\\n"\n\n'
        'msgctxt "btn"\n'
        'msgid "Add to cart"\n'
        'msgstr "Legg i handlekurv"\n\n'
        'msgid "%d item"\n'
        'msgid_plural "%d items"\n'
        'msgstr[0] "%d vare i handlekurven"\n'
        'msgstr[1] "%d varer i handlekurven"\n'
    )
    el_json = json.dumps(
        [
            {
                "id": "sec1",
                "elType": "section",
                "settings": {"padding": "20px"},
                "elements": [
                    {
                        "id": "w1",
                        "elType": "widget",
                        "settings": {
                            "title": "Enkel montering av CarPlay skjerm",
                            "link": {"url": "https://azom.no/butikk/"},
                        },
                    }
                ],
            }
        ],
        ensure_ascii=False,
    )

    plan = svc.plan(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        actor="agent",
        items=[
            # 3 plain UI strings -> should be batched into 1 i18n_translate_strings call!
            {"entity_type": "ui_string", "source_entity_id": "u1", "field_path": "label", "source_text": "Legg i handlekurv"},
            {"entity_type": "ui_string", "source_entity_id": "u2", "field_path": "label", "source_text": "Gå til kassen"},
            {"entity_type": "ui_string", "source_entity_id": "u3", "field_path": "label", "source_text": "Fri frakt"},
            # Gutenberg HTML -> segmented, comments never sent to LLM
            {
                "entity_type": "page",
                "source_entity_id": "p1",
                "field_path": "content",
                "source_text": '<!-- wp:paragraph --><p>Rask levering for <a href="/butikk/">CarPlay skjerm</a>.</p><!-- /wp:paragraph -->',
                "context": {"content_kind": "page_html"},
            },
            # Elementor JSON -> segmented, elType never sent to LLM
            {
                "entity_type": "elementor",
                "source_entity_id": "e1",
                "field_path": "_elementor_data",
                "source_text": el_json,
                "context": {"content_kind": "elementor_json", "slug_map": {"/butikk/": "/butik/"}},
            },
            # Gettext .po catalog -> parsed, batched, rendered with da_DK Plural-Forms
            {
                "entity_type": "po_entry",
                "source_entity_id": "theme-da",
                "field_path": "catalog",
                "source_text": po_src,
                "context": {"content_kind": "gettext_po"},
            },
            # Product pricing -> deterministic NOK->DKK + Omnibus strip, zero LLM calls
            {
                "entity_type": "product",
                "source_entity_id": "900",
                "sku": "AZ-900",
                "field_path": "pricing",
                "source_text": json.dumps({"id": "900", "sku": "AZ-900", "regular_price": "2490", "sale_price": "1990"}),
                "context": {"content_kind": "product_pricing"},
            },
        ],
    )
    job_id = plan["job"]["job_id"]
    run_res = svc.run(job_id=job_id, actor="agent", max_workers=2)
    assert run_res["ok"] is True
    assert run_res["processed"] == 7
    assert tel.sum_cost_usd() == 0.0  # Live OpenRouter $100 cap strictly untouched!

    # Verify batching: all 3 plain UI strings were translated together in ONE i18n_translate_strings call
    string_calls = [c for c in captured_calls if c["profile_id"] == "i18n_translate_strings"]
    assert any(
        "Legg i handlekurv" in str(c["user_msg"])
        and "Gå til kassen" in str(c["user_msg"])
        and "Fri frakt" in str(c["user_msg"])
        for c in string_calls
    )

    items_by_id = {it["source_entity_id"]: it for it in store.list_items(job_id)}
    assert "<!-- wp:paragraph -->" in items_by_id["p1"]["translated_text"]
    assert 'href="/butikk/"' in items_by_id["p1"]["translated_text"]
    assert "Hurtig levering" in items_by_id["p1"]["translated_text"]

    rebuilt_el = json.loads(items_by_id["e1"]["translated_text"])
    assert rebuilt_el[0]["elements"][0]["settings"]["title"] == "Nem montering av CarPlay skærm"
    assert rebuilt_el[0]["elements"][0]["settings"]["link"]["url"] == "https://azom.dk/butik/"

    assert f"Plural-Forms: {DANISH_PLURAL_FORMS}" in items_by_id["theme-da"]["translated_text"]
    assert "indkøbskurven" in items_by_id["theme-da"]["translated_text"]

    pricing_out = json.loads(items_by_id["900"]["translated_text"])
    assert pricing_out == {"regular_price": "1619", "sale_price": ""}


def test_self_repair_resets_state_validates_critic_suggestion_and_requeues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_I18N_LIVE_ENABLED", "1")
    monkeypatch.delenv("AZOM_I18N_KILL", raising=False)
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))

    seen_repair_feedback: list[dict[str, object]] = []
    translate_attempt = [0]

    class _FakeRes:
        prompt_tokens = 50
        completion_tokens = 40
        model = "anthropic/claude-sonnet-5.5"
        route_id = "openrouter_api_key"
        estimated_external_cost_usd = 0.001

    def fake_translate(messages, *, profile_id=None, **kwargs):
        translate_attempt[0] += 1
        user_msg = messages[-1]["content"]
        lines = [ln for ln in user_msg.split("\n", 2)[-1].splitlines() if not ln.startswith("<<<")]
        payload = json.loads("\n".join(lines))
        if "repair_feedback" in payload:
            seen_repair_feedback.append(payload["repair_feedback"])
        # Attempt 1: passes Stage 1, critic rejects with a POISONED suggested_revision ("rask levering")
        # Attempt 2: fails Stage 1 ("skjerm") -> MUST NOT retain stale val_ok=True from attempt 1!
        # Attempt 3: still fails Stage 1 -> ends in needs_review
        if translate_attempt[0] == 1:
            return json.dumps({"translated": "Hurtig levering til din bil.", "notes": ""}), 0.001
        return json.dumps({"translated": "Skjerm til bilen din.", "notes": ""}), 0.001

    def fake_critic(*args, **kwargs):
        return CriticResult(
            ok=False,
            naturalness_score=3.2,
            bokmal_bleed=False,
            swedish_bleed=False,
            terminology_ok=True,
            factual_ok=True,
            market_compliance_ok=True,
            issues=("tone_too_stiff",),
            suggested_revision="Rask levering til bilen din.",  # Poisoned Bokmål suggestion!
            provenance="live",
        )

    monkeypatch.setattr("ecom_ops.i18n.service.chat_completion", fake_translate)
    monkeypatch.setattr("ecom_ops.i18n.service.get_last_result", lambda: _FakeRes())
    monkeypatch.setattr("ecom_ops.i18n.service.evaluate_with_critic", fake_critic)

    store = I18nStore(data_dir=tmp_path / "data")
    svc = LocalizationService(store=store, telemetry=Telemetry(path=tmp_path / "tel.jsonl"))
    plan = svc.plan(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        actor="agent",
        items=[
            {
                "entity_type": "product",
                "source_entity_id": "55",
                "field_path": "short_description",
                "source_text": "Rask levering for bilen din.",
                "context": {"content_kind": "product_desc"},
            }
        ],
    )
    job_id = plan["job"]["job_id"]
    svc.run(job_id=job_id, actor="agent", max_workers=1)

    item = store.list_items(job_id)[0]
    # Poisoned critic suggestion MUST be rejected by Stage 1, and attempt 2/3 failure MUST NOT pass!
    assert item["status"] == "needs_review"
    assert len(seen_repair_feedback) >= 2
    assert seen_repair_feedback[0]["previous_candidate"] == "Hurtig levering til din bil."
    assert seen_repair_feedback[0]["suggested_revision"] == "Rask levering til bilen din."

    # Requeue flagged item + record wave telemetry
    rq = svc.requeue_flagged(
        job_id=job_id,
        extra_guidance="Brug udelukkende idiomatisk dansk uden bokmål.",
        actor="agent",
    )
    assert rq["ok"] is True and rq["requeued_count"] == 1
    requeued_item = store.get_item(item["item_id"])
    assert requeued_item is not None and requeued_item["status"] == "pending"
    assert "repair_guidance" in json.loads(requeued_item["context_json"])

    wave = store.record_wave(
        job_id=job_id,
        wave_number=1,
        stage="verify",
        status="needs_next_wave",
        coverage_pct=85.0,
        defect_count=1,
        readiness_score=84.5,
        unresolved_links=0,
    )
    assert wave["wave_id"].startswith("i18nw-")
    assert len(svc.status(job_id=job_id, actor="jonatan")["waves"]) == 1


def test_two_pass_entity_coherence_and_auto_legal_page_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))

    store = I18nStore(data_dir=tmp_path / "data")
    svc = LocalizationService(store=store, telemetry=Telemetry(path=tmp_path / "tel.jsonl"))

    plan = svc.plan(
        source_site_id="azom-no",
        target_site_id="azom-dk-staging",
        actor="agent",
        items=[
            # Pass B listed BEFORE Pass A in input — service MUST run Pass A first!
            {
                "entity_type": "product",
                "source_entity_id": "777",
                "field_path": "seo_title",
                "source_text": "Trådløs Apple CarPlay skjerm Volvo XC60 | Azom",
                "context": {"content_kind": "seo_title"},
            },
            {
                "entity_type": "product",
                "source_entity_id": "777",
                "field_path": "name",
                "source_text": "Trådløs Apple CarPlay skjerm til Volvo XC60",
                "context": {"content_kind": "product_title"},
            },
            # Page without manual legal_template -> auto-detected from slug!
            {
                "entity_type": "page",
                "source_entity_id": "888",
                "field_path": "content",
                "source_text": "<p>Frakt med Posten og Bring.</p>",
                "context": {"slug": "frakt-og-levering", "title": "Frakt og levering"},
            },
        ],
    )
    job_id = plan["job"]["job_id"]
    res = svc.run(
        job_id=job_id,
        actor="agent",
        legal_replacements={"{{AZOM_DK_CVR}}": "12345678", "{{AZOM_DK_COMPANY_NAME}}": "Azom DK ApS"},
    )
    assert res["ok"] is True

    coh = store.get_coherence(site_id="azom-dk-staging", entity_type="product", source_entity_id="777")
    assert coh is not None
    assert coh["canonical_da_title"] == "Trådløs Apple CarPlay skærm til Volvo XC60"
    assert coh["canonical_da_slug"] == "traadloes-apple-carplay-skaerm-til-volvo-xc60"

    legal_item = next(i for i in store.list_items(job_id) if i["source_entity_id"] == "888")
    shipping = legal_item["translated_text"]
    assert "DHL Home Delivery" in shipping and "FedEx Express Home Delivery" in shipping
    assert "Gratis hjemmelevering i hele Danmark" in shipping
    assert "intet minimumskøb og ingen fragttillæg" in shipping
    assert "5–7 hverdage" in shipping and "<strong>0 kr.</strong>" in shipping
    for legacy in ("699 kr", "99 kr.", "pakkeshop", "Posten", "Bring", "1–3 hverdage"):
        assert legacy not in shipping
    assert legal_item["status"] == "needs_review"  # Mandatory human review for legal pages!


def test_dk_templates_consistent_and_current():
    tpl_dir = Path(__file__).resolve().parents[1] / "config" / "i18n" / "templates" / "da_dk"
    om_os = (tpl_dir / "om_os.html").read_text(encoding="utf-8")
    privacy = (tpl_dir / "privatlivspolitik.html").read_text(encoding="utf-8")
    terms = (tpl_dir / "handelsbetingelser.html").read_text(encoding="utf-8")

    assert "5–7 hverdage" in om_os
    for stale in ("1–3 hverdage", "GLS", "PostNord", "DAO", "Klarna", "MobilePay"):
        assert stale not in om_os
        assert stale not in privacy
    assert "DHL Home Delivery" in privacy and "FedEx Express Home Delivery" in privacy
    assert "klageportal" not in terms.lower()
    market_yaml = (tpl_dir.parents[1] / "market_dk.yaml").read_text(encoding="utf-8")
    assert "support_email: info@azom.dk" in market_yaml
    for html_file in tpl_dir.glob("*.html"):
        text = html_file.read_text(encoding="utf-8")
        assert "support@azom.dk" not in text, html_file.name
        assert "info@azom.dk" in text, html_file.name
