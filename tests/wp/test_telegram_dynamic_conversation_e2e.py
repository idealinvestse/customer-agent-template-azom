"""Cohesive multi-turn Telegram conversation E2E tests (Audit Section 5 scenarios 1-8).

Exercises dynamic tool selection via real ``TOOL_REGISTRY``, ``BotHandler``, ``TelegramJobStore``,
``StagingPromotionService``, ``ChangeLedger``, ``ChangeRollbackService``, and ``direct_write_policy``
under realistic simulated model tool calls and WooCommerce/WordPress transports.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from requests import ReadTimeout

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import LIVE_REGISTRY, MOCK_REGISTRY  # noqa: E402
from test_wp_staging_bot_and_cli import (  # noqa: E402
    _extract_buttons,
    _setup_env,
)

from ecom_ops.bot.catalog import execute_product_update  # noqa: E402
from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.woocommerce import (  # noqa: E402
    InMemoryWooTransport,
    WooCommerceClient,
)
from ecom_ops.integrations.wordpress import (  # noqa: E402
    InMemoryWpTransport,
    WordPressClient,
)
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY  # noqa: E402


def _make_woo_pair() -> tuple[WooCommerceClient, WooCommerceClient]:
    """Create independent in-memory WooCommerce clients for prod and staging with 4 products."""
    prod_tr = InMemoryWooTransport()
    stg_tr = InMemoryWooTransport()
    extra_products = [
        {
            "id": 501,
            "name": "Trådlös CarPlay Volvo-skärm",
            "slug": "volvo-carplay-skarm",
            "sku": "VOLVO-501",
            "regular_price": "2490",
            "price": "2490",
            "stock_status": "instock",
            "stock_quantity": 12,
        },
        {
            "id": 502,
            "name": "CarPlay Dongle Pro",
            "slug": "carplay-dongle-502",
            "sku": "SKU-502",
            "regular_price": "690",
            "price": "690",
            "stock_status": "instock",
            "stock_quantity": 8,
        },
        {
            "id": 503,
            "name": "BMW Android Auto Adapter",
            "slug": "bmw-adapter-503",
            "sku": "SKU-503",
            "regular_price": "1890",
            "price": "1890",
            "stock_status": "instock",
            "stock_quantity": 4,
        },
        {
            "id": 504,
            "name": "Audi MMI Retrofit Kit",
            "slug": "audi-mmi-504",
            "sku": "SKU-504",
            "regular_price": "3290",
            "price": "3290",
            "stock_status": "instock",
            "stock_quantity": 6,
        },
    ]
    for p in extra_products:
        pid = str(p["id"])
        prod_tr.products[pid] = dict(p)
        stg_tr.products[pid] = dict(p)
    return (
        WooCommerceClient(base_url="https://mock-shop.example.test", transport=prod_tr),
        WooCommerceClient(base_url="https://mock-staging.example.test", transport=stg_tr),
    )


def _pick_site_client(site_or_domain: Any, prod: Any, stg: Any) -> Any:
    sid = str(getattr(site_or_domain, "id", site_or_domain) or "").lower()
    if "staging" in sid:
        return stg
    return prod


def _wire_woo(
    monkeypatch: pytest.MonkeyPatch,
    *,
    prod_woo: WooCommerceClient,
    stg_woo: WooCommerceClient | None = None,
) -> None:
    stg = stg_woo or prod_woo

    def _pick(site_or_domain: Any = None, **_kw: Any) -> WooCommerceClient:
        return _pick_site_client(site_or_domain, prod_woo, stg)

    def _from_env(*_a: Any, domain: str | None = None, **_kw: Any) -> WooCommerceClient:
        return _pick_site_client(domain, prod_woo, stg)

    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", _pick)
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.client_from_env", _from_env)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", _pick)


def _wire_wp(
    monkeypatch: pytest.MonkeyPatch,
    *,
    prod_wp: WordPressClient,
    stg_wp: WordPressClient | None = None,
) -> None:
    stg = stg_wp or prod_wp

    def _pick(site_or_domain: Any = None, **_kw: Any) -> WordPressClient:
        return _pick_site_client(site_or_domain, prod_wp, stg)

    def _from_env(*_a: Any, domain: str | None = None, **_kw: Any) -> WordPressClient:
        return _pick_site_client(domain, prod_wp, stg)

    monkeypatch.setattr("ecom_ops.integrations.wordpress.wp_client_from_env", _from_env)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", _pick)


def _enable_model_router(
    monkeypatch: pytest.MonkeyPatch,
    scripted_fn: Any,
) -> None:
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("AZOM_TELEGRAM_MODEL_ROUTE", "openrouter")
    monkeypatch.setattr("ecom_ops.bot.chat_agent.Telemetry.within_budget", lambda _self, _cap: True)
    monkeypatch.setattr("ecom_ops.bot.chat_agent.chat_completion", scripted_fn)


# ---------------------------------------------------------------------------
# Scenario 1: "Ändra priset på Volvo-skärmen till 2 995 kr"
# ---------------------------------------------------------------------------


def test_scenario_1_product_price_lookup_hitl_and_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 1: Lookup Volvo product via real TOOL_REGISTRY, enforce HITL proposal & commercial RBAC, and verify readback."""
    assert len(TOOL_REGISTRY) == 112
    _setup_env(tmp_path, monkeypatch)
    prod_woo, stg_woo = _make_woo_pair()
    _wire_woo(monkeypatch, prod_woo=prod_woo, stg_woo=stg_woo)

    turn_calls: list[str] = []

    def _scripted_llm(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        idx = len(turn_calls)
        turn_calls.append(str(messages[-1].get("content") or ""))
        if idx == 0:
            return '<tool_call>{"name": "wp_playbook", "arguments": {"capability": "preview_catalog"}}</tool_call>', 0.001
        if idx == 1:
            return '<tool_call>{"name": "wp_list_products", "arguments": {"site_id": "mock-shop", "search": "Volvo"}}</tool_call>', 0.001
        return (
            "Hittade produkt #501 (Trådlös CarPlay Volvo-skärm, nuvarande pris 2490 kr). "
            "Skriv 'Ändra pris på produkt 501 till 2995' för att få bekräftelseknappen.",
            0.001,
        )

    _enable_model_router(monkeypatch, _scripted_llm)
    jstore = TelegramJobStore(tmp_path / "jobs_s1.sqlite3")
    bot = BotHandler(store=ConversationStore(tmp_path / "conv_s1.json"), proposal_store=jstore)

    # Step A: Initial NL query triggers real dynamic product discovery (without /wp use bypassing catalog rail)
    r1 = bot.handle(100, "Ändra priset på Volvo-skärmen till 2 995 kr på mock-shop")
    assert "501" in r1.text
    assert any("tool=wp_list_products" in result and '"sku":"VOLVO-501"' in result for result in turn_calls)
    assert prod_woo.get_product("501")["regular_price"] == "2490"

    # Step B: Concrete price-change request generates HITL proposal button (nothing written yet)
    r2 = bot.handle(100, "Ändra produkt 501 pris till 2995")
    btns = _extract_buttons(r2)
    yes_payloads = [b.payload for b in btns if b.payload and b.payload.startswith("proposal:yes:")]
    assert len(yes_payloads) == 1
    assert prod_woo.get_product("501")["regular_price"] == "2490"

    # Jonatan (viewer) cannot confirm commercial price changes
    r_jonatan = bot.handle(300, "Sätt produkt 501 pris till 2995")
    j_yes = [b.payload for b in _extract_buttons(r_jonatan) if b.payload and b.payload.startswith("proposal:yes:")]
    assert not j_yes
    assert prod_woo.get_product("501")["regular_price"] == "2490"

    # Oscar confirms -> ChangeLedger snapshot + Woo update + independent readback verified
    r_ok = bot.handle_callback(100, yes_payloads[0])
    assert "uppdaterad" in r_ok.text.lower() or "2995" in r_ok.text
    assert prod_woo.get_product("501")["regular_price"] == "2995"
    changes = ChangeLedger(tmp_path).list_changes("mock-shop", limit=5)
    assert changes
    assert changes[0]["status"] == "applied"
    assert changes[0]["metadata"]["verification_status"] == "verified"


# ---------------------------------------------------------------------------
# Scenario 2: "Gör samma ändring på den danska sidan"
# ---------------------------------------------------------------------------


def test_scenario_2_switch_to_dk_site_enforces_isolation_and_staging_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 2: Switching to DK blocks azom-dk (ProductionNotIsolated) and enforces staging safety on azom-dk-staging."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    shutil.copyfile(LIVE_REGISTRY, tmp_path / "wp_sites.yaml")

    dk_stg_woo, _ = _make_woo_pair()
    dk_prod_woo, _ = _make_woo_pair()

    monkeypatch.setenv("WOO_SECRET_AZOM_DK", "ck_dk:cs_dk")
    monkeypatch.setenv("WOO_SECRET_AZOM_DK_STAGING", "ck_dk_stg:cs_dk_stg")
    monkeypatch.setenv("WP_SECRET_AZOM_DK_STAGING", "wp_dk_user:wp_dk_pass")
    monkeypatch.setattr(
        "ecom_ops.wp_ops.direct_write_policy.bind_woo_client_for_target",
        lambda tgt: dk_stg_woo if tgt.site_id == "azom-dk-staging" else dk_prod_woo,
    )

    # 1. Attempting direct change on azom-dk fails closed with ProductionNotIsolated (production_ready=false)
    ok_dk, msg_dk = execute_product_update(
        product_id="501",
        fields={"regular_price": "2995"},
        actor="oscar",
        site_id="azom-dk",
    )
    assert ok_dk is False
    assert "ProductionNotIsolated" in msg_dk
    assert dk_prod_woo.get_product("501")["regular_price"] == "2490"

    # 2. Target azom-dk-staging with AZOM_WP_STAGING_DEPLOY_ENABLED=1 but armed gateway -> blocked (StagingUnsafe)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_SAFETY_REQUIRED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")

    class _UnsafeBridge:
        def staging_safety(self) -> dict[str, Any]:
            return {
                "ok": True,
                "safe_for_staging_deploy": False,
                "payment_gateways_disarmed": False,
                "blocking_reasons": ["payment_gateways_armed"],
            }

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda *_a, **_kw: _UnsafeBridge(),
    )
    ok_stg_bad, msg_stg_bad = execute_product_update(
        product_id="501",
        fields={"regular_price": "2995"},
        actor="oscar",
        site_id="azom-dk-staging",
    )
    assert ok_stg_bad is False
    assert "StagingUnsafe" in msg_stg_bad
    assert dk_stg_woo.get_product("501")["regular_price"] == "2490"

    # 3. Safe /staging/safety on azom-dk-staging -> allowed, leaves azom-dk untouched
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

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda *_a, **_kw: _SafeBridge(),
    )
    ok_stg_good, msg_stg_good = execute_product_update(
        product_id="501",
        fields={"regular_price": "2995"},
        actor="oscar",
        site_id="azom-dk-staging",
    )
    assert ok_stg_good is True, msg_stg_good
    assert dk_stg_woo.get_product("501")["regular_price"] == "2995"
    assert dk_prod_woo.get_product("501")["regular_price"] == "2490"


# ---------------------------------------------------------------------------
# Scenario 3 & 4 & 5: "Ändra startsidans rubrik" -> "Visa hur det blev" -> "Publicera ändringen"
# ---------------------------------------------------------------------------


def test_scenario_3_4_5_homepage_heading_staging_preview_approval_and_promote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenarios 3, 4 & 5: Read page -> wr-* sandbox page_draft -> staging push -> verify -> human approve -> promote."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")

    from tests.wp._helpers import seed_mock_child_theme  # type: ignore

    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    # Seed WP pages for mock-shop & mock-staging (InMemoryWpTransport stores posts & pages in .posts keyed by int id)
    prod_wp = WordPressClient(base_url="https://mock-shop.example.test", transport=InMemoryWpTransport())
    stg_wp = WordPressClient(base_url="https://mock-staging.example.test", transport=InMemoryWpTransport())
    prod_wp.transport.posts[1] = {  # type: ignore[attr-defined]
        "id": 1,
        "type": "page",
        "slug": "hem",
        "status": "publish",
        "title": {"rendered": "Startsida"},
        "content": {"rendered": "<section><h1>Gammal rubrik</h1></section>"},
        "link": "https://mock-shop.example.test/",
    }
    stg_wp.transport.posts[1] = dict(prod_wp.transport.posts[1])  # type: ignore[attr-defined]
    _wire_wp(monkeypatch, prod_wp=prod_wp, stg_wp=stg_wp)
    from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient

    bridges = {
        site_id: WpBridgeClient(
            site_id=site_id,
            transport=InMemoryWpBridgeTransport(site_id=site_id, base_url=f"https://{site_id}.example.test"),
        )
        for site_id in ("mock-shop", "mock-staging")
    }
    monkeypatch.setattr("ecom_ops.wp_ops.staging_promotion.bridge_client_for_site", lambda site: bridges[site.id])

    llm_steps: list[str] = []
    created_plan_id: dict[str, str] = {}

    def _scripted_page_llm(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        step = len(llm_steps)
        last_msg = str(messages[-1].get("content") or "")
        llm_steps.append(last_msg)
        if step == 0:
            return (
                '<tool_call>{"name": "wp_list_pages", "arguments": {"site_id": "mock-shop"}}</tool_call>\n'
                '<tool_call>{"name": "wp_playbook", "arguments": {"capability": "workspace"}}</tool_call>',
                0.001,
            )
        if step == 1:
            return (
                '<clarify>{"mode":"confirm","category":"page_content",'
                '"understanding":"Uppdatera startsidans rubrik på mock-shop i en isolerad wr-*-sandlåda.",'
                '"question":"Bekräfta att jag ska öppna granskningsytan för startsidan?"}</clarify>',
                0.001,
            )
        if step == 2:
            return (
                '<tool_call>{"name": "wp_open_review_workspace", "arguments": {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Ny startsidorubrik"}}</tool_call>',
                0.001,
            )
        if step == 3:
            m = __import__("re").search(r"wr-[a-f0-9]{12}", last_msg)
            assert m is not None, f"Expected wr-* plan id in tool result: {last_msg}"
            created_plan_id["id"] = m.group(0)
            pid = created_plan_id["id"]
            return (
                f'<tool_call>{{"name": "wp_workspace_page_draft", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}", "slug": "hem", "title": "Startsida", "body_html": "<section><h1>Ny CarPlay-start</h1></section>", "page_css": ".hero {{ padding: 12px; }}"}}}}</tool_call>',
                0.001,
            )
        if step == 4:
            pid = created_plan_id["id"]
            return (
                f'<tool_call>{{"name": "wp_workspace_run_checks", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}"}}}}</tool_call>',
                0.001,
            )
        if step == 5:
            pid = created_plan_id["id"]
            return (
                f"Sandlådan {pid} är klar med uppdaterad rubrik för startsidan (hem) och grön diff/check. Klar att skicka till staging.",
                0.001,
            )
        # Turn "Visa hur det blev": call wp_staging_status dynamically
        if step == 6:
            return (
                '<tool_call>{"name": "wp_playbook", "arguments": {"capability": "drift_analysis"}}</tool_call>',
                0.001,
            )
        if step == 7:
            pid = created_plan_id["id"]
            return (
                f'<tool_call>{{"name": "wp_staging_status", "arguments": {{"site_id": "mock-staging", "verify_plan_id": "{pid}", "verify_target": "staging"}}}}</tool_call>',
                0.001,
            )
        pid = created_plan_id["id"]
        return (
            f"Stagingverifiering för {pid} visade godkänt utfall (passed) på mock-staging.",
            0.001,
        )

    _enable_model_router(monkeypatch, _scripted_page_llm)
    jstore = TelegramJobStore(tmp_path / "jobs_s345.sqlite3")
    bot = BotHandler(store=ConversationStore(tmp_path / "conv_s345.json"), proposal_store=jstore)
    bot.handle(100, "/wp use mock-shop")

    # Scenario 3: "Ändra startsidans rubrik" -> read page + clarify -> confirm -> sandbox page_draft + checks
    r_clarify = bot.handle(100, "Ändra startsidans rubrik på mock-shop till Ny CarPlay-start")
    clarify_btns = [b.payload for b in _extract_buttons(r_clarify) if b.payload and b.payload.startswith("clarify:go:")]
    assert len(clarify_btns) == 1
    r_edit = bot.handle_callback(100, clarify_btns[0])
    pid = created_plan_id["id"]
    assert pid in r_edit.text
    stg_push_payload = f"wpreview:stg_push:{pid}"
    assert stg_push_payload in [b.payload for b in _extract_buttons(r_edit) if b.payload]

    # Scenario 4: Push to staging -> verify buttons & natural language "Visa hur det blev"
    r_stg = bot.handle_callback(100, stg_push_payload)
    assert f"wpreview:stg_ok:{pid}" in [b.payload for b in _extract_buttons(r_stg) if b.payload]
    r_show = bot.handle(100, "Visa hur det blev på mock-staging")
    assert pid in r_show.text

    # Scenario 5: "Publicera ändringen" — enforce non-agent human approval, RBAC, hash binding, and promote
    denied_agent = bot.handle_callback(200, f"wpreview:stg_ok:{pid}")
    assert "AgentCannotSelfApproveStaging" in denied_agent.text

    # Jonatan reviews via /wp plan in his chat (300), approves staging, and is denied prod prep/promote
    r_jonatan_plan = bot.handle(300, f"/wp plan {pid}")
    assert f"wpreview:stg_ok:{pid}" in [b.payload for b in _extract_buttons(r_jonatan_plan) if b.payload]
    r_jonatan_ok = bot.handle_callback(300, f"wpreview:stg_ok:{pid}")
    assert "staging godkänd" in r_jonatan_ok.text.lower() or "staging_approved" in r_jonatan_ok.text.lower() or "godkänd" in r_jonatan_ok.text.lower()
    denied_jonatan_prep = bot.handle_callback(300, f"wpreview:prod_prep:{pid}")
    assert "oscar" in denied_jonatan_prep.text.lower()

    # Mutating workspace invalidates prior staging approval (stale work_sha256 blocked!)
    ws = workspace_root(tmp_path, "mock-shop", pid)
    draft_path = ws / "work" / "page_draft.json"
    draft_data = json.loads(draft_path.read_text(encoding="utf-8"))
    draft_data["body_html"] = "<section><h1>Senare ändrad efter godkännande</h1></section>"
    draft_path.write_text(json.dumps(draft_data), encoding="utf-8")
    stale_prep = bot.handle_callback(100, f"wpreview:prod_prep:{pid}")
    assert "DigestMismatch" in stale_prep.text
    assert f"wpreview:prod_promote:{pid}" not in [b.payload for b in _extract_buttons(stale_prep)]

    # Re-run checks -> fresh staging deploy + Jonatan approval -> Oscar promotes
    from ecom_ops.wp_ops.review_plan import ReviewPlans

    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert plans.refresh("mock-shop", pid, actor="oscar").ok
    refreshed = plans.get(pid, site_id="mock-shop")
    assert refreshed is not None and refreshed["staging_approval"] is None
    assert plans.run_checks("mock-shop", pid, actor="oscar").ok
    plan_row = plans.get(pid, site_id="mock-shop")
    assert plan_row is not None
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert promo.deploy_to_staging(
        "mock-shop",
        pid,
        base_sha256=plan_row["base_sha256"],
        work_sha256=plan_row["work_sha256"],
        actor="oscar",
    ).ok
    assert promo.approve_staging_review(
        "mock-shop",
        pid,
        work_sha256=plan_row["work_sha256"],
        actor="jonatan",
        note="Verifierad efter uppdatering",
    ).ok

    prep_reply = bot.handle_callback(100, f"wpreview:prod_prep:{pid}")
    assert f"wpreview:prod_promote:{pid}" in [b.payload for b in _extract_buttons(prep_reply) if b.payload]
    promote_reply = bot.handle_callback(100, f"wpreview:prod_promote:{pid}")
    assert "promoverad" in promote_reply.text.lower() or "dep-prod-" in promote_reply.text.lower()
    final_row = plans.get(pid, site_id="mock-shop")
    assert final_row is not None and final_row["status"] == "deployed"


# ---------------------------------------------------------------------------
# Scenario 6: "Ångra det du precis gjorde"
# ---------------------------------------------------------------------------


def test_scenario_6_undo_recent_change_via_change_history_and_verified_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 6: Find latest change via wp_change_history, preview rollback, execute, and verify independent readback."""
    _setup_env(tmp_path, monkeypatch)
    prod_woo, stg_woo = _make_woo_pair()
    _wire_woo(monkeypatch, prod_woo=prod_woo, stg_woo=stg_woo)

    # Seed verified direct change on #501 (2490 -> 2995)
    ok, _msg = execute_product_update(
        product_id="501",
        fields={"regular_price": "2995"},
        actor="oscar",
        site_id="mock-shop",
    )
    assert ok is True
    assert prod_woo.get_product("501")["regular_price"] == "2995"
    chg_id = str(ChangeLedger(tmp_path).list_changes("mock-shop", limit=1)[0]["change_id"])

    calls: list[int] = []

    def _undo_llm(_messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        n = len(calls)
        calls.append(n)
        if n == 0:
            return '<tool_call>{"name": "wp_playbook", "arguments": {"capability": "drift_analysis"}}</tool_call>', 0.001
        if n == 1:
            return '<tool_call>{"name": "wp_change_history", "arguments": {"site_id": "mock-shop", "limit": 5}}</tool_call>', 0.001
        return f"Senaste ändringen är {chg_id} (produkt #501, 2490 -> 2995). Klar för återställning.", 0.001

    _enable_model_router(monkeypatch, _undo_llm)
    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv_s6.json"),
        proposal_store=TelegramJobStore(tmp_path / "jobs_s6.sqlite3"),
    )
    bot.handle(100, "/wp use mock-shop")
    r_undo = bot.handle(100, "Ångra det du precis gjorde på mock-shop")
    assert chg_id in r_undo.text

    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    preview = rb_svc.preview_rollback("mock-shop", chg_id, actor="oscar", woo_client=prod_woo)
    assert preview["ok"] is True and preview["can_rollback"] is True
    chg_rec = rb_svc.ledger.get_change("mock-shop", chg_id)
    assert chg_rec is not None
    executed = rb_svc.execute_rollback(
        "mock-shop",
        chg_id,
        actor="oscar",
        expected_before_sha256=chg_rec["before_sha256"],
        woo_client=prod_woo,
    )
    assert executed.ok is True, executed
    assert executed.data["rollback_verified"] is True
    assert prod_woo.get_product("501")["regular_price"] == "2490"
    rolled = rb_svc.ledger.get_change("mock-shop", chg_id)
    assert rolled is not None and rolled["status"] == "rolled_back"


# ---------------------------------------------------------------------------
# Scenario 7: "Fortsätt där du slutade" after simulated restart
# ---------------------------------------------------------------------------


def test_scenario_7_continue_after_restart_without_duplicate_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 7: Started wpreview:prod_promote moves to needs_reconciliation (no double-write), reads requeue."""
    _setup_env(tmp_path, monkeypatch)
    jstore = TelegramJobStore(tmp_path / "jobs_s7.sqlite3")

    # 1. Started mutating prod_promote job interrupted by process crash
    jstore.accept_update(
        {
            "update_id": 1001,
            "callback_query": {
                "id": "cb-promote-crash",
                "from": {"id": 100},
                "message": {"chat": {"id": 100}, "message_id": 50},
                "data": "wpreview:prod_promote:wr-aaaaaaaaaaaa",
            },
        }
    )
    promote_job = jstore.claim_next(lease_seconds=-1)
    assert promote_job is not None
    jstore.mark_side_effect_started(promote_job["job_id"])

    # 2. Separate non-mutating read job interrupted mid-flight
    jstore.accept_update(
        {
            "update_id": 1002,
            "message": {"message_id": 51, "chat": {"id": 100}, "text": "Visa stagingstatus"},
        }
    )
    read_job = jstore.claim_next(lease_seconds=-1)
    assert read_job is not None and read_job["kind"] == "read_turn"

    # Restart recovery: started action -> needs_reconciliation, read_turn -> queued
    rec = jstore.recover_after_restart()
    assert rec == {"queued": 1, "reconciliation": 1}
    assert jstore.get_job(promote_job["job_id"])["state"] == "needs_reconciliation"
    assert jstore.get_job(read_job["job_id"])["state"] == "queued"

    promote_calls = 0

    def _never_re_execute(*_a: Any, **_kw: Any) -> Any:
        nonlocal promote_calls
        promote_calls += 1
        raise AssertionError("Interrupted prod_promote must NOT automatically re-run!")

    monkeypatch.setattr(StagingPromotionService, "promote_to_production", _never_re_execute)

    bot = BotHandler(store=ConversationStore(tmp_path / "conv_s7.json"), proposal_store=jstore)
    _enable_model_router(
        monkeypatch,
        lambda _msgs, **_kw: ("Tidigare publicering väntar på manuell avstämning — ingen dubbelkrivning görs.", 0.001),
    )
    res_cont = bot.handle(100, "Fortsätt där du slutade")
    assert promote_calls == 0
    assert res_cont.text


# ---------------------------------------------------------------------------
# Scenario 8: "Ändra även lagerstatus på de andra tre" (partial failure honesty)
# ---------------------------------------------------------------------------


def test_scenario_8_batch_stock_update_three_items_partial_failure_honesty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 8: Context preserved across #502/#503/#504; ReadTimeout on #503 records write_outcome_unknown without false success."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr("ecom_ops.wp_ops.direct_write_policy.time.sleep", lambda _s: None)
    prod_woo, stg_woo = _make_woo_pair()
    _wire_woo(monkeypatch, prod_woo=prod_woo, stg_woo=stg_woo)

    # Wrap prod WooCommerce update so #503 experiences an uncertain ReadTimeout
    orig_update = prod_woo.update_product
    orig_get = prod_woo.get_product

    def _flaky_update(pid: str, data: dict[str, Any]) -> dict[str, Any]:
        if str(pid) == "503":
            raise ReadTimeout("Woo socket timed out after PUT")
        return orig_update(pid, data)

    monkeypatch.setattr(prod_woo, "update_product", _flaky_update)

    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv_s8.json"),
        proposal_store=TelegramJobStore(tmp_path / "jobs_s8.sqlite3"),
    )
    bot.handle(100, "/wp use mock-shop")

    # Turn 1: agent lists the remaining three products in conversation context
    seen_targets: list[str] = []

    def _multi_stock_llm(_msgs: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        if not seen_targets:
            seen_targets.append("listed")
            return (
                '<tool_call>{"name": "wp_list_products", "arguments": {"site_id": "mock-shop", "limit": 10}}</tool_call>',
                0.001,
            )
        return (
            "Kontextbevarade produkter: #502, #503, #504. Kör lageruppdatering per artikel med oberoende återläsning.",
            0.001,
        )

    _enable_model_router(monkeypatch, _multi_stock_llm)
    r_ctx = bot.handle(100, "Ändra även lagerstatus på de andra tre till slut i lager")
    assert "502" in r_ctx.text and "503" in r_ctx.text and "504" in r_ctx.text

    # Before enabling flaky readback, #503 preflight snapshot succeeds, then PUT + readbacks time out
    outcomes: dict[str, tuple[bool, str]] = {}
    for target_pid in ("502", "503", "504"):
        if target_pid == "503":
            # Allow initial snapshot read, then fail readback attempts after PUT times out
            call_n = {"i": 0}

            def _snapshot_then_timeout(pid_arg: str, call_n: dict[str, int] = call_n) -> dict[str, Any]:
                if str(pid_arg) == "503":
                    call_n["i"] += 1
                    if call_n["i"] >= 2:
                        raise ReadTimeout("Readback timeout after uncertain PUT")
                return orig_get(pid_arg)

            monkeypatch.setattr(prod_woo, "get_product", _snapshot_then_timeout)
        else:
            monkeypatch.setattr(prod_woo, "get_product", orig_get)
        outcomes[target_pid] = execute_product_update(
            product_id=target_pid,
            fields={"stock_status": "outofstock"},
            actor="oscar",
            site_id="mock-shop",
        )

    assert outcomes["502"][0] is True
    assert outcomes["504"][0] is True
    assert outcomes["503"][0] is False
    assert "write_outcome_unknown" in outcomes["503"][1]

    assert orig_get("502")["stock_status"] == "outofstock"
    assert orig_get("504")["stock_status"] == "outofstock"
    assert orig_get("503")["stock_status"] == "instock"

    ledger_rows = {row["target_ref"]: row for row in ChangeLedger(tmp_path).list_changes("mock-shop", limit=10)}
    assert ledger_rows["product:502"]["status"] == "applied"
    assert ledger_rows["product:502"]["metadata"]["verification_status"] == "verified"
    assert ledger_rows["product:504"]["status"] == "applied"
    assert ledger_rows["product:504"]["metadata"]["verification_status"] == "verified"
    assert ledger_rows["product:503"]["status"] == "write_outcome_unknown"
    assert ledger_rows["product:503"]["metadata"]["verification_status"] == "write_outcome_unknown"
    assert ledger_rows["product:503"]["metadata"]["manual_review_required"] is True
