"""Tests for Telegram stability, WAL checkpointing, payload compaction, and arg normalization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.telegram_transport import PerChatRateLimiter, TelegramApiError
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.tools.arg_normalizer import normalize_tool_arguments
from ecom_ops.wp_ops.tools.loop_state import (
    TURN_IMMUTABLE_READ_TOOLS,
    _compact_oversized_payload,
)
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY


def _setup_wp_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(repo_root / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    clear_rbac_cache()


def test_safe_api_retries_transient_502_on_idempotent_methods_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Idempotent editMessageText retries once on 502; sendMessage does not."""
    monkeypatch.setattr(bot_main.time, "sleep", lambda _s: None)
    attempts = {"editMessageText": 0, "sendMessage": 0}

    def fake_api(_token, method, **_params):
        attempts[method] = attempts.get(method, 0) + 1
        if method == "editMessageText" and attempts["editMessageText"] == 1:
            raise TelegramApiError(502, "Bad Gateway", method=method)
        if method == "sendMessage":
            raise TelegramApiError(502, "Bad Gateway", method=method)
        return {"ok": True, "result": {"message_id": 99}}

    monkeypatch.setattr(bot_main, "_api", fake_api)
    turn = bot_main._LiveTelegramTurn("tok", 42, rate_limiter=PerChatRateLimiter(), heartbeat_interval=0)
    try:
        edit_res = turn._safe_api("editMessageText", chat_id=42, message_id=10, text="Updated")
        assert edit_res.get("ok") is True
        assert attempts["editMessageText"] == 2

        send_res = turn._safe_api("sendMessage", chat_id=42, text="Final")
        assert send_res == {}
        assert attempts["sendMessage"] == 1
    finally:
        turn.fail()


def test_telegram_job_store_wal_autocheckpoint_and_purge_truncate(tmp_path: Path) -> None:
    """JobStore configures wal_autocheckpoint=200 and purge runs TRUNCATE checkpoint."""
    db_path = tmp_path / "telegram_jobs.sqlite3"
    store = TelegramJobStore(db_path)

    with store._connection() as con:
        auto = con.execute("PRAGMA wal_autocheckpoint").fetchone()
    assert auto is not None and int(auto[0]) == 200

    for idx in range(1, 25):
        store.accept_update({"update_id": idx, "message": {"message_id": idx, "chat": {"id": 42}, "text": f"msg {idx}"}})
        job = store.claim_next()
        assert job is not None
        store.complete_job(job["job_id"], {"text": "x" * 2000}, state="completed")

    wal_path = tmp_path / "telegram_jobs.sqlite3-wal"
    busy, _log, _ck = store.checkpoint_wal("TRUNCATE")
    assert busy == 0
    assert (not wal_path.exists()) or wal_path.stat().st_size == 0
    assert store.purge(retention_seconds=60) >= 0
    assert (not wal_path.exists()) or wal_path.stat().st_size == 0


def test_compact_oversized_payload_handles_deep_nested_structures() -> None:
    """Oversized nested ok=True payloads (like wp_inspect_element) compact cleanly instead of failing."""
    big = {
        "ok": True,
        "site_id": "azom-dk",
        "plan_id": "wr-1234567890ab",
        "elements": [
            {
                "selector": f".card-{i}",
                "computed_styles": {f"prop_{j}": "value-" + ("x" * 180) for j in range(25)},
                "attributes": {"data-long": "y" * 600},
            }
            for i in range(40)
        ],
        "meta": {"deep": {"notes": ["note-" + ("z" * 400) for _ in range(30)]}},
    }
    raw_size = len(json.dumps(big, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert raw_size > 28_672

    res = _compact_oversized_payload(big, 28_672)
    assert res is not None
    compacted, _encoded, size = res
    assert size <= 28_672
    assert compacted["ok"] is True
    assert compacted["site_id"] == "azom-dk"
    assert compacted["truncated"] is True


def test_arg_normalizer_and_active_theme_tree_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Covers top prod InvalidToolArguments patterns and expanded TURN_IMMUTABLE_READ_TOOLS."""
    _setup_wp_mock(tmp_path, monkeypatch)
    theme_dir = tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child"
    (theme_dir / "woocommerce" / "checkout").mkdir(parents=True, exist_ok=True)
    (theme_dir / "style.css").write_text("/* Theme Name: Azom Child\nTemplate: parent-base\n*/\n", encoding="utf-8")
    (theme_dir / "woocommerce" / "checkout" / "thankyou.php").write_text("<?php\n", encoding="utf-8")

    # 1. wp_template_hierarchy path -> woo_order_confirmation + order-received
    hier_args = normalize_tool_arguments(
        "wp_template_hierarchy",
        {"path": "/checkout/order-received/"},
        TOOL_REGISTRY["wp_template_hierarchy"].schema,
    )
    assert hier_args == {"slug": "order-received", "context": "woo_order_confirmation"}

    # 2. wp_list_component_tree alias dir -> path + omitting kind/slug uses active theme
    tree_args = normalize_tool_arguments(
        "wp_list_component_tree",
        {"dir": "woocommerce"},
        TOOL_REGISTRY["wp_list_component_tree"].schema,
    )
    assert tree_args == {"path": "woocommerce"}

    tools = WpAgentTools()
    tree_res = tools.execute("wp_list_component_tree", {"site_id": "mock-shop", "dir": "woocommerce"}, actor="oscar")
    assert tree_res.data["ok"] is True
    assert any(e.get("name") == "checkout" for e in (tree_res.data.get("entries") or []))

    # 3. wp_code_index aliases
    code_args = normalize_tool_arguments(
        "wp_code_index",
        {"component_kind": "theme", "theme": "azom-child", "file_path": "woocommerce/checkout/thankyou.php", "pattern": "order"},
        TOOL_REGISTRY["wp_code_index"].schema,
    )
    assert code_args == {
        "kind": "theme",
        "slug": "azom-child",
        "path": "woocommerce/checkout/thankyou.php",
        "query": "order",
    }

    # 4. Expanded TURN_IMMUTABLE_READ_TOOLS
    for expected in (
        "wp_bridge_health",
        "wp_vps_health",
        "wp_mu_plugins_and_dropins",
        "wp_list_translations",
        "wp_change_history",
    ):
        assert expected in TURN_IMMUTABLE_READ_TOOLS
