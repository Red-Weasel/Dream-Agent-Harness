"""Synthetic vectors only: provenance, migration, and atomic index replacement."""
import threading

import numpy as np
import pytest

from dream import config
from dream.memory.store import MemoryStore


class FakeEmbedder:
    dim = 2
    def __init__(self, fingerprint="model-a:revision:prompts:2d"):
        self.fingerprint = fingerprint
        self.calls = []

    def available(self):
        return True

    def embed_document(self, text, title=None):
        self.calls.append(("document", text, title))
        return np.array([1, 0], dtype="float32")

    def embed_query(self, text):
        self.calls.append(("query", text))
        return np.array([1, 0], dtype="float32")


@pytest.fixture
def store(tmp_path):
    result = MemoryStore(tmp_path / "fixture.db", embedder=FakeEmbedder())
    yield result
    result.close()


def put(store, slug="one", body="retained source"):
    return store.upsert_memory("semantic", slug.title(), body, slug=slug)


def vector_ids(store):
    return store._vector_ids(np.array([1, 0], dtype="float32"), None, 20)


def test_query_document_and_chunk_prompt_routing(store, monkeypatch):
    monkeypatch.setattr(config, "CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(config, "CHUNK_SIZE", 8)
    put(store, body="first section second section")
    assert store.embedder.calls[0] == ("document", "first section second section", "One")
    assert all(c[0] == "document" and c[2] == "One" for c in store.embedder.calls)
    store.search_memories("first", bump=False)
    assert store.embedder.calls[-1] == ("query", "first")


def test_same_dimension_switch_excludes_all_old_consumers_and_preserves_source(store):
    put(store, "one")
    put(store, "two")
    assert store.linked_slugs("one") == ["two"]
    assert len(vector_ids(store)) == 2
    before = store.all_memories()
    store.embedder = FakeEmbedder("model-b:revision:prompts:2d")
    assert vector_ids(store) == []
    assert store.linked_slugs("one") == []
    assert store.merge_duplicates().count == 0
    assert store.find_conflicts() == []
    assert store.all_memories() == before
    assert store.search_memories("retained", bump=False)[0]["body"] == "retained source"
    assert store.backfill_embeddings() == 2
    assert store.backfill_embeddings() == 0
    assert len(vector_ids(store)) == 2
    assert store.all_memories() == before


def test_legacy_vectors_require_explicit_backfill(store):
    row = put(store)
    store._conn.execute("UPDATE memories SET embedding_fingerprint=NULL")
    store._conn.commit()
    assert vector_ids(store) == []
    assert store.get_memory(row["slug"])["body"] == row["body"]
    assert store.backfill_embeddings() == 1
    assert vector_ids(store) == [row["id"]]


def test_old_duck_typed_embedder_stays_compatible(store):
    class OldEmbedder:
        def available(self):
            return True

        def embed(self, text):
            return np.array([1, 0], dtype="float32")

    store.embedder = OldEmbedder()
    row = put(store)
    assert vector_ids(store) == [row["id"]]
    assert store.backfill_embeddings() == 0
    assert store.search_memories("unrelated", bump=False)[0]["slug"] == "one"
    store.embedder = FakeEmbedder()
    assert vector_ids(store) == []


def test_chunk_policy_switch_and_partial_chunks_rebuild(store, monkeypatch):
    monkeypatch.setattr(config, "CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(config, "CHUNK_SIZE", 8)
    put(store, body="alpha beta gamma delta epsilon")
    original = store._conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0]
    assert original > 1
    monkeypatch.setattr(config, "CHUNK_SIZE", 14)
    assert vector_ids(store) == []
    assert store.backfill_embeddings() == 1
    assert store._conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] < original
    store._conn.execute("DELETE FROM memory_chunks WHERE chunk_idx=0")
    store._conn.commit()
    assert store.backfill_embeddings() == 1
    assert store.backfill_embeddings() == 0
    store._conn.execute("UPDATE memory_chunks SET embedding_fingerprint='different-model'")
    store._conn.commit()
    assert store._load_vectors(None)[0] == [store.get_memory("one")["id"]]
    assert store.backfill_embeddings() == 1


@pytest.mark.parametrize("bad", [None, [float("nan"), 0], [0, 0], [[1, 0]], ["bad"], [1, 0, 0]])
def test_partial_or_malformed_chunk_never_installs_incomplete_index(store, monkeypatch, bad):
    monkeypatch.setattr(config, "CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(config, "CHUNK_SIZE", 8)
    store.upsert_memory("semantic", "One", "alpha beta gamma delta", embed=False)
    original = store.embedder.embed_document
    calls = 0

    def partial(text, title=None):
        nonlocal calls
        calls += 1
        return original(text, title) if calls == 1 else bad

    monkeypatch.setattr(store.embedder, "embed_document", partial)
    assert store.backfill_embeddings() == 0
    assert vector_ids(store) == []
    assert store._conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 0
    assert store.get_memory("one")["body"] == "alpha beta gamma delta"
    monkeypatch.setattr(store.embedder, "embed_document", original)
    assert store.backfill_embeddings() == 1


def test_readonly_old_schema_excludes_vectors_without_migration(tmp_path):
    path = tmp_path / "old.db"
    writable = MemoryStore(path, embedder=FakeEmbedder())
    put(writable)
    for table in ("memories", "memory_chunks", "memory_links"):
        writable._conn.execute(f"ALTER TABLE {table} DROP COLUMN embedding_fingerprint")
    writable._conn.commit()
    writable.close()
    before = path.read_bytes()
    readonly = MemoryStore(path, embedder=FakeEmbedder(), readonly=True)
    try:
        assert vector_ids(readonly) == []
        assert readonly.linked_slugs("one") == []
        assert readonly.search_memories("retained", bump=False)[0]["slug"] == "one"
        assert readonly.backfill_embeddings() == 0
        assert readonly.merge_duplicates().count == 0
        assert readonly.find_conflicts() == []
    finally:
        readonly.close()
    assert path.read_bytes() == before
    upgraded = MemoryStore(path, embedder=FakeEmbedder())
    try:
        assert upgraded.backfill_embeddings() == 1
        assert upgraded.get_memory("one")["body"] == "retained source"
    finally:
        upgraded.close()


def test_concurrent_model_backfill_never_mixes_spaces(tmp_path):
    path = tmp_path / "shared.db"
    first = MemoryStore(path, embedder=FakeEmbedder("a"))
    second = MemoryStore(path, embedder=FakeEmbedder("b"))
    try:
        put(first)
        assert vector_ids(second) == []
        assert second.backfill_embeddings() == 1
        assert vector_ids(first) == []
        assert first.backfill_embeddings() == 1
        assert vector_ids(second) == []
        assert len(vector_ids(first)) == 1
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("change", ["edit", "delete", "recreate", "model"])
def test_inflight_backfill_rechecks_other_store_source_and_model(tmp_path, change):
    path = tmp_path / "shared.db"
    first = MemoryStore(path, embedder=FakeEmbedder("a"))
    second = MemoryStore(path, embedder=FakeEmbedder("b"))
    first.upsert_memory("semantic", "One", "original", embed=False)
    original = first.embedder.embed_document

    def racing(text, title=None):
        if change in {"delete", "recreate"}:
            second.delete_memory("one")
        if change in {"edit", "recreate"}:
            second.upsert_memory("semantic", "One", "replacement", embed=False)
        if change == "model":
            first.embedder = FakeEmbedder("b")
        return original(text, title)

    first.embedder.embed_document = racing
    try:
        assert first.backfill_embeddings() == 0
        assert vector_ids(first) == []
        assert vector_ids(second) == []
    finally:
        first.close()
        second.close()


def test_ann_refreshes_after_other_store_replaces_same_count_vectors(store, monkeypatch):
    # hnswlib is optional; a tiny fake index records the vectors it receives.
    import sys
    from types import SimpleNamespace

    built = []

    class Index:
        def __init__(self, **kwargs):
            pass
        def init_index(self, **kwargs):
            pass
        def add_items(self, mat, labels):
            built.append(mat.copy())
        def set_ef(self, value):
            pass

    monkeypatch.setitem(sys.modules, "hnswlib", SimpleNamespace(Index=Index))
    monkeypatch.setattr(config, "ANN_THRESHOLD", 0)
    put(store)
    ids, mat = store._load_vectors(None)
    old = store._ensure_ann(ids, mat)
    other = MemoryStore(store.db_path, embedder=FakeEmbedder())
    try:
        other._conn.execute("UPDATE memories SET embedding=?", (np.array([0, 1], dtype="float32").tobytes(),))
        other._conn.commit()
        ids, mat = store._load_vectors(None)
        assert store._ensure_ann(ids, mat) is not old
        assert built[-1].tolist() == [[0, 1]]
    finally:
        other.close()


def test_mixed_spaces_never_autolink_or_merge_even_identical_vectors(store):
    put(store, "old")
    store.embedder = FakeEmbedder("new")
    current = put(store, "new")
    assert vector_ids(store) == [current["id"]]
    assert store.linked_slugs("new") == []
    assert store.merge_duplicates(threshold=0.9).count == 0
    assert store.find_conflicts() == []
    assert {m["slug"] for m in store.all_memories()} == {"old", "new"}


def test_malformed_persisted_vectors_recover_without_erasing_source(store, monkeypatch):
    monkeypatch.setattr(config, "CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(config, "CHUNK_SIZE", 8)
    put(store, body="alpha beta gamma delta")
    store._conn.execute("UPDATE memories SET embedding=?", (b"broken",))
    store._conn.execute("UPDATE memory_chunks SET embedding=?", (b"bad",))
    store._conn.commit()
    assert vector_ids(store) == []
    assert store.backfill_embeddings() == 1
    assert store.backfill_embeddings() == 0
    assert store.get_memory("one")["body"] == "alpha beta gamma delta"


def test_simultaneous_backfills_install_whole_provenanced_sets(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(config, "CHUNK_SIZE", 8)
    path = tmp_path / "shared.db"
    first = MemoryStore(path, embedder=FakeEmbedder("a"))
    second = MemoryStore(path, embedder=FakeEmbedder("b"))
    first.upsert_memory("semantic", "One", "alpha beta gamma delta", embed=False)
    barrier = threading.Barrier(2)
    failures = []
    counts = []
    for store in (first, second):
        original = store.embedder.embed_document

        def synchronized(text, title=None, original=original):
            if text == "alpha beta gamma delta":
                barrier.wait(timeout=5)
            return original(text, title)

        store.embedder.embed_document = synchronized

    def fill(store):
        try:
            counts.append(store.backfill_embeddings())
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=fill, args=(s,)) for s in (first, second)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
        assert not any(t.is_alive() for t in threads)
        assert not failures
        assert counts == [1, 1]
        fingerprints = {r[0] for r in first._conn.execute(
            "SELECT embedding_fingerprint FROM memories UNION SELECT embedding_fingerprint FROM memory_chunks"
        )}
        assert len(fingerprints) == 1
        assert sorted([len(vector_ids(first)), len(vector_ids(second))]) == [0, 1]
    finally:
        first.close()
        second.close()


def test_reindex_preserves_sessions_notes_manual_links_and_memory_content(store):
    store.start_session("history", title="Original session")
    store.add_turn("history", "user", "Original turn")
    store.add_note("history", "Original note")
    put(store, "one", "original [[two]]")
    put(store, "two", "other content")
    tables = ("sessions", "turns", "working_notes")
    before = {table: [tuple(r) for r in store._conn.execute(f"SELECT * FROM {table}")]
              for table in tables}
    memories = store.all_memories()
    store.embedder = FakeEmbedder("different-model")
    assert store.linked_slugs("one") == ["two"]  # source-authored link survives
    assert store.backfill_embeddings() == 2
    assert store.all_memories() == memories
    assert before == {table: [tuple(r) for r in store._conn.execute(f"SELECT * FROM {table}")]
                      for table in tables}


def test_wrong_dimension_blob_does_not_disable_healthy_vectors_and_rebuilds(store):
    healthy = put(store, "healthy")
    broken = put(store, "broken")
    store._conn.execute("UPDATE memories SET embedding=? WHERE id=?",
                        (np.array([1, 0, 0], dtype="float32").tobytes(), broken["id"]))
    store._conn.commit()
    assert vector_ids(store) == [healthy["id"]]
    assert store.backfill_embeddings() == 1
    assert store.backfill_embeddings() == 0
    assert len(vector_ids(store)) == 2


def test_active_paraphrase_recall_respects_lifecycle_scope_time_kind_and_no_writes(store):
    store.project = "alpha"
    store.upsert_memory("semantic", "Diet", "Vegetarian meals", slug="diet", project="alpha",
                        created_at="2026-10-01T00:00:00+00:00")
    store.upsert_memory("semantic", "Other workspace", "Private plans", slug="private", project="beta")
    store.upsert_memory("semantic", "Expired", "Expired fact", slug="expired", project="alpha",
                        lifecycle={"version": 1, "expires_at": "2020-01-01T00:00:00Z"})
    store.upsert_memory("semantic", "Invalidated", "Old fact", slug="invalid", project="alpha",
                        lifecycle={"version": 1, "invalidated_at": "2020-01-01T00:00:00Z"})
    store.upsert_memory("procedural", "Procedure", "Run a script", slug="procedure", project="alpha")
    store.upsert_memory("semantic", "Too old", "Distant event", slug="old", project="alpha",
                        created_at="2000-01-01T00:00:00+00:00")
    store.upsert_memory("semantic", "Damaged lifecycle", "Broken metadata", slug="quarantine", project="alpha")
    store._conn.execute("UPDATE memories SET lifecycle_error='invalid source' WHERE slug='quarantine'")
    store._conn.commit()
    before = store._conn.total_changes
    hits = store.search_active_memories("food restrictions", kind="semantic", since="2026-01-01")
    assert [r["slug"] for r in hits] == ["diet"]
    assert store.embedder.calls[-1] == ("query", "food restrictions")
    assert store.search_active_memories("food restrictions", max_bytes=1) == []
    assert store.search_active_memories("food restrictions", until="1999-12-31") == []
    assert store._conn.total_changes == before


def test_active_semantic_abstention_and_unavailable_keyword_fallback(store, monkeypatch):
    put(store, "diet", "Vegetarian meals")
    monkeypatch.setattr(store.embedder, "embed_query", lambda text: np.array([0, 1], dtype="float32"))
    assert store.search_active_memories("orbital mechanics") == []
    assert [r["slug"] for r in store.search_active_memories("vegetarian")] == ["diet"]
    monkeypatch.setattr(store.embedder, "available", lambda: False)
    assert store.search_active_memories("food restrictions") == []
    assert [r["slug"] for r in store.search_active_memories("vegetarian")] == ["diet"]


def test_active_query_runs_without_db_lock_and_model_switch_discards_old_query(store):
    put(store, "diet", "Vegetarian meals")
    original = store.embedder.embed_query

    def racing(text):
        assert not store._lock._is_owned()
        store.embedder = FakeEmbedder("new-model")
        store.backfill_embeddings()
        return original(text)

    store.embedder.embed_query = racing
    assert store.search_active_memories("food restrictions") == []


def test_active_alternatives_honor_explicit_no_bump_and_limit(store):
    for i in range(5):
        put(store, f"diet-{i}", "Vegetarian meals")
    before = store._conn.total_changes
    hits = store.search_memories_with_alternatives(
        "food restrictions", ["dinner preferences"], active=True, bump=False, limit=2,
    )
    assert len(hits) == 2
    assert store._conn.total_changes == before
    assert all(row["access_count"] == 0 for row in store.all_memories())


def test_corrupt_vector_does_not_poison_autolink_or_duplicate_comparison(store):
    put(store, "broken", "Original broken record")
    put(store, "healthy", "Shared fact")
    store._conn.execute("UPDATE memories SET embedding=? WHERE slug='broken'",
                        (np.array([1, 0, 0], dtype="float32").tobytes(),))
    store._conn.commit()
    put(store, "new", "Shared fact")
    assert store.linked_slugs("new") == ["healthy"]
    assert store.merge_duplicates(threshold=0.99).count == 1
    assert store.get_memory("broken")["body"] == "Original broken record"
    assert len(store.all_memories()) == 2
