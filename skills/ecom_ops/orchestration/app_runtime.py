"""Trusted web adapters supplied as source to the isolated Docker child.

The parent pre-binds one loopback listener. Only after removing socket creation
and cross-process capabilities does it call run_server and load the selected
files. This module has no project imports, environment lookup or host I/O.
"""

import importlib.util
import inspect
import os
import sys
from urllib.parse import unquote
from wsgiref.simple_server import WSGIRequestHandler, make_server


class _Request(WSGIRequestHandler):
    def get_environ(self):
        env = super().get_environ()
        env["azom.raw_path"] = self.path.partition("?")[0].encode("ascii")
        env["wsgi.url_scheme"] = "https"
        return env


def listener():
    return make_server("127.0.0.1", 0, None, handler_class=_Request)


def _scope(env, state):
    raw = env["azom.raw_path"]
    headers = [(b"host", b"agent.invalid")]
    for name in ("CONTENT_TYPE", "CONTENT_LENGTH"):
        if env.get(name):
            headers.append((name.lower().replace("_", "-").encode(), env[name].encode("ascii")))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": env["SERVER_PROTOCOL"].split("/")[-1],
        "method": env["REQUEST_METHOD"],
        "scheme": "https",
        "path": unquote(raw.decode("ascii")),
        "raw_path": raw,
        "query_string": env["QUERY_STRING"].encode("ascii"),
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 0),
        "server": ("agent.invalid", 443),
        "state": state.copy(),
    }


async def _http(application, scope, data):
    import asyncio

    sent, done = False, asyncio.Event()
    start, body = None, bytearray()

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": data, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal start
        if message["type"] == "http.response.start" and start is None:
            code = message["status"]
            if type(code) is not int or not 200 <= code <= 599 or message.get("trailers"):
                raise ValueError
            # The broker only needs the media type. Reject encoded responses.
            mime = None
            for key, value in message.get("headers", []):
                if key.lower() == b"content-type":
                    if mime is not None or len(value) > 256 or not value.isascii():
                        raise ValueError
                    mime = value.decode("ascii")
                    if not mime.isprintable():
                        raise ValueError
                if key.lower() == b"content-encoding" and value.lower() != b"identity":
                    raise ValueError
            start = (f"{code} Response", [("Content-Type", mime or "text/plain")])
        elif message["type"] == "http.response.body" and start and not done.is_set():
            chunk = message.get("body", b"")
            if not isinstance(chunk, bytes) or len(body) + len(chunk) > 1048576:
                raise ValueError
            body.extend(chunk)
            if not message.get("more_body"):
                done.set()
        else:
            raise ValueError

    await application(scope, receive, send)
    if not start or not done.is_set():
        raise ValueError
    return start, bytes(body)


async def _startup(application, state):
    """Offer optional ASGI lifespan startup, retaining state within this viewport."""
    import asyncio

    ready = asyncio.get_running_loop().create_future()
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "lifespan.startup"}
        # The disposable application lives until its container is removed.
        await asyncio.Future()

    async def send(message):
        if not ready.done():
            ready.set_result(message["type"] == "lifespan.startup.complete")

    async def lifespan():
        try:
            await application(
                {
                    "type": "lifespan",
                    "asgi": {"version": "3.0", "spec_version": "2.0"},
                    "state": state,
                },
                receive,
                send,
            )
        except Exception:
            # ASGI applications without lifespan support may reject this scope.
            if ready.done():
                raise
        finally:
            if not ready.done():
                ready.set_result(False if received else None)

    task = asyncio.create_task(lifespan())
    supported = await ready
    if supported is False:
        raise ValueError
    if supported is None:
        state.clear()
        return None
    return task


def _asgi(application):
    import asyncio

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    state = {}
    lifespan = loop.run_until_complete(_startup(application, state))

    def handle(env, respond):
        if lifespan and lifespan.done():
            lifespan.result()
        size = int(env.get("CONTENT_LENGTH") or "0")
        if not 0 <= size <= 65536:
            raise ValueError
        data = env["wsgi.input"].read(size)
        start, body = loop.run_until_complete(_http(application, _scope(env, state), data))
        respond(*start)
        return [b"" if env["REQUEST_METHOD"] == "HEAD" else body]

    return handle


_NODE = r"""
const fs = require("node:fs");
const http = require("node:http");
const { pathToFileURL } = require("node:url");
const [path, fd, ready, port] = process.argv.slice(1);

function adaptFetch(handler) {
  return async (req, res) => {
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
      size += chunk.length;
      if (size > 65536) throw Error();
      chunks.push(chunk);
    }
    const init = {method: req.method, headers: req.headers};
    if (req.method === "POST") init.body = Buffer.concat(chunks);
    const response = await handler(new Request("https://agent.invalid" + req.url, init));
    if (!(response instanceof Response)) throw Error();
    const encoding = response.headers.get("content-encoding");
    if (encoding && encoding.toLowerCase() !== "identity") throw Error();
    res.writeHead(response.status, {"content-type": response.headers.get("content-type") || "text/plain"});
    if (response.body) {
      let total = 0;
      for await (const chunk of response.body) {
        total += chunk.byteLength;
        if (total > 1048576) throw Error();
        res.write(chunk);
      }
    }
    res.end();
  };
}

(async () => {
  const mod = await import(pathToFileURL(path).href);
  const target = mod.default ?? mod;
  const handler = typeof target.fetch === "function" ? adaptFetch(target.fetch.bind(target))
    : typeof mod.fetch === "function" ? adaptFetch(mod.fetch)
    : typeof target === "function" ? target : target.handler;
  if (typeof handler !== "function") throw Error();
  const server = http.createServer((req, res) => {
    Promise.resolve().then(() => handler(req, res)).catch(() => res.destroy());
  });
  server.listen({fd: Number(fd)}, () => {
    fs.writeSync(Number(ready), port);
    fs.closeSync(Number(ready));
  });
})().catch(() => process.exit(1));
"""


def run_server(httpd, entry, ready):
    path = os.path.abspath(entry)
    if entry.endswith((".js", ".cjs", ".mjs")):
        listener_fd = httpd.fileno()
        for fd in (listener_fd, ready):
            os.set_inheritable(fd, True)
        os.execvp(
            "node",
            [
                "node",
                "--no-addons",
                "--jitless",
                "--max-old-space-size=96",
                "-e",
                _NODE,
                path,
                str(listener_fd),
                str(ready),
                str(httpd.server_port),
            ],
        )
    sys.path[:0] = [os.path.dirname(path), "/work"]
    spec = importlib.util.spec_from_file_location("azom_application", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    app = getattr(module, "application", getattr(module, "app", None))
    if not callable(app):
        sys.exit(1)
    if inspect.iscoroutinefunction(app) or inspect.iscoroutinefunction(app.__call__):
        app = _asgi(app)
    httpd.set_app(app)
    os.write(ready, str(httpd.server_port).encode("ascii"))
    os.close(ready)
    httpd.serve_forever()
