"""Regression tests for _http_guard, _http_transport, runtime_fetch, and component_reads."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ecom_ops.integrations import _http_guard, wp_component_reads
from ecom_ops.integrations._http_transport import RequestsTransport
from ecom_ops.integrations.wp import component_reads, runtime_fetch


def test_pinned_https_request_rejects_non_finite_timeouts_and_closes_redirect_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="positive and finite"):
        _http_guard.pinned_https_request("https://example.org/", connect_timeout=float("nan"))
    with pytest.raises(ValueError, match="positive and finite"):
        _http_guard.pinned_https_request("https://example.org/", read_timeout=0.0)

    closed_resps: list[bool] = []
    closed_conns: list[bool] = []

    class _Resp:
        def __init__(self, status: int, headers: dict[str, str]) -> None:
            self.status = status
            self._headers = headers
            self._consumed = False

        def getheader(self, name: str, default: str | None = None) -> str | None:
            for k, v in self._headers.items():
                if k.lower() == name.lower():
                    return v
            return default

        def getheaders(self):
            return list(self._headers.items())

        def read(self, _n: int = -1) -> bytes:
            if self._consumed:
                return b""
            self._consumed = True
            return b"ok"

        def close(self) -> None:
            closed_resps.append(True)

    hops = iter(
        [
            _Resp(302, {"Location": "https://example.org/next"}),
            _Resp(200, {"Content-Type": "text/plain"}),
        ]
    )

    class _Conn:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def request(self, *_a: Any, **_kw: Any) -> None:
            return None

        def getresponse(self) -> Any:
            return next(hops)

        def close(self) -> None:
            closed_conns.append(True)

    monkeypatch.setattr(_http_guard, "resolve_and_validate_public_ips", lambda *_a, **_kw: ["93.184.216.34"])
    monkeypatch.setattr(_http_guard, "PinnedHTTPSConnection", _Conn)

    status, _hdrs, payload, final_url = _http_guard.pinned_https_request(
        "https://example.org/start",
        max_redirects=2,
    )
    assert status == 200
    assert payload == b"ok"
    assert final_url == "https://example.org/next"
    assert len(closed_resps) == 2
    assert len(closed_conns) == 2


def test_requests_transport_validates_timeout_closes_retry_resp_and_ignores_nan_retry_after() -> None:
    closed: list[bool] = []

    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str] | None = None, payload: Any = None) -> None:
            self.status_code = status
            self.headers = headers or {}
            self._payload = payload
            self.content = b"{}"
            self.text = "{}"

        def json(self) -> Any:
            return self._payload

        def close(self) -> None:
            closed.append(True)

    calls = 0

    class _FakeSession:
        def request(self, *_a: Any, **_kw: Any):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeResp(429, headers={"Retry-After": "nan"})
            return _FakeResp(200, payload={"ok": True})

    tr = RequestsTransport(session=_FakeSession(), max_retries=1, backoff_base=0.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive and finite"):
        tr.request("GET", "https://example.org/api", timeout=float("nan"))

    assert tr.request("GET", "https://example.org/api") == {"ok": True}
    assert len(closed) == 2


def test_runtime_fetch_handles_permission_error_on_filesystem_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restricted = tmp_path / "restricted"
    restricted.mkdir()
    orig_is_file = Path.is_file

    def _deny_is_file(self: Path) -> bool:
        if "restricted" in str(self):
            raise PermissionError("Access denied")
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", _deny_is_file)

    with pytest.raises(runtime_fetch.RuntimeFetchError, match="manifest_missing"):
        runtime_fetch.check_runtime(restricted, system="Windows", machine="AMD64")

    with pytest.raises(runtime_fetch.RuntimeFetchError, match="php_probe_failed"):
        runtime_fetch.probe_php(restricted / "php.exe")

    monkeypatch.setattr(
        runtime_fetch,
        "resolve_runtime_manifest",
        lambda *_a, **_kw: {"php_path": str(restricted / "php.exe")},
    )
    assert runtime_fetch.resolve_php_from_manifest(tmp_path) is None


def test_component_reads_facade_patch_and_missing_client_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(component_reads, "wp_client_for_site", lambda _site: None)
    with pytest.raises(RuntimeError, match="WordPress credentials unavailable"):
        component_reads.load_theme_rows(site=None)

    class _FakeClient:
        def list_themes(self) -> list[dict[str, str]]:
            return [{"stylesheet": "azom-theme", "status": "active", "name": "Azom"}]

        def list_plugins(self) -> list[dict[str, str]]:
            return [{"plugin": "woo/woo.php", "status": "active", "name": "Woo"}]

    monkeypatch.setattr(wp_component_reads, "wp_client_for_site", lambda _site: _FakeClient())
    themes = wp_component_reads.load_theme_rows(site=None)
    plugins = component_reads.load_plugin_rows(site=None)
    assert themes[0]["stylesheet"] == "azom-theme"
    assert plugins[0]["plugin"] == "woo/woo.php"
