"""The lead's share of Codex's tenth review (DREAM-614)."""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
from test_schema_deferral import _backend  # noqa: E402
from dream.core import elided_archive, handoff  # noqa: E402
from dream.core import loop as loop_module  # noqa: E402
from dream.core.backends import openai_compat  # noqa: E402
from dream.tools.native import NATIVE_TOOLS  # noqa: E402


def _history(body):
    return [{"role": "system", "content": "s"}, {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": body}]


def test_a_result_cut_a_second_time_keeps_the_way_back_to_the_whole():
    """The second pass saved the excerpt as a new note and pointed at that."""
    body = "FIRST LINE\n" + "x" * 40_000 + "\nLAST LINE"
    messages = _history(body)
    saved = []

    def on_elide(what, text, turn):
        saved.append(len(text))
        return len(saved), ""

    openai_compat._compact_messages(messages, 4_000, on_elide)
    once = messages[-1]["content"]
    openai_compat._compact_messages(messages, 1_000, on_elide)
    twice = messages[-1]["content"]
    assert saved == [len(body)]                                   # saved once, and it was the whole result
    assert len(twice) < len(once) and "— note #1]" in twice and "note #2" not in twice
    assert handoff.note_refs(messages) == {1}
    assert twice.startswith("FIRST LINE") and twice.endswith("LAST LINE")
    missing = int(twice.split("[... ")[1].split(" chars")[0].replace(",", ""))
    notice = twice[twice.index("\n\n[... "):twice.index("]\n\n") + 3]
    assert missing == len(body) - (len(twice) - len(notice))      # counted from the original, not from the excerpt


def test_a_result_near_the_floor_is_cut_when_that_makes_the_request_fit():
    """The earlier shortcut left it whole, and a request that could have fitted was refused."""
    messages = _history("y" * 1_850)
    before = openai_compat._est_tokens(messages)
    openai_compat._compact_messages(messages, before - 32)
    assert openai_compat._est_tokens(messages) <= before - 32
    assert len(messages[-1]["content"]) < 1_850


def test_nothing_is_saved_for_a_result_that_cannot_be_made_shorter():
    for length in (500, 640, 800):
        messages, saved = _history("z" * length), []
        openai_compat._compact_messages(messages, 10, lambda what, text, turn: (saved.append(1), (9, ""))[1])
        assert len(messages[-1]["content"]) <= length
        assert bool(saved) == (len(messages[-1]["content"]) < length)   # a note only when something was cut


def test_the_saved_project_context_is_not_read_as_an_exchange():
    b = _backend(NATIVE_TOOLS)
    b.messages[1:] = [
        {"role": "user", "name": "dream_project_context", "content": "Saved notes.\nSee [id:m0001]"},
        {"role": "user", "content": "first request\n\n[id:m0001]"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "second request\n\n[id:m0002]"},
    ]
    assert b._user_ids() == [(2, "m0001"), (4, "m0002")]
    assert openai_compat._turn_of(b.messages, 1) == "m0001"       # found on the real request after it, not on itself


def test_a_kept_result_is_read_only_from_its_own_real_folder(tmp_path):
    real = tmp_path / "s1.elided"
    assert elided_archive.write(real, 7, "the kept result")
    assert elided_archive.read(real, 7) == "the kept result"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "7.txt").write_text("another file altogether")
    link = tmp_path / "s2.elided"
    link.symlink_to(elsewhere)
    assert elided_archive.read(link, 7) is None                   # a link where the folder should be
    os.mkfifo(real / "8.txt")
    began = time.monotonic()
    assert elided_archive.read(real, 8) is None and time.monotonic() - began < 1     # a pipe does not hang it
    with open(real / "9.txt", "wb") as big:
        big.truncate(elided_archive.MAX_KEPT_BYTES + 1)
    assert elided_archive.read(real, 9) is None


def test_the_clean_up_leaves_a_folder_holding_anything_dream_did_not_write(tmp_path):
    old = time.time() - 40 * 86400
    ours, mixed = tmp_path / "a.elided", tmp_path / "b.elided"
    for folder, names in ((ours, ("1.txt", "22.txt")), (mixed, ("1.txt", "family-photos.txt"))):
        folder.mkdir()
        for name in names:
            (folder / name).write_text("x")
            os.utime(folder / name, (old, old))
    assert elided_archive.sweep(tmp_path) == 1
    assert not ours.exists() and sorted(p.name for p in mixed.iterdir()) == ["1.txt", "family-photos.txt"]


def test_only_a_file_tools_label_names_what_it_was_pointed_at():
    clean, label = loop_module._safe_label, loop_module._call_label
    assert clean("write_file (b.py)") == "write_file (b.py)" and clean("run_bash (TOKEN=s3cret)") == "run_bash"
    assert clean("fetch (page)") == "fetch" and clean("read_file") == "read_file"
    assert label({"name": "write_file", "input": {"path": "b.py"}}) == "write_file (b.py)"
    assert label({"name": "deploy", "input": {"path": "TOKEN=s3cret"}}) == "deploy"


class _Store:
    def __init__(self):
        self.rows, self.hold, self.entered = [], threading.Event(), threading.Event()
        self.hold.set()

    def snapshot(self):
        return {"sequence": 0}

    def append(self, item):
        self.entered.set()
        self.hold.wait(5)
        self.rows.append(item.kind)
        return len(self.rows)


def test_a_flush_that_gave_up_does_not_leave_a_saved_conversation_marked_unsaved():
    from dream.gui.workspace_journal import WorkspaceJournal
    store = _Store()
    journal = WorkspaceJournal(store)
    store.hold.clear()                                           # the write is slow
    journal.append(SimpleNamespace(kind="system", data="one", _bus_sequence=1))
    assert store.entered.wait(2)
    waiter = threading.Thread(target=lambda: journal.flush(timeout=0.4))
    waiter.start()
    time.sleep(0.1)
    store.hold.set()                                             # the row is written while the flush still waits...
    deadline = time.monotonic() + 2
    while store.rows != ["system"] and time.monotonic() < deadline:
        time.sleep(0.01)
    waiter.join(2)
    journal.flush(timeout=2)
    assert journal.status()["durable"] is True and journal.status()["error"] is None
    journal.close()
