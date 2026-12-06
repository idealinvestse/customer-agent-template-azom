"""Tests for Companion Bridge v2.3.0 i18n endpoints, packaging, mock transport, and write gates."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.integrations.wp import bridge_client as bc

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BRIDGE_DIR = _REPO_ROOT / "wordpress-plugin" / "azom-ops-bridge"


def _load_bridge_builder() -> Any:
    path = _REPO_ROOT / "bin" / "build-wp-bridge-plugin.py"
    spec = importlib.util.spec_from_file_location("build_wp_bridge_plugin_i18n_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bridge_v230_packager_includes_class_i18n_and_static_contracts() -> None:
    mod = _load_bridge_builder()
    assert mod.expected_bridge_version() == "2.3.0"
    assert "includes/class-i18n.php" in mod._REQUIRED_FILES

    check = mod.validate_plugin_source(_BRIDGE_DIR)
    assert check["ok"] is True
    assert check["version"] == "2.3.0"
    assert check["php_files"] == 13
    assert check["violations"] == []

    raw_zip, meta = mod.build_plugin_zip_bytes(_BRIDGE_DIR)
    assert meta["ok"] is True
    assert meta["version"] == "2.3.0"
    assert meta["php_files"] == 13
    assert "azom-ops-bridge/includes/class-i18n.php" in meta["files"]

    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        assert zf.testzip() is None
        manifest = json.loads(zf.read("azom-ops-bridge/manifest.json").decode("utf-8"))
        assert manifest["version"] == "2.3.0"
        assert "includes/class-i18n.php" in manifest["files_sha256"]

    main_php = (_BRIDGE_DIR / "azom-ops-bridge.php").read_text(encoding="utf-8")
    health_php = (_BRIDGE_DIR / "includes" / "class-health.php").read_text(encoding="utf-8")
    snaps_php = (_BRIDGE_DIR / "includes" / "class-snapshots.php").read_text(encoding="utf-8")
    i18n_php = (_BRIDGE_DIR / "includes" / "class-i18n.php").read_text(encoding="utf-8")

    assert "require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-i18n.php';" in main_php
    for route in (
        "/i18n/elementor/list",
        "/i18n/elementor",
        "/i18n/elementor/apply",
        "/i18n/site-strings",
        "/i18n/site-strings/apply",
        "/i18n/packs",
        "/i18n/packs/install",
        "/i18n/catalog",
        "/i18n/catalog/apply",
    ):
        assert f"'{route}'" in main_php
    assert main_php.count("[Azom_Ops_Bridge_Auth::class, 'verify_request']") >= 56

    for cap in ("i18n_elementor", "i18n_elementor_list", "i18n_site_strings", "i18n_packs", "i18n_catalog"):
        assert f"'{cap}'" in health_php
    assert "'max_i18n_catalog_bytes'" in health_php
    assert "'max_i18n_elementor_patches'" in health_php
    assert "Azom_Ops_Bridge_I18n::rollback_snapshot" in snaps_php

    # Static security invariants in class-i18n.php
    assert mod._ABSPATH_RE.search(i18n_php) is not None
    code_only = mod._strip_php_comments_and_strings(i18n_php)
    assert mod._BANNED_PHP_RE.search(code_only) is None
    for token in (
        "DENIED_SECRET_KEY_RE",
        "sanitize_block_html_value",
        "invalid_block_comment",
        "pack_unavailable",
        "translations_api",
        "msgid_plural",
        "Plural-Forms: nplurals=2; plural=(n != 1);",
        "handle_elementor_list",
        "_elementor_element_cache",
        "link.url",
        "seo_globals",
        "woo_store_strings",
        "is_allowed_catalog_rollback_path",
        "invalid_rollback_path",
        "forbidden_elementor_field",
        "forbidden_theme_mod",
        "forbidden_woo_email_option",
        "forbidden_woo_email_field",
        "WP_Translation_File_MO",
        "WP_Translation_File_PHP",
        "0x950412de",
        "rollback_snapshot",
    ):
        assert token in i18n_php


def test_in_memory_bridge_i18n_elementor_apply_guards_and_rollback() -> None:
    tr = bc.InMemoryWpBridgeTransport(site_id="azom-dk", base_url="https://azom.dk")
    client = bc.WpBridgeClient(site_id="azom-dk", transport=tr)

    health = client.health()
    assert health["bridge_version"] == "2.3.0"
    for cap in ("i18n_elementor", "i18n_site_strings", "i18n_packs", "i18n_catalog"):
        assert cap in health["capabilities"]

    caps = client.capabilities()
    assert caps["limits"]["max_i18n_catalog_bytes"] == 524288
    assert caps["limits"]["max_i18n_elementor_patches"] == 200

    res = client.i18n_elementor_get(post_id=2)
    assert res["ok"] is True
    assert res["has_elementor"] is True
    assert res["count"] >= 4
    before_sha = res["before_sha256"]

    # Forbidden Elementor field -> 403
    with pytest.raises(bc.BridgeError) as forb:
        client.i18n_elementor_apply(
            change_id="el-forb-001",
            post_id=2,
            patches=[{"node_id": "hd001", "field": "custom_css", "value": "body{}"}],
            expected_before_sha256=before_sha,
        )
    assert forb.value.status == 403
    assert forb.value.error_code == "forbidden_elementor_field"

    # Stale digest -> 409
    with pytest.raises(bc.BridgeError) as stale:
        client.i18n_elementor_apply(
            change_id="el-stale-001",
            post_id=2,
            patches=[{"node_id": "hd001", "field": "title", "value": "X"}],
            expected_before_sha256="0" * 64,
        )
    assert stale.value.status == 409
    assert stale.value.error_code == "stale_digest"

    # Dry run does not mutate stored tree
    dry = client.i18n_elementor_apply(
        change_id="el-dry-001",
        post_id=2,
        patches=[{"node_id": "hd001", "field": "title", "value": "Ny dansk overskrift"}],
        expected_before_sha256=before_sha,
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["would_write"] is True
    assert client.i18n_elementor_get(post_id=2)["before_sha256"] == before_sha

    # Real apply (direct + HTML + repeater)
    applied = client.i18n_elementor_apply(
        change_id="el-apply-001",
        post_id=2,
        patches=[
            {"node_id": "hd001", "field": "title", "value": "Trådløs CarPlay til din bil i Danmark"},
            {"node_id": "txt001", "field": "editor", "value": "<p>Gratis fragt i hele Danmark.</p>"},
            {
                "node_id": "txt001",
                "repeater_id": "tab1",
                "field": "tab_title",
                "value": "Leveringstid",
            },
        ],
        expected_before_sha256=before_sha,
    )
    assert applied["ok"] is True
    assert applied["patches_applied"] == 3
    assert applied["after_sha256"] != before_sha

    # Duplicate change_id -> 409
    with pytest.raises(bc.BridgeError) as dup:
        client.i18n_elementor_apply(
            change_id="el-apply-001",
            post_id=2,
            patches=[{"node_id": "hd001", "field": "title", "value": "Again"}],
        )
    assert dup.value.status == 409
    assert dup.value.error_code == "duplicate_change_id"

    # Rollback restores exact pre-state
    rb = client.rollback(change_id="el-apply-001", probe_health=True)
    assert rb["ok"] is True
    assert rb["kind"] == "elementor"
    assert client.i18n_elementor_get(post_id=2)["before_sha256"] == before_sha


def test_in_memory_bridge_i18n_site_strings_secret_denials_and_rollback() -> None:
    tr = bc.InMemoryWpBridgeTransport(site_id="azom-dk", base_url="https://azom.dk")
    client = bc.WpBridgeClient(site_id="azom-dk", transport=tr)

    got = client.i18n_site_strings_get(scope="all")
    assert got["ok"] is True
    assert got["count"] >= 5
    before_sha = got["before_sha256"]

    # Secret theme_mod key refused
    with pytest.raises(bc.BridgeError) as bad_mod:
        client.i18n_site_strings_apply(
            change_id="ss-bad-mod",
            scope="all",
            updates=[{"scope": "theme_mods", "key": "ga4_api_key", "value": "leaked"}],
            expected_before_sha256=before_sha,
        )
    assert bad_mod.value.status == 403
    assert bad_mod.value.error_code == "forbidden_theme_mod"

    # Payment gateway option refused
    with pytest.raises(bc.BridgeError) as bad_opt:
        client.i18n_site_strings_apply(
            change_id="ss-bad-opt",
            scope="all",
            updates=[
                {
                    "scope": "woo_emails",
                    "option": "woocommerce_stripe_settings",
                    "field": "subject",
                    "value": "x",
                }
            ],
            expected_before_sha256=before_sha,
        )
    assert bad_opt.value.status == 403
    assert bad_opt.value.error_code == "forbidden_woo_email_option"

    # Email recipient field refused
    with pytest.raises(bc.BridgeError) as bad_fld:
        client.i18n_site_strings_apply(
            change_id="ss-bad-fld",
            scope="all",
            updates=[
                {
                    "scope": "woo_emails",
                    "option": "woocommerce_customer_processing_order_settings",
                    "field": "recipient",
                    "value": "bad@example.com",
                }
            ],
            expected_before_sha256=before_sha,
        )
    assert bad_fld.value.status == 403
    assert bad_fld.value.error_code == "forbidden_woo_email_field"

    # Non-allowlisted widget option refused
    with pytest.raises(bc.BridgeError) as bad_w:
        client.i18n_site_strings_apply(
            change_id="ss-bad-widget",
            scope="all",
            updates=[{"scope": "widgets", "option": "widget_arbitrary_php", "instance_id": 1, "field": "title", "value": "x"}],
            expected_before_sha256=before_sha,
        )
    assert bad_w.value.status == 403
    assert bad_w.value.error_code == "forbidden_widget_option"

    # Apply valid updates across all 5 scopes
    applied = client.i18n_site_strings_apply(
        change_id="ss-apply-001",
        scope="all",
        updates=[
            {"scope": "menus", "id": 701, "field": "title", "value": "Indkøbskurv"},
            {"scope": "widgets", "option": "widget_text", "instance_id": 2, "field": "title", "value": "Kundeservice DK"},
            {"scope": "theme_mods", "key": "hero_cta_label", "value": "Køb nu"},
            {"scope": "fse_templates", "id": 801, "field": "content", "value": "<!-- wp:paragraph --><p>Kundeservice DK</p><!-- /wp:paragraph -->"},
            {"scope": "woo_emails", "option": "woocommerce_email_footer_text", "field": "value", "value": "Azom Danmark ApS"},
        ],
        expected_before_sha256=before_sha,
    )
    assert applied["ok"] is True
    assert applied["updates_count"] == 5
    assert applied["after_sha256"] != before_sha

    # Stale digest -> 409
    with pytest.raises(bc.BridgeError) as stale:
        client.i18n_site_strings_apply(
            change_id="ss-stale-001",
            scope="all",
            updates=[{"scope": "theme_mods", "key": "hero_cta_label", "value": "Fail"}],
            expected_before_sha256=before_sha,
        )
    assert stale.value.status == 409
    assert stale.value.error_code == "stale_digest"

    # Rollback restores exact pre-state
    rb = client.rollback(change_id="ss-apply-001")
    assert rb["ok"] is True
    assert rb["kind"] == "site_strings"
    assert client.i18n_site_strings_get(scope="all")["before_sha256"] == before_sha


def test_in_memory_bridge_i18n_packs_and_catalog_roundtrip_and_rollback() -> None:
    tr = bc.InMemoryWpBridgeTransport(site_id="azom-dk", base_url="https://azom.dk")
    client = bc.WpBridgeClient(site_id="azom-dk", transport=tr)

    packs = client.i18n_packs_list()
    assert packs["ok"] is True
    assert packs["active_locale"] == "nb_NO"
    assert packs["allowed_locales"] == ["da_DK", "nb_NO", "sv_SE"]

    # Disallowed locale rejected
    with pytest.raises(bc.BridgeError) as bad_loc:
        client.i18n_packs_install(locale="fr_FR", pack_type="core")
    assert bad_loc.value.status == 400
    assert bad_loc.value.error_code == "invalid_locale"

    dry_pack = client.i18n_packs_install(locale="da_DK", pack_type="core", switch_locale=True, dry_run=True)
    assert dry_pack["dry_run"] is True
    assert client.i18n_packs_list()["active_locale"] == "nb_NO"

    inst = client.i18n_packs_install(locale="da_DK", pack_type="core", switch_locale=True)
    assert inst["ok"] is True
    assert inst["installed"] is True
    assert inst["active_locale"] == "da_DK"
    assert client.i18n_packs_list()["active_locale"] == "da_DK"

    # Catalog get (initially empty) -> apply with Jed JSON -> verify -> rollback
    cat0 = client.i18n_catalog_get(scope="loco_plugin", domain="woocommerce", locale="da_DK")
    assert cat0["ok"] is True
    assert cat0["exists"] is False
    empty_sha = cat0["before_sha256"]

    # Invalid jed_hash rejected
    with pytest.raises(bc.BridgeError) as bad_jh:
        client.i18n_catalog_apply(
            change_id="cat-bad-jh",
            scope="loco_plugin",
            domain="woocommerce",
            locale="da_DK",
            entries=[{"msgid": "Cart", "msgstr": "Kurv"}],
            jed_json={"locale_data": {"messages": {"Cart": ["Kurv"]}}},
            jed_hash="invalid",
            expected_before_sha256=empty_sha,
        )
    assert bad_jh.value.status == 400
    assert bad_jh.value.error_code == "invalid_jed_hash"

    # Invalid jed_json rejected
    jed_hash = hashlib.md5(b"blocks/cart.js").hexdigest()
    with pytest.raises(bc.BridgeError) as bad_jj:
        client.i18n_catalog_apply(
            change_id="cat-bad-jj",
            scope="loco_plugin",
            domain="woocommerce",
            locale="da_DK",
            entries=[{"msgid": "Cart", "msgstr": "Kurv"}],
            jed_json="{not-json",
            jed_hash=jed_hash,
            expected_before_sha256=empty_sha,
        )
    assert bad_jj.value.status == 422
    assert bad_jj.value.error_code == "invalid_jed_json"

    applied = client.i18n_catalog_apply(
        change_id="cat-apply-001",
        scope="loco_plugin",
        domain="woocommerce",
        locale="da_DK",
        entries=[
            {"msgid": "Add to cart", "msgstr": "Læg i kurv"},
            {"context": "checkout", "msgid": "Place order", "msgstr": "Gennemfør ordre"},
        ],
        jed_json={"locale_data": {"messages": {"Add to cart": ["Læg i kurv"]}}},
        jed_hash=jed_hash,
        expected_before_sha256=empty_sha,
    )
    assert applied["ok"] is True
    assert applied["entry_count"] == 2
    assert len(applied["files_written"]) == 4

    cat1 = client.i18n_catalog_get(scope="loco_plugin", domain="woocommerce", locale="da_DK")
    assert cat1["exists"] is True
    assert cat1["entry_count"] == 2

    # Stale digest -> 409
    with pytest.raises(bc.BridgeError) as stale_cat:
        client.i18n_catalog_apply(
            change_id="cat-stale-001",
            scope="loco_plugin",
            domain="woocommerce",
            locale="da_DK",
            entries=[{"msgid": "Cart", "msgstr": "Kurv"}],
            expected_before_sha256=empty_sha,
        )
    assert stale_cat.value.status == 409
    assert stale_cat.value.error_code == "stale_digest"

    # Rollback removes newly created catalog
    rb = client.rollback(change_id="cat-apply-001")
    assert rb["ok"] is True
    assert rb["kind"] == "i18n_catalog"
    cat2 = client.i18n_catalog_get(scope="loco_plugin", domain="woocommerce", locale="da_DK")
    assert cat2["exists"] is False


def test_i18n_write_env_gates_fail_closed_in_live_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # Mock mode -> i18n_write_enabled() is always False
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_I18N_WRITE_ENABLED", "1")
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    assert bc.i18n_write_enabled() is False

    # Live mode without AZOM_WP_I18N_WRITE_ENABLED -> False
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("AZOM_WP_I18N_WRITE_ENABLED", raising=False)
    assert bc.i18n_write_enabled() is False

    # Live mode with AZOM_WP_I18N_WRITE_ENABLED=1 -> True
    monkeypatch.setenv("AZOM_WP_I18N_WRITE_ENABLED", "1")
    assert bc.i18n_write_enabled() is True

    # Kill switches override AZOM_WP_I18N_WRITE_ENABLED=1
    monkeypatch.setenv("AZOM_WP_I18N_KILL", "1")
    assert bc.i18n_write_enabled() is False
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "1")
    assert bc.i18n_write_enabled() is False
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    # Simulate a live transport (is_mock = False) wrapping InMemoryWpBridgeTransport
    live_tr = bc.InMemoryWpBridgeTransport(site_id="azom-dk", base_url="https://azom.dk")
    live_tr.is_mock = False
    live_client = bc.WpBridgeClient(site_id="azom-dk", transport=live_tr)
    assert live_client.is_live is True

    # With AZOM_WP_I18N_WRITE_ENABLED unset, real writes fail closed with 403 i18n_write_disabled
    monkeypatch.delenv("AZOM_WP_I18N_WRITE_ENABLED", raising=False)
    for call in (
        lambda: live_client.i18n_elementor_apply(
            change_id="live-el-1",
            post_id=2,
            patches=[{"node_id": "hd001", "field": "title", "value": "DK"}],
        ),
        lambda: live_client.i18n_site_strings_apply(
            change_id="live-ss-1",
            scope="theme_mods",
            updates=[{"scope": "theme_mods", "key": "hero_cta_label", "value": "Køb"}],
        ),
        lambda: live_client.i18n_packs_install(locale="da_DK", pack_type="core"),
        lambda: live_client.i18n_catalog_apply(
            change_id="live-cat-1",
            scope="loco_plugin",
            domain="woocommerce",
            locale="da_DK",
            entries=[{"msgid": "Cart", "msgstr": "Kurv"}],
        ),
    ):
        with pytest.raises(bc.BridgeError) as exc:
            call()
        assert exc.value.status == 403
        assert exc.value.error_code == "i18n_write_disabled"

    # dry_run=True is allowed even when AZOM_WP_I18N_WRITE_ENABLED=0 (unless kill switch active)
    dry_ok = live_client.i18n_packs_install(locale="da_DK", pack_type="core", dry_run=True)
    assert dry_ok["ok"] is True
    assert dry_ok["dry_run"] is True

    # Kill switch blocks even dry_run=True
    monkeypatch.setenv("AZOM_WP_I18N_KILL", "1")
    with pytest.raises(bc.BridgeError) as killed:
        live_client.i18n_packs_install(locale="da_DK", pack_type="core", dry_run=True)
    assert killed.value.status == 403
    assert killed.value.error_code == "i18n_kill_switch_active"
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)

    # Enabling AZOM_WP_I18N_WRITE_ENABLED=1 allows live write
    monkeypatch.setenv("AZOM_WP_I18N_WRITE_ENABLED", "1")
    live_ok = live_client.i18n_packs_install(locale="da_DK", pack_type="core")
    assert live_ok["ok"] is True
    assert live_ok["installed"] is True


def test_in_memory_bridge_wave_a_discovery_pro_keys_scopes_and_plurals() -> None:
    tr = bc.InMemoryWpBridgeTransport(site_id="azom-dk-staging", base_url="https://staging.azom.dk")
    client = bc.WpBridgeClient(site_id="azom-dk-staging", transport=tr)

    # 1. Elementor discovery list + Pro widget keys + link.url
    listed = client.i18n_elementor_list()
    assert listed["ok"] is True
    assert listed["total"] == 2
    assert listed["truncated"] is False
    post_ids = {p["post_id"]: p for p in listed["posts"]}
    assert 2 in post_ids and 301 in post_ids
    assert post_ids[301]["post_type"] == "elementor_library"
    assert post_ids[301]["node_count"] >= 2

    lib_only = client.i18n_elementor_list(post_types=["elementor_library"])
    assert [p["post_id"] for p in lib_only["posts"]] == [301]

    hdr = client.i18n_elementor_get(post_id=301)
    fields = {e["field"] for e in hdr["entries"]}
    assert {"before_text", "highlighted_text", "after_text", "ribbon_title", "link.url"} <= fields

    with pytest.raises(bc.BridgeError) as bad_url:
        client.i18n_elementor_apply(
            change_id="el-badurl-1",
            post_id=301,
            patches=[{"node_id": "hdr_promo_1", "field": "link.url", "value": "javascript:alert(1)"}],
            expected_before_sha256=hdr["before_sha256"],
        )
    assert bad_url.value.status == 400
    assert bad_url.value.error_code == "invalid_url"

    patched = client.i18n_elementor_apply(
        change_id="el-hdr-1",
        post_id=301,
        patches=[
            {"node_id": "hdr_promo_1", "field": "before_text", "value": "Gratis fragt over"},
            {"node_id": "hdr_promo_1", "field": "link.url", "value": "/fragt/"},
        ],
        expected_before_sha256=hdr["before_sha256"],
    )
    assert patched["ok"] is True
    rb_hdr = client.rollback_snapshot("el-hdr-1", probe_health=True)
    assert rb_hdr["ok"] is True
    assert client.i18n_elementor_get(post_id=301)["before_sha256"] == hdr["before_sha256"]

    # 2. Site strings: total/truncated, nested theme_mods, seo_globals, woo_store_strings, #anchor/mailto:, Gutenberg block comment guard
    ss = client.i18n_site_strings_get(scope="all")
    assert ss["truncated"] is False
    assert ss["total"] == ss["count"]
    scopes_seen = {item["scope"] for item in ss["items"]}
    assert {"menus", "widgets", "theme_mods", "fse_templates", "woo_emails", "seo_globals", "woo_store_strings"} <= scopes_seen
    assert any(item.get("key") == "header.topbar_notice" for item in ss["items"])

    with pytest.raises(bc.BridgeError) as bad_blk:
        client.i18n_site_strings_apply(
            change_id="ss-badblk-1",
            scope="all",
            updates=[
                {
                    "scope": "fse_templates",
                    "id": 801,
                    "field": "content",
                    "value": '<!-- wp:paragraph {"onclick":"evil()"} --><p>x</p><!-- /wp:paragraph -->',
                }
            ],
            expected_before_sha256=ss["before_sha256"],
        )
    assert bad_blk.value.status == 400
    assert bad_blk.value.error_code == "invalid_block_comment"

    ss_applied = client.i18n_site_strings_apply(
        change_id="ss-wavea-1",
        scope="all",
        updates=[
            {"scope": "menus", "id": 701, "field": "url", "value": "#kurv"},
            {"scope": "widgets", "option": "widget_block", "instance_id": 3, "field": "content", "value": "<!-- wp:paragraph --><p>Fri fragt DK</p><!-- /wp:paragraph -->"},
            {"scope": "theme_mods", "key": "header.topbar_notice", "value": "Hurtig levering 1-3 hverdage"},
            {"scope": "seo_globals", "option": "wpseo_titles", "key": "title-home-wpseo", "value": "Azom Danmark — Trådløs CarPlay"},
            {"scope": "woo_store_strings", "option": "woocommerce_demo_store_notice", "field": "value", "value": "Fri fragt over 799 kr."},
        ],
        expected_before_sha256=ss["before_sha256"],
    )
    assert ss_applied["ok"] is True
    assert ss_applied["updates_count"] == 5

    # 3. Packs unavailable -> 404
    with pytest.raises(bc.BridgeError) as unavail:
        client.i18n_packs_install(locale="da_DK", pack_type="plugin", slug="missing-plugin")
    assert unavail.value.status == 404
    assert unavail.value.error_code == "pack_unavailable"

    # 4. Plural PO roundtrip
    cat = client.i18n_catalog_get(scope="loco_theme", domain="twentytwentyfive", locale="da_DK")
    assert any(e.get("msgid_plural") == "%d items" for e in cat["entries"])
    cat_apply = client.i18n_catalog_apply(
        change_id="cat-plural-1",
        scope="loco_plugin",
        domain="woocommerce",
        locale="da_DK",
        entries=[
            {
                "msgid": "%d product",
                "msgid_plural": "%d products",
                "msgstr_plural": ["%d produkt", "%d produkter"],
            }
        ],
    )
    assert cat_apply["ok"] is True
    cat_after = client.i18n_catalog_get(scope="loco_plugin", domain="woocommerce", locale="da_DK")
    assert "Plural-Forms: nplurals=2; plural=(n != 1);" in cat_after["raw_po"]
    assert cat_after["entries"][0]["msgstr_plural"] == ["%d produkt", "%d produkter"]


def test_change_rollback_service_i18n_preview_drift_kill_and_batch_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)

    tr = bc.InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    client = bc.WpBridgeClient(site_id="mock-staging", transport=tr)
    svc = ChangeRollbackService(data_dir=tmp_path)

    # 1. Apply Elementor, Site Strings, and Catalog changes on Bridge and record them in ChangeLedger under one batch_id
    batch_id = "i18nb-20261206-01"

    el_before = client.i18n_elementor_get(post_id=2)
    el_res = client.i18n_elementor_apply(
        change_id="chg-el-rb-1",
        post_id=2,
        patches=[{"node_id": "hd001", "field": "title", "value": "Dansk CarPlay Overskrift"}],
        expected_before_sha256=el_before["before_sha256"],
    )
    el_rec = svc.ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="i18n_elementor",
        transport="bridge",
        actor="agent",
        summary="Translate Elementor post 2 to Danish",
        target_ref="elementor:2",
        batch_id=batch_id,
        before_data={"before_sha256": el_before["before_sha256"], "post_id": 2},
        after_data={"after_sha256": el_res["after_sha256"], "post_id": 2, "bridge_change_id": "chg-el-rb-1"},
        metadata={"post_id": 2, "bridge_change_id": "chg-el-rb-1", "after_sha256": el_res["after_sha256"]},
    )

    ss_before = client.i18n_site_strings_get(scope="theme_mods")
    ss_res = client.i18n_site_strings_apply(
        change_id="chg-ss-rb-1",
        scope="theme_mods",
        updates=[{"scope": "theme_mods", "key": "hero_cta_label", "value": "Køb nu DK"}],
        expected_before_sha256=ss_before["before_sha256"],
    )
    ss_rec = svc.ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="i18n_site_strings",
        transport="bridge",
        actor="agent",
        summary="Translate theme_mods to Danish",
        target_ref="site_strings:theme_mods",
        batch_id=batch_id,
        before_data={"before_sha256": ss_before["before_sha256"], "scope": "theme_mods"},
        after_data={"after_sha256": ss_res["after_sha256"], "scope": "theme_mods", "bridge_change_id": "chg-ss-rb-1"},
        metadata={"scope": "theme_mods", "bridge_change_id": "chg-ss-rb-1", "after_sha256": ss_res["after_sha256"]},
    )

    cat_before = client.i18n_catalog_get(scope="loco_plugin", domain="woocommerce", locale="da_DK")
    cat_res = client.i18n_catalog_apply(
        change_id="chg-cat-rb-1",
        scope="loco_plugin",
        domain="woocommerce",
        locale="da_DK",
        entries=[{"msgid": "Cart", "msgstr": "Kurv"}],
        expected_before_sha256=cat_before["before_sha256"],
    )
    cat_rec = svc.ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="i18n_catalog",
        transport="bridge",
        actor="agent",
        summary="Compile woocommerce da_DK catalog",
        target_ref="catalog:loco_plugin:woocommerce:da_DK",
        batch_id=batch_id,
        before_data={"before_sha256": cat_before["before_sha256"]},
        after_data={"after_sha256": cat_res["after_sha256"], "bridge_change_id": "chg-cat-rb-1"},
        metadata={
            "scope": "loco_plugin",
            "domain": "woocommerce",
            "locale": "da_DK",
            "bridge_change_id": "chg-cat-rb-1",
            "after_sha256": cat_res["after_sha256"],
        },
    )

    # 2. Preview shows verified, zero drift, can_rollback=True
    for rec in (el_rec, ss_rec, cat_rec):
        prev = svc.preview_rollback("mock-staging", rec["change_id"], actor="oscar", bridge_client=client)
        assert prev["ok"] is True
        assert prev["can_rollback"] is True
        assert prev["drift_detected"] is False

    # 3. AZOM_WP_I18N_KILL blocks both preview_rollback and execute_rollback
    monkeypatch.setenv("AZOM_WP_I18N_KILL", "1")
    killed_prev = svc.preview_rollback("mock-staging", el_rec["change_id"], actor="oscar", bridge_client=client)
    assert killed_prev["can_rollback"] is False
    assert killed_prev["block_reason"] == "I18nKillSwitchActive"
    killed_exec = svc.execute_rollback(
        "mock-staging",
        el_rec["change_id"],
        actor="oscar",
        expected_before_sha256=el_rec["before_sha256"],
        bridge_client=client,
    )
    assert killed_exec.ok is False
    assert killed_exec.data["error_class"] == "I18nKillSwitchActive"
    monkeypatch.delenv("AZOM_WP_I18N_KILL", raising=False)

    # 4. Drift detection catches subsequent Elementor mutation
    client.i18n_elementor_apply(
        change_id="chg-el-drift-1",
        post_id=2,
        patches=[{"node_id": "hd001", "field": "title", "value": "Manual Drift Edit"}],
    )
    drift_prev = svc.preview_rollback("mock-staging", el_rec["change_id"], actor="oscar", bridge_client=client)
    assert drift_prev["drift_detected"] is True
    assert "Elementor" in drift_prev["drift_note"]
    # Revert the drift edit so batch rollback cleanly restores original state
    client.rollback_snapshot("chg-el-drift-1", probe_health=True)
    assert svc.preview_rollback("mock-staging", el_rec["change_id"], actor="oscar", bridge_client=client)["drift_detected"] is False

    # 5. Execute transactional batch rollback across all 3 i18n categories
    batch_rb = svc.execute_batch_rollback(
        "mock-staging",
        batch_id,
        actor="oscar",
        confirm_batch_id=batch_id,
        bridge_client=client,
    )
    assert batch_rb["ok"] is True
    assert batch_rb["rolled_back_count"] == 3
    assert batch_rb["failed_count"] == 0

    # Verify all 3 Bridge stores are restored to exact pre-change digests
    assert client.i18n_elementor_get(post_id=2)["before_sha256"] == el_before["before_sha256"]
    assert client.i18n_site_strings_get(scope="theme_mods")["before_sha256"] == ss_before["before_sha256"]
    assert client.i18n_catalog_get(scope="loco_plugin", domain="woocommerce", locale="da_DK")["exists"] is False


def test_bridge_i18n_real_site_gaps_and_rollbacks() -> None:
    tr = bc.InMemoryWpBridgeTransport(site_id="azom-dk-staging", base_url="https://staging.azom.dk")
    tr.site_strings_store["theme_mods"]["sidebars_widgets"] = {"data": {"wp_inactive_widgets": ["search-2"]}}
    tr.site_strings_store["woo_emails"]["kt_woomail"] = {
        "new_order_subtitle": "Hallo fra {site_title}!",
        "customer_processing_order_body": "Din bestilling behandles.",
        "api_key": "should-never-expose",
    }
    tr.site_strings_store["woo_store_strings"]["wc_fields_billing"] = {
        "billing_first_name": {"label": "Fornavn", "placeholder": "Skriv fornavn"},
    }
    tr.site_strings_store["woo_store_strings"]["fkcart_settings"] = {
        "cart_heading": "Handlekurven",
        "continue_shopping_text": "Fortsett til kassen",
    }
    tr.site_strings_store["woo_store_strings"]["_wapf_fieldgroup"] = {
        3264: {
            "fields": [
                {
                    "label": "Velg farge:",
                    "description": "Velg ønsket ramme",
                    "placeholder": "",
                    "options": {
                        "default": "Svart",
                        "choices": [{"label": "Svart"}, {"label": "Hvit"}],
                    },
                }
            ]
        }
    }
    tr.site_strings_store["seo_globals"]["aioseo_options"] = json.dumps(
        {
            "breadcrumbs": {"homepageLabel": "Hjem", "archiveFormat": "Arkiv for %title%"},
            "searchAppearance": {"postTypes": {"product": {"title": "#post_title | Azom", "metaDescription": "#post_excerpt"}}},
            "webmasterTools": {"google": "verify-secret"},
        }
    )
    tr.i18n_catalogs[("theme", "azom-no-woocommerce-26-1-5", "nb_NO")] = {
        "po": (
            'msgid ""\nmsgstr ""\n"X-Domain: azom-no-woocommerce\\n"\n'
            '"Language: nb_NO\\n"\n\nmsgid "Handlekurv"\nmsgstr "Handlekurv"\n'
        ),
        "entries": [{"context": "", "msgid": "Handlekurv", "msgstr": "Handlekurv"}],
    }

    client = bc.WpBridgeClient(site_id="azom-dk-staging", transport=tr)

    # 1. sidebars_widgets noise blocked in get & apply
    ss = client.i18n_site_strings_get(scope="all")
    assert not any("sidebars_widgets" in str(i.get("key") or "") for i in ss["items"])
    with pytest.raises(bc.BridgeError) as sb_err:
        client.i18n_site_strings_apply(
            change_id="chg-sb-deny-1",
            scope="all",
            updates=[{"scope": "theme_mods", "key": "sidebars_widgets.data.0", "value": "x"}],
        )
    assert sb_err.value.status == 403
    assert sb_err.value.error_code == "forbidden_theme_mod"

    # 2. kt_woomail, wc_fields_billing, fkcart_settings, _wapf_fieldgroup, aioseo_options exposed
    opts = {(i["scope"], i.get("option"), i.get("field") or i.get("key")): i for i in ss["items"]}
    assert ("woo_emails", "kt_woomail", "new_order_subtitle") in opts
    assert ("woo_emails", "kt_woomail", "api_key") not in opts
    assert ("woo_store_strings", "wc_fields_billing", "billing_first_name.label") in opts
    assert ("woo_store_strings", "fkcart_settings", "cart_heading") in opts
    assert ("woo_store_strings", "_wapf_fieldgroup", "fields.0.options.choices.1.label") in opts
    assert ("seo_globals", "aioseo_options", "breadcrumbs.homepageLabel") in opts
    assert ("seo_globals", "aioseo_options", "searchAppearance.postTypes.product.title") in opts

    # 3. Roundtrip apply + rollback
    app = client.i18n_site_strings_apply(
        change_id="chg-real-gaps-1",
        scope="all",
        expected_before_sha256=ss["before_sha256"],
        updates=[
            {"scope": "woo_emails", "option": "kt_woomail", "field": "new_order_subtitle", "value": "Hej fra {site_title}!"},
            {"scope": "woo_store_strings", "option": "wc_fields_billing", "field": "billing_first_name.placeholder", "value": "Indtast fornavn"},
            {"scope": "woo_store_strings", "option": "fkcart_settings", "field": "cart_heading", "value": "Indkøbskurv"},
            {"scope": "woo_store_strings", "option": "_wapf_fieldgroup", "post_id": 3264, "field": "fields.0.options.choices.1.label", "value": "Hvid"},
            {"scope": "seo_globals", "option": "aioseo_options", "key": "breadcrumbs.homepageLabel", "value": "Forside"},
        ],
    )
    assert app["ok"] is True
    assert tr.site_strings_store["woo_store_strings"]["_wapf_fieldgroup"][3264]["fields"][0]["options"]["choices"][1]["label"] == "Hvid"

    rb = client.rollback_snapshot("chg-real-gaps-1", probe_health=False)
    assert rb["ok"] is True
    assert client.i18n_site_strings_get(scope="all")["before_sha256"] == ss["before_sha256"]

    # 4. Bundled theme nb_NO.po lookup returns X-Domain text_domain
    cat = client.i18n_catalog_get(scope="theme", domain="azom-no-woocommerce-26-1-5", locale="nb_NO")
    assert cat["exists"] is True
    assert cat["filename"] == "nb_NO.po"
    assert cat["text_domain"] == "azom-no-woocommerce"


