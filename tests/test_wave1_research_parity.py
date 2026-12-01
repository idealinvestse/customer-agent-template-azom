"""Wave 1 regression tests: research focus_question/objective, canonical schemas, and wp:/wp_site: taint."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ecom_ops.integrations.search.base import FetchResult
from ecom_ops.integrations.search.providers.exa import ExaSearchRoute
from ecom_ops.integrations.search.providers.parallel import ParallelSearchRoute
from ecom_ops.research import ResearchService, reset_research_service
from ecom_ops.research.engine import ResearchEngine, resolve_taint_for_target_ref
from ecom_ops.research.firewall import OutboundQueryFirewall, QueryTaintContext
from ecom_ops.research.models import SearchPolicyError
from ecom_ops.research.tools import (
    RESEARCH_TOOL_NAMES,
    RESEARCH_TOOL_SCHEMAS,
    execute_research_tool,
    get_research_tool_parameters,
)
from ecom_ops.wp_ops.tools.registry import TOOL_CAPABILITIES, TOOL_REGISTRY


def test_research_tool_schemas_canonical_parity_and_descriptions() -> None:
    assert set(RESEARCH_TOOL_SCHEMAS) == set(RESEARCH_TOOL_NAMES)

    for name in RESEARCH_TOOL_NAMES:
        canonical_params = RESEARCH_TOOL_SCHEMAS[name]["parameters"]
        wp_spec = TOOL_REGISTRY[name]
        assert wp_spec.schema == canonical_params, f"{name} drifted between RESEARCH_TOOL_SCHEMAS and TOOL_REGISTRY"
        assert wp_spec.schema is not canonical_params  # deep copy protects against shared mutation
        assert get_research_tool_parameters(name) == canonical_params

    # profile default and depth enum stay synced
    for name in ("web_search", "web_fetch_extract", "web_research_start"):
        assert TOOL_REGISTRY[name].schema["properties"]["profile"]["default"] == "auto"
    assert TOOL_REGISTRY["web_research_start"].schema["properties"]["depth"]["enum"] == [
        "auto",
        "quick",
        "standard",
        "deep",
    ]

    # 100% of properties in RESEARCH_TOOL_SCHEMAS and wp_ops web_research tools have descriptions
    for name in RESEARCH_TOOL_NAMES:
        props = RESEARCH_TOOL_SCHEMAS[name]["parameters"]["properties"]
        for prop_name, prop_schema in props.items():
            desc = prop_schema.get("description")
            assert isinstance(desc, str) and desc.strip(), (
                f"RESEARCH_TOOL_SCHEMAS[{name!r}].properties[{prop_name!r}] missing description"
            )

    for name in TOOL_CAPABILITIES["web_research"]:
        props = TOOL_REGISTRY[name].schema["properties"]
        for prop_name, prop_schema in props.items():
            desc = prop_schema.get("description")
            assert isinstance(desc, str) and desc.strip(), (
                f"TOOL_REGISTRY[{name!r}].schema.properties[{prop_name!r}] missing description"
            )


def test_fetch_extract_passes_objective_to_adapters_and_cache_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WEB_FETCH_ENABLED", "1")
    monkeypatch.delenv("AZOM_WEB_FETCH_KILL", raising=False)
    monkeypatch.setenv("PARALLEL_API_KEY", "par-test-key-123456")
    monkeypatch.setenv("EXA_API_KEY", "exa-test-key-123456")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    reset_research_service()

    parallel_objectives: list[str | None] = []
    exa_objectives: list[str | None] = []

    def _fake_parallel_extract(
        self: ParallelSearchRoute,
        url: str,
        *,
        objective: str | None = None,
        **_kwargs: Any,
    ) -> FetchResult:
        del self
        parallel_objectives.append(objective)
        if objective == "fallback-to-exa":
            return FetchResult(
                ok=False,
                url=url,
                final_url=url,
                title="",
                text="",
                content_type="text/markdown",
                status_code=503,
                latency_ms=5,
                error_class="SearchUnavailableError",
                error_code="http_503",
                provider="parallel",
            )
        return FetchResult(
            ok=True,
            url=url,
            final_url=url,
            title="Parallel Focus",
            text=f"Answer for: {objective}",
            content_type="text/markdown",
            status_code=200,
            latency_ms=8,
            provider="parallel",
        )

    def _fake_exa_extract(
        self: ExaSearchRoute,
        url: str,
        *,
        objective: str | None = None,
        **_kwargs: Any,
    ) -> FetchResult:
        del self
        exa_objectives.append(objective)
        return FetchResult(
            ok=True,
            url=url,
            final_url=url,
            title="Exa Focus",
            text=f"Exa answer for: {objective}",
            content_type="text/markdown",
            status_code=200,
            latency_ms=9,
            provider="exa",
        )

    monkeypatch.setattr(ParallelSearchRoute, "extract", _fake_parallel_extract)
    monkeypatch.setattr(ExaSearchRoute, "extract", _fake_exa_extract)

    # 1. execute_research_tool("web_fetch_extract", focus_question=...) reaches ParallelSearchRoute.extract
    out1 = execute_research_tool(
        "web_fetch_extract",
        {
            "url": "https://developer.woocommerce.com/docs/",
            "profile": "technical_docs",
            "focus_question": "Which HPOS hook replaces save_post_shop_order?",
        },
        actor="jonatan",
        data_dir=tmp_path / "data",
    )
    assert out1["ok"] is True
    assert parallel_objectives == ["Which HPOS hook replaces save_post_shop_order?"]
    assert "Which HPOS hook replaces save_post_shop_order?" in out1["content"]

    # 2. Same URL with a different objective must NOT reuse the previous cache entry
    svc = ResearchService(data_dir=tmp_path / "data")
    res2 = svc.fetch_extract(
        "https://developer.woocommerce.com/docs/",
        actor="jonatan",
        profile_id="technical_docs",
        objective="fallback-to-exa",
    )
    assert res2["ok"] is True
    assert res2["cached"] is False
    assert parallel_objectives[-1] == "fallback-to-exa"
    assert exa_objectives == ["fallback-to-exa"]
    assert res2["title"] == "Exa Focus"

    # 3. Same URL + same objective DOES hit cache cleanly
    res2_cached = svc.fetch_extract(
        "https://developer.woocommerce.com/docs/",
        actor="jonatan",
        profile_id="technical_docs",
        objective="fallback-to-exa",
    )
    assert res2_cached["cached"] is True
    assert len(exa_objectives) == 1
    reset_research_service()


def test_fetch_extract_blocks_tainted_objective_in_mock_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    svc = ResearchService(data_dir=tmp_path / "data")
    with pytest.raises(SearchPolicyError, match="taint_customer_name"):
        svc.fetch_extract(
            "https://baymard.com/blog/confirmation",
            actor="jonatan",
            objective="Vad gäller för Anna Svensson?",
            taint=QueryTaintContext(customer_names=("Anna Svensson",)),
        )


def test_resolve_taint_for_wp_and_wp_site_protects_secrets_and_canonical_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "wp-live-bridge-token-987654")
    monkeypatch.setenv("WP_SECRET_CUSTOM_UNREGISTERED", "unregistered-site-secret-12345")

    taint_site = resolve_taint_for_target_ref("wp_site:mock-shop", tmp_path)
    assert taint_site is not None
    assert "wp-live-bridge-token-987654" in taint_site.secrets
    assert "https://mock-shop.example.test" in taint_site.secrets

    taint_ws = resolve_taint_for_target_ref("wp:mock-shop:wr-0123456789ab", tmp_path)
    assert taint_ws is not None
    assert "wp-live-bridge-token-987654" in taint_ws.secrets
    assert "https://mock-shop.example.test" in taint_ws.secrets

    fw = OutboundQueryFirewall()
    with pytest.raises(SearchPolicyError, match="secret_detected"):
        fw.check_query("Check wp-live-bridge-token-987654 now", taint=taint_ws)
    with pytest.raises(SearchPolicyError, match="secret_detected"):
        fw.check_query("Audit https://mock-shop.example.test checkout", taint=taint_site)

    # Unregistered site_id still falls back to WP_SECRET_<SITE_ID>
    taint_unreg = resolve_taint_for_target_ref("wp_site:custom-unregistered", tmp_path)
    assert taint_unreg is not None
    assert "unregistered-site-secret-12345" in taint_unreg.secrets

    # ResearchService.start_research merges session taint with wp_site:* taint
    svc = ResearchService(data_dir=tmp_path / "data")
    with pytest.raises(SearchPolicyError, match="secret_detected"):
        svc.start_research(
            "Check https://mock-shop.example.test",
            actor="oscar",
            target_ref="wp_site:mock-shop",
            taint=QueryTaintContext(order_ids=("98765",)),
        )

    # ResearchEngine.run_job resolves wp:* taint for queued job as well
    job = svc.start_research(
        "WooCommerce checkout best practices",
        actor="oscar",
        depth="quick",
        target_ref="wp:mock-shop:wr-0123456789ab",
    )
    from ecom_ops.research.engine import _resolve_taint_for_job

    job_taint = _resolve_taint_for_job(job, tmp_path / "data")
    assert job_taint is not None
    assert "wp-live-bridge-token-987654" in job_taint.secrets
    assert "https://mock-shop.example.test" in job_taint.secrets
    assert ResearchEngine(store=svc.store, search_router=svc.search_router, fetcher=svc.fetcher) is not None
    with pytest.raises(SearchPolicyError, match="secret_detected"):
        svc.steer_research(job.research_id, "Check wp-live-bridge-token-987654", actor="oscar")
