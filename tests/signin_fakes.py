"""Fakes for the sign-in tests (P1; shared by P2b/P3/P4): the loopback-only transport the suite installs, a fake OAuth
server on a real loopback port, a JSON-file store two processes can share, a scripted flow without HTTP, and the
two-process refresh helper (`python -m signin_fakes refresh <store path> <lock dir> <token url> <provider>`).

No real sign-in, browser, network beyond loopback or token: every token here is made up on the spot and never
asserted by value in a test."""
from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import logging
import os
import secrets
import socket
import sys
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from dream.core.signin.oauth import Begin
from dream.core.signin.store import Credential

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


# -- the suite's guard -----------------------------------------------------------------------------------------------
class LoopbackOnlyTransport(httpx.AsyncBaseTransport):
    """httpx.AsyncHTTPTransport for loopback hosts; anything else is refused before a connection is attempted. The
    inner transport is remade after a close, so one instance serves every client (and event loop) of a test."""

    def __init__(self) -> None:
        self._inner: httpx.AsyncHTTPTransport | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host not in LOOPBACK:
            raise RuntimeError(f"tests never reach {host}")
        if self._inner is None:
            self._inner = httpx.AsyncHTTPTransport()
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        inner, self._inner = self._inner, None
        if inner is not None:
            await inner.aclose()


def loopback_only_transport() -> LoopbackOnlyTransport:
    return LoopbackOnlyTransport()


# -- helpers -----------------------------------------------------------------------------------------------------------
def free_port() -> int:
    """A port free on both loopback addresses right now (the flows' Endpoints take it; review M3)."""
    for _ in range(100):
        with socket.socket() as four:
            four.bind(("127.0.0.1", 0))
            port = four.getsockname()[1]
            try:
                with socket.socket(socket.AF_INET6) as six:
                    six.bind(("::1", port))
            except OSError as exc:
                if exc.errno in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
                    return port
                continue
            return port
    raise RuntimeError("no free loopback port")


def port_is_free(port: int) -> bool:
    """Whether nothing listens on 127.0.0.1:<port> (SO_REUSEADDR set, so a TIME_WAIT from a finished connection does
    not count: the listener binds the same way)."""
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as six:
            six.bind(("::1", 0))
    except OSError:
        return False
    return True


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def fake_jwt(account: str | None) -> str:
    """An unsigned JWT whose payload carries chatgpt_account_id (or none)."""
    claims = {"https://api.openai.com/auth": {"chatgpt_account_id": account}} if account else {"sub": "nobody"}
    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}.{secrets.token_urlsafe(12)}"


def make_credential(provider: str = "codex", *, expires_at: float, account: str | None = "acct_test",
                    project: str | None = None) -> Credential:
    return Credential(provider, "access_" + secrets.token_hex(16), "refresh_" + secrets.token_hex(16), expires_at,
                      account, project)


def challenge_of(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# -- the fake OAuth server ---------------------------------------------------------------------------------------------
class FakeOAuthServer:
    """ChatGPT's sign-in endpoints on a real loopback port. Tokens are random; every request is recorded as method,
    path, headers (minus authorization and cookies) and body keys. Knobs: `account` (None: a JWT without one),
    `pending_polls`, `interval`, `refresh_mode` (ok | invalid_grant | 503 | 500-invalid_grant | other-account),
    `device_mode` (ok | 503), `before_refresh` (a hook run before each refresh is answered)."""

    def __init__(self, *, account: str | None = None, pending_polls: int = 0, interval: float = 0.01,
                 refresh_mode: str = "ok") -> None:
        self.account = account if account is not None else "acct_" + secrets.token_hex(6)
        self.pending_polls = pending_polls
        self.interval = interval
        self.refresh_mode = refresh_mode
        self.device_mode = "ok"
        self.before_refresh = None
        self.expires_in = 3600
        self.requests: list[dict] = []
        self.exchanges: list[dict] = []
        self.refreshes = 0
        self.secrets: list[str] = []          # every token, code and verifier handed out: the log assertions
        self.issued_codes: dict[str, str] = {}   # authorization code -> the challenge its exchange must prove
        self.valid_refresh: set[str] = set()
        self.used_refresh: set[str] = set()
        self.devices: dict[str, dict] = {}
        self.app = Starlette(routes=[
            Route("/oauth/authorize", self._authorize, methods=["GET"]),
            Route("/oauth/token", self._token, methods=["POST"]),
            Route("/api/accounts/deviceauth/usercode", self._device_usercode, methods=["POST"]),
            Route("/api/accounts/deviceauth/token", self._device_token, methods=["POST"]),
            Route("/big", self._big, methods=["GET"]),          # an answer past the client's 64 KiB cap
            Route("/text", self._text, methods=["GET", "POST"]),   # an answer that is not JSON
        ])
        self.port = 0
        self._server = None
        self._task: asyncio.Task | None = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def endpoints(self, port: int, **overrides):
        """The flow's Endpoints pointed at this server, the listener on `port`."""
        from dream.core.signin.openai import Endpoints
        values = dict(authorize=f"{self.base}/oauth/authorize", token=f"{self.base}/oauth/token",
                      device_usercode=f"{self.base}/api/accounts/deviceauth/usercode",
                      device_token=f"{self.base}/api/accounts/deviceauth/token",
                      device_verify=f"{self.base}/codex/device", device_redirect=f"{self.base}/deviceauth/callback",
                      port=port)
        return Endpoints(**(values | overrides))

    def issue(self, *, expires_at: float, account: str | None = "same") -> Credential:
        """A credential this server will refresh (its refresh token is current)."""
        acct = self.account if account == "same" else account
        refresh = "rt_" + secrets.token_hex(16)
        access = fake_jwt(acct)
        self.valid_refresh.add(refresh)
        self.secrets += [access, refresh]
        return Credential("codex", access, refresh, expires_at, acct)

    # -- the routes
    def _record(self, request: Request, keys) -> None:
        self.requests.append({
            "method": request.method, "path": request.url.path,
            "headers": {k: v for k, v in request.headers.items() if k not in ("authorization", "cookie")},
            "keys": sorted(keys)})

    async def _authorize(self, request: Request) -> Response:
        params = request.query_params
        self._record(request, list(params.keys()))
        code = "code_" + secrets.token_hex(12)
        self.secrets.append(code)
        self.issued_codes[code] = params.get("code_challenge", "")
        return RedirectResponse(f"{params['redirect_uri']}?code={code}&state={params.get('state', '')}",
                                status_code=302)

    def _tokens(self, account: str | None) -> Response:
        access, refresh = fake_jwt(account), "rt_" + secrets.token_hex(16)
        self.valid_refresh.add(refresh)
        self.secrets += [access, refresh]
        return JSONResponse({"access_token": access, "refresh_token": refresh, "expires_in": self.expires_in,
                             "token_type": "Bearer"})

    async def _token(self, request: Request) -> Response:
        form = await request.form()
        fields = {key: str(form[key]) for key in form}
        self._record(request, list(fields))
        grant = fields.get("grant_type")
        if grant == "authorization_code":
            expected = self.issued_codes.pop(fields.get("code", ""), None)
            if expected is None:
                return JSONResponse({"error": "invalid_grant", "error_description": "unknown code"}, status_code=400)
            if challenge_of(fields.get("code_verifier", "")) != expected:
                return JSONResponse({"error": "invalid_grant", "error_description": "bad verifier"}, status_code=400)
            self.exchanges.append({"redirect_uri": fields.get("redirect_uri"), "client_id": fields.get("client_id"),
                                   "content_type": request.headers.get("content-type", "")})
            return self._tokens(self.account)
        if grant == "refresh_token":
            self.refreshes += 1
            if self.before_refresh is not None:
                self.before_refresh()
            mode = self.refresh_mode
            if mode == "invalid_grant":
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            if mode == "503":
                return JSONResponse({"error": "server_error"}, status_code=503)
            if mode == "500-invalid_grant":
                return JSONResponse({"error": "invalid_grant", "error_description": "gateway"}, status_code=500)
            token = fields.get("refresh_token", "")
            if token in self.used_refresh:
                return JSONResponse({"error": "refresh_token_reused"}, status_code=400)
            if token not in self.valid_refresh:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            self.valid_refresh.discard(token)
            self.used_refresh.add(token)
            return self._tokens("acct_other_" + secrets.token_hex(4) if mode == "other-account" else self.account)
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    async def _device_usercode(self, request: Request) -> Response:
        body = await request.json()
        self._record(request, list(body) if isinstance(body, dict) else [])
        if self.device_mode == "503":
            return JSONResponse({"error": "server_error"}, status_code=503)
        device_auth_id = "dev_" + secrets.token_hex(8)
        user_code = "-".join(secrets.token_hex(2).upper() for _ in range(2))
        self.devices[device_auth_id] = {"user_code": user_code, "polls": 0}
        self.secrets += [device_auth_id, user_code]
        return JSONResponse({"device_auth_id": device_auth_id, "user_code": user_code, "interval": self.interval})

    async def _device_token(self, request: Request) -> Response:
        body = await request.json()
        self._record(request, list(body) if isinstance(body, dict) else [])
        device = self.devices.get(body.get("device_auth_id", "")) if isinstance(body, dict) else None
        if device is None or body.get("user_code") != device["user_code"]:
            return JSONResponse({"error": {"code": "invalid_request"}}, status_code=400)
        device["polls"] += 1
        if device["polls"] <= self.pending_polls:
            if device["polls"] % 2:
                return Response(status_code=403)
            return JSONResponse({"error": {"code": "deviceauth_authorization_pending"}}, status_code=400)
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
        code = "devcode_" + secrets.token_hex(12)
        self.issued_codes[code] = challenge_of(verifier)
        self.secrets += [code, verifier]
        return JSONResponse({"authorization_code": code, "code_verifier": verifier})

    async def _big(self, request: Request) -> Response:
        self._record(request, [])
        return JSONResponse({"pad": "x" * (80 * 1024)})

    async def _text(self, request: Request) -> Response:
        self._record(request, [])
        return Response("not json", media_type="text/plain")

    # -- running it on the current loop (dream/gui/server.py's uvicorn pattern)
    async def start(self) -> "FakeOAuthServer":
        import uvicorn

        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning", access_log=False)
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None
        self._server.capture_signals = nullcontext
        self._task = asyncio.create_task(self._server.serve())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while True:
            if self._task.done():
                self._task.result()
                raise RuntimeError("the fake OAuth server exited during startup")
            servers = getattr(self._server, "servers", None)
            if getattr(self._server, "started", False) and servers and servers[0].sockets:
                self.port = servers[0].sockets[0].getsockname()[1]
                return self
            if loop.time() > deadline:
                raise TimeoutError("the fake OAuth server did not start")
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, 10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()


async def follow_browser(url: str) -> httpx.Response:
    """The owner's browser: opens the authorize link, is sent back to localhost, and lands on Dream's listener over
    127.0.0.1 with the Host header a browser would send. httpx's own request logging is off meanwhile: a browser
    does not write into Dream's log, and the log assertions are about Dream's lines."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:                      # the level is inherited by httpcore.http11 and friends; `disabled` is not
        logger.setLevel(logging.CRITICAL)
    try:
        async with httpx.AsyncClient() as client:
            page = await client.get(url, follow_redirects=False)
            assert page.status_code == 302, page.status_code
            parts = urlsplit(page.headers["location"])
            return await client.get(f"http://127.0.0.1:{parts.port}{parts.path}?{parts.query}",
                                    headers={"Host": parts.netloc})
    finally:
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


# -- a store two processes can share -------------------------------------------------------------------------------
class FileStore:
    """A JSON file keyed by provider; test-only (the real store is the keyring). Writes are atomic replacements."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return {}

    def _save(self, data: dict) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, self.path)

    def read(self, provider: str) -> Credential | None:
        raw = self._load().get(provider)
        return Credential(**raw) if raw else None

    def write(self, credential: Credential) -> None:
        data = self._load()
        data[credential.provider] = asdict(credential)
        self._save(data)

    def delete(self, provider: str) -> None:
        data = self._load()
        data.pop(provider, None)
        self._save(data)


# -- a flow without HTTP -----------------------------------------------------------------------------------------------
class ScriptedFlow:
    """begin() answers with the configured mode; wait() blocks until finish(login_id, credential) or fail(login_id,
    exc); refresh() runs `refresh`: a Credential to return, an exception to raise, a callable of the credential, or
    None for rotated tokens. `before_refresh` runs first (the test writes a newer entry through it)."""
    provider = "codex"
    label = "ChatGPT"
    endpoints = None

    def __init__(self, *, mode: str = "auth-url", refresh=None, before_refresh=None) -> None:
        self.mode = mode
        self.refresh_script = refresh
        self.before_refresh = before_refresh
        self.waits: dict[str, asyncio.Future] = {}
        self.cancelled: list[str] = []
        self.submitted: list[tuple[str, str]] = []
        self.refreshed: list[Credential] = []

    async def begin(self, *, method: str | None = None) -> Begin:
        login_id = secrets.token_hex(8)
        self.waits[login_id] = asyncio.get_running_loop().create_future()
        mode = "device-code" if method == "device" else self.mode
        if mode == "device-code":
            return Begin(login_id, self.provider, mode, "https://example.invalid/device", "ABCD-EFGH", 900,
                         "Enter this code at example.invalid/device: ABCD-EFGH (it expires in 15 minutes)")
        return Begin(login_id, self.provider, mode, "https://example.invalid/authorize?state=s", None, 900,
                     "Finish signing in in your browser.")

    async def submit(self, login_id: str, text: str) -> None:
        self.submitted.append((login_id, text))

    async def wait(self, login_id: str) -> Credential:
        return await self.waits[login_id]

    async def cancel(self, login_id: str) -> None:
        self.cancelled.append(login_id)
        future = self.waits.pop(login_id, None)
        if future is not None and not future.done():
            future.cancel()

    def finish(self, login_id: str, credential: Credential) -> None:
        self.waits[login_id].set_result(credential)

    def fail(self, login_id: str, exc: BaseException) -> None:
        self.waits[login_id].set_exception(exc)

    async def refresh(self, credential: Credential) -> Credential:
        self.refreshed.append(credential)
        if self.before_refresh is not None:
            self.before_refresh()
        script = self.refresh_script
        if callable(script):
            script = script(credential)
        if isinstance(script, BaseException):
            raise script
        if script is None:
            return make_credential(credential.provider, expires_at=credential.expires_at + 3600,
                                   account=credential.account, project=credential.project)
        return script


# -- the two-process helper ----------------------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    if len(argv) != 5 or argv[0] != "refresh":
        print("usage: python -m signin_fakes refresh <store path> <lock dir> <token url> <provider>", file=sys.stderr)
        return 2
    _command, store_path, lock_dir, token_url, provider = argv
    from dream.core.signin.credentials import Credentials, SignedOut
    from dream.core.signin.openai import ChatGPTFlow, Endpoints

    refreshed: list[str] = []
    credentials = Credentials(provider, FileStore(Path(store_path)), ChatGPTFlow(Endpoints(token=token_url)),
                              on_refresh=refreshed.append, lock_dir=Path(lock_dir))
    try:
        asyncio.run(credentials.bearer())
    except SignedOut:
        print("signed-out")
        return 0
    print("refreshed" if refreshed else "adopted")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


class FakeSubscriptionOAuthServer(FakeOAuthServer):
    """Claude JSON exchange and xAI device grants; generated test credentials only."""

    def __init__(self):
        super().__init__()
        self.claude_codes = {}
        self.xai_devices = {}
        self.poll_errors = []
        self.verification_uri = "https://signin.example.invalid/activate"
        self.verification_uri_complete = "https://signin.example.invalid/activate?user_code=FIXTURE"
        self.device_requests = []
        self.omit_refresh = False
        self.token_override = {}
        self.token_gate = None
        self.token_entered = asyncio.Event()
        self.app.routes.extend([
            Route("/claude/authorize", self._claude_authorize, methods=["GET"]),
            Route("/claude/token", self._claude_token, methods=["POST"]),
            Route("/oauth2/device/code", self._xai_device_code, methods=["POST"]),
            Route("/oauth2/token", self._xai_token, methods=["POST"]),
        ])

    def claude_endpoints(self, port, **overrides):
        from dream.core.signin.claude import Endpoints
        return Endpoints(**(dict(authorize=self.base + "/claude/authorize", token=self.base + "/claude/token",
                                 port=port) | overrides))

    def xai_endpoints(self):
        from dream.core.signin.xai import Endpoints
        return Endpoints(device_code=self.base + "/oauth2/device/code", token=self.base + "/oauth2/token")

    def issue_subscription(self, provider, *, expires_at):
        access, refresh = "fixture_access_" + secrets.token_hex(16), "fixture_refresh_" + secrets.token_hex(16)
        self.valid_refresh.add(refresh)
        self.secrets.extend([access, refresh])
        return Credential(provider, access, refresh, expires_at)

    def _subscription_tokens(self):
        credential = self.issue_subscription("fixture", expires_at=0)
        body = {"access_token": credential.access, "expires_in": self.expires_in,
                "account": {"email": "fixture-account@example.invalid"}}
        if not self.omit_refresh:
            body["refresh_token"] = credential.refresh
        body.update(self.token_override)
        return JSONResponse(body)

    def _subscription_refresh(self, fields):
        self.refreshes += 1
        if self.before_refresh:
            self.before_refresh()
        if self.refresh_mode == "invalid_grant":
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        if self.refresh_mode in ("503", "500-invalid_grant"):
            return JSONResponse({"error": "invalid_grant"}, status_code=503)
        refresh = fields.get("refresh_token")
        if refresh in self.used_refresh:
            return JSONResponse({"error": "refresh_token_reused"}, status_code=400)
        if refresh not in self.valid_refresh:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        if not self.omit_refresh:
            self.valid_refresh.remove(refresh)
            self.used_refresh.add(refresh)
        return self._subscription_tokens()

    async def _claude_authorize(self, request):
        params = request.query_params
        self._record(request, params.keys())
        code = "fixture_code_" + secrets.token_hex(12)
        self.secrets.append(code)
        self.claude_codes[code] = (params.get("code_challenge"), params.get("state"))
        return RedirectResponse(f"{params['redirect_uri']}?code={code}&state={params.get('state', '')}", status_code=302)

    async def _claude_token(self, request):
        fields = await request.json()
        self._record(request, fields.keys())
        self.token_entered.set()
        if self.token_gate is not None:
            await self.token_gate.wait()
        if fields.get("grant_type") == "refresh_token":
            return self._subscription_refresh(fields)
        if fields.get("grant_type") != "authorization_code":
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
        expected = self.claude_codes.pop(fields.get("code"), None)
        actual = (challenge_of(fields.get("code_verifier", "")), fields.get("state"))
        if expected is None or actual != expected:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        self.secrets.extend([fields.get("code_verifier", ""), fields.get("state", "")])
        self.exchanges.append({"redirect_uri": fields.get("redirect_uri"), "client_id": fields.get("client_id"),
                               "content_type": request.headers.get("content-type")})
        return self._subscription_tokens()

    async def _xai_device_code(self, request):
        form = await request.form()
        self._record(request, form.keys())
        self.device_requests.append({key: form.get(key) for key in ("client_id", "scope", "referrer")})
        device, user = "fixture_device_" + secrets.token_hex(12), secrets.token_hex(4).upper()
        self.xai_devices[device] = {"polls": 0}
        self.secrets.append(device)
        return JSONResponse({"device_code": device, "user_code": user, "expires_in": self.expires_in,
                             "interval": self.interval, "verification_uri": self.verification_uri,
                             "verification_uri_complete": self.verification_uri_complete})

    async def _xai_token(self, request):
        form = await request.form()
        self._record(request, form.keys())
        self.token_entered.set()
        if self.token_gate is not None:
            await self.token_gate.wait()
        fields = dict(form)
        if fields.get("grant_type") == "refresh_token":
            return self._subscription_refresh(fields)
        if fields.get("grant_type") != "urn:ietf:params:oauth:grant-type:device_code":
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
        device = self.xai_devices.get(fields.get("device_code"))
        if device is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        device["polls"] += 1
        if self.poll_errors:
            body = self.poll_errors.pop(0)
            return JSONResponse(body if isinstance(body, dict) else {"error": body}, status_code=400)
        if device["polls"] <= self.pending_polls:
            return JSONResponse({"error": "authorization_pending"}, status_code=400)
        return self._subscription_tokens()
