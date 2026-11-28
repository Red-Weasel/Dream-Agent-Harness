"""The bot store (DREAM-300, A1): a bot's folder, its two texts with versions, its settings, the Keep / Revert check,
its read-only files/ and the environment its session is started with.

Everything lives under this test's tmp_path (the _isolate_bots fixture moves the bots root there); nothing starts a
process or a model, and nothing reads the owner's Dream data."""
import json
import os
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import dream.bots.store as bots_store
import dream.config as config
from dream.bots import paths
from dream.bots.store import (BOT_MD_MAX, ENGINES, MEMORY_MD_MAX, PERMISSIONS, PROVIDER, STAMP_FORMAT, VERSIONS_KEPT,
                              Bot, BotStore, StoreError, _saved_label, _version_label)
from dream.core import providers


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_root_moves_with_the_fixture(tmp_path, monkeypatch):
    assert paths.root() == tmp_path / "bots"
    for where in (paths.runner_discovery, paths.runner_lock, paths.routines_lock, paths.runner_settings):
        assert where().parent == tmp_path / "bots"
    assert paths.runner_discovery().name == ".runner.json" and paths.runner_settings().name == "settings.json"
    bot = BotStore().create(f"Fixture probe {os.getpid()}", "x", "claude")
    assert bot.home() == tmp_path / "bots" / bot.id and bot.home().is_dir()
    real = Path.home() / ".local" / "share" / "dream" / "bots"
    assert not (real / bot.id).exists()
    # The fallbacks are read at each call, never cached, and nothing is made under them.
    monkeypatch.delenv("DREAM_BOTS_ROOT")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert paths.root() == tmp_path / "xdg" / "dream" / "bots"
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert paths.root() == tmp_path / "home" / ".local" / "share" / "dream" / "bots"
    assert not (tmp_path / "xdg").exists() and not (tmp_path / "home").exists()
    assert paths.BOT_ID.fullmatch("scout-2") and not paths.BOT_ID.fullmatch("Scout") and not paths.BOT_ID.fullmatch("-a")
    assert not paths.BOT_ID.fullmatch("a" * 41)


def test_create_layout_and_modes(tmp_path):
    store = BotStore()
    text = "# Scout\nFind leads.  \n\n- as typed, no newline at the end"
    bot = store.create("  Scout  ", text, "grok")
    home = tmp_path / "bots" / "scout"
    assert bot.id == "scout" and bot.name == "Scout" and bot.home() == home
    assert bot.work() == home / "work" and bot.private_root() == home / "dream-root"
    assert mode(home) == 0o700
    for sub in ("work", "skills", ".versions", ".state"):
        assert mode(home / sub) == 0o700, sub
    assert mode(home / "files") == 0o555
    assert (home / "BOT.md").read_bytes() == text.encode()
    assert (home / "MEMORY.md").read_bytes() == b""
    for name in ("BOT.md", "MEMORY.md", "settings.json", ".state/saved.json"):
        assert mode(home / name) == 0o600, name
    assert (bot.engine, bot.permission, bot.picture, bot.can_save, bot.notify) == ("grok", "accept-edits", "spark", False, True)
    assert bot.model is None and bot.effort is None and bot.apps == [] and bot.resume == {} and bot.label == ""
    datetime.fromisoformat(bot.created)
    saved = json.loads((home / "settings.json").read_text())
    assert saved["id"] == "scout" and saved["canSave"] is False and saved["resume"] == {} and saved["engine"] == "grok"
    assert store.read(bot, "instructions") == text and store.read(bot, "memory") == ""
    assert store.versions(bot, "instructions") == [] and store.versions(bot, "memory") == []
    assert store.changed_outside(bot, "instructions") is None
    codex = store.create("Scout", "", "codex")
    assert codex.id == "scout-2" and codex.permission == "accept-edits" and store.read(codex, "instructions") == ""
    assert store.create("Scout!", "", "claude").id == "scout-3"
    assert store.create("  ***  ", "", "claude").id == "bot"
    assert store.create("x" * 60, "", "claude").id == "x" * 40
    assert store.create("x" * 60, "", "claude").id == "x" * 38 + "-2"
    assert sorted(b.id for b in store.list()) == sorted(["scout", "scout-2", "scout-3", "bot", "x" * 40, "x" * 38 + "-2"])
    assert store.get("scout-2") == codex and store.get("scout-2").home() == codex.home()
    assert store.problems == []
    for missing in ("nobody", "../scout", "Scout", ""):
        with pytest.raises(KeyError):
            store.get(missing)
    for bad in ("", "   ", "a" * 61, "two\nlines", "tab\there"):
        with pytest.raises(StoreError):
            store.create(bad, "", "claude")
    with pytest.raises(StoreError, match="engine"):
        store.create("Nope", "", "openai")
    with pytest.raises(StoreError, match="16,000"):
        store.create("Nope", "x" * (BOT_MD_MAX + 1), "claude")
    assert not (tmp_path / "bots" / "nope").exists()


def test_save_keeps_versions_undo_and_restore(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "v0", "claude")
    store.save(bot, "instructions", "v1")
    store.save(bot, "instructions", "v2")
    store.save(bot, "instructions", "v2")          # nothing changed: no version
    versions = store.versions(bot, "instructions")
    assert [v["text"] for v in versions] == ["v1", "v0"]
    assert all(set(v) == {"at", "stamp", "text"} for v in versions)
    assert versions[0]["stamp"] > versions[1]["stamp"]
    assert all(v["at"].startswith("Today, ") for v in versions)
    assert store.read(bot, "instructions") == "v2"
    assert mode(bot.home() / ".versions" / f"BOT.md.{versions[0]['stamp']}") == 0o600
    store.undo(bot, "instructions")
    assert store.read(bot, "instructions") == "v1"
    assert [v["text"] for v in store.versions(bot, "instructions")] == ["v2", "v1", "v0"]
    oldest = store.versions(bot, "instructions")[-1]["stamp"]
    store.restore(bot, "instructions", oldest)
    assert store.read(bot, "instructions") == "v0"
    assert [v["text"] for v in store.versions(bot, "instructions")] == ["v1", "v2", "v1", "v0"]
    assert store.changed_outside(bot, "instructions") is None
    for missing in ("nope", "../settings.json", "", oldest + "x"):
        with pytest.raises(StoreError):
            store.restore(bot, "instructions", missing)
    assert store.versions(bot, "memory") == []
    with pytest.raises(StoreError):
        store.undo(bot, "memory")
    with pytest.raises(StoreError):
        store.read(bot, "skills")
    # The caps name the limit and leave the file as it was.
    with pytest.raises(StoreError, match="16,000"):
        store.save(bot, "instructions", "x" * (BOT_MD_MAX + 1))
    with pytest.raises(StoreError, match="8,000"):
        store.save(bot, "memory", "x" * (MEMORY_MD_MAX + 1))
    assert store.read(bot, "instructions") == "v0" and store.read(bot, "memory") == ""
    store.save(bot, "instructions", "x" * BOT_MD_MAX)
    store.save(bot, "memory", "y" * MEMORY_MD_MAX)
    # Only the last VERSIONS_KEPT are kept, on disk too.
    for i in range(VERSIONS_KEPT + 5):
        store.save(bot, "instructions", f"t{i}")
    kept = store.versions(bot, "instructions")
    assert len(kept) == VERSIONS_KEPT and kept[0]["text"] == f"t{VERSIONS_KEPT + 3}" and kept[-1]["text"] == "t4"
    on_disk = [p.name for p in (bot.home() / ".versions").iterdir()]
    assert len([n for n in on_disk if n.startswith("BOT.md.")]) == VERSIONS_KEPT
    assert len([n for n in on_disk if n.startswith("MEMORY.md.")]) == 1    # the memory file's own versions are separate


def test_changed_outside_keep_and_revert(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "line one\nline two\n", "claude")
    assert store.changed_outside(bot, "instructions") is None and store.changed_outside(bot, "memory") is None
    (bot.home() / "BOT.md").write_text("line one\nline 2\n")
    change = store.changed_outside(bot, "instructions")
    assert change["file"] == "BOT.md" and change["current"] == "line one\nline 2\n"
    assert change["saved"] == "line one\nline two\n"
    assert "-line two" in change["diff"] and "+line 2" in change["diff"]
    assert store.changed_outside(bot, "memory") is None
    store.keep_outside(bot, "instructions")
    assert store.changed_outside(bot, "instructions") is None
    assert store.read(bot, "instructions") == "line one\nline 2\n"
    assert [v["text"] for v in store.versions(bot, "instructions")] == ["line one\nline two\n"]
    store.keep_outside(bot, "instructions")           # nothing pending: nothing happens
    assert [v["text"] for v in store.versions(bot, "instructions")] == ["line one\nline two\n"]
    (bot.home() / "BOT.md").write_text("gone wrong\n")
    assert store.changed_outside(bot, "instructions")["current"] == "gone wrong\n"
    store.revert_outside(bot, "instructions")
    assert (bot.home() / "BOT.md").read_text() == "line one\nline 2\n"
    assert store.changed_outside(bot, "instructions") is None
    assert [v["text"] for v in store.versions(bot, "instructions")][0] == "gone wrong\n"
    # A deleted file counts as changed, and Revert puts it back.
    (bot.home() / "BOT.md").unlink()
    assert store.changed_outside(bot, "instructions")["current"] == ""
    store.revert_outside(bot, "instructions")
    assert store.read(bot, "instructions") == "line one\nline 2\n"
    # An older folder without a hash record counts as unchanged; the next save of a file records it.
    (bot.home() / ".state" / "saved.json").unlink()
    (bot.home() / "BOT.md").write_text("edited by hand\n")
    assert store.changed_outside(bot, "instructions") is None
    store.save(bot, "memory", "- note\n")
    assert store.changed_outside(bot, "instructions") is None and store.changed_outside(bot, "memory") is None
    (bot.home() / "MEMORY.md").write_text("- other\n")
    assert store.changed_outside(bot, "memory")["file"] == "MEMORY.md"
    store.save(bot, "instructions", "edited by hand\n")
    (bot.home() / "BOT.md").write_text("and again\n")
    assert store.changed_outside(bot, "instructions")["saved"] == "edited by hand\n"
    # The diff is capped at 200 lines; the texts are whole.
    store.keep_outside(bot, "memory")
    (bot.home() / "MEMORY.md").write_text("".join(f"- {i}\n" for i in range(1000)))
    change = store.changed_outside(bot, "memory")
    assert len(change["diff"].splitlines()) <= 200 and change["current"].count("\n") == 1000


def test_a_check_from_another_store_waits_for_the_save_in_progress(tmp_path, monkeypatch):
    """The runner checks changed_outside (B4) while the bot's own session appends a memory line (A4) through its own
    BotStore. A save is two replaces, MEMORY.md and then its record in .state/saved.json; a check between them must
    wait for the bot's lock, never report the bot's own save as "Changed outside Bots"."""
    runner, child = BotStore(), BotStore()
    bot = runner.create("Scout", "", "claude")
    child.append_memory_line(bot, "first")
    in_window, checker_started = threading.Event(), threading.Event()
    real_write = bots_store.atomic_write

    def slow_write(path, text):
        real_write(path, text)
        if path.name == "MEMORY.md":          # replaced; its record is not written yet
            in_window.set()
            checker_started.wait(5)
            time.sleep(0.2)                   # the checker reaches the lock (or, without one, the files)
    monkeypatch.setattr(bots_store, "atomic_write", slow_write)
    seen = []

    def check():
        checker_started.set()
        seen.append(runner.changed_outside(bot, "memory"))
    writer = threading.Thread(target=child.append_memory_line, args=(bot, "second"))
    checker = threading.Thread(target=check)
    writer.start()
    assert in_window.wait(5)
    checker.start()
    writer.join(5)
    checker.join(5)
    assert not writer.is_alive() and not checker.is_alive()
    assert seen == [None]
    assert runner.read(bot, "memory") == "- first\n- second\n"
    # Polling the check while lines are appended from the other store: never a false report, no line lost.
    monkeypatch.setattr(bots_store, "atomic_write", real_write)
    stop, reports = threading.Event(), []

    def poll():
        while not stop.is_set():
            reports.append(runner.changed_outside(bot, "memory"))
    poller = threading.Thread(target=poll)
    poller.start()
    for i in range(40):
        child.append_memory_line(bot, f"note {i}")
    stop.set()
    poller.join(5)
    assert reports and all(report is None for report in reports)
    assert runner.read(bot, "memory") == "- first\n- second\n" + "".join(f"- note {i}\n" for i in range(40))
    assert (bot.home() / ".state" / "lock").exists() and mode(bot.home() / ".state" / "lock") == 0o600


def test_a_pending_outside_change_blocks_memory_lines_and_survives_a_save(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "v0", "claude")
    store.save(bot, "memory", "- the owner's important note\n")
    (bot.home() / "MEMORY.md").write_text("")                  # changed outside Bots: Revert would bring the note back
    assert store.changed_outside(bot, "memory")["saved"] == "- the owner's important note\n"
    # The bot's own memory save (A4) and the owner's Undo of a line wait for Keep or Revert; nothing changes.
    with pytest.raises(StoreError, match="Keep or Revert"):
        store.append_memory_line(bot, "a new note")
    with pytest.raises(StoreError, match="Keep or Revert"):
        store.remove_memory_line(bot, "the owner's important note")
    assert store.read(bot, "memory") == "" and [v["text"] for v in store.versions(bot, "memory")] == [""]
    assert store.changed_outside(bot, "memory")["saved"] == "- the owner's important note\n"
    # A save from the page over a pending change keeps the text Bots last saved, then the outside text, as versions.
    store.save(bot, "memory", "- typed over it\n")
    assert store.changed_outside(bot, "memory") is None
    assert [v["text"] for v in store.versions(bot, "memory")] == ["", "- the owner's important note\n", ""]
    assert store.append_memory_line(bot, "a new note") == "- a new note"
    assert store.read(bot, "memory") == "- typed over it\n- a new note\n"
    # Undo and restore go the same way: the saved text is never the only copy that gets overwritten.
    store.save(bot, "instructions", "v1")
    (bot.home() / "BOT.md").write_text("hand edit")
    store.undo(bot, "instructions")
    assert store.read(bot, "instructions") == "v0" and store.changed_outside(bot, "instructions") is None
    assert [v["text"] for v in store.versions(bot, "instructions")] == ["hand edit", "v1", "v0"]


def test_memory_lines(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "", "claude")
    assert store.saved_label(bot, "memory") == "Empty" and store.saved_label(bot, "instructions") == "Empty"
    assert store.append_memory_line(bot, "  Springfield is home base.  ") == "- Springfield is home base."
    assert store.read(bot, "memory") == "- Springfield is home base.\n"
    assert store.saved_label(bot, "memory") == "Saved just now"
    store.save(bot, "memory", "- no newline at the end")
    assert store.append_memory_line(bot, "Second") == "- Second"
    assert store.read(bot, "memory") == "- no newline at the end\n- Second\n"
    for bad in ("two\nlines", "cr\rhere", "x" * 301, "", "   "):
        with pytest.raises(StoreError):
            store.append_memory_line(bot, bad)
    assert store.append_memory_line(bot, "y" * 300) == "- " + "y" * 300
    assert store.remove_memory_line(bot, "Second") is True
    assert store.read(bot, "memory") == "- no newline at the end\n- " + "y" * 300 + "\n"
    assert store.remove_memory_line(bot, "Second") is False
    assert store.remove_memory_line(bot, "two\nlines") is False
    assert store.read(bot, "memory") == "- no newline at the end\n- " + "y" * 300 + "\n"
    texts = [v["text"] for v in store.versions(bot, "memory")]
    assert texts[0] == "- no newline at the end\n- Second\n- " + "y" * 300 + "\n"
    assert texts[-1] == "" and len(texts) == 5
    assert store.changed_outside(bot, "memory") is None
    store.save(bot, "memory", "x" * (MEMORY_MD_MAX - 10))
    with pytest.raises(StoreError, match="8,000"):
        store.append_memory_line(bot, "too much now")
    assert store.read(bot, "memory") == "x" * (MEMORY_MD_MAX - 10)


def test_saved_and_version_labels(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "text", "claude")
    assert store.saved_label(bot, "instructions") == "Saved just now"
    state = bot.home() / ".state" / "saved.json"

    def saved_ago(**delta):
        data = json.loads(state.read_text())
        data["BOT.md"]["at"] = (datetime.now(timezone.utc) - timedelta(**delta)).isoformat(timespec="seconds")
        state.write_text(json.dumps(data))
    saved_ago(minutes=2)
    assert store.saved_label(bot, "instructions") == "Saved 2 min ago"
    saved_ago(days=1)
    assert store.saved_label(bot, "instructions") == "Saved yesterday"
    state.unlink()                                                    # an older folder: the file's own time
    assert store.saved_label(bot, "instructions") == "Saved just now"
    noon = datetime(2026, 10, 15, 12, 0).astimezone()               # a Thursday, local time
    assert _saved_label(noon - timedelta(seconds=30), noon) == "Saved just now"
    assert _saved_label(noon - timedelta(minutes=59), noon) == "Saved 59 min ago"
    assert _saved_label(noon - timedelta(hours=1), noon) == "Saved 1 hour ago"
    assert _saved_label(noon - timedelta(hours=3), noon) == "Saved 3 hours ago"
    assert _saved_label(noon - timedelta(days=1), noon) == "Saved yesterday"
    assert _saved_label(noon - timedelta(days=3), noon) == "Saved Monday"
    assert _saved_label(noon - timedelta(days=6), noon) == "Saved Friday"
    assert _saved_label(noon - timedelta(days=7), noon) == "Saved Oct 8"
    assert _saved_label(noon - timedelta(days=400), noon) == "Saved Sep 10, 2025"
    assert _version_label(noon.replace(hour=9, minute=20), noon) == "Today, 9:20 AM"
    assert _version_label(noon.replace(hour=0, minute=5), noon) == "Today, 12:05 AM"
    assert _version_label(noon - timedelta(days=1) + timedelta(hours=4, minutes=2), noon) == "Yesterday, 4:02 PM"
    assert _version_label(noon - timedelta(days=3), noon) == "Monday, 12:00 PM"
    assert _version_label(noon - timedelta(days=12), noon) == "Oct 3, 12:00 PM"
    assert _version_label(noon - timedelta(days=400), noon) == "Sep 10, 2025, 12:00 PM"
    # The labels the page shows come from each version's stamp, in local time.
    yesterday = (datetime.now() - timedelta(days=1)).replace(hour=16, minute=2, second=0, microsecond=0)   # naive = local
    stamp = yesterday.astimezone(timezone.utc).strftime(STAMP_FORMAT)
    (bot.home() / ".versions" / f"BOT.md.{stamp}").write_text("older")
    (bot.home() / ".versions" / "BOT.md.not-a-stamp").write_text("ignored")
    store.save(bot, "instructions", "newer")
    labels = [(v["at"], v["text"]) for v in store.versions(bot, "instructions")]
    assert labels[1] == ("Yesterday, 4:02 PM", "older") and labels[0][1] == "text" and labels[0][0].startswith("Today, ")
    assert len(labels) == 2


def test_settings_are_validated_and_damaged_folders_are_skipped(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "", "codex")
    bot.label, bot.model, bot.effort, bot.apps = "Finds leads", "gpt-6", "high", ["browser", "files"]
    bot.can_save, bot.notify, bot.picture, bot.resume = True, False, "nova", {"codex": "thread-1"}
    saved = store.save_settings(bot)
    assert saved == bot and store.get("scout") == bot
    on_disk = json.loads((bot.home() / "settings.json").read_text())
    assert on_disk["canSave"] is True and on_disk["resume"] == {"codex": "thread-1"} and on_disk["label"] == "Finds leads"
    assert set(on_disk) == {"id", "name", "label", "engine", "model", "effort", "permission", "picture", "canSave", "notify",
                            "apps", "created", "resume"}
    for name, value in [("engine", "openai"), ("permission", "yes"), ("picture", "cat"),
                        ("apps", ["x"] * 33), ("apps", ["has space"]), ("apps", "browser"), ("model", "x" * 257),
                        ("effort", 3), ("name", ""), ("name", "a\nb"), ("notify", "yes"), ("can_save", 1),
                        ("created", "yesterday"), ("resume", ["codex"]), ("label", "a\nb")]:
        broken = Bot(**{**bot.__dict__, name: value})
        with pytest.raises(StoreError):
            store.save_settings(broken)
    assert store.get("scout") == bot                                   # nothing of that reached the disk
    with pytest.raises(KeyError):
        store.save_settings(Bot(**{**bot.__dict__, "id": "other"}))
    assert not (tmp_path / "bots" / "other").exists()
    # Unknown keys are dropped with a note; bad resume entries are dropped too; the rest loads.
    data = {**on_disk, "colour": "blue", "resume": {"codex": "thread-1", "openai": "x", "grok": 5}}
    (bot.home() / "settings.json").write_text(json.dumps(data))
    loaded = store.get("scout")
    assert loaded.resume == {"codex": "thread-1"} and loaded == bot
    assert any("colour" in p for p in store.problems)
    store.save_settings(loaded)
    assert "colour" not in json.loads((bot.home() / "settings.json").read_text())
    # Damaged folders never crash list(): skipped and reported.
    root = tmp_path / "bots"
    (root / "broken").mkdir()
    (root / "broken" / "settings.json").write_text("not json")
    (root / "no-settings").mkdir()
    (root / "wrong-level").mkdir()
    (root / "wrong-level" / "settings.json").write_text(json.dumps({**on_disk, "id": "wrong-level", "permission": "unrecognized"}))
    (root / "Caps").mkdir()
    (root / "renamed").mkdir()
    (root / "renamed" / "settings.json").write_text(json.dumps(on_disk))     # says "scout" inside
    (root / "settings.json").write_text("{}")                               # the runner's own file, not a bot
    (root / ".trash").mkdir()
    assert [b.id for b in store.list()] == ["scout"]
    assert len(store.problems) == 5 and all(p.split(":")[0] in {"broken", "no-settings", "wrong-level", "Caps", "renamed"}
                                            for p in store.problems)
    with pytest.raises(StoreError):
        store.get("broken")
    assert [b.id for b in store.list()] == ["scout"] and len(store.problems) == 5      # reset at each call
    # The list is by creation time, oldest first.
    bot.created = "2026-01-01T00:00:00+00:00"
    store.save_settings(bot)
    later = store.create("Alpha", "", "claude")
    assert [b.id for b in store.list()] == ["scout", "alpha"] and later.created > bot.created
    later.created = "2025-12-31T00:00:00+00:00"
    store.save_settings(later)
    assert [b.id for b in store.list()] == ["alpha", "scout"]


def test_files_are_read_only_on_disk(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "", "claude")
    folder = bot.home() / "files"
    assert store.files(bot) == []
    assert store.add_file(bot, "Ideal Client.md", b"# Ideal\n" * 300) == {"name": "Ideal Client.md", "size": "2 KB"}
    assert mode(folder / "Ideal Client.md") == 0o444 and mode(folder) == 0o555
    assert (folder / "Ideal Client.md").read_bytes() == b"# Ideal\n" * 300
    assert store.add_file(bot, "list-template.xlsx", bytes(18 * 1024))["size"] == "18 KB" and mode(folder) == 0o555
    assert store.add_file(bot, "Ideal Client.md", b"new")["size"] == "3 B"            # replaced in place
    assert (folder / "Ideal Client.md").read_bytes() == b"new" and mode(folder / "Ideal Client.md") == 0o444
    assert store.add_file(bot, "big.pdf", bytes(3 * 1024 * 1024))["size"] == "3.0 MB"
    assert [f["name"] for f in store.files(bot)] == ["Ideal Client.md", "big.pdf", "list-template.xlsx"]
    for bad in ("", ".hidden", "a/b", "../x", "..", "x" * 101, "nul\x00", "back\\slash", "tab\there"):
        with pytest.raises(StoreError):
            store.add_file(bot, bad, b"x")
    with pytest.raises(StoreError, match="50 MiB"):
        store.add_file(bot, "huge.bin", bytes(50 * 1024 * 1024 + 1))
    assert mode(folder) == 0o555 and not (folder / "huge.bin").exists()
    assert not any(p.name.startswith(".") for p in folder.iterdir())                 # no temp file left behind
    # A symlink inside files/ is neither listed nor followed.
    os.chmod(folder, 0o755)
    (folder / "link.md").symlink_to(bot.home() / "BOT.md")
    os.chmod(folder, 0o555)
    assert [f["name"] for f in store.files(bot)] == ["Ideal Client.md", "big.pdf", "list-template.xlsx"]
    store.remove_file(bot, "list-template.xlsx")
    assert [f["name"] for f in store.files(bot)] == ["Ideal Client.md", "big.pdf"] and mode(folder) == 0o555
    for missing in ("list-template.xlsx", "../BOT.md", ".hidden"):
        with pytest.raises(StoreError):
            store.remove_file(bot, missing)
    assert (bot.home() / "BOT.md").exists() and mode(folder) == 0o555


def test_delete_moves_and_duplicate_copies(tmp_path):
    store = BotStore()
    bot = store.create("Scout", "# Scout\n", "codex")
    store.save(bot, "memory", "- a note\n")
    store.add_file(bot, "Ideal Client.md", b"ideal")
    (bot.home() / "work" / "draft.md").write_text("wip")
    (bot.home() / ".state" / "pid.json").write_text("{}")
    skill = bot.home() / "skills" / "research"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# Research\n")
    (skill / "link").symlink_to(bot.home() / "BOT.md")
    bot.model, bot.resume, bot.can_save, bot.apps, bot.label = "gpt-6", {"codex": "thread-1"}, True, ["browser"], "Leads"
    bot.permission = "plan"
    store.save_settings(bot)
    copy = store.duplicate(bot.id, "Scout copy")
    assert (copy.id, copy.name, copy.engine, copy.model, copy.apps, copy.label) == \
        ("scout-copy", "Scout copy", "codex", "gpt-6", ["browser"], "Leads")
    # A duplicate is a new bot: memories off and the engine's first level, whatever the original had.
    assert copy.can_save is False and copy.permission == "accept-edits"
    assert copy.resume == {} and copy.created >= bot.created
    assert store.get("scout-copy") == copy
    grok = store.create("Grok bot", "", "grok")
    grok.permission, grok.can_save = "auto", True
    store.save_settings(grok)
    grok_copy = store.duplicate(grok.id, "Grok copy")
    assert (grok_copy.engine, grok_copy.permission, grok_copy.can_save) == ("grok", "accept-edits", False)
    assert store.get(grok.id).permission == "auto"                       # the original is untouched
    store.delete(grok.id)
    store.delete(grok_copy.id)
    assert store.read(copy, "instructions") == "# Scout\n" and store.read(copy, "memory") == "- a note\n"
    assert store.files(copy) == [{"name": "Ideal Client.md", "size": "5 B"}]
    assert mode(copy.home() / "files") == 0o555 and mode(copy.home() / "files" / "Ideal Client.md") == 0o444
    assert (copy.home() / "skills" / "research" / "SKILL.md").read_text() == "# Research\n"
    assert mode(copy.home() / "skills" / "research") == 0o700 and mode(copy.home() / "skills" / "research" / "SKILL.md") == 0o600
    assert not (copy.home() / "skills" / "research" / "link").exists()
    assert not (copy.home() / "work" / "draft.md").exists() and (copy.home() / "work").is_dir()
    assert not (copy.home() / ".state" / "pid.json").exists()
    assert store.versions(copy, "instructions") == [] and store.versions(copy, "memory") == []
    assert store.changed_outside(copy, "instructions") is None and store.changed_outside(copy, "memory") is None
    assert [b.id for b in store.list()] == ["scout", "scout-copy"]
    # Delete moves the folder into .trash; nothing is removed.
    store.delete(bot.id)
    assert not bot.home().exists()
    trash = [p for p in (tmp_path / "bots" / ".trash").iterdir() if p.name.startswith("scout-")]
    assert len(trash) == 1 and (trash[0] / "work" / "draft.md").read_text() == "wip"
    assert mode(tmp_path / "bots" / ".trash") == 0o700
    assert [b.id for b in store.list()] == ["scout-copy"] and store.problems == []
    for gone in ("scout", "../scout-copy", "Scout"):
        with pytest.raises(KeyError):
            store.delete(gone)
    with pytest.raises(KeyError):
        store.duplicate("scout", "Again")
    # The runner's check or a save for a bot that is gone raises KeyError and recreates nothing.
    for call in (lambda: store.changed_outside(bot, "memory"), lambda: store.save(bot, "instructions", "x"),
                 lambda: store.append_memory_line(bot, "x")):
        with pytest.raises(KeyError):
            call()
    assert not bot.home().exists()
    assert store.create("Scout", "", "claude").id == "scout"            # the id is free again
    store.delete("scout")
    assert len([p for p in (tmp_path / "bots" / ".trash").iterdir() if p.name.startswith("scout-")]) == 2


def test_explicit_root_wins_over_the_environment(tmp_path):
    store = BotStore(tmp_path / "elsewhere")
    bot = store.create("Scout", "hello", "claude")
    assert bot.home() == tmp_path / "elsewhere" / "scout" and bot.home().is_dir()
    assert store.get("scout").home() == bot.home() and store.list()[0].home() == bot.home()
    assert store.read(bot, "instructions") == "hello"
    assert bot.home().parent == tmp_path / "elsewhere"
    assert not (tmp_path / "bots").exists()
    assert BotStore().list() == []


@pytest.mark.parametrize('picture', ['ember','sage','frost','tempest','aurora','dusk'])
def test_additional_cloud_choice_persists_without_replacing_identity(picture):
    store = BotStore()
    bot = store.create('Cloud fixture','Keep this instruction.','claude')
    bot.picture = picture
    store.save_settings(bot)
    reloaded = store.get(bot.id)
    assert reloaded.id == bot.id and reloaded.picture == picture
    assert store.read(reloaded,'instructions') == 'Keep this instruction.'
