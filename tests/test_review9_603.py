"""Codex's ninth review (DREAM-603)."""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from dream.core import loop as loop_module
from dream.core.backends import openai_compat
from dream.memory.store import MemoryStore


# ---- mission contract: what is shown is not what is run

def test_a_check_command_is_shown_without_its_credential():
    from dream import mission_worker
    argv = ["curl", "-H", "X-Api-Key: " + "k" * 12, "--data", "api_key=sk-" + "a" * 30, "http://127.0.0.1:9/health"]
    shown = mission_worker._shown(argv, 4096)
    assert "sk-" + "a" * 30 not in shown and "curl" in shown and "127.0.0.1:9/health" in shown
    assert mission_worker._shown(["pytest", "-q", "tests/test_report.py"], 4096) == "pytest -q tests/test_report.py"


# ---- file locks: one folder whatever the process was told

def test_the_lock_folder_does_not_follow_home_or_tmpdir(tmp_path, monkeypatch):
    from dream.tools import safe_write
    found = safe_write._lock_folder()
    monkeypatch.setenv("HOME", str(tmp_path / "another-home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "another-tmp"))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    tempfile.tempdir = None                                      # make tempfile read TMPDIR again
    try:
        assert safe_write._lock_folder() == found
    finally:
        tempfile.tempdir = None


# ---- /work: labels saved by an earlier version

def test_a_saved_label_with_a_command_or_url_is_cut_back_to_the_tool():
    clean = loop_module._safe_label
    assert clean("write_file (b.py)") == "write_file (b.py)"
    assert clean("run_bash (curl -H 'Authorization: Bearer s3cret' https://x.example)") == "run_bash"
    assert clean("fetch (https://x.example/?token=s3cret)") == "fetch"
    assert clean("a tool call") == "a tool call" and clean(True) == "a tool call"
    assert clean("rm -rf / (oops)") == "a tool call"


# ---- sessions: the write itself checks the project

def test_title_and_end_change_only_the_named_projects_record(tmp_path):
    store = MemoryStore(tmp_path / "t.db")
    store.start_session("shared", "Their title", project="project-a")
    store.set_session_title("shared", "Mine", project="project-b")
    store.end_session("shared", "my summary", project="project-b")
    row = store.get_session("shared")
    assert row["title"] == "Their title" and not row["ended_at"] and not row["summary"]
    store.set_session_title("shared", "Theirs, renamed", project="project-a")
    store.end_session("shared", "their summary", project="project-a")
    row = store.get_session("shared")
    assert row["title"] == "Theirs, renamed" and row["ended_at"] and row["summary"] == "their summary"
    store.start_session("plain", "Old")                            # no project given: by id alone, as before
    store.set_session_title("plain", "New")
    store.end_session("plain")
    assert store.get_session("plain")["title"] == "New" and store.get_session("plain")["ended_at"]


async def test_stop_does_not_write_another_projects_record_when_the_check_cannot_be_made(tmp_path):
    """The check before the write failed twice and was taken as yes; the write then went through by id."""
    from dream.core.engine import Engine
    store = MemoryStore(tmp_path / "t.db")
    store.start_session("shared", "Their title", project="project-a")
    read = store.get_session
    failing = SimpleNamespace(set_session_title=store.set_session_title, end_session=store.end_session,
                              get_session=lambda sid: (_ for _ in ()).throw(RuntimeError("database is locked")))

    async def nothing():
        return None

    engine = SimpleNamespace(_started=True, backend=None, store=failing, session_id="shared", project="project-b",
                             _turn_index=0, bot=None, _cleanup=nothing, _log_stderr=lambda *_: None)
    await Engine.stop(engine, consolidate=True, label="My title")
    row = read("shared")
    assert row["title"] == "Their title" and not row["ended_at"]


# ---- display journal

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


def _event(kind, data, sequence):
    return SimpleNamespace(kind=kind, data=data, _bus_sequence=sequence)


def test_a_flush_that_timed_out_leaves_nothing_queued():
    from dream.gui.workspace_journal import WorkspaceJournal, _Barrier
    store = _Store()
    journal = WorkspaceJournal(store, max_events=4)
    store.hold.clear()                                           # the write hangs
    journal.append(_event("system", "one", 1))
    assert store.entered.wait(2)
    for _ in range(5):
        assert journal.flush(timeout=0.05) is False
    with journal._condition:
        assert not any(isinstance(item, _Barrier) for item in journal._items)
    store.hold.set()
    assert journal.flush(timeout=2) is True
    journal.close()


def test_a_flush_waiting_behind_rows_a_reset_discards_is_not_answered_saved():
    from dream.gui.workspace_journal import WorkspaceJournal
    store = _Store()
    journal = WorkspaceJournal(store, max_events=2)
    store.hold.clear()
    journal.append(_event("system", "being written", 1))
    assert store.entered.wait(2)
    journal.append(_event("system", "queued", 2))
    journal.append(_event("system", "queued too", 3))            # the queue is now at its bound
    answer = []
    waiter = threading.Thread(target=lambda: answer.append(journal.flush(timeout=3)))
    waiter.start()
    time.sleep(0.1)
    journal.append(_event("history", {"events": [], "trimmed": False}, 4))   # a reset: discards what is queued
    waiter.join(2)
    assert answer == [False]                                     # answered at once, and not as saved
    store.hold.set()
    journal.close()


# ---- compaction notices

def _image():
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


def test_a_removed_images_whole_replacement_has_one_bound():
    messages = [{"role": "system", "content": "s"},
                {"role": "tool", "tool_call_id": "c9", "content": [{"type": "text", "text": "caption " * 200}, _image()]},
                {"role": "user", "content": "go on"}]
    openai_compat._elide_pass(messages, 0, {0, 2}, {"c9": "screenshot"})
    assert len(messages[1]["content"]) <= openai_compat._VISUAL_SAID
    assert messages[1]["content"].startswith("[elided: 1 image from screenshot; reopen if needed] It came with: caption")


def test_fitting_the_newest_result_never_leaves_it_longer():
    for length in (1_600, 1_901, 2_400, 9_000):
        body = "x" * length
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"},
                    {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": body}]
        openai_compat._compact_messages(messages, 100, lambda what, text, turn: (7, ""))
        assert len(messages[-1]["content"]) <= length, length
