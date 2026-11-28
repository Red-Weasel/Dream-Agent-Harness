"""Claude subscription OAuth, using the PKCE wire contract of pi-ai 0.87.1.

Source: auth/oauth/anthropic.js and Rakazo packages/adapters/src/pi-anthropic-oauth.ts.
The public installed-app client identifier and requested scopes follow that contract
(the provider plan's run-2 ruling). No CLI, credential file or model call is involved.
"""
from __future__ import annotations

import asyncio
import hmac
import math
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .oauth import (Begin, Http, LoopbackListener, OAuthHttpError, PortBusy, Retired,
                    SignInFailed, Transient, TIMED_OUT, check_url, parse_pasted, pkce,
                    terminal_marker)
from .scrub import register
from .store import Credential

PROVIDER = "anthropic"
LABEL = "Claude"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
SCOPE = "org:create_api_key user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload"
LOGIN_EXPIRES_IN = 900
REFRESH_SKEW = 300
NOT_FOUND = "Sign-in session not found. Start sign-in again."
WRONG_STATE = "The pasted address belongs to another sign-in. Start again."
INCOMPLETE = "Claude's sign-in server sent an incomplete answer. Try again."


@dataclass
class Endpoints:
    authorize: str = "https://claude.ai/oauth/authorize"
    token: str = "https://platform.claude.com/v1/oauth/token"
    client_id: str = CLIENT_ID
    port: int = 53692
    path: str = "/callback"

    def redirect_uri(self, port: int | None = None) -> str:
        return f"http://localhost:{self.port if port is None else port}{self.path}"


@dataclass(repr=False)
class _Login:
    id: str
    state: str
    verifier: str
    redirect: str
    pasted: asyncio.Future
    deadline: float
    listener: LoopbackListener | None = None
    task: asyncio.Task | None = None
    cancel: asyncio.Event = field(default_factory=asyncio.Event)


class ClaudeFlow:
    provider = PROVIDER
    label = LABEL

    def __init__(self, endpoints: Endpoints | None = None, *, clock=time.time):
        self.endpoints = endpoints or Endpoints()
        self._clock = clock
        self._logins: dict[str, _Login] = {}

    async def begin(self, *, method: str | None = None) -> Begin:
        if method not in (None, "browser", "paste"):
            raise ValueError("Unknown sign-in method.")
        check_url(self.endpoints.authorize)
        check_url(self.endpoints.token)
        verifier, challenge = pkce()
        # Rakazo's pi-anthropic-oauth.ts sends the verifier as state in both
        # authorization and token exchange. Keep that provider wire contract.
        state = verifier
        register(state, verifier)
        listener = None
        port = self.endpoints.port
        message = "Finish signing in to Claude in your browser, then paste the final page's address or code here."
        if method != "paste":
            candidate = LoopbackListener(port=port, path=self.endpoints.path, state=state)
            try:
                port = await candidate.start()
                listener = candidate
                message = "Finish signing in to Claude in your browser. Dream will connect automatically after you authorize."
            except PortBusy:
                await candidate.close()
                raise SignInFailed(f"Claude's sign-in callback port {port} is already in use. "
                                   "Finish or cancel the other sign-in, then retry Sign in to Claude.") from None
            except BaseException:
                await candidate.close()
                raise
        redirect = self.endpoints.redirect_uri(port)
        login = _Login(secrets.token_hex(16), state, verifier, redirect,
                       asyncio.get_running_loop().create_future(), time.monotonic() + LOGIN_EXPIRES_IN, listener)
        self._logins[login.id] = login
        params = {"code": "true", "client_id": self.endpoints.client_id, "response_type": "code",
                  "redirect_uri": redirect, "scope": SCOPE, "code_challenge": challenge,
                  "code_challenge_method": "S256", "state": state}
        return Begin(login.id, PROVIDER, "auth-url", self.endpoints.authorize + "?" + urlencode(params),
                     None, LOGIN_EXPIRES_IN, message)

    async def submit(self, login_id: str, text: str) -> None:
        login = self._logins.get(login_id)
        if login is None:
            raise ValueError(NOT_FOUND)
        if not isinstance(text, str) or len(text) > 8192:
            raise ValueError("Paste the final page's address or the code it shows.")
        # The shared compact parser accepts several forms. Refuse ambiguous URL/query
        # fields before parsing; a duplicated state must never be silently ignored.
        try:
            value = text.strip()
            parts = urlsplit(value)
            query = parse_qs(parts.query if parts.scheme and parts.netloc else value, keep_blank_values=True)
            if any(len(query.get(key, [])) > 1 for key in ("code", "state")):
                raise ValueError
            code, state = parse_pasted(value)
        except ValueError:
            raise ValueError("The pasted sign-in response could not be read. Try again.") from None
        if state is not None and not hmac.compare_digest(state.encode(), login.state.encode()):
            raise ValueError(WRONG_STATE)
        if not code or any(ord(c) < 32 for c in code):
            raise ValueError("Paste the final page's address or the code it shows.")
        if login.pasted.done():
            raise ValueError("This sign-in is no longer waiting for a pasted code.")
        register(code)
        login.pasted.set_result(code)

    async def wait(self, login_id: str) -> Credential:
        login = self._logins.get(login_id)
        if login is None:
            raise SignInFailed(NOT_FOUND)
        if login.task is not None:
            raise SignInFailed("This sign-in is already being completed.")
        login.task = asyncio.current_task()
        listening = None
        try:
            async with asyncio.timeout(max(0, login.deadline - time.monotonic())):
                if login.listener:
                    listening = asyncio.create_task(login.listener.wait(login.state, LOGIN_EXPIRES_IN))
                    done, _ = await asyncio.wait({listening, login.pasted}, return_when=asyncio.FIRST_COMPLETED)
                    code = (listening if listening in done else login.pasted).result()
                else:
                    code = await login.pasted
                register(code)
                async with Http() as http:
                    data = await http.post_json(self.endpoints.token, {"grant_type": "authorization_code",
                        "client_id": self.endpoints.client_id, "code": code, "state": login.state,
                        "redirect_uri": login.redirect, "code_verifier": login.verifier})
                return self._credential(data)
        except TimeoutError:
            raise SignInFailed(TIMED_OUT) from None
        finally:
            if listening:
                listening.cancel()
                await asyncio.gather(listening, return_exceptions=True)
            await self.cancel(login_id)

    async def cancel(self, login_id: str) -> None:
        login = self._logins.pop(login_id, None)
        if login is None:
            return
        login.cancel.set()
        if not login.pasted.done():
            login.pasted.cancel()
        if login.listener:
            await login.listener.close()
        if login.task and login.task is not asyncio.current_task() and not login.task.done():
            login.task.cancel()
            await asyncio.gather(login.task, return_exceptions=True)

    def _credential(self, data: dict) -> Credential:
        access, refresh, expires = data.get("access_token"), data.get("refresh_token"), data.get("expires_in")
        if (not isinstance(access, str) or not access.strip() or not isinstance(refresh, str) or not refresh.strip()
                or type(expires) not in (int, float) or not math.isfinite(expires) or expires <= 0):
            raise SignInFailed(INCOMPLETE)
        register(access, refresh)
        return Credential(PROVIDER, access, refresh, self._clock() + expires - REFRESH_SKEW)

    async def refresh(self, credential: Credential) -> Credential:
        register(credential.access, credential.refresh)
        try:
            async with Http() as http:
                data = await http.post_json(self.endpoints.token, {"grant_type": "refresh_token",
                    "client_id": self.endpoints.client_id, "refresh_token": credential.refresh})
            return self._credential(data)
        except OAuthHttpError as exc:
            marker = terminal_marker(exc)
            if marker:
                raise Retired(marker) from None
            raise Transient(f"Claude's sign-in server answered {exc.status}; the saved sign-in is kept.") from None
        except (httpx.HTTPError, OSError, SignInFailed):
            raise Transient("Could not refresh Claude's sign-in; the saved sign-in is kept.") from None
