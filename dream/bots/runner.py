"""The Bots runner process (DREAM-300): one per machine, behind the Bots page.

It takes the single-instance lock, serves the page on a loopback port with its own token, publishes the address in
a 0600 discovery file under the bots root, and leaves when it is told to (SIGTERM, SIGINT, the stop event) or when
the parent that started it dies. A second ``dream bots host`` finds the lock held, announces the live address and
exits 0, so the desktop attaches instead of starting a second runner. Not a daemon: it dies with the desktop or the
terminal that ran it. The bots are Engine/backend objects owned in-process by dream/bots/host.py. The only web
server is this runner's page server; bot turns use direct method calls and callbacks.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import stat
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Awaitable, Callable

from ..desktop.protocol import session_address
from .server import BotsServer

DISCOVERY_VERSION = 1
# The parent is re-checked this often: PR_SET_PDEATHSIG covers the common case, the check covers the rest.
PARENT_CHECK_SECONDS = 5.0


def empty_state() -> dict:
    """The page's state with nothing in it (the keys of bots-sample.js), a fresh object every call."""
    return {"ENGINES": [], "PERMISSIONS": {}, "MODELS": {}, "APPS": {"servers": [], "plugins": [], "skills": 0},
            "LIBRARY": [], "style": "clouds", "bots": [], "groups": [], "start": {}}


def write_discovery(path: Path, url: str) -> None:
    """Publish our address: a sibling temporary file (mkstemp: 0600 whatever the umask), fsync, rename, so a reader
    sees a complete old or new document and never a partial one."""
    payload = {"url": url, "pid": os.getpid(), "version": DISCOVERY_VERSION}
    fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_discovery(path: Path) -> tuple[str, str] | None:
    """(base, token) of the live runner the file names: a 0600 regular file of ours, a format we know, a pid that is
    alive, and a token-guarded loopback address; else None."""
    try:
        info = os.lstat(path)
        owner = getattr(os, "getuid", None)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or (owner is not None and info.st_uid != owner())):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != DISCOVERY_VERSION:
        return None
    pid = data.get("pid")
    if not isinstance(pid, int) or pid <= 0 or not _alive(pid):
        return None
    return session_address(path, pid)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists; it is just not ours to signal
    return True


def take_lock(path: Path) -> int | None:
    """The runner's lock, held by one process for its lifetime; None when another process holds it. The descriptor
    is not inherited by the bot processes (Python opens it non-inheritable), so it dies with the runner."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _set_parent_death_signal() -> None:
    """Linux: SIGTERM from the kernel the moment the parent exits (PR_SET_PDEATHSIG). Elsewhere, and if the call
    fails, the periodic check in guard_parent() still notices."""
    if not sys.platform.startswith("linux"):
        return
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        libc.prctl(1, int(signal.SIGTERM), 0, 0, 0)  # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass


def guard_parent(pid: int, on_loss: Callable[[], None]) -> asyncio.Task:
    """Call on_loss() once the parent is gone: the death signal does it at once; this task re-checks every
    PARENT_CHECK_SECONDS in case the signal was set after the parent had already left."""
    _set_parent_death_signal()

    async def watch() -> None:
        while True:
            await asyncio.sleep(PARENT_CHECK_SECONDS)
            if not _alive(pid):
                on_loss()
                return

    return asyncio.get_running_loop().create_task(watch())


def _remove_own_discovery(path: Path) -> None:
    """Never remove a file a newer runner has written since."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("pid") == os.getpid():
            path.unlink()
    except (OSError, ValueError):
        pass


async def serve(*, parent: int | None = None,
                host_factory: Callable[[BotsServer], Awaitable[object]] | None = None,
                announce: Callable[[str], None] = print,
                stop_event: asyncio.Event | None = None) -> int:
    """Run the runner until it is stopped; 0 when it ran, and 0 at once when another runner already holds the
    lock (its address is announced, so the caller attaches). ``host_factory`` builds the bots' host once the
    server is up (B2); ``stop_event`` is the stop seam for tests and callers that run it in-process."""
    from . import paths

    root = paths.root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    discovery = paths.runner_discovery()
    lock = take_lock(paths.runner_lock())
    if lock is None:
        found = read_discovery(discovery)
        if found is None:
            announce("Bots is already starting in another process. Try `dream bots url` in a moment.")
        else:
            base, token = found
            announce(f"Bots is already running at {base}/#token={token}")
        return 0

    stop = stop_event if stop_event is not None else asyncio.Event()
    server = BotsServer(state_provider=empty_state)
    loop = asyncio.get_running_loop()
    # The way out, last in first out; every step runs whatever an earlier one raised, and the first failure is raised.
    async with AsyncExitStack() as on_exit:
        # The signal handlers stay until the very end: a second SIGTERM (the desktop's, then the parent-death one)
        # or a second Ctrl-C while the host is still stopping only sets the event again, instead of killing us
        # partway through the cleanup.
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                continue  # no loop signals on this platform or thread; the stop event and the parent guard remain
            on_exit.callback(loop.remove_signal_handler, sig)
        # The lock goes once everything of ours is gone: only then may a new runner start.
        on_exit.callback(os.close, lock)
        on_exit.callback(_remove_own_discovery, discovery)
        on_exit.push_async_callback(server.stop)
        await server.start()
        write_discovery(discovery, server.url)
        announce(f"Bots page: {server.url}")
        if parent:
            on_exit.push_async_callback(_cancel, guard_parent(parent, stop.set))
        if host_factory is not None:
            host = await host_factory(server)
            on_exit.push_async_callback(host.stop)
        await stop.wait()
    return 0


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
