"""BH-03: webhook worker survives handler faults; full queue rejects honestly."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import queue
import time

from ecom_ops.integrations.webhooks import WebhookReceiver

SECRET = "wh_secret_12345"


def _deliver(recv: WebhookReceiver, rid: int, delivery: str | None = None) -> bool:
    body = json.dumps({"id": rid}).encode()
    sig = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
    return recv.handle_raw(body, sig, "order.updated", delivery_id=delivery)


def _wait(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_handler_exception_does_not_kill_worker_and_hides_secret(caplog):
    caplog.set_level(logging.DEBUG)
    recv = WebhookReceiver(secret=SECRET, async_dispatch=True)
    seen: list[str] = []

    def handler(event):
        if event.resource_id == "1":
            raise RuntimeError("canary-secret-abc123")
        seen.append(event.resource_id)

    recv.on("order", handler)
    assert _deliver(recv, 1)
    assert _deliver(recv, 2)
    assert _wait(lambda: seen == ["2"])
    assert recv._worker.is_alive()
    assert recv.handler_error_count == 1
    assert "canary-secret-abc123" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_full_queue_rejects_and_counts(caplog):
    caplog.set_level(logging.WARNING)
    recv = WebhookReceiver(secret=SECRET)  # sync; install a tiny async queue manually
    recv._async = True
    recv._queue = queue.Queue(maxsize=1)
    recv._queue.put_nowait(object())
    assert recv._dispatch(recv._build_event("order.updated", {"id": 5})) is False
    assert recv.rejected_count == 1
    assert "avvisades" in caplog.text


def test_rejected_delivery_can_be_retried():
    recv = WebhookReceiver(secret=SECRET)
    recv._async = True
    recv._queue = queue.Queue(maxsize=1)
    recv._queue.put_nowait(object())
    assert _deliver(recv, 7, delivery="d-1") is True
    assert recv.rejected_count == 1
    assert "d-1" not in recv._seen_deliveries
