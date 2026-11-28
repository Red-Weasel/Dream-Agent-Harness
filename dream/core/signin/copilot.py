"""GitHub.com Copilot device sign-in using the pi-ai 0.87.1 protocol.

GitHub grants a token which is exchanged for short-lived Copilot service access.
The GitHub token lives only in Dream's encrypted credential refresh envelope.
Expiring GitHub OAuth grants are explicitly unsupported: rotating their refresh
material before a failed service exchange needs a separate durable transaction.
No other application's token store or API-key fallback is consulted.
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
from .oauth import Begin, Http, OAuthHttpError, Retired, SignInFailed, Transient
from .scrub import register
from .store import Credential

PROVIDER = "copilot"
LABEL = "GitHub Copilot"
CLIENT_ID = "Iv1.b507a08c87ecfe98"
SCOPE = "read:user"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
DEFAULT_API_BASE = "https://api.individual.githubcopilot.com"
API_HOSTS = frozenset({"api.githubcopilot.com", "api.individual.githubcopilot.com",
                       "api.business.githubcopilot.com", "api.enterprise.githubcopilot.com"})
HEADERS = {"User-Agent": "GitHubCopilotChat/0.35.0", "Editor-Version": "vscode/1.107.0",
           "Editor-Plugin-Version": "copilot-chat/0.35.0", "Copilot-Integration-Id": "vscode-chat"}
COPILOT_HEADERS = HEADERS
COPILOT_API_VERSION = "2026-06-01"
INCOMPLETE = "GitHub Copilot's sign-in server sent an incomplete answer. Try again."
NOT_FOUND = "Sign-in session not found. Start sign-in again."
MAX_DEVICE_LIFETIME = 1800
MAX_INTERVAL = 300
MAX_TOKEN = 32768
MAX_LOGINS = 32


@dataclass
class Endpoints:
    device_code: str = "https://github.com/login/device/code"
    token: str = "https://github.com/login/oauth/access_token"
    service_token: str = "https://api.github.com/copilot_internal/v2/token"
    client_id: str = CLIENT_ID


@dataclass(repr=False)
class _Login:
    id: str
    device_code: str
    interval: float
    deadline: float
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


def _positive(value, maximum):
    try:
        return type(value) in (int, float) and math.isfinite(value) and 0 < value <= maximum
    except (ValueError, OverflowError):
        return False


def _token(value, maximum=MAX_TOKEN):
    return (isinstance(value, str) and 0 < len(value) <= maximum and value == value.strip()
            and all(32 < ord(char) < 127 for char in value))


def trusted_api_base(value: object) -> str:
    """Canonical Copilot origin; never accept an arbitrary server-supplied host."""
    try:
        parts = urlsplit(value) if isinstance(value, str) else None
        valid = (parts and value == value.strip() and not any(c in value for c in "\\?#")
                 and all(32 < ord(c) < 127 for c in value) and parts.scheme == "https"
                 and parts.hostname in API_HOSTS and parts.port in (None, 443)
                 and parts.username is None and parts.password is None and parts.path in ("", "/"))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise SignInFailed("GitHub Copilot returned an untrusted service address.")
    return "https://" + parts.hostname


def service_api_base(data: dict) -> str:
    """Explicit endpoint, exact legacy proxy mapping, then missing-only fallback."""
    endpoint = None
    if "endpoints" in data:
        endpoints = data["endpoints"]
        if not isinstance(endpoints, dict):
            raise SignInFailed(INCOMPLETE)
        if "api" in endpoints:
            endpoint = trusted_api_base(endpoints["api"])
    token = data.get("token", "")
    if not isinstance(token, str):
        raise SignInFailed(INCOMPLETE)
    proxies = [part[len("proxy-ep="):] for part in token.split(";") if part.startswith("proxy-ep=")]
    proxy_base = None
    if proxies:
        if len(proxies) != 1 or proxies[0] not in {host.replace("api.", "proxy.", 1) for host in API_HOSTS}:
            raise SignInFailed("GitHub Copilot returned an untrusted service address.")
        proxy_base = trusted_api_base("https://" + proxies[0].replace("proxy.", "api.", 1))
    return endpoint or proxy_base or DEFAULT_API_BASE


def _github_access(refresh: str) -> str:
    try:
        if not isinstance(refresh, str) or len(refresh) > MAX_TOKEN + 128:
            raise ValueError
        # Duplicate keys do not silently change the saved authorization identity.
        def unique(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError
                value[key] = item
            return value
        envelope = json.loads(refresh, object_pairs_hook=unique)
        if (not isinstance(envelope, dict) or set(envelope) != {"v", "github_access"}
                or type(envelope["v"]) is not int or envelope["v"] != 1 or not _token(envelope["github_access"])):
            raise ValueError
        return envelope["github_access"]
    except (ValueError, TypeError, RecursionError):
        raise SignInFailed("The saved GitHub Copilot sign-in could not be read. Sign in again.") from None


def register_credential_secrets(credential: Credential) -> None:
    """Register the inner GitHub token even when a cached service token is fresh."""
    register(credential.access, credential.refresh)
    if credential.provider != PROVIDER:
        return
    try:
        register(_github_access(credential.refresh))
    except SignInFailed:
        pass


def _verification_uri(value):
    # Device authorization has a fixed GitHub.com page, not an arbitrary redirect.
    if value not in ("https://github.com/login/device", "https://github.com/login/device/"):
        raise SignInFailed("GitHub returned an untrusted sign-in address.")
    return value


def _body(exc):
    try:
        data = json.loads(exc.body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


class CopilotFlow:
    provider = PROVIDER
    label = LABEL

    def __init__(self, endpoints: Endpoints | None = None, *, clock=time.time,
                 monotonic=time.monotonic, sleep=asyncio.sleep):
        self.endpoints = endpoints or Endpoints()
        self._clock, self._monotonic, self._sleep = clock, monotonic, sleep
        self._logins: dict[str, _Login] = {}

    async def begin(self, *, method: str | None = None) -> Begin:
        if method not in (None, "browser", "device"):
            raise ValueError("Unknown sign-in method.")
        now = self._monotonic()
        for login_id, login in list(self._logins.items()):
            if login.deadline <= now:
                await self.cancel(login_id)
        if len(self._logins) >= MAX_LOGINS:
            raise SignInFailed("Too many GitHub sign-ins are open. Cancel one and try again.")
        async with Http() as http:
            data = await http._send("POST", self.endpoints.device_code,
                                   data={"client_id": self.endpoints.client_id, "scope": SCOPE}, headers=HEADERS)
        device, user = data.get("device_code"), data.get("user_code")
        register(device, user)
        expires, interval = data.get("expires_in"), data.get("interval", oauth.DEFAULT_POLL_INTERVAL)
        if not (_token(device) and _token(user, 128) and _positive(expires, MAX_DEVICE_LIFETIME)
                and _positive(interval, MAX_INTERVAL)):
            raise SignInFailed(INCOMPLETE)
        verify = _verification_uri(data.get("verification_uri"))
        # Never send the user to an unvalidated verification_uri_complete.
        if "verification_uri_complete" in data:
            raise SignInFailed(INCOMPLETE)
        login = _Login(secrets.token_hex(16), device, max(oauth.MIN_POLL_INTERVAL, interval), now + expires)
        if login.deadline <= self._monotonic():
            raise SignInFailed(oauth.TIMED_OUT)
        if len(self._logins) >= MAX_LOGINS:
            raise SignInFailed("Too many GitHub sign-ins are open. Cancel one and try again.")
        self._logins[login.id] = login
        return Begin(login.id, PROVIDER, "device-code", verify, user,
                     login.deadline - self._monotonic(), "Sign in to GitHub and enter the code shown above to connect Copilot.")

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
            # Network reads, first delay and subsequent retries share the original deadline.
            async with asyncio.timeout(remaining):
                async with Http() as http:
                    interval = login.interval
                    while self._monotonic() < login.deadline:
                        await oauth._sleep_or_cancel(min(interval, login.deadline - self._monotonic()),
                                                     login.cancel, self._sleep)
                        if self._monotonic() >= login.deadline:
                            break
                        try:
                            data = await http._send("POST", self.endpoints.token, headers=HEADERS,
                                data={"client_id": self.endpoints.client_id, "device_code": login.device_code,
                                      "grant_type": DEVICE_GRANT})
                        except OAuthHttpError as exc:
                            if exc.status == 429 or exc.status >= 500:
                                interval = max(interval, min(30, interval * 2))
                                continue
                            data = _body(exc)
                            if not data.get("error"):
                                raise SignInFailed("GitHub refused the sign-in. Try again.") from None
                        except (httpx.HTTPError, OSError, TimeoutError):
                            interval = max(interval, min(30, interval * 2))
                            continue
                        error = data.get("error")
                        if error == "authorization_pending":
                            continue
                        if error == "slow_down":
                            reported = data.get("interval")
                            if reported is not None and not _positive(reported, MAX_INTERVAL):
                                raise SignInFailed(INCOMPLETE)
                            interval = max(interval + oauth.SLOW_DOWN_STEP, reported or 0)
                            continue
                        if error:
                            raise SignInFailed("GitHub refused the sign-in or the code expired. Start sign-in again.")
                        github = self._access_response(data)
                        credential = await self._service(http, github)
                        if self._monotonic() >= login.deadline:
                            raise SignInFailed(oauth.TIMED_OUT)
                        return credential
            raise SignInFailed(oauth.TIMED_OUT)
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

    def _access_response(self, data):
        access = data.get("access_token")
        register(access, data.get("refresh_token"))
        if any(field in data for field in ("refresh_token", "expires_in", "refresh_token_expires_in")):
            raise SignInFailed("This expiring GitHub sign-in is not supported yet. No partial sign-in was saved.")
        if not _token(access) or str(data.get("token_type", "bearer")).lower() != "bearer":
            raise SignInFailed(INCOMPLETE)
        return access

    async def _service(self, http, github):
        data = await http._send("GET", self.endpoints.service_token,
                                headers=HEADERS | {"Authorization": "Bearer " + github})
        access, expires = data.get("token"), data.get("expires_at")
        register(access, github)
        now = self._clock()
        if not _token(access) or not _positive(expires, now + 7 * 86400) or expires <= now + 60:
            raise SignInFailed(INCOMPLETE)
        deadline = expires - 60
        if "refresh_in" in data:
            interval = data["refresh_in"]
            if not _positive(interval, 7 * 86400):
                raise SignInFailed(INCOMPLETE)
            deadline = min(deadline, now + interval)
        envelope = json.dumps({"v": 1, "github_access": github}, separators=(",", ":"))
        register(envelope)
        return Credential(PROVIDER, access, envelope, deadline, api_base=service_api_base(data))

    async def refresh(self, credential: Credential) -> Credential:
        register_credential_secrets(credential)
        try:
            if credential.provider != PROVIDER:
                raise SignInFailed(INCOMPLETE)
            github = _github_access(credential.refresh)
            async with Http() as http:
                return await self._service(http, github)
        except OAuthHttpError as exc:
            # A service 403 can mean account policy/entitlement, not a revoked GitHub grant.
            if exc.status == 401:
                raise Retired("invalid_github_token") from None
            raise Transient("GitHub Copilot could not refresh access; the saved sign-in is kept.") from None
        except (httpx.HTTPError, OSError, TimeoutError, SignInFailed):
            raise Transient("Could not refresh GitHub Copilot's sign-in; the saved sign-in is kept.") from None
