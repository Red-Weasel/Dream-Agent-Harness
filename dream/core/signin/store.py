"""Where a sign-in lives: the system keyring, service "dream", one entry per provider (plan §3.2).

The entry is JSON {"type": "oauth", "provider", "access", "refresh", "expires_at", "account", "project", optional "api_base"}. Only a real
system keyring is accepted (review M7): a null, failing, chained or plaintext-file backend is refused with
StoreUnavailable. `keyring` is imported inside the methods so Dream imports without it (the controller's step R1 adds
the dependency); the tests fake the module and never reach the owner's keyring (the conftest fixture)."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
from concurrent.futures import Future
from dataclasses import asdict, dataclass
from typing import Protocol
from urllib.parse import urlsplit

_LOG = logging.getLogger(__name__)
SERVICE = "dream"
ALLOWED_BACKENDS = ("keyring.backends.SecretService", "keyring.backends.kwallet",
                    "keyring.backends.macOS", "keyring.backends.Windows")
UNAVAILABLE = "No system keyring is available. Install and unlock GNOME Keyring or KWallet, then sign in again."
_HIDDEN = "<hidden>"
_UNLOCK_LOCK = threading.Lock()
_UNLOCK_PENDING: Future | None = None


@dataclass(frozen=True, repr=False)
class Credential:
    provider: str
    access: str
    refresh: str
    expires_at: float            # unix seconds
    account: str | None = None   # an opaque account id (ChatGPT's chatgpt_account_id); never an email
    project: str | None = None   # Gemini's Code Assist project (P4)
    api_base: str | None = None  # Provider-selected service root; transport revalidates its allow-list.

    def __repr__(self) -> str:
        account = _HIDDEN if self.account else None
        return (f"Credential(provider={self.provider!r}, access={_HIDDEN}, refresh={_HIDDEN}, "
                f"expires_at={self.expires_at!r}, account={account!r}, project={self.project!r}, "
                f"api_base={_HIDDEN if self.api_base else None})")


class StoreUnavailable(RuntimeError):
    def __init__(self, message: str = UNAVAILABLE) -> None:
        super().__init__(message)


class StoreLocked(StoreUnavailable):
    def __init__(self) -> None:
        super().__init__("The system keyring is locked. Unlock it to use saved sign-ins.")


class CredentialStore(Protocol):
    def read(self, provider: str) -> Credential | None: ...
    def write(self, credential: Credential) -> None: ...
    def delete(self, provider: str) -> None: ...


def username(provider: str) -> str:
    return f"signin:{provider}"


def dump(credential: Credential) -> str:
    if not _valid_api_base(credential.api_base):
        raise ValueError("Invalid provider API base.")
    return json.dumps(asdict(credential) | {"type": "oauth"}, allow_nan=False)


def _valid_api_base(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password
                    and parsed.port in (None, 443) and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def parse(provider: str, raw: object) -> Credential | None:
    """The credential in a stored value, or None when the value is not one (damaged, or not Dream's)."""
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("type") != "oauth" or data.get("provider") != provider:
        return None
    access, refresh, expires_at = data.get("access"), data.get("refresh"), data.get("expires_at")
    account, project = data.get("account"), data.get("project")
    api_base = data.get("api_base")
    if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
        return None
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    try:
        expires_at = float(expires_at)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(expires_at):
        return None
    if not (account is None or isinstance(account, str)) or not (project is None or isinstance(project, str)):
        return None
    if not _valid_api_base(api_base):
        return None
    return Credential(provider, access, refresh, expires_at, account or None, project or None, api_base)


class KeyringStore:
    """The system keyring. Each call imports keyring and checks the backend; a missing, locked or refused keyring is
    one plain message. Invalid values are absent; passive reads never delete an entry
    that another process may have replaced after this read."""

    def _ring(self):
        try:
            import keyring
        except ImportError:
            raise StoreUnavailable() from None
        try:
            backend = keyring.get_keyring()
        except Exception:
            raise StoreUnavailable() from None
        if not type(backend).__module__.startswith(ALLOWED_BACKENDS):
            raise StoreUnavailable()
        if type(backend).__module__.startswith("keyring.backends.SecretService"):
            from .secret_service import PassiveSecretService
            return PassiveSecretService(backend)
        return keyring

    async def unlock(self) -> None:
        """One explicit unlock shared by concurrent callers, even if a waiter cancels.

        The worker owns the attempt until the blocking OS operation actually ends;
        cancelling an asyncio waiter cannot restart an overlapping native prompt.
        Other supported keyring backends retain their existing behavior.
        """
        global _UNLOCK_PENDING
        with _UNLOCK_LOCK:
            if _UNLOCK_PENDING is None or _UNLOCK_PENDING.done():
                pending = _UNLOCK_PENDING = Future()
                pending.set_running_or_notify_cancel()

                def run():
                    try:
                        ring = self._ring()
                        if unlock := getattr(ring, 'unlock', None):
                            unlock()
                    except StoreUnavailable as exc:
                        pending.set_exception(exc)
                    except Exception:
                        pending.set_exception(StoreUnavailable())
                    else:
                        pending.set_result(None)

                try:
                    threading.Thread(target=run, name='dream-keyring-unlock', daemon=True).start()
                except Exception:
                    pending.set_exception(StoreUnavailable())
            pending = _UNLOCK_PENDING
        waiter = asyncio.wrap_future(pending)
        # Consume a late failure when this waiter's owner was cancelled.
        waiter.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.shield(waiter)

    def read(self, provider: str) -> Credential | None:
        ring = self._ring()
        try:
            raw = ring.get_password(SERVICE, username(provider))
        except StoreUnavailable:
            raise
        except Exception:
            raise StoreUnavailable() from None
        if raw is None:
            return None
        credential = parse(provider, raw)
        if credential is None:
            _LOG.warning("ignored a damaged sign-in entry (provider %s)", provider)
        return credential

    def write(self, credential: Credential) -> None:
        ring = self._ring()
        try:
            ring.set_password(SERVICE, username(credential.provider), dump(credential))
        except StoreUnavailable:
            raise
        except Exception:
            raise StoreUnavailable() from None

    def delete(self, provider: str) -> None:
        ring = self._ring()
        errors = getattr(ring, "errors", None)
        absent = getattr(errors, "PasswordDeleteError", ())   # keyring's "no such entry"; being signed out is the goal
        try:
            ring.delete_password(SERVICE, username(provider))
        except absent:
            return
        except StoreUnavailable:
            raise
        except Exception:
            raise StoreUnavailable() from None


class MemoryStore:
    """A dict; tests, and the conftest fixture's default store."""

    def __init__(self) -> None:
        self._entries: dict[str, Credential] = {}

    async def unlock(self) -> None:
        pass

    def read(self, provider: str) -> Credential | None:
        return self._entries.get(provider)

    def write(self, credential: Credential) -> None:
        self._entries[credential.provider] = credential

    def delete(self, provider: str) -> None:
        self._entries.pop(provider, None)


def default_store() -> CredentialStore:
    return KeyringStore()


def state(provider: str, store: CredentialStore | None = None) -> dict:
    """{"signed", "account", "expires_at"}: signed is True whenever an entry exists (an expired access token is still
    signed in: it refreshes). No token and no email ever."""
    entry = (store if store is not None else default_store()).read(provider)
    return {"signed": entry is not None,
            "account": entry.account if entry else None,
            "expires_at": entry.expires_at if entry else None}
