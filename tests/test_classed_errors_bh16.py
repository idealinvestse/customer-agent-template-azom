"""BH-16: classed errors in cases research query, order-status dialog, Messenger."""

from __future__ import annotations

import io
import logging
import urllib.error
import urllib.request

import pytest

from ecom_ops.bot import messenger_adapter as ma
from ecom_ops.bot.dialog_actions import parse_order_status_intent
from ecom_ops.cases.service import _strip_taint_colliding_words
from ecom_ops.research.firewall import QueryTaintContext
from ecom_ops.research.models import SearchPolicyError

CANARY = "canary-provider-body-SECRET-42"


class _FW:
    def __init__(self, exc):
        self.exc = exc

    def check_query(self, word, taint=None):
        if word == "bad":
            raise self.exc
        return word


def test_firewall_rejection_type_skips_word():
    out = _strip_taint_colliding_words(
        "good bad fine", QueryTaintContext(), _FW(SearchPolicyError("x"))
    )
    assert out == "good fine"


def test_firewall_runtime_error_propagates_and_is_logged(caplog):
    caplog.set_level(logging.ERROR)
    with pytest.raises(RuntimeError):
        _strip_taint_colliding_words("good bad", QueryTaintContext(), _FW(RuntimeError(CANARY)))
    assert "RuntimeError" in caplog.text
    assert CANARY not in caplog.text


def test_invalid_order_id_is_skipped_not_swallowed(monkeypatch):
    from ecom_ops.bot import dialog_actions as da

    assert parse_order_status_intent("ändra order 12345 till completed") is not None

    def boom(_):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(da, "validate_order_id", boom)
    with pytest.raises(RuntimeError):
        parse_order_status_intent("ändra order 12345 till completed")


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(ma, "_is_mock_mode", lambda: False)
    monkeypatch.setattr(ma, "_messenger_send_disabled", lambda: False)
    monkeypatch.setattr(ma, "null_send_active", lambda: False)


@pytest.mark.parametrize(
    "status,klass",
    [(401, "auth"), (403, "auth"), (429, "rate_limit"), (500, "unavailable"), (400, "config")],
)
@pytest.mark.parametrize("fn", ["send", "action"])
def test_messenger_http_error_never_logs_body(live, monkeypatch, caplog, status, klass, fn):
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(CANARY.encode()))

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    caplog.set_level(logging.DEBUG)
    if fn == "send":
        res = ma.send_messenger_message("P1", {"text": "hej"}, page_token="tok")
    else:
        res = ma.send_sender_action("P1", "typing_on", page_token="tok")
    assert res["ok"] is False
    assert res["error_class"] == klass
    assert res["status"] == status
    assert res["message"] == ma._GRAPH_ERROR_MESSAGES_SV[klass]
    assert CANARY not in caplog.text
    assert CANARY not in repr(res)


def test_messenger_transport_error_logs_class_only(live, monkeypatch, caplog):
    def boom(req, timeout=None):
        raise OSError(CANARY)

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    caplog.set_level(logging.DEBUG)
    res = ma.send_messenger_message("P1", {"text": "hej"}, page_token="tok")
    assert res["error"] == "OSError" and res["error_class"] == "unavailable"
    assert CANARY not in caplog.text


def test_messenger_response_read_is_bounded(live, monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            seen["n"] = n
            return b'{"ok": true}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: Resp())
    assert ma.send_messenger_message("P1", {"text": "x"}, page_token="tok") == {"ok": True}
    assert seen["n"] == ma._MAX_GRAPH_RESPONSE_BYTES
