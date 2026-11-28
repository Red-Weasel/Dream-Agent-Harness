"""Whole tool results that compaction removed from a conversation (DREAM-599).

A working note keeps the start and the end of a removed result. The exact text is kept here, one file per
note, in a private folder beside the session's transcript: ``<sessions>/<session id>.elided/<note id>.txt``.
The note is the index: `read_notes(query="#<id>", offset=N)` pages the file of that note.

This is Dream's own recovery cache, not the owner's data: a session's folder is removed once nothing has been
added to it for ARCHIVE_KEEP_DAYS.
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from pathlib import Path

SUFFIX = ".elided"
# A session's kept results are removed this many days after the last one was written.
ARCHIVE_KEEP_DAYS = 30
# DREAM-614: the largest kept result that is read back (results are far smaller; a file larger than this in
# the folder is not one Dream wrote), and the only names Dream writes there.
MAX_KEPT_BYTES = 8 * 1024 * 1024
_OURS = re.compile(r"\d+\.txt|\.\d+\.[0-9a-f]{12}\.tmp")


def folder(sessions: Path, session_id: str) -> Path | None:
    """The folder for one session's kept results; None when its id cannot be one folder's name."""
    name = f"{session_id}{SUFFIX}"
    if not session_id or any(mark and mark in name for mark in (os.sep, os.altsep, "\x00")):
        return None
    return Path(sessions) / name


def write(directory: Path | None, note_id: int, body: str) -> bool:
    """Keep `body` exactly, as the file of note `note_id`. True once the whole of it is in place; False, and
    never an error, when it could not be written. A reader sees the whole file or none: it is written beside
    its name and renamed."""
    temporary = None
    try:
        if directory is None:
            return False
        # A tool result can hold a lone surrogate (bytes that were not text); plain UTF-8 refuses to write one.
        data = body.encode("utf-8", "surrogatepass")
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            return False      # a link or a file where the folder should be: not Dream's to write through
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(directory, 0o700)
        temporary = directory / f".{int(note_id)}.{os.urandom(6).hex()}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, directory / f"{int(note_id)}.txt")
        return True
    except Exception:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return False


def read(directory: Path | None, note_id: int) -> str | None:
    """The whole text kept for note `note_id`; None when nothing is kept (never written, or removed since)."""
    try:
        if directory is None:
            return None
        # DREAM-614: the folder itself is opened without following a link, the file is opened inside THAT
        # folder, and only a plain file of a believable size is read. A link where the folder should be led
        # the read to whatever it pointed at; a pipe or a huge file there could hang or exhaust it.
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        folder_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow)
        try:
            fd = os.open(f"{int(note_id)}.txt", os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
                         dir_fd=folder_fd)
        finally:
            os.close(folder_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_KEPT_BYTES:
                return None
            data = stream.read(MAX_KEPT_BYTES)
    except Exception:
        return None
    try:
        text = data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
    return text or None


def _remove_if_old(path: str, cutoff: float) -> bool:
    """Remove one archive folder when everything in it is a plain file older than `cutoff`."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as entries:
            inside = [(entry.name, entry.stat(follow_symlinks=False)) for entry in entries]
        if not inside:
            if os.fstat(fd).st_mtime >= cutoff:
                return False
        elif any(not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff or not _OURS.fullmatch(name)
                 for name, info in inside):
            # Something recent, or something Dream did not write (a link, a folder): the folder is left whole.
            return False
        for name, _ in inside:
            os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(path)      # fails, and the folder stays, when a result was added meanwhile
    return True


def sweep(sessions: Path, *, now: float | None = None) -> int:
    """Remove the archive folders whose newest file is older than ARCHIVE_KEEP_DAYS. Only real folders named
    `<session id>.elided` directly under `sessions` are opened; links are never followed; nothing else in
    the sessions folder is touched. Returns how many folders were removed. Never raises."""
    removed = 0
    try:
        cutoff = (time.time() if now is None else now) - ARCHIVE_KEEP_DAYS * 86400
        with os.scandir(sessions) as entries:
            folders = [entry.path for entry in entries
                       if entry.name.endswith(SUFFIX) and entry.name != SUFFIX
                       and entry.is_dir(follow_symlinks=False)]
    except Exception:
        return 0
    for path in folders:
        try:
            removed += _remove_if_old(path, cutoff)
        except Exception:
            continue
    return removed


def sweep_in_background(sessions: Path) -> None:
    """Run `sweep` in its own thread: start-up neither waits for it nor can fail with it."""
    try:
        threading.Thread(target=sweep, args=(sessions,), name="dream-elided-sweep", daemon=True).start()
    except Exception:
        pass
