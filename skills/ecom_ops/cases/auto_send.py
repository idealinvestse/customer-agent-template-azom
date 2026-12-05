"""Auto-send guardrails (Path B).

Rails only: eligibility + kill-switch + daily cap. Production default keeps
``auto_send_enabled: false``. Poll / ingest must not call this to send mail;
human ``approve_and_send`` remains the live path until an Oscar-flagged
experiment explicitly wires a sender.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ecom_ops.cases.suggest import CasesAiConfig, load_cases_ai_config

_log = logging.getLogger(__name__)

# Counter state that cannot be trusted counts as "cap reached" (fail-closed).
COUNTER_CORRUPT_SENTINEL = 10**9

# Reserved telemetry action — unused until an experiment wires a sender.
AUTO_SEND_TELEMETRY_ACTION = "case_auto_sent"


def explain_auto_send(
    *,
    category: str,
    confidence: float,
    order_id: str | None,
    escalated: bool,
    auto_sends_today: int = 0,
    config: CasesAiConfig | None = None,
) -> tuple[bool, str]:
    """Return (eligible, reason_code) for FU9 rails without sending mail.

    Reason codes: auto_send_disabled, kill_switch, escalated,
    never_suggest_category, category_not_allowed, low_confidence,
    missing_order_id, daily_cap, or eligible.
    """
    cfg = config or load_cases_ai_config()
    if not cfg.auto_send_enabled:
        return False, "auto_send_disabled"
    if cfg.kill_switch_active():
        return False, "kill_switch"
    if escalated:
        return False, "escalated"
    cat = (category or "").strip().lower()
    if cat in {c.lower() for c in cfg.never_suggest_categories}:
        return False, "never_suggest_category"
    if cat not in {c.lower() for c in cfg.auto_send_categories}:
        return False, "category_not_allowed"
    if confidence < cfg.auto_send_min_confidence:
        return False, "low_confidence"
    if not (order_id or "").strip():
        return False, "missing_order_id"
    if auto_sends_today >= cfg.max_auto_sends_per_day:
        return False, "daily_cap"
    return True, "eligible"


def should_auto_send(
    *,
    category: str,
    confidence: float,
    order_id: str | None,
    escalated: bool,
    auto_sends_today: int = 0,
    config: CasesAiConfig | None = None,
) -> bool:
    """Return True only when every auto-send rail passes.

    Deny-by-default: missing/disabled config, kill-switch, allowlist miss,
    low confidence, missing order_id, escalated cases, or daily cap.
    Does not send mail — callers must not treat True as permission to send
    unless an explicit Oscar experiment also enables the live sender path.

    P1.2: when an experiment is live (``auto_send_experiment_name`` set in
    config), callers should tag telemetry with that name so auto-send
    outcomes are attributable to a specific experiment.
    """
    eligible, _reason = explain_auto_send(
        category=category,
        confidence=confidence,
        order_id=order_id,
        escalated=escalated,
        auto_sends_today=auto_sends_today,
        config=config,
    )
    return eligible


def active_experiment_name(config: CasesAiConfig | None = None) -> str:
    """Return the current auto-send experiment name, or empty string (P1.2)."""
    cfg = config or load_cases_ai_config()
    if not cfg.auto_send_enabled or cfg.kill_switch_active():
        return ""
    return cfg.auto_send_experiment_name


class AutoSendDayCounter:
    """File-backed daily counter hook for ``max_auto_sends_per_day``.

    Not wired into poll/send. Future experiments can inject this (or another
    backend) when counting real auto-sends.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        if path is None:
            import os

            base = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
            path = base / "auto_send_day_count.json"
        self.path = Path(path)

    def _today(self) -> str:
        return date.today().isoformat()

    def _read(self) -> dict[str, Any] | None:
        """Return stored counter, fresh state when absent, or ``None`` when corrupt."""
        if not self.path.exists():
            return {"date": self._today(), "count": 0}
        try:
            with self.path.open(encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _log.warning("Auto-send day counter unreadable (%s); cap treated as reached", type(exc).__name__)
            return None
        if not isinstance(raw, dict):
            _log.warning("Auto-send day counter malformed; cap treated as reached")
            return None
        return raw

    def _write(self, payload: dict[str, Any]) -> None:
        from ecom_ops.model_router.store import atomic_write_text

        atomic_write_text(self.path, json.dumps(payload))

    @staticmethod
    def _parse_count(data: dict[str, Any]) -> int | None:
        raw = data.get("count")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None

    def count_today(self) -> int:
        """Today's count; corrupt/truncated state returns a sentinel above any cap."""
        data = self._read()
        if data is None:
            return COUNTER_CORRUPT_SENTINEL
        if str(data.get("date") or "") != self._today():
            return 0
        count = self._parse_count(data)
        if count is None:
            _log.warning("Auto-send day counter has invalid count; cap treated as reached")
            return COUNTER_CORRUPT_SENTINEL
        return count

    def cap_reached(self, max_per_day: int) -> bool:
        """True when the daily cap is reached or the counter state is untrusted."""
        return self.count_today() >= max_per_day

    def increment(self) -> int:
        today = self._today()
        count = self.count_today()
        if count >= COUNTER_CORRUPT_SENTINEL:
            # Never "heal" an untrusted counter by resetting it to 1.
            return count
        count += 1
        self._write(
            {
                "date": today,
                "count": count,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        return count
