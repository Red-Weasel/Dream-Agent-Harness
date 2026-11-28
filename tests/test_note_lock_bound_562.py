"""A locked notes database no longer holds a compaction for minutes (DREAM-562, Codex audit).

Each removed body is saved as a note with one write on the event loop. While another Dream process holds the
database's writer lock, every write waits the whole timeout and fails; all 200 used to be tried.
"""
import sqlite3
from types import SimpleNamespace

from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.tools import context as tool_context


class _Working:
    def __init__(self, error=None, fail_first=0):
        self.error, self.fail_first, self.tried, self.saved = error, fail_first, 0, []

    def note(self, text):
        self.tried += 1
        if self.error is not None and (not self.fail_first or self.tried <= self.fail_first):
            raise self.error
        self.saved.append(text)
        return len(self.saved)


def _saver(monkeypatch, working):
    monkeypatch.setattr(tool_context, "ctx", lambda: SimpleNamespace(working=working))
    provider = SimpleNamespace(key="machx", label="MachX", base_url="http://x/v1", multimodal=False,
                               api_key=lambda: "n")
    backend = OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=[], permission_cb=None)
    return backend._note_elided()


def test_after_two_lock_failures_the_rest_are_not_tried(monkeypatch):
    working = _Working(sqlite3.OperationalError("database is locked"))
    save = _saver(monkeypatch, working)
    results = [save("read_file result", f"body {i} " * 50, "3") for i in range(40)]
    assert working.tried == 2                                      # not 40 waits of the lock timeout
    assert all(note_id is None for note_id, _ in results)
    assert "could not be written" in results[0][1] and "locked by another Dream process" in results[2][1]


def test_a_write_that_fails_for_another_reason_does_not_stop_the_rest(monkeypatch):
    working = _Working(ValueError("too long"), fail_first=3)
    save = _saver(monkeypatch, working)
    results = [save("read_file result", f"body {i} " * 50, "3") for i in range(6)]
    assert working.tried == 6 and [note_id for note_id, _ in results] == [None, None, None, 1, 2, 3]


def test_one_lock_failure_then_the_database_answers(monkeypatch):
    working = _Working(sqlite3.OperationalError("database is locked"), fail_first=1)
    save = _saver(monkeypatch, working)
    results = [save("read_file result", f"body {i} " * 50, "3") for i in range(5)]
    assert [note_id for note_id, _ in results] == [None, 1, 2, 3, 4]


def test_a_new_compaction_tries_again(monkeypatch):
    working = _Working(sqlite3.OperationalError("database is locked"))
    first = _saver(monkeypatch, working)
    for i in range(5):
        first("read_file result", f"body {i} " * 50, "3")
    assert working.tried == 2
    working.error = None                                           # the other process has let go
    second = _saver(monkeypatch, working)
    assert second("read_file result", "body again " * 50, "4")[0] == 1
