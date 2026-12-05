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
