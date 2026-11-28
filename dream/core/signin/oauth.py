"""OAuth plumbing shared by the flows (plan §1 shared shapes): PKCE, the loopback listener, device-code polling, the
pasted-address parser and a small HTTPS client with a read cap. The capture rules follow Rakazo's browser-auth.ts
(both loopback addresses, the Host header, exactly one state and one code, one GET); the polling follows pi-ai's
device-code.js (RFC 8628). Both are credited in NOTICE.

No token, code, body or address ever reaches a log line or an exception text: OAuthHttpError names only the status
and keeps the body prefix on the exception for the refresh rules."""
from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx

from ... import __version__

TRANSPORT: httpx.AsyncBaseTransport | None = None   # tests set the loopback-only transport here (D7); None means the network
USER_AGENT = f"dream/{__version__}"
TIMEOUT = 30.0
READ_CAP = 64 * 1024
HEAD_CAP = 8 * 1024
MIN_POLL_INTERVAL = 1.0        # seconds between device polls at the least (tests lower it)
DEFAULT_POLL_INTERVAL = 5.0    # RFC 8628 §3.2: when the server names no interval
SLOW_DOWN_STEP = 5.0           # RFC 8628 §3.5
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
DONE_TEXT = "You can close this tab and return to Dream."
REJECTED_TEXT = "Sign-in callback rejected. Return to Dream to try again."
TIMED_OUT = "Sign-in timed out. Try again."
CANCELLED = "Sign-in cancelled."
TERMINAL_MARKERS = ("invalid_grant", "refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated")
TERMINAL_STATUSES = frozenset({400, 401, 403})   # a marker retires the entry only with one of these (Rakazo pi-oauth.ts:96-169)
_ERROR_CODE = re.compile(r"[a-z0-9_]{1,40}")


class SignInFailed(RuntimeError):
    """A sign-in that cannot finish; the text is plain words with nothing secret in it."""


class SignInCancelled(SignInFailed):
    def __init__(self) -> None:
        super().__init__(CANCELLED)


class PortBusy(RuntimeError):
    """The listener's port is taken (another sign-in is open, or another program)."""


class OAuthDenied(RuntimeError):
    """The provider sent the browser back with an error instead of a code."""

    def __init__(self, code: str) -> None:
        super().__init__(f"The sign-in was refused ({code}). Try again.")
        self.code = code


class OAuthHttpError(RuntimeError):
    """A non-2xx answer. The text names only the status; the body prefix stays on the exception for the refresh
    rules and is never logged."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"The sign-in server answered {status}.")
        self.status = status
        self.body = body


class Retired(RuntimeError):
    """A refresh the provider refused for good (a terminal 4xx with a marker) or that came back for another account:
    the stored entry is dead. `message` is what the owner reads when it is retired; None means the standard text."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or f"The saved sign-in was refused ({reason}).")
        self.reason = reason
        self.message = message


class Transient(RuntimeError):
    """A refresh that may work later (a timeout, a 5xx, another process holding the lock); the entry is kept."""


@dataclass
class Begin:
    login_id: str
    provider: str
    mode: str                  # "auth-url" | "device-code"
    url: str | None
    user_code: str | None
    expires_in: float
    message: str


class Flow(Protocol):
    provider: str
    label: str
    endpoints: Any

    async def begin(self, *, method: str | None = None) -> Begin: ...
    async def submit(self, login_id: str, text: str) -> None: ...
    async def wait(self, login_id: str) -> Any: ...
    async def cancel(self, login_id: str) -> None: ...
    async def refresh(self, credential: Any) -> Any: ...


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def pkce() -> tuple[str, str]:
    """(verifier, challenge): 32 random bytes base64url, and its SHA-256 base64url (S256)."""
    verifier = _b64url(secrets.token_bytes(32))
    return verifier, _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def random_state() -> str:
    return secrets.token_hex(16)


def parse_pasted(text: str) -> tuple[str | None, str | None]:
    """(code, state) from what the owner pasted: a full redirect address, "code#state", "code=…&state=…", or a bare
    code (pi-anthropic-oauth.ts:129-155)."""
    value = (text or "").strip()
    if not value:
        return None, None
    parts = urlsplit(value)
    if parts.scheme and parts.netloc:
        return _first(parse_qs(parts.query), "code"), _first(parse_qs(parts.query), "state")
    if "#" in value:
        code, state = value.split("#", 1)
        return code.strip() or None, state.strip() or None
    if "code=" in value:
        query = parse_qs(value)
        return _first(query, "code"), _first(query, "state")
    return value, None


def _first(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name) or []
    return values[0] or None if values else None


def busy_message(port: int) -> str:
    return (f"Port {port} is in use (another sign-in is open); close it and try again, or paste the final page's "
            "address below.")


def error_code(value: object) -> str:
    """An OAuth error code reduced to [a-z0-9_]: safe in a message."""
    text = value if isinstance(value, str) else ""
    match = _ERROR_CODE.fullmatch(text.strip().lower())
    return match.group(0) if match else "denied"


def terminal_marker(exc: OAuthHttpError) -> str | None:
    """The marker that retires a credential, or None when the failure is transient (Rakazo's rule: a 400/401/403 whose
    body names a marker; a 5xx stays transient even when it quotes one)."""
    if exc.status not in TERMINAL_STATUSES:
        return None
    return next((marker for marker in TERMINAL_MARKERS if marker in exc.body), None)


def plain_error(exc: BaseException, label: str) -> str:
    """What the owner reads when a sign-in step fails: plain words, never a body, a token or an address."""
    if isinstance(exc, (SignInFailed, OAuthDenied, PortBusy, Retired, Transient, ValueError)):
        return str(exc)
    if isinstance(exc, OAuthHttpError):
        return f"{label}'s sign-in server answered {exc.status}. Try again."
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return f"Could not reach {label}'s sign-in server. Check the connection and try again."
    if isinstance(exc, RuntimeError):      # StoreUnavailable and the like: already plain
        return str(exc)
    return "Sign-in failed. Try again."


class LoopbackListener:
    """One GET on http://localhost:<port><path>, bound on 127.0.0.1 and ::1 so no other process can take the redirect.
    The Host header must name the port on a loopback name, the path must match, `state` must appear exactly once and
    equal the attempt's, `code` exactly once; everything else is 400 (off-path 404). A GET with `error` and the right
    state fails the attempt with OAuthDenied."""

    def __init__(self, *, port: int, path: str, done_text: str = DONE_TEXT, state: str | None = None) -> None:
        self.port = port
        self.path = path
        self.done_text = done_text
        self._state = state
        self._servers: list[asyncio.AbstractServer] = []
        self._result: asyncio.Future[str] | None = None
        self._consumed = False

    async def start(self) -> int:
        """Bind both loopback addresses; the port (the chosen one for port 0). EADDRINUSE -> PortBusy; a host without
        ::1 serves on the IPv4 socket alone."""
        self._result = asyncio.get_running_loop().create_future()
        try:
            first = await asyncio.start_server(self._serve, host="127.0.0.1", port=self.port, limit=HEAD_CAP)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise PortBusy(busy_message(self.port)) from None
            raise
        self._servers.append(first)
        self.port = first.sockets[0].getsockname()[1]
        try:
            second = await asyncio.start_server(self._serve, host="::1", port=self.port, limit=HEAD_CAP)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:        # a localhost redirect could land on another process's listener
                await self.close()
                raise PortBusy(busy_message(self.port)) from None
        else:
            self._servers.append(second)
        return self.port

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset({f"localhost:{self.port}", f"127.0.0.1:{self.port}", f"[::1]:{self.port}"})

    async def wait(self, state: str, timeout: float) -> str:
        """The code of the one accepted GET; SignInFailed after `timeout` seconds."""
        self._state = state
        if self._result is None:
            raise RuntimeError("The listener is not started.")
        try:
            return await asyncio.wait_for(asyncio.shield(self._result), timeout)
        except asyncio.TimeoutError:
            raise SignInFailed(TIMED_OUT) from None

    async def close(self) -> None:
        servers, self._servers = self._servers, []
        for server in servers:
            server.close()
        for server in servers:
            try:
                await server.wait_closed()
            except OSError:
                pass
        if self._result is not None and not self._result.done():
            self._result.cancel()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
                return
            status, text = self._answer(head)
            body = text.encode("utf-8")
            reason = {200: "OK", 400: "Bad Request", 404: "Not Found"}[status]
            writer.write((f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                          f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                          "Content-Security-Policy: default-src 'none'; frame-ancestors 'none'\r\n"
                          "Connection: close\r\n\r\n").encode("ascii") + body)
            try:
                await writer.drain()
            except OSError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def _answer(self, head: bytes) -> tuple[int, str]:
        try:
            request_line, *header_lines = head.decode("latin-1").split("\r\n")
            method, target, _version = request_line.split(" ", 2)
        except ValueError:
            return 400, REJECTED_TEXT
        headers = {}
        for line in header_lines:
            name, _, value = line.partition(":")
            if _:
                headers[name.strip().lower()] = value.strip()
        parts = urlsplit(target)
        if parts.path != self.path:
            return 404, "Not found."
        if method != "GET" or headers.get("host") not in self.hosts or self._consumed or self._state is None:
            return 400, REJECTED_TEXT
        query = parse_qs(parts.query, keep_blank_values=True)
        states = query.get("state", [])
        if len(states) != 1 or not hmac.compare_digest(states[0].encode("utf-8"), self._state.encode("utf-8")):
            return 400, REJECTED_TEXT
        if query.get("error"):
            self._consumed = True
            self._settle(OAuthDenied(error_code(query["error"][0])))
            return 400, "Sign-in refused. Return to Dream to try again."
        codes = query.get("code", [])
        if len(codes) != 1 or not codes[0]:
            return 400, REJECTED_TEXT
        self._consumed = True
        self._settle(codes[0])
        return 200, self.done_text

    def _settle(self, outcome: str | BaseException) -> None:
        if self._result is None or self._result.done():
            return
        if isinstance(outcome, BaseException):
            self._result.set_exception(outcome)
        else:
            self._result.set_result(outcome)


Poll = Callable[[], Awaitable[tuple[str, Any]]]


async def poll_device(poll: Poll, *, interval: float | None, expires_in: float, cancel: asyncio.Event,
                      sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                      clock: Callable[[], float] = time.monotonic) -> Any:
    """RFC 8628 polling (pi-ai device-code.js:26-68). poll() answers ("pending", None), ("slow_down", interval or None),
    ("done", value) or ("failed", message). The interval starts at the server's (5 s when it names none, never below
    MIN_POLL_INTERVAL); slow_down takes the server's new interval or adds 5 s; the attempt ends at `expires_in` with
    SignInFailed; the cancel event ends it with SignInCancelled."""
    deadline = clock() + expires_in
    wait = max(MIN_POLL_INTERVAL, float(interval) if interval else DEFAULT_POLL_INTERVAL)
    while clock() < deadline:
        if cancel.is_set():
            raise SignInCancelled()
        status, value = await poll()
        if status == "done":
            return value
        if status == "failed":
            raise SignInFailed(value or "Sign-in failed. Try again.")
        if status == "slow_down":
            wait = max(MIN_POLL_INTERVAL, float(value)) if value else wait + SLOW_DOWN_STEP
        remaining = deadline - clock()
        if remaining <= 0:
            break
        await _sleep_or_cancel(min(wait, remaining), cancel, sleep)
    raise SignInFailed(TIMED_OUT)


async def _sleep_or_cancel(seconds: float, cancel: asyncio.Event,
                           sleep: Callable[[float], Awaitable[None]]) -> None:
    if cancel.is_set():
        raise SignInCancelled()
    sleeping = asyncio.ensure_future(sleep(seconds))
    cancelling = asyncio.ensure_future(cancel.wait())
    try:
        await asyncio.wait({sleeping, cancelling}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        sleeping.cancel()
        cancelling.cancel()
    if cancel.is_set():
        raise SignInCancelled()


def check_url(url: str) -> None:
    """HTTPS, or plain HTTP to a loopback host (the tests' fake server)."""
    parts = urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS):
        return
    raise ValueError("Sign-in endpoints must use HTTPS.")


class Http:
    """httpx.AsyncClient(timeout=30, trust_env=False, transport=TRANSPORT): no proxy from the environment, at most 64 KiB
    read, OAuthHttpError on a non-2xx, the answer as a JSON object. Used as `async with Http() as http:`."""

    def __init__(self, *, timeout: float = TIMEOUT) -> None:
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "Http":
        self._client = httpx.AsyncClient(timeout=self._timeout, trust_env=False, transport=TRANSPORT,
                                         headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        return self

    async def __aexit__(self, *exc: object) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def post_json(self, url: str, body: dict) -> dict:
        return await self._send("POST", url, json=body)

    async def post_form(self, url: str, fields: dict) -> dict:
        return await self._send("POST", url, data=fields)

    async def get(self, url: str) -> dict:
        return await self._send("GET", url)

    async def _send(self, method: str, url: str, **kwargs: Any) -> dict:
        check_url(url)
        if self._client is None:
            raise RuntimeError("Http is used inside `async with`.")
        body = b""
        # httpx's read timeout is an idle timeout, not a request deadline.
        # Include response cleanup so trickled bytes cannot hold a refresh lock.
        async with asyncio.timeout(self._timeout):
            async with self._client.stream(method, url, **kwargs) as response:
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > READ_CAP:
                        raise SignInFailed("The sign-in server's answer was too large.")
        if not 200 <= response.status_code < 300:
            raise OAuthHttpError(response.status_code, body[:200].decode("utf-8", "replace"))
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise SignInFailed("The sign-in server's answer could not be read.")
        return data
