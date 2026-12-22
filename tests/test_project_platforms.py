"""Offline project signals against the actual stores and synthetic records."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.messenger_queue import MessengerJobQueue
from ecom_ops.i18n.store import I18nStore
from ecom_ops.orchestration import platforms
from ecom_ops.orchestration.capabilities import Context
from ecom_ops.orchestration.protocol import clean_evidence
from ecom_ops.orchestration.service import MissionError, MissionService
from ecom_ops.rbac import Permission
from ecom_ops.seo.store import SeoStudioStore
from ecom_ops.wp_ops.change_ledger import ChangeLedger

SENSITIVE = "do-not-export@example.invalid"
CAPS = {cap.key: cap for cap in platforms.CAPABILITIES}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A project reader attempted egress")

    monkeypatch.setattr("requests.sessions.Session.send", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    return Context(tmp_path / "sources", "oscar", "mock-shop", "mock")


def read(ctx, key, level):
    evidence = CAPS[key].read(ctx)
    assert evidence.level == level
    assert clean_evidence(evidence.summary) == evidence.summary
    assert SENSITIVE not in evidence.summary
    assert "mock-shop" not in evidence.summary
    return evidence.summary


def save(ctx, name, data):
    ctx.base.mkdir(exist_ok=True)
    (ctx.base / name).write_text(json.dumps(data), encoding="utf-8")


def sql(ctx, name, query, args=()):
    with closing(sqlite3.connect(ctx.base / name)) as db, db:
        db.execute(query, args)


@pytest.mark.parametrize("key", CAPS)
def test_missing_source_is_not_created_or_presented_as_success(ctx, key):
    expected = (
        Permission.WP_OPS_READ
        if key in {"localization", "development", "seo"}
        else Permission.ADMIN
    )
    assert CAPS[key].permissions == (expected,)
    read(ctx, key, "unknown")
    assert not ctx.base.exists()


def test_seo_latest_score_per_site_and_scope(ctx):
    store = SeoStudioStore(ctx.base)
    for index, (site, scope, score) in enumerate(
        (
            ("mock-shop", "technical", 12),
            ("mock-shop", "technical", 87),
            ("mock-shop", "media", 77),
            ("other", "technical", 32),
        )
    ):
        store.save_audit(
            {
                "audit_id": str(index),
                "site_id": site,
                "market": "se",
                "scope": scope,
                "score": score,
                "grade": "C",
                "created_at": f"2026-02-0{index + 1}",
                "payload": SENSITIVE,
            }
        )
    assert "lägsta poäng 77" in read(ctx, "seo", "info")
    assert "lägsta poäng 32" in read(replace(ctx, site_id=None), "seo", "warning")
    read(replace(ctx, site_id="unused"), "seo", "unknown")
    sql(ctx, "seo_studio.sqlite3", "UPDATE seo_audits SET score=101")
    with pytest.raises(ValueError):
        CAPS["seo"].read(ctx)


def test_localization_aggregates_current_items_across_source_and_target(ctx):
    store = I18nStore(data_dir=ctx.base)
    for source, target, status in (
        ("mock-shop", "mock-stage", "needs_review"),
        ("second", "mock-shop", "failed"),
        ("second", "other", "outcome_unknown"),
    ):
        job = store.create_job(source_site_id=source, target_site_id=target)
        store.add_items(
            job["job_id"],
            [
                {
                    "entity_type": "product",
                    "source_entity_id": "123",
                    "field_path": "name",
                    "source_text": SENSITIVE,
                    "status": status,
                }
            ],
        )
    text = read(ctx, "localization", "warning")
    assert "Lokaliseringsjobb 2" in text
    assert "att granska 1" in text and "misslyckade 1" in text
    assert "okänt utfall 1" in read(replace(ctx, site_id=None), "localization", "critical")
    sql(ctx, "i18n_jobs.sqlite3", "UPDATE i18n_items SET status='approved'")
    read(ctx, "localization", "info")


def test_review_plans_preserve_staging_ttl_without_updating_snapshot(ctx):
    now = datetime.now(UTC)
    future = (now + timedelta(days=1)).isoformat()
    past = (now - timedelta(hours=2)).isoformat()
    save(
        ctx,
        "wp_review_plans.json",
        {
            "plans": [
                {
                    "site_id": "mock-shop",
                    "status": "tests_failed",
                    "summary": SENSITIVE,
                    "expires_at": future,
                },
                {"site_id": "mock-shop", "status": "tests_failed", "expires_at": past},
                {
                    "site_id": "mock-shop",
                    "status": "staging_deployed",
                    "expires_at": past,
                    "staging_deploy": {"deployed_at": past},
                },
                {"site_id": "other", "status": "deploy_verification_failed", "expires_at": past},
            ]
        },
    )
    source = ctx.base / "wp_review_plans.json"
    initial = source.read_bytes()
    text = read(ctx, "development", "warning")
    assert "WordPress-planer 2" in text and "testmiljön 1" in text
    assert "driftsättning 1" in read(replace(ctx, site_id=None), "development", "critical")
    assert source.read_bytes() == initial
    assert list(ctx.base.iterdir()) == [source]


def test_runtime_ring_reads_history_without_details(ctx):
    now = datetime.now(UTC)
    ctx.base.mkdir()
    content = "\n".join(
        json.dumps(
            {
                "ts": (now - timedelta(hours=hours)).isoformat(),
                "status_code": code,
                "detail": SENSITIVE,
            }
        )
        for hours, code in [(1, 503), (2, None), (36, 500)]
    )
    (ctx.base / "runtime_errors.jsonl").write_text(content, encoding="utf-8")
    assert "dygnet 2, varav serverfel 1" in read(ctx, "runtime", "warning")


def test_models_cooldown_does_not_probe_or_disclose_identifiers(ctx):
    now = time.time()
    save(
        ctx,
        "model_router_health.json",
        {
            "entries": {
                "slot:" + SENSITIVE: {"state": "open_auth", "cooldown_until": now + 300},
                "slot:other": {"state": "open", "cooldown_until": now - 30},
                "route:closed": {"recent_failures": [now - 100]},
            }
        },
    )
    text = read(ctx, "models", "warning")
    assert "inloggningsfel 1" in text and "nytt test 1" in text
    assert {p.name for p in ctx.base.iterdir()} == {"model_router_health.json"}


def test_channels_distinguishes_ambiguous_delivery_from_pending_work(ctx):
    TelegramJobStore(ctx.base / "telegram_jobs.sqlite3")
    read(ctx, "channels", "unknown")
    sql(
        ctx,
        "telegram_jobs.sqlite3",
        """INSERT INTO bot_jobs
        (job_id,conversation_id,chat_id,kind,payload_json,state,sequence,created_at,updated_at)
        VALUES ('test','chat','123','message',?,'needs_reconciliation',1,1,1)""",
        (SENSITIVE,),
    )
    MessengerJobQueue(ctx.base / "messenger_jobs.sqlite3")
    sql(
        ctx,
        "messenger_jobs.sqlite3",
        """INSERT INTO messenger_jobs
        (mid,peer_id,text,status,phase,created_at,updated_at)
        VALUES ('mid1','p1',?,'failed','replying',1,1),('mid2','p2',?,'pending','queued',1,1)""",
        (SENSITIVE, SENSITIVE),
    )
    text = read(ctx, "channels", "critical")
    assert "väntande jobb 1" in text and "kräver avstämning 2" in text


def test_safety_reports_unresolved_changes_and_only_unexpired_proposals(ctx):
    ChangeLedger(ctx.base)
    sql(
        ctx,
        "wp_change_ledger.sqlite3",
        """INSERT INTO wp_changes
        (change_id,site_id,environment,category,transport,actor,summary,target_ref,
         before_sha256,after_sha256,status,created_at)
        VALUES ('id','mock-shop','staging','test','test','oscar',?,?,'a','b','prepared','now')""",
        (SENSITIVE, SENSITIVE),
    )
    for name in ("telegram_jobs.sqlite3", "messenger_proposals.sqlite3"):
        TelegramJobStore(ctx.base / name)
        sql(
            ctx,
            name,
            """INSERT INTO bot_proposals
            (proposal_id,chat_id,kind,payload_json,site_id,state,created_at,expires_at)
            VALUES ('one','abc','test',?,'mock-shop','open',1,?),
                   ('two','abc','test',?,'mock-shop','open',1,1),
                   ('three','abc','test',?,'other','open',1,?)""",
            (SENSITIVE, time.time() + 900, SENSITIVE, SENSITIVE, time.time() + 900),
        )
    text = read(ctx, "safety", "critical")
    assert "återställningar 1" in text and "Öppna förslag 2" in text
    assert "Öppna förslag 4" in read(replace(ctx, site_id=None), "safety", "critical")
    assert "Öppna förslag 2" in read(replace(ctx, site_id="other"), "safety", "info")


@pytest.mark.parametrize(
    ("key", "source"),
    [
        ("development", "wp_review_plans.json"),
        ("models", "model_router_health.json"),
        ("runtime", "runtime_errors.jsonl"),
        ("seo", "seo_studio.sqlite3"),
        ("channels", "messenger_jobs.sqlite3"),
        ("localization", "i18n_jobs.sqlite3"),
        ("safety", "wp_change_ledger.sqlite3"),
    ],
)
def test_unreadable_source_fails_closed(ctx, key, source):
    ctx.base.mkdir()
    (ctx.base / source).write_text(SENSITIVE, encoding="utf-8")
    with pytest.raises((ValueError, sqlite3.Error)) as err:
        CAPS[key].read(ctx)
    assert SENSITIVE not in str(err.value)


def test_aggregate_read_preserves_quiet_source_and_sees_committed_wal(ctx):
    source = ctx.base / "seo_studio.sqlite3"
    SeoStudioStore(ctx.base)
    before = {p.name: p.stat().st_mtime_ns for p in ctx.base.iterdir()}
    read(ctx, "seo", "unknown")
    assert before == {p.name: p.stat().st_mtime_ns for p in ctx.base.iterdir()}
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            """INSERT INTO seo_audits VALUES
               ('audit','mock-shop','se','media',88,'B',?,'2026-02-02')""",
            (SENSITIVE,),
        )
        db.commit()
        db.execute("UPDATE seo_audits SET score=20")
        assert "lägsta poäng 88" in read(ctx, "seo", "info")
        db.commit()
        assert "lägsta poäng 20" in read(ctx, "seo", "warning")


@pytest.mark.parametrize("key", ["channels", "runtime", "models", "safety"])
def test_administrator_aggregates_are_not_available_to_readers(ctx, key):
    for actor in ("jonatan", "agent"):
        with pytest.raises(MissionError):
            MissionService.plan(project=True, groups=[key], actor=actor)
    assert MissionService.plan(project=True, groups=[key], actor="oscar")["groups"] == [key]


def test_independent_platform_tasks_report_partial_if_a_ledger_is_corrupt(ctx):
    save(
        ctx,
        "model_router_health.json",
        {"entries": {"route:synthetic": {"state": "open", "cooldown_until": "invalid"}}},
    )
    save(
        ctx,
        "runtime_errors.jsonl",
        {"ts": datetime.now(UTC).isoformat(), "status_code": 500, "detail": SENSITIVE},
    )
    service = MissionService(ctx.base, background=False)
    mission = service.start(actor="oscar", project=True, groups=["runtime", "models"])
    result = service.wait(mission["id"], actor="oscar", timeout=10)
    assert result["status"] == "partial"
    tasks = {item["id"]: item for item in result["tasks"]}
    assert tasks["runtime"]["level"] == "warning"
    assert tasks["models"]["status"] == "failed"
    assert SENSITIVE not in json.dumps(result)


def test_project_team_shares_only_aggregated_findings_and_no_raw_runtime_records(ctx):
    save(
        ctx,
        "model_router_health.json",
        {
            "entries": {
                "route:" + SENSITIVE: {"state": "open_auth", "cooldown_until": time.time() + 900}
            }
        },
    )
    save(
        ctx,
        "runtime_errors.jsonl",
        {"ts": datetime.now(UTC).isoformat(), "status_code": 500, "detail": SENSITIVE},
    )
    save(
        ctx,
        "wp_review_plans.json",
        {
            "plans": [
                {
                    "site_id": "mock-shop",
                    "status": "deploy_verification_failed",
                    "summary": SENSITIVE,
                }
            ]
        },
    )
    service = MissionService(ctx.base, background=False)
    mission = service.start(
        actor="oscar",
        project=True,
        groups=list(CAPS),
        team=True,
        goal="Granska risker inför driftsättning",
    )
    result = service.wait(mission["id"], actor="oscar", timeout=10)
    assert result["status"] == "completed", result["summary"]
    tasks = {item["id"]: item for item in result["tasks"]}
    assert set(tasks["answer-1"]["evidence"]) == set(CAPS)
    assert "driftsättning 1" in result["analysis"]
    assert SENSITIVE not in json.dumps(result)
    with service.store.connect() as db:
        assert SENSITIVE not in json.dumps(service.store.load(db, mission["id"]))
