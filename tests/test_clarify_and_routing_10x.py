"""Wave 2 10x clarify persistence, routing, and native-tools fallback tests."""

from __future__ import annotations

import time
from types import SimpleNamespace

from ecom_ops.bot import chat_agent
from ecom_ops.bot.change_clarifier import (
    build_recent_clarification_record,
    match_recent_clarification,
)
from ecom_ops.bot.wp_intents import (
    WP_AFFIRMATIVE_CONTINUE_RE,
    WP_CONTINUE_PREFIX_RE,
    is_support_or_order_dominant,
    is_wp_tracking_implementation,
)


def test_quoted_kunden_copy_does_not_trigger_support_order_override() -> None:
    prod_turn_8 = (
        'Fortsätt med dina rekommenderade förslag '
        '"Min rekommendation: Utgå från Kvitto och lägg till den korta leveransguiden från Trygghet. '
        'Då får kunden snabbt svar på både ”Vad köpte jag?” och ”Vad händer nu?”."'
    )
    assert is_support_or_order_dominant(prod_turn_8) is False
    assert is_support_or_order_dominant(prod_turn_8, has_active_wp_review=True) is False
    assert WP_CONTINUE_PREFIX_RE.search(prod_turn_8) is not None
    assert WP_AFFIRMATIVE_CONTINUE_RE.fullmatch(prod_turn_8) is not None
    assert WP_AFFIRMATIVE_CONTINUE_RE.fullmatch("Fortsätt och uppdatera sandlådan") is not None

    # Forbidden stage/approve phrases still never match
    for forbidden in ("godkänn", "approve", "skicka", "wpreview:stage:wr-0123456789ab", "ja"):
        assert not WP_AFFIRMATIVE_CONTINUE_RE.fullmatch(forbidden)

    # Real customer support / order queries still dominate!
    assert is_support_or_order_dominant("Kunden klagar på att order 12345 inte kommit fram") is True
    assert is_support_or_order_dominant("Order 99123 saknar spårningsnummer", has_active_wp_review=True) is True


def test_wp_tracking_implementation_vs_marketing_reporting(monkeypatch) -> None:
    prod_turn_12 = (
        "Nice, kan du lägga till korrekt google analytics och annan tracking för google ads "
        "samt samma för meta pixeln. Sen polerar du. Sen förbereder du för att sända den live"
    )
    assert is_wp_tracking_implementation(prod_turn_12) is True

    # Real marketing metrics queries stay False
    assert is_wp_tracking_implementation("Hur går Google Ads och ROAS denna vecka?") is False
    assert is_wp_tracking_implementation("Visa GA4 trafikrapport och spend") is False

    # gather_tool_results MUST NOT call tool_marketing_snapshot on prod_turn_12!
    called: list[str] = []
    monkeypatch.setattr(
        chat_agent,
        "tool_marketing_snapshot",
        lambda **_kw: (called.append("marketing_snapshot") or "stub"),
    )
    pref = chat_agent.gather_tool_results(
        prod_turn_12,
        has_wp_site_context=True,
        actor="oscar",
    )
    assert "marketing_snapshot" not in called
    assert all(name != "marketing_snapshot" for name, _ in pref.results)


def test_recent_clarification_record_matches_repaste_and_respects_ttl_and_site() -> None:
    orig = (
        "På azom.dk, kan du logga in och börja jobba med en ny förbättrad thankyou sida "
        "vid fullständigt köp. Bygg sedan 3 förslag i sandbox och visa mig"
    )
    now = time.time()
    rec = build_recent_clarification_record(
        original_request=orig,
        site_id="azom-dk",
        picks=[{"id": "1", "label": "Tre layouter: kvitto, merförsäljning, trygghet"}],
        context="Valt spår: Tre layouter.",
        confirmed=True,
        now_ts=now,
    )
    assert rec is not None

    # Exact re-paste matches within TTL on same site
    hit = match_recent_clarification(rec, user_message=orig, site_id="azom-dk", now_ts=now + 60)
    assert hit is not None
    assert hit["confirmed"] is True

    # Cross-site mismatch rejected
    assert match_recent_clarification(rec, user_message=orig, site_id="azom-no", now_ts=now + 60) is None

    # Expired TTL rejected
    assert match_recent_clarification(rec, user_message=orig, site_id="azom-dk", now_ts=now + 1000) is None

    # Pending wp task continuation hydrates even with short "Fortsätt" text
    hit_cont = match_recent_clarification(
        rec,
        user_message="Fortsätt",
        site_id="azom-dk",
        has_pending_wp_task=True,
        now_ts=now + 120,
    )
    assert hit_cont is not None


def test_profile_has_non_native_fallback_keeps_xml_tool_instructions(monkeypatch) -> None:
    class _FakeRouter:
        route_order = ("chatgpt_oauth", "xai_grok_build")

        def preferred_route_id(self) -> str:
            return "chatgpt_oauth"

        def _route(self, rid: str):
            if rid == "chatgpt_oauth":
                return SimpleNamespace(
                    is_configured=lambda: True,
                    capabilities=SimpleNamespace(supports_tools=True, supports_vision=True),
                )
            if rid == "xai_grok_build":
                return SimpleNamespace(
                    is_configured=lambda: True,
                    capabilities=SimpleNamespace(supports_tools=False, supports_vision=False),
                )
            return None

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    router = _FakeRouter()
    assert chat_agent._native_tools_active_for_route(router, "chatgpt_oauth") is True
    assert chat_agent._native_tools_active_for_route(router, "xai_grok_build") is False
    # Unpinned wp_tool_router profile has xai_grok_build fallback -> MUST return True so XML is not stripped
    assert chat_agent._profile_has_non_native_fallback(router, "wp_tool_router", None) is True
    # Explicitly pinned chatgpt_oauth has no fallback -> False
    assert chat_agent._profile_has_non_native_fallback(router, "wp_tool_router", "chatgpt_oauth") is False
