"""Targeted regression tests for model_router polish, breaker consistency, and error safety."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.model_router import circuit_breaker
from ecom_ops.model_router.base import ModelRequest, ModelResult, RouteCapabilities
from ecom_ops.model_router.errors import ModelUnavailableError
from ecom_ops.model_router.openai_chatgpt import (
    OpenAIChatGPTOAuthRoute,
    extract_authorization_code,
)
from ecom_ops.model_router.profiles import (
    load_profiles,
    reset_profile_cache_for_tests,
)
from ecom_ops.model_router.router import ModelRouter, reset_model_router
from ecom_ops.model_router.store import ModelSessionStore
from ecom_ops.model_router.xai_grok_build import _event_files
from ecom_ops.telemetry import Telemetry


def test_session_store_rejects_traversal_and_bad_numeric_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        ModelSessionStore("../evil", "default")
    with pytest.raises(ValueError):
        ModelSessionStore("openai", "../escape")

    store = ModelSessionStore("openai", "acct1")
    store.session_path.parent.mkdir(parents=True, exist_ok=True)
    store.session_path.write_text(json.dumps({"generation": "not_an_int"}), encoding="utf-8")
    assert store.load() is None


def test_circuit_breaker_record_success_clears_despite_warm_read_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    circuit_breaker.reset_breaker_cache_for_tests()

    # Populate warm read cache with empty entries.
    allowed, state, _ = circuit_breaker.allow_attempt("openrouter", "m1")
    assert allowed is True and state == "closed"

    # Simulate external/recent write opening the route within the 2s read cache TTL.
    circuit_breaker.health_path().write_text(
        json.dumps(
            {
                "entries": {
                    "route:openrouter": {
                        "state": "open",
                        "cooldown_until": time.time() + 120.0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Even if cache still thinks it's empty, record_success reads fresh state and clears it.
    with circuit_breaker._CACHE_LOCK:
        circuit_breaker._cache_loaded_at = time.monotonic()
        circuit_breaker._cache_data = {"entries": {}}
    circuit_breaker.record_success("openrouter", "m1")
    assert circuit_breaker.status_snapshot() == {}


def test_extract_authorization_code_accepts_query_string_and_sse_reraises_model_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    assert extract_authorization_code("code=abc%2B123&state=xyz") == "abc+123"
    assert extract_authorization_code("https://127.0.0.1:8080/cb?code=hello&state=s") == "hello"

    class _FakeStreamResp:
        def iter_lines(self, decode_unicode: bool = True):
            del decode_unicode
            yield 'data: {"type":"response.output_text.delta","delta":"hi"}'

        def close(self) -> None:
            return None

    route = OpenAIChatGPTOAuthRoute()

    def _boom(_chunk: str) -> None:
        raise ModelUnavailableError("hard cap", code="hard_timeout")

    with pytest.raises(ModelUnavailableError, match="hard cap"):
        route._read_sse(_FakeStreamResp(), on_text_delta=_boom)  # type: ignore[arg-type]


def test_load_profiles_tolerates_corrupted_override_numeric_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    reset_profile_cache_for_tests()
    override = tmp_path / "model_profiles.override.yaml"
    override.write_text(
        "schema_version: 1\n"
        "profiles:\n"
        "  chat_general:\n"
        "    generation:\n"
        "      max_output_tokens: bad_int\n"
        "      temperature: NaN\n",
        encoding="utf-8",
    )
    cat = load_profiles(force=True)
    prof = cat.profiles["chat_general"]
    assert 32 <= prof.generation.max_output_tokens <= 8192
    assert 0.0 <= prof.generation.temperature <= 1.5
    reset_profile_cache_for_tests()


def test_router_all_open_safety_valve_uses_original_slot_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    reset_model_router()
    router = ModelRouter()

    class _DeadRoute:
        provider = "dead"
        route_id = "chatgpt_oauth"
        capabilities = RouteCapabilities()

        def is_configured(self) -> bool:
            return False

        def is_callable(self) -> bool:
            return False

        def status(self) -> dict[str, Any]:
            return {"configured": False, "model": "m-dead"}

    class _OpenRoute:
        provider = "openrouter"
        route_id = "openrouter_api_key"
        capabilities = RouteCapabilities()

        def is_configured(self) -> bool:
            return True

        def is_callable(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"configured": True, "model": "m-open"}

        def complete(self, request: ModelRequest, *, telemetry: Any = None) -> ModelResult:
            del telemetry
            return ModelResult(
                content="PONG",
                provider="openrouter",
                route_id="openrouter_api_key",
                model=request.model or "m-open",
            )

    router.chatgpt = _DeadRoute()  # type: ignore[assignment]
    router.grok_build = _DeadRoute()  # type: ignore[assignment]
    router.xai_api = _DeadRoute()  # type: ignore[assignment]
    router.openrouter = _OpenRoute()  # type: ignore[assignment]

    # Open the circuit for openrouter so safety valve triggers.
    circuit_breaker.record_failure(
        "openrouter",
        "anthropic/claude-haiku-5.5",
        ModelUnavailableError("tmp", code="http_503"),
        batch_mode=True,
    )
    tel = Telemetry(path=tmp_path / "tel.jsonl")
    res = router.complete_profile(
        "cases_classify",
        ModelRequest(messages=[{"role": "user", "content": "hi"}]),
        telemetry=tel,
    )
    assert res.content == "PONG"


def test_xai_event_files_tolerates_permission_error_on_sessions_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    forbidden = tmp_path / "forbidden_sessions"
    forbidden.mkdir()
    monkeypatch.setattr("ecom_ops.model_router.xai_grok_build._sessions_dir", lambda: forbidden)

    orig_is_dir = Path.is_dir

    def _guarded_is_dir(self: Path) -> bool:
        if self == forbidden:
            raise PermissionError("Access is denied")
        return orig_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _guarded_is_dir)
    work = tmp_path / "azom-grok-work"
    work.mkdir()
    assert _event_files(work) == []
