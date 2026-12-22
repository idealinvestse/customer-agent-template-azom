"""Dashboard UI & route tests for Staging Mirror & 4-Stage Promotion Pipeline."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from _helpers import (
    MOCK_REGISTRY,
    REPO_ROOT,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    passing_catalog,
    seed_mock_child_theme,
)

from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.review.workspace_io import workspace_root
from ecom_ops.wp_ops.review_plan import ReviewPlans, VerifiedTheme


def _assert_strict_csp(html: str) -> None:
    inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.I)
    assert inline_scripts == [], f"Unexpected inline <script>: {inline_scripts}"
    lower = html.lower()
    assert "onclick=" not in lower
    assert "onsubmit=" not in lower
    assert "onchange=" not in lower


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_fn=None):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:mock-shop-secret-99999")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:mock-staging-secret-99999")
    for key in (
        "AZOM_WP_DEPLOY_KILL",
        "AZOM_WP_LIVE_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
        "AZOM_WP_BRIDGE_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()
    if seed_fn is not None:
        seed_fn(tmp_path)
    app = load_dashboard_app()
    app.config["TESTING"] = True
    return app.test_client()


def _seed_prod_code_plan(data_dir: Path) -> dict[str, str]:
    seed_mock_child_theme(data_dir, site_id="mock-shop", slug="azom-child")
    plans = ReviewPlans(data_dir=data_dir, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Staging pipeline CSS test",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    pid = str(opened.data["plan_id"])
    patched = plans.patch_file(
        "mock-shop",
        pid,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0f766e; color: #fff; }",
        actor="oscar",
    )
    assert patched.ok is True, patched
    checked = plans.run_checks("mock-shop", pid, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None and row["status"] == "tests_passed"
    return {
        "plan_id": pid,
        "base_sha": str(row["base_sha256"]),
        "work_sha": str(row["work_sha256"]),
    }


def _seed_prod_page_draft_plan(data_dir: Path) -> dict[str, str]:
    seed_mock_child_theme(data_dir, site_id="mock-shop", slug="azom-child")
    plans = ReviewPlans(data_dir=data_dir, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="CarPlay kampanjsida",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    pid = str(opened.data["plan_id"])
    root = workspace_root(data_dir, "mock-shop", pid)
    draft_payload = {
        "title": "CarPlay Kampanj",
        "slug": "carplay-kampanj",
        "page_type": "landing",
        "shell_path": "/",
        "body_html": "<section class='hero'><h1>CarPlay Kampanj</h1><p>Testinnehåll.</p></section>",
        "page_css": ".hero { padding: 24px; }",
        "synthetic_data": True,
    }
    (root / "work" / "page_draft.json").write_text(
        json.dumps(draft_payload, ensure_ascii=False), encoding="utf-8"
    )
    plans.patch_file(
        "mock-shop",
        pid,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #155e75; color: #fff; }",
        actor="oscar",
    )
    checked = plans.run_checks("mock-shop", pid, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None and row["status"] == "tests_passed"
    return {
        "plan_id": pid,
        "base_sha": str(row["base_sha256"]),
        "work_sha": str(row["work_sha256"]),
    }


def test_wp_sites_pairing_site_detail_mirror_card_and_staging_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _setup_app(tmp_path, monkeypatch)
    jonatan = dashboard_auth_headers(client, "jonatan")
    oscar = dashboard_auth_headers(client, "oscar")

    # /wp shows bidirectional Prod <-> Staging pairing badges
    sites_resp = client.get("/wp", headers=jonatan)
    assert sites_resp.status_code == 200
    sites_html = sites_resp.get_data(as_text=True)
    _assert_strict_csp(sites_html)
    assert "Staging-kopia: mock-staging" in sites_html
    assert "Kopia av: mock-shop" in sites_html
    assert 'data-staging-pair="mock-staging"' in sites_html
    assert 'data-production-pair="mock-shop"' in sites_html

    # /wp/mock-shop renders Staging-kopia & Promoveringskö card with safety badges & gates
    detail_resp = client.get("/wp/mock-shop", headers=jonatan)
    assert detail_resp.status_code == 200
    detail_html = detail_resp.get_data(as_text=True)
    _assert_strict_csp(detail_html)
    assert 'data-staging-mirror-panel="true"' in detail_html
    assert "mock-staging.example.test" in detail_html
    assert "WP_ENVIRONMENT_TYPE: staging" in detail_html
    assert "noindex: aktiv" in detail_html
    assert "mail_sink: aktiv" in detail_html
    assert "payment_gateways: säkra" in detail_html
    assert "webhooks_paused: pausade" in detail_html
    assert "AZOM_WP_STAGING_FIRST_REQUIRED" in detail_html
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED" in detail_html
    assert "AZOM_WP_LIVE_DEPLOY_ENABLED" in detail_html
    assert 'data-pending-staging-review="true"' in detail_html
    assert 'data-ready-for-promotion="true"' in detail_html

    # Missing CSRF on POST /staging/check fails closed with 400
    no_csrf = {k: v for k, v in jonatan.items() if k.lower() != "x-csrf-token"}
    assert client.post("/wp/mock-shop/staging/check", headers=no_csrf).status_code == 400

    # Both Jonatan (WP_OPS_READ) and Oscar can run POST /wp/<site_id>/staging/check
    chk_j = client.post("/wp/mock-shop/staging/check", headers=jonatan, follow_redirects=False)
    assert chk_j.status_code == 302
    assert "/wp/mock-shop" in chk_j.headers["Location"]

    chk_o = client.post("/wp/mock-shop/staging/check", headers=oscar, follow_redirects=True)
    assert chk_o.status_code == 200
    assert "Staging-säkerhet OK" in chk_o.get_data(as_text=True)

    # Unknown site -> 404
    assert client.post("/wp/no-such-site/staging/check", headers=oscar).status_code == 404


def test_full_four_stage_promotion_pipeline_e2e_jonatan_and_oscar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_code_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"

    jonatan = dashboard_auth_headers(client, "jonatan")
    oscar = dashboard_auth_headers(client, "oscar")
    oscar_no_csrf = {k: v for k, v in oscar.items() if k.lower() != "x-csrf-token"}
    jonatan_no_csrf = {k: v for k, v in jonatan.items() if k.lower() != "x-csrf-token"}

    # Missing CSRF on all 4 new routes -> 400
    assert client.post(f"{review_url}/deploy-staging", headers=oscar_no_csrf).status_code == 400
    assert client.post(f"{review_url}/staging-approve", headers=jonatan_no_csrf).status_code == 400
    assert client.post(f"{review_url}/staging-reject", headers=jonatan_no_csrf).status_code == 400
    assert client.post(f"{review_url}/promote-prod", headers=oscar_no_csrf).status_code == 400

    # Step 1 state: Step 4 is hard-disabled and locked; direct prod deploy/promote refused
    page1 = client.get(review_url, headers=oscar)
    assert page1.status_code == 200
    html1 = page1.get_data(as_text=True)
    _assert_strict_csp(html1)
    assert 'data-staging-pipeline="true"' in html1
    assert "Kräver först deploy och mänskligt godkännande på staging-kopian" in html1
    assert re.search(
        r'data-review-action="promote-prod"[^>]*disabled', html1, re.S
    )

    # Direct promote-prod before staging approval -> StagingApprovalRequired
    refused_promote = client.post(
        f"{review_url}/promote-prod",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    assert refused_promote.status_code == 200
    assert 'data-review-error="StagingApprovalRequired"' in refused_promote.get_data(as_text=True)
    assert ChangeLedger(data_dir=tmp_path).list_changes("mock-shop") == []

    # Direct /deploy-live on prod before staging approval -> StagingApprovalRequired
    refused_live = client.post(
        f"{review_url}/deploy-live",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    assert refused_live.status_code == 200
    assert 'data-review-error="StagingApprovalRequired"' in refused_live.get_data(as_text=True)
    assert ChangeLedger(data_dir=tmp_path).list_changes("mock-shop") == []

    # RBAC: Jonatan cannot deploy to staging or promote to prod
    assert (
        client.post(
            f"{review_url}/deploy-staging",
            data={"base_sha256": base_sha, "work_sha256": work_sha},
            headers=jonatan,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{review_url}/promote-prod",
            data={"base_sha256": base_sha, "work_sha256": work_sha},
            headers=jonatan,
        ).status_code
        == 403
    )

    # Step 2: Oscar deploys to paired staging mirror (mock-staging)
    step2 = client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    assert step2.status_code == 200
    html2 = step2.get_data(as_text=True)
    _assert_strict_csp(html2)
    assert 'data-status="staging_deployed"' in html2
    assert 'data-staging-live-link="true"' in html2
    assert "mock-staging.example.test" in html2
    assert 'data-staging-canary="ok"' in html2
    assert 'data-staging-change-id="chg-' in html2
    staging_changes = ChangeLedger(data_dir=tmp_path).list_changes("mock-staging")
    assert len(staging_changes) == 1
    assert ChangeLedger(data_dir=tmp_path).list_changes("mock-shop") == []

    # /wp/mock-shop now shows plan in pending_staging_review queue
    site_after_step2 = client.get("/wp/mock-shop", headers=jonatan).get_data(as_text=True)
    assert pid in site_after_step2

    # Step 3: Jonatan (viewer!) sees approve/reject forms (without Oscar rollback checkbox)
    jonatan_review = client.get(review_url, headers=jonatan)
    assert jonatan_review.status_code == 200
    j_html = jonatan_review.get_data(as_text=True)
    _assert_strict_csp(j_html)
    assert 'data-staging-approve-form="true"' in j_html
    assert "Godkänn efter test på staging" in j_html
    assert 'data-staging-reject-form="true"' in j_html
    assert "Begär ändring / avvisa staging" in j_html
    assert 'data-staging-reject-rollback="true"' not in j_html
    assert ".btn { background: #0f766e" not in j_html  # Diff remains hidden for viewer

    # Jonatan cannot pass rollback=1 to staging-reject
    assert (
        client.post(
            f"{review_url}/staging-reject",
            data={"work_sha256": work_sha, "note": "försök rollback", "rollback": "1"},
            headers=jonatan,
        ).status_code
        == 403
    )

    # Jonatan approves after testing on staging
    step3 = client.post(
        f"{review_url}/staging-approve",
        data={"work_sha256": work_sha, "note": "Testat på mobil och desktop — ser utmärkt ut!"},
        headers=jonatan,
    )
    assert step3.status_code == 200
    html3 = step3.get_data(as_text=True)
    _assert_strict_csp(html3)
    assert 'data-status="staging_approved"' in html3
    assert 'data-staging-approval-summary="true"' in html3
    assert 'data-staging-approved-by="jonatan"' in html3
    assert "Testat på mobil och desktop — ser utmärkt ut!" in html3

    # /wp/mock-shop lists plan under ready_for_promotion
    site_after_step3 = client.get("/wp/mock-shop", headers=oscar).get_data(as_text=True)
    assert "Öppna &amp; Promovera" in site_after_step3

    # Step 4: Oscar sees Promote button UNLOCKED and promotes to production
    oscar_ready = client.get(review_url, headers=oscar).get_data(as_text=True)
    assert not re.search(
        r'data-review-action="promote-prod"[^>]*disabled', oscar_ready, re.S
    )

    step4 = client.post(
        f"{review_url}/promote-prod",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    assert step4.status_code == 200
    html4 = step4.get_data(as_text=True)
    _assert_strict_csp(html4)
    assert 'data-status="deployed"' in html4
    assert 'data-production-promotion-summary="true"' in html4
    assert 'data-prod-change-id="chg-' in html4
    assert f'data-linked-staging-change-id="{staging_changes[0]["change_id"]}"' in html4
    prod_changes = ChangeLedger(data_dir=tmp_path).list_changes("mock-shop")
    assert len(prod_changes) == 1
    assert prod_changes[0]["parent_change_id"] == staging_changes[0]["change_id"]


def test_staging_reject_by_jonatan_and_oscar_with_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_code_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"
    jonatan = dashboard_auth_headers(client, "jonatan")
    oscar = dashboard_auth_headers(client, "oscar")

    # Deploy to staging, then Jonatan rejects without rollback
    client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    rej_j = client.post(
        f"{review_url}/staging-reject",
        data={"work_sha256": work_sha, "note": "Knappen behöver mer kontrast"},
        headers=jonatan,
    )
    assert rej_j.status_code == 200
    rej_j_html = rej_j.get_data(as_text=True)
    assert 'data-status="tests_passed"' in rej_j_html
    # Oscar sees Jonatan's rejection note recorded in review comments
    oscar_after_rej = client.get(review_url, headers=oscar).get_data(as_text=True)
    assert "Knappen behöver mer kontrast" in oscar_after_rej

    # Re-deploy to staging, then Oscar rejects WITH rollback=1
    client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    latest_stg = ChangeLedger(data_dir=tmp_path).list_changes("mock-staging")[0]
    rej_o = client.post(
        f"{review_url}/staging-reject",
        data={"work_sha256": work_sha, "note": "Rullar tillbaka staging", "rollback": "1"},
        headers=oscar,
    )
    assert rej_o.status_code == 200
    assert 'data-status="tests_passed"' in rej_o.get_data(as_text=True)
    after_rb = ChangeLedger(data_dir=tmp_path).get_change("mock-staging", latest_stg["change_id"])
    assert after_rb is not None and after_rb["status"] == "rolled_back"


def test_page_draft_publish_checkbox_gating_and_prod_push_draft_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_page_draft_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"
    jonatan = dashboard_auth_headers(client, "jonatan")
    oscar = dashboard_auth_headers(client, "oscar")

    # Direct /push-draft on prod before staging approval -> StagingApprovalRequired
    refused_draft = client.post(
        f"{review_url}/push-draft",
        data={"base_sha256": base_sha, "work_sha256": work_sha},
        headers=oscar,
    )
    assert refused_draft.status_code == 200
    assert 'data-review-error="StagingApprovalRequired"' in refused_draft.get_data(as_text=True)

    # Deploy to staging (page_status=publish) and approve as Jonatan
    stg_resp = client.post(
        f"{review_url}/deploy-staging",
        data={
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "transport_mode": "bridge",
            "page_status": "publish",
        },
        headers=oscar,
    )
    assert stg_resp.status_code == 200
    assert "carplay-kampanj" in stg_resp.get_data(as_text=True)

    app_resp = client.post(
        f"{review_url}/staging-approve",
        data={"work_sha256": work_sha, "note": "Sidan ser kanon ut på staging"},
        headers=jonatan,
    )
    assert app_resp.status_code == 200

    # Default AZOM_WP_ALLOW_PROD_PAGE_PUBLISH unset -> checkbox hidden & publish_page=1 refused
    before_flag_html = client.get(review_url, headers=oscar).get_data(as_text=True)
    assert 'data-prod-page-publish-opt="true"' not in before_flag_html
    refused_pub = client.post(
        f"{review_url}/promote-prod",
        data={
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "transport_mode": "bridge",
            "publish_page": "1",
        },
        headers=oscar,
    )
    assert refused_pub.status_code == 200
    assert 'data-review-error="ProdPagePublishDisabled"' in refused_pub.get_data(as_text=True)

    # Enable AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1 -> checkbox appears & promotion publishes page
    monkeypatch.setenv("AZOM_WP_ALLOW_PROD_PAGE_PUBLISH", "1")
    with_flag_html = client.get(review_url, headers=oscar).get_data(as_text=True)
    assert 'data-prod-page-publish-opt="true"' in with_flag_html
    promoted = client.post(
        f"{review_url}/promote-prod",
        data={
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "transport_mode": "bridge",
            "publish_page": "1",
        },
        headers=oscar,
    )
    assert promoted.status_code == 200
    p_html = promoted.get_data(as_text=True)
    _assert_strict_csp(p_html)
    assert 'data-status="deployed"' in p_html
    assert 'data-prod-page-link="true"' in p_html
    assert "status: publish" in p_html


def test_wp_files_shows_staging_first_notice_on_production_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _setup_app(tmp_path, monkeypatch)
    oscar = dashboard_auth_headers(client, "oscar")

    prod_files = client.get("/wp/mock-shop/files", headers=oscar)
    assert prod_files.status_code == 200
    prod_html = prod_files.get_data(as_text=True)
    _assert_strict_csp(prod_html)
    assert 'data-staging-first-notice="true"' in prod_html
    assert "fe-*" in prod_html
    assert "wr-*" in prod_html

    stg_files = client.get("/wp/mock-staging/files", headers=oscar)
    assert stg_files.status_code == 200
    stg_html = stg_files.get_data(as_text=True)
    _assert_strict_csp(stg_html)
    assert 'data-staging-first-notice="true"' not in stg_html


def test_live_mode_site_detail_renders_staging_queues_with_zero_outbound_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live mode (AZOM_USE_MOCK=0) must make zero outbound HTTP on GET /wp/<site_id> while preserving preview_url & approved_by."""
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-live-dashboard-secret")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    monkeypatch.setenv("WP_SECRET_AZOM_NO", "prod-u:prod-p")
    monkeypatch.setenv("WP_SECRET_AZOM_NO_STAGING", "stg-u:stg-p")
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO", "p" * 40)
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO_STAGING", "s" * 40)
    clear_rbac_cache()

    pid_pending = "wr-111111111111"
    pid_approved = "wr-222222222222"
    sha_a = "a" * 64
    sha_b = "b" * 64
    plan_file = tmp_path / "wp_review_plans.json"
    plan_file.write_text(
        json.dumps(
            {
                "plans": [
                    {
                        "plan_id": pid_pending,
                        "site_id": "azom-no",
                        "environment": "production",
                        "kind": "theme",
                        "slug": "azom-child",
                        "work_slug": "azom-child",
                        "status": "staging_deployed",
                        "risk": "low",
                        "created_at": "2026-12-03T08:45:00+00:00",
                        "expires_at": "2099-12-03T08:45:00+00:00",
                        "base_sha256": sha_a,
                        "work_sha256": sha_b,
                        "superseded_by": "",
                        "summary": "Live queue plan 1",
                        "staging_deploy": {
                            "staging_site_id": "azom-no-staging",
                            "work_sha256": sha_b,
                            "base_sha256": sha_a,
                            "change_id": "chg-111111111111",
                            "preview_url": "https://staging.azom.no/carplay-preview/",
                            "staging_page_url": "https://staging.azom.no/carplay-preview/",
                            "canary_ok": True,
                            "deployed_by": "oscar",
                            "deployed_at": "2026-12-03T09:00:00+00:00",
                            "artifact_kinds": ["code"],
                        },
                        "staging_approval": None,
                    },
                    {
                        "plan_id": pid_approved,
                        "site_id": "azom-no",
                        "environment": "production",
                        "kind": "theme",
                        "slug": "azom-child",
                        "work_slug": "azom-child",
                        "status": "staging_approved",
                        "risk": "low",
                        "created_at": "2026-12-03T08:30:00+00:00",
                        "expires_at": "2099-12-03T08:30:00+00:00",
                        "base_sha256": sha_a,
                        "work_sha256": sha_b,
                        "superseded_by": "",
                        "summary": "Live queue plan 2",
                        "staging_deploy": {
                            "staging_site_id": "azom-no-staging",
                            "work_sha256": sha_b,
                            "base_sha256": sha_a,
                            "change_id": "chg-222222222222",
                            "preview_url": "https://staging.azom.no/",
                            "canary_ok": True,
                            "deployed_by": "oscar",
                            "deployed_at": "2026-12-03T08:35:00+00:00",
                            "artifact_kinds": ["code"],
                        },
                        "staging_approval": {
                            "staging_site_id": "azom-no-staging",
                            "staging_change_id": "chg-222222222222",
                            "work_sha256": sha_b,
                            "approved_by": "jonatan",
                            "approved_at": "2026-12-03T09:15:00+00:00",
                            "note": "Verifierad i live staging",
                        },
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("Outbound network call must not happen on GET /wp/<site_id> in live mode")

    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.WpBridgeClient.staging_safety", _forbid_network)
    monkeypatch.setattr("ecom_ops.integrations._http_guard.pinned_https_request", _forbid_network)

    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")

    for hdrs in (oscar, jonatan):
        resp = client.get("/wp/azom-no", headers=hdrs)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        _assert_strict_csp(html)
        assert 'data-staging-mirror-panel="true"' in html
        assert pid_pending in html
        assert "https://staging.azom.no/carplay-preview/" in html
        assert "Staging-URL" in html
        assert pid_approved in html
        assert "Godkänd av jonatan" in html


def test_live_mode_staging_safety_cache_refreshes_across_paired_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-checking from /wp/<staging> updates both paired cache keys and GET /wp/<prod> prefers staging_site.id."""
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-live-cache-secret")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    monkeypatch.setenv("WP_SECRET_AZOM_NO", "prod-u:prod-p")
    monkeypatch.setenv("WP_SECRET_AZOM_NO_STAGING", "stg-u:stg-p")
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO", "p" * 40)
    monkeypatch.setenv("WP_BRIDGE_SECRET_AZOM_NO_STAGING", "s" * 40)
    clear_rbac_cache()

    unsafe_payload = {
        "ok": True,
        "safe_for_staging_deploy": False,
        "wp_environment_type": "staging",
        "noindex_ok": False,
        "mail_sink_active": True,
        "payment_gateways_safe": {"safe": True, "unsafe_gateways": []},
        "webhooks_paused": True,
        "active_webhooks_count": 0,
        "staging_guard_active": True,
        "blocking_reasons": ["noindex_missing"],
    }
    safe_payload = {
        "ok": True,
        "safe_for_staging_deploy": True,
        "wp_environment_type": "staging",
        "noindex_ok": True,
        "mail_sink_active": True,
        "payment_gateways_safe": {"safe": True, "unsafe_gateways": []},
        "webhooks_paused": True,
        "active_webhooks_count": 0,
        "staging_guard_active": True,
        "blocking_reasons": [],
    }
    state = {"payload": unsafe_payload}

    def _fake_staging_safety(_self):
        return dict(state["payload"])

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.WpBridgeClient.staging_safety",
        _fake_staging_safety,
    )

    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar = dashboard_auth_headers(client, "oscar")

    # 1. Check from production site -> caches unsafe result
    chk_prod = client.post("/wp/azom-no/staging/check", headers=oscar, follow_redirects=False)
    assert chk_prod.status_code == 302
    prod_html_unsafe = client.get("/wp/azom-no", headers=oscar).get_data(as_text=True)
    _assert_strict_csp(prod_html_unsafe)
    assert "noindex_missing" in prod_html_unsafe

    # 2. Fix staging safety and re-check from /wp/azom-no-staging
    state["payload"] = safe_payload
    chk_stg = client.post("/wp/azom-no-staging/staging/check", headers=oscar, follow_redirects=False)
    assert chk_stg.status_code == 302

    cache_path = tmp_path / "wp_staging_safety.json"
    cache_raw = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cache_raw["azom-no-staging"]["staging_safety"]["staging_safety"]["safe_for_staging_deploy"] is True
    assert cache_raw["azom-no"]["staging_safety"]["staging_safety"]["safe_for_staging_deploy"] is True

    # 3. GET /wp/azom-no reflects fresh safe status with zero outbound HTTP
    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("Outbound HTTP must not occur on GET /wp/<site_id>")

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.WpBridgeClient.staging_safety",
        _forbid_network,
    )
    prod_html_safe = client.get("/wp/azom-no", headers=oscar).get_data(as_text=True)
    _assert_strict_csp(prod_html_safe)
    assert "noindex_missing" not in prod_html_safe
    assert "noindex: aktiv" in prod_html_safe

    # 4. Even if production cache key has a stale unsafe entry, GET /wp/azom-no prefers staging_site.id
    cache_raw["azom-no"]["staging_safety"]["staging_safety"] = {
        **unsafe_payload,
        "blocking_reasons": ["stale_prod_key_entry"],
    }
    cache_path.write_text(json.dumps(cache_raw), encoding="utf-8")
    prod_html_prefers_staging = client.get("/wp/azom-no", headers=oscar).get_data(as_text=True)
    assert "stale_prod_key_entry" not in prod_html_prefers_staging
    assert "noindex: aktiv" in prod_html_prefers_staging


def test_review_step2_hints_differentiate_states_and_strict_csp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 2 hints explain why deploy-to-staging is disabled for draft, staging_approved, deployed, superseded, and high risk."""
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_code_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")
    plans_path = tmp_path / "wp_review_plans.json"

    def _mutate_plan(**updates: object) -> dict:
        store = json.loads(plans_path.read_text(encoding="utf-8"))
        for row in store["plans"]:
            if row["plan_id"] == pid:
                original = dict(row)
                row.update(updates)
                plans_path.write_text(json.dumps(store), encoding="utf-8")
                return original
        raise AssertionError(f"Plan {pid} not found")

    # (a) Pre-check status ("draft") -> tests_passed required hint
    saved = _mutate_plan(status="draft")
    html_draft = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(html_draft)
    assert 'data-staging-deploy-hint="tests_required"' in html_draft
    assert "Kräver godkända kontroller" in html_draft
    _mutate_plan(**saved)

    # (b) Superseded plan -> superseded hint + buttons disabled
    saved = _mutate_plan(superseded_by="wr-999999999999")
    html_sup = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(html_sup)
    assert 'data-staging-deploy-hint="superseded"' in html_sup
    assert "Ersatt av nyare plan (wr-999999999999) — kan inte skickas till staging" in html_sup
    assert re.search(r'data-review-action="deploy-staging"[^>]*disabled', html_sup, re.S)
    assert re.search(r'data-review-action="deploy-live"[^>]*disabled', html_sup, re.S)
    _mutate_plan(**saved)

    # (c) High-risk plan -> warns with extra backup notice and keeps deploy buttons ENABLED
    saved = _mutate_plan(risk="high")
    html_risk = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(html_risk)
    assert 'data-high-risk-warning="true"' in html_risk
    assert "extra förhandsbackup" in html_risk
    assert "kan inte auto-deployas" not in html_risk
    assert not re.search(r'data-review-action="deploy-staging"[^>]*disabled', html_risk, re.S)
    _mutate_plan(**saved)

    # (d) staging_approved -> ready for Step 4 hint (not tests_passed)
    client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    client.post(
        f"{review_url}/staging-approve",
        data={"work_sha256": work_sha, "note": "Verified on staging"},
        headers=jonatan,
    )
    html_approved = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(html_approved)
    assert 'data-staging-deploy-hint="staging_approved"' in html_approved
    assert "Redan godkänd på staging — redo för Steg 4 (Promovera till produktion)" in html_approved
    assert 'data-staging-deploy-hint="tests_required"' not in html_approved

    # (e) deployed -> already promoted hint
    client.post(
        f"{review_url}/promote-prod",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    )
    html_deployed = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(html_deployed)
    assert 'data-staging-deploy-hint="deployed"' in html_deployed
    assert "Redan promoverad till produktion" in html_deployed
    assert 'data-staging-deploy-hint="tests_required"' not in html_deployed


def test_review_staging_approved_exact_and_legacy_deploy_live_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """staging_approved_exact & legacy deploy-live must enforce every backend promotion invariant."""
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_code_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")
    plans_path = tmp_path / "wp_review_plans.json"

    # Bring plan to valid staging_approved state
    assert (
        client.post(
            f"{review_url}/deploy-staging",
            data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
            headers=oscar,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{review_url}/staging-approve",
            data={"work_sha256": work_sha, "note": "OK på staging"},
            headers=jonatan,
        ).status_code
        == 200
    )

    # Valid staging_approved -> BOTH promote-prod and legacy deploy-live are enabled
    valid_html = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(valid_html)
    assert not re.search(r'data-review-action="promote-prod"[^>]*disabled', valid_html, re.S)
    assert not re.search(r'data-review-action="deploy-live"[^>]*disabled', valid_html, re.S)
    assert 'data-deploy-live-staging-gate="true"' not in valid_html

    valid_store_text = plans_path.read_text(encoding="utf-8")

    def _assert_locked(mutator) -> None:
        store = json.loads(valid_store_text)
        for row in store["plans"]:
            if row["plan_id"] == pid:
                mutator(row)
        plans_path.write_text(json.dumps(store), encoding="utf-8")
        html = client.get(review_url, headers=oscar).get_data(as_text=True)
        _assert_strict_csp(html)
        assert re.search(r'data-review-action="promote-prod"[^>]*disabled', html, re.S)
        assert re.search(r'data-review-action="deploy-live"[^>]*disabled', html, re.S)
        assert 'data-deploy-live-staging-gate="true"' in html

    # 1. canary_ok is False
    _assert_locked(lambda r: r["staging_deploy"].update({"canary_ok": False}))
    # 2. staging_deploy.staging_site_id != paired_staging_id
    _assert_locked(lambda r: r["staging_deploy"].update({"staging_site_id": "wrong-staging"}))
    # 3. staging_deploy.work_sha256 != plan.work_sha256
    _assert_locked(lambda r: r["staging_deploy"].update({"work_sha256": "f" * 64}))
    # 4. staging_approval.work_sha256 != plan.work_sha256
    _assert_locked(lambda r: r["staging_approval"].update({"work_sha256": "e" * 64}))
    # 5. staging_approval.approved_by == "agent"
    _assert_locked(lambda r: r["staging_approval"].update({"approved_by": "agent"}))
    # 6. superseded_by set
    _assert_locked(lambda r: r.update({"superseded_by": "wr-999999999999"}))
    # 7. high risk does NOT lock promotion — it warns and still allows promoting with extra backup
    store = json.loads(valid_store_text)
    for row in store["plans"]:
        if row["plan_id"] == pid:
            row["risk"] = "high"
    plans_path.write_text(json.dumps(store), encoding="utf-8")
    html_hr = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(html_hr)
    assert 'data-high-risk-warning="true"' in html_hr
    assert not re.search(r'data-review-action="promote-prod"[^>]*disabled', html_hr, re.S)
    plans_path.write_text(valid_store_text, encoding="utf-8")


def test_dashboard_disables_staging_push_and_surfaces_unprovisioned_in_live_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dashboard must disable Skicka till staging-kopia and surface StagingDeployDisabled/StagingUnprovisioned in live mode."""
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_code_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    (tmp_path / "wp_sites.yaml").write_text(MOCK_REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")

    # Switch to live mode with AZOM_WP_STAGING_DEPLOY_ENABLED=0 and missing staging bridge secret
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.delenv("AZOM_WP_STAGING_DEPLOY_ENABLED", raising=False)
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.delenv("WP_BRIDGE_SECRET_MOCK_STAGING", raising=False)

    # 1. /wp/mock-shop surfaces unprovisioned state and missing env/flag without outbound HTTP
    site_html = client.get("/wp/mock-shop", headers=jonatan).get_data(as_text=True)
    _assert_strict_csp(site_html)
    assert 'data-staging-unprovisioned="true"' in site_html
    assert "missing_staging_bridge_secret:WP_BRIDGE_SECRET_MOCK_STAGING" in site_html
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED" in site_html

    # POST /wp/mock-shop/staging/check flashes unprovisioned reason clearly
    chk_resp = client.post("/wp/mock-shop/staging/check", headers=jonatan, follow_redirects=True)
    chk_html = chk_resp.get_data(as_text=True)
    assert "inte provisionerad" in chk_html
    assert "missing_staging_bridge_secret:WP_BRIDGE_SECRET_MOCK_STAGING" in chk_html

    # 2. Review page disables deploy-staging button and shows StagingDeployDisabled + unprovisioned details
    rev_disabled = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(rev_disabled)
    assert re.search(r'data-review-action="deploy-staging"[^>]*disabled', rev_disabled, re.S)
    assert 'data-staging-deploy-hint="StagingDeployDisabled"' in rev_disabled
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED" in rev_disabled
    assert "WP_BRIDGE_SECRET_MOCK_STAGING" in rev_disabled

    # Direct POST /deploy-staging fails with StagingDeployDisabled (even with LIVE_DEPLOY_ENABLED=1)
    post_disabled = client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    ).get_data(as_text=True)
    assert 'data-review-error="StagingDeployDisabled"' in post_disabled

    # 3. Enable AZOM_WP_STAGING_DEPLOY_ENABLED=1 while staging secret still missing -> StagingUnprovisioned
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    rev_unprov = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(rev_unprov)
    assert re.search(r'data-review-action="deploy-staging"[^>]*disabled', rev_unprov, re.S)
    assert 'data-staging-deploy-hint="StagingUnprovisioned"' in rev_unprov

    post_unprov = client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"},
        headers=oscar,
    ).get_data(as_text=True)
    assert 'data-review-error="StagingUnprovisioned"' in post_unprov

    # 4. Provision WP_BRIDGE_SECRET_MOCK_STAGING -> deploy-staging button re-enables
    monkeypatch.setenv("WP_BRIDGE_SECRET_MOCK_STAGING", "z" * 40)
    rev_ready = client.get(review_url, headers=oscar).get_data(as_text=True)
    _assert_strict_csp(rev_ready)
    assert not re.search(r'data-review-action="deploy-staging"[^>]*disabled', rev_ready, re.S)





def test_dashboard_auto_verifies_on_deploy_and_allows_verify_deploy_button(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dashboard auto-runs post-deploy verification after staging/prod deploy and exposes Validera deploy."""
    meta: dict[str, str] = {}

    def _seed(data_dir: Path) -> None:
        meta.update(_seed_prod_code_plan(data_dir))

    client = _setup_app(tmp_path, monkeypatch, seed_fn=_seed)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    pid = meta["plan_id"]
    base_sha = meta["base_sha"]
    work_sha = meta["work_sha"]
    review_url = f"/wp/mock-shop/reviews/{pid}"
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    oscar = dashboard_auth_headers(client, "oscar")
    jonatan = dashboard_auth_headers(client, "jonatan")

    # 1. Oscar deploys to staging -> auto-verifies staging and renders post-deploy card
    stg_resp = client.post(
        f"{review_url}/deploy-staging",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "auto"},
        headers=oscar,
    )
    assert stg_resp.status_code == 200
    stg_html = stg_resp.get_data(as_text=True)
    _assert_strict_csp(stg_html)
    assert 'data-post-deploy-verification-card="true"' in stg_html
    assert 'data-review-action="verify-deploy"' in stg_html
    assert "Godkänd (staging)" in stg_html

    # 2. Jonatan approves staging -> promotes by Oscar -> auto-verifies production
    app_resp = client.post(
        f"{review_url}/staging-approve",
        data={"work_sha256": work_sha, "note": "Verifierad"},
        headers=jonatan,
    )
    assert app_resp.status_code == 200

    prod_resp = client.post(
        f"{review_url}/promote-prod",
        data={"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "auto"},
        headers=oscar,
    )
    assert prod_resp.status_code == 200
    prod_html = prod_resp.get_data(as_text=True)
    _assert_strict_csp(prod_html)
    assert "Godkänd (production)" in prod_html

    # 3. Jonatan (read-only) can trigger read-only POST /verify-deploy cleanly
    ver_resp = client.post(f"{review_url}/verify-deploy", headers=jonatan)
    assert ver_resp.status_code == 200
    ver_html = ver_resp.get_data(as_text=True)
    _assert_strict_csp(ver_html)
    assert "Godkänd (production)" in ver_html
