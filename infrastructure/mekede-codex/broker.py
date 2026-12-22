"""Single-owner local socket for the azom.dk product studio. Never forward arbitrary RPC."""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codex_rpc import (  # noqa: E402
    DEVICE_URL,
    MAX_FRAME,
    ROOT,
    AppServer,
    Refused,
    compact,
    identity,
    require,
)

STATE = Path("/var/lib/azom-mekede-codex")
HANDLE = re.compile(r"[a-f0-9]{32}")
FRAME = re.compile(r"<<<UNTRUSTED_DATA_([0-9a-f]{24})>>>\n([^\r\n]+)\n<<<END_UNTRUSTED_DATA_\1>>>")
MIMES = {"jpeg": b"\xff\xd8\xff", "png": b"\x89PNG\r\n\x1a\n", "webp": b"RIFF"}
TTL = 14 * 60


def check_reference(image):
    require(isinstance(image, str) and len(image) < 5_600_000, "config")
    header, _, encoded = image.partition(",")
    fmt = re.fullmatch(r"data:image/(jpeg|png|webp);base64", header)
    require(fmt, "config")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise Refused("config") from None
    require(
        12 <= len(raw) <= 4 * 1024 * 1024
        and raw.startswith(MIMES[fmt[1]])
        and (fmt[1] != "webp" or raw[8:12] == b"WEBP"),
        "config",
    )


def check_product(data, contracts):
    text = data["text"]
    images = data["images"]
    require(isinstance(text, str) and len(text.encode()) <= 22_000, "config")
    match = FRAME.fullmatch(text)
    require(match, "config")
    source = json.loads(match[2])
    require(
        isinstance(source, dict)
        and set(source)
        == {
            "kind",
            "bil",
            "title",
            "category",
            "text",
            "specs",
            "conflicts",
        },
        "config",
    )
    require(source["kind"] in ("player", "accessory"), "config")
    require(all(isinstance(source[k], str) for k in ("bil", "title", "category", "text")), "config")
    for field in ("specs", "conflicts"):
        require(
            isinstance(source[field], list)
            and len(source[field]) <= 24
            and all(isinstance(s, str) and len(s) <= 200 for s in source[field]),
            "config",
        )
    require(isinstance(images, list) and len(images) <= 4, "config")
    contract = contracts[len(images)]
    require(data["contract"] == contract["digest"], "config")
    for image in images:
        check_reference(image)
    return contract


@dataclass
class Pending:
    visitor: str
    flow: str
    home: Path
    rpc: AppServer
    login_id: str
    task: asyncio.Task
    expiry: asyncio.TimerHandle


@dataclass
class Photo:
    profile: str
    model: str
    ticket: str
    task: asyncio.Task
    expiry: asyncio.TimerHandle


class Studio:
    """One local Codex identity. A fresh private home pins every connection to its own job queue."""

    def __init__(self, base: Path, contracts: list, factory=AppServer):
        self.base = base
        self.contracts = contracts
        self.factory = factory
        self.lock = asyncio.Lock()
        self.pending = None
        self.photo = None
        self.starts = collections.deque(maxlen=6)
        self.marker = base / "active.json"
        self.active = None
        if self.marker.exists():
            self.active = json.loads(self.marker.read_bytes())
            require(HANDLE.fullmatch(self.active["profile"]) and self.home().is_dir())
            require(not self.home().is_symlink())
        # Only disposable directories created by this service are eligible for removal.
        for child in base.iterdir():
            if child.name.startswith("session-") and HANDLE.fullmatch(child.name[8:]):
                if self.active is None or child != self.home():
                    self.remove(child)

    def home(self):
        return self.base / ("session-" + self.active["profile"])

    def remove(self, home):
        require(home.parent == self.base and re.fullmatch(r"session-[0-9a-f]{32}", home.name))
        require(not home.is_symlink())
        if home.is_dir():
            shutil.rmtree(home)

    def save(self, data):
        temporary = self.base / ".active.tmp"
        temporary.write_bytes(compact(data))
        temporary.replace(self.marker)
        self.active = data

    def public(self):
        if self.active is not None:
            return {
                "state": "connected",
                **({"imageBlocked": True} if self.active.get("imageBlocked") else {}),
                **{k: self.active[k] for k in ("profile", "label", "models")},
            }
        return {"state": "pending" if self.pending else "disconnected"}

    async def cancel(self):
        pending, self.pending = self.pending, None
        if not pending:
            return
        pending.expiry.cancel()
        try:
            if not pending.task.done():
                pending.task.cancel()
                await asyncio.gather(pending.task, return_exceptions=True)
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(2):
                        await pending.rpc.rpc("account/login/cancel", {"loginId": pending.login_id})
            else:
                pending.task.result()
        finally:
            await pending.rpc.close()
            self.remove(pending.home)

    async def expire(self, flow):
        async with self.lock:
            if self.pending and self.pending.flow == flow:
                await self.cancel()

    @staticmethod
    async def wait(rpc, login_id):
        # Wait in memory. Persist nothing unless the initiating WP session checks back.
        try:
            await rpc.wait_login(login_id)
            async with asyncio.timeout(24):
                info = await rpc.account()
                fingerprint, label = identity(info)
                models = await rpc.models()
                return {
                    "fingerprint": fingerprint,
                    "label": label,
                    "models": models,
                    "imageBlocked": info["account"].get("planType") == "free",
                }
        except Refused as error:
            return error.reason
        except Exception:
            return "unavailable"

    async def start(self, visitor):
        require(not self.active, "stale")
        require(not self.pending or self.pending.visitor == visitor, "busy")
        now = time.monotonic()
        require(len(self.starts) < 6 or self.starts[0] < now - 900, "rate_limit")
        require(not self.starts or self.starts[-1] < now - 5, "busy")
        self.starts.append(now)
        await self.cancel()
        home = self.base / ("session-" + secrets.token_hex(16))
        home.mkdir(mode=0o700)
        rpc = self.factory(home)
        try:
            await rpc.open()
            login_id, code = await rpc.begin()
        except BaseException:
            await rpc.close()
            self.remove(home)
            raise
        flow = secrets.token_hex(16)
        wait = asyncio.create_task(self.wait(rpc, login_id))
        timer = asyncio.get_running_loop().call_later(
            TTL, lambda: asyncio.create_task(self.expire(flow))
        )
        self.pending = Pending(visitor, flow, home, rpc, login_id, wait, timer)
        # The device user code only appears in this one response. It is never a bearer token.
        return {"state": "pending", "flow": flow, "code": code, "url": DEVICE_URL, "ttl": TTL}

    async def progress(self, data):
        p = self.pending
        require(p and p.visitor == data["visitor"] and p.flow == data["flow"], "stale")
        if data["op"] == "cancel":
            await self.cancel()
        elif p.task.done():
            result = p.task.result()
            if isinstance(result, str):
                await self.cancel()
                raise Refused(result)
            p.expiry.cancel()
            self.pending = None
            try:
                await p.rpc.close()
                self.save({"profile": p.home.name[8:], **result})
            except BaseException:
                self.remove(p.home)
                raise
        return self.public()

    def forget(self):
        home = self.home()
        self.marker.unlink(missing_ok=True)
        self.active = None
        self.remove(home)

    def clear_photo(self, ticket):
        if self.photo and self.photo.ticket == ticket:
            self.photo.expiry.cancel()
            self.photo = None

    async def render(self, data):
        # A browser or PHP-FPM request ending must never cause a second model call.
        try:
            async with asyncio.timeout(300):
                return await self.authenticated(data)
        except Refused as exc:
            return exc.reason
        except Exception:
            return "unavailable"

    def begin_photo(self, data):
        require(self.active and data["profile"] == self.active["profile"], "stale")
        require(isinstance(data["model"], str) and data["model"] in self.active["models"], "config")
        check_reference(data["image"])
        if self.photo:
            # The WP worker collects a result before starting the next image. At most one
            # uncollected result is held in memory, even after cancellation in WordPress.
            require(self.photo.task.done(), "busy")
            self.clear_photo(self.photo.ticket)
        ticket = secrets.token_hex(16)
        self.photo = Photo(
            data["profile"],
            data["model"],
            ticket,
            asyncio.create_task(self.render(data)),
            asyncio.get_running_loop().call_later(3600, self.clear_photo, ticket),
        )
        return {"pending": ticket}

    def collect_photo(self, data):
        photo = self.photo
        # A restarted process or an expired ticket cannot provide a result. The login may
        # still be entirely valid, so do not prompt the owner to reconnect for that case.
        require(photo and photo.ticket == data["ticket"], "unavailable")
        require(photo.profile == data["profile"] and photo.model == data["model"], "stale")
        if not photo.task.done():
            return {"pending": photo.ticket}
        self.clear_photo(photo.ticket)
        result = photo.task.result()
        if isinstance(result, str):
            raise Refused(result)
        require(self.active and self.active["profile"] == photo.profile, "stale")
        return result

    async def authenticated(self, data):
        require(self.active and data["profile"] == self.active["profile"], "stale")
        op = data["op"]
        if op == "copy":
            require(
                isinstance(data["model"], str) and data["model"] in self.active["models"], "config"
            )
            contract = check_product(data, self.contracts)
        rpc = self.factory(self.home())
        invalid = False
        try:
            await rpc.open(image=op == "image")
            if op == "disconnect":
                await rpc.logout()
            else:
                try:
                    account = await rpc.account()
                    fingerprint, label = identity(account)
                    require(hmac.compare_digest(fingerprint, self.active["fingerprint"]), "auth")
                    if op == "refresh":
                        self.save(
                            {
                                **self.active,
                                "label": label,
                                "models": await rpc.models(),
                                "imageBlocked": account["account"].get("planType") == "free",
                            }
                        )
                    elif op == "image":
                        require(account["account"].get("planType") != "free", "config")
                        return {"png": await rpc.image(data["model"], data["image"])}
                    else:
                        answer = await rpc.copy(
                            data["model"], contract, data["text"], data["images"]
                        )
                        return {"copy": answer}
                except Refused as exc:
                    if exc.reason != "auth":
                        raise
                    invalid = True
                    if op in ("copy", "image"):
                        raise
                    return {"state": "reauth"}
        finally:
            await rpc.close()
            if op == "disconnect" or invalid:
                self.forget()
        return self.public()

    async def dispatch(self, data):
        require(isinstance(data, dict) and isinstance(data.get("op"), str), "config")
        op = data["op"]
        fields = {
            "status": set(),
            "start": {"visitor"},
            "poll": {"visitor", "flow"},
            "cancel": {"visitor", "flow"},
            "disconnect": {"profile"},
            "refresh": {"profile"},
            "copy": {"profile", "model", "text", "contract", "images"},
            "image": {"profile", "model", "image"},
            "image_result": {"profile", "model", "ticket"},
        }
        require(op in fields and set(data) == fields[op] | {"op"}, "config")
        for key in ("visitor", "flow", "profile", "ticket"):
            if key in data:
                require(isinstance(data[key], str) and HANDLE.fullmatch(data[key]), "config")
        if op == "status":
            status = self.public()
            if self.lock.locked() or (self.photo and not self.photo.task.done()):
                status["busy"] = True
            return status
        require(not self.lock.locked(), "busy")
        async with self.lock:
            async with asyncio.timeout(110 if op == "copy" else 18):
                if op == "image_result":
                    return self.collect_photo(data)
                require(not self.photo or self.photo.task.done(), "busy")
                if op == "image":
                    return self.begin_photo(data)
                if self.photo and (
                    (op == "start" and not self.active)
                    or (op == "disconnect" and data["profile"] == self.photo.profile)
                ):
                    self.clear_photo(self.photo.ticket)
                if op == "start":
                    return await self.start(data["visitor"])
                if op in ("poll", "cancel"):
                    return await self.progress(data)
                return await self.authenticated(data)


class Socket:
    """One authenticated, timestamped JSON document per local connection."""

    def __init__(self, key: bytes, studio: Studio):
        require(len(key) == 32)
        self.key = key
        self.studio = studio
        self.nonces = collections.OrderedDict()
        self.clients = 0

    async def receive(self, reader):
        header = (await reader.readline()).decode("ascii")
        parts = re.fullmatch(r"([0-9]{10}) ([0-9a-f]{32}) ([0-9]{1,8}) ([0-9a-f]{64})\n", header)
        require(parts, "config")
        timestamp, nonce, length, mac = parts.groups()
        require(1 <= int(length) <= MAX_FRAME and abs(time.time() - int(timestamp)) < 30, "auth")
        body = await reader.readexactly(int(length))
        signing = hmac.new(self.key, header.rsplit(" ", 1)[0].encode() + b"\n", hashlib.sha256)
        signing.update(body)
        require(hmac.compare_digest(signing.hexdigest(), mac), "auth")
        now = time.time()
        while self.nonces and next(iter(self.nonces.values())) < now - 62:
            self.nonces.popitem(last=False)
        require(
            nonce not in self.nonces and len(self.nonces) < 2048 and abs(now - int(timestamp)) < 30,
            "auth",
        )
        self.nonces[nonce] = now
        return json.loads(body)

    async def handle(self, reader, writer):
        self.clients += 1
        try:
            try:
                require(self.clients <= 4, "busy")
                async with asyncio.timeout(7):
                    data = await self.receive(reader)
                result = await self.studio.dispatch(data)
                raw = compact({"ok": True, **result})
                require(len(raw) < (6 * 1024 * 1024 if data["op"] == "image_result" else 100_000))
            except Refused as exc:
                raw = compact({"ok": False, "error": exc.reason})
            except Exception:
                raw = b'{"ok":false,"error":"unavailable"}'
            writer.write(raw + b"\n")
            await asyncio.wait_for(writer.drain(), 5)
        except (ConnectionError, OSError, TimeoutError):
            pass
        finally:
            writer.close()
            self.clients -= 1


async def serve():
    os.umask(0o077)
    require(
        os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1"
    )
    sock = socket.socket(fileno=3)
    require(sock.family == socket.AF_UNIX)
    key = bytes.fromhex(
        (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "bridge.key").read_text().strip()
    )
    studio = Studio(STATE, json.loads((ROOT / "contract.json").read_bytes()))
    server = await asyncio.start_unix_server(Socket(key, studio).handle, sock=sock, limit=512)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
