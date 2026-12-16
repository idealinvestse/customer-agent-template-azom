"""Isolated localization LLM budget tracker (zero impact on live support's $100 OpenRouter cap).

Mirrors ``skills/ecom_ops/research/budget.py``:
- All i18n telemetry events log ``cost_usd=0.0`` so ``Telemetry.sum_cost_usd()``
  and ``budget_status()`` / ``send_budget_alarm()`` for live support are untouched.
- Spend is tracked via ``meta.estimated_i18n_usd`` and ``meta.i18n_job_id`` against
  ``per_job_usd_cap``, ``monthly_usd_cap``, and ``max_calls_per_job`` from
  ``config/i18n/localization.yaml``.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.i18n.config import LocalizationConfig, load_localization_config
from ecom_ops.telemetry import Telemetry, default_telemetry

_I18N_ACTIONS = frozenset({"llm_i18n_translate", "llm_i18n_critic", "llm_i18n_vision"})
_LOCK = threading.RLock()


def _read_events_since(telemetry: Telemetry, since_iso: str) -> list[dict[str, Any]]:
    path = telemetry.path
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with _LOCK:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    if str(ev.get("action") or "") not in _I18N_ACTIONS:
                        continue
                    ts = str(ev.get("created_at") or "")
                    if ts and ts < since_iso:
                        continue
                    out.append(ev)
    except OSError:
        return []
    return out


class I18nBudgetTracker:
    """Budget guard and isolated telemetry recorder for localization jobs."""

    def __init__(
        self,
        *,
        telemetry: Telemetry | None = None,
        config: LocalizationConfig | None = None,
    ) -> None:
        self.telemetry = telemetry or default_telemetry
        self.config = config or load_localization_config()

    def record_call(
        self,
        *,
        action: str,
        site: str,
        job_id: str,
        estimated_usd: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model: str = "",
        route_id: str = "",
        profile_id: str = "",
        cost_kind: str = "estimated_i18n",
        actor: str | None = None,
    ) -> None:
        """Record an i18n LLM call with ``cost_usd=0.0`` so live OpenRouter cap is untouched."""
        act = action if action in _I18N_ACTIONS else "llm_i18n_translate"
        total_tokens = max(0, int(prompt_tokens) + int(completion_tokens))
        self.telemetry.record(
            action=act,
            site=site,
            units=float(total_tokens or 1),
            unit_type="tokens" if total_tokens else "api_calls",
            cost_usd=0.0,
            actor=actor,
            meta={
                "i18n_job_id": job_id,
                "estimated_i18n_usd": round(max(0.0, float(estimated_usd)), 6),
                "cost_kind": cost_kind,
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "total_tokens": total_tokens,
                "model": model,
                "route_id": route_id,
                "profile_id": profile_id,
            },
        )

    def status(
        self,
        *,
        job_id: str | None = None,
        job_cap_usd: float | None = None,
    ) -> dict[str, Any]:
        from ecom_ops.budget_ledger import BudgetLedger

        now = wall_clock.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        events = _read_events_since(self.telemetry, month_start)

        monthly_usd = 0.0
        monthly_calls = 0
        job_usd = 0.0
        job_calls = 0

        for ev in events:
            meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
            if str(meta.get("cost_kind") or "") == "mock":
                continue
            try:
                usd = float(meta.get("estimated_i18n_usd") or 0.0)
            except (TypeError, ValueError):
                usd = 0.0
            monthly_usd += max(0.0, usd)
            monthly_calls += 1
            if job_id and str(meta.get("i18n_job_id") or "") == job_id:
                job_usd += max(0.0, usd)
                job_calls += 1

        archived = BudgetLedger.for_telemetry_path(self.telemetry.path).i18n_totals(
            month_prefix=now.strftime("%Y-%m"),
            job_id=job_id,
        )
        monthly_usd += float(archived["monthly_usd"])
        monthly_calls += int(archived["monthly_calls"])
        job_usd += float(archived["job_usd"])
        job_calls += int(archived["job_calls"])

        eff_job_cap = (
            float(job_cap_usd)
            if job_cap_usd is not None
            else float(self.config.budgets.per_job_usd_cap)
        )
        monthly_cap = float(self.config.budgets.monthly_usd_cap)
        max_calls = int(self.config.budgets.max_calls_per_job)
        warn_ratio = float(self.config.budgets.warn_ratio)

        m_ratio = (monthly_usd / monthly_cap) if monthly_cap > 0 else 1.0
        j_ratio = (job_usd / eff_job_cap) if (job_id and eff_job_cap > 0) else 0.0
        c_ratio = (job_calls / max_calls) if (job_id and max_calls > 0) else 0.0
        used_ratio = max(m_ratio, j_ratio, c_ratio)

        at_cap = (
            monthly_usd >= monthly_cap
            or (bool(job_id) and job_usd >= eff_job_cap)
            or (bool(job_id) and job_calls >= max_calls)
        )
        near_cap = used_ratio >= warn_ratio

        if monthly_usd >= monthly_cap:
            reason = "i18n_monthly_usd_cap"
            message = f"i18n monthly cap reached (${monthly_usd:.2f}/${monthly_cap:g})"
        elif job_id and job_usd >= eff_job_cap:
            reason = "i18n_job_usd_cap"
            message = f"i18n job cap reached (${job_usd:.2f}/${eff_job_cap:g})"
        elif job_id and job_calls >= max_calls:
            reason = "i18n_job_call_cap"
            message = f"i18n job call cap reached ({job_calls}/{max_calls})"
        else:
            reason = "eligible"
            message = "i18n budget OK"

        return {
            "allowed": not at_cap,
            "reason": reason,
            "message": message,
            "monthly_usd": round(monthly_usd, 6),
            "monthly_usd_cap": monthly_cap,
            "monthly_calls": monthly_calls,
            "job_id": job_id,
            "job_usd": round(job_usd, 6),
            "job_usd_cap": eff_job_cap,
            "job_calls": job_calls,
            "max_calls_per_job": max_calls,
            "used_ratio": round(used_ratio, 4),
            "near_cap": near_cap,
            "at_cap": at_cap,
        }

    def can_spend(
        self,
        *,
        job_id: str | None = None,
        job_cap_usd: float | None = None,
    ) -> tuple[bool, str]:
        st = self.status(job_id=job_id, job_cap_usd=job_cap_usd)
        return bool(st["allowed"]), str(st["reason"])
