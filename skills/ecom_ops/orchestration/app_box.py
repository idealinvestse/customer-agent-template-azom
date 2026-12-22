"""Private HTTP on container loopback. Only bounded messages cross Docker stdio."""

from __future__ import annotations

import base64
import json
import math
import os
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from importlib import resources
from urllib.parse import unquote

from . import code_files, command_box

_NAME = re.compile(r"azom-app-[0-9a-f]{32}")
_TYPES = frozenset(
    "text/html text/plain text/css text/javascript application/javascript application/json "
    "image/png image/jpeg image/webp image/gif image/svg+xml image/x-icon font/woff font/woff2".split()
)
_POST = {"application/json", "application/x-www-form-urlencoded", "text/plain"}
_FRAME = 2 * 1024 * 1024

# These scripts are fixed Docker entrypoints. Neither application sources nor request
# paths are interpolated into them. Only the server (not the broker) imports user code.
_SERVER = (
    resources.files(__package__).joinpath("app_runtime.py").read_text(encoding="utf-8")
    + "\nhttpd = listener()\n"
    + command_box._FILTER
    + "\nrun_server(httpd, sys.argv[1], int(sys.argv[2]))\n"
)


def valid_entry(entry) -> bool:
    return isinstance(entry, str) and entry.endswith((".py", ".js", ".mjs", ".cjs"))


_BROKER = """
import base64,ctypes,http.client,json,os,resource,signal,subprocess,sys
# Docker removes the container even if the worker vanishes without closing stdin.
signal.signal(signal.SIGALRM,lambda *_:os._exit(124))
signal.alarm(75)
if ctypes.CDLL(None).prctl(4,0,0,0,0): # PR_SET_DUMPABLE, deny child access to broker FDs
    sys.exit(125)
os.umask(0o077)
for kind,limit in [(resource.RLIMIT_NOFILE,128),(resource.RLIMIT_FSIZE,16777216)]:
    resource.setrlimit(kind,(limit,limit))
def send(obj):
    print(json.dumps(obj,separators=(",",":")),flush=True)
files,entry,seconds=json.loads(sys.stdin.buffer.readline(2097152))
signal.alarm(seconds)
# V8 reserves a large, sparse virtual address range. Physical RAM for
# the whole container remains capped at 384 MiB for either runtime.
address_limit=536870912 if entry.endswith(".py") else 1073741824
resource.setrlimit(resource.RLIMIT_AS,(address_limit,address_limit))
for name,data in files.items():
    os.makedirs(os.path.dirname(name) or ".",exist_ok=True)
    with open(name,"xb") as f:
        f.write(base64.b64decode(data,validate=True))
del files
reader,writer=os.pipe()
env={"PATH":"/usr/local/bin:/usr/bin:/bin","HOME":"/tmp","LANG":"C.UTF-8","AZOM_USE_MOCK":"1"}
child=subprocess.Popen([sys.executable,"-I","-B","-c",sys.argv[1],entry,str(writer)],
    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
    env=env,pass_fds=(writer,))
os.close(writer)
try:
    port=int(os.read(reader,8))
    os.close(reader)
    send(["ready"])
    while raw:=sys.stdin.buffer.readline(131072):
        if child.poll() is not None:
            break
        method,target,body,mime=json.loads(raw)
        conn=http.client.HTTPConnection("127.0.0.1",port,timeout=4)
        try:
            headers={"Host":"agent.invalid","Connection":"close"}
            if mime:
                headers["Content-Type"]=mime
            conn.request(method,target,base64.b64decode(body,validate=True),headers)
            response=conn.getresponse()
            if response.getheader("Content-Encoding","identity").lower()!="identity":
                raise ValueError()
            mime=response.getheader("Content-Type","text/plain").split(";",1)[0].strip().lower()
            body=response.read(1048577)
            if len(body)>1048576 or len(mime)>64:
                raise ValueError()
            send([response.status,mime,base64.b64encode(body).decode("ascii")])
        finally:
            conn.close()
finally:
    child.kill()
    child.wait(timeout=1)
"""


class AppError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def new_name() -> str:
    return "azom-app-" + secrets.token_hex(16)


def _cli(home, socket):
    return [
        command_box._tool("docker"),
        "--config",
        home,
        "--host",
        command_box._docker_host(socket),
    ]


def _call(args, home, deadline):
    return command_box._capture(args, b"", home, deadline, lambda: None)


def cleanup(name: str, *, socket: str | None = None) -> bool:
    """Emergency cleanup from the browser supervisor after cancellation or a hard timeout."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="azom-clean-") as home:
            cli = _cli(home, socket)
            deadline = time.monotonic() + 5
            query = [
                *cli,
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                "label=azom.app=" + name,
                "--filter",
                "name=^/" + name + "$",
            ]
            status, ident = _call(query, home, deadline)
            if status or not ident.strip():
                return status == 0
            if not re.fullmatch(rb"[0-9a-f]{64}", ident.strip()):
                return False
            status, _ = _call(
                [*cli, "rm", "--force", "--volumes", ident.strip().decode("ascii")], home, deadline
            )
            if status:
                # Automatic --rm can win the race with forced removal.
                status, ident = _call(query, home, deadline)
                return status == 0 and not ident.strip()
            return True
    except (OSError, subprocess.SubprocessError, command_box._Failure):
        return False


def _request(method, target, body, content_type):
    if (
        method not in ("GET", "POST", "HEAD")
        or not isinstance(target, str)
        or not 1 <= len(target) <= 2048
        or not target.startswith("/")
        or not target.isascii()
        or not target.isprintable()
        or " " in target
        or "#" in target
        or re.search(r"%(?![a-fA-F0-9]{2})", target)
        or not isinstance(body, bytes)
        or len(body) > 65536
        or not isinstance(content_type, str)
        or len(content_type) > 96
        or not content_type.isprintable()
        or not content_type.isascii()
    ):
        raise AppError("invalid_app")
    decoded = unquote(target)
    path = decoded.partition("?")[0]
    if (
        not decoded.isprintable()
        or "\\" in decoded
        or "//" in path
        or any(part in (".", "..") for part in path.split("/"))
    ):
        raise AppError("invalid_app")
    mime = content_type.partition(";")[0].strip().lower()
    if method == "POST":
        if mime not in _POST:
            raise AppError("invalid_app")
    else:
        if body:
            raise AppError("invalid_app")
        mime = ""
    return [method, target, base64.b64encode(body).decode("ascii"), mime]


def _response(value):
    if not isinstance(value, list) or len(value) != 3:
        raise AppError("app_failed")
    status, mime, raw = value
    if (
        type(status) is not int
        or not (200 <= status < 300 or 400 <= status < 600)
        or not isinstance(mime, str)
        or mime not in _TYPES
        or not isinstance(raw, str)
    ):
        raise AppError("app_failed")
    try:
        body = base64.b64decode(raw, validate=True)
    except ValueError:
        raise AppError("app_failed") from None
    if len(body) > 1024 * 1024:
        raise AppError("app_failed")
    return status, mime, body


class _App:
    """Single request in flight. Permanently invalidate the channel on protocol failure."""

    def __init__(self, proc, deadline):
        self.proc = proc
        self.deadline = deadline
        self.remaining = 16 * 1024 * 1024
        self.requests = 0
        self.closed = False
        self.lock = threading.Lock()

    def _exchange(self, data, timeout):
        replies = queue.Queue(maxsize=1)

        def io():
            try:
                self.proc.stdin.write(
                    json.dumps(data, separators=(",", ":")).encode("ascii") + b"\n"
                )
                self.proc.stdin.flush()
                line = self.proc.stdout.readline(_FRAME)
                if line.endswith(b"\n"):
                    replies.put(json.loads(line))
                    return
            except (OSError, ValueError, RecursionError):
                pass
            replies.put(None)

        with self.lock:
            if self.closed:
                raise AppError("app_failed")
            self.closed = True
            remaining = min(timeout, self.deadline - time.monotonic())
            if remaining <= 0:
                raise AppError("timeout")
            threading.Thread(target=io, daemon=True).start()
            try:
                value = replies.get(timeout=remaining)
            except queue.Empty:
                raise AppError("timeout") from None
            if value is None:
                raise AppError("app_failed")
            self.closed = False
            return value

    def request(self, method, target, body=b"", content_type=""):
        if self.requests >= 256:
            raise AppError("app_failed")
        self.requests += 1
        frame = _request(method, target, body, content_type)
        try:
            response = _response(self._exchange(frame, 5))
            self.remaining -= len(response[2])
            if self.remaining < 0:
                raise AppError("app_failed")
            return response
        except AppError:
            self.closed = True
            raise


def _start(image, name, home, socket, deadline):
    try:
        cli = _cli(home, socket)
        status, volumes = _call(
            [*cli, "image", "inspect", "--format={{json .Config.Volumes}}", image], home, deadline
        )
        if status or volumes.strip() not in (b"{}", b"null"):
            raise AppError("unavailable")
        cmd = [
            *cli,
            "run",
            "--rm",
            "--pull=never",
            "--interactive",
            "--name",
            name,
            "--label",
            "azom.app=" + name,
            *command_box._DOCKER_OPTIONS,
            image,
            "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "python3",
            "-I",
            "-S",
            "-c",
            _BROKER,
            _SERVER,
        ]
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=home, TEMP=home, TMP=home, LANG="C.UTF-8", PATH=os.defpath)
        return subprocess.Popen(
            cmd,
            cwd=home,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError, command_box._Failure):
        raise AppError("unavailable") from None


@contextmanager
def serve(files, entry, *, image, socket=None, timeout_s=45, name=None):
    """Run a verified selection in a fresh container. No host paths or host ports."""
    name = new_name() if name is None else name
    if (
        not isinstance(name, str)
        or not _NAME.fullmatch(name)
        or not isinstance(image, str)
        or not command_box._IMAGE.fullmatch(image)
    ):
        raise AppError("unavailable")
    if type(timeout_s) not in (float, int) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise AppError("timeout")
    if not isinstance(files, dict) or not valid_entry(entry) or not files.get(entry):
        raise AppError("invalid_app")
    files = dict(files)
    try:
        code_files.digest(files)
    except ValueError:
        raise AppError("invalid_app") from None
    deadline = time.monotonic() + min(timeout_s, 60)
    payload = {path: base64.b64encode(content).decode("ascii") for path, content in files.items()}
    with tempfile.TemporaryDirectory(prefix="azom-app-") as home:
        proc = _start(image, name, home, socket, deadline)
        app = _App(proc, deadline)
        try:
            if app._exchange([payload, entry, math.ceil(min(timeout_s, 60)) + 1], 12) != ["ready"]:
                raise AppError("app_failed")
            yield app
        finally:
            app.closed = True
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2)
            finally:
                removed = cleanup(name, socket=socket)
                proc.stdin.close()
                proc.stdout.close()
            if not removed:
                raise AppError("cleanup_failed")
