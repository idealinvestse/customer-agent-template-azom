"""Run selected web modules offline, without importing untrusted code on the host."""

from __future__ import annotations

import asyncio
import os

import pytest

from ecom_ops.orchestration import MissionError, app_box, app_runtime, browser_check, coding
from test_agent_app_box import docker as docker
from test_agent_app_box import needs_docker
from test_agent_browser_check import needs_browser
from test_agent_command_box import _TEST_DOCKER_IMAGE, _TEST_DOCKER_SOCKET

needs_node = pytest.mark.skipif(
    os.environ.get("AZOM_TEST_AGENT_NODE") != "1",
    reason="opt in with AZOM_TEST_AGENT_NODE=1 and a pinned image with Node",
)

_PAGE = b"""<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
<h1>Reservations</h1><button id="book">Reserve</button><output id="result">0</output>
<script>
document.querySelector("#book").onclick = async () => {
    const data = await fetch('/book?slot=morning', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({count:2})
    });
    document.querySelector("#result").textContent = (await data.json()).reserved;
};
</script>"""

_ASGI = b"""import asyncio, json, pathlib, socket

async def app(scope, receive, send):
    if scope['type'] == 'lifespan':
        assert (await receive())['type'] == 'lifespan.startup'
        scope['state']['factor'] = 3
        await send({'type': 'lifespan.startup.complete'})
        await receive()
        return
    assert scope['type'] == 'http' and scope['scheme'] == 'https'
    assert scope['server'] == ('agent.invalid', 443)
    await asyncio.sleep(.01)
    try:
        socket.socket()
    except PermissionError:
        pass
    else:
        raise AssertionError
    req = await receive()
    if scope['path'] == '/':
        body = pathlib.Path('page.html').read_bytes()
        mime = b'text/html'
    else:
        assert scope['raw_path'] == b'/book' and scope['method'] == 'POST'
        assert scope['query_string'] == b'slot=morning'
        assert dict(scope['headers'])[b'content-type'] == b'application/json'
        count = json.loads(req['body'])['count']
        body = json.dumps({'reserved':count*scope['state']['factor']}).encode()
        mime = b'application/json'
    await send({'type':'http.response.start', 'status':200, 'headers':[(b'content-type', mime)]})
    await send({'type':'http.response.body', 'body':body[:3], 'more_body':True})
    await send({'type':'http.response.body', 'body':body[3:]})
    assert (await receive())['type'] == 'http.disconnect'
"""

_FETCH = b"""import fs from 'node:fs';
import net from 'node:net';

export async function fetch(request) {
    if (request.url === 'https://agent.invalid/') {
        const denied = await new Promise(resolve => {
            const server = net.createServer();
            server.on('error', err => resolve(err.code === 'EPERM'));
            server.listen(0, '127.0.0.1', () => { server.close(); resolve(false); });
        });
        if (!denied) throw Error();
        return new Response(fs.readFileSync('page.html'), {headers: {'content-type':'text/html'}});
    }
    if (request.url !== 'https://agent.invalid/book?slot=morning' || request.method !== 'POST') {
        throw Error();
    }
    const {count} = await request.json();
    return Response.json({reserved: count * 3});
}
"""

_HTTP = b"""const fs = require('node:fs');
let n = 0;
module.exports = async function handler(req, res) {
    if (req.url === '/') {
        res.setHeader('content-type','text/html');
        return res.end(fs.readFileSync('page.html'));
    }
    if (req.url !== '/book?slot=morning' || req.method !== 'POST') throw Error();
    let raw = '';
    for await (const chunk of req) raw += chunk;
    n += JSON.parse(raw).count;
    res.setHeader('content-type', 'application/json');
    res.end(JSON.stringify({reserved: n * 3}));
};
"""


@pytest.mark.parametrize("name", ["server.py", "server.js", "server.mjs", "server.cjs"])
def test_scoped_entry_must_also_be_selected(name):
    plan = coding._plan([], [name], [], "/", False, False, [], name)
    assert plan["app"] == name
    with pytest.raises(MissionError):
        coding._plan([], ["page.html"], [], "/", False, False, [], name)


@pytest.mark.parametrize("name", ["server.ts", "server.pyc", "a.sh", "cmd.py\n", 1, None])
def test_unsupported_entry(name):
    assert not app_box.valid_entry(name)


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"type": "http.response.body", "body": b"data"}],
        [{"type": "http.response.start", "status": 200}],
        [{"type": "http.response.start", "status": "200 OK"}],
        [
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-encoding", b"gzip")],
            }
        ],
        [{"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"a\nb")]}],
        [
            {"type": "http.response.start", "status": 200},
            {"type": "http.response.body", "body": b"a" * 1048577},
        ],
        [
            {"type": "http.response.start", "status": 200},
            {"type": "http.response.body"},
            {"type": "http.response.body"},
        ],
    ],
    ids=["empty", "no-start", "no-body", "bad-status", "encoded", "bad-type", "size", "extra-body"],
)
def test_invalid_asgi_response_never_reaches_broker(messages):
    async def broken(scope, receive, send):
        for message in messages:
            await send(message)

    with pytest.raises(ValueError):
        asyncio.run(app_runtime._http(broken, {}, b""))


def test_optional_lifespan_cannot_silently_hide_rejected_startup():
    async def unsupported(scope, receive, send):
        raise NotImplementedError

    async def failed(scope, receive, send):
        await receive()
        await send({"type": "lifespan.startup.failed"})

    async def interrupted(scope, receive, send):
        await receive()
        raise RuntimeError

    assert asyncio.run(app_runtime._startup(unsupported, {})) is None
    for target in [failed, interrupted]:
        with pytest.raises(ValueError):
            asyncio.run(app_runtime._startup(target, {}))


@needs_docker
@needs_browser
@pytest.mark.parametrize(
    ("entry", "source"),
    [
        ("server.py", _ASGI),
        pytest.param("server.mjs", _FETCH, marks=needs_node),
        pytest.param("server.cjs", _HTTP, marks=needs_node),
    ],
    ids=["asgi", "node-fetch", "node-http"],
)
def test_chrome_drives_an_isolated_web_module_per_viewport(docker, entry, source):  # noqa: F811
    result = browser_check.verify(
        {entry: source, "page.html": _PAGE},
        "/",
        timeout_s=60,
        check=lambda: None,
        steps=[
            "click #book",
            "response POST /book?slot=morning",
            "json reserved 6",
            "text #result 6",
        ],
        app=entry,
        record_steps=True,
    )
    assert result["ok"], result["code"]
    assert len(result["views"]) == 2
    for view in result["views"]:
        assert view["app_requests"] >= 2 and view["app_errors"] == 0
        assert view["responses"] == 1 and view["png"].startswith(b"\x89PNG")
        assert view["frames"]


@needs_docker
@needs_node
def test_node_cannot_relay_a_redirect_or_encoded_body(docker):  # noqa: F811
    for code in (
        b"exports.fetch=()=>Response.redirect('https://agent.invalid/other')",
        b"exports.fetch=()=>new Response('data',{headers:{'content-encoding':'gzip'}})",
    ):
        with app_box.serve(
            {"server.js": code}, "server.js", image=_TEST_DOCKER_IMAGE, socket=_TEST_DOCKER_SOCKET
        ) as server:
            with pytest.raises(app_box.AppError):
                server.request("GET", "/")
            assert server.closed


def test_response_query_requires_literal_non_private_unambiguous_filters():
    def valid(target):
        return browser_check.valid_steps(["click #load", "response GET " + target], dynamic=True)

    assert valid("/api/list?sort=price&limit=5")
    for query in (
        "",
        "user=person@example.org",
        "n=12345678",
        "k=1&K=2",
        "k=%2f",
        "api_key=a",
        "auth=abc",
        "sid=",
    ):
        assert not valid("/api/list?" + query)
    assert not browser_check.valid_steps(["follow #load /api/list?sort=price"], dynamic=True)
    assert not browser_check.valid_steps(["location /api/list?limit=5"], dynamic=True)


@needs_docker
@needs_browser
@pytest.mark.parametrize("target", ["/book?slot=morning", "/book?slot=evening"])
def test_keyboard_activation_waits_for_exact_app_reply(docker, target):  # noqa: F811
    result = browser_check.verify(
        {"server.py": _ASGI, "page.html": _PAGE},
        "/",
        timeout_s=60,
        check=lambda: None,
        steps=[
            'press button="Reserve" Enter',
            "response POST " + target,
            "json reserved 6",
            "text #result 6",
        ],
        app="server.py",
    )
    success = target.endswith("morning")
    assert result["ok"] is success and len(result["views"]) == 2, result["code"]
    assert all(v["failed_step"] == (0 if success else 2) for v in result["views"])
    assert all(v["responses"] == int(success) for v in result["views"])
