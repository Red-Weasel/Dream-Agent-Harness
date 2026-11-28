"""The whole of every tool result that compaction removes is kept on disk and can be paged back (DREAM-599)."""
from __future__ import annotations

import os
import shutil
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream import config
from dream.core import elided_archive
from dream.memory.store import MemoryStore
from dream.memory.working import WorkingMemory
from dream.tools import context as tool_context
from dream.tools.context import ToolContext, set_context
from dream.tools.notes import read_notes

sys.path.insert(0, str(Path(__file__).parent))
from test_compaction import _FakeClient, _backend, _text_round  # noqa: E402

MARKER = "the one-off value is QUINCE-7781"


@pytest.fixture
def working(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    store = MemoryStore(tmp_path / "w.db")
    store.start_session("s")
    w = WorkingMemory(store, "s")
    set_context(ToolContext(store=store, working=w, browser=None,  # type: ignore[arg-type]
                            session_id="s", workspace=tmp_path, emit=None))
    yield w
    tool_context._CTX = None
    store.close()


def _t(res):
    return res["content"][0]["text"]


def _note(working, note_id):
    return next(n for n in working.notes(False) if n["id"] == note_id)["note"]


def _long_body(size=24_000):
    half = (size - len(MARKER) - 12) // 2
    body = "START " + "a" * half + MARKER + "b" * (size - half - len(MARKER) - 10) + " END"
    assert len(body) == size and body.count(MARKER) == 1
    return body


async def _page_all(note_id):
    """Every page of a kept result, read the way the model is told to: follow `Next:` to the end."""
    pages, offset = [], 0
    while offset is not None:
        res = await read_notes.handler({"query": f"#{note_id}", "offset": offset})
        assert not res.get("is_error"), _t(res)
        header, _, chunk = _t(res).partition("\n")
        pages.append((header, chunk))
        offset = int(header.split("offset=")[1].split(")")[0]) if "Next:" in header else None
        assert offset is not None or header.endswith("This is the end.")
    return pages


async def test_a_long_result_is_kept_whole_and_paged_back_exactly(working, tmp_path):
    b = _backend(n_ctx=8192)
    body = _long_body()
    note_id, why = b._note_elided()("run_bash result", body, "m0003")
    note = _note(working, note_id)

    # the note: within its bound, a head, a notice and a tail, and the notice says how to read the whole result
    assert why == "" and b._NOTE_CHARS - 300 < len(note) <= b._NOTE_CHARS and note.count("\n…\n") == 2
    assert note.startswith("[elided run_bash result · turn m0003] START") and note.endswith("END")
    assert f"the whole result is kept: read note #{note_id} with offset=0 to page it]" in note
    assert MARKER not in note and "run the tool again" not in note
    notice = note[note.index("\n…\n["):note.rindex("\n…\n")]
    assert "_" not in notice and "%" not in notice  # a notes search for those characters finds only real data

    # on disk: exact, private, named after the note
    folder = tmp_path / "sessions" / "s.elided"
    kept = folder / f"{note_id}.txt"
    assert kept.read_bytes() == body.encode("utf-8")
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert [p.name for p in folder.iterdir()] == [f"{note_id}.txt"]          # no temporary file is left

    # without offset the note comes back exactly as it always did
    plain = _t(await read_notes.handler({"query": f"#{note_id}"}))
    ts = next(n for n in working.notes(False) if n["id"] == note_id)["ts"]
    assert plain == f"1 note(s) matching '#{note_id}':\n\n#{note_id} ({ts})\n{note}"

    # with offset: every character exactly once, each page well under the result cap
    pages = await _page_all(note_id)
    assert "".join(chunk for _, chunk in pages) == body
    assert len(pages) == 2 and all(len(chunk) <= 12_000 for _, chunk in pages)
    assert all(len(h) + 1 + len(c) < config.TOOL_RESULT_CAP for h, c in pages)
    assert pages[0][0] == (f"#{note_id} whole result: characters 0–11,999 of 24,000. "
                           f'Next: read_notes(query="#{note_id}", offset=12000).')
    assert pages[1][0] == f"#{note_id} whole result: characters 12,000–23,999 of 24,000. This is the end."
    assert "".join(chunk for _, chunk in pages).count(MARKER) == 1      # found, wherever the page edge fell

    # a page can start anywhere; a number given as text is still a number
    res = await read_notes.handler({"query": f"#{note_id}", "offset": str(body.index(MARKER))})
    assert _t(res).partition("\n")[2].startswith(MARKER)


async def test_compaction_keeps_what_it_removes_and_the_stub_is_no_longer(working):
    b = _backend(n_ctx=8192)
    bodies = {}
    for i in range(20):
        b.messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]})
        bodies[f"c{i}"] = f"RESULT{i} " + ("y" * 2500) + f" MIDDLE-{i:02d} " + ("z" * 2500) + f" TAIL{i}"
        b.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": bodies[f"c{i}"]})
    b._client = _FakeClient([_text_round("ok")])
    [ev async for ev in b.ask("go on")]

    stub = next(m for m in b.messages if m.get("tool_call_id") == "c1")["content"]
    note_id = int(stub.split("note #")[1].rstrip("]"))
    # the stub left in history is the one it always was: it names the note and nothing else
    assert stub == f"[elided: read_file result, {len(bodies['c1'])} chars — note #{note_id}]"
    assert "MIDDLE-01" not in _note(working, note_id)
    pages = await _page_all(note_id)
    assert "".join(chunk for _, chunk in pages) == bodies["c1"]


async def test_a_lone_surrogate_is_kept_and_read_back(working):
    """Bytes that were not text arrive as lone surrogates: plain UTF-8 refuses them, and so does the database."""
    b = _backend(n_ctx=8192)
    body = "\udc80 first " + "q" * 9000 + " mid \udcff dle " + "r" * 9000 + " last \udc81"
    note_id, why = b._note_elided()("run_bash result", body, "m0002")
    assert note_id is not None and why == ""
    note = _note(working, note_id)
    assert note.startswith("[elided run_bash result · turn m0002] ? first") and note.endswith("last ?")
    assert len(note) <= b._NOTE_CHARS and "the whole result is kept" in note
    pages = await _page_all(note_id)
    assert "".join(chunk for _, chunk in pages) == body


@pytest.mark.parametrize("failure", ["full disk", "no sessions folder", "no archive at all"])
async def test_when_the_result_cannot_be_kept_the_note_says_so_and_nothing_raises(working, tmp_path, monkeypatch,
                                                                                  failure):
    if failure == "full disk":
        def full(*a, **k):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(elided_archive.os, "replace", full)
    elif failure == "no sessions folder":
        shutil.rmtree(tmp_path / "sessions")
    else:
        monkeypatch.delattr(WorkingMemory, "keep_elided")
    b = _backend(n_ctx=8192)
    body = _long_body()
    note_id, why = b._note_elided()("deploy result", body, "m0004")
    note = _note(working, note_id)
    assert why == "" and len(note) <= b._NOTE_CHARS and note.count("\n…\n") == 2
    # it does not tell the model to repeat a call that may have changed something
    assert ("characters of the original are not in this note; they were not kept. Do not assume what they said: "
            "look at the current state, and repeat the call only if it only reads]") in note
    assert "is kept" not in note and "run the tool again" not in note
    said = int(note.split("[")[2].split(" characters")[0].replace(",", ""))
    notice = note[note.index("\n…\n["):note.rindex("\n…\n") + 3]
    assert said == len(body) - (len(note) - len("[elided deploy result · turn m0004] ") - len(notice))
    folder = tmp_path / "sessions" / "s.elided"
    assert not folder.exists() or list(folder.iterdir()) == []      # no part-written file is left behind

    # offset on a note with nothing kept: the note, and one line saying that is all there is
    res = await read_notes.handler({"query": f"#{note_id}", "offset": 0})
    text = _t(res)
    assert not res.get("is_error") and note in text
    assert text.endswith(f"(Nothing more than this note is kept for #{note_id}. Whole tool results are kept for "
                         "30 days; if part of one is missing here, do not assume what it said: look at the "
                         "current state, and repeat the call only if it only reads.)")


def test_stopped_between_the_note_and_the_file_the_note_promises_nothing(working, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(self, note_id, body):
        raise Killed()

    monkeypatch.setattr(WorkingMemory, "keep_elided", killed)
    b = _backend(n_ctx=8192)
    with pytest.raises(Killed):
        b._note_elided()("run_bash result", _long_body(), "m0001")
    (note,) = [n["note"] for n in working.notes(False)]
    assert "they were not kept" in note and "is kept" not in note


async def test_a_note_that_could_not_be_reworded_still_has_its_result_on_disk(working, monkeypatch):
    def refused(self, note_id, text):
        raise RuntimeError("db is closed")

    monkeypatch.setattr(WorkingMemory, "reword_note", refused)
    b = _backend(n_ctx=8192)
    body = _long_body()
    note_id, why = b._note_elided()("run_bash result", body, "m0001")
    assert why == "" and "they were not kept" in _note(working, note_id)
    assert "".join(chunk for _, chunk in await _page_all(note_id)) == body


async def test_a_result_removed_after_its_keep_time_reads_as_no_longer_kept(working, tmp_path):
    b = _backend(n_ctx=8192)
    note_id, _ = b._note_elided()("run_bash result", _long_body(), "m0001")
    shutil.rmtree(tmp_path / "sessions" / "s.elided")           # what the clean-up does 30 days on
    res = await read_notes.handler({"query": f"#{note_id}", "offset": 0})
    assert not res.get("is_error") and _note(working, note_id) in _t(res)
    assert f"Nothing more than this note is kept for #{note_id}. Whole tool results are kept for 30 days" in _t(res)


async def test_a_message_and_a_result_that_fits_get_no_archive(working, tmp_path):
    b = _backend(n_ctx=8192)
    save = b._note_elided()
    message_id, _ = save("user message", "w" * 5000, "m0001")
    short_id, _ = save("read_file result", "all of it", "m0002")
    assert not (tmp_path / "sessions" / "s.elided").exists()
    assert "the session transcript (read_session) has the whole message" in _note(working, message_id)
    assert _note(working, short_id) == "[elided read_file result · turn m0002] all of it"
    for note_id in (message_id, short_id):
        text = _t(await read_notes.handler({"query": f"#{note_id}", "offset": 0}))
        assert _note(working, note_id) in text and f"Nothing more than this note is kept for #{note_id}." in text


async def test_another_sessions_result_cannot_be_paged(working, tmp_path):
    store = working.store
    store.start_session("other")
    other = WorkingMemory(store, "other")
    mine = ToolContext(store=store, working=working, browser=None,  # type: ignore[arg-type]
                       session_id="s", workspace=tmp_path, emit=None)
    theirs = ToolContext(store=store, working=other, browser=None,  # type: ignore[arg-type]
                         session_id="other", workspace=tmp_path, emit=None)
    b = _backend(n_ctx=8192)
    set_context(theirs)
    their_id, _ = b._note_elided()("run_bash result", _long_body(), "m0001")
    assert (tmp_path / "sessions" / "other.elided" / f"{their_id}.txt").exists()
    assert "QUINCE" in "".join(chunk for _, chunk in await _page_all(their_id))

    set_context(mine)
    res = await read_notes.handler({"query": f"#{their_id}", "offset": 0})
    assert _t(res) == f"No note matches '#{their_id}'." and "QUINCE" not in _t(res)
    # a file planted under this session for that id is still not reached: the note must be this session's
    assert working.keep_elided(their_id, "planted")
    assert _t(await read_notes.handler({"query": f"#{their_id}", "offset": 0})) == f"No note matches '#{their_id}'."
    # and the cross-project read does not page at all
    res = await read_notes.handler({"query": f"#{their_id}", "offset": 0, "all_projects": True})
    assert res.get("is_error") and "only this session's kept results" in _t(res)


async def test_a_bad_offset_is_a_plain_error_that_says_what_to_pass(working, monkeypatch):
    b = _backend(n_ctx=8192)
    body = _long_body()
    note_id, _ = b._note_elided()("run_bash result", body, "m0001")
    for bad in ("abc", 1.5, True, [3], "12.0"):
        res = await read_notes.handler({"query": f"#{note_id}", "offset": bad})
        assert res.get("is_error") and "offset must be a whole number of characters" in _t(res), bad
    for outside in (24_000, 99_999, -1):
        res = await read_notes.handler({"query": f"#{note_id}", "offset": outside})
        assert res.get("is_error"), outside
        assert (f"offset {outside} is outside the result kept for note #{note_id}, which is 24,000 characters "
                "long. Pass an offset from 0 to 23999.") in _t(res)
    for query in ("QUINCE", ""):
        res = await read_notes.handler({"query": query, "offset": 0})
        assert res.get("is_error") and "Pass it with query='#<id>'" in _t(res)
    # an offset left empty is no offset: the call reads the note as before
    for empty in (None, ""):
        text = _t(await read_notes.handler({"query": f"#{note_id}", "offset": empty}))
        assert text.startswith(f"1 note(s) matching '#{note_id}':") and _note(working, note_id) in text

    # a lowered result cap lowers the page with it, so no page is cut on its way to the model
    monkeypatch.setattr(config, "TOOL_RESULT_CAP", 5_000)
    pages = await _page_all(note_id)
    assert all(len(chunk) <= 2_500 for _, chunk in pages) and "".join(chunk for _, chunk in pages) == body


def test_the_tool_offers_offset_as_an_optional_whole_number():
    schema = read_notes.input_schema
    assert schema["properties"]["offset"]["type"] == "integer" and "offset" not in schema["required"]
    assert "`offset` pages the whole of a removed tool result" in read_notes.description


def _aged(path: Path, days: float) -> Path:
    then = time.time() - days * 86400
    os.utime(path, (then, then), follow_symlinks=False)
    return path


def _archive(sessions: Path, session: str, *ages: float) -> Path:
    folder = sessions / f"{session}.elided"
    folder.mkdir(mode=0o700)
    for i, age in enumerate(ages):
        kept = folder / f"{i + 1}.txt"
        kept.write_text("kept result")
        _aged(kept, age)
    return _aged(folder, min(ages) if ages else 0)


def _old_file(path: Path, text: str) -> Path:
    path.write_text(text)
    return _aged(path, 45)


def _old_and_young(sessions: Path, outside: Path) -> dict[str, Path]:
    """A sessions folder holding one archive past its keep time and everything the clean-up must leave."""
    sessions.mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    made = {
        "old": _archive(sessions, "20261001-old", 45, 31),
        "young": _archive(sessions, "20261101-young", 45, 29),          # its newest file is inside the keep time
        "old but holds a folder": _archive(sessions, "20261001-odd", 45),
        "nameless": _archive(sessions, "", 45),                         # '.elided' alone is no session's folder
        "old and empty": _aged(_archive(sessions, "20261001-empty"), 45),
        "young and empty": _archive(sessions, "20261101-empty"),
        "elsewhere": outside / "real.elided",
        "transcript": _old_file(sessions / "20261001-old.jsonl", "{}\n"),
        "a file with the name": _old_file(sessions / "20261001-file.elided", "not a folder"),
        "recovery": sessions / "recovery",
        "link": sessions / "20261001-link.elided",
    }
    (made["old but holds a folder"] / "not-dreams").mkdir()             # Dream writes no folders in there
    _aged(made["old but holds a folder"] / "not-dreams", 45)
    made["elsewhere"].mkdir()
    _old_file(made["elsewhere"] / "1.txt", "x")
    _aged(made["elsewhere"], 45)
    made["link"].symlink_to(made["elsewhere"], target_is_directory=True)
    _aged(made["link"], 45)
    made["recovery"].mkdir()
    _old_file(made["recovery"] / "a.json", "{}")
    _aged(made["recovery"], 45)
    return made


def _check_swept(made: dict[str, Path]) -> None:
    assert not made["old"].exists() and not made["old and empty"].exists()
    for left in ("young", "young and empty", "old but holds a folder", "elsewhere", "transcript", "recovery",
                 "a file with the name", "nameless"):
        assert made[left].exists(), left
    assert made["link"].is_symlink() and (made["elsewhere"] / "1.txt").read_text() == "x"
    assert sorted(p.name for p in made["young"].iterdir()) == ["1.txt", "2.txt"]
    assert (made["recovery"] / "a.json").exists()


def test_the_clean_up_removes_only_old_archive_folders(tmp_path):
    assert elided_archive.ARCHIVE_KEEP_DAYS == 30
    made = _old_and_young(tmp_path / "sessions", tmp_path / "outside")
    assert elided_archive.sweep(tmp_path / "sessions") == 2
    _check_swept(made)
    assert elided_archive.sweep(tmp_path / "sessions") == 0                  # nothing more to do
    assert elided_archive.sweep(tmp_path / "missing") == 0                   # and no folder is no error


def _wait_for_sweeps() -> None:
    for thread in threading.enumerate():
        if thread.name == "dream-elided-sweep":
            thread.join(5)


def test_an_engine_start_sweeps_in_the_background_and_cannot_fail_on_it(tmp_path, monkeypatch):
    from dream.core.engine import Engine

    made = _old_and_young(config.SESSIONS_DIR, tmp_path / "outside")
    started = []
    real = elided_archive.sweep_in_background

    def background(sessions):
        started.append(Path(sessions))
        real(sessions)

    monkeypatch.setattr(elided_archive, "sweep_in_background", background)
    engine = Engine(provider="codex", model="fixture", profile="frontier", workspace=tmp_path)
    engine._open_memory()            # what a start does first; nothing else of a start is needed here
    try:
        assert started == [config.SESSIONS_DIR]                               # one sweep per engine start
        _wait_for_sweeps()
        _check_swept(made)
    finally:
        engine.store.close()

    # a sweep that blows up is the sweep's problem, never the start-up's
    def broken(*a, **k):
        raise RuntimeError("no threads left")

    monkeypatch.setattr(elided_archive, "sweep_in_background", real)
    monkeypatch.setattr(elided_archive, "threading", SimpleNamespace(Thread=broken))
    again = Engine(provider="codex", model="fixture", profile="frontier", workspace=tmp_path)
    again._open_memory()
    again.store.close()


def test_the_sweep_runs_off_the_calling_thread(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(elided_archive, "sweep", lambda sessions: seen.append(threading.current_thread().name))
    store = MemoryStore(tmp_path / "w.db")
    try:
        WorkingMemory(store, "s", log_dir=tmp_path / "sessions").sweep_elided()
        _wait_for_sweeps()
        deadline = time.monotonic() + 1
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
        assert seen == ["dream-elided-sweep"]
    finally:
        store.close()
