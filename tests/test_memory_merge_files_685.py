"""DREAM-685 and DREAM-688: a duplicate merge changes its rows and its Markdown files together, and stopping Dream
at any point in it loses nothing. Files win at the next start, so every case here ends by starting again (a fresh
database over the same files, or the same database synced) and reading what is there.

Synthetic vectors only: a memory's vector is chosen by a "GROUP-n" marker in its text."""
import os
import threading
import time

import numpy as np
import pytest

from dream import config
from dream.memory import longterm
from dream.memory.store import MemoryStore


class Embedder:
    dim = 8
    fingerprint = "fixture:8d"

    def available(self):
        return True

    def embed_document(self, text, title=None):
        vector = np.zeros(8, dtype="float32")
        vector[int(text.split("GROUP-")[1][0])] = 1.0
        return vector

    def embed_query(self, text):
        return self.embed_document("GROUP-0")


class Stopped(BaseException):
    """Dream closing at this exact point."""


@pytest.fixture
def store(tmp_path):
    result = MemoryStore(tmp_path / "m.db", embedder=Embedder())
    result.project = "alpha"
    yield result
    result.close()


def put(store, slug, body, salience=1.0, **more):
    return store.upsert_memory("semantic", slug.title(), body, slug=slug, salience=salience, project="alpha",
                               persist_markdown=True, **more)


def pair(store):
    put(store, "a", "[stated] GROUP-1 the editor is Helix.", salience=2.0)
    put(store, "b", "[stated] GROUP-1 the terminal is Kitty.")
    return config.MEMORY_DIR / "a.md", config.MEMORY_DIR / "b.md"


def started_again(tmp_path, name="again.db"):
    """What the next start sees: a database rebuilt from the files alone."""
    fresh = MemoryStore(tmp_path / name, embedder=Embedder())
    fresh.project = "alpha"
    longterm.sync(fresh)
    return fresh


def bodies(store):
    return {row["slug"]: row["body"] for row in store.all_memories(scope=None)}


def leftovers():
    """Staged or set-aside files a finished merge must never leave behind."""
    return sorted(p.name for p in config.MEMORY_DIR.iterdir() if p.name.startswith(".") and p.name != ".lifecycle.lock")


def merge(store):
    return store.merge_duplicates(threshold=0.9, persist_markdown=True)


def untouched(store, result, *files):
    assert (result.count, result.skipped, result.error) == (0, 1, "")
    assert set(bodies(store)) >= {"a", "b"} and "Kitty" not in bodies(store)["a"] and leftovers() == []
    return [f.read_bytes() for f in files]


# --- the merge itself ---------------------------------------------------------------------------------------------


def test_rows_and_files_change_together(store, tmp_path):
    a, b = pair(store)
    result = merge(store)
    assert (result.count, result.updated, result.deleted, result.error) == (1, ["a"], ["b"], "")
    assert not b.exists() and "Kitty" in a.read_text() and "Helix" in a.read_text() and leftovers() == []
    fresh = started_again(tmp_path)
    assert set(bodies(fresh)) == {"a"} and "Kitty" in bodies(fresh)["a"]
    assert longterm.sync(store)["updated"] == 0                       # the row already says what its file says
    fresh.close()


def test_the_survivors_file_is_rewritten_in_place_whatever_its_name(store, tmp_path):
    a, b = pair(store)
    named = a.with_name("A.md")
    a.rename(named)                                                    # slug `a`, with a hand-given file name
    result = merge(store)
    assert result.deleted == ["b"] and "Kitty" in named.read_text()
    assert not a.exists() and not b.exists()                           # one file for the memory, not two
    fresh = started_again(tmp_path)
    assert set(bodies(fresh)) == {"a"} and "Kitty" in bodies(fresh)["a"]
    fresh.close()


def test_a_file_with_a_hand_given_name_is_removed_with_its_memory(store, tmp_path):
    a, b = pair(store)
    named = b.with_name("B.md")
    b.rename(named)                                                    # slug `b`, as the sync reads it
    assert longterm.memory_file_map()["b"] == named
    result = merge(store)
    assert result.deleted == ["b"] and not named.exists()
    fresh = started_again(tmp_path)
    assert set(bodies(fresh)) == {"a"}                                 # it used to come back at every start
    fresh.close()


def test_the_database_only_merge_is_unchanged(store):
    a, b = pair(store)
    result = store.merge_duplicates(threshold=0.9)
    assert result.deleted == ["b"] and b.exists() and "Kitty" not in a.read_text()     # the caller mirrors, as before


def test_one_line_fields_are_compared_as_they_are_written(store):
    put(store, "a", "[stated] GROUP-1 the editor is Helix.", salience=2.0, description="Helix   as  the editor")
    put(store, "b", "[stated] GROUP-1 the terminal is Kitty.")
    a = config.MEMORY_DIR / "a.md"
    assert "description: Helix as the editor" in a.read_text()
    assert longterm.file_agrees(store.get_memory("a"), longterm.read_file(a)) is True
    a.write_text(a.read_text().replace("description: Helix as the editor", "description: Vim as the editor"))
    assert longterm.file_agrees(store.get_memory("a"), longterm.read_file(a)) is False      # a real edit is seen
    assert merge(store).skipped == 1


# --- stopping part-way --------------------------------------------------------------------------------------------


def test_stopping_after_the_merged_file_is_in_place_loses_nothing(store, tmp_path, monkeypatch):
    a, b = pair(store)
    publish = longterm.publish_staged

    def publish_then_stop(*given):
        publish(*given)
        raise Stopped

    monkeypatch.setattr(longterm, "publish_staged", publish_then_stop)
    with pytest.raises(Stopped):
        merge(store)
    monkeypatch.setattr(longterm, "publish_staged", publish)
    assert set(bodies(store)) == {"a", "b"} and "Kitty" not in bodies(store)["a"]     # the rows were not committed
    assert b.exists() and "Kitty" in a.read_text() and leftovers() == []
    longterm.sync(store)                                              # the next start: the files win
    assert "Kitty" in bodies(store)["a"] and "Kitty" in bodies(store)["b"]
    store.backfill_embeddings()
    again = merge(store)
    assert again.deleted == ["b"] and not b.exists()
    assert bodies(store)["a"].count("Kitty") == 1                     # merged again, nothing said twice
    fresh = started_again(tmp_path)
    assert set(bodies(fresh)) == {"a"}
    fresh.close()


def test_stopping_before_the_merged_file_is_in_place_changes_nothing(store, monkeypatch):
    a, b = pair(store)
    before = (a.read_bytes(), b.read_bytes())

    def stop(*given):
        raise Stopped

    monkeypatch.setattr(longterm, "publish_staged", stop)
    with pytest.raises(Stopped):
        merge(store)
    assert (a.read_bytes(), b.read_bytes()) == before and set(bodies(store)) == {"a", "b"}
    assert leftovers() == []                                          # the staged text was cleared away


def test_stopping_after_the_rows_are_committed_loses_nothing(store, tmp_path, monkeypatch):
    a, b = pair(store)
    remove = longterm.remove_merged_files

    def stop(held):
        raise Stopped

    monkeypatch.setattr(longterm, "remove_merged_files", stop)
    with pytest.raises(Stopped):
        merge(store)
    # Put back by hand. Never `monkeypatch.undo()` here: it would also undo this test's own stand-ins wholesale.
    monkeypatch.setattr(longterm, "remove_merged_files", remove)
    assert set(bodies(store)) == {"a"} and b.exists()                 # committed; the merged-away file is still there
    counts = longterm.sync(store)                                     # the next start reads it back
    assert counts["imported"] == 1 and counts["dropped"] == 0
    assert "Kitty" in bodies(store)["a"] and "Kitty" in bodies(store)["b"]
    store.backfill_embeddings()
    again = merge(store)
    assert again.deleted == ["b"] and not b.exists() and bodies(store)["a"].count("Kitty") == 1


def test_a_merged_file_whose_folder_did_not_sync_keeps_the_others(store, monkeypatch):
    """The real failure, at the real place: the rename happened, the directory sync after it did not."""
    a, b = pair(store)
    put(store, "c", "[stated] GROUP-2 first.", salience=2.0)
    put(store, "d", "[stated] GROUP-2 second.")
    sync_directory, calls = longterm._sync_directory, []

    def fails_once(path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError(5, "Input/output error")
        return sync_directory(path)

    monkeypatch.setattr(longterm, "_sync_directory", fails_once)
    result = merge(store)
    assert result.count == 1 and "durability is unconfirmed" in result.error      # the first cluster, then it stops
    survivor, gone = result.updated[0], result.deleted[0]
    assert (config.MEMORY_DIR / f"{gone}.md").exists()                # kept: a power cut cannot cost the fact
    assert gone not in bodies(store) and len(bodies(store)) == 3 and leftovers() == []
    assert longterm.file_agrees(store.get_memory(survivor), longterm.read_file(config.MEMORY_DIR / f"{survivor}.md"))


# --- other writers ------------------------------------------------------------------------------------------------


def test_a_save_under_a_merged_away_name_waits_for_the_merge_and_survives(store, tmp_path, monkeypatch):
    """The gap the old order had: the rows committed, and the file was unlinked by name later, whatever it then held.
    A second connection saves memory `b` again while the merge is between its commit and its file removal."""
    a, b = pair(store)
    other = MemoryStore(tmp_path / "m.db", embedder=Embedder())
    other.project = "alpha"
    remove, seen = longterm.remove_merged_files, {}

    def save():
        other.upsert_memory("semantic", "B", "[stated] GROUP-5 the shell is Fish.", slug="b", project="alpha",
                            persist_markdown=True)
        seen["saved"] = time.monotonic()

    def remove_while_another_saves(held):
        seen["worker"] = threading.Thread(target=save)
        seen["worker"].start()
        seen["worker"].join(0.4)
        seen["held_off"] = seen["worker"].is_alive()                  # by the memory edit lock the merge holds
        result = remove(held)
        seen["removed"] = time.monotonic()
        return result

    monkeypatch.setattr(longterm, "remove_merged_files", remove_while_another_saves)
    try:
        result = merge(store)
        seen["worker"].join(15)
        assert result.deleted == ["b"] and seen["held_off"] is True and seen["saved"] > seen["removed"]
        assert "Fish" in b.read_text() and leftovers() == []
        fresh = started_again(tmp_path)
        assert "Fish" in bodies(fresh)["b"] and "Kitty" in bodies(fresh)["a"]
        fresh.close()
    finally:
        seen["worker"].join(15)
        other.close()


def test_a_writer_outside_the_lock_that_lands_on_a_merged_away_name_is_never_removed(store, tmp_path, monkeypatch):
    a, b = pair(store)
    remove = longterm.remove_merged_files
    fresh_text = b.read_text().replace("the terminal is Kitty", "GROUP-5 the shell is Fish")

    def an_editor_saves_first(held):
        b.write_text(fresh_text)                                      # after the commit, before the removal
        return remove(held)

    monkeypatch.setattr(longterm, "remove_merged_files", an_editor_saves_first)
    result = merge(store)
    assert result.deleted == ["b"]                                    # the old `b` is merged away in the database
    assert b.read_text() == fresh_text and leftovers() == []          # and the new file is untouched, under its name
    fresh = started_again(tmp_path)
    assert "Fish" in bodies(fresh)["b"] and "Kitty" in bodies(fresh)["a"]
    fresh.close()


def test_an_edit_to_the_survivor_that_lands_during_the_merge_is_never_overwritten(store, monkeypatch):
    a, b = pair(store)
    stage = longterm.stage_markdown

    def an_editor_saves_meanwhile(path, text):
        staged = stage(path, text)
        a.write_text(a.read_text().replace("Helix", "Helix, corrected by hand"))
        return staged

    monkeypatch.setattr(longterm, "stage_markdown", an_editor_saves_meanwhile)
    result = merge(store)
    kept_a, kept_b = untouched(store, result, a, b)
    assert b"corrected by hand" in kept_a and b"Kitty" not in kept_a and b"Kitty" in kept_b


# --- members a merge must leave alone -----------------------------------------------------------------------------


def test_a_member_edited_by_hand_since_the_last_sync_waits(store):
    a, b = pair(store)
    b.write_text(b.read_text().replace("Kitty", "GROUP-1 Alacritty, corrected by hand"))
    before = (a.read_bytes(), b.read_bytes())
    result = merge(store)
    assert tuple(untouched(store, result, a, b)) == before
    longterm.sync(store)
    assert "Alacritty" in bodies(store)["b"]                           # the hand edit is the memory


def test_a_member_whose_file_was_deleted_is_not_brought_back_by_a_merge(store, tmp_path):
    """Studio deletes the file; the row stays until the next sync. Merging that row would restore the deleted text."""
    a, b = pair(store)
    b.unlink()
    result = merge(store)
    assert (result.count, result.skipped) == (0, 1) and "Kitty" not in a.read_text()
    fresh = started_again(tmp_path)
    assert set(bodies(fresh)) == {"a"} and "Kitty" not in bodies(fresh)["a"]
    fresh.close()


def test_two_files_claiming_one_memory_name_wait(store):
    a, b = pair(store)
    twin = b.with_name("B.md")
    twin.write_text(b.read_text().replace("Kitty", "Ghostty"))
    assert untouched(store, merge(store), a, b, twin)[2].count(b"Ghostty") == 1


def test_a_file_with_a_line_dream_would_not_write_back_waits(store):
    a, b = pair(store)
    b.write_text(b.read_text().replace("\nkind: ", "\nreviewed_by: the owner\nkind: ", 1))
    assert "reviewed_by: the owner" in b.read_text()
    assert longterm.file_agrees(store.get_memory("b"), longterm.read_file(b)) is True       # the sync sees no change
    assert b"reviewed_by: the owner" in untouched(store, merge(store), a, b)[1]


def test_a_symlinked_member_is_left_alone(store, tmp_path):
    a, b = pair(store)
    real = tmp_path / "elsewhere.md"
    b.rename(real)
    b.symlink_to(real)
    result = merge(store)
    assert (result.count, result.skipped) == (0, 1) and b.is_symlink() and real.exists()
    assert set(bodies(store)) == {"a", "b"}


# --- a file left set aside by an interruption ---------------------------------------------------------------------


def test_a_file_left_set_aside_becomes_a_memory_again_at_the_next_start(store):
    a, b = pair(store)
    aside = b.with_name(".b.md.merged")
    b.rename(aside)                                                    # stopped between the rename and the check
    counts = longterm.sync(store)
    assert counts["restored"] == 1 and b.exists() and leftovers() == []
    assert "Kitty" in bodies(store)["b"]


def test_a_set_aside_file_whose_name_is_taken_comes_back_under_a_free_name(store):
    a, b = pair(store)
    aside = b.with_name(".b.md.merged")
    aside.write_text(b.read_text().replace("Kitty", "GROUP-6 WezTerm, the older text"))
    held = b.read_bytes()
    counts = longterm.sync(store)
    recovered = b.with_name("b-recovered.md")
    assert counts["restored"] == 1 and b.read_bytes() == held and leftovers() == []
    assert "WezTerm" in recovered.read_text() and "WezTerm" in bodies(store)["b-recovered"]
    assert "Kitty" in bodies(store)["b"]                               # nothing hidden, nothing overwritten
    assert "restored" not in longterm.sync(store)                      # and it is done once


def test_a_give_back_that_was_cut_off_is_finished_and_other_names_are_not_touched(store):
    a, b = pair(store)
    aside = b.with_name(".b.md.merged")
    os.link(b, aside)                                                  # the name was given back; the removal was cut off
    reserved = b.with_name(".IDENTITY.md.merged")
    reserved.write_text("---\nname: identity\n---\n\nnot a merge's file\n")
    counts = longterm.sync(store)
    assert "restored" not in counts and b.exists() and not aside.exists()
    assert reserved.exists() and not (config.MEMORY_DIR / "IDENTITY.md").exists()
    assert set(bodies(store)) == {"a", "b"}


# --- DREAM-693: the survivor is displaced, checked, and only then replaced ---------------------------------------


def test_a_survivor_deleted_during_the_merge_stays_deleted(store, monkeypatch):
    a, b = pair(store)
    stage = longterm.stage_markdown

    def the_owner_deletes_it_meanwhile(path, text):
        staged = stage(path, text)
        a.unlink()
        return staged

    monkeypatch.setattr(longterm, "stage_markdown", the_owner_deletes_it_meanwhile)
    result = merge(store)
    assert (result.count, result.skipped, result.error) == (0, 1, "")
    assert not a.exists() and b.exists() and leftovers() == []         # not brought back, nothing left behind


def test_a_save_that_lands_as_the_survivor_is_replaced_is_the_one_kept(store, monkeypatch):
    """The last instant there is: after the survivor is set aside, before the merged text takes its name."""
    a, b = pair(store)
    link, landed = os.link, []
    newer = a.read_text().replace("Helix", "Helix, saved by an editor at that instant")

    def an_editor_saves_first(source, target, **more):
        if os.fspath(target) == os.fspath(a) and not landed:
            landed.append(1)
            a.write_text(newer)
        return link(source, target, **more)

    monkeypatch.setattr(longterm.os, "link", an_editor_saves_first)
    result = merge(store)
    monkeypatch.setattr(longterm.os, "link", link)
    assert (result.count, result.skipped) == (0, 1) and landed
    assert a.read_text() == newer and b.exists() and leftovers() == []
    assert set(bodies(store)) == {"a", "b"} and "Kitty" not in bodies(store)["a"]


def test_stopping_while_the_survivor_is_set_aside_is_put_right_at_the_next_start(store, monkeypatch):
    a, b = pair(store)
    link, before = os.link, a.read_bytes()

    def stop(source, target, **more):
        raise Stopped

    monkeypatch.setattr(longterm.os, "link", stop)
    with pytest.raises(Stopped):
        merge(store)
    monkeypatch.setattr(longterm.os, "link", link)
    aside = a.with_name(".a.md.merged")
    assert not a.exists() and aside.read_bytes() == before             # exactly where it was cut off
    counts = longterm.sync(store)
    assert counts["restored"] == 1 and a.read_bytes() == before and leftovers() == []
    assert set(bodies(store)) == {"a", "b"} and counts["dropped"] == 0


def test_staged_text_an_interruption_left_is_cleared_once_it_is_a_day_old(store):
    a, b = pair(store)
    old = a.with_name(".a.md.k3x9.tmp")
    fresh = a.with_name(".b.md.p0q1.tmp")
    other = a.with_name(".notes.tmp")                                  # not a name this code makes
    folder = a.with_name(".c.md.zz.tmp")
    for path in (old, fresh, other):
        path.write_text("staged")
    folder.mkdir()
    for path in (old, other, folder):
        os.utime(path, (time.time() - 90000, time.time() - 90000))
    longterm.sync(store)
    assert not old.exists() and fresh.exists() and other.exists() and folder.is_dir()


def test_a_frontmatter_line_that_is_not_a_field_waits(store):
    a, b = pair(store)
    b.write_text(b.read_text().replace("\nkind: ", "\n# checked by the owner in March\nkind: ", 1))
    assert longterm.file_agrees(store.get_memory("b"), longterm.read_file(b)) is True       # the sync sees no change
    assert b"# checked by the owner in March" in untouched(store, merge(store), a, b)[1]


def test_a_files_own_description_line_survives_the_merge(store):
    a, b = pair(store)
    derived = longterm.describe(store.get_memory("a"))
    assert derived and "description: \n" in a.read_text()
    a.write_text(a.read_text().replace("description: \n", f"description: {derived}\n", 1))
    assert longterm.file_agrees(store.get_memory("a"), longterm.read_file(a)) is True       # it says what is derived
    assert merge(store).deleted == ["b"]
    assert f"description: {derived}\n" in a.read_text() and "Kitty" in a.read_text()
    assert longterm.sync(store)["updated"] == 0


def test_a_description_the_row_holds_must_be_the_files_own_line(store):
    put(store, "a", "[stated] GROUP-1 the editor is Helix.", salience=2.0, description="The editor")
    put(store, "b", "[stated] GROUP-1 the terminal is Kitty.")
    a = config.MEMORY_DIR / "a.md"
    a.write_text(a.read_text().replace("description: The editor\n", "description: \n", 1))      # cleared by hand
    assert longterm.file_agrees(store.get_memory("a"), longterm.read_file(a)) is False
    assert merge(store).skipped == 1 and "description: \n" in a.read_text()


# --- DREAM-693: the start-up recovery ----------------------------------------------------------------------------


def test_a_recovered_name_fits_the_longest_memory_name(store):
    long = "x" * 60
    put(store, long, "[stated] GROUP-3 a memory with the longest name there is.")
    path = config.MEMORY_DIR / f"{long}.md"
    aside = path.with_name(f".{long}.md.merged")
    aside.write_text(path.read_text().replace("longest name there is", "longest name, the older text"))
    counts = longterm.sync(store)
    recovered = config.MEMORY_DIR / f"{'x' * 50}-recovered.md"
    assert counts["restored"] == 1 and recovered.is_file() and leftovers() == []
    assert "older text" in bodies(store)["x" * 50 + "-recovered"] and "older text" not in bodies(store)[long]


def test_a_give_back_cut_off_under_a_recovered_name_is_finished_not_repeated(store):
    a, b = pair(store)
    aside = b.with_name(".b.md.merged")
    aside.write_text(b.read_text().replace("Kitty", "GROUP-6 WezTerm"))
    recovered = b.with_name("b-recovered.md")
    os.link(aside, recovered)                                          # linked; the set-aside name not yet removed
    counts = longterm.sync(store)
    assert not aside.exists() and recovered.is_file() and not b.with_name("b-recovered-2.md").exists()
    assert "restored" not in counts and "WezTerm" in bodies(store)["b-recovered"]


def test_a_link_where_the_file_used_to_be_does_not_cost_the_file(store):
    a, b = pair(store)
    aside = b.with_name(".b.md.merged")
    b.rename(aside)
    b.symlink_to(aside)                                                # the old name is now a link to the set-aside file
    longterm.sync(store)
    kept = [path for path in config.MEMORY_DIR.glob("b*.md") if path.is_file() and not path.is_symlink()]
    assert len(kept) == 1 and "Kitty" in kept[0].read_text()           # a regular file still holds it
    assert "Kitty" in bodies(store)[kept[0].stem]
