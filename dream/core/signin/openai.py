"""ChatGPT sign-in for the Codex models (plan §1.2; the flow follows pi-ai's openai-codex.js, MIT, credited in NOTICE).

Browser first: PKCE and a state, a listener on localhost:1455/auth/callback, the code exchanged form-encoded at
auth.openai.com. The device code when the port is busy or the owner asks for one. Dream identifies itself as Dream:
originator "dream" and user-agent "dream/<version>" (the P0 ruling). The client id is the one the Codex CLI uses:
OpenAI documents no other id for a third-party app signing in with a ChatGPT plan (recorded in the P1 report)."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import math
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx

from .oauth import (DEFAULT_POLL_INTERVAL, Begin, Http, LoopbackListener, OAuthHttpError, PortBusy, Retired,
                    SignInFailed, Transient, error_code, parse_pasted, pkce, poll_device, random_state,
                    terminal_marker)
from .store import Credential

PROVIDER = "codex"
LABEL = "ChatGPT"
ORIGINATOR = "dream"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
SCOPE = "openid profile email offline_access"
JWT_CLAIMS = "https://api.openai.com/auth"
LOGIN_EXPIRES_IN = 15 * 60
NOT_FOUND = "Sign-in session not found. Start sign-in again."
NOT_PASTE = "This sign-in is not waiting for a pasted code."
WRONG_STATE = "The pasted address belongs to another sign-in. Start again."
NO_ACCOUNT = "The ChatGPT sign-in returned no account id. Try again."
ACCOUNT_CHANGED = "The ChatGPT account changed during sign-in refresh. Sign in again."
INCOMPLETE = "ChatGPT's sign-in server sent an incomplete answer. Try again."
BROWSER_MESSAGE = ("Finish signing in to ChatGPT in your browser. If the final page does not load, paste its address "
                   "here.")
DEVICE_GUIDANCE = ("Device code sign-in must be enabled in ChatGPT Settings > Security. "
                   "For a workspace account, ask its admin to enable it in workspace permissions. "
                   "If the browser refuses sign-in, cancel this attempt and retry after enabling it.")


@dataclass
class Endpoints:
    """Every URL, the client id and the listener port in one place: tests replace it (a fake server, a free port)."""
    authorize: str = "https://auth.openai.com/oauth/authorize"
    token: str = "https://auth.openai.com/oauth/token"
    device_usercode: str = "https://auth.openai.com/api/accounts/deviceauth/usercode"
    device_token: str = "https://auth.openai.com/api/accounts/deviceauth/token"
    device_verify: str = "https://auth.openai.com/codex/device"
    device_redirect: str = "https://auth.openai.com/deviceauth/callback"
    client_id: str = CLIENT_ID
    port: int = 1455
    path: str = "/auth/callback"

    def redirect_uri(self, port: int | None = None) -> str:
        return f"http://localhost:{port or self.port}{self.path}"


@dataclass
class _Login:
    id: str
    mode: str
    state: str = ""
    verifier: str = ""
    listener: LoopbackListener | None = None
    pasted: asyncio.Future | None = None
    device_auth_id: str = ""
    user_code: str = ""
    interval: float = DEFAULT_POLL_INTERVAL
    cancel: asyncio.Event = field(default_factory=asyncio.Event)


def account_id(access: str) -> str | None:
    """chatgpt_account_id from the access JWT's "https://api.openai.com/auth" claim (openai-codex.js:320-338)."""
    try:
        _header, payload, _signature = access.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    auth = claims.get(JWT_CLAIMS) if isinstance(claims, dict) else None
    account = auth.get("chatgpt_account_id") if isinstance(auth, dict) else None
    return account if isinstance(account, str) and account.strip() else None


def _device_error_code(body: str) -> str | None:
    try:
        data = json.loads(body)
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        error = error.get("code")
    return error if isinstance(error, str) else None


class ChatGPTFlow:
    provider = PROVIDER
    label = LABEL

    def __init__(self, endpoints: Endpoints | None = None, *, clock=time.time) -> None:
        self.endpoints = endpoints or Endpoints()
        self._clock = clock
        self._logins: dict[str, _Login] = {}

    # -- the owner's side ------------------------------------------------------------------------------------------
    async def begin(self, *, method: str | None = None) -> Begin:
        if method in (None, "browser"):
            return await self._begin_browser()
        if method == "device":
            return await self._begin_device("")
        raise ValueError("Unknown sign-in method.")

    async def _begin_browser(self) -> Begin:
        login = _Login(id=secrets.token_hex(16), mode="auth-url", state=random_state())
        login.verifier, challenge = pkce()
        listener = LoopbackListener(port=self.endpoints.port, path=self.endpoints.path, state=login.state)
        try:
            port = await listener.start()
        except PortBusy:
            return await self._begin_device(
                f"Port {self.endpoints.port} is in use (another sign-in is open), so this sign-in uses a code instead. ")
        login.listener = listener
        login.pasted = asyncio.get_running_loop().create_future()
        self._logins[login.id] = login
        params = {"response_type": "code", "client_id": self.endpoints.client_id,
                  "redirect_uri": self.endpoints.redirect_uri(port), "scope": SCOPE, "code_challenge": challenge,
                  "code_challenge_method": "S256", "state": login.state, "id_token_add_organizations": "true",
                  "codex_cli_simplified_flow": "true", "originator": ORIGINATOR}
        return Begin(login.id, PROVIDER, "auth-url", f"{self.endpoints.authorize}?{urlencode(params)}", None,
                     LOGIN_EXPIRES_IN, BROWSER_MESSAGE)

    async def _begin_device(self, prefix: str) -> Begin:
        try:
            async with Http() as http:
                data = await http.post_json(self.endpoints.device_usercode, {"client_id": self.endpoints.client_id})
        except OAuthHttpError as exc:
            # Codex's request_user_code treats issuance 404 as unavailable. Polling
            # 404 below means pending instead; these endpoints have different rules.
            if exc.status == 404:
                raise SignInFailed("ChatGPT device code sign-in is unavailable. Cancel this attempt and use "
                                   "Sign in to ChatGPT for browser sign-in. " + DEVICE_GUIDANCE) from None
            raise
        device_auth_id, user_code = data.get("device_auth_id"), data.get("user_code")
        if not (isinstance(device_auth_id, str) and device_auth_id and isinstance(user_code, str) and user_code):
            raise SignInFailed("ChatGPT's sign-in server sent no device code. Try again.")
        try:
            interval = float(data.get("interval") or DEFAULT_POLL_INTERVAL)
        except (TypeError, ValueError):
            interval = DEFAULT_POLL_INTERVAL
        login = _Login(id=secrets.token_hex(16), mode="device-code", device_auth_id=device_auth_id,
                       user_code=user_code, interval=interval)
        self._logins[login.id] = login
        verify = urlsplit(self.endpoints.device_verify)
        page = f"{verify.netloc}{verify.path}"
        return Begin(login.id, PROVIDER, "device-code", self.endpoints.device_verify, user_code, LOGIN_EXPIRES_IN,
                     f"{prefix}Enter this code at {page}: {user_code} (it expires in 15 minutes). {DEVICE_GUIDANCE}")

    async def submit(self, login_id: str, text: str) -> None:
        login = self._logins.get(login_id)
        if login is None:
            raise ValueError(NOT_FOUND)
        if login.mode != "auth-url" or login.pasted is None:
            raise ValueError(NOT_PASTE)
        code, state = parse_pasted(text)
        if state is not None and not hmac.compare_digest(state.encode("utf-8"), login.state.encode("utf-8")):
            raise ValueError(WRONG_STATE)
        if not code:
            raise ValueError("Paste the final page's address or the code it shows.")
        if not login.pasted.done():
            login.pasted.set_result(code)

    async def wait(self, login_id: str) -> Credential:
        login = self._logins.get(login_id)
        if login is None:
            raise SignInFailed(NOT_FOUND)
        try:
            if login.mode == "auth-url":
                code = await self._wait_browser(login)
                return await self._exchange(code, login.verifier, self.endpoints.redirect_uri(login.listener.port))
            code, verifier = await self._wait_device(login)
            return await self._exchange(code, verifier, self.endpoints.device_redirect)
        finally:
            await self._close(login_id)

    async def cancel(self, login_id: str) -> None:
        await self._close(login_id)

    async def _close(self, login_id: str) -> None:
        login = self._logins.pop(login_id, None)
        if login is None:
            return
        login.cancel.set()
        if login.pasted is not None and not login.pasted.done():
            login.pasted.cancel()
        if login.listener is not None:
            await login.listener.close()

    async def _wait_browser(self, login: _Login) -> str:
        """The listener's code or a pasted one, whichever comes first."""
        listening = asyncio.ensure_future(login.listener.wait(login.state, LOGIN_EXPIRES_IN))
        try:
            done, _pending = await asyncio.wait({listening, login.pasted}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            listening.cancel()
        winner = listening if listening in done else login.pasted
        return winner.result()

    async def _wait_device(self, login: _Login) -> tuple[str, str]:
        async with Http() as http:
            async def poll() -> tuple[str, object]:
                try:
                    data = await http.post_json(self.endpoints.device_token,
                                                {"device_auth_id": login.device_auth_id, "user_code": login.user_code})
                except OAuthHttpError as exc:
                    # Official Codex device polling and pi-ai both keep 403/404
                    # pending. A browser refusal does not establish a token error.
                    if exc.status in (403, 404):
                        return "pending", None
                    code = _device_error_code(exc.body)
                    if code == "deviceauth_authorization_pending":
                        return "pending", None
                    if code == "slow_down":
                        return "slow_down", None
                    return "failed", f"ChatGPT's sign-in server answered {exc.status}. Try again."
                code, verifier = data.get("authorization_code"), data.get("code_verifier")
                if not (isinstance(code, str) and code and isinstance(verifier, str) and verifier):
                    return "failed", INCOMPLETE
                return "done", (code, verifier)

            return await poll_device(poll, interval=login.interval, expires_in=LOGIN_EXPIRES_IN, cancel=login.cancel)

    async def _exchange(self, code: str, verifier: str, redirect_uri: str) -> Credential:
        async with Http() as http:
            data = await http.post_form(self.endpoints.token, {
                "grant_type": "authorization_code", "client_id": self.endpoints.client_id, "code": code,
                "code_verifier": verifier, "redirect_uri": redirect_uri})
        return self._credential(data)

    def _credential(self, data: dict) -> Credential:
        access, refresh, expires_in = data.get("access_token"), data.get("refresh_token"), data.get("expires_in")
        if not (isinstance(access, str) and access.strip() and isinstance(refresh, str) and refresh.strip()
                and isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool)):
            raise SignInFailed(INCOMPLETE)
        try:
            lifetime = float(expires_in)
        except (ValueError, OverflowError):
            raise SignInFailed(INCOMPLETE) from None
        if not math.isfinite(lifetime) or lifetime <= 0:
            raise SignInFailed(INCOMPLETE)
        account = account_id(access)
        if account is None:
            raise SignInFailed(NO_ACCOUNT)
        return Credential(PROVIDER, access, refresh, self._clock() + lifetime, account)

    # -- the runtime side ------------------------------------------------------------------------------------------
    async def refresh(self, credential: Credential) -> Credential:
        """New tokens for the stored ones. Retired on a terminal 4xx (Rakazo's markers) or when the refreshed token
        belongs to another account; Transient for everything else."""
        try:
            async with Http() as http:
                data = await http.post_form(self.endpoints.token, {
                    "grant_type": "refresh_token", "refresh_token": credential.refresh,
                    "client_id": self.endpoints.client_id})
            fresh = self._credential(data)
        except OAuthHttpError as exc:
            marker = terminal_marker(exc)
            if marker:
                raise Retired(marker) from None
            raise Transient(f"ChatGPT's sign-in server answered {exc.status}; the saved sign-in is kept.") from None
        except (httpx.HTTPError, OSError, SignInFailed):
            raise Transient("Could not reach ChatGPT's sign-in server; the saved sign-in is kept.") from None
        if credential.account and fresh.account != credential.account:
            raise Retired("account-changed", ACCOUNT_CHANGED)
        return fresh
