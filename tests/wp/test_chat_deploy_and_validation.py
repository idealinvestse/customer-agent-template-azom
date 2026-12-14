"""Tests for seamless Telegram WordPress deployment and post-deploy validation."""

from __future__ import annotations

from dataclasses import replace

import pytest
from _helpers import MOCK_REGISTRY

try:
    from test_wp_staging_bot_and_cli import (
        _extract_buttons,
        _seed_prod_plan,
        _setup_env,
    )
except ImportError:
    from tests.wp.test_wp_staging_bot_and_cli import (
        _extract_buttons,
        _seed_prod_plan,
        _setup_env,
    )

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.messenger_adapter import actions_to_messenger_buttons
from ecom_ops.bot.reply import (
    ActionButton,
    wp_post_deploy_verify_actions,
    wp_prod_promote_confirm_actions,
    wp_staging_promote_actions,
)
from ecom_ops.bot.store import ConversationStore
from ecom_ops.bot.wp_handlers import _format_deploy_verification, _handle_wpreview_prod_prep
from ecom_ops.bot.wp_turn import WpTurnState, append_wp_context_blocks
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService


def _assert_menu_limits(actions: object) -> list[ActionButton]:
    assert actions is not None
    rows = getattr(actions, "rows", [])
    flat = [btn for row in rows for btn in row]
    assert 1 <= len(flat) <= 3
    for btn in flat:
        assert len(btn.label) <= 20, f"Label too long ({len(btn.label)}): {btn.label!r}"
        if btn.payload is not None:
            assert len(btn.payload.encode("utf-8")) <= 64, (
                f"Callback payload exceeds 64 bytes: {btn.payload!r}"
            )
    ms_btns = actions_to_messenger_buttons(actions)  # type: ignore[arg-type]
    assert len(ms_btns) == len(flat)
    return flat


def test_new_deploy_and_verify_action_menus_respect_limits() -> None:
    plan_id = "wr-abcdef012345"
    review_url = f"https://ops.example.test/wp/mock-shop/reviews/{plan_id}"

    default_promote = wp_staging_promote_actions(review_url)
    default_btns = _assert_menu_limits(default_promote)
    assert len(default_btns) == 1
    assert default_btns[0].url == review_url
    assert default_btns[0].payload is None
    assert default_btns[0].label == "Promovera Dashboard"

    oscar_promote = wp_staging_promote_actions(
        review_url,
        plan_id=plan_id,
        allow_chat_promote_prep=True,
        include_verify=True,
    )
    oscar_btns = _assert_menu_limits(oscar_promote)
    assert [bool(b.payload) for b in oscar_btns] == [True, True, False]
    assert oscar_btns[0].payload == f"wpreview:prod_prep:{plan_id}"
    assert oscar_btns[1].payload == f"wpreview:verify:{plan_id}"
    assert oscar_btns[2].url == review_url

    confirm_menu = wp_prod_promote_confirm_actions(plan_id, review_url=review_url)
    confirm_btns = _assert_menu_limits(confirm_menu)
    assert confirm_btns[0].payload == f"wpreview:prod_promote:{plan_id}"
    assert bot_main._ACTION_CALLBACK.fullmatch(confirm_btns[0].payload) is not None

    verify_stg = wp_post_deploy_verify_actions(
        plan_id,
        target="staging",
        review_url=review_url,
        allow_chat_promote_prep=True,
    )
    stg_btns = _assert_menu_limits(verify_stg)
    assert stg_btns[0].payload == f"wpreview:verify:{plan_id}"
    assert stg_btns[1].payload == f"wpreview:prod_prep:{plan_id}"

    verify_prod = wp_post_deploy_verify_actions(
        plan_id,
        target="production",
        review_url=review_url,
    )
    prod_btns = _assert_menu_limits(verify_prod)
    assert prod_btns[0].payload == f"wpreview:verify:{plan_id}"


def test_verify_deployment_service_not_deployed_staging_and_prod(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]

    before = promo.verify_deployment("mock-shop", plan_id, target="auto", actor="jonatan")
    assert before.ok is False
    assert before.data is not None
    assert before.data["error_class"] == "NotDeployedYet"

    stg_dep = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert stg_dep.ok is True, stg_dep

    stg_ver = promo.verify_deployment("mock-shop", plan_id, target="auto", actor="jonatan")
    assert stg_ver.ok is True, stg_ver
    assert stg_ver.data is not None
    assert stg_ver.data["target"] == "staging"
    assert stg_ver.data["verdict"] == "passed"
    assert stg_ver.data["canary_paths"] == ["/"]
    assert stg_ver.data["canary_total"] == 1
    assert stg_ver.data["canary_passed"] == stg_ver.data["canary_total"]

    plan_after_stg = plans.get(plan_id, site_id="mock-shop")
    assert plan_after_stg is not None
    assert plan_after_stg["last_post_deploy_verification"]["target"] == "staging"

    approved = promo.approve_staging_review(
        "mock-shop",
        plan_id,
        work_sha256=work_sha,
        actor="jonatan",
        note="Looks solid on staging",
    )
    assert approved.ok is True, approved

    prod_dep = promo.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert prod_dep.ok is True, prod_dep

    prod_ver = promo.verify_deployment("mock-shop", plan_id, target="auto", actor="oscar")
    assert prod_ver.ok is True, prod_ver
    assert prod_ver.data is not None
    assert prod_ver.data["target"] == "production"
    assert prod_ver.data["verdict"] == "passed"

    plan_after_prod = plans.get(plan_id, site_id="mock-shop")
    assert plan_after_prod is not None
    assert plan_after_prod["last_post_deploy_verification"]["target"] == "production"


def test_verify_deployment_warns_when_page_draft_is_draft(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=True)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]

    stg_dep = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
        page_status="draft",
    )
    assert stg_dep.ok is True, stg_dep

    stg_ver = promo.verify_deployment("mock-shop", plan_id, target="staging", actor="oscar")
    assert stg_ver.ok is True, stg_ver
    assert stg_ver.data is not None
    assert stg_ver.data["verdict"] == "warn"
    assert stg_ver.data["page_check_status"] == "draft_requires_login"


def test_telegram_seamless_stage2_to_stage4_and_validation(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    plans, plan_id, _, _ = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    cstore = ConversationStore(tmp_path / "conv.sqlite3")  # type: ignore[operator]
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")  # type: ignore[operator]
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # Stage 1 -> bind stg_push via /wp plan
    plan_reply = bot.handle(100, f"/wp plan {plan_id}")
    plan_btns = _extract_buttons(plan_reply)
    assert any(b.payload == f"wpreview:stg_push:{plan_id}" for b in plan_btns)

    # Stage 2 -> Oscar pushes to staging + auto-verifies
    stg_push_reply = bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    assert "Automatisk validering" in stg_push_reply.text
    assert "✅" in stg_push_reply.text
    stg_push_btns = _extract_buttons(stg_push_reply)
    assert any(b.payload == f"wpreview:stg_ok:{plan_id}" for b in stg_push_btns)

    # Jonatan (chat 300) views the plan in his chat to bind stg_ok, then approves Stage 3
    bot.handle(300, f"/wp plan {plan_id}")
    jonatan_ok = bot.handle_callback(300, f"wpreview:stg_ok:{plan_id}")
    jonatan_btns = _extract_buttons(jonatan_ok)
    assert len(jonatan_btns) == 1
    assert jonatan_btns[0].url is not None
    assert jonatan_btns[0].payload is None
    assert jonatan_btns[0].label == "Promovera Dashboard"

    # Jonatan is denied chat promote prep & /wp promote
    jonatan_prep_denied = bot.handle_callback(300, f"wpreview:prod_prep:{plan_id}")
    assert "Oscar" in jonatan_prep_denied.text or "Nekad" in jonatan_prep_denied.text
    jonatan_cmd_denied = bot.handle(300, f"/wp promote {plan_id}")
    assert "Oscar" in jonatan_cmd_denied.text or "Nekad" in jonatan_cmd_denied.text

    # Jonatan CAN run read-only validation in chat
    jonatan_verify = bot.handle(300, f"/wp verify {plan_id}")
    assert "Validering" in jonatan_verify.text
    assert "staging" in jonatan_verify.text.lower()

    # Now test Oscar Stage 3 -> Stage 4 on a fresh plan
    _, plan_id_oscar, _, _ = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    bot.handle(100, f"/wp plan {plan_id_oscar}")
    bot.handle_callback(100, f"wpreview:stg_push:{plan_id_oscar}")

    oscar_ok = bot.handle_callback(100, f"wpreview:stg_ok:{plan_id_oscar}")
    oscar_ok_btns = _extract_buttons(oscar_ok)
    assert [b.payload for b in oscar_ok_btns[:2]] == [
        f"wpreview:prod_prep:{plan_id_oscar}",
        f"wpreview:verify:{plan_id_oscar}",
    ]

    # Step 1 of Stage 4: prod_prep binds single-use SHA-pinned prod_promote
    prep_reply = bot.handle_callback(100, f"wpreview:prod_prep:{plan_id_oscar}")
    assert "Produktionsdeploy" in prep_reply.text or "Bekräfta" in prep_reply.text
    prep_btns = _extract_buttons(prep_reply)
    assert prep_btns[0].payload == f"wpreview:prod_promote:{plan_id_oscar}"

    # Step 2 of Stage 4: Oscar confirms production promotion + auto-validates prod
    prod_reply = bot.handle_callback(100, f"wpreview:prod_promote:{plan_id_oscar}")
    assert "produktion" in prod_reply.text.lower()
    assert "Validering (production · mock-shop): ✅ Godkänd" in prod_reply.text
    prod_row = plans.get(plan_id_oscar, site_id="mock-shop")
    assert prod_row is not None
    assert prod_row["status"] == "deployed"
    assert prod_row["last_post_deploy_verification"]["target"] == "production"

    # Replay of single-use prod_promote fails closed
    replay_reply = bot.handle_callback(100, f"wpreview:prod_promote:{plan_id_oscar}")
    assert (
        "redan" in replay_reply.text.lower()
        or "saknar" in replay_reply.text.lower()
        or "utgått" in replay_reply.text.lower()
    )

    # /wp validate and wpreview:verify work even when mutations are paused
    monkeypatch.setenv("AZOM_WP_DEPLOY_KILL", "1")
    read_only_cb = bot.handle_callback(300, f"wpreview:verify:{plan_id_oscar}")
    assert "Validering" in read_only_cb.text
    assert "production" in read_only_cb.text.lower()

    read_only_cmd = bot.handle(100, f"/wp validate {plan_id_oscar}")
    assert "Validering" in read_only_cmd.text

    # /wp promote on the earlier Jonatan-approved plan succeeds for Oscar when kill switch cleared
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    cmd_prep = bot.handle(100, f"/wp promote {plan_id}")
    cmd_btns = _extract_buttons(cmd_prep)
    assert cmd_btns[0].payload == f"wpreview:prod_promote:{plan_id}"


def test_wp_turn_injects_last_post_deploy_verification(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    assert promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    ).ok
    assert promo.verify_deployment("mock-shop", plan_id, target="staging", actor="oscar").ok

    state = WpTurnState(
        wp_ops_context=None,
        has_wp_site_context=True,
        prior_active_review=None,
        explicit_site_id="mock-shop",
        site_id="mock-shop",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=True,
        has_vision_wp_intent=False,
        inbound_images=[],
        valid_images=[],
        auto_attached_images=False,
        active_wp_review_out={"latest_plan_id": plan_id, "site_id": "mock-shop"},
        clarify_ctx_wp_code=False,
        clarify_ctx_wp_drift=False,
        has_wp_code_intent=False,
        has_wp_drift_intent=False,
        prompt_mode="chat_wp_file",
        default_profile_id="wp_coder",
    )
    out = append_wp_context_blocks("", state)
    assert "Senaste post-deploy validering (staging): verdict=passed, canary=1/1" in out



def test_verify_deployment_uses_site_canaries_bridge_versions_and_skips_query_url_probe(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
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

    # Simulate query-URL published page (e.g. ?page_id=12735 without clean slug)
    plan_row = plans.get(plan_id, site_id="mock-shop")
    assert plan_row is not None
    plan_row["production_promotion"]["prod_page_url"] = "https://mock-shop.example.test/?page_id=12735"
    plan_row["production_promotion"]["prod_page_status"] = "publish"
    plans._replace(plan_row)

    # Non-mock path: ensure query URL is skipped without failing canary_probe,
    # site canary_paths are used, and wordpress_version/woocommerce_version are read.
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    probed_calls: list[list[str] | None] = []

    class _FakeBridge:
        def get_snapshot(self, *, kind: str, slug: str, path: str) -> dict[str, object]:
            import base64
            import hashlib

            from ecom_ops.wp_ops.review.workspace_io import workspace_root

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

        def canary_probe(self, *, canary_paths: list[str] | None = None) -> dict[str, object]:
            probed_calls.append(canary_paths)
            return {
                "ok": True,
                "http_status": 200,
                "canary_results": [
                    {"path": p, "status": 200, "ok": True, "fatal_detected": False}
                    for p in (canary_paths or [])
                ],
            }

    from ecom_ops.wp_ops import staging_promotion as sp_mod
    from ecom_ops.wp_ops.registry import load_sites

    orig_sites = load_sites(promo.registry_path, data_dir=tmp_path)  # type: ignore[arg-type]
    patched_sites = tuple(
        replace(s, canary_paths=("/", "/webshop/", "/cart/", "/checkout/"))
        if s.id == "mock-shop"
        else s
        for s in orig_sites
    )
    monkeypatch.setattr(sp_mod, "load_sites", lambda *a, **kw: patched_sites)

    res = promo.verify_deployment(
        "mock-shop", plan_id, target="production", actor="oscar", bridge_client=_FakeBridge()
    )
    assert res.ok is True, res
    assert res.data is not None
    assert probed_calls == [["/", "/webshop/", "/cart/", "/checkout/"]]
    assert res.data["canary_paths"] == ["/", "/webshop/", "/cart/", "/checkout/"]
    assert res.data["wp_version"] == "7.1.5"
    assert res.data["woo_version"] == "11.3.1"
    assert res.data["page_check_status"] == "query_url_skipped"
    rendered = "\n".join(_format_deploy_verification(res.data))
    assert "WP 7.1.5 · Woo 11.3.1 · PHP 8.3.6" in rendered
    assert "Kanarie (/, /webshop, /cart, /checkout): 4/4 OK" in rendered


def test_wpreview_no_cancels_open_prod_promote_proposal(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    _, plan_id, _, _ = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv.sqlite3"),  # type: ignore[operator]
        proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"),  # type: ignore[operator]
    )
    bot.handle(100, f"/wp plan {plan_id}")
    bot.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    bot.handle_callback(100, f"wpreview:stg_ok:{plan_id}")
    prep = bot.handle_callback(100, f"wpreview:prod_prep:{plan_id}")
    assert any(b.payload == f"wpreview:prod_promote:{plan_id}" for b in _extract_buttons(prep))

    cancelled = bot.handle_callback(100, f"wpreview:no:{plan_id}")
    assert "avbrutet" in cancelled.text.lower()

    after = bot.handle_callback(100, f"wpreview:prod_promote:{plan_id}")
    assert "redan" in after.text.lower() or "saknar" in after.text.lower() or "utgått" in after.text.lower()


def test_prod_prep_fails_fast_when_live_deploy_disabled(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("AZOM_WP_LIVE_DEPLOY_ENABLED", raising=False)
    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv.sqlite3"),  # type: ignore[operator]
        proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"),  # type: ignore[operator]
    )
    reply = _handle_wpreview_prod_prep(bot, 100, "mock-shop", plan_id, actor="oscar")
    assert "LiveDeployDisabled" in reply.text
    assert reply.actions is None


def test_wp_verify_and_promote_resolve_paired_prod_plan_when_sticky_staging(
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

    cstore = ConversationStore(tmp_path / "conv.sqlite3")  # type: ignore[operator]
    cstore.set(
        "100",
        {"messages": [], "session": {"wp_ops_context": {"site_id": "mock-staging"}}},
    )
    bot = BotHandler(store=cstore, proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"))  # type: ignore[operator]

    ver_reply = bot.handle(100, "/wp verify")
    assert plan_id in ver_reply.text
    assert "staging" in ver_reply.text.lower()

    prom_reply = bot.handle(100, "/wp promote")
    assert plan_id in prom_reply.text
    assert any(b.payload == f"wpreview:prod_promote:{plan_id}" for b in _extract_buttons(prom_reply))


def test_failed_verify_callback_records_action_outcome_false(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")

    _, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path, with_page_draft=False)  # type: ignore[arg-type]
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)  # type: ignore[arg-type]
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok

    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.StagingPromotionService.verify_deployment",
        lambda self, site_id, pid, **kw: type(
            "Res",
            (),
            {
                "ok": False,
                "message": "Verifiering fel",
                "data": {
                    "verdict": "failed",
                    "target": "staging",
                    "target_site_id": "mock-staging",
                    "site_id": "mock-shop",
                    "plan_id": pid,
                    "plan_status": "staging_deployed",
                    "bridge_ok": False,
                    "issues": ["Bridge /health svarade inte OK."],
                },
            },
        )(),
    )

    cstore = ConversationStore(tmp_path / "conv.sqlite3")  # type: ignore[operator]
    bot = BotHandler(store=cstore, proposal_store=TelegramJobStore(tmp_path / "jobs.sqlite3"))  # type: ignore[operator]
    reply = bot.handle_callback(100, f"wpreview:verify:{plan_id}")
    assert "❌ Fel" in reply.text
    sess = (cstore.get(100) or {}).get("session") or {}
    assert sess["last_action_outcome"]["action"] == "wpreview:verify"
    assert sess["last_action_outcome"]["ok"] is False



def test_arg_normalizer_curated_examples_and_aliases(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops.tools.arg_normalizer import _CURATED_EXAMPLES, normalize_tool_arguments
    from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY

    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]

    tree_ex = _CURATED_EXAMPLES["wp_list_component_tree"]
    tree_schema = TOOL_REGISTRY["wp_list_component_tree"].schema
    norm_tree = normalize_tool_arguments(
        "wp_list_component_tree", tree_ex, schema=tree_schema
    )
    assert set(norm_tree).issubset(set(tree_schema["properties"]))
    assert norm_tree["kind"] == "theme"

    search_schema = TOOL_REGISTRY["wp_search_component"].schema
    norm_search = normalize_tool_arguments(
        "wp_search_component",
        {
            "component_kind": "theme",
            "component_slug": "azom-child",
            "q": "btn",
            "extensions": [],
        },
        schema=search_schema,
    )
    assert norm_search == {"kind": "theme", "slug": "azom-child", "query": "btn"}

    stg_schema = TOOL_REGISTRY["wp_staging_status"].schema
    norm_stg = normalize_tool_arguments(
        "wp_staging_status",
        {"site_id": "mock-shop", "plan_id": "wr-abcdef012345", "target": "production"},
        schema=stg_schema,
    )
    assert norm_stg == {
        "site_id": "mock-shop",
        "verify_plan_id": "wr-abcdef012345",
        "verify_target": "production",
    }


def test_read_theme_file_and_code_index_auto_resolve_active_theme(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _helpers import seed_mock_child_theme

    from ecom_ops.wp_ops.agent_tools import WpAgentTools
    from ecom_ops.wp_ops.service import WpOpsService

    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    seed_mock_child_theme(tmp_path, site_id="mock-shop")  # type: ignore[arg-type]
    monkeypatch.setattr(
        "ecom_ops.wp_ops.tools.components.resolve_active_theme",
        lambda tools, site_id, actor, site_obj, **kw: ("azom-child", "parent-base", False),
    )

    tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))  # type: ignore[arg-type]

    # Oscar can read active theme file without specifying kind/slug
    read_out = tools.execute(
        "wp_read_theme_plugin_file",
        {"site_id": "mock-shop", "path": "style.css"},
        actor="oscar",
    )
    assert read_out.data["ok"] is True, read_out.data
    assert ".btn" in read_out.data["content"]

    # Jonatan is still denied before reading/leaking active theme files
    jonatan_out = tools.execute(
        "wp_read_theme_plugin_file",
        {"site_id": "mock-shop", "path": "style.css"},
        actor="jonatan",
    )
    assert jonatan_out.data["ok"] is False
    assert jonatan_out.data["error_class"] == "AccessDenied"

    # wp_code_index resolves active theme when kind/slug omitted
    idx_out = tools.execute(
        "wp_code_index",
        {"site_id": "mock-shop"},
        actor="oscar",
    )
    assert idx_out.data["ok"] is True, idx_out.data
    assert idx_out.data["kind"] == "theme"
    assert idx_out.data["slug"] == "azom-child"


def test_web_fetch_extract_redirects_registered_wp_site_urls(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops.agent_tools import WpAgentTools
    from ecom_ops.wp_ops.service import WpOpsService

    _setup_env(tmp_path, monkeypatch)  # type: ignore[arg-type]
    tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))  # type: ignore[arg-type]
    out = tools.execute(
        "web_fetch_extract",
        {"url": "https://mock-staging.example.test/webshop/"},
        actor="oscar",
    )
    assert out.data["ok"] is False
    assert out.data["error_class"] == "UseWordPressTool"
    assert out.data["recovery_tool"] == "wp_fetch_page_html"
    assert out.data["site_id"] == "mock-staging"


def test_wp_staging_status_surfaces_recent_deployed_and_live_verification(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops.agent_tools import WpAgentTools
    from ecom_ops.wp_ops.service import WpOpsService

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

    tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))  # type: ignore[arg-type]
    # Natural-language plan_id alias triggers verify_plan_id
    out = tools.execute(
        "wp_staging_status",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="jonatan",
    )
    assert out.data["ok"] is True, out.data
    recent = out.data["recent_deployed"]
    assert any(row["plan_id"] == plan_id for row in recent)
    dep_ver = out.data["deployment_verification"]
    assert dep_ver is not None
    assert dep_ver["verdict"] == "passed"
    assert dep_ver["target"] == "production"
    assert dep_ver["canary_passed"] == dep_ver["canary_total"]
