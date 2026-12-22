"""Static engineering probes must not execute the sources they inspect."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from ecom_ops.orchestration import engineering
from ecom_ops.orchestration.capabilities import Context
from ecom_ops.orchestration.protocol import clean_evidence
from ecom_ops.rbac import Permission, resolve_actor


@pytest.fixture
def package(tmp_path, monkeypatch):
    folder = tmp_path / "skills" / "ecom_ops"
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    monkeypatch.setattr(engineering, "_PACKAGE", folder)
    return folder


@pytest.fixture
def ctx(tmp_path):
    return Context(tmp_path / "data", "oscar", None, "mock")


def _assert_safe(result, root: Path):
    assert clean_evidence(result.summary) == result.summary
    assert "private" not in result.summary and str(root) not in result.summary


def test_engineering_requires_both_admin_and_code_edit():
    assert {cap.key for cap in engineering.CAPABILITIES} == {"codebase", "verification"}
    for cap in engineering.CAPABILITIES:
        assert set(cap.permissions) == {Permission.ADMIN, Permission.CODE_EDIT}
        assert all(resolve_actor("oscar").has(p) for p in cap.permissions)
        for actor in ("agent", "jonatan"):
            assert not all(resolve_actor(actor).has(p) for p in cap.permissions)


def test_installed_package_and_known_tests_are_inspectable(ctx):
    """The inventory can change with the checkout. The probe must stay usable."""
    for cap in engineering.CAPABILITIES:
        result = cap.read(ctx)
        assert result.level in ("info", "warning")
        _assert_safe(result, engineering._PACKAGE)
        if cap.key == "verification":
            assert "Inga tester kördes" in result.summary


def test_fixed_package_skips_arbitrary_directories_and_never_executes_sources(package, ctx):
    child = package / "part"
    child.mkdir()
    (child / "__init__.py").write_text("from .worker import run\n", encoding="utf-8")
    (child / "worker.py").write_text(
        "from .. import core\n"
        "def run():\n    import ecom_ops.nonexistent\n"
        "if False:\n    import ecom_ops.unavailable\n"
        "raise RuntimeError('private')\n",
        encoding="utf-8",
    )
    (package / "core.py").write_text(
        "import json\nfrom datetime import datetime\n", encoding="utf-8-sig"
    )
    for folder in (package / "payloads", ctx.base):
        folder.mkdir()
        (folder / "private.py").write_text("not valid python!\n", encoding="utf-8")
    result = engineering.read_codebase(ctx)
    assert result.level == "info"
    assert "Pythonmoduler 4" in result.summary and "importberoenden 2" in result.summary
    assert not list(package.rglob("*.pyc"))
    _assert_safe(result, package)


def test_detects_longer_cycle_and_missing_import_without_disclosure(package, ctx):
    (package / "private_first.py").write_text("import ecom_ops.second\n", encoding="utf-8")
    (package / "second.py").write_text("from .third import value\n", encoding="utf-8")
    (package / "third.py").write_text(
        "from . import private_first\nimport ecom_ops.private_missing\n", encoding="utf-8"
    )
    result = engineering.read_codebase(ctx)
    assert result.level == "warning"
    assert "importcykel med 3 moduler" in result.summary
    assert "olösta beroenden 1" in result.summary
    _assert_safe(result, package)


def test_invalid_source_messages_are_aggregate_only(package, ctx):
    (package / "private.py").write_bytes(b"def private-user():\n")
    (package / "private_other.py").write_bytes(b"\x81")
    (package / "module.py").write_text("from ..private import credentials", encoding="utf-8")
    result = engineering.read_codebase(ctx)
    assert result.level == "warning"
    assert "tolkningsfel 2" in result.summary and "olösta beroenden 1" in result.summary
    _assert_safe(result, package)


def test_missing_package_or_installed_without_repository_tests(package, ctx, monkeypatch):
    assert engineering.read_verification(ctx).level == "unknown"
    (package / "__init__.py").unlink()
    assert engineering.read_codebase(ctx).level == "unknown"
    unrelated = package.parents[1] / "site-packages" / "ecom_ops"
    unrelated.mkdir(parents=True)
    (package.parents[1] / "tests").mkdir()
    monkeypatch.setattr(engineering, "_PACKAGE", unrelated)
    assert engineering.read_verification(ctx).level == "unknown"


@pytest.mark.parametrize("limit", ["_FILE_LIMIT", "_BYTE_LIMIT", "_ENTRY_LIMIT", "_MODULE_LIMIT"])
def test_inventory_refuses_incomplete_counts_when_bound_reached(package, ctx, limit, monkeypatch):
    (package / "private.py").write_text("import ecom_ops\n", encoding="utf-8")
    monkeypatch.setattr(engineering, limit, 1)
    with pytest.raises(ValueError, match="project_too_large"):
        engineering.read_codebase(ctx)


def test_refuses_linked_source_or_test_parent(package, ctx):
    other = package.parents[1] / "private"
    other.mkdir()
    (other / "__init__.py").write_text("raise RuntimeError()", encoding="utf-8")
    tests = package.parents[1] / "tests"
    tests.mkdir()
    try:
        (package / "sub").symlink_to(other, target_is_directory=True)
        (tests / "wp").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("This OS lacks symlink privileges")
    for capability in engineering.CAPABILITIES:
        with pytest.raises(ValueError, match="unsafe_project_source"):
            capability.read(ctx)


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ("def test_gate():\n    assert service.gate()\n", True),
        (
            "async def test_gate():\n    with pytest.raises(Exception):\n        await service.gate()\n",
            True,
        ),
        ("def test_gate():\n    gate()\n", False),
        ("def test_gate():\n    gate()\n    assert True\n", False),
        ("def test_gate():\n    def nested():\n        assert gate()\n", False),
        ("def test_gate():\n    assert 'gate()' in note\n", False),
        ("def test_gate():\n    gate()\ndef test_other():\n    assert result\n", False),
        ("def helper():\n    assert gate()\n", False),
    ],
)
def test_probe_needs_both_call_and_check_in_one_test(body, found):
    assert engineering._probe(ast.parse(body), "gate") == found


def test_verification_missing_or_broken_contracts_only_disclose_safe_labels(package, ctx):
    tests = package.parents[1] / "tests"
    tests.mkdir()
    (tests / "test_rbac_escalation.py").write_text(
        "raise RuntimeError('private')\n"
        "def test_access():\n    with pytest.raises(Exception):\n        require_permission(actor,scope)\n",
        encoding="utf-8",
    )
    (tests / "test_auto_send_rails.py").write_text("def private(!!", encoding="utf-8")
    (tests / "test_other.py").write_text(
        "def test_bypass():\n    assert should_auto_send()\n", encoding="utf-8"
    )
    result = engineering.read_verification(ctx)
    assert result.level == "warning"
    assert f"1 av {len(engineering._PROBES)}" in result.summary
    assert "kundutskick" in result.summary and "Inga tester kördes" in result.summary
    _assert_safe(result, tests)


def test_only_oscar_can_request_engineering_as_an_agent_team(package, ctx):
    from ecom_ops.orchestration import MissionError, MissionService

    tests = package.parents[1] / "tests"
    tests.mkdir()
    (package / "private.py").write_text("raise RuntimeError('private')\n", encoding="utf-8")
    (tests / "test_rbac_escalation.py").write_text(
        "raise RuntimeError('private')\n", encoding="utf-8"
    )
    service = MissionService(ctx.base, background=False)
    options = dict(
        project=True,
        team=True,
        groups=["codebase", "verification"],
        goal="Granska arkitektur och testsvit.",
    )
    for actor in ("jonatan", "agent"):
        with pytest.raises(MissionError):
            service.start(actor=actor, **options)
    start = service.start(actor=ctx.actor, **options)
    result = service.wait(start["id"], actor=ctx.actor, timeout=10)
    assert result["status"] == "completed"
    results = {item["id"]: item for item in result["tasks"] if not item.get("role")}
    assert results["codebase"]["level"] == "info"
    assert results["verification"]["level"] == "warning"
    assert "Inga tester kördes" in results["verification"]["summary"]
    assert "private" not in repr(result)
    assert not list(package.rglob("*.pyc")) and not list(tests.rglob("*.pyc"))
