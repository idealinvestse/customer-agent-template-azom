"""Read-only parent theme snapshot and provenance cache for representative sandbox renders."""

from __future__ import annotations

import base64
import json
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.integrations.wp.process_env import utc_now_iso
from ecom_ops.wp_ops.file_paths import (
    PathRejected,
    TransportError,
    component_dir,
    resolve_file,
    sensitive_relative,
)
from ecom_ops.wp_ops.file_transport import LocalTree, transport_list_entries, transport_open_batch
from ecom_ops.wp_ops.review.workspace_io import _ENTRY, _TEXT_EXTENSIONS, SLUG, tree_hash
from ecom_ops.wp_ops.store import atomic_write_text

_MAX_CACHE_FILES = 512
_MAX_CACHE_ENTRIES = 1024
_MAX_CACHE_FILE_BYTES = 262_144
_MAX_CACHE_TOTAL_BYTES = 16 * 1024 * 1024
_CACHE_EXTS = _TEXT_EXTENSIONS | frozenset({".svg", ".txt", ".md", ".pot", ".po"})
_LOG = logging.getLogger(__name__)


def _safe_cache_root(data_dir: Path, site_id: str, parent_slug: str) -> Path:
    base = (Path(data_dir).resolve() / "wp_theme_cache").resolve()
    target = (base / str(site_id or "").strip() / str(parent_slug or "").strip()).resolve()
    if base not in target.parents:
        raise ValueError("Invalid parent theme cache path")
    return target


def _read_cache_manifest(cache_dir: Path) -> dict[str, Any] | None:
    mf = cache_dir / ".azom_theme_cache_manifest.json"
    if mf.is_symlink() or not mf.is_file():
        return None
    try:
        raw = json.loads(mf.read_text(encoding="utf-8"))
        return dict(raw) if isinstance(raw, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _is_valid_theme_dir(theme_dir: Path) -> bool:
    if theme_dir.is_symlink() or not theme_dir.is_dir():
        return False
    style = theme_dir / "style.css"
    return style.is_file() and not style.is_symlink()


def _write_cache_snapshot(
    cache_dir: Path,
    files: dict[str, bytes],
    *,
    site_id: str,
    parent_slug: str,
    source: str,
    skipped_files: int,
) -> tuple[Path, str]:
    parent_dir = cache_dir.parent
    parent_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".tmp-{parent_slug}-", dir=str(parent_dir))).resolve()
    try:
        for rel, data in sorted(files.items()):
            dest = (tmp_dir / rel).resolve()
            if tmp_dir not in dest.parents:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        digest = tree_hash(tmp_dir)
        manifest = {
            "site_id": site_id,
            "slug": parent_slug,
            "source": source,
            "sha256": digest,
            "fetched_at": utc_now_iso(),
            "fetched_epoch": wall_clock.now().timestamp(),
            "file_count": len(files),
            "skipped_files": skipped_files,
        }
        atomic_write_text(
            tmp_dir / ".azom_theme_cache_manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
        tmp_dir.replace(cache_dir)
        return cache_dir, digest
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _fetch_from_transport(
    transport: Any,
    files_root: str,
    parent_slug: str,
) -> tuple[dict[str, bytes], int]:
    comp = component_dir(files_root, "theme", parent_slug)
    pending = [("", comp)]
    out: dict[str, bytes] = {}
    total = 0
    entries = 0
    skipped = 0

    with transport_open_batch(transport):
        while pending:
            rel_dir, abs_dir = pending.pop()
            raw_entries = transport_list_entries(transport, abs_dir)
            for name, is_dir in raw_entries:
                entries += 1
                if entries > _MAX_CACHE_ENTRIES:
                    skipped += 1
                    continue
                if not _ENTRY.fullmatch(name) or name.startswith("."):
                    skipped += 1
                    continue
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if sensitive_relative(rel):
                    skipped += 1
                    continue
                if is_dir:
                    pending.append((rel, abs_dir.rstrip("/") + "/" + name))
                    continue
                if Path(name).suffix.lower() not in _CACHE_EXTS:
                    skipped += 1
                    continue
                if len(out) >= _MAX_CACHE_FILES:
                    skipped += 1
                    continue
                try:
                    abs_file = resolve_file(files_root, "theme", parent_slug, rel)
                    raw_bytes = bytes(transport.read_bytes(abs_file))
                except (PathRejected, TransportError, OSError, UnicodeDecodeError):
                    skipped += 1
                    continue
                if len(raw_bytes) > _MAX_CACHE_FILE_BYTES or b"\x00" in raw_bytes:
                    skipped += 1
                    continue
                if total + len(raw_bytes) > _MAX_CACHE_TOTAL_BYTES:
                    skipped += 1
                    continue
                total += len(raw_bytes)
                out[rel] = raw_bytes
    return out, skipped


def _fetch_from_bridge(
    bridge_client: Any,
    parent_slug: str,
) -> tuple[dict[str, bytes], int]:
    tree_res = bridge_client.files_tree(kind="theme", slug=parent_slug, depth=4, max_entries=500)
    if not isinstance(tree_res, dict):
        return {}, 0
    raw_entries = tree_res.get("entries") or tree_res.get("files") or []
    out: dict[str, bytes] = {}
    total = 0
    skipped = 0
    for row in raw_entries:
        if not isinstance(row, dict):
            continue
        if str(row.get("kind") or "file").lower() == "dir":
            continue
        rel = str(row.get("path") or row.get("relative_path") or "").strip().lstrip("/").replace("\\", "/")
        if not rel or ".." in Path(rel).parts or sensitive_relative(rel):
            skipped += 1
            continue
        if Path(rel).suffix.lower() not in _CACHE_EXTS:
            skipped += 1
            continue
        if len(out) >= _MAX_CACHE_FILES:
            skipped += 1
            continue
        try:
            snap = bridge_client.get_snapshot(kind="theme_file", slug=parent_slug, path=rel)
        except Exception:
            skipped += 1
            continue
        if not isinstance(snap, dict):
            skipped += 1
            continue
        snap_body = snap.get("snapshot") if isinstance(snap.get("snapshot"), dict) else snap
        if not snap_body.get("exists", True):
            skipped += 1
            continue
        raw_b64 = str(snap_body.get("content") or "")
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=False) if raw_b64 else b""
        except Exception:
            skipped += 1
            continue
        if len(raw_bytes) > _MAX_CACHE_FILE_BYTES or b"\x00" in raw_bytes:
            skipped += 1
            continue
        if total + len(raw_bytes) > _MAX_CACHE_TOTAL_BYTES:
            skipped += 1
            continue
        total += len(raw_bytes)
        out[rel] = raw_bytes
    return out, skipped


def read_cached_parent_theme_files(theme_dir: Path) -> dict[str, str]:
    """Read text files from a cached/local parent theme directory cleanly."""
    if not _is_valid_theme_dir(theme_dir):
        return {}
    out: dict[str, str] = {}
    for p in sorted(theme_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(theme_dir).as_posix()
        if rel == ".azom_theme_cache_manifest.json" or p.suffix.lower() not in _TEXT_EXTENSIONS:
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if len(data) <= _MAX_CACHE_FILE_BYTES and b"\x00" not in data:
            out[rel] = data.decode("utf-8", errors="replace")
    return out


def resolve_or_cache_parent_theme(
    data_dir: Path,
    site: Any,
    parent_slug: str,
    *,
    transport: Any = None,
    bridge_client: Any = None,
    ttl_seconds: float = 86400.0,
    fetch: bool = True,
) -> dict[str, Any]:
    """Resolve a representative read-only parent theme directory from LocalTree, disk cache, SFTP, or Bridge."""
    clean_slug = str(parent_slug or "").strip().lower()
    if not clean_slug or not SLUG.fullmatch(clean_slug):
        return {
            "available": False,
            "path": None,
            "source": "none",
            "sha256": "",
            "verified_origin": False,
            "reason": "parent_theme_slug_invalid",
        }

    # 1. Direct LocalTree theme directory
    if isinstance(transport, LocalTree):
        themes_dir = (transport.local_root / "wp-content" / "themes").resolve()
        candidate = (themes_dir / clean_slug).resolve()
        if candidate.parent == themes_dir and _is_valid_theme_dir(candidate):
            return {
                "available": True,
                "path": candidate,
                "source": "local_tree",
                "sha256": tree_hash(candidate),
                "verified_origin": True,
                "reason": "",
            }

    site_id = str(getattr(site, "id", "") or "").strip()
    if not site_id:
        return {
            "available": False,
            "path": None,
            "source": "none",
            "sha256": "",
            "verified_origin": False,
            "reason": "parent_theme_copy_unavailable",
        }

    try:
        cache_dir = _safe_cache_root(data_dir, site_id, clean_slug)
    except ValueError:
        return {
            "available": False,
            "path": None,
            "source": "none",
            "sha256": "",
            "verified_origin": False,
            "reason": "parent_theme_cache_path_invalid",
        }

    # 2. Fresh disk cache (content re-verified; never trust a stored checksum)
    manifest = _read_cache_manifest(cache_dir)
    if _is_valid_theme_dir(cache_dir) and manifest is not None:
        fetched_epoch = float(manifest.get("fetched_epoch") or 0.0)
        if fetched_epoch <= 0.0 or (wall_clock.now().timestamp() - fetched_epoch) <= max(60.0, float(ttl_seconds)):
            stored_digest = str(manifest.get("sha256") or "").strip().lower()
            current_digest = tree_hash(cache_dir)
            if stored_digest and stored_digest != current_digest:
                # Cache content changed after it was written: invalidate so stale
                # verification results are never reused for the wrong theme version.
                try:
                    shutil.rmtree(cache_dir, ignore_errors=True)
                except OSError:
                    pass
            else:
                digest = current_digest
                verified_origin = bool(stored_digest) and stored_digest == current_digest
                if verified_origin:
                    return {
                        "available": True,
                        "path": cache_dir,
                        "source": f"cache:{manifest.get('source') or 'disk'}",
                        "sha256": digest,
                        "verified_origin": True,
                        "reason": "",
                    }
                # Manifest without a matching digest cannot prove origin; fall
                # through to refetch when allowed, otherwise fail closed below.

    if not fetch:
        return {
            "available": False,
            "path": None,
            "source": "none",
            "sha256": "",
            "verified_origin": False,
            "reason": "parent_theme_copy_unavailable",
        }

    # 3. Read-only SFTP transport fetch (non-LocalTree)
    files_root = str(getattr(site, "files_root", "") or "").strip()
    if transport is not None and not isinstance(transport, LocalTree) and files_root:
        try:
            fetched_files, skipped = _fetch_from_transport(transport, files_root, clean_slug)
            if "style.css" in fetched_files:
                written_dir, digest = _write_cache_snapshot(
                    cache_dir,
                    fetched_files,
                    site_id=site_id,
                    parent_slug=clean_slug,
                    source="sftp",
                    skipped_files=skipped,
                )
                return {
                    "available": True,
                    "path": written_dir,
                    "source": "sftp",
                    "sha256": digest,
                    "verified_origin": True,
                    "reason": "",
                }
        except Exception as exc:
            _LOG.debug(
                "theme_cache_fetch_failed source=sftp (%s)", type(exc).__name__
            )

    # 4. Read-only Companion Bridge fetch
    if bridge_client is not None and getattr(bridge_client, "is_live", False):
        try:
            fetched_files, skipped = _fetch_from_bridge(bridge_client, clean_slug)
            if "style.css" in fetched_files:
                written_dir, digest = _write_cache_snapshot(
                    cache_dir,
                    fetched_files,
                    site_id=site_id,
                    parent_slug=clean_slug,
                    source="bridge",
                    skipped_files=skipped,
                )
                return {
                    "available": True,
                    "path": written_dir,
                    "source": "bridge",
                    "sha256": digest,
                    "verified_origin": True,
                    "reason": "",
                }
        except Exception as exc:
            _LOG.debug(
                "theme_cache_fetch_failed source=bridge (%s)", type(exc).__name__
            )

    return {
        "available": False,
        "path": None,
        "source": "none",
        "sha256": "",
        "verified_origin": False,
        "reason": "parent_theme_copy_unavailable",
    }


__all__ = [
    "read_cached_parent_theme_files",
    "resolve_or_cache_parent_theme",
]
