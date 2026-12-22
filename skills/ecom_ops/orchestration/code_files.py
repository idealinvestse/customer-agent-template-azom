"""Bounded edits in a verified session worktree. No Git, model or subprocess access."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import xml.etree.ElementTree as ET
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from ecom_ops.security import collect_env_secret_values
from ecom_ops.wp_ops.file_paths import sensitive_relative

from .repositories import Roots
from .state import MissionError

MAX_FILES = 32
_MAX_BYTES = 256 * 1024
_MAX_TOTAL = 1024 * 1024
MEDIA_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".woff", ".woff2", ".svg"})
_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}")
_DEVICE = re.compile(r"(?i)(?:con|nul|prn|aux|com[0-9]|lpt[0-9])(?:\.|$)")
_SUFFIXES = frozenset(
    "py pyi js jsx ts tsx mjs cjs mts cts json html htm css scss sass less vue svelte "
    "md mdx rst txt php twig jinja2 j2 yml yaml toml xml sh bash ps1 rb go rs c h cpp hpp "
    "cs java kt swift dart lua".split()
)
_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_CREDENTIAL = re.compile(
    r"(?i)-----BEGIN [\w ]{0,30}PRIVATE KEY|(?:Bearer|Basic)\s+[\w./+=-]{8,}|"
    r"\b(?:sk-[\w-]{12,}|gh[pousr]_[\w-]{12,}|github_pat_[\w-]{12,}|AKIA[A-Z0-9]{16}|"
    r"AIza[\w-]{30,}|xox[baprs]-[\w-]{10,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,})|"
    r"(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|authorization)['\x22]?"
    r"\s*[:=]\s*['\x22]?[^\s'\x22#,;)}\]]+|"
    r"\b\w{2,12}://[^/\s:]{1,120}:[^/\s@]{1,200}@|"
    r"(?<![\w.+-])[\w.+-]{1,64}@[\w.-]{1,100}\.[a-z]{2,}"
)
_UNSAFE = "Endast tillåtna, relativa källfiler i arbetsytan kan användas."
_CONTENT = "Källfilen är för stor, innehåller känsliga uppgifter eller saknar giltig UTF-8-text."
_MEDIA = "Den skrivskyddade mediefilen saknas eller har ogiltigt innehåll."
_STALE = "Arbetsytan har ändrats. Läs in filerna på nytt."


def validate_paths(paths: list[str], *, media: bool = False) -> list[str]:
    """Accept an explicit portable spelling. Never repair model-supplied paths."""
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_FILES:
        raise MissionError(_UNSAFE)
    return _validate_paths(paths, media, collect_env_secret_values())


def _validate_paths(paths, media, private):
    seen = set()
    for path in paths:
        if not isinstance(path, str) or len(path) > 240:
            raise MissionError(_UNSAFE)
        parts = path.split("/")
        if len(parts) > 16 or any(
            not _SEGMENT.fullmatch(part)
            or part.endswith(".")
            or _DEVICE.match(part)
            or part.lower() in {"__pycache__", "keys", "ssh", "gnupg", "venv"}
            for part in parts
        ):
            raise MissionError(_UNSAFE)
        suffix = Path(path).suffix.lower()
        if (
            path.lower() in seen
            or sensitive_relative(path)
            or _CREDENTIAL.search(path)
            or any(v in path for v in private)
            or (
                parts[-1] not in {"Dockerfile", "Makefile"}
                and suffix[1:] not in _SUFFIXES
                and not (media and suffix in MEDIA_SUFFIXES)
            )
        ):
            raise MissionError(_UNSAFE)
        seen.add(path.lower())
    if any(other.startswith(path + "/") for path in seen for other in seen):
        raise MissionError(_UNSAFE)
    return list(paths)


def discoverable(paths):
    """Filter index names without opening files, probing the host or loading source."""
    private = collect_env_secret_values()
    for name in paths:
        try:
            _validate_paths([name], True, private)
        except MissionError:
            continue
        if not {"node_modules", "vendor", "cache", "uploads"}.intersection(name.lower().split("/")):
            yield name


def _scope(paths: list[str], assets: list[str] | None) -> list[str]:
    scope = validate_paths(paths, media=True)
    if assets is not None and assets != []:
        validate_paths(assets, media=True)
    if set(assets or []) != {p for p in scope if Path(p).suffix.lower() in MEDIA_SUFFIXES}:
        raise MissionError(_MEDIA)
    return scope


def _signature(suffix: str, data: bytes) -> bool:
    """Check media framing without decoding or decompressing untrusted files."""
    if suffix == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") and data.endswith(
            b"\0\0\0\0IEND\xaeB\x60\x82"
        )
    if suffix in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    if suffix == ".gif":
        return len(data) >= 14 and data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";")
    if suffix == ".webp":
        return (
            data.startswith(b"RIFF")
            and int.from_bytes(data[4:8], "little") == len(data) - 8
            and data[8:12] == b"WEBP"
            and data[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
        )
    return (
        len(data) >= (44 if suffix == ".woff" else 48)
        and data[:4] == (b"wOFF" if suffix == ".woff" else b"wOF2")
        and int.from_bytes(data[8:12], "big") == len(data)
    )


def _svg(text: str) -> None:
    if re.search(r"(?i)<!\s*(?:doctype|entity)", text):
        raise MissionError(_MEDIA)
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        raise MissionError(_MEDIA) from None
    if root.tag not in {"svg", "{http://www.w3.org/2000/svg}svg"}:
        raise MissionError(_MEDIA)
    for node in root.iter():
        if node.tag.rpartition("}")[2].lower() in {"script", "foreignobject"}:
            raise MissionError(_MEDIA)
        for key, value in node.attrib.items():
            name = key.rpartition("}")[2].lower()
            if name.startswith("on") or (name == "href" and not value.startswith("#")):
                raise MissionError(_MEDIA)


def _content(path: str, data: bytes, values: list[str]) -> None:
    if not isinstance(data, bytes) or len(data) > _MAX_BYTES:
        raise MissionError(_CONTENT)
    suffix = Path(path).suffix.lower()
    binary = suffix in MEDIA_SUFFIXES and suffix != ".svg"
    if binary and not _signature(suffix, data):
        raise MissionError(_MEDIA)
    try:
        text = data.decode(errors="replace" if binary else "strict")
    except UnicodeError:
        raise MissionError(_CONTENT) from None
    if (
        (not binary and _INVALID.search(text))
        or _CREDENTIAL.search(text)
        or any(v in text for v in values)
    ):
        raise MissionError(_CONTENT)
    if suffix == ".svg":
        _svg(text)


def _validate(files: dict[str, bytes], *, media: bool = False) -> None:
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise MissionError(_UNSAFE)
    if files:
        validate_paths(list(files), media=media)
    values = collect_env_secret_values()
    total = 0
    for path, data in files.items():
        _content(path, data, values)
        total += len(data)
        if total > _MAX_TOTAL:
            raise MissionError(_CONTENT)


def digest(files: dict[str, bytes]) -> str:
    """Hash present paths and exact bytes. Bind the approved path list separately."""
    _validate(files, media=True)
    result = hashlib.sha256(b"azom-code-v1\0")
    for path, data in sorted(files.items()):
        result.update(path.encode("ascii") + b"\0" + len(data).to_bytes(8, "big"))
        result.update(data)
    return result.hexdigest()


def edit(files: dict[str, bytes], paths: list[str], action: dict) -> dict[str, bytes]:
    """Apply one literal change to a copy. Auxiliary test inputs can stay read-only."""
    _validate(files)
    writable = validate_paths(paths)
    if (
        not isinstance(action, dict)
        or action.keys() != {"path", "old", "new"}
        or not all(isinstance(v, str) for v in action.values())
        or action["path"] not in writable
    ):
        raise MissionError("Ogiltig redigering eller otillåten målfil.")
    path, old, new = action["path"], action["old"], action["new"]
    if len(new) > _MAX_BYTES or len(old) > _MAX_BYTES:
        raise MissionError(_CONTENT)
    text = files.get(path, b"").decode()
    pos = text.find(old)
    if (
        (path in files) != bool(old)
        or old == new
        or pos < 0
        or (old and text.find(old, pos + 1) >= 0)
    ):
        raise MissionError("Ange exakt en unik träff eller tom ursprungstext för en ny fil.")
    updated = text[:pos] + new + text[pos + len(old) :]
    if not updated.strip():
        raise MissionError("En kodändring får inte tömma filen.")
    try:
        result = {**files, path: updated.encode()}
    except UnicodeError:
        raise MissionError(_CONTENT) from None
    _validate(result)
    return result


def _safe_io(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except MissionError:
            raise
        except (OSError, ValueError, TypeError):
            raise MissionError("Det gick inte att hantera filerna säkert i arbetsytan.") from None

    return wrapped


def _reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _pin_windows(path: Path, stack: ExitStack, *, exclusive: bool) -> None:
    """Open directories without FILE_SHARE_DELETE so Windows blocks renames."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    # FILE_READ_ATTRIBUTES, share read/write, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
    handle = create(str(path), 0x80, 3, None, 3, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    stack.callback(close, handle)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _reparse(info):
        raise MissionError(_UNSAFE)
    if exclusive:
        # A named kernel object survives only as long as a publisher holds it.
        # Denying FILE_SHARE_WRITE on the root would also block our own renames.
        create_mutex = kernel.CreateMutexW
        create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        create_mutex.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        handle = create_mutex(None, False, f"Global\\AzomCode-{info.st_dev:x}-{info.st_ino:x}")
        error = ctypes.get_last_error()
        if not handle:
            raise ctypes.WinError(error)
        stack.callback(close, handle)
        if error == 183:  # ERROR_ALREADY_EXISTS
            raise MissionError("Arbetsytan används redan av en annan kodändring.")


def _regular(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or _reparse(info)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN
        or info.st_mode & (stat.S_ISUID | stat.S_ISGID)
    ):
        raise MissionError(_UNSAFE)
    if info.st_size > _MAX_BYTES:
        raise MissionError(_CONTENT)


@dataclass(frozen=True)
class _Directory:
    path: Path
    fd: int | None

    def entry(self, name):
        return name if self.fd is not None else self.path / name

    def info(self, name):
        info = os.stat(self.entry(name), dir_fd=self.fd, follow_symlinks=False)
        _regular(info)
        return info

    def read(self, name):
        try:
            info = self.info(name)
        except FileNotFoundError:
            return None, None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if os.name != "nt":
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.entry(name), flags, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(fd)
            _regular(opened)
            if not os.path.samestat(info, opened):
                raise MissionError(_STALE)
            data = stream.read(_MAX_BYTES + 1)
        end = self.info(name)
        if (
            not os.path.samestat(info, end)
            or info.st_mtime_ns != end.st_mtime_ns
            or info.st_size != len(data)
        ):
            raise MissionError(_STALE)
        return data, info

    def remove(self, name):
        os.unlink(self.entry(name), dir_fd=self.fd)

    def write(self, name, original, data):
        """Stage a complete sibling before comparing and replacing the target."""
        temp = ".azom-" + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(self.entry(temp), flags, 0o600, dir_fd=self.fd)
        renamed = False
        staged = None
        try:
            with os.fdopen(fd, "wb") as stream:
                staged = os.fstat(fd)
                stream.write(data)
                stream.flush()
                if original[1] and self.fd is not None:
                    os.fchmod(fd, stat.S_IMODE(original[1].st_mode) & 0o777)
                os.fsync(fd)
            content, prepared = self.read(temp)
            if content != data or not os.path.samestat(staged, prepared):
                raise MissionError(_STALE)
            current, info = self.read(name)
            old, previous = original
            if (
                old != current
                or (previous is not None and not os.path.samestat(previous, info))
                or not os.path.samestat(staged, self.info(temp))
            ):
                raise MissionError(_STALE)
            if previous is not None:
                os.replace(
                    self.entry(temp), self.entry(name), src_dir_fd=self.fd, dst_dir_fd=self.fd
                )
                renamed = True
            elif self.fd is None:
                os.rename(self.entry(temp), self.entry(name))
                renamed = True
            else:
                os.link(temp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            return prepared
        finally:
            if not renamed and staged is not None:
                # The temp name may have been replaced while we were writing.
                try:
                    info = os.stat(self.entry(temp), dir_fd=self.fd, follow_symlinks=False)
                    if os.path.samestat(info, staged):
                        self.remove(temp)
                except FileNotFoundError:
                    pass


@contextmanager
def _directory(root: Path, relative: str = "", *, exclusive: bool = False):
    """Walk parents without following links. Missing parent directories are forbidden."""
    if not isinstance(root, Path) or not root.is_absolute() or ".." in root.parts:
        raise MissionError(_UNSAFE)
    path = root / relative
    with ExitStack() as stack:
        fd = None
        for directory in (*reversed(path.parents), path):
            if os.name == "nt":
                _pin_windows(directory, stack, exclusive=exclusive and directory == root)
            else:
                fd = os.open(
                    directory.name or directory.anchor,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=fd,
                )
                stack.callback(os.close, fd)
        if exclusive and fd is not None:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield _Directory(path, fd)


@contextmanager
def _exclusive(root: Path | Roots):
    # All writers use the same lock order. A failure acquiring a companion
    # releases all prior handles before the first byte can be changed.
    with ExitStack() as stack:
        paths = root.paths if isinstance(root, Roots) else {"azom": root}
        for alias in sorted(paths):
            stack.enter_context(_directory(paths[alias], exclusive=True))
        yield


@contextmanager
def _parent(root: Path | Roots, relative: str):
    if isinstance(root, Roots):
        root, relative = root.split(relative)
    parent, _, name = relative.rpartition("/")
    with _directory(root, parent) as directory:
        yield directory, name


@_safe_io
def snapshot(
    root: Path | Roots, paths: list[str], *, assets: list[str] | None = None
) -> dict[str, bytes]:
    """Capture only existing files. Approved missing leaves remain creation slots."""
    files = {}
    total = 0
    values = collect_env_secret_values()
    for path in _scope(paths, assets):
        with _parent(root, path) as (directory, name):
            data, _ = directory.read(name)
        if data is not None:
            _content(path, data, values)
            total += len(data)
            if total > _MAX_TOTAL:
                raise MissionError(_CONTENT)
            files[path] = data
        elif assets and path in assets:
            raise MissionError(_MEDIA)
    return files


def _rollback(root, written):
    failed = False
    for path, original, staged in reversed(written):
        try:
            with _parent(root, path) as (directory, name):
                current = directory.read(name)
                if current[0] != staged[0] or (
                    staged[1] is not None and not os.path.samestat(current[1], staged[1])
                ):
                    failed = True
                elif original[0] is None:
                    directory.remove(name)
                else:
                    directory.write(name, current, original[0])
        except (OSError, ValueError):
            failed = True
    if failed:
        raise MissionError(
            "Återställningen avbröts. Kontrollera filerna i arbetsytan manuellt."
        ) from None


@_safe_io
def publish(
    root: Path | Roots,
    paths: list[str],
    before: dict[str, bytes],
    after: dict[str, bytes],
    *,
    check: Callable[[], None],
    assets: list[str] | None = None,
    finalize: Callable[[], None] | None = None,
) -> None:
    """Verify inputs and undo partial writes, including when the commit callback fails."""
    scope = _scope(paths, assets)
    _validate(before, media=True)
    _validate(after, media=True)
    before, after, assets = dict(before), dict(after), list(assets or [])
    if not before.keys() <= after.keys() <= set(scope):
        raise MissionError(_UNSAFE)
    if any(p not in before or before[p] != after[p] for p in assets):
        raise MissionError(_MEDIA)
    if any(not data.decode().strip() for path, data in after.items() if before.get(path) != data):
        raise MissionError("En kodändring får inte tömma filen.")
    # Serialize publishers across processes without creating an extra lock file.
    with _exclusive(root):
        _apply(root, scope, before, after, check, assets, finalize)


@_safe_io
def restore_checkpoint(
    root, paths, current, previous, *, created, assets, expected_sha256, check, finalize
):
    """Only restore a pre-existing, verified checkpoint. Normal edits cannot delete files."""
    scope = _scope(paths, assets)
    current, previous = dict(current), dict(previous)
    _validate(current, media=True)
    if (
        digest(previous) != expected_sha256
        or not previous.keys() <= current.keys() <= set(scope)
        or current.keys() - previous.keys() != set(created)
        or any(p not in previous or previous[p] != current[p] for p in assets)
    ):
        raise MissionError(_STALE)
    with _exclusive(root):
        _apply(root, scope, current, previous, check, assets, finalize)


def _apply(root, scope, before, after, check, assets, finalize):
    check()
    if snapshot(root, scope, assets=assets) != before:
        raise MissionError(_STALE)
    written = []
    try:
        for path in scope:
            if after.get(path) == before.get(path):
                continue
            check()
            with _parent(root, path) as (directory, name):
                original = directory.read(name)
                if original[0] != before.get(path):
                    raise MissionError(_STALE)
                if path in after:
                    staged = directory.write(name, original, after[path])
                    written.append((path, original, (after[path], staged)))
                else:
                    # Only restore_checkpoint can remove a file that the job
                    # itself created. Recheck its identity immediately before removal.
                    if not os.path.samestat(directory.info(name), original[1]):
                        raise MissionError(_STALE)
                    directory.remove(name)
                    written.append((path, original, (None, None)))
        check()
        if snapshot(root, scope, assets=assets) != after:
            raise MissionError(_STALE)
        check()
        if finalize is not None:
            finalize()
    except BaseException:
        _rollback(root, written)
        raise
