"""Visual & PDF Norwegian-text asset scanner producing ``media_localization_manifest``."""

from __future__ import annotations

import csv
import io
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"})
_PDF_EXTS = frozenset({".pdf"})

_TEXT_ASSET_FILENAME_RE = re.compile(
    r"(?:"
    r"banner|hero|badge|trust|garanti|frakt|gratis|vipps|klarna|posten|bring|"
    r"angrerett|reklamasjon|retur|levering|montering|installasjon|guide|"
    r"manual|bruksanvisning|veiledning|brosjyre|kampanje|tilbud|salg|"
    r"skjerm|infographic|diagram|oversikt|forside|logo-no|norge"
    r")",
    re.I,
)
_NO_METADATA_RE = re.compile(
    r"\b(?:"
    r"frakt|garanti|vipps|posten|bring|levering|leveranse|montering|"
    r"bruksanvisning|veiledning|skjerm|handlekurv|angrerett|reklamasjon|"
    r"norsk|norge|azom\.no|5\s*års|rask|enkel|tilbud|salg"
    r")\b",
    re.I,
)


@dataclass(frozen=True)
class AssetScanItem:
    asset_id: str
    path_or_url: str
    filename: str
    asset_kind: str  # "pdf" | "image" | "svg"
    priority: str  # "high" | "medium" | "low"
    reasons: tuple[str, ...] = field(default_factory=tuple)
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    recommended_action: str = "human_review"

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "path_or_url": self.path_or_url,
            "filename": self.filename,
            "asset_kind": self.asset_kind,
            "priority": self.priority,
            "reasons": list(self.reasons),
            "width": self.width,
            "height": self.height,
            "size_bytes": self.size_bytes,
            "recommended_action": self.recommended_action,
        }


def _probe_image_dims(path: Path) -> tuple[int | None, int | None]:
    """Read image dimensions using pure-Python binary header checks (with optional Pillow fallback)."""
    ext = path.suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return None, None
    try:
        head = path.read_bytes()[:64]
    except OSError:
        return None, None
    # PNG: 8-byte signature + IHDR length/type + 4-byte width + 4-byte height
    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        w, h = struct.unpack(">II", head[16:24])
        return int(w), int(h)
    # GIF87a / GIF89a
    if len(head) >= 10 and head[:6] in {b"GIF87a", b"GIF89a"}:
        w, h = struct.unpack("<HH", head[6:10])
        return int(w), int(h)
    # Optional Pillow fallback for JPEG/WEBP when installed
    try:
        from PIL import Image

        with Image.open(path) as img:
            return int(img.width), int(img.height)
    except Exception:
        return None, None


def _classify_asset(
    *,
    asset_id: str,
    path_or_url: str,
    filename: str,
    mime_type: str = "",
    alt_text: str = "",
    title: str = "",
    caption: str = "",
    width: int | None = None,
    height: int | None = None,
    size_bytes: int | None = None,
) -> AssetScanItem | None:
    ext = Path(filename).suffix.lower()
    mime = str(mime_type or "").lower()
    is_pdf = ext in _PDF_EXTS or mime == "application/pdf"
    is_svg = ext == ".svg" or "svg" in mime
    is_img = ext in _IMAGE_EXTS or mime.startswith("image/")
    if not (is_pdf or is_img):
        return None

    reasons: list[str] = []
    meta_blob = " ".join(part for part in (filename, title, alt_text, caption) if part)

    if is_pdf:
        reasons.append("pdf_document_may_contain_norwegian_manual_or_terms")
    if is_svg:
        reasons.append("svg_vector_may_contain_embedded_text_nodes")
    if _TEXT_ASSET_FILENAME_RE.search(filename):
        reasons.append("filename_matches_text_bearing_graphic_or_badge")
    no_hits = [m.group(0).lower() for m in _NO_METADATA_RE.finditer(meta_blob)]
    if no_hits:
        reasons.append("norwegian_keywords:" + ",".join(sorted(set(no_hits))[:6]))

    # Wide banner aspect ratio heuristic (typical storefront hero/trust bars)
    if width and height and width >= 600 and (width / max(1, height)) >= 2.2:
        reasons.append(f"wide_banner_aspect:{width}x{height}")

    if not reasons:
        return None

    if is_pdf or any(r.startswith("norwegian_keywords:") for r in reasons):
        priority = "high"
        action = "recreate_or_translate_asset_for_dk"
    elif "filename_matches_text_bearing_graphic_or_badge" in reasons or is_svg:
        priority = "medium"
        action = "inspect_for_baked_in_norwegian_text"
    else:
        priority = "low"
        action = "spot_check_banner_overlay"

    asset_kind = "pdf" if is_pdf else ("svg" if is_svg else "image")
    return AssetScanItem(
        asset_id=asset_id,
        path_or_url=path_or_url,
        filename=filename,
        asset_kind=asset_kind,
        priority=priority,
        reasons=tuple(reasons),
        width=width,
        height=height,
        size_bytes=size_bytes,
        recommended_action=action,
    )


def scan_media_records(
    media_records: Sequence[dict[str, Any]],
    *,
    site_id: str = "azom-no",
) -> dict[str, Any]:
    """Scan WordPress media records (e.g. from ``wp/v2/media`` or Bridge) for text-bearing assets."""
    flagged: list[AssetScanItem] = []
    for idx, rec in enumerate(media_records):
        if not isinstance(rec, dict):
            continue
        url = str(rec.get("source_url") or rec.get("url") or rec.get("path") or "").strip()
        filename = str(rec.get("filename") or (url.rsplit("/", 1)[-1] if url else f"media_{idx}"))
        mid = str(rec.get("id") or rec.get("media_id") or f"media-{idx}")
        details = rec.get("media_details") if isinstance(rec.get("media_details"), dict) else {}
        w = rec.get("width") or details.get("width")
        h = rec.get("height") or details.get("height")
        item = _classify_asset(
            asset_id=mid,
            path_or_url=url or filename,
            filename=filename,
            mime_type=str(rec.get("mime_type") or ""),
            alt_text=str(rec.get("alt_text") or ""),
            title=str(rec.get("title") or ""),
            caption=str(rec.get("caption") or ""),
            width=int(w) if isinstance(w, int) else None,
            height=int(h) if isinstance(h, int) else None,
            size_bytes=int(rec["size_bytes"]) if isinstance(rec.get("size_bytes"), int) else None,
        )
        if item is not None:
            flagged.append(item)
    return _build_manifest(site_id=site_id, total_scanned=len(media_records), flagged=flagged)


def scan_directory_assets(
    root_dir: Path,
    *,
    site_id: str = "azom-no",
    max_files: int = 2000,
) -> dict[str, Any]:
    """Scan a local uploads/theme directory for PDFs and likely Norwegian-text graphics."""
    base = Path(root_dir)
    if not base.is_dir():
        return _build_manifest(site_id=site_id, total_scanned=0, flagged=[])

    scanned = 0
    flagged: list[AssetScanItem] = []
    for path in sorted(base.rglob("*")):
        if scanned >= max_files:
            break
        if path.is_symlink() or not path.is_file():
            continue
        ext = path.suffix.lower()
        if ext not in _IMAGE_EXTS and ext not in _PDF_EXTS:
            continue
        scanned += 1
        rel = path.relative_to(base).as_posix()
        w, h = _probe_image_dims(path)
        try:
            size_b = int(path.stat().st_size)
        except OSError:
            size_b = None
        item = _classify_asset(
            asset_id=f"file-{scanned}",
            path_or_url=rel,
            filename=path.name,
            width=w,
            height=h,
            size_bytes=size_b,
        )
        if item is not None:
            flagged.append(item)

    return _build_manifest(site_id=site_id, total_scanned=scanned, flagged=flagged)


def _build_manifest(
    *,
    site_id: str,
    total_scanned: int,
    flagged: list[AssetScanItem],
) -> dict[str, Any]:
    prio_rank = {"high": 0, "medium": 1, "low": 2}
    ordered = sorted(flagged, key=lambda it: (prio_rank.get(it.priority, 9), it.filename))
    counts = {
        "high": sum(1 for it in ordered if it.priority == "high"),
        "medium": sum(1 for it in ordered if it.priority == "medium"),
        "low": sum(1 for it in ordered if it.priority == "low"),
        "pdfs": sum(1 for it in ordered if it.asset_kind == "pdf"),
        "images": sum(1 for it in ordered if it.asset_kind in {"image", "svg"}),
    }
    return {
        "manifest_kind": "media_localization_manifest",
        "site_id": site_id,
        "total_scanned": total_scanned,
        "flagged_count": len(ordered),
        "counts": counts,
        "items": [it.to_dict() for it in ordered],
    }


def export_manifest_csv(manifest: dict[str, Any]) -> str:
    """Serialize ``media_localization_manifest`` to formula-safe CSV for human designers."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "asset_id",
            "priority",
            "asset_kind",
            "filename",
            "path_or_url",
            "dimensions",
            "reasons",
            "recommended_action",
        ]
    )
    for row in manifest.get("items") or []:
        dims = f"{row['width']}x{row['height']}" if row.get("width") and row.get("height") else ""
        cells = [
            str(row.get("asset_id") or ""),
            str(row.get("priority") or ""),
            str(row.get("asset_kind") or ""),
            str(row.get("filename") or ""),
            str(row.get("path_or_url") or ""),
            dims,
            "; ".join(row.get("reasons") or []),
            str(row.get("recommended_action") or ""),
        ]
        safe = [("'" + c if c and c[0] in ("=", "+", "-", "@") else c) for c in cells]
        writer.writerow(safe)
    return buf.getvalue()
