"""Live overlay preview orchestration, baseline reuse, shim injection, and artifact resolution."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ecom_ops.rbac import Permission
from ecom_ops.wp_ops.credentials import bind_credential, scrub_secrets
from ecom_ops.wp_ops.file_paths import PathRejected, TransportError, resolve_file
from ecom_ops.wp_ops.file_policy import normalize_css_for_check
from ecom_ops.wp_ops.file_transport import transport_open_batch
from ecom_ops.wp_ops.html_sanitize import _is_safe_url, sanitize_page_draft_html
from ecom_ops.wp_ops.models import WpOpsResult
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.review.preview.diff_overlay import (
    SHIM_POSITIONS,
    _extract_css_selectors,
    _split_pure_html_blocks,
    apply_overlay,
    apply_preview_shim,
    count_css_selector_matches,
    evaluate_overlay_noop,
    extract_landmark_selectors,
    find_new_unpreviewed_files,
    has_active_keyframes,
    has_previewable_static_html_diff,
)
from ecom_ops.wp_ops.review.preview.shell import (
    OverlayHunk,
    OverlayResult,
    _excerpt,
    compose_standalone_page,
)
from ecom_ops.wp_ops.review.store import (
    _ARTIFACT_PNG,
    _BASELINE_REUSE_TTL_S,
    _PNG_MAGIC,
    _SANDBOX_ONLY_FILES,
    _fail,
    _ok,
    _resolve_parent_theme,
)
from ecom_ops.wp_ops.review.workspace_io import (
    PLAN_ID,
    ReviewError,
    iter_files,
    workspace_root,
    write_manifest,
)
from ecom_ops.wp_ops.store import atomic_write_text

_FACADE_MODULE = "ecom_ops.wp_ops.review_plan"
logger = logging.getLogger(__name__)
PREVIEW_OVERLAY_SHIM_FILE = "preview_overlay.json"
SHIM_DISCLAIMER_SV = "HTML/CSS-förhandsvisning — PHP ej exekverad"
_SHIM_ALLOWED_KEYS = frozenset({"selector", "position", "html", "css", "schema_version"})
_SHIM_MAX_HTML_BYTES = 48 * 1024
_SHIM_MAX_CSS_BYTES = 24 * 1024
_SHIM_MAX_JSON_BYTES = 64 * 1024
_SHIM_UNSAFE_CSS_RE = re.compile(
    r"(?:<\?|<script\b|</|javascript\s*:|vbscript\s*:|data\s*:|"
    r"expression\s*\(|image-set\s*\(|@import\b|behavior\s*:|-moz-binding\s*:)",
    re.IGNORECASE,
)
_SHIM_CSS_URL_RE = re.compile(
    r"""url\s*\(\s*(?:"([^"]*)"|'([^']*)'|([^)"'\s]+))\s*\)""",
    re.IGNORECASE,
)
_SELF_CHECK_REL_RE = re.compile(
    r"^wp_workspaces/([a-z][a-z0-9-]{0,62})/(wr-[a-f0-9]{12})/artifacts/"
    r"((?:base|work|live|preview|change|focus|compare)-(?:desktop|mobile)\.png)$"
)
_SELF_CHECK_SHOT_ORDER = (
    "compare-desktop.png",
    "preview-desktop.png",
    "focus-desktop.png",
    "change-desktop.png",
)
_MAX_PNG_DIFF_BYTES = 16 * 1024 * 1024


def _call_with_supported_kwargs(
    fn: Callable[..., Any],
    *args: Any,
    optional_kwargs: dict[str, Any] | None = None,
    **required_kwargs: Any,
) -> Any:
    """Invoke ``fn`` passing only those ``optional_kwargs`` accepted by its signature."""
    kwargs = dict(required_kwargs)
    if optional_kwargs:
        try:
            params = inspect.signature(fn).parameters
            accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            for key, value in optional_kwargs.items():
                if accepts_var_kw or key in params:
                    kwargs[key] = value
        except (TypeError, ValueError):
            pass
    return fn(*args, **kwargs)


def load_workspace_json(
    directory: Path,
    filename: str,
    *,
    max_bytes: int = 65536,
) -> dict[str, Any] | None:
    """Safely read one bounded JSON dict inside ``directory`` (refusing symlinks & escapes)."""
    raw_file = directory / filename
    if raw_file.is_symlink() or not raw_file.is_file():
        return None
    try:
        resolved_dir = directory.resolve()
        resolved_file = raw_file.resolve()
        if resolved_file.parent != resolved_dir or resolved_file.is_symlink():
            return None
        raw = resolved_file.read_bytes()
        if len(raw) > max_bytes or b"\x00" in raw:
            return None
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _load_product_edits(work_dir: Path) -> dict[str, Any] | None:
    return load_workspace_json(work_dir, "product_edits.json")


def _load_page_draft(work_dir: Path) -> dict[str, Any] | None:
    return load_workspace_json(work_dir, "page_draft.json")


def _load_design_reference(art_dir: Path) -> dict[str, Any] | None:
    return load_workspace_json(art_dir, "design_reference.json")


def _load_preview_shim(root: Path) -> dict[str, Any] | None:
    """Load sandbox-only ``preview_overlay.json`` from ``artifacts/`` (preferred) or ``work/``."""
    art_shim = load_workspace_json(root / "artifacts", PREVIEW_OVERLAY_SHIM_FILE, max_bytes=_SHIM_MAX_JSON_BYTES)
    if art_shim is not None:
        return art_shim
    return load_workspace_json(root / "work", PREVIEW_OVERLAY_SHIM_FILE, max_bytes=_SHIM_MAX_JSON_BYTES)


def _validate_shim_css(raw_css: str, *, allowed_hosts: frozenset[str] = frozenset()) -> str:
    """Validate sandbox shim CSS (rejects expression(), javascript:, @import, PHP, and external URLs)."""
    text = str(raw_css or "")
    if len(text.encode("utf-8")) > _SHIM_MAX_CSS_BYTES:
        raise ReviewError("FileTooLarge", "preview_shim.css överskrider 24 KiB.")
    if not text.strip():
        return ""
    normalized = normalize_css_for_check(text)
    if _SHIM_UNSAFE_CSS_RE.search(text) or _SHIM_UNSAFE_CSS_RE.search(normalized):
        raise ReviewError(
            "InvalidToolArguments",
            "preview_shim.css innehåller otillåten CSS (expression(), javascript:, @import, data:, eller skripttaggar).",
        )
    for candidate_src in (text, normalized):
        for match in _SHIM_CSS_URL_RE.finditer(candidate_src):
            url_val = (match.group(1) or match.group(2) or match.group(3) or "").strip()
            if not _is_safe_url(url_val, allowed_hosts=allowed_hosts, is_image=True):
                raise ReviewError(
                    "InvalidToolArguments",
                    "preview_shim.css får inte innehålla externa eller osäkra url(...)-referenser.",
                )
    return text


def validate_preview_shim(
    raw_shim: Any,
    *,
    allowed_hosts: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Validate, PII-check, and sanitize a sandbox-only ``preview_shim`` specification."""
    from ecom_ops.integrations.wp_live_preview import validate_focus_options

    if not isinstance(raw_shim, dict):
        raise ReviewError("InvalidToolArguments", "preview_shim måste vara ett JSON-objekt (dict).")
    unknown_keys = sorted(str(k) for k in raw_shim if k not in _SHIM_ALLOWED_KEYS)
    if unknown_keys:
        raise ReviewError(
            "InvalidToolArguments",
            f"Okända fält i preview_shim: {', '.join(unknown_keys)}.",
        )
    raw_selector = raw_shim.get("selector")
    raw_position = raw_shim.get("position")
    raw_html = raw_shim.get("html")
    raw_css = raw_shim.get("css", "")
    if not isinstance(raw_selector, str) or not raw_selector.strip():
        raise ReviewError("InvalidToolArguments", "preview_shim.selector måste vara en icke-tom CSS-selektor.")
    if not isinstance(raw_position, str) or raw_position.strip() not in SHIM_POSITIONS:
        raise ReviewError(
            "InvalidToolArguments",
            "preview_shim.position måste vara en av replace_inner, prepend, append, before, after.",
        )
    if not isinstance(raw_html, str):
        raise ReviewError("InvalidToolArguments", "preview_shim.html måste vara en textsträng.")
    if raw_css is not None and not isinstance(raw_css, str):
        raise ReviewError("InvalidToolArguments", "preview_shim.css måste vara en textsträng.")
    if len(raw_html.encode("utf-8")) > _SHIM_MAX_HTML_BYTES:
        raise ReviewError("FileTooLarge", "preview_shim.html överskrider 48 KiB.")

    _sec, clean_selector, _txt, _full = validate_focus_options(focus_selector=raw_selector)
    if not clean_selector:
        raise ReviewError("InvalidToolArguments", "preview_shim.selector är ogiltig.")
    clean_position = raw_position.strip()
    css_str = "" if raw_css is None else raw_css

    if any(contains_real_pii(val) for val in (clean_selector, raw_html, css_str)):
        raise ReviewError(
            "RealPiiRefused",
            "preview_shim får aldrig innehålla riktiga kundmejl, telefonnummer eller personnummer/PII.",
        )

    sanitized_html = sanitize_page_draft_html(raw_html, allowed_hosts=allowed_hosts)
    if contains_real_pii(sanitized_html):
        raise ReviewError(
            "RealPiiRefused",
            "preview_shim får aldrig innehålla riktiga kundmejl, telefonnummer eller personnummer/PII.",
        )
    clean_css = _validate_shim_css(css_str, allowed_hosts=allowed_hosts)
    if not sanitized_html.strip() and not clean_css.strip():
        raise ReviewError(
            "InvalidToolArguments",
            "preview_shim saknar sanerad HTML eller CSS efter filtrering.",
        )
    return {
        "schema_version": 1,
        "selector": clean_selector,
        "position": clean_position,
        "html": sanitized_html,
        "css": clean_css,
    }


def save_preview_shim(root: Path, shim_data: dict[str, Any]) -> Path:
    """Persist sanitized ``preview_overlay.json`` inside ``artifacts/`` (never ``work/``)."""
    art_dir = root / "artifacts"
    if root.is_symlink() or art_dir.is_symlink():
        raise ReviewError("PathRejected")
    art_dir.mkdir(parents=True, exist_ok=True)
    resolved_art = art_dir.resolve()
    if resolved_art.parent != root.resolve():
        raise ReviewError("PathRejected")
    dest = art_dir / PREVIEW_OVERLAY_SHIM_FILE
    if dest.is_symlink():
        raise ReviewError("PathRejected")
    encoded = json.dumps(shim_data, ensure_ascii=False, indent=2) + "\n"
    if len(encoded.encode("utf-8")) > _SHIM_MAX_JSON_BYTES:
        raise ReviewError("FileTooLarge", "preview_overlay.json överskrider 64 KiB.")
    atomic_write_text(dest, encoded)
    return dest


def compute_pixel_diff_ratio(live_path: Path, preview_path: Path) -> float | None:
    """Compute RGB pixel diff ratio ``[0.0, 1.0]`` between two PNG files (Pillow fast-path + stdlib fallback)."""
    for p in (live_path, preview_path):
        if p.is_symlink() or not p.is_file():
            return None
        try:
            if p.stat().st_size > _MAX_PNG_DIFF_BYTES:
                return None
        except OSError:
            return None
    try:
        raw_live = live_path.read_bytes()
        raw_prev = preview_path.read_bytes()
    except OSError:
        return None
    if raw_live[:8] != _PNG_MAGIC or raw_prev[:8] != _PNG_MAGIC:
        return None
    if raw_live == raw_prev:
        return 0.0

    from ecom_ops.integrations.wp.png_composite import (
        _decode_png_rgb,
        compute_pixel_diff_from_pil,
        compute_pixel_diff_from_rgb,
    )

    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(raw_live)) as im1, Image.open(io.BytesIO(raw_prev)) as im2:
            return compute_pixel_diff_from_pil(im1, im2)
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("PIL pixel diff fallback to stdlib decoder: %s", type(exc).__name__)

    dec_live = _decode_png_rgb(raw_live)
    dec_prev = _decode_png_rgb(raw_prev)
    if dec_live is None or dec_prev is None:
        return None
    return compute_pixel_diff_from_rgb(dec_live, dec_prev)


def _evaluate_visual_health_ok(visual_health: dict[str, Any] | None) -> bool:
    if not isinstance(visual_health, dict):
        return True
    if "ok" in visual_health:
        if visual_health.get("ok") is False and isinstance(visual_health.get("warnings"), list):
            real_warns = [w for w in visual_health["warnings"] if "small_tap_target" not in str(w)]
            return len(real_warns) == 0
        return bool(visual_health.get("ok", True))
    if isinstance(visual_health.get("warnings"), list):
        real_warns = [w for w in visual_health["warnings"] if "small_tap_target" not in str(w)]
        return len(real_warns) == 0
    return not any(
        isinstance(val, dict)
        and any("small_tap_target" not in str(w) for w in (val.get("warnings") or []))
        for val in visual_health.values()
    )


def self_check_image_relpath(
    site_id: str,
    plan_id: str,
    artifact_dir: Path,
    ordered_shots: Sequence[str],
) -> str | None:
    """Return a clean workspace-relative allowlisted PNG path for vision self-check (never host abs path)."""
    if not PLAN_ID.fullmatch(plan_id):
        return None
    available = set(ordered_shots)
    chosen: str | None = None
    for cand in _SELF_CHECK_SHOT_ORDER:
        if cand in available:
            chosen = cand
            break
    if chosen is None:
        return None
    raw_file = artifact_dir / chosen
    if raw_file.is_symlink() or not raw_file.is_file():
        return None
    try:
        resolved_dir = artifact_dir.resolve()
        resolved = raw_file.resolve()
        if resolved.parent != resolved_dir or resolved.is_symlink():
            return None
        with resolved.open("rb") as fh:
            if fh.read(len(_PNG_MAGIC)) != _PNG_MAGIC:
                return None
    except OSError:
        return None
    return f"wp_workspaces/{site_id}/{plan_id}/artifacts/{chosen}"


def resolve_self_check_image_path(rel_path: str | None, *, data_dir: Path) -> Path | None:
    """Resolve a workspace-relative ``self_check_image_path`` strictly inside ``data_dir/wp_workspaces``."""
    if not isinstance(rel_path, str):
        return None
    clean = rel_path.strip()
    if not clean or "\\" in clean or ".." in clean or clean.startswith("/"):
        return None
    match = _SELF_CHECK_REL_RE.fullmatch(clean)
    if match is None:
        return None
    site_id, plan_id, filename = match.group(1), match.group(2), match.group(3)
    try:
        ws_root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError:
        return None
    raw_art = ws_root / "artifacts"
    if raw_art.is_symlink() or not raw_art.is_dir():
        return None
    art_dir = raw_art.resolve()
    if art_dir.parent != ws_root.resolve():
        return None
    raw_file = art_dir / filename
    if raw_file.is_symlink():
        return None
    resolved = raw_file.resolve()
    if resolved.parent != art_dir or resolved.is_symlink() or not resolved.is_file():
        return None
    try:
        with resolved.open("rb") as fh:
            if fh.read(len(_PNG_MAGIC)) != _PNG_MAGIC:
                return None
    except OSError:
        return None
    return resolved


def collect_extra_css_files(
    work_dir: Path,
    base_dir: Path,
    *,
    include_style_css: bool = False,
) -> list[tuple[str, str]]:
    """Collect modified or newly created ``.css`` files in ``work/`` (bounded to 10 files / 128KB)."""
    out: list[tuple[str, str]] = []
    total_bytes = 0
    for rel, after_bytes in iter_files(work_dir):
        if not rel.lower().endswith(".css"):
            continue
        if not include_style_css and rel == "style.css":
            continue
        base_file = base_dir / rel
        if base_file.is_file() and not base_file.is_symlink():
            try:
                if base_file.read_bytes() == after_bytes:
                    continue
            except OSError:
                pass
        if len(after_bytes) > 65536 or b"\x00" in after_bytes:
            continue
        if total_bytes + len(after_bytes) > 131072 or len(out) >= 10:
            break
        total_bytes += len(after_bytes)
        out.append((rel, after_bytes.decode("utf-8", errors="replace")))
    return out


def safe_preview_html_path(data_dir: Path, site_id: str, plan_id: str) -> Path | None:
    """Resolve ``artifacts/preview.html`` strictly inside the plan workspace (refusing symlinks)."""
    try:
        root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError:
        return None
    if root.is_symlink() or not root.is_dir():
        return None
    raw_art = root / "artifacts"
    if raw_art.is_symlink() or not raw_art.is_dir():
        return None
    art_dir = raw_art.resolve()
    if art_dir.parent != root.resolve():
        return None
    raw_file = art_dir / "preview.html"
    if raw_file.is_symlink():
        return None
    candidate = raw_file.resolve()
    if candidate.parent != art_dir or candidate.is_symlink() or not candidate.is_file():
        return None
    try:
        if candidate.stat().st_size > 5 * 1024 * 1024:
            return None
    except OSError:
        return None
    return candidate


def resolve_safe_preview_html_path(data_dir: Path, site_id: str, plan_id: str) -> Path | None:
    """Lookup ``_safe_preview_html_path`` through ``review_plan`` facade so spies/patches work."""
    facade = sys.modules.get(_FACADE_MODULE)
    if facade is not None:
        fn = getattr(facade, "_safe_preview_html_path", None)
        if callable(fn):
            return fn(data_dir, site_id, plan_id)
    return safe_preview_html_path(data_dir, site_id, plan_id)


def list_artifact_pngs(artifact_dir: Path) -> list[str]:
    if artifact_dir.is_symlink() or not artifact_dir.is_dir():
        return []
    resolved_dir = artifact_dir.resolve()
    names: list[str] = []
    try:
        entries = list(artifact_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not _ARTIFACT_PNG.fullmatch(entry.name) or entry.is_symlink():
            continue
        resolved = entry.resolve()
        if resolved.parent != resolved_dir or resolved.is_symlink() or not resolved.is_file():
            continue
        try:
            with resolved.open("rb") as fh:
                if fh.read(len(_PNG_MAGIC)) == _PNG_MAGIC:
                    names.append(entry.name)
        except OSError:
            continue
    return sorted(names)


def read_preview_meta(data_dir: Path, site_id: str, plan_id: str) -> dict[str, Any]:
    """Read bounded non-secret preview metadata from ``artifacts/preview.json``."""
    try:
        root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError:
        return {}
    parsed = load_workspace_json(root / "artifacts", "preview.json", max_bytes=512 * 1024)
    if parsed is None:
        return {}
    preview_kind = str(parsed.get("preview_kind") or "")[:40]
    synthetic_data = parsed.get("synthetic_data") is True or preview_kind == "standalone_page"
    return {
        "preview_kind": preview_kind,
        "path": str(parsed.get("path") or "")[:200],
        "focus_target": str(parsed.get("focus_target") or "")[:160],
        "focus_matched": parsed.get("focus_matched") is True,
        "synthetic_data": synthetic_data,
    }


def read_page_draft_meta(data_dir: Path, site_id: str, plan_id: str) -> dict[str, Any]:
    """Read bounded summary metadata from ``work/page_draft.json``."""
    try:
        root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError:
        return {}
    parsed = load_workspace_json(root / "work", "page_draft.json", max_bytes=256 * 1024)
    if parsed is None:
        return {}
    synth_ctx = parsed.get("synthetic_context")
    synth_flag = parsed.get("synthetic_data")
    if synth_flag is None and isinstance(synth_ctx, dict):
        synth_flag = synth_ctx.get("synthetic_data")
    shell_raw = str(parsed.get("shell_path") or "/").strip() or "/"
    return {
        "slug": str(parsed.get("slug") or "").strip()[:120],
        "title": str(parsed.get("title") or "").strip()[:160],
        "page_type": str(parsed.get("page_type") or "").strip()[:60],
        "shell_path": shell_raw[:200],
        "template_file": str(parsed.get("template_file") or "").strip()[:160],
        "synthetic_data": synth_flag is not False,
    }


def _shared_baseline_cache_dir(
    data_dir: Path,
    site_id: str,
    *,
    clean_path: str,
    full_page: bool,
    site_host: str = "",
) -> Path | None:
    clean_site = str(site_id or "").strip()
    if not clean_site or "/" in clean_site or "\\" in clean_site or ".." in clean_site:
        return None
    norm_host = str(site_host or "").strip().lower().rstrip(".")
    key_material = (
        f"{norm_host}|{clean_path}|full={1 if full_page else 0}"
        if norm_host
        else f"{clean_path}|full={1 if full_page else 0}"
    )
    digest = hashlib.sha256(key_material.encode("utf-8", errors="replace")).hexdigest()[:24]
    root = (Path(data_dir) / "wp_preview_cache").resolve()
    target = (root / clean_site / digest).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def _atomic_write_bytes(dest: Path, raw: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_bytes(raw)
        tmp.replace(dest)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _save_shared_live_baseline(
    data_dir: Path,
    site_id: str,
    artifact_dir: Path,
    *,
    clean_path: str,
    full_page: bool,
    site_host: str = "",
) -> None:
    """Persist reusable ``live-{desktop,mobile}.png`` in ``data_dir/wp_preview_cache/`` for sibling plans."""
    norm_host = str(site_host or "").strip().lower().rstrip(".")
    cache_dir = _shared_baseline_cache_dir(
        data_dir,
        site_id,
        clean_path=clean_path,
        full_page=full_page,
        site_host=norm_host,
    )
    if cache_dir is None:
        return
    ld = artifact_dir / "live-desktop.png"
    lm = artifact_dir / "live-mobile.png"
    if ld.is_symlink() or not ld.is_file() or lm.is_symlink() or not lm.is_file():
        return
    try:
        ld_bytes = ld.read_bytes()
        lm_bytes = lm.read_bytes()
    except OSError:
        return
    if ld_bytes[:8] != _PNG_MAGIC or lm_bytes[:8] != _PNG_MAGIC:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(cache_dir / "live-desktop.png", ld_bytes)
        _atomic_write_bytes(cache_dir / "live-mobile.png", lm_bytes)
        meta_payload = json.dumps(
            {
                "site_id": site_id,
                "site_host": norm_host,
                "path": clean_path,
                "full_page": bool(full_page),
            },
            ensure_ascii=False,
        )
        atomic_write_text(cache_dir / "preview.json", meta_payload)
    except OSError:
        pass


def _resolve_plan_site_host(plans_obj: Any, site_id: str) -> str:
    try:
        from ecom_ops.wp_ops.registry import load_sites, site_by_id

        sites = load_sites(
            getattr(plans_obj, "registry_path", None),
            data_dir=getattr(plans_obj, "data_dir", None),
        )
        site = site_by_id(sites, site_id)
        if site is not None and getattr(site, "canonical_url", ""):
            return (urlparse(str(site.canonical_url)).hostname or "").strip().lower().rstrip(".")
    except (ValueError, OSError) as exc:
        logger.debug("preview baseline site_host lookup skipped (%s)", type(exc).__name__)
    return ""


def reusable_live_baseline_dir(
    plans_obj: Any,
    site_id: str,
    plan: dict[str, Any],
    *,
    clean_path: str,
    full_page: bool,
    site_host: str = "",
) -> Path | None:
    """Find a recent artifact or cross-plan cache dir with matching ``live-{desktop,mobile}.png``."""
    now_ts = plans_obj._now().timestamp()
    norm_host = str(site_host or "").strip().lower().rstrip(".") or _resolve_plan_site_host(plans_obj, site_id)
    candidate_dirs: list[Path] = []
    seen_plan_ids: list[str] = [str(plan.get("plan_id") or "")]
    vg = str(plan.get("variant_group") or "").strip()
    if vg:
        for row in plans_obj._load():
            if (
                row.get("site_id") == site_id
                and str(row.get("variant_group") or "") == vg
                and row.get("plan_id") not in seen_plan_ids
            ):
                seen_plan_ids.append(str(row.get("plan_id") or ""))
    for cand_id in seen_plan_ids:
        if not PLAN_ID.fullmatch(cand_id):
            continue
        try:
            candidate_dirs.append(workspace_root(plans_obj.data_dir, site_id, cand_id) / "artifacts")
        except ReviewError:
            continue

    shared_dir = _shared_baseline_cache_dir(
        plans_obj.data_dir,
        site_id,
        clean_path=clean_path,
        full_page=full_page,
        site_host=norm_host,
    )
    if shared_dir is not None:
        candidate_dirs.append(shared_dir)

    for art in candidate_dirs:
        pv_json = art / "preview.json"
        ld = art / "live-desktop.png"
        lm = art / "live-mobile.png"
        if (
            art.is_symlink()
            or pv_json.is_symlink()
            or not pv_json.is_file()
            or ld.is_symlink()
            or not ld.is_file()
            or lm.is_symlink()
            or not lm.is_file()
        ):
            continue
        try:
            age = now_ts - ld.stat().st_mtime
            if age < -5.0 or age > _BASELINE_REUSE_TTL_S:
                continue
            meta = json.loads(pv_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        meta_host = str(meta.get("site_host") or "").strip().lower().rstrip(".") if isinstance(meta, dict) else ""
        if (
            isinstance(meta, dict)
            and str(meta.get("path") or "") == clean_path
            and bool(meta.get("full_page")) is bool(full_page)
            and (not norm_host or not meta_host or meta_host == norm_host)
        ):
            return art
    return None


def _collect_work_changes(
    plans_obj: Any,
    site: Any,
    plan: dict[str, Any],
    root: Path,
) -> list[tuple[str, str, str]]:
    work_dir = root / "work"
    base_dir = root / "base"
    origin_dir = root / "origin"
    changes: list[tuple[str, str, str]] = []
    parent_candidates: list[tuple[str, bytes]] = []

    for rel, after_bytes in iter_files(work_dir):
        base_file = base_dir / rel
        origin_file = origin_dir / rel
        if base_file.is_file() and not base_file.is_symlink():
            before_bytes = base_file.read_bytes()
        elif origin_file.is_file() and not origin_file.is_symlink():
            before_bytes = origin_file.read_bytes()
        elif plan.get("kind") == "theme" and site.files_root:
            parent_candidates.append((rel, after_bytes))
            continue
        else:
            continue
        if before_bytes == after_bytes:
            continue
        changes.append(
            (
                rel,
                before_bytes.decode("utf-8", errors="replace"),
                after_bytes.decode("utf-8", errors="replace"),
            )
        )

    if parent_candidates:
        parent_slug = _resolve_parent_theme(root, str(plan.get("slug") or ""), None)
        if parent_slug:
            transport = plans_obj._transport(site)
            if transport is not None:
                with transport_open_batch(transport):
                    for rel, after_bytes in parent_candidates:
                        try:
                            abs_path = resolve_file(site.files_root, "theme", parent_slug, rel)
                            raw_parent = transport.read_bytes(abs_path)
                        except (PathRejected, TransportError, OSError):
                            continue
                        if len(raw_parent) > 65536 or b"\x00" in raw_parent:
                            continue
                        if raw_parent == after_bytes:
                            continue
                        changes.append(
                            (
                                rel,
                                raw_parent.decode("utf-8", errors="replace"),
                                after_bytes.decode("utf-8", errors="replace"),
                            )
                        )
    return changes


def _preflight_static_noop(
    site: Any,
    plan: dict[str, Any],
    root: Path,
    *,
    clean_path: str,
    product_edits: dict[str, Any] | None,
    page_draft: dict[str, Any] | None,
    preview_shim: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Fast (<50ms) local pre-flight detecting guaranteed static-overlay no-op BEFORE HTTPS/SFTP."""
    if page_draft is not None or product_edits is not None:
        return None
    if preview_shim is not None or _load_preview_shim(root) is not None:
        return None

    work_dir = root / "work"
    base_dir = root / "base"
    origin_dir = root / "origin"

    # Check child style.css or any extra .css change first.
    css_work = work_dir / "style.css"
    css_base = base_dir / "style.css"
    if css_work.is_file() and not css_work.is_symlink():
        css_text = css_work.read_text(encoding="utf-8", errors="replace")
        base_css_text = (
            css_base.read_text(encoding="utf-8", errors="replace")
            if css_base.is_file() and not css_base.is_symlink()
            else ""
        )
        rel_kind = plan.get("theme_relationship")
        if rel_kind == "no_child" and (css_text != base_css_text or len(base_css_text) < 200):
            return None
        if rel_kind == "child" and css_text != base_css_text:
            return None
    if collect_extra_css_files(work_dir, base_dir, include_style_css=False):
        return None

    parent_slug = (
        _resolve_parent_theme(root, str(plan.get("slug") or ""), None)
        if plan.get("kind") == "theme" and site.files_root
        else ""
    )
    existing_paths = {rel for rel, _b in iter_files(base_dir)} | {
        rel for rel, _b in iter_files(origin_dir)
    }
    work_items = [(rel, raw) for rel, raw in iter_files(work_dir) if rel not in _SANDBOX_ONLY_FILES]
    preflight_hunks: list[OverlayHunk] = []

    for rel, after_bytes in work_items:
        base_file = base_dir / rel
        origin_file = origin_dir / rel
        low_rel = rel.lower()
        if base_file.is_file() and not base_file.is_symlink():
            before_bytes = base_file.read_bytes()
        elif origin_file.is_file() and not origin_file.is_symlink():
            before_bytes = origin_file.read_bytes()
        else:
            # New file in work/ (not in base/ or origin/).
            if low_rel.endswith(".html"):
                return None
            if parent_slug and low_rel.endswith(".php"):
                # Might override a parent theme template containing static HTML.
                after_text = after_bytes.decode("utf-8", errors="replace")
                html_blocks, _had_php = _split_pure_html_blocks(after_text.splitlines(), start_in_php=False)
                if html_blocks:
                    return None
            continue

        if before_bytes == after_bytes:
            continue
        if low_rel.endswith((".php", ".html")):
            before_text = before_bytes.decode("utf-8", errors="replace")
            after_text = after_bytes.decode("utf-8", errors="replace")
            if has_previewable_static_html_diff(before_text, after_text):
                return None
            if low_rel.endswith(".php"):
                preflight_hunks.append(
                    OverlayHunk(
                        rel,
                        "php_skipped",
                        _excerpt(before_text.splitlines()[:2]),
                        _excerpt(after_text.splitlines()[:2]),
                    )
                )

    work_paths = [rel for rel, _b in work_items]
    new_unpreviewed_files = find_new_unpreviewed_files(work_paths, existing_paths)

    # Zero-network lookup in warm _LIVE_HTML_CACHE for actionable suggested selectors.
    suggested_selectors: list[str] = []
    parsed_base = urlparse(str(site.canonical_url or ""))
    site_host = (parsed_base.hostname or "").lower()
    if site_host:
        try:
            from ecom_ops.integrations.wp import http_guard as _hg

            cache_key = (f"{site.id}:{site_host}", clean_path)
            with _hg._LIVE_HTML_CACHE_LOCK:
                cached_entry = _hg._LIVE_HTML_CACHE.get(cache_key)
            if cached_entry is not None:
                cached_html = str((cached_entry[1] or {}).get("html") or "")
                if cached_html:
                    suggested_selectors = extract_landmark_selectors(cached_html, max_selectors=6)
        except Exception:
            suggested_selectors = []

    target_url = f"https://{parsed_base.netloc}{clean_path}" if parsed_base.netloc else clean_path
    return {
        "site": site,
        "plan": plan,
        "root": root,
        "clean_path": clean_path,
        "fetched": {"status": 200, "final_url": target_url, "html": "", "bytes": 0},
        "live_html": "",
        "overlay": OverlayResult(
            html="",
            hunks=tuple(preflight_hunks),
            injected_css_bytes=0,
            highlight_token=None,
        ),
        "mode": "live_overlay",
        "page_draft": None,
        "new_unpreviewed_files": new_unpreviewed_files,
        "injected_css_texts": [],
        "has_product_edits": False,
        "shim_applied": False,
        "shim_selector_missing": None,
        "preflight_noop": True,
        "suggested_selectors": suggested_selectors,
    }


def build_overlay_html(
    plans_obj: Any,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    path: str = "/",
    use_cache: bool = True,
    preview_shim: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
    """Build in-memory overlay HTML for an editable or superseded workspace without writing prod."""
    denied = plans_obj._need(actor, Permission.WP_OPS_OPERATE, action="wp_review_live_preview")
    if denied is not None:
        return None, denied

    from ecom_ops.integrations.wp_live_preview import (
        _STATIC_ASSET_HOSTS,
        _allowed_site_hosts,
        fetch_live_html,
        live_preview_enabled,
        validate_preview_path,
    )

    if not live_preview_enabled():
        return None, _fail("LivePreviewDisabled", "Live-förhandsvisning är inte aktiverad.")
    plan = plans_obj._row(site_id, plan_id)
    if plan is None:
        return None, _fail("UnknownPlan", "Okänd plan.")
    blocked = plans_obj._fresh(plan, allow_superseded_read=True)
    if blocked is not None:
        return None, blocked
    site, missing = plans_obj._site(site_id)
    if missing is not None or site is None:
        return None, (missing if missing is not None else _fail("UnknownSite", "Okänd webbplats."))

    fetch_opt = {"use_cache": True} if use_cache else None
    try:
        root = workspace_root(plans_obj.data_dir, site_id, plan_id)
        work_dir = root / "work"
        base_dir = root / "base"
        origin_dir = root / "origin"
        product_edits = _load_product_edits(work_dir)
        page_draft = _load_page_draft(work_dir)
        design_ref = None if page_draft is not None else _load_design_reference(root / "artifacts")
        active_draft = page_draft if page_draft is not None else design_ref
        is_design_ref = page_draft is None and design_ref is not None
        raw_path_clean = "" if path is None else str(path).strip()

        use_standalone = False
        if active_draft is not None:
            draft_slug = str(active_draft.get("slug") or "").strip("/")
            draft_shell = str(active_draft.get("shell_path") or "/").strip() or "/"
            draft_candidates = {"", "/", draft_shell, f"/{draft_slug}", f"/{draft_slug}/"}
            if raw_path_clean in draft_candidates:
                use_standalone = True

        if use_standalone and active_draft is not None:
            shell_path = validate_preview_path(str(active_draft.get("shell_path") or "/"))
            fetched = _call_with_supported_kwargs(
                fetch_live_html, site, shell_path, optional_kwargs=fetch_opt
            )
            extra_css = collect_extra_css_files(work_dir, base_dir, include_style_css=True)
            site_host = (urlparse(str(site.canonical_url or "")).hostname or "").lower()
            allowed_hosts = _allowed_site_hosts(site_host) | _STATIC_ASSET_HOSTS
            page_css_text = str(active_draft.get("page_css") or "")
            banner_text = (
                "Visuell designreferens (ej deployerbar WooCommerce-kod — bygg riktig PHP-/blockmall för leverans)"
                if is_design_ref
                else "Förhandsvisning av ny sida i sandlåda med syntetisk exempeldata (inga ändringar på live)"
            )
            overlay = compose_standalone_page(
                str(fetched.get("html") or ""),
                title=str(active_draft.get("title") or "Ny sida"),
                body_html=str(active_draft.get("body_html") or ""),
                page_css=page_css_text,
                extra_css_files=extra_css,
                allowed_hosts=allowed_hosts,
                synthetic_banner=banner_text,
            )
            standalone_css_texts = [body for _lbl, body in extra_css if body]
            if page_css_text.strip():
                standalone_css_texts.append(page_css_text)
            return (
                {
                    "site": site,
                    "plan": plan,
                    "root": root,
                    "clean_path": shell_path,
                    "fetched": fetched,
                    "live_html": str(fetched.get("html") or ""),
                    "overlay": overlay,
                    "mode": "design_reference" if is_design_ref else "standalone_page",
                    "design_reference_only": is_design_ref,
                    "page_draft": active_draft,
                    "shell_path": shell_path,
                    "new_unpreviewed_files": [],
                    "injected_css_texts": standalone_css_texts,
                    "has_product_edits": False,
                    "shim_applied": False,
                    "shim_selector_missing": None,
                },
                None,
            )

        effective_path = path
        if effective_path is None or str(effective_path).strip() in {"", "/"}:
            if (
                product_edits
                and isinstance(product_edits.get("product_path"), str)
                and str(product_edits.get("product_path")).strip()
            ):
                effective_path = str(product_edits["product_path"]).strip()
            elif isinstance(plan.get("preview_path"), str) and str(plan.get("preview_path")).strip():
                effective_path = str(plan["preview_path"]).strip()
        clean_path = validate_preview_path(effective_path)
        preflight = _preflight_static_noop(
            site,
            plan,
            root,
            clean_path=clean_path,
            product_edits=product_edits,
            page_draft=page_draft,
            preview_shim=preview_shim,
        )
        if preflight is not None:
            return preflight, None
        fetched = _call_with_supported_kwargs(
            fetch_live_html, site, clean_path, optional_kwargs=fetch_opt
        )
    except ValueError:
        return None, _fail("HtmlTooLarge", "Sidan överskrider storleksgränsen.")
    except ReviewError as exc:
        return None, _fail(exc.error_class, str(exc) or exc.error_class)

    live_html = str(fetched.get("html") or "")
    changes = _collect_work_changes(plans_obj, site, plan, root)
    existing_paths = {rel for rel, _b in iter_files(base_dir)} | {
        rel for rel, _b in iter_files(origin_dir)
    }
    work_paths = [
        rel for rel, _b in iter_files(work_dir) if rel not in _SANDBOX_ONLY_FILES
    ]
    new_unpreviewed_files = find_new_unpreviewed_files(work_paths, existing_paths)

    child_css: str | None = None
    css_work = work_dir / "style.css"
    css_base = base_dir / "style.css"
    if css_work.is_file() and not css_work.is_symlink():
        css_text = css_work.read_text(encoding="utf-8", errors="replace")
        base_css_text = (
            css_base.read_text(encoding="utf-8", errors="replace")
            if css_base.is_file() and not css_base.is_symlink()
            else ""
        )
        rel_kind = plan.get("theme_relationship")
        if rel_kind == "no_child" and (css_text != base_css_text or len(base_css_text) < 200):
            child_css = css_text
        elif rel_kind == "child" and css_text != base_css_text:
            child_css = css_text

    extra_css_files = collect_extra_css_files(work_dir, base_dir, include_style_css=False)
    try:
        overlay = apply_overlay(
            live_html,
            changes,
            child_css=child_css,
            extra_css_files=extra_css_files,
            product_edits=product_edits,
        )
    except ValueError:
        return None, _fail("HtmlTooLarge", "Sidan överskrider storleksgränsen.")

    injected_css_texts: list[str] = []
    if child_css and overlay.injected_css_bytes > 0:
        injected_css_texts.append(child_css)
    for _lbl, css_body in extra_css_files:
        if css_body:
            injected_css_texts.append(css_body)

    shim_applied = False
    shim_selector_missing: str | None = None
    raw_shim = preview_shim if preview_shim is not None else _load_preview_shim(root)
    if raw_shim is not None:
        site_host = (urlparse(str(site.canonical_url or "")).hostname or "").lower()
        allowed_hosts = _allowed_site_hosts(site_host) | _STATIC_ASSET_HOSTS
        try:
            clean_shim = validate_preview_shim(raw_shim, allowed_hosts=allowed_hosts)
            shimmed_html, matched, shim_css_bytes = apply_preview_shim(
                overlay.html,
                selector=clean_shim["selector"],
                position=clean_shim["position"],
                sanitized_html=clean_shim["html"],
                shim_css=clean_shim["css"],
            )
        except ReviewError as exc:
            return None, _fail(exc.error_class, str(exc) or exc.error_class)
        except ValueError:
            return None, _fail("HtmlTooLarge", "Sidan överskrider storleksgränsen.")
        if matched:
            shim_applied = True
            shim_hunk = OverlayHunk(
                PREVIEW_OVERLAY_SHIM_FILE,
                "applied",
                clean_shim["selector"][:160],
                _excerpt([clean_shim["position"]]),
            )
            overlay = OverlayResult(
                html=shimmed_html,
                hunks=overlay.hunks + (shim_hunk,),
                injected_css_bytes=overlay.injected_css_bytes + shim_css_bytes,
                highlight_token=overlay.highlight_token,
            )
            if clean_shim["css"]:
                injected_css_texts.append(clean_shim["css"])
        else:
            shim_selector_missing = clean_shim["selector"]

    return (
        {
            "site": site,
            "plan": plan,
            "root": root,
            "clean_path": clean_path,
            "fetched": fetched,
            "live_html": live_html,
            "overlay": overlay,
            "mode": "live_overlay",
            "page_draft": None,
            "new_unpreviewed_files": new_unpreviewed_files,
            "injected_css_texts": injected_css_texts,
            "has_product_edits": bool(product_edits),
            "shim_applied": shim_applied,
            "shim_selector_missing": shim_selector_missing,
        },
        None,
    )


def _prepare_artifact_dir_and_baseline(
    plans_obj: Any,
    site_id: str,
    plan: dict[str, Any],
    artifact_dir: Path,
    *,
    clean_path: str,
    clean_full_page: bool,
    reuse_live_baseline: bool,
    is_standalone: bool,
) -> bool:
    if artifact_dir.is_symlink():
        raise ReviewError("PathRejected")
    artifact_dir.mkdir(parents=True, exist_ok=True)
    reused_baseline = False
    baseline_dir: Path | None = None
    if reuse_live_baseline and not is_standalone:
        baseline_dir = plans_obj._reusable_live_baseline_dir(
            site_id,
            plan,
            clean_path=clean_path,
            full_page=clean_full_page,
        )
    saved_live_bytes: dict[str, bytes] = {}
    if baseline_dir is not None:
        try:
            ld_bytes = (baseline_dir / "live-desktop.png").read_bytes()
            lm_bytes = (baseline_dir / "live-mobile.png").read_bytes()
            if ld_bytes[:8] == _PNG_MAGIC and lm_bytes[:8] == _PNG_MAGIC:
                saved_live_bytes["live-desktop.png"] = ld_bytes
                saved_live_bytes["live-mobile.png"] = lm_bytes
                reused_baseline = True
        except OSError:
            saved_live_bytes = {}
            reused_baseline = False

    for stale in list(artifact_dir.iterdir()):
        if (
            stale.name.startswith(("live-", "preview-", "change-", "focus-", "compare-"))
            and stale.suffix.lower() == ".png"
        ):
            try:
                if stale.is_file() or stale.is_symlink():
                    stale.unlink()
            except OSError:
                pass

    if reused_baseline:
        for name, raw_png in saved_live_bytes.items():
            (artifact_dir / name).write_bytes(raw_png)
    return reused_baseline


def _write_standalone_meta(artifact_dir: Path, draft_summary: dict[str, Any]) -> None:
    pv_json_path = artifact_dir / "preview.json"
    try:
        existing_meta = (
            json.loads(pv_json_path.read_text(encoding="utf-8"))
            if pv_json_path.is_file() and not pv_json_path.is_symlink()
            else {}
        )
        if not isinstance(existing_meta, dict):
            existing_meta = {}
        existing_meta["preview_kind"] = "standalone_page"
        existing_meta["synthetic_data"] = True
        existing_meta["page_draft"] = draft_summary
        pv_json_path.write_text(
            json.dumps(existing_meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except (OSError, json.JSONDecodeError, UnicodeError):
        pass


def _maybe_build_before_after_composite(
    artifact_dir: Path,
    plan_id: str,
    *,
    compute_diff: bool = False,
) -> tuple[bool, float | None]:
    """Build ``compare-desktop.png`` and optionally return ``pixel_diff_ratio`` in a single decode."""
    live_shot = artifact_dir / "live-desktop.png"
    after_shot: Path | None = None
    for cand_name in ("preview-desktop.png", "focus-desktop.png", "change-desktop.png"):
        cand_path = artifact_dir / cand_name
        if cand_path.is_file() and not cand_path.is_symlink():
            after_shot = cand_path
            break
    if not (live_shot.is_file() and not live_shot.is_symlink() and after_shot is not None):
        return False, None

    try:
        from ecom_ops.integrations.wp import png_composite as _png_comp
        from ecom_ops.integrations.wp_live_preview import build_comparison_composite

        if (
            compute_diff
            and after_shot.name == "preview-desktop.png"
            and build_comparison_composite is _png_comp.build_comparison_composite
        ):
            comp, ratio = _png_comp.build_composite_and_pixel_diff(
                live_shot,
                after_shot,
                artifact_dir / "compare-desktop.png",
                live_label="Före (Live)",
                preview_label=f"Efter ({plan_id})",
            )
            return comp is not None, ratio

        comp = build_comparison_composite(
            [("Före (Live)", live_shot), (f"Efter ({plan_id})", after_shot)],
            artifact_dir / "compare-desktop.png",
        )
        return comp is not None, None
    except Exception:
        return False, None


def live_preview(
    plans_obj: Any,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    path: str = "/",
    focus_section: str | None = None,
    focus_selector: str | None = None,
    focus_text: str | None = None,
    full_page: bool = False,
    reuse_live_baseline: bool = True,
    preview_shim: dict[str, Any] | None = None,
    mode: str = "full",
    viewports: list[str] | None = None,
) -> WpOpsResult:
    """Render a read-only live HTML overlay preview for a workspace without writing prod."""
    from ecom_ops.bot.dashboard_links import sandbox_preview_url
    from ecom_ops.integrations.wp_live_preview import (
        build_interactive_sandbox_html,
        capture_preview,
        validate_focus_options,
    )

    clean_mode = str(mode or "full").strip().lower()
    if clean_mode not in {"full", "quick"}:
        return _fail("InvalidToolArguments", "mode måste vara 'full' eller 'quick'.")
    is_quick = clean_mode == "quick"

    clean_viewports: list[str] | None = None
    if viewports is not None:
        if isinstance(viewports, (str, bytes)) or not isinstance(viewports, Sequence):
            return _fail("InvalidToolArguments", "viewports måste vara en lista med 'desktop'/'mobile'.")
        dedup_vp: list[str] = []
        for raw_vp in viewports:
            if not isinstance(raw_vp, str) or raw_vp.strip().lower() not in {"desktop", "mobile"}:
                return _fail("InvalidToolArguments", "viewports får endast innehålla 'desktop' eller 'mobile'.")
            vp_norm = raw_vp.strip().lower()
            if vp_norm not in dedup_vp:
                dedup_vp.append(vp_norm)
        if not dedup_vp:
            return _fail("InvalidToolArguments", "viewports får inte vara tom.")
        clean_viewports = dedup_vp

    try:
        clean_section, clean_selector, clean_text, clean_full_page = validate_focus_options(
            focus_section=focus_section,
            focus_selector=focus_selector,
            focus_text=focus_text,
            full_page=full_page,
        )
    except ReviewError as exc:
        return _fail(exc.error_class, exc.error_class)

    if preview_shim is not None:
        built, err = build_overlay_html(
            plans_obj,
            site_id,
            plan_id,
            actor=actor,
            path=path,
            use_cache=bool(reuse_live_baseline),
            preview_shim=preview_shim,
        )
    else:
        built, err = plans_obj.build_overlay_html(
            site_id,
            plan_id,
            actor=actor,
            path=path,
            use_cache=bool(reuse_live_baseline),
        )
    if err is not None or built is None:
        return err if err is not None else _fail("LivePreviewFailed", "Förhandsvisningen misslyckades.")

    site = built["site"]
    plan = built["plan"]
    root = built["root"]
    clean_path = built["clean_path"]
    fetched = built["fetched"]
    live_html = str(built.get("live_html") if "live_html" in built else (fetched.get("html") or ""))
    overlay = built["overlay"]
    mode = str(built.get("mode") or "")
    is_design_ref = mode == "design_reference" or bool(built.get("design_reference_only"))
    is_standalone = mode in {"standalone_page", "design_reference"}
    new_unpreviewed_files = list(built.get("new_unpreviewed_files") or [])
    injected_css_texts = [str(c) for c in (built.get("injected_css_texts") or []) if isinstance(c, str) and c]
    has_product_edits = bool(built.get("has_product_edits"))
    shim_applied = bool(built.get("shim_applied"))
    shim_selector_missing = built.get("shim_selector_missing")
    is_preflight_noop = bool(built.get("preflight_noop"))
    suggested_selectors = [
        str(s) for s in (built.get("suggested_selectors") or []) if isinstance(s, str) and s
    ][:6]
    forked_from = str(plan.get("forked_from") or "").strip() or None
    variant_group = str(plan.get("variant_group") or "").strip() or None

    secrets_list: list[str] = []
    try:
        bound_cred = bind_credential(site)
        if bound_cred.present and bound_cred.value:
            secrets_list.append(bound_cred.value)
    except Exception as exc:
        logger.debug("bind_credential failed while scrubbing preview: %s", type(exc).__name__)

    preview_route_path = f"/wp/{site_id}/reviews/{plan_id}/preview"
    preview_public_url = sandbox_preview_url(site_id, plan_id)
    hunk_excerpts = [
        scrub_secrets(
            {
                "path": h.path,
                "kind": h.kind,
                "old_excerpt": h.old_excerpt[:160],
                "new_excerpt": h.new_excerpt[:160],
            },
            secrets_list,
        )
        for h in overlay.hunks[:5]
    ]
    safe_token = scrub_secrets(overlay.highlight_token, secrets_list)

    if not is_standalone:
        noop_diag = evaluate_overlay_noop(
            live_html,
            overlay,
            new_unpreviewed_files=new_unpreviewed_files,
            has_product_edits=has_product_edits,
            shim_applied=shim_applied,
            shim_selector_missing=shim_selector_missing if isinstance(shim_selector_missing, str) else None,
        )
        if noop_diag["overlay_noop"]:
            noop_counts = noop_diag["counts"]
            noop_reason = noop_diag["preview_noop_reason"]
            noop_hint = str(noop_diag["preview_hint"] or "")
            if suggested_selectors:
                noop_hint = f"{noop_hint} Föreslagna selektorer: {', '.join(suggested_selectors[:5])}."
            noop_unpreviewed = noop_diag["new_unpreviewed_files"]
            requires_shim = noop_reason == "php_not_executed_in_static_overlay"
            plans_obj._audit(
                actor,
                plan,
                "wp_review_live_preview",
                True,
                live_calls=not is_preflight_noop,
                writes=False,
                path=clean_path,
                applied=noop_counts["applied"],
                unmatched=noop_counts["unmatched"],
                php_skipped=noop_counts["php_skipped"],
                css_bytes=overlay.injected_css_bytes,
                screenshots=0,
                focus_matched=False,
                full_page=clean_full_page,
                preview_html_ready=False,
                reused_baseline=False,
                standalone_page=False,
                overlay_noop=True,
                preflight_noop=is_preflight_noop,
                preview_noop_reason=noop_reason,
            )
            return _ok(
                "Ingen synlig ändring i statisk förhandsvisning — inga oförändrade skärmdumpar bifogas.",
                plan_id=plan_id,
                site_id=site_id,
                risk=str(plan.get("risk") or "low"),
                forked_from=forked_from,
                base_plan_id=forked_from,
                variant_group=variant_group,
                path=clean_path,
                preview_path=preview_route_path,
                preview_url=preview_public_url,
                preview_html_ready=False,
                reused_live_baseline=False,
                screenshots=[],
                screenshot_paths=[],
                focus_matched=False,
                focus_target=None,
                full_page=clean_full_page,
                render_mode=clean_mode,
                visual_health=None,
                visual_health_ok=True,
                needs_visual_fix=True,
                preview_rendered_changes=False,
                preview_noop_reason=noop_reason,
                preview_requires_shim=requires_shim,
                preflight_noop=is_preflight_noop,
                suggested_selectors=suggested_selectors,
                preview_hint=noop_hint,
                preview_mode="overlay_noop",
                preview_disclaimer=(
                    SHIM_DISCLAIMER_SV
                    if noop_reason == "php_not_executed_in_static_overlay"
                    else None
                ),
                new_unpreviewed_files=noop_unpreviewed,
                css_selector_match_counts={},
                keyframes_active=False,
                pixel_diff_ratio=None,
                pixel_diff_advisory=bool(reuse_live_baseline),
                self_check_image_path=None,
                synthetic_data=False,
                page_draft=None,
                overlay={
                    "counts": noop_counts,
                    "injected_css_bytes": overlay.injected_css_bytes,
                    "highlight_token": safe_token,
                    "hunks": hunk_excerpts,
                },
                blocked_counts={},
                preview_kind="live_overlay",
                live_calls=not is_preflight_noop,
                note=noop_hint,
            )

    page_draft = (
        built.get("page_draft")
        if is_standalone and isinstance(built.get("page_draft"), dict)
        else None
    )
    draft_summary: dict[str, Any] | None = None
    if page_draft is not None:
        draft_summary = {
            "slug": str(page_draft.get("slug") or ""),
            "title": str(page_draft.get("title") or ""),
            "page_type": str(page_draft.get("page_type") or "custom"),
            "shell_path": str(page_draft.get("shell_path") or "/"),
            "template_file": str(page_draft.get("template_file") or ""),
            "synthetic_data": True,
        }
        if not clean_selector and isinstance(page_draft.get("focus_selector"), str):
            raw_ds = page_draft["focus_selector"].strip()
            if raw_ds:
                with contextlib.suppress(ReviewError):
                    _, clean_selector, _, _ = validate_focus_options(focus_selector=raw_ds)

    artifact_dir = root / "artifacts"
    reused_baseline = _prepare_artifact_dir_and_baseline(
        plans_obj,
        site_id,
        plan,
        artifact_dir,
        clean_path=clean_path,
        clean_full_page=clean_full_page,
        reuse_live_baseline=(False if is_quick else reuse_live_baseline),
        is_standalone=is_standalone,
    )

    revisions_arg: list[tuple[str, str]] = (
        [("preview", overlay.html)]
        if (reused_baseline or is_standalone or is_quick)
        else [("live", live_html), ("preview", overlay.html)]
    )
    capture_optional: dict[str, Any] = {}
    if is_standalone:
        capture_optional["preview_kind_override"] = "standalone_page"
        if draft_summary is not None:
            capture_optional["extra_preview_meta"] = {
                "synthetic_data": True,
                "page_draft": draft_summary,
            }
    elif reused_baseline or is_quick:
        capture_optional["preview_kind_override"] = "live_overlay"

    effective_viewports = clean_viewports if clean_viewports is not None else (["desktop"] if is_quick else None)
    if effective_viewports is not None:
        capture_optional["viewports"] = effective_viewports
    if is_quick:
        capture_optional["skip_visible_focus_crop"] = True

    extracted_css_selectors: list[str] = []
    if injected_css_texts:
        seen_sels: set[str] = set()
        for css_body in injected_css_texts:
            for sel in _extract_css_selectors(css_body, max_selectors=30):
                if sel not in seen_sels:
                    seen_sels.add(sel)
                    extracted_css_selectors.append(sel)
                if len(extracted_css_selectors) >= 30:
                    break
            if len(extracted_css_selectors) >= 30:
                break
        if extracted_css_selectors:
            capture_optional["css_selectors_for_count"] = extracted_css_selectors

    try:
        rendered = _call_with_supported_kwargs(
            capture_preview,
            site,
            optional_kwargs=capture_optional,
            path=clean_path,
            artifact_dir=artifact_dir,
            revisions=revisions_arg,
            highlight_token=overlay.highlight_token,
            focus_section=clean_section,
            focus_selector=clean_selector,
            focus_text=clean_text,
            full_page=clean_full_page,
            target_url=str(fetched.get("final_url") or "") or None,
        )
    except ReviewError as exc:
        return _fail(exc.error_class, exc.error_class)

    if is_standalone and not is_design_ref and draft_summary is not None:
        _write_standalone_meta(artifact_dir, draft_summary)

    # Persist freshly rendered live baseline PNGs into cross-plan cache for sibling plans.
    if not is_standalone and not is_quick and not reused_baseline:
        baseline_host = (urlparse(str(site.canonical_url or "")).hostname or "").strip().lower().rstrip(".")
        _save_shared_live_baseline(
            plans_obj.data_dir,
            site_id,
            artifact_dir,
            clean_path=clean_path,
            full_page=clean_full_page,
            site_host=baseline_host,
        )

    precomputed_pixel_diff: float | None = None
    if not is_standalone and not is_quick:
        _built_comp, precomputed_pixel_diff = _maybe_build_before_after_composite(
            artifact_dir, plan_id, compute_diff=True
        )

    preferred_order = (
        (
            "compare-desktop.png",
            "preview-desktop.png",
            "preview-mobile.png",
            "focus-desktop.png",
            "focus-mobile.png",
            "change-desktop.png",
            "change-mobile.png",
        )
        if is_standalone
        else (
            "compare-desktop.png",
            "change-desktop.png",
            "change-mobile.png",
            "focus-desktop.png",
            "focus-mobile.png",
            "preview-desktop.png",
            "preview-mobile.png",
            "live-desktop.png",
            "live-mobile.png",
        )
    )
    available = set(list_artifact_pngs(artifact_dir))
    ordered_shots = [name for name in preferred_order if name in available]
    counts = {
        kind_name: sum(1 for h in overlay.hunks if h.kind == kind_name)
        for kind_name in ("applied", "unmatched", "php_skipped", "insert_unanchored")
    }

    display_path = (
        f"/{draft_summary['slug'].strip('/')}/"
        if (is_standalone and draft_summary and draft_summary.get("slug"))
        else clean_path
    )
    sb_optional = {"standalone_page": True, "synthetic_data": True} if is_standalone else None
    interactive_html = _call_with_supported_kwargs(
        build_interactive_sandbox_html,
        overlay.html,
        optional_kwargs=sb_optional,
        site_canonical_url=str(site.canonical_url or ""),
        site_id=site_id,
        plan_id=plan_id,
        path=display_path,
        highlight_token=overlay.highlight_token,
        focus_text=clean_text,
        focus_selector=clean_selector,
    )
    if secrets_list:
        scrubbed_html = scrub_secrets(interactive_html, secrets_list)
        if isinstance(scrubbed_html, str):
            interactive_html = scrubbed_html
    preview_html_path = artifact_dir / "preview.html"
    if preview_html_path.is_symlink():
        preview_html_path.unlink()
    preview_html_path.write_text(interactive_html, encoding="utf-8")

    if display_path or clean_selector or (is_standalone and draft_summary is not None):
        with plans_obj._locks(site_id, plan_id):
            fresh = plans_obj._row(site_id, plan_id)
            if fresh is not None and plans_obj._fresh(fresh, allow_superseded_read=True) is None:
                meta_changed = False
                if display_path and str(fresh.get("preview_path") or "") != display_path:
                    fresh["preview_path"] = display_path
                    meta_changed = True
                if clean_selector and str(fresh.get("focus_selector") or "") != clean_selector:
                    fresh["focus_selector"] = clean_selector
                    meta_changed = True
                if (
                    is_standalone
                    and not is_design_ref
                    and draft_summary is not None
                    and fresh.get("page_draft") != draft_summary
                ):
                    fresh["page_draft"] = draft_summary
                    meta_changed = True
                if meta_changed:
                    plans_obj._replace(fresh)
                    write_manifest(root, fresh)
                plan = fresh

    safe_blocked = scrub_secrets(rendered.get("blocked_counts") or {}, secrets_list)
    safe_focus_target = scrub_secrets(rendered.get("focus_target"), secrets_list)
    raw_vh = rendered.get("visual_health")
    safe_visual_health = scrub_secrets(raw_vh, secrets_list) if isinstance(raw_vh, dict) else None
    focus_matched = bool(rendered.get("focus_matched"))

    cdp_css_counts = rendered.get("css_selector_match_counts")
    if isinstance(cdp_css_counts, dict) and extracted_css_selectors:
        css_selector_match_counts = {
            str(k): int(v) for k, v in cdp_css_counts.items() if isinstance(k, str) and isinstance(v, (int, float))
        }
    else:
        css_selector_match_counts = count_css_selector_matches(overlay.html, injected_css_texts)
    keyframes_active = has_active_keyframes(injected_css_texts)
    if is_standalone or is_quick:
        pixel_diff_ratio = None
    elif precomputed_pixel_diff is not None:
        pixel_diff_ratio = precomputed_pixel_diff
    else:
        pixel_diff_ratio = compute_pixel_diff_ratio(
            artifact_dir / "live-desktop.png", artifact_dir / "preview-desktop.png"
        )
    pixel_diff_advisory = bool(reuse_live_baseline)
    visual_health_ok = _evaluate_visual_health_ok(safe_visual_health)
    preview_rendered_changes = True
    needs_visual_fix = (not preview_rendered_changes) or (not visual_health_ok)
    self_check_rel = self_check_image_relpath(site_id, plan_id, artifact_dir, ordered_shots)
    preview_mode = (
        "design_reference"
        if is_design_ref
        else (
            "standalone_page"
            if is_standalone
            else ("sandbox_html_css_shim" if shim_applied else "live_overlay")
        )
    )
    preview_disclaimer = (
        "Visuell designreferens endast: ej kopplad till live WooCommerce-order eller deployerbar page_draft.json."
        if is_design_ref
        else (
            SHIM_DISCLAIMER_SV
            if shim_applied
            else (
                SHIM_DISCLAIMER_SV
                if (not is_standalone and (counts["php_skipped"] > 0 or bool(new_unpreviewed_files)))
                else None
            )
        )
    )
    preview_hint: str | None = None
    if not visual_health_ok:
        preview_hint = (
            "Visuell hälsokontroll rapporterade varningar (se visual_health). "
            "Justera CSS/layout i arbetsytan och kör wp_preview_page igen."
        )
    elif css_selector_match_counts and all(v == 0 for v in css_selector_match_counts.values()):
        preview_hint = (
            "Alla injicerade CSS-selektorer matchade 0 element i sidans DOM. "
            "Inspektera verkliga selektorer med wp_fetch_page_html eller wp_inspect_element."
        )

    plans_obj._audit(
        actor,
        plan,
        "wp_review_live_preview",
        True,
        live_calls=True,
        writes=False,
        path=display_path,
        applied=counts["applied"],
        unmatched=counts["unmatched"],
        php_skipped=counts["php_skipped"],
        css_bytes=overlay.injected_css_bytes,
        screenshots=len(ordered_shots),
        focus_matched=focus_matched,
        full_page=clean_full_page,
        render_mode=clean_mode,
        preview_html_ready=True,
        reused_baseline=reused_baseline,
        standalone_page=is_standalone,
        preview_mode=preview_mode,
        pixel_diff_ratio=pixel_diff_ratio,
        keyframes_active=keyframes_active,
        visual_health_ok=visual_health_ok,
    )
    return _ok(
        "Förhandsvisning av ny sida skapad i sandlådan."
        if is_standalone
        else (
            "HTML/CSS-förhandsvisning skapad i sandlådan (PHP ej exekverad)."
            if shim_applied
            else "Live-förhandsvisning skapad."
        ),
        plan_id=plan_id,
        site_id=site_id,
        risk=str(plan.get("risk") or "low"),
        forked_from=forked_from,
        base_plan_id=forked_from,
        variant_group=variant_group,
        path=display_path,
        preview_path=preview_route_path,
        preview_url=preview_public_url,
        preview_html_ready=True,
        reused_live_baseline=reused_baseline,
        screenshots=ordered_shots,
        screenshot_paths=[str(artifact_dir / name) for name in ordered_shots],
        focus_matched=focus_matched,
        focus_target=safe_focus_target,
        full_page=clean_full_page,
        render_mode=clean_mode,
        visual_health=safe_visual_health,
        visual_health_ok=visual_health_ok,
        needs_visual_fix=needs_visual_fix,
        preview_rendered_changes=preview_rendered_changes,
        preview_noop_reason=None,
        preview_hint=preview_hint,
        preview_mode=preview_mode,
        preview_disclaimer=preview_disclaimer,
        new_unpreviewed_files=new_unpreviewed_files,
        css_selector_match_counts=css_selector_match_counts,
        keyframes_active=keyframes_active,
        pixel_diff_ratio=pixel_diff_ratio,
        pixel_diff_advisory=pixel_diff_advisory,
        self_check_image_path=self_check_rel,
        synthetic_data=is_standalone,
        design_reference_only=is_design_ref,
        deliverable=not is_design_ref,
        render_verified=False if is_design_ref else None,
        page_draft=None if is_design_ref else draft_summary,
        overlay={
            "counts": counts,
            "injected_css_bytes": overlay.injected_css_bytes,
            "highlight_token": safe_token,
            "hunks": hunk_excerpts,
        },
        blocked_counts=safe_blocked,
        preview_kind=(
            "design_reference"
            if is_design_ref
            else ("standalone_page" if is_standalone else "live_overlay")
        ),
        live_calls=True,
        note=(
            "Visuell designreferens i sandlådans skal (ej deployerbar WooCommerce-kod eller riktig orderrendering)."
            if is_design_ref
            else (
                "Sandlådeförhandsvisning av ny sida inbäddad i sajtens riktiga skal (header/footer/CSS) "
                "med syntetisk exempeldata — inga ändringar på staging eller live."
                if is_standalone
                else (
                    f"{SHIM_DISCLAIMER_SV}. Sandlådeshim applicerad på live-HTML — inga ändringar på staging eller live."
                    if shim_applied
                    else "Förhandsvisning = live-HTML från sajten (GET, utan cookies) + statiska "
                    "mallfragment/CSS från arbetsytan. PHP-logik körs inte."
                )
            )
        ),
    )


def build_variant_comparison(
    data_dir: Path,
    site_id: str,
    plan_ids: list[str] | tuple[str, ...],
) -> Path | None:
    """Build a side-by-side ``compare-desktop.png`` across 2–4 previewed variants."""
    from ecom_ops.integrations.wp_live_preview import build_comparison_composite

    unique_ids: list[str] = []
    for pid in plan_ids:
        clean_pid = str(pid or "").strip()
        if clean_pid and PLAN_ID.fullmatch(clean_pid) and clean_pid not in unique_ids:
            unique_ids.append(clean_pid)
    if len(unique_ids) < 2:
        return None

    panels: list[tuple[str, Path]] = []
    latest_artifact_dir: Path | None = None
    for idx, pid in enumerate(unique_ids[:4], start=1):
        try:
            root = workspace_root(data_dir, site_id, pid)
        except ReviewError:
            continue
        art_dir = root / "artifacts"
        if not art_dir.is_dir():
            continue
        chosen: Path | None = None
        for cand in ("focus-desktop.png", "change-desktop.png", "preview-desktop.png", "work-desktop.png"):
            p = art_dir / cand
            if p.is_file() and not p.is_symlink():
                chosen = p
                break
        if chosen is not None:
            panels.append((f"Förslag {idx} ({pid})", chosen))
            latest_artifact_dir = art_dir
    if len(panels) < 2 or latest_artifact_dir is None:
        return None
    return build_comparison_composite(panels, latest_artifact_dir / "compare-desktop.png")


def artifact_file(
    plans_obj: Any,
    site_id: str,
    plan_id: str,
    name: str,
    *,
    actor: str,
) -> tuple[Path | None, WpOpsResult | None]:
    denied = plans_obj._need(
        actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_review_artifact"
    )
    if denied is not None:
        return None, denied
    if not PLAN_ID.fullmatch(plan_id) or not _ARTIFACT_PNG.fullmatch(name):
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    plan = plans_obj._row(site_id, plan_id)
    if plan is None:
        return None, _fail("UnknownPlan", "Okänd plan.")
    try:
        ws_root = workspace_root(plans_obj.data_dir, site_id, plan_id)
    except ReviewError:
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    raw_art = ws_root / "artifacts"
    if raw_art.is_symlink() or not raw_art.is_dir():
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    art_dir = raw_art.resolve()
    if art_dir.parent != ws_root.resolve():
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    raw_candidate = art_dir / name
    if raw_candidate.is_symlink():
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    candidate = raw_candidate.resolve()
    if candidate.parent != art_dir or candidate.is_symlink() or not candidate.is_file():
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    try:
        with candidate.open("rb") as fh:
            magic = fh.read(len(_PNG_MAGIC))
    except OSError:
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    if magic != _PNG_MAGIC:
        return None, _fail("ArtifactNotFound", "Okänd artefakt.")
    return candidate, None


__all__ = [
    "PREVIEW_OVERLAY_SHIM_FILE",
    "SHIM_DISCLAIMER_SV",
    "_call_with_supported_kwargs",
    "_load_page_draft",
    "_load_preview_shim",
    "_load_product_edits",
    "artifact_file",
    "build_overlay_html",
    "build_variant_comparison",
    "collect_extra_css_files",
    "compute_pixel_diff_ratio",
    "list_artifact_pngs",
    "live_preview",
    "load_workspace_json",
    "read_page_draft_meta",
    "read_preview_meta",
    "resolve_safe_preview_html_path",
    "resolve_self_check_image_path",
    "reusable_live_baseline_dir",
    "safe_preview_html_path",
    "save_preview_shim",
    "self_check_image_relpath",
    "validate_preview_shim",
]
