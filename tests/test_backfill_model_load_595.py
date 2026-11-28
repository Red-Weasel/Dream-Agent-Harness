"""DREAM-595: starting an engine must not load the embedding model when no memory needs a vector.

Synthetic vectors only. The stand-in embedder is shaped like the real one: its policy fingerprint is known at
once, its model (and so its vector size) only after a load, and it counts those loads.
"""
import numpy as np
import pytest

from dream.memory.store import MemoryStore


class LazyEmbedder:
    def __init__(self, fingerprint="model-a:revision:prompts:2d"):
        self.fingerprint = fingerprint
        self.dim = None
        self.loads = 0
        self.embedded = []

    def _ensure(self):
        if self.dim is None:
            self.loads += 1
            self.dim = 2

    def available(self):
        self._ensure()
        return True

    def embed_document(self, text, title=None):
        self._ensure()
        self.embedded.append(text)
        return np.array([1, 0], dtype="float32")

    def embed_query(self, text):
        self._ensure()
        return np.array([1, 0], dtype="float32")


def started(path, fingerprint="model-a:revision:prompts:2d"):
    """The store as a newly started engine has it: same database, a model that is not loaded yet."""
    return MemoryStore(path, embedder=LazyEmbedder(fingerprint))


def put(store, slug, body, **kwargs):
    return store.upsert_memory("semantic", slug.title(), body, slug=slug, **kwargs)


def stored_vectors(store):
    return {r["slug"]: (r["embedding"], r["embedding_fingerprint"])
            for r in store._conn.execute("SELECT slug, embedding, embedding_fingerprint FROM memories")}


def test_a_start_with_every_vector_in_place_does_not_load_the_model(tmp_path):
    path = tmp_path / "fixture.db"
    first = started(path)
    put(first, "one", "retained source")
    put(first, "two", "other source")
    before = stored_vectors(first)
    first.close()

    store = started(path)
    try:
        assert store.backfill_embeddings() == 0
        assert store.embedder.loads == 0, "the model was loaded although nothing needed a vector"
        assert store.embedder.embedded == []
        assert stored_vectors(store) == before
    finally:
        store.close()


def test_an_empty_store_does_not_load_the_model(tmp_path):
    store = started(tmp_path / "fixture.db")
    try:
        assert store.backfill_embeddings() == 0
        assert store.embedder.loads == 0
    finally:
        store.close()


def test_the_model_loads_for_a_missing_vector_and_only_that_row_is_embedded(tmp_path):
    path = tmp_path / "fixture.db"
    first = started(path)
    put(first, "one", "retained source")
    put(first, "two", "saved without a vector", embed=False)
    kept = stored_vectors(first)["one"]
    first.close()

    store = started(path)
    try:
        assert store.backfill_embeddings() == 1
        assert store.embedder.loads == 1
        assert store.embedder.embedded == ["saved without a vector"]
        assert stored_vectors(store)["one"] == kept
        assert stored_vectors(store)["two"][0] is not None
    finally:
        store.close()

    again = started(path)
    try:
        assert again.backfill_embeddings() == 0
        assert again.embedder.loads == 0
    finally:
        again.close()


def test_vectors_from_another_policy_are_rebuilt_once_and_then_left_alone(tmp_path):
    path = tmp_path / "fixture.db"
    first = started(path)
    put(first, "one", "retained source")
    put(first, "two", "other source")
    first.close()

    switched = started(path, "model-b:revision:prompts:2d")
    try:
        assert switched.backfill_embeddings() == 2
        assert switched.embedder.loads == 1
        assert sorted(switched.embedder.embedded) == ["other source", "retained source"]
    finally:
        switched.close()

    again = started(path, "model-b:revision:prompts:2d")
    try:
        assert again.backfill_embeddings() == 0
        assert again.embedder.loads == 0
    finally:
        again.close()


@pytest.mark.parametrize("another_row_missing", [False, True])
def test_a_wrong_size_vector_is_still_rebuilt_at_the_next_start(tmp_path, another_row_missing):
    path = tmp_path / "fixture.db"
    first = started(path)
    put(first, "healthy", "retained source")
    broken = put(first, "broken", "damaged vector")
    if another_row_missing:
        put(first, "missing", "saved without a vector", embed=False)
    first._conn.execute("UPDATE memories SET embedding=? WHERE id=?",
                        (np.array([1, 0, 0], dtype="float32").tobytes(), broken["id"]))
    first._conn.commit()
    first.close()

    store = started(path)
    try:
        # Which of two sizes is the damaged one is only known once the model is loaded; it is loaded for that.
        expected = ["damaged vector", "saved without a vector"] if another_row_missing else ["damaged vector"]
        assert store.backfill_embeddings() == len(expected)
        assert store.embedder.loads == 1
        assert sorted(store.embedder.embedded) == expected
    finally:
        store.close()

    again = started(path)
    try:
        assert again.backfill_embeddings() == 0
        assert again.embedder.loads == 0
    finally:
        again.close()
