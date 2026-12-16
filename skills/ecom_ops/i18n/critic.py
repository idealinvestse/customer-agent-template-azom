"""Stage 2 cross-family LLM QA critic (``i18n_qa_critic``) with deterministic offline mock mode."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ecom_ops.i18n.budget import I18nBudgetTracker
from ecom_ops.i18n.config import (
    GlossaryPack,
    LocalizationConfig,
    MarketPack,
    i18n_live_enabled,
    is_mock_mode,
    load_glossary,
    load_localization_config,
    load_market_pack,
)
from ecom_ops.i18n.pacer import TokenBucketPacer
from ecom_ops.i18n.validators import validate_translation
from ecom_ops.llm import chat_completion, get_last_result
from ecom_ops.model_router.errors import ModelRateLimitError, ModelRouteError
from ecom_ops.prompts import get_prompt
from ecom_ops.research.sanitizer import frame_untrusted_web_data


@dataclass(frozen=True)
class CriticResult:
    ok: bool
    naturalness_score: float
    bokmal_bleed: bool
    swedish_bleed: bool
    terminology_ok: bool
    factual_ok: bool
    market_compliance_ok: bool
    issues: tuple[str, ...] = field(default_factory=tuple)
    suggested_revision: str = ""
    provenance: str = "mock"
    model: str = "mock-i18n-critic"
    route_id: str = "mock"
    estimated_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "naturalness_score": self.naturalness_score,
            "bokmal_bleed": self.bokmal_bleed,
            "swedish_bleed": self.swedish_bleed,
            "terminology_ok": self.terminology_ok,
            "factual_ok": self.factual_ok,
            "market_compliance_ok": self.market_compliance_ok,
            "issues": list(self.issues),
            "suggested_revision": self.suggested_revision,
            "provenance": self.provenance,
            "model": self.model,
            "route_id": self.route_id,
            "estimated_usd": self.estimated_usd,
        }


def _parse_critic_json(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.I | re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _mock_critic(
    source: str,
    translated: str,
    *,
    content_kind: str,
    glossary: GlossaryPack,
    market_pack: MarketPack,
    min_score: float,
    coherence_context: dict[str, Any] | None = None,
) -> CriticResult:
    val = validate_translation(
        source,
        translated,
        content_kind=content_kind,
        glossary=glossary,
        market_pack=market_pack,
        coherence_context=coherence_context,
    )
    errs = list(val.hard_errors)
    bokmal = any(
        e.startswith(("bokmal_leak:", "bokmal_postposed_possessive:", "false_friend:"))
        for e in errs
    )
    swedish = any(e.startswith("swedish_taint:") for e in errs)
    term_ok = not any(e.startswith("glossary_dnt_lost:") for e in errs)
    factual_ok = not any(e.startswith(("spec_missing", "spec_fabricated")) for e in errs)
    market_ok = not any(
        e.startswith(("market_leak:", "market_pack_forbidden:", "unresolved_market_placeholder:"))
        for e in errs
    )

    score = 4.8
    if errs:
        score = max(1.0, round(5.0 - 0.8 * len(errs), 2))
    elif val.warnings:
        score = max(3.5, round(4.6 - 0.25 * len(val.warnings), 2))

    passed = (
        score >= min_score
        and not bokmal
        and not swedish
        and term_ok
        and factual_ok
        and market_ok
        and len(errs) == 0
    )
    return CriticResult(
        ok=passed,
        naturalness_score=score,
        bokmal_bleed=bokmal,
        swedish_bleed=swedish,
        terminology_ok=term_ok,
        factual_ok=factual_ok,
        market_compliance_ok=market_ok,
        issues=tuple(errs + list(val.warnings)),
        suggested_revision="",
        provenance="mock",
        model="mock-i18n-critic",
        route_id="mock",
        estimated_usd=0.0,
    )


def evaluate_with_critic(
    source: str,
    translated: str,
    *,
    content_kind: str = "product_desc",
    job_id: str = "i18n-adhoc",
    site: str = "azom-dk-staging",
    actor: str | None = None,
    glossary: GlossaryPack | None = None,
    market_pack: MarketPack | None = None,
    config: LocalizationConfig | None = None,
    budget: I18nBudgetTracker | None = None,
    pacer: TokenBucketPacer | None = None,
    allow_live: bool = True,
    coherence_context: dict[str, Any] | None = None,
) -> CriticResult:
    """Evaluate a Danish translation using Stage 2 ``i18n_qa_critic``.

    Fail-closed: uses deterministic offline mock evaluation unless ``AZOM_USE_MOCK=0``,
    ``AZOM_I18N_LIVE_ENABLED=1``, ``AZOM_I18N_KILL`` is off, and ``allow_live=True``.
    """
    cfg = config or load_localization_config()
    gl = glossary or load_glossary()
    mp = market_pack or load_market_pack("dk")
    min_score = float(cfg.qa.critic_min_score)

    if not allow_live or is_mock_mode() or not i18n_live_enabled():
        return _mock_critic(
            source,
            translated,
            content_kind=content_kind,
            glossary=gl,
            market_pack=mp,
            min_score=min_score,
            coherence_context=coherence_context,
        )

    tracker = budget or I18nBudgetTracker(config=cfg)
    allowed, reason = tracker.can_spend(job_id=job_id)
    if not allowed:
        return CriticResult(
            ok=False,
            naturalness_score=0.0,
            bokmal_bleed=False,
            swedish_bleed=False,
            terminology_ok=False,
            factual_ok=False,
            market_compliance_ok=False,
            issues=(f"critic_budget_blocked:{reason}",),
            provenance="blocked",
            model="",
            route_id="",
            estimated_usd=0.0,
        )

    system, _ver = get_prompt("i18n_qa_critic")
    payload_obj: dict[str, Any] = {
        "content_kind": content_kind,
        "source_nb": source[:8000],
        "candidate_da": translated[:8000],
    }
    if coherence_context:
        payload_obj["entity_context"] = coherence_context
    payload_text = json.dumps(payload_obj, ensure_ascii=False)
    framed = frame_untrusted_web_data(payload_text, label="I18N_CRITIC_INPUT", max_chars=18000)
    est_tokens = max(400, (len(system) + len(framed)) // 4 + 400)
    if pacer is not None:
        pacer.acquire(est_tokens)

    try:
        content, cost = chat_completion(
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": (
                        "Evaluate the Danish localization candidate in the untrusted block "
                        "and return the required JSON scorecard only.\n\n"
                        f"{framed}"
                    ),
                },
            ],
            site=site,
            actor=actor,
            profile_id="i18n_qa_critic",
            batch_mode=True,
            validator=lambda txt: _parse_critic_json(txt) is not None,
        )
        if pacer is not None:
            pacer.record_success()
    except ModelRateLimitError as exc:
        if pacer is not None:
            pacer.record_rate_limit(getattr(exc, "retry_after", None))
        return CriticResult(
            ok=False,
            naturalness_score=0.0,
            bokmal_bleed=False,
            swedish_bleed=False,
            terminology_ok=False,
            factual_ok=False,
            market_compliance_ok=False,
            issues=(f"critic_rate_limited:{getattr(exc, 'code', '') or '429'}",),
            provenance="error",
            model="",
            route_id="",
        )
    except ModelRouteError as exc:
        return CriticResult(
            ok=False,
            naturalness_score=0.0,
            bokmal_bleed=False,
            swedish_bleed=False,
            terminology_ok=False,
            factual_ok=False,
            market_compliance_ok=False,
            issues=(f"critic_route_error:{type(exc).__name__}",),
            provenance="error",
            model="",
            route_id="",
        )

    res = get_last_result()
    est_usd = float(cost or 0.0)
    if est_usd <= 0.0 and res is not None:
        est_usd = float(getattr(res, "estimated_external_cost_usd", 0.0) or 0.0)
    tracker.record_call(
        action="llm_i18n_critic",
        site=site,
        job_id=job_id,
        estimated_usd=est_usd,
        prompt_tokens=res.prompt_tokens if res else 0,
        completion_tokens=res.completion_tokens if res else 0,
        model=res.model if res else "",
        route_id=res.route_id if res else "",
        profile_id="i18n_qa_critic",
        cost_kind="estimated_i18n",
        actor=actor,
    )

    parsed = _parse_critic_json(content) or {}
    score = float(parsed.get("naturalness_score") or 0.0)
    bokmal = bool(parsed.get("bokmal_bleed", False))
    swedish = bool(parsed.get("swedish_bleed", False))
    term_ok = bool(parsed.get("terminology_ok", True))
    factual_ok = bool(parsed.get("factual_ok", True))
    market_ok = bool(parsed.get("market_compliance_ok", True))
    raw_issues = parsed.get("issues")
    issues = tuple(str(x).strip() for x in raw_issues if str(x or "").strip()) if isinstance(raw_issues, list) else ()
    suggested = str(parsed.get("suggested_revision") or "").strip()
    if suggested == str(translated or "").strip():
        suggested = ""

    passed = (
        score >= min_score
        and not bokmal
        and not swedish
        and term_ok
        and factual_ok
        and market_ok
    )
    return CriticResult(
        ok=passed,
        naturalness_score=score,
        bokmal_bleed=bokmal,
        swedish_bleed=swedish,
        terminology_ok=term_ok,
        factual_ok=factual_ok,
        market_compliance_ok=market_ok,
        issues=issues,
        suggested_revision=suggested,
        provenance="live",
        model=res.model if res else "",
        route_id=res.route_id if res else "",
        estimated_usd=est_usd,
    )
