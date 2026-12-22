"""Exercise real local Git exclusively against disposable synthetic repositories."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from ecom_ops.orchestration import MissionError, workspaces

SID = "ses-012345abcdef"
OTHER = "ses-fedcba987654"
pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="Requires local Git")


def _git(repo, *args):
    env = {
        k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
    return (
        subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                *args,
            ],
            cwd=repo,
            env=env,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
        .decode()
        .strip()
    )


@pytest.fixture
def paths(tmp_path, monkeypatch):
    repo = tmp_path / "source repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "example.txt").write_bytes(b"fixture\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Synthetic source")
    monkeypatch.setattr(workspaces, "_REPO", repo)
    return repo, tmp_path / "private data"


def test_parallel_pinned_branches_are_independent_and_survive_reopen(paths):
    repo, base = paths
    initial = workspaces.base_commit()
    _git(repo, "commit", "--allow-empty", "-qm", "Advanced parent")
    current = _git(repo, "rev-parse", "HEAD")
    parent = repo / "src/example.txt"
    parent.write_bytes(b"uncommitted source change")
    (repo / "private.tmp").write_bytes(b"never copied")
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(workspaces.create, base, SID, start_commit=initial)
        other = pool.submit(workspaces.create, base, OTHER)
        first, second = pending.result(), other.result()
    assert first == workspaces.record(SID, initial)
    assert second == workspaces.record(OTHER, current)
    assert first["branch"] != second["branch"] and initial != current
    a = workspaces.root(base, SID, first)
    b = workspaces.root(base, OTHER, second)
    assert a == base / "agent-workspaces" / SID
    assert not (a / "private.tmp").exists()
    assert _git(a, "branch", "--show-current") == first["branch"]
    assert _git(a, "rev-parse", "HEAD") == initial
    assert _git(b, "rev-parse", "HEAD") == current
    assert (a / "src/example.txt").read_bytes() == b"fixture\n"
    (a / "src/example.txt").write_bytes(b"local edit")
    assert workspaces.create(base, SID, start_commit=initial) == first
    assert (a / "src/example.txt").read_bytes() == b"local edit"
    assert (b / "src/example.txt").read_bytes() == b"fixture\n"
    assert parent.read_bytes() == b"uncommitted source change"
    assert workspaces.status(base, SID, first)["dirty"]
    assert not workspaces.status(base, OTHER, second)["dirty"]
    workspaces.remove(base, OTHER, second)
    workspaces.remove(base, OTHER, second)
    assert not b.exists() and a.exists()
    assert _git(repo, "branch", "--list", second["branch"]) == ""
    assert _git(repo, "rev-parse", "HEAD") == current
    assert parent.read_bytes() == b"uncommitted source change"


def test_changes_use_counts_only_and_never_erase_work(paths):
    repo, base = paths
    rec = workspaces.create(base, SID)
    checkout = workspaces.root(base, SID, rec)
    source = checkout / "src/example.txt"
    source.write_bytes(b"staged")
    _git(checkout, "add", "src/example.txt")
    source.write_bytes(b"private unstaged data")
    (checkout / "private-notes.txt").write_bytes(b"private")
    (checkout / "private.tmp").write_bytes(b"private")
    result = workspaces.status(base, SID, rec)
    assert result == dict(
        rec,
        head=rec["commit"],
        dirty=True,
        changed=3,
        staged=1,
        unstaged=1,
        untracked=1,
        ignored=1,
    )
    assert "private" not in json.dumps(result) and str(repo) not in json.dumps(result)
    with pytest.raises(MissionError) as err:
        workspaces.remove(base, SID, rec)
    assert "private" not in str(err.value)
    assert source.read_bytes() == b"private unstaged data"


@pytest.mark.parametrize("kind", ["ignored", "concealed", "new_head", "detached", "empty_folder"])
def test_cleanup_refuses_even_when_normal_status_shows_no_edits(paths, kind):
    _, base = paths
    rec = workspaces.create(base, SID)
    checkout = workspaces.root(base, SID, rec)
    if kind == "ignored":
        (checkout / "private.tmp").write_bytes(b"data")
        assert workspaces.status(base, SID, rec)["ignored"] == 1
    elif kind == "concealed":
        _git(checkout, "update-index", "--assume-unchanged", "src/example.txt")
        (checkout / "src/example.txt").write_bytes(b"changed")
    elif kind == "new_head":
        _git(checkout, "commit", "--allow-empty", "-qm", "Local change")
        assert workspaces.status(base, SID, rec)["head"] != rec["commit"]
    elif kind == "detached":
        _git(checkout, "checkout", "--detach", "-q")
    else:
        (checkout / "preserve").mkdir()
    assert _git(checkout, "status", "--porcelain") == ""
    with pytest.raises(MissionError):
        workspaces.remove(base, SID, rec)
    assert checkout.is_dir()


def test_tampered_pointers_metadata_and_records_are_never_adopted(paths):
    repo, base = paths
    rec = workspaces.create(base, SID)
    checkout = workspaces.root(base, SID, rec)
    for wrong in (dict(rec, branch="main"), dict(rec, commit="0" * 40), {}):
        with pytest.raises(MissionError):
            workspaces.remove(base, SID, wrong)
    with pytest.raises(MissionError):
        workspaces.root(base, OTHER, rec)
    marker = repo / ".git/worktrees" / SID / "azom-session"
    marker.write_text("invalid", encoding="ascii")
    with pytest.raises(MissionError):
        workspaces.create(base, SID, start_commit=rec["commit"])
    # Git for Windows marks this file hidden. Open the existing handle in place.
    with (checkout / ".git").open("r+b") as fp:
        fp.write(f"gitdir: {(repo / '.git').as_posix()}\n".encode())
        fp.truncate()
    for fn in (workspaces.root, workspaces.status, workspaces.remove):
        with pytest.raises(MissionError):
            fn(base, SID, rec)
    assert (repo / "src/example.txt").exists()
    assert (checkout / "src/example.txt").exists()


@pytest.mark.parametrize("sid", ["../elsewhere", "ses-012345ABCDEF", "-f", SID + "/x", "", None])
def test_invalid_session_ids_rejected_before_touching_git(sid, tmp_path, monkeypatch):
    monkeypatch.setattr(workspaces, "_git", lambda *a, **k: pytest.fail("unvalidated git"))
    with pytest.raises(MissionError):
        workspaces.record(sid, "0" * 40)
    with pytest.raises(MissionError):
        workspaces.create(tmp_path, sid)


def test_disappeared_local_branch_blocks_root_and_cleanup(paths):
    repo, base = paths
    rec = workspaces.create(base, SID)
    checkout = workspaces.root(base, SID, rec)
    _git(repo, "update-ref", "-d", "refs/heads/" + rec["branch"], rec["commit"])
    for fn in (workspaces.root, workspaces.status, workspaces.remove):
        with pytest.raises(MissionError):
            fn(base, SID, rec)
    assert (checkout / "src/example.txt").exists()


@pytest.mark.parametrize("ref", ["--help", "HEAD", "refs/heads/main", "0" * 39, "f" * 65])
def test_only_full_lowercase_object_ids_accepted(tmp_path, ref):
    with pytest.raises(MissionError):
        workspaces.create(tmp_path, SID, start_commit=ref)
    assert not (tmp_path / "agent-workspaces").exists()


def test_existing_directory_and_external_link_are_refused(paths):
    _, base = paths
    occupied = base / "agent-workspaces" / SID
    occupied.mkdir(parents=True)
    file = occupied / "do-not-remove"
    file.write_bytes(b"untouched")
    with pytest.raises(MissionError):
        workspaces.create(base, SID)
    assert file.read_bytes() == b"untouched"
    link = base / "agent-workspaces" / OTHER
    try:
        link.symlink_to(occupied, target_is_directory=True)
    except OSError:
        # Windows hosts may not have permission to create symbolic links.
        return
    with pytest.raises(MissionError):
        workspaces.create(base, OTHER)
    assert file.read_bytes() == b"untouched"


def test_no_filter_hooks_or_inherited_git_environment(paths, monkeypatch):
    repo, base = paths
    monkeypatch.setenv("GIT_DIR", str(repo / "bogus"))
    monkeypatch.setenv("GIT_WORK_TREE", str(base))
    monkeypatch.setenv("GIT_TRACE", str(repo / "forbidden-trace"))
    hook = repo / ".git/hooks/reference-transaction"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    rec = workspaces.create(base, SID)
    assert not (repo / "forbidden-trace").exists()
    workspaces.remove(base, SID, rec)
    _git(repo, "config", "filter.local.smudge", "exit 1")
    with pytest.raises(MissionError, match="filter"):
        workspaces.create(base, OTHER)
    assert not (base / "agent-workspaces" / OTHER).exists()


def test_unsupported_objects_and_bounded_checkout_fail_before_branch_created(paths, monkeypatch):
    repo, base = paths
    monkeypatch.setattr(workspaces, "_MAX_BYTES", 1)
    with pytest.raises(MissionError):
        workspaces.create(base, SID)
    assert _git(repo, "branch", "--list", "azom/*") == ""
    monkeypatch.setattr(workspaces, "_MAX_BYTES", 500)
    _git(repo, "update-index", "--add", "--cacheinfo", "160000", workspaces.base_commit(), "module")
    _git(repo, "commit", "-qm", "Unsupported gitlink")
    with pytest.raises(MissionError):
        workspaces.create(base, OTHER)
    assert _git(repo, "branch", "--list", "azom/*") == ""


def test_subprocess_failure_hidden_before_it_reaches_the_operator(paths, monkeypatch):
    def fail(*args, **kwargs):
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert "SECRET_TOKEN" not in kwargs["env"]
        raise subprocess.TimeoutExpired("private error", 30)

    monkeypatch.setenv("SECRET_TOKEN", "private token")
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(MissionError) as err:
        workspaces.base_commit()
    assert "private" not in str(err.value)
