"""Regression tests for Self-Healing Package 1 across Bridge, WP tools, and Chat deploy."""

from __future__ import annotations

import base64
from dataclasses import replace

import pytest
from _helpers import MOCK_REGISTRY

try:
    from test_chat_deploy_and_validation import _assert_menu_limits
    from test_wp_staging_bot_and_cli import (
        _extract_buttons,
        _seed_prod_plan,
        _setup_env,
    )
except ImportError:
    from tests.wp.test_chat_deploy_and_validation import _assert_menu_limits
    from tests.wp.test_wp_staging_bot_and_cli import (
        _extract_buttons,
        _seed_prod_plan,
        _setup_env,
    )

from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.store import ConversationStore
from ecom_ops.integrations.wp.bridge_client import BridgeError, WpBridgeClient
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.registry import load_sites
from ecom_ops.wp_ops.review.workspace_io import workspace_root
from ecom_ops.wp_ops.review.workspace_ops import patch_work_file
from ecom_ops.wp_ops.review_workspace import ReviewError
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService
from ecom_ops.wp_ops.tools.arg_normalizer import normalize_same_site_url_path


def test_bridge_read_retry_retries_transient_errors_and_never_retries_mutations() -> None:
    calls: list[tuple[str, str]] = []

    class _FlakyTransport:
        is_mock = False
        base_url = "https://mock-shop.example.test"

        def __init__(self) -> None:
            self.health_attempts = 0

        def call(
            self,
            method: str,
            route: str,
            *,
            params: object = None,
            payload: object = None,
            **kw: object,
        ) -> dict[str, object]:
            del params, payload, kw
            calls.append((method, route))
            if route == "/azom-ops/v1/health":
                self.health_attempts += 1
                if self.health_attempts < 3:
                    raise BridgeError("Transient 503", status=503, error_code="upstream", retryable=True)
                return {"ok": True, "home_host": "mock-shop.example.test"}
            if route == "/azom-ops/v1/health/canary":
                raise BridgeError("Bad request", status=400, error_code="invalid", retryable=False)
            if route == "/azom-ops/v1/apply":
                raise BridgeError("503 on apply", status=503, error_code="upstream", retryable=True)
            return {"ok": True}

    transport = _FlakyTransport()
    # Keep unit test zero-latency by making is_live return False only for sleep check
    client = WpBridgeClient(
        site_id="mock-shop",
        transport=transport,  # type: ignore[arg-type]
        expected_host="mock-shop.example.test",
    )
    # 1. health() retries transient 503 twice and succeeds on 3rd try
    res = client.health()
    assert res["ok"] is True
    assert transport.health_attempts == 3

    # 2. Non-retryable 400 on canary_probe does NOT retry
    calls.clear()
    with pytest.raises(BridgeError):
        client.canary_probe(canary_paths=["/"])
    assert calls == [("POST", "/azom-ops/v1/health/canary")]

    # 3. Mutating apply_files NEVER retries even on 503 retryable=True
    calls.clear()
    with pytest.raises(BridgeError):
        client.apply_files(change_id="chg-1234567890ab", kind="theme", slug="t", entries=[], files={})
    assert calls == [("POST", "/azom-ops/v1/apply")]


def test_verify_deployment_auto_flushes_cache_and_reprobes_on_canary_miss(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok
    assert promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok

    class _CacheHealingBridge:
        def __init__(self) -> None:
            self.flushed = False
            self.canary_calls = 0

        def get_snapshot(self, *, kind: str, slug: str, path: str) -> dict[str, object]:
            import hashlib

            data = (workspace_root(tmp_path, "mock-shop", plan_id) / "work" / path).read_bytes()  # type: ignore[arg-type]
            return {
                "exists": True,
                "content": base64.b64encode(data).decode(),
                "sha256": hashlib.sha256(data).hexdigest(),
            }

        def health(self) -> dict[str, object]:
            return {
                "ok": True,
                "home_host": "mock-shop.example.test",
                "wordpress_version": "7.1.5",
                "woocommerce_version": "11.3.1",
                "php_version": "8.3.6",
            }

        def flush_cache(self, *, scope: str = "all", targets: object = None) -> dict[str, object]:
            del targets
            assert scope == "all"
            self.flushed = True
            return {"ok": True}

        def canary_probe(self, *, canary_paths: list[str] | None = None) -> dict[str, object]:
            self.canary_calls += 1
            if not self.flushed:
                return {
                    "ok": False,
                    "http_status": 500,
                    "canary_results": [
                        {"path": p, "status": 500, "ok": False, "fatal_detected": False}
                        for p in (canary_paths or ["/"])
                    ],
                }
            return {
                "ok": True,
                "http_status": 200,
                "canary_results": [
                    {"path": p, "status": 200, "ok": True, "fatal_detected": False}
                    for p in (canary_paths or ["/"])
                ],
            }

    healing_bc = _CacheHealingBridge()
    res = promo.verify_deployment(
        "mock-shop", plan_id, target="production", actor="oscar", bridge_client=healing_bc
    )
    assert res.ok is True, res
    assert res.data is not None
    assert healing_bc.flushed is True
    assert healing_bc.canary_calls == 2
    assert res.data["cache_flushed_and_retried"] is True
    assert res.data["verdict"] == "passed"
    assert res.data["canary_passed"] == res.data["canary_total"]


def test_wc_template_overrides_audit_falls_back_to_bridge_on_copy_read_failed(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    tools = WpAgentTools(service=svc)

    monkeypatch.setattr(
        "ecom_ops.wp_ops.tools.components.resolve_active_theme",
        lambda tools, site_id, actor, site_obj, **kw: ("azom-child", None, True),
    )
    monkeypatch.setattr(
        "ecom_ops.wp_ops.review_workspace.read_theme_woo_files",
        lambda transport, root, slug: (_ for _ in ()).throw(ReviewError("CopyReadFailed")),
    )
    monkeypatch.setattr(
        svc,
        "bridge_files_tree",
        lambda site_id, **kw: type(
            "R",
            (),
            {
                "ok": True,
                "data": {
                    "live_calls": True,
                    "tree": {
                        "entries": [
                            {"path": "woocommerce", "kind": "dir", "size": 0},
                            {"path": "woocommerce/checkout/thankyou.php", "kind": "file", "size": 240},
                        ],
                        "truncated": False,
                    },
                },
            },
        )(),
    )
    b64_php = base64.b64encode(b"<?php\n/**\n * @version 8.0.0\n */\necho 'Tak';\n").decode("ascii")
    monkeypatch.setattr(
        svc,
        "bridge_get_snapshot",
        lambda site_id, **kw: type(
            "R",
            (),
            {
                "ok": True,
                "data": {"live_calls": True, "snapshot": {"exists": True, "content": b64_php}},
            },
        )(),
    )
    monkeypatch.setattr(
        svc,
        "bridge_woo_config",
        lambda site_id, **kw: type("R", (), {"ok": False, "data": {}})(),
    )

    out = tools.execute("wc_template_overrides_audit", {"site_id": "mock-shop"}, actor="oscar")
    assert out.data["ok"] is True, out.data
    assert out.data["transport"] == "wp_bridge"
    assert out.data["has_woocommerce_dir"] is True
    assert out.data["total_overrides"] == 1
    assert "woocommerce/checkout/thankyou.php" in out.data["critical_overrides"]


def test_normalize_same_site_url_path_accepts_configured_aliases_only(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    # Direct helper test
    assert (
        normalize_same_site_url_path(
            "https://azom.dk/webshop/",
            "https://azomdk.staging.intelliserve.se",
            site_aliases=("azom.dk", "danmark"),
        )
        == "/webshop/"
    )
    # Query strings & foreign hosts remain blocked
    assert (
        normalize_same_site_url_path(
            "https://azom.dk/?p=12",
            "https://azomdk.staging.intelliserve.se",
            site_aliases=("azom.dk",),
        )
        == "https://azom.dk/?p=12"
    )
    assert (
        normalize_same_site_url_path(
            "https://evil.example.com/webshop/",
            "https://azomdk.staging.intelliserve.se",
            site_aliases=("azom.dk",),
        )
        == "https://evil.example.com/webshop/"
    )

    # Full WpAgentTools normalization with patched site aliases
    from ecom_ops.wp_ops import agent_tools as agent_tools_mod
    from ecom_ops.wp_ops import registry as reg_mod

    orig_sites = load_sites(MOCK_REGISTRY, data_dir=tmp_path)  # type: ignore[arg-type]
    aliased_sites = tuple(
        replace(s, aliases=("azom.dk", "shop.azom.dk")) if s.id == "mock-shop" else s
        for s in orig_sites
    )
    monkeypatch.setattr(reg_mod, "load_sites", lambda *a, **kw: aliased_sites)
    monkeypatch.setattr(agent_tools_mod, "load_sites", lambda *a, **kw: aliased_sites)
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    tools = WpAgentTools(service=svc)

    # Mock preview fetch_live_html so we verify cleaned path reaches handler
    captured: list[str] = []
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.live_preview_enabled", lambda: True
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path, **kw: (captured.append(path) or {"html": "<main>Hej</main>", "status": 200, "bytes": 16}),
    )
    res = tools.execute(
        "wp_fetch_page_html",
        {"site_id": "mock-shop", "path": "https://www.azom.dk/webshop/"},
        actor="oscar",
    )
    assert res.data["ok"] is True, res.data
    assert captured == ["/webshop/"]


def test_patch_work_file_unique_whitespace_and_crlf_tolerance(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    _, plan_id, _, _ = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    ws = workspace_root(tmp_path, "mock-shop", plan_id)  # type: ignore[arg-type]
    target_file = ws / "work" / "custom.css"

    # 1. CRLF + indentation difference with unique match succeeds
    target_file.write_bytes(b".hero {\r\n    color: #111;\r\n    gap: 8px;\r\n}\r\n")
    patched = patch_work_file(
        ws,
        "custom.css",
        ".hero {\n  color: #111;\n  gap: 8px;\n}",
        ".hero {\n    color: #0a7;\n    gap: 12px;\n}",
    )
    assert patched["path"] == "custom.css"
    new_bytes = target_file.read_bytes()
    assert b"\r\n" in new_bytes
    assert b"#0a7" in new_bytes

    # 2. Ambiguous whitespace match still fails closed with PatchAmbiguous
    target_file.write_text(".a {\n color: #111;\n}\n.b {\n  color: #111;\n}\n", encoding="utf-8")
    with pytest.raises(ReviewError, match="PatchAmbiguous"):
        patch_work_file(ws, "custom.css", "   color: #111;  ", "color: #222;")

    # 3. Missing target still raises PatchTargetNotFound
    with pytest.raises(ReviewError, match="PatchTargetNotFound"):
        patch_work_file(ws, "custom.css", ".nonexistent { color: #000; }", ".x {}")


def test_failed_verify_offers_rollback_web_button_and_cache_retry_line(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok
    assert promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok

    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.StagingPromotionService.verify_deployment",
        lambda self, site_id, pid, **kw: type(
            "Res",
            (),
            {
                "ok": False,
                "message": "Fel vid validering",
                "data": {
                    "verdict": "failed",
                    "target": "production",
                    "target_site_id": "mock-shop",
                    "site_id": "mock-shop",
                    "plan_id": pid,
                    "plan_status": "deployed",
                    "change_id": "chg-1234567890ab",
                    "snapshot_recorded": True,
                    "bridge_ok": True,
                    "canary_paths": ["/"],
                    "canary_passed": 0,
                    "canary_total": 1,
                    "canary_failures": ["/ (500 fatal)"],
                    "cache_flushed_and_retried": True,
                    "issues": ["Kanarie fel på / (500 fatal)."],
                },
            },
        )(),
    )

    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv.sqlite3"),  # type: ignore[operator]
        proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"),  # type: ignore[operator]
    )
    reply = bot.handle_callback(100, f"wpreview:verify:{plan_id}")
    assert "Självhelning: cache rensad + kanarie omprovad." in reply.text
    assert "/wp rollback chg-1234567890ab" in reply.text
    btns = _assert_menu_limits(reply.actions)
    assert any(b.label == "Återställ (Web)" and b.url and "chg-1234567890ab" in b.url for b in btns)
    assert any(b.payload == f"wpreview:verify:{plan_id}" for b in _extract_buttons(reply))
