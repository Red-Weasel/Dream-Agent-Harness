"""DREAM-665, DREAM-669: the local embedding model computes on a bounded number of threads that follows how busy
the machine is: the setting on a quiet machine, fewer as other work takes the processors, one when all are taken."""
import os
import sys
import types

import numpy as np
import pytest

from dream import config
from dream.memory import embeddings
from dream.memory.embeddings import Embedder, embed_thread_count


class Torch(types.ModuleType):
    def __init__(self, threads):
        super().__init__('torch')
        self.threads, self.set_calls = threads, []

    def get_num_threads(self):
        return self.threads

    def set_num_threads(self, value):
        self.set_calls.append(value)
        self.threads = value


@pytest.fixture(autouse=True)
def machine(monkeypatch):
    """A 20-processor machine whose load the test sets; nothing remembered from another test."""
    state = {'load': 0.0}
    monkeypatch.setattr(os, 'getloadavg', lambda: (state['load'], 0.0, 0.0))
    monkeypatch.setattr(embeddings, '_usable_cpus', lambda: 20)
    monkeypatch.setattr(Embedder, '_torch_default', None)
    return state


@pytest.mark.parametrize('raw,expected', [(None, 8), ('', 8), ('3', 3), ('0', 0), ('256', 256), ('-1', 8),
                                           ('257', 8), ('many', 8), ('4.5', 8)])
def test_the_setting_is_a_whole_number_of_threads_or_the_default(raw, expected):
    assert config._embed_threads({} if raw is None else {'DREAM_EMBED_THREADS': raw}) == expected


@pytest.mark.parametrize('ceiling,load,cpus,expected', [
    (8, 0.0, 20, 8), (8, 11.9, 20, 8), (8, 12.1, 20, 7), (8, 17.2, 20, 2), (8, 19.0, 20, 1), (8, 33.0, 20, 1),
    (8, 0.0, 4, 4), (8, 3.5, 4, 1), (2, 0.0, 20, 2), (1, 0.0, 20, 1), (0, 0.0, 20, 1), (8, 0.0, 1, 1)])
def test_fewer_threads_as_other_work_takes_the_processors_and_never_fewer_than_one(ceiling, load, cpus, expected):
    assert embed_thread_count(ceiling, load, cpus) == expected


def test_a_machine_that_cannot_say_how_busy_it_is_gets_the_setting(monkeypatch):
    def unknown():
        raise OSError('no load average here')
    monkeypatch.setattr(os, 'getloadavg', unknown)
    assert embed_thread_count(8) == 8
    monkeypatch.setattr(os, 'getloadavg', lambda: (float('nan'), 0, 0))
    assert embed_thread_count(8) == 8
    monkeypatch.setattr(os, 'getloadavg', lambda: (float('inf'), 0, 0))
    assert embed_thread_count(8) == 8


def test_a_system_without_a_load_average_uses_the_setting_within_what_it_may_use(monkeypatch):
    monkeypatch.delattr(os, 'getloadavg')
    assert embed_thread_count(8) == 8 and embed_thread_count(8, cpus=2) == 2
    monkeypatch.setattr(embeddings, '_usable_cpus', lambda: 3)
    assert embed_thread_count(8) == 3


def test_usable_processors_follow_affinity_and_a_containers_quota(tmp_path, monkeypatch):
    monkeypatch.undo()                                       # the real function, not this file's 20-processor stand-in
    monkeypatch.setattr(os, 'sched_getaffinity', lambda pid: set(range(6)), raising=False)
    quota = tmp_path / 'cpu.max'
    assert embeddings._usable_cpus(str(tmp_path / 'missing')) == 6
    for text, expected in (('max 100000', 6), ('200000 100000', 2), ('50000 100000', 1), ('900000 100000', 6),
                           ('junk', 6), ('0 0', 6), ('', 6)):
        quota.write_text(text)
        assert embeddings._usable_cpus(str(quota)) == expected, text
    monkeypatch.delattr(os, 'sched_getaffinity')
    monkeypatch.setattr(os, 'cpu_count', lambda: 12)
    assert embeddings._usable_cpus(str(tmp_path / 'missing')) == 12
    assert embed_thread_count(8, load=0.0) == 8 and embed_thread_count(16, load=9.5) == 2


@pytest.mark.parametrize('current,setting,calls', [(20, 8, [8]), (8, 8, []), (4, 8, []), (20, 0, []), (20, 'x', []),
                                                    (20, True, []), (20, -3, [])])
def test_on_a_quiet_machine_the_count_is_the_setting_and_never_above_pytorchs_own(monkeypatch, current, setting, calls):
    torch = Torch(current)
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setattr(config, 'EMBED_THREADS', setting)
    Embedder._bound_threads()
    assert torch.set_calls == calls


def test_the_count_follows_the_load_down_and_back_up(monkeypatch, machine):
    torch = Torch(20)
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setattr(config, 'EMBED_THREADS', 8)
    seen = []
    for load in (0.0, 17.5, 33.0, 33.0, 15.0, 2.0):
        machine['load'] = load
        Embedder._bound_threads()
        seen.append(torch.threads)
    assert seen == [8, 2, 1, 1, 5, 8] and torch.set_calls == [8, 2, 1, 5, 8]
    small = Torch(4)                                         # PyTorch itself runs on 4 here: never raised past it
    monkeypatch.setitem(sys.modules, 'torch', small)
    monkeypatch.setattr(Embedder, '_torch_default', None)
    for load in (33.0, 0.0):
        machine['load'] = load
        Embedder._bound_threads()
    assert small.set_calls == [1, 4]


def test_loading_and_every_encode_set_the_count_and_a_broken_torch_never_fails_them(monkeypatch, machine):
    class Loaded:
        def __init__(self, name, **options):
            self.options = options
            self.threads_at_load = getattr(sys.modules['torch'], 'threads', None)    # bounded before the build
            self.threads_at_encode = []

        def encode(self, texts, **kw):
            self.threads_at_encode.append(getattr(sys.modules['torch'], 'threads', None))
            return np.tile(np.eye(1, 768, dtype='float32'), (len(texts), 1))

    fake = types.ModuleType('sentence_transformers')
    fake.SentenceTransformer = Loaded
    monkeypatch.setitem(sys.modules, 'sentence_transformers', fake)
    torch = Torch(20)
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setattr(config, 'EMBED_THREADS', 8)
    embedder = Embedder('google/embeddinggemma-2')
    assert embedder.available() and embedder._model.threads_at_load == 8
    assert embedder.embed_documents(['a', 'b'], titles=['x', 'y']).shape == (2, 768)
    machine['load'] = 40.0                                   # the owner's other work takes every processor
    assert embedder.embed_query('q').shape == (768,)
    machine['load'] = 1.0
    assert embedder.embed_query('q').shape == (768,)
    assert embedder._model.threads_at_encode == [8, 8, 1, 8]          # the load-time probe, then the three encodes
    assert embeddings.embed_thread_count(8) == 8

    broken = types.ModuleType('torch')                       # no thread functions at all
    monkeypatch.setitem(sys.modules, 'torch', broken)
    other = Embedder('google/embeddinggemma-2')
    assert other.available() and other.embed_documents(['a'], titles=['x']).shape == (1, 768)
