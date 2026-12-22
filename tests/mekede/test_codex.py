"""Synthetic device login, offline Codex RPC, session isolation and authenticated IPC."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import struct
import sys
import time
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

SERVER = Path(__file__).resolve().parents[2] / "infrastructure/mekede-codex"
_original_paths = sys.path.copy()
sys.path.insert(0, str(SERVER))
try:
    import broker
    import codex_rpc as rpc
finally:
    sys.path[:] = _original_paths

VISITOR = "a" * 32
OTHER = "b" * 32
MODEL = "model-vision"
LOGIN = "d21742bb-9b56-4fc7-a010-eeaaee07a1ab"
CONTRACT = {"digest": "mock", "instructions": "Only Danish.", "schema": {"required": ["title"]}}
SOURCE = {
    "kind": "player",
    "category": "",
    "text": "Anvend kun anførte fakta",
    "bil": "",
    "title": "Synthetic",
    "specs": [],
    "conflicts": [],
}
FRAME = "<<<UNTRUSTED_DATA_" + "b" * 24 + ">>>\n"
TEXT = FRAME + json.dumps(SOURCE) + "\n" + FRAME.strip().replace("<<<", "<<<END_")
IMAGE = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(10)).decode()
ACCOUNT = {"account": {"type": "chatgpt", "email": "test@example.invalid"}, "userId": "owner"}
PRODUCT = {"op": "copy", "contract": "mock", "model": MODEL, "text": TEXT, "images": [IMAGE]}
START = {"op": "start", "visitor": VISITOR}
COVER = {"op": "image", "model": MODEL, "image": IMAGE}


class Local:
    def __init__(self, path):
        self.home = path
        self.consent = asyncio.Event()
        self.closed = False
        self.login = False

    async def open(self, *, image=False):
        self.image_mode = image

    async def close(self):
        self.closed = True

    async def begin(self):
        return LOGIN, "TEST-ONLY"

    async def wait_login(self, login):
        assert login == LOGIN
        await self.consent.wait()
        self.login = True

    async def rpc(self, method, params):
        assert method == "account/login/cancel" and params == {"loginId": LOGIN}

    async def account(self):
        return ACCOUNT

    async def models(self):
        return {MODEL: MODEL}

    async def logout(self):
        self.login = False

    async def copy(self, model, contract, text, images):
        assert not self.image_mode
        assert (model, contract, text, images) == (MODEL, CONTRACT, TEXT, [IMAGE])
        return {"title": "Dansk kladde"}

    async def image(self, model, original):
        assert self.image_mode and (model, original) == (MODEL, IMAGE)
        return "mock-png"


def studio(base):
    return broker.Studio(base, [CONTRACT] * 5, Local)


async def connect(service):
    start = await service.dispatch(START)
    assert start["url"] == rpc.DEVICE_URL and start["code"] == "TEST-ONLY"
    assert 0 < start["ttl"] <= 900
    poll = {"op": "poll", "visitor": VISITOR, "flow": start["flow"]}
    assert await service.dispatch(poll) == {"state": "pending"}
    service.pending.rpc.consent.set()
    await service.pending.task
    assert service.public() == {"state": "pending"} and not service.marker.exists()
    return await service.dispatch(poll)


def test_device_flow_and_restart(tmp_path):
    async def run():
        service = studio(tmp_path)
        account = await connect(service)
        assert account == {
            "profile": account["profile"],
            "label": "ChatGPT · t***@e***",
            "state": "connected",
            "models": {MODEL: MODEL},
        }
        marker = service.marker.read_text()
        assert all(word not in marker for word in ("TEST-ONLY", "test@example", VISITOR, LOGIN))
        service = studio(tmp_path)
        assert await service.dispatch({"op": "status"}) == account
        profile = account["profile"]
        assert await service.dispatch({"op": "refresh", "profile": profile}) == account
        with pytest.raises(rpc.Refused, match="stale"):
            await service.dispatch(START)
        for op in ("disconnect", "refresh"):
            with pytest.raises(rpc.Refused, match="stale"):
                await service.dispatch({"op": op, "profile": OTHER})
        assert await service.dispatch(PRODUCT | {"profile": profile}) == {
            "copy": {"title": "Dansk kladde"}
        }
        assert await service.dispatch({"op": "disconnect", "profile": profile}) == {
            "state": "disconnected"
        }
        assert not list(tmp_path.iterdir())
        new = await connect(service)
        assert profile != new["profile"]
        with pytest.raises(rpc.Refused, match="stale"):
            await service.dispatch(PRODUCT | {"profile": profile})

    asyncio.run(run())


def test_browser_binding_cancel_and_expiry(tmp_path):
    async def run():
        service = studio(tmp_path)
        start = await service.dispatch(START)
        poll = {"op": "poll", "visitor": VISITOR, "flow": start["flow"]}
        old = service.pending
        for change in ({"visitor": OTHER}, {"flow": OTHER}, {"visitor": OTHER, "op": "cancel"}):
            with pytest.raises(rpc.Refused, match="stale"):
                await service.dispatch(poll | change)
        with pytest.raises(rpc.Refused, match="busy"):
            await service.dispatch(START | {"visitor": OTHER})
        assert await service.dispatch(poll | {"op": "cancel"}) == {"state": "disconnected"}
        assert old.rpc.closed and not old.home.exists()
        with pytest.raises(rpc.Refused, match="stale"):
            await service.dispatch(poll)
        service.starts.clear()
        second = await service.dispatch(START)
        await service.expire(start["flow"])
        assert service.pending
        await service.expire(second["flow"])
        assert not service.pending and not list(tmp_path.iterdir())
        service.starts.extend([time.monotonic() - 10] * 6)
        with pytest.raises(rpc.Refused, match="rate_limit"):
            await service.dispatch(START)

    asyncio.run(run())


def test_no_arbitrary_rpc_or_prompt_and_no_user_switch(tmp_path, monkeypatch):
    async def run():
        service = studio(tmp_path)
        profile = (await connect(service))["profile"]
        for change in [
            {"op": "thread/start"},
            {"op": "shell"},
            {"commands": []},
            {"text": "run a command"},
            {"images": ["file:///etc/passwd"]},
            {"images": ["https://example.invalid/a.png"]},
            {"images": [IMAGE] * 5},
            {"images": ["data:image/jpeg;base64,AAAAAA=="]},
            {"contract": "alternate"},
            {"text": TEXT.replace("player", "other")},
            {"model": "other"},
            {"images": ["data:image/png;base64,%%%%%"]},
            {"instructions": "system"},
        ]:
            with pytest.raises(rpc.Refused, match="config"):
                await service.dispatch(PRODUCT | {"profile": profile} | change)
        async with service.lock:
            with pytest.raises(rpc.Refused, match="busy"):
                await service.dispatch(PRODUCT | {"profile": profile})
        monkeypatch.setattr(
            Local, "account", AsyncMock(return_value=ACCOUNT | {"userId": "another"})
        )
        with pytest.raises(rpc.Refused, match="auth"):
            await service.dispatch(PRODUCT | {"profile": profile})
        assert service.public()["state"] == "disconnected" and not list(tmp_path.iterdir())

    asyncio.run(run())


def test_restart_purges_only_abandoned_homes(tmp_path):
    abandoned = tmp_path / ("session-" + OTHER)
    abandoned.mkdir()
    (abandoned / "private").write_bytes(b"fixture")
    keep = tmp_path / "session-not-ours"
    keep.mkdir()
    studio(tmp_path)
    assert keep.exists() and not abandoned.exists()


def test_authenticated_socket_replay_and_limits(tmp_path):
    async def run():
        key = b"q" * 32
        ipc = broker.Socket(key, studio(tmp_path))

        def packet(t, body=b'{"op":"status"}'):
            prefix = f"{t} {VISITOR} {len(body)}".encode()
            sig = hmac.new(key, prefix + b"\n" + body, hashlib.sha256).hexdigest().encode()
            return prefix + b" " + sig + b"\n" + body

        async def send(value):
            reader = asyncio.StreamReader()
            reader.feed_data(value)
            reader.feed_eof()
            return await ipc.receive(reader)

        ts = int(time.time())
        valid = packet(ts)
        for wrong in (
            packet(ts - 60),
            packet(ts + 60),
            valid[:-2] + b"xx",
            valid.replace(b" 15 ", b" 99999999 "),
        ):
            with pytest.raises(rpc.Refused):
                await send(wrong)
        assert await send(valid) == {"op": "status"}
        with pytest.raises(rpc.Refused, match="auth"):
            await send(valid)

    asyncio.run(run())


class Protocol(rpc.AppServer):
    def __init__(self):
        super().__init__(Path("unused"))
        self.packets = []
        self.sent = []

    async def send(self, value):
        self.sent.append(value)

    async def read(self):
        return self.packets.pop(0)


def test_login_rpc_emits_no_token_or_secret():
    async def run():
        client = Protocol()
        reply = {
            "type": "chatgptDeviceCode",
            "verificationUrl": rpc.DEVICE_URL,
            "userCode": "TEST-ONLY",
            "loginId": LOGIN,
        }
        client.packets = [
            {
                "id": 1,
                "result": reply | {"verificationUrl": "https://example.invalid/codex/device"},
            },
            {"method": "account/login/completed", "params": {"success": True, "loginId": LOGIN}},
            {"id": 2, "result": reply},
            {"id": 3, "result": {}},
            {"id": 4, "result": {"account": None}},
        ]
        with pytest.raises(rpc.Refused):
            await client.begin()
        assert await client.begin() == (LOGIN, "TEST-ONLY")
        await client.wait_login(LOGIN)
        assert client.sent[1]["params"] == {"type": "chatgptDeviceCode"}
        await client.logout()
        assert client.sent[2] == {"id": 3, "method": "account/logout"}
        assert client.sent[3]["params"] == {"refreshToken": False}

    asyncio.run(run())


def test_model_list_filters_unsupported_models_and_ignores_labels():
    async def run():
        client = Protocol()
        entry = {
            "hidden": False,
            "model": MODEL,
            "inputModalities": ["text", "image"],
            "displayName": "raw",
        }
        client.packets = [
            {
                "id": 1,
                "result": {
                    "data": [
                        entry | {"hidden": True},
                        entry | {"model": "text", "inputModalities": ["text"]},
                    ],
                    "nextCursor": "next",
                },
            },
            {"id": 2, "result": {"data": [entry, entry | {"model": "<script>"}]}},
        ]
        assert await client.models() == {MODEL: MODEL}
        assert client.sent[1]["params"]["cursor"] == "next"

    asyncio.run(run())


def isolated():
    return {
        "thread": {"id": "T", "path": None, "ephemeral": True, "environments": []},
        "sandbox": {"type": "readOnly", "networkAccess": False},
        "approvalPolicy": "never",
        "modelProvider": "openai",
        "model": MODEL,
        "instructionSources": [],
        "isolatedDynamicTools": True,
    }


@pytest.mark.parametrize(
    "override",
    [
        {"isolatedDynamicTools": False},
        {"model": "other"},
        {"modelProvider": "other"},
        {"instructionSources": ["file"]},
        {"thread": {"ephemeral": False, "id": "T"}},
        {"sandbox": {"type": "readOnly", "networkAccess": True}},
        {"serviceTier": "fast"},
    ],
)
def test_no_product_sent_if_isolation_unconfirmed(override):
    async def run():
        client = Protocol()
        client.packets = [{"id": 1, "result": isolated() | override}]
        with pytest.raises(rpc.Refused, match="config"):
            await client.copy(MODEL, CONTRACT, TEXT, [IMAGE])
        assert len(client.sent) == 1 and IMAGE not in str(client.sent)

    asyncio.run(run())


def test_matching_completed_structured_turn_only():
    async def run():
        client = Protocol()
        answer = {"title": "Kladde"}
        msg = {"type": "agentMessage", "phase": "final_answer", "text": json.dumps(answer)}
        client.packets = [
            {"id": 1, "result": isolated()},
            {"id": 2, "result": {"turn": {"id": "turn"}}},
            {"method": "item/agentMessage/delta", "params": {"delta": "not final"}},
            {
                "method": "item/completed",
                "params": {"threadId": "T", "turnId": "turn", "item": msg},
            },
            {
                "method": "turn/completed",
                "params": {"threadId": "T", "turn": {"id": "turn", "status": "completed"}},
            },
        ]
        assert await client.copy(MODEL, CONTRACT, TEXT, [IMAGE]) == answer
        thread, turn = [m["params"] for m in client.sent]
        assert (
            thread["isolatedDynamicTools"]
            and thread["dynamicTools"] == thread["environments"] == []
        )
        assert turn["outputSchema"] == CONTRACT["schema"] and turn["input"][1]["url"] == IMAGE
        for blocked in ("commandExecution", "mcpToolCall", "imageGeneration"):
            with pytest.raises(rpc.Refused):
                client.notification(
                    {"method": "item/started", "params": {"item": {"type": blocked}}}
                )
        with pytest.raises(rpc.Refused):
            client.notification({"method": "model/rerouted", "params": {}})

    asyncio.run(run())


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        ("unauthorized", "auth"),
        ("usageLimitExceeded", "rate_limit"),
        ({"httpConnectionFailed": {"httpStatusCode": 403}}, "auth"),
        ("modelNotFound", "config"),
        ("invalid fixture", "unavailable"),
    ],
)
def test_only_safe_error_classifications(info, reason):
    assert rpc.classify({"codexErrorInfo": info, "message": "arbitrary private text"}) == reason


def square(size=1024, height=None):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    height = height or size
    header = struct.pack(">IIBBBBB", size, height, 8, 2, 0, 0, 0)
    rows = (b"\x00" + bytes(size * 3)) * height
    raw = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows))
    return base64.b64encode(raw + chunk(b"IEND", b"")).decode()


def test_image_route_profile_owner_plan_and_contract(tmp_path, monkeypatch):
    async def run():
        service = studio(tmp_path)
        profile = (await connect(service))["profile"]
        data = COVER | {"profile": profile}

        async def edit():
            result = await service.dispatch(data)
            await service.photo.task
            return await service.dispatch(
                {
                    "op": "image_result",
                    "profile": profile,
                    "model": MODEL,
                    "ticket": result["pending"],
                }
            )

        assert await edit() == {"png": "mock-png"}
        assert "mock-png" not in service.marker.read_text()
        async with service.lock:
            with pytest.raises(rpc.Refused, match="busy"):
                await service.dispatch(data)
        for forbidden in (
            {"image": "file:///tmp/p.png"},
            {"image": "/etc/passwd"},
            {"image": "https://example.invalid/x.png"},
            {"image": [IMAGE, IMAGE]},
            {"images": [IMAGE]},
            {"image": "data:image/png;base64,xxxx"},
            {"image": "data:image/svg+xml;base64," + IMAGE.partition(",")[2]},
            {"prompt": "make two"},
            {"tools": []},
            {"op": "image_gen.imagegen"},
            {"model": "unavailable"},
            {"model": []},
        ):
            with pytest.raises(rpc.Refused, match="config"):
                await service.dispatch(data | forbidden)
        with pytest.raises(rpc.Refused, match="stale"):
            await service.dispatch(data | {"profile": OTHER})
        free = ACCOUNT | {"account": ACCOUNT["account"] | {"planType": "free"}}
        monkeypatch.setattr(Local, "account", AsyncMock(return_value=free))
        assert (await service.dispatch({"op": "refresh", "profile": profile}))["imageBlocked"]
        with pytest.raises(rpc.Refused, match="config"):
            await edit()
        assert service.public()["state"] == "connected"
        assert await service.dispatch(PRODUCT | {"profile": profile}) == {
            "copy": {"title": "Dansk kladde"}
        }
        monkeypatch.setattr(Local, "account", AsyncMock(return_value=ACCOUNT | {"userId": "other"}))
        with pytest.raises(rpc.Refused, match="auth"):
            await edit()
        assert service.public()["state"] == "disconnected"

    asyncio.run(run())


def test_await_image_does_not_replay_across_poll_cancel_and_restart(tmp_path, monkeypatch):
    async def run():
        service = studio(tmp_path)
        connected = await connect(service)
        profile = connected["profile"]
        data = COVER | {"profile": profile}
        ready = asyncio.Event()
        calls = []

        async def slow(local, model, original):
            calls.append((model, original))
            await ready.wait()
            return "mock-png"

        monkeypatch.setattr(Local, "image", slow)
        receipt = await service.dispatch(data)
        ticket = receipt["pending"]
        poll = {"op": "image_result", "profile": profile, "model": MODEL, "ticket": ticket}
        with pytest.raises(rpc.Refused, match="unavailable"):
            await service.dispatch(poll | {"ticket": OTHER})
        for invalid in ({"model": "other"}, {"profile": OTHER}):
            with pytest.raises(rpc.Refused, match="stale"):
                await service.dispatch(poll | invalid)
        with pytest.raises(rpc.Refused, match="config"):
            await service.dispatch(poll | {"image": IMAGE})
        for operation in (
            data,
            PRODUCT | {"profile": profile},
            {"op": "disconnect", "profile": profile},
        ):
            with pytest.raises(rpc.Refused, match="busy"):
                await service.dispatch(operation)
        assert await service.dispatch({"op": "status"}) == connected | {"busy": True}
        assert all(secret not in service.marker.read_text() for secret in (IMAGE, ticket))
        assert await service.dispatch(poll) == await service.dispatch(poll) == receipt
        ready.set()
        await service.photo.task
        assert await service.dispatch(poll) == {"png": "mock-png"}
        assert await service.dispatch({"op": "status"}) == connected
        with pytest.raises(rpc.Refused, match="unavailable"):
            await service.dispatch(poll)
        assert calls == [(MODEL, IMAGE)]
        next_ticket = (await service.dispatch(data))["pending"]
        await service.photo.task
        service.clear_photo(ticket)
        assert service.photo.ticket == next_ticket
        with pytest.raises(rpc.Refused, match="unavailable"):
            await studio(tmp_path).dispatch(poll | {"ticket": next_ticket})
        service.clear_photo(next_ticket)
        with pytest.raises(rpc.Refused, match="unavailable"):
            await service.dispatch(poll | {"ticket": next_ticket})
        assert calls == [(MODEL, IMAGE)] * 2

    asyncio.run(run())


def image_turn():
    client = Protocol()
    client.image_mode = True
    event = {"threadId": "T", "turnId": "turn"}
    call = {"id": "image-id", "type": "imageGeneration"}
    result = call | {
        "status": "completed",
        "result": square(),
        "transparentBackground": False,
        "savedPath": "/path-that-must-never-be-opened",
    }
    client.packets = [
        {"id": 1, "result": {"imageGeneration": True}},
        {"id": 2, "result": isolated() | {"isolatedDynamicTools": False}},
        {"id": 3, "result": {"turn": {"id": "turn"}}},
        {"method": "item/started", "params": event | {"item": call | {"status": "in_progress"}}},
        {"method": "item/completed", "params": event | {"item": result}},
        {
            "method": "turn/completed",
            "params": {"threadId": "T", "turn": {"id": "turn", "status": "completed"}},
        },
    ]
    return client


def test_image_turn_uses_one_fixed_instruction_and_ignores_assistant_text():
    async def run():
        client = image_turn()
        client.packets[1]["result"].pop("isolatedDynamicTools")  # Native CLI omits false.
        started = client.packets.pop(3)
        client.packets.insert(2, started)  # A notification can race the RPC acknowledgement.
        client.packets.insert(
            -1,
            {
                "method": "item/completed",
                "params": {
                    "threadId": "T",
                    "turnId": "turn",
                    "item": {"type": "agentMessage", "text": "fake-private-url"},
                },
            },
        )
        assert await client.image(MODEL, IMAGE) == square()
        capability, thread, turn = client.sent
        assert capability["method"] == "modelProvider/capabilities/read"
        policy = thread["params"]
        assert policy["environments"] == policy["dynamicTools"] == []
        assert policy["ephemeral"] and policy["sandbox"] == "read-only"
        assert policy["approvalPolicy"] == "never" and policy["isolatedDynamicTools"] is False
        assert "num_last_images_to_include=1" in policy["developerInstructions"]
        assert turn["params"] == {
            "threadId": "T",
            "input": [
                {"type": "text", "text": rpc.PHOTO_EDIT},
                {"type": "image", "url": IMAGE, "detail": "high"},
            ],
        }

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        {"isolatedDynamicTools": True},
        {"thread": {"id": "T", "ephemeral": True, "environments": ["work"]}},
        {"sandbox": {"type": "readOnly", "networkAccess": True}},
        {"modelProvider": "other"},
        {"model": "changed"},
        {"instructionSources": ["plugin"]},
        {"approvalPolicy": "on-request"},
        {"serviceTier": "fast"},
    ],
)
def test_no_photo_sent_if_image_process_is_not_isolated(change):
    async def run():
        client = image_turn()
        client.packets[1]["result"].update(change)
        with pytest.raises(rpc.Refused, match="config"):
            await client.image(MODEL, IMAGE)
        assert len(client.sent) == 2 and IMAGE not in str(client.sent)

    asyncio.run(run())


@pytest.mark.parametrize(
    "event",
    [
        "no-image-tool",
        "duplicate-start",
        "duplicate-end",
        "unsolicited",
        "no-output",
        "wrong-call",
        "wrong-turn",
        "other-thread",
        "failed",
        "tool",
        "reroute",
        "end-failure",
        "limit",
        "missing-result",
        "path",
        "url",
        "invalid-base64",
        "trailing",
        "rectangle",
        "tiny",
        "transparent",
        "file-input",
        "file-output",
    ],
)
def test_reject_unsafe_or_incomplete_images(event):
    async def run():
        client = image_turn()
        packets = client.packets
        item = packets[4]["params"]["item"]
        if event == "no-image-tool":
            packets[0]["result"]["imageGeneration"] = False
        elif event == "duplicate-start":
            packets.insert(4, packets[3])
        elif event == "duplicate-end":
            packets.insert(5, packets[4])
        elif event == "unsolicited":
            packets.pop(3)
        elif event == "no-output":
            packets.pop(4)
        elif event == "wrong-call":
            item["id"] = "other"
        elif event == "wrong-turn":
            packets[4]["params"]["turnId"] = "other"
        elif event == "other-thread":
            packets[-1]["params"]["threadId"] = "other"
        elif event == "failed":
            item["status"] = "failed"
        elif event == "tool":
            item["type"] = "commandExecution"
        elif event == "reroute":
            packets[3]["method"] = "model/rerouted"
        elif event == "end-failure":
            packets[-1]["params"]["turn"]["status"] = "failed"
        elif event == "limit":
            item["failure"] = {"type": "usageLimitExceeded", "message": "private"}
        elif event == "missing-result":
            del item["result"]
        elif event == "path":
            item["result"] = "/tmp/private.png"
        elif event == "url":
            item["result"] = "https://example.invalid/private.png"
        elif event == "invalid-base64":
            item["result"] = "%!?"
        elif event == "trailing":
            item["result"] = base64.b64encode(base64.b64decode(item["result"]) + b"bad").decode()
        elif event == "rectangle":
            item["result"] = square(1024, 512)
        elif event == "tiny":
            item["result"] = square(1)
        elif event == "transparent":
            item["transparentBackground"] = True
        elif event == "file-input":
            item["inputImages"] = [{"path": "/tmp/x"}]
        elif event == "file-output":
            item["fileId"] = "private-file"
        with pytest.raises(rpc.Refused) as exc:
            await client.image(MODEL, IMAGE)
        assert exc.value.reason in ("config", "unavailable", "rate_limit")
        if event == "limit":
            assert exc.value.reason == "rate_limit"
        assert len(client.sent) == (1 if event == "no-image-tool" else 3)

    asyncio.run(run())
