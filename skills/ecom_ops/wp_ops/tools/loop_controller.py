"""Evidence and bounded continuation policy for WordPress chat work."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ecom_ops.agent_loop_controller import (
    BudgetExtension,
    CallDecision,
    DynamicLoopController,
    LoopAdvice,
    verification_failed,
)
from ecom_ops.wp_ops.tools.types import REVIEW_PLAN_RE

if TYPE_CHECKING:
    from ecom_ops.bot.progress_events import ProgressCallback


@dataclass
class WpLoopController:
    progress: ProgressCallback | None
    max_replans: int
    require_page_preview: bool = False
    replans: int = 0
    draft_plan: str | None = None
    draft_site: str | None = None
    draft_work_sha: str | None = None
    preview_verified: bool = False
    attempted_mutations: set[tuple[str, str | None, str]] = field(default_factory=set)
    dynamic: DynamicLoopController | None = None
    site_id: str | None = None
    active_plan_id: str | None = None
    planners: dict[str, Any] = field(default_factory=dict)
    mission_actor: str = "agent"

    def mission_guidance_for(
        self,
        plan_id: str | None = None,
        *,
        actor: str = "",
        phase: str | None = None,
        remaining_calls: int = 4,
    ) -> dict[str, Any] | None:
        pid = str(plan_id or self.active_plan_id or "").strip().lower()
        planner = self.planners.get(pid) if pid else None
        if planner is None:
            return None
        eff_phase = phase or (self.dynamic.phase if self.dynamic is not None else "verification")
        return planner.next_guidance(
            actor=actor or self.mission_actor or "agent",
            site_id=self.site_id or self.draft_site,
            phase=eff_phase,
            remaining_calls=remaining_calls,
        )

    def allow_mutation(self, tool: str, site: str | None, arguments: dict[str, Any]) -> bool:
        """Reserve before dispatch: even a failed response may have changed the workspace."""
        args = dict(arguments)
        target = args.pop("site_id", None) or site
        if target is not None and not isinstance(target, str):
            return True  # Let the dispatcher validate malformed input.
        key = (tool, target.strip().lower() if target else None, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if key in self.attempted_mutations:
            return False
        self.attempted_mutations.add(key)
        return True

    def status(self, phase: str, label: str, next_step: str) -> None:
        from ecom_ops.bot.progress_events import ProgressEvent, emit_progress
        from ecom_ops.wp_ops.tools.loops import _build_progress_event

        emit_progress(
            self.progress,
            _build_progress_event(
                ProgressEvent,
                step_id="wp-file-controller",
                tool="wp_loop_controller",
                label=label,
                phase=phase,
                outcome=next_step,
                workflow_phase=(self.dynamic.phase if self.dynamic is not None else None),
            ),
        )

    def emit_budget_extension(self, ext: BudgetExtension) -> None:
        from ecom_ops.bot.progress_events import ProgressEvent, emit_progress
        from ecom_ops.wp_ops.tools.loops import _build_progress_event

        time_part = ""
        time_budget_s: int | None = None
        if ext.new_max_tool_seconds is not None:
            time_budget_s = int(round(ext.new_max_tool_seconds))
        if (
            ext.old_max_tool_seconds is not None
            and ext.new_max_tool_seconds is not None
            and ext.new_max_tool_seconds > ext.old_max_tool_seconds
        ):
            time_part = f" · {int(round(ext.old_max_tool_seconds))}s → {int(round(ext.new_max_tool_seconds))}s"

        emit_progress(
            self.progress,
            _build_progress_event(
                ProgressEvent,
                step_id=f"wp-budget-ext-{ext.index}",
                tool="wp_loop_controller",
                label="Stegbudget utökad",
                phase="info",
                step_total=ext.new_max_calls,
                budget_extended_to=ext.new_max_calls,
                outcome=f"{ext.old_max_calls} → {ext.new_max_calls}{time_part} ({ext.label_sv})",
                workflow_phase=ext.phase,
                time_budget_s=time_budget_s,
            ),
        )

    def emit_breaker_stop(self, breaker_reason: str, detail: str | None = None) -> None:
        from ecom_ops.bot.progress_events import ProgressEvent, emit_progress
        from ecom_ops.wp_ops.tools.loops import _build_progress_event

        label = "Loop-skydd aktiverat" if breaker_reason == "anti_loop" else "Stagnationsskydd aktiverat"
        emit_progress(
            self.progress,
            _build_progress_event(
                ProgressEvent,
                step_id="wp-file-controller",
                tool="wp_loop_controller",
                label=label,
                phase="failed",
                outcome=detail or breaker_reason,
                error_class=breaker_reason,
                workflow_phase=(self.dynamic.phase if self.dynamic is not None else None),
            ),
        )

    def replan(self, next_step: str) -> bool:
        if self.replans >= self.max_replans:
            return False
        self.replans += 1
        self.status("running", f"Omtag {self.replans}/{self.max_replans}", next_step)
        return True

    def observe(self, tool: str, data: dict[str, Any], *, site: str | None, has_render: bool = False) -> None:
        if isinstance(site, str) and site.strip():
            self.site_id = site.strip()
        if data.get("ok") is not True:
            return
        plan = data.get("plan_id")
        if isinstance(plan, str) and REVIEW_PLAN_RE.fullmatch(plan):
            self.active_plan_id = plan
        if not self.require_page_preview or not site:
            return
        if not isinstance(plan, str) or not REVIEW_PLAN_RE.fullmatch(plan):
            return
        if tool == "wp_workspace_page_draft" and isinstance(data.get("page_draft"), dict):
            self.draft_plan = plan
            self.draft_site = site
            self.draft_work_sha = data.get("work_sha256")
            self.preview_verified = False
        elif tool == "wp_preview_page" and plan == self.draft_plan and site == self.draft_site:
            work_sha = data.get("work_sha256")
            self.preview_verified = (
                data.get("preview_kind") == "standalone_page"
                and has_render
                and not verification_failed(tool, data)
                and not (self.draft_work_sha and work_sha and work_sha != self.draft_work_sha)
            )

    @property
    def next_step(self) -> str:
        if self.draft_plan:
            return "Rendera en förhandsvisning av det sparade sidutkastet."
        if self.require_page_preview:
            return "Hämta underlag och spara ett sidutkast i en isolerad arbetsyta."
        site = self.site_id or self.draft_site or "sajten"
        dyn = self.dynamic
        if dyn is not None:
            if getattr(dyn, "non_retryable_blocker", None):
                plan = self.active_plan_id or (sorted(dyn.opened_plans)[-1] if dyn.opened_plans else None)
                target = f" för {plan}" if plan else ""
                return f"Kontrollera saknade serverkontroller{target} i dashboarden."
            guidance = self.mission_guidance_for(self.active_plan_id)
            if isinstance(guidance, dict) and not guidance.get("complete") and guidance.get("guidance_sv"):
                return str(guidance["guidance_sv"])
            unmet_mission = sorted(getattr(dyn, "unmet_mission_plans", set()) or ())
            if unmet_mission:
                return f"Slutför och verifiera kvarvarande uppdragskrav för {unmet_mission[-1]}."
            unverified = sorted(dyn.unverified_plans)
            if unverified:
                return f"Förhandsvisar och kör kontroller för {unverified[-1]}."
            plan = self.active_plan_id or (sorted(dyn.opened_plans)[-1] if dyn.opened_plans else None)
            if dyn.phase == "verification" and plan:
                return f"Slutför verifiering av {plan}."
            if dyn.phase == "authoring" and plan:
                return f"Förhandsvisar och kör kontroller för {plan}."
            if dyn.phase == "workspace_open" and plan:
                return f"Applicerar ändring i isolerad arbetsyta {plan}."
            return f"Inspekterar målobjekt och tema på {site}."
        return f"Inspekterar målobjekt och tema på {site}."

    def partial(
        self,
        reason: str | None = None,
        *,
        emit_status: bool = True,
        blocker_decision: dict[str, Any] | None = None,
    ) -> str:
        dyn = self.dynamic
        unmet_mission = sorted(getattr(dyn, "unmet_mission_plans", set()) or ()) if dyn is not None else []
        eff_blocker = dict(blocker_decision) if isinstance(blocker_decision, dict) else None
        if eff_blocker is None and dyn is not None and getattr(dyn, "non_retryable_blocker", None):
            eff_blocker = {"blocked": True, "reason_code": str(dyn.non_retryable_blocker)}
        if eff_blocker is None and self.active_plan_id and self.active_plan_id in self.planners:
            pl_blocker = getattr(self.planners[self.active_plan_id], "blocked_decision", None)
            if isinstance(pl_blocker, dict) and pl_blocker.get("blocked"):
                eff_blocker = dict(pl_blocker)
        is_blocked = bool(eff_blocker and eff_blocker.get("blocked"))
        if self.require_page_preview:
            evidence = (
                f"Sidutkastet är sparat i {self.draft_plan}, men förhandsvisningen är inte verifierad."
                if self.draft_plan else "Inget sparat sidutkast kunde verifieras."
            )
        elif unmet_mission:
            evidence = (
                f"Uppdraget i {unmet_mission[-1]} är tekniskt blockerat och kan inte verifieras som klart."
                if is_blocked
                else f"Uppdraget i {unmet_mission[-1]} är inte färdigverifierat ännu."
            )
        else:
            evidence = (
                "WordPress-uppgiften stoppades av en teknisk blockering."
                if is_blocked
                else "WordPress-uppgiften kunde inte verifieras som klar."
            )
        if emit_status:
            self.status("failed", "Uppgiften inte klar", f"Nästa: {self.next_step}")
        if is_blocked:
            reason_line = str((eff_blocker or {}).get("reason_sv") or "").strip()
            closing = reason_line or "⛔ Uppgiften är tekniskt blockerad tills felet eller servermiljön är åtgärdad."
            return (
                f"{evidence}{' ' + reason if reason else ''}\n"
                f"Nästa steg: {self.next_step}\n"
                f"{closing}"
            )
        return (
            f"{evidence}{' ' + reason if reason else ''}\n"
            f"Nästa steg: {self.next_step}\n"
            "⏸️ Arbetet pausades här — svara «fortsätt» så kör jag vidare, eller precisera vad du vill ändra."
        )


__all__ = [
    "BudgetExtension",
    "CallDecision",
    "DynamicLoopController",
    "LoopAdvice",
    "WpLoopController",
]
