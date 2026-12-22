"""Tests for WP Staging Mirror & 4-Stage Promotion CLI and Bot (Telegram/Messenger) surfaces."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY, REPO_ROOT, passing_catalog, seed_mock_child_theme

from ecom_ops import cli as cli_mod
from ecom_ops.bot import handlers as handlers_mod
from ecom_ops.bot.chat_agent import ChatResult
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.messenger_adapter import (
    actions_to_messenger_buttons,
    reply_to_messenger_messages,
)
from ecom_ops.bot.reply import (
    wp_review_actions,
    wp_staging_promote_actions,
    wp_staging_push_actions,
    wp_staging_review_actions,
)
from ecom_ops.bot.store import ConversationStore
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
        "AZOM_WP_BRIDGE_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    clear_rbac_cache()


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = cli_mod.main(argv)
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out) if out else {}


def _seed_prod_plan(
    tmp_path: Path,
    *,
    site_id: str = "mock-shop",
    with_page_draft: bool = False,
    with_product_edits: bool = False,
) -> tuple[ReviewPlans, str, str, str]:
    seed_mock_child_theme(tmp_path, site_id=site_id)
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        site_id,
        "theme",
        "azom-child",
        actor="oscar",
        summary="Staging mirror test tweak",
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
    ws = workspace_root(tmp_path, site_id, plan_id)
    if with_page_draft:
        draft_obj = {
            "title": "Volvo CarPlay Landningssida",
            "slug": "volvo-carplay-test",
            "body_html": "<section><h1>Volvo CarPlay</h1><p>Trådlös CarPlay-uppgradering.</p></section>",
            "page_css": ".hero { color: #111; }",
        }
        (ws / "work" / "page_draft.json").write_text(
            json.dumps(draft_obj, ensure_ascii=False), encoding="utf-8"
        )
    if with_product_edits:
        prod_obj = {
            "product_id": "501",
            "name": "Azom Pro Headset 2026",
            "regular_price": "1290",
        }
        (ws / "work" / "product_edits.json").write_text(
            json.dumps(prod_obj, ensure_ascii=False), encoding="utf-8"
        )
    checked = plans.run_checks(site_id, plan_id, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(plan_id, site_id=site_id)
    assert row is not None
    assert row["status"] == "tests_passed"
    if with_page_draft or with_product_edits:
        all_rows = plans._load()
        for item in all_rows:
            if item.get("plan_id") == plan_id:
                if with_page_draft:
                    item["page_draft"] = {
                        "title": "Volvo CarPlay Landningssida",
                        "slug": "volvo-carplay-test",
                    }
                if with_product_edits:
                    item["product_edits"] = {"product_id": "501", "name": "Azom Pro Headset 2026"}
        plans._save(all_rows)
        row = plans.get(plan_id, site_id=site_id)
        assert row is not None
    return plans, plan_id, str(row["base_sha256"]), str(row["work_sha256"])


def _extract_buttons(reply: Any) -> list[Any]:
    if reply.actions is None:
        return []
    return [btn for row in reply.actions.rows for btn in row]


# ---------------------------------------------------------------------------
# 1. Callback byte limits & Messenger 3-button / 20-char limits
# ---------------------------------------------------------------------------


def test_staging_callbacks_respect_telegram_bytes_and_messenger_limits() -> None:
    plan_id = "wr-abcdef012345"
    review_url = f"https://ops.example.test/wp/mock-shop/reviews/{plan_id}"
    staging_url = "https://mock-staging.example.test/volvo-carplay-test/"

    push_actions = wp_staging_push_actions(plan_id, review_url=review_url)
    review_actions = wp_staging_review_actions(
        plan_id, review_url=review_url, staging_url=staging_url
    )
    promote_actions = wp_staging_promote_actions(review_url)
    via_wrapper = wp_review_actions(
        plan_id,
        review_url=review_url,
        include_stage=False,
        include_push_draft=False,
        include_staging_push=True,
    )

    assert promote_actions is not None
    assert [b.payload for r in push_actions.rows for b in r if b.payload] == [
        f"wpreview:stg_push:{plan_id}",
        f"wpreview:no:{plan_id}",
    ]
    assert [b.payload for r in via_wrapper.rows for b in r if b.payload] == [
        f"wpreview:stg_push:{plan_id}",
        f"wpreview:no:{plan_id}",
    ]
    assert [b.payload for r in review_actions.rows for b in r if b.payload] == [
        f"wpreview:stg_ok:{plan_id}",
        f"wpreview:stg_no:{plan_id}",
    ]

    # Exact UTF-8 byte checks (strictly <= 64 bytes)
    assert len(f"wpreview:stg_push:{plan_id}".encode()) == 33 <= 64
    assert len(f"wpreview:stg_ok:{plan_id}".encode()) == 31 <= 64
    assert len(f"wpreview:stg_no:{plan_id}".encode()) == 31 <= 64

    for menu in (push_actions, review_actions, promote_actions):
        flat = [btn for row in menu.rows for btn in row]
        assert len(flat) <= 3, f"Messenger 3-button limit exceeded: {flat}"
        for btn in flat:
            assert len(btn.label) <= 20, f"Messenger 20-char label exceeded: {btn.label!r}"
            if btn.payload:
                assert len(btn.payload.encode("utf-8")) <= 64

        # Verify Messenger renders native button template (never overflows into quick_replies)
        m_btns = actions_to_messenger_buttons(menu)
        assert len(m_btns) == len(flat) <= 3
        for mb in m_btns:
            assert len(mb["title"]) <= 20

        msgs = reply_to_messenger_messages(
            handlers_mod.bot_reply("Staging-status klar.", actions=menu)
        )
        assert len(msgs) == 1
        assert "quick_replies" not in msgs[0]
        assert msgs[0]["attachment"]["payload"]["template_type"] == "button"
        assert len(msgs[0]["attachment"]["payload"]["buttons"]) <= 3


# ---------------------------------------------------------------------------
# 2. CLI: All 5 WP staging & promotion subcommands + RBAC + fail-closed gates
# ---------------------------------------------------------------------------


def test_cli_wp_staging_full_4_stage_lifecycle_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_env(tmp_path, monkeypatch)
    _plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=True)

    # 1. wp staging-status (viewer jonatan allowed, parity optional)
    rc, data = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-status",
            "--id",
            "mock-shop",
            "--kind",
            "theme",
            "--slug",
            "azom-child",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["data"]["paired"] is True
    assert data["data"]["staging_site_id"] == "mock-staging"
    assert data["data"]["staging_safety"]["safe_for_staging_deploy"] is True
    assert data["data"]["parity"]["kind"] == "theme"

    # 2. Fail-closed: wp promote & wp deploy-live refused before staging deploy/approval
    rc_promo_early, promo_early = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "promote",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_promo_early == 1
    assert promo_early["ok"] is False
    assert promo_early["data"]["error_class"] == "StagingApprovalRequired"

    rc_live_early, live_early = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "deploy-live",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_live_early == 1
    assert live_early["ok"] is False
    assert live_early["data"]["error_class"] == "StagingApprovalRequired"

    # 3. wp staging-deploy: Jonatan denied, Oscar succeeds
    rc_j_dep, j_dep = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-deploy",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_j_dep == 1
    assert j_dep["data"]["error_class"] == "AccessDenied"

    rc_dep, dep = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "staging-deploy",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
            "--transport",
            "auto",
            "--page-status",
            "publish",
        ],
        capsys,
    )
    assert rc_dep == 0, dep
    assert dep["ok"] is True
    assert dep["data"]["status"] == "staging_deployed"
    assert dep["data"]["staging_site_id"] == "mock-staging"
    assert dep["data"]["staging_page_url"]

    # 4. wp staging-approve: agent refused, Jonatan succeeds
    rc_ag_app, ag_app = _run_cli(
        [
            "--mock",
            "--actor",
            "agent",
            "wp",
            "staging-approve",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_ag_app == 1
    assert ag_app["data"]["error_class"] == "AgentCannotSelfApproveStaging"

    rc_app, app = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-approve",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
            "--note",
            "Ser snyggt ut i mobil och desktop",
        ],
        capsys,
    )
    assert rc_app == 0, app
    assert app["ok"] is True
    assert app["data"]["status"] == "staging_approved"
    assert app["data"]["staging_approval"]["approved_by"] == "jonatan"
    assert "mobil" in app["data"]["staging_approval"]["note"]

    # 5. wp promote: Jonatan denied, --publish-page denied without env flag, Oscar draft succeeds
    rc_j_promo, j_promo = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "promote",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_j_promo == 1
    assert j_promo["data"]["error_class"] == "AccessDenied"

    rc_pub_denied, pub_denied = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "promote",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
            "--publish-page",
        ],
        capsys,
    )
    assert rc_pub_denied == 1
    assert pub_denied["data"]["error_class"] == "ProdPagePublishDisabled"

    rc_promo, promo = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "promote",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
            "--transport",
            "auto",
        ],
        capsys,
    )
    assert rc_promo == 0, promo
    assert promo["ok"] is True
    assert promo["data"]["status"] == "deployed"
    assert promo["data"]["production_promotion"]["staging_approved_by"] == "jonatan"


def test_cli_wp_staging_reject_and_rollback_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_env(tmp_path, monkeypatch)
    _plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path)

    rc_dep, dep = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "staging-deploy",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_dep == 0, dep

    # Jonatan cannot pass --rollback (requires WP_OPS_ADMIN)
    rc_j_rb, j_rb = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-reject",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
            "--note",
            "Justera marginal",
            "--rollback",
        ],
        capsys,
    )
    assert rc_j_rb == 1
    assert j_rb["data"]["error_class"] == "AccessDenied"

    # Jonatan CAN reject without --rollback
    rc_j_rej, j_rej = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-reject",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
            "--note",
            "Justera marginal",
        ],
        capsys,
    )
    assert rc_j_rej == 0, j_rej
    assert j_rej["data"]["status"] == "tests_passed"
    assert j_rej["data"]["rolled_back"] is False

    # Re-deploy and verify Oscar --rollback succeeds
    rc_dep2, _ = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "staging-deploy",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_dep2 == 0

    rc_o_rb, o_rb = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "staging-reject",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
            "--note",
            "Backa staging",
            "--rollback",
        ],
        capsys,
    )
    assert rc_o_rb == 0, o_rb
    assert o_rb["data"]["status"] == "tests_passed"
    assert o_rb["data"]["rolled_back"] is True


# ---------------------------------------------------------------------------
# 3. Bot: /wp staging, enriched /wp plan, bypass closure, hash-pinned callbacks
# ---------------------------------------------------------------------------


def test_bot_closes_direct_prod_bypass_and_runs_full_staging_review_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    plans, plan_id, _base_sha, work_sha = _seed_prod_plan(
        tmp_path, with_page_draft=True, with_product_edits=True
    )

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # /wp help lists /wp staging
    help_rep = bot.handle(100, "/wp help")
    assert "/wp staging" in help_rep.text

    # /wp staging without active site prompts cleanly
    no_site_rep = bot.handle(300, "/wp staging")
    assert "/wp use" in no_site_rep.text

    # /wp staging mock-shop renders paired mirror URL, safety OK, sync timestamp & queues
    stg_rep = bot.handle(300, "/wp staging mock-shop")
    assert "mock-staging" in stg_rep.text
    assert "mock-staging.example.test" in stg_rep.text
    assert "Säkerhet: OK" in stg_rep.text
    assert "Synkad:" in stg_rep.text

    # 1. LLM chat turn on production plan with page_draft + product_edits:
    #    MUST NOT emit wpreview:push_draft: straight to prod!
    #    MUST emit wpreview:stg_push:<plan_id> + wpreview:no:<plan_id> + Dashboard URL (<=3 btns)
    monkeypatch.setattr(
        handlers_mod,
        "run_chat",
        lambda *_a, **_k: ChatResult(
            text="Sandlådan är klar och kontroller passerade.",
            review_stage_plan_id=plan_id,
            active_wp_review={
                "site_id": "mock-shop",
                "latest_plan_id": plan_id,
                "page_draft": {"slug": "volvo-carplay-test"},
            },
        ),
    )
    oscar_chat = bot.handle(100, "bygg landningssida")
    oscar_btns = _extract_buttons(oscar_chat)
    oscar_payloads = [b.payload for b in oscar_btns if b.payload]
    assert f"wpreview:stg_push:{plan_id}" in oscar_payloads
    assert f"wpreview:no:{plan_id}" in oscar_payloads
    assert not any(p.startswith("wpreview:push_draft:") for p in oscar_payloads)
    assert len(oscar_btns) <= 3
    assert all(len(b.label) <= 20 for b in oscar_btns)

    # Jonatan (viewer) gets NO wpreview:stg_push or wpreview:push_draft button
    jonatan_chat = bot.handle(300, "bygg landningssida")
    jonatan_payloads = [b.payload for b in _extract_buttons(jonatan_chat) if b.payload]
    assert not any(p.startswith("wpreview:stg_push:") for p in jonatan_payloads)
    assert not any(p.startswith("wpreview:push_draft:") for p in jonatan_payloads)

    # /wp plan <wr-id> on production site ALSO closes push_draft bypass & renders stg_push
    plan_oscar = bot.handle(100, f"/wp plan {plan_id}")
    plan_oscar_btns = _extract_buttons(plan_oscar)
    plan_oscar_payloads = [b.payload for b in plan_oscar_btns if b.payload]
    assert f"wpreview:stg_push:{plan_id}" in plan_oscar_payloads
    assert not any(p.startswith("wpreview:push_draft:") for p in plan_oscar_payloads)
    assert "Steg 1/4" in plan_oscar.text
    assert len(plan_oscar_btns) <= 3

    # 2. RBAC & fail-closed checks on wpreview:stg_push:<plan_id>
    for denied_chat in (200, 300):
        denied = bot.handle_callback(denied_chat, f"wpreview:stg_push:{plan_id}")
        assert "Oscar" in denied.text and "WP_OPS_ADMIN" in denied.text

    unpinned = bot.handle_callback(100, "wpreview:stg_push:wr-000000000001")
    assert "UnknownPlan" in unpinned.text

    # 3. Oscar clicks wpreview:stg_push:<plan_id> -> deploys to mock-staging!
    pushed = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "staging-kopian" in pushed.text.lower()
    assert "mock-staging" in pushed.text
    assert "volvo-carplay-test" in pushed.text
    assert "chg-" in pushed.text
    pushed_btns = _extract_buttons(pushed)
    pushed_payloads = [b.payload for b in pushed_btns if b.payload]
    assert f"wpreview:stg_ok:{plan_id}" in pushed_payloads
    assert f"wpreview:stg_no:{plan_id}" in pushed_payloads
    assert len(pushed_btns) <= 3
    assert all(len(b.label) <= 20 for b in pushed_btns)

    # Replay of single-use wpreview:stg_push:<plan_id> is rejected
    replay = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "redan använd" in replay.text.lower()

    # /wp staging mock-shop now lists the plan under pending_staging_review!
    stg_after_push = bot.handle(300, "/wp staging mock-shop")
    assert plan_id in stg_after_push.text
    assert "Väntar på mänsklig granskning på staging (1)" in stg_after_push.text

    # /wp plan <wr-id> for Jonatan shows Steg 2/4, live staging URL, AND [Godkänn staging]/[Begär ändring]
    plan_jonatan_stg = bot.handle(300, f"/wp plan {plan_id}")
    assert "Steg 2/4" in plan_jonatan_stg.text
    assert "volvo-carplay-test" in plan_jonatan_stg.text
    j_stg_btns = _extract_buttons(plan_jonatan_stg)
    j_stg_payloads = [b.payload for b in j_stg_btns if b.payload]
    assert f"wpreview:stg_ok:{plan_id}" in j_stg_payloads
    assert f"wpreview:stg_no:{plan_id}" in j_stg_payloads
    assert len(j_stg_btns) <= 3

    # 4. Agent is refused on wpreview:stg_ok and wpreview:stg_no
    agent_ok = bot.handle_callback(200, f"wpreview:stg_ok:{plan_id}")
    assert "AgentCannotSelfApproveStaging" in agent_ok.text
    agent_no = bot.handle_callback(200, f"wpreview:stg_no:{plan_id}")
    assert "AgentCannotSelfApproveStaging" in agent_no.text

    # 5. Jonatan clicks [Godkänn staging] -> approves staging build!
    approved = bot.handle_callback(300, f"wpreview:stg_ok:{plan_id}")
    assert "godkänd av jonatan" in approved.text.lower()
    assert work_sha[:12] in approved.text
    approved_btns = _extract_buttons(approved)
    assert len(approved_btns) == 1
    assert approved_btns[0].url == f"https://ops.example.test/wp/mock-shop/reviews/{plan_id}"
    assert "Promovera" in approved_btns[0].label
    assert len(approved_btns[0].label) <= 20
    # Zero 1-tap prod push postback button in chat!
    assert not any(b.payload for b in approved_btns)

    # /wp staging mock-shop now lists the plan under ready_for_promotion!
    stg_after_ok = bot.handle(100, "/wp staging mock-shop")
    assert plan_id in stg_after_ok.text
    assert "godkänd av jonatan" in stg_after_ok.text.lower()

    # /wp plan <wr-id> shows Steg 3/4, who approved staging, and Dashboard promote URL
    plan_approved = bot.handle(100, f"/wp plan {plan_id}")
    assert "Steg 3/4" in plan_approved.text
    assert "jonatan" in plan_approved.text
    assert plans.get(plan_id)["status"] == "staging_approved"


def test_bot_jonatan_can_approve_same_chat_proposal_deployed_by_oscar_and_reject_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify bot_proposals binding allows Jonatan to approve/reject a staging build Oscar deployed on the same chat."""
    _setup_env(tmp_path, monkeypatch)
    plans, plan_id, _base_sha, _work_sha = _seed_prod_plan(tmp_path)

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # Oscar opens /wp plan and deploys to staging on chat 100
    assert bot.handle(100, f"/wp plan {plan_id}").actions is not None
    pushed = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "Deployad till staging-kopian" in pushed.text

    # Switch actor on the SAME chat 100 to jonatan (simulating shared chat / reviewer clicking Oscar's message)
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:jonatan,200:agent,300:jonatan")
    clear_rbac_cache()

    # Jonatan rejects staging build -> returns to tests_passed!
    rejected = bot.handle_callback(100, f"wpreview:stg_no:{plan_id}")
    assert "avvisades av jonatan" in rejected.text.lower()
    assert "tests_passed" in rejected.text
    assert plans.get(plan_id)["status"] == "tests_passed"

    # Switch back to Oscar, re-deploy, then Jonatan approves on the SAME chat 100
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar,200:agent,300:jonatan")
    clear_rbac_cache()
    assert bot.handle(100, f"/wp plan {plan_id}").actions is not None
    pushed2 = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "Deployad till staging-kopian" in pushed2.text

    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:jonatan,200:agent,300:jonatan")
    clear_rbac_cache()
    approved = bot.handle_callback(100, f"wpreview:stg_ok:{plan_id}")
    assert "godkänd av jonatan" in approved.text.lower()
    assert plans.get(plan_id)["status"] == "staging_approved"


def test_bot_push_draft_against_prod_returns_clean_staging_required_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    plans, plan_id, _base_sha, _work_sha = _seed_prod_plan(tmp_path, with_page_draft=True)

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # Pin hashes manually and invoke legacy wpreview:push_draft:<plan_id> directly against prod
    raw_plan = plans.get(plan_id)
    assert raw_plan is not None
    session: dict[str, Any] = {}
    bot._pin_review_hashes(100, session, actor="oscar", plan=raw_plan)
    bot._persist_review_hashes(100, session)

    res = bot.handle_callback(100, f"wpreview:push_draft:{plan_id}")
    assert "StagingApprovalRequired" in res.text
    assert "staging-kopian" in res.text.lower()
    assert f"/wp plan {plan_id}" in res.text


def test_bot_blank_and_operator_actors_cannot_approve_or_reject_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defense-in-depth: blank/whitespace/agent actors cannot self-approve or reject staging."""
    from ecom_ops.bot.wp_handlers import handle_wp_plan_command, handle_wpreview_callback

    _setup_env(tmp_path, monkeypatch)
    plans, plan_id, _base_sha, _work_sha = _seed_prod_plan(tmp_path)

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # Oscar deploys to staging on chat 100
    assert bot.handle(100, f"/wp plan {plan_id}").actions is not None
    pushed = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "Deployad till staging-kopian" in pushed.text
    assert plans.get(plan_id)["status"] == "staging_deployed"

    # Blank, whitespace, and agent actors must ALL be refused on stg_ok & stg_no
    for bad_actor in ("", "   ", "agent", "AGENT"):
        res_ok = handle_wpreview_callback(bot, 100, bad_actor, f"wpreview:stg_ok:{plan_id}")
        assert "AgentCannotSelfApproveStaging" in res_ok.text
        res_no = handle_wpreview_callback(bot, 100, bad_actor, f"wpreview:stg_no:{plan_id}")
        assert "AgentCannotSelfApproveStaging" in res_no.text
        # /wp plan must NOT render staging approve/reject buttons for blank or agent actors
        plan_rep = handle_wp_plan_command(bot, 100, bad_actor, ["plan", plan_id])
        assert plan_rep.actions is None

    # Plan must remain untouched in staging_deployed
    assert plans.get(plan_id)["status"] == "staging_deployed"


# ---------------------------------------------------------------------------
# 4. Regression tests for audit findings #1, #3, #5, #7, #9, #10
# ---------------------------------------------------------------------------


def test_sticky_active_wp_review_cleared_on_stg_ok_and_locked_plans_skip_continue_quick_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #1: staging_deployed/staging_approved/deployed plans never route in-place or emit 'Fortsätt sandbox'."""
    from datetime import UTC, datetime

    from ecom_ops.bot.dialog_state import DialogMode, classify_turn_route
    from ecom_ops.bot.quick_replies import build_fallback_quick_replies
    from ecom_ops.bot.wp_turn import format_active_wp_review_block, prepare_wp_turn

    _setup_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path)

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    now_iso = datetime.now(UTC).isoformat()
    active_review = {
        "site_id": "mock-shop",
        "latest_plan_id": plan_id,
        "plan_ids": [plan_id],
        "actor": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:100",
        "updated_at": now_iso,
    }
    bot._update_session_atomic(100, session_updates={"active_wp_review": dict(active_review)})

    # Deploy to staging on chat 100
    assert bot.handle(100, f"/wp plan {plan_id}").actions is not None
    pushed = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "Deployad till staging-kopian" in pushed.text
    assert plans.get(plan_id)["status"] == "staging_deployed"

    # While staging_deployed: quick replies MUST NOT offer "▶ Fortsätt sandbox"
    qr_deployed = build_fallback_quick_replies(
        text="Nästa steg är att justera marginalen.",
        active_wp_review=dict(active_review),
        actor_can_wp_operate=True,
        preview_rendered_changes=False,
    )
    assert qr_deployed is None

    # Sticky router MUST NOT hijack follow-up into critique_active / continue_active in-place
    route = classify_turn_route(
        "Ändra knappfärgen lite till",
        prior_active_review=dict(active_review),
        has_wp_site_context=True,
    )
    assert route.action == "general"
    assert route.source != "stage1_sticky"

    # format_active_wp_review_block MUST mark locked and instruct wp_workspace_fork
    block = format_active_wp_review_block(dict(active_review))
    assert "Låst WP-granskningsplan" in block
    assert "status=staging_deployed" in block
    assert "wp_workspace_fork" in block
    assert "Active WP review (fortsätt på denna" not in block

    # prepare_wp_turn MUST NOT mark sticky_active_review / active_review_followup / is_wp_continuation
    import re

    turn_state = prepare_wp_turn(
        user_message="ja fortsätt",
        session={"active_wp_review": dict(active_review)},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=re.compile(r"$^"),
        marketing_intent_re=re.compile(r"$^"),
    )
    assert turn_state.sticky_active_review is False
    assert turn_state.active_review_followup is False
    assert turn_state.is_wp_continuation is False

    # Approving staging via wpreview:stg_ok MUST clear active_wp_review from session
    approved = bot.handle_callback(100, f"wpreview:stg_ok:{plan_id}")
    assert "godkänd av oscar" in approved.text.lower()
    sess_after = (cstore.get(100) or {}).get("session") or {}
    assert "active_wp_review" not in sess_after

    # Synthetic staging_approved and deployed dicts also lock quick replies, router, and block
    for locked_status in ("staging_approved", "deployed"):
        synth_review = {
            "site_id": "mock-shop",
            "latest_plan_id": "wr-ffffffffffff",
            "status": locked_status,
            "updated_at": now_iso,
        }
        assert (
            build_fallback_quick_replies(
                text="Nästa steg är att justera marginalen.",
                active_wp_review=synth_review,
                actor_can_wp_operate=True,
                preview_rendered_changes=False,
            )
            is None
        )
        r = classify_turn_route("ja", prior_active_review=synth_review)
        assert r.domain == DialogMode.IDLE.value
        blk = format_active_wp_review_block(synth_review)
        assert f"status={locked_status}" in blk
        assert "wp_workspace_fork" in blk


def test_staging_callbacks_fail_closed_on_unbound_and_cancel_sibling_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #3: unbound proposals fail closed when proposal_store exists, and stg_ok/stg_no cancel their sibling."""
    from ecom_ops.wp_ops.service import WpOpsService

    _setup_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path)

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # (a) Deploy via service directly (like Dashboard/CLI) without binding callback proposals on chat 300
    dep = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert dep.ok is True
    assert plans.get(plan_id)["status"] == "staging_deployed"

    # Plant stale/unconsumed hashes in session AND pinned_review_hashes on chat 300
    raw_plan = plans.get(plan_id)
    assert raw_plan is not None
    session_300: dict[str, Any] = {
        "wp_staging_review_hashes": {
            plan_id: {
                "site_id": "mock-shop",
                "base_sha256": base_sha,
                "work_sha256": work_sha,
                "pinned_by": "oscar",
                "allow_human_reviewers": True,
            }
        }
    }
    bot._pin_review_hashes(300, session_300, actor="jonatan", plan=raw_plan)
    bot._update_session_atomic(300, session_updates=session_300)

    # MUST fail closed on unbound callback when proposal_store is present
    unbound_ok = bot.handle_callback(300, f"wpreview:stg_ok:{plan_id}")
    assert "MissingApprovalHash" in unbound_ok.text
    unbound_no = bot.handle_callback(300, f"wpreview:stg_no:{plan_id}")
    assert "MissingApprovalHash" in unbound_no.text
    assert plans.get(plan_id)["status"] == "staging_deployed"

    # (b) Bind legitimate proposals via /wp plan on chat 300 -> approve -> tapping sibling stg_no MUST fail
    plan_rep = bot.handle(300, f"/wp plan {plan_id}")
    assert plan_rep.actions is not None
    ok_res = bot.handle_callback(300, f"wpreview:stg_ok:{plan_id}")
    assert "godkänd av jonatan" in ok_res.text.lower()
    assert plans.get(plan_id)["status"] == "staging_approved"

    sibling_no = bot.handle_callback(300, f"wpreview:stg_no:{plan_id}")
    assert "redan använd" in sibling_no.text.lower()
    assert plans.get(plan_id)["status"] == "staging_approved"

    # (c) Re-deploy a fresh plan on chat 100 -> reject via stg_no -> tapping sibling stg_ok MUST fail
    _plans2, plan_id2, _b2, _w2 = _seed_prod_plan(tmp_path)
    assert bot.handle(100, f"/wp plan {plan_id2}").actions is not None
    assert "Deployad till staging-kopian" in bot.handle_callback(100, f"wpreview:stg_push:{plan_id2}").text
    rej_res = bot.handle_callback(100, f"wpreview:stg_no:{plan_id2}")
    assert "avvisades av oscar" in rej_res.text.lower()
    assert plans.get(plan_id2)["status"] == "tests_passed"

    sibling_ok = bot.handle_callback(100, f"wpreview:stg_ok:{plan_id2}")
    assert "redan använd" in sibling_ok.text.lower()
    assert plans.get(plan_id2)["status"] == "tests_passed"


def test_natural_language_staging_queries_route_to_wp_intent() -> None:
    """Fix #5 (intent): NL staging & promotion queries match WP_OPS_INTENT_RE and route to wp_workspace."""
    from ecom_ops.bot.dialog_state import DialogMode, classify_turn_route
    from ecom_ops.bot.wp_intents import WP_OPS_INTENT_RE

    for query in (
        "Hur ser staging-kopian ut?",
        "Kolla staging-status",
        "Är staging säker?",
        "Promovera till produktion",
        "Kolla wp_staging_status",
        "Kontrollera filparitet mellan staging och prod",
    ):
        assert WP_OPS_INTENT_RE.search(query) is not None, f"Missed WP_OPS_INTENT_RE: {query!r}"
        decision = classify_turn_route(query)
        assert decision.domain == DialogMode.WP_WORKSPACE.value, f"Wrong domain for {query!r}: {decision}"
        assert decision.needs_tools is True


def test_cli_wp_staging_requires_explicit_id_and_kind_slug_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fix #7: all 5 CLI staging subcommands require explicit --id (exit 2) and staging-status pairs --kind/--slug."""
    _setup_env(tmp_path, monkeypatch)
    sha = "a" * 64
    plan = "wr-aaaaaaaaaaaa"

    for argv in (
        ["--mock", "--actor", "jonatan", "wp", "staging-status"],
        ["--mock", "--actor", "oscar", "wp", "staging-deploy", "--plan", plan, "--base-sha256", sha, "--work-sha256", sha],
        ["--mock", "--actor", "jonatan", "wp", "staging-approve", "--plan", plan, "--work-sha256", sha],
        ["--mock", "--actor", "jonatan", "wp", "staging-reject", "--plan", plan, "--work-sha256", sha],
        ["--mock", "--actor", "oscar", "wp", "promote", "--plan", plan, "--base-sha256", sha, "--work-sha256", sha],
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli_mod.main(argv)
        assert exc_info.value.code == 2
        err = capsys.readouterr().err
        assert "--id is required" in err

    for bad_parity_argv in (
        ["--mock", "--actor", "jonatan", "wp", "staging-status", "--id", "mock-shop", "--kind", "theme"],
        ["--mock", "--actor", "jonatan", "wp", "staging-status", "--id", "mock-shop", "--slug", "azom-child"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli_mod.main(bad_parity_argv)
        assert exc_info.value.code == 2
        err = capsys.readouterr().err
        assert "--kind and --slug must be provided together" in err


def test_bot_staging_errors_redact_secrets_and_policy_matches_4_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #9 & #10: CHAT_RUNTIME_POLICY matches 4-stage flow and staging error replies redact secrets."""
    from types import SimpleNamespace

    from ecom_ops.bot.wp_handlers import (
        _handle_wpreview_stg_no,
        _handle_wpreview_stg_ok,
        _handle_wpreview_stg_push,
    )
    from ecom_ops.bot.wp_turn import CHAT_RUNTIME_POLICY
    from ecom_ops.wp_ops.service import WpOpsService

    assert "wpreview:stg_push:wr-" in CHAT_RUNTIME_POLICY
    assert "wpreview:stg_ok/stg_no:wr-" in CHAT_RUNTIME_POLICY
    assert "restore är avstängd" in CHAT_RUNTIME_POLICY.lower()
    assert "prod är av tills verifierad backup finns" not in CHAT_RUNTIME_POLICY

    _setup_env(tmp_path, monkeypatch)
    secret_token = "sk-or-v1-supersecret9876543210abcdef"
    fail_res = SimpleNamespace(
        ok=False,
        data={
            "error_class": "BridgeError",
            "blocking_reasons": [f"token=Bearer {secret_token}"],
        },
        message=f"Bridge failed with Authorization: Bearer {secret_token}",
    )
    monkeypatch.setattr(WpOpsService, "deploy_to_staging", lambda *_a, **_k: fail_res)
    monkeypatch.setattr(WpOpsService, "approve_staging_review", lambda *_a, **_k: fail_res)
    monkeypatch.setattr(WpOpsService, "reject_staging_review", lambda *_a, **_k: fail_res)

    dummy_handler = SimpleNamespace(store=ConversationStore(tmp_path / "conv.json"))
    for reply in (
        _handle_wpreview_stg_push(
            dummy_handler, 100, "mock-shop", "wr-aaaaaaaaaaaa", actor="oscar", base_sha="a" * 64, work_sha="b" * 64, on_progress=None
        ),
        _handle_wpreview_stg_ok(
            dummy_handler, 100, "mock-shop", "wr-aaaaaaaaaaaa", actor="jonatan", work_sha="b" * 64, on_progress=None
        ),
        _handle_wpreview_stg_no(
            dummy_handler, 100, "mock-shop", "wr-aaaaaaaaaaaa", actor="jonatan", work_sha="b" * 64, on_progress=None
        ),
    ):
        assert "BridgeError" in reply.text
        assert secret_token not in reply.text


def test_bot_gates_stg_push_button_when_disabled_or_unprovisioned_and_preserves_proposal_on_preflight_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Honest button gating + non-consumed bot_proposals on preflight config/safety errors."""
    from ecom_ops.bot import handlers as handlers_mod
    from ecom_ops.bot.chat_agent import ChatResult
    from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    _setup_env(tmp_path, monkeypatch)
    (tmp_path / "wp_sites.yaml").write_text(MOCK_REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    plans, plan_id, _base_sha, _work_sha = _seed_prod_plan(tmp_path, with_page_draft=True)
    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    monkeypatch.setattr(
        handlers_mod,
        "run_chat",
        lambda *_a, **_k: ChatResult(
            text="Sandlådan är klar och kontroller passerade.",
            review_stage_plan_id=plan_id,
            active_wp_review={
                "site_id": "mock-shop",
                "latest_plan_id": plan_id,
                "page_draft": {"slug": "volvo-carplay-test"},
            },
        ),
    )

    # 1. Live mode with AZOM_WP_STAGING_DEPLOY_ENABLED=0 (+ AZOM_WP_LIVE_DEPLOY_ENABLED=1)
    #    and missing staging bridge secret -> NO clickable wpreview:stg_push button, NO bound proposal!
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.delenv("AZOM_WP_STAGING_DEPLOY_ENABLED", raising=False)
    monkeypatch.delenv("AZOM_WP_BRIDGE_ENABLED", raising=False)
    monkeypatch.delenv("WP_BRIDGE_SECRET_MOCK_STAGING", raising=False)

    chat_blocked = bot.handle(100, "bygg landningssida")
    chat_btns = _extract_buttons(chat_blocked)
    assert not any((b.payload or "").startswith("wpreview:stg_push:") for b in chat_btns)
    assert any(b.url == f"https://ops.example.test/wp/mock-shop/reviews/{plan_id}" for b in chat_btns)
    assert "StagingDeployDisabled" in chat_blocked.text
    assert "unprovisioned" in chat_blocked.text
    assert "AZOM_WP_STAGING_DEPLOY_ENABLED=1" in chat_blocked.text
    assert "WP_BRIDGE_SECRET_MOCK_STAGING" in chat_blocked.text
    assert jstore.consume_callback_proposal(100, f"wpreview:stg_push:{plan_id}", actor="oscar")[0] == "unbound"

    plan_blocked = bot.handle(100, f"/wp plan {plan_id}")
    plan_btns = _extract_buttons(plan_blocked)
    assert not any((b.payload or "").startswith("wpreview:stg_push:") for b in plan_btns)
    assert any(b.url == f"https://ops.example.test/wp/mock-shop/reviews/{plan_id}" for b in plan_btns)
    assert "StagingDeployDisabled" in plan_blocked.text
    assert jstore.consume_callback_proposal(100, f"wpreview:stg_push:{plan_id}", actor="oscar")[0] == "unbound"

    # 2. If proposal WAS bound (e.g. while staging was enabled) and later fails preflight
    #    (StagingDeployDisabled -> StagingUnprovisioned -> StagingUnsafe), bot_proposals MUST NOT burn!
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("WP_BRIDGE_SECRET_MOCK_STAGING", "s" * 40)
    ready_reply = bot.handle(100, f"/wp plan {plan_id}")
    assert f"wpreview:stg_push:{plan_id}" in [b.payload for b in _extract_buttons(ready_reply) if b.payload]

    # Case 2a: Flag flips off before click -> StagingDeployDisabled, proposal preserved
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "0")
    fail_disabled = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "StagingDeployDisabled" in fail_disabled.text
    assert "Bekräftelsen har inte förbrukats" in fail_disabled.text

    # Case 2b: Flag back on, secret removed before click -> StagingUnprovisioned, proposal preserved
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.delenv("WP_BRIDGE_SECRET_MOCK_STAGING", raising=False)
    fail_unprov = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "StagingUnprovisioned" in fail_unprov.text
    assert "WP_BRIDGE_SECRET_MOCK_STAGING" in fail_unprov.text
    assert "Bekräftelsen har inte förbrukats" in fail_unprov.text

    # Case 2c: Secret restored, staging safety fails -> StagingUnsafe, proposal STILL preserved
    monkeypatch.setenv("WP_BRIDGE_SECRET_MOCK_STAGING", "s" * 40)
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    tr_stg.staging_safety_override = {
        "safe_for_staging_deploy": False,
        "blocking_reasons": ["noindex_disabled"],
    }
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    orig_bridge_for = StagingPromotionService._bridge_for
    monkeypatch.setattr(
        StagingPromotionService,
        "_bridge_for",
        lambda self, site, override=None: bc_stg if site.id == "mock-staging" and override is None else orig_bridge_for(self, site, override=override),
    )
    fail_unsafe = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "StagingUnsafe" in fail_unsafe.text
    assert "noindex_disabled" in fail_unsafe.text
    assert "Bekräftelsen har inte förbrukats" in fail_unsafe.text

    # Case 2d: Safety fixed -> clicking the SAME original callback button succeeds!
    tr_stg.staging_safety_override = None
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    ok_retry = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "Deployad till staging-kopian" in ok_retry.text
    assert plans.get(plan_id)["status"] == "staging_deployed"

    # Case 2e: Replay AFTER successful deploy IS still rejected!
    replay = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "redan använd" in replay.text.lower()


def test_bot_live_staging_site_emits_stg_push_when_preflight_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live environment=='staging' plans emit wpreview:stg_push when ready and block notice otherwise."""
    from ecom_ops.bot import handlers as handlers_mod
    from ecom_ops.bot.chat_agent import ChatResult

    _setup_env(tmp_path, monkeypatch)
    (tmp_path / "wp_sites.yaml").write_text(MOCK_REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    plans, plan_id, _base_sha, _work_sha = _seed_prod_plan(
        tmp_path, site_id="mock-staging", with_page_draft=True
    )
    assert plans.get(plan_id, site_id="mock-staging") is not None

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)
    bot.handle(100, "/wp use mock-staging")

    monkeypatch.setattr(
        handlers_mod,
        "run_chat",
        lambda *_a, **_k: ChatResult(
            text="Sandlådan för mock-staging är klar.",
            review_stage_plan_id=plan_id,
            active_wp_review={
                "site_id": "mock-staging",
                "latest_plan_id": plan_id,
                "page_draft": {"slug": "volvo-carplay-test"},
            },
        ),
    )

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("AZOM_WP_STAGING_DEPLOY_ENABLED", raising=False)
    monkeypatch.delenv("WP_BRIDGE_SECRET_MOCK_STAGING", raising=False)

    chat_blocked = bot.handle(100, "bygg landningssida")
    assert not any((b.payload or "").startswith("wpreview:stg_push:") for b in _extract_buttons(chat_blocked))
    assert "StagingDeployDisabled" in chat_blocked.text

    plan_blocked = bot.handle(100, f"/wp plan {plan_id}")
    assert not any((b.payload or "").startswith("wpreview:stg_push:") for b in _extract_buttons(plan_blocked))
    assert "StagingDeployDisabled" in plan_blocked.text

    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("WP_BRIDGE_SECRET_MOCK_STAGING", "s" * 40)

    chat_ready = bot.handle(100, "bygg landningssida")
    assert f"wpreview:stg_push:{plan_id}" in [b.payload for b in _extract_buttons(chat_ready) if b.payload]

    plan_ready = bot.handle(100, f"/wp plan {plan_id}")
    assert f"wpreview:stg_push:{plan_id}" in [b.payload for b in _extract_buttons(plan_ready) if b.payload]

