"""Telegram scheduling and attempt ownership, with no network or wall-clock sleeps."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from ecom_ops.bot import __main__ as runner
from ecom_ops.bot import job_store
from ecom_ops.bot.job_store import JobLeaseLost, TelegramJobStore
from ecom_ops.bot.reply import BotReply


@pytest.fixture
def queue(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=5000.0)
    monkeypatch.setattr(job_store, "_now", lambda: clock.now)
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    return TelegramJobStore(tmp_path / "jobs.sqlite3"), clock


def _enqueue(store, uid, chat=42, text="/order 1001"):
    return store.accept_update(
        {"update_id": uid, "message": {"message_id": uid, "chat": {"id": chat}, "text": text}}
    )


@pytest.fixture
def telegram(monkeypatch):
    calls = []

    def fake_api(_token, method, **params):
        calls.append((method, params))
        return {"ok": True, "result": {"message_id": len(calls)}}

    monkeypatch.setattr(runner, "_api", fake_api)
    return calls


def test_scheduling_uses_global_arrival_and_bounded_chat_penalty(queue):
    store, clock = queue
    for uid in range(1, 5):
        _enqueue(store, uid)
    assert store.claim_next()["source_update_id"] == 1
    clock.now += 1
    _enqueue(store, 5, chat=2)
    # Give a different chat a slot before queuing another worker behind the same lock.
    assert store.claim_next()["source_update_id"] == 5
    clock.now += job_store.BUSY_CHAT_PENALTY_SECONDS + 1
    _enqueue(store, 6, chat=3)
    assert store.claim_next()["source_update_id"] == 2
    assert store.claim_next()["source_update_id"] == 6


def test_locked_chat_leaves_worker_available_for_other_chat(queue):
    store, clock = queue
    jid = _enqueue(store, 1)["job_id"]
    _enqueue(store, 2)
    lease = store.claim_next()["lease_owner"]
    assert store.acquire_resource_lock("wp_chat:42", job_id=jid, lease=lease)
    clock.now += 20
    _enqueue(store, 3, chat=3)
    assert store.claim_next()["source_update_id"] == 3
    assert store.claim_next() is None
    assert store.release_resource_lock("wp_chat:42", job_id=jid, lease=lease)
    assert store.claim_next()["source_update_id"] == 2


@pytest.mark.parametrize("started", [True, False])
def test_unhandled_worker_failure_stops_renewing_orphan(queue, monkeypatch, started):
    store, _clock = queue
    stop = threading.Event()
    _enqueue(store, 1, text="/cases close ab12cd34")

    def crash(token, handler, store, job, *, stopped):
        if started:
            assert store.mark_side_effect_started(job["job_id"], lease=job["lease_owner"])
        stopped.set()
        raise RuntimeError()

    monkeypatch.setattr(runner, "_process_job", crash)
    monkeypatch.setattr(runner, "_record_poller_error", lambda *args, **kwargs: None)
    runner._worker("mock", SimpleNamespace(), store, stop)
    store.renew_leases()
    assert store.recover_expired_jobs() == {
        "queued": int(not started),
        "reconciliation": int(started),
    }


def test_heartbeat_renews_resource_lease_and_cannot_revive_expired_job(queue):
    store, clock = queue
    _enqueue(store, 1)
    _enqueue(store, 2, chat=2)
    first = store.claim_next(lease_seconds=10)
    second = store.claim_next(lease_seconds=30)
    assert store.acquire_resource_lock("site", job_id=first["job_id"], ttl_seconds=10)
    clock.now += 7
    store.renew_leases(lease_seconds=20)
    clock.now += 5
    assert not store.acquire_resource_lock("site", job_id=second["job_id"])
    clock.now += 15
    store.renew_leases(lease_seconds=20)
    assert store.recover_expired_jobs() == {"queued": 2, "reconciliation": 0}
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM bot_resource_locks").fetchone()[0] == 0


@pytest.mark.parametrize("same_process", [True, False])
def test_reclaim_fences_stale_worker_even_in_one_process(queue, same_process):
    old, clock = queue
    _enqueue(old, 1)
    previous = old.claim_next(lease_seconds=10)
    jid, stale = previous["job_id"], previous["lease_owner"]
    assert old.acquire_resource_lock("site", job_id=jid, lease=stale)
    clock.now += 11
    current = old if same_process else TelegramJobStore(old.path)
    assert current.recover_after_restart()["queued"] == 1
    claim = current.claim_next()
    lease = claim["lease_owner"]
    assert claim["job_id"] == jid and lease != stale
    assert current.acquire_resource_lock("site", job_id=jid, lease=lease)
    assert _enqueue(current, 2, text="kortare tack")["disposition"] == "steer"
    assert old.consume_steers(jid, lease=stale) == ([], True)
    assert old.cancel_requested(jid, lease=stale)
    assert not old.mark_side_effect_started(jid, lease=stale)
    assert not old.acquire_resource_lock("site", job_id=jid, lease=stale)
    assert not old.release_resource_lock("site", job_id=jid, lease=stale)
    old.save_message_ids(jid, status_message_id=421, lease=stale)
    old.add_event(jid, "progress", "late", lease=stale)
    with pytest.raises(JobLeaseLost):
        old.complete_job(jid, {"text": "late"}, lease=stale)
    assert current.get_job(jid)["status_message_id"] is None
    assert all(event["summary"] != "late" for event in current.events(jid))
    assert current.consume_steers(jid, lease=lease) == (["kortare tack"], False)
    assert current.release_resource_lock("site", job_id=jid, lease=lease)
    current.complete_job(jid, {"text": "ok"}, lease=lease)
    assert current.get_job(jid)["result"] == {"text": "ok"}


def test_action_start_requires_held_resource_and_is_single_use(queue):
    store, clock = queue
    jid = _enqueue(store, 1, text="/cases approve ab12cd34")["job_id"]
    lease = store.claim_next(lease_seconds=10)["lease_owner"]
    assert not store.mark_side_effect_started(jid, lease=lease, resource_key="site")
    assert store.acquire_resource_lock("site", job_id=jid, ttl_seconds=3, lease=lease)
    clock.now += 4
    assert not store.mark_side_effect_started(jid, lease=lease, resource_key="site")
    assert store.acquire_resource_lock("site", job_id=jid, lease=lease)
    assert store.mark_side_effect_started(jid, lease=lease, resource_key="site")
    assert not store.mark_side_effect_started(jid, lease=lease, resource_key="site")
    clock.now += 7
    assert store.recover_expired_jobs() == {"queued": 0, "reconciliation": 1}
    assert store.claim_next() is None


def test_clicked_proposal_owns_lock_even_if_chat_pending_changed(queue):
    store, _clock = queue
    proposal = store.create_proposal(
        42,
        kind="pending_action",
        payload={"kind": "page_update", "payload": {"site_id": "mock-shop"}},
        site_id="mock-shop",
    )
    pending = {"kind": "page_update", "payload": {"site_id": "mock-staging"}}
    handler = SimpleNamespace(store={42: {"slots": {"pending": pending}}}, proposal_store=store)
    job = {"chat_id": 42, "payload": {"data": f"proposal:yes:{proposal['proposal_id']}"}}
    assert runner._action_lock_key(job, handler) == "wp-site:mock-shop"


def test_steers_reach_handler_once_even_if_arriving_before_resource_lock(queue, telegram):
    store, _clock = queue
    _enqueue(store, 1)
    job = store.claim_next()
    assert _enqueue(store, 2, text="kortare tack")["disposition"] == "steer"
    seen = []

    def handle(_chat, _text, *, on_checkpoint):
        seen.extend([on_checkpoint(), on_checkpoint()])
        return BotReply(text="ok")

    runner._process_job("mock", SimpleNamespace(handle=handle), store, job)
    assert seen == [["kortare tack"], []]
    assert store.get_job(job["job_id"])["state"] == "completed"
    assert store.claim_next() is None


def test_cancel_before_handler_never_promotes_pending_steer(queue, telegram):
    store, _clock = queue
    _enqueue(store, 1)
    job = store.claim_next()
    assert _enqueue(store, 2, text="kortare tack")["disposition"] == "steer"
    assert store.request_cancel(42) == "requested"
    runner._process_job("mock", SimpleNamespace(), store, job)
    assert store.get_job(job["job_id"])["state"] == "cancelled"
    assert store.claim_next() is None


def test_cancel_during_action_goes_to_reconciliation(queue, telegram):
    store, _clock = queue
    jid = _enqueue(store, 1, text="/cases close ab12cd34")["job_id"]

    def interrupted(*args, **kwargs):
        raise runner.ChatCancelled()

    handler = SimpleNamespace(
        _peer_allowed=lambda chat: True, _resolve_actor=lambda chat: "oscar", handle=interrupted
    )
    runner._process_job("mock", handler, store, store.claim_next())
    assert store.get_job(jid)["state"] == "needs_reconciliation"
    assert store.claim_next() is None


def test_stale_worker_cannot_deliver_over_recovered_attempt(queue, telegram):
    store, clock = queue
    jid = _enqueue(store, 1)["job_id"]
    job = store.claim_next(lease_seconds=5)

    def reclaim(_chat, _text, *, on_text_delta):
        clock.now += 6
        store.recover_expired_jobs()
        store.claim_next()
        on_text_delta("stale " * 100)
        return BotReply(text="stale")

    runner._process_job("mock", SimpleNamespace(handle=reclaim), store, job)
    assert store.get_job(jid)["state"] == "running"
    assert store.get_job(jid)["result"] is None
    assert store.get_job(jid)["delivery_state"] == "pending"
    assert not any("stale" in str(params) for _, params in telegram)
    assert jid not in runner._ACTIVE_LIVE_BOARDS


@pytest.mark.parametrize("error", [TimeoutError(), runner.TelegramApiError(503)])
def test_status_edit_rechecks_ownership_after_backoff(queue, monkeypatch, error):
    store, clock = queue
    jid = _enqueue(store, 1)["job_id"]
    lease = store.claim_next(lease_seconds=5)["lease_owner"]
    attempts = []

    def api(*args, **kwargs):
        attempts.append(1)
        raise error

    def reclaim(_delay):
        clock.now += 6
        store.recover_expired_jobs()
        assert store.claim_next()["lease_owner"] != lease

    monkeypatch.setattr(runner, "call_telegram_api", api)
    monkeypatch.setattr(runner.time, "sleep", reclaim)
    live = runner._LiveTelegramTurn("mock", 42, job_store=store, job_id=jid, lease=lease)
    try:
        assert live._safe_api("editMessageText", text="late") == {}
    finally:
        live.abandon()
    assert attempts == [1]
    assert not store.owns_lease(jid, lease)


def test_missing_readonly_handle_is_not_a_cancellation(queue, monkeypatch):
    store, _clock = queue
    jid = _enqueue(store, 1)["job_id"]
    lease = store.claim_next()["lease_owner"]
    monkeypatch.setattr(store, "_ro_connection", lambda: nullcontext(None))
    assert store.owns_lease(jid, lease)
    assert not store.cancel_requested(jid, lease=lease)


def test_stop_after_action_handler_reconciles_instead_of_claiming_safe_cancel(
    queue, telegram, monkeypatch
):
    store, _clock = queue
    jid = _enqueue(store, 1, text="/cases close ab12cd34")["job_id"]
    finished = []

    def handle(*args, **kwargs):
        finished.append(True)
        return BotReply(text="Klart")

    monkeypatch.setattr(store, "cancel_requested", lambda *a, **kw: bool(finished))
    handler = SimpleNamespace(
        _peer_allowed=lambda chat: True, _resolve_actor=lambda chat: "oscar", handle=handle
    )
    runner._process_job("mock", handler, store, store.claim_next())
    assert finished == [True]
    assert store.get_job(jid)["state"] == "needs_reconciliation"


def test_cancel_interrupts_inflight_read_and_skips_following_wave(queue, telegram):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from ecom_ops.read_scheduler import ReadTask, run_reads

    store, _clock = queue
    jid = _enqueue(store, 1)["job_id"]
    job = store.claim_next()
    entered = threading.Event()
    release = threading.Event()
    stale = Mock()

    def read():
        entered.set()
        release.wait(5)
        return "late"

    def handle(*args, **kwargs):
        run_reads([ReadTask(read, 8)] * 4 + [ReadTask(stale, 8)])
        return BotReply(text="late answer")

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(runner._process_job, "mock", SimpleNamespace(handle=handle), store, job)
        try:
            assert entered.wait(3)
            store.request_cancel(42, jid)
            fut.result(timeout=2)
            assert store.get_job(jid)["state"] == "cancelled"
            assert not any("late answer" in str(params) for _, params in telegram)
        finally:
            release.set()
    stale.assert_not_called()
