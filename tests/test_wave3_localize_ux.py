"""Wave 3 (V3-3) tests: localization & UX parity in dialog_actions, change_clarifier, and page review intent."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from ecom_ops.bot import dialog_actions
from ecom_ops.bot.change_clarifier import (
    ClarificationOption,
    ClarificationProposal,
    parse_clarify_block,
    render_clarification_message,
)
from ecom_ops.bot.dialog_actions import (
    execute_product_desc,
    parse_product_desc_intent,
    resolve_product_desc_language,
)
from ecom_ops.bot.reply import clarification_actions
from ecom_ops.profile import CustomerProfile
from ecom_ops.wp_ops.page_review_intent import (
    extract_page_review_target as facade_extract_target,
)
from ecom_ops.wp_ops.page_review_intent import (
    is_page_review as facade_is_page_review,
)
from ecom_ops.wp_ops.review.page.intent import (
    extract_page_review_target,
    is_page_review,
)

# ---------------------------------------------------------------------------
# 1. dialog_actions: derived language from profile / text / market / fallback
# ---------------------------------------------------------------------------


def test_dialog_actions_derives_language_from_profile_market_text_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Custom non-Nordic profile drives default language
    de_profile = CustomerProfile(
        customer="modehaus",
        brand="ModeHaus",
        markets=("de", "at"),
        languages=("de", "de"),
    )
    monkeypatch.setattr("ecom_ops.profile.load_profile", lambda path=None: de_profile)

    assert resolve_product_desc_language() == "de"
    parsed_de = parse_product_desc_intent("product description for product 42")
    assert parsed_de == {"product_id": "42", "language": "de"}

    # Explicit language & text cue override profile default
    assert resolve_product_desc_language("en") == "en"
    parsed_cue = parse_product_desc_intent("product desc 42 in English")
    assert parsed_cue == {"product_id": "42", "language": "en"}
    parsed_sv_cue = parse_product_desc_intent("generera produktbeskrivning för produkt 42 på norska")
    assert parsed_sv_cue == {"product_id": "42", "language": "nb"}

    # Market/domain alignment via profile.markets -> profile.languages
    nordic_profile = CustomerProfile(
        customer="azom",
        brand="Azom",
        markets=("se", "no", "dk"),
        languages=("sv", "nb", "da"),
    )
    monkeypatch.setattr("ecom_ops.profile.load_profile", lambda path=None: nordic_profile)
    assert resolve_product_desc_language(domain="azom.no") == "nb"
    assert resolve_product_desc_language(market="DK") == "da"
    assert resolve_product_desc_language(domain="https://shop.de/produkt/1") == "de"

    # Broken/empty profile safely falls back to "sv"
    empty_profile = CustomerProfile(markets=(), languages=())
    monkeypatch.setattr("ecom_ops.profile.load_profile", lambda path=None: empty_profile)
    assert resolve_product_desc_language() == "sv"

    def _boom(*_args: Any, **_kwargs: Any) -> CustomerProfile:
        raise RuntimeError("broken config")

    monkeypatch.setattr("ecom_ops.profile.load_profile", _boom)
    assert resolve_product_desc_language() == "sv"
    assert parse_product_desc_intent("generera produktbeskrivning för produkt 9") == {
        "product_id": "9",
        "language": "sv",
    }


def test_execute_product_desc_passes_derived_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    @dataclass
    class _FakeResult:
        ok: bool = True
        short_description: str = "Kort"
        message: str = "Klart"
        published: bool = False

    class _FakeService:
        def generate(self, **kwargs: Any) -> _FakeResult:
            calls.append(kwargs)
            return _FakeResult()

    monkeypatch.setattr("ecom_ops.actions.product_desc.ProductDescService", _FakeService)

    en_profile = CustomerProfile(customer="ukshop", markets=("uk",), languages=("en",))
    monkeypatch.setattr("ecom_ops.profile.load_profile", lambda path=None: en_profile)

    ok, msg = execute_product_desc(product_id="55", actor="agent")
    assert ok is True
    assert "Klart" in msg
    assert calls[-1]["language"] == "en"

    # Domain overrides profile default when language is omitted
    execute_product_desc(product_id="55", actor="agent", domain="azom.no")
    assert calls[-1]["language"] == "nb"

    # Explicit language wins over domain and profile
    execute_product_desc(product_id="55", language="da", actor="agent", domain="azom.no")
    assert calls[-1]["language"] == "da"

    # Sanity check backward-compatible signature import
    assert callable(dialog_actions.execute_product_desc)


# ---------------------------------------------------------------------------
# 2. change_clarifier: ClarificationProposal.from_dict recommended parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_opt", "expected_label", "expected_rec"),
    [
        (
            {"id": "1", "label": "⭐ Standard (SE) (Recommended)", "summary": "Balanced"},
            "Standard (SE)",
            True,
        ),
        (
            {"id": "1", "label": "(Recommended) Standard (SE)", "summary": "Balanced"},
            "Standard (SE)",
            True,
        ),
        (
            {"id": "1", "label": "⭐ Standard (SE) (rekommenderat)", "summary": "Balanserad"},
            "Standard (SE)",
            True,
        ),
        (
            {"id": "1", "label": "Standard (SE) [rekommenderad]", "summary": "Balanserad"},
            "Standard (SE)",
            True,
        ),
        (
            {"id": "1", "label": "Standard (SE)", "rekommenderat": True, "summary": "Balanserad"},
            "Standard (SE)",
            True,
        ),
        (
            {"id": "1", "label": "Standard (SE)", "recommended": "true", "summary": "Balanserad"},
            "Standard (SE)",
            True,
        ),
        (
            {
                "id": "1",
                "label": "⭐ Old choice (Recommended)",
                "recommended": False,
                "summary": "Demoted",
            },
            "Old choice",
            False,
        ),
        (
            {
                "id": "1",
                "label": "Rekommenderat spår",
                "recommended": True,
                "summary": "Ej parentes",
            },
            "Rekommenderat spår",
            True,
        ),
    ],
)
def test_clarification_proposal_from_dict_handles_sv_and_en_recommended_labels(
    raw_opt: dict[str, Any], expected_label: str, expected_rec: bool
) -> None:
    payload = {
        "understanding": "User wants to adjust layout.",
        "question": "Which track do you prefer?",
        "mode": "options",
        "category": "wp_visual",
        "options": [
            raw_opt,
            {"id": "2", "label": "Quick check", "summary": "Read only"},
        ],
    }
    prop = ClarificationProposal.from_dict(payload)
    assert prop is not None
    opt = next(o for o in prop.options if o.id == "1")
    assert opt.label == expected_label
    assert opt.recommended is expected_rec

    # Round-trip through to_dict() -> from_dict() preserves exact structure
    round_tripped = ClarificationProposal.from_dict(prop.to_dict())
    assert round_tripped == prop

    # Rendering never duplicates ⭐ or (rekommenderat)
    rendered = render_clarification_message(prop)
    assert "⭐ ⭐" not in rendered
    assert "(Recommended)" not in rendered
    assert "(rekommenderat) (rekommenderat)" not in rendered
    if expected_rec:
        assert f"⭐ {expected_label} (rekommenderat)" in rendered


def test_clarification_proposal_from_dict_research_reserves_star_prefix_and_roundtrips() -> None:
    original = ClarificationProposal(
        understanding="Marknadsanalys i Norden",
        question="Välj djup?",
        category="research_market",
        dialog_kind="research",
        options=(
            ClarificationOption(
                id="deep_no",
                label="12345678901234567890",
                summary="Full analys",
                recommended=True,
            ),
            ClarificationOption(
                id="quick",
                label="Snabb koll",
                summary="Kort",
                recommended=False,
            ),
        ),
    )
    assert len(original.options[0].label) == 18

    # Round-trip serialized dict
    reloaded = ClarificationProposal.from_dict(original.to_dict())
    assert reloaded == original
    assert reloaded is not None
    assert reloaded.options[0].recommended is True
    assert len(reloaded.options[0].label) <= 18

    # Simulated button/render label fed back into from_dict preserves prefix budget & flag
    actions = clarification_actions("cl-abcdef012345", original)
    rec_btn_label = actions.rows[0][0].label
    assert rec_btn_label.startswith("⭐ ")
    assert len(rec_btn_label) <= 20
    from_ui = ClarificationProposal.from_dict(
        {
            "understanding": "Marknadsanalys",
            "question": "Välj djup?",
            "category": "research_market",
            "dialog_kind": "research",
            "options": [
                {"id": "quick", "label": "Snabb koll", "summary": "Kort"},
                {"id": "deep_no", "label": f"{rec_btn_label} (Recommended)", "summary": "Full"},
            ],
        }
    )
    assert from_ui is not None
    assert from_ui.options[0].id == "deep_no"
    assert from_ui.options[0].recommended is True
    assert from_ui.options[0].label == "123456789012345678"

    # <clarify> parser agrees on research prefix budget too
    parsed = parse_clarify_block(
        '<clarify>{"mode":"options","category":"research_market","understanding":"U","question":"Q",'
        '"options":[{"id":"1","label":"12345678901234567890","summary":"S","recommended":true},'
        '{"id":"2","label":"Short","summary":"S2"}]}</clarify>'
    )
    assert parsed is not None
    assert len(parsed.options[0].label) <= 18


# ---------------------------------------------------------------------------
# 3. wp_ops/review/page/intent.py: Swedish + English/generic intents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phrase", "expected_target"),
    [
        # Existing Swedish patterns
        ("Granska startsidans källkod", None),
        ("granska startsidan", None),
        ("startsidans källkod", None),
        ("mallhierarki", None),
        ("granska sidan om-oss källkod", "om-oss"),
        ("granska sidan 2 källkod", "2"),
        # English / generic homepage patterns
        ("review homepage source", None),
        ("inspect front page source", None),
        ("audit the frontpage source code", None),
        ("check homepage source", None),
        ("review homepage", None),
        ("inspect front page", None),
        ("homepage source", None),
        ("front page source code", None),
        ("template hierarchy", None),
        ("inspect source of homepage", None),
        # English / generic targeted page patterns
        ("review page om-oss source", "om-oss"),
        ("audit page 2 source", "2"),
        ("inspect page about-us source code", "about-us"),
        ("check the page checkout_v2 source", "checkout_v2"),
        ("inspect source of page pricing", "pricing"),
        ("review page homepage source", None),
    ],
)
def test_page_review_intent_matches_sv_and_en_without_breaking_targets(
    phrase: str, expected_target: str | None
) -> None:
    assert is_page_review(phrase) is True
    assert facade_is_page_review(phrase) is True
    assert extract_page_review_target(phrase) == expected_target
    assert facade_extract_target(phrase) == expected_target


@pytest.mark.parametrize(
    "phrase",
    [
        "",
        "Hej!",
        "ok thanks",
        "yes",
        "visa order 1001",
        "visa sidan om oss",
        "visa sidan om-oss",
        "show page about-us",
        "check order 1001",
        "review order 1001",
        "review page 2",
        "audit homepage seo",
        "review our homepage copy",
        "update page 2 title",
        "source of this product",
        "how many open cases do we have?",
    ],
)
def test_page_review_intent_rejects_ordinary_chat_and_bare_mentions(phrase: str) -> None:
    assert is_page_review(phrase) is False
    assert extract_page_review_target(phrase) is None
