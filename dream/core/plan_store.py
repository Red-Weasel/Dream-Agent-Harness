"""Which file is a conversation's plan (DREAM-598, DREAM-611).

PLAN.md in the workspace is the plan of a folder that has one conversation at a time. Two conversations working
in the same folder both wrote it: the second replaced the first's phases, and a compaction then handed the first
the second's lessons as its own. So the file belongs to ONE live conversation at a time:

- The first conversation to use the plan takes PLAN.md and holds a lock for as long as it lives. The lock is the
  operating system's (flock on an open file): it goes when the conversation's engine stops, and when its process
  ends or crashes. Nothing is written down that could go stale.
- The lock file is not in the workspace (DREAM-611). It is in the folder all of this user's Dream processes keep
  their locks in (tools/safe_write._lock_folder), named for the workspace folder itself: its device and inode.
  So nothing done to the workspace's contents (.dream removed, a folder that cannot be written) gives PLAN.md a
  second holder; a renamed folder is the same workspace, and another folder under the old name is not.
- A conversation that finds PLAN.md held by another live conversation keeps its plan in
  `.dream/plans/<session id>/PLAN.md` instead, for the rest of its life. It never reads or writes PLAN.md.
  So does a conversation that can get no lock at all: without one nothing shows that it is alone in the folder,
  and that is never assumed.
- Once the holder has ended, the next new conversation to use the plan takes PLAN.md over, with the plan and the
  lessons it was left.

`plan_path` is the one place that answers the question. update_plan, the lessons a compaction or a Handoff carries
and the Memories board all ask it. `saved_plan` and `held_path` only look: they take nothing.
"""

from __future__ import annotations

import atexit
import errno
import hashlib
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

PLAN_NAME = "PLAN.md"
_FOLDER = (".dream", "plans")          # under the workspace: each conversation's own plan
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")


@dataclass
class _Claim:
    own: bool                 # the conversation's own file under .dream/plans/; else PLAN.md
    lock: int | None = None   # the descriptor that holds PLAN.md's lock ...
    lock_file: str = ""       # ... the lock file it is on ...
    pid: int = 0              # ... and the process that took it (a forked copy must not remove the file)


# (the workspace folder's device and inode, session id) -> what that conversation has there
_CLAIMS: dict[tuple[tuple[int, int], str], _Claim] = {}
_GUARD = threading.Lock()


def plan_path(workspace: Path | str, session_id: str | None, *, create: bool = False) -> Path | None:
    """The plan file of conversation `session_id` in `workspace`: PLAN.md there, or the conversation's own file
    while another live conversation holds PLAN.md. Once given, the answer stays the same for as long as the
    conversation lives. `create`: the caller is about to write the plan. Without it, None means there is no plan
    to read yet (and nothing was taken).

    Without a `session_id` the caller keeps no plan of its own (a helper agent, a bot, a tool): it gets the plan of
    the conversation in this process that works in this folder, else PLAN.md -- or None unless it is certain that
    no live conversation somewhere else holds PLAN.md."""
    workspace = Path(os.path.abspath(workspace))
    shared = workspace / PLAN_NAME
    identity = _identity(workspace)
    with _GUARD:
        if not session_id:
            here = [(session, claim) for (where, session), claim in _CLAIMS.items() if where == identity]
            if len(here) == 1:
                return _own_plan(workspace, here[0][0]) if here[0][1].own else shared
            return shared if not here and _held(identity) is False else None
        own = _own_plan(workspace, session_id)
        key = (identity, session_id)
        claim = _CLAIMS.get(key) if identity is not None else None
        if claim is not None and claim.lock is not None and not _same_file(claim.lock, claim.lock_file):
            _drop(key)                       # its lock file is gone from the lock folder: it holds nothing, ask again
            claim = None
        if claim is None:
            if _has_own(workspace, own.parent.name):
                claim = _Claim(own=True)     # its own plan, from before a restart
            elif not create and not os.path.lexists(shared):
                return None
            else:
                try:
                    taken = _take(identity)
                except OSError:
                    # DREAM-611: no lock can be had (nowhere to keep one, no descriptor left). Without a lock
                    # nothing shows that this conversation is alone in the folder, so it is not assumed: it keeps
                    # to its own file and PLAN.md is left alone. Not remembered: asked again next time.
                    if not create:
                        return None
                    _make_own_folder(workspace, own.parent.name)
                    return own
                claim = _Claim(False, *taken, os.getpid()) if taken is not None else _Claim(own=True)
            _CLAIMS[key] = claim
        if not claim.own:
            if create:
                _note_writer(identity, session_id)      # DREAM-630: whose plan PLAN.md is from now on
            return shared
        try:
            _make_own_folder(workspace, own.parent.name)
        except OSError:
            if create:
                raise
        return own


def held_path(workspace: Path | str, session_id: str | None) -> Path | None:
    """DREAM-605: the plan file this conversation already has, found WITHOUT taking one. None while it has used
    no plan: a watcher that only wants to know whether its plan changed must not take PLAN.md by looking."""
    if not session_id:
        return None
    workspace = Path(os.path.abspath(workspace))
    with _GUARD:
        claim = _CLAIMS.get((_identity(workspace), session_id))
        if claim is None:
            return None
        return _own_plan(workspace, session_id) if claim.own else workspace / PLAN_NAME


def unheld(workspace: Path | str) -> bool:
    """DREAM-781: whether it is certain that no live conversation holds PLAN.md in this folder. Only looks."""
    identity = _identity(Path(os.path.abspath(workspace)))
    with _GUARD:
        if any(where == identity and not claim.own for (where, _), claim in _CLAIMS.items()):
            return False
        return _held(identity) is False


def saved_plan(workspace: Path | str, session_id: str | None, reader: str | None = None) -> Path | None:
    """DREAM-611: the plan a SAVED conversation left, for quoting when it is resumed into another: its own file
    if it kept one, else the folder's PLAN.md. This only looks: no lock is taken, no folder is made, and no link
    on the way to its own file is followed. None when a live conversation other than `reader` (the one resuming)
    holds PLAN.md now, or that cannot be ruled out: PLAN.md is then that conversation's plan, not the saved one's."""
    workspace = Path(os.path.abspath(workspace))
    if session_id and _has_own(workspace, _own_folder(session_id)):
        return _own_plan(workspace, session_id)
    identity = _identity(workspace)
    with _GUARD:
        holders = [session for (where, session), claim in _CLAIMS.items() if where == identity and not claim.own]
        free = holders == [reader] if holders else _held(identity) is False
    if not free:
        return None
    # DREAM-630 (Codex 14b): a later conversation may have taken PLAN.md and rewritten it since. The lock says who
    # holds the file now, not whose words are in it; the record of who last took it for writing does. Another
    # conversation's: not quoted as this one's. No record (a plan from before the record was kept): as before.
    writer = _last_writer(identity)
    if session_id and writer is not None and writer != session_id:
        return None
    return workspace / PLAN_NAME


_WRITERS: dict[tuple[int, int] | None, str] = {}      # what this process last recorded, so it is written once


def _writer_record(identity: tuple[int, int] | None) -> Path | None:
    """Where Dream keeps which conversation last took a folder's PLAN.md for writing: its own data folder, by
    the folder's device and inode. Nothing is added to the owner's workspace."""
    if identity is None:
        return None
    from .. import config
    return Path(config.DATA_DIR) / "plan-writers" / f"{identity[0]}-{identity[1]}"


def _note_writer(identity: tuple[int, int] | None, session_id: str) -> None:
    if _WRITERS.get(identity) == session_id:
        return
    record = _writer_record(identity)
    if record is None:
        return
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        scratch = record.with_name(f"{record.name}.{os.getpid()}")
        scratch.write_text(session_id, encoding="utf-8")
        os.replace(scratch, record)
        _WRITERS[identity] = session_id
    except OSError:
        pass                                # no record: a later resume quotes the plan as it did before


def _last_writer(identity: tuple[int, int] | None) -> str | None:
    record = _writer_record(identity)
    try:
        return (record.read_text(encoding="utf-8").strip() or None) if record is not None else None
    except (OSError, UnicodeError):
        return None


def release(session_id: str | None) -> None:
    """The conversation has ended: it lets go of its plan file, so the next one here can take PLAN.md over."""
    with _GUARD:
        for key in [k for k in _CLAIMS if k[1] == session_id]:
            _drop(key)


def shown_name(path: Path | str, workspace: Path | str) -> str:
    """How the model is told the file: "PLAN.md", or the path under the workspace when it is the conversation's
    own (read_file takes that path as it is)."""
    try:
        return Path(path).relative_to(Path(os.path.abspath(workspace))).as_posix()
    except ValueError:
        return str(path)


def own_plan_folders(path: Path | str, workspace: Path | str) -> tuple[str, ...] | None:
    """The folders between `workspace` and `path` when `path` is spelled as a conversation's own plan there
    (".dream", "plans", <its folder>); None for any other file. Going by the names only: `open_below` is what
    opens them."""
    try:
        parts = Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(workspace))).parts
    except ValueError:
        return None
    return parts[:-1] if len(parts) == 4 and parts[:2] == _FOLDER and parts[3] == PLAN_NAME else None


def open_below(folder: int, names: tuple[str, ...], *, create: bool = False) -> int:
    """A descriptor for <folder>/<names...>, every part opened through the one before it without following a link;
    with `create` a missing part is made (owner-only). `folder` is an open folder the caller has pinned, and stays
    the caller's. OSError when a part is missing, or is a link or not a folder."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.dup(folder)
    try:
        for part in names:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _drop(key: tuple) -> None:
    claim = _CLAIMS.pop(key, None)
    if claim is None or claim.lock is None:
        return
    try:
        # The lock folder keeps no file for a workspace nobody is planning in. Removed while the lock is still
        # held: whoever opened it meanwhile finds it is no longer the file in the folder and opens the new one.
        if claim.pid == os.getpid() and _same_file(claim.lock, claim.lock_file):
            os.unlink(claim.lock_file)
    except OSError:
        pass
    try:
        os.close(claim.lock)
    except OSError:
        pass


@atexit.register
def _let_go() -> None:
    """A process that ends without stopping its engines still leaves no lock file behind."""
    if _GUARD.acquire(timeout=1):
        try:
            for key in list(_CLAIMS):
                _drop(key)
        finally:
            _GUARD.release()


def _identity(workspace: Path) -> tuple[int, int] | None:
    """The workspace folder itself, whatever it is called: its device and inode. None when it cannot be read."""
    try:
        info = os.stat(workspace)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def _own_folder(session_id: str) -> str:
    return session_id if _SAFE_ID.fullmatch(session_id) else hashlib.sha256(session_id.encode()).hexdigest()[:24]


def _own_plan(workspace: Path, session_id: str) -> Path:
    return workspace.joinpath(*_FOLDER, _own_folder(session_id), PLAN_NAME)


def _has_own(workspace: Path, name: str) -> bool:
    """Whether the conversation already has a plan file of its own here (no link on the way to it is followed)."""
    try:
        folder = _open_folder(workspace, (*_FOLDER, name), create=False)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.stat(PLAN_NAME, dir_fd=folder, follow_symlinks=False).st_mode)
    except OSError:
        return False
    finally:
        os.close(folder)


def _open_folder(workspace: Path, names: tuple[str, ...], *, create: bool) -> int:
    """A descriptor for <workspace>/<names...>, every part opened without following a link; with `create` the
    parts under the workspace are made (owner-only) when missing. OSError when a part is missing or is a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parts = workspace.parts
    fd = os.open(parts[0], flags)
    try:
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return open_below(fd, names, create=create)
    finally:
        os.close(fd)


def _make_own_folder(workspace: Path, name: str) -> None:
    """`.dream/plans/<name>/` under the workspace, made when missing. OSError when it cannot be (a link or a file
    where one of the folders would be, a workspace that cannot be written)."""
    plans = _open_folder(workspace, _FOLDER, create=True)
    try:
        _keep_out_of_git(plans)
        os.close(open_below(plans, (name,), create=True))
    finally:
        os.close(plans)


def _keep_out_of_git(folder: int) -> None:
    """Dream's plans folder ignores itself (as .dream/raw does), so a conversation's own plan adds nothing to the
    owner's `git status` and is never staged by accident. Left alone when it is already there."""
    try:
        fd = os.open(".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=folder)
    except OSError:
        return
    try:
        os.write(fd, b"*\n")
    except OSError:
        pass
    finally:
        os.close(fd)


def _lock_file(identity: tuple[int, int] | None) -> str:
    """Where PLAN.md's lock for that workspace folder is kept. OSError when there is nowhere to keep one."""
    if identity is None:
        raise OSError(errno.ENOTDIR, "The workspace folder cannot be read")
    from ..tools import safe_write           # here, not at the top: tools/project imports this module
    folder = safe_write._lock_folder()
    if folder is None:
        raise OSError(errno.ENOLCK, "This user has no folder to keep a lock in")
    return os.path.join(folder, f"plan-{identity[0]:x}-{identity[1]:x}.lock")


def _flock():
    try:
        import fcntl
    except ImportError as exc:               # not on this platform: there is no lock to be had
        raise OSError(errno.ENOSYS, "File locks are not available here") from exc
    return fcntl


def _take(identity: tuple[int, int] | None) -> tuple[int, str] | None:
    """PLAN.md's lock for a new holder: (the descriptor that holds it from now on, its lock file), or None when
    another live conversation has it. OSError when no lock can be had."""
    fcntl = _flock()
    name = _lock_file(identity)
    for _ in range(5):
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            taken = False
            for last in (False, False, True):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    taken = True
                    break
                except BlockingIOError:
                    # A holder keeps the lock for its whole life. A reader's look at it (_held) lasts
                    # microseconds: ask again before deciding that it is held.
                    if not last:
                        time.sleep(0.005)
            if taken and _same_file(fd, name):
                return fd, name
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        if not taken:
            return None
        # Locked, but a holder that was just ending removed this file: the one in the folder now is another.
    raise OSError(errno.EBUSY, "The plan's lock file keeps being replaced")


def _held(identity: tuple[int, int] | None) -> bool | None:
    """Whether a live conversation holds PLAN.md in that workspace, found out without taking the lock. None when
    that cannot be told (no lock can be looked at)."""
    try:
        fcntl, name = _flock(), _lock_file(identity)
    except OSError:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False                         # no lock file: nobody holds it
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)


def _same_file(descriptor: int, name: str) -> bool:
    """Whether the open lock file is still the one under that name in the lock folder."""
    try:
        mine, there = os.fstat(descriptor), os.lstat(name)
    except OSError:
        return False
    return (mine.st_dev, mine.st_ino) == (there.st_dev, there.st_ino)
