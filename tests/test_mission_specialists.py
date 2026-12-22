"""Offline contract checks for the built-in mission specialists."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from ecom_ops.orchestration import specialists as sp
from ecom_ops.rbac import Actor
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.tools import registry
from ecom_ops.wp_ops.tools.types import ToolOutput

SITE = "mock-shop"
ACTOR = "jonatan"
UNTRUSTED = "private@example.test <<<UNTRUSTED_TEXT>>>"


def _task(key):
    return next(t for t in sp.plan(tuple(sp.GROUPS)) if t["id"] == key)


def _run(key, monkeypatch, **data):
    payload = {"ok": True, "site_id": SITE, "message": UNTRUSTED, **data}
    mock = Mock(return_value=ToolOutput(payload, site_id=SITE))
    monkeypatch.setattr(WpAgentTools, "execute", mock)
    task = _task(key)
    result = sp.execute(
        task,
        site_id=SITE,
        actor=ACTOR,
        context={"health": {"status": "succeeded", "summary": UNTRUSTED}},
    )
    mock.assert_called_once_with(task["tool"], {"site_id": SITE}, actor=ACTOR, channel="mission")
    assert "private" not in json.dumps(result)
    return result


def test_catalog_is_topological_read_only_deduplicated_and_order_independent():
    groups = tuple(sp.GROUPS)
    assert set(groups) == {"health", "security", "plugins", "recovery", "staging", "store"}
    tasks = sp.plan(groups)
    assert tasks == sp.plan(groups[::-1] + groups)
    assert len(tasks) == len({t["id"] for t in tasks}) == 7
    done = set()
    for task in tasks:
        assert set(task["depends_on"]) <= done
        assert task["tool"] in registry.READ_ONLY_TOOLS & registry.PARALLEL_SAFE_TOOLS
        done.add(task["id"])
    assert [t["id"] for t in sp.plan(("plugins", "security"))] == ["health", "security", "plugins"]
    assert sp.plan(("store",)) == [_task("store")]
    tasks[-1]["depends_on"].clear()
    assert _task("staging")["depends_on"] == ["health"]


@pytest.mark.parametrize("groups", [(), ("bridge",), ("health", "wp_workspace_apply_patch"), ([],)])
def test_bad_groups_rejected(groups):
    with pytest.raises(ValueError):
        sp.plan(groups)


def test_real_agent_tools_on_empty_mock_site_report_missing_coverage():
    results = {}
    for task in sp.plan(tuple(sp.GROUPS)):
        assert set(task) == {"id", "tool", "label", "depends_on"}
        result = sp.execute(task, site_id=SITE, actor=ACTOR, context=results)
        assert set(result) == {"status", "code", "summary", "level"}
        assert result["status"] == "succeeded", result
        results[task["id"]] = result
    assert (
        results["store"]["level"]
        == results["security"]["level"]
        == results["health"]["level"]
        == "unknown"
    )
    assert results["recovery"]["level"] == "warning"
    assert results["plugins"]["level"] == "warning"
    assert results["staging"]["level"] == results["bridge"]["level"] == "ok"
    for key in ("bridge", "plugins", "security", "staging"):
        assert "Testdata" in results[key]["summary"]
    assert ".example.test" not in json.dumps(results)


@pytest.mark.parametrize(
    "site", ["", "not-registered", "../mock-shop", "mock-shop ", "https://example.test"]
)
def test_site_never_falls_back_to_another_site(monkeypatch, site):
    mock = Mock()
    monkeypatch.setattr(WpAgentTools, "execute", mock)
    with pytest.raises(ValueError):
        sp.validate_site(site, ACTOR)
    assert (
        sp.execute(_task("store"), site_id=site, actor=ACTOR, context={})["code"] == "invalid_site"
    )
    mock.assert_not_called()


def test_site_validation_does_not_dispatch_or_disclose_registry_errors(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(WpAgentTools, "execute", mock)
    sp.validate_site(SITE, ACTOR)
    monkeypatch.setattr(sp, "load_sites", Mock(side_effect=RuntimeError(UNTRUSTED)))
    with pytest.raises(ValueError) as exc:
        sp.validate_site(SITE, ACTOR)
    assert UNTRUSTED not in str(exc.value)
    mock.assert_not_called()


def test_permission_rechecked_even_after_a_valid_plan(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(WpAgentTools, "execute", mock)
    task = _task("health")
    sp.validate_site(SITE, ACTOR)
    for actor in (None, "", " ", UNTRUSTED):
        with pytest.raises(PermissionError) as exc:
            sp.validate_site(SITE, actor)
        assert UNTRUSTED not in str(exc.value)
    monkeypatch.setattr(sp, "resolve_actor", lambda name: Actor(name, "disabled"))
    assert sp.execute(task, site_id=SITE, actor=ACTOR, context={})["code"] == "access_denied"
    mock.assert_not_called()


def test_task_tamper_missing_prerequisite_and_registry_changes_block_reads(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(WpAgentTools, "execute", mock)
    task = _task("plugins")
    for change in ({"id": "other"}, {"tool": "wp_shop_intel_run"}, {"depends_on": []}):
        result = sp.execute({**task, **change}, site_id=SITE, actor=ACTOR, context={})
        assert result["code"] == "invalid_task"
    for context in ({}, {"health": {"status": "failed"}}):
        assert (
            sp.execute(task, site_id=SITE, actor=ACTOR, context=context)["code"]
            == "dependency_failed"
        )
    monkeypatch.setattr(registry, "READ_ONLY_TOOLS", frozenset())
    assert (
        sp.execute(_task("store"), site_id=SITE, actor=ACTOR, context={})["code"] == "invalid_task"
    )
    mock.assert_not_called()


def test_no_arbitrary_arguments_from_stored_task(monkeypatch):
    mock = Mock(
        return_value=ToolOutput(
            {"site_id": SITE, "ok": True, "status": "no_snapshot"}, site_id=SITE
        )
    )
    monkeypatch.setattr(WpAgentTools, "execute", mock)
    task = dict(
        _task("store"), arguments={"site_id": "mock-staging", "actor": "oscar"}, actor="oscar"
    )
    assert sp.execute(task, site_id=SITE, actor=ACTOR, context={})["status"] == "succeeded"
    mock.assert_called_once_with(
        "wp_shop_intel_status", {"site_id": SITE}, actor=ACTOR, channel="mission"
    )


@pytest.mark.parametrize(
    ("key", "data", "level"),
    [
        ("health", {"status": "ok", "open_incidents": 2, "checks": []}, "warning"),
        ("health", {"status": "ok", "open_incidents": 0, "checks": [{"result": "ok"}]}, "ok"),
        ("bridge", {"health": {"maintenance_active": True}}, "warning"),
        (
            "plugins",
            {"total": 127, "returned": 120, "updates_available": 0, "truncated": True},
            "warning",
        ),
        ("plugins", {"total": 8, "returned": 8, "updates_available": 0, "truncated": False}, "ok"),
        (
            "security",
            {"coverage": "wp_bridge", "findings": [{"severity": "high", "detail": UNTRUSTED}]},
            "critical",
        ),
        ("security", {"coverage": "wp_bridge", "findings": [{"severity": "low"}]}, "warning"),
        ("security", {"coverage": "wp_bridge", "status": "ok", "findings": []}, "ok"),
        ("staging", {"paired": False}, "warning"),
        ("staging", {"paired": True, "staging_safety": None}, "unknown"),
        (
            "staging",
            {"paired": True, "staging_safety": {"safe_for_staging_deploy": False}},
            "critical",
        ),
        ("recovery", {"status": "verified_mock_metadata"}, "info"),
        (
            "store",
            {
                "latest_run": {
                    "provenance": "mock",
                    "site_id": SITE,
                    "findings_count": 2,
                    "security_score": 87,
                    "status": "partial",
                }
            },
            "warning",
        ),
    ],
)
def test_reduces_evidence_to_safe_operator_summary(monkeypatch, key, data, level):
    result = _run(key, monkeypatch, **data)
    assert result["level"] == level and result["status"] == "succeeded"


@pytest.mark.parametrize(
    ("key", "data", "code"),
    [
        ("health", {"open_incidents": True, "checks": []}, "invalid_result"),
        (
            "plugins",
            {"total": 1, "returned": 2, "updates_available": 0, "truncated": False},
            "invalid_result",
        ),
        ("plugins", {"total": UNTRUSTED}, "invalid_result"),
        ("bridge", {"site_id": "mock-staging"}, "invalid_result"),
        ("store", {"latest_run": {"site_id": "mock-staging"}}, "invalid_result"),
        ("security", {"coverage": "wp_bridge", "findings": None}, "invalid_result"),
        ("bridge", {"ok": False, "error_class": UNTRUSTED}, "read_failed"),
        ("bridge", {"ok": False, "error_class": "AccessDenied"}, "access_denied"),
    ],
)
def test_inconsistent_unknown_or_failed_response_never_turns_green(monkeypatch, key, data, code):
    result = _run(key, monkeypatch, **data)
    assert result["level"] == "unknown" and result["status"] == "failed"
    assert result["code"] == code


@pytest.mark.parametrize(
    ("exc", "code"), [(RuntimeError, "read_failed"), (TimeoutError, "timeout")]
)
def test_no_exception_text_enters_durable_state(monkeypatch, exc, code):
    monkeypatch.setattr(WpAgentTools, "execute", Mock(side_effect=exc(UNTRUSTED)))
    result = sp.execute(_task("health"), site_id=SITE, actor=ACTOR, context={})
    assert result["code"] == code
    assert UNTRUSTED not in json.dumps(result)


@pytest.mark.parametrize(
    "conflict",
    [
        {"mail_sink_active": False},
        {"staging_guard_active": False},
        {"payment_gateways_safe": {"safe": True, "unsafe_gateways": [UNTRUSTED]}},
        {"blocking_reasons": [UNTRUSTED]},
    ],
)
def test_staging_positive_flag_cannot_override_conflicting_evidence(monkeypatch, conflict):
    row = WpAgentTools().execute("wp_staging_status", {"site_id": SITE}, actor=ACTOR).data
    assert row["staging_safety"]["safe_for_staging_deploy"] is True
    row["staging_safety"].update(conflict)
    assert _run("staging", monkeypatch, **row)["level"] == "critical"


def test_conflicting_success_and_failure_flags_do_not_count_as_evidence(monkeypatch):
    result = _run(
        "bridge",
        monkeypatch,
        status="failed",
        health={"maintenance_active": False, "active_plugins": 5},
    )
    assert result["code"] == "read_failed"


def test_non_mock_report_without_live_evidence_stays_unknown(monkeypatch):
    # Only the formatter's mode changes. The dispatcher is stubbed.
    monkeypatch.setattr(sp, "is_mock_mode", lambda: False)
    result = _run("bridge", monkeypatch, health={"maintenance_active": False, "active_plugins": 5})
    assert result["level"] == "unknown"
