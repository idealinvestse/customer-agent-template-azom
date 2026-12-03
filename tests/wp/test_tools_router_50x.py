"""Pillar 3 tests: model router failover/breaker, central arg normalizer, and composite WP tools."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import responses
from _helpers import LIVE_REGISTRY, MOCK_REGISTRY, write_theme_file

from ecom_ops.model_router import circuit_breaker
from ecom_ops.model_router.base import ModelRequest, ModelResult, RouteCapabilities
from ecom_ops.model_router.errors import ModelUnavailableError
from ecom_ops.model_router.openai_chatgpt import RESPONSES_URL, OpenAIChatGPTOAuthRoute
from ecom_ops.model_router.profiles import load_profiles, reset_profile_cache_for_tests
from ecom_ops.model_router.router import ModelRouter, reset_model_router
from ecom_ops.model_router.store import ModelSession
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.telemetry import Telemetry
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.arg_normalizer import (
    normalize_same_site_url_path,
    normalize_tool_arguments,
)
from ecom_ops.wp_ops.tools.guides import WP_TOOL_GUIDE
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY

ROOT = Path(__file__).resolve().parents[2]


def _setup_wp_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_registry: bool = False,
) -> tuple[WpOpsService, WpAgentTools]:
    monkeypatch.setenv("AZOM_USE_MOCK", "0" if live_registry else "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1" if live_registry else "0")
    clear_rbac_cache()

    if not live_registry:
        write_theme_file(
            tmp_path,
            "mock-staging",
            "azom-child",
            "style.css",
            "/*\nTheme Name: Azom Child\nTemplate: parent-base\nVersion: 1.0.0\n*/\n.hero-banner {\n  color: #111;\n}\n@media (max-width: 768px) {\n  .hero-banner { padding: 8px; }\n}\n",
        )
        write_theme_file(
            tmp_path,
            "mock-staging",
            "azom-child",
            "functions.php",
            "<?php\nfunction azom_render_slider() {\n    echo '<section id=\"slider\" class=\"azom-slider\"></section>';\n}\nadd_action('woocommerce_before_shop_loop', 'azom_render_slider');\n",
        )
        write_theme_file(
            tmp_path,
            "mock-staging",
            "azom-child",
            "assets/slider.js",
            "export function initSlider(el) {\n  return el;\n}\n",
        )

    reg_path = LIVE_REGISTRY if live_registry else MOCK_REGISTRY
    svc = WpOpsService(data_dir=tmp_path, registry_path=reg_path)
    return svc, WpAgentTools(svc)


# ---------------------------------------------------------------------------
# 1. Model Router: XML Tool Bridge on supports_tools=False failover
# ---------------------------------------------------------------------------


def test_router_injects_xml_tool_bridge_on_non_native_failover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AZOM_MODEL_ROUTE_ORDER", "chatgpt_oauth,xai_grok_build")
    reset_model_router()

    captured_reqs: list[ModelRequest] = []

    class _ChatGPTFail:
        provider = "openai"
        route_id = "chatgpt_oauth"
        capabilities = RouteCapabilities(supports_tools=True)

        def is_configured(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"model": "gpt-6.2-sol"}

        def complete(self, req: ModelRequest, *, telemetry: Any = None) -> ModelResult:
            raise ModelUnavailableError("model missing", code="unknown_model")

    class _GrokNoNativeTools:
        provider = "xai"
        route_id = "xai_grok_build"
        capabilities = RouteCapabilities(supports_tools=False, supports_json_schema=False)

        def is_configured(self) -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"model": "grok-4.7-build-fast"}

        def complete(self, req: ModelRequest, *, telemetry: Any = None) -> ModelResult:
            captured_reqs.append(req)
            return ModelResult(
                content='<tool_call>{"name":"wp_inspect_element","arguments":{"path":"/"}}</tool_call>',
                provider="xai",
                route_id="xai_grok_build",
                model=req.model or "grok-4.7-build-fast",
            )

    router = ModelRouter()
    router.chatgpt = _ChatGPTFail()  # type: ignore[assignment]
    router.grok_build = _GrokNoNativeTools()  # type: ignore[assignment]
    tel = Telemetry(path=tmp_path / "data" / "tel.jsonl")

    orig_messages = [
        {"role": "system", "content": "Du är en WP-tekniker. Anropa tillgängliga verktyg direkt."},
        {"role": "user", "content": "Inspektera startsidan"},
    ]
    req = ModelRequest(
        messages=orig_messages,
        tools=[
            {"type": "function", "function": {"name": "wp_inspect_element", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "wp_preview_page", "parameters": {"type": "object"}}},
        ],
        tool_choice="auto",
    )

    res = router.complete_profile("wp_tool_router", req, telemetry=tel)
    assert res.route_id == "xai_grok_build"
    assert res.fallback_used is True
    assert len(captured_reqs) == 1
    sent = captured_reqs[0]
    assert sent.tools is None
    assert sent.tool_choice is None
    sys_content = sent.messages[0]["content"]
    assert "[XML Tool Bridge]" in sys_content
    assert '<tool_call>{"name":"TOOL_NAME","arguments":{...}}</tool_call>' in sys_content
    assert "wp_inspect_element" in sys_content
    assert "wp_preview_page" in sys_content
    # Original request messages were not mutated
    assert "[XML Tool Bridge]" not in orig_messages[0]["content"]


# ---------------------------------------------------------------------------
# 2. OpenAI ChatGPT OAuth: Instant HTTP 400 short-circuit & SSE unknown_model
# ---------------------------------------------------------------------------


@responses.activate
def test_openai_chatgpt_short_circuits_unknown_model_400_without_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    route = OpenAIChatGPTOAuthRoute()
    route.store.save(
        ModelSession(
            provider="openai",
            account_id="default",
            access_token="tok-test-valid",
            refresh_token="ref-test-valid",
            expires_at=9_999_999_999.0,
            generation=1,
        )
    )
    responses.add(
        responses.POST,
        RESPONSES_URL,
        json={"error": {"code": "model_not_supported", "param": "model", "message": "unknown"}},
        status=400,
    )

    req = ModelRequest(
        messages=[{"role": "user", "content": "Hej"}],
        model="gpt-6-luna",
        reasoning_effort="low",
        tools=[{"type": "function", "function": {"name": "wp_list_sites", "parameters": {"type": "object"}}}],
    )
    with pytest.raises(ModelUnavailableError) as exc_info:
        route.complete(req, telemetry=Telemetry(path=tmp_path / "data" / "tel.jsonl"))

    assert exc_info.value.code == "unknown_model"
    # Zero wasted retries dropping tools/reasoning when model itself is rejected!
    assert len(responses.calls) == 1


@responses.activate
def test_openai_chatgpt_sse_response_failed_maps_unknown_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    route = OpenAIChatGPTOAuthRoute()
    route.store.save(
        ModelSession(
            provider="openai",
            account_id="default",
            access_token="tok-test-valid",
            refresh_token="ref-test-valid",
            expires_at=9_999_999_999.0,
            generation=1,
        )
    )
    sse_body = (
        'event: response.failed\n'
        'data: {"type":"response.failed","response":{"error":{"code":"model_not_found","param":"model"}}}\n\n'
    )
    responses.add(
        responses.POST,
        RESPONSES_URL,
        body=sse_body.encode("utf-8"),
        status=200,
        content_type="text/event-stream",
    )

    with pytest.raises(ModelUnavailableError) as exc_info:
        route.complete(
            ModelRequest(messages=[{"role": "user", "content": "Hej"}], model="gpt-6-luna"),
            telemetry=Telemetry(path=tmp_path / "data" / "tel.jsonl"),
        )
    assert exc_info.value.code == "unknown_model"


# ---------------------------------------------------------------------------
# 3. Circuit Breaker: slot-only open on unknown_model / http_400 + backoff
# ---------------------------------------------------------------------------


def test_circuit_breaker_unknown_model_and_http_400_are_slot_only_with_exponential_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    circuit_breaker.reset_breaker_cache_for_tests()

    circuit_breaker.record_failure(
        "chatgpt_oauth",
        "gpt-6-luna",
        ModelUnavailableError("missing", code="unknown_model"),
        auth_epoch=10,
    )
    # Broken model slot is open immediately (threshold=1, cooldown ~600s)
    ok_bad, st_bad, rem_bad = circuit_breaker.allow_attempt("chatgpt_oauth", "gpt-6-luna", auth_epoch=10)
    assert ok_bad is False
    assert st_bad == "open"
    assert 500 <= rem_bad <= 605

    # Sibling model on the SAME route is NOT blocked!
    ok_good, st_good, _ = circuit_breaker.allow_attempt("chatgpt_oauth", "gpt-6.2-sol", auth_epoch=10)
    assert ok_good is True
    assert st_good == "closed"

    # Consecutive opens escalate 600 -> 1800 -> 3600 -> 21600
    expected_steps = (1800, 3600, 21600, 21600)
    for expected_s in expected_steps:
        circuit_breaker.record_failure(
            "chatgpt_oauth",
            "gpt-6-luna",
            ModelUnavailableError("missing", code="unknown_model"),
            auth_epoch=10,
        )
        ok_n, _, rem_n = circuit_breaker.allow_attempt("chatgpt_oauth", "gpt-6-luna", auth_epoch=10)
        assert ok_n is False
        assert expected_s - 20 <= rem_n <= expected_s + 5

    # Bumping auth_epoch (OAuth reconnect / config reload) clears stale unknown_model lock immediately
    ok_cleared, st_cleared, _ = circuit_breaker.allow_attempt("chatgpt_oauth", "gpt-6-luna", auth_epoch=11)
    assert ok_cleared is True
    assert st_cleared == "closed"

    # http_400 also opens ONLY slot, never route
    for _ in range(3):
        circuit_breaker.record_failure(
            "chatgpt_oauth",
            "gpt-bad-400",
            ModelUnavailableError("bad 400", code="http_400"),
            auth_epoch=11,
        )
    assert circuit_breaker.allow_attempt("chatgpt_oauth", "gpt-bad-400", auth_epoch=11)[0] is False
    assert circuit_breaker.allow_attempt("chatgpt_oauth", "gpt-6.2-sol", auth_epoch=11)[0] is True


def test_model_profiles_wp_tool_router_uses_inherit_env_and_chat_fast_has_same_route_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    reset_profile_cache_for_tests()
    catalog = load_profiles()
    wp_mounts = catalog.profiles["wp_tool_router"].mounts
    assert wp_mounts[0].model_id == "inherit_env"
    assert wp_mounts[0].recommended_model == "gpt-6-luna"
    assert wp_mounts[1].slot_id == "fallback_grok_build"

    cf_mounts = catalog.profiles["chat_fast_tools"].mounts
    assert cf_mounts[0].model_id == "gpt-6-luna"
    assert cf_mounts[1].slot_id == "fallback_chatgpt_env"
    assert cf_mounts[1].route_id == "chatgpt_oauth"
    assert cf_mounts[1].model_id == "inherit_env"


# ---------------------------------------------------------------------------
# 4. Central Argument Normalizer, Same-Site URL->Path, & Self-Healing Errors
# ---------------------------------------------------------------------------


def test_arg_normalizer_aliases_coercion_and_same_site_ssrf_gate() -> None:
    # wp_search_component aliases + string int/bool/array coercion
    norm_search = normalize_tool_arguments(
        "wp_search_component",
        {
            "theme": "azom-child",
            "pattern": "azom_render_slider",
            "dir": "assets",
            "ext": ".php",
            "context_lines": "2",
            "case_insensitive": "false",
        },
        TOOL_REGISTRY["wp_search_component"].schema,
    )
    assert norm_search == {
        "kind": "theme",
        "slug": "azom-child",
        "query": "azom_render_slider",
        "path": "assets",
        "extensions": [".php"],
        "context_lines": 2,
        "case_insensitive": False,
    }

    # Float/non-numeric strings and bools are NOT wrongly coerced to int
    bad_int = normalize_tool_arguments(
        "wp_list_products",
        {"per_page": "10.5", "q": "volvo"},
        TOOL_REGISTRY["wp_list_products"].schema,
    )
    assert bad_int == {"limit": "10.5", "search": "volvo"}

    # wp_inspect_element aliases + same-site URL->path (stripping #fragment)
    norm_inspect = normalize_tool_arguments(
        "wp_inspect_element",
        {
            "url": "https://www.azom.no/product-category/volvo/#details",
            "css_selector": ".products",
            "workspace_id": "wr-abcdef012345",
        },
        TOOL_REGISTRY["wp_inspect_element"].schema,
        site_canonical_url="https://azom.no",
    )
    assert norm_inspect == {
        "path": "/product-category/volvo/",
        "selector": ".products",
        "plan_id": "wr-abcdef012345",
    }

    # Foreign host & query string stay untouched (fail-closed in validate_preview_path!)
    assert (
        normalize_same_site_url_path("https://evil.example/product-category/volvo/", "https://azom.no")
        == "https://evil.example/product-category/volvo/"
    )
    assert (
        normalize_same_site_url_path("https://azom.no/product-category/volvo/?add-to-cart=1", "https://azom.no")
        == "https://azom.no/product-category/volvo/?add-to-cart=1"
    )

    # wp_workspace_apply_changes flat shorthand + op aliases
    norm_apply = normalize_tool_arguments(
        "wp_workspace_apply_changes",
        {
            "review_id": "wr-abcdef012345",
            "changes": [
                {"file_path": "style.css", "op": "patch", "old": "a", "new": "b"},
                {"file": "extra.css", "op": "add", "new_content": ".x { color: red; }\n"},
            ],
        },
        TOOL_REGISTRY["wp_workspace_apply_changes"].schema,
    )
    assert norm_apply == {
        "plan_id": "wr-abcdef012345",
        "changes": [
            {"path": "style.css", "op": "edit", "edits": [{"old_text": "a", "new_text": "b"}]},
            {"path": "extra.css", "op": "create", "content": ".x { color: red; }\n"},
        ],
    }


def test_universal_self_healing_invalid_tool_arguments_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools = _setup_wp_env(tmp_path, monkeypatch)

    # Handler-level InvalidToolArguments (previously a bare 4-field dict!)
    bad_search = tools.execute(
        "wp_search_component",
        {
            "site_id": "mock-staging",
            "kind": "theme",
            "slug": "azom-child",
            "query": "slider",
            "context_lines": 99,
        },
        actor="oscar",
    )
    assert bad_search.data["ok"] is False
    assert bad_search.data["error_class"] == "InvalidToolArguments"
    assert isinstance(bad_search.data["allowed_arguments"], list)
    assert "query" in bad_search.data["allowed_arguments"]
    assert bad_search.data["required_arguments"] == ["query"]
    assert isinstance(bad_search.data["example"], dict)
    assert bad_search.data["hint"]

    # Foreign URL on wp_fetch_page_html MUST still fail closed with PreviewPathRefused
    _svc_live, tools_live = _setup_wp_env(tmp_path / "live", monkeypatch, live_registry=True)
    foreign = tools_live.execute(
        "wp_fetch_page_html",
        {"site_id": "azom-no", "url": "https://evil.example/product-category/volvo/"},
        actor="oscar",
    )
    assert foreign.data["ok"] is False
    assert foreign.data["error_class"] == "PreviewPathRefused"


# ---------------------------------------------------------------------------
# 5. Composite Tools: fetch cache, multi-selector inspect, quick preview,
#    multi-file + outline reads, upsert + diagnostics + shim hint, composite status
# ---------------------------------------------------------------------------


def test_preview_tools_cache_multi_selector_and_quick_viewports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools = _setup_wp_env(tmp_path, monkeypatch, live_registry=True)

    fetch_calls: list[dict[str, Any]] = []

    def fake_fetch(site: Any, path: str = "/", *, use_cache: bool = False) -> dict[str, Any]:
        fetch_calls.append({"path": path, "use_cache": use_cache})
        return {
            "status": 200,
            "final_url": f"https://azom.no{path}",
            "html": "<html><body><main class='shop'><div class='hero'>Hi</div></main></body></html>",
            "bytes": 78,
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.fetch_live_html", fake_fetch)

    fetched = tools.execute(
        "wp_fetch_page_html",
        {"site_id": "azom-no", "url": "https://azom.no/product-category/volvo/#top", "selector": ".hero"},
        actor="oscar",
    )
    assert fetched.data["ok"] is True
    assert fetched.data["path"] == "/product-category/volvo/"
    assert fetch_calls == [{"path": "/product-category/volvo/", "use_cache": True}]

    # Multi-selector wp_inspect_element with forwarding to inspect_element(..., selectors=..., viewports=...)
    inspect_seen: list[dict[str, Any]] = []

    def fake_inspect(
        site: Any,
        *,
        path: str = "/",
        html_override: str | None = None,
        selector: str | None = None,
        selectors: list[str] | None = None,
        text: str | None = None,
        viewports: list[str] | None = None,
        target_url: str | None = None,
    ) -> dict[str, Any]:
        inspect_seen.append({"path": path, "selector": selector, "selectors": selectors, "viewports": viewports})
        return {
            "found": True,
            "tag": "div",
            "elements": {s: {"found": True, "selector": s} for s in (selectors or [selector])},
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.inspect_element", fake_inspect)

    insp = tools.execute(
        "wp_inspect_element",
        {
            "site_id": "azom-no",
            "url": "https://azom.no/product-category/volvo/",
            "selectors": [".hero", ".products"],
            "viewports": ["desktop"],
        },
        actor="oscar",
    )
    assert insp.data["ok"] is True
    assert insp.data["found"] is True
    assert set(insp.data["elements"]) == {".hero", ".products"}
    assert inspect_seen == [
        {
            "path": "/product-category/volvo/",
            "selector": ".hero",
            "selectors": [".hero", ".products"],
            "viewports": ["desktop"],
        }
    ]

    # Fallback multi-selector loop when stub does NOT accept selectors kwarg
    legacy_calls: list[str] = []

    def legacy_inspect(site: Any, *, path: str = "/", html_override: Any = None, selector: str | None = None, text: Any = None, target_url: Any = None) -> dict[str, Any]:
        legacy_calls.append(str(selector))
        return {"found": selector == ".products", "tag": "ul"}

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.inspect_element", legacy_inspect)
    insp_legacy = tools.execute(
        "wp_inspect_element",
        {"site_id": "azom-no", "path": "/", "selectors": [".missing", ".products"]},
        actor="oscar",
    )
    assert insp_legacy.data["ok"] is True
    assert insp_legacy.data["found"] is True
    assert legacy_calls == [".missing", ".products"]
    assert set(insp_legacy.data["elements"]) == {".missing", ".products"}

    # wp_preview_page forwards mode="quick" with implicit viewports=["desktop"] & skip_visible_focus_crop=True
    preview_seen: list[dict[str, Any]] = []

    def fake_capture(
        site: Any,
        *,
        path: str = "/",
        artifact_dir: Path,
        revisions: Any,
        target_url: Any = None,
        focus_section: Any = None,
        focus_selector: Any = None,
        focus_text: Any = None,
        full_page: bool = False,
        viewports: list[str] | None = None,
        skip_visible_focus_crop: bool = False,
    ) -> dict[str, Any]:
        preview_seen.append(
            {
                "path": path,
                "viewports": viewports,
                "skip_visible_focus_crop": skip_visible_focus_crop,
                "focus_selector": focus_selector,
            }
        )
        return {"screenshots": [], "revisions": {}, "blocked_counts": {}}

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", fake_capture)
    prev = tools.execute(
        "wp_preview_page",
        {
            "site_id": "azom-no",
            "url": "https://azom.no/product-category/volvo/",
            "selector": ".products",
            "mode": "quick",
        },
        actor="oscar",
    )
    assert prev.data["ok"] is True
    assert prev.data["render_mode"] == "quick"
    assert preview_seen == [
        {
            "path": "/product-category/volvo/",
            "viewports": ["desktop"],
            "skip_visible_focus_crop": True,
            "focus_selector": ".products",
        }
    ]

    # Plan-scoped preflight_noop preserves preview_requires_shim, preflight_noop, suggested_selectors, live_calls=False
    class _FakeOps:
        def get(self, plan_id: str, *, site_id: str | None = None) -> dict[str, Any]:
            return {"plan_id": plan_id, "site_id": site_id, "risk": "low"}

        def live_preview(self, site_id: str, plan_id: str, **kwargs: Any) -> Any:
            from ecom_ops.wp_ops.models import WpOpsResult

            return WpOpsResult(
                True,
                "noop",
                {
                    "plan_id": plan_id,
                    "site_id": site_id,
                    "path": "/product-category/volvo/",
                    "render_mode": kwargs.get("mode", "full"),
                    "preview_rendered_changes": False,
                    "preview_noop_reason": "php_not_executed_in_static_overlay",
                    "preview_requires_shim": True,
                    "preflight_noop": True,
                    "suggested_selectors": [".products", "main"],
                    "live_calls": False,
                },
            )

    monkeypatch.setattr(tools, "_review_plans", lambda: _FakeOps())
    noop_out = tools.execute(
        "wp_preview_page",
        {"site_id": "azom-no", "plan_id": "wr-abcdef012345", "mode": "quick"},
        actor="oscar",
    )
    assert noop_out.data["ok"] is True
    assert noop_out.data["status"] == "preview_noop"
    assert noop_out.data["render_mode"] == "quick"
    assert noop_out.data["preview_requires_shim"] is True
    assert noop_out.data["preflight_noop"] is True
    assert noop_out.data["suggested_selectors"] == [".products", "main"]
    assert noop_out.data["live_calls"] is False


def test_component_and_workspace_paths_outline_upsert_shim_hint_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools = _setup_wp_env(tmp_path, monkeypatch)

    # 1. wp_read_theme_plugin_file: outline + multi-file paths
    outline_res = tools.execute(
        "wp_read_theme_plugin_file",
        {
            "site_id": "mock-staging",
            "theme": "azom-child",
            "path": "functions.php",
            "outline": "true",
        },
        actor="oscar",
    )
    assert outline_res.data["ok"] is True
    assert outline_res.data["mode"] == "outline"
    names = {e["name"] for e in outline_res.data["outline"]}
    assert "azom_render_slider" in names
    assert "woocommerce_before_shop_loop" in names
    assert "section#slider.azom-slider" in names

    multi_read = tools.execute(
        "wp_read_theme_plugin_file",
        {
            "site_id": "mock-staging",
            "kind": "theme",
            "slug": "azom-child",
            "paths": ["style.css", "functions.php", "assets/slider.js"],
            "mode": "outline",
        },
        actor="oscar",
    )
    assert multi_read.data["ok"] is True
    assert multi_read.data["count"] == 3
    assert len(multi_read.data["files"]) == 3
    assert ".hero-banner" in multi_read.data["content"]
    assert "initSlider" in multi_read.data["content"]

    # 2. Open workspace and test wp_workspace_read_file (paths + outline)
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "azom-child", "summary": "Slider fix"},
        actor="oscar",
    )
    assert opened.data["ok"] is True
    plan_id = opened.data["plan_id"]

    ws_multi = tools.execute(
        "wp_workspace_read_file",
        {"site_id": "mock-staging", "workspace_id": plan_id, "paths": ["style.css", "functions.php"], "outline": True},
        actor="oscar",
    )
    assert ws_multi.data["ok"] is True
    assert ws_multi.data["count"] == 2
    assert "azom_render_slider" in ws_multi.data["content"]

    # 3. wp_workspace_apply_changes: PHP-only edit -> preview_requires_shim=True!
    php_edit = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-staging",
            "plan_id": plan_id,
            "changes": [
                {
                    "path": "functions.php",
                    "op": "patch",
                    "old_text": "azom-slider",
                    "new_text": "azom-slider azom-slider--v2",
                }
            ],
        },
        actor="oscar",
    )
    assert php_edit.data["ok"] is True
    assert php_edit.data["preview_requires_shim"] is True
    assert "preview_shim" in php_edit.data["preview_shim_hint"]

    # 4. wp_workspace_apply_changes: failed_index + current_sha256 on PatchTargetNotFound
    bad_apply = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-staging",
            "plan_id": plan_id,
            "changes": [
                {"path": "style.css", "op": "edit", "old_text": "color: #111;", "new_text": "color: #123;"},
                {"path": "functions.php", "op": "edit", "old_text": "DOES_NOT_EXIST", "new_text": "X"},
            ],
        },
        actor="oscar",
    )
    assert bad_apply.data["ok"] is False
    assert bad_apply.data["failed_index"] == 1
    assert bad_apply.data["failed_path"] == "functions.php"
    assert len(bad_apply.data["current_sha256"]) == 64

    # 5. wp_workspace_apply_changes: op="upsert" creates new CSS AND updates existing CSS -> clears preview_requires_shim!
    upsert_res = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-staging",
            "plan_id": plan_id,
            "changes": [
                {"path": "assets/slider.css", "op": "upsert", "content": ".azom-slider { display: flex; }\n"},
                {
                    "path": "style.css",
                    "op": "upsert",
                    "old_text": "color: #111;",
                    "new_text": "color: #222;",
                },
            ],
        },
        actor="oscar",
    )
    assert upsert_res.data["ok"] is True
    assert "preview_requires_shim" not in upsert_res.data

    # Upsert again on existing assets/slider.css with full content replacement
    upsert_replace = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-staging",
            "plan_id": plan_id,
            "changes": [
                {"path": "assets/slider.css", "op": "upsert", "content": ".azom-slider { display: grid; gap: 12px; }\n"},
            ],
        },
        actor="oscar",
    )
    assert upsert_replace.data["ok"] is True

    # 6. wp_workspace_status: authoritative ReviewPlans diff_summary + preview_status + staging_ready + next_required_step
    # Seed artifacts/preview.json to verify authoritative visual_health_ok + preview_rendered_changes flow!
    art_dir = tmp_path / "wp_workspaces" / "mock-staging" / plan_id / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "preview.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    (art_dir / "preview.json").write_text(
        json.dumps({"visual_health": {"desktop": {"overflow_x": False, "zero_size": False, "warnings": []}}}),
        encoding="utf-8",
    )

    # Tested as Jonatan (WP_OPS_READ) to prove zero raw file content leaks!
    status = tools.execute(
        "wp_workspace_status",
        {"site_id": "mock-staging", "plan_id": plan_id},
        actor="jonatan",
    )
    assert status.data["ok"] is True
    assert status.data["diff_summary"]["files_changed"] == 3
    assert status.data["diff_stats"]["files"] == 3
    assert status.data["diff_stats"]["added_lines"] >= 3
    by_path = {row["path"]: row for row in status.data["changed_files"]}
    assert by_path["assets/slider.css"]["added_lines"] == 1
    assert by_path["style.css"]["added_lines"] == 1
    assert by_path["style.css"]["removed_lines"] == 1
    assert status.data["preview_status"]["preview_html_ready"] is True
    assert status.data["preview_status"]["preview_rendered_changes"] is True
    assert status.data["preview_status"]["visual_health_ok"] is True
    assert status.data["staging_ready"] is False
    assert status.data["next_required_step"] == "run_checks"
    # Zero raw source content leaked for WP_OPS_READ actor
    serialized = json.dumps(status.data)
    assert "display: grid" not in serialized
    assert "azom_render_slider" not in serialized
    assert hashlib.sha256(b"x").hexdigest() not in serialized


def test_wp_tool_guide_stays_within_headroom_budget() -> None:
    assert len(WP_TOOL_GUIDE) <= 6800
    for token in ("selectors", "viewports", "outline", "upsert"):
        assert token in WP_TOOL_GUIDE
