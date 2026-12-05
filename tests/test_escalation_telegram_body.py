"""BH-04: Telegram escalation notify keeps chat/text in POST body, never logs token."""

from __future__ import annotations

import logging
import urllib.parse
import urllib.request

from ecom_ops.escalation import telegram_notify_factory

CANARY = "123456:CANARY-TOKEN-xyz"


def _make_ticket():
    from ecom_ops.escalation import EscalationReason, EscalationTicket, Severity

    return EscalationTicket(
        id="t1",
        reason=EscalationReason.CRITICAL,
        severity=Severity.CRITICAL,
        assignee="oscar",
        summary="Sammanfattning åäö & x=1",
    )


def test_token_only_in_path_and_payload_in_post_body(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", CANARY)
    captured = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        captured["req"] = req
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    telegram_notify_factory(42)(_make_ticket())
    req = captured["req"]
    assert req.get_method() == "POST"
    assert "?" not in req.full_url
    assert "chat_id" not in req.full_url and "text=" not in req.full_url
    form = urllib.parse.parse_qs(req.data.decode())
    assert form["chat_id"] == ["42"]
    assert "åäö & x=1" in form["text"][0]


def test_failure_logs_only_class(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", CANARY)

    def boom(req, timeout=None):
        raise OSError(f"connect failed for {req.full_url} {CANARY}")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    caplog.set_level(logging.DEBUG)
    telegram_notify_factory(42)(_make_ticket())
    assert CANARY not in caplog.text
    assert "OSError" in caplog.text
