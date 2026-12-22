"""All routes here are synthetic, including tests of the live-only gates."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ecom_ops.model_router import router as routing
from ecom_ops.model_router.base import ModelResult, RouteCapabilities
from ecom_ops.model_router.errors import (
    ModelAuthError,
    ModelConfigError,
    ModelRateLimitError,
    ModelUnavailableError,
)
from ecom_ops.model_router.openai_chatgpt import OpenAIChatGPTOAuthRoute
from ecom_ops.model_router.openrouter import OpenRouterRoute
from ecom_ops.model_router.profiles import save_profile_override
from ecom_ops.model_router.xai_api_key import XaiApiKeyRoute
from ecom_ops.model_router.xai_grok_build import XaiGrokBuildRoute
from ecom_ops.orchestration import driver
from ecom_ops.orchestration.turns import StopTurn
from ecom_ops.runtime_env import apply_overlays
from ecom_ops.telemetry import Telemetry

MESSAGES = [{"role": "user", "content": "synthetic input"}]


@pytest.fixture
def team(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("No network or CLI in driver tests")

    monkeypatch.setattr("requests.sessions.Session.send", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    router = routing.ModelRouter()
    tel = Telemetry(path=tmp_path / "usage.jsonl")
    monkeypatch.setattr(routing, "default_telemetry", tel)
    monkeypatch.setattr(driver, "get_model_router", lambda: router)
    routes = {}
    events = []
    monkeypatch.setattr(router, "_route", routes.__getitem__)
    monkeypatch.setattr(router, "ordered_route_ids", lambda: list(routes))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_MISSIONS_LIVE_ENABLED", "1")
    monkeypatch.setenv("AZOM_MISSION_MODELS_ENABLED", "1")

    def add(route_id, model="gpt-alpha", *, error=None, served=None, value="{}", cost=0.0):
        def answer(request, *, telemetry):
            events.append(request)
            if error:
                raise error
            return ModelResult(
                content=value,
                model=served if served is not None else request.model,
                provider="fixture",
                route_id=route_id,
                cost_usd=cost,
            )

        route = SimpleNamespace(
            is_configured=lambda: True,
            _model=Mock(return_value=model),
            complete=answer,
            capabilities=RouteCapabilities(supports_tools=True, supports_json_schema=True),
        )
        routes[route_id] = route
        return route

    def run(**kwargs):
        defaults = {
            "role": "reviewer",
            "messages": MESSAGES,
            "excluded_models": (),
            "timeout_s": 24,
            "validator": json.loads,
            "before_call": lambda: events.append("reserve"),
        }
        return driver.complete(**(defaults | kwargs))

    return SimpleNamespace(run=run, add=add, routes=routes, events=events, tel=tel)


@pytest.mark.parametrize(
    "name,value",
    [
        ("AZOM_USE_MOCK", "1"),
        ("AZOM_USE_MOCK", ""),
        ("AZOM_USE_MOCK", "false"),
        ("AZOM_MISSIONS_LIVE_ENABLED", "0"),
        ("AZOM_MISSION_MODELS_ENABLED", ""),
    ],
)
def test_fail_closed_before_provider_or_reservation(team, monkeypatch, name, value):
    team.add("chatgpt_oauth")
    monkeypatch.setenv(name, value)
    with pytest.raises(driver.DriverError, match="^disabled$"):
        team.run()
    assert team.events == []


def test_runtime_overlays_cannot_turn_on_model_egress(team, monkeypatch, tmp_path):
    team.add("chatgpt_oauth")
    monkeypatch.delenv("AZOM_MISSION_MODELS_ENABLED")
    (tmp_path / "runtime.env").write_text("AZOM_MISSION_MODELS_ENABLED=1\n", encoding="utf-8")
    apply_overlays(data_dir=tmp_path)
    with pytest.raises(driver.DriverError, match="^disabled$"):
        team.run()
    assert not team.events


def test_implicit_search_modifier_is_not_a_text_only_route(team):
    team.add("chatgpt_oauth", "openai/gpt-alpha:online")
    with pytest.raises(driver.DriverError, match="^config$"):
        team.run()
    assert not team.events


@pytest.mark.parametrize(
    "role,profile",
    [
        ("planner", "research_planner"),
        ("specialist", "wp_code_deep"),
        ("reviewer", "wp_code_deep"),
        ("synthesizer", "research_synthesizer"),
    ],
)
def test_roles_reuse_configurable_profiles_but_own_schema(team, role, profile):
    route = team.add("chatgpt_oauth", "Gpt-Alpha", served="openai/gpt-alpha-2026-03-01")
    result = team.run(role=role)
    assert result == {
        "decision": {},
        "model": "gpt-alpha",
        "route": "chatgpt_oauth",
        "fallback": False,
        "failed_routes": [],
        "cost_usd": 0.0,
    }
    reservation, request = team.events
    assert reservation == "reserve"
    assert request.model == "Gpt-Alpha" and route._model.call_count == 1
    assert request.profile_id == profile and not request.response_format
    assert not request.tools and not request.tool_choice and request.untrusted_data_isolation
    assert 0 < request.timeout <= request.hard_timeout <= 24


@pytest.mark.parametrize(
    "model",
    [
        "inherit_env",
        "openrouter/auto",
        "sk-fake-token",
        "xai-token",
        "https://example.invalid",
        "very secret",
        "\n\n",
        "a" * 100,
    ],
)
def test_ambiguous_or_unsafe_identity_never_routes(team, model):
    team.add("chatgpt_oauth", model)
    assert driver.canonical_model(model) == ""
    with pytest.raises(driver.DriverError, match="^config$"):
        team.run()
    assert not team.events


def test_exclude_aliased_inherited_and_explicit_slots_before_reservation(team):
    team.add("chatgpt_oauth", "openai/GPT-Alpha-latest")
    team.add("xai_api_key")  # reviewer mount selects grok-4.7
    team.add("openrouter")
    result = team.run(
        excluded_models=(
            "gpt-alpha-20260301",
            "x-ai/grok-4.7:free",
            "claude-sonnet-5.5",
        )
    )
    assert result["model"] == "gemini-3.8-flash"
    assert len(team.events) == 2 and team.events[1].model == "google/gemini-3.8-flash"
    assert not result["failed_routes"]


def test_configured_second_model_on_same_route_can_review(team):
    team.add("openrouter")
    save_profile_override(
        "wp_code_deep",
        {
            "generation": {"max_output_tokens": 560},
            "mounts": [
                {"slot_id": "first", "route_id": "openrouter", "model_id": "openai/gpt-alpha"},
                {"slot_id": "second", "route_id": "openrouter", "model_id": "openai/gpt-beta"},
            ],
        },
    )
    result = team.run(excluded_models=("gpt-alpha",), timeout_s=3)
    assert result["model"] == "gpt-beta"
    assert len(team.events) == 2 and team.events[1].max_output_tokens == 560
    assert team.events[1].slot_id == "second" and team.events[1].timeout <= 3


def test_no_identical_review_even_if_all_routes_excluded(team):
    team.add("chatgpt_oauth", "x-ai/grok-4.7:online")
    team.add("xai_api_key")
    with pytest.raises(driver.DriverError, match="^model_not_distinct$"):
        team.run(excluded_models=("grok-4.7",))
    assert not team.events


def test_reject_unexpected_served_model_before_validation_and_telemetry(team):
    team.add(
        "chatgpt_oauth", "gpt-alpha", served="x-ai/grok-4.7:free", value="raw private response"
    )
    validator = Mock()
    with pytest.raises(driver.DriverError, match="^model_not_distinct$"):
        team.run(excluded_models=("grok-4.7",), validator=validator)
    validator.assert_not_called()
    events = team.tel.path.read_text(encoding="utf-8")
    assert "model_route_selected" not in events and "raw private response" not in events


@pytest.mark.parametrize(
    "exc,code",
    [
        (ModelAuthError, "auth"),
        (ModelRateLimitError, "rate_limit"),
        (ModelConfigError, "config"),
        (ModelUnavailableError, "unavailable"),
    ],
)
def test_report_failed_attempt_before_success_without_raw_diagnostics(team, exc, code):
    team.add("chatgpt_oauth", error=exc("provider-private", code="token-private"))
    team.add("xai_api_key", value='{"ok": true}')
    result = team.run()
    assert result["decision"] == {"ok": True} and result["fallback"] is True
    assert result["failed_routes"] == [code]
    assert len(team.events) == 4 and team.events[::2] == ["reserve", "reserve"]
    assert team.events[-1].hard_timeout <= team.events[1].hard_timeout
    log = team.tel.path.read_text(encoding="utf-8")
    assert "private" not in log and "synthetic input" not in log and "private" not in str(result)


def test_failed_schema_escalation_is_reserved_and_costed(team):
    team.add("chatgpt_oauth", value="raw private", cost=0.08)
    team.add("openrouter", value='{"accepted": true}', cost=0.07)
    result = team.run(role="planner")
    assert result["decision"] == {"accepted": True}
    assert result["cost_usd"] == pytest.approx(0.15)
    assert result["failed_routes"] == ["invalid_schema"] and result["fallback"]
    assert len(team.events) == 4 and team.events[::2] == ["reserve", "reserve"]
    assert "raw private" not in team.tel.path.read_text(encoding="utf-8")


def test_specialist_schema_failures_escalate_across_remaining_slots(team):
    team.add("chatgpt_oauth", value="raw private one", cost=0.04)
    team.add("openrouter", model="claude-haiku", value="raw private two", cost=0.03)
    team.add("xai_api_key", model="grok-4", value='{"accepted": true}', cost=0.02)
    result = team.run(role="specialist")
    assert result["decision"] == {"accepted": True}
    assert result["failed_routes"] == ["invalid_schema"] * 4
    assert result["fallback"] and result["cost_usd"] == pytest.approx(0.15)
    assert "private" not in team.tel.path.read_text(encoding="utf-8")


def test_rejected_decisions_report_spend_without_provider_data(team):
    team.add("chatgpt_oauth", value="raw private response", cost=0.07)
    with pytest.raises(driver.DriverError, match="^invalid_schema$") as caught:
        team.run()
    assert caught.value.cost_usd == pytest.approx(0.07)
    assert "private" not in repr(caught.value)


def test_no_implicit_probe_or_reservation_when_rate_limited(team):
    team.add("chatgpt_oauth", error=ModelRateLimitError("fixture", retry_after=120))
    with pytest.raises(driver.DriverError, match="^rate_limit$"):
        team.run()
    team.events.clear()
    with pytest.raises(driver.DriverError, match="^unavailable$"):
        team.run()
    assert not team.events


def test_reservation_denial_is_terminal_even_if_typed_as_a_route_failure(team):
    team.add("chatgpt_oauth", error=ModelAuthError("fixture"))
    team.add("xai_api_key")
    team.add("openrouter")
    stop = ModelConfigError("cancelled")
    reserve = Mock(side_effect=[None, stop])
    with pytest.raises(ModelConfigError) as caught:
        team.run(before_call=reserve)
    assert caught.value is stop and reserve.call_count == 2 and len(team.events) == 1


def test_cancellation_after_billed_rejection_retains_spend_and_stop_signal(team):
    team.add("chatgpt_oauth", value="invalid", cost=0.11)
    team.add("openrouter")
    stop = StopTurn("budget_exhausted")
    with pytest.raises(StopTurn, match="^budget_exhausted$") as caught:
        team.run(role="planner", before_call=Mock(side_effect=[None, stop]))
    assert caught.value is stop and stop.cost_usd == pytest.approx(0.11)
    assert len(team.events) == 1


def test_gate_rechecked_after_reservation(team, monkeypatch):
    team.add("chatgpt_oauth")
    with pytest.raises(driver.DriverError, match="^disabled$"):
        team.run(before_call=lambda: monkeypatch.delenv("AZOM_MISSION_MODELS_ENABLED"))
    assert not team.events


def test_reject_non_text_data_and_spent_deadlines(team):
    team.add("chatgpt_oauth")
    with pytest.raises(driver.DriverError, match="^config$"):
        team.run(messages=[{**MESSAGES[0], "tool_calls": []}])
    with pytest.raises(driver.DriverError, match="^timeout$"):
        team.run(timeout_s=0)
    assert not team.events


def test_openrouter_cost_charged_once_for_rejected_response_and_cap_is_binding(team, monkeypatch):
    team.routes["openrouter"] = OpenRouterRoute()
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    monkeypatch.setattr("ecom_ops.model_router.openrouter.openrouter_cap_usd", lambda: 200.0)
    response = Mock(status_code=200)
    response.json.return_value = {
        "model": "gpt-alpha",
        "usage": {"cost": 0.25},
        "choices": [{"message": {"content": "raw private response"}}],
    }
    post = Mock(return_value=response)
    monkeypatch.setattr("requests.post", post)
    team.tel.record(action="prior", site="azom", cost_usd=99.75)
    with pytest.raises(driver.DriverError, match="^budget_exhausted$") as caught:
        team.run(excluded_models=("gpt-alpha",))
    assert caught.value.cost_usd == pytest.approx(0.25)
    assert team.tel.sum_cost_usd() == 100
    assert post.call_count == 1
    assert "raw private" not in team.tel.path.read_text(encoding="utf-8")
    with pytest.raises(driver.DriverError):
        team.run()
    assert post.call_count == 1


@pytest.mark.parametrize("model", ["", "x-ai/grok-4.7", "openai/gpt-alpha"])
def test_data_only_api_requires_reported_model_and_rejects_unsolicited_tools(
    team, monkeypatch, model
):
    team.routes["xai_api_key"] = XaiApiKeyRoute()
    monkeypatch.setenv("XAI_API_KEY", "synthetic")
    response = Mock(status_code=200)
    response.json.return_value = {
        "model": model,
        "choices": [
            {
                "message": {
                    "content": "{}",
                    "tool_calls": [
                        {
                            "id": "t",
                            "type": "function",
                            "function": {"name": "noop", "arguments": "{}"},
                        }
                    ],
                }
            }
        ],
    }
    monkeypatch.setattr("requests.post", Mock(return_value=response))
    validator = Mock()
    code = "invalid_schema" if model == "x-ai/grok-4.7" else "model_not_distinct"
    with pytest.raises(driver.DriverError, match=f"^{code}$"):
        team.run(excluded_models=("gpt-alpha",), validator=validator)
    validator.assert_not_called()


def test_no_hidden_grok_model_switch_or_tool_access(team, monkeypatch):
    route = XaiGrokBuildRoute()
    team.routes["xai_grok_build"] = route
    monkeypatch.setenv("AZOM_XAI_GROK_BUILD", "1")
    error = ModelUnavailableError("unknown fixture", code="unknown_model")
    error.unknown_model = True
    run_cli = Mock(side_effect=error)
    monkeypatch.setattr(route, "_run_cli", run_cli)
    with pytest.raises(driver.DriverError, match="^unavailable$"):
        team.run(role="synthesizer", excluded_models=("grok-4.7-build-fast",))
    assert run_cli.call_count == 1
    command = run_cli.call_args.args[0]
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--max-turns") + 1] == "1"
    assert {"--no-subagents", "--disable-web-search", "--no-memory", "--prompt-file"} <= set(
        command
    )


def test_oauth_retry_reserves_and_checks_identity_in_sse(team, monkeypatch):
    route = OpenAIChatGPTOAuthRoute()
    team.routes["chatgpt_oauth"] = route
    monkeypatch.setattr(route, "is_callable", lambda: True)
    monkeypatch.setattr(route, "siwc_endpoints_ready", lambda: True)
    monkeypatch.setattr(route, "_ensure_access_token_with_generation", lambda: ("fixture", 1))
    monkeypatch.setattr(
        route, "_refresh_session", lambda **kw: SimpleNamespace(access_token="fixture")
    )
    monkeypatch.setattr(route, "status", lambda: {"model": "gpt-alpha"})
    response = Mock(status_code=200)
    response.iter_lines.return_value = [
        'data: {"type":"response.completed","response":{"model":"gpt-beta","output_text":"{}"}}',
    ]
    send = Mock(side_effect=[Mock(status_code=401), response])
    monkeypatch.setattr(route, "_post_responses", send)
    with pytest.raises(driver.DriverError, match="^model_not_distinct$"):
        team.run(excluded_models=("gpt-beta",))
    assert send.call_count == 2 and team.events == ["reserve", "reserve"]


def test_coder_reserves_only_an_unclaimed_normalized_model(team):
    team.add("chatgpt_oauth", "openai/GPT-Alpha-latest")
    team.add("xai_api_key")
    seen = []

    def claim(name):
        seen.append(name)
        return name != "gpt-alpha"

    result = team.run(role="coder", claim_model=claim)
    assert seen == ["gpt-alpha", result["model"]]
    assert result["model"] != "gpt-alpha" and not result["failed_routes"]
    assert team.events[0] == "reserve" and len(team.events) == 2

    team.events.clear()
    with pytest.raises(driver.DriverError, match="^model_not_distinct$"):
        team.run(role="coder", claim_model=lambda _: False)
    stop = StopTurn("cancelled")
    with pytest.raises(StopTurn) as caught:
        team.run(role="coder", claim_model=Mock(side_effect=stop))
    assert caught.value is stop
    assert not team.events
