"""Local Git worktrees for agent sessions. No shell, remotes or caller-supplied paths.

The session service owns authorization and serializes lifecycle transitions. A
checkout is not a process sandbox. Code runs on bounded copies of selected files.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from functools import wraps
from pathlib import Path

from . import repositories
from .state import MissionError

_REPO = Path(__file__).resolve().parents[3]
_SID = re.compile(r"ses-[0-9a-f]{12}")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_MAX_BYTES = 512 * 1024 * 1024
_MAX_ENTRIES = 30_000
_FORBIDDEN = {".env", "secrets.env", "auth.json"}
_INVALID = "Git-arbetsytans identitet kunde inte verifieras."
_UNAVAILABLE = "Git-arbetsytan är inte tillgänglig. Kontrollera det lokala arkivet."
_CHANGED = "Arbetsytan har ändrats. Bevara arbetet och granska det lokalt."


def _safe(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except MissionError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            raise MissionError(_UNAVAILABLE) from None

    return call


def _git(directory, *args, allow_absent=False):
    # Do not inherit provider secrets, Git routing/config overrides or trace paths.
    env = {
        k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        LC_ALL="C",
    )
    proc = subprocess.run(
        [
            "git",
            "--no-pager",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.symlinks=false",
            "-c",
            "submodule.recurse=false",
            "-c",
            "worktree.useRelativePaths=false",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            *args,
        ],
        cwd=directory,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    if allow_absent and proc.returncode == 1:
        return None
    if proc.returncode or len(proc.stdout) > 4 * 1024 * 1024:
        raise MissionError(_UNAVAILABLE)
    return proc.stdout


def _check_config(directory):
    # Check again from the linked checkout before populating files. Conditional
    # includes can depend on the worktree's gitdir and branch.
    if _git(
        directory,
        "config",
        "--name-only",
        "--get-regexp",
        r"^(filter\.|hook\.|core\.worktree$)",
        allow_absent=True,
    ):
        raise MissionError(
            "Kontrollera lokala Git-filter, krokar och inställningar för arbetsytan."
        )


def _checked(path, *, file=False):
    info = path.lstat()
    valid = stat.S_ISREG(info.st_mode) if file else stat.S_ISDIR(info.st_mode)
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise MissionError(_INVALID)
    return info


def _folder(path, *, create=False):
    # Check existing ancestors before creating anything below them, including
    # Windows junctions. Keep the lexical path until validation has succeeded.
    path = Path(path).absolute()
    if ".." in path.parts:
        raise MissionError(_INVALID)
    for ancestor in (*reversed(path.parents), path):
        if create:
            ancestor.mkdir(mode=0o700, exist_ok=True)
        _checked(ancestor)
    return path


def _common(source):
    repo = _folder(source)
    if repo != _REPO:
        _folder(repo / ".git")
    if not (repo / ".git").exists():
        raise MissionError(_UNAVAILABLE)
    _check_config(repo)
    data = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = _folder(os.fsdecode(data.rstrip(b"\r\n")))
    if repo != _REPO and common != repo / ".git":
        raise MissionError(_INVALID)
    return common


def _commit(value):
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise MissionError(_INVALID)
    return value


def _head(directory):
    return _commit(
        _git(directory, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    )


@_safe
def base_commit() -> str:
    """Resolve the current local commit. The caller pins this before provisioning."""
    _common(_REPO)
    return _head(_REPO)


@_safe
def pin_repositories(names, base):
    """Resolve all operator-selected origins before reserving a session."""
    result = {}
    locations = [_folder(_REPO), Path(base).absolute()]
    for alias, repo in repositories.sources(names).items():
        if any(repo.is_relative_to(p) or p.is_relative_to(repo) for p in locations):
            raise MissionError(_INVALID)
        _common(repo)
        result[alias] = repositories.pin(repo, _head(repo))
    return result


def _branch(sid):
    if not isinstance(sid, str) or not _SID.fullmatch(sid):
        raise MissionError(_INVALID)
    return "azom/agents/" + sid


def record(sid: str, commit: str) -> dict:
    return {"branch": _branch(sid), "commit": _commit(commit)}


def _parts(base, sid, expected):
    if not isinstance(expected, dict) or expected.get("branch") != _branch(sid):
        raise MissionError(_INVALID)
    main = record(sid, expected.get("commit"))
    parts = [("azom", _REPO, Path(base), main)]
    if "repositories" in expected:
        pins = expected["repositories"]
        if not isinstance(pins, dict) or not repositories.matches(expected):
            raise MissionError(_INVALID)
        for name, repo in repositories.sources(list(pins), expected=pins).items():
            child = record(sid, pins[name]["commit"])
            parts.append((name, repo, Path(base) / "agent-repositories" / name, child))
    return parts


def _locations(base, sid, expected, source, *, create=False):
    if not isinstance(expected, dict) or expected.get("branch") != _branch(sid):
        raise MissionError(_INVALID)
    _commit(expected.get("commit"))
    common = _common(source)
    parent = Path(base).absolute() / "agent-workspaces"
    if parent.is_relative_to(common) or source.is_relative_to(parent / sid):
        raise MissionError(_INVALID)
    if create or os.path.lexists(parent):
        _folder(parent, create=create)
    else:
        # Provisioning can have stopped before a companion directory existed.
        _folder(next(path for path in parent.parents if os.path.lexists(path)))
    tree = parent / sid
    return tree, common / "worktrees" / sid


def _text(path):
    if _checked(path, file=True).st_size > 8192:
        raise MissionError(_INVALID)
    return os.fsdecode(path.read_bytes().rstrip(b"\r\n"))


def _verify(tree, admin, expected, *, creating=False):
    # Check both directions before running git inside the linked checkout.
    _checked(tree)
    _checked(admin.parent)
    _checked(admin)
    pointer = _text(tree / ".git")
    if (
        not pointer.startswith("gitdir: ")
        or Path(pointer[8:]) != admin
        or Path(_text(admin / "gitdir")) != tree / ".git"
        or Path(_text(admin / "commondir")) != Path("../..")
        or _text(admin / "HEAD") != "ref: refs/heads/" + expected["branch"]
    ):
        raise MissionError(_INVALID)
    _check_config(tree)
    if not creating:
        marker = _text(admin / "azom-session")
        if not re.fullmatch(expected["commit"] + r" [a-f0-9]{64}", marker):
            raise MissionError(_INVALID)
        # A syntactically valid HEAD file may still reference a missing branch.
        return _head(tree), marker.split(" ")[1]


def _manifest(tree):
    """Also detect normalized edits and index flags that can hide local changes."""
    digest = hashlib.sha256()
    entries = size = 0
    todo = [tree]
    while todo:
        directory = todo.pop()
        for path in sorted(directory.iterdir()):
            if path == tree / ".git":
                continue
            entries += 1
            if entries > _MAX_ENTRIES:
                raise MissionError(_UNAVAILABLE)
            directory_entry = stat.S_ISDIR(path.lstat().st_mode)
            info = _checked(path, file=not directory_entry)
            digest.update(os.fsencode(path.relative_to(tree)) + b"\0")
            if directory_entry:
                digest.update(b"d")
                todo.append(path)
                continue
            size += info.st_size
            if size > _MAX_BYTES or path.name.lower() in _FORBIDDEN:
                raise MissionError(_INVALID)
            digest.update(f"{info.st_mode}:{info.st_size}:".encode())
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def _preflight(source, commit):
    if _git(source, "rev-parse", "--verify", commit + "^{commit}").strip() != commit.encode():
        raise MissionError(_INVALID)
    total = 0
    items = _git(source, "ls-tree", "-rlz", commit).split(b"\0")[:-1]
    if len(items) > _MAX_ENTRIES:
        raise MissionError(_UNAVAILABLE)
    for item in items:
        meta, name = item.split(b"\t", 1)
        mode, _, _, size = meta.split()
        if (
            mode not in {b"100644", b"100755"}
            or os.fsdecode(name.rsplit(b"/", 1)[-1]).lower() in _FORBIDDEN
        ):
            raise MissionError(_INVALID)
        total += int(size)
        if total > _MAX_BYTES:
            raise MissionError(_UNAVAILABLE)
    return total, len(items)


@_safe
def create(base: Path, sid: str, *, start_commit: str | None = None, companions=None) -> dict:
    """Provision once. A failed or foreign checkout is never reset or adopted."""
    if start_commit is None:
        _branch(sid)
        start_commit = base_commit()
    expected = record(sid, start_commit)
    if companions is not None:
        expected["repositories"] = companions
    parts = _parts(base, sid, expected)
    total_bytes = entries = 0
    for _, source, _, spec in parts:
        _common(source)
        size, count = _preflight(source, spec["commit"])
        total_bytes += size
        entries += count
        if total_bytes > _MAX_BYTES or entries > _MAX_ENTRIES:
            raise MissionError(_UNAVAILABLE)
    for _, source, directory, spec in parts:
        _create_one(directory, sid, spec, source)
    return expected


def _create_one(base, sid, expected, source):
    tree, admin = _locations(base, sid, expected, source, create=True)
    if os.path.lexists(tree) or os.path.lexists(admin):
        _verify(tree, admin, expected)
        return
    if os.path.lexists(admin.parent):
        _checked(admin.parent)
    commit = expected["commit"]
    _git(
        source,
        "worktree",
        "add",
        "--no-checkout",
        "--no-track",
        "-b",
        expected["branch"],
        "--",
        str(tree),
        commit,
    )
    _verify(tree, admin, expected, creating=True)
    _git(tree, "read-tree", commit)
    _git(tree, "checkout-index", "--all")
    if _head(tree) != commit or _changes(tree)["dirty"]:
        raise MissionError(_CHANGED)
    fingerprint = _manifest(tree)
    with (admin / "azom-session").open("x", encoding="ascii") as marker:
        marker.write(f"{commit} {fingerprint}\n")


@_safe
def root(base: Path, sid: str, record: dict) -> Path:
    """The Azom-specific static probes and proposal export use the primary checkout."""
    trees = {}
    for alias, source, directory, spec in _parts(base, sid, record):
        tree, admin = _locations(directory, sid, spec, source)
        _verify(tree, admin, spec)
        trees[alias] = tree
    return trees["azom"]


def _index(base, sid, record):
    parts = _parts(base, sid, record)
    roots = {}
    combined = hashlib.sha256()
    paths = bytearray()
    for alias, source, directory, spec in parts:
        tree, admin = _locations(directory, sid, spec, source)
        head, _ = _verify(tree, admin, spec)
        staged = _git(tree, "ls-files", "--stage", "-z")
        digest = hashlib.sha256(head.encode("ascii") + b"\0" + staged)
        if len(parts) == 1:
            return tree, digest.hexdigest(), staged
        roots[alias] = tree
        prefix = alias.encode("ascii") + b"/"
        combined.update(prefix + digest.digest())
        if staged and not staged.endswith(b"\0"):
            raise MissionError(_UNAVAILABLE)
        for entry in staged.split(b"\0")[:-1]:
            fields, raw = entry.split(b"\t", 1)
            paths.extend(fields + b"\t" + prefix + raw + b"\0")
    return repositories.Roots(roots), combined.hexdigest(), bytes(paths)


@_safe
def tracked(base, sid, record):
    """Return only stage-zero file names from the very index that was fingerprinted."""
    _, identity, index = _index(base, sid, record)
    entries = index.split(b"\0")[:-1]
    if len(entries) > _MAX_ENTRIES or (index and not index.endswith(b"\0")):
        raise MissionError(_UNAVAILABLE)
    paths = {}
    for entry in entries:
        fields, raw = entry.split(b"\t", 1)
        mode, _, stage = fields.split()
        name = os.fsdecode(raw)
        key = name.casefold()
        if key in paths or mode not in (b"100644", b"100755") or stage != b"0":
            paths[key] = None
        else:
            paths[key] = name
    return identity, (name for name in paths.values() if name)


@_safe
def coding_root(base, sid, record, *, expected=None):
    """Bind the job to this HEAD and Git index without refreshing or writing the index."""
    tree, identity, _ = _index(base, sid, record)
    if expected is not None and identity != expected:
        raise MissionError("Git-versionen eller indexet har ändrats. Granska arbetsytan igen.")
    return tree, identity


def _changes(tree):
    # NUL-delimited paths, no rename pairs. Do not retain or export filenames.
    data = _git(
        tree,
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--ignored=traditional",
        "--ignore-submodules=none",
    )
    if data and not data.endswith(b"\0"):
        raise MissionError(_UNAVAILABLE)
    rows = data.split(b"\0")[:-1]
    if len(rows) > _MAX_ENTRIES or any(len(row) < 4 or row[2:3] != b" " for row in rows):
        raise MissionError(_UNAVAILABLE)
    return dict(
        dirty=bool(rows),
        changed=len(rows),
        ignored=sum(row.startswith(b"!!") for row in rows),
        untracked=sum(row.startswith(b"??") for row in rows),
        staged=sum(row[0:1] not in (b" ", b"!", b"?") for row in rows),
        unstaged=sum(row[1:2] not in (b" ", b"!", b"?") for row in rows),
    )


@_safe
def status(base: Path, sid: str, record: dict) -> dict:
    results = {}
    for alias, source, directory, spec in _parts(base, sid, record):
        tree, admin = _locations(directory, sid, spec, source)
        head, _ = _verify(tree, admin, spec)
        results[alias] = dict(**spec, head=head, **_changes(tree))
    if len(results) == 1:
        return results["azom"]
    combined = results["azom"] | dict(repositories=results)
    for key in ("changed", "ignored", "untracked", "staged", "unstaged"):
        combined[key] = sum(v[key] for v in results.values())
    combined["dirty"] = any(v["dirty"] or v["head"] != v["commit"] for v in results.values())
    return combined


def _removable(base, sid, record, source):
    tree, admin = _locations(base, sid, record, source)
    ref = "refs/heads/" + record["branch"]
    if not os.path.lexists(tree) and not os.path.lexists(admin):
        if _git(source, "show-ref", "--verify", "--quiet", ref, allow_absent=True) is None:
            return None
        raise MissionError(_INVALID)
    head, fingerprint = _verify(tree, admin, record)
    if head != record["commit"] or _changes(tree)["dirty"] or _manifest(tree) != fingerprint:
        raise MissionError(_CHANGED)
    return tree, ref


@_safe
def remove(base: Path, sid: str, record: dict) -> None:
    """Check all roots before retiring any. Never force, reset or prune."""
    parts = _parts(base, sid, record)
    if len(parts) > 1:
        for _, source, directory, spec in parts:
            _removable(directory, sid, spec, source)
    for _, source, directory, spec in reversed(parts):
        target = _removable(directory, sid, spec, source)
        if target:
            tree, ref = target
            _git(source, "worktree", "remove", "--", str(tree))
            _git(source, "update-ref", "--no-deref", "-d", ref, spec["commit"])


@_safe
def export_target(base, sid, expected):
    """Validate Git before the short transaction binding an export to the latest edition."""
    folder = root(base, sid, expected)
    return folder, _checked(folder)


@_safe
def write_proposal(target, mission_id: str, version: int, data: bytes) -> str:
    """Exclusive create in a verified checkout. No caller-supplied filename or overwrite."""
    folder, original = target
    if not re.fullmatch(r"mis-[a-f0-9]{12}", mission_id) or type(version) is not int or version < 1:
        raise MissionError(_INVALID)
    name = f"azom-{mission_id}-v{version}.json"
    _folder(folder)
    directory = None
    try:
        if os.open in os.supports_dir_fd:
            directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            current = os.fstat(directory)
        else:
            current = _checked(folder)
        if not os.path.samestat(original, current):
            raise MissionError(_INVALID)
        flags = os.O_WRONLY | os.O_EXCL | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(
            name if directory is not None else folder / name, flags, 0o600, dir_fd=directory
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise MissionError(
            "Det finns redan en fil för den här versionen. Ingen fil ersattes."
        ) from None
    finally:
        if directory is not None:
            os.close(directory)
    return name
