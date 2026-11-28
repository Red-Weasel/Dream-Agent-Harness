"""Explicit API-provider secrets in the same protected OS keyring as sign-ins.

Entries use a separate namespace from OAuth credentials. Environment keys take
precedence. Reads never unlock the keyring, write files, or contact a provider.
"""
from __future__ import annotations

import os
from typing import Mapping

from .signin.store import KeyringStore as OAuthKeyring, StoreUnavailable, SERVICE

PROVIDERS = {"openai": ("OpenAI API", "OPENAI_API_KEY"), "xai": ("xAI API", "XAI_API_KEY")}


def provider_key(provider: object) -> str:
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError("Choose a supported API provider.")
    return provider


def validate(value: object) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 8192
            or any(ord(c) <= 32 or ord(c) >= 127 for c in value)):
        raise ValueError("Enter an API key without spaces or control characters, up to 8192 characters.")
    return value


class KeyStore:
    def __init__(self) -> None:
        self._oauth = OAuthKeyring()

    async def unlock(self) -> None:
        await self._oauth.unlock()

    def read(self, provider: str) -> str | None:
        name = "api-key:" + provider_key(provider)
        ring = self._oauth._ring()
        try:
            value = ring.get_password(SERVICE, name)
        except Exception:
            raise StoreUnavailable() from None
        if value is None:
            return None
        try:
            return validate(value)
        except ValueError:
            return None  # A passive read never deletes a damaged or replaced entry.

    def write(self, provider: str, value: str) -> None:
        name, value = "api-key:" + provider_key(provider), validate(value)
        ring = self._oauth._ring()
        try:
            ring.set_password(SERVICE, name, value)
        except Exception:
            raise StoreUnavailable() from None

    def delete(self, provider: str) -> None:
        name = "api-key:" + provider_key(provider)
        ring = self._oauth._ring()
        absent = getattr(getattr(ring, "errors", None), "PasswordDeleteError", ())
        try:
            ring.delete_password(SERVICE, name)
        except absent:
            pass
        except Exception:
            raise StoreUnavailable() from None


def default_store() -> KeyStore:
    return KeyStore()


def resolve(provider: str, *, store=None, env: Mapping[str, str] | None = None) -> str:
    """Provider transport credential lookup, preserving environment precedence."""
    provider_key(provider)
    source = os.environ if env is None else env
    if value := source.get(PROVIDERS[provider][1]):
        return value
    try:
        return (store if store is not None else default_store()).read(provider) or ""
    except StoreUnavailable:
        return ""


def state(provider: str, *, store=None, env: Mapping[str, str] | None = None) -> dict:
    provider_key(provider)
    label, name = PROVIDERS[provider]
    environment = bool((os.environ if env is None else env).get(name))
    try:
        saved = bool((store if store is not None else default_store()).read(provider))
        available = True
    except StoreUnavailable:
        saved, available = None, False
    source = "environment" if environment else "keyring" if saved else None
    if environment:
        detail = f"{name} is active. A saved key takes effect after this environment key is removed."
    elif saved:
        detail = "Saved in the system keyring. Used by new API connections; validity has not been tested."
    elif not available:
        detail = "System keyring unavailable or locked. Unlock it to manage a saved key."
    else:
        detail = "No API key configured."
    return {"provider": provider, "label": label, "configured": bool(source), "source": source,
            "saved": saved, "environment": environment, "env_name": name,
            "store_available": available, "detail": detail}
