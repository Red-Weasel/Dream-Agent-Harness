"""Replace a file's contents without ever leaving it empty or half written (DREAM-567, DREAM-581).

Opening a file for writing empties it at once. Text that then fails to encode (a lone surrogate from a broken
escape in a model's tool call), or a disk that fills, used to leave the owner's file empty behind an error message.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import errno
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:        # not on this platform: writers are then not serialised
    fcntl = None

# The in-place path keeps the original in memory while it writes, to put it back if the write fails. Past this
# size it does not (holding a huge file in memory to protect it would be its own failure).
_KEEP_ORIGINAL_BYTES = 64 * 1024 * 1024


class FileChanged(OSError):
    """The file is no longer the one that was read: another program wrote it meanwhile. Nothing was written."""


def replace_text(path: Path, text: str, *, translate_newlines: bool = False,
                 expect: tuple[int, int, int] | None = None) -> None:
    """Write ``text`` to ``path`` as UTF-8 so that a failure leaves the previous contents intact.

    The text is encoded before the file is touched. A plain existing file of the user's own is replaced in one
    step by a temporary file written beside it and flushed to disk; it keeps its permissions and group. A file
    that cannot be replaced that way without changing what it is -- other hard links, another owner, extended
    attributes (ACLs), a folder that is not writable, a mount point -- is written in place, with the original kept
    and put back if the write fails. A file the user may not write is refused, as opening it would be. A new file
    is simply created, with ordinary permissions.

    ``expect`` (from ``revision``): the file as the caller read it. If it is no longer that file at the last moment
    before the write, FileChanged is raised and nothing is written. That last check and the write happen under a
    lock on the folder which every Dream writer takes, so two of Dream's own edits cannot overwrite each other.
    A program that does not take the lock (an editor) can still save in the instant between them: for those
    this is a best effort, not a guarantee.
    ``translate_newlines`` keeps ``Path.write_text``'s behaviour of writing the platform's line ending."""
    if translate_newlines and os.linesep != "\n":
        text = text.replace("\n", os.linesep)
    data = text.encode("utf-8")          # raises here, before anything is opened
    try:
        info = os.stat(path)
    except FileNotFoundError:
        info = None
    if info is None or not stat.S_ISREG(info.st_mode):
        _in_place(path, data, expect)
        return
    if not os.access(path, os.W_OK):
        # DREAM-581: renaming over a file needs only the folder's permission. The file's own is the owner's word.
        raise PermissionError(errno.EACCES, "Permission denied", str(path))
    plain = info.st_nlink == 1 and info.st_uid == os.geteuid() and not _extended_attributes(path)
    temporary = None
    if plain:
        try:
            fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".dream-tmp", dir=path.parent)
        except OSError:
            temporary = None
    if temporary is None:
        _in_place(path, data, expect)
        return
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temporary, stat.S_IMODE(info.st_mode))
        if os.stat(temporary).st_gid != info.st_gid:
            try:
                os.chown(temporary, -1, info.st_gid)
            except OSError:
                _in_place(path, data, expect)     # the group cannot be kept this way: write the file itself
                return
        fallback = False
        with _writers(path):
            if expect is not None and revision(path) != expect:
                raise FileChanged(errno.ESTALE, "The file changed while it was being written", str(path))
            try:
                os.replace(temporary, path)
            except OSError:
                fallback = True
        if fallback:
            _in_place(path, data, expect)        # a bind-mounted file, another filesystem: the bytes are still whole
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _extended_attributes(path) -> bool:
    """Whether the file carries extended attributes (an ACL, a label): a replacement would not have them."""
    try:
        return bool(os.listxattr(path))
    except (OSError, AttributeError):
        return False


def _write_bytes(path, data: bytes) -> None:
    with open(path, "wb") as out:
        out.write(data)
        out.flush()


# The locks this call's context already holds (taken by write_turn): a second descriptor on the same lock would
# wait for the first for ever.
_HELD: contextvars.ContextVar[frozenset] = contextvars.ContextVar("dream_write_locks", default=frozenset())
_LOCK_SECONDS = 10.0
_LOCK_BUCKETS = 256


def _folder_lock(path):
    """(key, open descriptor) for the lock on the file's folder, or None when the folder cannot be opened. The
    key is the folder itself -- device and inode of the open descriptor -- not its name (DREAM-591): a renamed
    folder is the same lock, and another folder under the old name is not."""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    try:
        fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    return ("folder", info.st_dev, info.st_ino), fd


def _lock_folder():
    """The one folder all of this user's Dream processes keep their per-file locks in (DREAM-591): the system's
    per-user runtime folder whether or not this process was told about it, else the user's cache, else the
    temporary folder. Only a real directory this user owns is used; None when there is none."""
    uid = os.getuid()
    # DREAM-603: the first three do not depend on what a process was told (HOME, TMPDIR), so two Dream
    # processes of one user pick the same folder while any of those exists.
    try:
        import pwd
        home = pwd.getpwuid(uid).pw_dir
    except (ImportError, KeyError):
        home = os.path.expanduser("~")
    for base in (f"/run/user/{uid}", os.path.join(home, ".cache"), "/tmp", tempfile.gettempdir()):
        folder = os.path.join(base, f"dream-file-locks-{uid}")
        try:
            if not os.path.isdir(base):
                continue
            with contextlib.suppress(FileExistsError):
                os.mkdir(folder, 0o700)
            mine = os.lstat(folder)
            if stat.S_ISDIR(mine.st_mode) and mine.st_uid == uid:
                return folder                # not a link, and not another user's folder under a shared name
        except OSError:
            continue
    return None


def _same_file_lock(path):
    """(key, open descriptor) for the lock that stands for the file itself, whatever name it is reached by
    (DREAM-590): one of 256 lock files in a folder only this user can write. None when the file does not exist
    yet, or no such folder can be had."""
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            return None
        folder = _lock_folder()
        if folder is None:
            return None
        bucket = (info.st_dev * 1000003 + info.st_ino) % _LOCK_BUCKETS
        return ("file", bucket), os.open(os.path.join(folder, f"{bucket:02x}.lock"),
                                         os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except (OSError, AttributeError):
        return None


def _wanted(path, same_file):
    """The locks a write to this path takes, in the one order every writer uses: the folder, then the file."""
    for find in ((_folder_lock, _same_file_lock) if same_file else (_folder_lock,)):
        found = find(path)
        if found is not None:
            yield found


def _try_lock(fd) -> bool:
    """Take the lock if it is free. True also where such locks do not exist (written to as before)."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        return exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)


def _busy(path) -> OSError:
    return OSError(errno.EBUSY, "Another write to this file or its folder has not finished; nothing was "
                   "changed. Try again", str(path))


def _close(descriptors) -> None:
    for fd in reversed(descriptors):
        with contextlib.suppress(OSError):
            os.close(fd)                     # closing releases the lock


@contextlib.contextmanager
def _writers(path, same_file=False):
    """Hold the locks every Dream writer takes: on the file's folder (DREAM-585) and, with ``same_file``, on the
    file itself (DREAM-590) -- a file with a second name in another folder is still one file, and its in-place
    writers and appenders wait for each other. A lock this call's context already holds (write_turn) is not
    taken again. A writer that cannot get one within ten seconds refuses (EBUSY) rather than write unlocked; a
    folder that cannot be opened, or a filesystem without such locks, is written to as before."""
    held = []
    try:
        if fcntl is not None:
            mine = _HELD.get()
            # DREAM-591: under write_turn the locks are held already. One that is not (the file or its folder
            # was swapped while the turn waited) is taken if it is free and refused at once if it is not:
            # waiting for it here would stop the event loop.
            deadline = time.monotonic() + (0 if mine else _LOCK_SECONDS)
            for key, fd in _wanted(path, same_file):
                held.append(fd)
                if key in mine:
                    continue
                while not _try_lock(fd):
                    if time.monotonic() >= deadline:
                        raise _busy(path)
                    time.sleep(0.01)
        yield
    finally:
        _close(held)


@contextlib.asynccontextmanager
async def write_turn(path):
    """Take a file's write locks from a coroutine without stopping the event loop (DREAM-590).

    Free locks are taken at once, with no pause, so nothing changes in the ordinary case. A lock another Dream
    process holds is waited for with the loop running -- the window, the stop button and other conversations go
    on -- and refused after ten seconds. The writes made inside find the locks already held."""
    held, keys = [], set()
    try:
        if fcntl is not None:
            deadline = time.monotonic() + _LOCK_SECONDS
            for key, fd in _wanted(path, True):
                held.append(fd)
                while not _try_lock(fd):
                    if time.monotonic() >= deadline:
                        raise _busy(path)
                    await asyncio.sleep(0.01)
                keys.add(key)
        token = _HELD.set(_HELD.get() | keys)
        try:
            yield
        finally:
            _HELD.reset(token)
    finally:
        _close(held)


def append_text(path, text) -> None:
    """Add text to the end of a file under the same locks as every other Dream write (DREAM-590). An append
    took none: made while another write to the file was failing, it was undone when that write put the old
    contents back."""
    with _writers(path, same_file=True):
        with open(path, "a", encoding="utf-8") as out:
            out.write(text)


def _copy_aside(path) -> str:
    """A copy of the file as it is now, beside it or else in the temporary folder; raises OSError if neither."""
    last = None
    for folder in (os.path.dirname(os.path.abspath(path)) or ".", tempfile.gettempdir()):
        try:
            fd, name = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".dream-orig", dir=folder)
        except OSError as exc:
            last = exc
            continue
        os.close(fd)
        try:
            shutil.copyfile(path, name)
            return name
        except OSError as exc:
            last = exc
            with contextlib.suppress(OSError):
                os.unlink(name)
    raise last if last is not None else OSError(errno.EIO, "no place to keep a copy")


def _emergency_copy(path, original: bytes) -> str | None:
    """The original written to a new file in the temporary folder, or None. The name is returned only after the
    bytes were written and the file closed whole; a partial copy is removed (DREAM-588)."""
    name = None
    try:
        fd, name = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".dream-orig")
        with os.fdopen(fd, "wb") as keep:
            keep.write(original)
            keep.flush()
            os.fsync(keep.fileno())
        return name
    except OSError:
        if name is not None:
            with contextlib.suppress(OSError):
                os.unlink(name)
        return None


def _in_place(path, data: bytes, expect=None) -> None:
    """Write the file itself, with its previous contents kept until the new ones are in (DREAM-581/585/588).

    The folder lock is held from the moment the copy is taken until the write, or the put-back, is over, so
    another Dream writer's save cannot fall between them and be undone. Up to 64 MiB the original is held in
    memory; a larger one is copied aside. If no copy can be kept the write is refused before the file is touched
    (a file that can be written but not READ is the one exception: nothing of it can be kept, and it is written as
    it always was). If the write fails the original is put back; if that fails too, the error says where the
    previous contents are, or that no intact copy exists."""
    with _writers(path, same_file=True):
        try:
            existed = stat.S_ISREG(os.stat(path).st_mode)
        except OSError:
            existed = False
        original, aside = None, None
        if existed and os.access(path, os.R_OK):
            try:
                if os.path.getsize(path) <= _KEEP_ORIGINAL_BYTES:
                    with open(path, "rb") as source:
                        original = source.read()
                else:
                    aside = _copy_aside(path)
            except OSError as exc:
                raise OSError(exc.errno or errno.EIO,
                              f"Could not keep a copy of the file to write it safely ({exc.strerror or exc}); "
                              "nothing was changed", str(path)) from exc
        try:
            if expect is not None and revision(path) != expect:
                raise FileChanged(errno.ESTALE, "The file changed while it was being written", str(path))
            try:
                _write_bytes(path, data)
            except OSError as failure:
                if original is None and aside is None:
                    raise
                try:
                    if original is not None:
                        _write_bytes(path, original)
                    else:
                        shutil.copyfile(aside, path)
                except OSError as second:
                    kept = aside if aside is not None else _emergency_copy(path, original)
                    aside = None                       # the copy is the only good one now: it is not removed
                    where = (f"Its previous contents are kept at {kept}" if kept
                             else "No intact copy of its previous contents could be written")
                    raise OSError(failure.errno or errno.EIO,
                                  f"{failure.strerror or failure}; the file could not be put back either "
                                  f"({second.strerror or second}). {where}", str(path)) from failure
                raise
        finally:
            if aside is not None:
                with contextlib.suppress(OSError):
                    os.unlink(aside)


def revision(path) -> tuple[int, int, int] | None:
    """What identifies a file's current contents cheaply: (inode, size, modification time)."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns
