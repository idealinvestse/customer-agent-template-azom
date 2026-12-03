"""Cases 2.0: mark_read, threading, escalate, order enrich, draft/close, telegram."""

from __future__ import annotations

import pytest

from ecom_ops.actions.mail import MailService
from ecom_ops.bot.openclaw_commands import dispatch_openclaw_command
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cases.service import CaseService, _enrich_draft_with_order
from ecom_ops.cases.store import CaseStore
from ecom_ops.integrations.mail import (
    InMemoryMailTransport,
    MailClient,
    MailConfig,
    MailMessage,
    MailProvider,
)
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor


@pytest.fixture
def case_store(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    return CaseStore(path=tmp_path / "cases.db")


@pytest.fixture
def mail_client():
    transport = InMemoryMailTransport()
    return MailClient(
        config=MailConfig(
            provider=MailProvider.GENERIC_IMAP,
            username="mock@azom.se",
            from_addr="support@azom.se",
        ),
        transport=transport,
    )


def _client_with(messages: list[MailMessage]) -> tuple[MailClient, InMemoryMailTransport]:
    transport = InMemoryMailTransport()
    transport.inbox = list(messages)
    client = MailClient(
        config=MailConfig(
            provider=MailProvider.GENERIC_IMAP,
            username="mock@azom.se",
            from_addr="support@azom.se",
        ),
        transport=transport,
    )
    return client, transport


def test_mark_read_after_poll(case_store, monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    client, transport = _client_with(
        [
            MailMessage(
                subject="Hej",
                body="Fråga om leverans",
                from_addr="a@b.co",
                message_id="<mr-1@x>",
                uid="uid-mr-1",
            )
        ]
    )
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.client_from_env", lambda **kw: client
    )
    svc = CaseService(store=case_store, mail=MailService(client=client))
    result = svc.poll(actor="agent", use_mock=True)
    assert result.ok
    assert result.created >= 1
    assert any(c[0] == "mark_read" for c in transport.calls)
    assert transport.inbox[0].is_read is True


def test_threading_in_reply_to(case_store, monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    root = case_store.create_case(
        mailbox_id="support_default",
        subject="Orderfråga",
        from_addr="kund@example.com",
        body="Första",
        category="order_status",
        draft_reply="Hej",
        order_id=None,
        message_id="<root-thread@x>",
    )
    client, _ = _client_with(
        [
            MailMessage(
                subject="Re: Orderfråga",
                body="Uppföljning",
                from_addr="kund@example.com",
                message_id="<follow@x>",
                uid="uid-follow",
                in_reply_to="<root-thread@x>",
            )
        ]
    )
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.client_from_env", lambda **kw: client
    )
    svc = CaseService(store=case_store, mail=MailService(client=client))
    result = svc.poll(actor="agent", use_mock=True)
    assert result.ok
    assert result.created == 1
    msgs = case_store.messages(root.id)
    assert len([m for m in msgs if m.direction == "inbound"]) == 2
    assert len(case_store.list_cases(status="open")) == 1


def test_poll_threads_into_replied_case_and_reopens(case_store, monkeypatch, tmp_path):
    """Customer follow-up after approve must reopen the same case, not spawn a duplicate."""
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    root = case_store.create_case(
        mailbox_id="support_default",
        subject="Orderfråga",
        from_addr="kund@example.com",
        body="Första",
        category="order_status",
        draft_reply="Hej",
        order_id="1001",
        message_id="<root-replied@x>",
    )
    claimed = case_store.claim_for_send(root.id)
    assert claimed is not None
    case_store.mark_replied(
        root.id,
        outbound_body="Svar",
        to_addr="kund@example.com",
        from_addr="support@azom.se",
        subject="Re: Orderfråga",
        message_id="<outbound-replied@x>",
    )
    assert case_store.get(root.id).status == "replied"

    client, _ = _client_with(
        [
            MailMessage(
                subject="Re: Orderfråga",
                body="Tack — en följdfråga",
                from_addr="kund@example.com",
                message_id="<follow-after-reply@x>",
                uid="uid-follow-replied",
                in_reply_to="<root-replied@x>",
            )
        ]
    )
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.client_from_env", lambda **kw: client
    )
    svc = CaseService(store=case_store, mail=MailService(client=client))
    result = svc.poll(actor="agent", use_mock=True)
    assert result.ok
    assert result.created == 1
    assert len(case_store.list_cases()) == 1
    updated = case_store.get(root.id)
    assert updated is not None
    assert updated.status == "open"
    inbound = [m for m in case_store.messages(root.id) if m.direction == "inbound"]
    assert len(inbound) == 2


def test_poll_no_enabled_mailboxes_fails_in_prod(case_store, monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.enabled_mailboxes",
        lambda: [],
    )
    from ecom_ops.escalation import EscalationService

    esc = EscalationService(store_path=tmp_path / "escalations.jsonl")
    svc = CaseService(store=case_store, escalation=esc)
    result = svc.poll(actor="agent", use_mock=False)
    assert result.ok is False
    assert result.escalated is True
    assert "mailbox" in result.message.lower() or "enabled" in result.message.lower()


def test_abuse_sets_escalated(case_store, monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    client, _ = _client_with(
        [
            MailMessage(
                subject="GDPR chargeback legal",
                body="I will sue and file a chargeback GDPR complaint",
                from_addr="angry@example.com",
                message_id="<abuse@x>",
                uid="uid-abuse",
            )
        ]
    )
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.client_from_env", lambda **kw: client
    )
    svc = CaseService(store=case_store, mail=MailService(client=client))
    result = svc.poll(actor="agent", use_mock=True)
    assert result.ok
    assert result.created >= 1
    cases = case_store.list_cases(status="escalated")
    assert len(cases) >= 1
    assert cases[0].escalation_id
    assert cases[0].priority == "high"


def test_poll_return_billing_priority_high_not_escalated(case_store, monkeypatch, tmp_path):
    """Path B2: return/billing get priority=high but stay open (not Oscar-escalated)."""
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client, _ = _client_with(
        [
            MailMessage(
                subject="Retur fel storlek",
                body="Jag vill returnera min beställning, fel storlek",
                from_addr="retur@example.com",
                message_id="<retur-prio@x>",
                uid="uid-retur-prio",
            ),
            MailMessage(
                subject="Fakturafel",
                body="Min faktura ser fel ut, dubbel betalning utan ordernummer",
                from_addr="bill@example.com",
                message_id="<bill-prio@x>",
                uid="uid-bill-prio",
            ),
        ]
    )
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.client_from_env", lambda **kw: client
    )
    svc = CaseService(store=case_store, mail=MailService(client=client))
    result = svc.poll(actor="agent", use_mock=True)
    assert result.ok
    opens = case_store.list_cases(status="open")
    cats = {c.category: c for c in opens}
    assert "return" in cats
    assert cats["return"].priority == "high"
    assert cats["return"].suggest_approve is False
    assert cats["return"].escalation_id is None
    assert "billing" in cats
    assert cats["billing"].priority == "high"
    assert cats["billing"].suggest_approve is False


def test_threaded_return_elevates_priority(case_store, monkeypatch, tmp_path):
    """Path B2 U4: follow-up classified as return bumps priority without Oscar escalate."""
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    root = case_store.create_case(
        mailbox_id="support_default",
        subject="Orderfråga",
        from_addr="kund@example.com",
        body="Första",
        category="order_status",
        draft_reply="Hej",
        order_id="1001",
        message_id="<root-retur-thread@x>",
        priority="normal",
    )
    client, _ = _client_with(
        [
            MailMessage(
                subject="Re: Orderfråga",
                body="Jag vill returnera ordern, fel storlek",
                from_addr="kund@example.com",
                message_id="<follow-retur@x>",
                uid="uid-follow-retur",
                in_reply_to="<root-retur-thread@x>",
            )
        ]
    )
    monkeypatch.setattr(
        "ecom_ops.cases.ingest.client_from_env", lambda **kw: client
    )
    svc = CaseService(store=case_store, mail=MailService(client=client))
    result = svc.poll(actor="agent", use_mock=True)
    assert result.ok
    updated = case_store.get(root.id)
    assert updated is not None
    assert updated.category == "return"
    assert updated.priority == "high"
    assert updated.status == "open"
    assert updated.suggest_approve is False
    assert updated.escalation_id is None


def test_order_enrich_draft(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    draft = _enrich_draft_with_order("Hej kund", "1001", use_mock=True)
    assert "Order 1001" in draft or "1001" in draft
    assert "Hej kund" in draft


def test_save_draft_and_close(case_store, tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    case = case_store.create_case(
        mailbox_id="support_default",
        subject="Draft test",
        from_addr="a@b.co",
        body="x",
        category="other",
        draft_reply="old",
        order_id=None,
        message_id="<draft@x>",
    )
    svc = CaseService(store=case_store)
    saved = svc.save_draft(case.id, "new draft body", actor="jonatan")
    assert saved.ok
    assert case_store.get(case.id).draft_reply == "new draft body"
    closed = svc.close(case.id, actor="jonatan", reason="done")
    assert closed.ok
    assert case_store.get(case.id).status == "closed"


def test_close_requires_case_reply(case_store, tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    # read_only without CASE_REPLY? viewer has it. Use a fake actor via monkeypatch.
    case = case_store.create_case(
        mailbox_id="support_default",
        subject="RBAC",
        from_addr="a@b.co",
        body="x",
        category="other",
        draft_reply="y",
        order_id=None,
        message_id="<rbac@x>",
    )
    svc = CaseService(store=case_store)

    def deny(*args, **kwargs):
        raise AccessDenied("nope")

    monkeypatch.setattr("ecom_ops.cases.service.require_permission", deny)
    result = svc.close(case.id, actor="jonatan")
    assert not result.ok
    assert result.escalated


def test_cli_close_and_draft(capsys, case_store, monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    case = case_store.create_case(
        mailbox_id="support_default",
        subject="CLI2",
        from_addr="a@b.co",
        body="x",
        category="other",
        draft_reply="y",
        order_id=None,
        message_id="<cli2@x>",
    )
    from ecom_ops.cli import main

    assert main(["--mock", "--actor", "jonatan", "cases", "draft", "--id", case.id, "--body", "sparad"]) == 0
    assert case_store.get(case.id).draft_reply == "sparad"
    assert main(["--mock", "--actor", "jonatan", "cases", "close", "--id", case.id]) == 0
    assert case_store.get(case.id).status == "closed"


def test_telegram_cases_approve_close(case_store, monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    case = case_store.create_case(
        mailbox_id="support_default",
        subject="TG case",
        from_addr="kund@example.com",
        body="help",
        category="other",
        draft_reply="Tack för ditt meddelande.",
        order_id=None,
        message_id="<tg@x>",
    )
    store = ConversationStore(path=tmp_path / "tg.json")
    listed = dispatch_openclaw_command(1, "/cases", store)
    assert listed and case.id[:8] in listed

    shown = dispatch_openclaw_command(1, f"/cases show {case.id[:8]}", store)
    assert shown and "TG case" in shown

    client, _ = _client_with([])
    real = CaseService(store=case_store, mail=MailService(client=client))
    monkeypatch.setattr(
        "ecom_ops.cases.service.CaseService",
        lambda *a, **k: real,
    )

    approved = dispatch_openclaw_command(1, f"/cases approve {case.id[:8]}", store)
    assert approved and ("Skickat" in approved or "replied" in approved.lower())
    assert case_store.get(case.id).status == "replied"

    case2 = case_store.create_case(
        mailbox_id="support_default",
        subject="TG close",
        from_addr="kund@example.com",
        body="x",
        category="other",
        draft_reply="y",
        order_id=None,
        message_id="<tg2@x>",
    )
    closed = dispatch_openclaw_command(1, f"/cases close {case2.id[:8]}", store)
    assert closed and "Stängt" in closed
    assert case_store.get(case2.id).status == "closed"


def test_jonatan_still_has_case_reply():
    actor = resolve_actor("jonatan")
    assert actor.has(Permission.CASE_REPLY)
    require_permission(actor, Permission.CASE_REPLY)


def test_bulk_close_closes_open_cases_without_send(
    case_store, mail_client, telemetry, escalation
):
    """v2.2 B2: bulk close only — never approve/send."""
    svc = CaseService(
        store=case_store,
        mail_client=mail_client,
        telemetry=telemetry,
        escalation=escalation,
    )
    a = case_store.create_case(
        mailbox_id="support_default",
        subject="Spam 1",
        from_addr="x@y.co",
        body="junk",
        category="other",
        draft_reply="n/a",
        order_id=None,
        message_id="<bulk-a@x>",
    )
    b = case_store.create_case(
        mailbox_id="support_default",
        subject="Spam 2",
        from_addr="z@y.co",
        body="junk",
        category="other",
        draft_reply="n/a",
        order_id=None,
        message_id="<bulk-b@x>",
    )
    before_calls = list(mail_client.transport.calls)
    summary = svc.bulk_close([a.id, b.id], actor="jonatan", reason="test-bulk")
    assert summary["ok"] is True
    assert summary["closed"] == 2
    assert case_store.get(a.id).status == "closed"
    assert case_store.get(b.id).status == "closed"
    assert mail_client.transport.calls == before_calls


def test_retention_rejects_zero_days_and_approve_releases_claim_on_pretransport_error(
    case_store, mail_client, telemetry, escalation
):
    from ecom_ops.cases.retention import count_eligible_cases, purge_closed_cases
    from ecom_ops.security import SecurityError

    # retention_days=0 must be rejected rather than falling back to 90 days
    res_zero = purge_closed_cases(store=case_store, retention_days=0)
    assert res_zero.ok is False
    assert "retention_days must be >= 1" in res_zero.message
    with pytest.raises(ValueError, match="retention_days must be >= 1"):
        count_eligible_cases(store=case_store, retention_days=0)

    # Pre-transport SecurityError from mail.send must release the send claim
    svc = CaseService(
        store=case_store,
        mail_client=mail_client,
        telemetry=telemetry,
        escalation=escalation,
    )
    case = case_store.create_case(
        mailbox_id="support_default",
        subject="Order 1001",
        from_addr="kund@example.com",
        body="Status?",
        category="order_status",
        draft_reply="Hej, vi kollar!",
        order_id="1001",
        message_id="<pretransport-err@x>",
    )

    def _boom_send(**_kwargs):
        raise SecurityError("invalid recipient pre-transport")

    svc.mail.send = _boom_send  # type: ignore[method-assign]
    res = svc.approve_and_send(case.id, actor="jonatan")
    assert res.ok is False
    assert "invalid recipient" in res.message
    assert case_store.get(case.id).status == "open"

    # Invalid site on case fails validation before claiming at all
    with case_store._conn() as conn:
        conn.execute("UPDATE cases SET site = '../bad-site' WHERE id = ?", (case.id,))
    res_bad_site = svc.approve_and_send(case.id, actor="jonatan")
    assert res_bad_site.ok is False
    assert case_store.get(case.id).status == "open"
