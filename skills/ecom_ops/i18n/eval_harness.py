"""CI evaluation harness for Danish (da-DK) localization quality (``i18n-eval``).

Modeled on ``skills/ecom_ops/draft_eval.py``. Validates golden NO -> DA fixtures
and negative trap fixtures (Bokmål leakage, Swedish taint, false friends,
Norwegian 5-year reklamasjonsrett, printf/Elementor preservation, Omnibus pricing)
against Stage 1 validators and deterministic mock/live translation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ecom_ops.i18n.config import load_glossary, load_market_pack
from ecom_ops.i18n.pricing import localize_product_pricing
from ecom_ops.i18n.service import mock_translate_nb_to_da
from ecom_ops.i18n.validators import validate_translation

DEFAULT_FIXTURES_PATH = (
    Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "i18n_da_dk" / "cases.json"
)
CI_PASS_THRESHOLD = 0.95


def load_i18n_eval_fixtures(path: Path | str | None = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else DEFAULT_FIXTURES_PATH
    if not target.is_file():
        return []
    raw = json.loads(target.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("cases"), list):
        return [c for c in raw["cases"] if isinstance(c, dict)]
    if isinstance(raw, list):
        return [c for c in raw if isinstance(c, dict)]
    return []


def run_i18n_eval(
    *,
    allow_llm: bool = False,
    fixtures_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run ``i18n-eval`` against golden Danish fixtures and negative trap cases."""
    del allow_llm  # Live LLM benchmarking is opt-in via LocalizationService; CI runs deterministic pack.
    cases = load_i18n_eval_fixtures(fixtures_path)
    if not cases:
        return {"ok": False, "n": 0, "pass_rate": 0.0, "message": "No i18n-eval fixtures found"}

    glossary = load_glossary()
    market_pack = load_market_pack("dk")
    results: list[dict[str, Any]] = []
    passed_count = 0

    for case in cases:
        cid = str(case.get("id") or "unknown")
        mode = str(case.get("mode") or "validate_pair").strip().lower()
        content_kind = str(case.get("content_kind") or "product_desc")
        source = str(case.get("source") or "")

        if mode == "pricing_omnibus":
            prod = case.get("product") if isinstance(case.get("product"), dict) else {}
            res = localize_product_pricing(
                prod,
                fx_rate=float(case.get("fx_rate", 0.65)),
                rounding=str(case.get("rounding") or "nearest_10_minus_1"),
                clear_sale_on_launch=bool(case.get("clear_sale_on_launch", True)),
                locked_fields=set(case.get("locked_fields") or ()),
            )
            expected_reg = case.get("expected_regular_price")
            expected_sale = case.get("expected_sale_price")
            expected_stripped = case.get("expected_sale_stripped")
            ok = (
                (expected_reg is None or res.regular_price == str(expected_reg))
                and (res.sale_price == (None if expected_sale is None else str(expected_sale)))
                and (expected_stripped is None or res.sale_stripped_by_omnibus == bool(expected_stripped))
            )
            results.append(
                {
                    "id": cid,
                    "mode": mode,
                    "ok": ok,
                    "regular_price": res.regular_price,
                    "sale_price": res.sale_price,
                    "sale_stripped_by_omnibus": res.sale_stripped_by_omnibus,
                }
            )
            if ok:
                passed_count += 1
            continue

        if mode == "mock_translate":
            candidate = mock_translate_nb_to_da(source, content_kind=content_kind)
        else:
            candidate = str(case.get("candidate") or "")

        val = validate_translation(
            source,
            candidate,
            content_kind=content_kind,
            glossary=glossary,
            market_pack=market_pack,
            allow_unresolved_placeholders=bool(case.get("allow_unresolved_placeholders", False)),
            check_spec_invariance=bool(case.get("check_spec_invariance", True)),
        )
        expect_valid = bool(case.get("expect_valid", True))
        expected_err_sub = str(case.get("expect_error_contains") or "").strip()

        if expect_valid:
            ok = val.ok
        else:
            ok = (not val.ok) and (
                not expected_err_sub
                or any(expected_err_sub in err for err in val.hard_errors)
            )
        if ok:
            passed_count += 1
        results.append(
            {
                "id": cid,
                "mode": mode,
                "ok": ok,
                "expect_valid": expect_valid,
                "actual_valid": val.ok,
                "hard_errors": list(val.hard_errors),
                "warnings": list(val.warnings),
            }
        )

    pass_rate = round(passed_count / len(cases), 4)
    return {
        "ok": pass_rate >= CI_PASS_THRESHOLD,
        "n": len(cases),
        "passed": passed_count,
        "pass_rate": pass_rate,
        "threshold": CI_PASS_THRESHOLD,
        "results": results,
        "message": f"i18n-eval: {passed_count}/{len(cases)} passed ({pass_rate:.1%})",
    }
