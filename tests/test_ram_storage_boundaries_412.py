"""B138–B140: synthetic SQLite and tool boundaries; no live board is opened."""
import sqlite3

import pytest

from dream.memory import ram
from dream.tools import ram_tools


class ModeDB:
    def __init__(self, *, locked=False):
        self.calls = 0
        self.locked = locked

    def execute(self, sql):
        self.calls += 1
        assert self.calls <= 12, "WAL retry exceeded the fake deadline"
        if self.locked:
            raise sqlite3.OperationalError("database is locked")
        return self

    def fetchone(self):
        return ("memory",)


def test_non_wal_answer_cannot_spin_forever(tmp_path, monkeypatch):
    ticks = iter(i / 100 for i in range(30))
    monkeypatch.setattr(ram.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(ram.time, "sleep", lambda _: None)
    with pytest.raises(ram.RamError, match="journal mode.*memory"):
        ram.Board(tmp_path / "unused", wait_s=0.03)._wal(ModeDB())


def test_real_memory_database_rejects_wal_without_hanging(tmp_path):
    db = sqlite3.connect(":memory:")
    try:
        # Test the actual SQLite answer with no wait; fake-db test bounds old loop.
        calls = 0

        def guard():
            nonlocal calls
            calls += 1
            return int(calls > 100)

        db.set_progress_handler(guard, 1)
        with pytest.raises(ram.RamError, match="journal mode.*memory"):
            ram.Board(tmp_path / "unused", wait_s=0)._wal(db)
    finally:
        db.close()


def test_initial_journal_query_lock_is_retried_and_bounded(tmp_path, monkeypatch):
    ticks = iter(i / 100 for i in range(30))
    monkeypatch.setattr(ram.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(ram.time, "sleep", lambda _: None)
    db = ModeDB(locked=True)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        ram.Board(tmp_path / "unused", wait_s=0.03)._wal(db)
    assert db.calls > 1


def test_newer_board_refusal_preserves_bytes_and_journal(tmp_path):
    path = tmp_path / "newer.db"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version=2")
    db.execute("CREATE TABLE future_data (value TEXT)")
    db.execute("INSERT INTO future_data VALUES ('keep')")
    db.commit()
    db.close()
    before = path.read_bytes()
    files_before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(ram.RamError, match="format 2"):
        ram.Board(path).read("reader")
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == files_before
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("SELECT * FROM future_data").fetchall() == [("keep",)]
    finally:
        db.close()


@pytest.mark.parametrize("value", [2**63, str(2**63), 2**64, 10**5000, "1" * 4300, "1" * 5000, True, -1, 1.5],
                         ids=["overflow-int", "overflow-text", "uint64", "huge-int", "4300-digits", "5000-digits",
                              "boolean", "negative", "float"])
@pytest.mark.parametrize("key", ["thread", "before", "reply_to"])
async def test_tools_refuse_bad_numbers_before_opening_board(value, key, monkeypatch):
    def no_board():
        pytest.fail("invalid post number reached storage")

    monkeypatch.setattr(ram_tools, "_board", no_board)
    args = {key: value}
    if key == "reply_to":
        args["text"] = "reply"
        tool = ram_tools.ram_post
    else:
        tool = ram_tools.ram_read
        if key == "before":
            args["thread"] = 1  # unused before is still validated
    result = await tool.handler(args)
    assert result.get("is_error")
    assert "post number" in result["content"][0]["text"]


@pytest.mark.parametrize("value", [0, 12, "#12", "0012", "##12", "١٢", 2**63 - 1, str(2**63 - 1)])
def test_tool_number_compatibility(value):
    assert ram_tools._number({"thread": value}, "thread") == int(str(value).lstrip("#"))


@pytest.mark.parametrize("key", ["thread", "before", "reply_to"])
def test_board_direct_call_refuses_overflow_before_open(tmp_path, key):
    path = tmp_path / "not-created.db"
    board = ram.Board(path)
    with pytest.raises(ram.RamError, match="post number"):
        if key == "reply_to":
            board.post("author", "reply", reply_to=2**63)
        else:
            board.read("reader", **{key: 2**63})
    assert not path.exists()


def test_maximum_post_number_binds_and_read_does_not_advance_cursor(tmp_path):
    board = ram.Board(tmp_path / "board.db")
    board.post("author", "first")
    assert board.read("reader", thread=2**63 - 1) == ([], 0)
    assert [p.text for p in board.read("reader", before=2**63 - 1)[0]] == ["first"]
    assert board.unread("reader") == 1
    with pytest.raises(ram.RamError, match="no post"):
        board.post("author", "bad reply", reply_to=2**63 - 1)
    assert len(board.recent()) == 1


@pytest.mark.parametrize("reason", ["wal", "database", "version"])
def test_connection_closed_when_initialization_fails(tmp_path, monkeypatch, reason):
    closed = []

    class TrackingConnection(sqlite3.Connection):
        def close(self):
            closed.append(True)
            super().close()

    path = tmp_path / "board.db"
    if reason == "version":
        db = sqlite3.connect(path)
        db.execute("PRAGMA user_version=2")
        db.close()
    elif reason == "database":
        path.write_bytes(b"not a database" * 100)
    else:
        def refuse_wal(self, db):
            raise ram.RamError("journal mode refused")

        monkeypatch.setattr(ram.Board, "_wal", refuse_wal)
    connect = sqlite3.connect
    monkeypatch.setattr(ram.sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=TrackingConnection))
    with pytest.raises(ram.RamError):
        ram.Board(path).read("reader")
    assert closed == [True]
