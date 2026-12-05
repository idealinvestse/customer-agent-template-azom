"""BH-05..BH-08: dashboard live-server, health, error handlers, waitress limits."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH_DIR = ROOT / "infrastructure" / "dashboard"


def _load_dashboard():
    if str(ROOT / "skills") not in sys.path:
        sys.path.insert(0, str(ROOT / "skills"))
    if str(DASH_DIR) not in sys.path:
        sys.path.insert(0, str(DASH_DIR))
    spec = importlib.util.spec_from_file_location("azom_dashboard_hardening", DASH_DIR / "app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["azom_dashboard_hardening"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def dash(tmp_path, monkeypatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    monkeypatch.chdir(DASH_DIR)
    mod = _load_dashboard()
    mod.app.config["TESTING"] = True
    return mod


# --- BH-05 ---------------------------------------------------------------


def test_live_without_waitress_exits_swedish(dash, monkeypatch, capsys):
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setitem(sys.modules, "waitress", None)  # import -> ImportError
    ran = []
    monkeypatch.setattr(dash.app, "run", lambda **kw: ran.append(kw))
    with pytest.raises(SystemExit) as exc:
        dash.main()
    assert exc.value.code == 1
    assert not ran
    assert "waitress" in capsys.readouterr().err


def test_mock_without_waitress_falls_back_to_flask(dash, monkeypatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setitem(sys.modules, "waitress", None)
    ran = []
    monkeypatch.setattr(dash.app, "run", lambda **kw: ran.append(kw))
    dash.main()
    assert len(ran) == 1


# --- BH-06 ---------------------------------------------------------------

_BASIC = {"Authorization": "Basic " + __import__("base64").b64encode(b"jonatan:jonatan").decode()}
_HIDDEN = ("messenger", "budget_ratio", "null_send", "last_poll_errors")


def test_anonymous_health_is_minimal(dash):
    resp = dash.app.test_client().get("/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    for key in _HIDDEN:
        assert key not in data
    assert "web_search_status" not in data


def test_authenticated_health_has_details(dash):
    data = dash.app.test_client().get("/health", headers=_BASIC).get_json()
    for key in _HIDDEN:
        assert key in data


def test_health_readiness_raises_returns_503_unavailable(dash, monkeypatch):
    import ecom_ops.ops_status as ops_status

    def boom():
        raise RuntimeError("secret-detail /var/lib/x")

    monkeypatch.setattr(ops_status, "readiness_from_last_poll", boom)
    client = dash.app.test_client()
    for path in ("/health", "/ready"):
        resp = client.get(path)
        assert resp.status_code == 503
        assert resp.get_json()["error_class"] == "unavailable"
        assert "secret-detail" not in resp.get_data(as_text=True)


def test_compose_healthcheck_uses_live():
    text = (ROOT / "infrastructure" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "/live" in text and "8080/health'" not in text


# --- BH-07 ---------------------------------------------------------------

_CANARY = "CANARY-7f3a9c-secret-body"


def _assert_clean(text: str) -> None:
    assert _CANARY not in text
    assert "Traceback" not in text
    assert "CSRF validation failed" not in text


def test_oversized_post_is_413_swedish(dash, caplog):
    client = dash.app.test_client()
    big = _CANARY + ("x" * (3 * 1024 * 1024))
    with caplog.at_level("DEBUG"):
        resp = client.post("/login", data={"password": big})
    assert resp.status_code == 413
    text = resp.get_data(as_text=True)
    assert "för stort" in text.lower()
    assert "Referens:" in text
    _assert_clean(text)
    _assert_clean(caplog.text)
    assert resp.headers.get("X-Request-ID")


def test_csrf_failure_is_swedish(dash, caplog):
    client = dash.app.test_client()
    with caplog.at_level("DEBUG"):
        resp = client.post(
            "/login",
            data={"username": "jonatan", "password": _CANARY, "_csrf": "wrong"},
        )
    assert resp.status_code == 400
    text = resp.get_data(as_text=True)
    assert "Säkerhetskontrollen" in text
    assert "Referens:" in text
    _assert_clean(text)
    _assert_clean(caplog.text)


def test_405_is_swedish_without_traceback(dash):
    resp = dash.app.test_client().post("/live")
    assert resp.status_code == 405
    text = resp.get_data(as_text=True)
    assert "stöder inte" in text
    _assert_clean(text)


@pytest.mark.parametrize("status", [400, 408, 413, 429, 503])
def test_registered_handlers_are_swedish(dash, status):
    from flask import abort

    app = dash.app

    @app.route(f"/__raise_{status}")
    def _raiser():  # pragma: no cover - exercised via client
        abort(status)

    resp = app.test_client().get(f"/__raise_{status}")
    assert resp.status_code == status
    text = resp.get_data(as_text=True)
    assert "Referens:" in text and "english" not in text.lower()
    assert "Referens:" in text


# --- BH-08 ---------------------------------------------------------------


def test_waitress_options_defaults(dash):
    opts = dash._resolve_waitress_options({})
    assert opts["channel_timeout"] == 60
    assert opts["connection_limit"] == 100
    assert opts["max_request_body_size"] == 2 * 1024 * 1024


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", 60),
        ("   ", 60),
        ("abc", 60),
        ("1e3", 60),
        ("5", 10),
        ("-1", 10),
        ("999999", 600),
        ("120", 120),
    ],
)
def test_waitress_channel_timeout_clamped(dash, raw, expected):
    assert (
        dash._resolve_waitress_options({"DASHBOARD_CHANNEL_TIMEOUT": raw})["channel_timeout"]
        == expected
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", 2097152), ("junk", 2097152), ("10", 65536), ("999999999999", 16 * 1024 * 1024)],
)
def test_max_body_bytes_clamped(dash, raw, expected):
    assert dash._resolve_max_body_bytes(raw) == expected
    got = dash._resolve_waitress_options({"DASHBOARD_MAX_BODY_BYTES": raw})
    assert got["max_request_body_size"] == expected


def test_main_passes_limits_and_installs_sigterm(dash, monkeypatch):
    import signal
    import types

    captured = {}
    fake = types.SimpleNamespace(serve=lambda app, **kw: captured.update(kw))
    monkeypatch.setitem(sys.modules, "waitress", fake)
    monkeypatch.setenv("DASHBOARD_CHANNEL_TIMEOUT", "junk")
    prev = signal.getsignal(signal.SIGTERM)
    try:
        dash.main()
        handler = signal.getsignal(signal.SIGTERM)
        assert handler is not prev
        with pytest.raises(SystemExit) as exc:
            handler(signal.SIGTERM, None)
        assert exc.value.code == 0
    finally:
        signal.signal(signal.SIGTERM, prev)
    assert captured["channel_timeout"] == 60
    assert captured["connection_limit"] == 100
    assert captured["max_request_body_size"] == 2 * 1024 * 1024


def test_systemd_unit_has_stop_timeout():
    text = (ROOT / "infrastructure" / "systemd" / "azom-dashboard.service").read_text(
        encoding="utf-8"
    )
    assert "TimeoutStopSec=" in text
