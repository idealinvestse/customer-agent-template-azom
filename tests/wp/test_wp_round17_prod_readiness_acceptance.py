"""Round 17 production-readiness acceptance tests (Codex Section 12 + P0/P1/P2 invariants)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY, REPO_ROOT, passing_catalog, seed_mock_child_theme

from ecom_ops.bot.callback_registry import CALLBACK_SPECS, build_callback
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.reply import wp_prod_promote_confirm_actions
from ecom_ops.bot.store import ConversationStore
from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.commercial_validation import (
    CommercialValidationError,
    build_product_diff_preview_lines,
    canonical_product_fields_sha256,
    parse_commercial_price,
    validate_commercial_change,
)
from ecom_ops.wp_ops.mission_contract import (
    build_verification_manifest,
    canonicalize_mission_contract,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.staging_promotion import (
    StagingPromotionService,
    _validate_product_edits,
)
from ecom_ops.wp_ops.target_resolver import resolve_product_permalink, resolve_product_target


def _setup_mock_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_DASHBOARD_PUBLIC_URL", "https://ops.example.test")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100,200,300")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar,200:agent,300:jonatan")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:shop-pass")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:stg-pass")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    for key in (
        "AZOM_WP_DEPLOY_KILL",
        "AZOM_WP_LIVE_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_FIRST_REQUIRED",
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
        "AZOM_WP_BRIDGE_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    clear_rbac_cache()


def _seed_plan(
    tmp_path: Path,
    *,
    product_edits: dict[str, Any] | None = None,
    page_draft: dict[str, Any] | None = None,
    with_code_edit: bool = True,
) -> tuple[ReviewPlans, str, str, str]:
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Round 17 acceptance plan",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    plan_id = str(opened.data["plan_id"])
    if with_code_edit:
        patched = plans.patch_file(
            "mock-shop",
            plan_id,
            "style.css",
            ".btn { background: #111; color: #fff; }",
            ".btn { background: #0a7; color: #fff; }",
            actor="oscar",
        )
        assert patched.ok is True, patched
    ws = workspace_root(tmp_path, "mock-shop", plan_id)
    if page_draft is not None:
        (ws / "work" / "page_draft.json").write_text(
            json.dumps(page_draft, ensure_ascii=False), encoding="utf-8"
        )
    if product_edits is not None:
        (ws / "work" / "product_edits.json").write_text(
            json.dumps(product_edits, ensure_ascii=False), encoding="utf-8"
        )
    assert plans.refresh("mock-shop", plan_id, actor="oscar").ok is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    return plans, plan_id, str(row["base_sha256"]), str(row["work_sha256"])


def _find_php_binary() -> str | None:
    on_path = shutil.which("php")
    if on_path:
        return on_path
    local_app = os.environ.get("LOCALAPPDATA") or ""
    if local_app:
        candidate = Path(local_app) / "azom" / "wp-runtime" / "php" / "php.exe"
        if candidate.is_file():
            return str(candidate)
    return None


# ---------------------------------------------------------------------------
# 1. Strict Decimal price, currency, stock, pair, and large-delta validation
# ---------------------------------------------------------------------------


def test_sec12_strict_commercial_price_currency_and_stock_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)

    dec_kr, str_kr = parse_commercial_price("1.299,00 kr", currency="NOK")
    assert dec_kr == Decimal("1299.00")
    assert str_kr == "1299.00"

    for bad_raw, expected_cls in (
        ("-99", "NegativePriceRefused"),
        ("gratis", "InvalidPriceFormat"),
        ("0", "ZeroPriceRefused"),
        ("1.299", "AmbiguousPriceFormat"),
        ("1,299", "AmbiguousPriceFormat"),
        ("99 EUR", "CurrencyMismatch"),
    ):
        with pytest.raises(CommercialValidationError) as exc_info:
            parse_commercial_price(bad_raw, currency="NOK")
        assert exc_info.value.error_class == expected_cls

    # Explicit opt-in allows zero price when intended
    z_dec, z_str = parse_commercial_price("0", currency="NOK", allow_zero=True)
    assert z_dec == Decimal("0") and z_str == "0"

    # sale_price >= regular_price refused fail-closed
    with pytest.raises(CommercialValidationError) as pair_exc:
        validate_commercial_change(
            before_product={"regular_price": "1490", "sale_price": ""},
            proposed_fields={"regular_price": "1200", "sale_price": "1200"},
            currency="NOK",
        )
    assert pair_exc.value.error_class == "SalePriceExceedsRegularPrice"

    # Float stock rejected (no silent truncation)
    specs, stock_err = _validate_product_edits({"product_id": 501, "stock_quantity": 2.9})
    assert specs is None and stock_err is not None
    assert stock_err.data["error_class"] == "InvalidProductEdits"
    assert stock_err.data["validation_error_class"] == "InvalidStockQuantity"

    # Large price drop (>=40%) requires explicit confirm_large_price_change=True on prod promote
    plans, pid, bsha, wsha = _seed_plan(
        tmp_path,
        product_edits={
            "schema_version": 1,
            "product_id": 501,
            "regular_price": "700",
        },
    )
    woo_stg = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    woo_prod = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    seed_css = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg.files["theme/azom-child/style.css"] = seed_css
    tr_prod.files["theme/azom-child/style.css"] = seed_css

    stg_svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: WpBridgeClient(
            site_id=s.id, transport=(tr_stg if s.environment == "staging" else tr_prod)
        ),
        woo_client_factory=lambda s: (woo_stg if s.environment == "staging" else woo_prod),
    )
    assert stg_svc.deploy_to_staging("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar").ok is True
    assert stg_svc.approve_staging_review("mock-shop", pid, work_sha256=wsha, actor="jonatan").ok is True

    blocked = stg_svc.promote_to_production(
        "mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar"
    )
    assert blocked.ok is False
    assert blocked.data["error_class"] == "LargePriceChangeConfirmationRequired"
    assert woo_prod.transport.products["501"]["regular_price"] == "1490"

    confirmed = stg_svc.promote_to_production(
        "mock-shop",
        pid,
        base_sha256=bsha,
        work_sha256=wsha,
        actor="oscar",
        confirm_large_price_change=True,
    )
    assert confirmed.ok is True, confirmed.data
    assert woo_prod.transport.products["501"]["regular_price"] == "700"


# ---------------------------------------------------------------------------
# 2. Duplicate / conflicting product edits & unified target identity resolver
# ---------------------------------------------------------------------------


def test_sec12_duplicate_conflicting_product_edits_and_identity_mismatch_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)

    dup_specs, dup_err = _validate_product_edits(
        {
            "schema_version": 1,
            "products": [
                {"product_id": 501, "regular_price": "1390"},
                {"product_id": 501, "regular_price": "1290"},
            ],
        },
        currency="NOK",
    )
    assert dup_specs is None and dup_err is not None
    assert dup_err.data["error_class"] == "ConflictingProductEdits"

    # Expected name / SKU / slug mismatch in resolve_product_target
    _, id_err = resolve_product_target(
        spec={
            "product_id": "501",
            "expected_sku": "WRONG-SKU",
            "expected_name": "Azom Pro Headset",
            "fields": {"regular_price": "1390"},
        },
        current_product={"id": 501, "sku": "AZ-501", "name": "Azom Pro Headset", "slug": "azom-pro-headset"},
        site_id="mock-staging",
        pid="501",
    )
    assert id_err is not None and id_err[0] == "ProductIdentityMismatch"


# ---------------------------------------------------------------------------
# 3. Concurrent CAS conflict & Woo pre-write drift protection
# ---------------------------------------------------------------------------


def test_sec12_concurrent_cas_overwrite_protection_staging_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent external mutation of product price before Woo write fails closed without overwrite."""
    _setup_mock_env(tmp_path, monkeypatch)
    plans, pid, bsha, wsha = _seed_plan(
        tmp_path,
        with_code_edit=False,
        product_edits={"schema_version": 1, "product_id": 501, "regular_price": "1390"},
    )
    woo_tr = InMemoryWooTransport()
    woo_client = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr)
    orig_req = woo_tr.request
    get_hits = {"n": 0}

    def _race_req(method: str, url: str, **kwargs: Any) -> Any:
        if method.upper() == "GET" and "/products/501" in url:
            get_hits["n"] += 1
            if get_hits["n"] == 2:
                # Mutate product concurrently right before WooCommerceClient's pre-write CAS check!
                woo_tr.products["501"]["regular_price"] = "1690"
        return orig_req(method, url, **kwargs)

    monkeypatch.setattr(woo_tr, "request", _race_req)
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: WpBridgeClient(site_id=s.id, transport=tr_stg),
        woo_client_factory=lambda _s: woo_client,
    )
    dep = svc.deploy_to_staging("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar")
    assert dep.ok is False
    assert dep.data["error_class"] == "ProductConcurrentConflict"
    assert woo_tr.products["501"]["regular_price"] == "1690"


def test_sec12_bridge_conditional_update_cas_race_refuses_stale_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.integrations.wp.bridge_client import BridgeError

    _setup_mock_env(tmp_path, monkeypatch)
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr.products_store[501] = {
        "id": 501,
        "name": "Azom Pro Headset",
        "slug": "azom-pro-headset",
        "sku": "AZ-501",
        "regular_price": "1490",
        "sale_price": "",
        "stock_quantity": 10,
        "stock_status": "instock",
        "status": "publish",
    }
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)
    h1 = canonical_product_fields_sha256({"regular_price": "1490"}, ["regular_price"])

    # Concurrent actor mutates price before our write lands
    tr.products_store[501]["regular_price"] = "1590"
    with pytest.raises(BridgeError) as exc_info:
        bc.conditional_update_product(
            product_id=501,
            operation_id="op_cas_race_01",
            expected_before_fields_sha256=h1,
            fields={"regular_price": "1290"},
            expected_sku="AZ-501",
        )
    assert exc_info.value.status == 409
    assert exc_info.value.error_code == "product_concurrent_conflict"
    assert tr.products_store[501]["regular_price"] == "1590"

    # Valid hash succeeds and idempotently replays
    h2 = canonical_product_fields_sha256({"regular_price": "1590"}, ["regular_price"])
    ok_res = bc.conditional_update_product(
        product_id=501,
        operation_id="op_cas_ok_01",
        expected_before_fields_sha256=h2,
        fields={"regular_price": "1390"},
        expected_sku="AZ-501",
    )
    assert ok_res["ok"] is True
    assert tr.products_store[501]["regular_price"] == "1390"
    replay = bc.conditional_update_product(
        product_id=501,
        operation_id="op_cas_ok_01",
        expected_before_fields_sha256=h2,
        fields={"regular_price": "1390"},
        expected_sku="AZ-501",
    )
    assert replay["idempotent_replay"] is True


# ---------------------------------------------------------------------------
# 4. Page target_mode='update_existing' & slug permalink readback (P1-1, P1-3)
# ---------------------------------------------------------------------------


def test_sec12_update_existing_missing_page_fails_closed_and_slug_permalink_syncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)

    _plans, pid, bsha, wsha = _seed_plan(
        tmp_path,
        with_code_edit=False,
        page_draft={
            "schema_version": 1,
            "title": "Uppdaterad Guide",
            "slug": "missing-existing-page",
            "body_html": "<p>Testinnehåll</p>",
            "target_mode": "update_existing",
            "target_page_id": 999999,
        },
    )
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: WpBridgeClient(site_id=s.id, transport=tr_stg),
    )
    res = svc.deploy_to_staging("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar")
    assert res.ok is False
    assert res.data["error_class"] in {"PageNotFound", "page_not_found"}
    assert not tr_stg.pages_store

    # P1-3: slug change updates permalink on readback and catches cross-host redirect
    woo = WooCommerceClient(base_url="https://mock.local", transport=InMemoryWooTransport())
    updated = woo.update_product("501", {"slug": "ny-carplay-modul"})
    perm = resolve_product_permalink(updated, site_canonical_url="https://mock.local")
    assert perm["slug"] == "ny-carplay-modul"
    assert perm["permalink"] == "https://mock.local/produkt/ny-carplay-modul/"
    assert perm["host_mismatch"] is False

    bad_perm = resolve_product_permalink(
        {"slug": "x", "permalink": "https://evil.example/produkt/x/"},
        site_canonical_url="https://mock-staging.example.test",
    )
    assert bad_perm["host_mismatch"] is True


# ---------------------------------------------------------------------------
# 5. Combined mission manifest, independent page content readback, preserve contract & ws/work fix
# ---------------------------------------------------------------------------


def test_sec12_combined_mission_manifest_page_content_readback_preserve_and_standalone_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)

    # Combined mission requires order_confirmation; product check alone cannot mask it
    mc = canonicalize_mission_contract(
        {
            "plan_id": "wr-123456abcdef",
            "site_id": "mock-shop",
            "target_type": "order_confirmation",
            "target_ids": ["501"],
            "targets": [
                {"type": "order_confirmation", "id": "woocommerce_thankyou", "preserve": []},
                {"type": "product", "id": "501", "preserve": ["regular_price", "sku"]},
            ],
            "requirements": [{"requirement_id": "order_items_and_quantities", "required": True}],
        }
    )
    manifest = build_verification_manifest(
        mission_contract=mc,
        deploy={"artifact_kinds": ["code", "product_edits"], "product_results": [{"product_id": "501"}]},
        changed_paths=["woocommerce/checkout/thankyou.php"],
        has_page_draft=False,
        product_results=[{"product_id": "501"}],
    )
    assert manifest["requires_order_confirmation"] is True
    assert len(manifest["targets"]) >= 2
    assert manifest["product_count"] == 1

    # Standalone page_draft.json + independent page content readback + preserve verification
    plans, pid, bsha, wsha = _seed_plan(
        tmp_path,
        with_code_edit=False,
        page_draft={
            "schema_version": 1,
            "title": "Installationsguide",
            "slug": "installationsguide",
            "body_html": "<p>Steg 1: Koppla in modulen.</p>",
        },
        product_edits={
            "schema_version": 1,
            "product_id": 501,
            "name": "Azom Pro Headset MK2",
        },
    )
    # Force order_confirmation contract on plan and check verify_staging_render blocks incomplete probe
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    woo_stg = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    woo_prod = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())

    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: WpBridgeClient(
            site_id=s.id, transport=(tr_stg if s.environment == "staging" else tr_prod)
        ),
        woo_client_factory=lambda s: (woo_stg if s.environment == "staging" else woo_prod),
    )
    dep = svc.deploy_to_staging("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar")
    assert dep.ok is True, dep.data

    # Mutate page content out-of-band on staging -> verify_deployment catches content_mismatch + rollback_required!
    stg_page_id = int(dep.data["staging_deploy"]["staging_page_id"])
    tr_stg.pages_store[stg_page_id]["content"] = "<p>Korrupt eller gammalt innehåll</p>"
    ver_drift = svc.verify_deployment("mock-shop", pid, target="staging", actor="oscar")
    assert ver_drift.ok is False
    assert ver_drift.data["verdict"] == "failed"
    assert ver_drift.data["delivery_state"] == "rollback_required"
    assert ver_drift.data["page_check_status"] == "content_mismatch"
    assert ver_drift.data["page_verification"]["ok"] is False
    assert ver_drift.data["recovery_plan"]["rollback_available"] is True

    # Restore page content, then mutate untouched preserved product price -> preserve check catches drift!
    tr_stg.pages_store[stg_page_id]["content"] = "<!-- wp:html -->\n<p>Steg 1: Koppla in modulen.</p>\n<!-- /wp:html -->"
    woo_stg.transport.products["501"]["regular_price"] = "1999"
    ver_pres = svc.verify_deployment("mock-shop", pid, target="staging", actor="oscar")
    assert ver_pres.ok is False
    assert ver_pres.data["product_verification"]["ok"] is False
    assert any("bevarade fält" in msg for msg in ver_pres.data["issues"])

    # Standalone page_draft.json without product_edits sets is_standalone_page_draft=True (ws / "work" fix)
    _plans2, pid2, bsha2, wsha2 = _seed_plan(
        tmp_path,
        with_code_edit=False,
        page_draft={
            "schema_version": 1,
            "title": "Fristående Sida",
            "slug": "fristaende-sida",
            "body_html": "<p>Ren fristående sida.</p>",
        },
    )
    dep2 = svc.deploy_to_staging("mock-shop", pid2, base_sha256=bsha2, work_sha256=wsha2, actor="oscar")
    assert dep2.ok is True
    ver_standalone = svc.verify_deployment("mock-shop", pid2, target="staging", actor="oscar")
    assert ver_standalone.ok is True, ver_standalone.data
    assert ver_standalone.data["is_standalone_page_draft"] is True
    assert ver_standalone.data["delivery_state"] == "deployed_verified"


# ---------------------------------------------------------------------------
# 6. Unified PHP template resolver (P1-6)
# ---------------------------------------------------------------------------


def test_sec12_unified_php_template_resolver_inspect_matches_render(tmp_path: Path) -> None:
    php_bin = _find_php_binary()
    if php_bin is None:
        pytest.skip("Local PHP binary not installed")

    harness = REPO_ROOT / "skills" / "ecom_ops" / "integrations" / "wp" / "templates" / "woo_runtime_harness.php"
    assert harness.is_file()

    # Classic theme with BOTH templates -> inspect & render_confirmation MUST agree on thankyou.php + conflict warning
    ws_classic = tmp_path / "ws_classic"
    (ws_classic / "templates").mkdir(parents=True)
    (ws_classic / "woocommerce" / "checkout").mkdir(parents=True)
    (ws_classic / "style.css").write_text("/* Theme Name: Classic */\n", encoding="utf-8")
    (ws_classic / "templates" / "order-confirmation.html").write_text("<!-- wp:paragraph --><p>BLOCK</p><!-- /wp:paragraph -->", encoding="utf-8")
    (ws_classic / "woocommerce" / "checkout" / "thankyou.php").write_text("<div class='classic-ty'>CLASSIC</div>", encoding="utf-8")

    def _run_harness(ws_dir: Path, mode: str) -> dict[str, Any]:
        payload_file = tmp_path / f"payload_{ws_dir.name}_{mode}.json"
        payload_file.write_text(json.dumps({"workspace_dir": str(ws_dir), "mode": mode}), encoding="utf-8")
        proc = subprocess.run(
            [php_bin, str(harness), str(payload_file)],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    ins_classic = _run_harness(ws_classic, "inspect")
    ren_classic = _run_harness(ws_classic, "render_confirmation")
    assert ins_classic["active_confirmation_template"] == "woocommerce/checkout/thankyou.php"
    assert ren_classic["template_used"] == "woocommerce/checkout/thankyou.php"
    assert ren_classic["active_confirmation_template"] == ins_classic["active_confirmation_template"]
    assert ins_classic["both_templates_present"] is True
    assert ren_classic["both_templates_present"] is True
    assert ins_classic["conflict_warning"]

    # Block theme (theme.json present) with BOTH templates -> inspect & render_confirmation MUST agree on order-confirmation.html
    ws_block = tmp_path / "ws_block"
    (ws_block / "templates").mkdir(parents=True)
    (ws_block / "woocommerce" / "checkout").mkdir(parents=True)
    (ws_block / "theme.json").write_text('{"version": 3}', encoding="utf-8")
    (ws_block / "templates" / "order-confirmation.html").write_text("<p>BLOCK-TPL</p>", encoding="utf-8")
    (ws_block / "woocommerce" / "checkout" / "thankyou.php").write_text("<div class='classic-ty'>CLASSIC</div>", encoding="utf-8")

    ins_block = _run_harness(ws_block, "inspect")
    ren_block = _run_harness(ws_block, "render_confirmation")
    assert ins_block["active_confirmation_template"] == "templates/order-confirmation.html"
    assert ren_block["template_used"] == "templates/order-confirmation.html"
    assert ins_block["requires_staging_block_render"] is True
    assert ren_block["requires_staging_block_render"] is True


# ---------------------------------------------------------------------------
# 7. Staging-only synthetic order-confirmation check + parity comparison
# ---------------------------------------------------------------------------


def test_sec12_staging_synthetic_order_confirmation_and_parity_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)

    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: WpBridgeClient(
            site_id=s.id, transport=(tr_stg if s.environment == "staging" else tr_prod)
        ),
    )

    # Staging run passes all 9 scenarios with 0 orphans remaining
    stg_ok = svc.run_staging_order_confirmation_check("mock-shop", actor="oscar")
    assert stg_ok.ok is True, stg_ok.data
    assert stg_ok.data["cleanup_verified"] is True
    assert stg_ok.data["orphans_remaining"] == 0
    assert len(stg_ok.data["scenarios"]) == 9

    # Standalone production site without staging mirror refuses fail-closed
    prod_only_reg = tmp_path / "prod_only_sites.yaml"
    prod_only_yaml = (REPO_ROOT / "config" / "wp_sites.mock.yaml").read_text(encoding="utf-8").replace(
        "    staging_site_id: mock-staging\n", ""
    ).replace(
        "    production_site_id: mock-shop\n", ""
    )
    prod_only_reg.write_text(prod_only_yaml, encoding="utf-8")
    svc_prod_only = StagingPromotionService(data_dir=tmp_path, registry_path=prod_only_reg)
    prod_refused = svc_prod_only.run_staging_order_confirmation_check("mock-shop", actor="oscar")
    assert prod_refused.ok is False
    assert prod_refused.data["error_class"] == "ProductionOrderTestRefused"

    # Environment parity detects file/theme divergence between staging and prod
    tr_prod.files["theme/azom-child/style.css"] = b".btn{color:#000}"
    tr_stg.files["theme/azom-child/style.css"] = b".btn{color:#0a7}"
    parity = svc.compare_staging_production(
        "mock-shop", actor="jonatan", component_kind="theme", component_slug="azom-child"
    )
    assert parity.ok is True
    assert parity.data["in_sync"] is False
    assert any("component_drift:theme/azom-child" in m for m in parity.data["mismatches"])

    status_with_parity = svc.staging_status(
        "mock-shop", actor="jonatan", component_kind="theme", component_slug="azom-child", compare_parity=True
    )
    assert status_with_parity.ok is True
    assert status_with_parity.data["environment_parity"]["in_sync"] is False


# ---------------------------------------------------------------------------
# 8. Telegram publish choice, non-swallowed verify failure, and rich diff preview
# ---------------------------------------------------------------------------


def test_sec12_telegram_publish_choice_diff_preview_and_honest_failure_headline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_ALLOW_PROD_PAGE_PUBLISH", "1")

    plans, pid, bsha, wsha = _seed_plan(
        tmp_path,
        with_code_edit=True,
        page_draft={
            "schema_version": 1,
            "title": "Ny Kampanjsida",
            "slug": "ny-kampanjsida",
            "body_html": "<p>Verifierat innehåll</p>",
        },
        product_edits={
            "schema_version": 1,
            "product_id": 501,
            "regular_price": "1290",
        },
    )

    # Preview diff lines show delta, % and preserved fields
    diff_lines = build_product_diff_preview_lines(
        product_id="501",
        product_name="Azom Pro Headset",
        before_product={"regular_price": "1490", "stock_quantity": 10},
        price_diff={
            "currency": "NOK",
            "deltas": {
                "regular_price": {
                    "before_formatted": "1 490,00",
                    "after_formatted": "1 290,00",
                    "delta_formatted": "−200,00 NOK",
                    "delta_pct_formatted": "−13,42 %",
                }
            },
        },
        fields=["regular_price"],
    )
    joined_diff = "\n".join(diff_lines)
    assert "−200,00 NOK" in joined_diff and "13,42 %" in joined_diff

    # Callback specs registered and menu limits respected
    spec_pub = next(s for s in CALLBACK_SPECS if s.name == "wpreview_prod_promote_publish")
    assert spec_pub.pattern.fullmatch(build_callback("wpreview_prod_promote_publish", pid)) is not None
    markup = wp_prod_promote_confirm_actions(
        pid, has_page_draft=True, allow_page_publish=True, is_existing_page=False
    )
    labels = [btn.label for row in markup.rows for btn in row]
    assert "Prod-utkast" in labels and "Publicera sida" in labels
    assert all(len(lbl) <= 20 for lbl in labels)

    # End-to-end Telegram flow with publish button -> promotes with status='publish'
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert promo.deploy_to_staging("mock-shop", pid, base_sha256=bsha, work_sha256=wsha, actor="oscar").ok is True
    assert promo.approve_staging_review("mock-shop", pid, work_sha256=wsha, actor="jonatan").ok is True

    bot = BotHandler(store=ConversationStore(path=tmp_path / "conv.sqlite3"))
    prep_reply = bot.handle_callback(100, f"wpreview:prod_prep:{pid}")
    assert "−200,00" in prep_reply.text
    assert "13,42 %" in prep_reply.text
    prep_payloads = [btn.payload for row in prep_reply.actions.rows for btn in row if btn.payload]
    assert f"wpreview:prod_promote:{pid}" in prep_payloads
    assert f"wpreview:prod_prom_p:{pid}" in prep_payloads

    pub_reply = bot.handle_callback(100, f"wpreview:prod_prom_p:{pid}")
    assert "✅" in pub_reply.text
    row_after = plans.get(pid, site_id="mock-shop")
    assert row_after is not None
    assert row_after["production_promotion"]["prod_page_status"] == "publish"

    # Non-swallowed verify_deployment failure: headline MUST NOT start with ✅ when verify fails!
    _, pid2, bsha2, wsha2 = _seed_plan(
        tmp_path,
        with_code_edit=False,
        page_draft={
            "schema_version": 1,
            "title": "Sida 2",
            "slug": "sida-2",
            "body_html": "<p>Innehåll 2</p>",
        },
    )
    assert promo.deploy_to_staging("mock-shop", pid2, base_sha256=bsha2, work_sha256=wsha2, actor="oscar").ok is True
    assert promo.approve_staging_review("mock-shop", pid2, work_sha256=wsha2, actor="jonatan").ok is True
    bot.handle_callback(100, f"wpreview:prod_prep:{pid2}")

    monkeypatch.setattr(
        WpOpsService,
        "verify_deployment",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom_verify")),
    )
    fail_ver_reply = bot.handle_callback(100, f"wpreview:prod_prom_p:{pid2}")
    assert not fail_ver_reply.text.startswith("✅"), fail_ver_reply.text
    assert "ej fullt verifierad" in fail_ver_reply.text.lower() or "⚠️" in fail_ver_reply.text
