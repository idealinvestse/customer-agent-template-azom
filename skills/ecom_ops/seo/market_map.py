"""Persistent cross-site entity/SKU/slug mapping and reciprocal hreflang registry.

Stores durable SQLite WAL mappings at ``AZOM_DATA_DIR/market_sync.sqlite3``
(``0o600`` best-effort, ``busy_timeout=5000``) for NO -> DK (and SE) launch,
Day-2 incremental sync without clobbering DK-owned overrides, deterministic
internal link rewriting, and reciprocal ``hreflang`` generation.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from ecom_ops.seo.models import canonical_sha256, utc_now_iso
from ecom_ops.wp_ops.config import data_dir_path

_DB_NAME = "market_sync.sqlite3"
_LOCK = threading.Lock()

VALID_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "product",
        "variation",
        "product_cat",
        "product_tag",
        "attribute",
        "attribute_term",
        "page",
        "post",
        "media",
    }
)
VALID_SYNC_STATUSES: frozenset[str] = frozenset(
    {"cloned", "mapped", "translated", "verified", "drifted", "unlinked"}
)

_SHORT_TO_BCP47: dict[str, str] = {
    "no": "nb-NO",
    "nb": "nb-NO",
    "nb-no": "nb-NO",
    "dk": "da-DK",
    "da": "da-DK",
    "da-dk": "da-DK",
    "se": "sv-SE",
    "sv": "sv-SE",
    "sv-se": "sv-SE",
}
_BCP47_TO_SHORT: dict[str, str] = {
    "nb-no": "no",
    "nb": "no",
    "no": "no",
    "da-dk": "dk",
    "da": "dk",
    "dk": "dk",
    "sv-se": "se",
    "sv": "se",
    "se": "se",
}

_STATIC_PASSTHROUGH_PREFIXES = (
    "/wp-content/uploads/",
    "/wp-content/themes/",
    "/wp-content/plugins/",
    "/wp-includes/",
)


def _chmod_sqlite_files(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            if candidate.exists():
                os.chmod(candidate, 0o600)
        except OSError:
            pass


def _norm_site(site_id: str) -> str:
    clean = str(site_id or "").strip().lower()
    if not clean:
        raise ValueError("site_id must not be empty")
    return clean


def _norm_entity_type(source_type: str) -> str:
    clean = str(source_type or "").strip().lower()
    if clean not in VALID_ENTITY_TYPES:
        raise ValueError(
            f"Invalid source_type {source_type!r}. Allowed: {sorted(VALID_ENTITY_TYPES)}"
        )
    return clean


def _norm_status(status: str) -> str:
    clean = str(status or "").strip().lower()
    if clean not in VALID_SYNC_STATUSES:
        raise ValueError(
            f"Invalid status {status!r}. Allowed: {sorted(VALID_SYNC_STATUSES)}"
        )
    return clean


def _norm_locks(fields: Iterable[str] | None) -> list[str]:
    if not fields:
        return []
    return sorted({str(f).strip() for f in fields if str(f or "").strip()})


def _norm_host(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if "://" in text:
        text = (urlparse(text).hostname or "").strip().lower()
    text = text.split("/", 1)[0].split(":", 1)[0].rstrip(".")
    return text.removeprefix("www.")


def _norm_path(raw_url_or_path: str) -> str:
    raw = str(raw_url_or_path or "").strip()
    if not raw:
        return ""
    path = urlparse(raw).path if "://" in raw else raw
    clean = "/" + path.lstrip("/")
    return clean.rstrip("/") or "/"


def _compute_source_sha(entity: dict[str, Any]) -> str:
    explicit = str(entity.get("source_sha256") or "").strip()
    if explicit:
        return explicit
    fields = entity.get("fields")
    if isinstance(fields, dict) and fields:
        return canonical_sha256(fields)
    fallback = {
        k: entity.get(k)
        for k in ("sku", "source_slug", "source_url", "title", "name", "description", "short_description")
        if k in entity
    }
    return canonical_sha256(fallback)


class MarketSyncMap:
    """SQLite WAL cross-site SKU/slug/entity map and reciprocal hreflang store."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.db_path = self.data_dir / _DB_NAME
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with _LOCK:
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS entity_map (
                        source_site_id TEXT NOT NULL,
                        source_type TEXT NOT NULL,
                        source_id TEXT NOT NULL,
                        target_site_id TEXT NOT NULL,
                        sku TEXT NOT NULL DEFAULT '',
                        source_slug TEXT NOT NULL DEFAULT '',
                        source_url TEXT NOT NULL DEFAULT '',
                        target_id TEXT NOT NULL,
                        target_slug TEXT NOT NULL DEFAULT '',
                        target_url TEXT NOT NULL DEFAULT '',
                        source_sha256 TEXT NOT NULL DEFAULT '',
                        target_sha256 TEXT NOT NULL DEFAULT '',
                        field_locks_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'mapped',
                        last_synced_at TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (source_site_id, source_type, source_id, target_site_id),
                        UNIQUE (target_site_id, source_type, target_id)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_entity_map_source_sku "
                    "ON entity_map (source_site_id, sku)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_entity_map_target_sku "
                    "ON entity_map (target_site_id, sku)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_entity_map_target_type "
                    "ON entity_map (target_site_id, source_type, status)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS hreflang_groups (
                        group_key TEXT PRIMARY KEY,
                        markets_json TEXT NOT NULL,
                        x_default TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )
                    """
                )
            _chmod_sqlite_files(self.db_path)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            locks_raw = json.loads(row["field_locks_json"] or "[]")
            locks = _norm_locks(locks_raw if isinstance(locks_raw, list) else [])
        except json.JSONDecodeError:
            locks = []
        return {
            "source_site_id": row["source_site_id"],
            "source_type": row["source_type"],
            "source_id": row["source_id"],
            "target_site_id": row["target_site_id"],
            "sku": row["sku"],
            "source_slug": row["source_slug"],
            "source_url": row["source_url"],
            "target_id": row["target_id"],
            "target_slug": row["target_slug"],
            "target_url": row["target_url"],
            "source_sha256": row["source_sha256"],
            "target_sha256": row["target_sha256"],
            "field_locks": locks,
            "field_locks_json": json.dumps(locks, ensure_ascii=False),
            "status": row["status"],
            "last_synced_at": row["last_synced_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # --- Entity mapping CRUD --------------------------------------------- #

    def upsert_mapping(
        self,
        *,
        source_site_id: str,
        source_type: str,
        source_id: str | int,
        target_site_id: str,
        target_id: str | int,
        sku: str = "",
        source_slug: str = "",
        source_url: str = "",
        target_slug: str = "",
        target_url: str = "",
        source_sha256: str = "",
        target_sha256: str = "",
        field_locks: Iterable[str] | None = None,
        status: str = "mapped",
        last_synced_at: str | None = None,
    ) -> dict[str, Any]:
        src_site = _norm_site(source_site_id)
        tgt_site = _norm_site(target_site_id)
        etype = _norm_entity_type(source_type)
        src_id = str(source_id).strip()
        tgt_id = str(target_id).strip()
        if not src_id or not tgt_id:
            raise ValueError("source_id and target_id must not be empty")
        clean_status = _norm_status(status)
        now = utc_now_iso()
        synced_at = str(last_synced_at or now)

        with _LOCK:
            with contextlib.closing(self._connect()) as conn, conn:
                existing = conn.execute(
                    """
                    SELECT created_at, field_locks_json
                    FROM entity_map
                    WHERE source_site_id = ? AND source_type = ? AND source_id = ? AND target_site_id = ?
                    """,
                    (src_site, etype, src_id, tgt_site),
                ).fetchone()
                created_at = str(existing["created_at"]) if existing is not None else now
                if field_locks is None and existing is not None:
                    locks_json = str(existing["field_locks_json"] or "[]")
                else:
                    locks_json = json.dumps(_norm_locks(field_locks), ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO entity_map (
                        source_site_id, source_type, source_id, target_site_id,
                        sku, source_slug, source_url, target_id, target_slug, target_url,
                        source_sha256, target_sha256, field_locks_json, status,
                        last_synced_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_site_id, source_type, source_id, target_site_id) DO UPDATE SET
                        sku = excluded.sku,
                        source_slug = excluded.source_slug,
                        source_url = excluded.source_url,
                        target_id = excluded.target_id,
                        target_slug = excluded.target_slug,
                        target_url = excluded.target_url,
                        source_sha256 = excluded.source_sha256,
                        target_sha256 = excluded.target_sha256,
                        field_locks_json = excluded.field_locks_json,
                        status = excluded.status,
                        last_synced_at = excluded.last_synced_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        src_site,
                        etype,
                        src_id,
                        tgt_site,
                        str(sku or "").strip(),
                        str(source_slug or "").strip(),
                        str(source_url or "").strip(),
                        tgt_id,
                        str(target_slug or "").strip(),
                        str(target_url or "").strip(),
                        str(source_sha256 or "").strip(),
                        str(target_sha256 or "").strip(),
                        locks_json,
                        clean_status,
                        synced_at,
                        created_at,
                        now,
                    ),
                )
            _chmod_sqlite_files(self.db_path)

        row = self.get_by_source(src_site, etype, src_id, tgt_site)
        assert row is not None
        return row

    def seed_from_clone(
        self,
        *,
        source_site_id: str,
        target_site_id: str,
        entities: Iterable[dict[str, Any]],
        target_base_url: str = "",
        default_field_locks: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Seed 1:1 mappings after cloning ``source_site_id`` DB to ``target_site_id``."""
        src_site = _norm_site(source_site_id)
        tgt_site = _norm_site(target_site_id)
        base = str(target_base_url or "").strip().rstrip("/")
        locks = _norm_locks(default_field_locks)
        seeded_rows: list[dict[str, Any]] = []

        for raw in entities:
            if not isinstance(raw, dict):
                continue
            etype = _norm_entity_type(str(raw.get("source_type") or raw.get("object_type") or ""))
            src_id = str(raw.get("source_id") if raw.get("source_id") is not None else (raw.get("id") or "")).strip()
            if not src_id:
                continue
            src_slug = str(raw.get("source_slug") or raw.get("slug") or "").strip()
            src_url = str(raw.get("source_url") or raw.get("url") or raw.get("permalink") or "").strip()
            tgt_url = str(raw.get("target_url") or "").strip()
            if not tgt_url and base and src_url:
                parsed = urlparse(src_url)
                tgt_url = f"{base}{parsed.path or '/'}"
            row = self.upsert_mapping(
                source_site_id=src_site,
                source_type=etype,
                source_id=src_id,
                target_site_id=tgt_site,
                target_id=str(raw.get("target_id") or src_id),
                sku=str(raw.get("sku") or "").strip(),
                source_slug=src_slug,
                source_url=src_url,
                target_slug=str(raw.get("target_slug") or src_slug),
                target_url=tgt_url,
                source_sha256=_compute_source_sha(raw),
                target_sha256=str(raw.get("target_sha256") or "").strip(),
                field_locks=raw.get("field_locks") if raw.get("field_locks") is not None else locks,
                status="cloned",
            )
            seeded_rows.append(row)

        return {
            "ok": True,
            "source_site_id": src_site,
            "target_site_id": tgt_site,
            "seeded_count": len(seeded_rows),
            "rows": seeded_rows,
        }

    def get_by_source(
        self,
        source_site_id: str,
        source_type: str,
        source_id: str | int,
        target_site_id: str,
    ) -> dict[str, Any] | None:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM entity_map
                WHERE source_site_id = ? AND source_type = ? AND source_id = ? AND target_site_id = ?
                """,
                (
                    _norm_site(source_site_id),
                    _norm_entity_type(source_type),
                    str(source_id).strip(),
                    _norm_site(target_site_id),
                ),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_by_sku(
        self,
        sku: str,
        *,
        source_site_id: str | None = None,
        target_site_id: str | None = None,
    ) -> dict[str, Any] | None:
        clean_sku = str(sku or "").strip()
        if not clean_sku:
            return None
        clauses = ["sku = ?"]
        args: list[Any] = [clean_sku]
        if source_site_id:
            clauses.append("source_site_id = ?")
            args.append(_norm_site(source_site_id))
        if target_site_id:
            clauses.append("target_site_id = ?")
            args.append(_norm_site(target_site_id))
        where = " AND ".join(clauses)
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT * FROM entity_map WHERE {where} ORDER BY updated_at DESC LIMIT 1",
                args,
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def list_mappings(
        self,
        *,
        source_site_id: str | None = None,
        target_site_id: str | None = None,
        source_type: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if source_site_id:
            clauses.append("source_site_id = ?")
            args.append(_norm_site(source_site_id))
        if target_site_id:
            clauses.append("target_site_id = ?")
            args.append(_norm_site(target_site_id))
        if source_type:
            clauses.append("source_type = ?")
            args.append(_norm_entity_type(source_type))
        if status:
            clauses.append("status = ?")
            args.append(_norm_status(status))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM entity_map {where} ORDER BY source_type ASC, source_id ASC",
                args,
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def lock_fields(
        self,
        source_site_id: str,
        source_type: str,
        source_id: str | int,
        target_site_id: str,
        fields: Iterable[str],
        *,
        replace: bool = False,
    ) -> list[str]:
        existing = self.get_by_source(source_site_id, source_type, source_id, target_site_id)
        if existing is None:
            raise KeyError(
                f"Mapping not found: {source_site_id}/{source_type}/{source_id} -> {target_site_id}"
            )
        merged = _norm_locks(fields) if replace else _norm_locks([*existing["field_locks"], *fields])
        now = utc_now_iso()
        with _LOCK:
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    """
                    UPDATE entity_map
                    SET field_locks_json = ?, updated_at = ?
                    WHERE source_site_id = ? AND source_type = ? AND source_id = ? AND target_site_id = ?
                    """,
                    (
                        json.dumps(merged, ensure_ascii=False),
                        now,
                        existing["source_site_id"],
                        existing["source_type"],
                        existing["source_id"],
                        existing["target_site_id"],
                    ),
                )
            _chmod_sqlite_files(self.db_path)
        return merged

    def record_translation(
        self,
        source_site_id: str,
        source_type: str,
        source_id: str | int,
        target_site_id: str,
        *,
        target_slug: str | None = None,
        target_url: str | None = None,
        target_sha256: str = "",
        source_sha256: str | None = None,
        status: str = "translated",
        lock_fields: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        existing = self.get_by_source(source_site_id, source_type, source_id, target_site_id)
        if existing is None:
            raise KeyError(
                f"Mapping not found: {source_site_id}/{source_type}/{source_id} -> {target_site_id}"
            )
        merged_locks = (
            _norm_locks([*existing["field_locks"], *lock_fields])
            if lock_fields is not None
            else existing["field_locks"]
        )
        return self.upsert_mapping(
            source_site_id=existing["source_site_id"],
            source_type=existing["source_type"],
            source_id=existing["source_id"],
            target_site_id=existing["target_site_id"],
            target_id=existing["target_id"],
            sku=existing["sku"],
            source_slug=existing["source_slug"],
            source_url=existing["source_url"],
            target_slug=existing["target_slug"] if target_slug is None else str(target_slug).strip(),
            target_url=existing["target_url"] if target_url is None else str(target_url).strip(),
            source_sha256=(
                existing["source_sha256"] if source_sha256 is None else str(source_sha256).strip()
            ),
            target_sha256=str(target_sha256 or existing["target_sha256"]).strip(),
            field_locks=merged_locks,
            status=status,
        )

    # --- Day-2 incremental diff ------------------------------------------ #

    def diff_source_changes(
        self,
        source_site_id: str,
        target_site_id: str,
        current_entities: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compare live source entities against stored mappings, honoring ``field_locks``."""
        src_site = _norm_site(source_site_id)
        tgt_site = _norm_site(target_site_id)
        stored_rows = self.list_mappings(source_site_id=src_site, target_site_id=tgt_site)
        by_key = {(r["source_type"], r["source_id"]): r for r in stored_rows}
        seen_keys: set[tuple[str, str]] = set()

        new_items: list[dict[str, Any]] = []
        changed_items: list[dict[str, Any]] = []
        unchanged_items: list[dict[str, Any]] = []

        for raw in current_entities:
            if not isinstance(raw, dict):
                continue
            etype = _norm_entity_type(str(raw.get("source_type") or raw.get("object_type") or ""))
            src_id = str(raw.get("source_id") if raw.get("source_id") is not None else (raw.get("id") or "")).strip()
            if not src_id:
                continue
            key = (etype, src_id)
            seen_keys.add(key)
            cur_sha = _compute_source_sha(raw)
            cur_fields = raw.get("fields") if isinstance(raw.get("fields"), dict) else {}
            existing = by_key.get(key)

            if existing is None:
                new_items.append(
                    {
                        "source_type": etype,
                        "source_id": src_id,
                        "sku": str(raw.get("sku") or "").strip(),
                        "source_slug": str(raw.get("source_slug") or raw.get("slug") or "").strip(),
                        "source_url": str(raw.get("source_url") or raw.get("url") or "").strip(),
                        "source_sha256": cur_sha,
                        "syncable_fields": dict(cur_fields),
                    }
                )
                continue

            if existing["source_sha256"] == cur_sha:
                unchanged_items.append(
                    {
                        "source_type": etype,
                        "source_id": src_id,
                        "target_id": existing["target_id"],
                        "source_sha256": cur_sha,
                    }
                )
                continue

            locked = set(existing["field_locks"])
            syncable = {k: v for k, v in cur_fields.items() if k not in locked}
            skipped = sorted(k for k in cur_fields if k in locked)
            changed_items.append(
                {
                    "source_type": etype,
                    "source_id": src_id,
                    "target_id": existing["target_id"],
                    "sku": str(raw.get("sku") or existing["sku"]).strip(),
                    "previous_source_sha256": existing["source_sha256"],
                    "source_sha256": cur_sha,
                    "locked_fields": existing["field_locks"],
                    "skipped_locked_fields": skipped,
                    "syncable_fields": syncable,
                }
            )

        missing_in_source = [
            {
                "source_type": r["source_type"],
                "source_id": r["source_id"],
                "target_id": r["target_id"],
                "sku": r["sku"],
                "target_slug": r["target_slug"],
            }
            for k, r in by_key.items()
            if k not in seen_keys
        ]
        return {
            "source_site_id": src_site,
            "target_site_id": tgt_site,
            "new": new_items,
            "changed": changed_items,
            "unchanged": unchanged_items,
            "missing_in_source": missing_in_source,
            "summary": {
                "new_count": len(new_items),
                "changed_count": len(changed_items),
                "unchanged_count": len(unchanged_items),
                "missing_count": len(missing_in_source),
            },
        }

    # --- Reciprocal hreflang registry ------------------------------------ #

    def upsert_hreflang_group(
        self,
        group_key: str,
        markets: dict[str, str],
        *,
        x_default: str = "",
    ) -> dict[str, Any]:
        clean_key = str(group_key or "").strip().lower()
        if not clean_key:
            raise ValueError("group_key must not be empty")
        if not isinstance(markets, dict) or not markets:
            raise ValueError("markets must be a non-empty dict of market/lang -> url")

        norm_markets: dict[str, str] = {}
        for raw_code, raw_url in markets.items():
            code_low = str(raw_code or "").strip().lower()
            bcp47 = _SHORT_TO_BCP47.get(code_low)
            if not bcp47:
                raise ValueError(f"Unsupported hreflang market/code: {raw_code!r}")
            url = str(raw_url or "").strip()
            if not url.startswith(("https://", "http://")):
                raise ValueError(f"Invalid hreflang URL for {raw_code!r}: {raw_url!r}")
            norm_markets[bcp47] = url

        clean_xdef = str(x_default or "").strip()
        if clean_xdef and not clean_xdef.startswith(("https://", "http://")):
            raise ValueError(f"Invalid x_default URL: {x_default!r}")
        now = utc_now_iso()

        with _LOCK:
            with contextlib.closing(self._connect()) as conn, conn:
                existing = conn.execute(
                    "SELECT markets_json, x_default FROM hreflang_groups WHERE group_key = ?",
                    (clean_key,),
                ).fetchone()
                merged = {}
                if existing is not None:
                    try:
                        prev = json.loads(existing["markets_json"] or "{}")
                        if isinstance(prev, dict):
                            merged.update(prev)
                    except json.JSONDecodeError:
                        pass
                merged.update(norm_markets)
                final_xdef = clean_xdef or (str(existing["x_default"]) if existing is not None else "")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO hreflang_groups (group_key, markets_json, x_default, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        clean_key,
                        json.dumps(merged, ensure_ascii=False, sort_keys=True),
                        final_xdef,
                        now,
                    ),
                )
            _chmod_sqlite_files(self.db_path)

        return {
            "group_key": clean_key,
            "markets": merged,
            "x_default": final_xdef,
            "updated_at": now,
        }

    def export_hreflang_map(self, *, key_format: str = "bcp47") -> dict[str, dict[str, str]]:
        """Export reciprocal hreflang map keyed by ``group_key`` (``bcp47`` or ``short``)."""
        fmt = str(key_format or "bcp47").strip().lower()
        if fmt not in {"bcp47", "short"}:
            raise ValueError("key_format must be 'bcp47' or 'short'")
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT group_key, markets_json, x_default FROM hreflang_groups ORDER BY group_key ASC"
            ).fetchall()
        out: dict[str, dict[str, str]] = {}
        for row in rows:
            try:
                raw_markets = json.loads(row["markets_json"] or "{}")
            except json.JSONDecodeError:
                raw_markets = {}
            if not isinstance(raw_markets, dict):
                continue
            entry: dict[str, str] = {}
            for code, url in raw_markets.items():
                if fmt == "short":
                    short = _BCP47_TO_SHORT.get(str(code).strip().lower())
                    if short:
                        entry[short] = str(url)
                else:
                    entry[str(code)] = str(url)
            if fmt == "bcp47" and row["x_default"]:
                entry["x-default"] = str(row["x_default"])
            out[str(row["group_key"])] = entry
        return out

    # --- Deterministic internal link rewriter ---------------------------- #

    def rewrite_internal_links(
        self,
        html_or_json: str,
        *,
        source_host: str,
        target_host: str,
        source_site_id: str | None = None,
        target_site_id: str | None = None,
    ) -> tuple[str, list[str]]:
        """Rewrite ``source_host`` URLs in HTML or JSON (incl. Elementor ``\\/`` escapes).

        Returns ``(rewritten_text, unresolved_source_links)``. Any internal link
        on ``source_host`` that is neither the homepage, a static asset path, nor
        present in ``entity_map`` is left untouched and returned in
        ``unresolved_source_links`` as a hard pre-publish validation signal.
        """
        src_host = _norm_host(source_host)
        tgt_host = _norm_host(target_host)
        if not src_host or not tgt_host:
            raise ValueError("source_host and target_host are required")

        rows = self.list_mappings(source_site_id=source_site_id, target_site_id=target_site_id)
        path_map: dict[str, str] = {}
        slug_map: dict[str, str] = {}
        for r in rows:
            s_path = _norm_path(r["source_url"]) if r["source_url"] else ""
            t_path = _norm_path(r["target_url"]) if r["target_url"] else ""
            if s_path and s_path != "/" and t_path:
                path_map[s_path] = t_path
            if r["source_slug"] and r["target_slug"]:
                slug_map[r["source_slug"].strip("/").lower()] = r["target_slug"].strip("/").lower()
                if not s_path:
                    path_map["/" + r["source_slug"].strip("/").lower()] = (
                        t_path or ("/" + r["target_slug"].strip("/").lower())
                    )

        host_pat = re.escape(src_host)
        # Match both plain https://azom.no/... and JSON-escaped https:\/\/azom.no\/...
        url_re = re.compile(
            rf"(https?:(?:\\/|/){{2}}(?:www\.)?{host_pat})(?=(?:\\/|/|$|[\"'<>)\s?#]))((?:\\/|/)[^\"'<>)\s\\]*(?:\\/[^\"'<>)\s\\]*)*)?",
            re.IGNORECASE,
        )

        unresolved: set[str] = set()

        def _replace(match: re.Match[str]) -> str:
            raw_full = match.group(0)
            is_escaped = r"\/" in raw_full
            unescaped = raw_full.replace(r"\/", "/")
            parsed = urlparse(unescaped)
            orig_path = parsed.path or "/"
            had_trailing_slash = orig_path.endswith("/") and orig_path != "/"
            norm_p = _norm_path(orig_path)

            new_path: str | None = None
            if norm_p == "/":
                new_path = "/"
            elif any(norm_p.lower().startswith(pref) for pref in _STATIC_PASSTHROUGH_PREFIXES):
                new_path = orig_path
            elif norm_p in path_map:
                mapped = path_map[norm_p]
                new_path = f"{mapped}/" if (had_trailing_slash and not mapped.endswith("/")) else mapped
            else:
                segs = [s for s in norm_p.split("/") if s]
                if segs and segs[-1].lower() in slug_map:
                    mapped_leaf = slug_map[segs[-1].lower()]
                    rebuilt = "/" + "/".join([*segs[:-1], mapped_leaf])
                    new_path = f"{rebuilt}/" if had_trailing_slash else rebuilt

            if new_path is None:
                unresolved.add(unescaped)
                return raw_full

            rebuilt_url = urlunparse(
                (
                    parsed.scheme or "https",
                    tgt_host,
                    new_path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                )
            )
            if not match.group(2) and rebuilt_url.endswith("/"):
                rebuilt_url = rebuilt_url.rstrip("/")
            return rebuilt_url.replace("/", r"\/") if is_escaped else rebuilt_url

        rewritten = url_re.sub(_replace, str(html_or_json or ""))
        return rewritten, sorted(unresolved)


__all__ = [
    "MarketSyncMap",
    "VALID_ENTITY_TYPES",
    "VALID_SYNC_STATUSES",
]
