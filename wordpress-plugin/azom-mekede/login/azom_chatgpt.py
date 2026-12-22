"""Local Windows sign-in for the administrator's own AZOM Produktstudio server.

OpenAI's direct public client flow and self-hosted VM handoff:
https://developers.openai.com/siwc/token-sharing-open-source/sign-in
https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms
Only this computer's opaque installation ID survives the process.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import queue
import re
import secrets
import socket
import socketserver
import ssl
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import jwt
from nacl.public import PublicKey, SealedBox

APP = "AZOM Produktstudio"
SETTINGS = "https://azom.dk/wp-admin/admin.php?page=azom-mekede&tab=settings#mk-chatgpt"
PAIR = "https://azom.dk/wp-admin/admin-post.php?action=azmk_pair"
ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
JWKS = ISSUER + "/.well-known/jwks.json"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
REVOKE = ISSUER + "/api/accounts/oauth/revoke"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
CLIENT_ID = re.compile(r"oaiapp_[A-Za-z0-9_-]{1,200}")
LOOPBACK = "127.0.0.1"
CALLBACK = "/auth/callback"

NEW_CODE = "Hämta en ny engångskod i WordPress och försök igen."
INVALID_CODE = "Koden är ogiltig, använd eller för gammal. " + NEW_CODE
CHECK_ACCESS = "Kontrollera appens åtkomst i ChatGPT-inställningarna."
UNVERIFIED = "Inloggningen kunde inte verifieras. " + CHECK_ACCESS + " " + NEW_CODE
STOPPED = "Inloggningen avbröts. " + NEW_CODE
SENDING = "Skickar den krypterade inloggningen till azom.dk …"
UNCERTAIN = "Kontrollera i WordPress om inloggningen kom fram. " + CHECK_ACCESS
RETRY = "OpenAI avvisade inloggningen. Hämta en ny kod för samma konto i WordPress och försök igen."


class LoginError(Exception):
    """Only fixed, locally written Swedish messages may reach the window."""


class InvalidGrant(LoginError):
    """A definitive authorization-code rejection, never a transport or refresh error."""


class TemporaryFailure(LoginError):
    """Only session revocation may retry a temporary failure."""


@dataclass(frozen=True, repr=False)
class Retry:
    """Keep the issued registration in memory. Never retain the rejected grant or ticket."""

    client: str
    original: str
    previous_nonce_hash: bytes


class RetryAvailable(LoginError):
    def __init__(self, retry: Retry):
        super().__init__(RETRY)
        self.retry = retry


def normalize_ticket(value: str) -> str:
    ticket = re.sub(r"[\s-]", "", value).lower()
    if not re.fullmatch("[0-9a-f]{32}", ticket):
        raise LoginError("Klistra in hela engångskoden från azom.dk. Den har 32 tecken.")
    return ticket


def host_id() -> str:
    path = Path(os.environ["LOCALAPPDATA"]) / "AZOM" / "Produktstudio" / "host-id"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="ascii") as output:
                output.write(uuid.uuid4().urn)
        except FileExistsError:
            pass
        value = path.read_text(encoding="ascii").strip()
        identifier = uuid.UUID(value)
        if identifier.version == 4 and identifier.urn == value:
            return value
    except (OSError, ValueError):
        pass
    raise LoginError("Det gick inte att läsa eller spara datorns installations-id.")


def request_json(url: str, data: dict | None = None) -> dict:
    """One direct HTTPS request. Never follow redirects, use a proxy or trace TLS keys."""
    if url not in (PAIR, TOKEN, JWKS, DISCOVERY, REVOKE) or (url in (JWKS, DISCOVERY)) != (
        data is None
    ):
        raise LoginError(UNVERIFIED)
    dest = urlsplit(url)
    path = dest.path + ("?" + dest.query if dest.query else "")
    headers = {"Accept": "application/json", "Cache-Control": "no-store"}
    body = None
    if url == PAIR:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    elif url in (TOKEN, REVOKE):
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(data).encode()
    # Avoid create_default_context's optional SSLKEYLOGFILE diagnostics.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    timeout = 3 if url in (DISCOVERY, REVOKE) else 15
    conn = http.client.HTTPSConnection(dest.hostname, context=context, timeout=timeout)
    try:
        conn.request("GET" if body is None else "POST", path, body=body, headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                if 500 <= response.status <= 599:
                    raise TemporaryFailure(UNVERIFIED)
                if (
                    url == TOKEN
                    and response.status == 400
                    and response.headers.get_content_type() == "application/json"
                ):
                    raw = response.read(8193)
                    error = json.loads(raw.decode("utf-8")) if len(raw) <= 8192 else None
                    if (
                        isinstance(error, dict)
                        and error.get("error") == "invalid_grant"
                        and not {"access_token", "refresh_token", "id_token"}.intersection(error)
                    ):
                        raise InvalidGrant(RETRY)
                if url == PAIR and response.status in (400, 401, 403, 409, 410):
                    raise LoginError(INVALID_CODE)
                raise LoginError(
                    "azom.dk svarade inte som väntat. " + NEW_CODE if url == PAIR else UNVERIFIED
                )
            if url == REVOKE:
                if response.read(1) != b"":
                    raise LoginError(UNVERIFIED)
                return {}
            raw = response.read(131073)
            if len(raw) > 131072 or response.headers.get_content_type() != "application/json":
                raise LoginError(UNVERIFIED)
            result = json.loads(raw.decode("utf-8"))
            if not isinstance(result, dict):
                raise LoginError(UNVERIFIED)
            return result
    except (OSError, http.client.HTTPException):
        raise TemporaryFailure(
            "Kontrollera internetanslutningen och datorns klocka. " + NEW_CODE
        ) from None
    except (ValueError, RecursionError):
        raise LoginError(UNVERIFIED) from None
    finally:
        conn.close()


def revoke_undelivered(client: str, refresh: str) -> bool:
    """Only for a verified session before any attempt to post ciphertext to WordPress."""
    for attempt in range(2):
        try:
            metadata = request_json(DISCOVERY)
            if metadata.get("issuer") != ISSUER or metadata.get("revocation_endpoint") != REVOKE:
                return False
            return (
                request_json(
                    REVOKE,
                    {
                        "client_id": client,
                        "token_type_hint": "refresh_token",
                        "token": refresh,
                    },
                )
                == {}
            )
        except TemporaryFailure:
            if attempt == 0:
                time.sleep(0.35)
        except Exception:
            return False
    return False


def site_request(**data) -> dict:
    reply = request_json(PAIR, data)
    if reply.get("success") is not True or not isinstance(reply.get("data"), dict):
        raise LoginError(INVALID_CODE)
    return reply["data"]


@dataclass(frozen=True, repr=False)
class Pairing:
    public_key: PublicKey
    nonce: str
    client_id: str
    expires_at: int

    @classmethod
    def claim(cls, ticket: str) -> Pairing:
        response = site_request(step="claim", ticket=ticket)
        try:
            key = PublicKey(base64.b64decode(response["public_key"], validate=True))
            nonce, client = response["nonce"], response["client_id"]
            expiry = response["expires_at"]
            if (
                re.fullmatch("[a-f0-9]{64}", nonce)
                and (client == "" or CLIENT_ID.fullmatch(client))
                and type(expiry) is int
                and expiry > time.time()
            ):
                return cls(key, nonce, client, expiry)
        except (ValueError, KeyError, TypeError):
            pass
        raise LoginError(INVALID_CODE)

    def check(self, stop: threading.Event) -> None:
        if stop.is_set():
            raise LoginError(STOPPED)
        if self.expires_at <= time.time():
            raise LoginError(INVALID_CODE)


def open_browser(url: str) -> None:
    try:
        os.startfile(url)
    except OSError:
        raise LoginError("Det gick inte att öppna din standardwebbläsare.") from None


def check_scopes(value: str) -> None:
    if not isinstance(value, str) or set(value.split(" ")) != set(SCOPES.split()):
        raise LoginError("ChatGPT gav inte alla behörigheter som behövs. " + CHECK_ACCESS)


class Loopback(socketserver.TCPServer):
    """A single synchronous consumer accepts at most one matching response."""

    timeout = 0.25
    result: tuple[str, str] | LoginError | None = None

    def __init__(self, client: str):
        self.client = client
        self.state = secrets.token_urlsafe(32)
        super().__init__((LOOPBACK, 0), Callback)
        self.host = f"{LOOPBACK}:{self.server_address[1]}"
        self.uri = f"http://{self.host}{CALLBACK}"

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # A dropped or malformed browser connection must never produce a traceback.
        pass

    def accept_callback(self, target: str) -> bool:
        if self.result is not None or not target.startswith(CALLBACK + "?") or "#" in target:
            return False
        try:
            pairs = parse_qsl(
                target.partition("?")[2],
                strict_parsing=True,
                keep_blank_values=True,
                max_num_fields=16,
                errors="strict",
            )
        except ValueError:
            return False
        values = dict(pairs)
        state = values.get("state", "")
        if len(pairs) != len(values) or not secrets.compare_digest(
            state.encode(), self.state.encode()
        ):
            return False
        if "error" in values:
            self.result = LoginError(STOPPED if values["error"] == "access_denied" else UNVERIFIED)
            return True
        client = values.get("client_id", self.client)
        code = values.get("code", "")
        if (
            not CLIENT_ID.fullmatch(client)
            or (self.client and self.client != client)
            or not re.fullmatch(r"[!-~]{1,4096}", code)
            or values.get("iss", ISSUER) != ISSUER
            or {"access_token", "id_token", "refresh_token"}.intersection(values)
        ):
            self.result = LoginError(UNVERIFIED)
        else:
            self.result = (client, code)
        return True


class Callback(BaseHTTPRequestHandler):
    server: Loopback
    timeout = 1

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.reply(False)

    def do_GET(self):
        valid = (
            self.client_address[0] == LOOPBACK
            and self.headers.get_all("Host") == [self.server.host]
            and self.requestline == f"GET {self.path} {self.request_version}"
            and self.server.accept_callback(self.path)
        )
        self.reply(valid)

    def reply(self, valid: bool):
        # Erase the one-use authorization code from the browser's current history entry.
        script = "history.replaceState(null,'','/auth/callback')"
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        heading = "Gå tillbaka till AZOM Produktstudio" if valid else "Ogiltig inloggningslänk"
        body = (
            f'<!doctype html><html lang="sv"><meta charset="utf-8"><title>{APP}</title>'
            f"<script>{script}</script><h1>{heading}</h1>"
            "<p>Du kan stänga den här fliken. Fortsätt i programmet på datorn.</p></html>"
        ).encode()
        self.send_response_only(200 if valid else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'sha256-{digest}'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(body)


def authorize(pair: Pairing, installation: str, stop: threading.Event) -> dict:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    with Loopback(pair.client_id) as listener:
        options = {
            "client_id": pair.client_id or "dynamic_agent_client",
            "ext_agent_host_id": installation,
            "response_type": "code",
            "redirect_uri": listener.uri,
            "scope": SCOPES,
            "resource": RESOURCE,
            "state": listener.state,
            "nonce": pair.nonce,
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        }
        if not pair.client_id:
            options["agent_name_hint"] = APP
        pair.check(stop)
        open_browser(AUTHORIZE + "?" + urlencode(options))
        while listener.result is None:
            pair.check(stop)
            listener.handle_request()
        if isinstance(listener.result, LoginError):
            raise listener.result
        client, code = listener.result
        return {
            "grant_type": "authorization_code",
            "client_id": client,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": listener.uri,
            "resource": RESOURCE,
        }


def verify_identity(token: str, access: str, client: str, nonce: str, started: int) -> None:
    """Only OpenAI's current HTTPS signing keys can attest to this registration."""
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    if (
        header.get("alg") != "RS256"
        or not isinstance(kid, str)
        or not re.fullmatch(r"[!-~]{1,256}", kid)
        or {"jku", "jwk", "x5u", "b64", "crit"}.intersection(header)
    ):
        raise LoginError(UNVERIFIED)
    keys = [
        key for key in request_json(JWKS)["keys"] if isinstance(key, dict) and key.get("kid") == kid
    ]
    if len(keys) != 1:
        raise LoginError(UNVERIFIED)
    jwk = keys[0]
    operations = jwk.get("key_ops", ["verify"])
    if (
        jwk.get("kty") != "RSA"
        or jwk.get("use", "sig") != "sig"
        or jwk.get("alg", "RS256") != "RS256"
        or "d" in jwk
        or not isinstance(operations, list)
        or "verify" not in operations
    ):
        raise LoginError(UNVERIFIED)
    key = jwt.algorithms.RSAAlgorithm.from_jwk(jwk)
    if not 2048 <= key.key_size <= 8192:
        raise LoginError(UNVERIFIED)
    claims = jwt.decode(
        token,
        key,
        algorithms=["RS256"],
        issuer=ISSUER,
        audience=client,
        options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]},
    )
    if (
        claims["iss"] != ISSUER
        or claims["aud"] not in (client, [client])
        or claims.get("azp", client) != client
        or not isinstance(claims["sub"], str)
        or not re.fullmatch(r"[!-~]{1,255}", claims["sub"])
        or not isinstance(claims["nonce"], str)
        or not secrets.compare_digest(claims["nonce"].encode(), nonce.encode())
        or type(claims["exp"]) is not int
        or type(claims["iat"]) is not int
        or type(claims.get("nbf", 0)) is not int
        or claims["iat"] < started - 60
    ):
        raise LoginError(UNVERIFIED)
    if "at_hash" in claims:
        # OIDC's optional RS256 access-token binding uses the first half of SHA-256.
        expected = base64.urlsafe_b64encode(hashlib.sha256(access.encode()).digest()[:16]).rstrip(
            b"="
        )
        if not isinstance(claims["at_hash"], str) or not secrets.compare_digest(
            claims["at_hash"].encode(), expected
        ):
            raise LoginError(UNVERIFIED)


def exchange_and_seal(
    pair: Pairing, grant: dict, started: int, stop: threading.Event, progress: Callable[[str], None]
) -> str:
    """Keep the plaintext confined to the exchange. WordPress owns all subsequent refreshes."""
    client = grant["client_id"]
    response = request_json(TOKEN, grant)
    # Even on cancellation, authenticate the returned session before attempting revocation.
    check_scopes(response.get("scope"))
    if (
        "error" in response
        or response.get("client_id", client) != client
        or not isinstance(response.get("token_type"), str)
        or response["token_type"].lower() != "bearer"
        or type(response.get("expires_in")) is not int
        or not 0 < response["expires_in"] <= 3600
    ):
        raise LoginError(UNVERIFIED)
    record = {
        "client_id": client,
        "nonce": pair.nonce,
        "token_type": "Bearer",
        "scope": response["scope"],
        "expires_in": response["expires_in"],
    }
    for field in ("access_token", "refresh_token", "id_token"):
        value = response.get(field)
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"[!-~]{1,32768}", value)
            or value.lower().startswith("sk-")
        ):
            raise LoginError(UNVERIFIED)
        record[field] = value
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]{8,}={0,2}", record["access_token"]):
        raise LoginError(UNVERIFIED)
    if "earliest_refresh_at" in response:
        earliest = response["earliest_refresh_at"]
        if type(earliest) is not int or not 0 <= earliest <= time.time() + record["expires_in"]:
            raise LoginError(UNVERIFIED)
        record["earliest_refresh_at"] = earliest
    verify_identity(record["id_token"], record["access_token"], client, pair.nonce, started)
    try:
        pair.check(stop)
        message = json.dumps(record).encode("utf-8")
        if len(message) > 65536:  # Pairing::validate() enforces this plaintext limit.
            raise LoginError(UNVERIFIED)
        sealed = base64.b64encode(SealedBox(pair.public_key).encrypt(message)).decode("ascii")
        progress(SENDING)
        pair.check(stop)
        return sealed
    except Exception:
        # A session may have been issued even if the user cancelled during the exchange.
        if revoke_undelivered(client, record["refresh_token"]):
            raise LoginError(
                "Inloggningen avbröts. Sessionen hos OpenAI har avslutats. " + NEW_CODE
            ) from None
        raise LoginError(
            "Det gick inte att bekräfta att sessionen avslutats. " + CHECK_ACCESS
        ) from None


def login(
    value: str, stop: threading.Event, progress: Callable[[str], None], retry: Retry | None = None
) -> None:
    ticket = normalize_ticket(value)
    if stop.is_set():
        raise LoginError(STOPPED)
    installation = host_id()
    progress("Kontrollerar engångskoden hos azom.dk …")
    pair = Pairing.claim(ticket)
    pair.check(stop)
    if retry is not None:
        # The site pins each nonce to a one-time ticket. Another OAuth attempt requires
        # a new WordPress code for the same registration as well as fresh state and PKCE.
        if (
            pair.client_id != retry.original
            or not CLIENT_ID.fullmatch(retry.client)
            or (pair.client_id and retry.client != pair.client_id)
            or hashlib.sha256(pair.nonce.encode()).digest() == retry.previous_nonce_hash
        ):
            raise LoginError(INVALID_CODE)
        pair = replace(pair, client_id=retry.client)
    started = int(time.time())
    progress("Logga in hos OpenAI i webbläsaren. Låt det här fönstret vara öppet.")
    grant = authorize(pair, installation, stop)
    pair.check(stop)
    progress("Kontrollerar inloggningen hos OpenAI …")
    pair.check(stop)
    try:
        sealed = exchange_and_seal(pair, grant, started, stop, progress)
    except InvalidGrant:
        pair.check(stop)
        if retry is None:
            retained = Retry(
                grant["client_id"], pair.client_id, hashlib.sha256(pair.nonce.encode()).digest()
            )
            raise RetryAvailable(retained) from None
        raise LoginError(UNVERIFIED) from None
    except TemporaryFailure:
        raise LoginError(UNVERIFIED) from None
    except LoginError:
        raise
    except Exception:
        # Crypto and parser errors can contain fragments of untrusted input.
        raise LoginError(UNVERIFIED) from None
    del grant
    # Delivery is a one-way boundary. Never revoke or retry if the outcome is uncertain.
    try:
        receipt = site_request(step="send", ticket=ticket, sealed=sealed)
    except Exception:
        raise LoginError(UNCERTAIN) from None
    if receipt.get("received") is not True:
        raise LoginError(UNCERTAIN)


def main(*, hidden: bool = False) -> None:
    import tkinter as tk
    from tkinter import font, ttk

    class LoginWindow(tk.Tk):
        def readprofile(self, baseName, className):
            # Tk's default runs profile scripts from HOME or the current directory.
            pass

    root = LoginWindow()
    if hidden:
        root.withdraw()
    root.title(f"{APP} · azom.dk")
    root.configure(bg="white")
    ink, muted, green, warning = "#172a32", "#546671", "#16533d", "#8e3c18"
    normal = font.Font(family="Segoe UI", size=10)
    bold = ("Segoe UI", 10, "bold")
    wrap = normal.measure("0" * 53)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TButton", font=bold, background="#f5f8f8", foreground=ink, padding=(12, 8))
    style.configure("Primary.TButton", background="#141414", foreground="white", padding=(12, 11))
    style.map(
        "Primary.TButton",
        background=[("disabled", "#dce3e5"), ("active", "#343434")],
        foreground=[("disabled", muted)],
    )
    style.configure("TEntry", padding=8)
    tk.Label(
        root,
        text=APP,
        font=bold,
        bg=green,
        fg="white",
        anchor="w",
        padx=26,
        pady=13,
    ).pack(fill="x")
    pane = tk.Frame(root, bg="white", padx=26, pady=20)
    pane.pack(fill="both", expand=True)

    def label(text: str, *, face=normal, color=muted, **options):
        return tk.Label(
            pane,
            text=text,
            font=face,
            fg=color,
            bg="white",
            wraplength=wrap,
            anchor="w",
            justify="left",
            **options,
        )

    label("Koppla ChatGPT till azom.dk", face=("Segoe UI", 17, "bold"), color=ink).pack(fill="x")
    label(
        "Använd bara en kod som du själv har skapat i Produktstudions inställningar. "
        "När du loggar in hos OpenAI skickas din inloggning krypterad till azom.dk."
    ).pack(fill="x", pady=(6, 16))
    label("Engångskod från WordPress", face=bold, color=ink).pack(fill="x")
    row = tk.Frame(pane, bg="white")
    row.pack(fill="x", pady=(5, 0))
    entry = ttk.Entry(row, font=normal, show="•", exportselection=False)
    entry.pack(side="left", fill="x", expand=True)

    def paste():
        entry.delete(0, "end")
        entry.event_generate("<<Paste>>")
        entry.focus_set()

    paste_button = ttk.Button(row, text="Klistra in", command=paste)
    paste_button.pack(side="right", padx=(8, 0))
    status = label("Nästa steg öppnar OpenAI i din webbläsare.", height=4)
    status.pack(fill="x", pady=6)
    controls = tk.Frame(pane, bg="white")
    controls.pack(fill="x")
    events = queue.SimpleQueue()
    stop = threading.Event()
    sending = threading.Event()
    handoff = threading.Lock()
    busy = False
    pending_retry = None

    def progress(text: str):
        if text == SENDING:
            # Atomically close the cancellation window before the worker's last stop check.
            with handoff:
                if stop.is_set():
                    return
                sending.set()
        events.put(("progress", text))

    def worker(ticket: str, retry: Retry | None):
        try:
            login(ticket, stop, progress, retry)
        except RetryAvailable as error:
            events.put(("retry", error.retry))
        except LoginError as error:
            events.put(("error", str(error)))
        except Exception:
            events.put(("error", "Det gick inte att slutföra inloggningen. " + NEW_CODE))
        else:
            events.put(
                (
                    "done",
                    "Inloggningen har nått azom.dk. Gå tillbaka till samma WordPress-flik där du "
                    "skapade koden. Kontrollera uppgifterna och välj Bekräfta kontot där.",
                )
            )

    def update():
        nonlocal busy, pending_retry
        while not events.empty():
            action, text = events.get()
            if action == "retry":
                pending_retry = text
                action, text = "error", RETRY
            status.configure(text=text, fg=warning if action == "error" else green)
            if action == "progress":
                if text == SENDING:
                    close.configure(state="disabled")
                continue
            busy = False
            close.configure(text="Stäng", state="normal")
            primary.configure(state="normal")
            if action == "done":
                # The pending attempt belongs to the original WP session. The default
                # browser may use another profile, so send the operator back to their tab.
                primary.configure(text="Stäng hjälpen", command=cancel)
                close.pack_forget()
                link.pack_forget()
                primary.focus_set()
            else:
                primary.configure(text="Försök igen med ChatGPT")
                for widget in (entry, paste_button, link):
                    widget.configure(state="normal")
                entry.focus_set()
        if busy:
            root.after(80, update)

    def start():
        nonlocal busy, pending_retry
        if busy:
            return
        try:
            ticket = normalize_ticket(entry.get())
        except LoginError as error:
            status.configure(text=str(error), fg=warning)
            entry.selection_range(0, "end")
            entry.focus_set()
            return
        busy = True
        stop.clear()
        sending.clear()
        entry.delete(0, "end")
        for widget in (entry, paste_button, primary, link):
            widget.configure(state="disabled")
        close.configure(text="Avbryt")
        retry, pending_retry = pending_retry, None
        threading.Thread(target=worker, args=(ticket, retry), daemon=True).start()
        root.after(80, update)

    def cancel():
        if not busy:
            root.destroy()
        elif not close.instate(["disabled"]):
            with handoff:
                if sending.is_set():
                    return
                stop.set()
            close.configure(state="disabled")
            status.configure(text="Avbryter inloggningen …", fg=muted)

    def settings():
        try:
            open_browser(SETTINGS)
        except LoginError:
            status.configure(
                text="Öppna Produktstudions inställningar på azom.dk i din webbläsare.", fg=warning
            )

    primary = ttk.Button(
        controls, text="Fortsätt med ChatGPT", style="Primary.TButton", command=start
    )
    primary.pack(side="left", fill="x", expand=True)
    close = ttk.Button(controls, text="Stäng", command=cancel)
    close.pack(side="right", padx=(8, 0))
    link = tk.Button(
        pane,
        text="Öppna inställningarna i WordPress",
        command=settings,
        bg="white",
        fg=green,
        font=("Segoe UI", 10, "underline"),
        cursor="hand2",
        relief="flat",
    )
    link.pack(pady=(8, 0))
    ttk.Separator(pane).pack(fill="x", pady=(14, 10))
    label(
        "ChatGPT-planen kan användas för produkttext och bildtolkning. "
        "Bildgenerering ingår inte i den här kopplingen."
    ).pack(fill="x")
    root.protocol("WM_DELETE_WINDOW", cancel)
    root.bind("<Escape>", lambda event: cancel())
    entry.bind("<Return>", lambda event: primary.invoke())
    entry.focus_set()
    root.resizable(False, False)
    if hidden:
        root.update_idletasks()
        root.destroy()
        return
    root.mainloop()


def self_check() -> int:
    """Test packaged libraries and the hidden UI without accessing the network or user data."""
    try:
        from cryptography.hazmat.primitives.asymmetric import rsa
        from nacl.public import PrivateKey

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        check = {"sub": "self-check"}
        sample = jwt.encode(check, key, algorithm="RS256")
        box = PrivateKey.generate()
        sealed = SealedBox(box.public_key).encrypt(sample.encode())
        decoded = SealedBox(box).decrypt(sealed)
        if jwt.decode(decoded, key.public_key(), algorithms=["RS256"]) != check:
            return 1
        main(hidden=True)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-check"]:
        raise SystemExit(self_check())
    if sys.argv[1:]:
        raise SystemExit(2)
    main()
