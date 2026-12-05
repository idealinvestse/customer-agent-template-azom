"""BH-13: auto-send counter, flags and actor map fail closed; writes are atomic."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from ecom_ops import feature_flags as ff
from ecom_ops.bot import actors
from ecom_ops.cases import auto_send as aso
from ecom_ops.cases.auto_send import AutoSendDayCounter


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        '{"date": "2020-01-0',
        "[]",
        '{"date": "TODAY", "count": "abc"}',
        '{"date": "TODAY", "count": -3}',
        '{"date": "TODAY", "count": null}',
    ],
)
def test_corrupt_counter_means_cap_reached(tmp_path, content, caplog):
    path = tmp_path / "auto_send_day_count.json"
    ctr = AutoSendDayCounter(path)
    path.write_text(content.replace("TODAY", ctr._today()), encoding="utf-8")
    caplog.set_level(logging.WARNING)
    assert ctr.count_today() >= aso.COUNTER_CORRUPT_SENTINEL
    assert ctr.cap_reached(10_000) is True
    assert caplog.text  # logged


def test_corrupt_counter_blocks_explain_auto_send(tmp_path):
    from ecom_ops.cases.suggest import CasesAiConfig

    path = tmp_path / "c.json"
    path.write_text("{", encoding="utf-8")
    cfg = CasesAiConfig(
        suggest_approve_categories=(),
        suggest_approve_min_confidence=0.5,
        suggest_approve_require_order_id=False,
        never_suggest_categories=(),
        auto_send_enabled=True,
        auto_send_categories=("order_status",),
        auto_send_min_confidence=0.1,
        max_auto_sends_per_day=5,
        kill_switch_env="AZOM_TEST_NO_SUCH_KILL",
    )
    eligible, reason = aso.explain_auto_send(
        category="order_status",
        confidence=0.99,
        order_id="1234",
        escalated=False,
        auto_sends_today=AutoSendDayCounter(path).count_today(),
        config=cfg,
    )
    assert (eligible, reason) == (False, "daily_cap")


def test_increment_does_not_heal_corrupt_counter(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{", encoding="utf-8")
    ctr = AutoSendDayCounter(path)
    assert ctr.increment() >= aso.COUNTER_CORRUPT_SENTINEL
    assert path.read_text(encoding="utf-8") == "{"


def test_missing_counter_is_zero_and_increments(tmp_path):
    ctr = AutoSendDayCounter(tmp_path / "sub" / "c.json")
    assert ctr.count_today() == 0
    assert ctr.increment() == 1
    assert ctr.count_today() == 1


def test_counter_write_failure_keeps_old_file(tmp_path, monkeypatch):
    path = tmp_path / "c.json"
    ctr = AutoSendDayCounter(path)
    ctr.increment()
    before = path.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("replace failed")

    monkeypatch.setattr("ecom_ops.model_router.store._replace_with_retry", boom)
    with pytest.raises(OSError):
        ctr.increment()
    assert path.read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == ["c.json"]  # no stray tmp


def test_unreadable_flag_file_disables_all_flags(tmp_path, caplog):
    (tmp_path / "feature_flags.json").write_text('{"flags": {', encoding="utf-8")
    ff.clear_feature_flags_cache()
    caplog.set_level(logging.WARNING)
    got = ff._load_overrides_map(tmp_path)
    assert got and set(got) == set(ff.TOGGLEABLE_FEATURE_FLAGS)
    assert not any(got.values())
    assert "disabled" in caplog.text
    ff.clear_feature_flags_cache()


def test_malformed_flag_structure_disables_flags(tmp_path):
    (tmp_path / "feature_flags.json").write_text('["x"]', encoding="utf-8")
    ff.clear_feature_flags_cache()
    assert not any(ff._load_overrides_map(tmp_path).values())
    ff.clear_feature_flags_cache()


def test_missing_flag_file_inherits_defaults(tmp_path):
    ff.clear_feature_flags_cache()
    assert ff._load_overrides_map(tmp_path) == {}


def test_valid_flag_file_still_loads(tmp_path):
    key = sorted(ff.TOGGLEABLE_FEATURE_FLAGS)[0]
    (tmp_path / "feature_flags.json").write_text(
        json.dumps({"flags": {key: True}}), encoding="utf-8"
    )
    ff.clear_feature_flags_cache()
    assert ff._load_overrides_map(tmp_path) == {key: True}
    ff.clear_feature_flags_cache()


@pytest.fixture
def access_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")  # mock would normally default to "jonatan"
    monkeypatch.delenv("TELEGRAM_ACTOR_MAP", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    return tmp_path


def test_corrupt_telegram_access_denies_even_in_mock(access_env):
    assert actors.resolve_channel_actor("telegram", "123456") == "jonatan"  # baseline
    (access_env / "telegram_access.json").write_text("{not json", encoding="utf-8")
    assert actors.telegram_access_store_untrusted() is True
    with pytest.raises(actors.TelegramActorDenied):
        actors.resolve_channel_actor("telegram", "123456")
    assert actors.channel_peer_allowed("telegram", "123456") is False


def test_non_dict_telegram_access_denies(access_env):
    (access_env / "telegram_access.json").write_text("[]", encoding="utf-8")
    with pytest.raises(actors.TelegramActorDenied):
        actors.resolve_channel_actor("telegram", "123456")


def test_valid_telegram_access_still_works(access_env):
    (access_env / "telegram_access.json").write_text(
        json.dumps({"actors": {"oscar": ["123456"]}}), encoding="utf-8"
    )
    assert actors.telegram_access_store_untrusted() is False
    assert actors.resolve_channel_actor("telegram", "123456") == "oscar"


def _spy(monkeypatch):
    import ecom_ops.model_router.store as store

    calls: list[Path] = []
    real = store.atomic_write_text

    def spy(path, text, **kw):
        calls.append(Path(path))
        return real(path, text, **kw)

    monkeypatch.setattr(store, "atomic_write_text", spy)
    return calls


def test_last_case_poll_uses_atomic_writer(tmp_path, monkeypatch):
    calls = _spy(monkeypatch)
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    from ecom_ops.ops_status import write_last_case_poll

    path = write_last_case_poll(ok=True, created=2)
    assert calls == [path]
    assert json.loads(path.read_text(encoding="utf-8"))["created"] == 2


def test_messenger_mids_use_atomic_writer(tmp_path, monkeypatch):
    calls = _spy(monkeypatch)
    from ecom_ops.bot.messenger_adapter import mid_already_seen

    assert mid_already_seen(tmp_path, "m-1") is False
    assert mid_already_seen(tmp_path, "m-1") is True
    assert calls and all(p.name == "messenger_mids.json" for p in calls)


def test_suggest_store_uses_atomic_writer(tmp_path, monkeypatch):
    calls = _spy(monkeypatch)
    from ecom_ops.marketing.suggest_store import MarketingSuggestStore

    store = MarketingSuggestStore(tmp_path / "s.jsonl")
    store._write_all([])
    assert calls == [tmp_path / "s.jsonl"]


def test_retention_purge_uses_atomic_writer_and_keeps_old_on_failure(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from ecom_ops.cases.retention import purge_jsonl

    path = tmp_path / "e.jsonl"
    old = json.dumps({"created_at": "2000-01-01T00:00:00+00:00"})
    new = json.dumps({"created_at": datetime.now(UTC).isoformat()})
    path.write_text(old + "\n" + new + "\n", encoding="utf-8")
    original = path.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("replace failed")

    monkeypatch.setattr("ecom_ops.model_router.store._replace_with_retry", boom)
    with pytest.raises(OSError):
        purge_jsonl(path, retention_days=30)
    assert path.read_text(encoding="utf-8") == original
    monkeypatch.undo()
    assert purge_jsonl(path, retention_days=30) == 1
    assert path.read_text(encoding="utf-8").strip() == new
