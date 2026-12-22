"""Headless rendering of a bounded in-memory site in two fresh, offline contexts.

The subprocess owns Playwright, the renderer and its disposable user profile.
No repository file is imported and no URL or browser argument comes from a model.
The synthetic origin serves selected static assets or a disposable Docker application.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

_VIEWS = ((1280, 800), (390, 844))
_ORIGIN = "https://agent.invalid"
_LIMIT = 16 * 1024 * 1024
_TYPES = {
    "html": "text/html; charset=utf-8",
    "htm": "text/html; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "mjs": "text/javascript; charset=utf-8",
    "json": "application/json",
    "svg": "image/svg+xml",
    "gif": "image/gif",
    "ico": "image/x-icon",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "avif": "image/avif",
    "webp": "image/webp",
    "woff": "font/woff",
    "woff2": "font/woff2",
    "ttf": "font/ttf",
}
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; worker-src 'none'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; sandbox allow-scripts allow-same-origin"
    ),
    "Referrer-Policy": "no-referrer",
    "X-DNS-Prefetch-Control": "off",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}
_FLAGS = [
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-extensions",
    "--disable-sync",
    "--disable-breakpad",
    "--no-pings",
    "--mute-audio",
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--proxy-server=http://proxy.invalid:9",
    "--proxy-bypass-list=<-loopback>",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]


def _media(path: str) -> str | None:
    if (
        not isinstance(path, str)
        or not 1 <= len(path) <= 480
        or not path.isprintable()
        or any(c in path for c in "\\:?#%")
        or any(
            not part or part.startswith(".") or part.endswith((" ", "."))
            for part in path.split("/")
        )
    ):
        return None
    name = path.rsplit("/", 1)[-1].lower()
    if name in {"auth.json", "secrets.json", "credentials.json"} or "." not in name:
        return None
    return _TYPES.get(name.rsplit(".", 1)[-1])


def _bundle(files: dict[str, bytes], page: str) -> dict[str, str] | None:
    if not isinstance(files, dict) or len(files) > 30_000 or _media(page) != _TYPES["html"]:
        return None
    if not files.get(page):
        return None
    bundle = {}
    total = 0
    for name, body in files.items():
        if not _media(name):
            continue
        if not isinstance(body, bytes) or len(body) > 4 * 1024 * 1024:
            return None
        total += len(body)
        if total > _LIMIT or len(bundle) >= 1024:
            return None
        bundle[name] = base64.b64encode(body).decode("ascii")
    return bundle


class _Site:
    """One document per viewport. Never continue a request to the network."""

    def __init__(self, bundle, page, app=None, *, forms=False):
        self.navigation = ("GET", page)
        self.documents = 0
        self.responses = 0
        self.json_checks = 0
        self.locations = 0
        self.headers = _HEADERS
        if forms:
            policy = (
                _HEADERS["Content-Security-Policy"]
                .replace("form-action 'none'", "form-action 'self'")
                .replace("sandbox allow-scripts", "sandbox allow-forms allow-scripts")
            )
            self.headers = {**_HEADERS, "Content-Security-Policy": policy}
        self.app = app
        self.app_requests = 0
        self.app_errors = 0
        self.bundle = bundle
        self.page = page
        self.document = False
        self.blocked = 0
        self.broken = 0
        self.errors = 0
        self.requests = 0

    def error(self, _):
        self.errors += 1

    def reject_socket(self, socket):
        self.blocked += 1
        socket.close(code=1008)

    def console(self, message):
        if message.type != "error":
            return
        # Chrome's automatic tab icon request can bypass route interception.
        # Offline mode blocks it even for a document that never requests an icon.
        if (
            message.location.get("url") == _ORIGIN + "/favicon.ico"
            and "favicon.ico" not in self.bundle
            and message.text == "Failed to load resource: net::ERR_INTERNET_DISCONNECTED"
        ):
            return
        if "content security policy" in message.text.lower():
            self.blocked += 1
        else:
            self.errors += 1

    def _dynamic(self, route, request, url, document):
        # The container has no published port. Never continue a request, forward
        # cookies or let a redirect pick a new origin for a privileged HTTP client.
        if (
            self.requests > 128
            or (url.scheme, url.netloc) != ("https", "agent.invalid")
            or request.method not in ("GET", "POST", "HEAD")
            or (
                request.method == "POST"
                and request.resource_type not in ("fetch", "xhr", "document")
            )
            or (document and (self.navigation != (request.method, url.path) or url.query))
        ):
            self.blocked += 1
            route.abort("blockedbyclient")
            return
        if document:
            # One request per declared navigation. An unsolicited reload cannot reuse it.
            self.navigation = None
        if url.path == "/favicon.ico" and request.resource_type == "other":
            route.fulfill(status=204, headers=_HEADERS)
            return
        target = url.path + ("?" + url.query if url.query else "")
        data = request.post_data_buffer or b""
        if len(data) > 65536 or len(target) > 2048:
            self.blocked += 1
            route.abort("blockedbyclient")
            return
        try:
            status, mime, body = self.app.request(
                request.method,
                target,
                body=data,
                content_type=request.headers.get("content-type", "") if data else "",
            )
            if not isinstance(status, int) or not (200 <= status < 300 or 400 <= status <= 599):
                raise ValueError
            if document and mime.partition(";")[0].strip().lower() != "text/html":
                raise ValueError
        except Exception:
            self.app_errors += 1
            route.abort("failed")
            return
        self.app_requests += 1
        if document:
            self.document = True
            self.documents += 1
            self.page = url.path
        if status >= 400:
            self.app_errors += 1
        route.fulfill(status=status, content_type=mime, headers=self.headers, body=body)

    def route(self, route):
        request = route.request
        self.requests += 1
        url = urlsplit(request.url)
        path = unquote(url.path[1:])
        document = request.resource_type == "document"
        if self.app is not None:
            self._dynamic(route, request, url, document)
            return
        if (
            self.requests > 256
            or request.method != "GET"
            or (url.scheme, url.netloc) != ("https", "agent.invalid")
            or not _media(path)
            or (document and (self.document or path != self.page))
        ):
            self.blocked += 1
            route.abort("blockedbyclient")
            return
        if path not in self.bundle:
            if path == "favicon.ico" and request.resource_type == "other":
                route.fulfill(status=204, headers=_HEADERS)
                return
            self.broken += 1
            route.fulfill(status=404, headers=_HEADERS)
            return
        if document:
            self.document = True
        route.fulfill(
            status=200,
            headers=_HEADERS,
            content_type=_media(path),
            body=base64.b64decode(self.bundle[path], validate=True),
        )


# Run the DOM probe in a separate JS world so page scripts cannot replace its APIs.
_PROBE = """(() => {
    const doc = document.documentElement;
    const rects = Array.from(document.querySelectorAll('main,body,section,article,div,p,span,img,svg,canvas,video,input,button'));
    const visible = rects.some(el => {
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return rect.width > 0 && rect.height > 0 && rect.top < innerHeight && rect.bottom > 0 &&
            rect.left < innerWidth && rect.right > 0 && style.visibility === 'visible' &&
            Number(style.opacity) > 0;
    });
    const broken = Array.from(document.images).filter(el => (el.src || el.srcset) &&
        (el.complete || el.loading !== 'lazy') && el.naturalWidth === 0).length;
    return {visible, broken, overflow: Math.max(doc.scrollWidth,document.body.scrollWidth) > innerWidth + 1};
})()"""


def valid_app_page(page):
    return (
        isinstance(page, str)
        and len(page) <= 192
        and bool(
            re.fullmatch(
                r"/(?:[A-Za-z0-9_][A-Za-z0-9_-]{0,62}/){0,7}(?:[A-Za-z0-9_][A-Za-z0-9_-]{0,62})?",
                page,
            )
        )
    )


def _response_target(target):
    """Match a complete fetch URL. Only small, synthetic filters can enter a plan."""
    path, marker, query = target.partition("?")
    if len(target) > 192 or not valid_app_page(path):
        return False
    if not marker:
        return True
    pairs = query.split("&")
    if len(pairs) > 4 or re.search(
        r"\d{5}|secret|token|key|password|passwd|auth|bearer|session|cookie|email|phone|signature",
        query,
        re.I,
    ):
        return False
    keys = set()
    for pair in pairs:
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,20}=[a-zA-Z0-9][a-zA-Z0-9_-]{0,19}", pair):
            return False
        keys.add(pair.partition("=")[0].lower())
    return len(keys) == len(pairs)


_ELEMENT = re.compile(
    r"(?P<action>click|visible|hidden|checked|unchecked|press|fill|text|select|follow|submit) "
    r"(?:"
    r"(?P<id>#[A-Za-z][A-Za-z0-9_-]{0,63})"
    r"|(?P<role>label|button|checkbox|combobox|heading|link|radio|searchbox|spinbutton|"
    r'status|switch|tab|textbox)="(?P<name>[\w][\w .!?+-]{0,47})"'
    r")(?: (?P<value>.+))?"
)
_UNSAFE_LITERAL = re.compile(r"\d{5}|://|\b[\w-]+\.[a-z]{2,}\b", re.I)


def _element_step(step, *, dynamic=False):
    """Parse once per lookup so validation and execution use the same grammar."""
    match = _ELEMENT.fullmatch(step)
    if not match:
        return None
    action, value, name = match["action"], match["value"], match["name"]
    # Playwright normalizes whitespace in accessible names. Require the exact
    # normalized spelling here, with no user-provided pattern or selector.
    if name and (name.endswith(" ") or "  " in name or _UNSAFE_LITERAL.search(name)):
        return None
    if action in ("follow", "submit"):
        valid = dynamic and valid_app_page(value)
    elif action == "press":
        valid = value in ("Enter", "Escape", "Tab", "Space", "ArrowDown", "ArrowUp")
    elif action in ("fill", "text", "select"):
        valid = re.fullmatch(r"[\w][\w .!?+-]{0,47}", value or "") and not _UNSAFE_LITERAL.search(
            step
        )
    else:
        valid = value is None
    return match if valid else None


def _locator(tab, element):
    if element["id"]:
        return tab.locator(element["id"])
    if element["role"] == "label":
        return tab.get_by_label(element["name"], exact=True)
    # A hidden assertion must first resolve to a unique, attached element.
    return tab.get_by_role(
        element["role"],
        name=element["name"],
        exact=True,
        include_hidden=element["action"] == "hidden",
    )


def _response_trigger(step):
    element = _element_step(step)
    return element and (
        element["action"] == "click"
        or (element["action"] == "press" and element["value"] in ("Enter", "Space"))
    )


def _json_step(step):
    match = re.fullmatch(
        r"json ([A-Za-z][A-Za-z0-9_]{0,31}(?:\.[A-Za-z][A-Za-z0-9_]{0,31}){0,4}) "
        r'(true|false|null|-?(?:0|[1-9][0-9]{0,3})(?:\.[0-9]{1,4})?|"[\w][\w !?+-]{0,47}")',
        step,
    )
    if not match or re.search(r"\d{5}", step):
        return None
    return match[1].split("."), json.loads(match[2])


def _json_matches(response, step):
    """Compare just one local JSON scalar. Never return response data."""

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        if (
            response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            return False
        path, expected = _json_step(step)
        raw = response.body()
        if len(raw) > 1024 * 1024:
            return False
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        for key in path:
            if not isinstance(data, dict) or key not in data:
                return False
            data = data[key]
        return type(data) is type(expected) and data == expected
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def valid_steps(steps, *, dynamic=False):
    if not isinstance(steps, list) or len(steps) > 6:
        return False
    for i, step in enumerate(steps):
        if not isinstance(step, str) or len(step) > 270:
            return False
        if _element_step(step, dynamic=dynamic):
            continue
        if not dynamic:
            return False
        if step.startswith("location ") and valid_app_page(step[9:]):
            continue
        if i and steps[i - 1].startswith("response ") and _json_step(step):
            continue
        parts = step.split(" ")
        if len(parts) != 3:
            return False
        action, target, path = parts
        if (
            action == "response"
            and _response_target(path)
            and target in ("GET", "POST")
            and i
            and _response_trigger(steps[i - 1])
        ):
            continue
        return False
    return True


def _matches_response(response, method, path):
    request = response.request
    return (
        request.resource_type in ("xhr", "fetch")
        and request.method == method
        and response.url == _ORIGIN + path
        and 200 <= response.status < 300
    )


def _interact(tab, steps, timeout_ms, site, capture):
    # Playwright strict mode rejects ambiguous locators. Never run supplied scripts.
    from playwright.sync_api import Error, expect

    matched = None
    capture(0)
    for index, step in enumerate(steps, 1):
        action, _, target = step.partition(" ")
        timeout = min(3000, timeout_ms)
        try:
            if action == "response":
                # The previous action installed the listener before dispatch.
                if matched is None:
                    return index
                site.responses += 1
                capture(index)
                continue
            if action == "json":
                if matched is None or not _json_matches(matched, step):
                    return index
                site.json_checks += 1
                capture(index)
                continue
            if action == "location":
                expect(tab).to_have_url(_ORIGIN + target, timeout=timeout)
                site.page = target
                site.locations += 1
                capture(index)
                continue
            element = _element_step(step, dynamic=site.app is not None)
            if not element:
                return index
            locator = _locator(tab, element)
            value = element["value"]
            if action in ("follow", "submit"):
                path = value
                previous = site.documents
                site.navigation = ("POST" if action == "submit" else "GET", path)
                try:
                    with tab.expect_navigation(
                        url=_ORIGIN + path, wait_until="load", timeout=timeout
                    ) as pending:
                        locator.click(timeout=timeout)
                    response = pending.value
                    if not response or response.status != 200 or site.documents != previous + 1:
                        return index
                finally:
                    site.navigation = None
            elif (
                index < len(steps)
                and steps[index].startswith("response ")
                and _response_trigger(step)
            ):
                _, method, path = steps[index].split()
                dispatched = False
                started = set()

                # A late response from initial page load cannot certify this interaction.
                def observe(request, started=started):
                    started.add(request)

                tab.on("request", observe)
                try:
                    with tab.expect_response(
                        lambda r, m=method, p=path, seen=started: (
                            r.request in seen and _matches_response(r, m, p)
                        ),
                        timeout=timeout,
                    ) as pending:
                        if action == "press":
                            locator.press(value, timeout=timeout)
                        else:
                            locator.click(timeout=timeout)
                        dispatched = True
                    matched = pending.value
                except Error:
                    return index + 1 if dispatched else index
                finally:
                    tab.remove_listener("request", observe)
            elif action == "select":
                locator.select_option(value=value, timeout=timeout)
            elif action == "press":
                locator.press(value, timeout=timeout)
            elif action in ("checked", "unchecked"):
                expect(locator).to_be_checked(checked=action == "checked", timeout=timeout)
            elif action == "fill":
                locator.fill(value, timeout=timeout)
            elif action == "text":
                locator.wait_for(state="visible", timeout=timeout)
                expect(locator).to_have_text(value, use_inner_text=True, timeout=timeout)
            elif action == "click":
                locator.click(timeout=timeout)
            else:
                if action == "hidden":
                    # Missing elements cannot pass a hidden-state check by typo.
                    locator.wait_for(state="attached", timeout=timeout)
                locator.wait_for(state=action, timeout=timeout)
            capture(index)
        except (Error, AssertionError):
            return index
    return 0


def _render(
    browser, bundle, page, width, height, timeout_ms, steps, app=None, *, record_steps=False
):
    from PIL import Image

    site = _Site(bundle, page, app, forms=any(s.startswith("submit ") for s in steps))
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=1,
        has_touch=width < 600,
        offline=True,
        service_workers="block",
        accept_downloads=False,
        reduced_motion="reduce",
        permissions=[],
    )
    try:
        context.set_default_timeout(timeout_ms)
        context.route("**/*", site.route)
        context.route_web_socket("**/*", site.reject_socket)
        tab = context.new_page()
        tab.on("pageerror", site.error)
        tab.on("console", site.console)
        url = _ORIGIN + (page if app is not None else "/" + quote(page))
        response = tab.goto(url, wait_until="load")
        if not site.document or not response or response.status != 200:
            raise ValueError("no_document")
        tab.wait_for_timeout(120)
        frames = []

        def capture(step):
            if not record_steps:
                return
            raw = tab.screenshot(type="png", animations="disabled", caret="hide")
            if not raw or len(raw) > 4 * 1024 * 1024:
                raise ValueError("invalid_frame")
            with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
                if image.size != (width, height):
                    raise ValueError("wrong_viewport")
                image.thumbnail((352, 352))
                with io.BytesIO() as data:
                    image.convert("RGB").save(data, format="PNG")
                    if data.tell() > 256 * 1024:
                        raise ValueError("frame_size")
                    frames.append(
                        dict(step=step, png=base64.b64encode(data.getvalue()).decode("ascii"))
                    )

        failed_step = _interact(tab, steps, timeout_ms, site, capture)
        if app is not None:
            url = _ORIGIN + site.page
        png = tab.screenshot(type="png", animations="disabled", caret="hide")
        actual = tab.url.split("#")[0]
        # An SPA may change its route before an earlier assertion fails. Keep
        # failure evidence only for an explicitly declared same-origin route.
        failed_location = (
            failed_step
            and app is not None
            and any(step.startswith("location ") and actual == _ORIGIN + step[9:] for step in steps)
        )
        if not 0 < len(png) <= 4 * 1024 * 1024 or (actual != url and not failed_location):
            raise ValueError("invalid_capture")
        with Image.open(io.BytesIO(png), formats=["PNG"]) as image:
            if image.size != (width, height):
                raise ValueError("wrong_viewport")
            flat = all(high - low < 3 for low, high in image.convert("RGB").getextrema())
        cdp = context.new_cdp_session(tab)
        frame = cdp.send("Page.getFrameTree")["frameTree"]["frame"]
        world = cdp.send("Page.createIsolatedWorld", {"frameId": frame["id"]})
        values = cdp.send(
            "Runtime.evaluate",
            {
                "expression": _PROBE,
                "returnByValue": True,
                "contextId": world["executionContextId"],
                "timeout": timeout_ms,
            },
        )["result"]["value"]
        blank = flat or not values["visible"]
        broken = max(site.broken, values["broken"])
        ok = not (
            failed_step
            or blank
            or values["overflow"]
            or broken
            or site.blocked
            or site.errors
            or site.app_errors
        )
        return dict(
            width=width,
            height=height,
            ok=ok,
            overflow=values["overflow"],
            blank=blank,
            failed_step=failed_step,
            documents=site.documents,
            responses=site.responses,
            json_checks=site.json_checks,
            locations=site.locations,
            **({"frames": frames} if record_steps else {}),
            app_requests=site.app_requests,
            app_errors=site.app_errors,
            broken_assets=min(9999, broken),
            script_errors=min(9999, site.errors),
            blocked_requests=min(9999, site.blocked),
            png=base64.b64encode(png).decode("ascii"),
        )
    finally:
        context.close()


def _failure(code):
    return {"ok": False, "code": code, "views": []}


def _app_box():
    if __package__:
        from . import app_box
    else:
        # -I drops package search paths. Trust only the installed worker's parent.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from ecom_ops.orchestration import app_box
    return app_box


def _views(browser, payload):
    timeout = payload["timeout_ms"]
    entry = payload.get("app")
    files = payload["files"]
    if entry:
        box = _app_box()
        files = {p: base64.b64decode(b, validate=True) for p, b in files.items()}
    result = []
    for i, (w, h) in enumerate(_VIEWS):
        args = (
            browser,
            {} if entry else files,
            payload["page"],
            w,
            h,
            timeout,
            payload.get("steps", []),
        )
        if not entry:
            result.append(_render(*args, record_steps=payload.get("record_steps", False)))
            continue
        try:
            with box.serve(
                files,
                entry,
                image=payload["image"],
                socket=payload["socket"],
                timeout_s=timeout / 1000,
                name=payload["names"][i],
            ) as app:
                result.append(
                    _render(*args, app=app, record_steps=payload.get("record_steps", False))
                )
        except box.AppError as exc:
            return _failure(exc.code)
    ok = all(view["ok"] for view in result)
    return dict(ok=ok, code="passed" if ok else "layout_failed", views=result)


def _worker(payload):
    try:
        import PIL  # noqa: F401
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError:
        return _failure("unavailable")
    launched = False
    try:
        timeout_ms = payload["timeout_ms"]
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(
                headless=True,
                chromium_sandbox=True,
                executable_path=payload["binary"],
                args=_FLAGS,
                timeout=timeout_ms,
            )
            launched = True
            try:
                return _views(browser, payload)
            finally:
                browser.close()
    except PlaywrightTimeout:
        return _failure("timeout")
    except Exception:
        return _failure("browser_failed" if launched else "unavailable")


def _stop(proc):
    # A hostile document may spin forever. Kill the worker tree before cleanup.
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=2)


@contextmanager
def _scratch_dir():
    home = tempfile.mkdtemp(prefix="azom-proof-")
    try:
        yield home
    finally:
        # Windows can hold browser database handles briefly after taskkill exits.
        for attempt in range(6):
            try:
                shutil.rmtree(home)
                break
            except FileNotFoundError:
                break
            except OSError:
                if attempt == 5:
                    raise
                time.sleep(0.1)


def _execute(payload, deadline, check):
    with _scratch_dir() as home:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(dict.fromkeys(("HOME", "TEMP", "TMP", "TMPDIR"), home))
        with tempfile.TemporaryFile(dir=home) as source, tempfile.TemporaryFile(dir=home) as result:
            source.write(json.dumps(payload, ensure_ascii=True).encode("ascii"))
            source.seek(0)
            proc = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).absolute())],
                cwd=home,
                env=env,
                stdin=source,
                stdout=result,
                stderr=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
            )
            try:
                while proc.poll() is None:
                    check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _failure("timeout")
                    try:
                        proc.wait(timeout=min(remaining, 0.12))
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if proc.poll() is None:
                    _stop(proc)
            check()
            if proc.returncode:
                return _failure("browser_failed")
            result.seek(0)
            data = json.loads(result.read(_LIMIT))
            for view in data["views"]:
                view["png"] = base64.b64decode(view["png"], validate=True)
                for frame in view.get("frames", []):
                    frame["png"] = base64.b64decode(frame["png"], validate=True)
            return data


def verify(
    files: dict[str, bytes],
    page: str,
    *,
    timeout_s: float,
    check: Callable[[], None],
    steps: list[str] | None = None,
    app: str | None = None,
    record_steps: bool = False,
) -> dict:
    """Inspect static HTML or a Docker-confined Python or Node app on a synthetic origin."""
    from ecom_ops.integrations.wp.cdp_browser import find_browser_binary

    check()
    if not isinstance(timeout_s, (float, int)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return _failure("timeout")
    deadline = time.monotonic() + min(timeout_s, 60.0)
    steps = [] if steps is None else steps
    if (
        not valid_steps(steps, dynamic=app is not None)
        or type(record_steps) is not bool
        or (record_steps and not steps)
    ):
        return _failure("invalid_steps")
    dynamic = {}
    if app is None:
        bundle = _bundle(files, page)
        if not bundle:
            return _failure("invalid_page")
    else:
        from . import app_box, code_files, command_box

        if not valid_app_page(page) or not app_box.valid_entry(app):
            return _failure("invalid_app")
        try:
            code_files.digest(files)
        except (ValueError, TypeError):
            return _failure("invalid_app")
        if not files.get(app):
            return _failure("invalid_app")
        image = os.environ.get("AZOM_AGENT_COMMAND_IMAGE", "")
        if not command_box._IMAGE.fullmatch(image):
            return _failure("unavailable")
        dynamic = dict(
            app=app,
            image=image,
            socket=os.environ.get("AZOM_AGENT_DOCKER_SOCKET"),
            names=[app_box.new_name() for _ in _VIEWS],
        )
        bundle = {p: base64.b64encode(b).decode("ascii") for p, b in files.items()}
    binary = find_browser_binary()
    if not binary:
        return _failure("unavailable")
    payload = dict(
        files=bundle,
        **dynamic,
        page=page,
        steps=steps,
        record_steps=record_steps,
        binary=binary,
        timeout_ms=max(1, int(1000 * min(timeout_s, 60))),
    )
    check()
    checking = False

    def check_run():
        nonlocal checking
        checking = True
        check()
        checking = False

    result = None
    try:
        try:
            result = _execute(payload, deadline, check_run)
        finally:
            # The observer owns both random names. It can remove only containers
            # bearing the matching private label, including after a hard process kill.
            if dynamic and (
                checking
                or result is None
                or result["code"] in ("timeout", "browser_failed", "cleanup_failed")
            ):
                cleaned = [
                    app_box.cleanup(name, socket=dynamic["socket"]) for name in dynamic["names"]
                ]
                if not all(cleaned) and not checking and result is not None:
                    result = _failure("cleanup_failed")
        if (
            dynamic
            and result["ok"]
            and (
                len(result["views"]) != len(_VIEWS)
                or any(
                    view.get("app_requests", 0) < 1 or view.get("app_errors") != 0
                    for view in result["views"]
                )
            )
        ):
            return _failure("browser_failed")
        if dynamic and result["ok"]:
            pages = sum(s.startswith(("follow ", "submit ")) for s in steps)
            responses = sum(s.startswith("response ") for s in steps)
            json_checks = sum(s.startswith("json ") for s in steps)
            locations = sum(s.startswith("location ") for s in steps)
            if (pages or responses or locations) and any(
                v.get("documents") != pages + 1
                or v.get("responses") != responses
                or v.get("json_checks", 0) != json_checks
                or v.get("locations", 0) != locations
                for v in result["views"]
            ):
                return _failure("browser_failed")
        for view in result["views"]:
            frames = view.get("frames", [])
            if (frames and not record_steps) or len(frames) > len(steps) + 1:
                return _failure("browser_failed")
            if record_steps and result.get("ok") and len(frames) != len(steps) + 1:
                return _failure("browser_failed")
            for number, frame in enumerate(frames):
                if (
                    type(frame["step"]) is not int
                    or frame["step"] != number
                    or not isinstance(frame["png"], bytes)
                    or not frame["png"].startswith(b"\x89PNG\r\n\x1a\n")
                    or len(frame["png"]) > 256 * 1024
                ):
                    return _failure("browser_failed")
        # During a rolling update an older renderer may not have performed the requested steps.
        if (
            steps
            and result.get("ok")
            and (
                len(result["views"]) != len(_VIEWS)
                or any(view.get("failed_step") != 0 for view in result["views"])
            )
        ):
            return _failure("browser_failed")
        return result
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # A caller's cancellation must never be reported as a rendering error.
        if checking:
            raise
        return _failure("browser_failed")


if __name__ == "__main__":
    sys.stdout.write(json.dumps(_worker(json.load(sys.stdin.buffer))))
