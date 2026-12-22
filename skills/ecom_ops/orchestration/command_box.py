"""Run a command on a disposable snapshot, never in the worker's checkout.

The two host operations parse source on stdin with fixed programs. Everything
else requires an explicit process-configured sandbox. Command arguments, file
contents and raw program output stay off the host command line and out of logs.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

_Check = Callable[[], None]
_LIMIT = 128 * 1024
_IMAGE = re.compile(r"(?:[a-z0-9][a-z0-9._:/-]{0,192}@)?sha256:[0-9a-f]{64}")
_PROGRAM = re.compile(r"(?:\./|/)?[a-zA-Z0-9_][a-zA-Z0-9_.+-]*(?:/[a-zA-Z0-9_][a-zA-Z0-9_.+-]*)*")
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+ @()-]{0,119}")
_PRIVATE = {"auth.json", "credentials.json", "id_rsa", "id_ed25519", "keys", "ssh", "gnupg"}

# Untrusted text is data, never interpolated into this program. Compile unicode
# rather than bytes so a coding cookie cannot select an arbitrary codec.
_SYNTAX = """
import json,sys
if sys.platform == 'linux':
    import resource
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,)*2)
for i,src in enumerate(json.load(sys.stdin.buffer),1):
    try:
        compile(src.lstrip('\\ufeff'), '<input>', 'exec', dont_inherit=True)
    except SyntaxError as exc:
        print(type(exc).__name__,i,exc.lineno or 0)
        sys.exit(1)
"""

# This program runs only *inside* the sandbox. Its own deadline also applies
# when the host worker is interrupted. PID namespace teardown kills descendants.
_BOOTSTRAP = """
import json,os,resource,subprocess,sys
files,argv,seconds=json.loads(sys.stdin.buffer.readline())
for kind,limit in [
    (resource.RLIMIT_CORE,0),
    (resource.RLIMIT_NOFILE,128),
    (resource.RLIMIT_FSIZE,16*1024*1024),
    (resource.RLIMIT_NPROC,64),
    (resource.RLIMIT_AS,512*1024*1024),
    (resource.RLIMIT_CPU,seconds+1),
]:
    resource.setrlimit(kind,(limit,limit))
os.umask(0o077)
os.chdir('/work')
for name,source in files.items():
    os.makedirs(os.path.dirname(name) or '.',exist_ok=True)
    with open(name,'xb') as f:
        f.write(source.encode('utf-8'))
env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/tmp','LANG':'C.UTF-8',
     'AZOM_USE_MOCK':'1','PYTHONDONTWRITEBYTECODE':'1','CI':'true'}
os.write(1,b'azom-start\\n')
child=subprocess.Popen(argv,stdin=subprocess.DEVNULL,env=env)
try:
    result=child.wait(timeout=seconds)
except subprocess.TimeoutExpired:
    child.kill()
    sys.exit(124)
sys.exit(result if result>=0 else 128-result)
"""


# A network namespace alone does not filter VM sockets. Block socket creation,
# io_uring and cross-process kernel interfaces before opening the snapshot.
# This runs inside either container, before the untrusted process.
_FILTER = """
import ctypes,errno,sys
lib=ctypes.CDLL('libseccomp.so.2')
lib.seccomp_init.restype=ctypes.c_void_p
ctx=ctypes.c_void_p(lib.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
if not ctx:
    sys.exit(125)
for name in 'socket io_uring_setup ptrace process_vm_readv process_vm_writev keyctl add_key request_key bpf perf_event_open userfaultfd'.split():
    nr=lib.seccomp_syscall_resolve_name(name.encode())
    if nr<0 or lib.seccomp_rule_add(ctx,0x50000|errno.EPERM,nr,0):
        sys.exit(125)
if lib.seccomp_load(ctx):
    sys.exit(125)
lib.seccomp_release(ctx)
"""


class _Failure(Exception):
    pass


def validate(argv: list[str]) -> list[str]:
    """Accept an argv vector, never a command string or host execution options."""
    if (
        type(argv) is not list
        or not 1 <= len(argv) <= 64
        or any(type(arg) is not str or len(arg) > 2048 or not arg.isprintable() for arg in argv)
        or len(argv[0]) > 160
        or not _PROGRAM.fullmatch(argv[0])
        or sum(len(a.encode()) for a in argv) > 4096
    ):
        raise ValueError("invalid_command")
    return list(argv)


def _snapshot(files):
    if type(files) is not dict or len(files) > 32:
        raise _Failure("invalid_files")
    result = {}
    size = 0
    for name, data in files.items():
        if type(name) is not str or len(name) > 240 or type(data) is not bytes:
            raise _Failure("invalid_files")
        if any(
            not _FILE.fullmatch(part)
            or part.lower().endswith((" ", ".", ".env", ".pem", ".key"))
            or part.lower() in _PRIVATE
            for part in name.split("/")
        ):
            raise _Failure("invalid_files")
        size += len(data)
        if size > 1024 * 1024 or b"\0" in data:
            raise _Failure("invalid_files")
        try:
            result[name] = data.decode("utf-8")
        except UnicodeDecodeError:
            raise _Failure("invalid_files") from None
    seen = {name.lower() for name in result}
    if len(seen) != len(result) or any(
        other.startswith(path + "/") for path in seen for other in seen
    ):
        raise _Failure("invalid_files")
    return result


def _check(check, deadline):
    if check() is False:
        raise _Failure("cancelled")
    if time.monotonic() >= deadline:
        raise _Failure("timeout")


def _tool(name):
    # Never use the Windows implicit current-directory search or PATHEXT.
    cwd = Path.cwd().resolve()
    for directory in os.get_exec_path():
        if not os.path.isabs(directory):
            continue
        path = Path(directory) / (name + (".exe" if os.name == "nt" else ""))
        if path.is_file() and os.access(path, os.X_OK):
            resolved = path.resolve(strict=True)
            if cwd.parent == cwd or cwd not in resolved.parents:
                return str(resolved)
    raise _Failure("unavailable")


def _capture(args, data, cwd, deadline, check):
    """Bound *both* pipes while monitoring cancellation, even on a silent child."""
    _check(check, deadline)
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(LANG="C.UTF-8", HOME=cwd, TEMP=cwd, TMP=cwd, PATH=os.defpath)
    try:
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise _Failure("unavailable") from None
    output = []

    def feed():
        try:
            with proc.stdin:
                proc.stdin.write(data)
        except OSError:
            pass

    def collect():
        try:
            with proc.stdout:
                output.append(proc.stdout.read(_LIMIT + 1))
        except OSError:
            pass

    writer = threading.Thread(target=feed, daemon=True)
    reader = threading.Thread(target=collect, daemon=True)
    try:
        reader.start()
        writer.start()
        while True:
            _check(check, deadline)
            if output and len(output[0]) > _LIMIT:
                raise _Failure("output_limit")
            try:
                status = proc.wait(timeout=max(0, min(0.1, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        reader.join(timeout=1)
        writer.join(timeout=1)
    if not output:
        raise _Failure("unavailable")
    if len(output[0]) > _LIMIT:
        raise _Failure("output_limit")
    return status, output[0]


def _diagnostic(data):
    # Build diagnostics from an allowlist, not a blacklist of known secrets.
    # A hostile program can put arbitrary data in traces, filenames and stdout.
    text = re.sub(r"\x1b\[[0-9;]*m", "", data.decode("utf-8", "replace"))
    patterns = (
        r"\b(?:SyntaxError|IndentationError|TabError) [0-9]{1,2} [0-9]{1,7}\b",
        r"\[stdin\]:[0-9]{1,7}",
        r"\b(?:AssertionError|SyntaxError|IndentationError|TabError|TypeError|ValueError|ReferenceError|ModuleNotFoundError|ImportError|KeyError|NameError|RuntimeError|FileNotFoundError|PermissionError)\b",
        r"\bline [0-9]{1,7}\b",
        r"\b[0-9]{1,6} (?:passed|failed|skipped|errors?|warnings?)\b",
        r"\bRan [0-9]{1,6} tests?\b",
    )
    matches = []
    for pattern in patterns:
        for item in re.finditer(pattern, text):
            if item[0] not in matches:
                matches.append(item[0])
            if len(matches) >= 12:
                return ", ".join(matches)
    return ", ".join(matches)


def _bubblewrap(exe):
    path = Path(exe)
    if (
        sys.platform != "linux"
        or os.geteuid() == 0
        or not path.is_absolute()
        or path.name != "bwrap"
        or path.is_symlink()
        or not os.access(path, os.X_OK)
    ):
        raise _Failure("unavailable")
    for item in (path, *path.parents):
        st = item.stat()
        if (
            item.is_symlink()
            or item.name == ".."
            or st.st_uid not in (0, os.geteuid())
            or (
                st.st_mode & 0o022
                and not (stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISVTX and st.st_uid == 0)
            )
        ):
            raise _Failure("unavailable")
    if not path.is_file() or path.stat().st_mode & (stat.S_ISUID | stat.S_ISGID):
        raise _Failure("unavailable")
    return [
        exe,
        *(
            "--unshare-all --unshare-user --disable-userns --assert-userns-disabled "
            "--new-session --die-with-parent --cap-drop ALL --uid 65534 --gid 65534 "
            "--hostname azom-check --clearenv --setenv PATH /usr/bin --setenv HOME /tmp "
            "--setenv LANG C.UTF-8 --ro-bind /usr/bin /usr/bin --ro-bind /usr/lib /usr/lib "
            "--ro-bind-try /usr/lib64 /usr/lib64 --ro-bind-try /usr/share/nodejs /usr/share/nodejs "
            "--symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 "
            "--proc /proc --remount-ro /proc --dev-bind /dev/null /dev/null "
            "--dev-bind /dev/zero /dev/zero --dev-bind /dev/urandom /dev/urandom "
            "--dev-bind /dev/random /dev/random --symlink /proc/self/fd /dev/fd "
            "--size 67108864 --tmpfs /tmp --size 67108864 --tmpfs /work --remount-ro / "
            "--chdir /work -- /usr/bin/python3 -I -S -c"
        ).split(),
        _FILTER + _BOOTSTRAP,
    ]


def _docker_host(socket: str | None) -> str:
    """Only platform defaults or an explicitly trusted, local Linux daemon."""
    if socket is None:
        return (
            "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
        )
    if sys.platform != "linux" or not re.fullmatch(r"/[A-Za-z0-9._/-]{1,106}", socket):
        raise _Failure("unavailable")
    path = Path(socket)
    if socket != str(path) or socket.startswith("//") or ".." in path.parts:
        raise _Failure("unavailable")
    try:
        for parent in reversed(path.parents):
            st = parent.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.geteuid()):
                raise _Failure("unavailable")
            # A private directory beneath /tmp is safe. A socket directly in /tmp is not.
            if st.st_mode & 0o022 and (
                parent == path.parent or st.st_uid != 0 or not st.st_mode & stat.S_ISVTX
            ):
                raise _Failure("unavailable")
        st = path.lstat()
    except OSError:
        raise _Failure("unavailable") from None
    if (
        not stat.S_ISSOCK(st.st_mode)
        or st.st_uid not in (0, os.geteuid())
        or st.st_mode & 0o007
        or not os.access(path, os.W_OK)
    ):
        raise _Failure("unavailable")
    return "unix://" + socket


_DOCKER_OPTIONS = tuple(
    (
        "--network=none --no-healthcheck --cap-drop=ALL --security-opt=no-new-privileges "
        "--read-only --memory=384m --memory-swap=384m --cpus=1 --pids-limit=64 "
        "--ipc=none --ulimit=nofile=256:256 --ulimit=core=0:0 --user=65534:65534 "
        "--tmpfs=/work:rw,exec,nosuid,nodev,size=64m,mode=1777 "
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777 --workdir=/work "
        "--log-driver=none --entrypoint=/usr/bin/env"
    ).split()
)


def _docker(image, data, cwd, deadline, check):
    if not _IMAGE.fullmatch(image):
        raise _Failure("unavailable")
    host = _docker_host(os.getenv("AZOM_AGENT_DOCKER_SOCKET"))
    cli = [_tool("docker"), "--config", cwd, "--host", host]
    status, volumes = _capture(
        [*cli, "image", "inspect", "--format={{json .Config.Volumes}}", image],
        b"",
        cwd,
        deadline,
        check,
    )
    if status or volumes.strip() not in (b"null", b"{}"):
        raise _Failure("unavailable")
    name = "azom-cmd-" + secrets.token_hex(16)
    create = [
        *cli,
        "create",
        "--pull=never",
        "--interactive",
        "--name",
        name,
        *_DOCKER_OPTIONS,
        image,
        "-i",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "python3",
        "-I",
        "-S",
        "-c",
        _FILTER + _BOOTSTRAP,
    ]
    target = name
    cleaned = False
    try:
        status, identifier = _capture(create, b"", cwd, deadline, check)
        if status or not re.fullmatch(rb"[0-9a-f]{64}", identifier.strip()):
            raise _Failure("unavailable")
        target = identifier.strip().decode("ascii")
        _, output = _capture(
            [*cli, "start", "--attach", "--interactive", target], data, cwd, deadline, check
        )
        status, state = _capture(
            [
                *cli,
                "container",
                "inspect",
                "--format={{.State.Status}}:{{.State.ExitCode}}",
                target,
            ],
            b"",
            cwd,
            deadline,
            check,
        )
        if status or not re.fullmatch(rb"exited:[0-9]{1,3}", state.strip()):
            raise _Failure("unavailable")
        outcome = int(state.strip().split(b":")[1]), output
    finally:
        try:
            status, _ = _capture(
                [*cli, "rm", "--force", "--volumes", target],
                b"",
                cwd,
                time.monotonic() + 5,
                lambda: None,
            )
            cleaned = status == 0
        except _Failure:
            pass
    if not cleaned:
        raise _Failure("cleanup_failed")
    return outcome


def _execute(engine, files, argv, cwd, deadline, check):
    if engine == "python":
        paths = argv[3:]
        if (
            not paths
            or len(paths) != len(set(paths))
            or any(k not in files or not k.endswith(".py") for k in paths)
        ):
            raise _Failure("invalid_command")
        data = json.dumps([files[name] for name in paths], ensure_ascii=False).encode()
        return _capture(
            [sys.executable, "-I", "-S", "-B", "-W", "ignore", "-c", _SYNTAX],
            data,
            cwd,
            deadline,
            check,
        )
    if engine == "node":
        if len(argv) != 3 or argv[2] not in files or not argv[2].endswith((".mjs", ".cjs", ".js")):
            raise _Failure("invalid_command")
        args = [_tool("node"), "--max-old-space-size=96", "--check"]
        if argv[2].endswith((".mjs", ".cjs")):
            args.append("--input-type=" + ("module" if argv[2].endswith(".mjs") else "commonjs"))
        return _capture([*args, "-"], files[argv[2]].encode(), cwd, deadline, check)
    # Frame the input so the bootstrap never depends on the daemon forwarding EOF.
    payload = [files, argv, max(1, math.ceil(deadline - time.monotonic()))]
    data = json.dumps(payload, ensure_ascii=False).encode() + b"\n"
    if engine == "bubblewrap":
        return _capture(_bubblewrap(os.getenv("AZOM_AGENT_BWRAP", "")), data, cwd, deadline, check)
    return _docker(os.getenv("AZOM_AGENT_COMMAND_IMAGE", ""), data, cwd, deadline, check)


def run(files: dict[str, bytes], argv: list[str], *, timeout_s: float, check: _Check) -> dict:
    """Parse locally or execute in an explicitly configured Linux sandbox."""
    engine = "none"
    try:
        if (
            type(timeout_s) not in (float, int)
            or timeout_s <= 0
            or timeout_s > 3600
            or not math.isfinite(timeout_s)
            or not callable(check)
        ):
            raise _Failure("invalid_command")
        deadline = time.monotonic() + min(timeout_s, 60)
        _check(check, deadline)
        try:
            argv = validate(argv)
        except ValueError:
            raise _Failure("invalid_command") from None
        snapshot = _snapshot(files)
        if argv[0] in ("python", "python3") and argv[1:3] == ["-m", "py_compile"]:
            engine = "python"
        elif argv[:2] == ["node", "--check"]:
            engine = "node"
        elif os.getenv("AZOM_AGENT_BWRAP"):
            engine = "bubblewrap"
        elif os.getenv("AZOM_AGENT_COMMAND_IMAGE"):
            engine = "docker"
        else:
            raise _Failure("unavailable")
        with tempfile.TemporaryDirectory(prefix="azom-cmd-") as cwd:
            status, data = _execute(engine, snapshot, argv, cwd, deadline, check)
        _check(check, deadline)
        if engine in ("docker", "bubblewrap"):
            if not data.startswith(b"azom-start\n"):
                raise _Failure("unavailable")
            if status == 124:
                raise _Failure("timeout")
        return dict(
            ok=status == 0,
            exit_code=status,
            code="passed" if status == 0 else "command_failed",
            output=_diagnostic(data),
            engine=engine,
        )
    except _Failure as exc:
        return dict(ok=False, exit_code=None, code=str(exc), output="", engine=engine)
    except (OSError, subprocess.SubprocessError):
        return dict(ok=False, exit_code=None, code="unavailable", output="", engine=engine)
