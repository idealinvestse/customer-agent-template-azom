"""Coordinated maintenance mode lock helpers (restore / backup / poll / retention)."""

from __future__ import annotations

import os
from pathlib import Path

MAINTENANCE_LOCK_NAME = ".maintenance.lock"


def maintenance_lock_path(data_dir: Path | None = None) -> Path:
    """Path to the runtime maintenance lock file inside ``AZOM_DATA_DIR``."""
    base = Path(data_dir) if data_dir is not None else Path(
        os.environ.get("AZOM_DATA_DIR", ".azom-data")
    )
    return base / MAINTENANCE_LOCK_NAME


def is_maintenance_active(data_dir: Path | None = None) -> bool:
    """True when ``restore-azom-data.sh`` or an operator activated maintenance mode."""
    return maintenance_lock_path(data_dir).exists()


def maintenance_reason(data_dir: Path | None = None) -> str:
    """Return a brief sanitized reason from ``.maintenance.lock`` if readable."""
    lock = maintenance_lock_path(data_dir)
    if not lock.exists():
        return ""
    try:
        text = lock.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "maintenance active"
    return (text.splitlines()[0] if text else "maintenance active")[:200]


__all__ = [
    "MAINTENANCE_LOCK_NAME",
    "is_maintenance_active",
    "maintenance_lock_path",
    "maintenance_reason",
]
