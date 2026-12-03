"""Mail connector + action tests."""

from __future__ import annotations

import pytest

from ecom_ops.actions.mail import MailService
from ecom_ops.integrations.mail import (
    InMemoryMailTransport,
    MailClient,
    MailConfig,
    MailMessage,
    MailProvider,
    build_xoauth2_string,
    client_from_env,
    config_from_env,
)
from ecom_ops.security import SecurityError


def test_xoauth2_string():
    s = build_xoauth2_string("user@example.com", "tok123")
    assert s.startswith("user=user@example.com")
    assert "Bearer tok123" in s
    assert s.endswith("\x01\x01")


def test_mock_send_and_fetch(mail_client, telemetry, escalation):
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)
    sent = svc.send(
        to="customer@example.com",
        subject="Order update",
        body="Din order är på väg.",
        actor="agent",
    )
    assert sent.ok
    assert sent.to == ["customer@example.com"]
    assert sent.subject == "Order update"

    fetched = svc.fetch(actor="agent")
    assert fetched.ok
    assert fetched.count >= 1
    assert any("order" in m["subject"].lower() for m in fetched.messages)


def test_jonatan_can_fetch_not_send(mail_client, telemetry, escalation):
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)
    fetch = svc.fetch(actor="jonatan")
    assert fetch.ok

    send = svc.send(
        to="a@b.co",
        subject="Nope",
        body="Should fail",
        actor="jonatan",
    )
    assert not send.ok
    assert send.escalated
    assert send.ticket_id


def test_invalid_email_rejected(mail_client, telemetry, escalation):
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)
    result = svc.send(to="not-an-email", subject="X", body="Y", actor="agent")
    assert not result.ok
    assert not result.escalated
    assert result.uncertain is False


def test_timeout_is_one_attempt_and_uncertain(telemetry, escalation):
    class Once:
        def __init__(self) -> None:
            self.calls = 0

        def send(self, **_kwargs):
            self.calls += 1
            raise TimeoutError("smtp-data-maybe-accepted")

    client = Once()
    svc = MailService(client=client, telemetry=telemetry, escalation=escalation)
    result = svc.send(
        to="customer@example.com",
        subject="Order update",
        body="Din order är på väg.",
        actor="agent",
    )
    assert client.calls == 1
    assert result.ok is False
    assert result.uncertain is True
    assert "smtp-data-maybe-accepted" not in result.message
    stored = (escalation.store_path).read_text(encoding="utf-8")
    assert "smtp-data-maybe-accepted" not in stored


def test_security_error_from_client_is_not_uncertain(telemetry, escalation):
    class Reject:
        def send(self, **_kwargs):
            raise SecurityError("validation failed")

    svc = MailService(client=Reject(), telemetry=telemetry, escalation=escalation)
    result = svc.send(
        to="customer@example.com",
        subject="Order update",
        body="Hej",
        actor="agent",
    )
    assert result.ok is False
    assert result.uncertain is False


def test_reply(mail_client, telemetry, escalation):
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)
    result = svc.reply(
        to="customer@example.com",
        subject="Order 1001 status?",
        body="Vi kollar ordern.",
        actor="agent",
    )
    assert result.ok
    assert result.to == ["customer@example.com"]


def test_reply_sets_thread_headers_from_original_uid(
    mail_client, telemetry, escalation
):
    """MailService.reply with original_uid must set In-Reply-To / References."""
    transport = mail_client.transport
    assert isinstance(transport, InMemoryMailTransport)
    transport.inbox.append(
        MailMessage(
            subject="Thread follow-up",
            body="Follow up body",
            from_addr="customer@example.com",
            uid="thread-uid-1",
            message_id="<parent@example.com>",
            references_header="<root@example.com>",
            in_reply_to="<root@example.com>",
            is_read=False,
        )
    )
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)
    result = svc.reply(
        to="customer@example.com",
        subject="Thread follow-up",
        body="Our reply",
        original_uid="thread-uid-1",
        actor="agent",
    )
    assert result.ok
    assert transport.outbox
    sent = transport.outbox[-1]
    assert sent.in_reply_to == "<parent@example.com>"
    assert sent.references_header is not None
    assert "<root@example.com>" in sent.references_header
    assert "<parent@example.com>" in sent.references_header


def test_reply_succeeds_when_uid_lookup_fails(
    mail_client, telemetry, escalation, monkeypatch
):
    """Reply must still send when original_uid header lookup fails."""
    transport = mail_client.transport
    assert isinstance(transport, InMemoryMailTransport)
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)

    def boom(_uid: str) -> MailMessage | None:
        raise RuntimeError("IMAP lookup failed")

    monkeypatch.setattr(svc, "_find_message_by_uid", boom)

    result = svc.reply(
        to="customer@example.com",
        subject="Order question",
        body="Our reply",
        original_uid="missing-uid",
        actor="agent",
    )
    assert result.ok
    assert transport.outbox
    sent = transport.outbox[-1]
    assert sent.in_reply_to is None
    assert sent.references_header is None


def test_reply_accepts_explicit_thread_headers(mail_client, telemetry, escalation):
    """Caller may pass in_reply_to / references_header directly."""
    transport = mail_client.transport
    svc = MailService(client=mail_client, telemetry=telemetry, escalation=escalation)
    result = svc.reply(
        to="customer@example.com",
        subject="Order question",
        body="Our reply",
        original_uid="unused-uid",
        in_reply_to="<explicit@example.com>",
        references_header="<ref1@example.com> <explicit@example.com>",
        actor="agent",
    )
    assert result.ok
    assert transport.outbox
    sent = transport.outbox[-1]
    assert sent.in_reply_to == "<explicit@example.com>"
    assert sent.references_header == "<ref1@example.com> <explicit@example.com>"


def test_inmemory_mark_read():
    transport = InMemoryMailTransport()
    client = MailClient(
        config=MailConfig(provider=MailProvider.GENERIC_IMAP, from_addr="s@azom.se"),
        transport=transport,
    )
    before = client.fetch_unread()
    assert before
    uid = before[0].uid
    assert uid
    client.mark_read(uid)
    after = client.fetch_unread()
    assert all(m.uid != uid for m in after)


def test_provider_defaults_gmail(monkeypatch):
    monkeypatch.setenv("MAIL_PROVIDER", "gmail")
    monkeypatch.setenv("MAIL_USERNAME", "me@gmail.com")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    cfg = config_from_env()
    assert cfg.provider == MailProvider.GMAIL
    assert cfg.smtp_host == "smtp.gmail.com"
    assert cfg.imap_host == "imap.gmail.com"


def test_provider_defaults_outlook(monkeypatch):
    monkeypatch.setenv("MAIL_PROVIDER", "outlook")
    cfg = config_from_env()
    assert cfg.provider == MailProvider.OUTLOOK
    assert cfg.smtp_host == "smtp.office365.com"


def test_invalid_provider(monkeypatch):
    monkeypatch.setenv("MAIL_PROVIDER", "fax-machine")
    with pytest.raises(SecurityError):
        config_from_env()


def test_client_from_env_mock():
    client = client_from_env(use_mock=True)
    status = client.send(
        to="a@b.co",
        subject="Hi",
        body="Hello",
    )
    assert status["status"] == "sent"
    msgs = client.fetch_unread()
    assert isinstance(msgs, list)


def test_graph_transport_mock_session():
    """Graph send/fetch against a fake requests Session."""

    class FakeResp:
        def __init__(self, status_code=200, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text or str(payload)

        def json(self):
            return self._payload

    class FakeSession:
        def __init__(self):
            self.posts = []
            self.gets = []
            self.patches = []

        def post(self, url, headers=None, json=None, data=None, timeout=30):
            self.posts.append((url, headers, json, data))
            if "oauth2" in url and "token" in url:
                return FakeResp(200, {"access_token": "graph-token"})
            if "sendMail" in url:
                return FakeResp(202, {})
            return FakeResp(400, text="unexpected post")

        def get(self, url, headers=None, params=None, timeout=30):
            self.gets.append((url, headers, params))
            return FakeResp(
                200,
                {
                    "value": [
                        {
                            "id": "g1",
                            "subject": "Hello Graph",
                            "bodyPreview": "preview",
                            "body": {"contentType": "Text", "content": "body text"},
                            "from": {
                                "emailAddress": {"address": "c@example.com"}
                            },
                            "toRecipients": [
                                {"emailAddress": {"address": "support@azom.se"}}
                            ],
                            "ccRecipients": [],
                            "receivedDateTime": "2026-01-01T00:00:00Z",
                            "isRead": False,
                            "internetMessageId": "<g1@x>",
                        }
                    ]
                },
            )

        def patch(self, url, headers=None, json=None, timeout=30):
            self.patches.append((url, headers, json))
            return FakeResp(200, {})

    from ecom_ops.integrations.mail import GraphMailTransport

    cfg = MailConfig(
        provider=MailProvider.EXCHANGE_GRAPH,
        graph_tenant_id="tenant",
        graph_client_id="cid",
        graph_client_secret="csecret",
        graph_user="support@azom.se",
    )
    session = FakeSession()
    transport = GraphMailTransport(cfg, session=session)
    send_status = transport.send(
        MailMessage(
            subject="Test",
            body="Hi",
            from_addr="support@azom.se",
            to_addrs=["c@example.com"],
        )
    )
    assert send_status["status"] == "sent"
    msgs = transport.fetch(limit=5)
    assert len(msgs) == 1
    assert msgs[0].subject == "Hello Graph"
    transport.mark_read("g1")
    assert session.patches


def test_cli_mail_send_and_fetch(capsys):
    from ecom_ops.cli import main

    code = main(
        [
            "--mock",
            "mail",
            "send",
            "--to",
            "customer@example.com",
            "--subject",
            "Test",
            "--body",
            "Hej",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out or '"ok": true'.replace(" ", "") in out.replace(" ", "")

    code = main(["--mock", "mail", "fetch"])
    assert code == 0


def test_graph_mail_url_encodes_folder_uid_and_redacts_errors(monkeypatch):
    import requests as req_mod

    from ecom_ops.integrations.mail import GraphMailTransport, MailConfig, MailProvider
    from ecom_ops.security import SecurityError

    monkeypatch.setenv("GRAPH_CLIENT_SECRET", "graph-super-secret-val")

    class _FakeSession:
        def __init__(self):
            self.urls = []

        def post(self, url, **_kw):
            self.urls.append(url)
            raise req_mod.RequestException("boom graph-super-secret-val")

        def get(self, url, **_kw):
            self.urls.append(url)

            class _Resp:
                status_code = 200

                def json(self):
                    return {"value": []}

                def close(self):
                    return None

            return _Resp()

        def patch(self, url, **_kw):
            self.urls.append(url)

            class _Resp:
                status_code = 200

                def close(self):
                    return None

            return _Resp()

    session = _FakeSession()
    cfg = MailConfig(
        provider=MailProvider.EXCHANGE_GRAPH,
        graph_tenant_id="tenant/1",
        graph_client_id="cid",
        graph_client_secret="graph-super-secret-val",
        graph_user="u@azom.se",
    )
    tr = GraphMailTransport(cfg, session=session)
    with pytest.raises(SecurityError) as exc_info:
        tr._token()
    assert "graph-super-secret-val" not in str(exc_info.value)
    assert "/tenant%2F1/" in session.urls[0]

    tr._access_token = "tok"
    tr.fetch(folder="Sent Items/Sub")
    tr.mark_read("msg/1?x=2")
    assert "Sent%20Items%2FSub" in session.urls[1]
    assert "msg%2F1%3Fx%3D2" in session.urls[2]


def test_smtp_send_closes_socket_when_starttls_fails(monkeypatch):
    from ecom_ops.integrations.mail import MailConfig, MailMessage, MailProvider, SmtpImapTransport

    events: list[str] = []

    class _FakeSMTP:
        def __init__(self, *_a, **_kw):
            pass

        def starttls(self, **_kw):
            raise OSError("TLS handshake failed")

        def quit(self):
            events.append("quit")
            raise OSError("not connected")

        def close(self):
            events.append("close")

    monkeypatch.setattr("ecom_ops.integrations.mail_providers.smtp_imap.smtplib.SMTP", _FakeSMTP)
    cfg = MailConfig(
        provider=MailProvider.GENERIC_IMAP,
        username="u",
        password="p",
        smtp_host="smtp.example.org",
        smtp_port=587,
        smtp_use_tls=True,
        smtp_use_ssl=False,
    )
    with pytest.raises(OSError, match="TLS handshake failed"):
        SmtpImapTransport(cfg).send(
            MailMessage(subject="s", body="b", from_addr="u@example.org", to_addrs=["t@example.org"])
        )
    assert events == ["quit", "close"]
