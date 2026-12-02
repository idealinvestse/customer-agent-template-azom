"""Wave 4 tail Phase 2 tests: hard removal of the 7 shadow tools & canonical wp_* migration."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot import change_clarifier, chat_agent, chat_stream, wp_turn
from ecom_ops.bot.progress_events import ProgressEvent, mark_event_consumer
from ecom_ops.rbac import ROLE_PERMISSIONS, Actor, Permission, clear_rbac_cache
from ecom_ops.research.tools import RESEARCH_TOOL_NAMES
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY

_SHADOW_TOOL_NAMES = (
    "list_products",
    "show_product",
    "list_pages",
    "show_page",
    "show_site",
    "list_themes",
    "list_plugins",
)

_CANONICAL_FAST_READ_NAMES = (
    "wp_list_products",
    "wp_get_product",
    "wp_list_pages",
    "wp_get_page",
    "wp_site_status",
    "wp_theme_overview",
    "wp_plugin_inventory",
)


def _tool_call(name: str, arguments: dict[str, Any] | None = None) -> str:
    return f"<tool_call>{json.dumps({'name': name, 'arguments': arguments or {}})}</tool_call>"


def _make_chat_core_state() -> wp_turn.WpTurnState:
    return wp_turn.WpTurnState(
        wp_ops_context=None,
        has_wp_site_context=False,
        prior_active_review=None,
        explicit_site_id="",
        site_id="",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=False,
        has_vision_wp_intent=False,
        inbound_images=[],
        valid_images=[],
        auto_attached_images=False,
        active_wp_review_out=None,
        clarify_ctx_wp_code=False,
        clarify_ctx_wp_drift=False,
        has_wp_code_intent=False,
        has_wp_drift_intent=False,
        prompt_mode="chat_core",
        default_profile_id="chat_general",
    )


def test_shadow_tools_removed_from_allowlists_schemas_and_clarifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shadow_set = set(_SHADOW_TOOL_NAMES)
    assert chat_agent._READ_LOOP_TOOLS == frozenset(
        {"lookup_order", "list_recent_orders", "list_posts", "show_post"}
    )
    assert shadow_set.isdisjoint(chat_agent._READ_LOOP_TOOLS)
    assert shadow_set.isdisjoint(chat_agent._READ_LOOP_TOOL_PERMISSIONS)
    assert shadow_set.isdisjoint(chat_agent._MODEL_TOOL_LABELS)
    assert shadow_set.isdisjoint(change_clarifier._BARE_CHAT_TOOL_NAMES)

    known = change_clarifier.known_tool_names()
    assert shadow_set.isdisjoint(known)
    assert set(_CANONICAL_FAST_READ_NAMES).issubset(known)

    assert len(wp_turn._FAST_READ_TOOL_SCHEMAS) == 4
    fast_names = {s["name"] for s in wp_turn._FAST_READ_TOOL_SCHEMAS}
    assert fast_names == {"lookup_order", "list_recent_orders", "list_posts", "show_post"}
    assert shadow_set.isdisjoint(fast_names)

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    fast_native = wp_turn.resolve_fast_read_native_tools()
    assert fast_native is not None
    fast_native_names = {s["name"] for s in fast_native}
    assert len(fast_native) == 11
    assert fast_native_names == fast_names | set(_CANONICAL_FAST_READ_NAMES)
    assert shadow_set.isdisjoint(fast_native_names)

    non_wp_native = wp_turn.resolve_non_wp_read_native_tools(include_fast_reads=True)
    assert non_wp_native is not None
    non_wp_names = {s["name"] for s in non_wp_native}
    assert non_wp_names == set(RESEARCH_TOOL_NAMES) | fast_names | set(_CANONICAL_FAST_READ_NAMES)
    assert shadow_set.isdisjoint(non_wp_names)

    core_state = _make_chat_core_state()
    assert wp_turn.resolve_native_tools(core_state) is None
    core_fast = wp_turn.resolve_native_tools(core_state, include_fast_reads=True)
    assert core_fast is not None
    assert {s["name"] for s in core_fast} == fast_names | set(_CANONICAL_FAST_READ_NAMES)

    for cname in _CANONICAL_FAST_READ_NAMES:
        assert cname in TOOL_REGISTRY
    assert "Tillåtna läsningar:" in wp_turn.CHAT_CORE_POLICY
    for shadow in _SHADOW_TOOL_NAMES:
        assert not re.search(rf"\b{re.escape(shadow)}\b", wp_turn.CHAT_CORE_POLICY)
        assert not re.search(rf"\b{re.escape(shadow)}\b", wp_turn.CHAT_RUNTIME_POLICY)


@pytest.mark.parametrize(
    ("shadow_name", "args"),
    [
        ("list_products", {"search": "carplay"}),
        ("show_product", {"product_id": 501}),
        ("list_pages", {}),
        ("show_page", {"page_id": 2}),
        ("show_site", {}),
        ("list_themes", {}),
        ("list_plugins", {}),
    ],
)
def test_fulfill_model_tool_call_rejects_removed_shadow_names(
    monkeypatch: pytest.MonkeyPatch,
    shadow_name: str,
    args: dict[str, Any],
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    assert (
        chat_agent._fulfill_model_tool_call(
            _tool_call(shadow_name, args),
            domain=None,
            offset=0,
            actor="oscar",
        )
        is None
    )
    assert (
        chat_agent._fulfill_model_tool_call(
            json.dumps({"name": shadow_name, "arguments": args}),
            domain=None,
            offset=0,
            actor="oscar",
        )
        is None
    )


def test_fulfill_canonical_fast_read_tools_mock_rest_and_registered_site(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    clear_rbac_cache()

    # 1. Mock/Woo-WP REST bridge (without site_id)
    cases: list[tuple[str, dict[str, Any], str]] = [
        ("wp_list_products", {"limit": 5}, "501"),
        ("wp_get_product", {"product_id": 501}, "Azom Pro Headset"),
        ("wp_list_pages", {"per_page": 5}, "Om oss"),
        ("wp_get_page", {"page_id": 2}, "Om oss"),
        ("wp_site_status", {}, "Azom"),
        ("wp_theme_overview", {}, "twentytwentyfive"),
        ("wp_plugin_inventory", {}, "woocommerce"),
    ]
    for name, args, expected_substr in cases:
        res = chat_agent._fulfill_model_tool_call(
            _tool_call(name, args),
            domain=None,
            offset=0,
            actor="jonatan",
        )
        assert res is not None, name
        assert expected_substr in res[0], (name, res[0])

    # 2. Registered site via WpAgentTools (with site_id)
    site_cases: list[tuple[str, dict[str, Any], str]] = [
        ("wp_list_products", {"site_id": "mock-shop", "limit": 2}, "products"),
        ("wp_get_product", {"site_id": "mock-shop", "product_id": 501}, "product"),
        ("wp_list_pages", {"site_id": "mock-shop", "per_page": 2}, "pages"),
        ("wp_get_page", {"site_id": "mock-shop", "page_id": 2}, "page"),
        ("wp_site_status", {"site_id": "mock-shop"}, "mock-shop"),
        ("wp_theme_overview", {"site_id": "mock-shop"}, "twentytwentyfive"),
        ("wp_plugin_inventory", {"site_id": "mock-shop"}, "woocommerce"),
    ]
    for name, args, expected_key in site_cases:
        res = chat_agent._fulfill_model_tool_call(
            _tool_call(name, args),
            domain=None,
            offset=0,
            actor="jonatan",
        )
        assert res is not None, name
        parsed = json.loads(res[0])
        assert parsed.get("ok") is True, (name, parsed)
        assert expected_key in res[0], (name, parsed)


def test_canonical_fast_read_rbac_enforcement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    clear_rbac_cache()

    # Unknown actor denied for all 7
    for name in _CANONICAL_FAST_READ_NAMES:
        denied = chat_agent._fulfill_model_tool_call(
            _tool_call(name, {"product_id": 501} if name == "wp_get_product" else {"page_id": 2} if name == "wp_get_page" else {}),
            domain=None,
            offset=0,
            actor="stranger",
        )
        assert denied is not None and "Saknar behörighet" in denied[0], name

    # Role with READ only (no WP_OPS_READ) allowed catalog/page reads, denied WP ops reads
    monkeypatch.setitem(ROLE_PERMISSIONS, "read_only_catalog_test", frozenset({Permission.READ}))
    monkeypatch.setattr(
        chat_agent,
        "resolve_actor",
        lambda name=None: Actor(name=str(name or "agent"), role="read_only_catalog_test")
        if name == "catalog_reader"
        else Actor(name="agent", role="operator"),
    )

    for allowed_name, args in (
        ("wp_list_products", {"limit": 2}),
        ("wp_get_product", {"product_id": 501}),
        ("wp_list_pages", {"per_page": 2}),
        ("wp_get_page", {"page_id": 2}),
    ):
        ok = chat_agent._fulfill_model_tool_call(
            _tool_call(allowed_name, args),
            domain=None,
            offset=0,
            actor="catalog_reader",
        )
        assert ok is not None and "Saknar behörighet" not in ok[0], allowed_name

    for wp_only_name in ("wp_site_status", "wp_theme_overview", "wp_plugin_inventory"):
        denied = chat_agent._fulfill_model_tool_call(
            _tool_call(wp_only_name, {}),
            domain=None,
            offset=0,
            actor="catalog_reader",
        )
        assert denied is not None and "Saknar behörighet" in denied[0], wp_only_name


def test_fast_read_loop_and_outcome_inspection_with_canonical_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    rounds = {"n": 0}
    events: list[ProgressEvent] = []

    def fake_complete(_msgs: list[dict[str, str]]) -> tuple[str, float]:
        rounds["n"] += 1
        if rounds["n"] == 1:
            return (
                '<tool_calls>[{"name":"wp_list_products","arguments":{"limit":2}},'
                '{"name":"wp_plugin_inventory","arguments":{}}]</tool_calls>',
                0.0,
            )
        return "Produkter och plugins hämtade.", 0.0

    text, _cost, _shown = chat_agent._run_fast_read_loop(
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "visa produkter och plugins"}],
        tool_bits=[],
        complete_fast=fake_complete,
        domain=None,
        offset=0,
        on_progress=mark_event_consumer(lambda ev: events.append(ev)),
        on_text_reset=None,
        started_at=time.monotonic(),
        actor="jonatan",
    )
    assert text == "Produkter och plugins hämtade."
    completed_tools = {ev.tool for ev in events if ev.phase == "completed"}
    assert {"wp_list_products", "wp_plugin_inventory"}.issubset(completed_tools)

    ok_prod, sum_prod = chat_stream._inspect_tool_outcome(
        "wp_list_products",
        json.dumps({"ok": True, "products": [{"id": 1}, {"id": 2}]}),
    )
    assert ok_prod is True and sum_prod == "2 produkter"
    ok_plug, sum_plug = chat_stream._inspect_tool_outcome(
        "wp_plugin_inventory",
        json.dumps({"ok": True, "plugins": [{"slug": "woocommerce"}]}),
    )
    assert ok_plug is True and sum_plug == "1 plugins"
