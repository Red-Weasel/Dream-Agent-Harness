"""DREAM-666, DREAM-668, DREAM-676: a tool search never waits long on the embedding model. The index is read or
built on a background thread; a search that cannot have it yet, or cannot get the query embedded in time, answers
None (word matching); the next search uses the finished index; stuck searches do not pile up threads."""
import threading
import time

import numpy as np
import pytest

from dream.core import tool_retrieval
from dream.core.tool_retrieval import BUILD_CHUNK, INDEX_PREFIX, INDEX_SUFFIX, ToolRetriever, shared_retriever

GATES = []


@pytest.fixture(autouse=True)
def every_gate_is_released():
    """Whatever a test does, no worker of it is left waiting: its gates open and its threads end before the next."""
    yield
    for gate in GATES:
        gate.set()
    GATES.clear()
    deadline = time.monotonic() + 20
    mine = [t for t in threading.enumerate() if t.name in ('dream-tool-index', 'dream-tool-query')]
    for worker in mine:
        worker.join(max(0.0, deadline - time.monotonic()))
    assert not [t.name for t in mine if t.is_alive()], 'a worker of this test outlived it'


class Model:
    fingerprint = 'fixture-model'
    persistent_index = True
    index_width = 2

    def __init__(self, gate=None, fail=0, query_gate=None):
        self.calls, self.gate, self.fail, self.threads = [], gate, fail, set()
        self.entered, self.query_gate, self.queries = threading.Semaphore(0), query_gate, 0
        self.asking = threading.Semaphore(0)
        GATES.extend(g for g in (gate, query_gate) if g is not None)

    def embed_documents(self, texts, *, titles):
        self.calls.append(len(texts))
        self.threads.add(threading.current_thread().name)
        self.entered.release()
        if self.gate is not None:
            self.gate.wait(30)
        if self.fail:
            self.fail -= 1
            return None
        return np.array([[1., 0.] if title == 'zz_edit' else [0., 1.] for title in titles], dtype='float32')

    def embed_query(self, text):
        self.queries += 1
        self.asking.release()
        if self.query_gate is not None:
            self.query_gate.wait(30)
        return np.array([1., 0.], dtype='float32')


def catalog(count=2):
    return [{'function': {'name': 'zz_edit' if i == 0 else f'zz_tool_{i}', 'description': f'Tool number {i}.'}}
            for i in range(count)]


def names(found):
    return [s['function']['name'] for s in found]


def settle(retriever):
    deadline = time.monotonic() + 20
    while (retriever._builds or any(w.is_alive() for w in retriever._queries.values())) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not retriever._builds


def test_a_slow_build_does_not_hold_the_search_and_the_next_search_uses_it(tmp_path):
    gate = threading.Event()
    retriever, model = ToolRetriever(index_dir=tmp_path), Model(gate)
    assert retriever.rank(catalog(), 'change text', model, wait=0.05) is None      # not ready: word matching for now
    assert model.entered.acquire(timeout=20)                                       # the build is inside the model
    assert retriever.rank(catalog(), 'change text', model, wait=0.05) is None      # the same build, not a second one
    assert model.calls == [2] and len(retriever._builds) == 1 and model.queries == 0
    assert not list(tmp_path.glob(INDEX_PREFIX + '*' + INDEX_SUFFIX))
    gate.set()
    settle(retriever)
    assert names(retriever.rank(catalog(), 'change text', model)) == ['zz_edit', 'zz_tool_1']
    assert model.calls == [2] and len(list(tmp_path.glob(INDEX_PREFIX + '*' + INDEX_SUFFIX))) == 1
    assert model.threads == {'dream-tool-index'}                                   # never on the caller's thread
    fresh = Model()
    assert names(ToolRetriever(index_dir=tmp_path).rank(catalog(), 'change text', fresh)) == ['zz_edit', 'zz_tool_1']
    assert fresh.calls == []                                                       # the saved index, read back


def test_the_saved_index_is_read_off_the_callers_thread_and_never_under_its_lock(tmp_path, monkeypatch):
    first = ToolRetriever(index_dir=tmp_path)
    assert first.rank(catalog(), 'change text', Model())
    reader, seen = ToolRetriever(index_dir=tmp_path), []
    real = ToolRetriever._read_index

    def watched(path, rows, width, np):
        seen.append((threading.current_thread().name, reader._lock.acquire(timeout=5)))    # the caller is not holding it
        if seen[-1][1]:
            reader._lock.release()
        return real(path, rows, width, np)
    monkeypatch.setattr(ToolRetriever, '_read_index', staticmethod(watched))
    fresh = Model()
    assert names(reader.rank(catalog(), 'change text', fresh)) == ['zz_edit', 'zz_tool_1'] and fresh.calls == []
    assert seen == [('dream-tool-index', True)]              # on the build thread, with the retriever's lock free


def test_the_production_deadline_is_the_one_a_plain_search_uses(monkeypatch):
    gate = threading.Event()
    retriever, model = ToolRetriever(), Model(gate)
    monkeypatch.setattr(tool_retrieval, 'BUILD_WAIT_SECONDS', 0.05)
    for odd in (None, -1, True, 'soon'):                      # anything that is not a wait falls back to the setting
        started = time.monotonic()
        assert retriever.rank(catalog(), 'change text', model, wait=odd) is None
        assert time.monotonic() - started < 5
    gate.set()
    settle(retriever)
    assert 0 < tool_retrieval.QUERY_WAIT_SECONDS <= 5


def test_a_quick_build_still_ranks_the_first_search_and_is_saved_before_it_returns(tmp_path):
    retriever, model = ToolRetriever(index_dir=tmp_path), Model()
    assert names(retriever.rank(catalog(), 'change text', model)) == ['zz_edit', 'zz_tool_1']
    assert len(list(tmp_path.glob(INDEX_PREFIX + '*' + INDEX_SUFFIX))) == 1 and not retriever._builds


def test_a_held_model_answers_none_at_once_and_searches_do_not_pile_up_threads(monkeypatch):
    held = threading.Event()
    retriever, model = ToolRetriever(), Model(query_gate=held)
    monkeypatch.setattr(tool_retrieval, 'QUERY_WAIT_SECONDS', 0.05)
    assert names(retriever.rank(catalog(), 'change text', Model())) == ['zz_edit', 'zz_tool_1']   # the index is warm
    settle(retriever)
    started = time.monotonic()
    assert retriever.rank(catalog(), 'change text', model, wait=0.05) is None      # index ready, the model is held
    assert time.monotonic() - started < 5                                          # the first held query: bounded
    assert model.asking.acquire(timeout=20) and model.calls == [] and model.queries == 1
    before = sum(t.name == 'dream-tool-query' for t in threading.enumerate())
    for _ in range(25):                                                            # the conversation keeps searching
        started = time.monotonic()
        assert retriever.rank(catalog(), 'change text', model, wait=5) is None
        assert time.monotonic() - started < 1                                      # at once: no wait behind the held one
    assert model.queries == 1 and sum(t.name == 'dream-tool-query' for t in threading.enumerate()) == before == 1
    held.set()
    settle(retriever)
    assert names(retriever.rank(catalog(), 'change text', model)) == ['zz_edit', 'zz_tool_1']

    class Broken(Model):
        def embed_query(self, text):
            raise RuntimeError('model fell over')
    settle(retriever)
    assert retriever.rank(catalog(), 'change text', Broken()) is None


def test_the_model_is_given_a_few_one_liners_at_a_time_and_ranks_by_their_text():
    retriever, model = ToolRetriever(), Model()
    count = BUILD_CHUNK * 2 + 5
    found = retriever.rank(catalog(count), 'change text', model, limit=count)
    assert names(found)[0] == 'zz_edit' and len(found) == count
    assert model.calls == [BUILD_CHUNK, BUILD_CHUNK, 5]

    class Reads(Model):
        fingerprint = 'reads-text'

        def embed_documents(self, texts, *, titles):
            return np.array([[1., 0.] if 'orbit' in text else [0., 1.] for text in texts], dtype='float32')
    tools = [{'function': {'name': 'zz_a', 'description': 'Lists files.'}},
             {'function': {'name': 'zz_b', 'description': 'Finds the closest point of an orbit.'}}]
    settle(retriever)
    assert names(retriever.rank(tools, 'perigee', Reads())) == ['zz_b', 'zz_a']     # the text decides, not the title


def test_a_failed_build_answers_none_and_the_next_search_tries_again():
    retriever, model = ToolRetriever(), Model(fail=1)
    assert retriever.rank(catalog(), 'change text', model) is None and not retriever._builds
    assert names(retriever.rank(catalog(), 'change text', model)) == ['zz_edit', 'zz_tool_1'] and model.calls == [2, 2]

    class Broken(Model):
        def embed_documents(self, texts, *, titles):
            raise RuntimeError('model fell over')
    assert retriever.rank(catalog(3), 'change text', Broken()) is None and not retriever._builds

    class Ragged(Model):
        def embed_documents(self, texts, *, titles):
            return np.zeros((len(texts) + 1, 2), dtype='float32')
    assert retriever.rank(catalog(4), 'change text', Ragged()) is None


def test_a_thread_that_cannot_start_leaves_nothing_registered(monkeypatch):
    retriever, model = ToolRetriever(), Model()
    real = threading.Thread.start

    def refuse(self):
        if self.name in ('dream-tool-index', 'dream-tool-query'):
            raise RuntimeError("can't start new thread")
        return real(self)
    monkeypatch.setattr(threading.Thread, 'start', refuse)
    started = time.monotonic()
    assert retriever.rank(catalog(), 'change text', model, wait=30) is None
    assert time.monotonic() - started < 5 and not retriever._builds and not tool_retrieval._LIVE
    monkeypatch.setattr(threading.Thread, 'start', real)
    assert names(retriever.rank(catalog(), 'change text', model)) == ['zz_edit', 'zz_tool_1']
    monkeypatch.setattr(threading.Thread, 'start', refuse)                         # the index is ready; the query cannot start
    settle(retriever)
    assert retriever.rank(catalog(), 'change text', model, wait=30) is None and not retriever._queries


def test_two_catalogues_build_apart_and_many_searches_share_one_build():
    gate = threading.Event()
    retriever, model = ToolRetriever(), Model(gate)
    results = []
    workers = [threading.Thread(target=lambda: results.append(retriever.rank(catalog(), 'q', model, wait=20)))
               for _ in range(6)]
    for worker in workers:
        worker.start()
    assert model.entered.acquire(timeout=20)                  # the first catalogue's build is inside the model
    assert retriever.rank(catalog(3), 'q', model, wait=0.01) is None and len(retriever._builds) == 2
    gate.set()
    for worker in workers:
        worker.join(20)
    settle(retriever)
    assert len(results) == 6 and sorted(model.calls) == [2, 3]                     # one build per catalogue
    ranked = [found for found in results if found is not None]                     # one query at a time: the rest fell back
    assert ranked and all(names(found) == ['zz_edit', 'zz_tool_1'] for found in ranked)


def test_a_stuck_model_object_does_not_hold_up_a_healthy_one_with_the_same_fingerprint():
    gate = threading.Event()
    retriever, stuck, healthy = ToolRetriever(), Model(gate), Model()
    assert retriever.rank(catalog(), 'q', stuck, wait=0.05) is None
    assert stuck.entered.acquire(timeout=20)
    assert names(retriever.rank(catalog(), 'q', healthy, wait=20)) == ['zz_edit', 'zz_tool_1']
    assert healthy.calls == [2] and len(retriever._builds) == 1                    # its own build; the stuck one waits on


def test_one_retriever_is_shared_per_index_folder(tmp_path):
    assert shared_retriever(tmp_path) is shared_retriever(tmp_path) is shared_retriever(str(tmp_path))
    assert shared_retriever(tmp_path / 'other') is not shared_retriever(tmp_path)
    assert shared_retriever() is shared_retriever(None) and shared_retriever()._index_dir is None
    first, model = shared_retriever(tmp_path), Model()
    assert names(first.rank(catalog(), 'q', model)) == ['zz_edit', 'zz_tool_1']
    settle(first)
    assert names(shared_retriever(tmp_path).rank(catalog(), 'q', model)) == ['zz_edit', 'zz_tool_1'] and model.calls == [2]


def test_closing_stops_a_build_between_chunks_and_starts_no_new_one():
    gate = threading.Event()
    retriever, model = ToolRetriever(), Model(gate)
    assert retriever.rank(catalog(BUILD_CHUNK * 3), 'q', model, wait=0.05) is None
    assert model.entered.acquire(timeout=20)
    closer = threading.Thread(target=tool_retrieval._shutdown, args=(20,))
    closer.start()
    deadline = time.monotonic() + 20
    while not tool_retrieval._STOP.is_set() and time.monotonic() < deadline:
        time.sleep(0.005)
    gate.set()
    closer.join(20)
    assert not closer.is_alive() and not retriever._builds and not tool_retrieval._LIVE
    assert model.calls == [BUILD_CHUNK]                                            # stopped before the second chunk
    assert retriever.rank(catalog(), 'q', Model()) is None                         # closing: no new work
