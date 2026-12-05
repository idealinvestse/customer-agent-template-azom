"""BH-14: one patchable clock seam; no bare ``datetime.now(`` in wp_ops/seo/shop_intel/research."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ecom_ops import clock as wall_clock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCOPES = ("wp_ops", "seo", "shop_intel", "research")
FROZEN = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


def _bare_now_calls(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"now", "utcnow", "today"}:
            continue
        base = node.func.value
        if isinstance(base, ast.Name) and base.id not in {"wall_clock", "clock", "self"}:
            hits.append(node.lineno)
        elif isinstance(base, ast.Attribute) and base.attr == "datetime":
            hits.append(node.lineno)
    return hits


def test_no_bare_datetime_now_outside_clock_module() -> None:
    offenders: dict[str, list[int]] = {}
    for scope in SCOPES:
        for path in (REPO_ROOT / "skills" / "ecom_ops" / scope).rglob("*.py"):
            lines = _bare_now_calls(path)
            if lines:
                offenders[str(path.relative_to(REPO_ROOT))] = lines
    assert offenders == {}


def test_ast_detector_flags_synthetic_violation(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("import datetime\nfrom datetime import datetime as dt, UTC\na = dt.now(UTC)\nb = datetime.datetime.now()\n")
    assert _bare_now_calls(bad) == [3, 4]


def test_clock_module_returns_aware_utc_and_is_patchable(monkeypatch: pytest.MonkeyPatch) -> None:
    real = wall_clock.now()
    assert real.tzinfo is not None and real.utcoffset() == timedelta(0)
    monkeypatch.setattr(wall_clock, "now", lambda: FROZEN)
    assert wall_clock.now() == FROZEN
    assert wall_clock.now_iso() == FROZEN.isoformat()


def test_frozen_clock_drives_default_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    from ecom_ops.research.models import EvaluatedSource
    from ecom_ops.seo import models as seo_models
    from ecom_ops.shop_intel import models as shop_models
    from ecom_ops.wp_ops.review import checks as review_checks

    monkeypatch.setattr(wall_clock, "now", lambda: FROZEN)
    assert seo_models.utc_now_iso() == FROZEN.isoformat()
    assert shop_models.utc_now_iso() == FROZEN.isoformat()
    assert review_checks._now() == FROZEN.isoformat()
    assert EvaluatedSource.__dataclass_fields__["accessed_at"].default_factory() == FROZEN.isoformat()


def test_frozen_clock_drives_service_default_clocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from _helpers import MOCK_REGISTRY

    from ecom_ops.wp_ops.review.plans import ReviewPlans
    from ecom_ops.wp_ops.service import WpOpsService
    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(wall_clock, "now", lambda: FROZEN)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    assert svc.clock() == FROZEN
    assert ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY).clock() == FROZEN
    assert StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).clock() == FROZEN
