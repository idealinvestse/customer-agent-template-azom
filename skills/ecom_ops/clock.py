"""Single patchable wall-clock seam (BH-14).

Production code that needs "now" calls :func:`now` (or accepts a ``clock=`` kwarg that defaults
to it). Tests freeze time by patching ``ecom_ops.clock.now`` once instead of chasing call sites.
This module is the only place allowed to call ``datetime.now``.
"""

from __future__ import annotations

from datetime import UTC, datetime


def now() -> datetime:
    """Return the current timezone-aware UTC time."""
    return datetime.now(UTC)


def now_iso() -> str:
    """Return :func:`now` as an ISO-8601 string (looked up at call time so patches apply)."""
    return now().isoformat()


__all__ = ["now", "now_iso"]
