"""Offline interleavings of Messenger workers sharing one SQLite queue."""

from __future__ import annotations

import io
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask

from ecom_ops.bot import messenger_adapter as adapter
from ecom_ops.bot import messenger_queue as mq
from ecom_ops.bot.messenger_adapter import InboundEvent, parse_webhook_payload
from ecom_ops.bot.reply import BotReply
from ecom_ops.research.models import ResearchSpec
from ecom_ops.research.store import ResearchStore
from ecom_ops.runtime_health import _collect_messenger_dbs


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setattr(mq, "send_sender_action", Mock())
    monkeypatch.setattr(mq, "process_inbound", Mock(return_value=BotReply(text="Test")))
    monkeypatch.setattr(mq, "send_bot_reply", Mock(return_value=[{"message_id": "ok"}]))
    return mq.MessengerJobQueue(tmp_path / "messenger_jobs.sqlite3")


def _row(queue, mid="mid-1"):
    with queue._connect() as conn:
        return dict(conn.execute("SELECT * FROM messenger_jobs WHERE mid=?", (mid,)).fetchone())


def _approval(queue):
    assert queue.enqueue(InboundEvent("peer-A", postback="cases:approve:test", mid="mid-1"))[0]


def _run(queue, job):
    return queue._execute_job(job, handler_factory=object, page_token=None, dry_run=False)


@pytest.fixture
def dashboard(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "infrastructure/dashboard")
    )
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    import webhooks

    return webhooks


def test_duplicate_wakes_pending_job_after_crash_before_worker_start(dashboard, queue, monkeypatch):
    app = Flask(__name__)
    dashboard.register_webhook_routes(app)
    monkeypatch.setattr(mq, "get_messenger_queue", lambda _: queue)
    start = Mock()
    monkeypatch.setattr(queue, "ensure_started", start)
    monkeypatch.setattr(adapter, "verify_signature", lambda *args: True)
    event = {"sender": {"id": "peer-A"}, "message": {"mid": "mid-1", "text": "/help"}}
    assert queue.enqueue(InboundEvent("peer-A", text="/help", mid="mid-1"))[0]
    resp = app.test_client().post(
        "/webhooks/messenger", json={"object": "page", "entry": [{"messaging": [event]}]}
    )
    assert resp.json["queued"] == 0 and resp.json["skipped"] == 1
    start.assert_called_once()
    assert queue.stats()["pending"] == 1


def test_server_boot_requires_enabled_configured_existing_queue(dashboard, queue, monkeypatch):
    start = Mock()
    monkeypatch.setattr(mq, "get_messenger_queue", lambda _: queue)
    monkeypatch.setattr(queue, "ensure_started", start)
    for key in ("APP_SECRET", "PAGE_ACCESS_TOKEN", "ACTOR_MAP", "ALLOWED_PSIDS"):
        monkeypatch.setenv("MESSENGER_" + key, "synthetic")
    dashboard.resume_messenger_workers()
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    dashboard.resume_messenger_workers()
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "0")
    monkeypatch.setenv("AZOM_NULL_SEND", "1")
    dashboard.resume_messenger_workers()
    start.assert_not_called()
    monkeypatch.setenv("AZOM_NULL_SEND", "0")
    dashboard.resume_messenger_workers()
    start.assert_called_once()


def test_unconfirmed_graph_body_requires_reconciliation(queue, tmp_path, monkeypatch):
    monkeypatch.setattr(adapter, "_is_mock_mode", lambda: False)
    monkeypatch.setattr(adapter.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO())
    response = adapter.send_messenger_message("peer-A", {"text": "test"}, page_token="mock")
    assert response["ok"] is False
    mq.send_bot_reply.return_value = [response]
    _approval(queue)
    _run(queue, queue._claim_next())
    assert _row(queue)["error"] == "reply_unconfirmed"
    stats = _collect_messenger_dbs(tmp_path)
    assert stats["failed"] == stats["needs_reconciliation"] == 1
    assert "peer-A" not in json.dumps(stats)


def test_images_never_follow_a_second_job_with_identical_caption(dashboard, tmp_path, monkeypatch):
    inner = Mock()
    download = Mock(return_value=tmp_path / "synthetic.png")
    monkeypatch.setattr(adapter, "download_messenger_image", download)
    monkeypatch.setattr(dashboard, "_messenger_peer_authorized", lambda _: True)
    proxy = dashboard._MessengerImageHandlerProxy(inner, data_dir=tmp_path)
    proxy.handle("peer-A", "Kolla", image_urls=["https://example.test/1.png"])
    proxy.handle("peer-A", "Kolla")
    download.assert_called_once()
    assert "image_paths" not in inner.handle.call_args.kwargs


def test_fresh_queue_cannot_replay_live_approval_or_overtake_same_peer(queue):
    _approval(queue)
    queue.enqueue(InboundEvent("peer-A", text="later", mid="mid-2"))
    queue.enqueue(InboundEvent("peer-B", text="other", mid="mid-3"))
    entered, release = threading.Event(), threading.Event()

    def handle(event, handler):
        if event.mid == "mid-1":
            entered.set()
            assert release.wait(5)
        return BotReply(text="ok")

    mq.process_inbound.side_effect = handle
    with ThreadPoolExecutor(max_workers=1) as pool:
        live = pool.submit(_run, queue, queue._claim_next())
        try:
            assert entered.wait(5)
            other = mq.MessengerJobQueue(queue.db_path)
            assert other.reconcile_running() == 0
            assert other.drain_pending_sync(handler_factory=object) == (1, 0)
            assert _row(other, "mid-2")["status"] == "pending"
            assert _row(other, "mid-3")["status"] == "done"
        finally:
            release.set()
        assert live.result(timeout=5)
    assert other.drain_pending_sync(handler_factory=object) == (1, 0)
    assert [call.args[0].mid for call in mq.process_inbound.call_args_list] == [
        "mid-1",
        "mid-3",
        "mid-2",
    ]


def test_pre_dispatch_crash_reclaims_once_and_fences_old_worker(queue):
    _approval(queue)
    stale = queue._claim_next()
    other = mq.MessengerJobQueue(queue.db_path)
    assert other.reconcile_running() == 1
    current = other._claim_next()
    assert current["attempts"] == 2
    assert not _run(queue, stale)
    assert not queue._finish(stale, error="prepare_failed")
    assert _row(other)["status"] == "running"
    assert _run(other, current)
    mq.process_inbound.assert_called_once()
    mq.send_bot_reply.assert_called_once()


@pytest.mark.parametrize("phase", ["handling", "replying"])
def test_interrupted_effect_is_quarantined_on_restart(queue, phase):
    _approval(queue)
    claimed = queue._claim_next()
    assert queue._advance(claimed, "handling")
    if phase == "replying":
        assert queue._advance(claimed, phase)
    other = mq.MessengerJobQueue(queue.db_path)
    assert other.reconcile_running() == 1
    assert other.reconcile_running() == 0
    assert other.stats()["failed"] == 1
    assert _row(other)["error"] == "interrupted_uncertain"
    assert other.drain_pending_sync(handler_factory=object) == (0, 0)
    assert not other.enqueue(InboundEvent("peer-A", postback="cases:approve:test", mid="mid-1"))[0]
    mq.process_inbound.assert_not_called()
    mq.send_bot_reply.assert_not_called()


@pytest.mark.parametrize("step", ["process_inbound", "send_bot_reply"])
def test_handler_or_reply_exception_never_replays_or_persists_provider_body(queue, step, caplog):
    _approval(queue)
    getattr(mq, step).side_effect = RuntimeError("PRIVATE-PROVIDER-RESPONSE")
    assert queue.drain_pending_sync(handler_factory=object) == (0, 1)
    mq.process_inbound.assert_called_once()
    row = _row(queue)
    assert row["status"] == "failed"
    assert row["error"] in ("handler_uncertain", "reply_uncertain")
    assert "PRIVATE-PROVIDER-RESPONSE" not in repr(row) + caplog.text


@pytest.mark.parametrize(
    ("parts", "reason"),
    [
        ([], "reply_unconfirmed"),
        ([{"ok": False, "message_id": "conflict"}], "reply_unconfirmed"),
        ([{"ok": True}, {"error_class": "rate_limit", "ok": False}], "reply_rate_limit"),
        ([{"error_class": "RAW", "error": "body"}], "reply_unconfirmed"),
    ],
)
def test_graph_failure_even_after_partial_success_is_not_done(queue, parts, reason):
    _approval(queue)
    mq.send_bot_reply.return_value = parts
    assert queue.drain_pending_sync(handler_factory=object) == (0, 1)
    assert _row(queue)["error"] == reason
    assert queue.stats()["failed"] == 1
    mq.process_inbound.assert_called_once()


def test_safe_retry_only_before_handler_with_attempt_limit(queue):
    _approval(queue)
    factory = Mock(side_effect=[OSError("offline"), object()])
    assert queue.drain_pending_sync(handler_factory=factory) == (1, 1)
    assert _row(queue)["attempts"] == 2
    mq.process_inbound.assert_called_once()
    queue.enqueue(InboundEvent("peer-A", text="later", mid="mid-2"))
    assert queue.drain_pending_sync(handler_factory=Mock(side_effect=OSError)) == (0, 2)
    assert _row(queue, "mid-2")["status"] == "failed"
    mq.process_inbound.assert_called_once()


def test_mock_suppression_is_distinct_from_live_delivery(queue, monkeypatch):
    _approval(queue)
    mq.send_bot_reply.return_value = [{"ok": False, "dry_run": True}]
    assert queue.drain_pending_sync(handler_factory=object, dry_run=True) == (1, 0)
    assert _row(queue)["phase"] == "simulated"
    monkeypatch.setattr(mq, "is_mock_mode", lambda: False)
    queue.enqueue(InboundEvent("peer-A", text="later", mid="mid-2"))
    assert queue.drain_pending_sync(handler_factory=object, dry_run=True) == (0, 1)
    assert _row(queue, "mid-2")["error"] == "reply_suppressed"


def test_timestamped_postback_without_mid_deduplicates_only_exact_redelivery(queue):
    def parse(peer, timestamp):
        event = {"sender": {"id": peer}, "timestamp": timestamp, "postback": {"payload": "help"}}
        return parse_webhook_payload({"entry": [{"messaging": [event]}]})[0]

    assert queue.enqueue(parse("peer-A", 100))[0]
    assert not queue.enqueue(parse("peer-A", 100))[0]
    assert queue.enqueue(parse("peer-A", 101))[0]
    assert queue.enqueue(parse("peer-B", 100))[0]
    assert parse("peer-A", None).mid is None


@pytest.mark.parametrize("with_images", [True, False])
def test_migration_preserves_untouched_jobs_and_stops_legacy_uncertain_retries(
    tmp_path, with_images
):
    path = tmp_path / "queue.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE messenger_jobs (
                id INTEGER PRIMARY KEY, mid TEXT UNIQUE, peer_id TEXT, text TEXT, postback TEXT,
                status TEXT, attempts INTEGER, error TEXT, created_at REAL, updated_at REAL,
                finished_at REAL)"""
        )
        if with_images:
            conn.execute("ALTER TABLE messenger_jobs ADD COLUMN image_urls_json TEXT DEFAULT '[]'")
        conn.executemany(
            "INSERT INTO messenger_jobs (peer_id, mid, status, attempts) VALUES ('peer', ?, ?, ?)",
            [("a", "running", 1), ("b", "pending", 1), ("c", "pending", 0), ("d", "done", 1)],
        )
    conn.close()
    queue = mq.MessengerJobQueue(path)
    assert queue.stats() == {"running": 0, "pending": 1, "failed": 2, "done": 1}
    assert _row(queue, "a")["error"] == _row(queue, "b")["error"] == "legacy_uncertain"
    assert queue._claim_next()["mid"] == "c"


def _finished_research(tmp_path):
    store = ResearchStore(
        path=tmp_path / "research_jobs.sqlite3", artifacts_dir=tmp_path / "research_artifacts"
    )
    job = store.enqueue_job(
        ResearchSpec(topic="test"), actor="jonatan", channel="messenger", peer_id="peer-A"
    )
    store.claim_next("worker", lease_s=60, max_concurrent=1)
    finished = store.complete_job(job.research_id, status="completed", worker_id="worker")
    store.close()
    return finished


def test_research_completion_and_sweep_cannot_deliver_twice(queue, tmp_path):
    finished = _finished_research(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def send(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return [{"message_id": "ok"}]

    mq.send_bot_reply.side_effect = send
    with ThreadPoolExecutor(max_workers=1) as pool:
        live = pool.submit(queue.on_research_complete, finished)
        try:
            assert entered.wait(5)
            assert queue.sweep_pending_research_deliveries() == 0
        finally:
            release.set()
        assert live.result(timeout=5) == [{"message_id": "ok"}]
    assert queue.on_research_complete(finished) is None
    mq.send_bot_reply.assert_called_once()


def test_abandoned_research_send_is_never_replayed(queue, tmp_path):
    finished = _finished_research(tmp_path)
    store = ResearchStore(
        path=tmp_path / "research_jobs.sqlite3", artifacts_dir=tmp_path / "research_artifacts"
    )
    assert store.update_progress(finished.research_id, delivery_state="sending")
    assert queue.sweep_pending_research_deliveries() == 0
    assert store.get_job(finished.research_id).delivery_state == "failed"
    mq.send_bot_reply.assert_not_called()
    store.close()


def test_research_retry_only_after_every_chunk_was_rejected(queue, tmp_path):
    finished = _finished_research(tmp_path)
    store = ResearchStore(
        path=tmp_path / "research_jobs.sqlite3", artifacts_dir=tmp_path / "research_artifacts"
    )
    limited = {"ok": False, "error_class": "rate_limit"}
    mq.send_bot_reply.return_value = [limited, limited]
    assert queue.on_research_complete(finished)
    assert store.get_job(finished.research_id).delivery_state == "pending"
    mq.send_bot_reply.return_value = [{"message_id": "ok"}, limited]
    assert queue.sweep_pending_research_deliveries() == 0
    assert store.get_job(finished.research_id).delivery_state == "failed"
    assert queue.sweep_pending_research_deliveries() == 0
    assert mq.send_bot_reply.call_count == 2
    store.close()


def test_shutdown_joins_idle_workers_and_releases_queue_instances(tmp_path):
    queue = mq.get_messenger_queue(tmp_path)
    queue.ensure_started(handler_factory=object, dry_run=True)
    threads = list(queue._threads)
    assert threads and all(t.is_alive() for t in threads)
    mq.shutdown_messenger_workers()
    assert all(not t.is_alive() for t in threads)
    assert mq.get_messenger_queue(tmp_path) is not queue


@pytest.mark.parametrize("role", ["other:jonatan", "peer-A:oscar"])
def test_restart_refuses_remapped_or_revoked_approval(queue, monkeypatch, role):
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", "peer-A:jonatan")
    _approval(queue)
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", role)
    restarted = mq.MessengerJobQueue(queue.db_path)
    assert restarted.drain_pending_sync(handler_factory=object) == (0, 1)
    assert _row(queue)["error"] == "access_revoked"
    assert _row(queue)["phase"] == "claimed"
    assert _row(queue)["attempts"] == 1
    mq.send_sender_action.assert_not_called()
    mq.process_inbound.assert_not_called()
    mq.send_bot_reply.assert_not_called()


def test_revoked_access_during_handling_suppresses_reply_and_requires_review(queue, monkeypatch):
    def revoke(*args):
        monkeypatch.setenv("MESSENGER_ALLOWED_PSIDS", "other")
        return BotReply(text="test")

    _approval(queue)
    mq.process_inbound.side_effect = revoke
    assert not _run(queue, queue._claim_next())
    assert _row(queue)["phase"] == "handling"
    assert _collect_messenger_dbs(queue.db_path.parent)["needs_reconciliation"] == 1
    assert not queue.enqueue(InboundEvent("peer-A", text="test", mid="untrusted"))[0]
    mq.send_bot_reply.assert_not_called()


def test_research_completion_refuses_reassigned_peer(queue, tmp_path, monkeypatch):
    finished = _finished_research(tmp_path)
    monkeypatch.setenv("MESSENGER_ACTOR_MAP", "peer-A:oscar")
    assert queue.on_research_complete(finished) is None
    assert queue.sweep_pending_research_deliveries() == 0
    mq.send_bot_reply.assert_not_called()
