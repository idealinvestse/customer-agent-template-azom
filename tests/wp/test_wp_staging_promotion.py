"""Comprehensive tests for WordPress Staging Mirror & 4-Stage Production Promotion Engine."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _helpers import LIVE_REGISTRY, MOCK_REGISTRY, REPO_ROOT, passing_catalog, seed_mock_child_theme

from ecom_ops.integrations.woocommerce import (
    InMemoryWooTransport,
    WooCommerceClient,
    woo_client_for_site,
    woo_secret_env_name,
)
from ecom_ops.integrations.wordpress import InMemoryWpTransport, WordPressClient
from ecom_ops.integrations.wp.bridge_client import (
    BridgeHostMismatch,
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.integrations.wp.component_reads import wp_client_for_site
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.runtime_env import (
    PROTECTED_OVERLAY_KEYS,
    allow_prod_page_publish,
    apply_overlays,
    staging_deploy_enabled,
    staging_first_required,
    staging_safety_required,
)
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator
from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.registry import (
    load_sites,
    paired_production_site,
    paired_staging_site,
    site_by_id,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService


def _setup_mock_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:shop-pass")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:stg-pass")
    for key in (
        "AZOM_WP_DEPLOY_KILL",
        "AZOM_WP_LIVE_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
        "AZOM_WP_BRIDGE_ENABLED",
        "WOO_CONSUMER_KEY",
        "WOO_CONSUMER_SECRET",
        "WOO_CONSUMER_KEY_NO",
        "WOO_CONSUMER_SECRET_NO",
        "WOO_SECRET_MOCK_STAGING",
        "WOO_SECRET_AZOM_NO_STAGING",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    clear_rbac_cache()


def _seed_prod_code_plan(
    tmp_path: Path,
    *,
    site_id: str = "mock-shop",
    registry_path: Path = MOCK_REGISTRY,
    clock: Any = None,
) -> tuple[ReviewPlans, str, str, str]:
    seed_mock_child_theme(tmp_path, site_id=site_id)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=registry_path, clock=clock)
    opened = plans.open(
        site_id,
        "theme",
        "azom-child",
        actor="oscar",
        summary="Staging promotion CSS tweak",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    plan_id = str(opened.data["plan_id"])
    patched = plans.patch_file(
        site_id,
        plan_id,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0a7; color: #fff; }",
        actor="oscar",
    )
    assert patched.ok is True, patched
    checked = plans.run_checks(site_id, plan_id, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(plan_id, site_id=site_id)
    assert row is not None
    assert row["status"] == "tests_passed"
    return plans, plan_id, str(row["base_sha256"]), str(row["work_sha256"])


def _write_unpaired_prod_registry(tmp_path: Path) -> Path:
    reg = tmp_path / "unpaired.yaml"
    reg.write_text(
        """sites:
  - id: solo-prod
    display_name: Solo Prod
    canonical_url: https://solo-prod.example.test
    environment: production
    business_owner: Azom
    hosting_provider: unconfigured
    wordpress_version: "6.7"
    php_version: "8.3"
    woocommerce: true
    critical_urls:
      - https://solo-prod.example.test/
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_SOLO_PROD
    files_root: /var/www/solo-prod
    ssh_host: solo-prod.example.test
    capabilities:
      uptime: available
""",
        encoding="utf-8",
    )
    return reg


# ---------------------------------------------------------------------------
# 1. Site Registry Pairing & Validation
# ---------------------------------------------------------------------------


def test_registry_pairing_live_and_mock_configs() -> None:
    mock_sites = load_sites(MOCK_REGISTRY, apply_overlay=False)
    prod = site_by_id(mock_sites, "mock-shop")
    stg = site_by_id(mock_sites, "mock-staging")
    assert prod is not None and stg is not None
    assert prod.staging_site_id == "mock-staging"
    assert stg.production_site_id == "mock-shop"
    assert stg.woocommerce is False  # preserved for existing canary tests
    assert paired_staging_site(mock_sites, "mock-shop") == stg
    assert paired_production_site(mock_sites, "mock-staging") == prod
    assert prod.public_dict(credential_present=False)["staging_site_id"] == "mock-staging"
    assert stg.public_dict(credential_present=False)["production_site_id"] == "mock-shop"

    live_sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    assert [s.id for s in live_sites] == ["azom-no", "azom-no-staging", "azom-dk", "azom-dk-staging"]
    azom_prod = site_by_id(live_sites, "azom-no")
    azom_stg = site_by_id(live_sites, "azom-no-staging")
    azom_dk = site_by_id(live_sites, "azom-dk")
    azom_dk_stg = site_by_id(live_sites, "azom-dk-staging")
    assert azom_prod is not None and azom_stg is not None and azom_dk is not None and azom_dk_stg is not None
    assert azom_dk.resolved_market() == "dk"
    assert "azom.dk" in azom_dk.aliases
    assert "danska" not in azom_dk.aliases
    assert "norska" not in azom_prod.aliases
    assert azom_dk.staging_site_id == "azom-dk-staging"
    assert azom_dk.canary_paths == ("/", "/webshop/", "/cart/", "/checkout/")
    assert azom_dk_stg.production_site_id == "azom-dk"
    assert azom_dk.canonical_url == "https://azomdk.staging.intelliserve.se"
    assert azom_dk_stg.canonical_url == "https://azomdk.staging.intelliserve.se"
    assert "staging.azom.dk" in azom_dk_stg.aliases
    assert azom_dk_stg.secret_ref == "WP_SECRET_AZOM_DK_STAGING"
    assert azom_dk_stg.resolved_market() == "dk"
    assert azom_dk_stg.woocommerce is True
    assert azom_dk_stg.canary_paths == ("/", "/webshop/", "/cart/", "/checkout/")
    assert paired_staging_site(live_sites, "azom-dk") == azom_dk_stg
    assert paired_production_site(live_sites, "azom-dk-staging") == azom_dk
    assert azom_prod.staging_site_id == "azom-no-staging"
    assert azom_stg.production_site_id == "azom-no"
    assert azom_stg.canonical_url == "https://staging.azom.no"
    assert azom_stg.secret_ref == "WP_SECRET_AZOM_NO_STAGING"
    assert azom_stg.woocommerce is True
    assert azom_stg.canary_paths == ("/", "/butikk/", "/handlekurv/", "/kasse/")
    assert paired_staging_site(live_sites, "azom-no") == azom_stg
    assert paired_production_site(live_sites, "azom-no-staging") == azom_prod


def test_registry_pairing_validation_rejects_invalid_links(tmp_path: Path) -> None:
    base_site = {
        "display_name": "Site",
        "business_owner": "Azom",
        "hosting_provider": "unconfigured",
        "woocommerce": True,
        "maintenance_window": "not agreed",
    }

    # staging_site_id on staging site refused
    with pytest.raises(ValueError, match="staging_site_id is only allowed on production"):
        parse_site(
            {
                **base_site,
                "id": "stg-a",
                "canonical_url": "https://stg-a.example.test",
                "critical_urls": ["https://stg-a.example.test/"],
                "environment": "staging",
                "secret_ref": "WP_SECRET_STG_A",
                "staging_site_id": "stg-b",
            }
        )

    # production_site_id on production site refused
    with pytest.raises(ValueError, match="production_site_id is only allowed on staging"):
        parse_site(
            {
                **base_site,
                "id": "prod-a",
                "canonical_url": "https://prod-a.example.test",
                "critical_urls": ["https://prod-a.example.test/"],
                "environment": "production",
                "secret_ref": "WP_SECRET_PROD_A",
                "production_site_id": "prod-b",
            }
        )

    # Unknown staging target refused
    missing_reg = tmp_path / "missing.yaml"
    missing_reg.write_text(
        """sites:
  - id: prod-a
    display_name: Prod A
    canonical_url: https://prod-a.example.test
    environment: production
    staging_site_id: ghost-staging
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://prod-a.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_PROD_A
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown site"):
        load_sites(missing_reg, apply_overlay=False)

    # Non-1:1 (two prod sites sharing one staging site) refused
    shared_reg = tmp_path / "shared.yaml"
    shared_reg.write_text(
        """sites:
  - id: prod-a
    display_name: Prod A
    canonical_url: https://prod-a.example.test
    environment: production
    staging_site_id: stg-shared
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://prod-a.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_PROD_A
  - id: prod-b
    display_name: Prod B
    canonical_url: https://prod-b.example.test
    environment: production
    staging_site_id: stg-shared
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://prod-b.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_PROD_B
  - id: stg-shared
    display_name: Staging Shared
    canonical_url: https://stg.example.test
    environment: staging
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://stg.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_STG_SHARED
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="multiple production sites"):
        load_sites(shared_reg, apply_overlay=False)

    # Asymmetric pairing refused
    asym_reg = tmp_path / "asym.yaml"
    asym_reg.write_text(
        """sites:
  - id: prod-a
    display_name: Prod A
    canonical_url: https://prod-a.example.test
    environment: production
    staging_site_id: stg-a
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://prod-a.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_PROD_A
  - id: prod-b
    display_name: Prod B
    canonical_url: https://prod-b.example.test
    environment: production
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://prod-b.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_PROD_B
  - id: stg-a
    display_name: Staging A
    canonical_url: https://stg-a.example.test
    environment: staging
    production_site_id: prod-b
    business_owner: Azom
    hosting_provider: unconfigured
    woocommerce: true
    critical_urls: [https://stg-a.example.test/]
    maintenance_window: "not agreed"
    secret_ref: WP_SECRET_STG_A
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="asymmetric pairing"):
        load_sites(asym_reg, apply_overlay=False)


# ---------------------------------------------------------------------------
# 2. Protected Env Gates & Isolated Per-Site Clients
# ---------------------------------------------------------------------------


def test_protected_staging_env_gates_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    monkeypatch.delenv("AZOM_WP_STAGING_FIRST_REQUIRED", raising=False)
    for key in (
        "AZOM_WP_STAGING_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_FIRST_REQUIRED",
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
    ):
        assert key in PROTECTED_OVERLAY_KEYS

    assert staging_deploy_enabled() is False
    assert staging_first_required() is False
    assert staging_safety_required() is True
    assert allow_prod_page_publish() is False

    # Even when explicitly opted in via process env, overlay file MUST NOT downgrade/override protected staging keys
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    (tmp_path / "runtime.env").write_text(
        "AZOM_WP_STAGING_DEPLOY_ENABLED=1\n"
        "AZOM_WP_STAGING_FIRST_REQUIRED=0\n"
        "AZOM_WP_STAGING_SAFETY_REQUIRED=0\n"
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1\n",
        encoding="utf-8",
    )
    applied = apply_overlays(data_dir=tmp_path)
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED" not in applied
    assert "AZOM_WP_STAGING_FIRST_REQUIRED" not in applied
    assert staging_deploy_enabled() is False
    assert staging_first_required() is True
    assert staging_safety_required() is True
    assert allow_prod_page_publish() is False


def test_staging_woo_and_wp_clients_never_inherit_prod_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WOO_CONSUMER_KEY", "ck_prod_secret")
    monkeypatch.setenv("WOO_CONSUMER_SECRET", "cs_prod_secret")
    monkeypatch.setenv("WOO_CONSUMER_KEY_NO", "ck_prod_no")
    monkeypatch.setenv("WOO_CONSUMER_SECRET_NO", "cs_prod_no")
    monkeypatch.setenv("WP_USERNAME_NO", "prod-admin")
    monkeypatch.setenv("WP_APP_PASSWORD_NO", "prod-app-pass")
    monkeypatch.delenv("WP_SECRET_AZOM_NO_STAGING", raising=False)
    monkeypatch.delenv("WOO_SECRET_AZOM_NO_STAGING", raising=False)

    live_sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    stg = site_by_id(live_sites, "azom-no-staging")
    assert stg is not None

    assert woo_secret_env_name("azom-no-staging") == "WOO_SECRET_AZOM_NO_STAGING"
    # Staging MUST return None when its own WOO_SECRET_AZOM_NO_STAGING / WP_SECRET_AZOM_NO_STAGING is absent!
    assert woo_client_for_site(stg, use_mock=False) is None
    assert wp_client_for_site(stg, fallback_to_env=True) is None

    # Setting isolated staging secret binds strictly to staging URL and staging creds
    monkeypatch.setenv("WOO_SECRET_AZOM_NO_STAGING", "ck_stg_only:cs_stg_only")
    stg_woo = woo_client_for_site(stg, use_mock=False)
    assert stg_woo is not None
    assert stg_woo.base_url == "https://staging.azom.no"
    assert stg_woo.consumer_key == "ck_stg_only"
    assert stg_woo.consumer_secret == "cs_stg_only"


def test_bridge_client_verifies_live_home_host_and_new_endpoints() -> None:
    # 1. Mock transport endpoints work deterministically
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.azom.no")
    tr_stg.files["theme/azom-child/style.css"] = b"/* staging */\n"
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg, expected_host="staging.azom.no")

    safety = bc_stg.staging_safety()
    assert safety["ok"] is True
    assert safety["safe_for_staging_deploy"] is True
    assert safety["blocking_reasons"] == []

    man = bc_stg.files_manifest(kind="theme", slug="azom-child")
    assert man["ok"] is True
    assert "style.css" in man["files"]

    up = bc_stg.pages_upsert(
        slug="kampanje",
        title="Kampanje",
        content="<p>Test</p>",
        status="publish",
    )
    assert up["ok"] is True and up["status"] == "publish" and up["action"] == "create"

    # 2. Live transport host mismatch raises BridgeHostMismatch on /health and /staging/safety
    class _LiveMismatchTransport:
        is_mock = False
        base_url = "https://staging.azom.no"

        def call(self, method: str, route: str, **_kwargs: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "home_host": "azom.no",  # WRONG HOST!
                "safe_for_staging_deploy": True,
            }

    bc_live = WpBridgeClient(
        site_id="azom-no-staging",
        transport=_LiveMismatchTransport(),
        expected_host="staging.azom.no",
    )
    with pytest.raises(BridgeHostMismatch) as exc_h:
        bc_live.health()
    assert exc_h.value.error_code == "BridgeHostMismatch"

    with pytest.raises(BridgeHostMismatch) as exc_s:
        bc_live.staging_safety()
    assert exc_s.value.error_code == "BridgeHostMismatch"


def test_wordpress_client_update_page_supports_full_update() -> None:
    tr = InMemoryWpTransport()
    client = WordPressClient(base_url="https://staging.azom.no", transport=tr)
    created = client.create_page(title="Initial", content="<p>One</p>", slug="landing", status="draft")
    assert created["status"] == "draft"
    updated = client.update_page(
        created["id"],
        title="Updated Landing",
        content="<!-- wp:html --><p>Two</p><!-- /wp:html -->",
        slug="landing-v2",
        status="publish",
        page_template="template-fullwidth.php",
    )
    assert updated.id == created["id"]
    assert updated.title == "Updated Landing"
    assert updated.status == "publish"


# ---------------------------------------------------------------------------
# 3. 4-Stage Promotion Pipeline (Code, Page Draft, Product Edits) & Bypass Closures
# ---------------------------------------------------------------------------


def test_full_4_stage_code_promotion_flow_and_direct_prod_bypass_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    now_box = [datetime(2026, 12, 3, 10, 0, tzinfo=UTC)]
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path, clock=lambda: now_box[0])

    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_prod.files["theme/azom-child/style.css"] = orig_style
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    bc_prod = WpBridgeClient(site_id="mock-shop", transport=tr_prod)
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)

    svc = WpOpsService(
        registry_path=MOCK_REGISTRY,
        data_dir=tmp_path,
        clock=lambda: now_box[0],
        bridge_factory=lambda s: bc_stg if s.id == "mock-staging" else bc_prod,
    )

    # 0. Direct production deploy via DeployOrchestrator MUST BE REFUSED (StagingApprovalRequired)
    orch = DeployOrchestrator(
        data_dir=tmp_path, registry_path=MOCK_REGISTRY, clock=lambda: now_box[0]
    )
    direct = orch.deploy_workspace(
        "mock-shop",
        plan_id,
        actor="oscar",
        base_sha256=base_sha,
        work_sha256=work_sha,
        transport_mode="bridge",
        bridge_client=bc_prod,
    )
    assert direct.ok is False
    assert direct.data["error_class"] == "StagingApprovalRequired"
    assert tr_prod.files["theme/azom-child/style.css"] == orig_style

    # Also direct promote_to_production before staging is refused
    early_promote = svc.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert early_promote.ok is False
    assert early_promote.data["error_class"] == "StagingApprovalRequired"

    # 1. Stage status read by Jonatan (WP_OPS_READ) with component parity
    st0 = svc.staging_status(
        "mock-shop", actor="jonatan", component_kind="theme", component_slug="azom-child"
    )
    assert st0.ok is True
    assert st0.data["paired"] is True
    assert st0.data["staging_site_id"] == "mock-staging"
    assert st0.data["staging_safety"]["safe_for_staging_deploy"] is True
    assert st0.data["parity"]["in_sync"] is True

    # 2. Deploy to staging: Jonatan & agent denied; Oscar succeeds
    for non_admin in ("jonatan", "agent"):
        den = svc.deploy_to_staging(
            "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor=non_admin
        )
        assert den.ok is False and den.data["error_class"] == "AccessDenied"

    dep = svc.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        transport_mode="bridge",
    )
    assert dep.ok is True, dep
    assert dep.data["status"] == "staging_deployed"
    assert dep.data["staging_site_id"] == "mock-staging"
    sd = dep.data["staging_deploy"]
    assert sd["work_sha256"] == work_sha
    assert sd["canary_ok"] is True
    assert sd["artifact_kinds"] == ["code"]
    assert sd["safety_verified"] is True
    assert b"#0a7" in tr_stg.files["theme/azom-child/style.css"]
    assert tr_prod.files["theme/azom-child/style.css"] == orig_style  # prod untouched!

    # Staging TTL extended to 7 days (168h): after 48h plan is STILL NOT expired!
    now_box[0] = now_box[0] + timedelta(hours=48)
    row_after_48h = plans.get(plan_id, site_id="mock-shop")
    assert row_after_48h is not None and row_after_48h["status"] == "staging_deployed"

    # Staging status shows plan in pending_staging_review and parity out of sync
    st1 = svc.staging_status(
        "mock-shop", actor="jonatan", component_kind="theme", component_slug="azom-child"
    )
    assert len(st1.data["pending_staging_review"]) == 1
    assert st1.data["parity"]["in_sync"] is False
    assert "style.css" in st1.data["parity"]["changed_files"]

    # 3. Human approval on staging: agent MUST be refused; Jonatan CAN approve!
    agent_app = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="agent")
    assert agent_app.ok is False
    assert agent_app.data["error_class"] == "AgentCannotSelfApproveStaging"

    # Wrong work_sha256 refused
    bad_app = svc.approve_staging_review("mock-shop", plan_id, work_sha256="0" * 64, actor="jonatan")
    assert bad_app.ok is False and bad_app.data["error_class"] == "DigestMismatch"

    jon_app = svc.approve_staging_review(
        "mock-shop",
        plan_id,
        work_sha256=work_sha,
        actor="jonatan",
        note="Ser toppen ut på staging!",
    )
    assert jon_app.ok is True, jon_app
    assert jon_app.data["status"] == "staging_approved"
    assert jon_app.data["staging_approval"]["approved_by"] == "jonatan"
    assert jon_app.data["staging_approval"]["staging_change_id"] == sd["change_id"]

    st2 = svc.staging_status("mock-shop", actor="jonatan")
    assert len(st2.data["ready_for_promotion"]) == 1

    # 4. Promote to production: Jonatan & agent refused; Oscar succeeds!
    for non_admin in ("jonatan", "agent"):
        den_p = svc.promote_to_production(
            "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor=non_admin
        )
        assert den_p.ok is False and den_p.data["error_class"] == "AccessDenied"

    promo = svc.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        transport_mode="bridge",
    )
    assert promo.ok is True, promo
    assert promo.data["status"] == "deployed"
    assert b"#0a7" in tr_prod.files["theme/azom-child/style.css"]
    pp = promo.data["production_promotion"]
    assert pp["staging_site_id"] == "mock-staging"
    assert pp["staging_change_id"] == sd["change_id"]
    assert pp["staging_approved_by"] == "jonatan"
    assert pp["promoted_by"] == "oscar"

    # ChangeLedger links prod change to staging parent_change_id!
    ledger = ChangeLedger(data_dir=tmp_path)
    stg_rec = ledger.get_change("mock-staging", sd["change_id"])
    prod_rec = ledger.get_change("mock-shop", pp["change_id"])
    assert stg_rec is not None and stg_rec["category"] == "staging_deploy"
    assert stg_rec["environment"] == "staging"
    assert prod_rec is not None and prod_rec["parent_change_id"] == sd["change_id"]
    assert prod_rec["environment"] == "production"


def test_editing_workspace_after_staging_approval_auto_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)

    dep = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True
    app = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan")
    assert app.ok is True

    # Now mutate work/ after staging approval -> MUST archive to staging_history, clear approval, revert to checks_incomplete!
    patched2 = plans.patch_file(
        "mock-shop",
        plan_id,
        "style.css",
        ".btn { background: #0a7; color: #fff; }",
        ".btn { background: #f00; color: #fff; }",
        actor="oscar",
    )
    assert patched2.ok is True
    reloaded = plans.get(plan_id, site_id="mock-shop")
    assert reloaded is not None
    assert reloaded["status"] == "checks_incomplete"
    assert reloaded["staging_deploy"] is None
    assert reloaded["staging_approval"] is None
    assert len(reloaded["staging_history"]) == 1
    assert reloaded["staging_history"][0]["reason"] == "work_sha256_changed"
    assert reloaded["staging_history"][0]["previous_status"] == "staging_approved"

    # Promoting the old or new work_sha256 now fails closed!
    blocked_old = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert blocked_old.ok is False and blocked_old.data["error_class"] == "DigestMismatch"

    blocked_new = svc.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=reloaded["base_sha256"],
        work_sha256=reloaded["work_sha256"],
        actor="oscar",
    )
    assert blocked_new.ok is False


def _install_staging_read_fixture(monkeypatch: pytest.MonkeyPatch, bridge: WpBridgeClient) -> None:
    """Supply independent synthetic stage evidence to tests exercising live flag ordering."""
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion._read_staging_render",
        lambda site, deploy, root, **_kw: {
            "ok": True, "fixture_ids": ["isolated_theme"], "render_sha256": "a" * 64,
            "deployed_work_sha256": deploy["work_sha256"],
        },
    )
    monkeypatch.setattr(type(bridge), "theme_architecture", lambda self, **kw: {"theme": {"stylesheet": "azom-child"}})


def test_staging_unsafe_blocks_deploy_and_live_gate_separation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path)

    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.staging_safety_override = {
        "safe_for_staging_deploy": False,
        "blocking_reasons": ["live_payment_gateways_active", "outbound_mail_not_sunk"],
    }
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path, bridge_factory=lambda _s: bc_stg)

    unsafe = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert unsafe.ok is False
    assert unsafe.data["error_class"] == "StagingUnsafe"
    assert "live_payment_gateways_active" in unsafe.data["blocking_reasons"]

    # Live mode: AZOM_WP_STAGING_DEPLOY_ENABLED=0 blocks staging deploy even when safety is OK
    tr_stg.staging_safety_override = None
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("AZOM_WP_STAGING_DEPLOY_ENABLED", raising=False)
    monkeypatch.delenv("AZOM_WP_LIVE_DEPLOY_ENABLED", raising=False)
    disabled = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert disabled.ok is False
    assert disabled.data["error_class"] == "StagingDeployDisabled"

    # Enabling AZOM_WP_STAGING_DEPLOY_ENABLED=1 allows staging deploy while keeping prod LiveDeployDisabled!
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    ok_stg = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert ok_stg.ok is True, ok_stg
    premature = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan")
    assert not premature.ok and premature.data["error_class"] == "StagingRenderVerificationRequired"
    _install_staging_read_fixture(monkeypatch, bc_stg)
    probe = svc.verify_staging_render("mock-shop", plan_id, actor="jonatan")
    assert probe.ok, probe.data
    app = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan")
    assert app.ok is True

    prod_disabled = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert prod_disabled.ok is False
    assert prod_disabled.data["error_class"] == "LiveDeployDisabled"


def test_reject_staging_review_with_and_without_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path)
    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path, bridge_factory=lambda _s: bc_stg)

    dep = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True
    assert b"#0a7" in tr_stg.files["theme/azom-child/style.css"]

    # Jonatan cannot pass rollback=True (requires WP_OPS_ADMIN)
    den_rb = svc.reject_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="Fixa färg", rollback=True
    )
    assert den_rb.ok is False and den_rb.data["error_class"] == "AccessDenied"

    # Oscar rejects WITH rollback=True -> rolls back staging via ChangeRollbackService
    rej = svc.reject_staging_review(
        "mock-shop",
        plan_id,
        work_sha256=work_sha,
        actor="oscar",
        note="Knappkontrast för låg",
        rollback=True,
        bridge_client=bc_stg,
    )
    assert rej.ok is True, rej
    assert rej.data["status"] == "tests_passed"
    assert rej.data["rolled_back"] is True
    assert tr_stg.files["theme/azom-child/style.css"] == orig_style
    reloaded = plans.get(plan_id, site_id="mock-shop")
    assert reloaded is not None
    assert reloaded["staging_deploy"] is None
    assert any("Knappkontrast för låg" in c["text"] for c in reloaded["comments"])


def test_page_draft_staging_publish_redeploy_and_prod_draft_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, _b, _w = _seed_prod_code_plan(tmp_path)
    root = workspace_root(tmp_path, "mock-shop", plan_id)
    draft_payload = {
        "schema_version": 1,
        "title": "CarPlay Kampanj",
        "slug": "carplay-kampanj",
        "body_html": "<section><h1>Trådlös CarPlay</h1><p>Enkel installation.</p></section>",
        "page_css": ".hero { color: #111; }",
    }
    (root / "work" / "page_draft.json").write_text(json.dumps(draft_payload), encoding="utf-8")
    assert plans.refresh("mock-shop", plan_id, actor="oscar").ok is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha, work_sha = str(row["base_sha256"]), str(row["work_sha256"])

    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    bc_prod = WpBridgeClient(site_id="mock-shop", transport=tr_prod)
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    svc = WpOpsService(
        registry_path=MOCK_REGISTRY,
        data_dir=tmp_path,
        bridge_factory=lambda s: bc_stg if s.id == "mock-staging" else bc_prod,
    )

    # Direct push_page_draft to production MUST be blocked!
    direct_draft = svc.push_page_draft(
        "mock-shop", plan_id, actor="oscar", base_sha256=base_sha, work_sha256=work_sha
    )
    assert direct_draft["ok"] is False
    assert direct_draft["error_class"] == "StagingApprovalRequired"

    # Deploy to staging publishes page on staging immediately
    dep1 = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep1.ok is True, dep1
    sd1 = dep1.data["staging_deploy"]
    assert "page_draft" in sd1["artifact_kinds"]
    assert sd1["staging_page_status"] == "publish"
    assert sd1["staging_page_url"] == "https://mock-staging.example.test/carplay-kampanj/"
    first_pid = sd1["staging_page_id"]
    assert first_pid in tr_stg.pages_store

    # Re-deploying updates SAME staging_page_id instead of duplicating!
    dep2 = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep2.ok is True, dep2
    assert dep2.data["staging_deploy"]["staging_page_id"] == first_pid
    assert len(tr_stg.pages_store) == 1

    # Human approves
    assert svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan").ok is True

    # Trying publish_page=True on prod without AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1 is refused!
    blocked_pub = svc.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        publish_page=True,
    )
    assert blocked_pub.ok is False
    assert blocked_pub.data["error_class"] == "ProdPagePublishDisabled"

    # Default prod promotion creates page strictly as status='draft'
    promo = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert promo.ok is True, promo
    assert promo.data["prod_page_status"] == "draft"
    prod_pid = promo.data["production_promotion"]["prod_page_id"]
    assert tr_prod.pages_store[prod_pid]["status"] == "draft"


def test_product_edits_staging_and_prod_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, _b, _w = _seed_prod_code_plan(tmp_path)
    root = workspace_root(tmp_path, "mock-shop", plan_id)
    (root / "work" / "product_edits.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "product_id": 501,
                "product_path": "/produkt/azom-pro-headset/",
                "title": "Azom Pro Headset 2026",
                "regular_price": "1290",
            }
        ),
        encoding="utf-8",
    )
    assert plans.refresh("mock-shop", plan_id, actor="oscar").ok is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha, work_sha = str(row["base_sha256"]), str(row["work_sha256"])

    woo_stg_tr = InMemoryWooTransport()
    woo_prod_tr = InMemoryWooTransport()
    woo_stg = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_stg_tr)
    woo_prod = WooCommerceClient(base_url="https://mock-shop.example.test", transport=woo_prod_tr)

    promo_svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda s: woo_stg if s.id == "mock-staging" else woo_prod,
    )

    dep = promo_svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True, dep
    assert "product_edits" in dep.data["staging_deploy"]["artifact_kinds"]
    assert woo_stg_tr.products["501"]["name"] == "Azom Pro Headset 2026"
    assert woo_stg_tr.products["501"]["regular_price"] == "1290"
    assert woo_prod_tr.products["501"]["name"] == "Azom Pro Headset"  # prod untouched!

    assert promo_svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="oscar").ok is True
    promo = promo_svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert promo.ok is True, promo
    assert woo_prod_tr.products["501"]["name"] == "Azom Pro Headset 2026"
    assert woo_prod_tr.products["501"]["regular_price"] == "1290"


def test_legacy_file_editor_apply_blocked_on_production_and_unpaired_prod_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    prop = svc.propose_file(
        "mock-shop",
        "theme",
        "twentytwentyfive",
        "style.css",
        "/* mock theme */\nbody { color: red; }\n",
        actor="oscar",
    )
    assert prop.ok is True
    fe_id = prop.data["plan"]["id"]
    applied = svc.apply_file(
        "mock-shop",
        fe_id,
        "/* mock theme */\nbody { color: red; }\n",
        actor="oscar",
    )
    assert applied.ok is False
    assert applied.data["error_class"] == "StagingApprovalRequired"

    # Unpaired production site refuses staging deploy & direct deploy with StagingMirrorNotConfigured
    unpaired_reg = _write_unpaired_prod_registry(tmp_path)
    monkeypatch.setenv("WP_SECRET_SOLO_PROD", "solo:pass")
    _plans_u, pid_u, b_u, w_u = _seed_prod_code_plan(
        tmp_path, site_id="solo-prod", registry_path=unpaired_reg
    )
    svc_u = WpOpsService(registry_path=unpaired_reg, data_dir=tmp_path)
    no_stg = svc_u.deploy_to_staging("solo-prod", pid_u, base_sha256=b_u, work_sha256=w_u, actor="oscar")
    assert no_stg.ok is False
    assert no_stg.data["error_class"] == "StagingMirrorNotConfigured"

    orch_u = DeployOrchestrator(data_dir=tmp_path, registry_path=unpaired_reg)
    no_stg_prod = orch_u.deploy_workspace(
        "solo-prod", pid_u, actor="oscar", base_sha256=b_u, work_sha256=w_u
    )
    assert no_stg_prod.ok is False
    assert no_stg_prod.data["error_class"] == "StagingMirrorNotConfigured"

    # Kill switch blocks staging deploy and prod promote
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "1")
    killed = svc.deploy_to_staging("mock-shop", pid_u, base_sha256=b_u, work_sha256=w_u, actor="oscar")
    assert killed.ok is False and killed.data["error_class"] == "DeployKillSwitchActive"


def test_blank_actor_cannot_approve_or_reject_staging_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)

    dep = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True

    for blank in ("", "   ", "\t"):
        app_res = svc.approve_staging_review(
            "mock-shop", plan_id, work_sha256=work_sha, actor=blank
        )
        assert app_res.ok is False
        assert app_res.data["error_class"] == "AgentCannotSelfApproveStaging"

        rej_res = svc.reject_staging_review(
            "mock-shop", plan_id, work_sha256=work_sha, actor=blank, note="nope"
        )
        assert rej_res.ok is False
        assert rej_res.data["error_class"] == "AgentCannotSelfApproveStaging"

    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    assert row["status"] == "staging_deployed"
    assert row["staging_approval"] is None


def test_staging_rollback_enforces_code_edit_and_supports_page_and_product_with_isolated_woo_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.rbac import ROLE_PERMISSIONS, Permission
    from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, _b, _w = _seed_prod_code_plan(tmp_path)
    root = workspace_root(tmp_path, "mock-shop", plan_id)
    (root / "work" / "page_draft.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "title": "Rollback Test Page",
                "slug": "rollback-test-page",
                "body_html": "<section><h1>Hej</h1><p>Test</p></section>",
            }
        ),
        encoding="utf-8",
    )
    (root / "work" / "product_edits.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "product_id": 501,
                "product_path": "/produkt/azom-pro-headset/",
                "title": "Staging Temporary Title",
                "regular_price": "999",
            }
        ),
        encoding="utf-8",
    )
    assert plans.refresh("mock-shop", plan_id, actor="oscar").ok is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha, work_sha = str(row["base_sha256"]), str(row["work_sha256"])

    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    woo_stg_tr = InMemoryWooTransport()
    woo_stg = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_stg_tr)

    promo_svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda _s: bc_stg,
        woo_client_factory=lambda _s: woo_stg,
    )
    dep = promo_svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True, dep
    sd = dep.data["staging_deploy"]
    assert set(sd["artifact_kinds"]) == {"code", "page_draft", "product_edits"}
    assert len(sd["change_ids"]) == 3
    stg_pid = sd["staging_page_id"]
    assert tr_stg.pages_store[stg_pid]["status"] == "publish"
    assert woo_stg_tr.products["501"]["name"] == "Staging Temporary Title"

    # 1. File rollback of staging_deploy enforces Permission.CODE_EDIT
    ledger = ChangeLedger(data_dir=tmp_path)
    code_rec = ledger.get_change("mock-staging", sd["change_ids"][0])
    assert code_rec is not None and code_rec["category"] == "staging_deploy"
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    orig_full_admin = ROLE_PERMISSIONS["full_admin"]
    monkeypatch.setitem(
        ROLE_PERMISSIONS,
        "full_admin",
        frozenset(orig_full_admin - {Permission.CODE_EDIT, Permission.ADMIN}),
    )
    clear_rbac_cache()
    no_code_edit = rb_svc.execute_rollback(
        "mock-staging",
        code_rec["change_id"],
        actor="oscar",
        expected_before_sha256=str(code_rec["before_sha256"]),
        bridge_client=bc_stg,
    )
    assert no_code_edit.ok is False
    assert no_code_edit.data["error_class"] == "AccessDenied"
    monkeypatch.setitem(ROLE_PERMISSIONS, "full_admin", orig_full_admin)
    clear_rbac_cache()

    # 2. Live rollback of staging_product_deploy NEVER falls back to prod WOO_CONSUMER_KEY_*
    prod_rec = ledger.get_change("mock-staging", sd["change_ids"][2])
    assert prod_rec is not None and prod_rec["category"] == "staging_product_deploy"
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_RESTORE_ENABLED", "1")
    monkeypatch.setenv("WOO_CONSUMER_KEY", "ck_prod_must_not_be_used")
    monkeypatch.setenv("WOO_CONSUMER_SECRET", "cs_prod_must_not_be_used")
    monkeypatch.delenv("WOO_SECRET_MOCK_STAGING", raising=False)
    live_rb_blocked = rb_svc.execute_rollback(
        "mock-staging",
        prod_rec["change_id"],
        actor="oscar",
        expected_before_sha256=str(prod_rec["before_sha256"]),
    )
    assert live_rb_blocked.ok is False
    assert live_rb_blocked.data["error_class"] in {"RollbackFailed", "CurrentStateUnavailable"}
    assert "WOO_SECRET_" in live_rb_blocked.message
    monkeypatch.setenv("AZOM_USE_MOCK", "1")

    # 3. reject_staging_review(..., rollback=True) rolls back code + staging_page_deploy + staging_product_deploy!
    rej = promo_svc.reject_staging_review(
        "mock-shop",
        plan_id,
        work_sha256=work_sha,
        actor="oscar",
        note="Backa allt från staging",
        rollback=True,
    )
    assert rej.ok is True, rej
    assert rej.data["rolled_back"] is True
    assert len(rej.data["rollbacks"]) == 3
    assert tr_stg.files["theme/azom-child/style.css"] == orig_style
    assert tr_stg.pages_store[stg_pid]["status"] == "draft"
    assert woo_stg_tr.products["501"]["name"] == "Azom Pro Headset"
    assert woo_stg_tr.products["501"]["regular_price"] == "1490"


# ---------------------------------------------------------------------------
# 11. Lifecycle Protection, Multi-Artifact Atomicity, Iterate Loop, Isolation & Host Pinning
# ---------------------------------------------------------------------------


def test_lifecycle_protection_deployed_no_expire_no_supersede_checks_refresh_restart_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions (#43 #1, #2, #3, #4, #8; #42 #4)."""
    _setup_mock_env(tmp_path, monkeypatch)
    now = [datetime(2026, 11, 20, 12, 0, tzinfo=UTC)]
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path, clock=lambda: now[0])

    # Paired production site in tests_passed is staging-ready (not "endast staging kan stageas")
    row_tp = plans.get(plan_id, site_id="mock-shop")
    assert row_tp is not None
    ready_tp, reason_tp = plans.staging_readiness(row_tp, changed_count=1)
    assert ready_tp is True and reason_tp == "redo för staging"

    # Unpaired solo production site still reports "endast staging kan stageas"
    solo_reg = _write_unpaired_prod_registry(tmp_path)
    solo_plans = ReviewPlans(data_dir=tmp_path, registry_path=solo_reg, clock=lambda: now[0])
    ready_solo, reason_solo = solo_plans.staging_readiness(
        {"site_id": "solo-prod", "environment": "production", "status": "tests_passed", "risk": "low"},
        changed_count=1,
    )
    assert ready_solo is False and reason_solo == "endast staging kan stageas"

    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_prod.files["theme/azom-child/style.css"] = orig_style
    bc_map = {
        "mock-staging": WpBridgeClient(site_id="mock-staging", transport=tr_stg),
        "mock-shop": WpBridgeClient(site_id="mock-shop", transport=tr_prod),
    }
    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        clock=lambda: now[0],
        bridge_factory=lambda s: bc_map[s.id],
    )

    dep = svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert dep.ok is True, dep

    # staging_deployed: staging_readiness label, checks refused, auto-supersede refused
    row_sd = plans.get(plan_id, site_id="mock-shop")
    assert row_sd is not None
    r_sd, lbl_sd = plans.staging_readiness(row_sd, changed_count=1)
    assert r_sd is False and "deployad på staging" in lbl_sd
    chk_sd = plans.run_checks("mock-shop", plan_id, actor="agent")
    assert chk_sd.ok is False and chk_sd.data["error_class"] == "PlanNotEditable"

    other_open = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="agent",
        summary="Unrelated sandbox draft",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert other_open.ok is True
    row_sd_after = plans.get(plan_id, site_id="mock-shop")
    assert row_sd_after is not None and not row_sd_after.get("superseded_by")

    # Approve staging -> staging_approved: readiness label, checks refused, no-op refresh preserves checks/check_run
    app = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK")
    assert app.ok is True, app
    row_sa = plans.get(plan_id, site_id="mock-shop")
    assert row_sa is not None
    r_sa, lbl_sa = plans.staging_readiness(row_sa, changed_count=1)
    assert r_sa is False and "godkänd på staging" in lbl_sa
    assert plans.run_checks("mock-shop", plan_id, actor="agent").ok is False

    # No-op refresh must preserve checks & check_run so promotion succeeds!
    ref = plans.refresh("mock-shop", plan_id, actor="oscar")
    assert ref.ok is True
    row_sa_ref = plans.get(plan_id, site_id="mock-shop")
    assert row_sa_ref is not None
    assert row_sa_ref["status"] == "staging_approved"
    assert row_sa_ref["checks"] and row_sa_ref["check_run"].get("published") is True

    # extend() uses effective_expires_at (168h staging TTL), not stale raw 12h expires_at
    raw_rows = plans.store.load()
    for p in raw_rows:
        if p["plan_id"] == plan_id:
            p["expires_at"] = (now[0] + timedelta(hours=12)).isoformat()
            p["sandbox"]["state"] = "running"
    plans.store.save(raw_rows)
    now[0] = now[0] + timedelta(hours=24)
    ext = plans.extend("mock-shop", plan_id, actor="oscar")
    assert ext.ok is True, ext
    assert datetime.fromisoformat(ext.data["expires_at"]) > now[0] + timedelta(hours=150)

    # A workspace extension cannot renew a seven-day human sign-off.
    from ecom_ops.wp_ops.review.store import check_staging_approval

    extended = dict(row_sa_ref, expires_at=(now[0] + timedelta(days=30)).isoformat())
    for days, valid in ((0, True), (6, False), (8, False)):
        error = check_staging_approval(
            extended, expected_staging_site_id="mock-staging", work_sha256=work_sha,
            now=now[0] + timedelta(days=days),
        )
        assert (error is None) is valid

    # note_process_restart stops sandbox WITHOUT overwriting staging_approved status
    restarted = plans.note_process_restart(actor="agent")
    assert restarted >= 1
    row_after_restart = plans.get(plan_id, site_id="mock-shop")
    assert row_after_restart is not None and row_after_restart["status"] == "staging_approved"

    # Promote to production -> deployed
    prom = svc.promote_to_production("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert prom.ok is True, prom
    row_dep = plans.get(plan_id, site_id="mock-shop")
    assert row_dep is not None
    r_dep, lbl_dep = plans.staging_readiness(row_dep, changed_count=1)
    assert r_dep is False and "promoverad" in lbl_dep

    # Deployed plan NEVER expires even +30 days later (only the unrelated sandbox draft other_open expires!),
    # and backup-restore missing workspace never flips it to not_resumable
    now[0] = now[0] + timedelta(days=30)
    assert plans.expire_due(actor="agent") == 1
    row_other = plans.store.find_row("mock-shop", str(other_open.data["plan_id"]))
    assert row_other is not None and row_other["status"] == "expired"
    row_30d = plans.store.get_or_expire("mock-shop", plan_id)
    assert row_30d is not None and row_30d["status"] == "deployed"

    import shutil

    shutil.rmtree(workspace_root(tmp_path, "mock-shop", plan_id))
    row_restored = plans.store.find_row("mock-shop", plan_id)
    assert row_restored is not None and row_restored["status"] == "deployed"


def test_multi_artifact_prevalidation_partial_failure_locking_and_rollback_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions (#40 #4; #42 #10): pre-validate before writes, partial change IDs, double-click lock, rollback retry, scrubbed error."""
    import threading
    import time

    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, _b, _w = _seed_prod_code_plan(tmp_path)
    root = workspace_root(tmp_path, "mock-shop", plan_id)

    # 1. Invalid stock_quantity is caught cleanly as InvalidProductEdits (never unhandled ValueError)
    #    and invalid product_edits.json fails pre-validation BEFORE Step 1 code deploy!
    from ecom_ops.wp_ops.staging_promotion import _validate_product_edits

    bad_specs, bad_val_err = _validate_product_edits({"product_id": "501", "stock_quantity": "not-an-int"})
    assert bad_specs is None and bad_val_err is not None
    assert bad_val_err.data["error_class"] == "InvalidProductEdits"
    bad_bool, bad_bool_err = _validate_product_edits({"product_id": "501", "stock_quantity": True})
    assert bad_bool is None and bad_bool_err is not None
    assert bad_bool_err.data["error_class"] == "InvalidProductEdits"

    (root / "work" / "product_edits.json").write_text(
        json.dumps({"schema_version": 1, "product_id": "501", "unsupported_only": "noop"}),
        encoding="utf-8",
    )
    plans.refresh("mock-shop", plan_id, actor="oscar")
    plans.run_checks("mock-shop", plan_id, actor="oscar")
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha, work_sha = str(row["base_sha256"]), str(row["work_sha256"])

    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    woo_tr = InMemoryWooTransport()
    woo_client = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr)

    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda _s: bc_stg,
        woo_client_factory=lambda _s: woo_client,
    )
    bad_qty = svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert bad_qty.ok is False
    assert bad_qty.data["error_class"] == "InvalidProductEdits"
    assert bad_qty.data["executed"] is False
    assert tr_stg.files["theme/azom-child/style.css"] == orig_style  # untouched!

    # 2. Unexpected safety exception must NOT leak raw secret text in user-facing message (#42 #10)
    class _LeakySafetyBridge:
        is_live = True

        def staging_safety(self) -> dict[str, Any]:
            raise RuntimeError("secret_token=SUPER_SECRET_DO_NOT_LEAK")

    leaky_svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda _s: _LeakySafetyBridge(),
        woo_client_factory=lambda _s: woo_client,
    )
    (root / "work" / "product_edits.json").write_text(
        json.dumps({"schema_version": 1, "product_path": "/produkt/nonexistent-sku/", "name": "Will Fail Step 3"}),
        encoding="utf-8",
    )
    plans.refresh("mock-shop", plan_id, actor="oscar")
    plans.run_checks("mock-shop", plan_id, actor="oscar")
    row2 = plans.get(plan_id, site_id="mock-shop")
    assert row2 is not None
    base_sha, work_sha = str(row2["base_sha256"]), str(row2["work_sha256"])

    scrubbed = leaky_svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert scrubbed.ok is False
    assert scrubbed.data["error_class"] == "StagingUnsafe"
    assert "SUPER_SECRET_DO_NOT_LEAK" not in scrubbed.message

    # 3. Missing product fails preflight BEFORE Step 1 code deploy (executed=False),
    #    while transient write error in Step 3 after Step 1 applied returns executed=True + partial_applied_change_ids
    preflight_miss = svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert preflight_miss.ok is False
    assert preflight_miss.data["error_class"] == "ProductNotFound"
    assert preflight_miss.data["executed"] is False
    assert tr_stg.files["theme/azom-child/style.css"] == orig_style

    class _FailWriteWoo:
        def __init__(self, inner: WooCommerceClient) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def update_product(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError("woo transient write error")

    (root / "work" / "product_edits.json").write_text(
        json.dumps({"schema_version": 1, "product_path": "/produkt/azom-pro-headset/", "name": "Will Fail Step 3 Write"}),
        encoding="utf-8",
    )
    plans.refresh("mock-shop", plan_id, actor="oscar")
    plans.run_checks("mock-shop", plan_id, actor="oscar")
    row_step3 = plans.get(plan_id, site_id="mock-shop")
    assert row_step3 is not None
    base_sha, work_sha = str(row_step3["base_sha256"]), str(row_step3["work_sha256"])

    partial_svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda _s: bc_stg,
        woo_client_factory=lambda _s: _FailWriteWoo(woo_client),
    )
    partial = partial_svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert partial.ok is False
    # A transient (non-definitive) write error with an unchanged target stays write_outcome_unknown:
    # the remote write may still complete, so the next deploy reconciles before writing again.
    assert partial.data["error_class"] == "WriteOutcomeUnknown"
    assert partial.data["executed"] is True
    assert len(partial.data["partial_applied_change_ids"]) == 1

    # 4. Fix product_edits + add page_draft -> deploy to staging -> partial rollback retry skips AlreadyRolledBack
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    (root / "work" / "product_edits.json").write_text(
        json.dumps({"schema_version": 1, "product_path": "/produkt/azom-pro-headset/", "name": "Headset V2"}),
        encoding="utf-8",
    )
    (root / "work" / "page_draft.json").write_text(
        json.dumps({"schema_version": 1, "title": "Retry Page", "slug": "retry-page", "body_html": "<p>Hi</p>"}),
        encoding="utf-8",
    )
    plans.refresh("mock-shop", plan_id, actor="oscar")
    plans.run_checks("mock-shop", plan_id, actor="oscar")
    row3 = plans.get(plan_id, site_id="mock-shop")
    assert row3 is not None
    base_sha, work_sha = str(row3["base_sha256"]), str(row3["work_sha256"])

    dep3 = svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert dep3.ok is True, dep3
    cids = dep3.data["change_ids"]
    assert len(cids) == 3

    # Pre-roll back the last change (product) to simulate a partial failure on first reject attempt
    from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

    ledger = ChangeLedger(data_dir=tmp_path)
    last_rec = ledger.get_change("mock-staging", cids[-1])
    assert last_rec is not None
    pre_rb = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).execute_rollback(
        "mock-staging",
        cids[-1],
        actor="oscar",
        expected_before_sha256=str(last_rec["before_sha256"]),
        woo_client=woo_client,
    )
    assert pre_rb.ok is True

    # Retry reject_staging_review(..., rollback=True) must skip already-rolled-back change and finish cleanly!
    rej = svc.reject_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="oscar", note="Retry rollback", rollback=True
    )
    assert rej.ok is True, rej
    assert rej.data["rolled_back"] is True
    assert any(r.get("already_rolled_back") is True for r in rej.data["rollbacks"])

    # 5. Concurrent double-click on promote_to_production(): exactly 1 succeeds, 1 fails closed!
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_prod.files["theme/azom-child/style.css"] = orig_style
    prod_writes = 0
    orig_apply = tr_prod.call

    def _slow_prod_call(method: str, route: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal prod_writes
        if method == "POST" and route == "/azom-ops/v1/apply" and not (kwargs.get("payload") or {}).get("dry_run"):
            prod_writes += 1
            time.sleep(0.08)
        return orig_apply(method, route, **kwargs)

    tr_prod.call = _slow_prod_call  # type: ignore[method-assign]
    bc_map = {
        "mock-staging": bc_stg,
        "mock-shop": WpBridgeClient(site_id="mock-shop", transport=tr_prod),
    }
    woo_prod = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    svc_conc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: bc_map[s.id],
        woo_client_factory=lambda s: woo_client if s.id == "mock-staging" else woo_prod,
    )
    assert svc_conc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar").ok
    assert svc_conc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan").ok

    results: list[Any] = []

    def _run_prom() -> None:
        results.append(
            svc_conc.promote_to_production(
                "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
            )
        )

    t1 = threading.Thread(target=_run_prom)
    t2 = threading.Thread(target=_run_prom)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert len(results) == 2
    assert sum(1 for r in results if r.ok) == 1
    assert sum(1 for r in results if not r.ok) == 1
    assert prod_writes == 1


def test_iterate_on_staging_loop_and_direct_staging_orchestrator_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions (#40 #5, #14d): Jonatan reject(rollback=False) -> edit v2 -> redeploy v2 + direct staging gate."""
    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, _b, _w = _seed_prod_code_plan(tmp_path)
    # Also create a brand-new file in v1
    assert plans.create_file("mock-shop", plan_id, "assets/v1.css", ".v1 { color: red; }\n", actor="oscar").ok
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok
    row1 = plans.get(plan_id, site_id="mock-shop")
    assert row1 is not None
    base_sha1, work_sha1 = str(row1["base_sha256"]), str(row1["work_sha256"])

    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    svc = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY, bridge_factory=lambda _s: bc_stg)

    # v1 deploy to staging
    d1 = svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha1, work_sha256=work_sha1, actor="oscar")
    assert d1.ok is True, d1
    assert b"#0a7" in tr_stg.files["theme/azom-child/style.css"]
    assert tr_stg.files["theme/azom-child/assets/v1.css"] == b".v1 { color: red; }\n"

    # Jonatan rejects with rollback=False (leaving v1 bytes on staging!)
    rej = svc.reject_staging_review("mock-shop", plan_id, work_sha256=work_sha1, actor="jonatan", note="Justera färg", rollback=False)
    assert rej.ok is True, rej

    # Agent edits wr-* to v2 (both modified style.css and newly created assets/v1.css!)
    assert plans.patch_file("mock-shop", plan_id, "style.css", "#0a7", "#0055ff", actor="agent").ok
    assert plans.patch_file("mock-shop", plan_id, "assets/v1.css", "red", "blue", actor="agent").ok
    assert plans.run_checks("mock-shop", plan_id, actor="agent").ok
    row2 = plans.get(plan_id, site_id="mock-shop")
    assert row2 is not None
    base_sha2, work_sha2 = str(row2["base_sha256"]), str(row2["work_sha256"])

    # Oscar re-deploys v2 to staging -> MUST succeed without StaleFile or FileExistsConflict!
    d2 = svc.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha2, work_sha256=work_sha2, actor="oscar")
    assert d2.ok is True, d2
    assert b"#0055ff" in tr_stg.files["theme/azom-child/style.css"]
    assert tr_stg.files["theme/azom-child/assets/v1.css"] == b".v1 { color: blue; }\n"

    # Direct DeployOrchestrator.deploy_workspace("mock-staging", ...) in live mode respects AZOM_WP_STAGING_DEPLOY_ENABLED=1
    stg_plans, stg_pid, stg_base, stg_work = _seed_prod_code_plan(tmp_path, site_id="mock-staging")
    del stg_plans
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "0")
    tr_stg2 = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg2.files["theme/azom-child/style.css"] = orig_style
    orch = DeployOrchestrator(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    direct = orch.deploy_workspace(
        "mock-staging",
        stg_pid,
        actor="oscar",
        base_sha256=stg_base,
        work_sha256=stg_work,
        bridge_client=WpBridgeClient(site_id="mock-staging", transport=tr_stg2),
    )
    assert direct.ok is True, direct


def test_credential_isolation_host_pinning_slug_lookup_and_bridge_pages_upsert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions (#40 #8, #9, #12, #13): push_page_draft isolation, ?slug= lookup, missing home_host fail-closed, pages_upsert contract."""
    import hashlib

    _setup_mock_env(tmp_path, monkeypatch)

    # 1. WooCommerce ?slug= lookup works for hyphenated slugs
    woo_tr = InMemoryWooTransport()
    woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr)
    by_slug = woo.list_products(per_page=20, slug="azom-pro-headset")
    assert len(by_slug) == 1 and str(by_slug[0]["id"]) == "501"
    svc = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert svc._resolve_product_id(woo, {"product_path": "/produkt/azom-pro-headset/"}) == "501"

    # 2. Bridge pages_upsert: empty slug derived from title, canonical sha256 includes css+template, explicit "" clears meta
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    res_create = bc_stg.pages_upsert(
        slug="",
        title="CarPlay Guide",
        content="<p>Hello</p>",
        page_css=".a{color:red}",
        status="publish",
        page_template="tpl-guide.php",
    )
    assert res_create["created"] is True
    assert res_create["slug"] == "carplay-guide"
    expected_sha = hashlib.sha256(b"CarPlay Guide\n<p>Hello</p>\npublish\n.a{color:red}\ntpl-guide.php").hexdigest()
    assert res_create["after_sha256"] == expected_sha

    # Explicit "" clears page_css and page_template; None preserves them
    pid = int(res_create["page_id"])
    res_preserve = bc_stg.pages_upsert(slug="carplay-guide", title="CarPlay Guide", content="<p>Hello 2</p>", status="publish", page_id=pid)
    assert tr_stg.pages_store[pid]["page_css"] == ".a{color:red}"
    assert tr_stg.pages_store[pid]["page_template"] == "tpl-guide.php"
    assert res_preserve["before"]["page_css"] == ".a{color:red}"

    res_clear = bc_stg.pages_upsert(
        slug="carplay-guide", title="CarPlay Guide", content="<p>Hello 3</p>", page_css="", page_template="", status="publish", page_id=pid
    )
    assert res_clear["ok"] is True
    assert tr_stg.pages_store[pid]["page_css"] == ""
    assert tr_stg.pages_store[pid]["page_template"] == ""

    # 3. WP REST draft create applies page_template via update_page()
    update_calls: list[dict[str, Any]] = []

    class _SpyWpRest:
        def create_page(self, **kw: Any) -> dict[str, Any]:
            return {"id": 88, "slug": kw["slug"] or "tpl-page", "link": "https://mock-staging.example.test/tpl-page/"}

        def update_page(self, page_id: int, **kw: Any) -> Any:
            update_calls.append({"page_id": page_id, **kw})
            return type("P", (), {"id": page_id, "link": "https://mock-staging.example.test/tpl-page/"})()

    stg_site = site_by_id(load_sites(MOCK_REGISTRY), "mock-staging")
    assert stg_site is not None
    p_info, p_err = svc._apply_page_draft(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        draft_data={
            "title": "Tpl Page",
            "slug": "tpl-page",
            "page_css": "",
            "page_template": "template-full.php",
            "sanitized_body": "<p>Body</p>",
            "gutenberg_html": "<!-- wp:html -->\n<p>Body</p>\n<!-- /wp:html -->",
            "gutenberg_body_only": "<!-- wp:html -->\n<p>Body</p>\n<!-- /wp:html -->",
        },
        status="draft",
        actor="oscar",
        existing_page_id=None,
        allow_prod_publish_flag=False,
        category="staging_page_deploy",
        parent_change_id=None,
        bridge_client=None,
        wp_client=_SpyWpRest(),
    )
    assert p_err is None and p_info is not None
    assert any(c.get("page_template") == "template-full.php" for c in update_calls)

    # 4. _verify_live_host() fails closed when home_host is missing/empty on live health() / staging_safety()
    class _LiveMissingHostTransport:
        is_mock = False
        base_url = "https://azom.no"

        def call(self, method: str, route: str, **_kw: Any) -> dict[str, Any]:
            return {"ok": True}

    live_bc = WpBridgeClient(site_id="azom-no", transport=_LiveMissingHostTransport(), expected_host="azom.no")
    with pytest.raises(BridgeHostMismatch):
        live_bc.health()
    with pytest.raises(BridgeHostMismatch):
        live_bc.staging_safety()

    # promote_to_production() in live mode calls prod_bc.health() and blocks on missing/mismatched home_host!
    plans, pid_prod, b_sha, w_sha = _seed_prod_code_plan(tmp_path)
    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    svc_m = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY, bridge_factory=lambda _s: bc_stg)
    assert svc_m.deploy_to_staging("mock-shop", pid_prod, base_sha256=b_sha, work_sha256=w_sha, actor="oscar").ok
    assert svc_m.approve_staging_review("mock-shop", pid_prod, work_sha256=w_sha, actor="jonatan").ok

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    svc_live_host = StagingPromotionService(
        data_dir=tmp_path, registry_path=MOCK_REGISTRY, bridge_factory=lambda _s: live_bc
    )
    wrong_mode = svc_live_host.promote_to_production(
        "mock-shop", pid_prod, base_sha256=b_sha, work_sha256=w_sha, actor="oscar"
    )
    assert not wrong_mode.ok and wrong_mode.data["error_class"] == "StagingRenderVerificationRequired"
    _install_staging_read_fixture(monkeypatch, bc_stg)
    probe = svc_m.verify_staging_render("mock-shop", pid_prod, actor="jonatan")
    assert probe.ok, probe.data
    assert svc_m.approve_staging_review("mock-shop", pid_prod, work_sha256=w_sha, actor="jonatan").ok
    blocked_host = svc_live_host.promote_to_production(
        "mock-shop", pid_prod, base_sha256=b_sha, work_sha256=w_sha, actor="oscar"
    )
    assert blocked_host.ok is False and blocked_host.data["error_class"] == "BridgeHostMismatch"

    # 5. review/deploy.py::push_page_draft() staging credential isolation & kill/enable guards (#40 #8)
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    stg_plans, stg_plan_id, _sb, _sw = _seed_prod_code_plan(tmp_path, site_id="mock-staging")
    stg_root = workspace_root(tmp_path, "mock-staging", stg_plan_id)
    (stg_root / "work" / "page_draft.json").write_text(
        json.dumps({"schema_version": 1, "title": "Stg Draft", "slug": "stg-draft", "body_html": "<p>Safe</p>"}),
        encoding="utf-8",
    )
    stg_plans.refresh("mock-staging", stg_plan_id, actor="oscar")
    stg_plans.run_checks("mock-staging", stg_plan_id, actor="oscar")
    srow = stg_plans.get(stg_plan_id, site_id="mock-staging")
    assert srow is not None
    sb, sw = str(srow["base_sha256"]), str(srow["work_sha256"])

    # Kill switch blocks staging push_page_draft
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "1")
    killed = stg_plans.push_page_draft("mock-staging", stg_plan_id, actor="oscar", base_sha256=sb, work_sha256=sw)
    assert killed["ok"] is False and killed["error_class"] == "DeployKillSwitchActive"
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    # Live mode requires AZOM_WP_STAGING_DEPLOY_ENABLED=1 on staging
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_REST_READS", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "0")
    disabled_stg = stg_plans.push_page_draft("mock-staging", stg_plan_id, actor="oscar", base_sha256=sb, work_sha256=sw)
    assert disabled_stg["ok"] is False and disabled_stg["error_class"] == "StagingDeployDisabled"

    # Live mode on staging with missing WP_SECRET_MOCK_STAGING refuses fallback to prod WP_USERNAME/WP_APP_PASSWORD!
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.delenv("WP_SECRET_MOCK_STAGING", raising=False)
    monkeypatch.setenv("WP_USERNAME", "prod-admin")
    monkeypatch.setenv("WP_APP_PASSWORD", "prod-secret-password")
    no_fallback = stg_plans.push_page_draft("mock-staging", stg_plan_id, actor="oscar", base_sha256=sb, work_sha256=sw)
    assert no_fallback["ok"] is False and no_fallback["error_class"] == "WpClientUnavailable"


def test_deploy_to_staging_deterministic_gate_order_and_unprovisioned_before_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Job 100 vs 102 regression: live_deploy_enabled must not bypass StagingDeployDisabled, and unprovisioned must fail before StagingUnsafe."""
    _setup_mock_env(tmp_path, monkeypatch)
    _plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path)
    svc = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    # Switch to live mode with no staging bridge secret or flags set
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("AZOM_WP_STAGING_DEPLOY_ENABLED", raising=False)
    monkeypatch.delenv("AZOM_WP_BRIDGE_ENABLED", raising=False)
    monkeypatch.delenv("WP_BRIDGE_SECRET_MOCK_STAGING", raising=False)

    # 1. AZOM_WP_LIVE_DEPLOY_ENABLED=1 MUST NOT bypass AZOM_WP_STAGING_DEPLOY_ENABLED=0!
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    disabled = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert disabled.ok is False
    assert disabled.data["error_class"] == "StagingDeployDisabled"
    assert disabled.data["executed"] is False
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED" in disabled.data["missing_flags"]

    # Preflight mirrors exact deterministic gate & lists both missing flag and missing bridge secret
    pre_disabled = svc.staging_preflight("mock-shop")
    assert pre_disabled["can_push"] is False
    assert pre_disabled["blocker_code"] == "StagingDeployDisabled"
    assert pre_disabled["staging_mirror_state"] == "unprovisioned"
    assert pre_disabled["unprovisioned_reason"] == "bridge_disabled"
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED" in pre_disabled["missing_flags"]
    assert "WP_BRIDGE_SECRET_MOCK_STAGING" in pre_disabled["missing_env"]

    # 2. Kill switch overrides StagingDeployDisabled / StagingUnprovisioned
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    killed = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert killed.ok is False
    assert killed.data["error_class"] == "DeployKillSwitchActive"
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    # 3. StagingDeployEnabled=1 + Bridge disabled -> StagingUnprovisioned (NOT StagingUnsafe!)
    unprov_disabled_bridge = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert unprov_disabled_bridge.ok is False
    assert unprov_disabled_bridge.data["error_class"] == "StagingUnprovisioned"
    assert unprov_disabled_bridge.data["staging_mirror_state"] == "unprovisioned"
    assert unprov_disabled_bridge.data["unprovisioned_reason"] == "bridge_disabled"
    assert "AZOM_WP_BRIDGE_ENABLED" in unprov_disabled_bridge.data["missing_flags"]
    assert "WP_BRIDGE_SECRET_MOCK_STAGING" in unprov_disabled_bridge.data["missing_env"]

    # 4. Bridge enabled + missing staging secret -> StagingUnprovisioned with exact env var name
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    unprov_secret = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert unprov_secret.ok is False
    assert unprov_secret.data["error_class"] == "StagingUnprovisioned"
    assert (
        unprov_secret.data["unprovisioned_reason"]
        == "missing_staging_bridge_secret:WP_BRIDGE_SECRET_MOCK_STAGING"
    )
    assert unprov_secret.data["missing_env"] == ["WP_BRIDGE_SECRET_MOCK_STAGING"]
    assert "WP_BRIDGE_SECRET_MOCK_STAGING" in unprov_secret.message

    pre_unprov = svc.staging_preflight("mock-shop")
    assert pre_unprov["can_push"] is False
    assert pre_unprov["blocker_code"] == "StagingUnprovisioned"
    assert (
        pre_unprov["unprovisioned_reason"]
        == "missing_staging_bridge_secret:WP_BRIDGE_SECRET_MOCK_STAGING"
    )

    # 5. Once secret is configured, preflight is ready and unsafe remote safety returns StagingUnsafe
    monkeypatch.setenv("WP_BRIDGE_SECRET_MOCK_STAGING", "x" * 40)
    pre_ready = svc.staging_preflight("mock-shop")
    assert pre_ready["can_push"] is True
    assert pre_ready["staging_bridge_configured"] is True
    assert pre_ready["blocker_code"] == ""

    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.staging_safety_override = {
        "safe_for_staging_deploy": False,
        "blocking_reasons": ["noindex_disabled"],
    }
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    unsafe = svc.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        bridge_client=bc_stg,
    )
    assert unsafe.ok is False
    assert unsafe.data["error_class"] == "StagingUnsafe"


def test_high_risk_warns_and_takes_extra_backup_before_staging_and_prod_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """High-risk plans never hard-block; they warn and capture an extra pre-execution backup snapshot."""
    _setup_mock_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Checkout thankyou template tweak",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True
    plan_id = opened.data["plan_id"]
    patched = plans.patch_file(
        "mock-shop",
        plan_id,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0a7; color: #fff; }",
        actor="oscar",
    )
    assert patched.ok is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    assert row["risk"] == "high"
    base_sha = row["base_sha256"]
    work_sha = row["work_sha256"]

    ready, msg = plans.staging_readiness(row)
    assert ready is True
    assert "hög risk" in msg.lower()

    svc = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_res = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert stg_res.ok is True
    assert stg_res.data["high_risk_warning"] is True
    stg_backup_id = stg_res.data["high_risk_backup_change_id"]
    assert stg_backup_id.startswith("chg-")
    assert "extra förhandsbackup" in stg_res.message.lower()

    ledger = ChangeLedger(data_dir=tmp_path)
    stg_backup = ledger.get_change("mock-staging", stg_backup_id)
    assert stg_backup is not None
    assert stg_backup["category"] == "high_risk_backup"
    assert stg_backup["status"] == "backup_only"

    app_res = svc.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="High risk reviewed on staging"
    )
    assert app_res.ok is True

    prod_res = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert prod_res.ok is True
    assert prod_res.data["high_risk_warning"] is True
    prod_backup_id = prod_res.data["high_risk_backup_change_id"]
    assert prod_backup_id.startswith("chg-")
    assert prod_backup_id != stg_backup_id
    assert "extra förhandsbackup" in prod_res.message.lower()

    prod_backup = ledger.get_change("mock-shop", prod_backup_id)
    assert prod_backup is not None
    assert prod_backup["category"] == "high_risk_backup"
    assert prod_backup["status"] == "backup_only"

