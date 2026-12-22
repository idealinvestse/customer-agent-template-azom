"""Build the standalone, reproducible production ZIP from an explicit runtime allowlist."""

from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SLUG = "azom-mekede"
PLUGIN = ROOT / "wordpress-plugin" / SLUG
RUNTIME = (
    "azom-mekede.php",
    "assets/studio.css",
    "assets/studio.js",
    "assets/editor.css",
    "assets/editor.js",
    "assets/workbench.css",
    "assets/workbench.js",
    *(
        f"includes/{name}.php"
        for name in (
            "AI",
            "AICopy",
            "Admin",
            "Budget",
            "Catalogue",
            "ChatStream",
            "Codex",
            "Command",
            "Connection",
            "Editor",
            "Fetch",
            "Identity",
            "Media",
            "Pairing",
            "Pricing",
            "Settings",
            "Source",
            "Store",
            "Studio",
            "Views",
            "Woo",
            "Workbench",
            "Worker",
        )
    ),
    *(
        f"views/{name}.php"
        for name in (
            "catalogue",
            "compare",
            "connection",
            "events",
            "pricing",
            "product",
            "queue",
            "review",
            "settings",
        )
    ),
)


def build(directory: Path) -> Path:
    """Do not ship tests, fixtures, private working files, source photos or local credentials."""
    header = (PLUGIN / RUNTIME[0]).read_text(encoding="utf-8")
    version = re.search(r"^ \* Version: (\d+\.\d+\.\d+)$", header, re.MULTILINE)
    if not version or f"const VERSION = '{version[1]}';" not in header:
        raise ValueError("Inconsistent plugin version")
    directory.mkdir(exist_ok=True, parents=True)
    artifact = directory / f"{SLUG}-{version[1]}.zip"
    with zipfile.ZipFile(artifact, mode="w") as archive:
        for relative in RUNTIME:
            source = PLUGIN / relative
            if source.is_symlink() or source.resolve() != source:
                raise ValueError(f"Unexpected symlink in {relative}")
            data = source.read_bytes().replace(b"\r\n", b"\n")
            data.decode("utf-8", "strict")
            if re.search(rb"sk-[\w-]{25,}|BEGIN .*PRIVATE KEY", data):
                raise ValueError(f"Potential credential in {relative}")
            member = zipfile.ZipInfo(f"{SLUG}/{relative}", (2026, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            archive.writestr(member, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    artifact.with_suffix(".zip.sha256").write_text(
        f"{digest}  {artifact.name}\n", encoding="ascii", newline="\n"
    )
    return artifact


if __name__ == "__main__":
    print(build(ROOT / "dist" / SLUG))
