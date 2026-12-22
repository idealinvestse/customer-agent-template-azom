"""Local-only fixtures exercise the production ledger shapes and disclosure boundary."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ecom_ops.cases.store import CaseStore
from ecom_ops.marketing.suggest_store import MarketingSuggestStore
from ecom_ops.orchestration import operations as ops
from ecom_ops.orchestration.capabilities import Context
from ecom_ops.orchestration.protocol import clean_evidence
from ecom_ops.rbac import Permission
from ecom_ops.research.models import ResearchSpec
from ecom_ops.research.store import ResearchStore
from ecom_ops.shop_intel.models import IntelRun
from ecom_ops.shop_intel.store import ShopIntelStore

PRIVATE = "private-user@example.invalid"


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    return Context(tmp_path, "jonatan", None, "mock")


def _safe(result):
    assert PRIVATE not in result.summary
    assert clean_evidence(result.summary) == result.summary
    return result.summary


def test_permissions_and_missing_data_without_initialization(ctx):
    assert {cap.key: cap.permissions for cap in ops.CAPABILITIES} == {
        "support": (Permission.CASE_REPLY,),
        "orders": (Permission.CASE_REPLY,),
        "mail": (Permission.MAIL_READ,),
        "catalog": (Permission.WP_OPS_READ,),
        "marketing": (Permission.MARKETING_READ,),
        "research": (Permission.WEB_SEARCH, Permission.RESEARCH_RUN),
    }
    before = set(ctx.base.iterdir())
    for capability in ops.CAPABILITIES:
        with pytest.raises(FileNotFoundError):
            capability.read(ctx)
    assert set(ctx.base.iterdir()) == before


def test_order_and_support_count_only_active_work_without_customer_content(ctx):
    cases = CaseStore(path=ctx.base / "cases.db")
    assert ops.read_support(ctx).level == "ok"
    assert ops.read_orders(ctx).level == "ok"
    for status, category, order, draft in [
        ("open", "shipping", None, " "),
        ("escalated", "order_status", "392313", PRIVATE),
        ("closed", "order_status", None, None),
        ("replied", "shipping", None, None),
        ("sending", "shipping", None, PRIVATE),
        ("open", "return", None, PRIVATE),
    ]:
        cases.create_case(
            mailbox_id="inbox",
            subject=PRIVATE,
            from_addr=PRIVATE,
            body=PRIVATE,
            category=category,
            draft_reply=draft,
            order_id=order,
            message_id=None,
            status=status,
        )
    with closing(sqlite3.connect(cases.path)) as db:
        db.execute("""UPDATE cases SET latest_inbound_at=datetime('now','-2 days')
                      WHERE category='shipping'""")
        db.commit()
    before = cases.path.read_bytes()
    support = ops.read_support(ctx)
    orders = ops.read_orders(ctx)
    assert support.level == orders.level == "warning"
    assert "Aktiva ärenden 3" in _safe(support) and "utan svarsutkast 1" in support.summary
    assert "leveransen" in support.summary
    assert "leveransärenden 2" in _safe(orders)
    assert "utan orderreferens 1" in orders.summary and "minst ett dygn 1" in orders.summary
    assert "392313" not in repr((orders, support))
    assert cases.path.read_bytes() == before


@pytest.mark.parametrize(
    ("changes", "age", "expected"),
    [
        ({}, 0, "ok"),
        ({"partial": True}, 0, "warning"),
        ({"errors": 2}, 0, "warning"),
        ({"ok": False}, 0, "warning"),
        ({}, 120, "warning"),
    ],
)
def test_mail_checks_freshness_and_partial_failures(ctx, monkeypatch, changes, age, expected):
    monkeypatch.setenv("AZOM_POLL_STALE_SEC", "60")
    marker = dict(
        polled_at=(datetime.now(UTC) - timedelta(seconds=age)).isoformat(),
        ok=True,
        errors=0,
        created=14,
        failures=[PRIVATE],
        detail=PRIVATE,
    )
    path = ctx.base / "last_case_poll.json"
    path.write_text(json.dumps(marker | changes), encoding="utf-8")
    result = ops.read_mail(ctx)
    assert result.level == expected and "Nya ärenden 14" in _safe(result)


@pytest.mark.parametrize(
    "changes",
    [
        {"ok": "true"},
        {"errors": -1},
        {"created": True},
        {"created": PRIVATE},
        {"polled_at": PRIVATE},
        {"polled_at": "2999-10-10T00:00:00+00:00"},
    ],
)
def test_bad_poll_data_is_rejected_without_disclosure(ctx, changes):
    marker = dict(polled_at=datetime.now(UTC).isoformat(), ok=True, errors=0, created=2)
    (ctx.base / "last_case_poll.json").write_text(json.dumps(marker | changes), encoding="utf-8")
    with pytest.raises(ValueError) as err:
        ops.read_mail(ctx)
    assert PRIVATE not in str(err.value)


def _catalog(store, number, *, site="mock-shop", provenance="mock", size=5, prices=1, skip=False):
    catalog = dict(
        product_count=size,
        pricing={"zero_price_count": prices},
        stock_health={"outofstock": 1},
        catalog_gaps={"missing_description": 2},
        categories=[{"name": PRIVATE}],
    )
    store.save_run(
        IntelRun(
            run_id=f"si-{number:012x}",
            site_id=site,
            mode="full",
            provenance=provenance,
            actor="agent",
            domains_collected=["catalog_pricing"],
            status="completed",
            security_score=100,
            findings_count=0,
            diffs_count=0,
            cost_usd=0.0,
            duration_ms=4,
            dossier={} if skip else {"catalog_pricing": catalog},
            created_at=(datetime.now(UTC) - timedelta(days=10 - number)).isoformat(),
        )
    )


def test_latest_catalog_by_scope_and_provenance_no_double_count(ctx):
    store = ShopIntelStore(ctx.base)
    assert ops.read_catalog(ctx).level == "unknown"
    _catalog(store, 1, size=103)
    _catalog(store, 2, size=17, prices=2)
    _catalog(store, 3, provenance="live", size=188)
    _catalog(store, 4, site="mock-staging", size=10)
    _catalog(store, 5, skip=True)
    total = ops.read_catalog(ctx)
    assert total.level == "warning" and "produktposter 27" in _safe(total)
    assert "utan beskrivning 4" in total.summary and "dygn gammalt" in total.summary
    assert "produktposter 17" in _safe(ops.read_catalog(replace(ctx, site_id="mock-shop")))
    assert "produktposter 188" in _safe(ops.read_catalog(replace(ctx, mode="live")))
    assert ops.read_catalog(replace(ctx, site_id="unknown-shop")).level == "unknown"


@pytest.mark.parametrize("value", [-1, True, "4", 12, 0.5])
def test_catalog_does_not_promote_invalid_counts(ctx, value):
    _catalog(ShopIntelStore(ctx.base), 1, prices=value)
    with pytest.raises(ValueError):
        ops.read_catalog(ctx)


def test_marketing_queue_never_calls_approval_or_exposes_payloads(ctx):
    path = ctx.base / "marketing_suggests.jsonl"
    store = MarketingSuggestStore(path)
    for status in ("open", "approved", "denied", "failed", "applied", "open"):
        item = store.add(
            kind="negative", title=PRIVATE, reason=PRIVATE, payload={"private": PRIVATE}
        )
        if status != "open":
            store.set_status(item.id, status, actor="oscar")
    before = path.read_bytes()
    result = ops.read_marketing(ctx)
    assert result.level == "warning" and "Öppna förslag 2" in _safe(result)
    assert "misslyckade 1" in result.summary
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "payload",
    [
        b'{"id":"a","status":"unknown"}',
        b'{"id":"a","status":"open"}\n{"id":"a","status":"failed"}',
        b'{"id":"a","status":"open"}\n{',
        b"[true]",
        b"\x81",
    ],
)
def test_corrupt_marketing_queue_never_returns_partial_totals(ctx, payload):
    (ctx.base / "marketing_suggests.jsonl").write_bytes(payload)
    with pytest.raises(ValueError):
        ops.read_marketing(ctx)


def test_research_respects_actor_and_target_permissions_even_for_legacy_refs(ctx):
    store = ResearchStore(path=ctx.base / "research_jobs.sqlite3")
    for actor, status, evidence, reference in [
        ("jonatan", "completed", "grounded", None),
        ("jonatan", "completed", "mock", None),
        ("jonatan", "partial", "insufficient", None),
        ("jonatan", "queued", None, None),
        ("jonatan", "failed", None, None),
        ("jonatan", "failed", None, "wp_site:mock-shop"),
        ("oscar", "failed", None, None),
    ]:
        job = store.enqueue_job(ResearchSpec(topic="Projektets testämne"), actor=actor)
        spec = json.dumps({"target_ref": reference, "topic": PRIVATE})
        with closing(sqlite3.connect(store.path)) as db:
            db.execute(
                "UPDATE research_jobs SET status=?, evidence_status=?, spec_json=?, error_message=? WHERE id=?",
                (status, evidence, spec, PRIVATE, job.research_id),
            )
            db.commit()
    result = ops.read_research(ctx)
    assert result.level == "warning"
    assert "Pågående 1" in _safe(result)
    assert "med källstöd 1" in result.summary and "simulerade 1" in result.summary
    assert "med begränsat underlag 1" in result.summary and "misslyckade 1" in result.summary
    assert "med källstöd 0" in _safe(ops.read_research(replace(ctx, actor="oscar")))


@pytest.mark.parametrize(
    ("filename", "reader"),
    [
        ("cases.db", ops.read_orders),
        ("cases.db", ops.read_support),
        ("last_case_poll.json", ops.read_mail),
        ("marketing_suggests.jsonl", ops.read_marketing),
        ("research_jobs.sqlite3", ops.read_research),
        ("shop_intel.sqlite3", ops.read_catalog),
    ],
)
def test_corruption_and_links_cannot_be_interpreted_as_empty_queues(ctx, filename, reader):
    path = ctx.base / filename
    path.write_bytes(b"not-a-ledger")
    with pytest.raises((ValueError, sqlite3.Error)):
        reader(ctx)
    assert path.read_bytes() == b"not-a-ledger"
    path.unlink()
    target = ctx.base / "other"
    target.write_bytes(b"")
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("This OS lacks symlink privileges")
    with pytest.raises(ValueError):
        reader(ctx)


def test_all_six_business_sources_produce_evidence_without_private_text(ctx):
    """Check what actually reaches a saved team report, not only individual adapters."""
    from ecom_ops.orchestration import MissionService

    CaseStore(path=ctx.base / "cases.db").create_case(
        mailbox_id="inbox",
        subject=PRIVATE,
        from_addr=PRIVATE,
        body=PRIVATE,
        category="shipping",
        draft_reply=None,
        order_id="483907",
        message_id=None,
    )
    marker = dict(
        polled_at=datetime.now(UTC).isoformat(), ok=True, errors=0, created=1, detail=PRIVATE
    )
    (ctx.base / "last_case_poll.json").write_text(json.dumps(marker), encoding="utf-8")
    MarketingSuggestStore(ctx.base / "marketing_suggests.jsonl").add(
        kind="negative", title=PRIVATE, reason=PRIVATE
    )
    _catalog(ShopIntelStore(ctx.base), 1)
    ResearchStore(path=ctx.base / "research_jobs.sqlite3").enqueue_job(
        ResearchSpec(topic="Projektets testämne"), actor=ctx.actor
    )
    service = MissionService(ctx.base, background=False)
    groups = [cap.key for cap in ops.CAPABILITIES]
    start = service.start(
        actor=ctx.actor,
        project=True,
        team=True,
        groups=groups,
        goal="Prioritera kundservice och planera sortimentsarbetet.",
    )
    result = service.wait(start["id"], actor=ctx.actor, timeout=12)
    tasks = {t["id"]: t for t in result["tasks"] if not t.get("role")}
    assert result["status"] == "completed" and set(tasks) == set(groups)
    assert all(t["status"] == "succeeded" and t["level"] != "unknown" for t in tasks.values())
    assert result["analysis"] and result["collaboration"]["simulation"]
    with service.store.connect() as db:
        data = json.dumps(service.store.load(db, start["id"]), ensure_ascii=False)
    assert all(needle not in data for needle in (PRIVATE, "483907", "Projektets testämne"))
