import json
from types import SimpleNamespace

from ecom_ops.bot import chat_agent
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.progress_events import LiveStatusBoard, mark_event_consumer
from ecom_ops.bot.store import ConversationStore
from ecom_ops.wp_ops import agent_tools
from ecom_ops.wp_ops.tools.context import context_for_storage
from ecom_ops.wp_ops.tools.loops import run_bounded_file_tool_loop
from ecom_ops.wp_ops.tools.types import ToolOutput

SITE = "mock-shop"
PLAN = "wr-1234567890ab"
OTHER = "wr-aaaaaaaaaaaa"
REQUEST = "Kan du börja på en ny snygg thankyou sida med lite FAQ? Bygg den i en ny sandbox."


def call(name, plan=None):
    arguments = {"site_id": SITE}
    if plan:
        arguments["plan_id"] = plan
    return f'<tool_call>{json.dumps({"name": name, "arguments": arguments})}</tool_call>'


def run(initial, responses, execute, on_progress=None, **kwargs):
    replies = iter(responses)
    return run_bounded_file_tool_loop(
        initial, [{"role": "user", "content": REQUEST}],
        complete=lambda _msgs: (next(replies), 0.0),
        actor="oscar", channel="telegram", conversation_id="test-chat",
        context=context_for_storage(actor="oscar", channel="telegram", conversation_id="test-chat", site_id=SITE, operation_ids=()),
        tools=SimpleNamespace(execute=execute), on_progress=on_progress,
        allow_wp_first=True, require_action=True, require_page_preview=True, **kwargs,
    )


def test_prose_first_then_draft_and_render_check():
    calls = []
    board = LiveStatusBoard()
    events = []

    @mark_event_consumer
    def progress(event):
        events.append(event)
        board.record(event)

    def execute(name, args, **_kwargs):
        calls.append((name, args.get("plan_id")))
        if name == "wp_workspace_page_draft":
            return ToolOutput({"ok": True, "plan_id": PLAN, "page_draft": {"slug": "tack"}}, site_id=SITE)
        return ToolOutput({"ok": True, "plan_id": args["plan_id"], "preview_kind": "standalone_page", "preview_html_ready": True}, site_id=SITE)

    result = run("Jag börjar med att läsa sajten.", [
        call("wp_workspace_page_draft", PLAN),
        "Nu är sidan färdig!",
        call("wp_preview_page", OTHER),
        call("wp_preview_page", PLAN),
    ], execute, progress)
    assert calls == [("wp_workspace_page_draft", PLAN), ("wp_preview_page", OTHER), ("wp_preview_page", PLAN)]
    assert not result.stop_reason
    assert result.draft_plan_id == PLAN
    assert "Inget har publicerats" in result.content
    assert sum("Omtag" in event.label for event in events) == 2
    assert any("Rendera" in (event.outcome or "") for event in events)
    board.mark_finished()
    assert board.finished_ok
    assert any(event.label == "Sidutkast och förhandsvisning klara" for event in events)


def test_failed_mutation_not_replayed_and_non_render_is_partial():
    calls = []
    board = LiveStatusBoard()

    @mark_event_consumer
    def progress(event):
        board.record(event)

    def execute(name, _args, **_kwargs):
        calls.append(name)
        if name == "wp_workspace_page_draft":
            return ToolOutput({"ok": False, "error_class": "ToolFailed"}, site_id=SITE)
        return ToolOutput({"ok": True, "plan_id": PLAN, "preview_kind": "standalone_page"}, site_id=SITE)

    draft = call("wp_workspace_page_draft", PLAN)
    result = run(draft, [draft, call("wp_preview_page", PLAN), "Det är klart", "Det är klart"], execute, progress)
    assert calls == ["wp_workspace_page_draft", "wp_preview_page"]
    assert any(row.get("error_class") == "DuplicateWorkspaceStep" for row in result.results)
    assert result.stop_reason == "incomplete"
    assert result.draft_plan_id is None
    assert "Inget sparat sidutkast" in result.content
    board.mark_finished()
    assert "WordPress-uppgiften är inte klar" in board.render()


def test_resume_never_recreates_saved_draft():
    executed = []
    result = run(call("wp_workspace_page_draft", PLAN), [], lambda *args, **kw: executed.append(args), prior_draft_plan=PLAN)
    assert not executed
    assert result.draft_plan_id == PLAN
    assert result.stop_reason == "incomplete"
    assert "inte verifierad" in result.content


def test_cancel_during_save_keeps_draft_and_stops_before_next_model_call():
    saved = False

    def execute(*_args, **_kwargs):
        nonlocal saved
        saved = True
        return ToolOutput({"ok": True, "plan_id": PLAN, "page_draft": {"slug": "tack"}}, site_id=SITE)

    def checkpoint():
        if saved:
            raise chat_agent.ChatCancelled()
        return []

    result = run(call("wp_workspace_page_draft", PLAN), [], execute, before_tool=checkpoint)
    assert result.stop_reason == "cancelled"
    assert result.draft_plan_id == PLAN


def test_matching_id_on_a_different_site_does_not_verify_draft():
    def execute(name, *_args, **_kwargs):
        if name == "wp_workspace_page_draft":
            return ToolOutput({"ok": True, "plan_id": PLAN, "page_draft": {"slug": "tack"}}, site_id=SITE)
        return ToolOutput({"ok": True, "plan_id": PLAN, "preview_kind": "standalone_page", "preview_html_ready": True}, site_id="mock-staging")

    result = run(call("wp_workspace_page_draft", PLAN), [call("wp_preview_page", PLAN), "Klart", "Klart"], execute)
    assert result.stop_reason == "incomplete"
    assert result.site_id == SITE
    assert result.draft_plan_id == PLAN


def test_draft_evidence_survives_cumulative_model_payload_limit(monkeypatch):
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_TOTAL_BYTES", 32)
    draft = ToolOutput({"ok": True, "plan_id": PLAN, "page_draft": {"slug": "tack"}}, site_id=SITE)
    result = run(call("wp_workspace_page_draft", PLAN), ["Jag stannar.", "Jag stannar."], lambda *args, **kw: draft)
    assert result.results[-1]["error_class"] == "ToolResultBudgetExceeded"
    assert result.draft_plan_id == PLAN
    assert "Sidutkastet är sparat" in result.content


def test_preview_evidence_reaches_reply_at_model_payload_limit(monkeypatch):
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_TOTAL_BYTES", 32)
    path = f"/wp/{SITE}/reviews/{PLAN}/preview"
    preview = ToolOutput(
        {"ok": True, "plan_id": PLAN, "site_id": SITE, "preview_kind": "standalone_page",
         "preview_html_ready": True, "preview_path": path, "overlay": {"detail": "x" * 100}},
        site_id=SITE, attachments=("preview.png",),
    )
    result = run(call("wp_preview_page", PLAN), [], lambda *_a, **_kw: preview, prior_draft_plan=PLAN)
    assert not result.stop_reason
    assert path in result.content
    assert result.attachments == ("preview.png",)
    assert "overlay" not in result.results[-1]


def test_stray_clarify_cannot_complete_confirmed_turn():
    text = "Jag börjar <clarify>ogiltig</clarify>"
    result = run(text, [text], lambda *args, **kw: None, allow_clarification=False)
    assert result.calls == 0
    assert result.stop_reason == "incomplete"
    assert "<clarify>" not in result.content


def test_replan_budget_stops_before_another_tool(monkeypatch):
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_WALL_SECONDS", 10)
    ticks = iter([0.0, 5.0, 11.0])
    monkeypatch.setattr(agent_tools.time, "perf_counter", lambda: next(ticks))

    def unexpected(*_args, **_kwargs):
        raise AssertionError("must not execute after deadline")

    result = run("Jag börjar", [call("wp_workspace_page_draft", PLAN)], unexpected)
    assert result.stop_reason == "time_budget"
    assert result.calls == 0


def test_confirmation_prose_only_persists_recoverable_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    router = SimpleNamespace(any_configured=lambda: True, has_route_outside_openrouter_budget=lambda: True, preferred_route_id=lambda: "xai_grok_build")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: router)
    attempts = []

    def complete(_messages, **kwargs):
        attempts.append(kwargs)
        return "Jag börjar med att granska sajten.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", complete)
    conversation = "telegram:dawg-test"
    context = context_for_storage(actor="oscar", channel="telegram", conversation_id=conversation, site_id=SITE, operation_ids=())
    streamed = []
    result = chat_agent.run_chat(
        REQUEST, session={"wp_ops_context": context}, actor="oscar", channel="telegram", conversation_id=conversation,
        clarification_confirmed=True, clarification_context="Ny sandbox", on_text_delta=streamed.append,
    )
    assert len(attempts) == 2  # initial completion plus one replan; unchanged prose stops early
    assert not streamed
    assert "Inget sparat sidutkast" in result.text
    task = result.wp_ops_context["pending_wp_task"]
    assert task["stop_reason"] == "incomplete"
    assert task["page_preview_required"] is True
    assert task["site_id"] == SITE

    followup = chat_agent.run_chat(
        "Men börja jobbet dådå", session={"wp_ops_context": result.wp_ops_context},
        actor="oscar", channel="telegram", conversation_id=conversation,
    )
    assert "Inget sparat sidutkast" in followup.text
    assert followup.wp_ops_context["pending_wp_task"]["page_preview_required"] is True


def test_telegram_confirmation_replay_persists_draft_and_resumes_preview(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar")
    router = SimpleNamespace(any_configured=lambda: True, has_route_outside_openrouter_budget=lambda: True, preferred_route_id=lambda: "xai_grok_build")
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: router)
    clarify = '<clarify>{"mode":"confirm","category":"page_content","understanding":"Bygg en tacksida i sandbox.","question":"Ska jag börja?"}</clarify>'
    draft = call("wp_workspace_page_draft", PLAN)
    preview = call("wp_preview_page", PLAN)
    responses = iter([clarify, "Jag börjar.", draft, preview, "Jag stannar.", "Jag stannar.", preview])
    monkeypatch.setattr(chat_agent, "chat_completion", lambda *_a, **_kw: (next(responses), 0.0))
    calls = []

    def execute(name, args, **_kwargs):
        calls.append((name, args["plan_id"]))
        if name == "wp_workspace_page_draft":
            return ToolOutput({"ok": True, "plan_id": PLAN, "page_draft": {"slug": "tack"}}, site_id=SITE)
        return ToolOutput({"ok": True, "plan_id": PLAN, "preview_kind": "standalone_page", "preview_html_ready": len(calls) == 3}, site_id=SITE)

    monkeypatch.setattr(agent_tools, "WpAgentTools", lambda: SimpleNamespace(execute=execute))
    path = tmp_path / "telegram.json"
    bot = BotHandler(store=ConversationStore(path), channel="telegram")
    proposal = bot.handle(100, f"{REQUEST} På {SITE}.")
    callback = proposal.actions.rows[0][0].payload
    assert callback.startswith("clarify:go:")
    assert calls == []

    events = []

    @mark_event_consumer
    def progress(event):
        events.append(event)

    partial = bot.handle_callback(100, callback, on_progress=progress)
    assert "förhandsvisningen är inte verifierad" in partial.text
    assert any("Omtag" in event.label and event.outcome for event in events)
    reloaded = ConversationStore(path)
    task = reloaded.get(100)["session"]["wp_ops_context"]["pending_wp_task"]
    assert task["draft_plan_id"] == PLAN

    resumed = BotHandler(store=reloaded, channel="telegram").handle(100, "fortsätt")
    assert "har renderats" in resumed.text
    assert calls == [("wp_workspace_page_draft", PLAN), ("wp_preview_page", PLAN), ("wp_preview_page", PLAN)]
    assert "pending_wp_task" not in reloaded.get(100)["session"]["wp_ops_context"]
