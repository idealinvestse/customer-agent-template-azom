"""Explicit Oscar-only worktree jobs. Authorize, verify an in-memory copy, then publish."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path

from ecom_ops.security import collect_env_secret_values

from . import code_decisions, code_files, command_box, driver, sessions, workspaces
from .protocol import clean_goal
from .service import _digest, _key, _scope, source_authorized
from .state import MissionError, event, settle
from .turns import StopTurn, failure

_INVALID = "Ange filer och minst ett kontrollkommando eller en lokal HTML-sida."
_DENIED = "Kodjobb kräver Oscar och en ledig Git-arbetsyta med området codebase."
_APP = (
    "Välj en Python- eller Node-app från listorna och en sidväg som /kassa. Mediefiler stöds inte."
)
_COMMAND = "Ange varje kommando som en JSON-lista med programnamn och argument utan hemligheter."
_ARG = re.compile(r"[A-Za-z0-9_./:+,-]{1,240}")
_PRIVATE = re.compile(
    r"(?i)secret|token|password|passwd|authorization|api[_-]?key|bearer|auth\.json|\.env|://|\b(?:sk-|gh[pousr]_)[\w-]{10,}"
)


def parse_commands(lines):
    try:
        return [json.loads(line) for line in lines if line.strip()]
    except (ValueError, RecursionError):
        raise MissionError(_COMMAND) from None


def _plan(
    write,
    read,
    commands,
    page,
    apply,
    allow_commands,
    steps,
    app=None,
    max_change_percent=None,
    *,
    select_writes=False,
):
    from .app_box import valid_entry
    from .browser_check import valid_app_page, valid_steps

    editing = bool(write or select_writes)
    if max_change_percent is not None and (
        type(max_change_percent) is not int
        or not 0 <= max_change_percent <= 100
        or not page
        or not editing
    ):
        raise MissionError(
            "Ange en bildgräns mellan 0 och 100 procent vid redigering med webbläsarkontroll."
        )
    if not valid_steps(steps, dynamic=app is not None) or (steps and not page):
        raise MissionError(
            "Välj en sida och högst sex giltiga steg. Använd response direkt efter click, Enter eller Space och bara i en webbapp."
        )
    if (
        not all(isinstance(v, list) for v in (write, read, commands))
        or len(commands) > 4
        or not (commands or page)
        or type(apply) is not bool
        or type(allow_commands) is not bool
        or (not editing and (apply or allow_commands))
    ):
        raise MissionError(_INVALID)
    paths = (
        []
        if select_writes and not (write or read)
        else code_files.validate_paths(write + read, media=True)
    )
    if write:
        code_files.validate_paths(write)
    assets = [p for p in read if Path(p).suffix.lower() in code_files.MEDIA_SUFFIXES]
    if assets and not page:
        raise MissionError("Mediefiler kräver en visuell kontroll.")
    if app is not None:
        # A dynamic check serves one web module from a disposable container. The
        # page is then a route inside that application, never a host or a file.
        if not valid_entry(app) or app not in paths or assets or not valid_app_page(page):
            raise MissionError(_APP)
    elif page is not None and (
        not isinstance(page, str)
        or page not in paths
        or not page.lower().endswith((".htm", ".html"))
    ):
        raise MissionError(_INVALID)
    try:
        commands = [command_box.validate(cmd) for cmd in commands]
    except ValueError:
        raise MissionError(_COMMAND) from None
    private = collect_env_secret_values()
    if any(_PRIVATE.search(step) or any(v in step for v in private) for step in steps):
        raise MissionError(_INVALID)
    for argv in commands:
        if any(
            not _ARG.fullmatch(a) or _PRIVATE.search(a) or any(v and v in a for v in private)
            for a in argv
        ):
            raise MissionError(_COMMAND)
    return dict(
        max_change_percent=max_change_percent,
        assets=assets,
        steps=list(steps),
        write=list(write),
        read=list(read),
        commands=commands,
        page=page,
        app=app,
        apply=apply,
        allow_commands=allow_commands,
    )


def _ready(db, sid, scope, revision):
    s = sessions._load(db, sid, scope, revision)
    if "code" not in sessions._actions(s, sessions._last(db, s)) or not source_authorized(s):
        raise MissionError(_DENIED)
    return s


def catalog(service, sid, *, actor, expected_revision, channel="cli", query="", offset=0):
    """Offer bounded, private filename suggestions. The selection grants no access itself."""
    scope = _scope(actor, channel, None)
    if channel not in ("cli", "dashboard") or not sessions.workspace_allowed(scope["actor"]):
        raise MissionError(_DENIED)
    if (
        type(offset) is not int
        or not 0 <= offset <= 30000
        or not isinstance(query, str)
        or not re.fullmatch(r"[A-Za-z0-9_./-]{0,160}", query)
        or query.startswith("/")
        or ".." in query
    ):
        raise MissionError("Sök efter en del av en relativ sökväg i Git.")
    revision = sessions._revision(expected_revision)
    with service.store.connect() as db:
        session = _ready(db, sid, scope, revision)
    git_state, tracked = workspaces.tracked(service.base, sid, session["workspace"])
    search = query.lower()
    matches = sorted(
        (name for name in code_files.discoverable(tracked) if search in name.lower()),
        key=str.lower,
    )
    with service.store.connect() as db:
        _ready(db, sid, scope, revision)
    limit = 60
    return dict(
        session_id=sid,
        revision=revision,
        git_state=git_state,
        total=len(matches),
        next_offset=offset + limit if offset + limit < len(matches) else None,
        files=[
            dict(path=name, read_only=Path(name).suffix.lower() in code_files.MEDIA_SUFFIXES)
            for name in matches[offset : offset + limit]
        ],
    )


def start(
    service,
    sid,
    *,
    actor,
    goal,
    expected_revision,
    write=None,
    read=None,
    edit_under=None,
    read_under=None,
    commands=None,
    page=None,
    steps=None,
    app=None,
    max_change_percent=None,
    apply=False,
    allow_commands=False,
    team=False,
    authors=None,
    distinct_authors=False,
    record_steps=False,
    visual_check=None,
    local_models=False,
    checkpoint=False,
    git_state=None,
    channel="cli",
    peer_id=None,
    idempotency_key=None,
):
    scope = _scope(actor, channel, peer_id)
    if channel not in ("cli", "dashboard") or not sessions.workspace_allowed(scope["actor"]):
        raise MissionError(_DENIED)
    from . import code_scout

    goal = clean_goal(goal)
    selection = code_scout.scope(edit_under, read_under)
    editing = bool(write or edit_under)
    if selection and not editing:
        raise MissionError("Välj minst en redigerbar fil eller en mapp för redigering.")
    plan = _plan(
        [] if write is None else write,
        [] if read is None else read,
        [] if commands is None else commands,
        page,
        apply,
        allow_commands,
        [] if steps is None else steps,
        app,
        max_change_percent,
        select_writes=bool(edit_under),
    )
    if selection:
        plan["selection"] = selection
    if visual_check is not None:
        from ecom_ops.model_router.local_inference import visual_enabled

        if not page or not visual_enabled():
            raise MissionError(
                "Bildbedömning kräver en sida och en separat lokal bildmodell i testläge."
            )
        plan["visual_check"] = clean_goal(visual_check)
    if type(local_models) is not bool or (local_models and not editing and not visual_check):
        raise MissionError("Lokala modeller kräver ett redigeringsuppdrag eller en bildbedömning.")
    if local_models:
        from .service import local_models as require_local

        plan["local_pool"] = require_local(scope["actor"], channel)
    if type(checkpoint) is not bool or (checkpoint and not apply):
        raise MissionError(
            "Välj automatisk sparning eller begär en återställningspunkt när du godkänner förslaget."
        )
    if checkpoint:
        plan["checkpoint"] = True
    if type(record_steps) is not bool or (record_steps and not plan["steps"]):
        raise MissionError("Välj minst ett webbläsarsteg för att spara en bildserie.")
    if record_steps:
        plan["record_steps"] = True
    if type(team) is not bool or (team and not editing):
        raise MissionError("Ett kodteam behöver minst en redigerbar fil.")
    if team:
        plan["team"] = True
    if authors is not None:
        from .code_team import MAX_AUTHORS

        if (
            not team
            or type(authors) is not int
            or not 1 <= authors <= MAX_AUTHORS
            or (not edit_under and authors > len(plan["write"]))
        ):
            raise MissionError("Välj kodteam och en till tre kodagenter med minst en fil var.")
        plan["authors"] = authors
    if type(distinct_authors) is not bool or (distinct_authors and (authors or 0) < 2):
        raise MissionError("Välj kodteam och två eller tre författare för separata modeller.")
    if distinct_authors:
        plan["distinct_authors"] = True
    if git_state is not None and (
        not isinstance(git_state, str) or not re.fullmatch("[a-f0-9]{64}", git_state)
    ):
        raise MissionError("Kontrollera Git-versionen från fillistan.")
    key = _key(scope, channel, idempotency_key)
    intent = _digest(
        "code",
        sid,
        sessions._revision(expected_revision),
        goal,
        plan,
        *([git_state] if git_state else []),
    )
    store = service.store
    with store.connect() as db:
        prior = sessions._replay(db, key, intent)
        if not prior:
            session = _ready(db, sid, scope, expected_revision)
    if not prior:
        if distinct_authors and session["mode"] == "mock":
            from ecom_ops.model_router.local_inference import independent_reviewer

            reviewer = independent_reviewer(
                plan.get("local_pool") or session.get("_local_pool"),
                authors,
                driver.canonical_model,
            )
            if not reviewer:
                raise MissionError(
                    "Välj lokala modeller med en separat modell per författare och en oberoende granskare."
                )
            plan["reserved_reviewer"] = reviewer
        if visual_check and not local_models and not session.get("_local_pool"):
            raise MissionError("Välj lokala modeller för bildbedömning.")
        root, plan["git_state"] = workspaces.coding_root(
            service.base, sid, session["workspace"], expected=git_state
        )
        if selection:
            code_scout.bind(plan, service.base, sid, session["workspace"], root)
        fixed = plan["write"] + plan["read"]
        files = code_files.snapshot(root, fixed, assets=plan["assets"]) if fixed else {}
        if not files.keys() >= set(plan["read"]):
            raise MissionError("En läsfil saknas i arbetsytan.")
        plan["before"] = code_files.digest(files)
        with store.connect(write=True) as db:
            store.maintain(db, time.time())
            prior = sessions._replay(db, key, intent)
            if not prior:
                session = _ready(db, sid, scope, expected_revision)
                row = enqueue(store, db, session, goal, plan)
                if key:
                    db.execute("INSERT INTO session_requests VALUES (?,?,?)", (key, intent, sid))
        if not prior:
            service._wake(row)
    return service.session(sid, actor=actor, channel=channel)


def enqueue(store, db, session, goal, plan):
    row = sessions._enqueue(db, session, goal)
    row.pop("interactive", None)
    if plan.get("selection"):
        from .team import coding_task

        row["tasks"] = [coding_task("code_scout", "code-scout", "Filval", goal)]
    elif plan.get("team"):
        from .team import coding_task

        row["tasks"] = [coding_task("code_plan", "code-plan", "Kodsamordnare", goal)]
    else:
        row["tasks"][0].update(label="Kodagent", role="coder", tool="model_coder")
    if plan.get("local_pool"):
        row["_local_pool"] = plan["local_pool"]
        row["collaboration"]["simulation"] = False
    row["_coding"] = plan
    row["coding"] = dict(
        before=plan["before"],
        team=plan.get("team", False),
        **({"requested_authors": plan["authors"]} if plan.get("authors") else {}),
        **({"distinct_authors": True} if plan.get("distinct_authors") else {}),
        **(
            {"repositories": ["azom", *row["_workspace"]["repositories"]]}
            if row["_workspace"].get("repositories")
            else {}
        ),
        local_models=bool(row.get("_local_pool")),
        record_steps=plan.get("record_steps", False),
        **({"visual_check": plan["visual_check"]} if plan.get("visual_check") else {}),
        apply=plan["apply"],
        applied=False,
        mode="verify"
        if not (plan["write"] or plan.get("selection"))
        else "apply"
        if plan["apply"]
        else "preview",
        changed=[],
        rounds=[],
        diagnostics=[],
        page=plan["page"],
        app=plan.get("app"),
        steps=plan.get("steps", []),
        max_change_percent=plan.get("max_change_percent"),
    )
    if plan.get("selection"):
        from .code_scout import summary

        row["coding"]["selection"] = summary(plan)
    if plan.get("revision"):
        row["coding"]["revision"] = plan["revision"]
    store.save(db, row)
    return row


def _changes(before, after):
    for path, data in after.items():
        if before.get(path) == data:
            continue
        old = Counter(before.get(path, b"").splitlines(keepends=True))
        new = Counter(data.splitlines(keepends=True))
        yield dict(path=path, added=sum((new - old).values()), removed=sum((old - new).values()))


class _Job:
    def __init__(self, store, row, task):
        self.store = store
        self.row = row
        self.plan = row["_coding"]
        self.paths = self.plan["write"] + self.plan["read"]
        self.task = task
        self.claim = row["id"], task["id"], task["lease"]["token"]
        self.deadline = task["lease"]["deadline"]
        self.started = time.monotonic()
        self.result = row["coding"]
        self.routes = []
        self.models = []
        self.visual_models = []
        self.visual_route = ""
        self.diagnostics = []
        self.model = self.route = ""
        self.steps = 0
        self.actions = []
        self.last_inspection = None
        self.repeat = None
        self.baseline = {}

    def remaining(self):
        return self.deadline - time.time()

    def _authorized(self):
        if time.time() >= self.deadline:
            raise StopTurn("timeout")
        if not source_authorized(self.row):
            raise StopTurn("access_revoked")

    def check(self):
        self._authorized()
        if not self.store.still_owned(*self.claim):
            raise StopTurn("access_revoked")

    def _reserve(self):
        self.check()
        self.store.reserve_call(*self.claim)

    def _current(self, db):
        row = self.store.load(db, self.row["id"])
        task = next((t for t in row["tasks"] if t["id"] == self.claim[1]), None)
        if (
            not task
            or task.get("lease", {}).get("token") != self.claim[2]
            or not sessions.current_session_run(db, row)
            or row["_coding"] != self.plan
        ):
            raise StopTurn("access_revoked")
        self._authorized()
        # Concurrent authors must never replace a sibling's progress snapshot.
        if self.task["role"] != "code_author":
            row["coding"] = self.result
        elif self.diagnostics:
            row["coding"]["diagnostics"].extend(self.diagnostics)
            self.diagnostics.clear()
        for model in self.models + self.visual_models:
            if model not in row["collaboration"]["models"]:
                row["collaboration"]["models"].append(model)
        task.update(
            model=self.model or (self.visual_models[-1] if self.visual_models else ""),
            route=self.route or self.visual_route,
            failed_routes=self.routes,
            turns=self.steps,
            _models=self.models,
        )
        if self.actions:
            task["actions"] = list(self.actions)
        return row, task

    def _root(self):
        return workspaces.coding_root(
            self.store.path.parent,
            self.row["session_id"],
            self.row["_workspace"],
            expected=self.plan.get("git_state"),
        )[0]

    def _checkpoint(self, message, images=None):
        with self.store.connect(write=True) as db:
            row, task = self._current(db)
            if images:
                for slot, data in images.items():
                    db.execute(
                        "INSERT OR REPLACE INTO mission_images VALUES (?,?,?)",
                        (row["id"], slot, data),
                    )
                # Preserve the newest screenshots within a shared local storage budget.
                db.execute("""DELETE FROM mission_images WHERE rowid IN (
                    SELECT id FROM (
                      SELECT rowid AS id, SUM(length(png)) OVER (ORDER BY rowid DESC) AS bytes
                      FROM mission_images
                    ) WHERE bytes > 134217728
                )""")
            event(row, message, task["id"])
            self.store.save(db, row)

    def _text_files(self, files):
        return {k: v for k, v in files.items() if k not in self.plan["assets"]}

    def _command(self, files, argv):
        self.check()
        result = command_box.run(
            self._text_files(files),
            argv,
            timeout_s=min(45, self.deadline - time.time()),
            check=self.check,
        )
        self.check()
        if result["code"] == "cleanup_failed":
            raise MissionError(
                "Docker kunde inte bekräfta att kommandots container togs bort. Kontrollera Docker innan du fortsätter."
            )
        return {k: result[k] for k in ("engine", "ok", "exit_code", "code")}, result["output"]

    def _verify(self, files):
        number = len(self.result["rounds"])
        results, outputs, views, images = [], [], [], {}
        for argv in self.plan["commands"]:
            result, output = self._command(files, argv)
            results.append(result)
            outputs.append(output)
        passed = all(cmd["ok"] for cmd in results)
        browser = None
        if self.plan["page"]:
            from .browser_check import verify

            self.check()
            report = verify(
                files,
                self.plan["page"],
                steps=self.plan.get("steps", []),
                timeout_s=min(45, self.deadline - time.time()),
                check=self.check,
                app=self.plan.get("app"),
                record_steps=self.plan.get("record_steps", False),
            )
            self.check()
            browser = report["code"]
            if browser == "cleanup_failed":
                raise MissionError(
                    "Docker kunde inte bekräfta att webbappens container togs bort. Kontrollera Docker innan du fortsätter."
                )
            if report["views"] and (
                len(report["views"]) != 2
                or {(v["width"], v["height"]) for v in report["views"]} != {(1280, 800), (390, 844)}
            ):
                raise MissionError("Webbläsaren returnerade inte båda skärmstorlekarna.")
            passed = passed and report["ok"] and len(report["views"]) == 2
            for view in report["views"]:
                data = view["png"]
                if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) > 4 * 1024 * 1024:
                    raise MissionError("Skärmbilden kunde inte sparas.")
                slot = f"{number}-{view['width']}"
                images[slot] = data
                frames = []
                for frame in view.get("frames", []):
                    name = f"{slot}-step-{frame['step']}"
                    images[name] = frame["png"]
                    frames.append(dict(step=frame["step"], slot=name))
                views.append(
                    {
                        k: view[k]
                        for k in (
                            "width",
                            "height",
                            "ok",
                            "overflow",
                            "blank",
                            "broken_assets",
                            "script_errors",
                            "blocked_requests",
                        )
                    }
                    | {
                        k: view[k]
                        for k in (
                            "app_requests",
                            "app_errors",
                            "documents",
                            "responses",
                            "json_checks",
                            "locations",
                        )
                        if k in view
                    }
                    | dict(
                        slot=slot,
                        frames=frames,
                        failed_step=view.get("failed_step", 0),
                        sha256=hashlib.sha256(data).hexdigest(),
                    )
                )
            limit = self.plan.get("max_change_percent")
            if not number:
                self.baseline = dict(images)
            else:
                from .visual_diff import compare

                for view in views:
                    original = self.baseline.get(f"0-{view['width']}")
                    if not original:
                        if limit is not None:
                            passed = False
                            view["ok"] = False
                            browser = "baseline_missing"
                        continue
                    stats, overlay = compare(
                        original, images[view["slot"]], (view["width"], view["height"]), limit
                    )
                    view["difference"] = stats
                    if overlay:
                        view["overlay"] = view["slot"] + "-diff"
                        images[view["overlay"]] = overlay
                    if not stats["within_limit"]:
                        passed = False
                        view["ok"] = False
                        browser = "change_limit"
        visual_failure = None
        if self.plan.get("visual_check") and passed:
            from .visual_review import assess

            try:
                passed = assess(self, images, views)
                if not passed:
                    browser = "visual_mismatch"
            except driver.DriverError as exc:
                passed = False
                browser = "visual_unavailable"
                visual_failure = exc
        digest = code_files.digest(files)
        round_result = dict(
            number=number, ok=passed, commands=results, views=views, browser=browser, sha256=digest
        )
        self.result["rounds"].append(round_result)
        self.result.update(after=digest, changed=list(_changes(self.before, files)))
        label = "Utgångsläge" if not number else f"Ändringsförsök {number}"
        self._checkpoint(label + (" godkänt." if passed else " underkänt."), images)
        if visual_failure:
            raise visual_failure
        return round_result | dict(output=outputs)

    def _call(self, invoke):
        self.check()
        try:
            decision = invoke()
        except (driver.DriverError, StopTurn) as exc:
            if exc.cost_usd:
                self.store.record_spend(*self.claim[:2], exc.cost_usd)
            raise
        if decision["cost_usd"]:
            self.store.record_spend(*self.claim[:2], decision["cost_usd"])
        self.check()
        self.steps += 1
        choice = decision["decision"]
        action = choice.get("action")
        if action in (
            "search",
            "read",
            "run",
            "edit",
            "stop",
            "unchanged",
            "select",
            "delegate",
            "revise",
            "accept",
        ):
            self.actions.append(action)
        self.repeat = action if choice == self.last_inspection else None
        self.last_inspection = choice if action in ("search", "read", "run") else None
        self.model, self.route = decision["model"], decision["route"]
        if self.model not in self.models:
            self.models.append(self.model)
        self.routes.extend(decision["failed_routes"])
        self._checkpoint(f"{self.task['label']} har svarat i steg {self.steps}.")
        return decision["decision"]

    def _claim_author_model(self, name):
        """Own a canonical model for one author across every turn and fallback."""
        self.check()
        with self.store.connect(write=True) as db:
            row, task = self._current(db)
            if (
                task["role"] != "code_author"
                or task["wave"] != 1
                or not self.plan.get("distinct_authors")
            ):
                raise StopTurn("access_revoked")
            for peer in row["tasks"]:
                if peer["id"] != task["id"] and name in peer.get("_claimed_models", []):
                    return False
            claimed = task.setdefault("_claimed_models", [])
            if name not in claimed:
                claimed.append(name)
                self.store.save(db, row)
            return True

    def _decision(self, files, feedback, focus, *, context=None):
        if not context and self.plan.get("revision"):
            context = self.row | {"_coding": self.author_plan()}
        if not focus and not self.steps and self.plan.get("revision"):
            ref = self.plan["revision"]
            source = files[ref["path"]].decode()
            lines = source.splitlines(keepends=True)
            focus = dict(
                path=ref["path"], start=sum(len(s) for s in lines[: max(0, ref["line"] - 6)])
            )

        context = context or self.row
        if self.actions:
            plan = context["_coding"]
            # A final inspection cannot be followed by an edit. After a repeated
            # identical inspection, offer a different way to make progress.
            closed = []
            if self.steps + 1 >= plan.get("step_limit", code_decisions.MAX_STEPS):
                closed = ["read", "search", "run"]
            elif self.repeat:
                closed = [self.repeat]
            context = context | {
                "_coding": plan | dict(recent_actions=list(self.actions), closed_actions=closed)
            }
        return self._call(
            lambda: code_decisions.decide(
                context,
                self._text_files(files),
                feedback,
                focus,
                self.steps,
                self._reserve,
                self.remaining(),
                **(
                    {"claim_model": self._claim_author_model}
                    if self.plan.get("distinct_authors") and self.task.get("wave") == 1
                    else {}
                ),
            )
        )

    def _complete(self, files):
        self.check()
        if self.plan.get("revision"):
            path = self.plan["revision"]["path"]
            if files == self.initial or any(
                data != self.initial.get(name) for name, data in files.items() if name != path
            ):
                raise MissionError("Rättningen måste avse den granskade filen.")
        root = self._root()
        if code_files.snapshot(root, self.paths, assets=self.plan["assets"]) != self.before:
            raise MissionError("Arbetsytan har ändrats under kontrollen.")
        # Serialize the last authorization, compare-and-swap and success with cancellation.
        # Neither Git, models, the browser nor command runners run under this lock.
        with self.store.connect(write=True) as db:
            row, task = self._current(db)
            if self.plan.get("team"):
                if (
                    task["role"] != "code_review"
                    or not task["lease"].get("dispatched")
                    or not self.result["rounds"][-1]["ok"]
                    or self.result.get("reviewed_sha256") != code_files.digest(files)
                    or any(t is not task and t["status"] != "succeeded" for t in row["tasks"])
                ):
                    raise StopTurn("access_revoked")
                row["collaboration"]["diverse"] = True
            if self.plan["apply"]:
                if self.plan.get("checkpoint"):
                    from .code_review import save_checkpoint

                    save_checkpoint(db, row, self.before, files)
                self.result["applied"] = True
                message = "Kontrollerna godkändes. Ändringarna är sparade i Git-arbetsytan."
            elif self.plan["write"]:
                from .code_review import offer

                offer(db, row, self.before, files)
                message = "Kontrollerna godkändes i förhandsvisningen. Inga filer skrevs."
            else:
                message = "Alla beställda kontroller godkändes."
            task.pop("lease")
            task.update(
                status="succeeded",
                code="passed",
                level="ok",
                summary=message,
                elapsed_ms=round((time.monotonic() - self.started) * 1000),
            )
            event(row, message, task["id"])
            settle(row, time.time())

            def finalize():
                self.store.save(db, row)
                db.commit()

            if self.plan["apply"]:
                code_files.publish(
                    root,
                    self.paths,
                    self.before,
                    files,
                    check=self._authorized,
                    assets=self.plan["assets"],
                    finalize=finalize,
                )
            else:
                self.store.save(db, row)

    def ensure_environment(self, feedback):
        if self.plan.get("max_change_percent") is not None and not self.baseline:
            raise MissionError(
                "Bildgränsen kräver skärmbilder av utgångsläget. Kontrollera sidan först."
            )
        if feedback["browser"] in ("timeout", "unavailable", "browser_failed") or any(
            cmd["code"] in ("timeout", "unavailable") for cmd in feedback["commands"]
        ):
            raise MissionError("Kontrollmiljön är inte tillgänglig eller tog för lång tid.")

    def author_plan(self):
        if not self.plan.get("revision"):
            return self.plan
        path = self.plan["revision"]["path"]
        return self.plan | dict(write=[path], read=[p for p in self.paths if p != path])

    def run(self):
        self.check()
        root = self._root()
        files = self.before = (
            code_files.snapshot(root, self.paths, assets=self.plan["assets"]) if self.paths else {}
        )
        if code_files.digest(files) != self.plan["before"]:
            raise MissionError("Arbetsytan har ändrats sedan kodjobbet beställdes.")
        if self.task["role"] == "code_scout":
            from . import code_scout

            return code_scout.run(self)
        if self.plan.get("selection"):
            raise StopTurn("access_revoked")
        self.initial = self.before
        if self.plan.get("revision"):
            from .code_review import load_seed

            self.initial = load_seed(self)
        if self.plan.get("team"):
            from .code_pipeline import run

            return run(self)
        feedback = self._verify(files)
        if not self.plan["write"]:
            if feedback["ok"]:
                return self._complete(files)
            raise MissionError("En beställd kontroll misslyckades.")
        files = self.initial
        focus = None
        while self.steps < code_decisions.MAX_STEPS:
            self.ensure_environment(feedback)
            action = self._decision(files, feedback, focus)
            if action["action"] == "stop":
                raise MissionError("Kodagenten kunde inte slutföra uppdraget.")
            if action["action"] == "read":
                focus = action
            elif action["action"] == "search":
                feedback["search"] = code_decisions.search(self._text_files(files), action["query"])
            elif action["action"] == "run":
                result, output = self._command(files, action["argv"])
                self.result["diagnostics"].append(result)
                feedback["diagnostic"] = result | dict(output=output)
                self._checkpoint("Agentens extra kontroll är klar.")
            else:
                files = files | action["candidate"]
                focus = None
                feedback = self._verify(files)
                if feedback["ok"] and files != self.before and files != self.initial:
                    return self._complete(files)
                if len(self.result["rounds"]) > code_decisions.MAX_EDITS:
                    break
        raise MissionError("Gränsen för ändringsförsök nåddes utan godkänt resultat.")


def execute(store, row, task):
    job = _Job(store, row, task)
    try:
        return job.run()
    except (driver.DriverError, StopTurn) as exc:
        result = failure(exc.code)
    except MissionError as exc:
        result = dict(status="failed", level="unknown", code="coding_failed", summary=str(exc))
    except Exception:
        result = dict(
            status="failed",
            level="unknown",
            code="coding_failed",
            summary="Kodjobbet kunde inte slutföras.",
        )
    store.finish(*job.claim, result, time.monotonic() - job.started)
