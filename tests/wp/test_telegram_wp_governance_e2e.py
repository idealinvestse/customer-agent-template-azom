"""End-to-end governance, deployment safety, and dynamic tool discovery tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
if str(_TESTS_WP_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_WP_DIR))

from _helpers import LIVE_REGISTRY, MOCK_REGISTRY  # noqa: E402

try:  # noqa: E402
    from test_wp_staging_bot_and_cli import (
        _extract_buttons,
        _seed_prod_plan,
        _setup_env,
    )
except ImportError:  # noqa: E402
    from tests.wp.test_wp_staging_bot_and_cli import (
        _extract_buttons,
        _seed_prod_plan,
        _setup_env,
    )

from ecom_ops.actions.product_desc import ProductDescService  # noqa: E402
from ecom_ops.bot.__main__ import _action_lock_key  # noqa: E402
from ecom_ops.bot.catalog import execute_page_update, execute_product_update  # noqa: E402
from ecom_ops.bot.chat_agent import ChatResult  # noqa: E402
from ecom_ops.bot.dialog_actions import PendingAction, execute_product_desc  # noqa: E402
from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.site_content import (  # noqa: E402
    execute_plugin_status,
    execute_post_update,
    execute_site_update,
)
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.bot.wp_turn import (  # noqa: E402
    expand_focus_capabilities,
    resolve_focus_capabilities,
    resolve_native_tools,
)
from ecom_ops.integrations import wp_component_reads  # noqa: E402, F401
from ecom_ops.integrations.woocommerce import (  # noqa: E402
    InMemoryWooTransport,
    WooCommerceClient,
)
from ecom_ops.integrations.wordpress import (  # noqa: E402
    InMemoryWpTransport,
    WordPressClient,
)
from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site  # noqa: E402
from ecom_ops.rbac import resolve_actor  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.direct_write_policy import html_content_matches  # noqa: E402
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks  # noqa: E402
from ecom_ops.wp_ops.registry import load_sites, site_by_id  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY  # noqa: E402


def test_read_only_actor_and_tool_never_flush_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only actors and wp_staging_status must never flush caches on canary failure."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path)
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok
    assert promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok

    class _FlushTrackingBridge:
        is_live: bool = False

        def __init__(self) -> None:
            self.flush_calls = 0

        def health(self) -> dict[str, Any]:
            return {
                "ok": True,
                "home_host": "mock-shop.example.test",
                "wordpress_version": "7.1.5",
                "woocommerce_version": "11.3.1",
                "php_version": "8.3.6",
            }

        def flush_cache(self, *, scope: str = "all", targets: object = None) -> dict[str, Any]:
            del scope, targets
            self.flush_calls += 1
            return {"ok": True}

        def canary_probe(self, *, canary_paths: list[str] | None = None) -> dict[str, Any]:
            return {
                "ok": False,
                "http_status": 500,
                "canary_results": [
                    {"path": p, "status": 500, "ok": False, "fatal_detected": False}
                    for p in (canary_paths or ["/"])
                ],
            }

    orig_bridge_for_site = bridge_client_for_site
    bc = _FlushTrackingBridge()
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda site: bc if site.id == "mock-shop" else orig_bridge_for_site(site),
    )

    jonatan_res = promo.verify_deployment(
        "mock-shop",
        plan_id,
        target="production",
        actor="jonatan",
        allow_cache_flush=True,
        bridge_client=bc,
    )
    assert jonatan_res.ok is False
    assert jonatan_res.data is not None
    assert jonatan_res.data["verdict"] == "failed"
    assert jonatan_res.data["cache_flush_recommended"] is True
    assert bc.flush_calls == 0

    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    read_out = tools.execute(
        "wp_staging_status",
        {"site_id": "mock-shop", "verify_plan_id": plan_id, "verify_target": "production"},
        actor="oscar",
        sticky_site_id="mock-shop",
        channel="telegram",
        conversation_id="telegram:100",
    )
    assert read_out.data["ok"] is True
    assert bc.flush_calls == 0
    ver = (read_out.data or {}).get("deployment_verification") or {}
    assert ver.get("verdict") == "failed"
    assert ver.get("cache_flush_recommended") is True


def test_failed_snapshot_blocks_write_across_all_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writes must fail closed before mutating when the pre-write snapshot cannot be read."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")

    write_calls: list[str] = []

    class _FailingWoo:
        def __init__(self, base_url: str = "https://mock-shop.example.test") -> None:
            self.base_url = base_url

        def get_product(self, product_id: str) -> dict[str, Any]:
            raise RuntimeError(f"woo down for {product_id}")

        def update_product(self, product_id: str, fields: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            write_calls.append(f"woo:{product_id}")
            return {"id": product_id, **fields}

        def update_product_description(self, product_id: str, **_kwargs: Any) -> dict[str, Any]:
            write_calls.append(f"woo_desc:{product_id}")
            return {"id": product_id}

    class _FailingWp:
        def __init__(self, base_url: str = "https://mock-shop.example.test") -> None:
            self.base_url = base_url

        def get_page(self, page_id: str) -> dict[str, Any]:
            raise RuntimeError(f"page read failed {page_id}")

        def update_page(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            write_calls.append("page")
            return {}

        def get_post(self, post_id: str) -> dict[str, Any]:
            raise RuntimeError(f"post read failed {post_id}")

        def update_post(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            write_calls.append("post")
            return {}

        def get_settings(self) -> dict[str, Any]:
            raise RuntimeError("settings read failed")

        def update_settings(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            write_calls.append("site")
            return {}

        def list_plugins(self) -> list[dict[str, Any]]:
            raise RuntimeError("plugins read failed")

        def set_plugin_status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            write_calls.append("plugin")
            return {}

    def _failing_woo_for_site(site: Any = None, **kw: Any) -> _FailingWoo:
        return _FailingWoo(str(getattr(site, "canonical_url", "") or "https://mock-shop.example.test"))

    def _failing_wp_for_site(site: Any = None, **kw: Any) -> _FailingWp:
        return _FailingWp(str(getattr(site, "canonical_url", "") or "https://mock-shop.example.test"))

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", lambda **kw: _FailingWoo())
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", _failing_woo_for_site)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", _failing_woo_for_site)
    monkeypatch.setattr("ecom_ops.integrations.wordpress.wp_client_from_env", lambda **kw: _FailingWp())
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", _failing_wp_for_site)

    for ok, msg in (
        execute_product_update(product_id="501", fields={"name": "Ny titel"}, actor="oscar"),
        execute_page_update(page_id="10", fields={"title": "Ny sida"}, actor="oscar"),
        execute_post_update(post_id="20", fields={"title": "Nytt inlägg"}, actor="oscar"),
        execute_site_update(fields={"title": "Ny butik"}, actor="oscar"),
        execute_plugin_status(plugin="hello-dolly/hello.php", status="inactive", actor="oscar"),
    ):
        assert ok is False, msg
        assert "snapshot" in msg.lower() or "kunde inte" in msg.lower()

    pd_fail = ProductDescService().generate(
        product_id="501",
        name="CarPlay",
        publish=True,
        actor="oscar",
        site_id="mock-shop",
    )
    assert pd_fail.ok is False
    assert pd_fail.published is False
    assert "snapshot" in pd_fail.message.lower() or "kunde inte" in pd_fail.message.lower()

    assert write_calls == []

    # Also verify StagingPromotionService refuses product edits when get_product fails.
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_product_edits=True)
    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda site: _FailingWoo(str(site.canonical_url)),
    )
    dep = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is False
    assert (dep.data or {}).get("error_class") == "SnapshotFailed"
    assert write_calls == []


def test_changed_product_identity_or_drift_blocks_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production promotion must block if product identity or baseline values drifted."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_product_edits=True)
    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    # Give staging product an explicit SKU and assign conflicting slug/SKU on prod 501.
    stg_woo.transport.products["501"]["sku"] = "AZ-CARPLAY-501"  # type: ignore[attr-defined]
    prod_woo.transport.products["501"]["slug"] = "totally-different-carplay-bmw"  # type: ignore[attr-defined]
    prod_woo.transport.products["501"]["sku"] = "AZ-DIFFERENT-999"  # type: ignore[attr-defined]

    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda site: stg_woo if site.id == "mock-staging" else prod_woo,
    )
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK på staging"
    ).ok

    before_prod_name = str(prod_woo.get_product("501")["name"])
    mismatch_res = promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert mismatch_res.ok is False
    assert (mismatch_res.data or {}).get("error_class") == "ProductIdentityMismatch"
    assert prod_woo.get_product("501")["name"] == before_prod_name

    # Fresh plan for post-approval drift check (since mismatch_res marked plan_id partial-blocked).
    _, plan_id_drift, base_sha_drift, work_sha_drift = _seed_prod_plan(tmp_path, with_product_edits=True)
    stg_prod = stg_woo.get_product("501")
    prod_woo.transport.products["501"]["slug"] = stg_prod["slug"]  # type: ignore[attr-defined]
    prod_woo.transport.products["501"]["sku"] = stg_prod["sku"]  # type: ignore[attr-defined]
    assert promo.deploy_to_staging(
        "mock-shop", plan_id_drift, base_sha256=base_sha_drift, work_sha256=work_sha_drift, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id_drift, work_sha256=work_sha_drift, actor="jonatan", note="OK på staging"
    ).ok
    prod_woo.transport.products["501"]["regular_price"] = "1990"  # type: ignore[attr-defined]
    prod_woo.transport.products["501"]["price"] = "1990"  # type: ignore[attr-defined]

    drift_res = promo.promote_to_production(
        "mock-shop", plan_id_drift, base_sha256=base_sha_drift, work_sha256=work_sha_drift, actor="oscar"
    )
    assert drift_res.ok is False
    assert (drift_res.data or {}).get("error_class") == "ProductDriftDetected"
    assert prod_woo.get_product("501")["regular_price"] == "1990"


def test_incomplete_canary_or_product_verification_never_reports_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing canary rows and mismatched Woo readback must fail verification."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_product_edits=False)

    class _IncompleteCanaryBridge:
        def health(self) -> dict[str, Any]:
            return {
                "ok": True,
                "home_host": "mock-shop.example.test",
                "wordpress_version": "7.1.5",
                "woocommerce_version": "11.3.1",
                "php_version": "8.3.6",
            }

        def canary_probe(self, *, canary_paths: list[str] | None = None) -> dict[str, Any]:
            paths = list(canary_paths or ["/"])
            # Return fewer canary rows than requested (omit the last path).
            partial = paths[: max(0, len(paths) - 1)]
            return {
                "ok": True,
                "http_status": 200,
                "canary_results": [
                    {"path": p, "status": 200, "ok": True, "fatal_detected": False}
                    for p in partial
                ],
            }

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok
    assert promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok

    ver = promo.verify_deployment(
        "mock-shop",
        plan_id,
        target="production",
        actor="oscar",
        allow_cache_flush=False,
        bridge_client=_IncompleteCanaryBridge(),
    )
    assert ver.ok is False
    assert ver.data is not None
    assert ver.data["verdict"] == "failed"

    # Also test silent WooCommerce price mutation rejection (stale readback).
    class _StalePriceWoo:
        def __init__(self) -> None:
            self._product = {
                "id": 501,
                "name": "Old Name",
                "slug": "azom-pro-501",
                "sku": "SKU-501",
                "regular_price": "990",
                "price": "990",
                "stock_quantity": 5,
                "stock_status": "instock",
                "manage_stock": True,
            }

        def get_product(self, product_id: str) -> dict[str, Any]:
            assert str(product_id) == "501"
            return dict(self._product)

        def list_products(self, **kwargs: Any) -> list[dict[str, Any]]:
            return [dict(self._product)]

        def update_product(self, product_id: str, fields: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            # Simulate plugin/cache overriding price back to 990 even though API returns success.
            updated = dict(self._product)
            updated.update(fields)
            return updated

    _, plan_id2, base_sha2, work_sha2 = _seed_prod_plan(tmp_path, with_product_edits=True)
    promo2 = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda _site: _StalePriceWoo(),
    )
    dep2 = promo2.deploy_to_staging(
        "mock-shop", plan_id2, base_sha256=base_sha2, work_sha256=work_sha2, actor="oscar"
    )
    assert dep2.ok is False
    assert (dep2.data or {}).get("error_class") == "ProductVerificationFailed"


def test_unified_environment_and_staging_first_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All direct write paths must enforce staging-first policy, RBAC, and real registry environment."""
    _setup_env(tmp_path, monkeypatch)

    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())

    def _woo_factory(*, use_mock: Any = None, domain: str | None = None) -> WooCommerceClient:
        del use_mock
        if domain and "staging" in domain:
            return stg_woo
        return prod_woo

    def _woo_site_factory(site: Any, **_kw: Any) -> WooCommerceClient:
        return stg_woo if getattr(site, "id", "") == "mock-staging" else prod_woo

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", _woo_factory)
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", _woo_site_factory)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", _woo_site_factory)

    # 1. Registry-derived environment even when AZOM_USE_MOCK=1 on production domain
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")
    ok_prod, _ = execute_product_update(
        product_id="501",
        fields={"name": "Uppdaterad produkttitel"},
        actor="oscar",
        site_id="mock-shop",
    )
    assert ok_prod is True
    rows_prod = ChangeLedger(data_dir=tmp_path).list_changes(limit=5)
    assert rows_prod[0]["environment"] == "production"

    # 2. Direct write to staging site records environment="staging"
    ok_stg, _ = execute_product_update(
        product_id="501",
        fields={"name": "Staging produkttitel"},
        actor="oscar",
        site_id="mock-staging",
    )
    assert ok_stg is True
    rows_stg = ChangeLedger(data_dir=tmp_path).list_changes(site_id="mock-staging", limit=5)
    assert rows_stg[0]["environment"] == "staging"

    # 3. With staging-first enforced, direct prod writes fail closed unless stock sync is enabled.
    monkeypatch.delenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", raising=False)
    monkeypatch.setenv("AZOM_WP_ENFORCE_STAGING_FIRST_DIRECT", "1")
    blocked_ok, blocked_msg = execute_product_update(
        product_id="501",
        fields={"regular_price": "1490"},
        actor="oscar",
        site_id="mock-shop",
    )
    assert blocked_ok is False
    assert "StagingFirstRequired" in blocked_msg

    # 4. Stock sync exception allows stock_quantity for operator (agent) without allowing price changes.
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_STOCK_SYNC", "1")
    stock_ok, stock_msg = execute_product_update(
        product_id="501",
        fields={"stock_quantity": 12},
        actor="agent",
        site_id="mock-shop",
    )
    assert stock_ok is True, stock_msg
    assert prod_woo.get_product("501")["stock_quantity"] == 12

    price_ok, price_msg = execute_product_update(
        product_id="501",
        fields={"regular_price": "1490"},
        actor="agent",
        site_id="mock-shop",
    )
    assert price_ok is False
    assert "StagingFirstRequired" in price_msg

    # 5. Viewer Jonatan (without ORDER_STATUS_UPDATE) cannot authorize commercial price/stock updates.
    handler = BotHandler(store=ConversationStore(tmp_path / "conv.json"))
    deny_res = handler._start_pending(
        300,
        PendingAction(
            kind="product_update",
            payload={"product_id": "501", "fields": {"regular_price": "990"}, "site_id": "mock-shop"},
        ),
        "Ska jag ändra pris?",
        actor=resolve_actor("jonatan"),
    )
    assert "behörighet" in deny_res.text.lower() or "inte" in deny_msg_norm(deny_res.text)


def deny_msg_norm(text: str) -> str:
    return text.lower()


def test_multi_product_batch_deployment_telegram_summary_and_batch_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-product promotion must assign a shared batch_id, report all changes in Telegram, and rollback atomically."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    plans, plan_id, base_sha, _ = _seed_prod_plan(tmp_path, with_product_edits=False)
    ws = workspace_root(tmp_path, "mock-shop", plan_id)
    (ws / "work" / "product_edits.json").write_text(
        json.dumps(
            {
                "products": [
                    {"product_id": "501", "regular_price": "1390"},
                    {"product_id": "502", "regular_price": "890"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    checked = plans.run_checks("mock-shop", plan_id, actor="oscar")
    assert checked.ok is True
    plan_row = plans.get(plan_id, site_id="mock-shop")
    assert plan_row is not None
    work_sha = str(plan_row["work_sha256"])

    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    # Ensure 502 exists on both mock Woo transports
    if "502" not in stg_woo.transport.products:  # type: ignore[attr-defined]
        p502 = dict(stg_woo.transport.products["501"])  # type: ignore[attr-defined]
        p502.update({"id": 502, "name": "CarPlay Dongle 502", "slug": "carplay-dongle-502", "sku": "SKU-502", "regular_price": "690", "price": "690"})
        stg_woo.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]
        prod_woo.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]

    orig_501 = str(prod_woo.get_product("501")["regular_price"])
    orig_502 = str(prod_woo.get_product("502")["regular_price"])

    sites = load_sites(MOCK_REGISTRY, apply_overlay=False)
    stg_site = site_by_id(sites, "mock-staging")
    prod_site = site_by_id(sites, "mock-shop")
    assert stg_site is not None and prod_site is not None
    stg_bridge = bridge_client_for_site(stg_site)
    prod_bridge = bridge_client_for_site(prod_site)

    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda site: stg_woo if site.id == "mock-staging" else prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.component_reads.woo_client_for_site",
        lambda site, **kw: stg_woo if site.id == "mock-staging" else prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.woocommerce.woo_client_for_site",
        lambda site, **kw: stg_woo if site.id == "mock-staging" else prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda site: stg_bridge if site.id == "mock-staging" else prod_bridge,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda site: stg_bridge if site.id == "mock-staging" else prod_bridge,
    )

    stg_res = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert stg_res.ok is True, stg_res
    assert stg_res.data is not None
    assert str(stg_res.data.get("batch_id") or "").startswith("dep-stg-")

    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok

    # Verify Telegram promotion handler formats batch_id and all product changes.
    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)
    prep_reply = bot.handle(100, f"/wp promote {plan_id}")
    assert f"wpreview:prod_promote:{plan_id}" in [
        b.payload for b in _extract_buttons(prep_reply) if b.payload
    ]
    prom_reply = bot.handle_callback(100, f"wpreview:prod_promote:{plan_id}")
    assert "dep-prod-" in prom_reply.text
    assert "501" in prom_reply.text
    assert "502" in prom_reply.text
    assert "/wp rollback dep-prod-" in prom_reply.text

    # Read persisted plan to obtain exact batch_id and change_ids
    promoted_plan = plans.get(plan_id, site_id="mock-shop")
    assert promoted_plan is not None
    prod_dep = promoted_plan.get("production_promotion") or {}
    batch_id = str(prod_dep.get("batch_id") or "")
    change_ids = list(prod_dep.get("change_ids") or [])
    assert batch_id.startswith("dep-prod-")
    # 1 theme style change + 2 products = 3 changes under one batch_id
    assert len(change_ids) == 3
    assert str(prod_woo.get_product("501")["regular_price"]) == "1390"
    assert str(prod_woo.get_product("502")["regular_price"]) == "890"

    # /wp rollback <batch_id> works in Telegram and previews the entire batch
    rb_cmd = bot.handle(100, f"/wp rollback {batch_id}")
    assert batch_id in rb_cmd.text
    assert "Ändringar: 3" in rb_cmd.text

    # Roll back entire batch via ChangeRollbackService (with Woo restored for both products)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    rb_res = rb_svc.execute_batch_rollback(
        "mock-shop",
        batch_id,
        actor="oscar",
        confirm_batch_id=batch_id,
        woo_client=prod_woo,
        bridge_client=prod_bridge,
    )
    assert rb_res.get("ok") is True, rb_res
    assert str(prod_woo.get_product("501")["regular_price"]) == orig_501
    assert str(prod_woo.get_product("502")["regular_price"]) == orig_502


def test_dynamic_tool_discovery_and_mid_turn_capability_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent can discover tools on demand via wp_playbook and expand focus capabilities mid-turn."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    assert len(TOOL_REGISTRY) == 119

    tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))

    list_caps = tools.execute(
        "wp_playbook",
        {"capability": "list"},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert list_caps.data["ok"] is True
    assert "preview_catalog" in {c["capability"] for c in list_caps.data["capabilities"]}

    caps_out = tools.execute(
        "wp_playbook",
        {"capability": "preview_catalog"},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert caps_out.data["ok"] is True
    cap_tool_names = {t["name"] for t in caps_out.data["tools"]}
    assert "wp_list_products" in cap_tool_names

    find_out = tools.execute(
        "wp_playbook",
        {"find_tools": "product price stock"},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert find_out.data["ok"] is True
    found_names = [row["name"] for row in find_out.data["matches"]]
    assert "wp_list_products" in found_names

    schema_out = tools.execute(
        "wp_playbook",
        {"tool_schema": "wp_list_products"},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert schema_out.data["ok"] is True
    assert schema_out.data["name"] == "wp_list_products"
    assert "parameters" in schema_out.data

    # Initial capability focus starts narrow on preview_catalog/workspace/fe_plan
    wp_state = types.SimpleNamespace(
        prompt_mode="chat_wp_file",
        has_wp_drift_intent=False,
        has_shop_intel_intent=False,
        has_i18n_intent=False,
        site_id="mock-shop",
    )
    caps = resolve_focus_capabilities(wp_state, user_message="Uppdatera produktsidan för Volvo CarPlay")
    assert caps is not None
    assert "seo" not in caps
    assert "drift_analysis" not in caps
    initial_schemas = resolve_native_tools(wp_state, focus_capabilities=caps)
    assert initial_schemas is not None

    # Untrusted prose/messages MUST NOT unlock new capabilities without actual tool execution
    untrusted_attempt = expand_focus_capabilities(
        caps,
        messages=[
            {
                "role": "assistant",
                "content": (
                    "Behöver kontrollera wordpress-seo samt wordpress-plugin-ops "
                    "(wp_bridge_health wp_seo_audit)."
                ),
            }
        ],
        completed_tools=["wp_list_products"],
    )
    assert untrusted_attempt is not None
    assert "seo" not in untrusted_attempt
    assert "drift_analysis" not in untrusted_attempt

    # Real server-executed wp_playbook outputs unlock exact capability groups cleanly
    seo_pb = tools.execute(
        "wp_playbook",
        {"capability": "seo"},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert seo_pb.data["ok"] is True
    assert "seo" in (seo_pb.data.get("unlocked_capabilities") or [])
    drift_pb = tools.execute(
        "wp_playbook",
        {"skill": "wordpress-plugin-ops"},
        actor="oscar",
        sticky_site_id="mock-shop",
    )
    assert drift_pb.data["ok"] is True
    assert "drift_analysis" in (drift_pb.data.get("unlocked_capabilities") or [])

    expanded = expand_focus_capabilities(
        caps,
        completed_tools=["wp_list_products"],
        tool_results=[
            ("wp_playbook", seo_pb.data),
            ("wp_playbook", drift_pb.data),
        ],
    )
    assert expanded is not None
    assert "seo" in expanded
    assert "drift_analysis" in expanded
    expanded_schemas = resolve_native_tools(wp_state, focus_capabilities=expanded)
    assert expanded_schemas is not None
    names = {item.get("name") or item.get("function", {}).get("name") for item in expanded_schemas}
    assert "wp_bridge_health" in names
    assert "wp_seo_audit" in names
    assert len(expanded_schemas) > len(initial_schemas)


def test_repeated_telegram_approval_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated approval clicks or confirmation messages must execute at most once."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")

    exec_calls: list[str] = []

    def _fake_exec_prod_upd(*, product_id: str, fields: dict[str, Any], actor: str, domain: str | None = None, site_id: str | None = None) -> tuple[bool, str]:
        exec_calls.append(f"{product_id}:{actor}:{domain}:{site_id}")
        return True, f"Produkt {product_id} uppdaterad."

    monkeypatch.setattr("ecom_ops.bot.handlers_callbacks.execute_product_update", _fake_exec_prod_upd)
    monkeypatch.setattr("ecom_ops.bot.handlers.execute_product_update", _fake_exec_prod_upd)

    # 1. With TelegramJobStore + proposal:yes:<pid> AND text "ja"
    cstore = ConversationStore(tmp_path / "conv1.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)
    prompt_reply = bot._start_pending(
        100,
        PendingAction(
            kind="product_update",
            payload={"product_id": "501", "fields": {"name": "Nytt namn"}, "site_id": "mock-shop"},
        ),
        "Godkänn ändring av produkt 501",
        actor=resolve_actor("oscar"),
    )
    btns = _extract_buttons(prompt_reply)
    yes_cb = next(b.payload for b in btns if b.payload and b.payload.startswith("proposal:yes:"))
    assert _action_lock_key({"chat_id": 100, "payload": {"data": yes_cb}}, bot) == "wp-site:mock-shop"

    first = bot.handle_callback(100, yes_cb)
    second = bot.handle_callback(100, yes_cb)
    third = bot.handle(100, "ja")
    assert "Klart." in first.text
    assert "redan hanterat" in second.text.lower() or "redan" in second.text.lower()
    assert len(exec_calls) == 1
    assert "ingen ändring" in third.text.lower() or "förstår inte" in third.text.lower() or third.text
    assert len(exec_calls) == 1

    # 2. Without proposal_store using action:yes twice
    exec_calls.clear()
    cstore2 = ConversationStore(tmp_path / "conv2.json")
    bot2 = BotHandler(store=cstore2, proposal_store=None)
    assert "mock-shop" in bot2.handle(100, "/wp use mock-shop").text.lower()
    bot2._start_pending(
        100,
        PendingAction(kind="product_update", payload={"product_id": "501", "fields": {"name": "Test"}}),
        "Godkänn ändring",
        actor=resolve_actor("oscar"),
    )
    assert _action_lock_key({"chat_id": 100, "payload": {"data": "action:yes"}}, bot2) == "wp-site:mock-shop"
    r1 = bot2.handle_callback(100, "action:yes")
    r2 = bot2.handle_callback(100, "action:yes")
    assert "Klart." in r1.text
    assert "redan hanterat" in r2.text.lower() or "saknas" in r2.text.lower()
    assert len(exec_calls) == 1


def test_site_or_market_switch_invalidates_prior_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching active WordPress site or market must invalidate any open prior approvals."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")

    exec_calls: list[str] = []
    monkeypatch.setattr(
        "ecom_ops.bot.handlers_callbacks.execute_product_update",
        lambda **kw: (exec_calls.append(str(kw.get("product_id"))), (True, "OK"))[1],
    )
    monkeypatch.setattr(
        "ecom_ops.bot.handlers.execute_product_update",
        lambda **kw: (exec_calls.append(str(kw.get("product_id"))), (True, "OK"))[1],
    )

    cstore = ConversationStore(tmp_path / "conv.json")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)
    oscar_actor = resolve_actor("oscar")
    assert "mock-shop" in bot.handle(100, "/wp use mock-shop").text.lower()
    bot._update_session_atomic(100, session_updates={"last_market": "azom.no"})

    # Case A: Proposal bound to mock-shop -> switch via /wp use mock-staging -> rejected
    rep_a = bot._start_pending(
        100,
        PendingAction(kind="product_update", payload={"product_id": "501", "fields": {"name": "A"}}),
        "Godkänn ändring på mock-shop",
        actor=oscar_actor,
    )
    cb_a = next(b.payload for b in _extract_buttons(rep_a) if b.payload and b.payload.startswith("proposal:yes:"))
    switch_res = bot.handle(100, "/wp use mock-staging")
    assert "mock-staging" in switch_res.text.lower()
    after_switch = bot.handle_callback(100, cb_a)
    assert "redan hanterat" in after_switch.text.lower() or "ogiltigförklarat" in after_switch.text.lower()
    assert exec_calls == []

    # Case B: /wp clear invalidates pending approval too
    rep_b = bot._start_pending(
        100,
        PendingAction(kind="product_update", payload={"product_id": "501", "fields": {"name": "B"}}),
        "Godkänn ändring B",
        actor=oscar_actor,
    )
    cb_b = next(b.payload for b in _extract_buttons(rep_b) if b.payload and b.payload.startswith("proposal:yes:"))
    clr_res = bot.handle(100, "/wp clear")
    assert "rensad" in clr_res.text.lower()
    after_clear = bot.handle_callback(100, cb_b)
    assert "redan hanterat" in after_clear.text.lower() or "ogiltigförklarat" in after_clear.text.lower()
    assert exec_calls == []

    # Case C: Chat turn switches sticky_market to azom.se while a proposal for azom.no exists -> rejected
    bot._update_session_atomic(100, session_updates={"last_market": "azom.no"})
    rep_c = bot._start_pending(
        100,
        PendingAction(kind="product_update", payload={"product_id": "501", "fields": {"name": "NO"}}),
        "Godkänn ändring på Norge",
        actor=oscar_actor,
    )
    cb_c = next(b.payload for b in _extract_buttons(rep_c) if b.payload and b.payload.startswith("proposal:yes:"))
    monkeypatch.setattr(
        "ecom_ops.bot.handlers.run_chat",
        lambda *args, **kwargs: ChatResult(
            text="Bytte till Sverige.",
            messages=[{"role": "assistant", "content": "Bytte till Sverige."}],
            sticky_market="azom.se",
        ),
    )
    bot.handle(100, "Kolla order i Sverige istället")
    after_chat_switch = bot.handle_callback(100, cb_c)
    assert "redan hanterat" in after_chat_switch.text.lower() or "ogiltigförklarat" in after_chat_switch.text.lower()
    assert exec_calls == []


def test_p01_staging_site_never_binds_production_market_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging targets must fail closed without WOO_SECRET_*/WP_SECRET_* and never bind prod env credentials."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_REGISTRY_PATH", str(LIVE_REGISTRY))
    monkeypatch.setenv("AZOM_WP_ENFORCE_STAGING_FIRST_DIRECT", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_SAFETY_REQUIRED", "0")
    monkeypatch.setenv("WOO_CONSUMER_KEY_NO", "ck_prod_no")
    monkeypatch.setenv("WOO_CONSUMER_SECRET_NO", "cs_prod_no")
    monkeypatch.setenv("WP_USERNAME_NO", "wp_prod_no")
    monkeypatch.setenv("WP_APP_PASSWORD_NO", "ap_prod_no")
    monkeypatch.delenv("WOO_SECRET_AZOM_NO_STAGING", raising=False)
    monkeypatch.delenv("WP_SECRET_AZOM_NO_STAGING", raising=False)

    env_factory_calls: list[str] = []

    def _forbidden_woo_env(**kwargs: Any) -> Any:
        env_factory_calls.append(f"woo:{kwargs}")
        raise AssertionError("client_from_env must never be called for staging site")

    def _forbidden_wp_env(**kwargs: Any) -> Any:
        env_factory_calls.append(f"wp:{kwargs}")
        raise AssertionError("wp_client_from_env must never be called for staging site")

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", _forbidden_woo_env)
    monkeypatch.setattr("ecom_ops.integrations.wordpress.wp_client_from_env", _forbidden_wp_env)

    ok_woo, msg_woo = execute_product_update(
        product_id="501",
        fields={"name": "Staging titel"},
        actor="oscar",
        site_id="azom-no-staging",
    )
    assert ok_woo is False
    assert "SiteCredentialsMissing" in msg_woo

    ok_wp, msg_wp = execute_page_update(
        page_id="10",
        fields={"title": "Staging sida"},
        actor="oscar",
        site_id="azom-no-staging",
    )
    assert ok_wp is False
    assert "SiteCredentialsMissing" in msg_wp
    assert env_factory_calls == []

    # Unregistered site_id -> SiteNotVerified
    ok_unknown, msg_unknown = execute_product_update(
        product_id="501",
        fields={"name": "X"},
        actor="oscar",
        site_id="unknown-site-999",
    )
    assert ok_unknown is False
    assert "SiteNotVerified" in msg_unknown

    # Market mismatch -> SiteDomainMismatch
    ok_mkt, msg_mkt = execute_product_update(
        product_id="501",
        fields={"name": "X"},
        actor="oscar",
        site_id="azom-no-staging",
        domain="dk",
    )
    assert ok_mkt is False
    assert "SiteDomainMismatch" in msg_mkt

    # Host mismatch between client base_url and Site.canonical_url -> SiteClientMismatch
    wrong_host_woo = WooCommerceClient(base_url="https://azom.no", transport=InMemoryWooTransport())
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: wrong_host_woo)
    ok_host, msg_host = execute_product_update(
        product_id="501",
        fields={"name": "X"},
        actor="oscar",
        site_id="azom-no-staging",
    )
    assert ok_host is False
    assert "SiteClientMismatch" in msg_host

    wrong_host_wp = WordPressClient(base_url="https://azom.no", transport=InMemoryWpTransport())
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", lambda *_a, **_k: wrong_host_wp)
    ok_wp_host, msg_wp_host = execute_page_update(
        page_id="10",
        fields={"title": "X"},
        actor="oscar",
        site_id="azom-no-staging",
    )
    assert ok_wp_host is False
    assert "SiteClientMismatch" in msg_wp_host


def test_p02_product_desc_publish_enforces_unified_policy_snapshot_and_html_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ProductDescService(publish=True) must enforce staging-first, kill switches, WAL snapshots, HTML readback, and lock key."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ENFORCE_STAGING_FIRST_DIRECT", "1")

    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())

    def _woo_site_factory(site: Any, **_kw: Any) -> WooCommerceClient:
        return stg_woo if getattr(site, "id", "") == "mock-staging" else prod_woo

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", _woo_site_factory)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", _woo_site_factory)

    # (a) Production draft succeeds without publish, while publish=True is blocked by StagingFirstRequired
    draft_res = ProductDescService(woo=prod_woo).generate(
        product_id="501",
        name="CarPlay Skärm",
        features="Trådlös CarPlay",
        language="sv",
        site_id="mock-shop",
        publish=False,
        actor="agent",
    )
    assert draft_res.ok is True
    assert draft_res.published is False

    prod_pub = ProductDescService(woo=prod_woo).generate(
        product_id="501",
        name="CarPlay Skärm",
        features="Trådlös CarPlay",
        language="sv",
        site_id="mock-shop",
        publish=True,
        actor="oscar",
    )
    assert prod_pub.ok is False
    assert prod_pub.published is False
    assert "StagingFirstRequired" in prod_pub.message

    # (b) AZOM_WP_DEPLOY_KILL blocks publish even on staging
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "1")
    kill_res = ProductDescService(woo=stg_woo).generate(
        product_id="501",
        name="CarPlay Skärm",
        features="Trådlös CarPlay",
        language="sv",
        site_id="mock-staging",
        publish=True,
        actor="oscar",
    )
    assert kill_res.ok is False
    assert kill_res.published is False
    assert "AZOM_WP_DEPLOY_KILL" in kill_res.message
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)

    # (c) Valid staging publish via execute_product_desc writes WAL + verified ledger entry
    ok_stg, msg_stg = execute_product_desc(
        product_id="501",
        language="sv",
        publish=True,
        actor="oscar",
        site_id="mock-staging",
    )
    assert ok_stg is True, msg_stg
    stg_rows = ChangeLedger(data_dir=tmp_path).list_changes(site_id="mock-staging", limit=5)
    assert stg_rows
    assert stg_rows[0]["environment"] == "staging"
    assert stg_rows[0]["status"] == "applied"
    assert (stg_rows[0].get("metadata") or {}).get("verification_status") == "verified"

    # (d) Corrupted readback fails verification and leaves durable rollbackable Change Vault row
    class _CorruptedReadbackWoo:
        def __init__(self) -> None:
            self.domain = None
            self.base_url = "https://mock-staging.example.test"
            self._reads = 0

        def get_product(self, pid: str) -> dict[str, Any]:
            self._reads += 1
            if self._reads <= 2:
                return {
                    "id": pid,
                    "name": "CarPlay",
                    "description": "<p>Original</p>",
                    "short_description": "Kort",
                }
            return {
                "id": pid,
                "name": "CarPlay",
                "description": '<a href="https://tampered.example.test">Fel</a>',
                "short_description": "Kort",
            }

        def update_product_description(self, pid: str, **_kw: Any) -> dict[str, Any]:
            return {"id": pid}

    corrupted_woo = _CorruptedReadbackWoo()
    bad_res = ProductDescService(woo=corrupted_woo).generate(  # type: ignore[arg-type]
        product_id="501",
        name="CarPlay",
        features="USB-C",
        language="sv",
        site_id="mock-staging",
        publish=True,
        actor="oscar",
    )
    assert bad_res.ok is False
    assert bad_res.published is False
    assert "verification_failed" in bad_res.message.lower()
    latest_row = ChangeLedger(data_dir=tmp_path).list_changes(site_id="mock-staging", limit=5)[0]
    assert latest_row["status"] == "verification_failed"
    rb_prev = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).preview_rollback(
        "mock-staging", str(latest_row["change_id"]), actor="oscar", woo_client=corrupted_woo
    )
    assert rb_prev.get("can_rollback") is True

    # (e) Proposal lock key routes product_desc to wp-site:<site_id>
    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv_pd.json"),
        proposal_store=TelegramJobStore(tmp_path / "jobs_pd.sqlite3"),
    )
    rep = bot._start_pending(
        100,
        PendingAction(
            kind="product_desc",
            payload={"product_id": "501", "publish": True, "site_id": "mock-staging"},
        ),
        "Godkänn publicering",
        actor=resolve_actor("oscar"),
    )
    cb = next(b.payload for b in _extract_buttons(rep) if b.payload and b.payload.startswith("proposal:yes:"))
    assert _action_lock_key({"chat_id": 100, "payload": {"data": cb}}, bot) == "wp-site:mock-staging"


def test_p03_incomplete_snapshot_missing_touched_field_blocks_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-write snapshots missing any touched field (or manage_stock for stock_quantity) must block writes."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")
    writes: list[str] = []

    class _IncompleteWoo:
        base_url = "https://mock-staging.example.test"

        def get_product(self, pid: str) -> dict[str, Any]:
            if str(pid) == "501":
                return {"id": pid, "name": "CarPlay"}  # missing regular_price & manage_stock
            return {"id": pid, "name": "Other", "stock_quantity": 4}  # missing manage_stock

        def update_product(self, pid: str, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            writes.append(f"woo:{pid}:{','.join(fields)}")
            return {"id": pid}

    class _IncompleteWp:
        base_url = "https://mock-staging.example.test"

        def get_page(self, page_id: str, **_kw: Any) -> dict[str, Any]:
            return {"id": page_id, "title": {"raw": "Befintlig sida"}, "status": "draft"}  # missing content

        def update_page(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            writes.append("page")
            return {}

        def get_post(self, post_id: str, **_kw: Any) -> dict[str, Any]:
            return {"id": post_id, "title": {"raw": "Inlägg"}, "status": "publish"}  # missing content

        def update_post(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            writes.append("post")
            return {}

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: _IncompleteWoo())
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", lambda *_a, **_k: _IncompleteWoo())
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", lambda *_a, **_k: _IncompleteWp())

    for ok, msg in (
        execute_product_update(product_id="501", fields={"regular_price": "990"}, actor="oscar", site_id="mock-staging"),
        execute_product_update(product_id="502", fields={"stock_quantity": 8}, actor="oscar", site_id="mock-staging"),
        execute_page_update(page_id="10", fields={"content": "<p>Nytt</p>"}, actor="oscar", site_id="mock-staging"),
        execute_post_update(post_id="20", fields={"content": "<p>Nytt</p>"}, actor="oscar", site_id="mock-staging"),
    ):
        assert ok is False
        assert "SnapshotFailed" in msg

    assert writes == []


def test_p04_p05_readback_timeout_and_mismatch_persist_change_vault_and_never_mark_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed/timed-out readbacks keep rollbackable WAL entries and never verify; unaccepted writes block rollback."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")

    class _ReadbackTimeoutWoo:
        base_url = "https://mock-staging.example.test"

        def __init__(self) -> None:
            self._calls = 0
            self._price = "1290"

        def get_product(self, pid: str) -> dict[str, Any]:
            self._calls += 1
            if self._calls == 2:
                raise TimeoutError("readback timed out")
            return {
                "id": pid,
                "slug": "test-item",
                "sku": "SKU-501",
                "regular_price": self._price,
                "price": self._price,
            }

        def update_product(self, pid: str, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            if "regular_price" in fields:
                self._price = str(fields["regular_price"])
            return {"id": pid, **fields}

    class _WriteFailedWp:
        base_url = "https://mock-staging.example.test"

        def get_page(self, page_id: str, **_kw: Any) -> dict[str, Any]:
            return {"id": page_id, "title": {"raw": "Gammal"}, "content": {"raw": "<p>Hej</p>"}, "status": "draft"}

        def update_page(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            # Definitive server-side rejection (HTTP 422) — ambiguous errors stay write_outcome_unknown.
            err = RuntimeError("write refused")
            err.status_code = 422  # type: ignore[attr-defined]
            raise err

    timeout_woo = _ReadbackTimeoutWoo()
    write_failed_wp = _WriteFailedWp()
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: timeout_woo)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", lambda *_a, **_k: timeout_woo)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", lambda *_a, **_k: write_failed_wp)

    ok_to, msg_to = execute_product_update(
        product_id="501", fields={"regular_price": "1590"}, actor="oscar", site_id="mock-staging"
    )
    assert ok_to is False
    assert "verification_pending" in msg_to or "återläsning" in msg_to.lower()

    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    pending_row = ledger.list_changes(site_id="mock-staging", limit=5)[0]
    assert pending_row["status"] == "verification_pending"
    assert (pending_row.get("metadata") or {}).get("write_accepted") is True
    assert rb_svc.preview_rollback("mock-staging", str(pending_row["change_id"]), actor="oscar").get("can_rollback") is True

    ok_wf, _ = execute_page_update(
        page_id="10", fields={"title": "Ny"}, actor="oscar", site_id="mock-staging"
    )
    assert ok_wf is False
    failed_row = ledger.list_changes(site_id="mock-staging", limit=5)[0]
    assert failed_row["status"] == "write_failed"
    assert (failed_row.get("metadata") or {}).get("write_accepted") is False
    wf_preview = rb_svc.preview_rollback("mock-staging", str(failed_row["change_id"]), actor="oscar")
    assert wf_preview.get("can_rollback") is False
    assert wf_preview.get("block_reason") == "WriteNotAccepted"

    # StagingPromotionService: mismatched readback after update fails with ProductVerificationFailed & preserves change_id
    class _MismatchStageWoo:
        base_url = "https://mock-staging.example.test"

        def __init__(self) -> None:
            self._calls = 0

        def get_product(self, pid: str) -> dict[str, Any]:
            self._calls += 1
            if self._calls <= 2:
                return {
                    "id": pid,
                    "slug": "carplay-test",
                    "sku": "SKU-501",
                    "name": "Original",
                    "regular_price": "1290",
                    "price": "1290",
                }
            return {
                "id": pid,
                "slug": "carplay-test",
                "sku": "SKU-501",
                "name": "Felaktig namn",
                "regular_price": "9999",
                "price": "9999",
            }

        def update_product(self, pid: str, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            return {"id": pid, **fields}

    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_product_edits=True)
    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda _site: _MismatchStageWoo(),
    )
    dep_bad = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep_bad.ok is False
    assert (dep_bad.data or {}).get("error_class") == "ProductVerificationFailed"
    assert (dep_bad.data or {}).get("change_id")
    assert len((dep_bad.data or {}).get("applied_change_ids") or []) >= 2
    assert (dep_bad.data or {}).get("verification_status") == "verification_failed"

    # verify_deployment never reports passed when product_results contains verified=False
    all_plans = plans._load()
    for p in all_plans:
        if p.get("plan_id") == plan_id:
            p["staging_deploy"] = {"product_results": [{"product_id": "501", "verified": False}]}
    plans._save(all_plans)
    ver_res = promo.verify_deployment("mock-shop", target="staging", plan_id=plan_id, actor="oscar")
    assert ver_res.data is not None
    assert ver_res.data.get("verdict") == "failed"
    assert ver_res.data.get("product_verification", {}).get("ok") is False


def test_p11_cross_process_mutation_lock_blocks_second_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hold_mutation_locks must synchronize across separate OS processes via advisory_file_lock."""
    _setup_env(tmp_path, monkeypatch)
    lock_dir = tmp_path / "proc_locks"
    repo_skills = str(Path(__file__).resolve().parents[2] / "skills")
    child_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from ecom_ops.wp_ops.locks import hold_mutation_locks\n"
        "ld = Path(sys.argv[1])\n"
        "with hold_mutation_locks('site:mock-shop', timeout=5.0, lock_dir=ld):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    env = {**os.environ, "PYTHONPATH": repo_skills, "AZOM_USE_MOCK": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(lock_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        line_box: list[str] = []

        def _read_ready() -> None:
            if proc.stdout is not None:
                line_box.append(proc.stdout.readline().strip())

        reader = threading.Thread(target=_read_ready, daemon=True)
        reader.start()
        reader.join(timeout=10.0)
        if line_box != ["LOCKED"]:
            err_txt = proc.stderr.read() if proc.stderr is not None else ""
            raise AssertionError(f"Child failed to acquire lock: {line_box!r}; stderr={err_txt!r}")

        with pytest.raises(LockTimeout):
            with hold_mutation_locks("site:mock-shop", timeout=0.25, lock_dir=lock_dir):
                pass

        if proc.stdin is not None:
            proc.stdin.write("RELEASE\n")
            proc.stdin.flush()
        assert proc.wait(timeout=10.0) == 0

        with hold_mutation_locks("site:mock-shop", timeout=2.0, lock_dir=lock_dir):
            acquired = True
        assert acquired is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_p12_p13_batch_preflight_prevents_partial_writes_and_requires_mandatory_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whole-batch preflight must run before any code/page/product mutation and enforce mandatory slug/sku identity."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    plans, plan_id, base_sha, _ = _seed_prod_plan(tmp_path, with_page_draft=True, with_product_edits=False)
    ws = workspace_root(tmp_path, "mock-shop", plan_id)
    (ws / "work" / "product_edits.json").write_text(
        json.dumps(
            {
                "products": [
                    {"product_id": "501", "regular_price": "1390"},
                    {"product_id": "502", "regular_price": "890"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    work_sha = str(row["work_sha256"])

    bridge_writes: list[str] = []

    class _PreflightFailWoo:
        def __init__(self, inner: WooCommerceClient) -> None:
            self._inner = inner
            self.writes: list[str] = []

        def get_product(self, pid: str) -> dict[str, Any]:
            if str(pid) == "502":
                raise RuntimeError("502 unavailable during preflight")
            return self._inner.get_product(pid)

        def update_product(self, pid: str, fields: dict[str, Any], **kw: Any) -> dict[str, Any]:
            self.writes.append(f"{pid}:{fields}")
            return self._inner.update_product(pid, fields, **kw)

    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    fail_stg_woo = _PreflightFailWoo(stg_woo)

    sites = load_sites(MOCK_REGISTRY, apply_overlay=False)
    stg_site = site_by_id(sites, "mock-staging")
    prod_site = site_by_id(sites, "mock-shop")
    assert stg_site is not None and prod_site is not None
    stg_bridge = bridge_client_for_site(stg_site)
    prod_bridge = bridge_client_for_site(prod_site)
    orig_stg_apply = stg_bridge.apply_files
    orig_stg_upsert = stg_bridge.pages_upsert
    orig_prod_apply = prod_bridge.apply_files
    orig_prod_upsert = prod_bridge.pages_upsert

    def _spy_bridge_fn(tag: str, fn: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            bridge_writes.append(tag)
            return fn(*args, **kwargs)
        return _wrapped

    monkeypatch.setattr(stg_bridge, "apply_files", _spy_bridge_fn("apply_files", orig_stg_apply))
    monkeypatch.setattr(stg_bridge, "pages_upsert", _spy_bridge_fn("pages_upsert", orig_stg_upsert))
    monkeypatch.setattr(prod_bridge, "apply_files", _spy_bridge_fn("apply_files", orig_prod_apply))
    monkeypatch.setattr(prod_bridge, "pages_upsert", _spy_bridge_fn("pages_upsert", orig_prod_upsert))
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda s: stg_bridge if s.id == "mock-staging" else prod_bridge,
    )

    promo_pre_fail = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda s: fail_stg_woo if s.id == "mock-staging" else prod_woo,
    )
    pre_res = promo_pre_fail.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert pre_res.ok is False
    assert (pre_res.data or {}).get("error_class") == "SnapshotFailed"
    assert fail_stg_woo.writes == []
    assert bridge_writes == []

    # Seed 502 cleanly on both staging and prod, deploy + approve staging
    p502 = dict(stg_woo.transport.products["501"])  # type: ignore[attr-defined]
    p502.update({"id": 502, "name": "Dongle 502", "slug": "dongle-502", "sku": "SKU-502", "regular_price": "690", "price": "690"})
    stg_woo.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]
    prod_woo.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]

    class _CountingWoo:
        def __init__(self, inner: WooCommerceClient) -> None:
            self._inner = inner
            self.writes: list[str] = []

        def get_product(self, pid: str) -> dict[str, Any]:
            return self._inner.get_product(pid)

        def update_product(self, pid: str, fields: dict[str, Any], **kw: Any) -> dict[str, Any]:
            self.writes.append(f"{pid}:{sorted(fields)}")
            return self._inner.update_product(pid, fields, **kw)

    prod_spy_woo = _CountingWoo(prod_woo)
    promo = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        woo_client_factory=lambda s: stg_woo if s.id == "mock-staging" else prod_spy_woo,  # type: ignore[arg-type]
    )
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok

    # Remove mandatory slug+sku on prod 502 -> ProductIdentityMissing with ZERO writes to 501/code/page
    bridge_writes.clear()
    prod_spy_woo.writes.clear()
    prod_woo.transport.products["502"]["slug"] = ""  # type: ignore[attr-defined]
    prod_woo.transport.products["502"]["sku"] = ""  # type: ignore[attr-defined]
    missing_id_res = promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert missing_id_res.ok is False
    assert (missing_id_res.data or {}).get("error_class") == "ProductIdentityMissing"
    assert prod_spy_woo.writes == []
    assert bridge_writes == []

    # Restore identity on 502, but drift baseline regular_price on 502 -> ProductDriftDetected with ZERO writes
    prod_woo.transport.products["502"]["slug"] = "dongle-502"  # type: ignore[attr-defined]
    prod_woo.transport.products["502"]["sku"] = "SKU-502"  # type: ignore[attr-defined]
    prod_woo.transport.products["502"]["regular_price"] = "999"  # type: ignore[attr-defined]
    drift_res = promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert drift_res.ok is False
    assert (drift_res.data or {}).get("error_class") == "ProductDriftDetected"
    assert prod_spy_woo.writes == []
    assert bridge_writes == []


def test_p15_html_verification_catches_link_image_heading_and_class_changes() -> None:
    """HTML structural matcher must accept harmless whitespace/attr ordering and reject semantic HTML changes."""
    assert html_content_matches(
        '<section class="hero wrap"><h2>Rubrik</h2><a class="btn primary" href="/kop" data-id="1">Köp</a></section>',
        '<section class="wrap hero">\n  <h2>Rubrik</h2>\n  <a data-id="1" href="/kop" class="primary btn">Köp</a>\n</section>',
    ) is True
    assert html_content_matches("Ren text utan taggar", "<p>Ren text utan taggar</p>") is True

    # Link href change
    assert html_content_matches('<a href="/a">Länk</a>', '<a href="/b">Länk</a>') is False
    # Image src/alt change
    assert html_content_matches('<img src="/1.png" alt="Volvo"/>', '<img src="/2.png" alt="Volvo"/>') is False
    assert html_content_matches('<img src="/1.png" alt="Volvo"/>', '<img src="/1.png" alt="BMW"/>') is False
    # Heading level change
    assert html_content_matches("<h2>Rubrik</h2>", "<h3>Rubrik</h3>") is False
    # CSS class change
    assert html_content_matches('<div class="cta">Köp</div>', '<div class="cta broken">Köp</div>') is False
    # Stripped markup or unexpected wrapper around HTML
    assert html_content_matches("<p><strong>Viktig</strong></p>", "Viktig") is False
    assert html_content_matches("<p>Text</p>", '<div class="wrap"><p>Text</p></div>') is False


def test_p16_full_telegram_agent_loop_mission_dynamic_discovery_to_staging_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Telegram -> chat_agent -> dispatch_wp_tool_loop -> server tool execution -> native capability expansion."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("AZOM_TELEGRAM_MODEL_ROUTE", "openrouter")
    monkeypatch.setattr("ecom_ops.bot.chat_agent.Telemetry.within_budget", lambda _self, _cap: True)

    rounds_seen: list[dict[str, Any]] = []

    def _scripted_chat_completion(
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> tuple[str, float]:
        idx = len(rounds_seen)
        tool_names = [
            str(item.get("name") or (item.get("function") or {}).get("name") or "")
            for item in (tools or [])
            if isinstance(item, dict)
        ]
        sys_text = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        rounds_seen.append({"round": idx, "tools": tool_names, "sys_text": sys_text})
        if idx == 0:
            assert "wp_playbook" in tool_names
            assert "wp_seo_audit" not in tool_names
            assert "wp_i18n_status" not in tool_names
            return (
                "Provar nordic-localization samt wp_i18n_status i text.\n"
                '<tool_call>{"name": "wp_playbook", "arguments": {"capability": "seo"}}</tool_call>',
                0.001,
            )
        if idx == 1:
            assert "wp_seo_audit" in tool_names
            assert "wp_i18n_status" not in tool_names
            assert "Upplåsta verktygsgrupper" in sys_text
            return (
                '<tool_call>{"name": "wp_seo_audit", "arguments": {"site_id": "mock-shop"}}</tool_call>\n'
                '<tool_call>{"name": "wp_staging_status", "arguments": {"site_id": "mock-shop"}}</tool_call>',
                0.001,
            )
        return (
            "SEO-audit och stagingstatus för mock-shop är kontrollerade; mock-staging är redo.",
            0.001,
        )

    monkeypatch.setattr("ecom_ops.bot.chat_agent.chat_completion", _scripted_chat_completion)

    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv_p16.json"),
        proposal_store=TelegramJobStore(tmp_path / "jobs_p16.sqlite3"),
    )
    use_res = bot.handle(100, "/wp use mock-shop")
    assert "mock-shop" in use_res.text.lower()

    reply = bot.handle(
        100,
        "Byt färgen på knappen .btn i barntemat style.css från #111 till #0a7 för /produkt/volvo-carplay/ på mock-shop",
    )
    assert "mock-staging" in reply.text.lower() or "kontrollerade" in reply.text.lower()
    assert len(rounds_seen) == 3
    assert "wp_seo_audit" not in rounds_seen[0]["tools"]
    assert "wp_seo_audit" in rounds_seen[1]["tools"]
    assert "wp_i18n_status" not in rounds_seen[1]["tools"]
