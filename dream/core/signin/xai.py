"""Grok subscription device authorization, from pi-ai 0.87.1 auth/oauth/xai.js.

Client ID, scopes, device grant and refresh skew follow that source. Dream sends
referrer=dream per the provider plan's run-2 ruling. Live subscription acceptance
is separate from the local protocol tests; no coding CLI or credential file is used.
"""
from __future__ import annotations

import asyncio
import json
import math
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from . import oauth
from .oauth import Begin, Http, OAuthHttpError, Retired, SignInFailed, Transient, terminal_marker
from .scrub import register
from .store import Credential

PROVIDER = "grok"
LABEL = "Grok"
CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
SCOPE = "openid profile email offline_access grok-cli:access api:access"
REFERRER = "dream"
REFRESH_SKEW = 300
DEFAULT_TOKEN_LIFETIME = 3600
INCOMPLETE = "xAI's sign-in server sent an incomplete answer. Try again."
NOT_FOUND = "Sign-in session not found. Start sign-in again."
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


@dataclass
class Endpoints:
    device_code: str = "https://auth.x.ai/oauth2/device/code"
    token: str = "https://auth.x.ai/oauth2/token"
    client_id: str = CLIENT_ID


@dataclass(repr=False)
class _Login:
    id: str
    device_code: str
    interval: float
    deadline: float
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _verification_uri(value):
    try:
        parsed = urlsplit(value) if isinstance(value, str) else None
        valid = (parsed and parsed.scheme == "https" and parsed.hostname and not parsed.username
                 and not parsed.password and not any(ord(c) < 32 for c in value))
    except ValueError:
        valid = False
    if not valid:
        raise SignInFailed("Untrusted sign-in address from xAI.")
    return value


class XaiFlow:
    provider = PROVIDER
    label = LABEL

    def __init__(self, endpoints: Endpoints | None = None, *, clock=time.time, monotonic=time.monotonic,
                 sleep=asyncio.sleep):
        self.endpoints = endpoints or Endpoints()
        self._clock, self._monotonic, self._sleep = clock, monotonic, sleep
        self._logins: dict[str, _Login] = {}

    async def begin(self, *, method: str | None = None) -> Begin:
        if method not in (None, "browser", "device"):
            raise ValueError("Unknown sign-in method.")
        async with Http() as http:
            data = await http.post_form(self.endpoints.device_code, {"client_id": self.endpoints.client_id,
                                                                   "scope": SCOPE, "referrer": REFERRER})
        device, user = data.get("device_code"), data.get("user_code")
        expires = data.get("expires_in")
        if not isinstance(device, str) or not device or not isinstance(user, str) or not user or not _positive(expires):
            raise SignInFailed(INCOMPLETE)
        verify = _verification_uri(data.get("verification_uri"))
        complete = data.get("verification_uri_complete")
        if complete is not None and complete != "":
            verify = _verification_uri(complete)
        interval = data.get("interval")
        if not _positive(interval):
            interval = oauth.DEFAULT_POLL_INTERVAL
        login = _Login(secrets.token_hex(16), device, max(oauth.MIN_POLL_INTERVAL, interval),
                       self._monotonic() + expires)
        register(device, user)
        self._logins[login.id] = login
        return Begin(login.id, PROVIDER, "device-code", verify, user, expires,
                     "Sign in with SuperGrok or X Premium. Open the sign-in page and enter the code shown above.")

    async def submit(self, login_id: str, text: str) -> None:
        if login_id not in self._logins:
            raise ValueError(NOT_FOUND)
        raise ValueError("This sign-in is not waiting for a pasted code.")

    async def wait(self, login_id: str) -> Credential:
        login = self._logins.get(login_id)
        if login is None:
            raise SignInFailed(NOT_FOUND)
        if login.task is not None:
            raise SignInFailed("This sign-in is already being completed.")
        login.task = asyncio.current_task()
        try:
            remaining = login.deadline - self._monotonic()
            if remaining <= 0:
                raise SignInFailed(oauth.TIMED_OUT)
            # xAI requires waiting one interval before the first poll. Count that
            # delay inside the original deadline, including delayed wait() callers.
            async with asyncio.timeout(remaining):
                await oauth._sleep_or_cancel(min(login.interval, remaining), login.cancel, self._sleep)
                async with Http() as http:
                    async def poll():
                        try:
                            data = await http.post_form(self.endpoints.token, {"grant_type": DEVICE_GRANT,
                                "client_id": self.endpoints.client_id, "device_code": login.device_code})
                        except OAuthHttpError as exc:
                            try:
                                body = json.loads(exc.body)
                            except ValueError:
                                body = {}
                            body = body if isinstance(body, dict) else {}
                            error = body.get("error")
                            if error == "authorization_pending":
                                return "pending", None
                            if error == "slow_down":
                                interval = body.get("interval")
                                return "slow_down", interval if _positive(interval) else None
                            if error in ("access_denied", "authorization_denied"):
                                return "failed", "xAI refused the sign-in."
                            if error == "expired_token":
                                return "failed", "The code expired. Start again."
                            return "failed", f"xAI's sign-in server answered {exc.status}. Try again."
                        return "done", self._credential(data)
                    return await oauth.poll_device(poll, interval=login.interval,
                        expires_in=max(0, login.deadline - self._monotonic()), cancel=login.cancel,
                        sleep=self._sleep, clock=self._monotonic)
        except TimeoutError:
            raise SignInFailed(oauth.TIMED_OUT) from None
        finally:
            await self.cancel(login_id)

    async def cancel(self, login_id: str) -> None:
        login = self._logins.pop(login_id, None)
        if login is None:
            return
        login.cancel.set()
        if login.task and login.task is not asyncio.current_task() and not login.task.done():
            login.task.cancel()
            await asyncio.gather(login.task, return_exceptions=True)

    def _credential(self, data, previous_refresh=None):
        access = data.get("access_token")
        refresh = data.get("refresh_token", previous_refresh)
        expires = data.get("expires_in", DEFAULT_TOKEN_LIFETIME)
        if not isinstance(access, str) or not access.strip() or not isinstance(refresh, str) or not refresh.strip() or not _positive(expires):
            raise SignInFailed(INCOMPLETE)
        register(access, refresh)
        return Credential(PROVIDER, access, refresh, self._clock() + expires - REFRESH_SKEW)

    async def refresh(self, credential: Credential) -> Credential:
        register(credential.access, credential.refresh)
        try:
            async with Http() as http:
                data = await http.post_form(self.endpoints.token, {"grant_type": "refresh_token",
                    "client_id": self.endpoints.client_id, "refresh_token": credential.refresh})
            return self._credential(data, credential.refresh)
        except OAuthHttpError as exc:
            marker = terminal_marker(exc)
            if marker:
                raise Retired(marker) from None
            raise Transient(f"xAI's sign-in server answered {exc.status}; the saved sign-in is kept.") from None
        except (httpx.HTTPError, OSError, SignInFailed):
            raise Transient("Could not refresh Grok's sign-in; the saved sign-in is kept.") from None


GrokFlow = XaiFlow
