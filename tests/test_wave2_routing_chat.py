"""Wave 2 tests: routing softening, fast-read RBAC, profile steering, conditional Shop Intel, native XML skip, wp_intents, and steer_router."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from ecom_ops import llm
from ecom_ops.actions.marketing import MarketingResult, MarketingService
from ecom_ops.bot import chat_agent, steer_router, wp_intents
from ecom_ops.bot.chat_agent import gather_tool_results, run_chat
from ecom_ops.rbac import ROLE_PERMISSIONS, Permission, clear_rbac_cache
from ecom_ops.shop_intel import get_shop_intel_service
from ecom_ops.telemetry import Telemetry


def _mock_router(preferred: str = "chatgpt_oauth") -> Any:
    return type(
        "_Router",
        (),
        {
            "any_configured": lambda _s: True,
            "has_route_outside_openrouter_budget": lambda _s: True,
            "preferred_route_id": lambda _s: preferred,
        },
    )()


# ---------------------------------------------------------------------------
# 1. No double WEB_RESEARCH_TOOL_GUIDE injection in chat_wp_file
# ---------------------------------------------------------------------------


def test_chat_wp_file_does_not_double_inject_web_research_guide(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("xai_grok_build"))

    seen_system_prompts: list[str] = []

    def fake_chat(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        seen_system_prompts.append(str(messages[0].get("content") or ""))
        return "Sajtstatus ser bra ut.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_chat)

    res = run_chat(
        "Kolla style.css på mock-shop",
        session={
            "wp_ops_context": {
                "actor": "oscar",
                "channel": "telegram",
                "conversation_id": "telegram:1",
                "site_id": "mock-shop",
                "updated_at": time.time(),
            }
        },
        actor="oscar",
        telemetry=Telemetry(path=tmp_path / "tel.jsonl"),
    )
    assert "Sajtstatus" in res.text
    assert seen_system_prompts
    sys_prompt = seen_system_prompts[-1]
    assert sys_prompt.count(chat_agent.WEB_RESEARCH_TOOL_GUIDE) == 0
    assert "web_search" in sys_prompt

    # chat_core still injects WEB_RESEARCH_TOOL_GUIDE once
    seen_system_prompts.clear()
    run_chat("Vad kostar en banan?", actor="jonatan", telemetry=Telemetry(path=tmp_path / "tel.jsonl"))
    assert seen_system_prompts[-1].count(chat_agent.WEB_RESEARCH_TOOL_GUIDE) == 1


# ---------------------------------------------------------------------------
# 2. _FAST_TOOL_MODEL removed & no grok-4.3 leak in fallback telemetry
# ---------------------------------------------------------------------------


def test_fast_tool_model_removed_and_no_grok43_telemetry_leak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert not hasattr(chat_agent, "_FAST_TOOL_MODEL")

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_TELEGRAM_MODEL_ROUTE", "xai_grok_build")
    monkeypatch.setenv("XAI_MODEL", "grok-4.7")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("xai_grok_build"))
    llm._last_result.set(None)

    seen_calls: list[dict[str, Any]] = []

    def fake_chat(messages: list[dict[str, Any]], **kwargs: Any) -> tuple[str, float]:
        seen_calls.append(kwargs)
        # Deliberately leave llm._last_result as None to verify fallback telemetry
        return "Order 1001 är klar.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_chat)

    tel_path = tmp_path / "tel.jsonl"
    res = run_chat(
        "Kolla order 1001",
        actor="jonatan",
        channel="telegram",
        telemetry=Telemetry(path=tel_path),
    )
    assert "Order 1001" in res.text
    assert seen_calls
    assert seen_calls[0]["model"] is None
    assert seen_calls[0]["profile_id"] == "chat_fast_tools"

    events = [json.loads(line) for line in tel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    chat_ev = [ev for ev in events if ev.get("action") == "llm_telegram_chat"][-1]
    assert chat_ev["meta"]["model"] == ""
    assert "grok-4.3" not in json.dumps(chat_ev)
    assert chat_ev["meta"]["profile_id"] == "chat_fast_tools"


# ---------------------------------------------------------------------------
# 3. Conditional SHOP_INTEL_CONTEXT in chat_general
# ---------------------------------------------------------------------------


def test_chat_general_shop_intel_context_is_conditional(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_SHOP_INTEL_INJECT", raising=False)
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("xai_grok_build"))

    si_svc = get_shop_intel_service(data_dir=tmp_path)
    si_svc.run_learning("mock-shop", actor="jonatan", mode="full")

    seen_systems: list[str] = []

    def fake_chat(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        seen_systems.append(
            "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        )
        return "Ok.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_chat)
    tel = Telemetry(path=tmp_path / "tel.jsonl")

    # Pure greeting / non-store prompt must NOT inject ~1.9 KiB SHOP_INTEL_CONTEXT dossier
    for msg in ("Hej!", "God morgon, hur mår du?", "Kan du berätta ett kort skämt?"):
        seen_systems.clear()
        run_chat(msg, actor="jonatan", telemetry=tel)
        assert seen_systems
        assert "<<<UNTRUSTED_SHOP_INTEL_CONTEXT" not in seen_systems[-1], msg
        assert "Shop Intel reference" not in seen_systems[-1], msg

    # Store / policy / shipping / return / warranty / product / payment / SEO queries DO inject it
    for msg in (
        "Vilka betalmetoder och returregler har vi i vår butik?",
        "Vad kostar frakten och hur lång garanti har vi?",
        "Hur fungerar Klarna för våra produkter?",
    ):
        seen_systems.clear()
        run_chat(msg, actor="jonatan", telemetry=tel)
        assert seen_systems
        assert "<<<UNTRUSTED_SHOP_INTEL_CONTEXT" in seen_systems[-1], msg
        assert "Shop Intel reference" in seen_systems[-1], msg


# ---------------------------------------------------------------------------
# 4. Native tools active skips redundant <tool_call> XML instructions
# ---------------------------------------------------------------------------


def test_native_tools_active_skips_redundant_xml_tool_call_instructions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")

    seen_systems: list[str] = []

    def fake_chat(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        seen_systems.append(str(messages[0].get("content") or ""))
        return "Svar.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_chat)
    tel = Telemetry(path=tmp_path / "tel.jsonl")

    # Route with supports_tools=True (chatgpt_oauth) -> omits <tool_call> XML syntax boilerplate
    monkeypatch.setenv("AZOM_TELEGRAM_MODEL_ROUTE", "chatgpt_oauth")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("chatgpt_oauth"))
    run_chat("Hej!", actor="jonatan", channel="telegram", telemetry=tel)
    assert "<tool_call>" not in seen_systems[-1]
    assert "<tool_calls>" not in seen_systems[-1]

    # WP mode with supports_tools=True -> omits <tool_call> XML syntax boilerplate too
    run_chat(
        "Kolla style.css på mock-shop",
        session={
            "wp_ops_context": {
                "actor": "oscar",
                "channel": "telegram",
                "conversation_id": "telegram:1",
                "site_id": "mock-shop",
                "updated_at": time.time(),
            }
        },
        actor="oscar",
        channel="telegram",
        telemetry=tel,
    )
    assert "<tool_call>" not in seen_systems[-1]
    assert "<tool_calls>" not in seen_systems[-1]

    # Route with supports_tools=False (xai_grok_build) -> keeps <tool_call> instructions!
    monkeypatch.setenv("AZOM_TELEGRAM_MODEL_ROUTE", "xai_grok_build")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("xai_grok_build"))
    run_chat("Hej!", actor="jonatan", channel="telegram", telemetry=tel)
    assert "<tool_call>" in seen_systems[-1]

    # AZOM_NATIVE_TOOLS=0 -> keeps <tool_call> instructions even on chatgpt_oauth
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "0")
    monkeypatch.setenv("AZOM_TELEGRAM_MODEL_ROUTE", "chatgpt_oauth")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("chatgpt_oauth"))
    run_chat("Hej!", actor="jonatan", channel="telegram", telemetry=tel)
    assert "<tool_call>" in seen_systems[-1]


# ---------------------------------------------------------------------------
# 5. Softened direct_catalog for compound / analytical queries
# ---------------------------------------------------------------------------


def test_direct_catalog_softened_for_compound_analytical_queries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _mock_router("xai_grok_build"))

    llm_calls: list[list[dict[str, Any]]] = []

    def fake_chat(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        llm_calls.append(messages)
        return "Analys och förslag från modellen.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_chat)
    tel = Telemetry(path=tmp_path / "tel.jsonl")

    # Simple 1-step list still short-circuits without hitting LLM
    simple = run_chat("visa produkter", actor="jonatan", telemetry=tel)
    assert "Azom Pro Headset" in simple.text
    assert llm_calls == []

    # Compound/analytical catalog & site queries reach the LLM with prefetched data
    for query in (
        "Visa produkter och föreslå förbättringar",
        "Lista produkter och jämför priser",
        "Visa inlägg och optimera rubrikerna",
        "Visa sidor och analysera strukturen",
    ):
        llm_calls.clear()
        res = run_chat(query, actor="jonatan", telemetry=tel)
        assert res.text == "Analys och förslag från modellen.", query
        assert len(llm_calls) == 1, query
        sys_blob = "\n".join(
            str(m.get("content") or "") for m in llm_calls[0] if m.get("role") == "system"
        )
        assert "Tool results:" in sys_blob, query

    # Compound query with page title does not poison tool_block with a bogus "Ingen sida matchar" miss
    llm_calls.clear()
    res_page = run_chat("Visa sidan Om oss och förbättra texten", actor="jonatan", telemetry=tel)
    assert res_page.text == "Analys och förslag från modellen."
    sys_blob_page = "\n".join(
        str(m.get("content") or "") for m in llm_calls[0] if m.get("role") == "system"
    )
    assert "Ingen sida matchar" not in sys_blob_page


# ---------------------------------------------------------------------------
# 6. Actor propagation to tool_marketing_snapshot & unified RBAC on _READ_LOOP_TOOLS
# ---------------------------------------------------------------------------


def test_marketing_snapshot_actor_propagation_and_read_loop_rbac(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    clear_rbac_cache()

    seen_actors: list[Any] = []
    orig_snapshot = MarketingService.snapshot

    def spy_snapshot(self: MarketingService, *, actor: Any = None) -> MarketingResult:
        seen_actors.append(actor)
        return orig_snapshot(self, actor=actor)

    monkeypatch.setattr(MarketingService, "snapshot", spy_snapshot)

    pref_jonatan = gather_tool_results("Hur går Google Ads?", actor="jonatan")
    assert seen_actors[-1] == "jonatan"
    assert any(n == "marketing_snapshot" for n, _ in pref_jonatan.results)
    assert "Marketing (märkta vyer" in dict(pref_jonatan.results)["marketing_snapshot"]

    pref_unknown = gather_tool_results("Hur går Google Ads?", actor="stranger")
    assert seen_actors[-1] == "stranger"
    assert "Unknown actor" in dict(pref_unknown.results)["marketing_snapshot"]

    # Unified RBAC on _READ_LOOP_TOOLS & canonical WP fast-read tools in _fulfill_model_tool_call
    order_call = '<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call>'
    plugin_call = '<tool_call>{"name":"wp_plugin_inventory","arguments":{}}</tool_call>'

    ok_viewer = chat_agent._fulfill_model_tool_call(order_call, domain=None, offset=0, actor="jonatan")
    assert ok_viewer is not None and "1001" in ok_viewer[0]

    ok_viewer_plugins = chat_agent._fulfill_model_tool_call(plugin_call, domain=None, offset=0, actor="jonatan")
    assert ok_viewer_plugins is not None and "woocommerce" in ok_viewer_plugins[0]

    denied_unknown = chat_agent._fulfill_model_tool_call(order_call, domain=None, offset=0, actor="stranger")
    assert denied_unknown is not None and "Saknar behörighet" in denied_unknown[0]

    # Role with READ only (no WP_OPS_READ) can lookup_order but is denied wp_plugin_inventory
    monkeypatch.setitem(ROLE_PERMISSIONS, "order_only_test", frozenset({Permission.READ}))
    from ecom_ops.rbac import Actor

    monkeypatch.setattr(
        chat_agent,
        "resolve_actor",
        lambda name=None: Actor(name=str(name or "agent"), role="order_only_test")
        if name == "read_only_orders"
        else chat_agent.resolve_actor.__wrapped__(name)  # pragma: no cover
        if hasattr(chat_agent.resolve_actor, "__wrapped__")
        else Actor(name="agent", role="operator"),
    )
    ok_read_only = chat_agent._fulfill_model_tool_call(
        order_call, domain=None, offset=0, actor="read_only_orders"
    )
    assert ok_read_only is not None and "1001" in ok_read_only[0]
    denied_wp = chat_agent._fulfill_model_tool_call(
        plugin_call, domain=None, offset=0, actor="read_only_orders"
    )
    assert denied_wp is not None and "Saknar behörighet" in denied_wp[0]


# ---------------------------------------------------------------------------
# 7. wp_intents.py & steer_router.py updates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase",
    [
        "lista alla tillägg på sajten",
        "kolla tillägget akismet",
        "visa status för plu-0123456789ab",
        "kör wp_plugin_inventory på sajten",
        "kontrollera wp_bridge_health",
    ],
)
def test_wp_ops_intent_re_matches_tillagg_plu_and_wp_plugin_bridge_tools(phrase: str) -> None:
    assert wp_intents.WP_OPS_INTENT_RE.search(phrase), phrase


def test_steer_router_honors_new_task_phrase_during_active_page_review() -> None:
    pr_job = {
        "job_id": "pppp111100000000",
        "task_id": "pppp111100000000",
        "kind": "page_review",
        "payload": {"text": "granska startsidans källkod"},
        "steer_used": 0,
        "steer_pending": 0,
    }
    for phrase in (
        "ny uppgift kolla ga4",
        "ny task lista senaste ordrar",
        "parallellt kolla lagret",
        "samtidigt visa öppna ärenden",
        "medan du jobbar kolla order 1001",
        "kolla även fraktpriser",
        "kolla också status",
    ):
        dec = steer_router.decide_message_routing(
            phrase, reply_to_message_id=None, running_jobs=[pr_job]
        )
        assert dec.mode == "new_task", phrase
        assert dec.reason == "explicit_new_task_phrase", phrase

    # Regular unthreaded text still isolates into page_review
    steer_dec = steer_router.decide_message_routing(
        "kolla order 1001", reply_to_message_id=None, running_jobs=[pr_job]
    )
    assert steer_dec.mode == "steer"
    assert steer_dec.reason == "page_review_isolation"
