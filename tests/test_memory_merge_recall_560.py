"""Memory safety at session end and in recall (DREAM-558 and DREAM-560, from the Codex audit).

Synthetic vectors only: no embedding model is loaded. A memory's vector is chosen by a "GROUP-n" marker in its
text, so memories of one group are exact duplicates to the merge and memories of different groups are unrelated.
"""
import sqlite3

import numpy as np
import pytest

from dream.memory.store import MemoryStore

GONE = {"version": 1, "invalidated_at": "2020-01-01T00:00:00+00:00"}
EXPIRED = {"version": 1, "expires_at": "2020-01-01T00:00:00+00:00"}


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


@pytest.fixture
def store(tmp_path):
    result = MemoryStore(tmp_path / "m.db", embedder=Embedder())
    result.project = "alpha"
    yield result
    result.close()


def put(store, slug, body, salience=1.0, project="alpha", **more):
    return store.upsert_memory("semantic", slug.title(), body, slug=slug, salience=salience, project=project, **more)


def body_of(store, slug):
    memory = store.get_memory(slug)
    return memory and memory["body"]


def test_duplicates_in_this_project_merge_as_before(store):
    put(store, "a", "GROUP-1 the owner likes short replies. one.", salience=2.0)
    put(store, "b", "GROUP-1 the owner likes short replies. two.")
    put(store, "other", "GROUP-2 the sky is blue.")
    result = store.merge_duplicates(threshold=0.9)
    assert (result.count, result.updated, result.deleted, result.skipped, result.error) == (1, ["a"], ["b"], 0, "")
    assert "one." in body_of(store, "a") and "two." in body_of(store, "a") and body_of(store, "b") is None
    assert body_of(store, "other") == "GROUP-2 the sky is blue."


def test_another_projects_duplicates_are_left_to_that_project(store):
    put(store, "b1", "GROUP-1 beta deploys on Fridays. one.", project="beta", reassign=True)
    put(store, "b2", "GROUP-1 beta deploys on Fridays. two.", project="beta", reassign=True)
    before = (body_of(store, "b1"), body_of(store, "b2"))
    result = store.merge_duplicates(threshold=0.9)                 # a session of project alpha ends
    assert result.count == 0 and (body_of(store, "b1"), body_of(store, "b2")) == before
    assert store.merge_duplicates(threshold=0.9, scope=("beta",)).count == 1     # beta's own session merges them


def test_an_invalidated_memory_never_absorbs_or_joins_its_valid_duplicate(store):
    put(store, "old", "GROUP-1 the server is on port 8080.", salience=5.0, lifecycle=GONE)
    put(store, "new", "GROUP-1 the server is on port 9090.")
    result = store.merge_duplicates(threshold=0.9)
    assert result.count == 0
    assert body_of(store, "old") == "GROUP-1 the server is on port 8080."      # the valid fact was not folded into it
    assert body_of(store, "new") == "GROUP-1 the server is on port 9090."      # and did not take the old text in


def test_a_memory_that_will_expire_does_not_merge(store):
    put(store, "temp", "GROUP-1 the build machine is borrowed.", lifecycle={"version": 1, "expires_at": "2999-01-01T00:00:00+00:00"})
    put(store, "keep", "GROUP-1 the build machine is fast.")
    assert store.merge_duplicates(threshold=0.9).count == 0


def test_a_memory_named_as_a_replacement_is_not_merged_away(store):
    put(store, "first", "GROUP-3 the old plan.", lifecycle={"version": 1, "superseded_by": "target"})
    put(store, "target", "GROUP-1 the current plan. A.", salience=1.0)
    put(store, "twin", "GROUP-1 the current plan. B.", salience=2.0)        # would win, and delete `target`
    assert store.merge_duplicates(threshold=0.9).count == 0
    assert body_of(store, "target") == "GROUP-1 the current plan. A."


def test_a_memory_another_session_updated_meanwhile_is_not_overwritten_or_deleted(store, tmp_path, monkeypatch):
    put(store, "a", "GROUP-1 the owner likes short replies. one.", salience=2.0)
    put(store, "b", "GROUP-1 the owner likes short replies. two.")
    other = MemoryStore(tmp_path / "m.db")                           # another Dream session on the same database
    other.project = "alpha"
    clusters = store._similarity_clusters

    def then_the_other_session_writes(rows, threshold):
        found = clusters(rows, threshold)
        other.upsert_memory("semantic", "B", "GROUP-1 the owner now wants long replies.", slug="b", embed=False)
        return found

    monkeypatch.setattr(store, "_similarity_clusters", then_the_other_session_writes)
    result = store.merge_duplicates(threshold=0.9)
    other.close()
    assert (result.count, result.updated, result.deleted, result.skipped) == (0, [], [], 1)
    assert body_of(store, "b") == "GROUP-1 the owner now wants long replies."      # the update survived
    assert body_of(store, "a") == "GROUP-1 the owner likes short replies. one."     # nothing stale was written


def test_the_survivor_updated_by_another_session_meanwhile_is_not_overwritten(store, tmp_path, monkeypatch):
    put(store, "a", "GROUP-1 the owner likes short replies. one.", salience=2.0)
    put(store, "b", "GROUP-1 the owner likes short replies. two.")
    other = MemoryStore(tmp_path / "m.db")
    other.project = "alpha"
    clusters = store._similarity_clusters

    def then_the_other_session_writes(rows, threshold):
        found = clusters(rows, threshold)
        other.upsert_memory("semantic", "A", "GROUP-1 the survivor was rewritten elsewhere.", slug="a", embed=False)
        return found

    monkeypatch.setattr(store, "_similarity_clusters", then_the_other_session_writes)
    result = store.merge_duplicates(threshold=0.9)
    other.close()
    assert (result.count, result.skipped) == (0, 1)
    assert body_of(store, "a") == "GROUP-1 the survivor was rewritten elsewhere."
    assert body_of(store, "b") == "GROUP-1 the owner likes short replies. two."     # and its duplicate was not removed


def test_a_cluster_that_fails_part_way_is_not_half_merged(store, monkeypatch):
    """DREAM-563: the survivor used to be committed before the others were removed, one transaction each."""
    put(store, "a", "GROUP-1 three of a kind. one.", salience=3.0)
    put(store, "b", "GROUP-1 three of a kind. two.", salience=2.0)
    put(store, "c", "GROUP-1 three of a kind. three.")
    delete, calls = store._delete_row, []

    def second_removal_fails(mid, slug):
        calls.append(slug)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return delete(mid, slug)

    monkeypatch.setattr(store, "_delete_row", second_removal_fails)
    result = store.merge_duplicates(threshold=0.9)
    assert (result.count, result.updated, result.deleted) == (0, [], []) and "disk I/O error" in result.error
    assert body_of(store, "a") == "GROUP-1 three of a kind. one."                   # nothing of it was kept
    assert body_of(store, "b") == "GROUP-1 three of a kind. two."
    assert body_of(store, "c") == "GROUP-1 three of a kind. three."
    monkeypatch.setattr(store, "_delete_row", delete)
    again = store.merge_duplicates(threshold=0.9)                                    # and it merges whole next time
    assert (again.updated, sorted(again.deleted)) == (["a"], ["b", "c"])
    assert all(piece in body_of(store, "a") for piece in ("one.", "two.", "three."))


def test_a_member_named_as_a_replacement_after_it_was_read_is_not_merged_away(store, tmp_path, monkeypatch):
    put(store, "target", "GROUP-1 the current plan. A.")
    put(store, "twin", "GROUP-1 the current plan. B.", salience=2.0)
    put(store, "first", "GROUP-3 the old plan.")
    other = MemoryStore(tmp_path / "m.db")
    other.project = "alpha"
    clusters = store._similarity_clusters

    def then_another_session_supersedes(rows, threshold):
        found = clusters(rows, threshold)
        other.upsert_memory("semantic", "First", "GROUP-3 the old plan.", slug="first", embed=False,
                            lifecycle={"version": 1, "superseded_by": "target"})
        return found

    monkeypatch.setattr(store, "_similarity_clusters", then_another_session_supersedes)
    result = store.merge_duplicates(threshold=0.9)
    other.close()
    assert (result.count, result.skipped) == (0, 1)
    assert body_of(store, "target") == "GROUP-1 the current plan. A."


def test_what_merged_before_an_error_is_still_reported(store, monkeypatch):
    put(store, "a", "GROUP-1 first pair. one.", salience=2.0)
    put(store, "b", "GROUP-1 first pair. two.")
    put(store, "c", "GROUP-2 second pair. one.", salience=2.0)
    put(store, "d", "GROUP-2 second pair. two.")
    apply, calls = store._apply_merge, []

    def second_one_fails(*given):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        return apply(*given)

    monkeypatch.setattr(store, "_apply_merge", second_one_fails)
    result = store.merge_duplicates(threshold=0.9)
    assert result.count == 1 and len(result.updated) == 1 and len(result.deleted) == 1     # the caller mirrors these
    assert "database is locked" in result.error


# --- active recall (DREAM-558) ---

def cedar(store, slug, **more):
    return store.upsert_memory("semantic", "Cedar endpoint", "[stated] Cedar endpoint is port 8080.", slug=slug,
                               project="alpha", embed=False, **more)


def test_many_expired_records_ranked_first_no_longer_hide_the_valid_one(tmp_path):
    store = MemoryStore(tmp_path / "r.db")
    for i in range(70):
        cedar(store, f"old-{i}", salience=5.0, lifecycle=EXPIRED)
    cedar(store, "current", salience=0.1)
    found = store.search_active_memories("cedar", scope=("alpha",))
    store.close()
    assert [row["slug"] for row in found] == ["current"]


def test_a_record_that_is_not_returned_does_not_use_the_byte_allowance(tmp_path):
    store = MemoryStore(tmp_path / "r.db")
    for i in range(3):
        store.upsert_memory("semantic", "Cedar notes", "cedar " + "x" * 3000, slug=f"old-{i}", project="alpha",
                            embed=False, salience=5.0, lifecycle=EXPIRED)
    store.upsert_memory("semantic", "Cedar notes", "cedar " + "y" * 3000, slug="current", project="alpha",
                        embed=False, salience=0.1)
    found = store.search_active_memories("cedar", scope=("alpha",), max_bytes=5000)
    store.close()
    assert [row["slug"] for row in found] == ["current"]


def test_recall_by_meaning_alone_is_not_hidden_by_expired_records_either(tmp_path):
    """DREAM-563: no word of the question is in any memory, so only the vectors can find it."""
    store = MemoryStore(tmp_path / "v.db", embedder=Embedder())
    for i in range(70):
        store.upsert_memory("semantic", f"Old {i}", "GROUP-0 the port was 8080.", slug=f"old-{i}", project="alpha",
                            lifecycle=EXPIRED)
    store.upsert_memory("semantic", "Current", "GROUP-0 the port is 9090.", slug="current", project="alpha")
    found = store.search_active_memories("zzqx", scope=("alpha",))
    store.close()
    assert [row["slug"] for row in found] == ["current"]

