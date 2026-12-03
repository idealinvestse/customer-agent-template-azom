"""Shared loopback headless Chrome CDP client, session manager, Fetch interceptor, and diagnostics."""

from __future__ import annotations

import atexit
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.http_guard import _STATIC_ASSET_EXTS, classify_request
from ecom_ops.integrations.wp.png_composite import PNG_MAGIC, png_dimensions
from ecom_ops.integrations.wp.process_env import (
    build_php_child_env,
    pick_loopback_port,
    terminate_process_tree,
)
from ecom_ops.wp_ops.review_workspace import ReviewError

DEFAULT_VIEWPORTS: tuple[tuple[str, int, int, bool], ...] = (
    ("desktop", 1280, 800, False),
    ("mobile", 390, 844, True),
)
WP_FATAL_MARKERS: tuple[str, ...] = (
    "there has been a critical error on this website",
    "fatal error:",
    "parse error:",
    "uncaught error:",
    "syntax error,",
)
_WINDOWS_BROWSER_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)
_PATH_BROWSER_NAMES: tuple[str, ...] = (
    "google-chrome",
    "chromium",
    "chromium-browser",
    "chrome",
    "msedge",
)
_BASE_CHROME_FLAGS: tuple[str, ...] = (
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--metrics-recording-only",
    "--mute-audio",
)
PREVIEW_CHROME_FLAGS: tuple[str, ...] = (
    "--disable-component-update",
    "--no-pings",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--disable-features=Translate,OptimizationHints,MediaRouter,AutofillServerCommunication",
)
SANDBOX_CHROME_FLAGS: tuple[str, ...] = (
    "--disable-sync",
    "--disable-default-apps",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
)


def find_browser_binary() -> str | None:
    """Locate a local Chromium/Edge binary. Never reads arbitrary model input."""
    for candidate in _WINDOWS_BROWSER_PATHS:
        if candidate.is_file() and not candidate.is_symlink():
            return str(candidate)
    for name in _PATH_BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def assert_loopback_http_url(url: str) -> urllib.parse.ParseResult:
    """Refuse anything other than an explicit ``http://127.0.0.1:<port>/...`` URL."""
    parsed = urllib.parse.urlparse(str(url or ""))
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
        raise ReviewError("NonLoopbackUrlRefused")
    if parsed.username or parsed.password:
        raise ReviewError("NonLoopbackUrlRefused")
    return parsed


def is_loopback_or_inline_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw or raw.startswith(("data:", "about:", "blob:", "chrome:", "devtools:")):
        return True
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _xor_mask_bytes(payload: bytes, mask: bytes) -> bytes:
    """Fast RFC 6455 4-byte XOR masking using CPython big-int C limbs (20-30x faster than byte loop)."""
    length = len(payload)
    if length == 0:
        return b""
    # Chunk at 64 KiB (multiple of 4) to keep peak allocations small while running at C speed.
    chunk_size = 65536
    if length <= chunk_size:
        full_mask = (mask * ((length + 3) // 4))[:length]
        return (int.from_bytes(payload, "little") ^ int.from_bytes(full_mask, "little")).to_bytes(
            length, "little"
        )
    full_chunk_mask = mask * (chunk_size // 4)
    chunk_mask_int = int.from_bytes(full_chunk_mask, "little")
    out = bytearray(length)
    pos = 0
    while pos < length:
        end = min(pos + chunk_size, length)
        n = end - pos
        seg = payload[pos:end]
        if n == chunk_size:
            xored = (int.from_bytes(seg, "little") ^ chunk_mask_int).to_bytes(n, "little")
        else:
            tail_mask = full_chunk_mask[:n]
            xored = (int.from_bytes(seg, "little") ^ int.from_bytes(tail_mask, "little")).to_bytes(
                n, "little"
            )
        out[pos:end] = xored
        pos = end
    return bytes(out)


class LoopbackCdpClient:
    """Minimal RFC 6455 WebSocket client bound strictly to ``127.0.0.1``."""

    def __init__(self, ws_url: str, timeout_s: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise ReviewError("NonLoopbackUrlRefused")
        self._sock = socket.create_connection(("127.0.0.1", parsed.port), timeout=timeout_s)
        self._sock.settimeout(timeout_s)
        self._buf = bytearray()
        self._next_id = 1
        self._pending_responses: dict[int, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.event_hook: Callable[[dict[str, Any]], bool] | None = None
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        self._handshake(parsed.port, path)

    def _handshake(self, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(request)
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise OSError("CDP handshake closed early")
            self._buf.extend(chunk)
        sep = self._buf.index(b"\r\n\r\n")
        header_text = self._buf[:sep].decode("latin-1", errors="replace")
        del self._buf[: sep + 4]
        status_line = header_text.splitlines()[0] if header_text else ""
        if " 101 " not in status_line:
            raise OSError(f"CDP upgrade failed: {status_line}")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise OSError("CDP WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        masked = _xor_mask_bytes(payload, mask)
        self._sock.sendall(bytes(header) + mask + masked)

    def _recv_message(self) -> str:
        fragments: list[bytes] = []
        while True:
            first, second = self._read_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = _xor_mask_bytes(payload, mask)
            if opcode == 0x8:
                raise OSError("CDP WebSocket closed by peer")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def _record_event(self, data: dict[str, Any]) -> None:
        if self.event_hook is not None and self.event_hook(data):
            return
        self.events.append(data)

    def send(self, method: str, params: dict[str, Any] | None = None) -> int:
        msg_id = self._next_id
        self._next_id += 1
        payload = json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode("utf-8")
        self._send_frame(0x1, payload)
        return msg_id

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float = 15.0) -> dict[str, Any]:
        msg_id = self.send(method, params)
        pending = getattr(self, "_pending_responses", None)
        if pending is None:
            pending = {}
            self._pending_responses = pending
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if msg_id in pending:
                data = pending.pop(msg_id)
                if "error" in data:
                    raise RuntimeError(f"CDP error for {method}: {data['error']}")
                return dict(data.get("result") or {})
            remaining = max(0.05, deadline - time.monotonic())
            self._sock.settimeout(remaining)
            raw = self._recv_message()
            data = json.loads(raw)
            resp_id = data.get("id")
            if resp_id == msg_id:
                if "error" in data:
                    raise RuntimeError(f"CDP error for {method}: {data['error']}")
                return dict(data.get("result") or {})
            if isinstance(resp_id, int):
                pending[resp_id] = data
            elif "method" in data:
                self._record_event(data)
        raise TimeoutError(f"CDP timeout waiting for {method}")

    def eval_json(self, expression: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
        """Evaluate a JS expression returning a JSON string and decode it into a dict."""
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            timeout_s=timeout_s,
        )
        raw_val = (res.get("result") or {}).get("value") or "{}"
        if isinstance(raw_val, dict):
            return dict(raw_val)
        if not isinstance(raw_val, str):
            return {}
        try:
            parsed = json.loads(raw_val)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def wait_for_event(self, method: str, *, timeout_s: float = 15.0) -> bool:
        for index, ev in enumerate(self.events):
            if ev.get("method") == method:
                del self.events[index]
                return True
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            self._sock.settimeout(remaining)
            try:
                raw = self._recv_message()
            except TimeoutError:
                return False
            data = json.loads(raw)
            if data.get("method") == method:
                return True
            if "method" in data:
                self._record_event(data)
        return False

    def drain_events(self, *, duration_s: float = 0.35) -> None:
        deadline = time.monotonic() + duration_s
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            self._sock.settimeout(remaining)
            try:
                raw = self._recv_message()
            except TimeoutError:
                return
            data = json.loads(raw)
            if "method" in data:
                self._record_event(data)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def wait_cdp_page_ws(cdp_port: int, proc: subprocess.Popen[bytes], *, timeout_s: float = 15.0) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    list_url = f"http://127.0.0.1:{cdp_port}/json/list"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ReviewError("BrowserProcessExited")
        try:
            with opener.open(list_url, timeout=2.0) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            if isinstance(targets, list):
                for item in targets:
                    if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
                        return str(item["webSocketDebuggerUrl"])
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            time.sleep(0.05)
    raise ReviewError("BrowserCdpUnavailable")


def wait_cdp_browser_ws(cdp_port: int, proc: subprocess.Popen[bytes], *, timeout_s: float = 15.0) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    version_url = f"http://127.0.0.1:{cdp_port}/json/version"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ReviewError("BrowserProcessExited")
        try:
            with opener.open(version_url, timeout=2.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            if isinstance(info, dict) and info.get("webSocketDebuggerUrl"):
                return str(info["webSocketDebuggerUrl"])
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            time.sleep(0.05)
    raise ReviewError("BrowserCdpUnavailable")


_STATIC_RESPONSE_FETCH_PATTERNS: tuple[dict[str, str], ...] = (
    {"urlPattern": "https://*/*.css*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.js*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.mjs*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.woff2*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.woff*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.ttf*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.png*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.jpg*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.jpeg*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.webp*", "requestStage": "Response"},
    {"urlPattern": "https://*/*.svg*", "requestStage": "Response"},
    {"urlPattern": "https://fonts.googleapis.com/*", "requestStage": "Response"},
    {"urlPattern": "https://fonts.gstatic.com/*", "requestStage": "Response"},
)


def _is_cacheable_static_asset_url(url: str) -> bool:
    """Return True if *url* looks like an HTTPS read-only static asset (never HTML/API)."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    if host in {"fonts.googleapis.com", "fonts.gstatic.com"}:
        return True
    path = (parsed.path or "").lower()
    dot_idx = path.rfind(".")
    slash_idx = path.rfind("/")
    if dot_idx <= slash_idx:
        return False
    return path[dot_idx:] in _STATIC_ASSET_EXTS


class StaticAssetCache:
    """Thread-safe bounded LRU cache for read-only static preview assets (CSS/JS/fonts/images).

    Strictly keyed by ``(site_host, url)`` and consulted ONLY after
    ``ReadOnlyFetchInterceptor`` / ``classify_request()`` approves the URL.
    Never stores HTML documents, cookies, or non-200 responses.
    """

    def __init__(
        self,
        *,
        max_bytes: int = 32 * 1024 * 1024,
        ttl_s: float = 120.0,
        max_entry_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self.ttl_s = max(1.0, float(ttl_s))
        self.max_entry_bytes = max(16 * 1024, int(max_entry_bytes))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str], tuple[float, int, str, str, int]] = OrderedDict()
        self._total_bytes = 0

    def get(self, site_host: str, url: str) -> dict[str, Any] | None:
        key = (str(site_host or "").strip().lower(), str(url or "").strip())
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            ts, status_code, content_type, body_b64, size = item
            if (now - ts) > self.ttl_s:
                self._entries.pop(key, None)
                self._total_bytes = max(0, self._total_bytes - size)
                return None
            self._entries.move_to_end(key)
            return {
                "status_code": status_code,
                "content_type": content_type,
                "body_b64": body_b64,
                "bytes": size,
            }

    def put(
        self,
        site_host: str,
        url: str,
        *,
        status_code: int,
        content_type: str,
        body_b64: str,
    ) -> bool:
        if int(status_code) != 200 or not body_b64:
            return False
        ct_low = str(content_type or "").lower()
        if "text/html" in ct_low or "application/xhtml" in ct_low:
            return False
        approx_size = len(body_b64)
        if approx_size > self.max_entry_bytes:
            return False
        key = (str(site_host or "").strip().lower(), str(url or "").strip())
        now = time.monotonic()
        with self._lock:
            prev = self._entries.pop(key, None)
            if prev is not None:
                self._total_bytes = max(0, self._total_bytes - prev[4])
            # Evict expired entries first, then LRU until budget fits.
            expired = [k for k, v in self._entries.items() if (now - v[0]) > self.ttl_s]
            for k in expired:
                ev = self._entries.pop(k, None)
                if ev is not None:
                    self._total_bytes = max(0, self._total_bytes - ev[4])
            while self._entries and (self._total_bytes + approx_size) > self.max_bytes:
                _k, ev = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - ev[4])
            if approx_size > self.max_bytes:
                return False
            self._entries[key] = (now, 200, str(content_type or "application/octet-stream"), body_b64, approx_size)
            self._total_bytes += approx_size
            return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._entries), "bytes": self._total_bytes}


STATIC_ASSET_CACHE = StaticAssetCache()


def clear_static_asset_cache() -> None:
    """Clear the bounded in-process read-only static asset cache."""
    STATIC_ASSET_CACHE.clear()


class ReadOnlyFetchInterceptor:
    """CDP ``Fetch.requestPaused`` handler enforcing read-only site/CDN asset allowlists."""

    def __init__(
        self,
        *,
        site_host: str,
        resolved_target: str,
        max_blocked_sample: int = 20,
        asset_cache: StaticAssetCache | None = None,
    ) -> None:
        self.site_host = site_host
        self.resolved_target = resolved_target
        self._max_blocked_sample = max_blocked_sample
        self.asset_cache = asset_cache
        self._cdp: LoopbackCdpClient | None = None
        self.current_html_b64: str = ""
        self.main_doc_pending: bool = False
        self.allowed_count: int = 0
        self.cache_hits: int = 0
        self.blocked_counts: dict[str, int] = {}
        self.blocked_sample: list[dict[str, str]] = []
        self._in_flight_requests: set[str] = set()
        self._last_network_activity: float = time.monotonic()

    @property
    def in_flight_count(self) -> int:
        return len(self._in_flight_requests)

    @property
    def last_network_activity(self) -> float:
        return self._last_network_activity

    def reset_network_tracking(self) -> None:
        self._in_flight_requests.clear()
        self._last_network_activity = time.monotonic()

    def bind(self, cdp: LoopbackCdpClient) -> None:
        self._cdp = cdp
        cdp.event_hook = self.handle_event

    def set_document_html(self, html_body: str) -> None:
        self.current_html_b64 = base64.b64encode(html_body.encode("utf-8", errors="replace")).decode("ascii")

    def arm_main_document(self) -> None:
        self.main_doc_pending = True

    def _handle_response_stage(self, params: dict[str, Any], req_id: str, req_url: str, req_method: str, res_type: str) -> bool:
        assert self._cdp is not None
        try:
            status_code = int(params.get("responseStatusCode") or 0)
            if (
                self.asset_cache is not None
                and status_code == 200
                and req_method == "GET"
                and res_type != "Document"
                and _is_cacheable_static_asset_url(req_url)
            ):
                ok, _reason = classify_request(req_method, req_url, site_host=self.site_host)
                if ok:
                    headers = params.get("responseHeaders") or []
                    has_set_cookie = False
                    no_store = False
                    content_type = "application/octet-stream"
                    for hdr in headers:
                        if not isinstance(hdr, dict):
                            continue
                        hname = str(hdr.get("name") or "").strip().lower()
                        hval = str(hdr.get("value") or "").strip()
                        if hname == "set-cookie":
                            has_set_cookie = True
                        elif hname == "cache-control" and (
                            "no-store" in hval.lower() or "private" in hval.lower()
                        ):
                            no_store = True
                        elif hname == "content-type":
                            content_type = hval
                    if not has_set_cookie and not no_store and "text/html" not in content_type.lower():
                        try:
                            body_res = self._cdp.call(
                                "Fetch.getResponseBody",
                                {"requestId": req_id},
                                timeout_s=2.0,
                            )
                            raw_body = str(body_res.get("body") or "")
                            if raw_body:
                                body_b64 = (
                                    raw_body
                                    if body_res.get("base64Encoded")
                                    else base64.b64encode(raw_body.encode("utf-8", errors="replace")).decode("ascii")
                                )
                                self.asset_cache.put(
                                    self.site_host,
                                    req_url,
                                    status_code=200,
                                    content_type=content_type,
                                    body_b64=body_b64,
                                )
                        except Exception:
                            pass
        finally:
            self._cdp.send("Fetch.continueResponse", {"requestId": req_id})
        return True

    def handle_event(self, ev: dict[str, Any]) -> bool:
        method = ev.get("method")
        if method == "Network.requestWillBeSent":
            params = ev.get("params") or {}
            req_id = str(params.get("requestId") or "")
            req_url = str((params.get("request") or {}).get("url") or "")
            if req_id and not req_url.lower().startswith(("data:", "blob:", "about:")):
                self._in_flight_requests.add(req_id)
                self._last_network_activity = time.monotonic()
            return False
        if method in {"Network.loadingFinished", "Network.loadingFailed"}:
            params = ev.get("params") or {}
            req_id = str(params.get("requestId") or "")
            if req_id:
                self._in_flight_requests.discard(req_id)
                self._last_network_activity = time.monotonic()
            return False
        if method != "Fetch.requestPaused":
            return False
        params = ev.get("params") or {}
        req_id = str(params.get("requestId") or "")
        req = params.get("request") or {}
        req_url = str(req.get("url") or "")
        req_method = str(req.get("method") or "GET").upper()
        res_type = str(params.get("resourceType") or "")
        assert self._cdp is not None

        if "responseStatusCode" in params or "responseErrorReason" in params:
            return self._handle_response_stage(params, req_id, req_url, req_method, res_type)

        if (
            self.main_doc_pending
            and res_type == "Document"
            and req_method == "GET"
            and req_url.rstrip("/") == self.resolved_target.rstrip("/")
        ):
            self.main_doc_pending = False
            self._cdp.send(
                "Fetch.fulfillRequest",
                {
                    "requestId": req_id,
                    "responseCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "text/html; charset=UTF-8"}],
                    "body": self.current_html_b64,
                },
            )
            self.allowed_count += 1
            return True

        ok, reason = classify_request(req_method, req_url, site_host=self.site_host)
        if ok:
            if (
                self.asset_cache is not None
                and req_method == "GET"
                and res_type != "Document"
                and _is_cacheable_static_asset_url(req_url)
            ):
                cached = self.asset_cache.get(self.site_host, req_url)
                if cached is not None:
                    self._cdp.send(
                        "Fetch.fulfillRequest",
                        {
                            "requestId": req_id,
                            "responseCode": int(cached["status_code"]),
                            "responseHeaders": [
                                {"name": "Content-Type", "value": str(cached["content_type"])},
                                {"name": "Cache-Control", "value": "public, max-age=120"},
                            ],
                            "body": str(cached["body_b64"]),
                        },
                    )
                    self.allowed_count += 1
                    self.cache_hits += 1
                    return True
            self._cdp.send("Fetch.continueRequest", {"requestId": req_id})
            self.allowed_count += 1
        else:
            self._cdp.send("Fetch.failRequest", {"requestId": req_id, "errorReason": "BlockedByClient"})
            self.blocked_counts[reason] = self.blocked_counts.get(reason, 0) + 1
            if len(self.blocked_sample) < self._max_blocked_sample:
                self.blocked_sample.append({"url": req_url[:200], "reason": reason})
        return True


def _fetch_enable_patterns(interceptor: ReadOnlyFetchInterceptor) -> list[dict[str, str]]:
    patterns: list[dict[str, str]] = [{"urlPattern": "*", "requestStage": "Request"}]
    if interceptor.asset_cache is not None:
        patterns.extend(_STATIC_RESPONSE_FETCH_PATTERNS)
    return patterns


class HeadlessBrowserSession:
    """Context manager managing headless Chrome process, temp profile, and loopback CDP client."""

    def __init__(
        self,
        binary: str,
        *,
        extra_flags: Sequence[str] = (),
        profile_prefix: str = "azom-wp-browser-",
        timeout_s: float = 30.0,
        cdp_timeout_s: float | None = None,
        enable_log: bool = True,
    ) -> None:
        self.binary = binary
        self.extra_flags = tuple(extra_flags)
        self.profile_prefix = profile_prefix
        self.timeout_s = float(timeout_s)
        self.cdp_timeout_s = float(cdp_timeout_s if cdp_timeout_s is not None else min(20.0, timeout_s))
        self.enable_log = enable_log
        self.user_data_dir: Path | None = None
        self.cdp_port: int | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self._cdp: LoopbackCdpClient | None = None

    @property
    def cdp(self) -> LoopbackCdpClient:
        if self._cdp is None:
            raise RuntimeError("HeadlessBrowserSession is not active")
        return self._cdp

    def attach_fetch_interceptor(self, interceptor: ReadOnlyFetchInterceptor) -> None:
        interceptor.bind(self.cdp)
        self.cdp.call("Fetch.enable", {"patterns": _fetch_enable_patterns(interceptor)})

    def __enter__(self) -> HeadlessBrowserSession:
        self.cdp_port = pick_loopback_port()
        env = build_php_child_env()
        self.user_data_dir = Path(tempfile.mkdtemp(prefix=self.profile_prefix))
        linux_flags: tuple[str, ...] = ()
        popen_kwargs: dict[str, Any] = {}
        if os.name != "nt":
            xdg_config = self.user_data_dir / ".config"
            xdg_cache = self.user_data_dir / ".cache"
            xdg_config.mkdir(parents=True, exist_ok=True)
            xdg_cache.mkdir(parents=True, exist_ok=True)
            env["HOME"] = str(self.user_data_dir)
            env["XDG_CONFIG_HOME"] = str(xdg_config)
            env["XDG_CACHE_HOME"] = str(xdg_cache)
            linux_flags = tuple(
                flag for flag in ("--no-sandbox", "--disable-dev-shm-usage") if flag not in self.extra_flags
            )
            popen_kwargs["start_new_session"] = True
        command = [
            self.binary,
            *_BASE_CHROME_FLAGS,
            *linux_flags,
            *self.extra_flags,
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.user_data_dir}",
            "about:blank",
        ]
        try:
            self.proc = subprocess.Popen(
                command,
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                **popen_kwargs,
            )
            ws_url = wait_cdp_page_ws(self.cdp_port, self.proc, timeout_s=min(15.0, self.timeout_s))
            self._cdp = LoopbackCdpClient(ws_url, timeout_s=self.cdp_timeout_s)
            self._cdp.call("Page.enable")
            self._cdp.call("Runtime.enable")
            self._cdp.call("Network.enable")
            if self.enable_log:
                self._cdp.call("Log.enable")
            return self
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        cdp = self._cdp
        self._cdp = None
        proc = self.proc
        self.proc = None
        profile = self.user_data_dir
        self.user_data_dir = None
        try:
            if cdp is not None:
                cdp.close()
        finally:
            try:
                terminate_process_tree(proc, timeout_s=5.0)
            finally:
                if profile is not None:
                    shutil.rmtree(profile, ignore_errors=True)

    def __exit__(self, *exc: object) -> None:
        self.close()


class PooledBrowserSession:
    """Ephemeral ``Target.createBrowserContext`` session backed by ``PreviewBrowserPool``."""

    def __init__(self, cdp: LoopbackCdpClient, *, browser_context_id: str, target_id: str) -> None:
        self._cdp: LoopbackCdpClient | None = cdp
        self.browser_context_id = browser_context_id
        self.target_id = target_id

    @property
    def cdp(self) -> LoopbackCdpClient:
        if self._cdp is None:
            raise RuntimeError("PooledBrowserSession is not active")
        return self._cdp

    def attach_fetch_interceptor(self, interceptor: ReadOnlyFetchInterceptor) -> None:
        interceptor.bind(self.cdp)
        self.cdp.call("Fetch.enable", {"patterns": _fetch_enable_patterns(interceptor)})

    def close(self) -> None:
        cdp = self._cdp
        self._cdp = None
        if cdp is not None:
            cdp.close()


class PreviewBrowserPool:
    """Bounded warm Chromium pool strictly for read-only live preview & DOM inspection.

    Maintains at most 1 warm Chromium process bound to ``127.0.0.1`` with
    ``build_php_child_env()`` (zero secrets) and ``PREVIEW_CHROME_FLAGS``. Each caller
    receives an isolated ephemeral ``BrowserContext`` (``disposeOnDetach=True``), capped at
    ``max_concurrent=2`` contexts, recycled after ``max_uses=30`` uses or ``idle_ttl_s=90``.
    Never shared with ``sandbox_smoke.py``.
    """

    def __init__(
        self,
        *,
        idle_ttl_s: float = 90.0,
        max_uses: int = 30,
        max_concurrent: int = 2,
    ) -> None:
        self.idle_ttl_s = float(idle_ttl_s)
        self.max_uses = max(1, int(max_uses))
        self.max_concurrent = max(1, int(max_concurrent))
        self._sem = threading.Semaphore(self.max_concurrent)
        self._lock = threading.Lock()
        self._binary: str | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._cdp_port: int | None = None
        self._user_data_dir: Path | None = None
        self._browser_cdp: LoopbackCdpClient | None = None
        self._uses: int = 0
        self._active_contexts: int = 0
        self._last_used: float = 0.0
        self._needs_recycle: bool = False

    def _is_alive_locked(self) -> bool:
        if self._proc is None or self._browser_cdp is None or self._cdp_port is None:
            return False
        return self._proc.poll() is None

    def _shutdown_locked(self) -> None:
        browser_cdp = self._browser_cdp
        self._browser_cdp = None
        proc = self._proc
        self._proc = None
        profile = self._user_data_dir
        self._user_data_dir = None
        self._cdp_port = None
        self._binary = None
        self._uses = 0
        self._needs_recycle = False
        try:
            if browser_cdp is not None:
                browser_cdp.close()
        finally:
            try:
                terminate_process_tree(proc, timeout_s=5.0)
            finally:
                if profile is not None:
                    shutil.rmtree(profile, ignore_errors=True)

    def _launch_locked(self, binary: str, *, timeout_s: float) -> None:
        self._shutdown_locked()
        cdp_port = pick_loopback_port()
        env = build_php_child_env()
        user_data_dir = Path(tempfile.mkdtemp(prefix="azom-wp-preview-pool-"))
        linux_flags: tuple[str, ...] = ()
        popen_kwargs: dict[str, Any] = {}
        if os.name != "nt":
            xdg_config = user_data_dir / ".config"
            xdg_cache = user_data_dir / ".cache"
            xdg_config.mkdir(parents=True, exist_ok=True)
            xdg_cache.mkdir(parents=True, exist_ok=True)
            env["HOME"] = str(user_data_dir)
            env["XDG_CONFIG_HOME"] = str(xdg_config)
            env["XDG_CACHE_HOME"] = str(xdg_cache)
            linux_flags = ("--no-sandbox", "--disable-dev-shm-usage")
            popen_kwargs["start_new_session"] = True
        command = [
            binary,
            *_BASE_CHROME_FLAGS,
            *linux_flags,
            *PREVIEW_CHROME_FLAGS,
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data_dir}",
            "about:blank",
        ]
        proc: subprocess.Popen[bytes] | None = None
        browser_cdp: LoopbackCdpClient | None = None
        try:
            proc = subprocess.Popen(
                command,
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                **popen_kwargs,
            )
            ws_url = wait_cdp_browser_ws(cdp_port, proc, timeout_s=min(15.0, timeout_s))
            browser_cdp = LoopbackCdpClient(ws_url, timeout_s=min(15.0, timeout_s))
            self._binary = binary
            self._proc = proc
            self._cdp_port = cdp_port
            self._user_data_dir = user_data_dir
            self._browser_cdp = browser_cdp
            self._uses = 0
            self._last_used = time.monotonic()
            self._needs_recycle = False
        except Exception:
            if browser_cdp is not None:
                browser_cdp.close()
            terminate_process_tree(proc, timeout_s=5.0)
            shutil.rmtree(user_data_dir, ignore_errors=True)
            raise

    def _create_ephemeral_context_locked(
        self, binary: str, *, timeout_s: float
    ) -> tuple[int, str, str]:
        now = time.monotonic()
        expired = bool(self._last_used and (now - self._last_used) > self.idle_ttl_s)
        overused = self._uses >= self.max_uses or self._needs_recycle
        wrong_bin = self._binary is not None and self._binary != binary
        if not self._is_alive_locked() or (
            self._active_contexts == 0 and (expired or overused or wrong_bin)
        ):
            self._launch_locked(binary, timeout_s=timeout_s)

        for attempt in range(2):
            assert self._browser_cdp is not None and self._cdp_port is not None
            try:
                ctx_res = self._browser_cdp.call(
                    "Target.createBrowserContext",
                    {"disposeOnDetach": True},
                    timeout_s=min(10.0, timeout_s),
                )
                ctx_id = str(ctx_res.get("browserContextId") or "")
                if not ctx_id:
                    raise OSError("Missing browserContextId")
                tgt_res = self._browser_cdp.call(
                    "Target.createTarget",
                    {"url": "about:blank", "browserContextId": ctx_id},
                    timeout_s=min(10.0, timeout_s),
                )
                target_id = str(tgt_res.get("targetId") or "")
                if not target_id:
                    raise OSError("Missing targetId")
                self._uses += 1
                self._active_contexts += 1
                self._last_used = time.monotonic()
                return self._cdp_port, ctx_id, target_id
            except Exception:
                if attempt == 0 and self._active_contexts == 0:
                    self._launch_locked(binary, timeout_s=timeout_s)
                    continue
                raise
        raise ReviewError("BrowserCdpUnavailable")

    @contextmanager
    def acquire(
        self,
        binary: str,
        *,
        timeout_s: float = 30.0,
        cdp_timeout_s: float | None = None,
        enable_log: bool = True,
    ) -> Iterator[PooledBrowserSession]:
        self._sem.acquire()
        ctx_id = ""
        target_id = ""
        session: PooledBrowserSession | None = None
        had_error = False
        try:
            with self._lock:
                cdp_port, ctx_id, target_id = self._create_ephemeral_context_locked(
                    binary, timeout_s=timeout_s
                )
            page_ws = f"ws://127.0.0.1:{cdp_port}/devtools/page/{target_id}"
            page_timeout = float(cdp_timeout_s if cdp_timeout_s is not None else min(20.0, timeout_s))
            page_cdp = LoopbackCdpClient(page_ws, timeout_s=page_timeout)
            try:
                page_cdp.call("Page.enable")
                page_cdp.call("Runtime.enable")
                page_cdp.call("Network.enable")
                if enable_log:
                    page_cdp.call("Log.enable")
            except Exception:
                page_cdp.close()
                raise
            session = PooledBrowserSession(page_cdp, browser_context_id=ctx_id, target_id=target_id)
            yield session
        except Exception:
            had_error = True
            raise
        finally:
            if session is not None:
                session.close()
            if ctx_id or target_id:
                with self._lock:
                    if self._browser_cdp is not None and self._proc is not None and self._proc.poll() is None:
                        try:
                            if target_id:
                                self._browser_cdp.call(
                                    "Target.closeTarget",
                                    {"targetId": target_id},
                                    timeout_s=3.0,
                                )
                        except Exception:
                            self._needs_recycle = True
                        try:
                            if ctx_id:
                                self._browser_cdp.call(
                                    "Target.disposeBrowserContext",
                                    {"browserContextId": ctx_id},
                                    timeout_s=3.0,
                                )
                        except Exception:
                            self._needs_recycle = True
                    self._active_contexts = max(0, self._active_contexts - 1)
                    self._last_used = time.monotonic()
                    if had_error:
                        self._needs_recycle = True
                    if self._active_contexts == 0 and (
                        self._uses >= self.max_uses or self._needs_recycle
                    ):
                        self._shutdown_locked()
            self._sem.release()

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_locked()


_PREVIEW_BROWSER_POOL = PreviewBrowserPool()


def shutdown_preview_browser_pool() -> None:
    """Cleanly terminate the warm preview Chromium process (registered via ``atexit``)."""
    _PREVIEW_BROWSER_POOL.shutdown()


atexit.register(shutdown_preview_browser_pool)


def collect_cdp_diagnostics(
    events: Sequence[dict[str, Any]],
    *,
    frame_id: str = "",
    ignore_blocked_by_client: bool = False,
    track_egress_source: str | None = None,
    max_msg_len: int = 240,
    max_url_len: int = 200,
) -> dict[str, Any]:
    """Parse captured CDP events into document status, console/JS/network errors, and egress attempts."""
    doc_status: int | None = None
    console_errors: list[str] = []
    js_exceptions: list[str] = []
    network_errors: list[dict[str, Any]] = []
    egress_attempts: list[dict[str, str]] = []
    request_urls: dict[str, str] = {}

    for ev in events:
        method = ev.get("method")
        params = ev.get("params") or {}
        if method == "Network.requestWillBeSent":
            req_id = str(params.get("requestId") or "")
            req_url = str((params.get("request") or {}).get("url") or "")
            if req_id:
                request_urls[req_id] = req_url
            if track_egress_source is not None and not is_loopback_or_inline_url(req_url):
                parsed_ext = urllib.parse.urlparse(req_url)
                egress_attempts.append(
                    {
                        "url": req_url[:300],
                        "host": (parsed_ext.hostname or "")[:120],
                        "source": track_egress_source,
                    }
                )
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            sc = int(resp.get("status") or 0)
            rtype = str(params.get("type") or "")
            rurl = str(resp.get("url") or "")
            if rtype == "Document" and (
                (frame_id and params.get("frameId") == frame_id)
                or (not frame_id and doc_status is None)
            ):
                doc_status = sc
            if sc >= 400:
                network_errors.append({"url": rurl[:max_url_len], "status": sc, "type": rtype})
        elif method == "Network.loadingFailed":
            req_id = str(params.get("requestId") or "")
            req_url = request_urls.get(req_id, "")
            if ignore_blocked_by_client:
                if (
                    req_url
                    and not req_url.endswith("/favicon.ico")
                    and str(params.get("blockedReason") or "") != "inspector"
                ):
                    err_text = str(params.get("errorText") or "")
                    if err_text != "net::ERR_BLOCKED_BY_CLIENT":
                        network_errors.append({"url": req_url[:max_url_len], "error_text": err_text[:100]})
            elif not str(req_url).endswith("/favicon.ico"):
                network_errors.append(
                    {
                        "url": req_url[:max_url_len],
                        "error_text": str(params.get("errorText") or "loading_failed")[:120],
                        "type": str(params.get("type") or ""),
                    }
                )
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = [str(a.get("value") or a.get("description") or "") for a in params.get("args") or []]
            msg = " ".join(parts).strip()
            if msg or not ignore_blocked_by_client:
                console_errors.append(msg[:max_msg_len])
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                txt = str(entry.get("text") or "")
                if "favicon.ico" not in txt and (
                    not ignore_blocked_by_client or "ERR_BLOCKED_BY_CLIENT" not in txt
                ):
                    console_errors.append(txt[:max_msg_len])
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = str(details.get("text") or "Uncaught exception")
            desc = str((details.get("exception") or {}).get("description") or "")
            formatted = (f"{text}: {desc}" if desc else text)[:max_msg_len]
            if ignore_blocked_by_client:
                console_errors.append(text[:max_msg_len])
            else:
                js_exceptions.append(formatted)

    return {
        "doc_status": doc_status,
        "console_errors": console_errors,
        "js_exceptions": js_exceptions,
        "network_errors": network_errors,
        "egress_attempts": egress_attempts,
    }


__all__ = [
    "DEFAULT_VIEWPORTS",
    "PNG_MAGIC",
    "PREVIEW_CHROME_FLAGS",
    "SANDBOX_CHROME_FLAGS",
    "STATIC_ASSET_CACHE",
    "WP_FATAL_MARKERS",
    "HeadlessBrowserSession",
    "LoopbackCdpClient",
    "PooledBrowserSession",
    "PreviewBrowserPool",
    "ReadOnlyFetchInterceptor",
    "StaticAssetCache",
    "_PREVIEW_BROWSER_POOL",
    "_xor_mask_bytes",
    "assert_loopback_http_url",
    "clear_static_asset_cache",
    "collect_cdp_diagnostics",
    "find_browser_binary",
    "is_loopback_or_inline_url",
    "png_dimensions",
    "shutdown_preview_browser_pool",
    "wait_cdp_browser_ws",
    "wait_cdp_page_ws",
]
