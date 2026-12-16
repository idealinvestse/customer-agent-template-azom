"""Persistent SQLite WAL repair memory for autonomous WordPress/Woo self-healing.

Stores ONLY sanitized, zero-PII/zero-secret structural outcome tuples
(``site_id``, ``theme_arch``, ``failure_signature``, ``failure_family``,
``strategy_id``, ``outcome``, ``verified``) so agents can rank strategies that worked
across turns/missions and avoid strategies that repeatedly failed.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.mission_contract import sanitize_mission_text
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.self_healing import canonical_failure_family


def _clean_token(value: Any, *, max_len: int = 96, fallback: str = "") -> str:
    raw = redact_secret_text(str(value or "").strip())
    if raw and contains_real_pii(raw):
        return fallback
    cleaned = sanitize_mission_text(raw, max_len=max_len).strip()
    return cleaned or fallback


class RepairMemoryStore:
    """Thread/process-safe SQLite WAL store tracking WP/Woo repair episode outcomes."""

    def __init__(self, data_dir: Path | str) -> None:
        self.db_path = Path(data_dir).resolve() / "wp_repair_memory.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repair_episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    theme_arch TEXT NOT NULL,
                    failure_signature TEXT NOT NULL,
                    failure_family TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repair_family_strategy
                ON repair_episodes (failure_family, strategy_id, verified);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repair_sig_outcome
                ON repair_episodes (failure_signature, strategy_id);
                """
            )

    def record_episode(
        self,
        *,
        site_id: str,
        theme_arch: str = "",
        failure_signature: str,
        failure_family: str,
        strategy_id: str,
        outcome: str,
        verified: bool = False,
    ) -> int:
        """Persist one sanitized zero-PII repair outcome record."""
        clean_site = _clean_token(site_id, max_len=48, fallback="unknown")
        clean_arch = _clean_token(theme_arch, max_len=32, fallback="unknown")
        clean_sig = _clean_token(failure_signature, max_len=96, fallback="unknown")
        clean_fam = canonical_failure_family(failure_family)
        clean_strat = _clean_token(strategy_id, max_len=80, fallback="unknown")
        clean_out = _clean_token(outcome, max_len=32, fallback="failed")
        ts = wall_clock.now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO repair_episodes (
                    created_at, site_id, theme_arch, failure_signature,
                    failure_family, strategy_id, outcome, verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (clean_ts := ts, clean_site, clean_arch, clean_sig, clean_fam, clean_strat, clean_out, 1 if verified else 0),
            )
            _ = clean_ts
            return int(cur.lastrowid or 0)

    def rank_strategies(
        self,
        *,
        failure_family: str,
        candidates: Sequence[str],
        site_id: str = "",
        theme_arch: str = "",
    ) -> list[str]:
        """Rank candidate strategy IDs by prior verified success rate without starving untried options."""
        ordered = list(dict.fromkeys(_clean_token(c, max_len=80) for c in candidates if str(c or "").strip()))
        if not ordered:
            return []
        clean_fam = canonical_failure_family(failure_family)
        clean_site = _clean_token(site_id, max_len=48, fallback="")
        clean_arch = _clean_token(theme_arch, max_len=32, fallback="")
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT strategy_id, site_id, theme_arch, verified
                    FROM repair_episodes
                    WHERE failure_family = ? AND outcome != 'aborted'
                    """,
                    (clean_fam,),
                ).fetchall()
        except sqlite3.Error:
            return ordered

        wins_map: dict[str, int] = {c: 0 for c in ordered}
        losses_map: dict[str, int] = {c: 0 for c in ordered}
        for row in rows:
            strat = str(row["strategy_id"] or "")
            if strat not in wins_map:
                continue
            weight = 1
            if clean_site and str(row["site_id"] or "") == clean_site:
                weight += 1
            if clean_arch and str(row["theme_arch"] or "") == clean_arch:
                weight += 1
            if int(row["verified"] or 0) == 1:
                wins_map[strat] += weight
            else:
                losses_map[strat] += weight
        idx_map = {strat: idx for idx, strat in enumerate(ordered)}

        def _laplace_rate(strat: str) -> float:
            w = wins_map[strat]
            losses = losses_map[strat]
            return round((w + 1.0) / (w + losses + 2.0), 9)

        return sorted(
            ordered,
            key=lambda s: (-_laplace_rate(s), -wins_map[s], idx_map[s]),
        )

    def failed_strategies(
        self,
        *,
        failure_signature: str = "",
        failure_family: str = "",
        min_failures: int = 2,
    ) -> list[str]:
        """Return strategies that failed ``>= min_failures`` times without a verified win."""
        clean_sig = _clean_token(failure_signature, max_len=96, fallback="")
        clean_fam = canonical_failure_family(failure_family) if str(failure_family or "").strip() else ""
        if not clean_sig and not clean_fam:
            return []
        try:
            with self._connect() as conn:
                if clean_sig:
                    rows = conn.execute(
                        """
                        SELECT strategy_id,
                               SUM(CASE WHEN verified = 1 THEN 1 ELSE 0 END) AS wins,
                               SUM(CASE WHEN verified = 0 THEN 1 ELSE 0 END) AS losses
                        FROM repair_episodes
                        WHERE failure_signature = ? AND outcome != 'aborted'
                        GROUP BY strategy_id
                        """,
                        (clean_sig,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT strategy_id,
                               SUM(CASE WHEN verified = 1 THEN 1 ELSE 0 END) AS wins,
                               SUM(CASE WHEN verified = 0 THEN 1 ELSE 0 END) AS losses
                        FROM repair_episodes
                        WHERE failure_family = ? AND outcome != 'aborted'
                        GROUP BY strategy_id
                        """,
                        (clean_fam,),
                    ).fetchall()
        except sqlite3.Error:
            return []

        return [
            str(r["strategy_id"])
            for r in rows
            if int(r["wins"] or 0) == 0 and int(r["losses"] or 0) >= max(1, int(min_failures))
        ]

    def suggest_next_strategy(
        self,
        *,
        failure_signature: str,
        failure_family: str,
        candidates: Sequence[str],
        avoid: Sequence[str] = (),
        site_id: str = "",
        theme_arch: str = "",
    ) -> str | None:
        """Pick the highest-ranked candidate not blocked by prior repeated failures."""
        ranked = self.rank_strategies(
            failure_family=failure_family,
            candidates=candidates,
            site_id=site_id,
            theme_arch=theme_arch,
        )
        blocked = set(avoid) | set(
            self.failed_strategies(failure_signature=failure_signature, failure_family=failure_family)
        )
        for cand in ranked:
            if cand not in blocked:
                return cand
        return ranked[0] if ranked else None
