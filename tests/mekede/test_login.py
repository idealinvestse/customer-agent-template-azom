"""Offline tests of the Windows handoff. Only a temporary loopback listener uses sockets."""

import base64
import hashlib
import http.client
import json
import ssl
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

jwt = pytest.importorskip("jwt", minversion="2.10.1")
public = pytest.importorskip("nacl.public")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")

LOGIN_DIR = Path(__file__).resolve().parents[2] / "wordpress-plugin" / "azom-mekede" / "login"
sys.path.insert(0, str(LOGIN_DIR))
try:
    import azom_chatgpt as app
finally:
    sys.path.pop(0)

TICKET = "0123456789abcdef" * 2
CLIENT = "oaiapp_offline_registration"
NONCE = "a0" * 32
SCOPES = "chatgpt.tokens.use.direct email offline_access openid profile resource.invoke"
AUTH_CODE = "offline-authorization-code"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected external request")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(app, "open_browser", unexpected)
    monkeypatch.setattr(http.client, "HTTPSConnection", unexpected)


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FixtureServer:
    def __init__(self, signing_key):
        self.signing_key = signing_key
        self.key = public.PrivateKey.generate()
        self.jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
        self.jwk.update(kid="test", alg="RS256", use="sig")
        now = int(time.time())
        self.claim = {
            "nonce": NONCE,
            "client_id": "",
            "expires_at": now + 30,
            "public_key": base64.b64encode(bytes(self.key.public_key)).decode(),
        }
        self.claims = {
            "aud": CLIENT,
            "iss": app.ISSUER,
            "sub": "synthetic",
            "exp": now + 300,
            "iat": now,
            "nonce": NONCE,
            "at_hash": base64.urlsafe_b64encode(hashlib.sha256(b"fixture.access").digest()[:16])
            .decode()
            .rstrip("="),
        }
        self.tokens = {
            "token_type": "Bearer",
            "scope": SCOPES,
            "expires_in": 3600,
            "access_token": "fixture.access",
            "refresh_token": "fixture.refresh",
            "earliest_refresh_at": now + 3300,
        }
        self.requests = []
        self.receipt = True
        self.metadata = {"issuer": app.ISSUER, "revocation_endpoint": app.REVOKE}
        self.stop = threading.Event()
        self.progress = []

    def request(self, url, data=None):
        self.requests.append((url, data))
        if url == app.PAIR:
            if data["step"] == "claim":
                if len(self.requests) != 1:
                    return {"success": False}
                return {"success": True, "data": self.claim}
            return {"success": True, "data": {"received": self.receipt}}
        if url == app.TOKEN:
            self.tokens["id_token"] = jwt.encode(
                self.claims,
                self.signing_key,
                algorithm="RS256",
                headers={"kid": "test"},
            )
            return {**self.tokens, "unrelated": "never export this"}
        if url == app.JWKS:
            return {"keys": [self.jwk]}
        if url == app.DISCOVERY:
            return self.metadata
        if url == app.REVOKE:
            return {}
        pytest.fail("Unknown endpoint")

    def run(self):
        app.login(TICKET, self.stop, self.progress.append)


@pytest.fixture
def server(monkeypatch, signing_key):
    site = FixtureServer(signing_key)
    monkeypatch.setattr(app, "request_json", site.request)
    return site


def browser_request(redirect, target, **headers):
    assert redirect.hostname == "127.0.0.1" and redirect.port
    connection = http.client.HTTPConnection(redirect.hostname, redirect.port, timeout=3)
    try:
        connection.request("GET", target, headers=headers)
        with connection.getresponse() as response:
            body = response.read().decode()
            assert AUTH_CODE not in body and TICKET not in body
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers["Referrer-Policy"] == "no-referrer"
            assert "Set-Cookie" not in response.headers
            assert "history.replaceState" in body
            return response.status
    finally:
        connection.close()


@pytest.mark.parametrize("registered", ["", CLIENT])
def test_direct_flow_and_encrypted_handoff(server, registered, monkeypatch, tmp_path, capsys):
    server.claim["client_id"] = registered
    urls, replies = [], []

    def browser(url):
        urls.append(url)
        options = dict(parse_qsl(urlsplit(url).query))
        redirect = urlsplit(options["redirect_uri"])
        callback = {"state": options["state"], "code": AUTH_CODE}
        if not registered:
            callback.update(client_id=CLIENT, scope=SCOPES)
        target = redirect.path + "?" + urlencode(callback)
        replies.append(pool.submit(browser_request, redirect, target))

    monkeypatch.setattr(app, "open_browser", browser)
    with ThreadPoolExecutor(max_workers=1) as pool:
        raw = " \t" + TICKET[:16].upper() + "-\n" + TICKET[16:] + " "
        app.login(raw, server.stop, server.progress.append)
        assert replies[0].result(timeout=3) == 200
    assert [url for url, _ in server.requests] == [
        "https://azom.dk/wp-admin/admin-post.php?action=azmk_pair",
        "https://auth.openai.com/api/accounts/oauth/token",
        "https://auth.openai.com/.well-known/jwks.json",
        "https://azom.dk/wp-admin/admin-post.php?action=azmk_pair",
    ]
    claim, grant, get_keys, send = [data for _, data in server.requests]
    assert claim == {"step": "claim", "ticket": TICKET}
    assert get_keys is None
    assert len(urls) == 1 and urls[0].startswith("https://auth.openai.com/api/accounts/authorize?")
    options = dict(parse_qsl(urlsplit(urls[0]).query))
    redirect = urlsplit(options["redirect_uri"])
    assert redirect.scheme == "http" and redirect.path == "/auth/callback"
    assert options["client_id"] == (registered or "dynamic_agent_client")
    if registered:
        assert "agent_name_hint" not in options
    else:
        assert options["agent_name_hint"] == "AZOM Produktstudio"
    assert options["nonce"] == NONCE and options["state"] != NONCE
    assert set(options["scope"].split()) == set(SCOPES.split())
    assert options["resource"] == "https://api.openai.com/v1"
    assert options["code_challenge_method"] == "S256"
    verifier = grant["code_verifier"]
    assert 43 <= len(verifier) <= 128
    assert (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        == options["code_challenge"]
    )
    assert grant == {
        "client_id": CLIENT,
        "code": AUTH_CODE,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": options["redirect_uri"],
        "resource": options["resource"],
    }
    assert set(send) == {"ticket", "step", "sealed"}
    assert send["step"] == "send" and send["ticket"] == TICKET
    sealed = base64.b64decode(send["sealed"], validate=True)
    assert json.loads(public.SealedBox(server.key).decrypt(sealed)) == {
        **server.tokens,
        "client_id": CLIENT,
        "nonce": NONCE,
    }
    files = [file for file in tmp_path.rglob("*") if file.is_file()]
    assert len(files) == 1
    saved_host = files[0].read_text()
    assert saved_host == options["ext_agent_host_id"] == app.host_id()
    assert uuid.UUID(saved_host).version == 4 and uuid.UUID(saved_host).urn == saved_host
    assert capsys.readouterr() == ("", "")
    for secret in (
        TICKET,
        AUTH_CODE,
        verifier,
        "fixture.access",
        "fixture.refresh",
        server.tokens["id_token"],
    ):
        assert secret not in urls[0] and secret not in str(server.progress)
    with pytest.raises(app.LoginError, match="ogiltig"):
        server.run()
    assert len(urls) == 1 and len(server.requests) == 5


def test_loopback_rejects_foreign_hosts_bad_paths_state_and_replay():
    with app.Loopback("") as listener, ThreadPoolExecutor(max_workers=1) as pool:
        redirect = urlsplit(listener.uri)
        target = "/auth/callback?" + urlencode(
            {"client_id": CLIENT, "code": AUTH_CODE, "state": listener.state}
        )
        for path, headers in [
            (target, {"Host": "localhost"}),
            (target, {"Host": "127.0.0.1:99"}),
            (target.replace("/auth/", "/other/"), {}),
            (target.replace(listener.state, "wrong"), {}),
            (target + "&state=duplicate", {}),
            (target + "&code=second", {}),
            (target.replace(listener.state, "%FF"), {}),
        ]:
            future = pool.submit(browser_request, redirect, path, **headers)
            listener.handle_request()
            assert future.result(timeout=3) == 400
            assert listener.result is None
        assert listener.accept_callback(target)
        assert listener.result == (CLIENT, AUTH_CODE)
        assert not listener.accept_callback(target)


@pytest.mark.parametrize(
    "bad", ["", "x" * 32, TICKET + "1", TICKET + "?", "https://example.invalid"]
)
def test_invalid_ticket_never_contacts_site(server, bad):
    with pytest.raises(app.LoginError, match="32 tecken"):
        app.login(bad, server.stop, server.progress.append)
    assert not server.requests


@pytest.mark.parametrize(
    "change",
    [
        {"nonce": "C" * 64},
        {"nonce": ""},
        {"client_id": "dynamic_agent_client"},
        {"client_id": "oaiapp_invalid&scope=a"},
        {"public_key": "!!!!"},
        {"public_key": "YQ=="},
        {"expires_at": 1},
        {"expires_at": "never"},
    ],
)
def test_bad_claim_never_opens_browser(server, change):
    server.claim.update(change)
    with pytest.raises(app.LoginError, match="ogiltig"):
        server.run()
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("client", "params"),
    [
        ("", {"code": AUTH_CODE}),
        ("", {"code": AUTH_CODE, "client_id": "dynamic_agent_client"}),
        (CLIENT, {"code": AUTH_CODE, "client_id": "oaiapp_someone_else"}),
        (CLIENT, {"code": AUTH_CODE, "iss": "https://example.invalid"}),
        (CLIENT, {"code": AUTH_CODE, "error": "access_denied"}),
        (CLIENT, {"error": "raw-provider-error", "error_description": AUTH_CODE}),
        (CLIENT, {"code": ""}),
    ],
)
def test_bad_callback_stops_attempt(client, params):
    with app.Loopback(client) as listener:
        assert listener.accept_callback(
            "/auth/callback?" + urlencode({**params, "state": listener.state})
        )
        assert isinstance(listener.result, app.LoginError)
        assert AUTH_CODE not in str(listener.result) and "raw-provider-error" not in str(
            listener.result
        )


def test_cancel_before_or_during_browser(server, monkeypatch):
    server.stop.set()
    with pytest.raises(app.LoginError, match="avbröts"):
        server.run()
    assert not server.requests
    server.stop.clear()
    monkeypatch.setattr(app, "open_browser", lambda url: server.stop.set())
    with pytest.raises(app.LoginError, match="avbröts"):
        server.run()
    assert len(server.requests) == 1


@pytest.fixture
def authorized(server, monkeypatch):
    monkeypatch.setattr(app, "authorize", lambda *args: {"client_id": CLIENT, "code": AUTH_CODE})
    return server


def test_python_handoff_is_accepted_by_the_php_identity_verifier(authorized):
    """Issue a challenge in PHP, use the actual Python helper, and consume it back in PHP."""
    from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

    php = resolve_php_binary()
    if not php:
        pytest.skip("PHP CLI required")
    modules = subprocess.check_output([php, "-m"], timeout=10).lower().splitlines()
    version = int(subprocess.check_output([php, "-r", "echo PHP_VERSION_ID;"], timeout=10))
    if version < 80100 or not {b"openssl", b"sodium", b"mbstring"}.issubset(modules):
        pytest.skip("PHP 8.1+ with OpenSSL, Sodium and mbstring required for the helper contract")
    script = Path(__file__).with_name("identity.php")
    with subprocess.Popen(
        [php, "-d", "zend.exception_ignore_args=1", str(script), "--helper-contract"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as receiver:
        try:
            assert receiver.stdout is not None
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    challenge = pool.submit(receiver.stdout.readline).result(timeout=10)
                except TimeoutError:
                    receiver.kill()
                    raise
            authorized.claim = json.loads(challenge)
            authorized.claims["nonce"] = authorized.claim["nonce"]
            authorized.run()
            endpoint, message = authorized.requests[-1]
            assert endpoint == app.PAIR and message["step"] == "send"
            body = json.dumps({"sealed": message["sealed"], "jwk": authorized.jwk}).encode()
            out, errors = receiver.communicate(body, timeout=10)
        finally:
            if receiver.poll() is None:
                receiver.kill()
        assert receiver.returncode == 0 and not errors
        assert out.strip() == b"Verified helper contract"


@pytest.mark.parametrize(
    "change",
    [
        {"iss": "https://auth.openai.com.invalid"},
        {"aud": "oaiapp_other"},
        {"aud": [CLIENT, "oaiapp_other"]},
        {"azp": "oaiapp_other"},
        {"sub": ""},
        {"sub": None},
        {"nonce": "wrong"},
        {"nonce": None},
        {"at_hash": "different-access-token"},
        {"nbf": "3"},
        {"exp": 1},
        {"iat": 1},
        {"iat": 9999999999},
    ],
)
def test_invalid_or_stale_id_token_never_reaches_site(authorized, change):
    authorized.claims.update(change)
    with pytest.raises(app.LoginError) as error:
        authorized.run()
    assert str(error.value) == app.UNVERIFIED
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS]


def test_substituted_key_fails_signature_validation(authorized):
    authorized.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(app.LoginError) as error:
        authorized.run()
    assert str(error.value) == app.UNVERIFIED
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS]


@pytest.mark.parametrize("change", [{"kid": "other"}, {"key_ops": ["sign"]}, {"use": "enc"}])
def test_unusable_jwks_stops_before_handoff(authorized, change):
    authorized.jwk.update(change)
    with pytest.raises(app.LoginError):
        authorized.run()
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS]


@pytest.mark.parametrize(
    "change",
    [
        {"scope": None},
        {"scope": "openid"},
        *(
            {"scope": " ".join(s for s in SCOPES.split() if s != missing)}
            for missing in SCOPES.split()
        ),
        {"scope": SCOPES + " unexpected"},
        {"access_token": "header\ninjection"},
        {"access_token": "sk-test-invalid"},
        {"earliest_refresh_at": -1},
        {"earliest_refresh_at": 9999999999},
        {"error": "raw-provider-error"},
        {"refresh_token": ""},
        {"expires_in": True},
        {"expires_in": 0},
        {"token_type": "Basic"},
        {"client_id": "oaiapp_other"},
    ],
)
def test_only_full_scope_and_valid_credentials_accepted(authorized, change):
    authorized.tokens.update(change)
    with pytest.raises(app.LoginError):
        authorized.run()
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN]


@pytest.mark.parametrize("stage", [app.TOKEN, app.JWKS, app.SENDING])
def test_late_cancellation_prevents_send_and_revokes_verified_session(
    authorized, monkeypatch, stage
):
    def request(url, data=None):
        response = authorized.request(url, data)
        if url == stage:
            authorized.stop.set()
        return response

    monkeypatch.setattr(app, "request_json", request)

    def cancel(message):
        if message == stage:
            authorized.stop.set()

    with pytest.raises(app.LoginError, match="Sessionen hos OpenAI har avslutats"):
        app.login(TICKET, authorized.stop, cancel)
    assert [url for url, _ in authorized.requests] == [
        app.PAIR,
        app.TOKEN,
        app.JWKS,
        app.DISCOVERY,
        app.REVOKE,
    ]
    assert authorized.requests[-1][1] == {
        "token": "fixture.refresh",
        "client_id": CLIENT,
        "token_type_hint": "refresh_token",
    }


@pytest.mark.parametrize(
    "change",
    [
        {"issuer": "https://example.invalid"},
        {"revocation_endpoint": "https://example.invalid/revoke"},
    ],
)
def test_revocation_discovery_must_match_fixed_destination(authorized, change):
    authorized.metadata.update(change)

    def cancel(message):
        if message == app.SENDING:
            authorized.stop.set()

    with pytest.raises(app.LoginError, match=app.CHECK_ACCESS):
        app.login(TICKET, authorized.stop, cancel)
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS, app.DISCOVERY]


def test_unverified_session_never_revoked_or_sent_on_cancel(authorized, monkeypatch):
    def request(url, data=None):
        if url == app.TOKEN:
            authorized.stop.set()
            authorized.claims["nonce"] = "wrong"
        return authorized.request(url, data)

    monkeypatch.setattr(app, "request_json", request)
    with pytest.raises(app.LoginError, match=app.CHECK_ACCESS):
        authorized.run()
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS]


def test_uncertain_exchange_or_delivery_gives_guidance_and_no_revocation(authorized, monkeypatch):
    def request(url, data=None):
        response = authorized.request(url, data)
        if url == app.TOKEN:
            authorized.stop.set()
            raise app.TemporaryFailure("fixture.refresh")
        return response

    monkeypatch.setattr(app, "request_json", request)
    with pytest.raises(app.LoginError, match=app.CHECK_ACCESS) as error:
        authorized.run()
    assert "fixture.refresh" not in str(error.value)
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN]


@pytest.mark.parametrize("status", [307, 400, 500, 503, 200])
def test_revocation_is_bounded_and_only_empty_success_counts(monkeypatch, status):
    factory = MagicMock()
    monkeypatch.setattr(http.client, "HTTPSConnection", factory)
    backoff = MagicMock()
    monkeypatch.setattr(time, "sleep", backoff)
    replies = []
    for _ in range(2):
        discovery = MagicMock(status=200)
        discovery.headers.get_content_type.return_value = "application/json"
        discovery.read.return_value = json.dumps(
            {
                "issuer": app.ISSUER,
                "revocation_endpoint": app.REVOKE,
            }
        ).encode()
        reply = MagicMock(status=status)
        reply.read.return_value = b"unexpected"
        replies.extend([discovery, reply])
    connection = factory.return_value
    connection.getresponse.return_value.__enter__.side_effect = replies
    assert not app.revoke_undelivered(CLIENT, "fixture.refresh")
    assert factory.call_count == (4 if status >= 500 else 2)
    assert backoff.call_count == int(status >= 500)
    assert all(call.kwargs["timeout"] <= 3 for call in factory.call_args_list)
    form = connection.request.call_args
    assert form.args == ("POST", "/api/accounts/oauth/revoke")
    assert form.kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert dict(parse_qsl(form.kwargs["body"].decode())) == {
        "client_id": CLIENT,
        "token_type_hint": "refresh_token",
        "token": "fixture.refresh",
    }


def test_revocation_recovers_once_after_network_failure(monkeypatch):
    factory = MagicMock()
    monkeypatch.setattr(http.client, "HTTPSConnection", factory)
    monkeypatch.setattr(time, "sleep", MagicMock())
    discovery = MagicMock(status=200)
    discovery.headers.get_content_type.return_value = "application/json"
    discovery.read.return_value = json.dumps(
        {
            "issuer": app.ISSUER,
            "revocation_endpoint": app.REVOKE,
        }
    ).encode()
    empty = MagicMock(status=200)
    empty.read.return_value = b""
    factory.return_value.getresponse.return_value.__enter__.side_effect = [
        discovery,
        TimeoutError(),
        discovery,
        empty,
    ]
    assert app.revoke_undelivered(CLIENT, "fixture.refresh")
    assert factory.call_count == 4
    time.sleep.assert_called_once()


def test_delivery_timeout_never_retries_or_revokes(authorized, monkeypatch):
    def request(url, data=None):
        response = authorized.request(url, data)
        if url == app.PAIR and data["step"] == "send":
            raise TimeoutError("fixture.refresh")
        return response

    monkeypatch.setattr(app, "request_json", request)
    with pytest.raises(app.LoginError, match=app.CHECK_ACCESS) as error:
        authorized.run()
    assert str(error.value) == app.UNCERTAIN
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS, app.PAIR]


def test_unconfirmed_delivery_is_not_reported_as_success_or_retried(authorized):
    authorized.receipt = 1
    with pytest.raises(app.LoginError) as error:
        authorized.run()
    assert str(error.value) == app.UNCERTAIN
    assert app.CHECK_ACCESS in str(error.value)
    assert [url for url, _ in authorized.requests] == [app.PAIR, app.TOKEN, app.JWKS, app.PAIR]


@pytest.mark.parametrize(
    ("url", "data", "method", "status"),
    [
        (app.PAIR, {"step": "claim", "ticket": TICKET}, "POST", 403),
        (app.PAIR, {"step": "send", "ticket": TICKET, "sealed": "test"}, "POST", 307),
        (app.TOKEN, {"code": AUTH_CODE}, "POST", 200),
        (app.JWKS, None, "GET", 200),
    ],
)
def test_direct_tls_no_proxy_redirect_or_get_credentials(monkeypatch, url, data, method, status):
    factory = MagicMock()
    monkeypatch.setenv("HTTPS_PROXY", "http://example.invalid")
    monkeypatch.setattr(http.client, "HTTPSConnection", factory)
    connection = factory.return_value
    reply = connection.getresponse.return_value.__enter__.return_value
    reply.status = status
    reply.headers.get_content_type.return_value = "application/json"
    reply.read.return_value = b'{"ok":true}'
    if status == 200:
        assert app.request_json(url, data) == {"ok": True}
    else:
        with pytest.raises(app.LoginError):
            app.request_json(url, data)
        reply.read.assert_not_called()
    factory.assert_called_once()
    assert factory.call_args.args == (urlsplit(url).hostname,)
    context = factory.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert context.keylog_filename is None
    connection.request.assert_called_once()
    assert connection.request.call_args.args == (
        method,
        url.removeprefix("https://" + urlsplit(url).hostname),
    )
    body = connection.request.call_args.kwargs["body"]
    if method == "GET":
        assert body is None
    elif url == app.TOKEN:
        assert dict(parse_qsl(body.decode())) == data
    else:
        assert json.loads(body) == data
    connection.close.assert_called_once()


def test_untrusted_destination_is_refused():
    with pytest.raises(app.LoginError):
        app.request_json("https://example.invalid/", {"step": "claim", "ticket": TICKET})


@pytest.mark.parametrize(
    ("status", "reply", "retry"),
    [
        (400, {"error": "invalid_grant", "error_description": AUTH_CODE}, True),
        (400, {"error": "invalid_grant", "refresh_token": "fixture.refresh"}, False),
        (401, {"error": "invalid_grant"}, False),
        (400, {"error": "invalid_client"}, False),
        (500, {"error": "invalid_grant"}, False),
    ],
)
def test_only_definitive_invalid_grant_can_offer_retry(status, reply, retry, monkeypatch):
    factory = MagicMock()
    monkeypatch.setattr(http.client, "HTTPSConnection", factory)
    response = factory.return_value.getresponse.return_value.__enter__.return_value
    response.status = status
    response.headers.get_content_type.return_value = "application/json"
    response.read.return_value = json.dumps(reply).encode()
    with pytest.raises(app.LoginError) as error:
        app.request_json(app.TOKEN, {"code": AUTH_CODE})
    assert isinstance(error.value, app.InvalidGrant) is retry
    assert AUTH_CODE not in str(error.value)
    factory.assert_called_once()


@pytest.mark.parametrize("registered", ["", CLIENT])
def test_explicit_retry_uses_new_wp_nonce_state_pkce_and_same_registration(
    registered, server, monkeypatch, tmp_path
):
    server.claim["client_id"] = registered
    requests, options, replies = [], [], []

    def request(url, data=None):
        requests.append((url, data))
        if url == app.TOKEN and len(options) == 1:
            raise app.InvalidGrant(app.RETRY)
        if url == app.PAIR and data["step"] == "claim":
            return {"success": True, "data": server.claim}
        return server.request(url, data)

    def browser(url):
        current = dict(parse_qsl(urlsplit(url).query))
        options.append(current)
        target = urlsplit(current["redirect_uri"])
        callback = {"state": current["state"], "code": AUTH_CODE + str(len(options))}
        if current["client_id"] == "dynamic_agent_client":
            callback["client_id"] = CLIENT
        path = target.path + "?" + urlencode(callback)
        replies.append(pool.submit(browser_request, target, path))

    monkeypatch.setattr(app, "request_json", request)
    monkeypatch.setattr(app, "open_browser", browser)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(app.RetryAvailable) as error:
            server.run()
        assert len(options) == 1 and len(requests) == 2
        assert CLIENT not in str(error.value) and AUTH_CODE not in str(error.value)
        server.claim["nonce"] = server.claims["nonce"] = "c" * 64
        app.login("a" * 32, server.stop, server.progress.append, error.value.retry)
        assert [reply.result(timeout=3) for reply in replies] == [200, 200]
    assert len(options) == 2
    first, second = options
    assert first["client_id"] == (registered or "dynamic_agent_client")
    assert second["client_id"] == CLIENT and "agent_name_hint" not in second
    assert first["ext_agent_host_id"] == second["ext_agent_host_id"]
    assert all(first[k] != second[k] for k in ("nonce", "state", "code_challenge"))
    assert [url for url, _ in requests] == [
        app.PAIR,
        app.TOKEN,
        app.PAIR,
        app.TOKEN,
        app.JWKS,
        app.PAIR,
    ]
    assert requests[1][1]["code"] != requests[3][1]["code"]
    assert requests[1][1]["code_verifier"] != requests[3][1]["code_verifier"]
    assert requests[-1][1]["ticket"] == "a" * 32
    assert all(CLIENT not in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_retry_limit_and_registration_binding(authorized, monkeypatch):
    retry = app.Retry(CLIENT, "", hashlib.sha256(NONCE.encode()).digest())

    def request(url, data=None):
        if url == app.TOKEN:
            raise app.InvalidGrant(app.RETRY)
        return {"success": True, "data": authorized.claim}

    monkeypatch.setattr(app, "request_json", request)
    for client, nonce in [("", NONCE), ("oaiapp_wrong", "c" * 64)]:
        authorized.claim.update(client_id=client, nonce=nonce)
        with pytest.raises(app.LoginError, match="ogiltig"):
            app.login(TICKET, authorized.stop, authorized.progress.append, retry)
    authorized.claim.update(client_id="", nonce="c" * 64)
    with pytest.raises(app.LoginError) as error:
        app.login(TICKET, authorized.stop, authorized.progress.append, retry)
    assert not isinstance(error.value, app.RetryAvailable)


def test_packaged_self_check_is_offline_and_stateless(monkeypatch, tmp_path, capsys):
    gui = MagicMock()
    monkeypatch.setattr(app, "main", gui)
    assert app.self_check() == 0
    gui.assert_called_once_with(hidden=True)
    gui.side_effect = RuntimeError("internal detail")
    assert app.self_check() == 1
    assert not list(tmp_path.iterdir())
    assert capsys.readouterr() == ("", "")
