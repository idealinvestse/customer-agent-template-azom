"""Only an explicitly requested, unchanged latest version may be reverted."""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from ecom_ops.orchestration import MissionError, code_decisions, code_files
from ecom_ops.orchestration.sessions import SessionService
from test_agent_coding import CHECK, MODULE, PLAN
from test_agent_coding import space as space
from test_agent_sessions import ADMIN, _finish, _mid
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_agent_sessions import _post_data, _start
from test_dashboard_missions import ADMIN as AUTH
from test_dashboard_missions import VIEWER
from test_dashboard_missions import client as client


@pytest.mark.parametrize("auto", [False, True])
def test_review_changes_then_undo_through_a_restarted_session(svc, space, auto):
    sid, root = space
    original = (root / MODULE).read_bytes()
    result = _finish(svc, svc.code(sid, **PLAN, team=True, apply=auto, checkpoint=auto), "oscar")
    digest = result["coding"]["after"]
    rev = 3
    if not auto:
        svc.apply_code(sid, **ADMIN, expected_revision=rev, sha256=digest, checkpoint=True)
        rev += 1
    assert (root / MODULE).read_bytes() != original
    service = SessionService(svc.base, background=False)
    undo = service.review_code(sid, **ADMIN, expected_revision=rev, saved=True)
    assert undo["saved"] and undo["sha256"] == digest
    assert undo["patches"][0]["new"].strip() == "value = 1"
    for opt in [dict(actor="jonatan"), dict(expected_revision=rev - 1), dict(sha256="0" * 64)]:
        with pytest.raises(MissionError):
            service.undo_code(sid, **(dict(**ADMIN, expected_revision=rev, sha256=digest) | opt))
    s = service.undo_code(sid, **ADMIN, expected_revision=rev, sha256=digest)
    assert s["revision"] == rev + 1 and not {"apply_code", "undo_code"}.intersection(
        s["available_actions"]
    )
    assert s["turns"][-1]["coding"]["reverted_at"]
    assert (root / MODULE).read_bytes() == original
    with service.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM code_checkpoints").fetchone()[0] == 0
    with pytest.raises(MissionError):
        service.undo_code(sid, **ADMIN, expected_revision=rev + 1, sha256=digest)


def test_created_file_in_an_explicit_checkpoint_is_removed_only_if_unchanged(
    svc, space, monkeypatch
):
    sid, root = space
    original = (root / MODULE).read_bytes()
    monkeypatch.setattr(
        code_decisions,
        "_simulate",
        lambda *a: dict(
            action="edit",
            edits=[
                dict(path="added.py", old="", new="created = 4\n"),
                dict(path=MODULE, old="value = 1", new="value = 8"),
            ],
        ),
    )
    result = _finish(
        svc,
        svc.code(sid, **(PLAN | dict(write=["added.py", MODULE], apply=True, checkpoint=True))),
        "oscar",
    )
    digest = result["coding"]["after"]
    assert result["coding"]["created_files"] == ["added.py"]
    assert (root / "added.py").is_file()
    assert any(
        p.get("remove")
        for p in svc.review_code(sid, **ADMIN, expected_revision=3, saved=True)["patches"]
    )
    (root / "added.py").write_bytes(b"custom = 5\n")
    with pytest.raises(MissionError):
        svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=digest)
    assert (root / "added.py").read_bytes() == b"custom = 5\n"
    (root / "added.py").write_bytes(b"created = 4\n")
    svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=digest)
    assert not (root / "added.py").exists() and (root / MODULE).read_bytes() == original


@pytest.mark.parametrize("reason", ["unrequested", "expired", "next_turn", "index", "changed_read"])
def test_missing_or_stale_checkpoints_never_overwrite_user_work(svc, space, reason):
    sid, root = space
    (root / "test.py").write_text("assert True")
    opts = PLAN | dict(read=["test.py"], apply=True, checkpoint=reason != "unrequested")
    s = svc.code(sid, **opts)
    result = _finish(svc, s, "oscar")
    if reason == "expired":
        with svc.store.connect(write=True) as db:
            svc.store.maintain(db, time.time() + 1900)
    if reason == "next_turn":
        svc.send(sid, **ADMIN, expected_revision=3, goal="Granska arbetsytan")
    if reason == "index":
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "add", MODULE], cwd=root, check=True
        )
    if reason == "changed_read":
        (root / "test.py").write_text("assert False")
    with pytest.raises(MissionError):
        svc.undo_code(sid, **ADMIN, expected_revision=3, sha256=result["coding"]["after"])
    assert (root / MODULE).read_text().strip() == "value = 3"
    if reason in ("unrequested", "expired", "next_turn"):
        with svc.store.connect() as db:
            assert not db.execute(
                "SELECT * FROM code_checkpoints WHERE mission_id=?", (_mid(s),)
            ).fetchone()


def test_restore_failure_rolls_back_removal_and_preexisting_empty_file(tmp_path):
    previous = {"empty.py": b""}
    applied = {"new.py": b"pass\n", "empty.py": b"x=3\n"}
    for path, data in applied.items():
        (tmp_path / path).write_bytes(data)

    def fail_commit():
        raise OSError("test database unavailable")

    with pytest.raises(MissionError):
        code_files.restore_checkpoint(
            tmp_path,
            list(applied),
            applied,
            previous,
            created=["new.py"],
            assets=[],
            expected_sha256=code_files.digest(previous),
            check=lambda: None,
            finalize=fail_commit,
        )
    assert code_files.snapshot(tmp_path, list(applied)) == applied
    with pytest.raises(MissionError):
        code_files.restore_checkpoint(
            tmp_path,
            list(applied),
            applied,
            previous,
            created=[],
            assets=[],
            expected_sha256=code_files.digest(previous),
            check=lambda: None,
            finalize=lambda: None,
        )


def test_dashboard_undo_has_separate_owner_action_and_reverse_diff(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    assert finish_ui(path, AUTH)["status"] == "completed"
    fields = _post_data(client.get(path, auth=AUTH), path + "/code")
    opts = dict(**fields, goal=PLAN["goal"], write=MODULE, commands=json.dumps(CHECK))
    assert client.post(path + "/code", auth=AUTH, data=opts).status_code == 303
    assert finish_ui(path, AUTH)["status"] == "completed"
    save = path + "/apply_code"
    fields = _post_data(client.get(path + "/diff", auth=AUTH), save)
    assert client.post(save, auth=AUTH, data=fields | dict(checkpoint="1")).status_code == 303
    assert "Granska och ångra" in client.get(path, auth=AUTH).get_data(as_text=True)
    request = path + "/undo_code"
    diff = client.get(path + "/diff?saved=1", auth=AUTH)
    assert "Begär rättning" not in diff.get_data(as_text=True)
    undo = _post_data(diff, request)
    assert client.post(request, auth=AUTH, data=fields).status_code == 400
    assert client.post(request, auth=VIEWER, data=undo).status_code == 403
    assert client.post(request, auth=AUTH, data=undo).status_code == 303
    page = client.get(path, auth=AUTH).get_data(as_text=True)
    assert "har ångrats" in page and "Granska och ångra" not in page
