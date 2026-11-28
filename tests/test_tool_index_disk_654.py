"""DREAM-654: the tool-search index is kept on disk for a pinned embedding model; anything that is not a whole
index of exactly the right shape is rebuilt, never trusted; writers do not collide; memory stays capped."""
import hashlib
import json
import os
import threading

import numpy as np
import pytest

from dream.core import tool_retrieval
from dream.core.tool_retrieval import (INDEX_FILES_KEPT, INDEX_PREFIX, INDEX_SUFFIX, MEMORY_INDEXES, ROWS_PREFIX,
                                       ToolRetriever)
from dream.memory.embeddings import Embedder


class Model:
    fingerprint = 'fixture-model'
    persistent_index = True
    index_width = 2

    def __init__(self):
        self.batches = 0

    def embed_documents(self, texts, *, titles):
        self.batches += 1
        return np.array([[1., 0.] if title == 'edit' else [0., 1.] for title in titles], dtype='float32')

    def embed_query(self, text):
        return np.array([1., 0.], dtype='float32')


def catalog(description='d'):
    return [{'function': {'name': 'edit', 'description': description}},
            {'function': {'name': 'read', 'description': description}}]


def names(found):
    return [s['function']['name'] for s in found]


def indexes(folder):
    return sorted(folder.glob(INDEX_PREFIX + '*' + INDEX_SUFFIX))


def without_rows(folder):
    """DREAM-692 also remembers one vector per tool line. These tests are about the index file alone: with the
    rows out of the way, only the model can rebuild, so a call to it proves the bad file was not trusted."""
    for rows in folder.glob(ROWS_PREFIX + '*' + INDEX_SUFFIX):
        rows.unlink()
    return folder


def packed(array, name, **lies):
    payload = np.asarray(array, dtype='<f4').tobytes()
    header = {'rows': array.shape[0], 'width': array.shape[1], 'name': name,
              'sha256': hashlib.sha256(payload).hexdigest(), **lies}
    return json.dumps(header).encode() + b'\n' + payload


def test_a_second_conversation_reads_the_saved_index_instead_of_embedding_again(tmp_path):
    first, model = ToolRetriever(index_dir=tmp_path), Model()
    assert names(first.rank(catalog(), 'change text', model)) == ['edit', 'read']
    assert model.batches == 1 and len(indexes(tmp_path)) == 1
    later, fresh = ToolRetriever(index_dir=tmp_path), Model()            # a new conversation process
    assert names(later.rank(catalog(), 'change text', fresh)) == ['edit', 'read']
    assert fresh.batches == 0
    assert later.rank(catalog('changed'), 'change text', fresh) and fresh.batches == 1     # tools changed: rebuilt
    other = Model()
    other.fingerprint = 'another-model'
    assert later.rank(catalog(), 'change text', other) and other.batches == 1             # model changed: rebuilt


def test_every_kind_of_bad_file_is_a_miss_that_is_rebuilt(tmp_path):
    ToolRetriever(index_dir=tmp_path).rank(catalog(), 'change text', Model())
    saved, = indexes(tmp_path)
    good = saved.read_bytes()
    right = np.array([[1., 0.], [0., 1.]], dtype='float32')
    assert good == packed(right, saved.name)
    numpy_file = tmp_path / 'array.bin'
    with open(numpy_file, 'wb') as out:
        np.save(out, right)
    swapped = np.array([[0., 1.], [1., 0.]], dtype='float32')            # a whole index, built for other tools
    damages = [b'', b'not an index', good[:len(good) // 2], good + b'x', numpy_file.read_bytes(),
               packed(np.ones((5, 2), dtype='float32'), saved.name),     # another catalogue's row count
               packed(np.ones((2, 3), dtype='float32'), saved.name),     # another model's width
               packed(right, saved.name, rows=1 << 40),                  # a header that lies about its size
               packed(right, saved.name, width=3),                       # or about its width alone
               packed(right, saved.name, sha256='0' * 64),               # numbers that are not the ones hashed
               packed(swapped, INDEX_PREFIX + '0' * 40 + INDEX_SUFFIX),  # copied here from another index's name
               packed(np.array([[np.nan, 0.], [0., 1.]], dtype='float32'), saved.name),
               packed(np.zeros((2, 2), dtype='float32'), saved.name),    # finite, but not the model's unit rows
               b'[1, 2]\n' + right.tobytes(), b'{' * 300 + b'\n' + right.tobytes()]
    for damage in damages:
        saved.write_bytes(damage)
        again = Model()
        assert names(ToolRetriever(index_dir=without_rows(tmp_path)).rank(catalog(), 'change text', again)) == ['edit', 'read']
        assert again.batches == 1, damage[:24]
        assert saved.read_bytes() == good


def test_a_link_a_pipe_or_an_oversized_file_is_never_read(tmp_path, monkeypatch):
    ToolRetriever(index_dir=tmp_path).rank(catalog(), 'change text', Model())
    saved, = indexes(tmp_path)
    good = saved.read_bytes()
    elsewhere = tmp_path / 'elsewhere.bin'
    elsewhere.write_bytes(good)
    saved.unlink()
    saved.symlink_to(elsewhere)
    linked = Model()
    assert ToolRetriever(index_dir=without_rows(tmp_path)).rank(catalog(), 'change text', linked) and linked.batches == 1
    assert not saved.is_symlink() and elsewhere.read_bytes() == good     # replaced by a real file, the target untouched
    saved.unlink()
    os.mkfifo(saved)                                                     # opening this for reading would wait forever
    piped = Model()
    assert ToolRetriever(index_dir=without_rows(tmp_path)).rank(catalog(), 'change text', piped) and piped.batches == 1
    assert saved.read_bytes() == good
    saved.unlink()
    saved.mkdir()                                                        # a folder in its place: opened, never read
    before = len(os.listdir('/proc/self/fd'))
    for _ in range(20):
        blocked = Model()
        assert names(ToolRetriever(index_dir=without_rows(tmp_path)).rank(catalog(), 'change text', blocked)) == ['edit', 'read']
        assert blocked.batches == 1
    assert len(os.listdir('/proc/self/fd')) <= before + 2 and not list(tmp_path.glob('*.tmp'))
    saved.rmdir()
    monkeypatch.setattr(tool_retrieval, 'INDEX_MAX_BYTES', 8)            # larger than may be kept: read and write agree
    capped = Model()
    assert ToolRetriever(index_dir=without_rows(tmp_path)).rank(catalog(), 'change text', capped) and capped.batches == 1
    assert not indexes(tmp_path) and not list(tmp_path.glob('*.tmp'))
    assert not list(tmp_path.glob(ROWS_PREFIX + '*'))                    # the rows obey the same cap


def test_writers_at_once_leave_one_whole_index_and_no_scratch(tmp_path):
    failures = []

    def work():
        try:
            assert names(ToolRetriever(index_dir=tmp_path).rank(catalog(), 'change text', Model())) == ['edit', 'read']
        except BaseException as error:                                    # a worker's failure must fail the test
            failures.append(error)
    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures
    saved, = indexes(tmp_path)
    assert saved.read_bytes() == packed(np.array([[1., 0.], [0., 1.]], dtype='float32'), saved.name)
    assert not list(tmp_path.glob('*.tmp'))


def test_nothing_is_saved_without_a_pinned_model_a_known_width_or_a_folder(tmp_path):
    folder = tmp_path / 'index'                 # the suite's fixtures keep their own folders in tmp_path
    for change in ({'persistent_index': False}, {'index_width': None}, {'persistent_index': 'yes'}):
        loose = Model()
        for name, value in change.items():
            setattr(loose, name, value)
        assert ToolRetriever(index_dir=folder).rank(catalog(), 'change text', loose), change
        assert not folder.exists(), change
    assert ToolRetriever().rank(catalog(), 'change text', Model())

    class Touchy(Model):                                                 # memory only never asks for the width
        persistent_index = False

        @property
        def index_width(self):
            raise RuntimeError('not loaded yet')
    assert ToolRetriever(index_dir=folder).rank(catalog(), 'change text', Touchy())
    assert ToolRetriever().rank(catalog(), 'change text', Touchy()) and not folder.exists()
    wide = Model()
    wide.index_width = 3                                                 # the model answers another width than it said
    assert ToolRetriever(index_dir=folder).rank(catalog(), 'change text', wide) and not folder.exists()


def test_only_dreams_own_files_are_pruned_and_disk_reads_count_toward_the_memory_cap(tmp_path):
    others = [tmp_path / 'notes.idx', tmp_path / (INDEX_PREFIX + 'notes' + INDEX_SUFFIX)]
    for other in others:
        other.write_bytes(b'someone else\'s file')
        os.utime(other, ns=(0, 0))                                       # older than every index: first to go if counted
    search, real = ToolRetriever(index_dir=tmp_path), Model()
    for n in range(INDEX_FILES_KEPT + 3):
        search.rank(catalog(f'version {n}'), 'change text', real)
        newest = max(indexes(tmp_path), key=lambda p: p.stat().st_mtime_ns)       # the one just written
        os.utime(newest, ns=(n + 1, n + 1))                              # a strict order, whatever the clock's grain
    assert all(other.exists() for other in others)
    assert len(indexes(tmp_path)) == INDEX_FILES_KEPT + 1                # Dream's eight, and the look-alike it left alone
    reader, fresh = ToolRetriever(index_dir=tmp_path), Model()
    for n in range(INDEX_FILES_KEPT + 3 - (MEMORY_INDEXES + 2), INDEX_FILES_KEPT + 3):
        assert reader.rank(catalog(f'version {n}'), 'change text', fresh)
    assert fresh.batches == 0                                            # every one of those came from disk
    assert len(reader._cache) == MEMORY_INDEXES


@pytest.mark.parametrize('revision, kept', [(None, True), ('main', False), ('914f7f8', False), ('a' * 40, True)])
def test_the_real_model_keeps_vectors_only_at_a_full_commit_id(revision, kept):
    model = Embedder('google/embeddinggemma-2', revision=revision)       # builds the description only: no load
    assert model.persistent_index is kept and model.index_width == 768
    assert Embedder('BAAI/bge-small-en-v1.5').persistent_index is False
