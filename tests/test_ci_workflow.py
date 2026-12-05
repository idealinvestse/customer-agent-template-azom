"""BH-18: CI workflow hardening contract (reads .github/workflows/ci.yml)."""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"


@pytest.fixture(scope="module")
def ci() -> dict:
    data = yaml.safe_load(CI.read_text(encoding="utf-8"))
    # PyYAML parses the bare key `on` as boolean True.
    if True in data:
        data["on"] = data.pop(True)
    return data


def test_permissions_read_only(ci: dict) -> None:
    assert ci["permissions"] == {"contents": "read"}


def test_concurrency_cancels_in_progress(ci: dict) -> None:
    assert ci["concurrency"]["cancel-in-progress"] is True
    assert "github.ref" in ci["concurrency"]["group"]


def test_every_job_has_timeout(ci: dict) -> None:
    for name, job in ci["jobs"].items():
        timeout = job.get("timeout-minutes")
        assert isinstance(timeout, int) and 0 < timeout <= 60, name


def test_ruff_scope_is_whole_repo(ci: dict) -> None:
    runs = [s.get("run", "") for s in ci["jobs"]["test"]["steps"]]
    assert any(r.strip() == "ruff check ." for r in runs)


def test_dashboard_smoke_job_probes_live_and_ready_in_mock(ci: dict) -> None:
    job = ci["jobs"]["dashboard-smoke"]
    step = next(s for s in job["steps"] if "dashboard" in s.get("name", "").lower() and "run" in s)
    assert step["env"]["AZOM_USE_MOCK"] == "1"
    assert "infrastructure/dashboard/app.py" in step["run"]
    assert "live" in step["run"] and "ready" in step["run"]


def test_no_deploy_workflow_or_secrets() -> None:
    files = sorted(WORKFLOWS.glob("*.y*ml"))
    assert [f.name for f in files] == ["ci.yml"]
    text = CI.read_text(encoding="utf-8").lower()
    assert "secrets." not in text
    assert "deploy.sh" not in text.replace(
        "# no deploy workflow exists on purpose: deploys are human-run (bin/deploy.sh --execute).",
        "",
    )
