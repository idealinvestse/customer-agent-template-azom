"""Phase 5 tests: phase-split human criterion reviews, independent staging render & post-prod drift."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import (  # noqa: E402
    MOCK_REGISTRY,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    passing_catalog,
    seed_mock_child_theme,
)
from test_p0_p1_round12_verification_policy import (  # noqa: E402
    _install_fake_browser,
)
from test_wp_staging_bot_and_cli import _run_cli, _setup_env  # noqa: E402

from ecom_ops.bot.callback_registry import (  # noqa: E402
    CALLBACK_SPECS,
    WPREVIEW_HANDLER_PREFIXES,
    format_wp_callback_title,
    parse_callback,
)
from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.messenger_adapter import reply_to_messenger_messages  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.rbac import clear_rbac_cache  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.mission_contract import canonicalize_mission_contract  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.verification_policy import (  # noqa: E402
    compute_evidence_digests,
)


def _install_p5_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    def _sim(
        _ws_files: dict[str, str],
        *,
        mode: str,
        payload: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        p = dict(payload or {})
        if mode == "checkout_flow":
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "assertions_executed": 4,
                "assertions": [
                    {"name": "validation_missing_fields_rejected", "ok": True},
                    {"name": "shipping_method_applied", "ok": True},
                    {"name": "gateway_failure_isolated", "ok": True},
                    {"name": "totals_recalculated", "ok": True},
                ],
                "hook_trace": [{"hook": "woocommerce_checkout_process", "callbacks_run": 1}],
                "block_trace": [],
                "coverage": {"hook_fired": True},
                "rendered_html": "<form class='woocommerce-checkout'></form>",
                "php_errors": [],
                "order_mutated_during_render": False,
            }
        fx = p.get("fixture") or {}
        if fx.get("valid_order_key") is False:
            html = "<section>Ogiltig nyckel</section>"
        elif str(fx.get("status") or "").lower() in {"failed", "cancelled", "refunded"}:
            html = "<section>Betaling misslyckades — kontakt support</section>"
        else:
            conv = 'data-conversion-state="paid"' if fx.get("is_paid", True) else 'data-conversion-state="unpaid"'
            cur = str(fx.get("currency") or "NOK")
            items_html = "".join(
                f"<li>{it.get('name')} &times; {int(it.get('quantity') or 1)} — "
                f"{float(it.get('line_total') or it.get('unit_price') or 0.0):.2f} {cur}</li>"
                for it in (fx.get("line_items") or [])
            )
            total_val = float(fx.get("total") or 0.0)
            disc_val = float(fx.get("discount_total") or 0.0)
            ship_val = float(fx.get("shipping_total") or 0.0)
            tax_val = float(fx.get("tax_total") or 0.0)
            breakdown_rows = ""
            if disc_val > 0:
                breakdown_rows += f"<span>Rabat: {disc_val:.2f} {cur}</span>"
            if ship_val > 0:
                breakdown_rows += f"<span>Frakt: {ship_val:.2f} {cur}</span>"
            if tax_val > 0:
                breakdown_rows += f"<span>Moms: {tax_val:.2f} {cur}</span>"
            totals_html = (
                "<table class='order-total'>"
                f"<tr><th>Totalt</th><td><strong>{total_val:.2f} {cur}</strong></td></tr>"
                "</table>"
            )
            html = (
                f"<div class='azom-ty-dashboard' {conv}>"
                f"<section class='azom-ty-items'><ul>{items_html}</ul></section>"
                f"<section class='azom-ty-totals'>{breakdown_rows}{totals_html}</section>"
                "<section class='azom-ty-delivery'>Estimert levering 2-4 virkedager</section>"
                "<section class='azom-ty-guides'>Monteringsguide</section>"
                "<section class='azom-ty-accessories'>Kompatibelt tilbehør</section>"
                "<section class='azom-ty-support'><a href='/kontakt/'>Support</a></section>"
                "</div>"
            )
        return {
            "ok": True,
            "runtime_executed": True,
            "availability": "available",
            "evidence_class": "runtime_execution",
            "rendered_html": html,
            "order_mutated_during_render": False,
            "order_mutations": [],
            "php_errors": [],
            "executed_hooks": [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}],
        }

    monkeypatch.setattr(_woo_rt, "execute_woo_php_runtime", _sim)
    _install_fake_browser(monkeypatch, ok=True)


def _seed_contract_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_pre_staging_review: bool = True,
    with_staging_review: bool = True,
    with_post_prod_review: bool = True,
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans, str, str, str, Path]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    _install_p5_runtime(monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop", slug="azom-child")
    seed_mock_child_theme(tmp_path, site_id="mock-staging", slug="azom-child")

    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Phase 5 phase-split review plan",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    pid = str(opened.data["plan_id"])
    patched = plans.patch_file(
        "mock-shop",
        pid,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0d9488; color: #fff; }\n@media (max-width: 768px) { .azom-ty-dashboard { grid-template-columns: 1fr; } }",
        actor="oscar",
    )
    assert patched.ok is True, patched
    checked = plans.run_checks("mock-shop", pid, actor="oscar")
    assert checked.ok is True, checked

    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    base_sha = str(row["base_sha256"])
    work_sha = str(row["work_sha256"])
    ws_root = workspace_root(tmp_path, "mock-shop", pid)

    reqs: list[dict[str, Any]] = [
        {"requirement_id": "theme_styling_customization"},
    ]
    if with_pre_staging_review:
        reqs.append({"requirement_id": "brand_copy_tone_signoff"})
    if with_staging_review:
        reqs.append({"requirement_id": "staging_visual_signoff"})
    if with_post_prod_review:
        reqs.append({"requirement_id": "live_payment_gateway_check"})

    contract = canonicalize_mission_contract(
        {
            "mission_id": f"mission-{pid}",
            "site_id": "mock-shop",
            "plan_id": pid,
            "contract_revision": 1,
            "renderer": "classic",
            "surface": "theme_css",
            "requirements": reqs,
        }
    )
    bound = plans.store.bind_mission_contract("mock-shop", pid, contract)
    assert bound.ok is True, bound

    # Populate valid scope & responsive runtime artifacts for current work_sha256
    sc_res = tools.execute(
        "wp_verify_change_scope",
        {"site_id": "mock-shop", "plan_id": pid, "intended_scope": "global"},
        actor="agent",
    )
    assert sc_res.data["ok"] is True, sc_res.data
    br_res = tools.execute(
        "wp_browser_interact",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "html": "<div class='btn'>Staging</div>",
            "viewports": ["mobile_small", "tablet", "desktop"],
        },
        actor="agent",
    )
    assert br_res.data["ok"] is True, br_res.data
    if with_post_prod_review:
        chk_res = tools.execute(
            "wc_test_checkout_flow",
            {"site_id": "mock-shop", "plan_id": pid},
            actor="agent",
        )
        assert chk_res.data["passed"] is True, chk_res.data
        pf_res = tools.execute(
            "wc_test_purchase_flow",
            {"site_id": "mock-shop", "plan_id": pid, "require_all_sections": True},
            actor="agent",
        )
        assert pf_res.data["passed"] is True, pf_res.data

    return svc, tools, plans, pid, base_sha, work_sha, ws_root


def test_phase_split_no_circular_prereq_and_restart_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tools, _plans, pid, base_sha, work_sha, ws_root = _seed_contract_plan(tmp_path, monkeypatch)

    # Pre-staging pending queue shows pre_staging as actionable, staging/post_production as non-blocking pending
    q_pre = svc.get_pending_reviews("mock-shop", pid, actor="jonatan")
    assert q_pre.ok is True, q_pre
    assert q_pre.data["evaluation_phase"] == "pre_staging"
    assert "visual_design_human_signoff" in q_pre.data["pending_staging_reviews"]
    assert "live_payment_gateway_manual_check" in q_pre.data["pending_post_production_reviews"]
    by_crit = {r["criterion"]: r for r in q_pre.data["pending_reviews"]}
    assert by_crit["brand_copy_tone_review"]["actionable_now"] is True
    assert by_crit["visual_design_human_signoff"]["actionable_now"] is False
    assert by_crit["visual_design_human_signoff"]["status"] == "pending_staging"
    assert by_crit["live_payment_gateway_manual_check"]["status"] == "pending_post_production"

    # Pre-staging check fails when brand_copy_tone_review is not yet approved
    acc_pre_fail = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": pid},
        actor="agent",
    )
    assert acc_pre_fail.data["ready_for_staging"] is False
    assert "brand_copy_tone_review" in acc_pre_fail.data["pending_human_review"]

    # Approve pre-staging criterion as Jonatan -> staging deploy now unblocked without circular staging signoff
    app_pre = svc.record_criterion_review(
        "mock-shop",
        pid,
        criterion="brand_copy_tone_review",
        decision="approved",
        work_sha256=work_sha,
        actor="jonatan",
        note="Ton godkänd i sandbox",
    )
    assert app_pre.ok is True, app_pre

    acc_pre_ok = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": pid},
        actor="agent",
    )
    assert acc_pre_ok.data["ready_for_staging"] is True, acc_pre_ok.data
    assert "visual_design_human_signoff" in acc_pre_ok.data["pending_staging_reviews"]
    assert "live_payment_gateway_manual_check" in acc_pre_ok.data["pending_post_production_reviews"]

    stg = svc.deploy_to_staging(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert stg.ok is True, stg

    # Restart simulation: fresh service instance must reload trusted decisions & block until staging criterion reviewed
    svc2 = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    q_stg = svc2.get_pending_reviews("mock-shop", pid, actor="jonatan")
    assert q_stg.data["evaluation_phase"] == "staging"
    by_crit_stg = {r["criterion"]: r for r in q_stg.data["pending_reviews"]}
    assert by_crit_stg["brand_copy_tone_review"]["ok"] is True
    assert by_crit_stg["brand_copy_tone_review"]["reviewed_by"] == "jonatan"
    assert by_crit_stg["visual_design_human_signoff"]["actionable_now"] is True
    assert by_crit_stg["visual_design_human_signoff"]["status"] == "requires_human_review"

    # Independent staging render passes cleanly on paired mock-staging
    render_res = svc2.verify_staging_render(
        "mock-shop",
        pid,
        actor="jonatan",
        render_probe={"active_theme": "azom-child", "html": "<div class='azom-thankyou'>ok</div>"},
    )
    assert render_res.ok is True, render_res.data

    # Criterion not yet approved -> approve_staging_review & promote_to_production still blocked by visual_design_human_signoff
    premature_app = svc2.approve_staging_review(
        "mock-shop",
        pid,
        work_sha256=work_sha,
        actor="jonatan",
    )
    assert premature_app.ok is False
    assert premature_app.data["error_class"] == "CriterionReviewRequired"
    assert "visual_design_human_signoff" in premature_app.data["pending_criteria"]

    # Now approve visual_design_human_signoff on staging (survives new service instance)
    vis_ok = svc2.record_criterion_review(
        "mock-shop",
        pid,
        criterion="visual_design_human_signoff",
        decision="approved",
        work_sha256=work_sha,
        actor="oscar",
        note="Desktop & mobil ser rätt ut på staging",
    )
    assert vis_ok.ok is True, vis_ok

    # Criterion approval alone never grants promotion without human staging signoff
    blocked_prom = svc2.promote_to_production(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert blocked_prom.ok is False
    assert blocked_prom.data["error_class"] == "StagingApprovalRequired"

    # Jonatan signs off staging -> Oscar promotes to prod
    stg_app = svc2.approve_staging_review(
        "mock-shop",
        pid,
        work_sha256=work_sha,
        actor="jonatan",
        note="Staging kontrollerad och godkänd",
    )
    assert stg_app.ok is True, stg_app.data

    svc3 = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    promoted = svc3.promote_to_production(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert promoted.ok is True, promoted.data

    # Post-production phase makes live_payment_gateway_manual_check actionable now and pending post-prod review
    q_post = svc3.get_pending_reviews("mock-shop", pid, actor="oscar")
    assert q_post.data["evaluation_phase"] == "post_production"
    by_crit_post = {r["criterion"]: r for r in q_post.data["pending_reviews"]}
    assert by_crit_post["live_payment_gateway_manual_check"]["actionable_now"] is True
    assert by_crit_post["live_payment_gateway_manual_check"]["status"] == "pending_post_production"
    assert svc3.record_criterion_review(
        "mock-shop",
        pid,
        criterion="live_payment_gateway_manual_check",
        decision="approved",
        work_sha256=work_sha,
        actor="oscar",
        note="Gateway kontrollerad post-prod",
    ).ok is True
    q_post_done = svc3.get_pending_reviews("mock-shop", pid, actor="oscar")
    assert {r["criterion"]: r for r in q_post_done.data["pending_reviews"]}["live_payment_gateway_manual_check"]["status"] == "passed"


def test_human_criterion_reviews_all_surfaces_rbac_replay_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    svc, tools, plans, pid, base_sha, work_sha, ws_root = _seed_contract_plan(
        tmp_path,
        monkeypatch,
        with_pre_staging_review=True,
        with_staging_review=False,
        with_post_prod_review=False,
    )

    # Inspect read-only model tool wp_get_pending_reviews
    insp = tools.execute(
        "wp_get_pending_reviews",
        {"site_id": "mock-shop", "plan_id": pid},
        actor="agent",
    )
    assert insp.data["plan_id"] == pid
    assert insp.data["pending_human_review"] == ["brand_copy_tone_review"]

    # 1. Agent cannot self-approve via service, CLI, bot callback, or bot command
    ag_svc = svc.record_criterion_review(
        "mock-shop",
        pid,
        criterion="brand_copy_tone_review",
        decision="approved",
        work_sha256=work_sha,
        actor="agent",
    )
    assert ag_svc.ok is False
    assert ag_svc.data["error_class"] == "AgentCannotSelfApproveStaging"

    rc_ag, out_ag = _run_cli(
        [
            "--mock",
            "--actor",
            "agent",
            "wp",
            "criterion-approve",
            "--id",
            "mock-shop",
            "--plan",
            pid,
            "--criterion",
            "brand_copy_tone_review",
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_ag == 1
    assert out_ag["data"]["error_class"] == "AgentCannotSelfApproveStaging"

    store = ConversationStore(tmp_path / "conv.sqlite3")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=store, proposal_store=jstore)

    ag_cmd = bot.handle(200, f"/wp criterion ok {pid} brand_copy_tone_review")
    assert "AgentCannotSelfApproveStaging" in ag_cmd.text

    # /wp reviews for Jonatan binds <=64B wpreview:cok/cno callbacks + Messenger buttons
    rev_reply = bot.handle(300, f"/wp reviews {pid}")
    assert rev_reply.actions is not None
    msg_msgs = reply_to_messenger_messages(rev_reply)
    assert len(msg_msgs) >= 1
    btns = [b for row in rev_reply.actions.rows for b in row]
    cb_ok = next(b.payload for b in btns if b.payload and b.payload.startswith("wpreview:cok:"))
    cb_no = next(b.payload for b in btns if b.payload and b.payload.startswith("wpreview:cno:"))
    assert len(cb_ok.encode("utf-8")) <= 64
    assert len(cb_no.encode("utf-8")) <= 64
    assert parse_callback(cb_ok) is not None
    assert format_wp_callback_title(cb_ok) == f"Godkänn kriterium {pid}"
    assert "wpreview:cok:" in WPREVIEW_HANDLER_PREFIXES
    assert any(s.name == "wpreview_crit_ok" for s in CALLBACK_SPECS)

    # Free-text consent never approves anything
    bot.handle(300, "godkänn")
    after_free = svc.get_pending_reviews("mock-shop", pid, actor="jonatan")
    assert after_free.data["criterion_reviews"] == {}

    # Agent denied on bound callback
    ag_cb = bot.handle_callback(200, cb_ok)
    assert "AgentCannotSelfApproveStaging" in ag_cb.text

    # Jonatan rejects via callback -> single-use replay denied, sibling cancelled, staging deploy blocked even with AZOM_WP_SANDBOX=0
    rej_cb = bot.handle_callback(300, cb_no)
    assert "avvisad" in rej_cb.text.lower()
    replay_cb = bot.handle_callback(300, cb_no)
    assert "redan använd" in replay_cb.text.lower() or "saknas" in replay_cb.text.lower()
    sib_cb = bot.handle_callback(300, cb_ok)
    assert "redan använd" in sib_cb.text.lower() or "saknas" in sib_cb.text.lower()

    blk_rej = svc.deploy_to_staging(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert blk_rej.ok is False
    assert blk_rej.data["error_class"] == "AcceptanceCriteriaUnmet"

    # Dashboard POST /criterion-review by Oscar approves; missing CSRF refused
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()
    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar_h = dashboard_auth_headers(client, "oscar")
    oscar_no_csrf = {k: v for k, v in oscar_h.items() if k.lower() != "x-csrf-token"}
    assert client.post(f"/wp/mock-shop/reviews/{pid}/criterion-review", headers=oscar_no_csrf).status_code == 400

    dash_html_before = client.get(f"/wp/mock-shop/reviews/{pid}", headers=oscar_h).get_data(as_text=True)
    assert 'data-criterion-reviews-panel="true"' in dash_html_before
    assert 'data-criterion-item="brand_copy_tone_review"' in dash_html_before

    dash_ok = client.post(
        f"/wp/mock-shop/reviews/{pid}/criterion-review",
        headers=oscar_h,
        data={
            "criterion": "brand_copy_tone_review",
            "decision": "approved",
            "work_sha256": work_sha,
            "note": "Dashboard OK",
        },
    )
    assert dash_ok.status_code == 200
    assert 'data-criterion-status="passed"' in dash_ok.get_data(as_text=True)

    # CLI criterion-approve + invalid work_sha256 mismatch check
    rc_bad_sha, out_bad_sha = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "criterion-approve",
            "--id",
            "mock-shop",
            "--plan",
            pid,
            "--criterion",
            "brand_copy_tone_review",
            "--work-sha256",
            "0" * 64,
        ],
        capsys,
    )
    assert rc_bad_sha == 1
    assert out_bad_sha["data"]["error_class"] == "DigestMismatch"

    # Contract revision change automatically invalidates prior criterion approval
    new_contract = canonicalize_mission_contract(
        {
            "mission_id": f"mission-{pid}",
            "site_id": "mock-shop",
            "plan_id": pid,
            "contract_revision": 2,
            "renderer": "classic",
            "surface": "theme_css",
            "requirements": [
                {"requirement_id": "brand_copy_tone_signoff"},
                {"requirement_id": "legal_compliance_signoff"},
            ],
        }
    )
    assert plans.store.bind_mission_contract("mock-shop", pid, new_contract).ok is True
    q_inv = svc.get_pending_reviews("mock-shop", pid, actor="jonatan")
    assert q_inv.data["criterion_reviews"]["brand_copy_tone_review"]["trusted_status"] == "stale"
    assert q_inv.data["criterion_reviews"]["brand_copy_tone_review"]["invalidation_reason"] == "contract_sha256_mismatch"

    # Criterion approval alone never grants promotion without staging_approval
    rc_cli_ok, out_cli_ok = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "criterion-approve",
            "--id",
            "mock-shop",
            "--plan",
            pid,
            "--criterion",
            "brand_copy_tone_review",
            "--work-sha256",
            work_sha,
            "--note",
            "CLI re-approved",
        ],
        capsys,
    )
    assert rc_cli_ok == 0 and out_cli_ok["ok"] is True
    no_prom = svc.promote_to_production(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert no_prom.ok is False
    assert no_prom.data["error_class"] == "StagingApprovalRequired"


def test_independent_staging_render_isolation_negative_controls_and_drift_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tools, _plans, pid, base_sha, work_sha, ws_root = _seed_contract_plan(
        tmp_path,
        monkeypatch,
        with_pre_staging_review=False,
        with_staging_review=False,
        with_post_prod_review=False,
    )

    acc_res = tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": pid},
        actor="agent",
    )
    assert acc_res.data["ready_for_staging"] is True
    digests_before, bundle_before = compute_evidence_digests(ws_root)

    stg = svc.deploy_to_staging(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert stg.ok is True, stg

    # Writing staging_observation.json outside artifacts/ NEVER mutates artifacts/ digests
    obs_path = ws_root / "staging_observation.json"
    assert obs_path.is_file()
    digests_after, bundle_after = compute_evidence_digests(ws_root)
    assert digests_after == digests_before
    assert bundle_after == bundle_before

    # Negative controls on wp_verify_staging_render: copied sandbox HTML, prod redirect, wrong theme, stale cache, missing assets, unchanged template, unavailable fixture
    negative_probes = [
        {"evidence_source": "sandbox_preview", "html": "<div data-azom-sandbox-preview='1'>sandbox</div>"},
        {"html": "<a href='http://127.0.0.1:8080/preview'>local</a>"},
        {"redirect_url": "https://mock-shop.example.test/shop/"},
        {"active_theme": "storefront"},
        {"stale_cache": True},
        {"missing_assets": ["assets/thankyou.css"]},
        {"unchanged_default_template": True},
        {"unavailable_fixture": True},
    ]
    for probe in negative_probes:
        bad_obs = tools.execute(
            "wp_verify_staging_render",
            {"site_id": "mock-shop", "plan_id": pid, "render_probe": probe},
            actor="jonatan",
        )
        assert bad_obs.data["ok"] is False
        assert bad_obs.data["render_verified"] is False
        # Still never invalidates artifacts/ digests!
        assert compute_evidence_digests(ws_root)[1] == bundle_before
        blk_sign = svc.approve_staging_review("mock-shop", pid, work_sha256=work_sha, actor="jonatan")
        assert blk_sign.ok is False
        assert blk_sign.data["error_class"] == "StagingRenderVerificationRequired"

    # Passing independent observation unblocks staging approval
    good_obs = tools.execute(
        "wp_verify_staging_render",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "fixture_ids": ["staging_synthetic_paid_order"],
            "render_probe": {
                "active_theme": "azom-child",
                "deployed_work_sha256": work_sha,
                "html": "<section class='azom-custom'>Rendered on staging</section>",
            },
        },
        actor="jonatan",
    )
    assert good_obs.data["ok"] is True
    assert good_obs.data["evidence_source"] == "independent_staging_observation"

    app_ok = svc.approve_staging_review(
        "mock-shop",
        pid,
        work_sha256=work_sha,
        actor="jonatan",
        note="Verified independent staging observation",
    )
    assert app_ok.ok is True, app_ok

    # A later failing staging render observation automatically invalidates staging_approval!
    late_fail = svc.verify_staging_render(
        "mock-shop",
        pid,
        actor="jonatan",
        render_probe={"stale_cache": True},
    )
    assert late_fail.ok is False
    late_prom = svc.promote_to_production(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert late_prom.ok is False
    assert late_prom.data["error_class"] in {"StagingApprovalRequired", "StagingRenderVerificationRequired"}


def test_post_promotion_drift_timeout_escalates_without_auto_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tools, plans, pid, base_sha, work_sha, _ws_root = _seed_contract_plan(
        tmp_path,
        monkeypatch,
        with_pre_staging_review=False,
        with_staging_review=False,
        with_post_prod_review=False,
    )
    assert tools.execute(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": pid},
        actor="agent",
    ).data["ready_for_staging"] is True
    assert svc.deploy_to_staging(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    ).ok is True
    assert svc.verify_staging_render(
        "mock-shop",
        pid,
        actor="jonatan",
        render_probe={"active_theme": "azom-child"},
    ).ok is True
    assert svc.approve_staging_review(
        "mock-shop",
        pid,
        work_sha256=work_sha,
        actor="jonatan",
    ).ok is True

    # Controlled mock promotion encounters post-deploy verification timeout/drift -> NEVER auto-restores prod
    drift_prom = svc.promote_to_production(
        "mock-shop",
        pid,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        post_deploy_probe={"timed_out": True, "drift_detected": True},
    )
    assert drift_prom.ok is False
    assert drift_prom.data["error_class"] == "PostPromotionVerificationFailed"
    assert drift_prom.data["status"] == "deploy_verification_failed"
    assert drift_prom.data["auto_restored"] is False
    assert drift_prom.data["rollback_available"] is True
    assert drift_prom.data["escalation_target"] == "oscar"
    assert str(drift_prom.data.get("batch_id") or "").startswith("dep-prod-")
    assert len(drift_prom.data.get("change_ids") or []) >= 1

    # Persisted plan retains Change Vault IDs and deploy_verification_failed without auto-restore
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    assert row["status"] == "deploy_verification_failed"
    assert row["production_promotion"]["post_deploy_verification"]["auto_restored"] is False
    assert row["production_promotion"]["post_deploy_verification"]["escalation_target"] == "oscar"


def test_pinned_staging_page_read_is_independent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from ecom_ops.integrations import wp_live_preview
    from ecom_ops.wp_ops import staging_promotion as promotion

    site = SimpleNamespace(id="mirror", canonical_url="https://mirror.invalid")
    url = site.canonical_url + "/thank-you/"
    deployment = dict(staging_site_id=site.id, staging_page_id=7, staging_page_url=url,
                      artifact_kinds=["page_draft"])
    response = dict(status=200, final_url=url, html="<main>synthetic-content</main>")
    calls = []

    def fetch(target, path, *, use_cache):
        calls.append((target.id, path, use_cache))
        return response

    monkeypatch.setattr(wp_live_preview, "fetch_live_html", fetch)
    monkeypatch.setattr(wp_live_preview, "live_preview_enabled", lambda: True)
    monkeypatch.setattr(promotion, "is_mock_mode", lambda: False)
    monkeypatch.setattr(promotion, "_load_page_draft", lambda _: {"body_html": "synthetic-content"})
    read = promotion._read_staging_render
    for changes in (
        {"staging_site_id": "other"}, {"staging_page_url": "https://prod.invalid/"},
        {"staging_page_id": None},
        {"staging_page_url": url + "?order=1"},
    ):
        assert read(site, deployment | changes, tmp_path)["unavailable_fixture"]
    assert not calls
    # Code/product deployments attest the pinned staging origin via a live fetch
    # (bridge readback separately attests file/product content) — no deadlock.
    for changes in (
        {"artifact_kinds": ["page_draft", "code"]},
        {"artifact_kinds": ["product_edits"]},
    ):
        calls.clear()
        got = read(site, deployment | changes, tmp_path)
        assert got["ok"] is True, got
        assert calls and calls[0][0] == "mirror"
    calls.clear()
    result = read(site, deployment, tmp_path)
    assert calls == [("mirror", "/thank-you/", False)]
    assert result["ok"] and len(result["render_sha256"]) == 64
    assert "synthetic-content" not in str(result)
    original = response.copy()
    for changes in (
        {"status": 404}, {"final_url": "https://prod.invalid/"},
        {"html": ""}, {"html": "old"}, {"html": "data-azom-sandbox-preview synthetic-content"},
    ):
        response.update(original | changes)
        assert not read(site, deployment, tmp_path)["ok"]
