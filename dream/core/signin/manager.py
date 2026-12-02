"""One active login per provider per manager, a task per login, the credential written to the store
before the status turns "connected" (Rakazo's rules, pi-oauth.ts:773-1037, credited in NOTICE).

The Bots runner (P2b), Studio (P3) and the terminal sign-in (cli.py) drive it: start -> the link or the code card,
status polled until "connected" or "error", submit for a pasted address, cancel, sign_out.
Shared attempt claims prevent another manager or process's logout/new login from
being overwritten by an older OAuth completion. Cancel and close stay local."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict, dataclass
from typing import Callable, Mapping

from . import store as signin_store
from . import refuse_google, unavailable_message
from .credentials import Credentials, SignedOut, credential_guard, intent_guard, current_claim, new_claim
from .oauth import CANCELLED, TIMED_OUT, Begin, Flow, SignInFailed, Transient, plain_error
from .store import CredentialStore

_LOG = logging.getLogger(__name__)
NOT_FOUND = "Sign-in session not found. Start sign-in again."
NOT_PASTE = "This sign-in is not waiting for a pasted code."
REPLACED = "Sign-in replaced."
HISTORY_LIMIT = 128


@dataclass
class _Login:
    id: str
    provider: str
    begin: Begin
    started: float
    generation: int
    claim: str
    state: str = "pending"        # pending | connected | error
    message: str = ""
    task: asyncio.Task | None = None
    stopping: asyncio.Task | None = None
    running: bool = False         # the task entered _run: a cancel from here on reaches the flow's cleanup


@dataclass
class _Beginning:
    task: asyncio.Task
    message: str = ""


class SignIn:
    def __init__(self, store: CredentialStore, flows: Mapping[str, Flow], *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.store = store
        self.flows = dict(flows)
        self._clock = clock
        self._logins: dict[str, _Login] = {}
        self._active: dict[str, _Login] = {}
        self._generations: dict[str, int] = {}
        self._starting: dict[str, _Beginning] = {}
        self._pending_starts: set[asyncio.Task] = set()
        self._cleanup: set[asyncio.Task] = set()
        self._refresh_tasks: set[asyncio.Task] = set()
        self._closed = False

    def _invalidate(self, provider: str, message: str) -> int:
        generation = self._generations.get(provider, 0) + 1
        self._generations[provider] = generation
        pending = self._starting.get(provider)
        if pending is not None and not pending.message:
            pending.message = message
            pending.task.cancel()
        return generation

    def _flow(self, provider: str) -> Flow:
        flow = self.flows.get(provider) if isinstance(provider, str) else None
        if flow is None:
            raise ValueError(unavailable_message(provider))
        return flow

    def _prune(self, _task: asyncio.Task | None = None) -> None:
        """Bound completed history without abandoning an active runner or cleanup."""
        finished = [key for key, login in self._logins.items()
                    if login.state != "pending" and (login.task is None or login.task.done())
                    and (login.stopping is None or login.stopping.done())]
        for key in finished[:-HISTORY_LIMIT]:
            del self._logins[key]

    async def start(self, provider: str, *, method: str | None = None) -> dict:
        """The Begin as a dict plus {"state": "pending"}. A login already open for the provider is replaced first."""
        refuse_google(provider)      # DREAM-834: whatever flows this manager was handed
        flow = self._flow(provider)
        if self._closed:
            raise SignInFailed(CANCELLED)
        # Claim the generation BEFORE begin() can suspend (device authorization
        # makes an HTTP request). Sign-out and newer starts revoke this claim.
        generation = self._invalidate(provider, REPLACED)
        pending = _Beginning(asyncio.current_task())
        self._starting[provider] = pending
        self._pending_starts.add(pending.task)
        begin = login = None
        try:
            active = self._active.get(provider)
            if active is not None:
                await self._stop(active, REPLACED)
            if pending.message:
                raise SignInFailed(pending.message)
            async with intent_guard(provider) as directory_fd:
                if pending.message or self._closed or self._generations.get(provider) != generation:
                    raise SignInFailed(pending.message or CANCELLED)
                claim = new_claim(provider, directory_fd)
            begin = await flow.begin(method=method)
            if self._generations.get(provider) != generation or self._closed:
                raise SignInFailed(pending.message or CANCELLED)
            login = _Login(begin.login_id, provider, begin, self._clock(), generation, claim)
            self._logins[login.id] = login
            self._active[provider] = login
            login.task = asyncio.create_task(self._run(flow, login), name=f"signin:{provider}")
            login.task.add_done_callback(self._prune)
            self._prune()
            while not login.running and not login.task.done():
                await asyncio.sleep(0)
            if pending.message:
                raise SignInFailed(pending.message)
            return asdict(begin) | {"state": "pending"}
        except asyncio.CancelledError:
            if pending.message:
                raise SignInFailed(pending.message) from None
            raise
        except ValueError:
            raise
        except SignInFailed:
            raise
        except Exception as exc:
            _LOG.warning("sign-in to %s could not start: %s", provider, type(exc).__name__)
            raise SignInFailed(plain_error(exc, flow.label)) from exc
        finally:
            try:
                if begin is not None and login is None:
                    await flow.cancel(begin.login_id)
                elif login is not None and (pending.message or pending.task.cancelling()):
                    await self._stop(login, pending.message or CANCELLED)
            finally:
                if self._starting.get(provider) is pending:
                    del self._starting[provider]
                self._pending_starts.discard(pending.task)

    async def _run(self, flow: Flow, login: _Login) -> None:
        try:
            login.running = True
            credential = await flow.wait(login.id)
            if credential.provider != login.provider:
                raise SignInFailed("The sign-in returned credentials for a different provider. Try again.")
            if (login.state != "pending" or self._active.get(login.provider) is not login
                    or self._generations.get(login.provider) != login.generation or self._closed):
                self._finish(login, "error", CANCELLED)
                return
            # Only an explicit account action may request an OS unlock. Do not
            # hold the credential mutation lock while the owner answers it.
            unlock = getattr(self.store, "unlock", None)
            if unlock is not None:
                await unlock()
            async with credential_guard(login.provider):
                # The store lock alone cannot detect logout of an absent entry.
                # Check the shared attempt under its short lock through commit.
                async with intent_guard(login.provider) as directory_fd:
                    if (login.state != "pending" or self._active.get(login.provider) is not login
                            or self._generations.get(login.provider) != login.generation or self._closed
                            or current_claim(login.provider, directory_fd) != login.claim):
                        self._finish(login, "error", CANCELLED)
                        return
                    self.store.write(credential)
        except asyncio.CancelledError:
            self._finish(login, "error", CANCELLED)
            raise
        except Exception as exc:
            _LOG.warning("sign-in to %s failed: %s", login.provider, type(exc).__name__)
            self._finish(login, "error", plain_error(exc, flow.label))
        else:
            self._finish(login, "connected", f"Connected to {flow.label}.")
        finally:
            await flow.cancel(login.id)

    def _finish(self, login: _Login, state: str, message: str) -> None:
        if login.state == "pending":
            login.state, login.message = state, message
        if self._active.get(login.provider) is login:
            del self._active[login.provider]

    async def _stop(self, login: _Login, message: str) -> None:
        await asyncio.shield(self._schedule_stop(login, message))

    async def _drain(self, login: _Login) -> None:
        """Cancel once: a second stop must not interrupt the flow's cleanup."""
        if login.task is not None and not login.task.done():
            login.task.cancel()
            await asyncio.wait({login.task})
        if not login.running:
            await self.flows[login.provider].cancel(login.id)

    def _schedule_stop(self, login: _Login, message: str) -> asyncio.Task:
        self._finish(login, "error", message)
        if login.stopping is None:
            login.stopping = asyncio.create_task(self._drain(login), name=f"signin:cleanup:{login.provider}")
            self._cleanup.add(login.stopping)
            login.stopping.add_done_callback(self._cleanup.discard)
            login.stopping.add_done_callback(self._prune)
        return login.stopping

    async def submit(self, login_id: str, text: str) -> None:
        login = self._logins.get(login_id)
        if login is None or login.state != "pending":
            raise ValueError(NOT_FOUND)
        if login.begin.mode != "auth-url":
            raise ValueError(NOT_PASTE)
        await self.flows[login.provider].submit(login_id, text)

    def status(self, login_id: str) -> dict:
        login = self._logins.get(login_id)
        if login is None:
            return {"state": "error", "message": NOT_FOUND, "provider": None}
        if login.state == "pending" and self._clock() - login.started > login.begin.expires_in:
            self._schedule_stop(login, TIMED_OUT)
        return {"state": login.state, "message": login.message, "provider": login.provider}

    async def cancel(self, login_id: str) -> None:
        login = self._logins.get(login_id)
        if login is not None and login.state == "pending":
            await self._stop(login, CANCELLED)

    async def sign_out(self, provider: str) -> None:
        """Invalidate login immediately, then wait for in-flight refresh before deleting."""
        from . import LABELS
        if not isinstance(provider, str) or provider not in LABELS:
            raise ValueError("Unknown provider.")
        if self._closed:
            raise SignInFailed(CANCELLED)
        generation = self._invalidate(provider, CANCELLED)
        active = self._active.get(provider)
        if active is not None:
            self._schedule_stop(active, CANCELLED)
        async with intent_guard(provider) as directory_fd:
            if self._closed:
                raise SignInFailed(CANCELLED)
            if self._generations.get(provider) != generation:
                raise SignInFailed(REPLACED)
            claim = new_claim(provider, directory_fd)
        unlock = getattr(self.store, "unlock", None)
        if unlock is not None:
            await unlock()
        async with credential_guard(provider):
            async with intent_guard(provider) as directory_fd:
                if self._closed:
                    raise SignInFailed(CANCELLED)
                if self._generations.get(provider) != generation or current_claim(provider, directory_fd) != claim:
                    raise SignInFailed(REPLACED)
                self.store.delete(provider)

    async def refresh(self, provider: str) -> dict:
        """Explicit owner action; rotates saved ChatGPT credentials without model work."""
        refuse_google(provider)
        if provider != 'codex':
            raise ValueError('Refresh sign-in is available for ChatGPT. Use Sign in again for other providers.')
        flow = self._flow(provider)
        if self._closed:
            raise SignInFailed(CANCELLED)
        if provider in self._starting or (provider in self._active and self._active[provider].state == 'pending'):
            raise SignInFailed('Finish or cancel the pending sign-in before refreshing.')
        generation = self._generations.get(provider, 0)
        task = asyncio.current_task()
        self._refresh_tasks.add(task)
        try:
            if unlock := getattr(self.store, 'unlock', None):
                await unlock()
            if self._closed or self._generations.get(provider, 0) != generation:
                raise SignInFailed(CANCELLED)
            await Credentials(provider, self.store, flow).refresh()
            if self._closed or self._generations.get(provider, 0) != generation:
                raise SignInFailed('The sign-in changed. Check account status before trying again.')
            return {'message': 'ChatGPT sign-in refreshed. Interrupted work remains paused.'}
        except SignedOut:
            raise SignInFailed('ChatGPT needs a new sign-in. Choose Sign in again.') from None
        except Transient:
            raise SignInFailed('ChatGPT sign-in could not be refreshed. Try again, or choose Sign in again.') from None
        finally:
            self._refresh_tasks.discard(task)

    def state(self, provider: str) -> dict:
        active = self._active.get(provider)
        return signin_store.state(provider, self.store) | {"login": self.status(active.id) if active else None}

    async def close(self) -> None:
        """The process is stopping: every login cancelled, every task finished, every listener closed."""
        self._closed = True
        refreshing = list(self._refresh_tasks)
        for task in refreshing:
            task.cancel()
        for provider in set(self._starting) | set(self._active):
            self._invalidate(provider, CANCELLED)
        for login in list(self._active.values()):
            self._schedule_stop(login, CANCELLED)
        # A completed wait may already have removed its active entry while its
        # finally block is still closing the listener. Drain those runners too.
        runners = {login.task for login in self._logins.values() if login.task is not None and not login.task.done()}
        tasks = list(self._pending_starts | self._cleanup | runners | set(refreshing))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
