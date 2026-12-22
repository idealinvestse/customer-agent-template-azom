"""Offline checks for trusted parsers and disposable command sandboxes."""

import json
import os
import shutil
import socket
import sys
import time

import pytest

from ecom_ops.orchestration import command_box as box

_IMAGE = "python@sha256:" + "1" * 64
_ID = "c" * 64


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_AGENT_BWRAP", raising=False)
    monkeypatch.delenv("AZOM_AGENT_COMMAND_IMAGE", raising=False)
    monkeypatch.delenv("AZOM_AGENT_DOCKER_SOCKET", raising=False)


def run(argv, files=None, *, timeout_s=5, check=lambda: None):
    return box.run({} if files is None else files, argv, timeout_s=timeout_s, check=check)


@pytest.mark.parametrize(
    "argv",
    [
        "python -m py_compile",
        [],
        [42],
        [""],
        ["a\nb"],
        ["-e"],
        ["../tool"],
        ["/bin//sh"],
        ["/bin/../sh"],
        ["python", None],
        ["a", "\x00"],
        ["a", "\ud800"],
        ["a"] * 65,
        ["a", "x" * 2049],
        ["a", "ä" * 2048],
    ],
)
def test_bad_vectors_rejected(argv):
    with pytest.raises(ValueError, match="invalid_command"):
        box.validate(argv)
    assert run(argv)["code"] == "invalid_command"


@pytest.mark.parametrize(
    "files",
    [
        {"../file": b""},
        {"/file": b""},
        {"a//b": b""},
        {"app/.git/config": b""},
        {"auth.json": b""},
        {"config/secrets.env": b""},
        {"keys/id.json": b""},
        {".env": b""},
        {"C:\\file": b""},
        {"a\\..\\b": b""},
        {"app": b"", "app/nested.py": b""},
        {"A": b"", "a": b""},
        {"bad": b"\0"},
        {"f": b"\xff"},
        {"f": "not bytes"},
        {"f": b"x" * (1024 * 1024 + 1)},
        {str(i): b"" for i in range(33)},
    ],
    ids=lambda f: next(iter(f)),
)
def test_snapshot_boundaries(files):
    assert run(["true"], files)["code"] == "invalid_files"


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf"), True, "2", 3601])
def test_invalid_deadline(seconds):
    assert run(["true"], timeout_s=seconds)["code"] == "invalid_command"


def test_python_compiles_stdin_without_running_it(tmp_path, monkeypatch):
    marker = tmp_path / "executed"
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (tmp_path / "sitecustomize.py").write_text(f"open({str(marker)!r},'w')", encoding="utf-8")
    files = {"pkg/a.py": f"open({str(marker)!r},'w')".encode(), "b.py": "å = 2".encode()}
    argv = ["python", "-m", "py_compile", *files]
    assert run(argv, files) == dict(ok=True, exit_code=0, code="passed", output="", engine="python")
    files["b.py"] = b"if (\n    hidden_diagnostic"
    result = run(argv, files)
    assert result["code"] == "command_failed" and result["exit_code"] == 1
    assert "SyntaxError 2 1" in result["output"] and "hidden" not in result["output"]
    assert not marker.exists()


@pytest.mark.skipif(not shutil.which("node"), reason="optional Node.js parser")
def test_node_checks_stdin_without_running_it(tmp_path, monkeypatch):
    marker = tmp_path / "executed"
    source = f"require('fs').writeFileSync({json.dumps(str(marker))},'ran')"
    init = tmp_path / "init.js"
    init.write_text(source, encoding="utf-8")
    monkeypatch.setenv("NODE_OPTIONS", f"--require={init}")
    assert run(["node", "--check", "a.js"], {"a.js": source.encode()})["ok"]
    assert run(["node", "--check", "a.mjs"], {"a.mjs": b"export const value = 2;"})["ok"]
    result = run(["node", "--check", "a.cjs"], {"a.cjs": b"export const hidden_diagnostic = 2;"})
    assert result["code"] == "command_failed" and result["engine"] == "node"
    assert "SyntaxError" in result["output"] and "hidden" not in result["output"]
    assert not marker.exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-m", "py_compile", "-q"],
        ["python3", "-m", "py_compile"],
        ["python", "-m", "py_compile", "b.py"],
        ["python", "-m", "py_compile", "a.py", "a.py"],
        ["node", "--check", "a.py"],
        ["node", "--check", "a.js", "--require=malicious.js"],
    ],
)
def test_fixed_parsers_only_accept_selected_files(argv):
    assert run(argv, {"a.py": b"", "a.js": b""})["code"] == "invalid_command"


def test_no_host_execution_or_fallback(monkeypatch):
    monkeypatch.setattr(
        box.subprocess, "Popen", lambda *a, **kw: pytest.fail("launched a host command")
    )
    argv = ["python", "-c", "print('should not execute')"]
    assert run(argv)["code"] == "unavailable"
    monkeypatch.setenv("AZOM_AGENT_COMMAND_IMAGE", "python:latest")
    assert run(argv)["code"] == "unavailable"
    monkeypatch.setenv("AZOM_AGENT_COMMAND_IMAGE", _IMAGE)
    monkeypatch.setenv("AZOM_AGENT_BWRAP", "bwrap")
    result = run(argv)
    assert result["code"] == "unavailable" and result["engine"] == "bubblewrap"


def test_current_directory_never_supplies_host_tools(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    binary = tmp_path / ("node.exe" if os.name == "nt" else "node")
    binary.write_bytes(b"synthetic executable")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path)]))
    with pytest.raises(box._Failure, match="unavailable"):
        box._tool("node")


def test_cancel_before_dispatch(monkeypatch):
    monkeypatch.setattr(
        box.subprocess, "Popen", lambda *a, **kw: pytest.fail("launched after cancellation")
    )
    assert run(["true"], check=lambda: False)["code"] == "cancelled"

    def interrupt():
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        run(["python", "-m", "py_compile", "a.py"], {"a.py": b""}, check=interrupt)


def test_output_limit_and_cancellation_during_silent_child(tmp_path):
    deadline = time.monotonic() + 5
    with pytest.raises(box._Failure, match="output_limit"):
        box._capture(
            [sys.executable, "-I", "-S", "-c", "print('a'*300000)"],
            b"",
            str(tmp_path),
            deadline,
            lambda: None,
        )
    ticks = []

    def interrupt():
        ticks.append(1)
        if len(ticks) == 2:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        box._capture(
            [sys.executable, "-I", "-S", "-c", "import time; time.sleep(20)"],
            b"",
            str(tmp_path),
            deadline,
            interrupt,
        )
    assert len(ticks) == 2
    assert (
        run(["python", "-m", "py_compile", "f.py"], {"f.py": b""}, timeout_s=1e-10)["code"]
        == "timeout"
    )


def test_raw_output_never_becomes_a_diagnostic():
    assert (
        box._diagnostic(b"SECRET, \x1b[31mAssertionError: untrusted, 5 passed")
        == "AssertionError, 5 passed"
    )
    assert (
        len(box._diagnostic(b" ".join(f"{n} failed".encode() for n in range(1000))).split(", "))
        == 12
    )


@pytest.fixture
def docker(monkeypatch):
    """No connection to a daemon. The stub accepts exactly the expected protocol."""
    calls = []

    def install(*, volumes=b"null", result=b"exited:0", stop=None, cleanup=0):
        def fake_capture(args, data, cwd, deadline, check):
            command = args[5]
            calls.append((command, args, data))
            if command == "image":
                return 0, volumes
            if command == "create":
                return 0, _ID.encode() + b"\n"
            if command == "start":
                if stop:
                    raise stop
                return 0, b"azom-start\nprivate text, 2 passed"
            if command == "container":
                return 0, result
            if command == "rm":
                return cleanup, b""
            pytest.fail(f"unexpected command {command}")

        monkeypatch.setenv("AZOM_AGENT_COMMAND_IMAGE", _IMAGE)
        monkeypatch.setattr(box, "_tool", lambda name: "docker")
        monkeypatch.setattr(box, "_capture", fake_capture)
        return calls

    return install


def test_docker_offline_copy_and_verified_status(docker):
    calls = docker(result=b"exited:7")
    argv = ["python", "-c", "print('do not interpolate')"]
    result = run(argv, {"app/a.py": b"print(123)"})
    assert result == dict(
        ok=False, exit_code=7, code="command_failed", output="2 passed", engine="docker"
    )
    assert [c[0] for c in calls] == ["image", "create", "start", "container", "rm"]
    create = calls[1][1]
    assert {
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--read-only",
        "--no-healthcheck",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--memory=384m",
        "--user=65534:65534",
        _IMAGE,
    } <= set(create)
    assert not any(a.startswith(("--mount", "--volume", "-v")) for a in create)
    assert argv[-1] not in str(create) and "app/a.py" not in str(create)
    assert json.loads(calls[2][2])[:2] == [{"app/a.py": "print(123)"}, argv]
    assert calls[-1][1][-3:] == ["--force", "--volumes", _ID]


@pytest.mark.parametrize(
    "address",
    [
        "",
        "tcp://localhost:2375",
        "ssh://example.invalid",
        "relative.sock",
        "//host/pipe",
        "/a/../b",
        "/a/%00",
        "/a//b",
    ],
)
def test_docker_socket_cannot_select_an_untrusted_daemon(monkeypatch, docker, address):
    calls = docker()
    monkeypatch.setenv("AZOM_AGENT_DOCKER_SOCKET", address)
    assert run(["true"])["code"] == "unavailable"
    assert calls == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Unix socket ownership")
def test_docker_socket_an_actual_protected_endpoint(monkeypatch, docker):
    # Keep within the kernel's 108-byte sockaddr_un.sun_path limit.
    import tempfile
    from pathlib import Path

    calls = docker()
    with tempfile.TemporaryDirectory(dir="/tmp") as name, socket.socket(socket.AF_UNIX) as sock:
        directory = Path(name)
        endpoint = directory / "engine.sock"
        monkeypatch.setenv("AZOM_AGENT_DOCKER_SOCKET", str(endpoint))
        assert run(["true"])["code"] == "unavailable"
        endpoint.touch()
        assert run(["true"])["code"] == "unavailable"
        endpoint.unlink()
        sock.bind(str(endpoint))
        endpoint.chmod(0o666)
        assert run(["true"])["code"] == "unavailable"
        endpoint.chmod(0o600)
        directory.chmod(0o777)
        assert run(["true"])["code"] == "unavailable"
        directory.chmod(0o700)
        link = directory / "link"
        link.symlink_to(endpoint)
        monkeypatch.setenv("AZOM_AGENT_DOCKER_SOCKET", str(link))
        assert run(["true"])["code"] == "unavailable"
        assert not calls
        monkeypatch.setenv("AZOM_AGENT_DOCKER_SOCKET", str(endpoint))
        monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid")
        assert run(["true"])["ok"]
        assert all(args[3:5] == ["--host", "unix://" + str(endpoint)] for _, args, _ in calls)


@pytest.mark.parametrize("volume", [b'{"/persistent":{}}', b"malformed", b"", b"error\nnull"])
def test_docker_image_metadata_fails_closed(docker, volume):
    calls = docker(volumes=volume)
    assert run(["true"])["code"] == "unavailable"
    assert len(calls) == 1


def test_docker_cleanup_even_on_cancellation_or_timeout(docker):
    calls = docker(stop=RuntimeError("cancelled"))
    with pytest.raises(RuntimeError, match="cancelled"):
        run(["true"])
    assert calls[-1][0] == "rm"
    docker(stop=box._Failure("timeout"))
    assert run(["true"])["code"] == "timeout"
    assert calls[-1][0] == "rm"
    docker(cleanup=1)
    assert run(["true"])["code"] == "cleanup_failed"


def test_docker_invalid_exit_status_fails_closed(docker):
    calls = docker(result=b"running:0")
    assert run(["true"])["code"] == "unavailable"
    assert calls[-1][0] == "rm"


# conftest clears AZOM_* flags before each test. Capture only this explicit test binary.
_TEST_BWRAP = os.getenv("AZOM_TEST_AGENT_BWRAP")
_TEST_DOCKER_IMAGE = os.getenv("AZOM_TEST_AGENT_DOCKER_IMAGE")
_TEST_DOCKER_SOCKET = os.getenv("AZOM_TEST_AGENT_DOCKER_SOCKET")


@pytest.mark.skipif(not _TEST_DOCKER_IMAGE, reason="opt in with AZOM_TEST_AGENT_DOCKER_IMAGE")
def test_real_docker_isolation_and_cleanup(monkeypatch, tmp_path):
    """Run only against an explicitly supplied, local preloaded Linux image."""

    monkeypatch.setenv("AZOM_AGENT_COMMAND_IMAGE", _TEST_DOCKER_IMAGE)
    if _TEST_DOCKER_SOCKET is not None:
        monkeypatch.setenv("AZOM_AGENT_DOCKER_SOCKET", _TEST_DOCKER_SOCKET)
    monkeypatch.setenv("PRIVATE_HOST_CONFIG", "must not be inherited")
    docker = [
        box._tool("docker"),
        "--config",
        str(tmp_path),
        "--host",
        box._docker_host(_TEST_DOCKER_SOCKET),
    ]
    identifiers = []
    capture = box._capture

    def observe(args, *rest):
        result = capture(args, *rest)
        if args[5] == "create" and result[0] == 0:
            identifiers.append(result[1].decode("ascii").strip())
        return result

    monkeypatch.setattr(box, "_capture", observe)
    files = {
        "app.py": b"value = 3\n",
        "test_app.py": b"""
import os, socket, unittest, app
from pathlib import Path
class Verify(unittest.TestCase):
    def test_isolation(self):
        self.assertEqual(os.getuid(),65534)
        self.assertEqual(os.getcwd(),"/work")
        self.assertNotIn("PRIVATE_HOST_CONFIG",os.environ)
        self.assertEqual(os.environ["AZOM_USE_MOCK"],"1")
        self.assertFalse(Path("/var/run/docker.sock").exists())
        self.assertTrue(os.statvfs("/").f_flag & os.ST_RDONLY)
        self.assertFalse(Path("scratch").exists())
        Path("scratch").write_text("discard this")
        for family in (socket.AF_INET,socket.AF_UNIX,getattr(socket,"AF_VSOCK",40)):
            with self.assertRaises(PermissionError):
                socket.socket(family,socket.SOCK_STREAM)
        self.assertEqual(app.value,3)
""",
    }
    argv = ["python3", "-m", "unittest", "test_app"]
    failed = run(argv, dict(files, **{"app.py": b"value = 1\n"}), timeout_s=45)
    assert failed["code"] == "command_failed" and failed["exit_code"] == 1
    assert "AssertionError" in failed["output"] and "Ran 1 test" in failed["output"]
    result = run(argv, files, timeout_s=45)
    assert result == dict(ok=True, exit_code=0, engine="docker", output="Ran 1 test", code="passed")

    # Cancel only after docker create, so the finally-path must really remove a container.
    def cancelled_after_create():
        return len(identifiers) < 3

    stopped = run(
        ["python3", "-c", "import time; time.sleep(20)"], timeout_s=45, check=cancelled_after_create
    )
    assert stopped["code"] == "cancelled"
    assert len(identifiers) == 3
    for identifier in identifiers:
        status, data = box._capture(
            [*docker, "ps", "--all", "--quiet", "--filter", "id=" + identifier],
            b"",
            str(tmp_path),
            time.monotonic() + 15,
            lambda: None,
        )
        assert status == 0 and not data.strip()


@pytest.mark.skipif(
    sys.platform != "linux" or not _TEST_BWRAP,
    reason="set AZOM_TEST_AGENT_BWRAP to an installed, trusted bubblewrap binary on Linux",
)
def test_real_linux_command_isolation(monkeypatch):
    monkeypatch.setenv("AZOM_AGENT_BWRAP", _TEST_BWRAP)
    monkeypatch.setenv("PRIVATE_HOST_CONFIG", "must not be inherited")
    files = {
        "pkg/data.txt": b"original",
        "check.py": b"""
import os,resource,socket
from pathlib import Path
assert os.geteuid()==65534 and os.getcwd()=='/work'
assert 'PRIVATE_HOST_CONFIG' not in os.environ
assert os.getenv('AZOM_USE_MOCK')=='1'
assert not any(Path(p).exists() for p in ['/mnt','/init','/home','/run','/var','/.git','/etc/passwd'])
assert not any(Path(f'/proc/self/fd/{i}').is_symlink() for i in range(3,128))
assert [line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]==['lo']
for family in (socket.AF_INET,socket.AF_UNIX,getattr(socket,'AF_VSOCK',40)):
    try:
        socket.socket(family,socket.SOCK_STREAM)
    except PermissionError:
        continue
    raise AssertionError('socket creation permitted')
assert resource.getrlimit(resource.RLIMIT_NPROC)[1]<=64
assert resource.getrlimit(resource.RLIMIT_AS)[1]<=512*1024*1024
assert Path('pkg/data.txt').read_text()=='original'
Path('pkg/data.txt').write_text('changed')
print('1 passed')
""",
    }
    for _ in range(2):
        assert run(["python3", "check.py"], files) == dict(
            ok=True, exit_code=0, code="passed", output="1 passed", engine="bubblewrap"
        )
    assert files["pkg/data.txt"] == b"original"
    result = run(["python3", "-c", "raise AssertionError('private data')"])
    assert result["code"] == "command_failed" and result["exit_code"] == 1
    assert "private" not in result["output"] and "AssertionError" in result["output"]
    assert run(["python3", "-c", "print('x'*200000)"])["code"] == "output_limit"
    assert run(["sh", "-c", "sleep 20 & wait"], timeout_s=0.4)["code"] == "timeout"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux executable permissions")
def test_unsafe_bubblewrap_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(
        box.subprocess, "Popen", lambda *a, **kw: pytest.fail("untrusted executable")
    )
    executable = tmp_path / "bwrap"
    monkeypatch.setenv("AZOM_AGENT_BWRAP", str(executable))
    executable.write_bytes(b"untrusted")
    for mode in [0o777, 0o4755, 0o2755]:
        executable.chmod(mode)
        assert run(["true"])["code"] == "unavailable"
    executable.unlink()
    executable.symlink_to("/usr/bin/true")
    assert run(["true"])["code"] == "unavailable"
