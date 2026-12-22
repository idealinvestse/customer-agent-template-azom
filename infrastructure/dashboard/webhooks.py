"""Woo + Messenger webhook routes (registered on the Flask app)."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from functools import partial
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, request

_log = logging.getLogger("azom.dashboard.webhooks")

_woo_webhook_receiver: object | None = None
_woo_webhook_secret_hash: str | None = None
_woo_receiver_lock = threading.Lock()
_MAX_WEBHOOK_BODY_BYTES = 1_048_576
_messenger_stores_lock = threading.Lock()
_messenger_stores: dict[str, Any] = {}
_messenger_proposal_stores_lock = threading.Lock()
_messenger_proposal_stores: dict[str, Any] = {}


def _messenger_peer_authorized(peer_id: str) -> bool:
    """Fail-closed check: both Messenger PSID allowlist and actor map must authorize ``peer_id``."""
    pid = str(peer_id or "").strip()
    if not pid:
        return False
    from ecom_ops.bot.actors import channel_peer_allowed, resolve_channel_actor

    if not channel_peer_allowed("messenger", pid):
        return False
    try:
        actor = resolve_channel_actor("messenger", pid)
    except Exception:
        return False
    return bool(str(actor or "").strip())


def _get_messenger_store(data_dir: Path) -> Any:
    from ecom_ops.bot.store import ConversationStore

    store_path = (data_dir / "messenger_state.json").resolve()
    key = str(store_path)
    with _messenger_stores_lock:
        store = _messenger_stores.get(key)
        if store is None:
            store = ConversationStore(path=store_path)
            _messenger_stores[key] = store
        return store


def _get_messenger_proposal_store(data_dir: Path) -> Any:
    from ecom_ops.bot.job_store import TelegramJobStore

    db_path = (data_dir / "messenger_proposals.sqlite3").resolve()
    key = str(db_path)
    with _messenger_proposal_stores_lock:
        store = _messenger_proposal_stores.get(key)
        if store is None:
            store = TelegramJobStore(path=db_path)
            _messenger_proposal_stores[key] = store
        return store


class _MessengerImageHandlerProxy:
    """Thin proxy forwarding downloaded inbound Messenger images into BotHandler.handle()."""

    def __init__(self, inner: Any, *, data_dir: Path) -> None:
        self._inner = inner
        self._data_dir = data_dir

    def handle(
        self,
        chat_id: str,
        text: str,
        *args: Any,
        image_paths: list[str] | None = None,
        image_urls: list[str] | None = None,
        **kwargs: Any,
    ) -> Any:
        # Attachments belong to the durable job, even when two captions match.
        urls = list((image_urls or [])[:4])
        resolved_paths = list(image_paths) if image_paths else []
        if urls and not resolved_paths and _messenger_peer_authorized(str(chat_id)):
            from ecom_ops.bot import messenger_adapter

            downloader = getattr(messenger_adapter, "download_messenger_image", None)
            if callable(downloader):
                for url in urls[:4]:
                    try:
                        saved = downloader(url, peer_id=str(chat_id), data_dir=self._data_dir)
                    except Exception as exc:
                        _log.warning("Messenger image download failed: %s", type(exc).__name__)
                        saved = None
                    if saved is not None:
                        resolved_paths.append(str(saved))
        if resolved_paths:
            return self._inner.handle(
                chat_id,
                text,
                *args,
                image_paths=resolved_paths,
                **kwargs,
            )
        return self._inner.handle(chat_id, text, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _get_woo_webhook_receiver(secret: str) -> Any:
    global _woo_webhook_receiver, _woo_webhook_secret_hash

    secret_hash = hashlib.sha256(secret.encode()).hexdigest()
    with _woo_receiver_lock:
        if _woo_webhook_receiver is None or _woo_webhook_secret_hash != secret_hash:
            from ecom_ops.integrations.webhooks import WebhookReceiver

            _woo_webhook_receiver = WebhookReceiver(secret=secret)
            _woo_webhook_secret_hash = secret_hash
        return _woo_webhook_receiver


def _make_messenger_handler(data_dir: Path) -> _MessengerImageHandlerProxy:
    from ecom_ops.bot.handlers import BotHandler

    handler = BotHandler(
        store=_get_messenger_store(data_dir),
        proposal_store=_get_messenger_proposal_store(data_dir),
        channel="messenger",
    )
    return _MessengerImageHandlerProxy(handler, data_dir=data_dir)


def resume_messenger_workers() -> None:
    """On server startup, resume an existing, configured live queue without a new webhook."""
    from ecom_ops.bot.messenger_queue import get_messenger_queue
    from ecom_ops.runtime_env import env_flag
    from ecom_ops.runtime_profile import null_send_active

    data_dir = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    if (
        env_flag("AZOM_USE_MOCK", default=True)
        or env_flag("AZOM_DISABLE_BACKGROUND_WORKERS")
        or not env_flag("MESSENGER_SEND_ENABLED", default=True)
        or null_send_active()
        or not (data_dir / "messenger_jobs.sqlite3").is_file()
        or not all(os.environ.get(k, "").strip() for k in (
            "MESSENGER_APP_SECRET", "MESSENGER_PAGE_ACCESS_TOKEN",
            "MESSENGER_ALLOWED_PSIDS", "MESSENGER_ACTOR_MAP",
        ))
    ):
        return
    try:
        queue = get_messenger_queue(data_dir)
        queue.ensure_started(
            handler_factory=partial(_make_messenger_handler, data_dir),
            page_token=os.environ["MESSENGER_PAGE_ACCESS_TOKEN"].strip(),
        )
    except Exception as exc:
        _log.error("Messenger restart recovery failed (%s)", type(exc).__name__)


def register_webhook_routes(app: Flask) -> None:
    @app.route("/webhooks/woo", methods=["POST"])
    def woo_webhook():
        if request.content_length and request.content_length > _MAX_WEBHOOK_BODY_BYTES:
            return jsonify({"ok": False, "error": "Payload too large"}), 413
        raw_check = request.get_data(cache=True) or b""
        if len(raw_check) > _MAX_WEBHOOK_BODY_BYTES:
            return jsonify({"ok": False, "error": "Payload too large"}), 413
        secret = os.environ.get("WOO_WEBHOOK_SECRET", "")
        if not secret:
            return jsonify({"ok": False, "error": "WOO_WEBHOOK_SECRET not configured"}), 503
        receiver = _get_woo_webhook_receiver(secret)
        ok = receiver.handle_request(request)
        if not ok:
            return jsonify({"ok": False, "error": "Invalid signature"}), 401
        return jsonify({"ok": True}), 200

    @app.route("/webhooks/messenger", methods=["GET", "POST"])
    def messenger_webhook():
        from ecom_ops.bot.messenger_adapter import (
            parse_webhook_payload,
            verify_signature,
            verify_webhook_challenge,
        )
        from ecom_ops.bot.messenger_queue import get_messenger_queue

        if request.method == "GET":
            challenge = verify_webhook_challenge(
                mode=request.args.get("hub.mode"),
                token=request.args.get("hub.verify_token"),
                challenge=request.args.get("hub.challenge"),
            )
            if challenge is None:
                return "Forbidden", 403
            return Response(challenge, mimetype="text/plain")

        if request.content_length and request.content_length > _MAX_WEBHOOK_BODY_BYTES:
            return jsonify({"ok": False, "error": "Payload too large"}), 413
        raw = request.get_data() or b""
        if len(raw) > _MAX_WEBHOOK_BODY_BYTES:
            return jsonify({"ok": False, "error": "Payload too large"}), 413
        if not verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
            return jsonify({"ok": False, "error": "Invalid signature"}), 401

        try:
            payload = request.get_json(force=True, silent=True) or {}
        except Exception as exc:
            _log.warning("Messenger webhook JSON parse failed: %s", type(exc).__name__)
            payload = {}
        events = parse_webhook_payload(payload if isinstance(payload, dict) else {})
        data_dir = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
        page_token = (os.environ.get("MESSENGER_PAGE_ACCESS_TOKEN") or "").strip()
        dry = not page_token
        if dry:
            app.logger.error(
                "MESSENGER_PAGE_ACCESS_TOKEN missing — outbound Messenger replies suppressed"
            )

        factory = partial(_make_messenger_handler, data_dir)
        queue = get_messenger_queue(data_dir)
        queued = 0
        skipped = 0
        for ev in events:
            enqueued, _ = queue.enqueue(ev)
            if enqueued:
                queued += 1
            else:
                skipped += 1

        run_sync = bool(app.config.get("TESTING")) and os.environ.get(
            "AZOM_MESSENGER_ASYNC_IN_TESTS"
        ) != "1"
        if run_sync:
            handled, errors = queue.drain_pending_sync(
                handler_factory=factory,
                page_token=page_token or None,
                dry_run=dry,
            )
            return jsonify(
                {
                    "ok": errors == 0,
                    "handled": handled,
                    "errors": errors,
                    "skipped": skipped,
                }
            ), 200

        # Redelivery may be the first event after a crash between insert and wakeup.
        if queued or skipped:
            queue.ensure_started(
                handler_factory=factory,
                page_token=page_token or None,
                dry_run=dry,
            )
        return jsonify(
            {
                "ok": True,
                "handled": queued,
                "queued": queued,
                "errors": 0,
                "skipped": skipped,
            }
        ), 200
