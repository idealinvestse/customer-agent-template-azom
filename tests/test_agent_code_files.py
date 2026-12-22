"""Synthetic files only. No project source or Git checkout is modified."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ecom_ops.orchestration.code_files import (
    MissionError,
    digest,
    edit,
    publish,
    snapshot,
    validate_paths,
)


def allowed():
    pass


@pytest.mark.parametrize(
    "scope",
    [
        [],
        "x.py",
        [1],
        [""],
        ["x.py", "X.py"],
        ["x.py", "x.py/t.py"],
        ["../x.py"],
        ["/x.py"],
        ["d//x.py"],
        ["./x.py"],
        ["d./x.py"],
        ["d\\x.py"],
        ["C:/x.py"],
        ["d:/x.py"],
        ["x.py:other.py"],
        ["aux.py"],
        ["LPT1.src/x.py"],
        [".GIT/hooks/hello.py"],
        ["config/auth.json"],
        ["config/secrets.yaml"],
        ["wp-config.php"],
        [".env.local"],
        [".hidden/t.py"],
        ["node_modules/demo.js"],
        ["ssh/id_rsa.py"],
        ["*.js"],
        ["bad\0.py"],
        ["raw.exe"],
        ["py"],
        ["a" * 250 + ".py"],
        ["d/" * 16 + "x.py"],
        [f"{i}.py" for i in range(33)],
    ],
)
def test_scope_rejects_nonportable_or_sensitive_names(scope):
    with pytest.raises(MissionError):
        validate_paths(scope)


def test_scoped_update_and_create_preserve_bytes_and_read_only_inputs(tmp_path):
    (tmp_path / "lib").mkdir()
    app, test, new = "lib/__init__.py", "test.py", "doc.md"
    paths = [app, test, new]
    (tmp_path / app).write_bytes("a = 'före'\r\n".encode())
    (tmp_path / test).write_bytes(b"assert 1")
    if os.name != "nt":
        (tmp_path / app).chmod(0o750)
    before = snapshot(tmp_path, paths)
    assert set(before) == {app, test}
    change = edit(before, [app, new], dict(path=app, old="före", new="efter"))
    after = edit(change, [app, new], dict(path=new, old="", new="# Docs\n"))
    assert new not in change
    assert snapshot(tmp_path, paths) == before
    publish(tmp_path, paths, before, after, check=allowed)
    assert snapshot(tmp_path, paths) == after
    assert (tmp_path / app).read_bytes() == b"a = 'efter'\r\n"
    assert (tmp_path / test).read_bytes() == b"assert 1"
    if os.name != "nt":
        assert (tmp_path / app).stat().st_mode & 0o777 == 0o750
    assert not list(tmp_path.rglob(".azom-*"))


def test_digest_is_framed_order_independent_and_distinguishes_empty_from_absent():
    a = {"a.py": b"1", "b.py": b"2"}
    assert digest(a) == digest(dict(reversed(list(a.items()))))
    assert len(digest(a)) == 64
    assert digest({"a.py": b""}) != digest({})
    assert digest(a) != digest({"a.py": b"1b.py2"})
    assert digest({"a.py": b"1"}) != digest({"b.py": b"1"})


@pytest.mark.parametrize(
    "action",
    [
        {},
        dict(path="x.py", old="aa", new="a"),  # overlapping occurrences count
        dict(path="x.py", old="aaa", new=""),
        dict(path="x.py", old="aaa", new="  "),
        dict(path="x.py", old="aaa", new="aaa"),
        dict(path="x.py", old="", new="extra"),
        dict(path="x.py", old="other", new="x"),
        dict(path="x.py", old="aaa", new=12),
        dict(path="x.py", old="aaa", new="x", cmd="x"),
        dict(path="x.py", old="aaa", new="\ud800"),
        dict(path="x.py", old="aaa", new="x" * (256 * 1024 + 1)),
        dict(path="../x.py", old="", new="x"),
        dict(path="new.py", old="missing", new="x"),
        dict(path="test.py", old="before", new="after"),
    ],
)
def test_edits_must_be_unambiguous_scoped_and_nonempty(action):
    with pytest.raises(MissionError):
        edit({"x.py": b"aaa", "test.py": b"before"}, ["x.py", "new.py"], action)


@pytest.mark.parametrize(
    "data",
    [
        b"\x00bad",
        b"\xff",
        b"data\x1b",
        "\u202e".encode(),
        b"api_key='synthetic-value'",
        b'{"password": "synthetic-value"}',
        b"-----BEGIN OPENSSH PRIVATE KEY-----",
        b"john@example.invalid",
        b"Bearer synthetic-value",
        b"https://user:pass@example.invalid/",
        b"synthetic-token-from-env",
        b"x" * (256 * 1024 + 1),
    ],
)
def test_blocked_content_never_appears_in_errors(tmp_path, monkeypatch, data):
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-token-from-env")
    (tmp_path / "demo.js").write_bytes(data)
    with pytest.raises(MissionError) as error:
        snapshot(tmp_path, ["demo.js"])
    assert "synthetic" not in str(error.value)
    assert str(tmp_path) not in str(error.value)
    with pytest.raises(MissionError):
        publish(tmp_path, ["demo.js"], {}, {"demo.js": data}, check=allowed)


def test_validate_entire_edited_result_for_secrets_and_aggregate_size():
    with pytest.raises(MissionError):
        edit({"x.py": b"pass_ = 'example'"}, ["x.py"], dict(path="x.py", old="_", new="word"))
    with pytest.raises(MissionError):
        digest({f"{i}.py": b"1" * (220 * 1024) for i in range(5)})


def test_refuse_missing_parents_directories_and_multiple_links(tmp_path):
    (tmp_path / "d.py").mkdir()
    (tmp_path / "x.py").write_bytes(b"1")
    (tmp_path / "y.py").hardlink_to(tmp_path / "x.py")
    for path in ["d.py", "x.py", "y.py", "missing/doc.md", "d.py/missing/doc.md"]:
        with pytest.raises(MissionError):
            snapshot(tmp_path, [path])
    with pytest.raises(MissionError):
        snapshot(Path("."), ["x.py"])


def test_no_traversal_through_linked_ancestor_even_for_missing_destination(tmp_path):
    root, outside = tmp_path / "session", tmp_path / "other"
    root.mkdir()
    outside.mkdir()
    link = root / "lib"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(MissionError):
        snapshot(link, ["x.py"])
    with pytest.raises(MissionError):
        publish(root, ["lib/x.py"], {}, {"lib/x.py": b"2"}, check=allowed)
    assert not list(outside.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="Windows junction tested separately")
def test_reject_leaf_symlink_broken_or_existing_and_fifo(tmp_path):
    target = tmp_path / "x.py"
    (tmp_path / "y.py").symlink_to(target)
    with pytest.raises(MissionError):
        snapshot(tmp_path, ["y.py"])
    target.write_bytes(b"demo")
    with pytest.raises(MissionError):
        snapshot(tmp_path, ["y.py"])
    os.mkfifo(tmp_path / "fifo.py")
    with pytest.raises(MissionError):
        snapshot(tmp_path, ["fifo.py"])


@pytest.mark.parametrize("concurrent", ["app.py", "test.py", "new.py"])
def test_publish_validates_every_input_and_absence(tmp_path, concurrent):
    paths = ["app.py", "test.py", "new.py"]
    (tmp_path / "app.py").write_bytes(b"1")
    (tmp_path / "test.py").write_bytes(b"2")
    before = snapshot(tmp_path, paths)
    (tmp_path / concurrent).write_bytes(b"external")
    expected = snapshot(tmp_path, paths)
    with pytest.raises(MissionError):
        publish(tmp_path, paths, before, {**before, "app.py": b"3"}, check=allowed)
    assert snapshot(tmp_path, paths) == expected


@pytest.mark.parametrize("after", [{}, {"x.py": b""}, {"x.py": b"1", "extra.py": b"2"}])
def test_publish_never_deletes_empties_or_expands_scope(tmp_path, after):
    (tmp_path / "x.py").write_bytes(b"1")
    with pytest.raises(MissionError):
        publish(tmp_path, ["x.py"], {"x.py": b"1"}, after, check=allowed)
    assert (tmp_path / "x.py").read_bytes() == b"1"


def test_failed_final_check_undoes_creates_and_updates(tmp_path):
    (tmp_path / "x.py").write_bytes(b"before")
    paths = ["x.py", "y.py"]
    before = snapshot(tmp_path, paths)

    def check():
        if (tmp_path / "y.py").exists():
            raise MissionError("Stopp")

    with pytest.raises(MissionError, match="Stopp"):
        publish(tmp_path, paths, before, {"x.py": b"after", "y.py": b"new"}, check=check)
    assert snapshot(tmp_path, paths) == before
    assert not list(tmp_path.rglob(".azom-*"))


def test_conflicting_second_write_preserves_external_change_and_undoes_first(tmp_path):
    (tmp_path / "x.py").write_bytes(b"before")
    paths = ["x.py", "y.py"]
    before = snapshot(tmp_path, paths)

    def check():
        if (tmp_path / "x.py").read_bytes() == b"after":
            (tmp_path / "y.py").write_bytes(b"external")

    with pytest.raises(MissionError):
        publish(tmp_path, paths, before, {"x.py": b"after", "y.py": b"new"}, check=check)
    assert snapshot(tmp_path, paths) == {**before, "y.py": b"external"}


def test_undo_never_clobbers_newer_user_edit(tmp_path):
    paths = ["x.py", "y.py"]

    def check():
        if (tmp_path / "y.py").exists():
            (tmp_path / "x.py").write_bytes(b"external")

    with pytest.raises(MissionError, match="manuellt"):
        publish(tmp_path, paths, {}, {"x.py": b"after", "y.py": b"new"}, check=check)
    assert snapshot(tmp_path, paths) == {"x.py": b"external"}


def test_failed_atomic_replace_rolls_back_other_files_and_cleans_temp(tmp_path, monkeypatch):
    x = tmp_path / "x.py"
    x.write_bytes(b"before")
    paths = ["y.py", "x.py"]
    before = snapshot(tmp_path, paths)

    def fail(*args, **kwargs):
        raise OSError("sensitive exception")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(MissionError) as error:
        publish(tmp_path, paths, before, {"x.py": b"after", "y.py": b"new"}, check=allowed)
    assert "sensitive" not in str(error.value)
    assert snapshot(tmp_path, paths) == before
    assert not list(tmp_path.rglob(".azom-*"))


def test_same_worktree_has_one_publisher_and_lock_releases_afterward(tmp_path):
    root = tmp_path / "session"
    root.mkdir()
    paths = ["x.py"]
    competing = {"x.py": b"other"}
    attempted = False

    def check():
        nonlocal attempted
        if not attempted:
            attempted = True
            with pytest.raises(MissionError):
                publish(root, paths, {}, competing, check=allowed)
            publish(tmp_path, paths, {}, competing, check=allowed)

    first = {"x.py": b"one"}
    publish(root, paths, {}, first, check=check)
    assert attempted
    assert snapshot(root, paths) == first
    publish(root, paths, first, competing, check=allowed)
    assert snapshot(root, paths) == competing


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("logo.PNG", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + b"\0" * 17 + b"\0\0\0\0IEND\xaeB\x60\x82"),
        ("small.jpg", b"\xff\xd8\xff\xe0\x00\x02\xff\xd9"),
        ("large.jpeg", b"\xff\xd8\xff\xe0\x00\x02\xff\xd9"),
        ("pic.webp", b"RIFF\x0c\0\0\0WEBPVP8L\0\0\0\0"),
        ("loader.gif", b"GIF89a\x01\0\x01\0\0\0\0;"),
        ("font.woff", b"wOFF" + b"\0" * 7 + b"," + b"\0" * 32),
        ("font.woff2", b"wOF2" + b"\0" * 7 + b"0" + b"\0" * 36),
        ("icon.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><use href="#s"/></svg>'),
    ],
)
def test_media_must_be_named_never_edited_and_included_in_identity(tmp_path, name, data):
    paths = ["app.py", name]
    (tmp_path / name).write_bytes(data)
    assert validate_paths(paths, media=True) == paths
    with pytest.raises(MissionError):
        validate_paths(paths)
    with pytest.raises(MissionError):
        snapshot(tmp_path, paths)
    before = snapshot(tmp_path, paths, assets=[name])
    assert before == {name: data}
    assert digest(before) != digest({})
    with pytest.raises(MissionError):
        edit(before, [name], dict(path=name, old="", new="test"))
    after = {**before, "app.py": b"demo"}
    publish(tmp_path, paths, before, after, assets=[name], check=allowed)
    assert snapshot(tmp_path, paths, assets=[name]) == after
    (tmp_path / name).write_bytes(b"wrong signature")
    with pytest.raises(MissionError):
        snapshot(tmp_path, paths, assets=[name])


@pytest.mark.parametrize(
    "data",
    [
        b"<svg>",
        b"<html/>",
        b"<!DOCTYPE svg><svg/>",
        b"<svg><script>alert()</script></svg>",
        b'<svg onload="alert()"/>',
        b'<svg><use href="https://example.invalid"/></svg>',
        b"<svg>password=synthetic</svg>",
    ],
)
def test_refuse_unsafe_svg(tmp_path, data):
    (tmp_path / "img.svg").write_bytes(data)
    with pytest.raises(MissionError):
        snapshot(tmp_path, ["img.svg"], assets=["img.svg"])


def test_refuse_embedded_credentials_missing_assets_and_bad_asset_scope(tmp_path, monkeypatch):
    logo = "logo.jpg"
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-name")
    with pytest.raises(MissionError):
        validate_paths(["synthetic-name.py"])
    with pytest.raises(MissionError):
        snapshot(tmp_path, [logo], assets=[logo])
    with pytest.raises(MissionError):
        snapshot(tmp_path, ["app.py"], assets=["app.py"])
    for value in (b"OPENAI_API_KEY=synthetic", b"synthetic-name", b"x" * (256 * 1024)):
        (tmp_path / logo).write_bytes(b"\xff\xd8\xff" + value + b"\xff\xd9")
        with pytest.raises(MissionError):
            snapshot(tmp_path, [logo], assets=[logo])


def test_media_changes_block_publication_even_if_images_are_valid(tmp_path):
    logo = "logo.svg"
    paths = ["app.py", logo]
    (tmp_path / logo).write_bytes(b"<svg/>")
    before = snapshot(tmp_path, paths, assets=[logo])
    changed = {logo: b"<svg><g/></svg>"}
    with pytest.raises(MissionError):
        publish(tmp_path, paths, before, changed, assets=[logo], check=allowed)
    assert (tmp_path / logo).read_bytes() == before[logo]
    (tmp_path / logo).write_bytes(changed[logo])
    with pytest.raises(MissionError):
        publish(
            tmp_path, paths, before, {**before, "app.py": b"demo"}, assets=[logo], check=allowed
        )
    assert not (tmp_path / "app.py").exists()


def test_failed_finalize_undoes_verified_files_and_can_be_retried(tmp_path):
    paths = ["app.py", "test.py"]
    (tmp_path / "app.py").write_bytes(b"before")
    before = snapshot(tmp_path, paths)
    after = {"app.py": b"after", "test.py": b"new"}
    observed = []

    def finalize():
        observed.append(snapshot(tmp_path, paths))
        if len(observed) == 1:
            raise OSError("database failed")

    with pytest.raises(MissionError):
        publish(tmp_path, paths, before, after, check=allowed, finalize=finalize)
    assert snapshot(tmp_path, paths) == before
    publish(tmp_path, paths, before, after, check=allowed, finalize=finalize)
    assert observed == [after, after]
    assert snapshot(tmp_path, paths) == after


def test_target_changed_while_staging_is_never_replaced(tmp_path, monkeypatch):
    target = tmp_path / "app.py"
    target.write_bytes(b"before")
    sync = os.fsync

    def race(fd):
        sync(fd)
        target.write_bytes(b"external")

    monkeypatch.setattr(os, "fsync", race)
    with pytest.raises(MissionError):
        publish(tmp_path, ["app.py"], {"app.py": b"before"}, {"app.py": b"new"}, check=allowed)
    assert target.read_bytes() == b"external"
    assert not list(tmp_path.rglob(".azom-*"))


def test_temporary_file_swap_does_not_publish_or_delete_unrelated_file(tmp_path, monkeypatch):
    from ecom_ops.orchestration.code_files import _Directory

    original = _Directory.read
    other = tmp_path / "other.py"
    other.write_bytes(b"external")

    def race(directory, name):
        if name.startswith(".azom-"):
            other.replace(tmp_path / name)
        return original(directory, name)

    monkeypatch.setattr(_Directory, "read", race)
    with pytest.raises(MissionError):
        publish(tmp_path, ["app.py"], {}, {"app.py": b"new"}, check=allowed)
    assert not (tmp_path / "app.py").exists()
    assert [p.read_bytes() for p in tmp_path.glob(".azom-*")] == [b"external"]
