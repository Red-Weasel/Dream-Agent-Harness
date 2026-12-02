"""Studio account actions backed by the credential stores used by Bots.

The HTTP owner authenticates, checks Origin and bounds the request before calling
control. This service validates action schemas and never exposes stored secrets.
No login, browser, provider request or unlock happens during snapshot.

Gemini (DREAM-834, the owner, 2026-12-02): its row says whether Google's own Antigravity program is installed.
Dream keeps no Google sign-in, so the row is never read from the keyring, a sign-in an older version saved is
removed when the page is read, and every sign-in action that names it is refused in one fixed sentence.
"""
from __future__ import annotations

import asyncio
import re
from typing import Mapping

from ..core import api_keys
from ..core.signin import FLOWS, GOOGLE, LABELS, flow_for, forget_google, refuse_google
from ..core.signin import store as signin_store
from ..core.signin.manager import SignIn
from ..core.signin.oauth import SignInFailed

_PROVIDERS = {"anthropic": "anthropic", "codex": "codex", "grok": "grok",
              "antigravity": "gemini", "gemini": "gemini", "copilot": "copilot"}
_DISPLAY = ("anthropic", "codex", "grok", "antigravity", "copilot")
_SCHEMAS = {
    "signin_start": ({"action", "provider"}, {"method"}),
    "signin_status": ({"action", "id"}, set()),
    "signin_submit": ({"action", "id", "text"}, set()),
    "signin_cancel": ({"action", "id"}, set()),
    "signin_refresh": ({"action", "provider"}, set()),
    "signout": ({"action", "provider"}, set()),
    "api_key_save": ({"action", "provider", "key"}, set()),
    "api_key_remove": ({"action", "provider"}, set()),
}


def _antigravity_status() -> dict:
    """Whether Google's own program is on this computer. Nothing is started and nothing is asked of Google."""
    try:
        from ..core.backends.transports import antigravity_cli
        ready = antigravity_cli.installed() is not None
    except Exception:
        ready = False
    if ready:
        return {"status": "signed_in", "detail": "Signs in inside Antigravity. Dream uses Antigravity's own program."}
    return {"status": "signed_out",
            "detail": "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."}


class StudioAccounts:
    def __init__(self, *, store=None, key_store=None, flows=None, env: Mapping[str, str] | None = None):
        self.store = store if store is not None else signin_store.default_store()
        self.key_store = key_store if key_store is not None else api_keys.default_store()
        self.env = env
        self._flows = flows
        self._signin = None
        self._closed = False
        self._key_lock = asyncio.Lock()
        self._key_tasks = set()

    def _manager(self):
        if self._signin is None:
            flows = self._flows if self._flows is not None else {key: flow_for(key) for key in FLOWS}
            self._signin = SignIn(self.store, flows)
        return self._signin

    async def snapshot(self) -> dict:
        def read():
            accounts = []
            for provider in _DISPLAY:
                key = _PROVIDERS[provider]
                if key == GOOGLE:
                    forget_google(self.store)      # a local delete; nothing is read and Google is not contacted
                    accounts.append({"provider": provider, "signin_provider": key, "label": LABELS[key],
                                     "managed_by": "antigravity", **_antigravity_status()})
                    continue
                try:
                    signed = self.store.read(key) is not None
                    status = "signed_in" if signed else "signed_out"
                    detail = ("Saved sign-in shared with Bots. Model access has not been tested." if signed
                              else "Sign in to use this account in Dream and Bots.")
                except Exception:
                    status, detail = "unknown", "System keyring unavailable or locked. Unlock it and retry."
                accounts.append({"provider": provider, "signin_provider": key, "label": LABELS[key],
                                 "status": status, "detail": detail})
            return {"accounts": accounts, "api_keys": [
                api_keys.state(key, store=self.key_store, env=self.env) for key in api_keys.PROVIDERS]}
        if self._closed:
            raise ValueError("Account controls are closed.")
        return await asyncio.to_thread(read)

    async def control(self, body: object) -> dict:
        if self._closed:
            raise ValueError("Account controls are closed.")
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            raise ValueError("Invalid account action.")
        action = body["action"]
        if action not in _SCHEMAS:
            raise ValueError("Unknown account action.")
        required, optional = _SCHEMAS[action]
        if not required <= body.keys() or body.keys() - required - optional:
            raise ValueError("Invalid account action fields.")
        provider = body.get("provider")
        if action.startswith("api_key_"):
            api_keys.provider_key(provider)
            if action == "api_key_save":
                api_keys.validate(body["key"])
            return await self._key_action(action, provider, body.get("key"))
        if "provider" in body:
            if not isinstance(provider, str) or provider not in _PROVIDERS:
                raise ValueError("Choose a supported sign-in provider.")
            provider = _PROVIDERS[provider]
            refuse_google(provider)      # DREAM-834: before any manager, flow, keyring or request
        if "id" in body and (not isinstance(body["id"], str)
                              or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", body["id"])):
            raise ValueError("Invalid sign-in session.")
        if "text" in body and (not isinstance(body["text"], str) or not 1 <= len(body["text"]) <= 16384
                                or any(ord(c) < 32 or ord(c) == 127 for c in body["text"])):
            raise ValueError("Paste the sign-in code or final browser address.")
        if action == "signin_start":
            methods = {None, "browser", "paste"} if provider == "anthropic" else {None, "browser", "device"}
            if not isinstance(body.get("method"), (str, type(None))) or body.get("method") not in methods:
                raise ValueError("Choose a supported sign-in method.")
        manager = self._manager()
        try:
            if action == "signin_refresh":
                return await manager.refresh(provider)
            if action == "signin_start":
                return await manager.start(provider, method=body.get("method"))
            if action == "signin_status":
                status = manager.status(body["id"])
                state = status["state"]
                # Never forward a provider/server/exception-derived error body.
                return {"state": state, "provider": status.get("provider"), "message": {
                    "pending": "Waiting for sign-in approval.", "connected": "Signed in. Shared with Bots.",
                    "error": "Sign-in did not complete. Start sign-in again."}[state]}
            if action == "signin_submit":
                await manager.submit(body["id"], body["text"])
            elif action == "signin_cancel":
                await manager.cancel(body["id"])
            elif action == "signout":
                await manager.sign_out(provider)
        except asyncio.CancelledError:
            raise
        except SignInFailed as exc:
            if action == 'signin_refresh':
                raise ValueError(str(exc)) from None
            raise ValueError("Account action could not finish. Check the system keyring and try again.") from None
        except Exception:
            raise ValueError("Account action could not finish. Check the system keyring and try again.") from None
        return {"ok": True}

    async def _key_action(self, action, provider, value):
        task = asyncio.current_task()
        self._key_tasks.add(task)
        try:
            return await self._change_key(action, provider, value)
        finally:
            self._key_tasks.discard(task)

    async def _change_key(self, action, provider, value):
        # Serialize explicit writes and deletion. The synchronous keyring commit
        # follows unlock without another await, so cancellation cannot outlive it.
        async with self._key_lock:
            try:
                if unlock := getattr(self.key_store, "unlock", None):
                    await unlock()
                if self._closed:
                    raise ValueError("Account controls are closed.")
                if action == "api_key_save":
                    self.key_store.write(provider, value)
                else:
                    self.key_store.delete(provider)
                return {"ok": True, "api_key": api_keys.state(provider, store=self.key_store, env=self.env)}
            except asyncio.CancelledError:
                raise
            except Exception:
                raise ValueError("API key could not be changed. Unlock the system keyring and try again.") from None

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._key_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._signin is not None:
            await self._signin.close()
