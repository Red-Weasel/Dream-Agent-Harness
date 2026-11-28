"""Working notes are retired only when they were read and saved (DREAM-559, from the Codex audit).

Retiring a note takes it out of automatic recovery. Dream retired a session's notes whenever the consolidation
finished and read_notes had not failed -- also when remember() had failed, and when the model never read them. And
a note left by an earlier session was shown as its first 1,200 characters and then retired whole.
"""
import tempfile
from pathlib import Path

import pytest

import dream.config as config
from dream.core.backends.base import Event
from dream.memory.store import MemoryStore


class FakeBackend:
    def __init__(self, events):
        self.events, self.prompt = events, None

    async def ask(self, prompt):
        self.prompt = prompt
        for event in self.events:
            yield event


@pytest.fixture
def mirror_dirs(tmp_path, monkeypatch):
    for name in ("SEMANTIC_DIR", "PROCEDURAL_DIR", "EPISODIC_DIR", "SESSIONS_DIR"):
        monkeypatch.setattr(config, name, tmp_path / name.lower())
        (tmp_path / name.lower()).mkdir()
    return tmp_path


def _engine(events):
    from dream.core.engine import Engine
    from dream.tools.context import ToolContext
    engine = Engine()
    engine.store = MemoryStore(Path(tempfile.mkdtemp()) / "t.db")
    engine.backend = FakeBackend(events)
    engine._tool_context = ToolContext(engine.store, None, None, engine.session_id)
    engine.store.start_session(engine.session_id)
    engine.store.add_note(engine.session_id, "the owner wants the report on Friday")
    return engine


def _script(*calls):
    """(tool, arguments, failed) for each call the model made, then its closing reply."""
    events = []
    for i, (name, given, failed) in enumerate(calls):
        events.append(Event("tool_use", {"name": name, "input": given, "id": f"c{i}"}))
        events.append(Event("tool_result", {"name": name, "id": f"c{i}", "is_error": failed}))
    return events + [Event("assistant_done", "SUMMARY: wrapped up")]


def _waiting(engine):
    return engine.store.session_notes(engine.session_id, only_unconsolidated=True)


async def test_notes_read_and_saved_are_retired(mirror_dirs):
    engine = _engine(_script(("read_notes", {}, False), ("remember", {"title": "x"}, False)))
    assert await engine.consolidate() == "wrapped up"
    assert _waiting(engine) == []


async def test_a_failed_remember_keeps_the_notes_for_next_time(mirror_dirs):
    engine = _engine(_script(("read_notes", {}, False), ("remember", {"title": "x"}, True)))
    await engine.consolidate()
    assert len(_waiting(engine)) == 1


BIG = 10_000          # three notes of this size: the prompt holds two of them (its budget is 24,000 characters)


def _engine_with_three_big_notes(events):
    engine = _engine(events)
    for i in range(3):
        engine.store.add_note(engine.session_id, f"BIG-{i} " + "n" * BIG)
    return engine


async def test_the_sessions_notes_are_in_the_prompt_so_a_summary_alone_has_seen_them(mirror_dirs):
    """DREAM-586: no tool call at all, and the notes are retired -- because they were in the prompt."""
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    await engine.consolidate()
    assert "<note>the owner wants the report on Friday</note>" in engine.backend.prompt
    assert _waiting(engine) == []


async def test_notes_that_did_not_fit_in_the_prompt_and_were_not_read_are_kept(mirror_dirs):
    engine = _engine_with_three_big_notes([Event("assistant_done", "SUMMARY: wrapped up")])
    await engine.consolidate()
    shown = [i for i in range(3) if f"BIG-{i} " in engine.backend.prompt]
    waiting = [n["note"][:6] for n in _waiting(engine)]
    assert shown == [0, 1] and waiting == ["BIG-2 "]
    assert "1 more did not fit here and are in read_notes" in engine.backend.prompt


async def test_a_search_of_the_notes_is_not_a_review_of_the_ones_not_shown(mirror_dirs):
    engine = _engine_with_three_big_notes(_script(("read_notes", {"query": "#3"}, False)))
    await engine.consolidate()
    assert [n["note"][:6] for n in _waiting(engine)] == ["BIG-2 "]


async def test_a_read_that_leaves_no_list_of_what_it_returned_retires_only_what_was_shown(mirror_dirs):
    """DREAM-591: a note tool that ran elsewhere says nothing of what it returned. Nothing is retired on a
    guess: the notes that were in the prompt go, the rest wait for a later consolidation. (The tool that runs
    in this process does say: test_the_real_note_tool_tells_the_wrap_up_what_it_returned.)"""
    engine = _engine_with_three_big_notes(_script(("read_notes", {}, False)))
    await engine.consolidate()
    assert [n["note"][:6] for n in _waiting(engine)] == ["BIG-2 "]


async def test_a_search_and_then_the_whole_read_retires_them(mirror_dirs):
    engine = _engine(_script(("read_notes", {"query": "Friday"}, False), ("read_notes", {}, False)))
    await engine.consolidate()
    assert _waiting(engine) == []


async def test_what_compaction_saved_is_retired_whatever_was_shown(mirror_dirs):
    """Recovery material is never promoted to memory, so it must not pile up waiting for a review."""
    engine = _engine_with_three_big_notes([Event("assistant_done", "SUMMARY: wrapped up")])
    engine.store.add_note(engine.session_id, "[elided read_file result · turn 4] " + "x" * 500)
    await engine.consolidate()
    assert "[elided read_file result" not in engine.backend.prompt
    assert [n["note"][:6] for n in _waiting(engine)] == ["BIG-2 "]


async def test_a_note_left_unshown_reaches_the_next_sessions_consolidation(mirror_dirs):
    first = _engine_with_three_big_notes([Event("assistant_done", "SUMMARY: wrapped up")])
    await first.consolidate()
    from dream.core.engine import Engine
    from dream.tools.context import ToolContext
    second = Engine()
    second.store, second.backend = first.store, FakeBackend([Event("assistant_done", "SUMMARY: caught up")])
    second._tool_context = ToolContext(second.store, None, None, second.session_id)
    second.store.start_session(second.session_id)
    await second.consolidate()
    assert "BIG-2 " in second.backend.prompt
    assert first.store.session_notes(first.session_id, only_unconsolidated=True) == []


# --- notes an earlier session left behind ---

def _left_behind(engine, *notes):
    engine.store.start_session("earlier")
    for note in notes:
        engine.store.add_note("earlier", note)
    engine.store.end_session("earlier")


def _still_left(engine):
    return engine.store.session_notes("earlier", only_unconsolidated=True)


async def test_a_long_note_from_an_earlier_session_is_shown_whole_before_it_is_retired(mirror_dirs):
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    long_note = "The deploy needs three steps. " * 99 + "LAST-FACT: the key lives in the vault."      # about 3,000
    assert len(long_note) > config.RECONCILE_EXCERPT * 2
    _left_behind(engine, long_note)
    await engine.consolidate()
    assert "LAST-FACT: the key lives in the vault." in engine.backend.prompt     # its end used to be cut off
    assert "more characters of note" not in engine.backend.prompt
    assert _still_left(engine) == []


async def test_notes_that_do_not_fit_whole_wait_and_are_not_retired(mirror_dirs):
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    _left_behind(engine, *(f"NOTE-{i} " + "x" * 10_000 for i in range(3)))                      # the step holds 24,000
    await engine.consolidate()
    shown = [i for i in range(3) if f"NOTE-{i} " in engine.backend.prompt]
    waiting = _still_left(engine)
    assert len(shown) == 2 and len(waiting) == 1
    assert not any(f"NOTE-{i} " in waiting[0]["note"] for i in shown)           # exactly the unshown one waits


async def test_a_note_too_long_for_the_whole_step_is_cut_into_parts_and_none_of_it_is_lost(mirror_dirs):
    """DREAM-566/586: it used to be shown cut and retired with its tail unread. It is cut into parts of at most
    half the step; each part is shown whole at some session end, and only then retired."""
    import re
    from dream.core.engine import Engine
    from dream.tools.context import ToolContext
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    huge = "HUGE " + "y" * 30_000 + " TAIL-FACT"
    _left_behind(engine, huge)
    await engine.consolidate()
    prompts = [engine.backend.prompt]
    assert "[part 1 of 3] HUGE " in prompts[0] and "TAIL-FACT" not in prompts[0]
    assert "more characters of note" not in prompts[0]
    waiting = _still_left(engine)
    assert waiting and all(n["note"].startswith("[part ") for n in waiting)       # the unshown parts wait, whole
    for _ in range(3):                                                             # later session ends show the rest
        if not _still_left(engine):
            break
        later = Engine()
        later.store, later.backend = engine.store, FakeBackend([Event("assistant_done", "SUMMARY: caught up")])
        later._tool_context = ToolContext(later.store, None, None, later.session_id)
        later.store.start_session(later.session_id)
        await later.consolidate()
        prompts.append(later.backend.prompt)
    assert _still_left(engine) == []
    shown = {}
    for prompt in prompts:
        for k, text in re.findall(r"<note>\[part (\d) of 3\] (.*?)</note>", prompt, flags=re.S):
            shown[int(k)] = text
    assert "".join(shown[k] for k in (1, 2, 3)) == huge                           # every character, once


def test_splitting_a_note_keeps_every_character(tmp_path):
    store = MemoryStore(tmp_path / "s.db")
    store.start_session("s")
    text = "".join(chr(65 + i % 26) for i in range(5_000))
    note_id = store.add_note("s", text)
    assert store.split_note(note_id, 2_000) == 3
    parts = [n["note"] for n in store.session_notes("s")]
    assert all(len(part) <= 2_000 for part in parts)
    assert "".join(part.split("] ", 1)[1] for part in parts) == text
    assert store.split_note(note_id, 2_000) == 0                       # the original is gone: nothing to do
    short = store.add_note("s", "short")
    assert store.split_note(short, 2_000) == 0 and len(store.session_notes("s")) == 4
    store.close()


async def test_compaction_content_from_an_earlier_session_stays_an_excerpt(mirror_dirs):
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    _left_behind(engine, "[elided tool result] " + "z" * 5_000, "a short note of its own")
    await engine.consolidate()
    assert "a short note of its own" in engine.backend.prompt
    assert engine.backend.prompt.count("z") <= config.RECONCILE_EXCERPT
    assert _still_left(engine) == []


async def test_a_read_that_was_cut_for_the_model_is_not_a_review(mirror_dirs):
    """DREAM-582: the model is shown at most the result cap; a note past it (and not in the prompt) was never read."""
    events = [Event("tool_use", {"name": "read_notes", "input": {}, "id": "c0"}),
              Event("tool_result", {"name": "read_notes", "id": "c0", "is_error": False, "content": "• note\n" * 6000}),
              Event("assistant_done", "SUMMARY: wrapped up")]
    engine = _engine_with_three_big_notes(events)
    await engine.consolidate()
    assert [n["note"][:6] for n in _waiting(engine)] == ["BIG-2 "]


def test_retiring_many_notes_is_all_or_nothing(tmp_path):
    import sqlite3
    store = MemoryStore(tmp_path / "n.db")
    store.start_session("s")
    ids = [store.add_note("s", f"note {i}") for i in range(620)]                  # two batches of 500
    store._conn.execute(f"CREATE TRIGGER refuse_one BEFORE UPDATE ON working_notes WHEN NEW.id = {ids[-1]} "
                        "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    store._conn.commit()
    with pytest.raises(sqlite3.DatabaseError):
        store.mark_notes_consolidated_ids(ids)
    assert not store._conn.in_transaction                                         # nothing left pending
    assert len(store.session_notes("s", only_unconsolidated=True)) == 620         # and none of them retired
    store.close()


async def test_a_note_written_after_the_read_is_kept(mirror_dirs):
    """DREAM-585: retiring "the session's notes" after a read also retired one the read never contained."""
    class Backend(FakeBackend):
        async def ask(self, prompt):
            self.prompt = prompt
            yield Event("tool_use", {"name": "read_notes", "input": {}, "id": "c0"})
            yield Event("tool_result", {"name": "read_notes", "id": "c0", "is_error": False, "content": "• the report"})
            engine.store.add_note(engine.session_id, "written during the consolidation, after the read")
            yield Event("assistant_done", "SUMMARY: wrapped up")

    engine = _engine([])
    engine.backend = Backend([])
    await engine.consolidate()
    assert [n["note"] for n in _waiting(engine)] == ["written during the consolidation, after the read"]


# --- DREAM-588 (Codex sixth review) ---

async def test_the_notes_a_full_read_returned_come_from_the_tool_itself(mirror_dirs):
    """A note committed after the tool read the notes but before the engine looked must not be retired."""
    from types import SimpleNamespace

    class Backend(FakeBackend):
        async def ask(self, prompt):
            self.prompt = prompt
            yield Event("tool_use", {"name": "read_notes", "input": {}, "id": "c0"})
            ids = [n["id"] for n in engine.store.session_notes(engine.session_id)]
            engine.working.last_full_read = ids                 # what the tool returned
            engine.store.add_note(engine.session_id, "committed between the tool's read and its result")
            yield Event("tool_result", {"name": "read_notes", "id": "c0", "is_error": False, "content": "• notes"})
            yield Event("assistant_done", "SUMMARY: wrapped up")

    engine = _engine([])
    engine.working = SimpleNamespace(last_full_read=None)
    engine.backend = Backend([])
    await engine.consolidate()
    assert [n["note"] for n in _waiting(engine)] == ["committed between the tool's read and its result"]


async def test_a_failure_to_list_the_notes_retires_nothing_on_a_guess(mirror_dirs, monkeypatch):
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    listing, calls = engine.store.session_notes, []

    def fails_once(session_id, only_unconsolidated=False):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return listing(session_id, only_unconsolidated)

    monkeypatch.setattr(engine.store, "session_notes", fails_once)
    await engine.consolidate()
    assert "the owner wants the report on Friday" not in engine.backend.prompt     # it could not be shown
    monkeypatch.setattr(engine.store, "session_notes", listing)
    assert len(_waiting(engine)) == 1                                              # and so it was not retired


async def test_on_a_small_window_this_sessions_notes_take_a_small_share(mirror_dirs):
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    engine.store.add_note(engine.session_id, "LONG " + "w" * 6_000)
    engine.backend._window = lambda: 8192                       # 15% of it is about 4,900 characters
    await engine.consolidate()
    assert "the owner wants the report on Friday" in engine.backend.prompt
    assert "LONG " not in engine.backend.prompt and "1 more did not fit here" in engine.backend.prompt
    assert [n["note"][:5] for n in _waiting(engine)] == ["LONG "]


async def test_a_session_recorded_under_another_project_is_not_consolidated_at_all(mirror_dirs, monkeypatch):
    """DREAM-588/590: two sessions given one id share a record, and it is the first one's. Neither its notes nor
    its transcript go anywhere -- not in the prompt, and not through a tool the prompt would have offered."""
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])
    engine.project = "project-b"
    monkeypatch.setattr(engine.store, "get_session", lambda sid: {"id": sid, "project": "project-a"})
    assert await engine.consolidate() is None
    assert engine.backend.prompt is None                        # the model was never asked
    assert len(_waiting(engine)) == 1


async def test_a_session_record_that_cannot_be_read_is_not_consolidated(mirror_dirs, monkeypatch):
    engine = _engine([Event("assistant_done", "SUMMARY: wrapped up")])

    def unreadable(sid):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(engine.store, "get_session", unreadable)
    assert await engine.consolidate() is None
    assert engine.backend.prompt is None and len(_waiting(engine)) == 1


def test_a_session_id_leaves_room_for_many_sessions_started_in_one_second():
    """DREAM-588: a duplicate id is ignored by start_session(), so the id itself must not repeat by chance."""
    import re
    from dream.core.engine import Engine
    ids = {Engine().session_id for _ in range(3)}
    assert len(ids) == 3 and all(re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}", i) for i in ids)


async def test_the_real_note_tool_tells_the_wrap_up_what_it_returned(mirror_dirs):
    """DREAM-588/591: the list of what a full read returned comes from the tool that ran, through the session's
    own notes object. The notes it returned are retired -- also one too long for the prompt -- and a note written
    after it ran is not."""
    from dream.memory.working import WorkingMemory
    from dream.tools import context as tool_context
    from dream.tools.context import ToolContext, set_context
    from dream.tools.notes import read_notes

    class Backend(FakeBackend):
        async def ask(self, prompt):
            self.prompt = prompt
            yield Event("tool_use", {"name": "read_notes", "input": {}, "id": "c0"})
            result = await read_notes.handler({})
            engine.store.add_note(engine.session_id, "written after the read")
            yield Event("tool_result", {"name": "read_notes", "id": "c0", "is_error": False,
                                        "content": result["content"][0]["text"]})
            yield Event("assistant_done", "SUMMARY: wrapped up")

    engine = _engine([])
    engine.store.add_note(engine.session_id, "LONG " + "w" * 4_000)
    engine.working = WorkingMemory(engine.store, engine.session_id)
    engine._tool_context = ToolContext(engine.store, engine.working, None, engine.session_id)
    set_context(engine._tool_context)
    engine.backend = Backend([])
    engine.backend._window = lambda: 8192                       # the long note does not fit in the prompt
    try:
        await engine.consolidate()
    finally:
        tool_context._CTX = None
    assert "LONG " not in engine.backend.prompt
    assert [n["note"] for n in _waiting(engine)] == ["written after the read"]


async def test_stopping_a_session_recorded_under_another_project_writes_nothing_into_it(mirror_dirs):
    """DREAM-591: the title and the end were written by id before consolidation's ownership check ran."""
    from types import SimpleNamespace
    from dream.core.engine import Engine
    store = MemoryStore(Path(tempfile.mkdtemp()) / "t.db")
    store.start_session("shared-id", "Their title", project="project-a")

    async def nothing():
        return None

    for project, title, ended in (("project-b", "Their title", False), ("project-a", "My title", True)):
        engine = SimpleNamespace(_started=True, backend=None, store=store, session_id="shared-id", project=project,
                                 _turn_index=0, bot=None, _cleanup=nothing, _log_stderr=lambda *_: None)
        await Engine.stop(engine, consolidate=True, label="My title")
        row = store.get_session("shared-id")
        assert row["title"] == title and bool(row["ended_at"]) is ended
