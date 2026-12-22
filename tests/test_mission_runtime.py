"""Cross-process mission contracts with synthetic transports and real SQLite."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ecom_ops.orchestration import MissionError, MissionService, specialists, worker
from ecom_ops.orchestration.state import MAX_AGE
from ecom_ops.orchestration.store import RETENTION
from ecom_ops.runtime_env import overlay_key_allowed

OWNER = {"actor": "jonatan"}
CHAT = {**OWNER, "channel": "telegram", "peer_id": "78131371"}
OK = {"status": "succeeded", "level": "ok", "summary": "Kontrollen är klar.", "code": ""}
ERROR = {"status": "failed", "level": "unknown", "summary": "Saknas.", "code": "read_failed"}


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    return MissionService()


def _start(svc, groups=None):
    return svc.start("mock-shop", groups=groups, **OWNER)["id"]


def _steps(report):
    return {t["id"]: t for t in report["tasks"]}


def _change(svc, mid, apply):
    with svc.store.connect(write=True) as db:
        row = svc.store.load(db, mid)
        apply(row)
        svc.store.save(db, row)


def test_preview_is_offline_and_side_effect_free(svc, monkeypatch):
    monkeypatch.setattr(specialists, "execute", lambda *a, **k: pytest.fail("unexpected call"))
    plan = svc.plan("mock-shop", groups=["plugins", "security", "plugins"], **OWNER)
    assert [t["id"] for t in plan["tasks"]] == ["health", "security", "plugins"]
    assert not (svc.base / "missions.sqlite3").exists()
    for groups in ([], ["missing"], "plugins", ["health", None]):
        with pytest.raises(MissionError):
            svc.start("mock-shop", groups=groups, **OWNER)
    for args in ({"actor": "unknown"}, {"actor": ""}, {"actor": None}, {**CHAT, "peer_id": ""}):
        with pytest.raises(MissionError):
            svc.start("mock-shop", **args)
    with pytest.raises(MissionError):
        svc.start("https://example.test", **OWNER)


def test_real_aggregate_results_and_distinct_mode(svc, monkeypatch):
    mid = _start(svc)
    result = svc.wait(mid, **OWNER)
    assert result["status"] == "completed" and result["mode"] == "mock"
    assert len(result["tasks"]) == 7 and all(t["status"] == "succeeded" for t in result["tasks"])
    assert "Varningar" in result["summary"] and "saknas" in result["summary"]
    assert "lease" not in json.dumps(result)
    assert all(t["elapsed_ms"] >= 0 and t["attempts"] == 1 for t in result["tasks"])
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert svc.list(**OWNER) == []
    with pytest.raises(MissionError):
        svc.get(mid, **OWNER)
    with pytest.raises(MissionError):
        _start(svc)
    assert not overlay_key_allowed("AZOM_MISSIONS_LIVE_ENABLED")


def test_two_workers_deduplicate_and_obey_dependency_edges(svc, monkeypatch):
    barrier = threading.Barrier(3, timeout=5)
    invoked = []
    first = ("health", "recovery", "store")

    def execute(task, *, context, **kw):
        invoked.append(task["id"])
        if task["id"] in first:
            barrier.wait()
        else:
            assert list(context) == ["health"] and context["health"]["status"] == "succeeded"
        return OK

    monkeypatch.setattr(specialists, "execute", execute)
    mid = _start(svc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda s: s.wait(mid, **OWNER), [svc, MissionService()]))
    assert all(r["status"] == "completed" for r in results)
    assert len(invoked) == len(set(invoked)) == 7
    assert set(invoked[:3]) == set(first)


def test_unblocked_dependency_starts_before_slow_sibling_finishes(svc, monkeypatch):
    independent = threading.Event()
    descendant = threading.Event()

    def execute(task, **kw):
        if task["id"] == "recovery":
            independent.set()
            assert descendant.wait(4)
        if task["id"] == "plugins":
            assert independent.wait(4)
            descendant.set()
        return OK

    monkeypatch.setattr(specialists, "execute", execute)
    result = svc.wait(_start(svc, ["recovery", "plugins"]), **OWNER)
    assert result["status"] == "completed" and descendant.is_set()


def test_retry_selective_checkpointing_and_extending_after_completion(svc, monkeypatch):
    calls = []

    def execute(task, **kw):
        tid = task["id"]
        calls.append(tid)
        return ERROR if tid == "health" and calls.count("health") == 1 else OK

    monkeypatch.setattr(specialists, "execute", execute)
    mid = _start(svc, ["recovery", "plugins"])
    partial = svc.wait(mid, **OWNER)
    assert partial["status"] == "partial"
    assert _steps(partial)["plugins"]["status"] == "blocked"
    assert "retry" in partial["available_actions"]
    svc.control(mid, "retry", **OWNER)
    assert svc.wait(mid, **OWNER)["status"] == "completed"
    assert calls.count("health") == 2 and calls.count("recovery") == calls.count("plugins") == 1
    svc.control(mid, "add", groups=["staging"], **OWNER)
    assert svc.wait(mid, **OWNER)["status"] == "completed"
    assert calls[-1] == "staging" and len(calls) == 5
    with pytest.raises(MissionError):
        svc.control(mid, "add", groups=["staging"], **OWNER)


def test_pause_append_resume_and_cancel_late_result(svc, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def execute(task, **kw):
        started.set()
        release.wait(5)
        return OK

    monkeypatch.setattr(specialists, "execute", execute)
    mid = _start(svc, ["plugins"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        f = pool.submit(svc.wait, mid, **OWNER)
        try:
            assert started.wait(4)
            svc.control(mid, "pause", **OWNER)
            paused = svc.control(mid, "add", groups=["store"], **OWNER)
            assert paused["status"] == "paused"
            assert svc.store.claim("mock") is None
        finally:
            release.set()
        after = f.result()
        assert _steps(after)["health"]["status"] == "succeeded"
        assert _steps(after)["store"]["status"] == "pending"
    svc.control(mid, "resume", **OWNER)
    started.clear()
    release.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        f = pool.submit(svc.wait, mid, **OWNER)
        try:
            assert started.wait(4)
            saved = svc.control(mid, "cancel", **OWNER)
            assert saved["status"] == "cancelled" and saved["available_actions"] == []
        finally:
            release.set()
        assert f.result() == saved
    assert _steps(saved)["health"]["status"] == "succeeded"
    with pytest.raises(MissionError):
        svc.control(mid, "resume", **OWNER)


def test_scheduling_fairness_and_limit_across_instances(svc):
    one, two = _start(svc), _start(svc)
    other = MissionService()
    picked = [s.store.claim("mock")[0]["id"] for s in (svc, other, svc, other)]
    assert set(picked[:2]) == {one, two}
    assert svc.store.claim("mock") is None
    assert svc.store.claim("live") is None


def test_reclaim_expired_step_drops_stale_worker_and_keeps_checkpoint(svc):
    mid = _start(svc, ["health"])
    row, old = svc.store.claim("mock")
    old_token = old["lease"]["token"]
    assert svc.store.still_owned(mid, old["id"], old_token)
    _change(svc, mid, lambda r: r["tasks"][0]["lease"].update(until=0))
    other = MissionService()
    row, new = other.store.claim("mock")
    assert new["attempts"] == 2
    assert not svc.store.finish(mid, old["id"], old_token, ERROR, 1)
    assert other.store.finish(mid, new["id"], new["lease"]["token"], OK, 0.1)
    result = svc.wait(mid, **OWNER)
    assert result["status"] == "completed" and _steps(result)["health"]["attempts"] == 2


def test_retry_limit_and_error_privacy(svc, monkeypatch):
    def execute(*a, **kw):
        raise RuntimeError("customer@example.com token-test-1234")

    monkeypatch.setattr(specialists, "execute", execute)
    mid = _start(svc, ["recovery"])
    for n in range(3):
        if n:
            svc.control(mid, "retry", **OWNER)
        result = svc.wait(mid, **OWNER)
        assert result["status"] == "failed"
    assert "retry" not in result["available_actions"]
    with pytest.raises(MissionError):
        svc.control(mid, "retry", **OWNER)
    assert "token-test" not in json.dumps(result)
    with sqlite3.connect(svc.store.path) as db:
        assert "customer@example" not in db.execute("SELECT snapshot FROM missions").fetchone()[0]


def test_timeout_and_independent_success(svc, monkeypatch):
    release = threading.Event()

    def execute(task, **kw):
        if task["id"] == "health":
            release.wait(5)
        return OK

    monkeypatch.setattr(specialists, "execute", execute)
    monkeypatch.setattr(
        "ecom_ops.orchestration.store.get_tool_timeout",
        lambda tool: 0.1 if tool == "wp_site_status" else 3,
    )
    try:
        result = svc.wait(_start(svc, ["security", "recovery"]), **OWNER)
        assert result["status"] == "partial"
        assert _steps(result)["recovery"]["status"] == "succeeded"
        assert _steps(result)["health"]["code"] == "timeout"
        assert _steps(result)["security"]["status"] == "blocked"
    finally:
        release.set()


def test_command_replay_scope_actor_channel_peer_and_intent(svc):
    key = "do-not-store-this-key"
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(
            pool.map(
                lambda _: MissionService().start("mock-shop", idempotency_key=key, **CHAT)["id"],
                range(8),
            )
        )
    assert len(set(ids)) == 1
    mid = ids[0]
    assert len(svc.list(**CHAT)) == 1
    with pytest.raises(MissionError):
        svc.start("mock-shop", groups=["security"], idempotency_key=key, **CHAT)
    for scope in ({"actor": "oscar"}, {**CHAT, "peer_id": "12"}, {**CHAT, "channel": "messenger"}):
        assert not svc.list(**scope)
        with pytest.raises(MissionError):
            svc.control(mid, "cancel", **scope)
        with pytest.raises(MissionError):
            svc.get(mid, **scope)
    assert svc.get(mid, **OWNER)["id"] == mid
    svc.control(mid, "pause", idempotency_key="pause-op", **CHAT)
    svc.control(mid, "resume", **CHAT)
    again = svc.control(mid, "pause", idempotency_key="pause-op", **CHAT)
    assert again["status"] == "queued"
    with svc.store.connect() as db:
        contents = " ".join(db.iterdump())
    assert key not in contents and CHAT["peer_id"] not in contents


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_worker_rechecks_channel_mapping(svc, monkeypatch, channel):
    kw = dict(CHAT, channel=channel)
    monkeypatch.setenv(f"{channel.upper()}_ACTOR_MAP", CHAT["peer_id"] + ":jonatan")
    mid = svc.start("mock-shop", groups=["recovery"], **kw)["id"]
    monkeypatch.setenv(f"{channel.upper()}_ACTOR_MAP", CHAT["peer_id"] + ":oscar")
    monkeypatch.setattr(specialists, "execute", lambda *a, **k: pytest.fail("revoked"))
    assert svc.wait(mid, **OWNER)["tasks"][0]["code"] == "access_revoked"
    with pytest.raises(MissionError):
        svc.get(mid, **kw)


def test_age_limit_capacity_and_retention(svc):
    mids = [_start(svc) for _ in range(8)]
    with pytest.raises(MissionError):
        _start(svc)
    _change(svc, mids[0], lambda row: row.update(created=time.time() - MAX_AGE - 2))
    svc.store.claim("mock")
    assert svc.get(mids[0], **OWNER)["status"] == "failed"
    with pytest.raises(MissionError):
        svc.control(mids[0], "retry", **OWNER)
    with svc.store.connect(write=True) as db:
        db.execute("UPDATE missions SET updated=0 WHERE id=?", (mids[0],))
        svc.store.maintain(db, time.time() + RETENTION / 2)
    with pytest.raises(MissionError):
        svc.get(mids[0], **OWNER)


def test_lazy_daemon_pickup_after_restart(svc, monkeypatch):
    mid = _start(svc, ["store"])
    seen = threading.Event()
    monkeypatch.setattr(specialists, "execute", lambda *a, **k: seen.set() or OK)
    worker.start_workers()
    assert not worker._POOLS
    monkeypatch.delenv("AZOM_DISABLE_BACKGROUND_WORKERS")
    worker.start_workers()
    assert seen.wait(5)
    worker.shutdown_workers()
    assert svc.get(mid, **OWNER)["status"] == "completed"
    assert not worker._POOLS


def test_cli_preview_start_add_cancel_and_wait(capsys):
    from ecom_ops.cli import main

    def cli(*args):
        assert main(["--mock", "--actor", "jonatan", "ops", "missions", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert cli("plan", "--site", "mock-shop", "--groups", "security")["mode"] == "mock"
    assert not cli("list")["missions"]
    mid = cli("start", "--site", "mock-shop", "--groups", "recovery", "--enqueue")["id"]
    assert cli("pause", mid)["status"] == "paused"
    assert cli("add", mid, "--groups", "health")["status"] == "paused"
    assert cli("resume", mid)["status"] == "completed"
    assert cli("status", mid)["tasks"] == cli("wait", mid)["tasks"]
    assert cli("start", "--site", "mock-shop")["status"] == "completed"
    second = cli("start", "--site", "mock-shop", "--enqueue")["id"]
    assert cli("cancel", second)["status"] == "cancelled"
    assert os.environ["AZOM_USE_MOCK"] == "1"


def test_short_wait_leaves_slow_healthy_step_running(svc, monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def execute(*args, **kw):
        started.set()
        release.wait(5)
        return OK

    monkeypatch.setattr(specialists, "execute", execute)
    mid = _start(svc, ["recovery"])
    try:
        observation = svc.wait(mid, timeout=0.25, **OWNER)
        assert started.wait(1) and observation["status"] == "running"
    finally:
        release.set()
    assert svc.wait(mid, **OWNER)["status"] == "completed"
    assert svc.get(mid, **OWNER)["tasks"][0]["attempts"] == 1


def test_preview_and_checkpoints_pin_registered_pair_and_plan(svc, monkeypatch):
    from dataclasses import replace

    sites = specialists.load_sites(apply_overlay=False)
    preview = svc.plan("mock-shop", groups=["plugins"], **OWNER)
    mid = svc.start(
        "mock-shop", groups=["plugins"], expected_plan_digest=preview["plan_digest"], **OWNER
    )["id"]
    other = _start(svc, ["store"])
    svc.control(other, "pause", **OWNER)
    with pytest.raises(MissionError):
        svc.start(
            "mock-shop", groups=["store"], expected_plan_digest=preview["plan_digest"], **OWNER
        )
    changed = [
        replace(s, canonical_url="https://different.example.org") if s.id == "mock-staging" else s
        for s in sites
    ]
    monkeypatch.setattr(specialists, "load_sites", lambda **kw: changed)
    with pytest.raises(MissionError):
        svc.start(
            "mock-shop", groups=["plugins"], expected_plan_digest=preview["plan_digest"], **OWNER
        )
    with pytest.raises(MissionError):
        svc.control(other, "resume", **OWNER)
    result = svc.wait(mid, **OWNER)
    assert result["status"] == "failed"
    assert _steps(result)["health"]["code"] == "target_changed"


def test_repeated_simultaneous_first_open(tmp_path):
    from ecom_ops.orchestration.store import Store

    with ThreadPoolExecutor(max_workers=12) as pool:
        for i in range(5):
            rendezvous = threading.Barrier(12, timeout=5)

            def open_after_sync(path, rendezvous=rendezvous):
                rendezvous.wait()
                return Store(path)

            stores = list(pool.map(open_after_sync, [tmp_path / str(i)] * 12))
            assert all(not store.has_work("mock") for store in stores)


def test_lost_parent_turn_cannot_persist_new_mission_or_change_a_child(svc):
    from ecom_ops.bot.chat_agent import ChatCancelled
    from ecom_ops.read_scheduler import guard_reads

    def abort():
        raise ChatCancelled()

    existing = _start(svc, ["plugins"])
    with guard_reads(abort):
        with pytest.raises(ChatCancelled):
            _start(svc)
        with pytest.raises(ChatCancelled):
            svc.control(existing, "cancel", **OWNER)
    assert [r["status"] for r in svc.list(**OWNER)] == ["queued"]


def test_exception_while_opening_store_is_sanitized(tmp_path, monkeypatch):
    def fail(*a, **k):
        raise sqlite3.OperationalError("sensitive raw data")

    monkeypatch.setattr(sqlite3, "connect", fail)
    with pytest.raises(MissionError) as err:
        MissionService(tmp_path).list(**OWNER)
    assert "sensitive" not in str(err.value)


def test_expired_paused_snapshot_is_consistent_without_a_daemon(svc):
    mid = _start(svc)
    svc.control(mid, "pause", **OWNER)
    _change(svc, mid, lambda row: row.update(created=time.time() - MAX_AGE - 2))
    old = svc.get(mid, **OWNER)
    assert old["status"] == "failed" and old["available_actions"] == []
    assert old["next_step"].startswith("Starta ett nytt")
    assert old == svc.list(**OWNER)[0] == svc.wait(mid, **OWNER)
    with svc.store.connect() as db:
        assert svc.store.load(db, mid)["status"] == "paused"


def test_runtime_overview_shows_only_aggregate_mission_counts(svc):
    from ecom_ops.runtime_health import collect_runtime_snapshot, format_ops_telegram_summary

    empty = collect_runtime_snapshot()["queues"]["missions"]
    assert not empty["db_present"]
    assert not (svc.base / "missions.sqlite3").exists()
    mid = _start(svc)
    svc.control(mid, "pause", **OWNER)
    _start(svc)
    snap = collect_runtime_snapshot()
    queue = snap["queues"]["missions"]
    assert queue["queued"] == queue["paused"] == 1
    assert "Butiksuppdrag" in format_ops_telegram_summary(snap)
    assert all(value not in json.dumps(queue) for value in (mid, "mock-shop", "jonatan"))
