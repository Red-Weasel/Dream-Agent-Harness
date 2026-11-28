"""DREAM-686: whatever a test does with its own `monkeypatch`, the suite's redirects stay in force. A test that
called `monkeypatch.undo()` used to be handed the owner's real memory folder, database, logs, Bots folder and keyring
for the rest of its body."""
import os
import sys
from pathlib import Path

from dream import config

PATHS = ("MEMORY_DIR", "SEMANTIC_DIR", "PROCEDURAL_DIR", "EPISODIC_DIR", "MEMORY_INDEX_FILE", "IDENTITY_FILE",
         "THREADS_FILE", "INSTRUCTIONS_FILE", "DATA_DIR", "SESSIONS_DIR", "DB_PATH", "LOG_DIR")
REAL = Path(config.__file__).resolve().parents[1]


def inside(tmp_path):
    for name in PATHS:
        value = Path(getattr(config, name))
        assert tmp_path in value.parents, (name, value)
        assert REAL not in value.parents, (name, value)
    for name in ("XDG_STATE_HOME", "DREAM_BOTS_ROOT", "DREAM_EXTENSION_SETTINGS"):
        assert os.environ[name].startswith(str(tmp_path)), name
    from dream.core.signin import store as signin_store
    assert type(signin_store.default_store()).__name__ == "MemoryStore"
    assert "keyring" in sys.modules and sys.modules["keyring"] is None        # `import keyring` fails
    assert config.SEMANTIC_MEMORY is False or "--with-models" in sys.argv


def test_undoing_a_tests_own_patches_leaves_the_suites_redirects(monkeypatch, tmp_path):
    inside(tmp_path)
    redirected = config.MEMORY_DIR
    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path / "a-layout-of-this-tests-own")
    monkeypatch.setenv("DREAM_BOTS_ROOT", str(tmp_path / "other-bots"))
    assert config.MEMORY_DIR == tmp_path / "a-layout-of-this-tests-own"       # a test can still patch over them
    monkeypatch.undo()
    assert config.MEMORY_DIR == redirected                                     # back to the redirect, not the real one
    inside(tmp_path)
    monkeypatch.undo()                                                         # and again, with nothing left to undo
    inside(tmp_path)


def test_a_sync_after_an_undo_reads_this_tests_folder(monkeypatch, tmp_path):
    """The exact sequence that went wrong: undo, then the memory sync."""
    from dream.memory import longterm
    from dream.memory.store import MemoryStore
    monkeypatch.setattr(longterm, "boot_log", lambda line: None)
    monkeypatch.undo()
    store = MemoryStore(tmp_path / "m.db")
    try:
        counts = longterm.sync(store)
        assert counts["imported"] == 0 and store.all_memories(scope=None) == []
        assert (tmp_path / "memory" / "MEMORY.md").exists()
    finally:
        store.close()
