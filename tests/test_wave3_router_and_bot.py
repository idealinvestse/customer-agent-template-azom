"""Wave 3 tests: opt-in native tools, parallel fast-read loop, pre-clarify rail, and idle SQLite zero-churn."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import responses as rsps_mod

from ecom_ops import llm
from ecom_ops.bot import chat_agent, wp_turn
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.progress_events import ProgressEvent, mark_event_consumer
from ecom_ops.model_router.base import ModelRequest, ModelResult, RouteCapabilities
from ecom_ops.model_router.openai_chatgpt import (
    RESPONSES_URL,
    OpenAIChatGPTOAuthRoute,
    build_responses_payload,
)
from ecom_ops.model_router.openrouter import OPENROUTER_URL, OpenRouterRoute
from ecom_ops.model_router.router import ModelRouter, reset_model_router
from ecom_ops.model_router.store import ModelSession
from ecom_ops.model_router.xai_api_key import XAI_CHAT_URL, XaiApiKeyRoute
from ecom_ops.model_router.xai_grok_build import XaiGrokBuildRoute
from ecom_ops.research.models import ResearchSpec
from ecom_ops.research.store import ResearchStore

SAMPLE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "lookup_order",
        "description": "Look up one WooCommerce order.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    }
]


def _seed_chatgpt_session(route: OpenAIChatGPTOAuthRoute) -> None:
    route.store.save(
        ModelSession(
            provider="openai",
            account_id="default",
            client_id="app-client-123",
            access_token="tok-access-123",
            refresh_token="tok-refresh-123",
            expires_at=time.time() + 3600,
            earliest_refresh_at=time.time() + 1800,
            generation=1,
        )
    )


def _responses_sse_bytes(events: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(ev)}\n\n" for ev in events]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Opt-in Native Structured Tool Calling (AZOM_NATIVE_TOOLS=0 vs 1)
# ---------------------------------------------------------------------------


def test_native_tools_disabled_payloads_byte_identical(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "0")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("XAI_API_KEY", "xai-key")
    reset_model_router()

    req_none = ModelRequest(
        messages=[
            {"role": "system", "content": "Du är Azom."},
            {"role": "user", "content": "Hej"},
        ],
        reasoning_effort="low",
    )
    chatgpt_payload = build_responses_payload(req_none, "gpt-5.2")
    assert "tools" not in chatgpt_payload
    assert "tool_choice" not in chatgpt_payload
    assert chatgpt_payload == {
        "model": "gpt-5.2",
        "input": [{"role": "user", "content": "Hej"}],
        "stream": True,
        "store": False,
        "max_output_tokens": 400,
        "instructions": "Du är Azom.",
        "reasoning": {"effort": "low"},
    }

    # OpenRouter and xAI payloads when tools=None
    or_route = OpenRouterRoute()
    xai_route = XaiApiKeyRoute()
    with rsps_mod.RequestsMock() as rsps:
        rsps.add(
            rsps_mod.POST,
            OPENROUTER_URL,
            json={"choices": [{"message": {"content": "Hej!"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
            status=200,
        )
        rsps.add(
            rsps_mod.POST,
            XAI_CHAT_URL,
            json={"choices": [{"message": {"content": "Hej!"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
            status=200,
        )
        or_res = or_route.complete(req_none)
        xai_res = xai_route.complete(req_none)

        or_sent = json.loads(rsps.calls[0].request.body)
        xai_sent = json.loads(rsps.calls[1].request.body)
        assert "tools" not in or_sent
        assert "tool_choice" not in or_sent
        assert "tools" not in xai_sent
        assert "tool_choice" not in xai_sent
        assert or_res.tool_calls == []
        assert xai_res.tool_calls == []

    # llm.chat_completion strips tools when AZOM_NATIVE_TOOLS=0
    captured_reqs: list[ModelRequest] = []

    class _CapRoute:
        provider = "openrouter"
        route_id = "openrouter_api_key"
        capabilities = RouteCapabilities(supports_tools=True)

        def is_configured(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"route_id": self.route_id}

        def complete(self, request: ModelRequest, *, telemetry=None) -> ModelResult:
            captured_reqs.append(request)
            return ModelResult(content="ok", provider=self.provider, route_id=self.route_id, model="m")

    monkeypatch.setattr(llm, "get_model_router", lambda: type("_R", (), {"complete": lambda _s, req, telemetry=None: _CapRoute().complete(req)})())
    llm.chat_completion([{"role": "user", "content": "hej"}], tools=SAMPLE_TOOLS, tool_choice="auto")
    assert len(captured_reqs) == 1
    assert captured_reqs[0].tools is None
    assert captured_reqs[0].tool_choice is None


def test_route_capabilities_and_router_strips_tools_for_grok_build(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_MODEL_ROUTE_ORDER", "xai_grok_build")
    reset_model_router()

    assert OpenAIChatGPTOAuthRoute.capabilities.supports_tools is True
    assert OpenRouterRoute.capabilities.supports_tools is True
    assert XaiApiKeyRoute.capabilities.supports_tools is True
    assert XaiGrokBuildRoute.capabilities.supports_tools is False

    seen: list[ModelRequest] = []

    class _FakeGrok:
        provider = "xai"
        route_id = "xai_grok_build"
        capabilities = XaiGrokBuildRoute.capabilities

        def is_configured(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"route_id": self.route_id}

        def complete(self, request: ModelRequest, *, telemetry=None) -> ModelResult:
            seen.append(request)
            return ModelResult(content="ok", provider="xai", route_id="xai_grok_build", model="grok-4")

    router = ModelRouter()
    router.grok_build = _FakeGrok()  # type: ignore[assignment]
    router.complete(ModelRequest(messages=[{"role": "user", "content": "hej"}], tools=SAMPLE_TOOLS, tool_choice="auto"))
    assert len(seen) == 1
    assert seen[0].tools is None
    assert seen[0].tool_choice is None


def test_openai_chatgpt_native_tools_and_400_unsupported_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    route = OpenAIChatGPTOAuthRoute()
    _seed_chatgpt_session(route)

    req = ModelRequest(
        messages=[{"role": "user", "content": "Kolla order 1001"}],
        tools=SAMPLE_TOOLS,
        tool_choice="auto",
    )

    sse_tool_body = _responses_sse_bytes(
        [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "lookup_order", "arguments": ""},
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "delta": '{"order_id":',
            },
            {
                "type": "response.function_call_arguments.done",
                "item_id": "fc_1",
                "name": "lookup_order",
                "arguments": '{"order_id":"1001"}',
            },
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_1",
                            "name": "lookup_order",
                            "arguments": '{"order_id":"1001"}',
                        }
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 6, "total_tokens": 16},
                },
            },
        ]
    )

    with rsps_mod.RequestsMock() as rsps:
        rsps.add(
            rsps_mod.POST,
            RESPONSES_URL,
            body=sse_tool_body,
            status=200,
            content_type="text/event-stream",
        )
        res = route.complete(req)
        sent = json.loads(rsps.calls[0].request.body)
        assert sent["tools"] == SAMPLE_TOOLS
        assert sent["tool_choice"] == "auto"
        assert res.tool_calls == [{"id": "call_1", "name": "lookup_order", "arguments": {"order_id": "1001"}}]
        assert "<tool_call>" in res.content
        assert "lookup_order" in res.content

    # HTTP 400 unsupported_parameter for tools retries without tools/tool_choice
    sse_text_body = _responses_sse_bytes(
        [
            {"type": "response.output_text.delta", "delta": "Fallback svar"},
            {"type": "response.completed", "response": {"usage": {"input_tokens": 5, "output_tokens": 3}}},
        ]
    )
    with rsps_mod.RequestsMock() as rsps:
        rsps.add(
            rsps_mod.POST,
            RESPONSES_URL,
            json={"error": {"code": "unsupported_parameter", "param": "tools"}},
            status=400,
        )
        rsps.add(
            rsps_mod.POST,
            RESPONSES_URL,
            body=sse_text_body,
            status=200,
            content_type="text/event-stream",
        )
        res = route.complete(req)
        assert len(rsps.calls) == 2
        first_body = json.loads(rsps.calls[0].request.body)
        second_body = json.loads(rsps.calls[1].request.body)
        assert "tools" in first_body
        assert "tools" not in second_body
        assert "tool_choice" not in second_body
        assert res.content == "Fallback svar"
        assert res.tool_calls == []


def test_openrouter_and_xai_native_tools_and_llm_threading(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("XAI_API_KEY", "xai-key")
    monkeypatch.setenv("AZOM_MODEL_ROUTE_ORDER", "openrouter,xai_api_key")
    reset_model_router()

    expected_chat_tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup_order",
                "description": "Look up one WooCommerce order.",
                "parameters": SAMPLE_TOOLS[0]["parameters"],
            },
        }
    ]

    streamed_sse = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","type":"function","function":{"name":"lookup_order","arguments":"{\\"order_id\\":\\"10"}}]}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"01\\"}"}}]}}],"usage":{"prompt_tokens":8,"completion_tokens":4}}\n\n'
        b"data: [DONE]\n\n"
    )

    with rsps_mod.RequestsMock() as rsps:
        # 1. OpenRouter non-streaming via llm.chat_completion
        rsps.add(
            rsps_mod.POST,
            OPENROUTER_URL,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_or_1",
                                    "type": "function",
                                    "function": {"name": "lookup_order", "arguments": '{"order_id":"1001"}'},
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5},
            },
            status=200,
        )
        # 2. xAI streaming with delta.tool_calls
        rsps.add(
            rsps_mod.POST,
            XAI_CHAT_URL,
            body=streamed_sse,
            status=200,
            content_type="text/event-stream",
        )
        content, _cost = llm.chat_completion(
            [{"role": "user", "content": "Order 1001"}],
            tools=SAMPLE_TOOLS,
            tool_choice="auto",
        )
        last = llm.get_last_result()
        assert last is not None
        assert last.tool_calls == [{"id": "call_or_1", "name": "lookup_order", "arguments": {"order_id": "1001"}}]
        assert "<tool_call>" in content

        or_sent = json.loads(rsps.calls[0].request.body)
        assert or_sent["tools"] == expected_chat_tools
        assert or_sent["tool_choice"] == "auto"

        xai_res = XaiApiKeyRoute().complete(
            ModelRequest(
                messages=[{"role": "user", "content": "Order 1001"}],
                tools=expected_chat_tools,
                on_text_delta=lambda _c: None,
            )
        )
        xai_sent = json.loads(rsps.calls[1].request.body)
        assert xai_sent["tools"] == expected_chat_tools
        assert xai_res.tool_calls == [{"id": "tc_1", "name": "lookup_order", "arguments": {"order_id": "1001"}}]
        assert "<tool_call>" in xai_res.content


# ---------------------------------------------------------------------------
# 2. Parallel fast-read loop, AZOM_NATIVE_TOOLS in chat_agent, pre-clarify rail
# ---------------------------------------------------------------------------


def test_parallel_fast_read_loop_executes_concurrently_with_batch_events(monkeypatch):
    rounds = {"n": 0}
    active_workers = {"cur": 0, "max": 0}
    lock = threading.Lock()
    events: list[ProgressEvent] = []

    def _fake_complete(_msgs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            return (
                '<tool_calls>[{"name":"lookup_order","arguments":{"order_id":"1001"}},'
                '{"name":"wp_list_products","arguments":{"search":"carplay"}}]</tool_calls>',
                0.01,
            )
        return "Order 1001 och CarPlay-produkter hämtade.", 0.01

    def _fake_fulfill(call_json: str, *, domain=None, offset=0, **_kw):
        with lock:
            active_workers["cur"] += 1
            active_workers["max"] = max(active_workers["max"], active_workers["cur"])
        time.sleep(0.05)
        with lock:
            active_workers["cur"] -= 1
        payload = json.loads(call_json)
        if payload["name"] == "lookup_order":
            return "Order 1001: processing", None
        return "- CarPlay Adapter (990 kr)", None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", _fake_fulfill)
    text, cost, _shown = chat_agent._run_fast_read_loop(
        messages=[{"role": "user", "content": "Kolla order 1001 och carplay"}],
        tool_bits=[],
        complete_fast=_fake_complete,
        domain=None,
        offset=0,
        on_progress=mark_event_consumer(lambda ev: events.append(ev)),
        on_text_reset=None,
        started_at=time.monotonic(),
    )
    assert "Order 1001" in text
    assert cost == pytest.approx(0.02)
    assert active_workers["max"] >= 2
    batch_events = [ev for ev in events if ev.batch_id is not None]
    assert len(batch_events) == 4  # 2 started + 2 completed
    assert {ev.batch_size for ev in batch_events} == {2}
    assert len({ev.batch_id for ev in batch_events}) == 1
    assert {ev.phase for ev in batch_events} == {"started", "completed"}


def test_chat_agent_native_tools_and_pre_clarify_rails(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")

    from ecom_ops.wp_ops.tools import registry as wp_registry

    export_calls: list[dict[str, Any]] = []

    def _fake_export_openai_tools(**kwargs):
        export_calls.append(kwargs)
        return SAMPLE_TOOLS

    monkeypatch.setattr(wp_registry, "export_openai_tools", _fake_export_openai_tools, raising=False)

    guide_calls: list[dict[str, Any]] = []

    def _fake_render_wp_tool_guide(
        *,
        web_available: bool = True,
        is_mock: bool | None = None,
        shop_intel_live: bool | None = None,
        live_preview: bool | None = None,
        wporg_live: bool | None = None,
        read_only_only: bool = False,
        focus_capabilities: tuple[str, ...] | None = None,
    ) -> str:
        guide_calls.append(
            {
                "read_only_only": read_only_only,
                "focus_capabilities": focus_capabilities,
            }
        )
        return "GUIDE"

    monkeypatch.setattr(wp_turn, "render_wp_tool_guide", _fake_render_wp_tool_guide)

    loop_calls: list[dict[str, Any]] = []

    def _fake_run_file_loop(initial_content, messages, **kwargs):
        loop_calls.append({"initial_content": initial_content, **kwargs})
        return type(
            "_Res",
            (),
            {
                "handled": True,
                "calls": 1,
                "content": '<clarify>{"question":"Vilken sektion?","options":[{"id":"a","label":"Header"}]}</clarify>',
                "followup_cost_usd": 0.0,
                "site_id": "mock-shop",
                "operation_ids": [],
                "stage_plan_id": None,
                "review_stage_plan_id": None,
                "attachments": (),
                "model_error": False,
                "active_review_meta": None,
                "results": [],
            },
        )()

    monkeypatch.setattr(chat_agent, "run_bounded_file_tool_loop", _fake_run_file_loop)

    seen_llm_tools: list[Any] = []

    def _fake_chat_completion(messages, *, tools=None, **kwargs):
        seen_llm_tools.append(tools)
        res = ModelResult(
            content="",
            provider="openai",
            route_id="chatgpt_oauth",
            model="gpt-5.2",
            tool_calls=[{"id": "c1", "name": "wp_list_pages", "arguments": {"site_id": "mock-shop"}}],
        )
        llm._last_result.set(res)
        return "", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", _fake_chat_completion)
    monkeypatch.setattr(
        chat_agent,
        "get_model_router",
        lambda: type("_R", (), {"any_configured": lambda _s: True, "has_route_outside_openrouter_budget": lambda _s: True, "preferred_route_id": lambda _s: "chatgpt_oauth"})(),
    )

    session: dict[str, Any] = {
        "wp_ops_context": {
            "actor": "oscar",
            "channel": "telegram",
            "conversation_id": "telegram:123",
            "site_id": "mock-shop",
            "updated_at": time.time(),
            "operation_ids": [],
        }
    }
    chat_agent.run_chat(
        "Ändra lite på style.css och layouten så det blir snyggare",
        session=session,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:123",
    )

    assert export_calls and export_calls[0].get("read_only_only") is True
    assert guide_calls and guide_calls[0]["read_only_only"] is True
    assert guide_calls[0]["focus_capabilities"] is not None
    assert "preview_catalog" in guide_calls[0]["focus_capabilities"]
    assert seen_llm_tools and seen_llm_tools[0] == SAMPLE_TOOLS
    assert loop_calls and loop_calls[0].get("read_only_only") is True
    assert "<tool_call>" in loop_calls[0]["initial_content"]
    assert "wp_list_pages" in loop_calls[0]["initial_content"]


# ---------------------------------------------------------------------------
# 3. Idle SQLite zero-write prechecks (ResearchStore & TelegramJobStore)
# ---------------------------------------------------------------------------


def test_research_store_claim_next_idle_zero_rw_and_claims_when_queued(monkeypatch, tmp_path):
    db_path = tmp_path / "research_jobs.sqlite3"
    store = ResearchStore(path=db_path, artifacts_dir=tmp_path / "artifacts")
    wal_path = Path(f"{db_path}-wal")

    rw_calls = 0
    orig_conn = store._connection

    def _spy_conn():
        nonlocal rw_calls
        rw_calls += 1
        return orig_conn()

    monkeypatch.setattr(store, "_connection", _spy_conn)

    db_mtime_before = db_path.stat().st_mtime_ns
    wal_size_before = wal_path.stat().st_size if wal_path.exists() else 0

    for _ in range(5):
        assert store.claim_next("worker-1") is None

    assert rw_calls == 0
    assert db_path.stat().st_mtime_ns == db_mtime_before
    assert (wal_path.stat().st_size if wal_path.exists() else 0) == wal_size_before

    # When a job is queued, claim_next proceeds to RW claim normally
    monkeypatch.setattr(store, "_connection", orig_conn)
    spec = ResearchSpec(topic="Nordisk marknad", profile_id="deep_general", depth="quick")
    created = store.enqueue_job(actor="oscar", spec=spec, channel="cli", peer_id="local")
    claimed = store.claim_next("worker-1")
    assert claimed is not None
    assert claimed.research_id == created.research_id


def test_telegram_job_store_delivery_poll_idle_zero_rw_and_returns_due(monkeypatch, tmp_path):
    db_path = tmp_path / "telegram_jobs.sqlite3"
    store = TelegramJobStore(path=db_path)
    wal_path = Path(f"{db_path}-wal")

    rw_calls = 0
    orig_conn = store._connection

    def _spy_conn():
        nonlocal rw_calls
        rw_calls += 1
        return orig_conn()

    monkeypatch.setattr(store, "_connection", _spy_conn)

    db_mtime_before = db_path.stat().st_mtime_ns
    wal_size_before = wal_path.stat().st_size if wal_path.exists() else 0

    for _ in range(5):
        assert store.pending_reconciliation() == []
        assert store.undelivered_results(limit=5) == []
        assert store.pending_controls(limit=5) == []

    assert rw_calls == 0
    assert db_path.stat().st_mtime_ns == db_mtime_before
    assert (wal_path.stat().st_size if wal_path.exists() else 0) == wal_size_before

    # When a due completed job exists, undelivered_results returns it via RO read
    monkeypatch.setattr(store, "_connection", orig_conn)
    with orig_conn() as conn:
        now = time.time()
        conn.execute(
            "INSERT INTO bot_jobs(job_id,task_id,conversation_id,chat_id,kind,payload_json,"
            "state,sequence,result_json,delivery_state,next_delivery_at,created_at,completed_at,updated_at) "
            "VALUES('job-1','job-1','telegram:1','1','chat','{}','completed',1,"
            "'{\"text\":\"Klar\"}','pending',0,?,?,?)",
            (now, now, now),
        )
    monkeypatch.setattr(store, "_connection", _spy_conn)
    due = store.undelivered_results(limit=5)
    assert len(due) == 1
    assert due[0]["job_id"] == "job-1"
    assert rw_calls == 0
