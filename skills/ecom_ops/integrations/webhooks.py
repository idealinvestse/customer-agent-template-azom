"""WooCommerce webhook receiver + HMAC-SHA256 verification.

V2.1 (see docs/WOO_WORDPRESS.md — webhooks):
- ``verify_webhook_signature`` validates the ``X-WC-Webhook-Signature``
  header against the HMAC-SHA256 of the raw body using the webhook secret.
- ``WebhookEvent`` dataclass normalizes the payload (topic, resource, action,
  order/product/customer/coupon id).
- ``WebhookReceiver`` dispatches verified events to registered handlers.
- Woo disables webhooks after 5 failed deliveries — handlers should be fast
  and idempotent; failures are logged but not propagated to the Woo sender
  (return 200 quickly, process async).

Usage in a Flask app (e.g. dashboard):

    receiver = WebhookReceiver(secret=os.environ["WOO_WEBHOOK_SECRET"])
    @app.route("/webhooks/woo", methods=["POST"])
    def woo_webhook():
        ok = receiver.handle_request(request)
        return ("", 200) if ok else ("", 401)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Event model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class WebhookEvent:
    """Normalized WooCommerce webhook event."""

    topic: str  # e.g. "order.updated"
    resource: str  # "order" | "product" | "customer" | "coupon"
    action: str  # "created" | "updated" | "deleted" | "restored"
    resource_id: str | None = None
    raw: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# Signature verification
# --------------------------------------------------------------------------- #


def verify_webhook_signature(
    raw_body: bytes,
    signature: str,
    secret: str,
) -> bool:
    """Verify WooCommerce webhook HMAC-SHA256 signature.

    Woo computes ``hmac_sha256(raw_body, secret)`` and sends it as
    ``X-WC-Webhook-Signature``. WooCommerce typically sends **base64**;
    this helper also accepts hex (tests / some proxies).
    """
    if not secret or not signature or not isinstance(raw_body, (bytes, bytearray)):
        return False
    digest = hmac.new(
        key=secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).digest()
    expected_hex = digest.hex()
    import base64

    expected_b64 = base64.b64encode(digest).decode("ascii")
    got = signature.strip()
    if len(got) == len(expected_hex) and hmac.compare_digest(
        got.lower(), expected_hex
    ):
        return True
    if len(got) == len(expected_b64) and hmac.compare_digest(got, expected_b64):
        return True
    return False


def parse_webhook_topic(topic: str) -> tuple[str, str] | None:
    """Parse ``order.updated`` → ``("order", "updated")``."""
    if not topic or "." not in topic:
        return None
    parts = topic.split(".", 1)
    if len(parts) != 2:
        return None
    resource, action = parts
    if not resource or not action:
        return None
    return resource, action


# --------------------------------------------------------------------------- #
# Receiver
# --------------------------------------------------------------------------- #


HandlerFn = Callable[[WebhookEvent], None]


class WebhookReceiver:
    """Receive + verify + dispatch WooCommerce webhooks.

    Handlers are registered per resource (``order``, ``product``, etc.) or
    per full topic (``order.updated``). Topic-specific handlers take
    precedence over resource-level handlers.
    """

    def __init__(self, *, secret: str, async_dispatch: bool = False) -> None:
        self.secret = secret
        self._topic_handlers: dict[str, list[HandlerFn]] = {}
        self._resource_handlers: dict[str, list[HandlerFn]] = {}
        self._async = async_dispatch
        self._seen_lock = threading.Lock()
        self._seen_deliveries: dict[str, float] = {}
        self.handler_error_count = 0
        self.rejected_count = 0
        if async_dispatch:
            import atexit
            import queue

            self._queue: queue.Queue = queue.Queue(maxsize=1000)
            self._worker = threading.Thread(target=self._worker_loop, daemon=True)
            self._worker.start()
            atexit.register(self._drain)

    def _worker_loop(self) -> None:
        """Background worker that processes queued webhook events (P2.5)."""
        import queue as _q

        while True:
            try:
                event = self._queue.get(timeout=30)
            except _q.Empty:
                continue
            if event is None:  # shutdown sentinel
                self._queue.task_done()
                break
            try:
                self._run_handlers(event)
            except Exception as exc:  # worker thread must survive handler faults
                self.handler_error_count += 1
                logger.error(
                    "Woo webhook worker error (%s, count=%d)",
                    type(exc).__name__,
                    self.handler_error_count,
                )
            finally:
                self._queue.task_done()

    def _drain(self) -> None:
        """Drain remaining events on shutdown."""
        if not self._async:
            return
        import queue as _q

        try:
            self._queue.put(None, timeout=2.0)
        except _q.Full:
            return
        self._worker.join(timeout=5)

    def on(self, topic: str, handler: HandlerFn) -> None:
        """Register a handler for a topic (``order.updated``) or resource (``order``)."""
        if "." in topic:
            self._topic_handlers.setdefault(topic, []).append(handler)
        else:
            self._resource_handlers.setdefault(topic, []).append(handler)

    def handle_request(self, request: Any) -> bool:
        """Handle a Flask/Django-style request object.

        Expects ``request.get_data(cache=True)`` or ``request.data`` (raw bytes),
        ``request.headers`` (dict-like with ``X-WC-Webhook-Signature`` and
        ``X-WC-Webhook-Topic``).

        Returns True if signature verified (handlers run) or valid Woo activation ping.
        """
        get_data = getattr(request, "get_data", None)
        if callable(get_data):
            raw_body = get_data(cache=True) or b""
        else:
            raw_body = getattr(request, "data", None) or b""
        if isinstance(raw_body, str):
            raw_body = raw_body.encode("utf-8")
        headers = getattr(request, "headers", {}) or {}
        signature = headers.get("X-WC-Webhook-Signature", "")
        topic = headers.get("X-WC-Webhook-Topic", "")
        delivery_id = str(headers.get("X-WC-Webhook-Delivery-ID", "") or "").strip()
        if not signature and not topic and self.is_activation_ping(raw_body):
            return True
        return self.handle_raw(raw_body, signature, topic, delivery_id=delivery_id or None)

    @staticmethod
    def is_activation_ping(raw_body: bytes) -> bool:
        """True for WooCommerce's initial ``webhook_id=<digits>`` activation ping."""
        try:
            text = raw_body.decode("utf-8").strip()
        except UnicodeDecodeError:
            return False
        if not text.startswith("webhook_id="):
            return False
        val = text.split("=", 1)[1].strip()
        return val.isdigit() and len(val) <= 20

    def _is_replay_delivery(self, delivery_id: str | None) -> bool:
        did = str(delivery_id or "").strip()
        if not did:
            return False
        import time

        now = time.monotonic()
        with self._seen_lock:
            expired = [k for k, ts in self._seen_deliveries.items() if (now - ts) > 3600.0]
            for k in expired:
                self._seen_deliveries.pop(k, None)
            if did in self._seen_deliveries:
                return True
            if len(self._seen_deliveries) >= 2048:
                oldest = min(self._seen_deliveries.items(), key=lambda item: item[1])[0]
                self._seen_deliveries.pop(oldest, None)
            self._seen_deliveries[did] = now
        return False

    def handle_raw(
        self,
        raw_body: bytes,
        signature: str,
        topic: str,
        *,
        delivery_id: str | None = None,
    ) -> bool:
        """Verify + parse + dispatch. Returns True if signature valid."""
        if not verify_webhook_signature(raw_body, signature, self.secret):
            logger.warning("Woo webhook signature mismatch (topic=%s)", topic)
            return False
        if self._is_replay_delivery(delivery_id):
            logger.info("Ignoring replayed Woo webhook delivery_id=%s", delivery_id)
            return True
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning("Woo webhook body parse error: %s", exc)
            return False
        if not isinstance(payload, dict):
            logger.warning("Woo webhook expected JSON object payload (got %s)", type(payload).__name__)
            return False
        event = self._build_event(topic, payload)
        if not self._dispatch(event) and delivery_id:
            # Rejected (queue full): allow the sender's retry through replay guard.
            with self._seen_lock:
                self._seen_deliveries.pop(str(delivery_id).strip(), None)
        return True

    def _build_event(self, topic: str, payload: dict[str, Any]) -> WebhookEvent:
        parsed = parse_webhook_topic(topic)
        resource = parsed[0] if parsed else ""
        action = parsed[1] if parsed else ""
        resource_id = None
        if isinstance(payload, dict):
            resource_id = str(payload.get("id") or "")
        return WebhookEvent(
            topic=topic,
            resource=resource,
            action=action,
            resource_id=resource_id or None,
            raw=payload if isinstance(payload, dict) else {},
        )

    def _dispatch(self, event: WebhookEvent) -> bool:
        """Dispatch event — async (queued) or sync based on config (P2.5).

        Returns False when an async event was rejected because the queue is full.
        """
        if self._async:
            import queue as _q

            try:
                self._queue.put_nowait(event)
            except _q.Full:
                self.rejected_count += 1
                logger.warning(
                    "Woo webhook kön är full; händelsen avvisades (topic=%s, avvisade=%d)",
                    event.topic,
                    self.rejected_count,
                )
                return False
            return True
        self._run_handlers(event)
        return True

    def _run_handlers(self, event: WebhookEvent) -> None:
        handlers: list[HandlerFn] = []
        if event.topic:
            handlers.extend(self._topic_handlers.get(event.topic, []))
        if event.resource:
            handlers.extend(self._resource_handlers.get(event.resource, []))
        for handler in handlers:
            try:
                handler(event)
            except Exception as exc:
                self.handler_error_count += 1
                logger.error(
                    "Woo webhook handler error (topic=%s, id=%s, class=%s, count=%d)",
                    event.topic,
                    event.resource_id,
                    type(exc).__name__,
                    self.handler_error_count,
                )
