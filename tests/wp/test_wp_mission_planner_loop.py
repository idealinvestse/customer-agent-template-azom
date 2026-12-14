"""Phase 3 exit tests for MissionStepPlanner, controller verdict separation, and resume."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import MOCK_REGISTRY, passing_catalog, seed_mock_child_theme  # noqa: E402
from test_wp_staging_bot_and_cli import _setup_env  # noqa: E402

from ecom_ops.agent_loop_controller import DynamicLoopController  # noqa: E402
from ecom_ops.bot import wp_turn  # noqa: E402
from ecom_ops.bot.wp_session import build_pending_wp_task  # noqa: E402
from ecom_ops.wp_ops.mission_contract import propose_mission_contract  # noqa: E402
from ecom_ops.wp_ops.mission_planner import (  # noqa: E402
    MissionStepPlanner,
    build_situation_steps,
    validate_downstream_identifiers,
    validate_step_graph,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.tools.loop_state import turn_cache_key  # noqa: E402
from ecom_ops.wp_ops.tools.loops import run_bounded_file_tool_loop  # noqa: E402
from ecom_ops.wp_ops.tools.types import ToolOutput  # noqa: E402
from ecom_ops.wp_ops.verification_policy import (  # noqa: E402
    EVIDENCE_ARTIFACT_FILES,
    VerificationPolicyService,
    compute_evidence_digests,
)

ROOT = _TESTS_DIR.parent


def _setup_loop_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakePlanTools:
    import shutil

    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    return _FakePlanTools(tmp_path)


def _mk_ws(tmp_path: Path, plan_id: str = "wr-111111111111", *, site_id: str = "mock-shop") -> Path:
    ws = tmp_path / "wp_workspaces" / site_id / plan_id
    (ws / "base").mkdir(parents=True, exist_ok=True)
    (ws / "work").mkdir(parents=True, exist_ok=True)
    (ws / "artifacts").mkdir(parents=True, exist_ok=True)
    (ws / "base" / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (ws / "work" / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    return ws


def test_step_graph_validation_and_mission_steps_excluded_from_evidence_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")

    assert validate_downstream_identifiers(
        site_id="mock-shop",
        plan_id="wr-111111111111",
        work_sha256="a" * 64,
        contract_sha256="b" * 64,
    )
    assert not validate_downstream_identifiers(site_id="BAD SITE!", plan_id="wr-111111111111")
    assert not validate_downstream_identifiers(plan_id="not-a-plan")
    assert not validate_downstream_identifiers(work_sha256="short")

    with pytest.raises(ValueError, match="cyclic_step_dependency"):
        validate_step_graph(
            [
                {
                    "step_id": "step_a",
                    "capability": "static_checks",
                    "depends_on": ["step_b"],
                    "allowed_alternatives": ["wp_workspace_static_checks"],
                },
                {
                    "step_id": "step_b",
                    "capability": "deploy_coverage",
                    "depends_on": ["step_a"],
                    "allowed_alternatives": ["wp_verify_deploy_coverage"],
                },
            ]
        )

    with pytest.raises(ValueError, match="unknown_step_capability"):
        validate_step_graph(
            [
                {
                    "step_id": "bad_cap",
                    "capability": "nonexistent_cap",
                    "depends_on": [],
                    "allowed_alternatives": ["wp_workspace_static_checks"],
                }
            ]
        )

    with pytest.raises(ValueError, match="invalid_allowed_alternatives"):
        validate_step_graph(
            [
                {
                    "step_id": "empty_alt",
                    "capability": "static_checks",
                    "depends_on": [],
                    "allowed_alternatives": [],
                }
            ]
        )

    with pytest.raises(ValueError, match="forbidden_prod_tool_in_plan"):
        validate_step_graph(
            [
                {
                    "step_id": "prod_try",
                    "capability": "static_checks",
                    "depends_on": [],
                    "allowed_alternatives": ["wp_prepare_update_plan"],
                }
            ]
        )

    assert "mission_steps.json" not in EVIDENCE_ARTIFACT_FILES
    ws = _mk_ws(tmp_path)
    contract = propose_mission_contract(
        "Skapa CSS-justering med nyMarginal på mock-shop",
        site_id="mock-shop",
        plan_id="wr-111111111111",
    )
    planner = MissionStepPlanner.load_or_build(
        ws,
        plan_id="wr-111111111111",
        site_id="mock-shop",
        mission_contract=contract,
        work_sha256="c" * 64,
    )
    assert planner.save() == ws / "artifacts" / "mission_steps.json"
    svc = VerificationPolicyService()
    work_files = {"style.css": "body { margin: 0; }\n"}
    digests_before = compute_evidence_digests(ws)
    eval_before = svc.evaluate(ws_root=ws, work_sha256="c" * 64, workspace_files=work_files)
    planner.steps[0]["retry_count"] += 1
    planner.save()
    digests_after = compute_evidence_digests(ws)
    eval_after = svc.evaluate(ws_root=ws, work_sha256="c" * 64, workspace_files=work_files)
    assert digests_before == digests_after
    assert eval_before["criteria_results"] == eval_after["criteria_results"]


def test_six_situation_templates_and_renderer_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    ws = _mk_ws(tmp_path)
    ty_contract = propose_mission_contract(
        "Skapa en ny tacksida för mock-shop med leveranstid, installationsguide och kontaktknapp. Behåll sidhuvud.",
        site_id="mock-shop",
        plan_id="wr-111111111111",
    )
    planner = MissionStepPlanner.load_or_build(
        ws,
        plan_id="wr-111111111111",
        site_id="mock-shop",
        mission_contract=ty_contract,
        work_sha256="d" * 64,
    )
    assert planner.situation == "unknown_renderer"
    assert planner.next_actionable_steps()[0]["step_id"] == "render_probe"

    # Resolve renderer -> block upgrades cleanly without losing step DAG validity
    planner.record_tool_outcome(
        "wp_resolve_render_context",
        {"site_id": "mock-shop"},
        {"ok": True, "renderer": "block"},
        work_sha256="d" * 64,
    )
    assert planner.situation == "block_confirmation"
    render_step = next(s for s in planner.steps if s["step_id"] == "render_probe")
    assert render_step["state"] == "passed"
    assert planner.next_actionable_steps()[0]["step_id"] == "apply_changes"
    assert planner.next_actionable_steps()[0]["capability"] == "author_block_template"

    # A single failed invocation may affect multiple steps. The cap applies
    # to unchanged work, including repeated reconciliation of the same hash.
    for attempt in (1, 2):
        result = planner.record_tool_outcome(
            "wc_runtime_render_confirmation", {}, {"ok": True, "passed": False},
            work_sha256="d" * 64,
        )
        assert result["repair_attempts"] == attempt
        assert result["repair_cap_reached"] is (attempt == 2)
    planner.reconcile(work_sha256="d" * 64)
    assert planner.failure_repairs
    planner.reconcile(work_sha256="e" * 64)
    # Repair budget persists across patch/retest cycles (cap stays reached for
    # the same signature), while blocked steps become retryable stale again.
    assert planner.failure_repairs["wc_runtime_render_confirmation:verdict:passed=False"] == 2
    _allowed, _used = planner.can_retry_signature(
        "wc_runtime_render_confirmation:verdict:passed=False"
    )
    assert _allowed is False and _used == 2
    assert all(step["state"] != "blocked" for step in planner.steps)

    for sit, target_type in [
        ("classic_confirmation", "thankyou_page"),
        ("block_confirmation", "thankyou_page"),
        ("single_product", "single_product"),
        ("general_content_page", "content_page"),
        ("incomplete_evidence", "theme_style"),
    ]:
        c = dict(ty_contract)
        c["target_type"] = target_type
        steps = build_situation_steps(
            situation=sit,
            contract=c,
            impact=None,
            input_revision="abc:def",
            has_existing_mutations=(sit == "incomplete_evidence"),
        )
        validate_step_graph(steps)
        assert steps[-1]["step_id"] == "mission_verdict"


def test_candidate_filtering_rbac_site_phase_runtime_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    ws = _mk_ws(tmp_path)
    contract = propose_mission_contract(
        "Bygg om tacksidan för mock-shop med installationsguide och responsiv layout. Behåll sidhuvud.",
        site_id="mock-shop",
        plan_id="wr-111111111111",
    )
    planner = MissionStepPlanner.load_or_build(
        ws,
        plan_id="wr-111111111111",
        site_id="mock-shop",
        mission_contract=contract,
        work_sha256="e" * 64,
    )
    author_step = next(s for s in planner.steps if s["step_id"] == "apply_changes")
    purchase_step = next(s for s in planner.steps if s["step_id"] == "purchase_flow")
    browser_step = next(s for s in planner.steps if s["step_id"] == "browser_audit")

    # 1. RBAC: viewer (jonatan) cannot run mutating authoring tools; agent/oscar can
    cands_jon, reasons_jon = planner.candidate_tools_for_step(
        author_step, actor="jonatan", site_id="mock-shop", phase="authoring", remaining_calls=5
    )
    assert cands_jon == []
    assert any("rbac_denied" in r for r in reasons_jon)

    cands_agt, _ = planner.candidate_tools_for_step(
        author_step, actor="agent", site_id="mock-shop", phase="authoring", remaining_calls=5
    )
    assert "wp_workspace_patch_file" in cands_agt

    # 2. Missing site & discovery phase restriction
    cands_nosite, r_nosite = planner.candidate_tools_for_step(
        author_step, actor="oscar", site_id="", phase="authoring", remaining_calls=5
    )
    assert cands_nosite == [] and "site_required" in r_nosite

    cands_phase, r_phase = planner.candidate_tools_for_step(
        author_step, actor="oscar", site_id="mock-shop", phase="discovery", remaining_calls=5
    )
    assert cands_phase == [] and "phase_gate:discovery" in r_phase

    # 3. Runtime availability checks respect monkeypatched resolve_php_binary / find_browser_binary
    monkeypatch.setattr("ecom_ops.wp_ops.mission_planner.resolve_php_binary", lambda: None)
    cands_nophp, r_nophp = planner.candidate_tools_for_step(
        purchase_step, actor="oscar", site_id="mock-shop", phase="verification", remaining_calls=5
    )
    assert cands_nophp == []
    assert "php_runtime_unavailable" in r_nophp

    monkeypatch.setattr("ecom_ops.wp_ops.mission_planner.find_browser_binary", lambda: None)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    cands_nobr, r_nobr = planner.candidate_tools_for_step(
        browser_step, actor="oscar", site_id="mock-shop", phase="verification", remaining_calls=5
    )
    assert cands_nobr == []
    assert "browser_runtime_unavailable" in r_nobr

    # 4. Zero budget stops candidate selection
    cands_zero, r_zero = planner.candidate_tools_for_step(
        purchase_step,
        actor="oscar",
        site_id="mock-shop",
        phase="verification",
        remaining_calls=0,
        php_available=True,
    )
    assert cands_zero == [] and "budget_exhausted" in r_zero


def test_dynamic_controller_verdict_separation_and_repair_cap() -> None:
    ctrl = DynamicLoopController("wp_file")
    ctrl.record_call("wp_open_review_workspace", {"site_id": "mock-shop"}, ok=True, data={"ok": True, "plan_id": "wr-111111111111"})
    ctrl.require_mission_verdict("wr-111111111111")
    ctrl.record_call(
        "wp_workspace_patch_file",
        {"site_id": "mock-shop", "plan_id": "wr-111111111111"},
        ok=True,
        data={"ok": True, "plan_id": "wr-111111111111"},
        is_mutating=True,
    )
    # Preview counts for generic verified_plans, NOT for Woo mission_verified_plans!
    ctrl.record_call(
        "wp_preview_page",
        {"site_id": "mock-shop", "plan_id": "wr-111111111111"},
        ok=True,
        data={"ok": True, "plan_id": "wr-111111111111"},
    )
    assert "wr-111111111111" in ctrl.verified_plans
    assert ctrl.unmet_mission_plans == {"wr-111111111111"}

    # ok=True + ready_for_staging=False is treated as failed verification, triggering repair cap at > 2 same sigs
    for idx in range(3):
        dec = ctrl.record_call(
            "wp_verify_acceptance_criteria",
            {"site_id": "mock-shop", "plan_id": "wr-111111111111"},
            ok=True,
            data={"ok": True, "plan_id": "wr-111111111111", "ready_for_staging": False, "blocking_reasons": ["missing_guide"]},
        )
        assert "wr-111111111111" not in ctrl.mission_verified_plans
        if idx < 2:
            assert dec.allow_continue is True
        else:
            assert dec.allow_continue is False
            assert dec.breaker_reason == "repair_cap_reached"


def test_turn_cache_key_binds_contract_and_work_hashes_for_two_plans() -> None:
    k1_v1 = turn_cache_key(
        "wp_verify_mission_completion",
        "mock-shop",
        {"site_id": "mock-shop", "plan_id": "wr-111111111111"},
        plan_epochs={"wr-111111111111": 1},
        plan_contract_shas={"wr-111111111111": "a" * 64},
        plan_work_shas={"wr-111111111111": "b" * 64},
    )
    k1_mutated = turn_cache_key(
        "wp_verify_mission_completion",
        "mock-shop",
        {"site_id": "mock-shop", "plan_id": "wr-111111111111"},
        plan_epochs={"wr-111111111111": 1},
        plan_contract_shas={"wr-111111111111": "a" * 64},
        plan_work_shas={"wr-111111111111": "c" * 64},
    )
    k1_recontracted = turn_cache_key(
        "wp_verify_mission_completion",
        "mock-shop",
        {"site_id": "mock-shop", "plan_id": "wr-111111111111"},
        plan_epochs={"wr-111111111111": 1},
        plan_contract_shas={"wr-111111111111": "d" * 64},
        plan_work_shas={"wr-111111111111": "b" * 64},
    )
    k2 = turn_cache_key(
        "wp_verify_mission_completion",
        "mock-shop",
        {"site_id": "mock-shop", "plan_id": "wr-222222222222"},
        plan_epochs={"wr-222222222222": 1},
        plan_contract_shas={"wr-222222222222": "a" * 64},
        plan_work_shas={"wr-222222222222": "b" * 64},
    )
    assert k1_v1 != k1_mutated
    assert k1_v1 != k1_recontracted
    assert k1_v1 != k2


class _FakePlanTools:
    """Deterministic disk-backed Workspace tool harness simulating native & text loop paths."""

    def __init__(self, tmp_path: Path) -> None:
        self.plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
        self.ws_calls: list[tuple[str, dict[str, Any]]] = []
        self.patch_count = 0
        self.fail_verdict_once = False
        self.diagnose_called = False
        self.verdict_ready = False
        self.mission_contract: dict[str, Any] | None = None

    def _review_plans(self) -> ReviewPlans:
        return self.plans

    def set_mission_context(self, contract: dict[str, Any] | None, *, chat_binding: str = "") -> None:
        self.mission_contract = contract

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        actor: str,
        sticky_site_id: str | None = None,
        channel: str = "",
        conversation_id: str = "",
    ) -> ToolOutput:
        self.ws_calls.append((name, dict(arguments)))
        site = str(arguments.get("site_id") or sticky_site_id or "mock-shop")
        pid = str(arguments.get("plan_id") or "")

        if name == "wp_open_review_workspace":
            res = self.plans.open(
                site,
                "theme",
                "azom-child",
                actor=actor,
                summary="Mission loop test",
                mission_contract=self.mission_contract,
            )
            pid_out = str((res.data or {}).get("plan_id") or "")
            return ToolOutput(
                {
                    "ok": bool(res.ok),
                    "site_id": site,
                    "plan_id": pid_out,
                    "work_sha256": str((res.data or {}).get("work_sha256") or ""),
                },
                site_id=site,
            )

        if name == "wp_resolve_render_context":
            return ToolOutput({"ok": True, "site_id": site, "renderer": "classic"}, site_id=site)

        if name == "wp_workspace_patch_file":
            self.patch_count += 1
            ws_dir = workspace_root(self.plans.data_dir, site, pid)
            target = ws_dir / "work" / str(arguments.get("path") or "style.css")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(arguments.get("new_text") or "/* updated */"), encoding="utf-8")
            return ToolOutput(
                {
                    "ok": True,
                    "site_id": site,
                    "plan_id": pid,
                    "path": arguments.get("path"),
                    "work_sha256": f"{self.patch_count:064x}",
                },
                site_id=site,
                review_stage_plan_id=None,
            )

        if name == "wc_test_purchase_flow" and arguments.get("simulate_unavailable") is True:
            return ToolOutput(
                {
                    "ok": False,
                    "site_id": site,
                    "plan_id": pid,
                    "availability": "unavailable",
                    "reason": "php_runtime_unavailable",
                },
                site_id=site,
            )

        if name == "wp_preview_page":
            return ToolOutput(
                {
                    "ok": True,
                    "site_id": site,
                    "plan_id": pid,
                    "preview_url": f"https://mock-shop.test/?preview={pid}",
                    "preview_html_ready": True,
                    "preview_rendered_changes": True,
                },
                site_id=site,
            )

        if name == "wp_workspace_run_checks":
            return ToolOutput(
                {"ok": True, "site_id": site, "plan_id": pid, "status": "tests_passed"},
                site_id=site, review_stage_plan_id=pid,
            )

        if name == "wp_workspace_static_checks":
            return ToolOutput({"ok": True, "site_id": site, "plan_id": pid, "passed": True}, site_id=site)

        if name == "wp_runtime_diagnose":
            self.diagnose_called = True
            return ToolOutput(
                {"ok": True, "site_id": site, "plan_id": pid, "summary": "Saknad guide i order 2"},
                site_id=site,
            )

        if name == "wp_verify_acceptance_criteria":
            if self.fail_verdict_once and not self.diagnose_called:
                return ToolOutput(
                    {
                        "ok": True,
                        "site_id": site,
                        "plan_id": pid,
                        "ready_for_staging": False,
                        "blocking_reasons": ["dynamic_guides_and_accessories"],
                        "reason": "missing_guide_b",
                    },
                    site_id=site,
                )
            if not self.verdict_ready:
                return ToolOutput(
                    {
                        "ok": True,
                        "site_id": site,
                        "plan_id": pid,
                        "ready_for_staging": False,
                        "blocking_reasons": ["purchase_flow_runtime_verified"],
                    },
                    site_id=site,
                )
            return ToolOutput(
                {"ok": True, "site_id": site, "plan_id": pid, "ready_for_staging": True, "status": "tests_passed"},
                site_id=site,
                review_stage_plan_id=pid,
            )

        return ToolOutput({"ok": True, "site_id": site, "plan_id": pid}, site_id=site)


@pytest.mark.parametrize("with_checks", [False, True])
def test_preview_only_never_completes_woo_mission_and_preserves_generic_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_checks: bool
) -> None:
    tools = _setup_loop_env(tmp_path, monkeypatch)
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_MAX_CALLS", 8)
    contract = propose_mission_contract(
        "Bygg ny tacksida för mock-shop med installationsguide och behåll sidhuvud.",
        site_id="mock-shop",
    )

    step = {"i": 0, "pid": ""}

    def _completer_preview_only(messages: list[dict[str, Any]]) -> tuple[str, float]:
        step["i"] += 1
        for msg in reversed(messages):
            raw = str(msg.get("content") or "")
            if "wr-" in raw and not step["pid"]:
                import re

                m = re.search(r"wr-[a-f0-9]{12}", raw)
                if m:
                    step["pid"] = m.group(0)
                    break
        if step["i"] == 1:
            pid = step["pid"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_patch_file",
                        "arguments": {"site_id": "mock-shop", "plan_id": pid, "path": "thankyou.php", "new_text": "<?php echo 'hej';"},
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if with_checks and step["i"] == 3:
            return "<tool_call>" + json.dumps({
                "name": "wp_workspace_run_checks",
                "arguments": {"site_id": "mock-shop", "plan_id": step["pid"]},
            }) + "</tool_call>", 0.001
        if step["i"] == 2:
            pid = step["pid"]
            return (
                f'<tool_call>{{"name":"wp_preview_page","arguments":{{"site_id":"mock-shop","plan_id":"{pid}","path":"/checkout/order-received/"}}}}</tool_call>',
                0.001,
            )
        return (
            f"Förhandsvisningen för {step['pid']} ser bra ut och tacksidan är helt klar för staging!",
            0.001,
        )

    res = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_open_review_workspace","arguments":{"site_id":"mock-shop"}}</tool_call>',
        [{"role": "user", "content": "Bygg tacksida för mock-shop"}],
        complete=_completer_preview_only,
        actor="oscar",
        channel="telegram",
        conversation_id="100",
        context={"site_id": "mock-shop"},
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
        require_action=True,
        mission_contract=contract,
    )
    assert res.stop_reason in {"incomplete", "call_budget", "time_budget"}
    assert "pausades" in res.content.lower() or "inte färdigverifierat" in res.content.lower()

    assert res.review_stage_plan_id is None
    if with_checks:
        assert "wp_workspace_run_checks" in res.completed_tools

    # Generic non-Woo read call continues to complete normally!
    def _generic_completer(messages: list[dict[str, Any]]) -> tuple[str, float]:
        return "Butikens konfiguration är kontrollerad (läsning klar).", 0.0

    gen_res = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_resolve_render_context","arguments":{"site_id":"mock-shop","path":"/"}}</tool_call>',
        [{"role": "user", "content": "Vilken renderer har mock-shop?"}],
        complete=_generic_completer,
        actor="jonatan",
        channel="telegram",
        conversation_id="101",
        context={"site_id": "mock-shop"},
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
        read_only_only=True,
    )
    assert gen_res.stop_reason is None
    assert "läsning klar" in gen_res.content


def test_budget_exhaustion_and_fortsatt_resume_reconciles_without_replaying_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_loop_env(tmp_path, monkeypatch)
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_MAX_CALLS", 2)
    monkeypatch.setattr("ecom_ops.wp_ops.agent_tools.FILE_LOOP_MAX_CALLS", 2)
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_HARD_MAX_CALLS", 2)
    contract = propose_mission_contract(
        "Bygg om tacksidan på mock-shop med installationsguide. Behåll sidhuvud.",
        site_id="mock-shop",
    )

    state_a: dict[str, Any] = {"pid": "", "i": 0}
    patch_args = {"site_id": "mock-shop", "path": "inc/ty.php", "new_text": "<?php echo 'guide';"}

    def _completer_a(messages: list[dict[str, Any]]) -> tuple[str, float]:
        state_a["i"] += 1
        for msg in reversed(messages):
            raw = str(msg.get("content") or "")
            if "wr-" in raw and not state_a["pid"]:
                import re

                m = re.search(r"wr-[a-f0-9]{12}", raw)
                if m:
                    state_a["pid"] = m.group(0)
                    break
        if state_a["i"] == 1:
            args = dict(patch_args, plan_id=state_a["pid"])
            return "<tool_call>" + json.dumps({"name": "wp_workspace_patch_file", "arguments": args}) + "</tool_call>", 0.001
        return (
            f'<tool_call>{{"name":"wp_workspace_static_checks","arguments":{{"site_id":"mock-shop","plan_id":"{state_a["pid"]}"}}}}</tool_call>',
            0.001,
        )

    res_a = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_open_review_workspace","arguments":{"site_id":"mock-shop"}}</tool_call>',
        [{"role": "user", "content": "Bygg tacksida"}],
        complete=_completer_a,
        actor="oscar",
        channel="telegram",
        conversation_id="102",
        context={"site_id": "mock-shop"},
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
        require_action=True,
        mission_contract=contract,
    )
    assert res_a.stop_reason == "call_budget"
    assert tools.patch_count == 1
    pid = state_a["pid"]

    # Reload the plan's sealed contract (with bound plan_id) and prepare pending_wp_task
    bound_row = tools.plans.get(pid, site_id="mock-shop") or {}
    bound_contract = bound_row.get("mission_contract") or contract
    pending = build_pending_wp_task(
        site_id="mock-shop",
        prompt_mode="chat_wp_file",
        last_tool="wp_workspace_patch_file",
        completed_tools=["wp_open_review_workspace", "wp_workspace_patch_file"],
        plan_id=pid,
        stop_reason="call_budget",
    )
    assert pending is not None

    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_MAX_CALLS", 6)
    monkeypatch.setattr("ecom_ops.wp_ops.agent_tools.FILE_LOOP_MAX_CALLS", 6)
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_HARD_MAX_CALLS", 6)
    tools.verdict_ready = True
    resume_state = {"calls": 0}

    def _completer_resume(messages: list[dict[str, Any]]) -> tuple[str, float]:
        resume_state["calls"] += 1
        if resume_state["calls"] == 1:
            return (
                f'<tool_call>{{"name":"wp_verify_acceptance_criteria","arguments":{{"site_id":"mock-shop","plan_id":"{pid}"}}}}</tool_call>',
                0.001,
            )
        return (
            f"Arbetsytan {pid} fortsatte från sparad checkpunkt och verifierade alla uppdragskrav utan omskrivning.",
            0.001,
        )

    # First call tries to replay the EXACT same patch; loop must reject duplicate write without calling tools.execute!
    replay_initial = "<tool_call>" + json.dumps({"name": "wp_workspace_patch_file", "arguments": dict(patch_args, plan_id=pid)}) + "</tool_call>"
    res_b = run_bounded_file_tool_loop(
        replay_initial,
        [{"role": "user", "content": "fortsätt"}],
        complete=_completer_resume,
        actor="oscar",
        channel="telegram",
        conversation_id="102",
        context={"site_id": "mock-shop", "plan_id": pid},
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
        require_action=True,
        task_scratchpad={"plan_id": pid, "site_id": "mock-shop"},
        mission_contract=bound_contract,
    )
    assert res_b.stop_reason is None
    assert tools.patch_count == 1  # Replayed patch NEVER touched disk again!
    assert "verifierade" in res_b.content.lower()


def test_wp_turn_fortsatt_reloads_mission_contract_and_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _setup_loop_env(tmp_path, monkeypatch)
    plans = tools.plans
    contract = propose_mission_contract(
        "Skapa ny tacksida för mock-shop med installationsguide och behåll sidhuvud.",
        site_id="mock-shop",
    )
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Tack",
        mission_contract=contract,
    )
    pid = str(opened.data["plan_id"])
    row = plans.get(pid, site_id="mock-shop") or {}
    ws_dir = workspace_root(tmp_path, "mock-shop", pid)
    planner = MissionStepPlanner.load_or_build(
        ws_dir,
        plan_id=pid,
        site_id="mock-shop",
        mission_contract=contract,
        work_sha256=str(row.get("work_sha256") or ""),
    )
    planner.save()

    pending = build_pending_wp_task(
        site_id="mock-shop",
        prompt_mode="chat_wp_file",
        last_tool="wp_open_review_workspace",
        completed_tools=["wp_open_review_workspace"],
        plan_id=pid,
        stop_reason="call_budget",
    )
    from ecom_ops.integrations.wp.process_env import utc_now_iso

    sess = {
        "wp_ops_context": {
            "site_id": "mock-shop",
            "actor_id": "oscar",
            "channel": "telegram",
            "conversation_id": "102",
            "updated_at": utc_now_iso(),
            "pending_wp_task": pending,
        }
    }
    monkeypatch.setattr("ecom_ops.wp_ops.review.plans.ReviewPlans.__init__", lambda self, data_dir=None, registry_path=None: (setattr(self, "store", plans.store) or setattr(self, "_registry_path", MOCK_REGISTRY) or None))
    import re

    never_re = re.compile(r"(?!)")
    state = wp_turn.prepare_wp_turn(
        user_message="fortsätt",
        session=sess,
        actor="oscar",
        channel="telegram",
        conversation_id="102",
        image_paths=(),
        clarification_context="",
        quoted_reply_text="",
        cases_intent_re=never_re,
        marketing_intent_re=never_re,
        ops_intent_re=never_re,
        capabilities_re=never_re,
        recent_orders_re=never_re,
        web_search_intent_re=never_re,
        research_intent_re=never_re,
        extract_order_id=lambda _t: None,
    )
    assert state.is_wp_continuation is True
    assert isinstance(state.mission_contract, dict)
    assert state.mission_contract["target_type"] == "thankyou_page"
    ctx_block = wp_turn.append_wp_context_blocks("", state)
    assert "unmet_requirements=" in ctx_block
    assert "next_candidate_tools=" in ctx_block


def test_native_tool_call_diagnose_repair_and_unavailable_runtime_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_loop_env(tmp_path, monkeypatch)
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops.FILE_LOOP_MAX_CALLS", 10)

    class _FakeNativeRes:
        def __init__(self, calls: list[dict[str, Any]]) -> None:
            self.tool_calls = calls

    tools.fail_verdict_once = True
    contract = propose_mission_contract(
        "Bygg ny tacksida för mock-shop med installationsguide. Behåll sidhuvud.",
        site_id="mock-shop",
    )

    initial_merged = wp_turn.merge_native_tool_calls(
        "",
        _FakeNativeRes([{"name": "wp_open_review_workspace", "arguments": {"site_id": "mock-shop"}}]),
    )
    assert "<tool_call>" in initial_merged

    seq: dict[str, Any] = {"i": 0, "pid": ""}

    def _completer_repair(messages: list[dict[str, Any]]) -> tuple[str, float]:
        seq["i"] += 1
        for msg in reversed(messages):
            raw = str(msg.get("content") or "")
            if "wr-" in raw and not seq["pid"]:
                import re

                m = re.search(r"wr-[a-f0-9]{12}", raw)
                if m:
                    seq["pid"] = m.group(0)
                    break
        pid = seq["pid"]
        if seq["i"] == 1:
            return wp_turn.merge_native_tool_calls(
                "",
                _FakeNativeRes(
                    [
                        {
                            "name": "wp_workspace_patch_file",
                            "arguments": {"site_id": "mock-shop", "plan_id": pid, "path": "inc/ty.php", "new_text": "<?php // v1"},
                        }
                    ]
                ),
            ), 0.001
        if seq["i"] == 2:
            # First acceptance check returns ok=True with ready_for_staging=False (missing_guide_b)
            return wp_turn.merge_native_tool_calls(
                "",
                _FakeNativeRes([{"name": "wp_verify_acceptance_criteria", "arguments": {"site_id": "mock-shop", "plan_id": pid}}]),
            ), 0.001
        if seq["i"] == 3:
            return wp_turn.merge_native_tool_calls(
                "",
                _FakeNativeRes([{"name": "wp_runtime_diagnose", "arguments": {"site_id": "mock-shop", "plan_id": pid}}]),
            ), 0.001
        if seq["i"] == 4:
            tools.verdict_ready = True
            return wp_turn.merge_native_tool_calls(
                "",
                _FakeNativeRes(
                    [
                        {
                            "name": "wp_workspace_patch_file",
                            "arguments": {"site_id": "mock-shop", "plan_id": pid, "path": "inc/ty.php", "new_text": "<?php // v2 fixed"},
                        }
                    ]
                ),
            ), 0.001
        if seq["i"] == 5:
            return wp_turn.merge_native_tool_calls(
                "",
                _FakeNativeRes([{"name": "wp_verify_acceptance_criteria", "arguments": {"site_id": "mock-shop", "plan_id": pid}}]),
            ), 0.001
        return f"Arbetsytan {pid} diagnostiserades, lagades och verifierades som redo för staging.", 0.001

    res = run_bounded_file_tool_loop(
        initial_merged,
        [{"role": "user", "content": "Bygg tacksida med native tools"}],
        complete=_completer_repair,
        actor="oscar",
        channel="telegram",
        conversation_id="103",
        context={"site_id": "mock-shop"},
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
        require_action=True,
        mission_contract=contract,
    )
    assert res.stop_reason is None
    assert tools.diagnose_called is True
    assert tools.patch_count == 2  # Different new_text was allowed as repair!
    assert "verifierades" in res.content.lower()

    # Unavailable runtime dependency surfaces honest blocker instead of claiming Woo completion
    tools_unavail = _FakePlanTools(tmp_path)

    def _completer_unavail(messages: list[dict[str, Any]]) -> tuple[str, float]:
        import re

        m = re.search(r"wr-[a-f0-9]{12}", str(messages[-1].get("content") or ""))
        pid_u = m.group(0) if m else ""
        if any("php_runtime_unavailable" in str(msg.get("content") or "") for msg in messages):
            return f"PHP-körning saknas i miljön ({pid_u}), kan inte verifiera köpflödet.", 0.001
        return (
            f'<tool_call>{{"name":"wc_test_purchase_flow","arguments":{{"site_id":"mock-shop","plan_id":"{pid_u}","simulate_unavailable":true}}}}</tool_call>',
            0.001,
        )

    res_unavail = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_open_review_workspace","arguments":{"site_id":"mock-shop"}}</tool_call>',
        [{"role": "user", "content": "Testa tacksidan"}],
        complete=_completer_unavail,
        actor="oscar",
        channel="telegram",
        conversation_id="104",
        context={"site_id": "mock-shop"},
        tools=tools_unavail,  # type: ignore[arg-type]
        allow_wp_first=True,
        require_action=True,
        mission_contract=contract,
    )
    assert res_unavail.stop_reason == "host_check_unavailable"
    assert res_unavail.non_retryable_blocker == "php_runtime_unavailable"


def test_two_simultaneous_plans_isolated_in_dynamic_controller() -> None:
    ctrl = DynamicLoopController("wp_file")
    p1 = "wr-111111111111"
    p2 = "wr-222222222222"
    ctrl.require_mission_verdict(p1)
    ctrl.require_mission_verdict(p2)
    ctrl.record_call("wp_workspace_patch_file", {"site_id": "mock-shop", "plan_id": p1}, ok=True, data={"ok": True, "plan_id": p1}, is_mutating=True)
    ctrl.record_call("wp_workspace_patch_file", {"site_id": "mock-shop", "plan_id": p2}, ok=True, data={"ok": True, "plan_id": p2}, is_mutating=True)
    ctrl.record_call(
        "wp_verify_acceptance_criteria",
        {"site_id": "mock-shop", "plan_id": p1},
        ok=True,
        data={"ok": True, "plan_id": p1, "ready_for_staging": True},
    )
    assert p1 in ctrl.mission_verified_plans
    assert ctrl.unmet_mission_plans == {p2}

    # Re-mutating p2 does not strip p1's mission verdict
    ctrl.record_call("wp_workspace_patch_file", {"site_id": "mock-shop", "plan_id": p2}, ok=True, data={"ok": True, "plan_id": p2}, is_mutating=True)
    assert p1 in ctrl.mission_verified_plans
    assert ctrl.unmet_mission_plans == {p2}
