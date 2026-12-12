"""Round-6 P0, P1 & P2 integration verification suite (transport-realistic):

- P0.1 + P1.5: Typed HTTP error taxonomy via real RequestsTransport / WooCommerceClient /
  WordPressClient / PinnedBridgeHttpTransport and zero raw remote body leaks.
- P0.2: Unified staging guards (AZOM_WP_STAGING_DEPLOY_ENABLED & /staging/safety)
  on all direct staging write paths.
- P0.3: Centralized callback registry and action-level restart protection for wpreview:prod_promote.
- P0.4: Explicit production_ready=false & physical host/secret isolation for azom-dk.
- P1.1: Release SHA & dashboard/bot service alignment on /live, /health, and /ready.
- P1.3 + P1.4: Fail-closed default GDPR anonymization and post-import verification in wp-staging-sync.sh.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from requests import ReadTimeout, Response

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import (  # noqa: E402
    LIVE_REGISTRY,
    MOCK_REGISTRY,
    load_dashboard_app,
)
from test_wp_staging_bot_and_cli import _setup_env  # noqa: E402

from bash_support import BASH, REPO_ROOT, posix, run_script  # noqa: E402
from ecom_ops.bot.callback_registry import (  # noqa: E402
    ACTION_CALLBACK_RE,
    CALLBACK_SPECS,
    callback_queue_kind,
    callback_spec,
    match_callback,
)
from ecom_ops.bot.catalog import execute_page_update, execute_product_update  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.site_content import execute_plugin_status  # noqa: E402
from ecom_ops.integrations._http_transport import (  # noqa: E402
    RemotePermissionDenied,
    RemoteRateLimited,
    RemoteValidationError,
    RemoteWriteOutcomeUnknown,
    RequestsTransport,
    TransportTimeout,
    TransportUnavailable,
)
from ecom_ops.integrations.woocommerce import WooCommerceClient  # noqa: E402
from ecom_ops.integrations.wordpress import WordPressClient  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    BridgeError,
    BridgeHostMismatch,
    PinnedBridgeHttpTransport,
)
from ecom_ops.ops_status import write_last_case_poll, write_service_release_marker  # noqa: E402
from ecom_ops.security import SecurityError  # noqa: E402
from ecom_ops.wp_ops.direct_write_policy import (  # noqa: E402
    DirectWritePolicyError,
    authorize_direct_write,
    is_definitive_write_rejection,
    reconcile_product_write_exception,
)
from ecom_ops.wp_ops.registry import load_sites, site_by_id  # noqa: E402
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402


def _make_response(status_code: int, text: str = "{}") -> Response:
    resp = Response()
    resp.status_code = status_code
    resp._content = text.encode("utf-8")
    resp._content_consumed = True
    return resp


def test_p01_p15_requests_transport_taxonomy_zero_body_leak_and_reconcile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.1 + P1.5: RequestsTransport classifies timeouts/5xx/429/4xx cleanly without leaking remote body."""
    monkeypatch.setattr("ecom_ops.integrations._http_transport.time.sleep", lambda _s: None)
    pii = "SYNTHETIC-CUSTOMER-PII-ORDER-999"

    class _StubSess:
        def __init__(self, result: Any) -> None:
            self._result = result

        def request(self, *_a: Any, **_kw: Any) -> Any:
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    # 1. ReadTimeout -> TransportTimeout (uncertain, never definitive)
    with pytest.raises(TransportTimeout) as exc_to:
        RequestsTransport(session=_StubSess(ReadTimeout(f"socket lost {pii}")), max_retries=0).request(
            "PUT", "https://mock.invalid/wp-json/wc/v3/products/501"
        )
    assert isinstance(exc_to.value, SecurityError)
    assert exc_to.value.definitive_rejection is False
    assert is_definitive_write_rejection(exc_to.value) is False
    assert pii not in str(exc_to.value)

    # 2. HTTP 503 -> TransportUnavailable (uncertain)
    with pytest.raises(TransportUnavailable) as exc_503:
        RequestsTransport(session=_StubSess(_make_response(503, pii)), max_retries=0).request(
            "PUT", "https://mock.invalid/wp-json/wc/v3/products/501"
        )
    assert exc_503.value.http_status == 503
    assert is_definitive_write_rejection(exc_503.value) is False
    assert pii not in str(exc_503.value)

    # 3. HTTP 429 -> RemoteRateLimited (uncertain)
    with pytest.raises(RemoteRateLimited) as exc_429:
        RequestsTransport(session=_StubSess(_make_response(429, pii)), max_retries=0).request(
            "POST", "https://mock.invalid/wp-json/wc/v3/products/501"
        )
    assert exc_429.value.http_status == 429
    assert is_definitive_write_rejection(exc_429.value) is False
    assert pii not in str(exc_429.value)

    # 4. HTTP 422 -> RemoteValidationError (definitive rejection) without body leak
    with pytest.raises(RemoteValidationError) as exc_422:
        RequestsTransport(session=_StubSess(_make_response(422, pii)), max_retries=0).request(
            "PUT", "https://mock.invalid/wp-json/wc/v3/products/501"
        )
    assert exc_422.value.http_status == 422
    assert is_definitive_write_rejection(exc_422.value) is True
    assert pii not in str(exc_422.value)
    assert exc_422.value.to_dict()["error_class"] == "RemoteValidationError"

    # 5. HTTP 403 -> RemotePermissionDenied (definitive) without body leak
    with pytest.raises(RemotePermissionDenied) as exc_403:
        RequestsTransport(session=_StubSess(_make_response(403, pii)), max_retries=0).request(
            "PUT", "https://mock.invalid/wp-json/wp/v2/pages/10"
        )
    assert exc_403.value.http_status == 403
    assert is_definitive_write_rejection(exc_403.value) is True
    assert pii not in str(exc_403.value)

    # 6. HTTP 200 invalid JSON -> RemoteWriteOutcomeUnknown (uncertain) without body leak
    with pytest.raises(RemoteWriteOutcomeUnknown) as exc_bad_json:
        RequestsTransport(session=_StubSess(_make_response(200, pii)), max_retries=0).request(
            "PUT", "https://mock.invalid/wp-json/wc/v3/products/501"
        )
    assert exc_bad_json.value.http_status == 200
    assert is_definitive_write_rejection(exc_bad_json.value) is False
    assert pii not in str(exc_bad_json.value)

    # 7. Real PinnedBridgeHttpTransport transport error & host mismatch
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.pinned_https_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(ReadTimeout(f"bridge lost {pii}")),
    )
    bridge_tr = PinnedBridgeHttpTransport(
        base_url="https://mock.example.test",
        secret="s" * 40,
        timeout=5.0,
    )
    with pytest.raises(BridgeError) as b_exc:
        bridge_tr.call("POST", "/staging/safety")
    assert b_exc.value.status == 0
    assert is_definitive_write_rejection(b_exc.value) is False
    assert pii not in str(b_exc.value)
    assert is_definitive_write_rejection(BridgeHostMismatch("wrong host")) is True

    # 8. reconcile_product_write_exception via real RequestsTransport ReadTimeout/503 polls multiple reads
    for err_exc in (exc_to.value, exc_503.value):
        reads = {"n": 0}

        def _delayed_fetch(reads_ref: dict[str, int] = reads) -> dict[str, Any]:
            reads_ref["n"] += 1
            return {"id": 501, "regular_price": "10" if reads_ref["n"] == 1 else "20"}

        outcome, res, _curr = reconcile_product_write_exception(
            exc=err_exc,
            expected_fields={"regular_price": "20"},
            before_snapshot={"regular_price": "10"},
            fetch_current=_delayed_fetch,
            attempts=3,
            delay_s=0.0,
        )
        assert outcome == "reconciled_applied"
        assert res.verified is True
        assert reads["n"] == 2


def test_p01_rollback_through_real_woocommerce_and_wp_transports_reconciles_lost_put(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.1 E2E: Real WooCommerceClient + WordPressClient over RequestsTransport handle lost PUT response accurately."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr("ecom_ops.integrations._http_transport.time.sleep", lambda _s: None)

    class _PriceSession:
        def __init__(self) -> None:
            self.price = "20"
            self.reads = 0

        def request(self, method: str, url: str, **kwargs: Any) -> Response:
            del url
            if method == "PUT":
                payload = kwargs.get("json") or {}
                if "regular_price" in payload:
                    self.price = str(payload["regular_price"])
                # Mutated remotely, then network drops before response reaches client
                raise ReadTimeout("lost PUT response")
            self.reads += 1
            return _make_response(200, f'{{"id": 501, "regular_price": "{self.price}"}}')

    woo_sess = _PriceSession()
    real_woo = WooCommerceClient(
        base_url="https://mock-shop.example.test",
        consumer_key="ck_test",
        consumer_secret="cs_test",
        transport=RequestsTransport(session=woo_sess, max_retries=0, backoff_base=0.0),  # type: ignore[arg-type]
    )
    svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    rec = svc.ledger.record_change(
        site_id="mock-shop",
        environment="production",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 10 -> 20",
        target_ref="product:501",
        before_data={"regular_price": "10"},
        after_data={"regular_price": "20"},
        metadata={"product_id": "501"},
    )
    rb_res = svc.execute_rollback(
        "mock-shop",
        rec["change_id"],
        actor="oscar",
        expected_before_sha256=rec["before_sha256"],
        woo_client=real_woo,
    )
    assert rb_res.ok is True, rb_res
    assert rb_res.data["rollback_verified"] is True
    assert woo_sess.price == "10"
    assert svc.ledger.get_change("mock-shop", rec["change_id"])["status"] == "rolled_back"  # type: ignore[index]

    # WordPressClient HTTP 422 is STILL treated as a definitive rejection without false success
    class _Wp422Sess:
        def request(self, method: str, url: str, **_kw: Any) -> Response:
            del url
            if method in {"POST", "PUT"}:
                return _make_response(422, '{"message":"invalid status PII-BODY"}')
            return _make_response(200, '{"id": 12, "title": {"raw": "Efter"}}')

    real_wp = WordPressClient(
        base_url="https://mock-shop.example.test",
        username="admin",
        app_password="app",
        transport=RequestsTransport(session=_Wp422Sess(), max_retries=0, backoff_base=0.0),  # type: ignore[arg-type]
    )
    rec_pg = svc.ledger.record_change(
        site_id="mock-shop",
        environment="production",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Sida 12",
        target_ref="page:12",
        before_data={"title": "Före"},
        after_data={"title": "Efter"},
        metadata={"item_id": "12"},
    )
    pg_rb = svc.execute_rollback(
        "mock-shop",
        rec_pg["change_id"],
        actor="oscar",
        expected_before_sha256=rec_pg["before_sha256"],
        wp_client=real_wp,
    )
    assert pg_rb.ok is False
    assert pg_rb.data["error_class"] == "RollbackFailed"
    assert "PII-BODY" not in pg_rb.message


def test_p02_direct_staging_writes_enforce_staging_deploy_and_safety_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.2: Direct writes to staging obey AZOM_WP_STAGING_DEPLOY_ENABLED & /staging/safety."""
    _setup_env(tmp_path, monkeypatch)
    (tmp_path / "wp_sites.yaml").write_text(MOCK_REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_SAFETY_REQUIRED", "1")
    monkeypatch.setenv("WOO_SECRET_MOCK_STAGING", "ck_stg:cs_stg")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "wp_user:wp_pass")

    # 1. Staging deploy disabled -> blocked across authorize_direct_write and all catalog/site executors
    with pytest.raises(DirectWritePolicyError, match="StagingDeployDisabled"):
        authorize_direct_write(
            kind="product_update",
            actor="oscar",
            site_id="mock-staging",
            fields={"regular_price": "999"},
        )

    ok_prod, msg_prod = execute_product_update(
        product_id="501",
        fields={"regular_price": "999"},
        actor="oscar",
        site_id="mock-staging",
    )
    assert ok_prod is False and "StagingDeployDisabled" in msg_prod

    ok_page, msg_page = execute_page_update(
        page_id="2",
        fields={"title": "Ny"},
        actor="oscar",
        site_id="mock-staging",
    )
    assert ok_page is False and "StagingDeployDisabled" in msg_page

    ok_plg, msg_plg = execute_plugin_status(
        plugin="akismet/akismet.php",
        status="active",
        actor="oscar",
        site_id="mock-staging",
    )
    assert ok_plg is False and "StagingDeployDisabled" in msg_plg

    # 2. Enabled staging deploy, but Bridge safety unavailable -> blocked (StagingUnsafe)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "0")
    with pytest.raises(DirectWritePolicyError, match="StagingUnsafe"):
        authorize_direct_write(
            kind="product_update",
            actor="oscar",
            site_id="mock-staging",
            fields={"regular_price": "999"},
        )

    # 3. Unsafe /staging/safety response (e.g. payment_gateways_disarmed=False) -> blocked (StagingUnsafe)
    class _UnsafeBridge:
        def staging_safety(self) -> dict[str, Any]:
            return {
                "ok": True,
                "safe_for_staging_deploy": False,
                "payment_gateways_disarmed": False,
                "blocking_reasons": ["payment_gateways_armed"],
            }

    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda *_a, **_kw: _UnsafeBridge(),
    )
    ok_unsafe, msg_unsafe = execute_product_update(
        product_id="501",
        fields={"regular_price": "999"},
        actor="oscar",
        site_id="mock-staging",
    )
    assert ok_unsafe is False and "StagingUnsafe" in msg_unsafe

    # 4. Verified safe /staging/safety -> allowed
    class _SafeBridge:
        def staging_safety(self) -> dict[str, Any]:
            return {
                "ok": True,
                "safe_for_staging_deploy": True,
                "payment_gateways_disarmed": True,
                "mail_blocked": True,
                "webhooks_paused": True,
                "noindex": True,
            }

    target = authorize_direct_write(
        kind="page_update",
        actor="oscar",
        site_id="mock-staging",
        fields={"title": "Säker"},
        bridge_client=_SafeBridge(),
    )
    assert target.site_id == "mock-staging"
    assert target.environment == "staging"


def test_p03_centralized_callback_registry_and_prod_promote_crash_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.3: Centralized callback registry classifies wpreview:prod_promote as action -> reconciliation on crash."""
    _setup_env(tmp_path, monkeypatch)
    spec = callback_spec("wpreview:prod_promote:wr-aaaaaaaaaaaa")
    assert spec is not None
    assert spec.name == "wpreview_prod_promote"
    assert spec.queue_kind == "action"
    assert spec.mutating is True
    assert spec.restart_policy == "reconcile_if_started"
    assert spec.idempotent is False
    assert callback_queue_kind("wpreview:prod_promote:wr-aaaaaaaaaaaa") == "action"
    assert ACTION_CALLBACK_RE.fullmatch("wpreview:prod_promote:wr-aaaaaaaaaaaa") is not None

    # Every WP action/read/cancel callback rendered in bot buttons must resolve in CALLBACK_SPECS
    for sample in (
        "wpreview:stg_push:wr-aaaaaaaaaaaa",
        "wpreview:stg_ok:wr-aaaaaaaaaaaa",
        "wpreview:stg_ok_g:wr-aaaaaaaaaaaa",
        "wpreview:stg_no:wr-aaaaaaaaaaaa",
        "wpreview:prod_prep:wr-aaaaaaaaaaaa",
        "wpreview:prod_promote:wr-aaaaaaaaaaaa",
        "wpreview:prod_prom_g:wr-aaaaaaaaaaaa",
        "wpreview:verify:wr-aaaaaaaaaaaa",
        "wpreview:changes:wr-aaaaaaaaaaaa",
        "wpreview:rb_prev:wr-aaaaaaaaaaaa",
        "wpreview:no:wr-aaaaaaaaaaaa",
        "wpfile:stage:fe-aaaaaaaaaaaa",
        "wpfile:no:fe-aaaaaaaaaaaa",
    ):
        assert match_callback(sample) is not None, f"Unregistered callback {sample}"
    for global_cb in (
        "wpreview:stg_ok_g:wr-aaaaaaaaaaaa",
        "wpreview:prod_prom_g:wr-aaaaaaaaaaaa",
    ):
        g_spec = callback_spec(global_cb)
        assert g_spec is not None
        assert g_spec.queue_kind == "action"
        assert g_spec.mutating is True
        assert g_spec.restart_policy == "reconcile_if_started"
        assert ACTION_CALLBACK_RE.fullmatch(global_cb) is not None
    assert len(CALLBACK_SPECS) >= 22

    store = TelegramJobStore(tmp_path / "jobs.sqlite3")
    accepted = store.accept_update(
        {
            "update_id": 9001,
            "callback_query": {
                "id": "cb-prod-1",
                "from": {"id": 100},
                "message": {"chat": {"id": 100}, "message_id": 77},
                "data": "wpreview:prod_promote:wr-aaaaaaaaaaaa",
            },
        }
    )
    assert accepted["disposition"] == "queued"
    job = store.claim_next(lease_seconds=-1)
    assert job is not None
    assert job["kind"] == "action"
    assert job["payload"]["display_title"] == "Promovera till prod wr-aaaaaaaaaaaa"

    store.mark_side_effect_started(job["job_id"])
    recovered = store.recover_after_restart()
    assert recovered == {"queued": 0, "reconciliation": 1}
    after = store.get_job(job["job_id"])
    assert after is not None and after["state"] == "needs_reconciliation"


def test_p04_dk_production_isolation_blocks_promote_and_direct_prod_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.4: azom-dk has production_ready=false + shared URL -> promote_to_production & direct prod writes blocked."""
    _setup_env(tmp_path, monkeypatch)
    sites = load_sites(LIVE_REGISTRY, apply_overlay=False)
    dk = site_by_id(sites, "azom-dk")
    assert dk is not None
    assert dk.production_ready is False
    assert dk.public_dict(credential_present=False)["production_ready"] is False

    # Promotion to azom-dk blocked cleanly with ProductionNotIsolated
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=LIVE_REGISTRY)
    res_promote = promo.promote_to_production(
        "azom-dk",
        "wr-aaaaaaaaaaaa",
        base_sha256="a" * 64,
        work_sha256="b" * 64,
        actor="oscar",
    )
    assert res_promote.ok is False
    assert res_promote.data["error_class"] == "ProductionNotIsolated"

    st = promo.staging_status("azom-dk", actor="jonatan")
    assert st.ok is True
    assert st.data["production_ready"] is False
    assert st.data["production_isolated"] is False

    # Direct production write to azom-dk blocked cleanly with ProductionNotIsolated
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    with pytest.raises(DirectWritePolicyError, match="ProductionNotIsolated"):
        authorize_direct_write(
            kind="product_update",
            actor="oscar",
            site_id="azom-dk",
            fields={"regular_price": "999"},
        )

    # Also verify shared canonical_url blocks even if production_ready=True
    (tmp_path / "wp_sites.yaml").write_text(
        "\n".join(
            [
                "sites:",
                "  - id: shop-prod",
                "    display_name: Shared Prod",
                "    canonical_url: https://shared.example.test",
                "    environment: production",
                "    production_ready: true",
                "    staging_site_id: shop-stg",
                "    business_owner: Azom",
                "    hosting_provider: hetzner",
                "    woocommerce: true",
                "    critical_urls: [https://shared.example.test/]",
                "    maintenance_window: none",
                "    secret_ref: WP_SECRET_SHARED_PROD",
                "  - id: shop-stg",
                "    display_name: Shared Stg",
                "    canonical_url: https://shared.example.test",
                "    environment: staging",
                "    production_site_id: shop-prod",
                "    business_owner: Azom",
                "    hosting_provider: hetzner",
                "    woocommerce: true",
                "    critical_urls: [https://shared.example.test/]",
                "    maintenance_window: none",
                "    secret_ref: WP_SECRET_SHARED_STG",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")
    with pytest.raises(DirectWritePolicyError, match="ProductionNotIsolated"):
        authorize_direct_write(
            kind="product_update",
            actor="oscar",
            site_id="shop-prod",
            fields={"regular_price": "999"},
        )

    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    shared_promo = StagingPromotionService(data_dir=tmp_path, registry_path=tmp_path / "wp_sites.yaml")
    res_shared_promote = shared_promo.promote_to_production(
        "shop-prod",
        "wr-aaaaaaaaaaaa",
        base_sha256="a" * 64,
        work_sha256="b" * 64,
        actor="oscar",
    )
    assert res_shared_promote.ok is False
    assert res_shared_promote.data["error_class"] == "ProductionNotIsolated"


def test_p11_health_and_ready_report_release_sha_and_block_unaligned_bot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.1: /live, /health, /ready expose release_sha & bot alignment; unaligned bot fails /ready in live mode."""
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_RELEASE_SHA", "rel-20261212")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    write_last_case_poll(ok=True, errors=0, created=0)

    # Aligned bot marker -> /ready 200
    write_service_release_marker("azom-bot", release_sha="rel-20261212")
    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()

    live_data = client.get("/live").get_json()
    assert live_data["release_sha"] == "rel-20261212"

    health_data = client.get("/health").get_json()
    assert health_data["release_sha"] == "rel-20261212"
    assert health_data["releases_aligned"] is True

    ready_ok = client.get("/ready")
    assert ready_ok.status_code == 200
    ready_json = ready_ok.get_json()
    assert ready_json["release_sha"] == "rel-20261212"
    assert ready_json["telegram_release"] == "rel-20261212"
    assert ready_json["releases_aligned"] is True

    # Mismatched bot release -> /ready returns 503 with releases_aligned=False
    write_service_release_marker("azom-bot", release_sha="rel-older-001")
    ready_bad = client.get("/ready")
    assert ready_bad.status_code == 503
    bad_json = ready_bad.get_json()
    assert bad_json["ok"] is False
    assert bad_json["releases_aligned"] is False
    assert bad_json["dashboard_release"] == "rel-20261212"
    assert bad_json["telegram_release"] == "rel-older-001"


def test_p13_p14_wp_staging_sync_anonymizes_by_default_and_verifies_pii(
    tmp_path: Path,
) -> None:
    """P1.3 + P1.4: bin/wp-staging-sync.sh runs GDPR anonymization + verification by default and stays LF-only."""
    for script_name in ("deploy.sh", "wp-staging-sync.sh"):
        raw = (REPO_ROOT / "bin" / script_name).read_bytes()
        assert b"\r\n" not in raw, f"{script_name} must remain LF-only"

    if BASH is None:
        pytest.skip("No working bash interpreter on host")

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "wp-config.php").write_text(
        "<?php define('WP_ENVIRONMENT_TYPE', 'staging');\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "sync.env"
    cfg.write_text(
        "\n".join(
            [
                'PROD_URL="https://azom.no"',
                'STAGING_URL="https://staging.azom.no"',
                f'PROD_WP_PATH="{posix(BASH, tmp_path / "prod")}"',
                f'STAGING_WP_PATH="{posix(BASH, staging_dir)}"',
                'PROD_DB_NAME="azom_prod"',
                'STAGING_DB_NAME="azom_staging"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 1. Plain --dry-run (WITHOUT --anonymize-customers) includes anonymization + PII verification + options
    proc_default = run_script(
        "wp-staging-sync.sh",
        ["--config", posix(BASH, cfg), "--dry-run"],
        env={"MSYS": "winsymlinks:nativestrict"},
    )
    assert proc_default.returncode == 0, proc_default.stderr
    assert "PII_VERIFICATION_FAILED" in proc_default.stdout
    assert "ANON_SQL_FAILED" in proc_default.stdout
    assert "woocommerce_sessions" in proc_default.stdout
    assert "azom_staging_anonymized" in proc_default.stdout

    # 2. --allow-unmasked-customers fails closed unless ALLOW_UNMASKED_STAGING_PII=1 is also set
    proc_refused = run_script(
        "wp-staging-sync.sh",
        ["--config", posix(BASH, cfg), "--dry-run", "--allow-unmasked-customers"],
        env={"MSYS": "winsymlinks:nativestrict"},
    )
    assert proc_refused.returncode != 0
    assert "ALLOW_UNMASKED_STAGING_PII=1" in proc_refused.stderr
