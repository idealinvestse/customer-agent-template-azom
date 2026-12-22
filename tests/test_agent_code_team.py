"""Independent offline code agents, real worktrees and the production queue."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from ecom_ops.orchestration import MissionError, code_decisions, code_team, driver, worker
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
from test_team_driver import team as team

TWO = PLAN | dict(team=True, write=[MODULE, "other.py"])
ASSIGN = dict(action="delegate", assignments=[dict(files=[MODULE], objective="Justera värdet")])


def _step(svc, mid):
    claimed = svc.store.claim("mock", mid)
    assert claimed
    worker._run(svc.store, *claimed)
    return svc.get(mid, **ADMIN)


def _drafts(svc):
    with svc.store.connect() as db:
        return db.execute("SELECT COUNT(*) FROM code_drafts").fetchone()[0]


def test_two_parallel_authors_share_only_the_baseline_and_then_review(svc, space, monkeypatch):
    sid, root = space
    (root / "other.py").write_text("value = 1\n")
    sync = threading.Barrier(2)
    seen = []
    original = code_decisions.decide
    options = TWO | {"goal": "Justera båda värdena"}

    def author(row, files, *args):
        seen.append((row["_coding"]["write"], sorted(v.strip() for v in files.values())))
        sync.wait(timeout=8)
        # Only the synthetic responder knows the replacement text.
        return original(row | {"goal": PLAN["goal"]}, files, *args)

    monkeypatch.setattr(code_decisions, "decide", author)
    s = svc.code(sid, **options, idempotency_key="parallel")
    assert _mid(svc.code(sid, **options, idempotency_key="parallel")) == _mid(s)
    with pytest.raises(MissionError):
        svc.code(sid, **(options | {"team": False}), idempotency_key="parallel")
    row = _finish(svc, s, "oscar")
    assert sorted(seen) == sorted(([p], [b"value = 1"] * 2) for p in TWO["write"])
    assert [t["role"] for t in row["tasks"]] == [
        "code_plan",
        "code_author",
        "code_author",
        "code_review",
    ]
    assert row["tasks"][-1]["depends_on"] == ["author-1-1", "author-1-2"]
    assert row["collaboration"]["calls"] == 4 and row["collaboration"]["diverse"]
    assert row["coding"]["reviewed_sha256"] == row["coding"]["after"]
    assert row["coding"]["reviewer"] == "mock-reviewer"
    assert _drafts(svc) == 0
    assert "value = 3" not in json.dumps(row["tasks"])
    assert (root / MODULE).read_text().strip() == "value = 1"
    preview = svc.review_code(sid, **ADMIN, expected_revision=3)
    assert {patch["path"] for patch in preview["patches"]} == set(TWO["write"])
    saved = svc.apply_code(sid, **ADMIN, expected_revision=3, sha256=preview["sha256"])
    assert saved["turns"][-1]["coding"]["applied"]
    assert all((root / p).read_text().strip() == "value = 3" for p in TWO["write"])


def test_separate_leases_recover_after_scheduler_restart_and_reject_missing_draft(svc, space):
    sid, root = space
    mid = _mid(svc.code(sid, **PLAN, team=True, apply=True))
    assert _step(svc, mid)["tasks"][1]["status"] == "pending"
    restarted = SessionService(svc.base, background=False)
    assert _step(restarted, mid)["tasks"][1]["status"] == "succeeded"
    assert _drafts(svc) == 1
    with svc.store.connect(write=True) as db:
        db.execute("UPDATE code_drafts SET changes='{}'")
    result = _step(svc, mid)
    assert result["status"] == "failed" and not result["coding"]["applied"]
    assert _drafts(svc) == 0 and result["collaboration"]["calls"] == 2
    assert (root / MODULE).read_text().strip() == "value = 1"


def test_cancel_before_integration_discards_private_drafts_and_late_work(svc, space):
    sid, root = space
    mid = _mid(svc.code(sid, **TWO, apply=True))
    _step(svc, mid)
    _step(svc, mid)
    late = svc.store.claim("mock", mid)
    assert _drafts(svc) == 1
    svc.control(mid, "cancel", **ADMIN)
    worker._run(svc.store, *late)
    assert _drafts(svc) == 0
    result = svc.get(mid, **ADMIN)
    assert result["status"] == "cancelled" and not result["coding"]["applied"]
    assert result["collaboration"]["calls"] == 2
    assert (root / MODULE).read_text().strip() == "value = 1"


def test_independent_reviewer_returns_one_file_then_rechecks_combined_change(
    svc, space, monkeypatch
):
    sid, root = space
    (root / "other.py").write_text("value = 1\n")
    reviews = []
    original = code_team.review

    def review(job, files, feedback, authors):
        reviews.append((files[MODULE].strip(), files["other.py"].strip(), authors))
        answer = original(job, files, feedback, authors)
        if len(reviews) == 1:
            answer["decision"] = dict(
                action="revise", path=MODULE, line=1, reason="Öka värdet ytterligare"
            )
        return answer

    simulate = code_decisions._simulate

    def correction(goal, plan, files, feedback):
        if feedback.get("review"):
            assert plan["write"] == [MODULE] and plan["read"] == ["other.py"]
            return dict(action="edit", edits=[dict(path=MODULE, old="value = 3", new="value = 4")])
        return simulate(goal, plan, files, feedback)

    monkeypatch.setattr(code_team, "review", review)
    monkeypatch.setattr(code_decisions, "_simulate", correction)
    result = _finish(svc, svc.code(sid, **TWO, apply=True), "oscar")
    assert reviews == [
        (b"value = 3", b"value = 3", ["mock"]),
        (b"value = 4", b"value = 3", ["mock"]),
    ]
    assert (root / MODULE).read_text().strip() == "value = 4"
    assert result["collaboration"]["calls"] == 6 and result["collaboration"]["revisions"] == 1
    assert len(result["coding"]["rounds"]) == 3 and _drafts(svc) == 0


def test_failed_integration_routes_to_repair_before_reviewer(svc, space, monkeypatch):
    sid, root = space

    def simulate(goal, plan, files, feedback):
        broken = files[MODULE].strip() == b"value ="
        assert feedback["ok"] != broken
        return dict(
            action="edit",
            edits=[
                dict(
                    path=MODULE,
                    old="value =" if broken else "value = 1",
                    new="value = 4" if broken else "value =",
                )
            ],
        )

    monkeypatch.setattr(code_decisions, "_simulate", simulate)
    result = _finish(svc, svc.code(sid, **PLAN, team=True, apply=True), "oscar")
    assert [r["ok"] for r in result["coding"]["rounds"]] == [True, False, True]
    assert result["tasks"][2]["calls"] == 0
    assert result["collaboration"]["calls"] == 4
    assert (root / MODULE).read_text().strip() == "value = 4"


@pytest.mark.parametrize("reason", ["same", "stop", "changed", "cancel", "budget"])
def test_failed_or_stale_review_cannot_publish(svc, space, monkeypatch, reason):
    sid, root = space
    original = code_team.review

    def review(job, *args):
        if reason == "budget":
            with svc.store.connect(write=True) as db:
                row = svc.store.load(db, job.row["id"])
                row["collaboration"]["calls"] = 24
                svc.store.save(db, row)
        answer = original(job, *args)
        if reason == "same":
            answer["model"] = "provider/mock-2026-01-01"
        if reason == "stop":
            answer["decision"] = dict(action="stop")
        if reason == "changed":
            (root / MODULE).write_text("value = 8")
        if reason == "cancel":
            svc.control(job.row["id"], "cancel", **ADMIN)
        return answer

    monkeypatch.setattr(code_team, "review", review)
    result = svc.wait(_mid(svc.code(sid, **PLAN, apply=True, team=True)), **ADMIN, timeout=15)
    assert result["status"] == ("cancelled" if reason == "cancel" else "failed")
    if reason == "same":
        assert result["tasks"][-1]["code"] == "model_not_distinct"
    if reason == "budget":
        assert result["tasks"][-1]["code"] == "budget_exhausted"
    assert _drafts(svc) == 0 and not result["coding"]["applied"]
    assert (root / MODULE).read_text().strip() == (
        "value = 8" if reason == "changed" else "value = 1"
    )


def test_partition_and_review_contracts_are_closed():
    raw = json.dumps(ASSIGN)
    assert code_team.partition(raw, [MODULE]) == ASSIGN
    for invalid in (
        raw,
        '{"action":"stop","action":"stop"}',
        "{}",
        "[]",
        json.dumps(ASSIGN | {"apply": True}),
        json.dumps(dict(action="delegate", assignments=ASSIGN["assignments"] * 2)),
    ):
        with pytest.raises(ValueError):
            code_team.partition(invalid, [MODULE, "two.py"])
    files = {"a.py": b"pass", "b.py": b"pass"}
    approve = dict(action="accept", files=list(files))
    revise = dict(action="revise", path="a.py", line=1, reason="Kontrollera värdet")
    for item in [approve, revise]:
        assert code_team.verdict(json.dumps(item), files, list(files), files) == item
    for item in [
        approve | dict(files=["b.py"]),
        approve | dict(files=["a.py"] * 2),
        revise | dict(path="c.py"),
        revise | dict(line=True),
        revise | dict(line=2),
        revise | dict(reason="a@example.org"),
    ]:
        with pytest.raises(ValueError):
            code_team.verdict(json.dumps(item), files, list(files), files)


def test_real_router_excludes_author_and_binds_decision_to_the_patch(team):
    plan = dict(write=[MODULE], read=[], page=None, commands=[CHECK], steps=[])
    job = SimpleNamespace(
        row=dict(mode="live", goal="Justera värdet"),
        plan=plan,
        before={MODULE: b"value = 1\n"},
        remaining=lambda: 60,
        _reserve=lambda: team.events.append("reserve"),
    )
    team.add("chatgpt_oauth", model="gpt-alpha", value=json.dumps(ASSIGN))
    team.add("xai_grok_build", value=json.dumps(dict(action="accept", files=[MODULE])))
    assert code_team.plan(job, job.before, {})["decision"] == ASSIGN
    result = code_team.review(job, {MODULE: b"value = 3\n"}, {"ok": True}, ["gpt-alpha"])
    assert result["model"] != "gpt-alpha" and result["decision"]["action"] == "accept"
    assert team.events.count("reserve") == 2
    body = json.loads(team.events[-1].messages[-1]["content"].splitlines()[2])
    assert body["changes"][0]["old"] == "value = 1\n"
    assert body["changes"][0]["new"] == "value = 3\n"
    with pytest.raises(driver.DriverError, match="model_not_distinct"):
        code_team.review(job, {MODULE: b"value = 3\n"}, {}, ["gpt-alpha", result["model"]])


def test_dashboard_team_control_and_results(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    assert finish_ui(path, AUTH)["status"] == "completed"
    endpoint = path + "/code"
    fields = _post_data(client.get(path, auth=AUTH), endpoint)
    options = dict(**fields, goal=PLAN["goal"], write=MODULE, commands=json.dumps(CHECK), team="1")
    for flag in ("team", "distinct_authors"):
        assert client.post(endpoint, auth=AUTH, data=options | {flag: "true"}).status_code == 400
    assert client.post(endpoint, auth=VIEWER, data=options).status_code == 403
    assert client.post(endpoint, auth=AUTH, data=options).status_code == 303
    row = finish_ui(path, AUTH)
    assert row["status"] == "completed" and row["coding"]["team"]
    page = client.get(path, auth=AUTH).get_data(as_text=True)
    assert "Simulerad granskning" in page and "Kodsamordnare" in page
    assert MODULE in page and "draft_sha256" not in page


@pytest.mark.parametrize("as_team", [False, True])
def test_revise_preview_keeps_existing_edits_and_rechecks_selected_file(
    svc, space, as_team, monkeypatch
):
    sid, root = space
    (root / "other.py").write_text("value = 1\n")
    _finish(svc, svc.code(sid, **(TWO | dict(team=as_team)), allow_commands=True), "oscar")
    preview = svc.review_code(sid, **ADMIN, expected_revision=3)
    options = dict(
        **ADMIN,
        expected_revision=3,
        sha256=preview["sha256"],
        path=MODULE,
        line=1,
        goal='Byt "value = 3" mot "value = 7"',
        idempotency_key="reply-one",
    )
    for invalid in [
        dict(path="no.py"),
        dict(actor="jonatan"),
        dict(sha256="0" * 64),
        dict(line=2),
        dict(line=True),
    ]:
        with pytest.raises(MissionError):
            svc.revise_code(sid, **(options | invalid))
    session = svc.revise_code(sid, **options)
    assert _mid(svc.revise_code(sid, **options)) == _mid(session)
    with pytest.raises(MissionError):
        svc.apply_code(sid, **ADMIN, expected_revision=3, sha256=preview["sha256"])
    sim = code_decisions._simulate

    def correct(goal, plan, files, feedback):
        assert plan["write"] == [MODULE] and plan["read"] == ["other.py"]
        assert not plan["allow_commands"] and not plan["apply"]
        assert plan["revision"]["original_goal"] == PLAN["goal"]
        assert files[MODULE].strip() == b"value = 3"
        return sim(goal, plan, files, feedback)

    monkeypatch.setattr(code_decisions, "_simulate", correct)
    row = _finish(SessionService(svc.base, background=False), session, "oscar")
    job = row["coding"]
    assert job["mode"] == "preview" and job["revision"]["sha256"] == preview["sha256"]
    assert len(job["rounds"]) == 2 and job["after"] != preview["sha256"]
    if as_team:
        assert job["reviewed_sha256"] == job["after"]
    assert _drafts(svc) == 0
    assert (root / MODULE).read_text().strip() == "value = 1"
    edited = svc.review_code(sid, **ADMIN, expected_revision=4)
    assert len(edited["patches"]) == (2 if as_team else 1)
    svc.apply_code(sid, **ADMIN, expected_revision=4, sha256=edited["sha256"])
    assert (root / MODULE).read_text().strip() == "value = 7"
    assert (root / "other.py").read_text().strip() == ("value = 3" if as_team else "value = 1")


def test_revision_does_not_run_on_changed_base(svc, space):
    sid, root = space
    _finish(svc, svc.code(sid, **PLAN), "oscar")
    preview = svc.review_code(sid, **ADMIN, expected_revision=3)
    s = svc.revise_code(
        sid,
        **ADMIN,
        expected_revision=3,
        sha256=preview["sha256"],
        path=MODULE,
        line=1,
        goal="Korrigera kodförslaget",
    )
    (root / MODULE).write_text("value = 8")
    row = svc.wait(_mid(s), **ADMIN, timeout=15)
    assert row["status"] == "failed" and row["collaboration"]["calls"] == 0
    assert _drafts(svc) == 0


def test_revise_form_checks_signed_action_and_selected_line(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    assert finish_ui(path, AUTH)["status"] == "completed"
    fields = _post_data(client.get(path, auth=AUTH), path + "/code")
    opts = dict(**fields, goal=PLAN["goal"], write=MODULE, commands=json.dumps(CHECK))
    assert client.post(path + "/code", auth=AUTH, data=opts).status_code == 303
    assert finish_ui(path, AUTH)["status"] == "completed"
    diff = client.get(path + "/diff", auth=AUTH)
    endpoint = path + "/revise_code"
    fields = _post_data(diff, endpoint)
    assert fields["path"] == MODULE
    data = fields | dict(line="1", goal='Byt "value = 3" mot "value = 4"')
    assert client.post(endpoint, auth=VIEWER, data=data).status_code == 403
    assert client.post(endpoint, auth=AUTH, data=data | dict(apply="1")).status_code == 400
    assert client.post(endpoint, auth=AUTH, data=data | dict(line="0")).status_code == 400
    assert client.post(endpoint, auth=AUTH, data=data).status_code == 303
    assert client.post(endpoint, auth=AUTH, data=data).status_code == 303
    assert finish_ui(path, AUTH)["status"] == "completed"
    updated = client.get(path + "/diff", auth=AUTH).get_data(as_text=True)
    assert "value = <mark>4</mark>" in updated


def test_team_revision_cli(repo, capsys):
    from ecom_ops.cli import main

    def run(*argv):
        assert main(["--mock", "--actor", "oscar", "ops", "missions", "session", *argv]) == 0
        return json.loads(capsys.readouterr().out)

    session = run("start", "--goal", "Granska koden", "--groups", "codebase", "--worktree")
    sid = session["id"]
    result = run(
        "code",
        sid,
        "--revision",
        "2",
        "--team",
        "--goal",
        PLAN["goal"],
        "--write",
        MODULE,
        "--command",
        json.dumps(CHECK),
    )
    assert result["turns"][-1]["coding"]["team"]
    diff = run("diff", sid, "--revision", "3")
    result = run(
        "revise-code",
        sid,
        "--revision",
        "3",
        "--path",
        MODULE,
        "--line",
        "1",
        "--sha256",
        diff["sha256"],
        "--goal",
        'Byt "value = 3" mot "value = 4"',
    )
    assert result["turns"][-1]["coding"]["reviewed_sha256"] != diff["sha256"]
    assert run("diff", sid, "--revision", "4")["patches"][0]["new"].strip() == "value = 4"


@pytest.mark.parametrize(
    "team_mode,count", [(False, 1), (True, 0), (True, True), (True, 3), (True, "2")]
)
def test_operator_requires_a_feasible_team_size(svc, space, team_mode, count):
    sid, _ = space
    with pytest.raises(MissionError):
        svc.code(sid, **(TWO | {"team": team_mode}), authors=count)
    assert svc.session(sid, **ADMIN)["revision"] == 2


def test_explicit_author_count_applies_to_the_first_wave_and_is_checked_on_model_output(svc, space):
    sid, root = space
    (root / "other.py").write_text("value = 1\n")
    row = _finish(svc, svc.code(sid, **TWO, authors=1), "oscar")
    authors = [t for t in row["tasks"] if t["role"] == "code_author"]
    assert row["coding"]["requested_authors"] == len(authors) == 1
    assert authors[0]["paths"] == TWO["write"]
    single = dict(
        action="delegate", assignments=[dict(files=TWO["write"], objective="Justera värdena")]
    )
    assert code_team.partition(json.dumps(single), TWO["write"], 1) == single
    with pytest.raises(ValueError):
        code_team.partition(json.dumps(single), TWO["write"], 2)
