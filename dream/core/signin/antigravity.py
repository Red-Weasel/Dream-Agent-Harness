"""Gemini subscription OAuth and onboarding through Antigravity's consumer route.

Protocol recovered statically from agy 1.3.0 on 2026-10-16: getOauthParams,
getScopesByAuthMethod, oauthMethod.StartInteractive, CLIAuthProvider.UpdateEndpointURL,
and embedded google.internal.cloud.code.v1internal protobuf descriptors. The installed-app client material is distributed in that executable, not user credentials,
and is not part of this source: see CLIENT_ID below.
The fixed provider callback displays a code for the owner to paste into Dream.
Static recovery and offline tests do not establish live account eligibility.
"""
from __future__ import annotations

import asyncio
import hmac
import math
import os
import re
import secrets
import time
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .oauth import (Begin, Http, OAuthHttpError, Retired, SignInFailed, TIMED_OUT,
                    Transient, check_url, parse_pasted, pkce, random_state, terminal_marker)
from .scrub import register
from .store import Credential

PROVIDER = "gemini"
LABEL = "Gemini"
# The public source carries no Google client values. Dream's own Gemini sign-in works the way the Antigravity
# program's does and needs that program's installed-app client id and secret, which this repository does not
# distribute: supply them as DREAM_GEMINI_CLIENT_ID and DREAM_GEMINI_CLIENT_SECRET. Gemini through its own
# command-line tool signs in by itself and needs neither.
CLIENT_ID = os.environ.get("DREAM_GEMINI_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("DREAM_GEMINI_CLIENT_SECRET", "")
NO_CLIENT = ("Gemini sign-in from Dream is not set up in this copy: it needs DREAM_GEMINI_CLIENT_ID and "
             "DREAM_GEMINI_CLIENT_SECRET. Gemini through its own command-line tool needs neither.")
SCOPE = " ".join("https://www.googleapis.com/auth/" + suffix for suffix in (
    "cloud-platform", "userinfo.email", "userinfo.profile", "cclog", "experimentsandconfigs", "aicode")) + " openid"
BASE_URL = "https://daily-cloudcode-pa.googleapis.com"
# DREAM-502: Google serves the model list -- and which models may run -- by the Antigravity release named in the
# HTTP User-Agent; the request body carries no version at all (static inspection of language_server, 2026-11-18).
# A name it does not know as a current release gets a stale list. Dream therefore presents the release of the
# desktop app installed on this machine, read from the app itself so it follows the owner's updates; this constant
# is only the floor used when no installed app can be read.
ANTIGRAVITY_CLIENT_VERSION = "2.19.1"
_APP_ARCHIVES = ("~/.local/opt/Antigravity*/resources/app.asar", "~/Applications/Antigravity*/resources/app.asar",
                 "/opt/Antigravity*/resources/app.asar", "/opt/antigravity*/resources/app.asar",
                 "/usr/share/antigravity/resources/app.asar", "/usr/lib/antigravity/resources/app.asar")


def _release(text) -> tuple:
    """'2.19.1' -> (2, 19, 1); anything that is not a plain dotted release -> ()."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{1,4}(\.\d{1,5}){1,3}", text):
        return ()
    return tuple(int(part) for part in text.split("."))


def _archive_release(path) -> str | None:
    """The version in an Electron app.asar's own package.json, or None. Reads two bounded slices; never raises."""
    import json
    import struct
    try:
        with open(path, "rb") as archive:
            _, header_pickle, _, json_size = struct.unpack("<4I", archive.read(16))
            if not 0 < json_size <= 32 * 1024 * 1024:
                return None
            entry = json.loads(archive.read(json_size))["files"]["package.json"]
            size, offset = int(entry["size"]), int(entry["offset"])
            if not 0 < size <= 1024 * 1024 or offset < 0:
                return None
            archive.seek(8 + header_pickle + offset)
            package = json.loads(archive.read(size))
        version = package.get("version") if package.get("name") == "antigravity" else None
        return version if _release(version) else None
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return None


_client_version: str | None = None


def client_version() -> str:
    """The Antigravity release Dream presents: DREAM_ANTIGRAVITY_VERSION when set, otherwise the newest of the
    installed desktop app(s) and the built-in floor. Found once per process."""
    global _client_version
    if _client_version is None:
        import glob
        import os
        forced = os.environ.get("DREAM_ANTIGRAVITY_VERSION", "").strip()
        if _release(forced):
            _client_version = forced
        else:
            found = [ANTIGRAVITY_CLIENT_VERSION]
            for pattern in _APP_ARCHIVES:
                for path in glob.glob(os.path.expanduser(pattern))[:16]:
                    version = _archive_release(path)
                    if version:
                        found.append(version)
            _client_version = max(found, key=_release)
    return _client_version


def user_agents(dream_version: str) -> tuple[str, str]:
    """HTTP identities to try, in order: the installed app's, then Dream's own.

    The first is what the desktop app sends (`name/version (details)`), which is what returns the current model
    list and runs current models. The second is the identity this account's service already accepts (DREAM-309);
    it is kept so that if the app's is ever refused, Dream is no worse off than before."""
    import platform
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower(), "amd64")
    # DREAM-639: the form the current client sends. Under `antigravity/<version> (...; auth_method=consumer; ...)`
    # the service answers with an older model list (no Gemini 4 models, whatever the version); under this form it
    # answers with the list the app itself shows. Measured 2026-11-19 against the owner's account.
    return (f"antigravity/hub/{client_version()} (aidev_client; os_type=linux; arch={arch}; cl=0)",
            "antigravity/dream-" + dream_version)
LOGIN_EXPIRES_IN = 900
ONBOARD_TIMEOUT = 60
POLL_INTERVAL = 2
READ_ATTEMPTS = 3
INCOMPLETE = "Google's sign-in server sent an incomplete answer. Try again."
# Native enum value 9 selects the consumer Antigravity product. The free-form name
# identifies Dream; no native executable is started or presented as the host.
METADATA = {"ideType": "ANTIGRAVITY", "ideName": "Dream"}


@dataclass(frozen=True)
class Endpoints:
    authorize: str = "https://accounts.google.com/o/oauth2/auth"
    token: str = "https://oauth2.googleapis.com/token"
    redirect: str = "https://antigravity.google/oauth-callback"
    base_url: str = BASE_URL
    client_id: str = CLIENT_ID
    client_secret: str = CLIENT_SECRET


@dataclass(repr=False)
class _Login:
    state: str
    verifier: str
    pasted: asyncio.Future
    deadline: float
    task: asyncio.Task | None = None


class AntigravityFlow:
    provider = PROVIDER
    label = LABEL

    def __init__(self, endpoints: Endpoints | None = None, *, clock=time.time):
        self.endpoints = endpoints or Endpoints()
        self._clock = clock
        self._logins: dict[str, _Login] = {}

    async def begin(self, *, method: str | None = None) -> Begin:
        if method not in (None, "browser", "paste"):
            raise ValueError("Unknown sign-in method.")
        if not self.endpoints.client_id or not self.endpoints.client_secret:
            raise SignInFailed(NO_CLIENT)
        for url in (self.endpoints.authorize, self.endpoints.token, self.endpoints.redirect, self.endpoints.base_url):
            check_url(url)
        verifier, challenge = pkce()
        state = random_state()
        register(state, verifier)
        login_id = secrets.token_hex(16)
        self._logins[login_id] = _Login(state, verifier, asyncio.get_running_loop().create_future(),
                                       time.monotonic() + LOGIN_EXPIRES_IN)
        params = {"client_id": self.endpoints.client_id, "redirect_uri": self.endpoints.redirect,
                  "response_type": "code", "scope": SCOPE, "access_type": "offline", "prompt": "consent",
                  "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
        return Begin(login_id, PROVIDER, "auth-url", self.endpoints.authorize + "?" + urlencode(params), None,
                     LOGIN_EXPIRES_IN, "Sign in with Google in your browser, then paste the authorization code "
                     "or the final page's address here.")

    async def submit(self, login_id: str, text: str) -> None:
        login = self._logins.get(login_id)
        if login is None:
            raise ValueError("Sign-in session not found. Start sign-in again.")
        if time.monotonic() >= login.deadline:
            await self.cancel(login_id)
            raise ValueError(TIMED_OUT)
        if not isinstance(text, str) or len(text) > 8192:
            raise ValueError("Paste the authorization code or the final page's address.")
        try:
            value = text.strip()
            parts = urlsplit(value)
            query = parse_qs(parts.query if parts.scheme and parts.netloc else value, keep_blank_values=True)
            if any(len(query.get(key, [])) > 1 for key in ("code", "state")) or "error" in query:
                raise ValueError
            code, state = parse_pasted(value)
            if parts.scheme and parts.netloc and not state:
                raise ValueError
        except ValueError:
            raise ValueError("The pasted sign-in response could not be read. Try again.") from None
        if state is not None and not hmac.compare_digest(state.encode(), login.state.encode()):
            raise ValueError("The pasted address belongs to another sign-in. Start again.")
        if not code or any(ord(c) < 32 for c in code):
            raise ValueError("Paste the authorization code or the final page's address.")
        if login.pasted.done():
            raise ValueError("This sign-in is no longer waiting for a pasted code.")
        register(code)
        login.pasted.set_result(code)

    async def wait(self, login_id: str) -> Credential:
        login = self._logins.get(login_id)
        if login is None:
            raise SignInFailed("Sign-in session not found. Start sign-in again.")
        if login.task is not None:
            raise SignInFailed("This sign-in is already being completed.")
        login.task = asyncio.current_task()
        try:
            async with asyncio.timeout(max(0, login.deadline - time.monotonic())):
                code = await login.pasted
                async with Http() as http:
                    data = await http.post_form(self.endpoints.token, {
                        "grant_type": "authorization_code", "client_id": self.endpoints.client_id,
                        "client_secret": self.endpoints.client_secret, "code": code,
                        "code_verifier": login.verifier, "redirect_uri": self.endpoints.redirect})
                credential = self._credential(data)
                project = await self._onboard(credential.access)
                return replace(credential, project=project)
        except TimeoutError:
            raise SignInFailed(TIMED_OUT) from None
        finally:
            await self.cancel(login_id)

    async def cancel(self, login_id: str) -> None:
        login = self._logins.pop(login_id, None)
        if login is None:
            return
        if not login.pasted.done():
            login.pasted.cancel()
        if login.task and login.task is not asyncio.current_task() and not login.task.done():
            login.task.cancel()
            await asyncio.gather(login.task, return_exceptions=True)

    def _credential(self, data: dict, previous: Credential | None = None) -> Credential:
        access, refresh = data.get("access_token"), data.get("refresh_token", previous.refresh if previous else None)
        expires = data.get("expires_in")
        if (not isinstance(access, str) or not access.strip() or not isinstance(refresh, str) or not refresh.strip()
                or type(expires) not in (int, float) or not math.isfinite(expires) or expires <= 0):
            raise SignInFailed(INCOMPLETE)
        register(access, refresh)
        return Credential(PROVIDER, access, refresh, self._clock() + expires,
                          project=previous.project if previous else None)

    async def refresh(self, credential: Credential) -> Credential:
        try:
            async with Http() as http:
                data = await http.post_form(self.endpoints.token, {"grant_type": "refresh_token",
                    "client_id": self.endpoints.client_id, "client_secret": self.endpoints.client_secret,
                    "refresh_token": credential.refresh})
            return self._credential(data, credential)
        except OAuthHttpError as exc:
            marker = terminal_marker(exc)
            if marker:
                raise Retired(marker) from None
            raise Transient(f"Google's sign-in server answered {exc.status}; the saved sign-in is kept.") from None
        except (httpx.HTTPError, OSError, SignInFailed):
            raise Transient("Could not refresh Google's sign-in; the saved sign-in is kept.") from None

    @staticmethod
    def _project(value: object, *, object_expected: bool = False) -> str | None:
        if value is None:
            return None
        if object_expected:
            if not isinstance(value, dict):
                raise SignInFailed("Google returned an invalid subscription project.")
            value = value.get("id")
        # Protobuf's omitted/null/empty scalar and an empty Project message are
        # absent identity; completion is established by the enclosing flow.
        if value is None or value == "":
            return None
        # A Project.name is a separate display field; never substitute it or a
        # numeric projectNumber for the provider's actual project identifier.
        if (not isinstance(value, str) or len(value) > 256
                or value.isdecimal() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", value)):
            raise SignInFailed("Google returned an invalid subscription project.")
        return value

    @classmethod
    def _loaded_identity(cls, loaded: dict) -> tuple[str | None, bool]:
        if loaded.get("projectValidationError"):
            raise SignInFailed("Google could not validate this subscription's project. Check account eligibility.")
        project = cls._project(loaded.get("cloudaicompanionProject"))
        tier = loaded.get("currentTier")
        if tier is not None and (not isinstance(tier, dict) or not isinstance(tier.get("id"), str)
                                 or len(tier["id"]) > 256
                                 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", tier["id"])):
            raise SignInFailed("Google returned an invalid subscription tier.")
        return project, tier is not None

    async def _read_setup(self, http: Http, method: str, url: str, **kwargs) -> dict:
        """Retry only read-only setup/status requests; never replay onboardUser."""
        for attempt in range(READ_ATTEMPTS):
            try:
                return await http._send(method, url, **kwargs)
            except OAuthHttpError as exc:
                if exc.status not in {429, 500, 502, 503, 504}:
                    raise SignInFailed(f"Google could not verify subscription setup (HTTP {exc.status}). "
                                       "Check account eligibility and try again.") from None
            except httpx.TransportError:
                pass
            if attempt + 1 < READ_ATTEMPTS:
                await asyncio.sleep(POLL_INTERVAL)
        raise SignInFailed("Google could not verify subscription setup after several attempts. Try again later.")

    async def _onboard(self, access: str) -> str | None:
        base = self.endpoints.base_url.rstrip("/")
        headers = {"Authorization": "Bearer " + access}
        async with asyncio.timeout(ONBOARD_TIMEOUT), Http() as http:
            async def load():
                return await self._read_setup(http, "POST", base + "/v1internal:loadCodeAssist",
                                              json={"metadata": METADATA}, headers=headers)

            loaded = await load()
            project, enrolled = self._loaded_identity(loaded)
            # Native ValidateAndOnboardAccount skips enrollment for currentTier;
            # getCAICProject permits absent project on the consumer route.
            if project is not None or enrolled:
                return project
            tiers = loaded.get("allowedTiers") or []
            if not isinstance(tiers, list):
                raise SignInFailed("Google returned invalid subscription eligibility.")
            default = next((tier for tier in tiers if isinstance(tier, dict) and tier.get("isDefault") is True), None)
            if default is None:
                # Native consumer onboarding uses free-tier. Only select it here
                # when the server explicitly lists it as allowed.
                default = next((tier for tier in tiers if isinstance(tier, dict) and tier.get("id") == "free-tier"), None)
            tier_id = default.get("id") if default else None
            if (not isinstance(tier_id, str) or len(tier_id) > 256
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", tier_id)):
                raise SignInFailed("Google did not grant an eligible subscription tier. Check Antigravity account eligibility.")
            result = await http._send("POST", base + "/v1internal:onboardUser",
                                      json={"tierId": tier_id, "metadata": METADATA}, headers=headers)
            while result.get("done") is not True:
                if result.get("error"):
                    raise SignInFailed("Google could not finish subscription onboarding. Try again.")
                name = result.get("name")
                # The server's resource name may never become an arbitrary URL or path.
                if not isinstance(name, str) or not re.fullmatch(r"operations/[A-Za-z0-9_-]+", name):
                    raise SignInFailed("Google returned an invalid onboarding operation.")
                await asyncio.sleep(POLL_INTERVAL)
                result = await self._read_setup(http, "GET", base + "/v1internal/" + name, headers=headers)
            if result.get("error"):
                raise SignInFailed("Google could not finish subscription onboarding. Try again.")
            response = result.get("response")
            if not isinstance(response, dict):
                raise SignInFailed("Google returned an invalid subscription onboarding response.")
            project = self._project(response.get("cloudaicompanionProject") if response else None,
                                    object_expected=True)
            if project is not None:
                return project
            # Native completion checks the onboarding operation and status-refresh
            # errors, not the presence of a project or tier in the refreshed data.
            # Keep validating present fields, but allow a projectless consumer
            # account after one successful refresh. _read_setup bounds retries of
            # this read; the enrollment mutation above is never replayed.
            project, _ = self._loaded_identity(await load())
            return project
