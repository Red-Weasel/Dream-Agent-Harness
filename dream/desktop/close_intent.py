"""The desktop window's close, delivered to the session when Studio cannot take it (DREAM-687).

The owner answers the close dialog (save to memory with an optional label, or close without saving). With Studio up
that answer goes in as `/quit save <label>` or `/quit nosave`. Without it, it travels here: a small file in the
window's own private folder, beside the session's discovery file, and a signal to the session once the session has
said it is ready for one. No GTK in this module: the window and the terminal session both import it."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import stat
from pathlib import Path

SESSION_FILE_ENV = "DREAM_DESKTOP_SESSION_FILE"
SIGNAL = signal.SIGUSR1
LABEL_MAX = 120
_MAX_BYTES = 4096


def intent_path(session_file) -> Path:
    return Path(session_file).with_name("close-intent.json")


def ready_path(session_file) -> Path:
    return Path(session_file).with_name("close-ready")


def _put(target: Path, text: str) -> None:
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(temporary, target)


def _get(target: Path) -> bytes | None:
    """The bytes of a small regular file of this user's, or None: never through a link, never a large file."""
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > _MAX_BYTES:
            return None
        return os.read(fd, _MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)


def write(session_file, save: bool, label: str = "") -> Path:
    """The owner's answer, written whole or not at all."""
    target = intent_path(session_file)
    _put(target, json.dumps({"save": bool(save), "label": " ".join(str(label or "").split())[:LABEL_MAX]}))
    return target


def read(session_file) -> dict | None:
    raw = _get(intent_path(session_file))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or type(data.get("save")) is not bool or not isinstance(data.get("label", ""), str):
        return None
    return {"save": data["save"], "label": " ".join(data.get("label", "").split())[:LABEL_MAX]}


def mark_ready(session_file, pid: int) -> None:
    _put(ready_path(session_file), str(int(pid)))


def ready_pid(session_file) -> int | None:
    raw = _get(ready_path(session_file))
    try:
        pid = int(raw) if raw else 0
    except ValueError:
        return None
    return pid if pid > 1 else None


def clear(session_file) -> None:
    """Before a session starts: no answer or marker of an earlier one is left for it."""
    for target in (intent_path(session_file), ready_path(session_file)):
        try:
            os.unlink(target)
        except OSError:
            pass


def from_environment() -> Path | None:
    """The session's discovery file, when a desktop window started this process and its folder is private to this
    user. Anything else (no window, a shared folder) gets no close channel: the terminal's own /quit is the way out."""
    raw = os.environ.get(SESSION_FILE_ENV)
    if not raw:
        return None
    path = Path(raw)
    try:
        folder = os.stat(path.parent, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o077:
        return None
    return path


# --- the window's side ---------------------------------------------------------------------------------------------


def catches_signal(pid) -> bool | None:
    """Whether that process has a handler of its own for the close signal, as the kernel reports it (DREAM-693).
    None where that cannot be read (no /proc). A process that does not catch the signal is never sent it: its
    default action would end the process, and a ready marker is only a file."""
    try:
        with open(f'/proc/{int(pid)}/status', encoding='ascii', errors='replace') as handle:
            for line in handle:
                if line.startswith('SigCgt:'):
                    return bool((int(line.split()[1], 16) >> (int(SIGNAL) - 1)) & 1)
    except (OSError, ValueError, IndexError, TypeError):
        return None
    return None


def deliver(session_file, child_pid, save: bool, label: str = "", *, kill=os.kill) -> bool:
    """Write the answer, and signal the session if it is ready for one. True: the session has it and will close as
    chosen (after its current turn). False: no session is ready (still starting, the engine picker, or it is gone);
    the answer is on disk for the session that becomes ready, and the caller does what it did before."""
    try:
        write(session_file, save, label)
    except OSError:
        return False
    if not child_pid or ready_pid(session_file) != child_pid or catches_signal(child_pid) is False:
        return False
    try:
        kill(child_pid, SIGNAL)
    except OSError:
        return False
    return True


# --- the session's side --------------------------------------------------------------------------------------------


def arm(app, label=None) -> None:
    """Once the session's loop runs: take the window's close from here on. An answer already on disk (the window
    closed while this session was starting) is taken now."""
    app._window_close = False
    app._close_session_file = None
    app._close_label = label
    session_file = from_environment()
    if session_file is None:
        return
    loop = asyncio.get_running_loop()

    def received(*_):
        try:
            loop.call_soon_threadsafe(_received, app)
        except RuntimeError:
            pass                                   # the loop is gone: the session is already leaving

    app._close_session_file = session_file         # from here an answer on disk can be taken (Ctrl-D, Ctrl-C)
    try:
        signal.signal(SIGNAL, received)
    except (ValueError, OSError):
        # DREAM-693: not the main thread, so no signal can be taken and the session never says it is ready: the
        # window falls back to the terminal's own keys, and the answer is still read when one arrives.
        adopt(app)
        return
    try:
        mark_ready(session_file, os.getpid())
    except OSError:
        pass                                       # not ready, as far as the window can tell: the same fallback
    adopt(app)


def disarm(app) -> None:
    """The session's loop is over. The signal is ignored from here on, never left at its default action: a late one
    must not kill the cleanup that saves the conversation and unloads a local model."""
    session_file = getattr(app, "_close_session_file", None)
    if session_file is None:
        return
    app._close_session_file = None
    try:
        os.unlink(ready_path(session_file))
    except OSError:
        pass
    try:
        signal.signal(SIGNAL, signal.SIG_IGN)
    except (ValueError, OSError):
        pass


def adopt(app) -> bool:
    """Take the window's answer, exactly as `/quit save <label>` or `/quit nosave` records it."""
    session_file = getattr(app, "_close_session_file", None)
    intent = read(session_file) if session_file is not None else None
    if intent is None:
        return False
    label = getattr(app, "_close_label", None)
    app._exit_consolidate = intent["save"]
    app._exit_label = (label(intent["label"]) if label is not None else intent["label"] or None) if intent["save"] else None
    app._window_close = True
    return True


def _received(app) -> None:
    if adopt(app):
        wake(app)


def wake(app) -> None:
    """Leave the prompt now, whatever is typed in it. During a turn there is nothing to wake: the session's loop sees
    the request when the turn is over."""
    if not getattr(app, "_window_close", False) or not getattr(app, "_accepting_input", False):
        return
    # DREAM-693: whichever input screen is up. The prompt optimizer's Send/Edit is one of its own: it is left as
    # Edit (nothing is sent), and the session's loop then sees the close before anything is dispatched.
    for prompt, leave in ((getattr(app, "_second_prompt", None), {"result": "edit"}),
                          (getattr(getattr(app, "session", None), "app", None), {"exception": EOFError})):
        if prompt is not None and getattr(prompt, "is_running", False):
            try:
                prompt.exit(**leave)
            except Exception:
                pass                               # it is already returning; the loop's own check ends it
            return
    try:
        asyncio.get_running_loop().call_later(0.05, wake, app)      # the prompt box is still being put up
    except RuntimeError:
        pass
