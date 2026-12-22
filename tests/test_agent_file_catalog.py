"""Filename discovery in a pinned worktree. Only synthetic Git repositories."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlsplit

import pytest

from ecom_ops.orchestration import MissionError, code_files, workspaces
from test_agent_browser_check import needs_browser
from test_agent_coding import MODULE, PLAN
from test_agent_coding import space as space
from test_agent_sessions import ADMIN, _finish
from test_agent_sessions import repo as repo
from test_agent_sessions import svc as svc
from test_agent_workspaces import _git
from test_dashboard_agent_sessions import _finish as finish_ui
from test_dashboard_agent_sessions import _post_data, _start
from test_dashboard_missions import ADMIN as AUTH
from test_dashboard_missions import DASH, VIEWER
from test_dashboard_missions import client as client


def test_catalog_is_paginated_private_and_never_opens_the_suggested_sources(
    svc, space, monkeypatch
):
    sid, root = space
    (root / "src").mkdir()
    for i in range(63):
        (root / f"src/mod{i:02}.py").write_text("PRIVATE_SAMPLE")
    for name in ("notes.txt", "secret.json", "auth.yml", "binary.exe", "picture.png"):
        (root / name).write_text("PRIVATE_SAMPLE")
    _git(root, "add", "src", "secret.json", "auth.yml", "binary.exe", "picture.png")
    monkeypatch.setattr(code_files, "snapshot", lambda *_a, **_kw: pytest.fail("opened source"))
    options = dict(**ADMIN, expected_revision=2)
    result = svc.files(sid, **options)
    assert result["total"] == 65 and len(result["files"]) == result["next_offset"] == 60
    assert "PRIVATE_SAMPLE" not in json.dumps(result) and str(root) not in json.dumps(result)
    assert result["files"][0] == {"path": "picture.png", "read_only": True}
    more = svc.files(sid, **options, offset=result["next_offset"])
    assert more["next_offset"] is None and more["git_state"] == result["git_state"]
    assert {f["path"] for f in (*result["files"], *more["files"])} == {
        MODULE,
        "picture.png",
        *(f"src/mod{i:02}.py" for i in range(63)),
    }
    assert svc.files(sid, **options, query="SRC/MOD0")["total"] == 10
    assert svc.files(sid, **options, query="none")["files"] == []
    for invalid in (
        dict(query="/"),
        dict(query="../"),
        dict(query="value[0]"),
        dict(offset=-1),
        dict(offset=True),
        dict(expected_revision=1),
        dict(actor="jonatan"),
        dict(channel="telegram"),
    ):
        with pytest.raises(MissionError):
            svc.files(sid, **(options | invalid))


def test_unmerged_and_nonregular_index_entries_are_not_choices(monkeypatch):
    stage = [
        b"100644 id 0\tSafe.py",
        b"100644 id 0\tsafe.py",
        b"120000 id 0\tlink.py",
        b"100644 id 2\tconflict.py",
        b"160000 id 0\tgitlink.py",
        b"100755 id 0\tapp.py",
        b"100644 id 0\t.git/config.py",
        b"100644 id 0\tkeys/local.json",
        b"100644 id 0\tnode_modules/x.js",
        b"100644 id 0\tprivate-password.json",
    ]
    monkeypatch.setattr(workspaces, "_index", lambda *_: (None, "id", b"\0".join([*stage, b""])))
    _, names = workspaces.tracked(None, None, None)
    assert list(code_files.discoverable(names)) == ["app.py"]


def test_catalog_binds_code_job_to_the_index_and_cannot_replay_after_scope_change(svc, space):
    sid, root = space
    view = svc.files(sid, **ADMIN, expected_revision=2)
    opts = dict(**PLAN, git_state=view["git_state"], idempotency_key="chosen")
    (root / "notes.md").write_text("NEW")
    _git(root, "add", "notes.md")
    with pytest.raises(MissionError, match="index"):
        svc.code(sid, **opts)
    updated = svc.files(sid, **ADMIN, expected_revision=2)
    run = svc.code(sid, **(opts | {"git_state": updated["git_state"]}))
    with pytest.raises(MissionError):
        svc.code(sid, **opts)
    with pytest.raises(MissionError):
        svc.files(sid, **ADMIN, expected_revision=3)
    _finish(svc, run, "oscar")
    assert (root / MODULE).read_text().strip() == "value = 1"


def test_file_catalog_dashboard_has_private_revision_and_actor_checks(client, repo):
    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    finish_ui(path, AUTH)
    page = client.get(path, auth=AUTH)
    key = _post_data(page, path + "/code")
    assert 'data-code-files="' + path + '/files"' in page.get_data(as_text=True)
    data = key | dict(query="skills", offset="0")
    result = client.post(path + "/files", data=data, auth=AUTH)
    assert result.status_code == 200 and result.json["files"] == [
        dict(path=MODULE, read_only=False)
    ]
    assert "no-store" in result.headers["Cache-Control"]
    assert client.post(path + "/files", data=data, auth=VIEWER).status_code in (400, 403, 404)
    assert client.post(path + "/files", data=data | {"ticket": "bad"}, auth=AUTH).status_code == 400
    assert (
        client.post(path + "/files", data=data | {"actor": "oscar"}, auth=AUTH).status_code == 400
    )
    assert client.post(path + "/files", data=data | {"_csrf": ""}, auth=AUTH).status_code == 400
    assert client.post(path + "/files", data=data | {"offset": "-1"}, auth=AUTH).status_code == 400
    form = key | dict(
        goal=PLAN["goal"],
        write=MODULE,
        commands=json.dumps(PLAN["commands"][0]),
        git_state=result.json["git_state"],
    )
    assert client.post(path + "/code", data=form, auth=AUTH).status_code == 303
    assert client.post(path + "/files", data=data, auth=AUTH).status_code == 409
    assert finish_ui(path, AUTH)["status"] == "completed"


@needs_browser
def test_file_selection_in_offline_chromium_with_the_actual_dashboard(client, repo):
    from playwright.sync_api import sync_playwright

    from ecom_ops.integrations.wp.cdp_browser import find_browser_binary

    path = _start(client, AUTH, groups=["codebase"], worktree="1", goal="Granska kodbasen")
    finish_ui(path, AUTH)
    html = client.get(path, auth=AUTH).get_data(as_text=True)
    script = (DASH / "static/js/missions.js").read_text(encoding="utf-8")
    requests = []

    def fixture(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "agent.invalid":
            route.abort()
        elif url.path == path and req.method == "GET":
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif url.path == "/static/js/missions.js":
            route.fulfill(content_type="application/javascript", body=script)
        elif url.path == path + "/files" and req.method == "POST":
            form = dict(parse_qsl(req.post_data, keep_blank_values=True))
            requests.append(form["query"])
            result = client.post(url.path, auth=AUTH, data=form)
            route.fulfill(
                status=result.status_code, content_type="application/json", body=result.data
            )
        else:
            route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            chromium_sandbox=True,
            executable_path=str(find_browser_binary()),
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        try:
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(6000)
            page.route("**/*", fixture)
            page.goto("https://agent.invalid" + path)
            page.locator("[data-code-files] summary").click()
            page.get_by_role("button", name="Läs " + MODULE).click()
            assert page.locator("#code-read").input_value() == MODULE
            page.get_by_role("button", name="Ändra " + MODULE).press("Enter")
            assert page.locator("#code-write").input_value() == MODULE
            assert not page.locator("#code-read").input_value()
            assert len(page.locator('[name="git_state"]').input_value()) == 64
            page.locator("#code-filter").fill("missing")
            page.locator("#code-filter").press("Enter")
            page.get_by_text("Inga träffar.", exact=True).wait_for()
            assert requests == ["", "missing"]
            assert page.locator("#code-write").input_value() == MODULE
        finally:
            browser.close()
