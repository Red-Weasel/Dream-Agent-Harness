"""Offline startup using the isolated memory/database/transcript trees from conftest."""
import fcntl
import sqlite3
import time
from unittest.mock import Mock

import pytest

from dream import config
from dream.core.engine import Engine
from dream.tui.app import App


@pytest.mark.parametrize("fault", ["corrupt", "database_lock", "wal_writer", "edit_lock", "open_error"])
async def test_unavailable_memory_preserves_source_and_enters_chat(tmp_path, monkeypatch, fault):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    blocker = None
    if fault == "corrupt":
        config.DB_PATH.write_bytes(b"not a database" * 64)
    elif fault in ("database_lock", "wal_writer"):
        blocker = sqlite3.connect(config.DB_PATH)
        if fault == "wal_writer":
            blocker.execute("PRAGMA journal_mode=WAL")
        blocker.execute("CREATE TABLE owner_data(value)")
        blocker.execute("INSERT INTO owner_data VALUES ('keep me')")
        blocker.commit()
        blocker.execute("BEGIN EXCLUSIVE")
    elif fault == "edit_lock":
        blocker = (config.MEMORY_DIR / ".lifecycle.lock").open("a+b")
        fcntl.flock(blocker, fcntl.LOCK_EX)
    else:
        from dream.memory import longterm
        def denied(**kwargs):
            raise PermissionError("fixture refused opening the memory lock")
        monkeypatch.setattr(longterm, "memory_edit_lock", denied)
    original = config.DB_PATH.read_bytes() if config.DB_PATH.exists() else None
    config.THREADS_FILE.write_text("original tasks")
    engine = Engine(provider="codex", model="fixture", workspace=tmp_path)
    try:
        start = time.monotonic()
        engine._open_memory()
        assert time.monotonic() - start < 2
        assert "Persistent memory is unavailable" in engine.memory_unavailable
        assert engine.store.db_path == ":memory:" and engine.tasks is None
        engine.working.log_turn("user", "offline turn")
        assert engine.store.session_turns(engine.session_id)[0]["content"] == "offline turn"
        assert "offline turn" in engine.working.log_path.read_text()
        assert await engine.consolidate() is None
        assert config.THREADS_FILE.read_text() == "original tasks"
        assert (config.DB_PATH.read_bytes() if config.DB_PATH.exists() else None) == original
        app = App.__new__(App)
        app.engine, app.renderer, app.bus = engine, Mock(), Mock()
        app._welcome()
        app._welcome()
        notes = [note for call in app.renderer.welcome.call_args_list for note in call.args[1]]
        assert notes.count(engine.memory_unavailable) == 1
        assert [call.args[0].data for call in app.bus.publish.call_args_list] == [engine.memory_unavailable]
    finally:
        if engine.store:
            engine.store.close()
        if blocker:
            blocker.close()


def test_healthy_startup_retains_persistent_memory(tmp_path):
    engine = Engine(provider="codex", model="fixture", workspace=tmp_path)
    engine._open_memory()
    try:
        assert not engine.memory_unavailable
        assert engine.tasks is not None
        assert engine.store.db_path == str(config.DB_PATH)
        assert engine.store.get_session(engine.session_id)["project"] == engine.project
        assert engine.store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        engine.store.close()
