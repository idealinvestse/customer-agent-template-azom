"""Round-4 P0 & P1 hardening verification suite for rollback readback, reconcile RBAC, Omnibus sale_price, polling, and Telegram status UI."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
import sys

if str(_TESTS_WP_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_WP_DIR))

from _helpers import (  # noqa: E402
    MOCK_REGISTRY,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
)
from test_wp_staging_bot_and_cli import (  # noqa: E402
    _run_cli,
    _setup_env,
)

from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.woocommerce import (  # noqa: E402
    InMemoryWooTransport,
    WooCommerceClient,
)
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    WpBridgeClient,
)
from ecom_ops.rbac import clear_rbac_cache  # noqa: E402
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.direct_write_policy import (  # noqa: E402
    reconcile_product_write_exception,
    reconcile_wp_write_exception,
)
from ecom_ops.wp_ops.registry import load_sites, site_by_id  # noqa: E402
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402
from ecom_ops.wp_ops.tools.loop_state import (  # noqa: E402
    LoopBudget,
    LoopPolicy,
    ReviewMetaTracker,
)
from ecom_ops.wp_ops.tools.types import ToolOutput  # noqa: E402


def test_p01_post_rollback_readback_verification_refuses_false_rolled_back_on_stale_and_unreadable_entity_and_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.1 + P0.2: Stale or unreadable readback after rollback refuses false rolled_back across entity & file."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    # 1. Entity (Woo product) silently ignores rollback write -> readback stays "1390"
    p_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 1200 -> 1390",
        target_ref="product:501",
        before_data={"regular_price": "1200"},
        after_data={"regular_price": "1390"},
    )
    p_cid = p_rec["change_id"]

    class _StaleWoo:
        def get_product(self, product_id: str | int) -> dict[str, Any]:
            return {"id": int(product_id), "regular_price": "1390", "price": "1390"}

        def update_product(self, product_id: str | int, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            # Pretend Woo accepted the write while DB remained unchanged ("1390")
            del fields
            return {"id": int(product_id), "regular_price": "1390", "price": "1390"}

    fail_prod_rb = rb_svc.execute_rollback(
        "mock-staging",
        p_cid,
        actor="oscar",
        expected_before_sha256=p_rec["before_sha256"],
        woo_client=_StaleWoo(),
    )
    assert fail_prod_rb.ok is False
    assert fail_prod_rb.data["error_class"] == "RollbackVerificationFailed"

    refreshed_prod = ledger.get_change("mock-staging", p_cid)
    assert refreshed_prod is not None
    assert refreshed_prod["status"] == "applied"
    assert refreshed_prod["metadata"]["rollback_status"] == "rollback_verification_failed"
    assert refreshed_prod["metadata"]["last_rollback_change_id"]
    attempts = ledger.find_rollback_attempts("mock-staging", p_cid)
    assert len(attempts) == 1
    assert attempts[0]["status"] == "rollback_verification_failed"

    # 2. Bridge file rollback mismatch -> Bridge rollback returns ok=True but get_snapshot still returns "/* new */"
    f_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="file_edit",
        transport="bridge",
        actor="oscar",
        summary="Bridge style.css edit",
        target_ref="theme:azom-child:style.css",
        file_entries=[
            {"path": "style.css", "before_present": True, "after_present": True, "kind": "theme", "slug": "azom-child"}
        ],
        before_files={"style.css": b"/* old */"},
        after_files={"style.css": b"/* new */"},
        metadata={"kind": "theme", "slug": "azom-child"},
    )
    f_cid = f_rec["change_id"]

    class _StaleFileBridge:
        is_live = False

        def rollback(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True}

        def get_snapshot(self, *, kind: str, slug: str, path: str) -> dict[str, Any]:
            del kind, slug, path
            return {"exists": True, "content": base64.b64encode(b"/* new */").decode("ascii")}

    fail_file_rb = rb_svc.execute_rollback(
        "mock-staging",
        f_cid,
        actor="oscar",
        expected_before_sha256=f_rec["before_sha256"],
        bridge_client=_StaleFileBridge(),
    )
    assert fail_file_rb.ok is False
    assert fail_file_rb.data["error_class"] == "RollbackVerificationFailed"
    refreshed_file = ledger.get_change("mock-staging", f_cid)
    assert refreshed_file is not None
    assert refreshed_file["status"] == "applied"
    assert refreshed_file["metadata"]["rollback_status"] == "rollback_verification_failed"

    # 3. Unreadable entity after rollback -> RollbackOutcomeUnknown
    pg_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Sida titel",
        target_ref="page:11",
        before_data={"title": "Gammal"},
        after_data={"title": "Ny"},
    )
    pg_cid = pg_rec["change_id"]
    pg_calls = {"updates": 0}

    class _TimeoutReadbackWp:
        def get_page(self, page_id: str | int) -> dict[str, Any]:
            if pg_calls["updates"] == 0:
                return {"id": int(page_id), "title": "Ny"}
            raise TimeoutError("Readback timed out")

        def update_page(self, page_id: str | int, **fields: Any) -> dict[str, Any]:
            pg_calls["updates"] += 1
            return {"id": int(page_id), **fields}

    unknown_pg_rb = rb_svc.execute_rollback(
        "mock-staging",
        pg_cid,
        actor="oscar",
        expected_before_sha256=pg_rec["before_sha256"],
        wp_client=_TimeoutReadbackWp(),
    )
    assert unknown_pg_rb.ok is False
    assert unknown_pg_rb.data["error_class"] == "RollbackOutcomeUnknown"
    refreshed_pg = ledger.get_change("mock-staging", pg_cid)
    assert refreshed_pg is not None
    assert refreshed_pg["status"] == "applied"
    assert refreshed_pg["metadata"]["rollback_status"] == "rollback_outcome_unknown"
    pg_attempts = ledger.find_rollback_attempts("mock-staging", pg_cid)
    assert len(pg_attempts) == 1
    assert pg_attempts[0]["status"] == "rollback_outcome_unknown"

    # 4. Stateful Woo product succeeds & reads back "1200" -> marks original rolled_back
    p_ok_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 1200 -> 1390 (verifierad)",
        target_ref="product:501",
        before_data={"regular_price": "1200"},
        after_data={"regular_price": "1390"},
    )
    p_ok_state = {"price": "1390"}

    class _StatefulWoo:
        def get_product(self, product_id: str | int) -> dict[str, Any]:
            val = p_ok_state["price"]
            return {"id": int(product_id), "regular_price": val, "price": val}

        def update_product(self, product_id: str | int, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            if "regular_price" in fields:
                p_ok_state["price"] = str(fields["regular_price"])
            return self.get_product(product_id)

    ok_prod_rb = rb_svc.execute_rollback(
        "mock-staging",
        p_ok_rec["change_id"],
        actor="oscar",
        expected_before_sha256=p_ok_rec["before_sha256"],
        woo_client=_StatefulWoo(),
    )
    assert ok_prod_rb.ok is True
    assert ok_prod_rb.data["rollback_verification"] == "verified"
    final_ok = ledger.get_change("mock-staging", p_ok_rec["change_id"])
    assert final_ok is not None
    assert final_ok["status"] == "rolled_back"


def test_p02_preview_strictly_read_only_and_locked_reconcile_enforces_rbac_cli_and_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P0.3: Preview & inspect never mutate SQLite; reconcile is locked under WP_OPS_ADMIN across service/CLI/Dashboard."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dash-p02-r4-secret")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()

    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    # Seed WAL prepared entry whose target product remained at "1200" (not applied)
    prep_not_applied = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Påbörjad prisändring 1200 -> 1390",
        target_ref="product:501",
        before_data={"regular_price": "1200"},
        batch_id="seob-r4preview01",
        metadata={"intended_after": {"regular_price": "1390"}},
    )
    cid_prep = prep_not_applied["change_id"]

    # Seed ambiguous entry whose target product shows unexpected "999"
    amb_prep = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Okänt utfall 1200 -> 1390",
        target_ref="product:502",
        before_data={"regular_price": "1200"},
        metadata={"intended_after": {"regular_price": "1390"}},
    )
    cid_amb = amb_prep["change_id"]
    ledger.finalize_change(
        "mock-staging",
        cid_amb,
        status="write_outcome_unknown",
        verification_status="write_outcome_unknown",
        metadata_updates={"write_accepted": None, "write_outcome_unknown": True},
    )

    class _FakeWooByPid:
        def get_product(self, product_id: str | int) -> dict[str, Any]:
            pid = str(product_id)
            if pid == "501":
                return {"id": 501, "regular_price": "1200", "price": "1200"}
            return {"id": 502, "regular_price": "999", "price": "999"}

    fake_woo = _FakeWooByPid()
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda site, **kw: fake_woo)

    # Jonatan read-only preview + inspect must NOT mutate DB
    prev_single = rb_svc.preview_rollback("mock-staging", cid_prep, actor="jonatan", woo_client=fake_woo)
    assert prev_single["ok"] is True
    assert prev_single["block_reason"] == "NoRemoteChangeToRollback"
    prev_batch = rb_svc.preview_batch_rollback("mock-staging", "seob-r4preview01", actor="jonatan", woo_client=fake_woo)
    assert prev_batch["ok"] is True
    insp = rb_svc.inspect_write_outcome("mock-staging", cid_prep, actor="jonatan", woo_client=fake_woo)
    assert insp["ok"] is True
    assert insp["classification"] == "not_applied"
    assert insp["would_be_status"] == "write_failed"
    assert insp["persisted"] is False
    still_prep = ledger.get_change("mock-staging", cid_prep)
    assert still_prep is not None and still_prep["status"] == "prepared"

    # CLI read-only inspect works for Jonatan, CLI --execute denies Jonatan
    rc_insp, cli_insp = _run_cli(
        ["--mock", "--actor", "jonatan", "wp", "reconcile", "--id", "mock-staging", "--change", cid_prep],
        capsys,
    )
    assert rc_insp == 0 and cli_insp["ok"] is True and cli_insp["persisted"] is False
    still_prep_cli = ledger.get_change("mock-staging", cid_prep)
    assert still_prep_cli is not None and still_prep_cli["status"] == "prepared"

    rc_deny, cli_deny = _run_cli(
        ["--mock", "--actor", "jonatan", "wp", "reconcile", "--id", "mock-staging", "--change", cid_prep, "--execute"],
        capsys,
    )
    assert rc_deny == 1 and cli_deny["ok"] is False and cli_deny["error_class"] == "AccessDenied"
    assert rb_svc.reconcile_write_outcome("mock-staging", cid_prep, actor="jonatan", woo_client=fake_woo)["error_class"] == "AccessDenied"

    # Dashboard RBAC & UI rendering
    app = load_dashboard_app()
    client = app.test_client()
    j_hdrs = dashboard_auth_headers(client, "jonatan")
    o_hdrs = dashboard_auth_headers(client, "oscar")

    j_detail = client.get(f"/wp/mock-staging/changes/{cid_prep}", headers=j_hdrs)
    assert j_detail.status_code == 200
    j_html = j_detail.get_data(as_text=True)
    assert "Påbörjad (ej bekräftad)" in j_html
    assert "/reconcile" not in j_html

    j_post = client.post(
        f"/wp/mock-staging/changes/{cid_prep}/reconcile",
        headers=j_hdrs,
        data={"_csrf": j_hdrs.get("X-CSRF-Token", "")},
    )
    assert j_post.status_code == 403
    assert ledger.get_change("mock-staging", cid_prep)["status"] == "prepared"  # type: ignore[index]

    o_detail = client.get(f"/wp/mock-staging/changes/{cid_prep}", headers=o_hdrs)
    assert o_detail.status_code == 200
    assert "Stäm av utfall (Reconcile)" in o_detail.get_data(as_text=True)

    o_post = client.post(
        f"/wp/mock-staging/changes/{cid_prep}/reconcile",
        headers=o_hdrs,
        data={"_csrf": o_hdrs.get("X-CSRF-Token", "")},
    )
    assert o_post.status_code == 302
    settled = ledger.get_change("mock-staging", cid_prep)
    assert settled is not None and settled["status"] == "write_failed"

    # Ambiguous item remains write_outcome_unknown on automatic reconcile, until Oscar manual_resolution
    auto_amb = rb_svc.reconcile_write_outcome("mock-staging", cid_amb, actor="oscar", woo_client=fake_woo)
    assert (
        auto_amb["ok"] is False
        and auto_amb["error_class"] == "WriteOutcomeUnknown"
        and auto_amb["classification"] == "unknown"
    )
    assert ledger.get_change("mock-staging", cid_amb)["status"] == "write_outcome_unknown"  # type: ignore[index]

    manual_amb = rb_svc.reconcile_write_outcome(
        "mock-staging",
        cid_amb,
        actor="oscar",
        manual_resolution="applied",
        woo_client=fake_woo,
    )
    assert manual_amb["ok"] is True
    assert ledger.get_change("mock-staging", cid_amb)["status"] == "applied"  # type: ignore[index]


def test_p03_rollback_restores_sale_price_and_preserves_omnibus_guard_without_mutating_typeerror_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.4 + P1.1: Rollback restores valid sale_price, blocks Omnibus violations, and checks kwargs upfront."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    # Product 501 current state: regular_price="500", sale_price=""
    woo.transport.products["501"]["regular_price"] = "500"  # type: ignore[attr-defined]
    woo.transport.products["501"]["sale_price"] = ""  # type: ignore[attr-defined]
    woo.transport.products["501"]["price"] = "500"  # type: ignore[attr-defined]

    valid_sale_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Återställ kampanjpris 399",
        target_ref="product:501",
        before_data={"regular_price": "500", "sale_price": "399"},
        after_data={"regular_price": "500", "sale_price": ""},
    )
    rb_ok = rb_svc.execute_rollback(
        "mock-staging",
        valid_sale_rec["change_id"],
        actor="oscar",
        expected_before_sha256=valid_sale_rec["before_sha256"],
        woo_client=woo,
    )
    assert rb_ok.ok is True, rb_ok
    assert woo.get_product("501")["sale_price"] == "399"
    assert ledger.get_change("mock-staging", valid_sale_rec["change_id"])["status"] == "rolled_back"  # type: ignore[index]

    # Omnibus-violating snapshot: before sale_price 350 >= regular_price 300 while target is 500/399
    woo.transport.products["501"]["regular_price"] = "500"  # type: ignore[attr-defined]
    woo.transport.products["501"]["sale_price"] = "399"  # type: ignore[attr-defined]
    bad_sale_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Ogiltigt kampanjpris >= ordinarie",
        target_ref="product:501",
        before_data={"regular_price": "300", "sale_price": "350"},
        after_data={"regular_price": "500", "sale_price": "399"},
    )
    rb_bad = rb_svc.execute_rollback(
        "mock-staging",
        bad_sale_rec["change_id"],
        actor="oscar",
        expected_before_sha256=bad_sale_rec["before_sha256"],
        woo_client=woo,
    )
    assert rb_bad.ok is False
    assert "Omnibus" in rb_bad.message
    assert woo.get_product("501")["regular_price"] == "500"
    assert woo.get_product("501")["sale_price"] == "399"

    # P1.1: WpBridgeClient._call checks transport.call signature upfront -> single call, no TypeError double-write
    transport_calls: list[dict[str, Any]] = []

    class _StrictBridgeTransport:
        def call(
            self,
            method: str,
            route: str,
            *,
            params: dict[str, Any] | None = None,
            payload: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            transport_calls.append({"method": method, "route": route, "params": params, "payload": payload})
            return {"ok": True}

    bc = WpBridgeClient(site_id="mock-staging", transport=_StrictBridgeTransport())  # type: ignore[arg-type]
    bc_res = bc._call("POST", "/cache/flush", payload={"scope": "all"}, timeout=5.0, etag="v1")
    assert bc_res["ok"] is True
    assert len(transport_calls) == 1

    # P1.1: _apply_product_edits checks update_product signature upfront -> single write call, no double-write
    update_calls: list[dict[str, Any]] = []
    woo_prod_state = {
        "id": 501,
        "name": "CarPlay 501",
        "slug": "carplay-501",
        "sku": "SKU-501",
        "regular_price": "500",
        "sale_price": "399",
        "price": "399",
    }

    class _NoAllowSaleKwargWoo:
        base_url = "https://mock-staging.example.test"

        def get_product(self, product_id: str | int) -> dict[str, Any]:
            assert str(product_id) == "501"
            return dict(woo_prod_state)

        def update_product(self, product_id: str | int, fields: dict[str, Any]) -> dict[str, Any]:
            update_calls.append({"id": str(product_id), "fields": dict(fields)})
            woo_prod_state.update({k: str(v) for k, v in fields.items()})
            return dict(woo_prod_state)

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_site = site_by_id(load_sites(MOCK_REGISTRY, apply_overlay=False), "mock-staging")
    assert stg_site is not None
    rows, err = promo._apply_product_edits(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        raw_edits={"products": [{"product_id": "501", "sale_price": "349"}]},
        actor="oscar",
        category="staging_product_deploy",
        parent_change_id=None,
        woo_client=_NoAllowSaleKwargWoo(),
    )
    assert err is not None and err.data["error_class"] == "SalePriceWriteUnsupported"
    assert rows == []
    assert len(update_calls) == 0

    class _AllowSaleKwargWoo(_NoAllowSaleKwargWoo):
        def update_product(
            self,
            product_id: str | int,
            fields: dict[str, Any],
            *,
            allow_sale_price_write: bool = False,
        ) -> dict[str, Any]:
            update_calls.append(
                {"id": str(product_id), "fields": dict(fields), "allow": allow_sale_price_write}
            )
            woo_prod_state.update({k: str(v) for k, v in fields.items()})
            return dict(woo_prod_state)

    rows_ok, err_ok = promo._apply_product_edits(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        raw_edits={"products": [{"product_id": "501", "sale_price": "349"}]},
        actor="oscar",
        category="staging_product_deploy",
        parent_change_id=None,
        woo_client=_AllowSaleKwargWoo(),
    )
    assert err_ok is None and len(rows_ok) == 1
    assert len(update_calls) == 1
    assert update_calls[0]["allow"] is True


def test_p12_ambiguous_write_exception_polls_delayed_readback_and_keeps_still_unchanged_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.2: Ambiguous errors poll up to N reads and stay unknown if still unchanged; 422 reads once."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WRITE_RECONCILE_READS", "3")
    monkeypatch.setenv("AZOM_WRITE_RECONCILE_DELAY_S", "0")

    # 1. Ambiguous TimeoutError where read #1 still has old price and read #2 shows new price
    reads_delayed = {"n": 0}

    def _fetch_delayed() -> dict[str, Any]:
        reads_delayed["n"] += 1
        price = "1200" if reads_delayed["n"] == 1 else "1390"
        return {"id": 501, "regular_price": price}

    kind1, res1, _ = reconcile_product_write_exception(
        exc=TimeoutError("Upstream timed out"),
        expected_fields={"regular_price": "1390"},
        before_snapshot={"regular_price": "1200"},
        fetch_current=_fetch_delayed,
    )
    assert kind1 == "reconciled_applied"
    assert res1.verified is True
    assert reads_delayed["n"] == 2

    # 2. Ambiguous TimeoutError where all 3 reads remain "1200" -> MUST stay write_outcome_unknown
    reads_unchanged = {"n": 0}

    def _fetch_still_old_prod() -> dict[str, Any]:
        reads_unchanged["n"] += 1
        return {"id": 501, "regular_price": "1200"}

    kind2, res2, _ = reconcile_product_write_exception(
        exc=TimeoutError("Gateway timeout"),
        expected_fields={"regular_price": "1390"},
        before_snapshot={"regular_price": "1200"},
        fetch_current=_fetch_still_old_prod,
    )
    assert kind2 == "write_outcome_unknown"
    assert res2.status == "write_outcome_unknown"
    assert reads_unchanged["n"] == 3

    wp_reads = {"n": 0}

    def _fetch_still_old_wp() -> dict[str, Any]:
        wp_reads["n"] += 1
        return {"id": 11, "title": "Gammal"}

    kind_wp, res_wp, _ = reconcile_wp_write_exception(
        exc=TimeoutError("WP upstream timeout"),
        kind="page",
        expected_fields={"title": "Ny"},
        before_snapshot={"title": "Gammal"},
        fetch_current=_fetch_still_old_wp,
    )
    assert kind_wp == "write_outcome_unknown"
    assert res_wp.status == "write_outcome_unknown"
    assert wp_reads["n"] == 3

    # 3. Definitive HTTP 422 rejection reads once and returns confirmed_not_applied
    reads_422 = {"n": 0}

    class _Http422Error(RuntimeError):
        status_code = 422

    def _fetch_422() -> dict[str, Any]:
        reads_422["n"] += 1
        return {"id": 501, "regular_price": "1200"}

    kind3, res3, _ = reconcile_product_write_exception(
        exc=_Http422Error("Validation failed"),
        expected_fields={"regular_price": "1390"},
        before_snapshot={"regular_price": "1200"},
        fetch_current=_fetch_422,
    )
    assert kind3 == "confirmed_not_applied"
    assert res3.status == "write_failed"
    assert reads_422["n"] == 1


def test_p13_oversized_tool_result_compaction_and_uncompactable_contract() -> None:
    """P1.3: Nested bulky payloads compact cleanly; uncompactable scalars raise ToolResultTooLarge; preview path preserved."""
    budget = LoopBudget(
        policy=LoopPolicy(
            max_calls=5,
            max_seconds=30.0,
            max_result_bytes=1800,
            max_total_bytes=8000,
        )
    )
    compactable = ToolOutput(
        data={
            "ok": True,
            "site_id": "mock-shop",
            "items": [{"id": i, "text": "item-" + ("y" * 100)} for i in range(25)],
        },
        site_id="mock-shop",
    )
    comp_out, _ = budget.enforce_result_size(compactable, fallback_site_id="mock-shop")
    assert comp_out.data["ok"] is True
    assert comp_out.data.get("truncated_fields")

    uncompactable = ToolOutput(
        data={
            "ok": True,
            "blob": "Z" * 2500,
        },
        site_id="mock-shop",
    )
    too_big, _ = budget.enforce_result_size(uncompactable, fallback_site_id="mock-shop")
    assert too_big.data["ok"] is False
    assert too_big.data["error_class"] == "ToolResultTooLarge"

    tracker = ReviewMetaTracker()
    tracker.record(
        "wp_preview_page",
        {"path": "/produkt/test/"},
        {
            "ok": True,
            "path": "/produkt/test/",
            "page_draft": {"slug": "kop-guide", "title": "Köpguide"},
        },
        site_id="mock-shop",
    )
    assert tracker.preview_path == "/produkt/test/"
    assert tracker.page_draft and tracker.page_draft["slug"] == "kop-guide"


def test_p14_p15_mid_batch_rollback_failure_and_crash_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.4 + P1.5: Mid-batch rollback aborts cleanly with not_attempted; crashed prepared rollback recovers via reconcile."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    batch_id = "seob-round4batch1"
    c1 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Sida 101",
        target_ref="page:101",
        before_data={"title": "101 Gammal"},
        after_data={"title": "101 Ny"},
        batch_id=batch_id,
    )
    c2 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Sida 102",
        target_ref="page:102",
        before_data={"title": "102 Gammal"},
        after_data={"title": "102 Ny"},
        batch_id=batch_id,
    )
    c3 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Sida 103",
        target_ref="page:103",
        before_data={"title": "103 Gammal"},
        after_data={"title": "103 Ny"},
        batch_id=batch_id,
    )

    page_state = {"101": "101 Ny", "102": "102 Ny", "103": "103 Ny"}
    write_order: list[str] = []

    class _MidBatchFailWp:
        def get_page(self, page_id: str | int) -> dict[str, Any]:
            pid = str(page_id)
            return {"id": int(pid), "title": page_state[pid]}

        def update_page(self, page_id: str | int, **fields: Any) -> dict[str, Any]:
            pid = str(page_id)
            write_order.append(pid)
            if pid == "102":
                raise RuntimeError("WP DB write failure on page 102")
            page_state[pid] = str(fields.get("title") or page_state[pid])
            return {"id": int(pid), "title": page_state[pid]}

    batch_res = rb_svc.execute_batch_rollback(
        "mock-staging",
        batch_id,
        actor="oscar",
        confirm_batch_id=batch_id,
        wp_client=_MidBatchFailWp(),
    )
    assert batch_res["ok"] is False
    assert batch_res["error_class"] == "BatchRollbackPartialFailure"
    assert batch_res["rolled_back_count"] == 1
    assert len(batch_res["failed"]) == 1 and batch_res["failed"][0]["change_id"] == c2["change_id"]
    assert batch_res["not_attempted_count"] == 1
    assert batch_res["not_attempted"][0]["change_id"] == c1["change_id"]
    assert write_order == ["103", "102"]
    assert ledger.get_change("mock-staging", c3["change_id"])["status"] == "rolled_back"  # type: ignore[index]
    assert ledger.get_change("mock-staging", c1["change_id"])["status"] == "applied"  # type: ignore[index]

    # P1.5: Crash recovery — applied parent with a crashed child rollback WAL row ("prepared")
    crash_parent = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 100 -> 200",
        target_ref="product:505",
        before_data={"regular_price": "100"},
        after_data={"regular_price": "200"},
    )
    crash_cid = crash_parent["change_id"]
    child_attempt = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="rollback",
        transport="woo_rest",
        actor="oscar",
        summary=f"Rollback {crash_cid}",
        target_ref="product:505",
        before_data={"regular_price": "200"},
        parent_change_id=crash_cid,
        metadata={"rollback_of": crash_cid, "intended_after": {"regular_price": "100"}},
    )

    class _RevertedProductWoo:
        def get_product(self, product_id: str | int) -> dict[str, Any]:
            assert str(product_id) == "505"
            return {"id": 505, "regular_price": "100", "price": "100"}

    # Preview remains read-only and blocks until reconciled
    prev_crash = rb_svc.preview_rollback("mock-staging", crash_cid, actor="jonatan", woo_client=_RevertedProductWoo())
    assert prev_crash["ok"] is True
    assert prev_crash["can_rollback"] is False
    assert prev_crash["block_reason"] == "RollbackOutcomeUnknown"
    assert ledger.get_change("mock-staging", crash_cid)["status"] == "applied"  # type: ignore[index]
    assert ledger.get_change("mock-staging", child_attempt["change_id"])["status"] == "prepared"  # type: ignore[index]

    # Reconcile confirms the rollback landed before crash -> settles child + parent as rolled_back
    rec_crash = rb_svc.reconcile_write_outcome(
        "mock-staging",
        crash_cid,
        actor="oscar",
        woo_client=_RevertedProductWoo(),
    )
    assert rec_crash["ok"] is True
    assert rec_crash["classification"] == "rolled_back"
    assert rec_crash["status"] == "rolled_back"
    assert ledger.get_change("mock-staging", crash_cid)["status"] == "rolled_back"  # type: ignore[index]
    assert ledger.get_change("mock-staging", child_attempt["change_id"])["status"] == "applied"  # type: ignore[index]


def test_p16_telegram_per_item_rollback_status_and_readonly_reconcile_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.6: Telegram surfaces per-item rollback/uncertain tags and keeps /wp reconcile strictly read-only."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)

    batch_id = "dep-stg-round4bot"
    c_unknown = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 1200 -> 1390",
        target_ref="product:501",
        before_data={"regular_price": "1200"},
        batch_id=batch_id,
        metadata={"intended_after": {"regular_price": "1390"}},
    )
    ledger.finalize_change(
        "mock-staging",
        c_unknown["change_id"],
        status="write_outcome_unknown",
        verification_status="write_outcome_unknown",
        metadata_updates={"write_accepted": None, "write_outcome_unknown": True},
    )
    c_rb_fail = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Sida med ej verifierad återställning",
        target_ref="page:22",
        before_data={"title": "Före"},
        after_data={"title": "Efter"},
        batch_id=batch_id,
        metadata={"rollback_status": "rollback_verification_failed", "reconciliation_pending": True},
    )

    class _FakeWoo501:
        def get_product(self, product_id: str | int) -> dict[str, Any]:
            del product_id
            return {"id": 501, "regular_price": "1200", "price": "1200"}

    class _FakeWp22:
        def get_page(self, page_id: str | int) -> dict[str, Any]:
            del page_id
            return {"id": 22, "title": "Efter"}

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda site, **kw: _FakeWoo501())
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", lambda site, **kw: _FakeWp22())

    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv_p16.json"),
        proposal_store=TelegramJobStore(tmp_path / "jobs_p16.sqlite3"),
    )

    assert "mock-staging" in bot.handle(100, "/wp use mock-staging").text
    assert "mock-staging" in bot.handle(300, "/wp use mock-staging").text

    chg_reply = bot.handle(300, "/wp changes mock-staging")
    assert "write_outcome_unknown (okänt skrivutfall)" in chg_reply.text
    assert "rollback_verification_failed" in chg_reply.text
    assert "återställning ej verifierad" in chg_reply.text
    assert "/wp reconcile <change-id>" in chg_reply.text

    rb_single_reply = bot.handle(300, f"/wp rollback {c_rb_fail['change_id']}")
    assert "rollback_verification_failed" in rb_single_reply.text
    assert c_rb_fail["change_id"] in rb_single_reply.text

    rb_batch_reply = bot.handle(300, f"/wp rollback {batch_id}")
    assert "write_outcome_unknown (okänt skrivutfall)" in rb_batch_reply.text
    assert "rollback_verification_failed" in rb_batch_reply.text
    assert "återställning ej verifierad" in rb_batch_reply.text
    assert "Överhoppade (ej skrivna): 1" in rb_batch_reply.text

    # Read-only /wp reconcile for BOTH Jonatan (300) and Oscar (100) must NOT mutate SQLite
    for actor_chat_id, cmd in (
        (300, f"/wp reconcile {c_unknown['change_id']}"),
        (100, f"/wp reconcile mock-staging {c_unknown['change_id']}"),
    ):
        rec_reply = bot.handle(actor_chat_id, cmd)
        assert "Avstämning (skrivskyddad)" in rec_reply.text
        assert "not_applied" in rec_reply.text
        assert "write_failed" in rec_reply.text
        assert "strikt skrivskyddat" in rec_reply.text
        assert ledger.get_change("mock-staging", c_unknown["change_id"])["status"] == "write_outcome_unknown"  # type: ignore[index]
