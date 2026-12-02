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
    preview_verified: bool = False
    attempted_mutations: set[tuple[str, str | None, str]] = field(default_factory=set)
    dynamic: DynamicLoopController | None = None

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

        emit_progress(self.progress, ProgressEvent(
            step_id="wp-file-controller",
            tool="wp_loop_controller",
            label=label,
            phase=phase,
            outcome=next_step,
        ))

    def emit_budget_extension(self, ext: BudgetExtension) -> None:
        from ecom_ops.bot.progress_events import ProgressEvent, emit_progress
        from ecom_ops.wp_ops.tools.loops import _build_progress_event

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
                outcome=f"{ext.old_max_calls} → {ext.new_max_calls} ({ext.label_sv})",
            ),
        )

    def emit_breaker_stop(self, breaker_reason: str, detail: str | None = None) -> None:
        from ecom_ops.bot.progress_events import ProgressEvent, emit_progress

        label = "Loop-skydd aktiverat" if breaker_reason == "anti_loop" else "Stagnationsskydd aktiverat"
        emit_progress(
            self.progress,
            ProgressEvent(
                step_id="wp-file-controller",
                tool="wp_loop_controller",
                label=label,
                phase="failed",
                outcome=detail or breaker_reason,
                error_class=breaker_reason,
            ),
        )

    def replan(self, next_step: str) -> bool:
        if self.replans >= self.max_replans:
            return False
        self.replans += 1
        self.status("running", f"Omtag {self.replans}/{self.max_replans}", next_step)
        return True

    def observe(self, tool: str, data: dict[str, Any], *, site: str | None, has_render: bool = False) -> None:
        if not self.require_page_preview or not site or data.get("ok") is not True:
            return
        plan = data.get("plan_id")
        if not isinstance(plan, str) or not REVIEW_PLAN_RE.fullmatch(plan):
            return
        if tool == "wp_workspace_page_draft" and isinstance(data.get("page_draft"), dict):
            self.draft_plan = plan
            self.draft_site = site
            self.preview_verified = False
        elif tool == "wp_preview_page" and plan == self.draft_plan and site == self.draft_site:
            self.preview_verified = self.preview_verified or (
                data.get("preview_kind") == "standalone_page" and has_render
            )

    @property
    def next_step(self) -> str:
        if self.draft_plan:
            return "Rendera en förhandsvisning av det sparade sidutkastet."
        if self.require_page_preview:
            return "Hämta underlag och spara ett sidutkast i en isolerad arbetsyta."
        return "Välj nästa konkreta, behörighetskontrollerade WordPress-steg."

    def partial(self, reason: str | None = None, *, emit_status: bool = True) -> str:
        if self.require_page_preview:
            evidence = (
                f"Sidutkastet är sparat i {self.draft_plan}, men förhandsvisningen är inte verifierad."
                if self.draft_plan else "Inget sparat sidutkast kunde verifieras."
            )
        else:
            evidence = "WordPress-uppgiften kunde inte verifieras som klar."
        if emit_status:
            self.status("failed", "Uppgiften inte klar", f"Nästa: {self.next_step}")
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
