"""A failed file write or edit no longer destroys the file (DREAM-567, second Codex audit).

`write_file` and `str_replace_edit` opened the target for writing (which empties it) before encoding the new text.
A lone surrogate -- what a broken \\u escape in a tool call decodes to -- then left the owner's file empty.
"""
from __future__ import annotations

import os
import stat

import pytest

from dream.tools import context as tool_context
from dream.tools import files as files_module
from dream.tools.context import ToolContext, set_context
from dream.tools.files import str_replace_edit
from dream.tools.native import write_file
from dream.tools.safe_write import replace_text

BROKEN = "caf\ud83d"          # a lone surrogate: cannot be written as UTF-8


@pytest.fixture
def ws(tmp_path):
    set_context(ToolContext(store=None, working=None, browser=None,  # type: ignore[arg-type]
                            session_id="t", workspace=tmp_path))
    yield tmp_path
    tool_context._CTX = None


def _text(result) -> str:
    return result["content"][0]["text"]


def _failed(result) -> bool:
    return bool(result.get("is_error") or result.get("isError"))


@pytest.mark.asyncio
async def test_an_edit_that_cannot_be_written_leaves_the_file_as_it_was(ws):
    target = ws / "notes.txt"
    target.write_text("alpha\nbeta\ngamma\n")
    result = await str_replace_edit.handler({"path": "notes.txt", "old_string": "beta", "new_string": BROKEN})
    assert _failed(result) and "Nothing was changed" in _text(result)
    assert target.read_text() == "alpha\nbeta\ngamma\n"                 # it used to be left empty
    assert not list(ws.glob(".*dream-tmp"))                               # and no temporary file is left behind


@pytest.mark.asyncio
async def test_a_write_that_cannot_be_written_leaves_the_existing_file_as_it_was(ws):
    target = ws / "report.md"
    target.write_text("the report so far\n")
    result = await write_file.handler({"path": "report.md", "content": BROKEN})
    assert _failed(result) and "Nothing was written" in _text(result)
    assert target.read_text() == "the report so far\n"


@pytest.mark.asyncio
async def test_an_edit_keeps_the_files_permissions_and_line_endings(ws):
    script = ws / "run.sh"
    script.write_bytes(b"#!/bin/sh\r\necho one\r\n")
    script.chmod(0o755)
    result = await str_replace_edit.handler({"path": "run.sh", "old_string": "one", "new_string": "two"})
    assert not _failed(result), _text(result)
    assert script.read_bytes() == b"#!/bin/sh\r\necho two\r\n"
    assert stat.S_IMODE(script.stat().st_mode) == 0o755


@pytest.mark.asyncio
async def test_an_edit_through_a_link_changes_the_real_file_and_keeps_the_link(ws):
    real = ws / "real.txt"
    real.write_text("one\n")
    (ws / "link.txt").symlink_to(real)
    result = await str_replace_edit.handler({"path": "link.txt", "old_string": "one", "new_string": "two"})
    assert not _failed(result), _text(result)
    assert (ws / "link.txt").is_symlink() and real.read_text() == "two\n"


@pytest.mark.asyncio
async def test_a_file_with_a_second_name_is_changed_under_both(ws):
    first = ws / "first.txt"
    first.write_text("one\n")
    os.link(first, ws / "second.txt")
    result = await str_replace_edit.handler({"path": "first.txt", "old_string": "one", "new_string": "two"})
    assert not _failed(result), _text(result)
    assert (ws / "second.txt").read_text() == "two\n" and first.stat().st_nlink == 2


@pytest.mark.asyncio
async def test_a_new_file_gets_ordinary_permissions_and_an_overwrite_keeps_them(ws):
    result = await write_file.handler({"path": "sub/new.txt", "content": "hello\n"})
    assert not _failed(result), _text(result)
    created = ws / "sub" / "new.txt"
    mask = os.umask(0)
    os.umask(mask)
    assert stat.S_IMODE(created.stat().st_mode) == 0o666 & ~mask           # not a private temporary file's mode
    created.chmod(0o640)
    await write_file.handler({"path": "sub/new.txt", "content": "again\n"})
    assert created.read_text() == "again\n" and stat.S_IMODE(created.stat().st_mode) == 0o640


@pytest.mark.asyncio
async def test_an_edit_is_refused_when_the_file_changed_while_it_was_being_worked_out(ws, monkeypatch):
    target = ws / "shared.txt"
    target.write_text("one\n")
    count = files_module._count_overlapping

    def someone_else_writes(text, old):
        target.write_text("one\nand a line added by another program\n")
        return count(text, old)

    monkeypatch.setattr(files_module, "_count_overlapping", someone_else_writes)
    result = await str_replace_edit.handler({"path": "shared.txt", "old_string": "one", "new_string": "two"})
    assert _failed(result) and "changed while it was being edited" in _text(result)
    assert target.read_text() == "one\nand a line added by another program\n"


def test_a_disk_error_part_way_leaves_the_previous_contents(tmp_path, monkeypatch):
    target = tmp_path / "data.txt"
    target.write_text("previous contents\n")

    def no_room(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", no_room)
    with pytest.raises(OSError):
        replace_text(target, "new contents\n")
    assert target.read_text() == "previous contents\n" and not list(tmp_path.glob(".*dream-tmp"))


# --- DREAM-581 (Codex review): permissions, the in-place path, and the last-moment check ---

@pytest.mark.asyncio
async def test_a_file_the_owner_made_read_only_is_not_overwritten(ws):
    locked = ws / "locked.txt"
    locked.write_text("keep me\n")
    locked.chmod(0o444)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running with rights that ignore file permissions")
        edit = await str_replace_edit.handler({"path": "locked.txt", "old_string": "keep", "new_string": "lose"})
        write = await write_file.handler({"path": "locked.txt", "content": "replaced\n"})
        assert _failed(edit) and _failed(write) and "Permission" in _text(write)
        assert locked.read_text() == "keep me\n" and stat.S_IMODE(locked.stat().st_mode) == 0o444
    finally:
        locked.chmod(0o644)


def test_a_failed_in_place_write_puts_the_original_back_under_every_name(tmp_path, monkeypatch):
    from dream.tools import safe_write
    first = tmp_path / "first.txt"
    first.write_text("the original contents\n")
    os.link(first, tmp_path / "second.txt")                      # two names: it is written in place
    real, calls = safe_write._write_bytes, []

    def disk_fills_once(path, data):
        calls.append(len(data))
        if len(calls) == 1:
            with open(path, "wb") as out:                        # emptied, a little written, then the failure
                out.write(data[:3])
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(safe_write, "_write_bytes", disk_fills_once)
    with pytest.raises(OSError):
        replace_text(first, "new contents that do not fit\n")
    assert first.read_text() == "the original contents\n"
    assert (tmp_path / "second.txt").read_text() == "the original contents\n" and first.stat().st_nlink == 2


def test_a_file_saved_by_another_program_during_the_write_is_not_overwritten(tmp_path, monkeypatch):
    from dream.tools import safe_write
    from dream.tools.safe_write import FileChanged, revision
    target = tmp_path / "shared.txt"
    target.write_text("as it was read\n")
    read_at = revision(target)
    flush = os.fsync

    def another_program_saves(fd):
        flush(fd)
        target.write_text("saved by the editor meanwhile, and longer\n")

    monkeypatch.setattr(safe_write.os, "fsync", another_program_saves)
    with pytest.raises(FileChanged):
        replace_text(target, "the stale edit\n", expect=read_at)
    assert target.read_text() == "saved by the editor meanwhile, and longer\n"
    assert not list(tmp_path.glob(".*dream-tmp"))


def test_a_file_with_extended_attributes_keeps_them(tmp_path):
    target = tmp_path / "tagged.txt"
    target.write_text("one\n")
    try:
        os.setxattr(target, "user.dream_test", b"kept")
    except (OSError, AttributeError):
        pytest.skip("this filesystem has no user extended attributes")
    inode = target.stat().st_ino
    replace_text(target, "two\n")
    assert target.read_text() == "two\n" and os.getxattr(target, "user.dream_test") == b"kept"
    assert target.stat().st_ino == inode                          # written in place, so nothing about it changed


# --- DREAM-585 (Codex fifth review) ---

def test_a_large_file_written_in_place_is_copied_aside_and_put_back_on_failure(tmp_path, monkeypatch):
    from dream.tools import safe_write
    monkeypatch.setattr(safe_write, "_KEEP_ORIGINAL_BYTES", 16)             # so this small file counts as large
    first = tmp_path / "big.bin"
    first.write_text("the original contents, longer than sixteen bytes\n")
    os.link(first, tmp_path / "second-name.bin")                            # two names: written in place
    real, calls = safe_write._write_bytes, []

    def fails_once(path, data):
        calls.append(1)
        if len(calls) == 1:
            with open(path, "wb") as out:
                out.write(data[:2])
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(safe_write, "_write_bytes", fails_once)
    with pytest.raises(OSError):
        replace_text(first, "new contents\n")
    assert first.read_text() == "the original contents, longer than sixteen bytes\n"
    assert not list(tmp_path.glob(".*dream-orig"))                          # the copy is removed once it is back


def test_when_the_put_back_fails_too_the_error_says_where_the_contents_are(tmp_path, monkeypatch):
    from dream.tools import safe_write
    first = tmp_path / "doc.txt"
    first.write_text("precious\n")
    os.link(first, tmp_path / "other-name.txt")

    def always_fails(path, data):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(safe_write, "_write_bytes", always_fails)
    with pytest.raises(OSError) as failure:
        replace_text(first, "new\n")
    message = str(failure.value)
    assert "could not be put back either" in message and "previous contents are kept at" in message
    kept = message.split("previous contents are kept at ")[1].split("'")[0].split(":")[0].strip()
    assert open(kept, "rb").read() == b"precious\n"
    os.unlink(kept)


def test_a_copy_that_cannot_be_kept_refuses_the_write_before_touching_the_file(tmp_path, monkeypatch):
    from dream.tools import safe_write
    monkeypatch.setattr(safe_write, "_KEEP_ORIGINAL_BYTES", 4)
    first = tmp_path / "big.bin"
    first.write_text("irreplaceable\n")
    os.link(first, tmp_path / "second.bin")
    monkeypatch.setattr(safe_write, "_copy_aside", lambda path: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError, match="nothing was changed"):
        replace_text(first, "new\n")
    assert first.read_text() == "irreplaceable\n"


def test_dream_writers_take_a_lock_on_the_folder_around_the_last_check_and_the_write(tmp_path):
    import fcntl
    from dream.tools import safe_write
    target = tmp_path / "shared.txt"
    target.write_text("x\n")
    other = os.open(tmp_path, os.O_RDONLY)
    try:
        with safe_write._writers(target):
            with pytest.raises(OSError):                                    # a second writer would have to wait
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)                   # and it is free again afterwards
    finally:
        os.close(other)


# --- DREAM-588 (Codex sixth review) ---

def _two_names(tmp_path, text="the original\n"):
    first = tmp_path / "doc.txt"
    first.write_text(text)
    os.link(first, tmp_path / "other-name.txt")           # two names: it is written in place
    return first


def test_the_copy_is_taken_and_the_write_made_under_one_hold_of_the_lock(tmp_path, monkeypatch):
    """Taken before the lock, a copy could be older than another writer's save and be put back over it."""
    import contextlib
    from dream.tools import safe_write
    monkeypatch.setattr(safe_write, "_KEEP_ORIGINAL_BYTES", 4)
    first = _two_names(tmp_path)
    held, seen = [False], []

    @contextlib.contextmanager
    def lock(path, same_file=False):
        held[0] = True
        try:
            yield
        finally:
            held[0] = False

    copy, write = safe_write._copy_aside, safe_write._write_bytes
    monkeypatch.setattr(safe_write, "_writers", lock)
    monkeypatch.setattr(safe_write, "_copy_aside", lambda path: seen.append(("copy", held[0])) or copy(path))
    monkeypatch.setattr(safe_write, "_write_bytes", lambda path, data: seen.append(("write", held[0])) or write(path, data))
    replace_text(first, "new\n")
    assert seen == [("copy", True), ("write", True)] and first.read_text() == "new\n"


def test_a_writer_that_cannot_get_the_lock_refuses_and_changes_nothing(tmp_path, monkeypatch):
    import fcntl
    from dream.tools import safe_write
    monkeypatch.setattr(safe_write, "_LOCK_SECONDS", 0.2)
    first = _two_names(tmp_path)
    plain = tmp_path / "plain.txt"
    plain.write_text("plain original\n")
    other = os.open(tmp_path, os.O_RDONLY)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)                       # another Dream writer is at work in this folder
        for target, was in ((first, "the original\n"), (plain, "plain original\n")):
            with pytest.raises(OSError, match="Try again"):
                replace_text(target, "new\n")
            assert target.read_text() == was
        assert not list(tmp_path.glob(".*dream-tmp"))
    finally:
        os.close(other)


def test_a_copy_refused_by_its_destination_refuses_the_write(tmp_path, monkeypatch):
    """A permission error from WHERE the copy would go is not "the file cannot be read": the write must not go on."""
    from dream.tools import safe_write
    monkeypatch.setattr(safe_write, "_KEEP_ORIGINAL_BYTES", 4)
    first = _two_names(tmp_path)

    def nowhere(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(safe_write, "_copy_aside", nowhere)
    with pytest.raises(OSError, match="nothing was changed"):
        replace_text(first, "new\n")
    assert first.read_text() == "the original\n"


def test_no_recovery_path_is_named_when_no_intact_copy_could_be_written(tmp_path, monkeypatch):
    from dream.tools import safe_write
    first = _two_names(tmp_path)
    monkeypatch.setattr(safe_write, "_write_bytes", lambda path, data: (_ for _ in ()).throw(OSError(5, "Input/output error")))
    monkeypatch.setattr(safe_write, "_emergency_copy", lambda path, original: None)
    with pytest.raises(OSError) as failure:
        replace_text(first, "new\n")
    assert "No intact copy" in str(failure.value) and "kept at" not in str(failure.value)


def test_an_emergency_copy_is_named_only_when_it_was_written_whole(tmp_path, monkeypatch):
    from dream.tools import safe_write
    target = tmp_path / "x.txt"
    name = safe_write._emergency_copy(target, b"whole contents")
    assert name and open(name, "rb").read() == b"whole contents"
    os.unlink(name)
    monkeypatch.setattr(safe_write.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    before = set(os.listdir(safe_write.tempfile.gettempdir()))
    assert safe_write._emergency_copy(target, b"whole contents") is None
    left = [n for n in set(os.listdir(safe_write.tempfile.gettempdir())) - before if n.endswith(".dream-orig")]
    assert left == []                                           # the partial copy was removed


# --- DREAM-590 (Codex seventh review) ---

@pytest.mark.parametrize("append", [False, True])
async def test_waiting_for_another_writers_lock_does_not_stop_the_event_loop(ws, monkeypatch, append):
    """The wait was inside the event loop: for up to ten seconds nothing else in Dream ran."""
    import asyncio
    import fcntl
    from dream.tools import safe_write
    monkeypatch.setattr(safe_write, "_LOCK_SECONDS", 0.4)
    target = ws / "doc.txt"
    target.write_text("original\n")
    ticks = [0]

    async def heartbeat():
        while True:
            await asyncio.sleep(0.01)
            ticks[0] += 1

    beat = asyncio.ensure_future(heartbeat())
    other = os.open(ws, os.O_RDONLY)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)                       # another Dream process is writing in this folder
        result = await write_file.handler({"path": str(target), "content": "new\n", "append": append})
    finally:
        beat.cancel()
        os.close(other)
    assert _failed(result) and "Try again" in _text(result)
    assert target.read_text() == "original\n"
    assert ticks[0] >= 10, "the rest of Dream went on while the write waited"


async def test_the_tools_write_a_file_with_two_names_without_waiting_on_their_own_lock(ws):
    """The tool takes the locks, and the write inside must find them held rather than wait for them."""
    first = ws / "doc.txt"
    first.write_text("alpha\n")
    os.link(first, ws / "other-name.txt")                       # two names: written in place, under both locks
    assert not _failed(await write_file.handler({"path": str(first), "content": "beta\n"}))
    assert not _failed(await write_file.handler({"path": str(first), "content": "gamma\n", "append": True}))
    assert not _failed(await str_replace_edit.handler({"path": str(first), "old_string": "beta", "new_string": "delta"}))
    assert (ws / "other-name.txt").read_text() == "delta\ngamma\n"


def test_a_write_through_a_second_name_in_another_folder_waits_for_the_first(tmp_path, monkeypatch):
    """One file under two names in two folders took two different locks: B saved while A was writing, A's write
    failed, and A put the old contents back over B's save."""
    import threading
    import time
    from dream.tools import safe_write
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    first, second = tmp_path / "a" / "doc.txt", tmp_path / "b" / "same.txt"
    first.write_text("original\n")
    os.link(first, second)
    started, release, errors = threading.Event(), threading.Event(), []
    real = safe_write._write_bytes

    def write(path, data):
        if data == b"from A\n":
            started.set()
            release.wait(5)
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(safe_write, "_write_bytes", write)

    def writer_a():
        try:
            replace_text(first, "from A\n")
        except OSError as exc:
            errors.append(exc)

    a = threading.Thread(target=writer_a)
    a.start()
    assert started.wait(5)
    b = threading.Thread(target=lambda: replace_text(second, "from B\n"))
    b.start()
    time.sleep(0.3)
    assert b.is_alive(), "B waits for A's write, and its put-back, to be over"
    release.set()
    a.join(5)
    b.join(5)
    assert errors and first.read_text() == "from B\n"


def test_an_append_waits_for_a_write_to_the_same_file(tmp_path, monkeypatch):
    import threading
    import time
    from dream.tools import safe_write
    target = tmp_path / "log.txt"
    target.write_text("line 1\n")
    os.link(target, tmp_path / "other-name.txt")
    started, release = threading.Event(), threading.Event()
    real = safe_write._write_bytes

    def write(path, data):
        if data == b"rewritten\n":
            started.set()
            release.wait(5)
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(safe_write, "_write_bytes", write)
    a = threading.Thread(target=lambda: pytest.raises(OSError, replace_text, target, "rewritten\n"))
    a.start()
    assert started.wait(5)
    b = threading.Thread(target=lambda: safe_write.append_text(target, "line 2\n"))
    b.start()
    time.sleep(0.3)
    assert b.is_alive()
    release.set()
    a.join(5)
    b.join(5)
    assert target.read_text() == "line 1\nline 2\n"            # the append survived the failed write's put-back


# --- DREAM-591 (Codex eighth review) ---

def test_a_folders_lock_is_the_folder_itself_not_its_name(tmp_path):
    """Known by name, a renamed folder was a different lock and another folder under the old name the same one."""
    from dream.tools import safe_write
    (tmp_path / "one").mkdir()
    key, fd = safe_write._folder_lock(tmp_path / "one" / "f.txt")
    os.close(fd)
    (tmp_path / "one").rename(tmp_path / "renamed")
    (tmp_path / "one").mkdir()                                  # another folder under the old name
    same, fd = safe_write._folder_lock(tmp_path / "renamed" / "f.txt")
    os.close(fd)
    other, fd = safe_write._folder_lock(tmp_path / "one" / "f.txt")
    os.close(fd)
    assert same == key and other != key


def test_every_dream_process_finds_the_same_lock_folder_whatever_it_was_told(tmp_path, monkeypatch):
    """Found through XDG_RUNTIME_DIR, two processes told different things used different locks for one file."""
    from dream.tools import safe_write
    found = safe_write._lock_folder()
    info = os.lstat(found)
    assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert safe_write._lock_folder() == found
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert safe_write._lock_folder() == found


async def test_a_write_under_a_turn_never_waits_for_a_lock_it_does_not_hold(ws):
    """The file or its folder was swapped while the turn waited: the write inside finds a lock it does not hold.
    Waiting for it there would stop the event loop; it is refused at once."""
    import fcntl
    import time
    from dream.tools import safe_write
    elsewhere = ws / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "doc.txt"
    target.write_text("original\n")
    other = os.open(elsewhere, os.O_RDONLY)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        began = time.monotonic()
        async with safe_write.write_turn(ws / "held.txt"):      # the turn holds another file's locks
            with pytest.raises(OSError, match="Try again"):
                replace_text(target, "new\n")
        assert time.monotonic() - began < 2                     # not the ten seconds a lone writer waits
    finally:
        os.close(other)
    assert target.read_text() == "original\n" and not list(elsewhere.glob(".*dream-tmp"))

