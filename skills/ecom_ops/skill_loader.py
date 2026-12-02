"""Path-safe progressive loader and frontmatter cache for ``skills/*/SKILL.md``.

Zero network I/O, zero subprocess calls, and strict path-containment inside the
repository's ``skills/`` directory (or an explicit ``skills_root`` override).
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DEFAULT_MAX_CHARS = 12_000
_DEFAULT_SKILLS_ROOT = Path(__file__).resolve().parents[1]

_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_UNTRUSTED_LINE_RE = re.compile(r"(?im)^\s*<<<\s*(?:END_)?UNTRUSTED_[A-Z0-9_]+[^>]*>>>\s*$")
_BIDI_AND_NULL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")

_CACHE_LOCK = threading.RLock()
# Key: (resolved_root_str, skill_name) -> (mtime_ns, size, parsed_record)
_SKILL_CACHE: dict[tuple[str, str], tuple[int, int, dict[str, Any]]] = {}


def clear_skill_cache() -> None:
    """Clear the in-memory parsed ``SKILL.md`` cache."""
    with _CACHE_LOCK:
        _SKILL_CACHE.clear()


def _unquote_scalar(raw: str) -> Any:
    val = raw.strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        return val[1:-1]
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    return val


def _sanitize_skill_body(text: str) -> str:
    """Strip control/bidi characters and any spoofed untrusted-data delimiter lines."""
    cleaned = _BIDI_AND_NULL_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [line for line in cleaned.split("\n") if not _UNTRUSTED_LINE_RE.match(line)]
    return "\n".join(lines).strip()


def parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    """Parse lightweight YAML frontmatter from ``SKILL.md`` and return ``(meta, body)``."""
    text = (raw_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---\n"):
        return {}, text.strip()

    lines = text.split("\n")
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text.strip()

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).strip()
    meta: dict[str, Any] = {}

    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = _FRONTMATTER_KEY_RE.match(line)
        if not match:
            i += 1
            continue
        key = match.group(1).strip()
        rest = match.group(2).strip()

        if rest in {">", ">-", "|", "|-"}:
            folded = rest.startswith(">")
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    block_lines.append("")
                    i += 1
                    continue
                if nxt[0] in {" ", "\t"}:
                    block_lines.append(nxt.strip())
                    i += 1
                    continue
                break
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            if folded:
                paragraphs: list[str] = []
                buf: list[str] = []
                for blk in block_lines:
                    if blk == "":
                        if buf:
                            paragraphs.append(" ".join(buf))
                            buf = []
                    else:
                        buf.append(blk)
                if buf:
                    paragraphs.append(" ".join(buf))
                meta[key] = "\n\n".join(paragraphs).strip()
            else:
                meta[key] = "\n".join(block_lines).strip()
            continue

        if rest == "":
            # Optional simple YAML list items (`- value`)
            items: list[Any] = []
            j = i + 1
            while j < len(fm_lines):
                nxt = fm_lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                if re.match(r"^\s*-\s+(.+)$", nxt):
                    item_raw = re.match(r"^\s*-\s+(.+)$", nxt).group(1)  # type: ignore[union-attr]
                    items.append(_unquote_scalar(item_raw))
                    j += 1
                    continue
                break
            if items:
                meta[key] = items
                i = j
            else:
                meta[key] = ""
                i += 1
            continue

        if rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1].strip()
            meta[key] = [_unquote_scalar(part) for part in inner.split(",") if part.strip()] if inner else []
        else:
            meta[key] = _unquote_scalar(rest)
        i += 1

    return meta, body


def _resolve_root(skills_root: Path | None) -> Path:
    root = skills_root if skills_root is not None else _DEFAULT_SKILLS_ROOT
    return root.resolve()


def _resolve_skill_file(name: str, root: Path) -> tuple[str | None, Path | None, str | None]:
    clean = str(name or "").strip().lower()
    if not clean or not SKILL_NAME_RE.fullmatch(clean):
        return None, None, "InvalidSkillName"
    if not root.is_dir():
        return clean, None, "UnknownSkill"

    skill_dir = root / clean
    skill_file = skill_dir / "SKILL.md"
    if skill_dir.is_symlink() or skill_file.is_symlink():
        return clean, None, "InvalidSkillName"
    try:
        resolved_dir = skill_dir.resolve()
        resolved_file = skill_file.resolve()
    except OSError:
        return clean, None, "UnknownSkill"

    if not resolved_dir.is_relative_to(root) or resolved_dir.parent != root:
        return clean, None, "InvalidSkillName"
    if not resolved_file.is_relative_to(resolved_dir) or resolved_file.parent != resolved_dir:
        return clean, None, "InvalidSkillName"
    if not resolved_file.is_file():
        return clean, None, "UnknownSkill"
    return clean, resolved_file, None


def _load_parsed_skill(clean_name: str, skill_file: Path, root: Path) -> dict[str, Any]:
    stat = skill_file.stat()
    cache_key = (str(root), clean_name)
    with _CACHE_LOCK:
        cached = _SKILL_CACHE.get(cache_key)
        if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]

    raw_text = skill_file.read_text(encoding="utf-8")
    frontmatter, raw_body = parse_frontmatter(raw_text)
    body = _sanitize_skill_body(raw_body)
    skill_name = str(frontmatter.get("name") or clean_name).strip() or clean_name
    description = str(frontmatter.get("description") or "").strip()
    version = str(frontmatter.get("version") or "").strip()

    record: dict[str, Any] = {
        "name": skill_name,
        "dir_name": clean_name,
        "description": description,
        "version": version,
        "frontmatter": dict(frontmatter),
        "body": body,
        "total_chars": len(body),
    }
    with _CACHE_LOCK:
        _SKILL_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, record)
    return record


def list_skills(*, skills_root: Path | None = None) -> list[dict[str, Any]]:
    """Return sorted frontmatter metadata for all valid ``skills/*/SKILL.md`` entries."""
    root = _resolve_root(skills_root)
    if not root.is_dir():
        return []

    entries: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.is_symlink() or not child.is_dir():
            continue
        clean, skill_file, err = _resolve_skill_file(child.name, root)
        if err is not None or clean is None or skill_file is None:
            continue
        try:
            rec = _load_parsed_skill(clean, skill_file, root)
        except OSError:
            continue
        entries.append(
            {
                "name": rec["name"],
                "description": rec["description"],
                "version": rec["version"],
                "total_chars": rec["total_chars"],
            }
        )
    entries.sort(key=lambda item: str(item["name"]))
    return entries


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    marker = "\n...[truncated]"
    if max_chars <= len(marker) + 8:
        return text[:max_chars], True
    budget = max_chars - len(marker)
    cut = text[:budget]
    nl = cut.rfind("\n")
    if nl > budget // 2:
        cut = cut[:nl]
    cut = cut.rstrip()
    return f"{cut}{marker}", True


def get_skill(
    name: str,
    *,
    max_chars: int | None = DEFAULT_MAX_CHARS,
    skills_root: Path | None = None,
) -> dict[str, Any]:
    """Load one ``SKILL.md`` by name with path-safety, caching, and bounded truncation."""
    root = _resolve_root(skills_root)
    clean, skill_file, err = _resolve_skill_file(name, root)
    if err is not None or clean is None or skill_file is None:
        available = [item["name"] for item in list_skills(skills_root=root)]
        err_class = err or "UnknownSkill"
        msg = (
            f"Ogiltigt skill-namn: {name!r}"
            if err_class == "InvalidSkillName"
            else f"Okänd skill: {name!r}"
        )
        return {
            "ok": False,
            "error_class": err_class,
            "error": msg,
            "available_skills": available,
        }

    rec = _load_parsed_skill(clean, skill_file, root)
    body: str = rec["body"]
    total_chars: int = rec["total_chars"]

    if max_chars is None:
        content = body
        truncated = False
    else:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValueError("max_chars must be a positive integer or None")
        content, truncated = _truncate_text(body, max_chars)

    return {
        "ok": True,
        "skill": rec["name"],
        "name": rec["name"],
        "description": rec["description"],
        "version": rec["version"],
        "frontmatter": dict(rec["frontmatter"]),
        "content": content,
        "truncated": truncated,
        "total_chars": total_chars,
        "returned_chars": len(content),
    }


__all__ = [
    "DEFAULT_MAX_CHARS",
    "SKILL_NAME_RE",
    "clear_skill_cache",
    "get_skill",
    "list_skills",
    "parse_frontmatter",
]
