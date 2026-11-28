"""The runtime side of a sign-in (plan D2, review C2): one Credentials per provider per process, refreshed when less
than five minutes remain, under an in-process lock and a per-provider lock file every Dream process shares.

Inside the lock the entry is read again: another process's newer entry is adopted without a request. After the
request the entry is read once more: a sign-out or a new sign-in that landed meanwhile wins, and the refreshed tokens
are discarded. A refresh the provider refuses for good deletes the entry only while the store still holds the exact
material that failed (the stale-failure fence, Rakazo pi-oauth.ts:471-498 and pi-credentials.ts:81-131, credited in
NOTICE); a transient failure keeps it. Every token seen is registered for scrub()."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from . import scrub as _scrub
from . import store as signin_store
from .oauth import Flow, Retired, Transient
from .store import Credential, CredentialStore

_LOG = logging.getLogger(__name__)
LOCK_DIR: Path | None = None       # the conftest fixture points it at tmp_path
REFRESH_MARGIN = 300.0             # seconds before expiry at which a refresh starts
LOCK_WAIT = 30.0                   # seconds to wait for another process's refresh
LOCK_POLL = 0.05
LOCK_BUSY = "Another Dream process is updating the sign-in; try again."
COORDINATION_UNAVAILABLE = "Sign-in coordination files are unavailable or unsafe. Check the private runtime directory."
_REGISTRY: dict[str, "Credentials"] = {}

secrets = _scrub.secrets
scrub = _scrub.scrub


def _register_credential(credential: Credential):
    _scrub.register(credential.access, credential.refresh)
    if credential.provider == 'copilot':
        from .copilot import register_credential_secrets
        register_credential_secrets(credential)


class SignedOut(RuntimeError):
    """No usable sign-in for the provider: the owner signs in (again) from Settings > Models."""


def _label(provider: str) -> str:
    from . import LABELS
    return LABELS.get(provider, provider)


def first_message(provider: str) -> str:
    return f"Sign in to {_label(provider)} first (Settings > Models)."


def again_message(provider: str) -> str:
    return f"Sign in to {_label(provider)} again (Settings > Models): the saved sign-in was refused."


def lock_dir() -> Path:
    """LOCK_DIR, else $XDG_RUNTIME_DIR/dream/signin, else <tempdir>/dream-signin-<uid>; created 0700."""
    if LOCK_DIR is not None:
        path = Path(LOCK_DIR)
    elif os.environ.get("XDG_RUNTIME_DIR"):
        path = Path(os.environ["XDG_RUNTIME_DIR"]) / "dream" / "signin"
    else:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        path = Path(tempfile.gettempdir()) / f"dream-signin-{uid}"
    fd = _open_directory(path)
    os.close(fd)
    return path


def _open_directory(path: Path) -> int:
    """Create/open the private leaf through no-follow directory descriptors."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in Path(os.path.abspath(path)).parts[1:]:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise OSError("unsafe directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _private_file(fd: int, *, max_size: int | None = None) -> None:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077 or max_size is not None and info.st_size > max_size):
        raise OSError("unsafe coordination file")


@asynccontextmanager
async def _guard(provider: str, suffix: str, *, directory: Path | None = None):
    """Serialize refresh, login persistence and sign-out across Dream processes.

    Nonblocking flock keeps the event loop responsive. Cancellation/timeout closes
    the waiter descriptor; cancellation inside the body releases the held lock.
    Synchronous store operations must not acquire this guard recursively.
    """
    import fcntl
    from . import LABELS

    if not isinstance(provider, str) or provider not in LABELS:
        raise ValueError("Unknown provider.")
    directory_fd = fd = None
    try:
        directory_fd = _open_directory(directory if directory is not None else lock_dir())
        fd = os.open(f"{provider}.{suffix}", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory_fd)
        _private_file(fd)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Transient(LOCK_BUSY) from None
                await asyncio.sleep(LOCK_POLL)
        yield directory_fd
    except OSError:
        raise Transient(COORDINATION_UNAVAILABLE) from None
    finally:
        if fd is not None:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)


def credential_guard(provider: str, *, directory: Path | None = None):
    """Serialize refresh and keyring mutations through a validated private file."""
    return _guard(provider, "lock", directory=directory)


def intent_guard(provider: str, *, directory: Path | None = None):
    """Short shared login/logout claim lock. Never hold across network or unlock."""
    return _guard(provider, "intent.lock", directory=directory)


def current_claim(provider: str, directory_fd: int) -> str | None:
    """Read only a bounded nonsecret UUID while holding intent_guard."""
    from . import LABELS
    if provider not in LABELS:
        raise ValueError("Unknown provider.")
    try:
        fd = os.open(f"{provider}.epoch", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    try:
        _private_file(fd, max_size=33)
        value = os.read(fd, 34)
        if len(value) != 33 or value[-1:] != b"\n" or any(c not in b"0123456789abcdef" for c in value[:32]):
            raise OSError("invalid claim")
        return value[:32].decode("ascii")
    finally:
        os.close(fd)


def new_claim(provider: str, directory_fd: int) -> str:
    """Replace the shared attempt epoch atomically. Contains no account data."""
    current_claim(provider, directory_fd)  # Refuse corrupt, linked or unsafe existing markers.
    claim = uuid.uuid4().hex
    temporary = f".{provider}.{claim}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
    try:
        content = (claim + "\n").encode("ascii")
        if os.write(fd, content) != len(content):
            raise OSError("incomplete claim")
        os.fsync(fd)
        os.replace(temporary, f"{provider}.epoch", src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        os.close(fd)
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
    return claim


def credentials_for(provider: str, *, store: CredentialStore | None = None, flow: Flow | None = None,
                    clock: Callable[[], float] = time.time,
                    on_refresh: Callable[[str], None] | None = None) -> "Credentials":
    """ONE object per provider per process; the first call's arguments stick. reset() empties the registry (tests)."""
    existing = _REGISTRY.get(provider)
    if existing is not None:
        return existing
    if flow is None:
        from . import flow_for
        flow = flow_for(provider)
    created = Credentials(provider, store if store is not None else signin_store.default_store(), flow,
                          clock=clock, on_refresh=on_refresh)
    _REGISTRY[provider] = created
    return created


def reset() -> None:
    _REGISTRY.clear()
    _scrub.clear()


class Credentials:
    def __init__(self, provider: str, store: CredentialStore, flow: Flow, *,
                 clock: Callable[[], float] = time.time, on_refresh: Callable[[str], None] | None = None,
                 lock_dir: Path | None = None) -> None:
        self.provider = provider
        self.store = store
        self.flow = flow
        self._clock = clock
        self._on_refresh = on_refresh
        self._lock_dir = lock_dir
        self._lock = asyncio.Lock()

    async def current(self) -> Credential:
        """The stored credential, refreshed first when less than REFRESH_MARGIN seconds remain."""
        stored = self.store.read(self.provider)
        if stored is None:
            raise SignedOut(first_message(self.provider))
        _register_credential(stored)
        if stored.expires_at - self._clock() >= REFRESH_MARGIN:
            return stored
        return await self._refresh(stored)

    async def bearer(self) -> str:
        return (await self.current()).access

    async def auth_epoch(self) -> str | None:
        """Nonsecret owner-intent revision for a request's sign-in fencing."""
        async with intent_guard(self.provider, directory=self._lock_dir) as directory_fd:
            return current_claim(self.provider, directory_fd)

    async def check_auth_epoch(self, expected: str | None) -> None:
        if await self.auth_epoch() != expected:
            raise SignedOut("The sign-in changed during the request. Send it again after sign-in finishes.")

    async def refresh(self) -> Credential:
        """Explicit owner refresh, even when the saved expiry is still in the future."""
        stored = self.store.read(self.provider)
        if stored is None:
            raise SignedOut(first_message(self.provider))
        _register_credential(stored)
        return await self._refresh(stored, fence_intent=True)

    async def refresh_rejected(self, access: str) -> Credential:
        """Refresh exactly the rejected bearer, or adopt a concurrent replacement.

        Callers retain request-local account identity and decide whether replay is
        safe. This method never sends a model request or revives a signed-out entry.
        """
        if not isinstance(access, str) or not access:
            raise ValueError("A rejected bearer is required.")
        stored = self.store.read(self.provider)
        if stored is None:
            raise SignedOut(first_message(self.provider))
        _register_credential(stored)
        if stored.access != access:
            return self._adopt(stored)
        return await self._refresh(stored, fence_intent=True)

    async def _refresh(self, seen: Credential, *, fence_intent: bool = False) -> Credential:
        # Login/logout can claim intent before acquiring the credential lock.
        # Explicit/rejected refresh must not publish/adopt after that intent changes.
        # Ordinary expiry refresh retains its existing serialized-mutation contract.
        async with intent_guard(self.provider, directory=self._lock_dir) as directory_fd:
            claim = current_claim(self.provider, directory_fd)

        def check_claim(directory_fd):
            if fence_intent and current_claim(self.provider, directory_fd) != claim:
                raise SignedOut("The sign-in changed while refreshing. Try again after sign-in finishes.")

        async with self._lock:
            async with credential_guard(self.provider, directory=self._lock_dir):
                async with intent_guard(self.provider, directory=self._lock_dir) as directory_fd:
                    check_claim(directory_fd)
                    stored = self.store.read(self.provider)
                    if stored is None:
                        raise SignedOut(first_message(self.provider))
                    if stored != seen:
                        return self._adopt(stored)
                try:
                    fresh = await self.flow.refresh(stored)
                except Retired as retired:
                    async with intent_guard(self.provider, directory=self._lock_dir) as directory_fd:
                        check_claim(directory_fd)
                        if self.store.read(self.provider) == stored:
                            self.store.delete(self.provider)
                            _LOG.info("signin_retired provider=%s reason=%s", self.provider, retired.reason)
                            raise SignedOut(retired.message or again_message(self.provider)) from None
                        newer = self.store.read(self.provider)
                        if newer is None:
                            raise SignedOut(first_message(self.provider)) from None
                        return self._adopt(newer)
                _register_credential(fresh)
                if fresh.provider != self.provider:
                    raise Transient("The sign-in refresh returned credentials for a different provider. Try again.")
                async with intent_guard(self.provider, directory=self._lock_dir) as directory_fd:
                    check_claim(directory_fd)
                    current = self.store.read(self.provider)
                    if current != stored:          # a sign-out or a new sign-in wins
                        if current is None:
                            raise SignedOut(first_message(self.provider))
                        return self._adopt(current)
                    self.store.write(fresh)
                _LOG.info("signin_refresh provider=%s", self.provider)
                if self._on_refresh is not None:
                    self._on_refresh(self.provider)
                return fresh

    def _adopt(self, stored: Credential) -> Credential:
        """Another process (or the other caller on this object) already refreshed: no request."""
        _LOG.info("signin_refresh_adopted provider=%s", self.provider)
        _register_credential(stored)
        return stored

