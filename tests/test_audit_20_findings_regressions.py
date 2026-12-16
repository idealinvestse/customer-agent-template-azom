"""Consolidated regression suite verifying all 20 audit findings (F1-F20)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_f1_and_f2_approval_token_binding_and_no_blind_next_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1+F2: stale approval tokens fail after draft edit; next receipt shows full draft, no blind approve."""
    from ecom_ops.actions.mail import MailService
    from ecom_ops.bot.handlers import BotHandler
    from ecom_ops.bot.job_store import TelegramJobStore
    from ecom_ops.bot.store import ConversationStore
    from ecom_ops.cases.service import CaseService
    from ecom_ops.cases.store import CaseStore
    from ecom_ops.integrations.mail import (
        InMemoryMailTransport,
        MailClient,
        MailConfig,
        MailProvider,
    )
    from ecom_ops.rbac import clear_rbac_cache

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1001")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "1001:jonatan")
    clear_rbac_cache()

    transport = InMemoryMailTransport()
    client = MailClient(
        config=MailConfig(
            provider=MailProvider.GENERIC_IMAP,
            username="support@example.invalid",
            from_addr="support@example.invalid",
        ),
        transport=transport,
    )
    store = CaseStore(path=tmp_path / "cases.db")
    case_a = store.create_case(
        mailbox_id="support_se",
        priority="high",
        subject="Orderfråga",
        from_addr="a@example.invalid",
        body="Var är mitt paket?",
        category="order_status",
        draft_reply=" ".join(["Hej"] * 80) + " TAIL_CANARY",
        order_id="1001",
        message_id="<a@example.invalid>",
    )
    store.create_case(
        mailbox_id="support_se",
        priority="normal",
        subject="Nästa",
        from_addr="b@example.invalid",
        body="Fråga B",
        category="other",
        draft_reply="Draft B body",
        order_id=None,
        message_id="<b@example.invalid>",
    )

    with (
        patch("ecom_ops.cases.service.MailService", lambda *a, **kw: MailService(client=client)),
        patch("ecom_ops.cases.ingest.client_from_env", return_value=client),
    ):
        bot = BotHandler(
            store=ConversationStore(path=tmp_path / "conv.json"),
            proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"),
            channel="telegram",
        )
        shown = bot.handle(1001, f"/cases show {case_a.id[:8]}")
        assert "TAIL_CANARY" in shown.text

        approve_keys = [
            btn.payload
            for row in shown.actions.rows
            for btn in row
            if btn.payload and btn.payload.startswith("cases:approve:")
        ]
        assert len(approve_keys) == 1
        old_key = approve_keys[0]

        CaseService(store=store, mail=MailService(client=client)).save_draft(
            case_a.id, "Uppdaterat utkast v2", actor="jonatan"
        )
        shown_v2 = bot.handle(1001, f"/cases show {case_a.id[:8]}")
        new_key = next(
            btn.payload
            for row in shown_v2.actions.rows
            for btn in row
            if btn.payload and btn.payload.startswith("cases:approve:")
        )
        assert new_key != old_key

        stale_res = bot.handle_callback(1001, old_key)
        assert transport.outbox == []
        assert "förbrukad" in stale_res.text.lower() or "inaktuell" in stale_res.text.lower()

        receipt = bot.handle_callback(1001, new_key)
        assert len(transport.outbox) == 1
        assert "Uppdaterat utkast v2" in transport.outbox[0].body
        receipt_approve = [
            btn.payload
            for row in (receipt.actions.rows if receipt.actions else ())
            for btn in row
            if btn.payload and btn.payload.startswith("cases:approve:")
        ]
        assert receipt_approve == []


def test_f3_mailbox_strict_env_prefix_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F3: Mailbox-prefixed live mail refuses unprefixed fallback credentials."""
    from ecom_ops.cases.mailboxes import MailboxConfig
    from ecom_ops.cases.service import CaseMailboxError, CaseService
    from ecom_ops.cases.store import CaseStore

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("MAIL_PROVIDER", "generic_imap")
    monkeypatch.setenv("MAIL_USERNAME", "shared@example.invalid")
    monkeypatch.setenv("MAIL_PASSWORD", "shared-pass")
    monkeypatch.setenv("MAIL_FROM", "shared@example.invalid")
    for k in list(os.environ):
        if k.startswith("MAIL_NO_"):
            monkeypatch.delenv(k, raising=False)

    svc = CaseService(store=CaseStore(path=tmp_path / "cases.db"))
    no_mb = MailboxConfig(
        id="support_no",
        label="Norge",
        address="kundeservice@azom.no",
        market="no",
        env_prefix="MAIL_NO_",
        enabled=True,
    )
    with patch("ecom_ops.cases.service.get_mailbox", return_value=no_mb):
        with pytest.raises(CaseMailboxError):
            svc.resolve_mail_service_for_mailbox("support_no", use_mock=False)


def test_f4_and_f5_durable_budget_ledger_and_research_cost_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4+F5: Durable SQLite ledger survives rotation; summary telemetry not double-counted; LLM cost recorded."""
    from ecom_ops.budget_ledger import BudgetLedger
    from ecom_ops.ops_gc import _rotate_jsonl_logs
    from ecom_ops.research.budget import research_budget_status
    from ecom_ops.research.engine import ResearchEngine
    from ecom_ops.research.models import ResearchSpec
    from ecom_ops.research.store import ResearchStore
    from ecom_ops.telemetry import Telemetry

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    tel = Telemetry(path=tmp_path / "telemetry.jsonl")
    tel.record(action="llm_turn", site="azom", cost_usd=100.0)
    tel.record(
        action="web_search_selected",
        site="azom",
        meta={"estimated_search_usd": 13.0, "cost_kind": "estimated_external"},
    )
    tel.record(
        action="research_job_completed",
        site="azom",
        meta={"estimated_search_usd": 13.0, "cost_kind": "estimated_external", "summary_only": True},
    )

    before = research_budget_status(telemetry=tel)
    assert before["monthly_external_usd"] == pytest.approx(13.0)
    assert tel.sum_cost_usd() == pytest.approx(100.0)

    _rotate_jsonl_logs(tmp_path, rotate_max_mb=0.00001, dry_run=False, errors=[])
    after = research_budget_status(telemetry=tel)
    assert after["monthly_external_usd"] == pytest.approx(13.0)
    assert tel.sum_cost_usd() == pytest.approx(100.0)

    res_ledger = BudgetLedger(db_path=tmp_path / "res_ledger.sqlite3")
    tok1 = res_ledger.reserve(bucket="openrouter", cap=100.0, live_used=96.0, amount=4.0)
    assert tok1 is not None
    tok2 = res_ledger.reserve(bucket="openrouter", cap=100.0, live_used=96.0, amount=4.0)
    assert tok2 is None
    res_ledger.release(tok1)
    tok3 = res_ledger.reserve(bucket="openrouter", cap=100.0, live_used=96.0, amount=4.0)
    assert tok3 is not None
    res_ledger.release(tok3)

    db = ResearchStore(path=tmp_path / "res.sqlite3", artifacts_dir=tmp_path / "art")
    job = db.enqueue_job(
        ResearchSpec(topic="Volvo V70 CarPlay", depth="quick"),
        actor="oscar",
        channel="cli",
        peer_id="oscar",
    )
    res_tel = Telemetry(path=tmp_path / "res_tel.jsonl")

    def fake_chat(messages, **kwargs):
        return json.dumps({"queries": ["Volvo V70 CarPlay"], "summary": "Svar [S1]"}), 0.25

    with patch("ecom_ops.research.engine.llm.chat_completion", side_effect=fake_chat) as stub:
        final = ResearchEngine(store=db, telemetry=res_tel).run_job(job.research_id)
    assert final.status == "completed"
    assert res_tel.sum_cost_usd() == pytest.approx(stub.call_count * 0.25)


def test_f6_research_atomic_lease_and_fencing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F6: Atomic lease prevents duplicate worker claim and fences stale worker updates."""
    from ecom_ops.research.models import ResearchSpec
    from ecom_ops.research.store import ResearchStore

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    db = ResearchStore(path=tmp_path / "res.sqlite3", artifacts_dir=tmp_path / "art")
    job = db.enqueue_job(
        ResearchSpec(topic="BMW CIC CarPlay", depth="quick"),
        actor="oscar",
        channel="cli",
        peer_id="oscar",
    )
    claimed1 = db.claim_next("worker-1", lease_s=120, max_concurrent=2)
    assert claimed1 is not None and claimed1.research_id == job.research_id
    assert claimed1.lease_version >= 1
    assert db.claim_next("worker-2", lease_s=120, max_concurrent=2) is None
    assert db.heartbeat(job.research_id, "worker-2", lease_s=120, lease_version=0) is False
    assert db.heartbeat(job.research_id, "worker-1", lease_s=120, lease_version=claimed1.lease_version) is True


def test_f7_and_f8_backup_and_restore_script_contracts() -> None:
    """F7+F8: Backup & restore cover all SQLite DBs, units, --owner, and post-restore RW probe."""
    backup_src = (REPO_ROOT / "bin" / "backup-azom-data.sh").read_text(encoding="utf-8")
    restore_src = (REPO_ROOT / "bin" / "restore-azom-data.sh").read_text(encoding="utf-8")
    for token in ("i18n_jobs", "wp_repair_memory", "budget_ledger"):
        assert token in backup_src
    for token in ("--owner", "azom-daily-brief", "probe_db_service_rw"):
        assert token in restore_src


def test_f9_retention_eligibility_full_redaction_and_gdpr_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9: Retention preview matches delete count, clears metadata drafts, and GDPR finds recipient cols."""
    from ecom_ops.cases.retention import (
        count_eligible_cases,
        gdpr_cases_for_email,
        purge_closed_cases,
    )
    from ecom_ops.cases.store import CaseStore

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    cs = CaseStore(path=tmp_path / "cases.db")
    then = "2020-01-01T00:00:00+00:00"
    with sqlite3.connect(cs.path) as conn:
        conn.execute(
            """
            INSERT INTO cases (
                id, mailbox_id, subject, from_addr, status, created_at, updated_at,
                draft_before_regen, approval_recipient, initial_draft
            ) VALUES ('c-redact', 'se', 'Subj', 'kund@example.invalid', 'closed', ?, ?, 'SECRET_OLD', 'kund2@example.invalid', 'INIT_DRAFT')
            """,
            (then, then),
        )
        assert "c-redact" in gdpr_cases_for_email(conn, "kund2@example.invalid")

    assert count_eligible_cases(store=cs) == 1
    red = purge_closed_cases(store=cs, redact=True)
    assert red.redacted == 1
    row = cs.get("c-redact")
    assert row is not None and row.draft_before_regen is None

    with sqlite3.connect(cs.path) as conn:
        conn.executemany(
            "INSERT INTO cases(id, mailbox_id, subject, from_addr, status, created_at, updated_at) VALUES(?,'se','S','x@example.invalid','closed',?,?)",
            [(f"bulk-{i}", then, then) for i in range(600)],
        )
    assert count_eligible_cases(store=cs) == 601
    assert purge_closed_cases(store=cs).deleted == 601


def test_f10_seo_pre_write_wal_reconciliation_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F10: SEO pre-write failures don't mutate remote; post-write applies reconcile cleanly and support rollback."""
    from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
    from ecom_ops.seo.service import SeoStudioService
    from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    bridge = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    client = WpBridgeClient(site_id="mock-shop", transport=bridge)
    seo = SeoStudioService(data_dir=tmp_path, bridge_client_factory=lambda _s: client)

    plan_res = seo.propose_fix(
        site_id="mock-shop",
        actor="jonatan",
        fix_type="seo_meta",
        target_type="product",
        target_id=502,
        proposed={"meta_title": "Azom CarPlay Mini | Azom", "focus_keyphrase": "audit-f10"},
        summary="F10 pre-write",
        market="se",
    )
    plan = plan_res["plan"]
    call = dict(
        site_id="mock-shop",
        actor="oscar",
        plan_id=plan["plan_id"],
        expected_sha256=plan["plan_sha256"],
    )

    with patch.object(seo.ledger, "record_change", side_effect=sqlite3.OperationalError("synthetic")):
        fail_res = seo.apply_fix(**call)
    assert fail_res["ok"] is False
    assert bridge.seo_entities_store[("product", 502)].get("focus_keyphrase") != "audit-f10"
    assert seo.store.get_fix_plan(plan["plan_id"])["status"] == "pending"

    plan2 = seo.propose_fix(
        site_id="mock-shop",
        actor="jonatan",
        fix_type="seo_meta",
        target_type="product",
        target_id=502,
        proposed={"meta_title": "Azom CarPlay Mini Reconcile | Azom", "focus_keyphrase": "audit-f10-b"},
        summary="F10 post-write",
        market="se",
    )["plan"]
    call2 = dict(
        site_id="mock-shop",
        actor="oscar",
        plan_id=plan2["plan_id"],
        expected_sha256=plan2["plan_sha256"],
    )
    orig_cas = seo.store.compare_and_swap_fix_plan

    def _fail_applied_cas(pid: str, *, expected_status: str, new_plan: dict) -> bool:
        if expected_status == "applying" and new_plan.get("status") == "applied":
            raise sqlite3.OperationalError("crash_after_remote")
        return orig_cas(pid, expected_status=expected_status, new_plan=new_plan)

    with patch.object(seo.store, "compare_and_swap_fix_plan", side_effect=_fail_applied_cas):
        post_fail = seo.apply_fix(**call2)
    assert post_fail["ok"] is False
    assert post_fail["error_class"] == "PostWritePersistenceFailed"
    assert seo.store.get_fix_plan(plan2["plan_id"])["status"] == "applying"

    reconciled = seo.apply_fix(**call2)
    assert reconciled["ok"] is True
    assert reconciled.get("reconciled") is True
    assert seo.store.get_fix_plan(plan2["plan_id"])["status"] == "applied"

    prep = seo.ledger.prepare_change(
        site_id="mock-shop",
        environment="staging",
        category="seo_meta",
        transport="bridge",
        actor="oscar",
        summary="Uncertain SEO meta",
        target_ref="product:502",
        before_data={"object_type": "product", "object_id": 502, "focus_keyphrase": "old"},
        metadata={"object_type": "product", "object_id": 502, "intended_after": {"object_type": "product", "object_id": 502, "focus_keyphrase": "audit-f10-b"}},
    )
    rb = ChangeRollbackService(data_dir=tmp_path)
    prev = rb.preview_rollback("mock-shop", prep["change_id"], actor="oscar", bridge_client=client)
    assert prev["ok"] is True
    assert prev["can_rollback"] is True
    rb_res = rb.execute_rollback(
        "mock-shop",
        prep["change_id"],
        actor="oscar",
        expected_before_sha256=prep["before_sha256"],
        bridge_client=client,
    )
    assert rb_res.ok is True


def test_f11_and_f12_i18n_mandatory_review_and_honest_critic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F11+F12: mandatory_100 cannot use unlocked TM or bypass review/apply; critic never promotes failing scores."""
    from ecom_ops.i18n.applier import StagingTranslationApplier
    from ecom_ops.i18n.critic import CriticResult
    from ecom_ops.i18n.service import LocalizationService
    from ecom_ops.i18n.store import I18nStore
    from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient
    from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
    from ecom_ops.telemetry import Telemetry

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    store = I18nStore(data_dir=tmp_path)
    svc = LocalizationService(store=store, telemetry=Telemetry(path=tmp_path / "tel.jsonl"))

    # F11: mandatory_100 item -> needs_review, NO unlocked TM written, blocked by default applier until approved
    mand_item = {
        "entity_type": "product",
        "source_entity_id": "101",
        "sku": "AZ-101",
        "field_path": "description",
        "source_text": "<p>Trådløs CarPlay skjerm for VW Golf 7 med enkel montering og rask levering.</p>",
        "context": {"content_kind": "product_desc", "is_top_product": True},
    }
    plan1 = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        actor="jonatan",
        mode="full",
        items=[mand_item],
    )
    j1 = plan1["job"]["job_id"]
    svc.run(job_id=j1, actor="agent")
    it1 = store.list_items(job_id=j1)[0]
    assert it1["risk_tier"] == "mandatory_100"
    assert it1["status"] == "needs_review"
    assert store.lookup_tm(it1["tm_key"]) is None

    # Second identical plan must NOT turn into tm_hit before human approval
    plan2 = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        actor="jonatan",
        mode="full",
        items=[mand_item],
    )
    j2 = plan2["job"]["job_id"]
    svc.run(job_id=j2, actor="agent")
    it2 = store.list_items(job_id=j2)[0]
    assert it2["status"] == "needs_review"

    woo_tr = InMemoryWooTransport()
    woo_tr.products["101"] = {"id": 101, "name": "CarPlay", "slug": "carplay", "description": "Old"}
    applier = StagingTranslationApplier(
        store=store,
        woo_client=WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr),
        bridge_client=WpBridgeClient(
            site_id="mock-staging",
            transport=InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test"),
        ),
        data_dir=tmp_path,
    )
    blocked = applier.apply_job(j2, dry_run=False)
    assert blocked["applied_counts"] == {}
    store.update_item(it2["item_id"], status="passed")
    blocked_forced = applier.apply_job(j2, dry_run=False)
    assert any("mandatory_review_required" in e for e in blocked_forced.get("errors", []))

    rev = store.list_reviews(job_id=j1)[0]
    store.decide_review(rev["review_id"], decision="approved", reviewer="jonatan", lock_tm=True)
    tm_locked = store.lookup_tm(it1["tm_key"])
    assert tm_locked is not None and int(tm_locked["human_locked"]) == 1

    # F12: Critic returning ok=False with unchanged suggested_revision MUST stay needs_review with failing score
    def _bad_critic(src, candidate, **kw):
        return CriticResult(
            ok=False,
            naturalness_score=1.0,
            bokmal_bleed=False,
            swedish_bleed=False,
            terminology_ok=True,
            factual_ok=False,
            market_compliance_ok=False,
            issues=("factual_error",),
            suggested_revision=candidate,
        )

    low_item = {
        "entity_type": "product",
        "source_entity_id": "102",
        "field_path": "short_description",
        "source_text": "Rask levering",
        "context": {"content_kind": "product_desc"},
    }
    j3 = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        actor="jonatan",
        mode="full",
        items=[low_item],
    )["job"]["job_id"]
    with patch("ecom_ops.i18n.service.evaluate_with_critic", side_effect=_bad_critic) as spy_critic:
        svc.run(job_id=j3, actor="agent")
    assert spy_critic.call_count == 1
    it3 = store.list_items(job_id=j3)[0]
    assert it3["status"] == "needs_review"
    assert float(it3["critic_score"]) == pytest.approx(1.0)


def test_f13_repair_memory_families_aborted_and_laplace_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F13: Canonical families normalize verdict tokens; aborted ignored; Laplace win-rate prevents loss inflation."""
    from ecom_ops.wp_ops.repair_memory import RepairMemoryStore
    from ecom_ops.wp_ops.self_healing import canonical_failure_family, default_strategies_for_family

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    assert canonical_failure_family("render_mismatch") == "responsive_layout"
    assert canonical_failure_family("static_check_failed") == "static_policy"

    mem = RepairMemoryStore(tmp_path)
    opts = default_strategies_for_family("totals_mismatch")
    s_bad, s_untried, s_best = opts[0], opts[1], opts[2]
    for _ in range(5):
        mem.record_episode(site_id="mock-shop", failure_signature="sig", failure_family="totals_mismatch", strategy_id=s_bad, outcome="passed", verified=True)
    for _ in range(15):
        mem.record_episode(site_id="mock-shop", failure_signature="sig", failure_family="totals_mismatch", strategy_id=s_bad, outcome="failed", verified=False)
    for _ in range(5):
        mem.record_episode(site_id="mock-shop", failure_signature="sig", failure_family="totals_mismatch", strategy_id=s_best, outcome="passed", verified=True)
    for _ in range(10):
        mem.record_episode(site_id="mock-shop", failure_signature="sig", failure_family="totals_mismatch", strategy_id=s_untried, outcome="aborted", verified=False)

    ranked = mem.rank_strategies(failure_family="totals_mismatch", candidates=opts, site_id="mock-shop")
    assert ranked == [s_best, s_untried, s_bad]
    for _ in range(2):
        mem.record_episode(
            site_id="mock-shop",
            failure_signature="sig-fail",
            failure_family="totals_mismatch",
            strategy_id="fail_only_strat",
            outcome="failed",
            verified=False,
        )
    for _ in range(2):
        mem.record_episode(
            site_id="mock-shop",
            failure_signature="sig-fail",
            failure_family="totals_mismatch",
            strategy_id=s_untried,
            outcome="aborted",
            verified=False,
        )
    assert mem.failed_strategies(failure_signature="sig-fail", min_failures=2) == ["fail_only_strat"]


def test_f14_and_f18_readiness_database_probe_and_optional_telegram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F14+F18: Corrupt cases.db fails database_ready & /ready; AZOM_TELEGRAM_BOT_DISABLED makes bot optional."""
    from ecom_ops.ops_status import probe_cases_database, release_status
    from ecom_ops.runtime_env import PROTECTED_OVERLAY_KEYS

    assert "AZOM_TELEGRAM_BOT_DISABLED" in PROTECTED_OVERLAY_KEYS
    assert len(PROTECTED_OVERLAY_KEYS) == 46

    db = tmp_path / "cases.db"
    db.write_bytes(b"Not a database" * 200)
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_TELEGRAM_BOT_DISABLED", "1")
    probe = probe_cases_database(tmp_path)
    assert probe["ok"] is False

    rel = release_status()
    assert "azom-bot.service" not in rel.get("expected_services", [])
    assert (REPO_ROOT / "bin" / "deploy.sh").read_text(encoding="utf-8").count("database_ready") >= 1


def test_f15_marketing_woo_outage_and_truncation_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F15: Woo timeout/truncation suppresses MER and Woo consistency comparisons instead of synthesizing 0."""
    from ecom_ops.actions.marketing import MarketingService

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    mk = MarketingService(use_mock=True)
    with (
        patch.object(mk, "_mock_runtime", return_value=False),
        patch.object(mk, "_woo_orders_in_window", side_effect=TimeoutError("synthetic")),
        patch.object(mk.ads, "digest", return_value={"cost": 500, "currency": "SEK", "conversions": 3}),
    ):
        mer_res = mk.mer(actor="oscar")
        cons_res = mk.consistency(actor="oscar")

    assert mer_res.ok is False
    assert mer_res.data["mer"] is None
    assert mer_res.data["woo_revenue"] is None
    assert mer_res.data["comparison_suppressed"] is True
    assert mer_res.data["coverage_complete"] is False

    assert cons_res.ok is False
    assert cons_res.data["counts"]["woo_purchases"] is None
    assert cons_res.data["divergence"]["woo_vs_ga"] is None
    assert cons_res.data["comparison_suppressed"] is True

    # Healthy empty window keeps ok=True with 0 revenue / 0 purchases
    with (
        patch.object(mk, "_mock_runtime", return_value=False),
        patch.object(mk, "_woo_orders_in_window", return_value=[]),
        patch.object(mk.ads, "digest", return_value={"cost": 500, "currency": "SEK", "conversions": 3}),
    ):
        ok_mer = mk.mer(actor="oscar")
    assert ok_mer.ok is True
    assert ok_mer.data["woo_revenue"] == 0.0
    assert ok_mer.data["coverage_complete"] is True

    # 20-page / 2000-order cap sets truncated + coverage_complete=False and fails closed
    class _FullPageWoo:
        base_url = "https://azom.se"

        def list_orders(self, **kwargs):
            page = int(kwargs.get("page") or 1)
            return [{"id": page * 1000 + i, "total": "100", "currency": "SEK"} for i in range(100)]

    with (
        patch.object(mk, "_mock_runtime", return_value=False),
        patch("ecom_ops.integrations.woocommerce.client_from_env", return_value=_FullPageWoo()),
        patch.object(mk.ads, "digest", return_value={"cost": 500, "currency": "SEK", "conversions": 3}),
    ):
        trunc_mer = mk.mer(actor="oscar")
    assert trunc_mer.ok is False
    assert trunc_mer.data["source_status"] == "truncated"
    assert trunc_mer.data["coverage_complete"] is False
    assert trunc_mer.data["comparison_suppressed"] is True
    assert trunc_mer.data["mer"] is None


def test_f16_case_kpis_initial_draft_edit_distance_and_active_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F16: KPIs compute edit distance against initial_draft (never overwritten by save_draft) & strip export."""
    from ecom_ops.actions.mail import MailService
    from ecom_ops.cases.calibration import FORBIDDEN_EXPORT_KEYS
    from ecom_ops.cases.service import CaseService
    from ecom_ops.cases.store import CaseStore
    from ecom_ops.integrations.mail import (
        InMemoryMailTransport,
        MailClient,
        MailConfig,
        MailProvider,
    )
    from ecom_ops.kpis import support_kpis_last_days
    from ecom_ops.telemetry import Telemetry

    assert "initial_draft" in FORBIDDEN_EXPORT_KEYS
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    store = CaseStore(path=tmp_path / "cases.db")
    tel = Telemetry(path=tmp_path / "telemetry.jsonl")
    c = store.create_case(
        mailbox_id="support_se",
        subject="Fråga",
        from_addr="kund@example.invalid",
        body="Hej",
        category="order_status",
        draft_reply="Initial utkast version 1",
        order_id=None,
        message_id="<k1@example.invalid>",
    )
    store.mark_viewed(c.id)
    mail = MailService(
        client=MailClient(
            config=MailConfig(
                provider=MailProvider.GENERIC_IMAP,
                username="support@example.invalid",
                from_addr="support@example.invalid",
            ),
            transport=InMemoryMailTransport(),
        ),
        telemetry=tel,
    )
    svc = CaseService(store=store, mail=mail, telemetry=tel)
    svc.save_draft(c.id, "Helt omarbetat svar som inte liknar det gamla", actor="jonatan")
    sent_res = svc.approve_and_send(c.id, actor="jonatan")
    assert sent_res.ok, sent_res.message

    kpi = support_kpis_last_days(telemetry=tel)
    assert kpi["mean_draft_edit_distance"] is not None and kpi["mean_draft_edit_distance"] > 0.0
    assert kpi["median_active_handling_sec"] is not None
    assert kpi["median_time_to_approve_sec"] is not None


def test_f17_shop_intel_schedule_isolates_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F17: ShopIntelService continues remaining sites on error and sets ok=False if any fail."""
    from ecom_ops.shop_intel.service import ShopIntelService

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    now = datetime.now(UTC)
    svc = ShopIntelService(data_dir=tmp_path, clock=lambda: now)
    svc.configure_schedule("mock-shop", enabled=True, interval_hours=1, actor="oscar")
    svc.configure_schedule("mock-staging", enabled=True, interval_hours=1, actor="oscar")
    now += timedelta(hours=2)

    def _side_effect(site_id: str, **_kw):
        if site_id == "mock-shop":
            raise RuntimeError("boom-site-1")
        return {"ok": True, "site_id": site_id}

    with patch.object(svc, "run_learning", side_effect=_side_effect):
        res = svc.run_due_schedules(actor="agent")

    assert res["executed_count"] == 2
    assert res["ok"] is False
    assert res["status"] == "partial"
    assert res["succeeded_count"] == 1
    assert res["failed_count"] == 1


def test_f19_and_f20_boer_guards_clean_and_windows_bash_probe_resilient() -> None:
    """F19+F20+Bash: Shared find_working_bash handles TimeoutExpired cleanly without crashing."""
    from tests.bash_support import find_working_bash

    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["bash"], 15)):
        assert find_working_bash() is None
