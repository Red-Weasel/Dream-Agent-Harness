"""What a shortened conversation leaves the model (DREAM-596, third Codex audit)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dream import config
from dream.memory.store import MemoryStore
from dream.memory.working import WorkingMemory
from dream.tools import context as tool_context
from dream.tools.context import ToolContext, set_context

sys.path.insert(0, str(Path(__file__).parent))
from test_compaction import _backend  # noqa: E402
from dream.core import handoff  # noqa: E402
from dream.core.backends import openai_compat  # noqa: E402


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


def _note(working, note_id):
    return next(n for n in working.notes(False) if n["id"] == note_id)["note"]


def test_a_note_that_holds_part_of_a_result_says_so_and_where_the_rest_is(working):
    """It was a head, a bare "…" and a tail: the model took the excerpt for the whole result."""
    b = _backend(n_ctx=8192)
    save = b._note_elided()
    body = "START " + "y" * 6000 + " the one-off diagnostic " + "z" * 6000 + " END"
    note_id, why = save("run_bash result", body, "m0003")
    note = _note(working, note_id)
    assert why == "" and len(note) <= b._NOTE_CHARS and note.count("\n…\n") == 2
    # DREAM-599: the whole result is kept on disk now, and the note says how to page it (it said to run the tool again).
    assert ("characters of the original are not in this note; the whole result is kept: "
            f"read note #{note_id} with offset=0 to page it") in note
    assert "START" in note and note.rstrip().endswith("END") and "one-off diagnostic" not in note
    said = int(note.split("[")[2].split(" characters")[0].replace(",", ""))
    notice = note[note.index("\n…\n["):note.rindex("\n…\n") + 3]
    kept = len(note) - len("[elided run_bash result · turn m0003] ") - len(notice)
    assert said == len(body) - kept                             # the number it gives is the number missing


def test_a_message_note_points_at_the_transcript_and_a_whole_body_says_nothing(working):
    b = _backend(n_ctx=8192)
    save = b._note_elided()
    long_id, _ = save("user message", "w" * 5000, "m0001")
    short_id, _ = save("read_file result", "all of it", "m0002")
    assert "the session transcript (read_session) has the whole message" in _note(working, long_id)
    assert _note(working, short_id) == "[elided read_file result · turn m0002] all of it"


def _image():
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


def test_removed_images_leave_what_they_were_and_where_they_came_from():
    """The notice said to reopen the source image and named none."""
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "compare the two mock-ups"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_image", "arguments": '{"path": "shots/before.png"}'}},
            {"id": "c2", "type": "function", "function": {"name": "read_image", "arguments": '{"path": "shots/after.png"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "image attached"},
        {"role": "tool", "tool_call_id": "c2", "content": "image attached"},
        {"role": "user", "name": "dream_visual_evidence", "content": [
            {"type": "text", "text": openai_compat._VISUAL_GENERIC}, _image(), _image()]},
        {"role": "assistant", "content": "The second one is wider."},
        {"role": "user", "content": "now the next page"},
    ]
    names = {"c1": "read_image", "c2": "read_image"}
    openai_compat._elide_pass(messages, 0, {0, 7}, names)
    # as short as the notice it replaces; the paths are in the two calls just before it, which it names
    assert messages[5]["content"] == "[elided: 2 images from read_image; reopen if needed]"
    assert len(messages[5]["content"]) <= len(openai_compat._VISUAL_OLD)
    assert "shots/before.png" in messages[2]["tool_calls"][0]["function"]["arguments"]

    captioned = [{"role": "system", "content": "s"},
                 {"role": "tool", "tool_call_id": "c9", "content": [
                     {"type": "text", "text": "Screenshot of the settings page at 1400x950"}, _image()]},
                 {"role": "user", "content": "go on"}]
    openai_compat._elide_pass(captioned, 0, {0, 2}, {"c9": "screenshot"})
    assert captioned[1]["content"] == ("[elided: 1 image from screenshot; reopen if needed] "
                                       "It came with: Screenshot of the settings page at 1400x950")
    # many tools in one round: the notice still never outgrows the one it replaces
    crowded = [{"role": "system", "content": "s"},
               {"role": "assistant", "content": None, "tool_calls": [
                   {"id": f"k{i}", "type": "function", "function": {"name": f"tool_number_{i}", "arguments": "{}"}}
                   for i in range(9)]},
               {"role": "user", "name": "dream_visual_evidence", "content": [
                   {"type": "text", "text": "attached"}, _image()]},
               {"role": "user", "content": "go on"}]
    openai_compat._elide_pass(crowded, 0, {0, 3}, {})
    assert len(crowded[2]["content"]) <= len(openai_compat._VISUAL_OLD)
    assert crowded[2]["content"].startswith("[elided: 1 image from tool_number_0, tool_number_1")


def test_a_newest_result_larger_than_the_room_is_cut_to_its_ends_instead_of_refusing_the_request():
    """Everything older was stubbed and the request still did not fit: it was refused and the turn ended."""
    body = "FIRST LINE\n" + "x" * 60_000 + "\nLAST LINE: AssertionError"
    messages = [
        {"role": "system", "content": "s" * 400},
        {"role": "user", "content": "run the tests"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": body},
    ]
    saved = []

    def on_elide(what, text, turn):
        saved.append((what, len(text)))
        return 7, ""

    target = 4_000                                              # tokens; the result alone is about 15,000
    assert openai_compat._compact_messages(messages, target, on_elide) >= 1
    result = messages[-1]["content"]
    assert openai_compat._est_tokens(messages) <= target
    assert result.startswith("FIRST LINE") and result.endswith("LAST LINE: AssertionError")
    assert "did not fit this model's window" in result and "— note #7]" in result
    assert handoff.note_refs(messages) == {7}        # DREAM-603: a later Handoff finds the note
    assert saved == [("run_bash result", len(body))]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool"]     # the call keeps its result


def test_a_newest_result_that_fits_is_left_exactly_as_it_was():
    body = "ok " * 400
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": body}]
    openai_compat._compact_messages(messages, 4_000)
    assert messages[-1]["content"] == body


def test_a_handoff_cut_to_fit_still_ends_with_how_to_find_the_rest():
    """The cut was made at the end of the text, which is where the pointers are."""
    parts = handoff.Parts()
    parts.asked = [f"request {i} " + "a" * 480 for i in range(9)]
    parts.reply = "r" * 5000
    parts.tasks = [f"- task {i} " + "t" * 300 for i in range(40)]
    parts.plan, parts.session_id = True, "20261119-060000-abcd1234"
    text = handoff.compose(parts, handoff.FileLedger(), [3, 4, 5, 9])
    assert len(text) <= handoff.HANDOFF_MAX_CHARS and "[the handoff was cut to fit]" in text
    tail = text[text.index("## To recover detail"):]
    assert "PLAN.md in the workspace holds the phased plan" in tail
    assert 'read_session(id="20261119-060000-abcd1234")' in tail and "#3–#5, #9" in tail

    small = handoff.Parts()
    small.asked, small.reply, small.session_id = ["one request"], "done", "s1"
    whole = handoff.compose(small, handoff.FileLedger(), [])
    assert "[the handoff was cut to fit]" not in whole and whole.rstrip().endswith('read_session(id="s1").')
