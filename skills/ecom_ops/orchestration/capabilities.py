"""Trusted in-process capabilities. Only closed, aggregate results can enter a team."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ecom_ops.rbac import Permission


@dataclass(frozen=True)
class Context:
    base: Path
    actor: str
    site_id: str | None
    mode: str
    checkout: Path | None = None


@dataclass(frozen=True)
class Evidence:
    level: str
    summary: str


@dataclass(frozen=True)
class Capability:
    key: str
    label: str
    permissions: tuple[Permission, ...]
    read: Callable[[Context], Evidence]


def read_text(path: Path, limit: int) -> str:
    if path.is_symlink():
        raise ValueError("invalid_source")
    if not path.is_file():
        raise FileNotFoundError("missing_source")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("source_too_large")
    return raw.decode("utf-8")


def read_object(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("invalid_record") from None
    if not isinstance(value, dict):
        raise ValueError("invalid_record")
    return value


@contextmanager
def readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Open an existing ledger without running service initialization or migrations."""
    if any(Path(str(path) + suffix).is_symlink() for suffix in ("", "-wal", "-shm", "-journal")):
        raise ValueError("invalid_ledger")
    if not path.is_file():
        raise FileNotFoundError("missing_ledger")
    # A closed WAL database opened with mode=ro alone can create sidecars.
    # Do not use immutable on a live WAL. For a quiet file reject a racing
    # writer's snapshot rather than returning potentially inconsistent data.
    wal, shm, journal = (Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))

    def fingerprint():
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns

    before = fingerprint()
    quiet = not wal.exists() and not journal.exists()
    if not quiet and (not wal.is_file() or not shm.is_file() or journal.exists()):
        raise ValueError("ledger_busy")
    uri = path.absolute().as_uri() + "?mode=ro" + ("&immutable=1" if quiet else "")
    db = sqlite3.connect(uri, uri=True, timeout=1.5)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db
        if quiet and (before != fingerprint() or journal.exists() or wal.exists()):
            raise ValueError("ledger_changed")
    finally:
        db.close()
